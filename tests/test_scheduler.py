from datetime import datetime, timezone

from app.db import connect
from app.scheduler import MemorySchedule, Notifier, dispatch, due_date_for, materialise


def seed(conn):
    conn.execute(
        "INSERT INTO users (id, name, email, timezone, reminder_time, created_at) "
        "VALUES (1, 'Asha', 'asha@example.com', 'Asia/Kolkata', '09:00', '2026-01-01')")
    conn.execute(
        "INSERT INTO obligations (id, user_id, kind, category, payee_name, amount_paise, "
        "due_day, reminder_offsets, created_at, updated_at) VALUES "
        "(1, 1, 'SALARY', 'cook', 'Meena', 800000, 5, '[3,1,0]', '2026-01-01', '2026-01-01')")
    conn.commit()


def test_short_months():
    assert due_date_for(2027, 2, 31).day == 28
    assert due_date_for(2028, 2, 31).day == 29  # leap year
    assert due_date_for(2026, 4, 31).day == 30
    assert due_date_for(2026, 4, 5).day == 5


def test_materialise_twice_creates_nothing_new():
    conn = connect()
    seed(conn)
    sched = MemorySchedule()
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    first = materialise(conn, sched, now=now)
    second = materialise(conn, sched, now=now)
    assert first["payments"] >= 1 and first["jobs"] >= 3
    assert second == {"payments": 0, "jobs": 0}


def test_dispatch_sends_each_reminder_once():
    conn = connect()
    seed(conn)
    sched = MemorySchedule()
    dec1 = datetime(2026, 12, 1, tzinfo=timezone.utc)
    materialise(conn, sched, now=dec1)
    notifier = Notifier()
    # Salary is due Dec 5, first reminder is Dec 2. Nothing to send yet.
    assert dispatch(conn, notifier, sched, now=dec1)["sent"] == 0
    dec6 = datetime(2026, 12, 6, tzinfo=timezone.utc)
    assert dispatch(conn, notifier, sched, now=dec6)["sent"] == 3
    assert dispatch(conn, notifier, sched, now=dec6)["sent"] == 0


def test_failed_sends_retry_then_give_up():
    conn = connect()
    seed(conn)
    sched = MemorySchedule()
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    materialise(conn, sched, now=now)
    key = conn.execute("SELECT idempotency_key FROM reminder_jobs LIMIT 1").fetchone()[0]
    bad = Notifier(fail_keys={key})
    # All jobs are due by Dec 6. Each retry is a few minutes later,
    # so step the clock forward 20 minutes at a time.
    from datetime import timedelta
    t = datetime(2026, 12, 6, tzinfo=timezone.utc)
    for i in range(5):
        dispatch(conn, bad, sched, now=t + timedelta(minutes=20 * i))
    status = conn.execute("SELECT status FROM reminder_jobs WHERE idempotency_key = ?",
                          (key,)).fetchone()[0]
    assert status == "DLQ"
