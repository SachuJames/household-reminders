from datetime import datetime, timezone

from app.db import connect
from app.notifier import ConsoleNotifier
from app.scheduler import dispatch_due, due_date_for, materialize


def seed(conn):
    conn.execute(
        "INSERT INTO users (id, name, email, timezone, reminder_time, created_at) "
        "VALUES (1, 'Asha', 'asha@example.com', 'Asia/Kolkata', '09:00', '2026-01-01')")
    conn.execute(
        "INSERT INTO obligations (id, user_id, kind, category, payee_name, amount_paise, "
        "due_day, reminder_offsets, created_at, updated_at) VALUES "
        "(1, 1, 'SALARY', 'cook', 'Meena', 800000, 5, '[3,1,0]', '2026-01-01', '2026-01-01')")
    conn.commit()


def test_due_day_clamps_to_month_end():
    assert due_date_for(2027, 2, 31).day == 28
    assert due_date_for(2028, 2, 31).day == 29  # leap year
    assert due_date_for(2026, 4, 31).day == 30
    assert due_date_for(2026, 4, 5).day == 5


def test_materialize_is_idempotent():
    conn = connect()
    seed(conn)
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    first = materialize(conn, now=now)
    second = materialize(conn, now=now)
    assert first["occurrences"] >= 1 and first["jobs"] >= 3
    assert second == {"occurrences": 0, "jobs": 0}


def test_dispatch_sends_once_and_retries_then_dlq():
    conn = connect()
    seed(conn)
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    materialize(conn, now=now)
    # Force every job due.
    conn.execute("UPDATE reminder_jobs SET scheduled_at = '2026-01-01T00:00:00+00:00'")
    conn.commit()
    notifier = ConsoleNotifier()
    out = dispatch_due(conn, notifier, now=now)
    assert out["sent"] >= 3
    # Second run sends nothing new: no duplicate reminders.
    assert dispatch_due(conn, notifier, now=now)["sent"] == 0

    # A failing provider: retry with backoff, DLQ after 5 attempts.
    conn2 = connect()
    seed(conn2)
    materialize(conn2, now=now)
    key = conn2.execute("SELECT idempotency_key FROM reminder_jobs LIMIT 1").fetchone()[0]
    conn2.execute("UPDATE reminder_jobs SET scheduled_at = '2026-01-01T00:00:00+00:00'")
    conn2.commit()
    bad = ConsoleNotifier(fail_keys={key})
    for i in range(5):
        conn2.execute("UPDATE reminder_jobs SET scheduled_at = '2026-01-01T00:00:00+00:00' "
                      "WHERE idempotency_key = ?", (key,))
        conn2.commit()
        dispatch_due(conn2, bad, now=now)
    status = conn2.execute("SELECT status FROM reminder_jobs WHERE idempotency_key = ?",
                           (key,)).fetchone()[0]
    assert status == "DLQ"
