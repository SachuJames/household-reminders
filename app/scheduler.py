import calendar
import json
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from .notifier import NotifyError

MAX_ATTEMPTS = 5


def due_date_for(year, month, due_day):
    # Rent due on the 31st lands on Feb 28/29, not in March.
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(due_day, last))


def scheduled_at_for(due, offset_days, reminder_time, tz_name):
    day = due - timedelta(days=offset_days)
    hh, mm = (int(p) for p in reminder_time.split(":"))
    local = datetime.combine(day, time(hh, mm), tzinfo=ZoneInfo(tz_name))
    return local.astimezone(timezone.utc)


def materialize(conn, now=None, horizon_days=35, schedule=None):
    """Create occurrences + reminder jobs up to horizon_days ahead.

    Safe to re-run: UNIQUE(obligation_id, period) and
    UNIQUE(idempotency_key) mean a second run creates nothing new.
    That matters because in real life scheduler runs do get repeated,
    after a crash, a deploy, or a double trigger.
    """
    now = now or datetime.now(timezone.utc)
    created = {"occurrences": 0, "jobs": 0}
    rows = conn.execute(
        "SELECT o.*, u.timezone, u.reminder_time FROM obligations o "
        "JOIN users u ON u.id = o.user_id WHERE o.active = 1"
    ).fetchall()
    for ob in rows:
        offsets = json.loads(ob["reminder_offsets"])
        y, m = now.year, now.month
        for step in range(2):
            yy, mm = (y + (m + step - 1) // 12, (m + step - 1) % 12 + 1)
            due = due_date_for(yy, mm, ob["due_day"])
            if due < now.date() - timedelta(days=31) or due > now.date() + timedelta(days=horizon_days):
                continue
            period = f"{yy:04d}-{mm:02d}"
            cur = conn.execute(
                "INSERT OR IGNORE INTO occurrences "
                "(obligation_id, period, due_date, amount_paise) VALUES (?, ?, ?, ?)",
                (ob["id"], period, due.isoformat(), ob["amount_paise"]),
            )
            occ_id = conn.execute(
                "SELECT id FROM occurrences WHERE obligation_id = ? AND period = ?",
                (ob["id"], period),
            ).fetchone()["id"]
            if cur.rowcount:
                created["occurrences"] += 1
            for off in offsets:
                when = scheduled_at_for(due, off, ob["reminder_time"], ob["timezone"])
                key = f"occ:{occ_id}:offset:{off}:channel:PUSH"
                cur = conn.execute(
                    "INSERT OR IGNORE INTO reminder_jobs "
                    "(occurrence_id, offset_days, scheduled_at, idempotency_key) "
                    "VALUES (?, ?, ?, ?)",
                    (occ_id, off, when.isoformat(), key),
                )
                created["jobs"] += cur.rowcount
                if schedule is not None:
                    schedule.add(key, when.timestamp())
    conn.commit()
    return created


def _send_one(conn, notifier, job, now, schedule):
    payload = {
        "payee": job["payee_name"], "category": job["category"],
        "amount_paise": job["amount_paise"], "due_date": job["due_date"],
    }
    try:
        notifier.send(job["idempotency_key"], payload)
        conn.execute(
            "UPDATE reminder_jobs SET status = 'SENT', sent_at = ?, attempts = attempts + 1 WHERE id = ?",
            (now.isoformat(), job["id"]),
        )
        return "sent"
    except NotifyError as e:
        attempts = job["attempts"] + 1
        if attempts >= MAX_ATTEMPTS:
            conn.execute(
                "UPDATE reminder_jobs SET status = 'DLQ', attempts = ?, last_error = ? WHERE id = ?",
                (attempts, str(e), job["id"]),
            )
            return "dlq"
        # Backoff: 2, 4, 8, 16 minutes, plus jitter in production so a
        # provider outage does not bring every retry back at once.
        retry_at = now + timedelta(minutes=2 ** attempts)
        conn.execute(
            "UPDATE reminder_jobs SET attempts = ?, last_error = ?, scheduled_at = ? WHERE id = ?",
            (attempts, str(e), retry_at.isoformat(), job["id"]),
        )
        if schedule is not None:
            schedule.add(job["idempotency_key"], retry_at.timestamp())
        return "retried"


def dispatch_due(conn, notifier, now=None, limit=500, schedule=None):
    """Fire the jobs that are due.

    With a schedule attached, the sorted set decides what is due and
    this only loads those jobs. The status check before sending is the
    guard against a stale entry in the set, for example a job that was
    cancelled after it was queued.
    """
    now = now or datetime.now(timezone.utc)
    result = {"sent": 0, "retried": 0, "dlq": 0}
    if schedule is not None:
        keys = schedule.pop_due(now.timestamp(), limit)
        for key in keys:
            job = conn.execute(
                "SELECT j.*, o.due_date, o.amount_paise, ob.payee_name, ob.category "
                "FROM reminder_jobs j JOIN occurrences o ON o.id = j.occurrence_id "
                "JOIN obligations ob ON ob.id = o.obligation_id "
                "WHERE j.idempotency_key = ? AND j.status = 'QUEUED'",
                (key,),
            ).fetchone()
            if job is None:
                continue
            result[_send_one(conn, notifier, job, now, schedule)] += 1
        conn.commit()
        return result
    due = conn.execute(
        "SELECT j.*, o.due_date, o.amount_paise, ob.payee_name, ob.category "
        "FROM reminder_jobs j JOIN occurrences o ON o.id = j.occurrence_id "
        "JOIN obligations ob ON ob.id = o.obligation_id "
        "WHERE j.status = 'QUEUED' AND j.scheduled_at <= ? "
        "ORDER BY j.scheduled_at LIMIT ?",
        (now.isoformat(), limit),
    ).fetchall()
    for job in due:
        result[_send_one(conn, notifier, job, now, None)] += 1
    conn.commit()
    return result


def cancel_pending_jobs(conn, occurrence_id, schedule=None):
    if schedule is not None:
        for row in conn.execute(
            "SELECT idempotency_key FROM reminder_jobs "
            "WHERE occurrence_id = ? AND status = 'QUEUED'", (occurrence_id,)
        ).fetchall():
            schedule.remove(row["idempotency_key"])
    conn.execute(
        "UPDATE reminder_jobs SET status = 'CANCELLED' "
        "WHERE occurrence_id = ? AND status = 'QUEUED'",
        (occurrence_id,),
    )
    conn.commit()
