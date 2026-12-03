import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    phone TEXT,
    timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata',
    reminder_time TEXT NOT NULL DEFAULT '09:00',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS obligations (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL CHECK (kind IN ('SALARY', 'BILL')),
    category TEXT NOT NULL,
    payee_name TEXT NOT NULL,
    amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
    currency TEXT NOT NULL DEFAULT 'INR',
    due_day INTEGER NOT NULL CHECK (due_day BETWEEN 1 AND 31),
    reminder_offsets TEXT NOT NULL DEFAULT '[7,3,1,0]',
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS occurrences (
    id INTEGER PRIMARY KEY,
    obligation_id INTEGER NOT NULL REFERENCES obligations(id),
    period TEXT NOT NULL,
    due_date TEXT NOT NULL,
    amount_paise INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'PAID', 'SKIPPED', 'OVERDUE')),
    paid_at TEXT,
    UNIQUE (obligation_id, period)
);
CREATE TABLE IF NOT EXISTS reminder_jobs (
    id INTEGER PRIMARY KEY,
    occurrence_id INTEGER NOT NULL REFERENCES occurrences(id),
    channel TEXT NOT NULL DEFAULT 'PUSH',
    offset_days INTEGER NOT NULL,
    scheduled_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'QUEUED'
        CHECK (status IN ('QUEUED', 'SENT', 'FAILED', 'DLQ', 'CANCELLED')),
    attempts INTEGER NOT NULL DEFAULT 0,
    idempotency_key TEXT NOT NULL UNIQUE,
    last_error TEXT,
    sent_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_due ON reminder_jobs (status, scheduled_at);
CREATE INDEX IF NOT EXISTS idx_occ_obligation ON occurrences (obligation_id, period);
"""


def connect(path=":memory:"):
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn
