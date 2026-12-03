-- Production schema, same shape as the prototype's SQLite tables.
-- Money is integer paise everywhere, never a float.

CREATE TABLE users (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    phone TEXT,
    timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata',
    reminder_time TIME NOT NULL DEFAULT '09:00',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE obligations (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL CHECK (kind IN ('SALARY', 'BILL')),
    category TEXT NOT NULL,
    payee_name TEXT NOT NULL,
    amount_paise BIGINT NOT NULL CHECK (amount_paise > 0),
    currency TEXT NOT NULL DEFAULT 'INR',
    due_day SMALLINT NOT NULL CHECK (due_day BETWEEN 1 AND 31),
    reminder_offsets JSONB NOT NULL DEFAULT '[7,3,1,0]',
    active BOOLEAN NOT NULL DEFAULT true,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX obligations_user_idx ON obligations (user_id) WHERE active;

CREATE TABLE occurrences (
    id BIGSERIAL PRIMARY KEY,
    obligation_id BIGINT NOT NULL REFERENCES obligations(id),
    period TEXT NOT NULL,
    due_date DATE NOT NULL,
    amount_paise BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'PAID', 'SKIPPED', 'OVERDUE')),
    paid_at TIMESTAMPTZ,
    UNIQUE (obligation_id, period)
);

CREATE TABLE reminder_jobs (
    id BIGSERIAL PRIMARY KEY,
    occurrence_id BIGINT NOT NULL REFERENCES occurrences(id),
    channel TEXT NOT NULL DEFAULT 'PUSH',
    offset_days SMALLINT NOT NULL,
    scheduled_at TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL DEFAULT 'QUEUED'
        CHECK (status IN ('QUEUED', 'SENT', 'FAILED', 'DLQ', 'CANCELLED')),
    attempts SMALLINT NOT NULL DEFAULT 0,
    idempotency_key TEXT NOT NULL UNIQUE,
    last_error TEXT,
    sent_at TIMESTAMPTZ
);
-- The dispatcher scans exactly this index.
CREATE INDEX jobs_due_idx ON reminder_jobs (scheduled_at) WHERE status = 'QUEUED';
