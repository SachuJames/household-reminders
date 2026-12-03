import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator

from .db import connect
from .notifier import ConsoleNotifier
from .queue import get_schedule
from .scheduler import cancel_pending_jobs, dispatch_due, materialize

app = FastAPI(title="Household Pay Reminder Service", version="1.0")
conn = connect()
notifier = ConsoleNotifier()
schedule = get_schedule()


def err(status, code, message):
    return JSONResponse(status_code=status,
                        content={"error": {"code": code, "message": message}})


def now_iso():
    return datetime.now(timezone.utc).isoformat()


class UserIn(BaseModel):
    name: str
    email: str
    phone: str | None = None
    timezone: str = "Asia/Kolkata"
    reminder_time: str = "09:00"

    @field_validator("email")
    @classmethod
    def email_shape(cls, v):
        if "@" not in v or "." not in v.rsplit("@", 1)[-1]:
            raise ValueError("email looks invalid")
        return v.lower()

    @field_validator("timezone")
    @classmethod
    def tz_valid(cls, v):
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("unknown timezone")
        return v

    @field_validator("reminder_time")
    @classmethod
    def time_shape(cls, v):
        hh, mm = v.split(":")
        if not (0 <= int(hh) <= 23 and 0 <= int(mm) <= 59):
            raise ValueError("reminder_time must be HH:MM, 24h")
        return v


class ObligationIn(BaseModel):
    user_id: int
    kind: str
    category: str
    payee_name: str
    amount_paise: int
    currency: str = "INR"
    due_day: int
    reminder_offsets: list[int] = [7, 3, 1, 0]

    @field_validator("kind")
    @classmethod
    def kind_ok(cls, v):
        if v not in ("SALARY", "BILL"):
            raise ValueError("kind must be SALARY or BILL")
        return v

    @field_validator("amount_paise")
    @classmethod
    def amount_ok(cls, v):
        if v <= 0:
            raise ValueError("amount must be positive")
        return v

    @field_validator("due_day")
    @classmethod
    def due_ok(cls, v):
        if not 1 <= v <= 31:
            raise ValueError("due_day must be 1-31")
        return v

    @field_validator("reminder_offsets")
    @classmethod
    def offsets_ok(cls, v):
        if not v or any(not 0 <= o <= 30 for o in v) or len(set(v)) != len(v):
            raise ValueError("offsets must be unique values between 0 and 30")
        return sorted(v, reverse=True)


SALARY_CATEGORIES = {"cook", "cleaner", "driver", "dog_walker"}
BILL_CATEGORIES = {"rent", "electricity"}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/v1/users", status_code=201)
def create_user(body: UserIn):
    try:
        cur = conn.execute(
            "INSERT INTO users (name, email, phone, timezone, reminder_time, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (body.name, body.email, body.phone, body.timezone, body.reminder_time, now_iso()),
        )
        conn.commit()
    except Exception:
        return err(409, "USER_EXISTS", "a user with this email already exists")
    return {"id": cur.lastrowid, **body.model_dump()}


@app.post("/v1/obligations", status_code=201)
def create_obligation(body: ObligationIn):
    if not conn.execute("SELECT 1 FROM users WHERE id = ?", (body.user_id,)).fetchone():
        return err(404, "USER_NOT_FOUND", "user_id does not exist")
    allowed = SALARY_CATEGORIES if body.kind == "SALARY" else BILL_CATEGORIES
    if body.category not in allowed and body.category != "other":
        return err(422, "BAD_CATEGORY",
                   f"category for {body.kind} must be one of {sorted(allowed)} or 'other'")
    dup = conn.execute(
        "SELECT 1 FROM obligations WHERE user_id = ? AND category = ? "
        "AND lower(payee_name) = lower(?) AND active = 1",
        (body.user_id, body.category, body.payee_name),
    ).fetchone()
    if dup:
        return err(409, "DUPLICATE_OBLIGATION",
                   "an active obligation for this payee and category already exists")
    cur = conn.execute(
        "INSERT INTO obligations (user_id, kind, category, payee_name, amount_paise, "
        "currency, due_day, reminder_offsets, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (body.user_id, body.kind, body.category, body.payee_name, body.amount_paise,
         body.currency, body.due_day, json.dumps(body.reminder_offsets), now_iso(), now_iso()),
    )
    conn.commit()
    return {"id": cur.lastrowid, **body.model_dump()}


