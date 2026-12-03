# Monthly salary and bill reminders, at 1 million users

Submitted by Sachu James

The product in one line: a user adds the people and bills they pay every
month (cook, cleaner, driver, dog-walker, rent, electricity), and the
system reminds them before each payment is due, until they mark it paid.

I have also built a working version of this. The code, how to run it,
and a demo script are here: https://github.com/SachuJames/household-reminders
The explainer below is the design. Where the prototype simplifies
something, I say so plainly.

## 1. The core idea

A monthly payment is not one thing, it is two:

- An **obligation** is the standing instruction: "Pay Meena, my cook,
  Rs 8,000 on the 5th of every month." It changes rarely.
- An **occurrence** is one month's instance of it: "Meena, December
  2026, Rs 8,000, due Dec 5, not yet paid." It is created fresh every
  month, and it is what reminders attach to.

Splitting these two is the decision everything else hangs on. If I kept
only the obligation, I would have nowhere clean to record "December is
paid, January is not", no per-month amount (salaries change, the
electricity bill changes every month), and no safe way to retry a
reminder for one month without touching the others.

## 2. Data model and CRUD

Four tables:

| Table | What it holds |
|---|---|
| users | name, email, phone, timezone, preferred reminder time (default 09:00) |
| obligations | user, kind (SALARY or BILL), category (cook, cleaner, driver, dog_walker, rent, electricity, other), payee name, amount, due day of month, reminder offsets, active/paused |
| occurrences | obligation, period (2026-12), due date, amount snapshot for that month, status: PENDING, PAID, SKIPPED, OVERDUE |
| reminder_jobs | occurrence, channel, offset in days, exact scheduled time (UTC), status: QUEUED, SENT, DLQ, CANCELLED, attempts, idempotency key |

Three details worth calling out:

- Money is stored as integer paise, never as a float. Rs 8,000 is
  800000. Floats and money do not mix.
- The occurrence snapshots the amount when it is created. If the user
  raises the cook's salary in December, December's pending occurrence
  does not silently change under them, the new amount applies from
  January. That is a deliberate product rule, and it is the kind of
  thing that causes real support tickets if you get it wrong.
- Two uniqueness rules do a lot of heavy lifting:
  UNIQUE(obligation_id, period) on occurrences, and a unique
  idempotency key on every reminder job, of the form
  `occ:{id}:offset:{days}:channel:{channel}`. These two constraints
  are what make the whole scheduling pipeline safe to re-run.

CRUD behaviour:

- Create: add a user, add an obligation. Creating the same active
  obligation twice (same user, same payee, same category) returns 409,
  because in practice that is always a double tap or a retried request,
  not two cooks with the same name doing the same job.
- Read: list obligations, list occurrences, and one endpoint the app
  actually lives on, "upcoming": everything pending for a user in the
  next N days, sorted by due date.
- Update: amount, due day, offsets, payee name. Pause is an update too,
  and pausing cancels that obligation's queued reminders, because a
  paused cook should not keep generating salary reminders.
- Delete: in the prototype it deletes, after cancelling queued jobs.
  In production I would soft delete (an `active` / `deleted_at` flag),
  because payment history is audit data and users do ask "when did I
  stop paying the driver" months later.

## 3. APIs

All under /v1, JSON, standard status codes, one error shape everywhere:
`{"error": {"code": "...", "message": "..."}}`.

| Method and path | What it does |
|---|---|
| POST /v1/users | Create a user |
| POST /v1/obligations | Add a salary or bill |
| GET /v1/obligations?user_id= | List a user's obligations (paginated, max 100 per page) |
| PATCH /v1/obligations/{id} | Change amount, due day, offsets, name |
| POST /v1/obligations/{id}/pause | Pause it and cancel its queued reminders |
| DELETE /v1/obligations/{id} | Remove it |
| GET /v1/users/{id}/upcoming?days=7 | Pending payments in the next N days |
| GET /v1/occurrences?user_id=&status= | A month's instances, filterable by status |
| POST /v1/occurrences/{id}/mark-paid | Mark paid, cancels its pending reminders |
| POST /v1/occurrences/{id}/skip | Skip this month only |
| POST /v1/occurrences/{id}/snooze | Push this month's reminders by 1 to 7 days |
| POST /v1/scheduler/materialize | Internal: generate occurrences and jobs |
| POST /v1/scheduler/dispatch | Internal: fire due jobs |
| GET /v1/reminder-jobs?status= | Internal/ops view of the queue, incl. the dead-letter queue |

