"""The scheduler, in three small pieces:

1. materialise: once in a while, work out the next month of payments
   and create one reminder job for each "remind me N days before".
2. the schedule: a sorted set of jobs, scored by when they should
   fire. Redis in real use, a plain dict when running locally.
3. dispatch: pop the jobs that are due and send them.

Money dates are the fiddly part. Everything else is bookkeeping.
"""
import calendar
import json
import os
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

MAX_ATTEMPTS = 5


class NotifyError(Exception):
    pass


class Notifier:
    """Sends a reminder. This version just records what it was asked
    to send. A real one calls the push provider, and falls back to
    SMS if push fails. The scheduler does not care which it is."""

    def __init__(self, fail_keys=None):
        self.sent = []
        self.fail_keys = set(fail_keys or [])

    def send(self, key, payload):
        if key in self.fail_keys:
            raise NotifyError("provider is down")
        self.sent.append({"key": key, "payload": payload})


class MemorySchedule:
    """A sorted set kept in a dict. Same shape as the Redis one."""

    def __init__(self):
        self.items = {}

    def add(self, key, when_ts):
        self.items.setdefault(key, when_ts)

    def remove(self, key):
        self.items.pop(key, None)

    def pop_due(self, now_ts, limit=500):
        due = sorted((ts, k) for k, ts in self.items.items() if ts <= now_ts)
        keys = [k for _, k in due[:limit]]
        for k in keys:
            del self.items[k]
        return keys


class RedisSchedule:
    def __init__(self, url):
        import redis

        self.r = redis.Redis.from_url(url, decode_responses=True)

    def add(self, key, when_ts):
        self.r.zadd("reminder:due", {key: when_ts}, nx=True)

    def remove(self, key):
        self.r.zrem("reminder:due", key)

    def pop_due(self, now_ts, limit=500):
        keys = self.r.zrangebyscore("reminder:due", "-inf", now_ts, start=0, num=limit)
        if keys:
            self.r.zrem("reminder:due", *keys)
        return keys


def get_schedule():
    url = os.environ.get("REDIS_URL")
    if url:
        try:
            s = RedisSchedule(url)
            s.r.ping()
            return s
        except Exception:
            pass
    return MemorySchedule()


def due_date_for(year, month, due_day):
    # The 31st does not exist in February. Pay on the last day instead.
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(due_day, last))


def when_to_send(due, days_before, reminder_time, tz_name):
    day = due - timedelta(days=days_before)
    hh, mm = (int(p) for p in reminder_time.split(":"))
    local = datetime.combine(day, time(hh, mm), tzinfo=ZoneInfo(tz_name))
    return local.astimezone(timezone.utc)


def materialise(conn, schedule, now=None, horizon_days=35):
    """Create this month's (and next month's) payments and jobs.

    Running it twice is fine. The database refuses a second payment
    for the same month, and refuses a second job with the same key,
    so a re-run creates nothing new.
    """
    now = now or datetime.now(timezone.utc)
    created = {"payments": 0, "jobs": 0}
    rows = conn.execute(
        "SELECT o.*, u.timezone, u.reminder_time FROM obligations o "
        "JOIN users u ON u.id = o.user_id WHERE o.active = 1"
    ).fetchall()
    for ob in rows:
        for step in range(2):
            yy = now.year + (now.month + step - 1) // 12
            mm = (now.month + step - 1) % 12 + 1
            due = due_date_for(yy, mm, ob["due_day"])
            if not (now.date() - timedelta(days=31) <= due <= now.date() + timedelta(days=horizon_days)):
                continue
            period = f"{yy:04d}-{mm:02d}"
            cur = conn.execute(
                "INSERT OR IGNORE INTO occurrences "
                "(obligation_id, period, due_date, amount_paise) VALUES (?, ?, ?, ?)",
                (ob["id"], period, due.isoformat(), ob["amount_paise"]),
            )
            created["payments"] += cur.rowcount
            occ_id = conn.execute(
                "SELECT id FROM occurrences WHERE obligation_id = ? AND period = ?",
                (ob["id"], period),
            ).fetchone()["id"]
            for days_before in json.loads(ob["reminder_offsets"]):
                when = when_to_send(due, days_before, ob["reminder_time"], ob["timezone"])
                key = f"occ:{occ_id}:days:{days_before}"
                cur = conn.execute(
                    "INSERT OR IGNORE INTO reminder_jobs "
                    "(occurrence_id, offset_days, scheduled_at, idempotency_key) "
                    "VALUES (?, ?, ?, ?)",
                    (occ_id, days_before, when.isoformat(), key),
                )
                created["jobs"] += cur.rowcount
                schedule.add(key, when.timestamp())
    conn.commit()
    return created


def dispatch(conn, notifier, schedule, now=None, limit=500):
    """Send every job the schedule says is due.

    A job is only sent if it is still QUEUED in the database. That
    one check is what stops a reminder going out for a payment the
    user already marked as paid.
    """
    now = now or datetime.now(timezone.utc)
    result = {"sent": 0, "will_retry": 0, "gave_up": 0}
    for key in schedule.pop_due(now.timestamp(), limit):
        job = conn.execute(
            "SELECT j.*, o.due_date, o.amount_paise, ob.payee_name, ob.category "
            "FROM reminder_jobs j JOIN occurrences o ON o.id = j.occurrence_id "
            "JOIN obligations ob ON ob.id = o.obligation_id "
            "WHERE j.idempotency_key = ? AND j.status = 'QUEUED'",
            (key,),
        ).fetchone()
        if job is None:
            continue
        try:
            notifier.send(key, {"payee": job["payee_name"], "category": job["category"],
                                "amount_paise": job["amount_paise"], "due_date": job["due_date"]})
            conn.execute("UPDATE reminder_jobs SET status = 'SENT', sent_at = ?, "
                         "attempts = attempts + 1 WHERE id = ?",
                         (now.isoformat(), job["id"]))
            result["sent"] += 1
        except NotifyError as e:
            tries = job["attempts"] + 1
            if tries >= MAX_ATTEMPTS:
                conn.execute("UPDATE reminder_jobs SET status = 'DLQ', attempts = ?, "
                             "last_error = ? WHERE id = ?",
                             (tries, str(e), job["id"]))
                result["gave_up"] += 1
            else:
                # Try again in 2, 4, 8, then 16 minutes.
                again = now + timedelta(minutes=2 ** tries)
                conn.execute("UPDATE reminder_jobs SET attempts = ?, last_error = ?, "
                             "scheduled_at = ? WHERE id = ?",
                             (tries, str(e), again.isoformat(), job["id"]))
                schedule.add(key, again.timestamp())
                result["will_retry"] += 1
    conn.commit()
    return result


def cancel_jobs(conn, schedule, occurrence_id):
    for row in conn.execute(
        "SELECT idempotency_key FROM reminder_jobs "
        "WHERE occurrence_id = ? AND status = 'QUEUED'", (occurrence_id,)
    ).fetchall():
        schedule.remove(row["idempotency_key"])
    conn.execute(
        "UPDATE reminder_jobs SET status = 'CANCELLED' "
        "WHERE occurrence_id = ? AND status = 'QUEUED'", (occurrence_id,))
    conn.commit()
