-- Schema is idempotent and applied at startup (see app/db.py).
-- Money is stored as integer cents, single currency (USD).

-- ============ Shop ============

CREATE TABLE IF NOT EXISTS customers (
    id              text PRIMARY KEY,
    balance_cents   bigint NOT NULL DEFAULT 0,
    created_at      timestamptz NOT NULL DEFAULT now(),
    -- Last line of defence against overdraft: even a buggy code path cannot go negative.
    CONSTRAINT balance_non_negative CHECK (balance_cents >= 0)
);

CREATE TABLE IF NOT EXISTS topups (
    id                   text PRIMARY KEY,
    customer_id          text NOT NULL REFERENCES customers(id),
    amount_cents         bigint NOT NULL CHECK (amount_cents > 0),
    status               text NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed')),
    operator_payment_id  text UNIQUE,
    credited             boolean NOT NULL DEFAULT false,
    credited_via         text CHECK (credited_via IN ('webhook', 'reconciliation')),
    failure_reason       text,
    created_at           timestamptz NOT NULL DEFAULT now(),
    updated_at           timestamptz NOT NULL DEFAULT now(),
    credited_at          timestamptz,
    CONSTRAINT credited_consistent CHECK (
        (credited AND status = 'succeeded' AND credited_via IS NOT NULL AND credited_at IS NOT NULL)
        OR (NOT credited AND credited_via IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS topups_customer_idx ON topups (customer_id, created_at DESC);
-- Added in round 2 (ALTER keeps the idempotent schema working on existing databases).
-- idempotency_key: client-generated per checkout attempt; a retried POST returns the same top-up.
-- order_id: the order the customer intended to pay with this top-up (UI hint only, no FK).
ALTER TABLE topups ADD COLUMN IF NOT EXISTS idempotency_key text;
ALTER TABLE topups ADD COLUMN IF NOT EXISTS order_id text;
CREATE UNIQUE INDEX IF NOT EXISTS topups_idempotency_idx ON topups (customer_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS orders (
    id            text PRIMARY KEY,
    customer_id   text NOT NULL REFERENCES customers(id),
    title         text NOT NULL,
    amount_cents  bigint NOT NULL CHECK (amount_cents > 0),
    status        text NOT NULL CHECK (status IN ('unpaid', 'paid')),
    created_at    timestamptz NOT NULL DEFAULT now(),
    paid_at       timestamptz
);
CREATE INDEX IF NOT EXISTS orders_customer_idx ON orders (customer_id, created_at);

-- Idempotency records for order payments (Idempotency-Key header on /pay). Written in
-- the same transaction as the debit, so a key exists only if the payment committed.
CREATE TABLE IF NOT EXISTS payment_requests (
    customer_id      text NOT NULL REFERENCES customers(id),
    idempotency_key  text NOT NULL,
    order_id         text NOT NULL,
    response         jsonb NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (customer_id, idempotency_key)
);

-- Append-only journal: every balance change has exactly one row here.
CREATE TABLE IF NOT EXISTS ledger_entries (
    id                   bigserial PRIMARY KEY,
    customer_id          text NOT NULL REFERENCES customers(id),
    kind                 text NOT NULL CHECK (kind IN ('topup', 'order_payment')),
    amount_cents         bigint NOT NULL CHECK (amount_cents <> 0),
    balance_after_cents  bigint NOT NULL CHECK (balance_after_cents >= 0),
    ref_id               text NOT NULL,
    source               text NOT NULL CHECK (source IN ('webhook', 'reconciliation', 'order')),
    created_at           timestamptz NOT NULL DEFAULT now(),
    -- Backstop for idempotency: a top-up or an order can hit the balance only once.
    CONSTRAINT ledger_once_per_ref UNIQUE (kind, ref_id)
);
CREATE INDEX IF NOT EXISTS ledger_customer_idx ON ledger_entries (customer_id, id DESC);

-- Raw log of incoming webhooks, kept for debugging and audits.
CREATE TABLE IF NOT EXISTS webhook_events (
    id                   bigserial PRIMARY KEY,
    received_at          timestamptz NOT NULL DEFAULT now(),
    operator_payment_id  text,
    event_type           text,
    signature_valid      boolean NOT NULL,
    result               text NOT NULL,
    body                 text NOT NULL
);

CREATE TABLE IF NOT EXISTS reconciliation_runs (
    id             bigserial PRIMARY KEY,
    trigger        text NOT NULL CHECK (trigger IN ('manual', 'scheduled')),
    started_at     timestamptz NOT NULL DEFAULT now(),
    finished_at    timestamptz,
    status         text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'ok', 'error')),
    from_cursor    bigint NOT NULL,
    to_cursor      bigint,
    checked        integer NOT NULL DEFAULT 0,
    recovered      jsonb NOT NULL DEFAULT '[]'::jsonb,
    marked_failed  jsonb NOT NULL DEFAULT '[]'::jsonb,
    anomalies      jsonb NOT NULL DEFAULT '[]'::jsonb,
    error          text
);

-- Single-row table with the operator feed position already reconciled.
CREATE TABLE IF NOT EXISTS reconciliation_cursor (
    id      smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    cursor  bigint NOT NULL DEFAULT 0
);
INSERT INTO reconciliation_cursor (id, cursor) VALUES (1, 0) ON CONFLICT DO NOTHING;

-- ============ Mock payment operator (separate "system", own tables) ============

CREATE SEQUENCE IF NOT EXISTS op_payment_version_seq;

CREATE TABLE IF NOT EXISTS op_payments (
    id             text PRIMARY KEY,
    merchant_ref   text NOT NULL UNIQUE,   -- shop's top-up id, makes create idempotent
    amount_cents   bigint NOT NULL CHECK (amount_cents > 0),
    status         text NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed')),
    -- Monotonic change counter: the pull API pages by it, so no change is ever skipped.
    version        bigint NOT NULL DEFAULT nextval('op_payment_version_seq'),
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS op_payments_version_idx ON op_payments (version);

CREATE TABLE IF NOT EXISTS op_webhook_deliveries (
    id             bigserial PRIMARY KEY,
    payment_id     text NOT NULL REFERENCES op_payments(id),
    mode           text NOT NULL,
    status         text NOT NULL CHECK (status IN ('scheduled', 'delivered', 'dropped', 'failed')),
    scheduled_for  timestamptz NOT NULL DEFAULT now(),
    attempted_at   timestamptz,
    response_code  integer,
    error          text
);