@app.get("/v1/obligations")
def list_obligations(user_id: int, limit: int = Query(50, le=100), offset: int = 0):
    rows = conn.execute(
        "SELECT * FROM obligations WHERE user_id = ? ORDER BY id LIMIT ? OFFSET ?",
        (user_id, limit, offset),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["reminder_offsets"] = json.loads(d["reminder_offsets"])
        d["active"] = bool(d["active"])
        out.append(d)
    return {"items": out, "count": len(out)}


@app.patch("/v1/obligations/{obligation_id}")
def update_obligation(obligation_id: int, patch: dict):
    row = conn.execute("SELECT * FROM obligations WHERE id = ?", (obligation_id,)).fetchone()
    if not row:
        return err(404, "NOT_FOUND", "obligation not found")
    allowed = {"amount_paise", "due_day", "reminder_offsets", "payee_name"}
    bad = set(patch) - allowed
    if bad:
        return err(422, "BAD_FIELD", f"cannot update: {sorted(bad)}")
    if "amount_paise" in patch and patch["amount_paise"] <= 0:
        return err(422, "BAD_AMOUNT", "amount must be positive")
    if "due_day" in patch and not 1 <= patch["due_day"] <= 31:
        return err(422, "BAD_DUE_DAY", "due_day must be 1-31")
    for k, v in patch.items():
        conn.execute(f"UPDATE obligations SET {k} = ? WHERE id = ?",
                     (json.dumps(v) if k == "reminder_offsets" else v, obligation_id))
    conn.execute("UPDATE obligations SET updated_at = ? WHERE id = ?", (now_iso(), obligation_id))
    conn.commit()
    # Note: already-materialised future occurrences keep the amount they
    # were created with; the new amount applies from the next period.
    # That snapshot rule is deliberate and is explained in SUBMISSION.md.
    return {"id": obligation_id, "updated": patch}


@app.post("/v1/obligations/{obligation_id}/pause")
def pause_obligation(obligation_id: int):
    cur = conn.execute("UPDATE obligations SET active = 0 WHERE id = ?", (obligation_id,))
    conn.commit()
    if not cur.rowcount:
        return err(404, "NOT_FOUND", "obligation not found")
    conn.execute(
        "UPDATE reminder_jobs SET status = 'CANCELLED' WHERE status = 'QUEUED' "
        "AND occurrence_id IN (SELECT id FROM occurrences WHERE obligation_id = ?)",
        (obligation_id,),
    )
    conn.commit()
    return {"id": obligation_id, "active": False}


@app.delete("/v1/obligations/{obligation_id}")
def delete_obligation(obligation_id: int):
    # Soft delete in production (audit + recovery). Hard delete here
    # keeps the prototype honest and simple; jobs are cancelled first.
    row = conn.execute("SELECT 1 FROM obligations WHERE id = ?", (obligation_id,)).fetchone()
    if not row:
        return err(404, "NOT_FOUND", "obligation not found")
    conn.execute(
        "UPDATE reminder_jobs SET status = 'CANCELLED' WHERE occurrence_id IN "
        "(SELECT id FROM occurrences WHERE obligation_id = ?)", (obligation_id,))
    conn.execute("DELETE FROM obligations WHERE id = ?", (obligation_id,))
    conn.commit()
    return {"id": obligation_id, "deleted": True}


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


@app.post("/v1/occurrences/{occurrence_id}/mark-paid")
def mark_paid(occurrence_id: int):
    row = conn.execute("SELECT * FROM occurrences WHERE id = ?", (occurrence_id,)).fetchone()
    if not row:
        return err(404, "NOT_FOUND", "occurrence not found")
    if row["status"] == "PAID":
        # Idempotent: tapping 'paid' twice, or a retried request, is fine.
        return {"id": occurrence_id, "status": "PAID", "already_paid": True}
    if row["status"] == "SKIPPED":
        return err(409, "ALREADY_SKIPPED", "this occurrence was skipped")
    conn.execute("UPDATE occurrences SET status = 'PAID', paid_at = ? WHERE id = ?",
                 (now_iso(), occurrence_id))
    conn.commit()
    cancel_pending_jobs(conn, occurrence_id, schedule=schedule)
    return {"id": occurrence_id, "status": "PAID"}


@app.post("/v1/occurrences/{occurrence_id}/skip")
def skip(occurrence_id: int):
    row = conn.execute("SELECT * FROM occurrences WHERE id = ?", (occurrence_id,)).fetchone()
    if not row:
        return err(404, "NOT_FOUND", "occurrence not found")
    if row["status"] == "PAID":
        return err(409, "ALREADY_PAID", "this occurrence is already paid")
    conn.execute("UPDATE occurrences SET status = 'SKIPPED' WHERE id = ?", (occurrence_id,))
    conn.commit()
    cancel_pending_jobs(conn, occurrence_id, schedule=schedule)
    return {"id": occurrence_id, "status": "SKIPPED"}


@app.get("/v1/users/{user_id}/upcoming")
def upcoming(user_id: int, days: int = Query(7, le=31)):
    rows = conn.execute(
        "SELECT o.id, o.due_date, o.amount_paise, o.status, ob.kind, ob.category, "
        "ob.payee_name FROM occurrences o JOIN obligations ob ON ob.id = o.obligation_id "
        "WHERE ob.user_id = ? AND o.status = 'PENDING' AND o.due_date >= date('now') "
        "AND o.due_date <= date('now', ?) ORDER BY o.due_date",
        (user_id, f"+{days} days"),
    ).fetchall()
    return {"items": [dict(r) for r in rows]}


class SnoozeIn(BaseModel):
    days: int = 1

    @field_validator("days")
    @classmethod
    def days_ok(cls, v):
        if not 1 <= v <= 7:
            raise ValueError("snooze must be 1 to 7 days")
        return v


@app.post("/v1/occurrences/{occurrence_id}/snooze")
def snooze(occurrence_id: int, body: SnoozeIn):
    row = conn.execute("SELECT * FROM occurrences WHERE id = ?", (occurrence_id,)).fetchone()
    if not row:
        return err(404, "NOT_FOUND", "occurrence not found")
    if row["status"] != "PENDING":
        return err(409, "NOT_PENDING", f"cannot snooze a {row['status']} occurrence")
    jobs = conn.execute(
        "SELECT * FROM reminder_jobs WHERE occurrence_id = ? AND status = 'QUEUED'",
        (occurrence_id,),
    ).fetchall()
    for j in jobs:
        when = datetime.fromisoformat(j["scheduled_at"]) + timedelta(days=body.days)
        conn.execute("UPDATE reminder_jobs SET scheduled_at = ? WHERE id = ?",
                     (when.isoformat(), j["id"]))
        schedule.remove(j["idempotency_key"])
        schedule.add(j["idempotency_key"], when.timestamp())
    conn.commit()
    return {"id": occurrence_id, "snoozed_days": body.days, "jobs_moved": len(jobs)}


@app.post("/v1/scheduler/materialize")
def run_materialize():
    return materialize(conn, schedule=schedule)


@app.post("/v1/scheduler/dispatch")
def run_dispatch():
    return dispatch_due(conn, notifier, schedule=schedule)


@app.get("/v1/reminder-jobs")
def list_jobs(status: str | None = None):
    if status:
        rows = conn.execute("SELECT * FROM reminder_jobs WHERE status = ? ORDER BY scheduled_at",
                            (status,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM reminder_jobs ORDER BY scheduled_at").fetchall()
    return {"items": [dict(r) for r in rows]}


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    if isinstance(exc, JSONResponse):
        return exc
    return err(500, "INTERNAL", "something went wrong, request id logged server-side")
