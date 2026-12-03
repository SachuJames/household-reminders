# Monthly salary and bill reminders, for 1 million users

Submitted by Sachu James

The product: you add the people and bills you pay every month, the
cook, the cleaner, the driver, the dog-walker, rent, electricity.
The system reminds you before each one is due, until you mark it
paid.

I built a working version too, not just this write-up:
https://github.com/SachuJames/household-reminders
It runs, and its tests pass. Where the built version keeps something
simple, I say so below.

## 1. The one idea the design rests on

A monthly payment is really two things:

- The **standing instruction**. "Pay Meena, my cook, Rs 8,000 on the
  5th of every month." This rarely changes.
- **One month's payment**. "Meena, December, Rs 8,000, due on the
  5th, not paid yet." A new one is made every month.

Keeping these apart is what makes the rest easy. December can be
paid while January is still pending. The amount can change for one
month only (the electricity bill does this on its own). And a
reminder belongs to one month's payment, so retrying it never
touches any other month.

## 2. Data and CRUD

Four tables, nothing more:

| Table | What it holds |
|---|---|
| users | name, email, timezone, what time of day they want reminders (9 AM by default) |
| obligations | the standing instructions: who, salary or bill, what for, how much, which day, remind me how many days before |
| occurrences | one month's payment: which month, due date, amount, status (pending, paid, skipped, overdue) |
| reminder_jobs | one reminder: when it should fire, which payment it is for, status (waiting, sent, gave up, cancelled), how many tries so far |

Two rules in the database do a lot of work:

- Only one occurrence per obligation per month. Ever.
- Every reminder job has its own unique key, like `occ:12:days:3`,
  meaning payment 12, remind 3 days before.

These two rules are why the scheduler can be re-run safely, which
matters in section 5.

Money is stored as whole paise (Rs 8,000 is 800000), never as a
decimal. Computers are bad at decimal money and it always shows up
sooner or later.

CRUD, in plain terms:

- **Create** a user, and a payment instruction. Adding the same one
  twice (same person, same job) is refused. In real life that is
  always a double tap, not two cooks with the same name.
- **Read** the list of instructions, and the one list people
  actually open: what is due in the next few days.
- **Update** the amount, the day, the reminder days. Pausing is an
  update too, and it cancels reminders that are still waiting,
  because a paused payment should not keep reminding.
- **Delete** removes the instruction and cancels its waiting
  reminders. In production I would keep a deleted copy for history,
  since people do ask later when they stopped paying someone. The
  built version deletes for real, to stay simple.

One more rule: when an amount changes, this month's payment keeps
the old amount and the new one starts next month. Changing a salary
should not quietly rewrite a payment that is already due.

## 3. The APIs

All of them return the same error shape:
`{"error": {"code": "...", "message": "..."}}`

| Call | What it does |
|---|---|
| POST /v1/users | add a user |
| POST /v1/obligations | add a salary or a bill |
| GET /v1/obligations?user_id= | list them, 100 at a time at most |
| PATCH /v1/obligations/{id} | change amount, day, or reminder days |
| POST /v1/obligations/{id}/pause | pause it, and cancel its waiting reminders |
| DELETE /v1/obligations/{id} | remove it |
| GET /v1/users/{id}/upcoming?days=7 | what is due soon, in date order |
| POST /v1/occurrences/{id}/mark-paid | mark this month paid, cancel its reminders |
| POST /v1/occurrences/{id}/skip | skip this month only |
| POST /v1/occurrences/{id}/snooze | push this month's reminders 1 to 7 days later |
| POST /v1/scheduler/materialise | office work: work out the coming month's payments and jobs |
| POST /v1/scheduler/dispatch | office work: send the jobs that are due |

Two choices are worth explaining:

- Paid, skip and snooze are their own calls, not just "set the
  status". Each one also has to cancel or move reminder jobs. If a
  client could set the status directly, it could forget that part,
  and the user would get reminded about a salary they already paid.
- Marking paid twice is not an error. Phones retry, people double
  tap. The second call just says "already paid". A lot of API
  design is deciding which repeated calls should be harmless, and
  this is the main one here.

What the built version does not have: login. In production every
call would carry the user's token, and the user would always come
from the token, never from a value the client sends. I am saying
this plainly because the demo version takes a user_id as a
parameter, and in a real system that would let one user read
another's payments.

## 4. Services, and why

- **FastAPI (Python)** for the API. Most of the work is reading and
  writing small records, and the checks I need (is this a positive
  amount, is this a real timezone) take a few lines each. It is also
  a stack I know well, which counts for a lot in something that
  touches money.
- **PostgreSQL** to store the data. The data is all connected
  (users, instructions, payments, jobs), the two rules in section 2
  need a database that enforces them, and "mark paid and cancel its
  reminders" has to happen together or not at all. The built version
  uses SQLite with the same four tables, only so it runs with no
  setup at all.
- **Redis, one sorted set** for the schedule. Each job goes in with
  its fire time as the score. "What is due now" becomes one simple
  question: everything scored at or before now. This keeps the
  database out of the timing business.
- **A worker** that takes due jobs off the set and sends them. It
  holds no state of its own, so when load grows you just run more
  workers.
