"""The API. Plain CRUD for users and their monthly payments, plus
the actions on a single month's payment: paid, skip, snooze."""
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator

from .db import connect
from .scheduler import Notifier, cancel_jobs, dispatch, get_schedule, materialise

app = FastAPI(title="Household reminders", version="1.0")
conn = connect()
notifier = Notifier()
schedule = get_schedule()

SALARY_FOR = {"cook", "cleaner", "driver", "dog_walker"}
BILL_FOR = {"rent", "electricity"}


def err(status, code, message):
    return JSONResponse(status_code=status,
                        content={"error": {"code": code, "message": message}})


def now():
    return datetime.now(timezone.utc).isoformat()


class UserIn(BaseModel):
    name: str
    email: str
    timezone: str = "Asia/Kolkata"
    reminder_time: str = "09:00"

    @field_validator("email")
    @classmethod
    def email_ok(cls, v):
        if "@" not in v:
            raise ValueError("that does not look like an email")
        return v.lower()

    @field_validator("timezone")
    @classmethod
    def tz_ok(cls, v):
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("unknown timezone")
        return v


class ObligationIn(BaseModel):
    user_id: int
    kind: str
    category: str
    payee_name: str
    amount_paise: int
    due_day: int
    reminder_offsets: list[int] = [7, 3, 1, 0]

    @field_validator("kind")
    @classmethod
    def kind_ok(cls, v):
        if v not in ("SALARY", "BILL"):
            raise ValueError("kind is SALARY or BILL")
        return v

    @field_validator("amount_paise")
    @classmethod
    def amount_ok(cls, v):
        if v <= 0:
            raise ValueError("amount must be more than zero")
        return v

    @field_validator("due_day")
    @classmethod
    def due_ok(cls, v):
        if not 1 <= v <= 31:
            raise ValueError("due_day is 1 to 31")
        return v

    @field_validator("reminder_offsets")
    @classmethod
    def offsets_ok(cls, v):
        if not v or len(set(v)) != len(v) or any(not 0 <= o <= 30 for o in v):
            raise ValueError("offsets are whole days between 0 and 30, no repeats")
        return sorted(v, reverse=True)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/v1/users", status_code=201)
def add_user(body: UserIn):
    try:
        cur = conn.execute(
            "INSERT INTO users (name, email, timezone, reminder_time, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (body.name, body.email, body.timezone, body.reminder_time, now()))
        conn.commit()
    except Exception:
        return err(409, "USER_EXISTS", "that email is already registered")
    return {"id": cur.lastrowid, **body.model_dump()}


@app.post("/v1/obligations", status_code=201)
def add_obligation(body: ObligationIn):
    if not conn.execute("SELECT 1 FROM users WHERE id = ?", (body.user_id,)).fetchone():
        return err(404, "USER_NOT_FOUND", "no such user")
    fits = SALARY_FOR if body.kind == "SALARY" else BILL_FOR
    if body.category not in fits and body.category != "other":
        return err(422, "BAD_CATEGORY",
                   f"a {body.kind} can be: {', '.join(sorted(fits))}, or other")
    dup = conn.execute(
        "SELECT 1 FROM obligations WHERE user_id = ? AND category = ? "
        "AND lower(payee_name) = lower(?) AND active = 1",
        (body.user_id, body.category, body.payee_name)).fetchone()
    if dup:
        return err(409, "DUPLICATE", "you already have this payment set up")
    cur = conn.execute(
        "INSERT INTO obligations (user_id, kind, category, payee_name, amount_paise, "
        "due_day, reminder_offsets, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (body.user_id, body.kind, body.category, body.payee_name, body.amount_paise,
         body.due_day, json.dumps(body.reminder_offsets), now(), now()))
    conn.commit()
    return {"id": cur.lastrowid, **body.model_dump()}


@app.get("/v1/obligations")
def list_obligations(user_id: int, limit: int = Query(50, le=100), offset: int = 0):
    rows = conn.execute(
        "SELECT * FROM obligations WHERE user_id = ? ORDER BY id LIMIT ? OFFSET ?",
        (user_id, limit, offset)).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d["reminder_offsets"] = json.loads(d["reminder_offsets"])
        d["active"] = bool(d["active"])
        items.append(d)
    return {"items": items, "count": len(items)}


@app.patch("/v1/obligations/{oid}")
def change_obligation(oid: int, patch: dict):
    if not conn.execute("SELECT 1 FROM obligations WHERE id = ?", (oid,)).fetchone():
        return err(404, "NOT_FOUND", "no such payment")
    can_change = {"amount_paise", "due_day", "reminder_offsets", "payee_name"}
    if set(patch) - can_change:
        return err(422, "BAD_FIELD", f"you can change: {', '.join(sorted(can_change))}")
    if patch.get("amount_paise", 1) <= 0 or not 1 <= patch.get("due_day", 1) <= 31:
        return err(422, "BAD_VALUE", "amount must be positive, due_day 1 to 31")
    for k, v in patch.items():
        conn.execute(f"UPDATE obligations SET {k} = ? WHERE id = ?",
                     (json.dumps(v) if k == "reminder_offsets" else v, oid))
    conn.commit()
    return {"id": oid, "updated": patch}


