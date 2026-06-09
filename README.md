# Dispatch

A self-built AI SDR: enrolls leads into multi-step email sequences, sends through
Amazon SES across a rotating mailbox pool, detects replies and halts sequences,
personalizes messages with the Anthropic API, and learns from reply-rate
feedback. Single-tenant, personal-use, built for learning depth over polish.

The hard part is the durable orchestration layer: a Postgres-backed state machine
that never double-sends, always halts on reply, and survives restarts mid-sequence.
No Redis, no Celery — Postgres is the queue.

## Setup

```bash
# 1. Postgres
docker compose up -d

# 2. Python 3.12+
uv venv && source .venv/bin/activate
uv pip install -e '.[dev]'

# 3. Config
cp .env.example .env   # fill in AWS keys, FROM_ADDRESS, SECRET_KEY, ANTHROPIC_API_KEY

# 4. Schema
alembic upgrade head
```

## Manual AWS prerequisites (one-time, ~30 min)

These must be done by hand in the AWS console / at your registrar:

1. **SES in `us-west-2`** — sandbox mode is fine to start. Verify **both** the
   sending identity (your domain or from-address) and your personal recipient
   address (sandbox only delivers to verified recipients).
2. **Buy a throwaway domain** (~$10 at Namecheap/Porkbun). Never send cold email
   from a real personal or work domain.
3. **Verify the domain in SES and set up DNS at the registrar.** SES → Verified
   identities → Create identity → Domain gives you the exact records:
   - **DKIM**: three CNAME records like
     `<token>._domainkey.yourdomain.com → <token>.dkim.amazonses.com`
   - **SPF**: a TXT record on the domain (or the MAIL FROM subdomain):
     `v=spf1 include:amazonses.com ~all`
   - **DMARC**: TXT record at `_dmarc.yourdomain.com`:
     `v=DMARC1; p=none; rua=mailto:you@yourdomain.com`

   Confirm propagation before sending:

   ```bash
   dig +short CNAME <token>._domainkey.yourdomain.com   # x3, one per DKIM token
   dig +short TXT yourdomain.com                        # expect the spf1 record
   dig +short TXT _dmarc.yourdomain.com                 # expect the DMARC record
   ```

   SES shows the identity as **Verified** once it sees the DKIM records.
4. **IAM user** with a policy allowing `ses:SendRawEmail` only; put the access
   key pair in `.env`.

Optional, for the full pipeline:

- **Replies via IMAP**: set `IMAP_HOST/USER/PASSWORD` in `.env` for the mailbox
  that receives replies; the worker polls it every minute.
- **Replies + bounces via SNS**: create two SNS topics; point SES inbound
  (MX → SES receipt rule → SNS) at `POST /webhooks/ses-inbound` and the SES
  identity's bounce/complaint notifications at `POST /webhooks/ses-notifications`.
  Both endpoints confirm their SNS subscription automatically; the API must be
  publicly reachable (`uvicorn dispatch.api.main:app`).
- **Personalization / sentiment**: set `ANTHROPIC_API_KEY`.

## Quick start (checkpoint 1 flow)

```bash
dispatch enroll-test-lead --email you@personal-address.com --send-in 120
dispatch run-worker        # in another terminal; claims the task when due
dispatch status            # leads / enrollments / tasks / messages / events
```

A real email lands in your inbox ~2 minutes after enrolling, with every state
transition recorded in Postgres.

## Real sequences

```bash
dispatch mailbox add --address nick@your-throwaway-domain.com --daily-cap 20
dispatch sequence create --name outreach-v1
dispatch sequence add-step --sequence outreach-v1 --delay-hours 0 \
  --subject "Quick question, {first_name}" --body "Hi {first_name}, ..."
dispatch sequence add-step --sequence outreach-v1 --delay-hours 72 \
  --subject "Re: quick question" --body "Bumping this, {first_name} ..."

# LLM-personalized step: subject/body are instructions, not literal copy
dispatch sequence add-step --sequence outreach-v1 --delay-hours 96 --personalize \
  --subject "Write a subject referencing their company" \
  --body "Write a 3-sentence breakup email referencing their role"

# A/B variants, selected epsilon-greedy on positive-reply rate
dispatch sequence add-variant --sequence outreach-v1 --step-index 0 \
  --subject "Idea for {company}" --body "Hi {first_name}, different angle ..."

dispatch enroll --email lead@company.com --sequence outreach-v1
dispatch run-worker
dispatch stats             # sends / replies / positive rate per variant + segment
```

