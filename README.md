# household-reminders

Reminders for the payments a household makes every month: the cook,
the cleaner, the driver, the dog-walker, rent, electricity. You add
who gets paid, how much, and on which day. The system works out each
month's payment, reminds you before it is due, and stops reminding
once you mark it paid.

Built as a take-home exercise. The design write-up, including how this
works at a million users, is in [SUBMISSION.md](SUBMISSION.md).

## How it is put together

- FastAPI for the API, Pydantic models doing the validation.
- An obligation is the standing instruction ("Meena, cook, Rs 8,000,
  the 5th"). Every month it materialises into an occurrence, which is
  the thing that gets reminded about, marked paid, skipped or snoozed.
- Reminder jobs for the next 35 days are worked out ahead of time and
  put in a Redis sorted set, scored by the time they should fire.
  A worker pops what is due, checks the job is still live, and sends.
- A failed send retries with backoff and lands in a dead-letter queue
  after 5 attempts instead of disappearing.
- Marking an occurrence paid cancels its pending reminders.

The API stores its data in SQLite when run locally, purely so there
is nothing to install. `db/schema.postgres.sql` is the same schema
for Postgres, which is what this would actually run on. If `REDIS_URL`
is set the scheduler uses Redis, otherwise it uses an in-memory sorted
set with the same interface, which is also what the tests use.

## Run it

```bash
pip install -r requirements.txt
uvicorn app.main:app --port 8000
```

Then in another terminal:

```bash
./demo.sh
```

The demo creates a user, adds the cook's salary and the rent,
materialises this month's reminders, shows what is coming up, and
marks one paid so you can see its reminders cancel themselves.

With Docker, `docker compose up` starts the API, a worker, Redis and
Postgres together.

## Tests

```bash
python -m pytest
```

8 tests: CRUD and validation, month-end dates (including Feb 29),
materialising twice creating nothing the second time, dispatch
sending each reminder once, retries ending in the dead-letter queue,
snooze and the upcoming list.

## API, briefly

```
POST   /v1/users
POST   /v1/obligations
GET    /v1/obligations?user_id=
PATCH  /v1/obligations/{id}
POST   /v1/obligations/{id}/pause
DELETE /v1/obligations/{id}
GET    /v1/users/{id}/upcoming?days=7
POST   /v1/occurrences/{id}/mark-paid
POST   /v1/occurrences/{id}/skip
POST   /v1/occurrences/{id}/snooze
```

Amounts are integer paise. Errors all come back as
`{"error": {"code": ..., "message": ...}}`.
