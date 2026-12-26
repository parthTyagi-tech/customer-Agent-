ALTER TABLE orders
    DROP CONSTRAINT IF EXISTS orders_status_check;

ALTER TABLE orders
    ADD CONSTRAINT orders_status_check CHECK (
        status IN (
            'draft',
            'needs_clarification',
            'awaiting_confirmation',
            'awaiting_staff',
            'confirmed',
            'dispatched',
            'cancelled',
            'rejected'
        )
    );

ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS dispatched_at TIMESTAMPTZ NULL;

ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS dispatched_by TEXT NULL;

CREATE TABLE IF NOT EXISTS case_media (
    id BIGSERIAL PRIMARY KEY,
    message_id TEXT UNIQUE NOT NULL,
    media_content_type TEXT NOT NULL,
    media_bytes BYTEA NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