Sends go out 9am–5pm weekdays in the lead's timezone. Replies (IMAP or SNS)
instantly halt the lead's sequences and cancel queued sends. Every email
carries an hmac-signed unsubscribe link and `List-Unsubscribe` header;
unsubscribes and hard bounces land on a suppression list that is re-checked at
send time. Mailboxes rotate per enrollment, enforce their daily caps at send
time, and auto-pause on complaints or elevated bounce rates.

## How it works (2 minutes)

**Everything is rows in Postgres.** Enrolling creates a lead, an enrollment in
state `waiting`, and a row in `tasks` with an idempotency key
`send:{enrollment_id}:step:{n}` — duplicate enqueues are no-ops, so a
crashed-and-retried scheduler can never double-send.

**The worker is a poll loop.** Every 5 seconds it claims the oldest due task
with a single `UPDATE ... WHERE id = (SELECT ... FOR UPDATE SKIP LOCKED)`
statement — two workers can never claim the same task, no broker required. The
send handler runs in one transaction: enrollment `waiting → sending`, copy is
rendered (or generated by Claude) and stored on a `messages` row, SES
`send_raw_email` goes out with our own RFC 5322 `Message-ID`, then
`sending → completed` — or back to `waiting` with the next step scheduled per
`delay_hours`, clamped into the lead-local send window. Every transition goes
through one validated function that writes an append-only `events` row.

**Failure is the designed-for case.** A handler error rolls back the
transaction, returns the task to `pending` with exponential backoff
(`2^attempts` minutes) and the real error in `last_error`; after `max_attempts`
it goes `dead` and the enrollment is `failed`. A mailbox at its daily cap
reschedules the task to the cap reset with the attempt refunded. If the worker
dies mid-task, the stale-lock reaper resets tasks locked >10 minutes back to
`pending` — a restart picks up exactly where things left off.

**Replies halt everything.** Inbound mail (IMAP poll or SES→SNS webhook) is
thread-matched via `In-Reply-To`/`References` against the stored
`smtp_message_id`, classified for sentiment, and the enrollment moves to
`replied` while queued sends are cancelled. The send handler re-checks
enrollment state and the suppression list at execution time, so even a raced
cancellation cannot produce a send. Positive-reply rates feed epsilon-greedy
variant selection (`dispatch stats` shows the numbers).

## Tests

```bash
PGPASSWORD=dispatch createdb -h localhost -U dispatch dispatch_test   # once
pytest
```

Runs against a real local Postgres. All external I/O — SES/boto3, the
Anthropic API, IMAP, SNS — is mocked; the suite never sends real email.

## CLI reference

| Command | What it does |
| --- | --- |
| `dispatch enroll-test-lead --email X --send-in N` | Checkpoint-1 smoke test: one hardcoded email N seconds out |
| `dispatch enroll --email X --sequence S` | Enroll a lead; step 0 scheduled into the send window |
| `dispatch run-worker` | The single worker process (Ctrl-C to stop) |
| `dispatch status` | Leads, enrollments, tasks, messages, recent events |
| `dispatch stats` | Sends / positive-reply rate per step variant and lead-domain segment |
| `dispatch sequence create / add-step / add-variant` | Define sequences (`--personalize` makes a step LLM-generated) |
| `dispatch mailbox add / list / pause / resume` | Manage the sending pool |

API: `GET /health`, lead/sequence/enrollment creation, `GET /unsubscribe`,
`POST /webhooks/ses-inbound`, `POST /webhooks/ses-notifications`.
