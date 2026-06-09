# Dispatch

A self-built AI SDR: enrolls leads into multi-step email sequences, sends through
Amazon SES, detects replies and halts sequences, personalizes with the Anthropic
API, and learns from reply-rate feedback. Single-tenant, personal-use, built for
learning depth over polish.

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
cp .env.example .env   # fill in AWS keys + FROM_ADDRESS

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

## The three commands (checkpoint 1)

```bash
dispatch enroll-test-lead --email you@personal-address.com --send-in 120
dispatch run-worker        # in another terminal; claims the task when due
dispatch status            # leads / enrollments / tasks / messages / events
```

A real email lands in your inbox ~2 minutes after enrolling, with every state
transition recorded in Postgres.

## How it works (2 minutes)

**Everything is rows in Postgres.** `dispatch enroll-test-lead` creates a lead,
a mailbox, a one-step sequence, an enrollment in state `waiting`, and a row in
`tasks` with `run_at = now() + 120s` and idempotency key
`send:{enrollment_id}:step:0`.

**The worker is a poll loop.** Every 5 seconds it claims the oldest due task with
a single `UPDATE ... WHERE id = (SELECT ... FOR UPDATE SKIP LOCKED)` statement —
two workers can never claim the same task, no broker required. The handler runs
in its own transaction: enrollment `waiting → sending`, SES `send_raw_email`
(we set the RFC 5322 `Message-ID` ourselves — reply threading later depends on
it), a `messages` row with both message-ids, then `sending → completed`. Every
transition goes through one validated function that also writes an append-only
`events` row.

**Failure is the designed-for case.** A handler error rolls back the transaction,
moves the task back to `pending` with exponential backoff (`2^attempts` minutes),
and stores the real SES error in `last_error`; after `max_attempts` it goes
`dead` and the enrollment is marked `failed`. If the worker dies mid-task, the
stale-lock reaper resets any task locked for >10 minutes back to `pending` — a
restart picks up exactly where things left off. Duplicate enqueues are no-ops on
the idempotency key, so a crashed-and-retried scheduler can never double-send.

## Tests

```bash
pytest
```

Runs against a real local Postgres. Create the test database once:

```bash
PGPASSWORD=dispatch createdb -h localhost -U dispatch dispatch_test
```

SES/boto3 is mocked; the suite never sends real email.

## Roadmap

- **CP2** — multi-step sequences, timezone-aware send windows
- **CP3** — reply detection + halt, unsubscribe/suppression (CAN-SPAM)
- **CP4** — Anthropic API personalization
- **CP5** — mailbox pool, daily caps, health scoring, bounce auto-pause
- **CP6** — variant tracking + epsilon-greedy selection
