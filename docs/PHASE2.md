# Phase 2 — Sourcing & Signals: architecture

Phase 2 sits entirely upstream of `enrollments`. Its job: decide **who** gets
enrolled, into **what**, and **when** — and produce research good enough that
the personalizer writes specifics instead of mail-merge. The Phase-1 engine
(queue, state machine, sequences, SES, replies, suppression, mailbox plane,
bandit) is unchanged.

```
ICP definition
   │
   ▼
[discover accounts] ──► accounts        (firmographic match)
   │
   ▼
[poll signals] ──────► signals          (funding / job-change / hiring / tech / news)
   │                                      timing is the whole game — decay fast
   ▼
[resolve contacts] ──► leads (verified)  (account + target titles → real person → verified email)
   │
   ▼
[research prospect] ─► dossier on lead   (multi-source; feeds personalization)
   │
   ▼
[score + gate] ──────► fit × signal × freshness
   │                    (DRY-RUN review queue first; auto-enroll later)
   ▼
EXISTING ENGINE: enroll → send → reply-halt → bandit → feedback
```

## Fit with the existing codebase

Everything reuses Phase-1 machinery. Four deliberate deviations/decisions:

1. **`review_items` table added beyond the brief's schema list.** A review
   queue needs mutable state (pending → approved/rejected); the append-only
   `events` table can't model it. Approval calls the exact same enroll helper
   the autopilot uses.
2. **Enrollment creation extracted to `dispatch/enrolling.py`.** It now has
   four call sites (CLI, API, `score_and_gate`, review-approve); the
   suppression check, mailbox pick, and step-0 scheduling must be identical in
   all of them. Only Phase-1 refactor in this phase.
3. **Signals can create accounts.** A funding event can arrive before any
   discovery run; the recorder upserts a `candidate` account by domain. Fit is
   evaluated later — unfittable accounts never pass the gate.
4. **Contact resolution upserts leads by email** (`leads.email` is
   citext-unique): providers re-report known people; resolution links them to
   accounts instead of inserting blind.

Reuse without modification: recurring pollers copy the `poll_replies`
self-reschedule pattern; new task types are entries in `worker.HANDLERS`; the
dossier lands in `leads.enrichment`, which `personalize._lead_context()`
already feeds into generation — the personalizer needed **zero changes** to
start citing dossier facts; the per-ICP daily cap reuses the `Reschedule`
mechanism built for mailbox caps.

## Rent / Build / Can't-do-solo

| | What | Where |
|---|---|---|
| **RENT** | Contact data + enrichment (Apollo/Hunter/PDL) | `providers/contacts.py` — waterfall A→B→C behind one `ContactProvider` interface; `FixtureContactProvider` until a checkpoint needs live data |
| **RENT** | Email verification (NeverBounce/ZeroBounce) | `providers/verification.py` — hard gate; only `valid` enrolls; risky/unknown **fail closed** |
| **RENT** | LLM | Anthropic, already wired (`personalize.py`, `research.py`) |
| **BUILD** | Signal pollers | `signals.py` (`SignalSource` interface) + `signal_sources/`, each a recurring queue task |
| **BUILD** | Entity resolution — the hard core | `resolution.py`: title normalization/canonicalization, negative-title veto, cross-provider reconciliation (email > name identity), verification gate |
| **BUILD** | Scoring | `scoring.py`: fit × signal × freshness; exponential decay on `event_at` with per-type half-life; ≥3 half-lives ⇒ zero (stale signals cannot enroll anyone) |
| **BUILD** | Research synthesis | `research.py`: multi-source dossier → `leads.enrichment` + `research_runs` audit |
| **BUILD** | Orchestration | new task types on the existing Postgres queue; no new infra |
| **CAN'T SOLO** | Licensed intent firehose (Bombora-style) | `signal_type='intent_licensed'` slot reserved; no implementation |
| **CAN'T SOLO** | Web-visitor de-anonymization | `signal_type='web_visit'` slot reserved; no implementation |
| **CAN'T SOLO** | LinkedIn automation at scale | not built; email is the real channel; do NOT build the moat on a scraper |

## Pipeline chaining (all on the existing queue)

```
record_signal (poller / seed)        dedup_key ON CONFLICT no-op
  └─ per active ICP ─► resolve_contacts     key: resolve:{account}:{icp}
       └─ per verified lead ─► research_prospect   key: research:{lead}
            └─ per unconsumed signal ─► score_and_gate  key: score:{lead}:{signal}
                 ├─ below threshold ─► event only
                 ├─ dry-run (default) ─► review_items pending ─► human approve ─► create_enrollment
                 └─ autopilot (icp.auto_enroll ∧ AUTOPILOT_ENABLED ∧ under daily cap,
                    verified + unsuppressed re-checked) ─► create_enrollment ─► engine takes over
```

The idempotency keys mean every retry, reaper recovery, or replay of any stage
is free — the queue's Phase-1 guarantees carry over unchanged.

## The guards (what bites, and where it's handled)

- **Garbage entity resolution torches deliverability** → verification hard
  gate in `resolution.resolve_account_contacts`; re-checked again at
  auto-enroll time in `score_and_gate`.
- **Stale signals are worse than no signals** → `scoring.freshness_decay`
  zeroes anything ≥3 half-lives old; thresholds gate on the composite.
- **Auto-enroll is dangerous at low volume** → `icps.auto_enroll` defaults
  false (everything to review); flipping it on still passes the per-ICP daily
  cap and the `AUTOPILOT_ENABLED` env kill switch.
- **Anti-bot/ToS walls** → official feeds/APIs only; pollers are isolated
  `SignalSource` implementations that fail without taking the queue down.
- **Provider cost** → discovery/enrichment cached on `accounts` /
  `leads.enrichment`; `research:{lead}` and `resolve:{account}:{icp}` keys
  ensure a known contact is never re-paid for; fixtures by default.

## Checkpoint ladder

2A dry-run slice (this commit) → 2B real free signal source → 2C autopilot
behind cap + kill switch → 2D one real contact provider on an allowlist →
2E research depth → 2F meeting booking. Out of scope for the phase: licensed
intent data, de-anon, LinkedIn automation, multi-tenant UI.