@app.post("/v1/obligations/{oid}/pause")
def pause_obligation(oid: int):
    cur = conn.execute("UPDATE obligations SET active = 0 WHERE id = ?", (oid,))
    conn.commit()
    if not cur.rowcount:
        return err(404, "NOT_FOUND", "no such payment")
    for occ in conn.execute("SELECT id FROM occurrences WHERE obligation_id = ?", (oid,)).fetchall():
        cancel_jobs(conn, schedule, occ["id"])
    return {"id": oid, "active": False}


@app.delete("/v1/obligations/{oid}")
def remove_obligation(oid: int):
    if not conn.execute("SELECT 1 FROM obligations WHERE id = ?", (oid,)).fetchone():
        return err(404, "NOT_FOUND", "no such payment")
    for occ in conn.execute("SELECT id FROM occurrences WHERE obligation_id = ?", (oid,)).fetchall():
        cancel_jobs(conn, schedule, occ["id"])
    conn.execute("DELETE FROM obligations WHERE id = ?", (oid,))
    conn.commit()
    return {"id": oid, "deleted": True}


@app.get("/v1/users/{user_id}/upcoming")
def upcoming(user_id: int, days: int = Query(7, le=31)):
    rows = conn.execute(
        "SELECT o.id, o.due_date, o.amount_paise, o.status, ob.kind, ob.category, "
        "ob.payee_name FROM occurrences o JOIN obligations ob ON ob.id = o.obligation_id "
        "WHERE ob.user_id = ? AND o.status = 'PENDING' AND o.due_date >= date('now') "
        "AND o.due_date <= date('now', ?) ORDER BY o.due_date",
        (user_id, f"+{days} days")).fetchall()
    return {"items": [dict(r) for r in rows]}


@app.get("/v1/occurrences")
def list_occurrences(user_id: int, status: str | None = None):
    q = ("SELECT o.* FROM occurrences o JOIN obligations ob ON ob.id = o.obligation_id "
         "WHERE ob.user_id = ?")
    args = [user_id]
    if status:
        q += " AND o.status = ?"
        args.append(status)
    rows = conn.execute(q + " ORDER BY o.due_date", args).fetchall()
    return {"items": [dict(r) for r in rows]}


def get_occurrence(oid):
    return conn.execute("SELECT * FROM occurrences WHERE id = ?", (oid,)).fetchone()


@app.post("/v1/occurrences/{oid}/mark-paid")
def mark_paid(oid: int):
    row = get_occurrence(oid)
    if not row:
        return err(404, "NOT_FOUND", "no such payment")
    if row["status"] == "PAID":
        # Tapping "paid" twice is not an error.
        return {"id": oid, "status": "PAID", "already_paid": True}
    if row["status"] == "SKIPPED":
        return err(409, "ALREADY_SKIPPED", "you skipped this month")
    conn.execute("UPDATE occurrences SET status = 'PAID', paid_at = ? WHERE id = ?",
                 (now(), oid))
    conn.commit()
    cancel_jobs(conn, schedule, oid)
    return {"id": oid, "status": "PAID"}


@app.post("/v1/occurrences/{oid}/skip")
def skip(oid: int):
    row = get_occurrence(oid)
    if not row:
        return err(404, "NOT_FOUND", "no such payment")
    if row["status"] == "PAID":
        return err(409, "ALREADY_PAID", "this month is already paid")
    conn.execute("UPDATE occurrences SET status = 'SKIPPED' WHERE id = ?", (oid,))
    conn.commit()
    cancel_jobs(conn, schedule, oid)
    return {"id": oid, "status": "SKIPPED"}


class SnoozeIn(BaseModel):
    days: int = 1

    @field_validator("days")
    @classmethod
    def days_ok(cls, v):
        if not 1 <= v <= 7:
            raise ValueError("snooze is 1 to 7 days")
        return v


@app.post("/v1/occurrences/{oid}/snooze")
def snooze(oid: int, body: SnoozeIn):
    row = get_occurrence(oid)
    if not row:
        return err(404, "NOT_FOUND", "no such payment")
    if row["status"] != "PENDING":
        return err(409, "NOT_PENDING", "only a pending payment can be snoozed")
    jobs = conn.execute(
        "SELECT * FROM reminder_jobs WHERE occurrence_id = ? AND status = 'QUEUED'",
        (oid,)).fetchall()
    for j in jobs:
        when = datetime.fromisoformat(j["scheduled_at"]) + timedelta(days=body.days)
        conn.execute("UPDATE reminder_jobs SET scheduled_at = ? WHERE id = ?",
                     (when.isoformat(), j["id"]))
        schedule.remove(j["idempotency_key"])
        schedule.add(j["idempotency_key"], when.timestamp())
    conn.commit()
    return {"id": oid, "snoozed_days": body.days, "jobs_moved": len(jobs)}


@app.post("/v1/scheduler/materialise")
def run_materialise():
    return materialise(conn, schedule)


@app.post("/v1/scheduler/dispatch")
def run_dispatch():
    return dispatch(conn, notifier, schedule)


@app.get("/v1/reminder-jobs")
def list_jobs(status: str | None = None):
    if status:
        rows = conn.execute("SELECT * FROM reminder_jobs WHERE status = ? "
                            "ORDER BY scheduled_at", (status,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM reminder_jobs ORDER BY scheduled_at").fetchall()
    return {"items": [dict(r) for r in rows]}