- **Push first, SMS as backup.** Push is free, but it fails quietly
  for plenty of people: notifications off, phone killing the app.
  A salary reminder that never arrives is the product failing at its
  one job, so the order is push, then SMS on the day itself, and
  always a copy inside the app. In the built version the sender is a
  small class that records what it sent; the real provider drops in
  behind the same three lines of interface.

What I left out on purpose: no message bus, no splitting this into
many small services, no Kubernetes. For this size of problem, one
API and some workers is easier to run and much easier to debug. The
first thing I would split out later is the sender, if its failures
ever start affecting the API.

## 5. How the scheduling works

Step by step:

1. Once an hour, the system works out the payments for the next 35
   days and makes one reminder job for each "remind me N days
   before". Each job has an exact time, worked out once: due date,
   minus the days, at the user's reminder time in their timezone.
   Nothing is worked out at send time.
2. Each job also goes into the Redis sorted set, scored by that
   time.
3. Workers take the jobs whose time has come. Before sending, the
   worker checks the job is still waiting in the database. If the
   user marked the payment paid in the meantime, the job was
   cancelled, and nothing is sent. This check is what makes the
   whole thing safe.
4. If a month is short, the date moves to the last day of the
   month. Rent due on the 31st is due on 28 February, or the 29th
   in a leap year. This is in the code and in the tests.
5. A payment still unpaid after its due date becomes "overdue", and
  gets one reminder the next morning. Not one every day. People
  ignore a system that nags.

Why not a timer per user, or one big job that scans everyone every
morning? A million timers is a million things to manage. A daily
scan does a month of work in one burst, and cannot handle "remind
at 9 AM" across timezones without becoming the thing it was trying
to avoid. Making the jobs ahead of time turns timing into a simple
list to work through.

And the reason for the two database rules in section 2: the
hourly run can crash, or run twice, or a worker can die mid-send.
Because a month's payment and a reminder job can each only be
created once, all of that is harmless. The worst case is a job
being looked at twice, and the "still waiting" check stops the
second send.

## 6. What 1 million users actually means

Simple sums:

- 1 million users, about 6 payments each, is 6 million standing
  instructions.
- That is 6 million payments a month, about 200,000 a day.
- At about 4 reminders per payment, that is roughly 800,000
  reminders a day.
- The sorted set only holds the next 35 days of jobs, and jobs
  leave it as they fire. One Redis server holds this easily. If it
  ever did not, the set splits by user without changing the design.

The average is not the problem. The peak is. Most users will pick
9 AM, so much of the day's 800,000 reminders want to go out in the
same hour. Three things keep that under control:

- Each user's reminders are spread a few minutes inside their hour,
  by a fixed amount based on their user id. Same user, same time
  every day, but not everyone at 9:00:00 sharp.
- Workers hold no state, so you run as many as the hour needs.
- Sends are paced to what the push provider allows, and queue up
  instead of being dropped.

The database load is light by comparison. Making jobs is just
adding rows in batches. Reading is always "one user's payments",
which an index answers directly.

## 7. Checks and what happens when things go wrong

Checks when data comes in:

- Amount must be more than zero, and a whole number of paise.
- The due day must be 1 to 31 (short months are handled later, as
  above).
- Salary or bill must match what it is for. A cook is a salary,
  rent is a bill. Mixing them up is refused, with a message listing
  what is allowed.
- Reminder days must be between 0 and 30, with no repeats.
- The timezone must be a real one. A wrong timezone means every
  reminder at the wrong hour, so an unknown one is refused instead
  of quietly guessed.
- Snooze is 1 to 7 days. Unlimited snooze is just not paying, more
  slowly.
- Doing something to a payment in the wrong state gets a clear
  refusal: you cannot skip a month you already paid, or snooze it.

When sending goes wrong:

- **Try again, with growing gaps.** 2 minutes, then 4, then 8, then
  16. After 5 tries the job goes to a "gave up" list (a
  dead-letter queue) where it can be seen and sent again by hand.
  It never just disappears.
- **Never send the same reminder twice.** The job's unique key goes
  with every send, and a job is marked sent exactly once. A
  duplicate reminder is worse than a late one, because it teaches
  people to ignore the app.
- **One bad job never blocks the rest.** Its error is written on
  the job itself and the worker moves on.
- **What I would watch:** how many jobs are waiting, how many gave
  up, and whether the 9 AM hour sent roughly as many as expected.
  A scheduler failing quietly looks exactly like a quiet day, until
  users start complaining. That is the one failure this product
  cannot afford to hide.

## 8. What is built, and what is not

Built and tested (8 tests): adding users and payments with all the
checks above, spotting duplicates, the upcoming list, mark paid,
skip, snooze, pause, short months including leap years, running the
scheduler twice creating nothing new, sending each reminder exactly
once off a real Redis sorted set, retries ending in the gave-up
list, and reminders cancelling themselves when a payment is marked
paid.

Not built, named rather than hidden: login (see section 3), real
push and SMS sending (the sender is a stand-in behind the right
interface), and the API running on PostgreSQL (same tables, SQLite
locally so it runs anywhere). One smaller thing: taking jobs off
the Redis set and marking them taken is two steps in the built
version, with the database check covering the gap. In production
that becomes one atomic step, and I would do it before anything
else on the list.

Run it:

    pip install -r requirements.txt
    uvicorn app.main:app
    ./demo.sh
    python -m pytest