Why these shapes:

- mark-paid, skip and snooze are actions on an occurrence, not field
  updates, because each one has side effects (cancelling or moving
  jobs). A plain PATCH that let a client set status directly would
  let those side effects get skipped.
- mark-paid is idempotent. Tapping "paid" twice, or a client retrying
  after a timeout, returns 200 with `already_paid: true` instead of an
  error or a duplicate state change. On a flaky mobile connection this
  is the normal case, not an edge case.
- Auth, not in the prototype: a bearer token per user, and every query
  is scoped by the user in the token, never by a user_id the client
  sends. The prototype takes user_id as a parameter to stay easy to
  demo; I am flagging it rather than hiding it, because in production
  that parameter is an IDOR vulnerability.

## 4. Services, and why each one

- **FastAPI (Python)** for the API. The workload is IO-bound CRUD, the
  validation I need (types, ranges, enums) comes from Pydantic models
  in a few lines, and the team cost of one language across API and
  workers is low. I know this stack well, which matters more than
  novelty for a payments-adjacent product.
- **PostgreSQL** as the source of truth. The data is relational
  (users, obligations, occurrences, jobs), the uniqueness constraints
  above need a real database to enforce them, and I need transactions
  for "mark paid and cancel its jobs" as one atomic step. The
  prototype runs the same schema on SQLite so anyone can run it with
  zero setup; `db/schema.postgres.sql` is the production schema.
- **Redis, one sorted set** for scheduling. Score is the unix
  timestamp of when a reminder should fire, member is the job's
  idempotency key. "What is due now" is one ZRANGEBYSCORE call. Redis
  is the right tool here because the set is small (see the maths in
  section 6), the operation is exactly what sorted sets are for, and
  it keeps polling load off Postgres.
- **A worker process** (in the prototype, `python -m app.worker`) that
  pops due jobs from the set and sends them. Stateless, so it scales
  horizontally.
- **FCM / APNS for push, with SMS as fallback.** Push is free and
  instant but silently fails for users who disabled notifications or
  whose phones kill background delivery, which is common on budget
  Android phones in India. A salary reminder that never arrives is a
  product failure, so the fallback order is push, then SMS for the
  day-of reminder, then an in-app inbox entry that is always written.
  In the prototype the notifier is a small class with the same
  interface, so the provider can be swapped without touching the
  scheduler.
- **What I did not use, on purpose:** no Kafka, no microservices, no
  Kubernetes in v1. At this scale a modular monolith API plus workers
  is easier to run, debug and keep consistent. I would split the
  notification sender out first, only when its load or failure modes
  start hurting the API.

## 5. How scheduling actually works

This is the part of the system that has to be right, so I will go
slowly.

1. **Materialise, do not calculate on the fly.** A slow loop (hourly)
   looks at every active obligation and creates occurrences and
   reminder jobs for the next 35 days. A job is a concrete row with a
   concrete UTC time: due date minus offset days, at the user's
   reminder time in the user's timezone. Dec 5, offset 3, 09:00 IST is
   Dec 2, 03:30 UTC. Nothing is computed at send time, so sending is
   dumb and fast.
2. **The sorted set is the firing queue.** When a job is created it is
   also added to the Redis sorted set with its timestamp as the score.
   Workers repeatedly pop everything scored at or before now.
3. **Send, with a guard.** Before sending, the worker re-checks the job
   is still QUEUED in the database. This closes the obvious race: the
   user marked the occurrence paid after the job entered the set, the
   job was cancelled, the stale set entry fires, and the guard stops
   the send. Marking paid also removes the entries from the set, the
   guard is the second line of defence, not the only one.
4. **Month-end is handled, not hoped away.** A due day of 31 in
   February lands on Feb 28 (or 29 in a leap year). The rule is
   min(due_day, last day of month), it is in the code, and it is
   tested for leap years.
5. **Overdue is a state, not a surprise.** A nightly pass marks
   PENDING occurrences past their due date as OVERDUE, and the day-of
   offset (0) plus an overdue reminder the next morning covers the
   "I forgot" case without nagging every day.

Why not a cron job per user, or one big daily scan of all obligations?
At 1 million users a per-user cron is a million timers to manage, and
a daily full scan does a month of work in one burst and cannot do
"remind at 9am in the user's timezone" cleanly across the day. The
materialise-plus-sorted-set design turns time into data: everything
due is just a range query on a set.

## 6. The scale maths for 1 million users

Rough, but honest numbers:

- 1M users, about 6 obligations each (cook, cleaner, driver,
  dog-walker, rent, electricity) is 6M obligations.
- That is 6M occurrences a month, about 200K a day.
- With 4 reminder offsets on average, 24M reminder jobs a month,
  roughly 800K sends a day.
- The sorted set only ever holds the materialised window: about 35
  days of jobs, so under 30M small members worst case, and in practice
  jobs leave the set when they fire. This fits comfortably in one
  Redis instance with room to spare; if it ever did not, the set
  shards naturally by user_id hash.
- The peak is the real problem, not the average. Most Indian users
  will pick 09:00 IST, so a large share of the day's 800K sends want
  to fire inside the same hour. Three things keep that sane: sends are
  spread by adding a small per-user jitter (hash of user_id) inside
  their chosen hour, workers scale horizontally and pull from the same
  set, and the push provider's rate limits are respected with a token
  bucket so we queue and drain rather than get throttled or dropped.
- Postgres load is modest: writes are the materialisation batches
  (insert-only, easy to batch), reads are indexed lookups by user.
  The one index that matters is on reminder_jobs(status,
  scheduled_at), so even the database fallback scan stays cheap.
  Partitioning occurrences by month is the first step if it ever gets
  hot, and the period column is already there to do it with.

## 7. Validations and error handling

Validations, all enforced at the API boundary and most of them also as
database constraints, because an API check alone is one bug away from
bad data:

- amount must be positive; it is an integer, so no fractional paise
  and no float rounding.
- due_day must be 1 to 31 (and is clamped per month as described).
- kind must be SALARY or BILL, and the category must belong to the
  kind: cook is a salary, rent is a bill. A cook filed as a bill is
  rejected with a 422 that names the allowed categories.
- reminder offsets must be unique values between 0 and 30 days.
- timezone must be a real timezone, reminder time a real 24h time,
  email must look like an email. Unknown timezone is a 422, not a
  silent default, because a wrong timezone means every reminder for
  that user fires at the wrong hour.
- snooze is limited to 1 to 7 days. Unlimited snooze is just a slower
  way of never paying, and capping it keeps the feature honest.
- Operations on things in the wrong state get a 409 with a specific
  code: skipping a paid occurrence, snoozing a paid one, creating a
  duplicate obligation. The client can show a real message instead of
  "something went wrong".

Error handling in the pipeline:

- **Retries with backoff.** If the push provider fails, the job is
  retried after 2, 4, 8, then 16 minutes. After 5 attempts it goes to
  the dead-letter queue (status DLQ), where it is visible in the
  reminder-jobs endpoint instead of vanishing. An operator, or a later
  process, can inspect and replay DLQ jobs.
- **No duplicates, by construction.** The same job can be materialised
  twice, popped twice, or retried after a crash mid-send. The unique
  idempotency key is passed to the provider call, and the job row
  transitions to SENT exactly once, so the user does not get the same
  reminder twice. In this system a duplicate reminder is worse than a
  late one: it trains users to ignore them.
- **Partial failure stays partial.** One bad job never blocks the
  batch behind it; the dispatcher records the error on that job and
  moves on.
- **Consistent error shape and a catch-all.** Every error, including
  unexpected 500s, returns the same JSON shape with a machine-readable
  code. The 500 response does not leak internals.
- **Observability I would add next:** a counter per job status, an
  alert if the DLQ grows or if sends in the 09:00 window fall below
  the expected volume, because a silent scheduler failure looks
  exactly like a quiet day until users complain.

## 8. What the prototype does and does not do

Done, and tested (8 tests, all passing): user and obligation CRUD with
the validations above, duplicate detection, upcoming list, mark paid,
skip, snooze, pause, month-end clamping including leap years,
idempotent materialisation, sorted-set dispatch against a real Redis,
retry-to-DLQ, and cancellation of pending reminders on mark-paid.

Deliberately left out, and I would rather name them than fake them:
real auth (flagged in section 3), actual FCM/SMS provider calls (the
notifier interface is there, the provider client is not), the atomic
Lua pop for the sorted set (the prototype pops with a pipeline and
relies on the QUEUED status guard; the Lua version is the production
step), and running the API itself on Postgres (the schema ships, the
prototype uses SQLite for zero-setup local runs).

Run it:

    pip install -r requirements.txt
    uvicorn app.main:app
    ./demo.sh
    python -m pytest

Or with Docker: `docker compose up` brings up the API, a worker,
Redis and Postgres.
