CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS shops (
    shop_id TEXT PRIMARY KEY,
    shop_name TEXT NOT NULL,
    owner_name TEXT NULL,
    phone TEXT UNIQUE NOT NULL,
    chat_id TEXT UNIQUE NULL,
    address TEXT NULL,
    city TEXT NULL,
    tax_id TEXT NULL,
    currency TEXT NOT NULL,
    credit_limit NUMERIC(12, 2) NOT NULL CHECK (credit_limit >= 0),
    max_order_total NUMERIC(12, 2) NOT NULL CHECK (max_order_total >= 0),
    balance_due NUMERIC(12, 2) NOT NULL DEFAULT 0 CHECK (balance_due >= 0),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    can_order BOOLEAN NOT NULL DEFAULT TRUE,
    notes TEXT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS products (
    sku_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    brand TEXT NOT NULL,
    pack_size TEXT NOT NULL,
    units_per_case INTEGER NOT NULL CHECK (units_per_case > 0),
    unit TEXT NOT NULL,
    price NUMERIC(12, 2) NOT NULL CHECK (price >= 0),
    tax_rate NUMERIC(6, 4) NOT NULL DEFAULT 0 CHECK (tax_rate >= 0 AND tax_rate <= 1),
    stock INTEGER NOT NULL CHECK (stock >= 0),
    max_qty_per_order INTEGER NULL CHECK (max_qty_per_order > 0),
    currency TEXT NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_products_brand ON products (brand);
CREATE INDEX IF NOT EXISTS idx_products_active ON products (is_active);

CREATE TABLE IF NOT EXISTS shop_aliases (
    id BIGSERIAL PRIMARY KEY,
    shop_id TEXT NULL REFERENCES shops (shop_id) ON DELETE CASCADE,
    alias_text TEXT NOT NULL,
    language TEXT NOT NULL,
    sku_id TEXT NOT NULL REFERENCES products (sku_id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_shop_aliases_scope_text_sku
    ON shop_aliases (COALESCE(shop_id, ''), LOWER(BTRIM(alias_text)), sku_id);
CREATE INDEX IF NOT EXISTS idx_shop_aliases_shop_id ON shop_aliases (shop_id);
CREATE INDEX IF NOT EXISTS idx_shop_aliases_sku_id ON shop_aliases (sku_id);

CREATE TABLE IF NOT EXISTS inbound_messages (
    id BIGSERIAL PRIMARY KEY,
    message_id TEXT UNIQUE NOT NULL,
    phone TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    shop_id TEXT NULL REFERENCES shops (shop_id) ON DELETE SET NULL,
    type TEXT NOT NULL,
    text TEXT NULL,
    media_content_type TEXT NULL,
    has_media BOOLEAN NOT NULL DEFAULT FALSE,
    status TEXT NOT NULL CHECK (
        status IN (
            'received',
            'processing',
            'processed',
            'awaiting_reply',
            'queued_for_staff',
            'failed_queued'
        )
    ),
    intent TEXT NULL,
    outcome TEXT NULL,
    error_summary TEXT NULL,
    received_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_inbound_messages_phone_status
    ON inbound_messages (phone, status);

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    shop_id TEXT NOT NULL REFERENCES shops (shop_id),
    source_message_id TEXT NULL REFERENCES inbound_messages (message_id) ON DELETE SET NULL,
    status TEXT NOT NULL CHECK (
        status IN (
            'draft',
            'needs_clarification',
            'awaiting_confirmation',
            'awaiting_staff',
            'confirmed',
            'cancelled',
            'rejected'
        )
    ),
    currency TEXT NOT NULL,
    subtotal NUMERIC(12, 2) NOT NULL CHECK (subtotal >= 0),
    tax_total NUMERIC(12, 2) NOT NULL CHECK (tax_total >= 0),
    grand_total NUMERIC(12, 2) NOT NULL CHECK (grand_total >= 0),
    delivery_date DATE NULL,
    notes TEXT NULL,
    clarify_rounds INTEGER NOT NULL DEFAULT 0 CHECK (clarify_rounds >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_orders_shop_created
    ON orders (shop_id, created_at DESC);

CREATE TABLE IF NOT EXISTS order_lines (
    id BIGSERIAL PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders (order_id) ON DELETE CASCADE,
    line_no INTEGER NOT NULL CHECK (line_no >= 1),
    sku_id TEXT NOT NULL REFERENCES products (sku_id),
    product_name TEXT NOT NULL,
    pack_size TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    unit TEXT NOT NULL,
    unit_price NUMERIC(12, 2) NOT NULL CHECK (unit_price >= 0),
    tax_rate NUMERIC(6, 4) NOT NULL CHECK (tax_rate >= 0 AND tax_rate <= 1),
    line_subtotal NUMERIC(12, 2) NOT NULL CHECK (line_subtotal >= 0),
    line_tax NUMERIC(12, 2) NOT NULL CHECK (line_tax >= 0),
    line_total NUMERIC(12, 2) NOT NULL CHECK (line_total >= 0),
    UNIQUE (order_id, line_no)
);

CREATE INDEX IF NOT EXISTS idx_order_lines_order_id ON order_lines (order_id);

CREATE TABLE IF NOT EXISTS order_events (
    id BIGSERIAL PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders (order_id) ON DELETE CASCADE,
    event_type TEXT NOT NULL,
    actor_type TEXT NOT NULL CHECK (actor_type IN ('system', 'shop', 'staff')),
    actor_id TEXT NOT NULL,
    message_id TEXT NULL,
    details_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_order_events_order_created
    ON order_events (order_id, created_at ASC);

CREATE TABLE IF NOT EXISTS staff_queue (
    id BIGSERIAL PRIMARY KEY,
    message_id TEXT NULL REFERENCES inbound_messages (message_id) ON DELETE SET NULL,
    order_id TEXT NULL REFERENCES orders (order_id) ON DELETE SET NULL,
    shop_id TEXT NULL REFERENCES shops (shop_id) ON DELETE SET NULL,
    phone TEXT NOT NULL,
    chat_id TEXT NULL,
    reason_code TEXT NOT NULL,
    summary TEXT NOT NULL,
    details_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    status TEXT NOT NULL DEFAULT 'open' CHECK (
        status IN ('open', 'in_review', 'resolved', 'rejected')
    ),
    assigned_to TEXT NULL,
    resolution_action TEXT NULL,
    resolution_note TEXT NULL,
    resolved_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_staff_queue_status_created
    ON staff_queue (status, created_at ASC);

CREATE TABLE IF NOT EXISTS shop_threads (
    id BIGSERIAL PRIMARY KEY,
    shop_id TEXT NOT NULL REFERENCES shops (shop_id) ON DELETE CASCADE,
    thread_id TEXT UNIQUE NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (
        status IN ('open', 'awaiting_confirmation', 'awaiting_clarification', 'closed')
    ),
    active_order_id TEXT NULL REFERENCES orders (order_id) ON DELETE SET NULL,
    clarify_rounds INTEGER NOT NULL DEFAULT 0 CHECK (clarify_rounds >= 0),
    opened_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    closed_at TIMESTAMPTZ NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_shop_threads_one_open
    ON shop_threads (shop_id)
    WHERE status <> 'closed';
