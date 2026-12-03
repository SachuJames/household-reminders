# household-reminders

A small service that reminds you about the payments you make every
month: salary for the cook, the cleaner, the driver and the
dog-walker, and bills like rent and electricity.

You add who gets paid, how much, and on which day of the month.
The service then reminds you before each payment is due, and stops
once you mark it paid.

The design, and how this would work for a million users, is in
[SUBMISSION.md](SUBMISSION.md).

## The whole idea in four lines

- A **payment you owe every month** is stored once. Call it an
  obligation: "Meena, cook, Rs 8,000, on the 5th."
- Every month, that becomes one **payment** for that month, with its
  own status: pending, paid, skipped.
- For each payment, **reminder jobs** are worked out ahead of time
  ("remind 7, 3, 1 and 0 days before, at 9 in the morning").
- The jobs sit in a **sorted set** scored by the time they should
  fire. A worker takes the ones that are due and sends them.

## Files

```
app/main.py       the API
app/db.py         the four tables
app/scheduler.py  making the jobs, and sending the due ones
app/worker.py     runs the scheduler in a loop
tests/            8 tests, all passing
demo.sh           a short demo you can watch end to end
```

Locally the data lives in SQLite, only so there is nothing to set
up. If `REDIS_URL` is set, the sorted set lives in Redis. Without
it, the same sorted set is kept in memory.

## Run it

```bash
pip install -r requirements.txt
uvicorn app.main:app --port 8000
```

In another terminal:

```bash
./demo.sh
```

The demo adds a user, the cook's salary and the rent, works out
this month's reminders, shows what is coming up, then marks one
payment as paid so you can see its reminders cancel themselves.

Tests:

```bash
python -m pytest
```

## The API

```
POST   /v1/users
POST   /v1/obligations                  add a salary or a bill
GET    /v1/obligations?user_id=
PATCH  /v1/obligations/{id}
POST   /v1/obligations/{id}/pause
DELETE /v1/obligations/{id}
GET    /v1/users/{id}/upcoming?days=7   what is due soon
POST   /v1/occurrences/{id}/mark-paid
POST   /v1/occurrences/{id}/skip
POST   /v1/occurrences/{id}/snooze
```

Amounts are stored as paise, so Rs 8,000 is 800000. No floats near
money. Every error comes back the same way:
`{"error": {"code": ..., "message": ...}}`.
