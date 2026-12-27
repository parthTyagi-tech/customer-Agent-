from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

_MONEY_QUANT = Decimal("0.01")


def _q2(value: Decimal) -> Decimal:
    return value.quantize(_MONEY_QUANT, rounding=ROUND_HALF_UP)


class InsufficientStockError(Exception):
    """Raised when committing an order would drive product stock below zero."""

    def __init__(self, sku_id: str, requested: int, available: int) -> None:
        super().__init__(
            f"Insufficient stock for {sku_id}: requested {requested}, available {available}"
        )
        self.sku_id = sku_id
        self.requested = requested
        self.available = available


class OrderNotFoundError(LookupError):
    """Raised when an expected order does not exist."""


# ---------------------------------------------------------------------------
# Shops
# ---------------------------------------------------------------------------


async def get_shop_by_phone(
    conn: psycopg.AsyncConnection,
    phone: str,
) -> dict[str, Any] | None:
    cur = await conn.execute(
        "SELECT * FROM shops WHERE phone = %s",
        (phone,),
    )
    return await cur.fetchone()


async def get_shop_by_id(
    conn: psycopg.AsyncConnection,
    shop_id: str,
) -> dict[str, Any] | None:
    cur = await conn.execute(
        "SELECT * FROM shops WHERE shop_id = %s",
        (shop_id,),
    )
    return await cur.fetchone()


async def upsert_shop(
    conn: psycopg.AsyncConnection,
    shop: dict[str, Any],
) -> dict[str, Any]:
    cur = await conn.execute(
        """
        INSERT INTO shops (
            shop_id, shop_name, owner_name, phone, chat_id, address, city, tax_id,
            currency, credit_limit, max_order_total, balance_due,
            is_active, can_order, notes
        )
        VALUES (
            %(shop_id)s, %(shop_name)s, %(owner_name)s, %(phone)s, %(chat_id)s,
            %(address)s, %(city)s, %(tax_id)s, %(currency)s, %(credit_limit)s,
            %(max_order_total)s, %(balance_due)s, %(is_active)s, %(can_order)s, %(notes)s
        )
        ON CONFLICT (shop_id) DO UPDATE SET
            shop_name = EXCLUDED.shop_name,
            owner_name = EXCLUDED.owner_name,
            phone = EXCLUDED.phone,
            chat_id = EXCLUDED.chat_id,
            address = EXCLUDED.address,
            city = EXCLUDED.city,
            tax_id = EXCLUDED.tax_id,
            currency = EXCLUDED.currency,
            credit_limit = EXCLUDED.credit_limit,
            max_order_total = EXCLUDED.max_order_total,
            balance_due = EXCLUDED.balance_due,
            is_active = EXCLUDED.is_active,
            can_order = EXCLUDED.can_order,
            notes = EXCLUDED.notes,
            updated_at = NOW()
        RETURNING *
        """,
        {
            "shop_id": shop["shop_id"],
            "shop_name": shop["shop_name"],
            "owner_name": shop.get("owner_name"),
            "phone": shop["phone"],
            "chat_id": shop.get("chat_id"),
            "address": shop.get("address"),
            "city": shop.get("city"),
            "tax_id": shop.get("tax_id"),
            "currency": shop["currency"],
            "credit_limit": Decimal(str(shop["credit_limit"])),
            "max_order_total": Decimal(str(shop["max_order_total"])),
            "balance_due": Decimal(str(shop.get("balance_due", "0.00"))),
            "is_active": bool(shop.get("is_active", True)),
            "can_order": bool(shop.get("can_order", True)),
            "notes": shop.get("notes"),
        },
    )
    row = await cur.fetchone()
    assert row is not None
    return row


# ---------------------------------------------------------------------------
# Products
# ---------------------------------------------------------------------------


async def list_products(
    conn: psycopg.AsyncConnection,
    *,
    active_only: bool = True,
) -> list[dict[str, Any]]:
    if active_only:
        cur = await conn.execute(
            "SELECT * FROM products WHERE is_active = TRUE ORDER BY sku_id ASC"
        )
    else:
        cur = await conn.execute("SELECT * FROM products ORDER BY sku_id ASC")
    return await cur.fetchall()


async def get_product_by_sku(
    conn: psycopg.AsyncConnection,
    sku_id: str,
) -> dict[str, Any] | None:
    cur = await conn.execute(
        "SELECT * FROM products WHERE sku_id = %s",
        (sku_id,),
    )
    return await cur.fetchone()


async def get_products_by_skus(
    conn: psycopg.AsyncConnection,
    sku_ids: list[str],
) -> dict[str, dict[str, Any]]:
    if not sku_ids:
        return {}
    cur = await conn.execute(
        "SELECT * FROM products WHERE sku_id = ANY(%s)",
        (sku_ids,),
    )
    rows = await cur.fetchall()
    return {row["sku_id"]: row for row in rows}


# ---------------------------------------------------------------------------
# Shop aliases
# ---------------------------------------------------------------------------


async def list_aliases_for_shop(
    conn: psycopg.AsyncConnection,
    shop_id: str | None,
) -> list[dict[str, Any]]:
    if shop_id is None:
        cur = await conn.execute(
            """
            SELECT * FROM shop_aliases
            WHERE shop_id IS NULL
            ORDER BY LOWER(alias_text) ASC, sku_id ASC
            """
        )
    else:
        cur = await conn.execute(
            """
            SELECT * FROM shop_aliases
            WHERE shop_id = %s OR shop_id IS NULL
            ORDER BY (shop_id IS NULL) ASC, LOWER(alias_text) ASC, sku_id ASC
            """,
            (shop_id,),
        )
    return await cur.fetchall()


async def add_shop_alias(
    conn: psycopg.AsyncConnection,
    *,
    shop_id: str | None,
    alias_text: str,
    language: str,
    sku_id: str,
) -> dict[str, Any] | None:
    cur = await conn.execute(
        """
        INSERT INTO shop_aliases (shop_id, alias_text, language, sku_id)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (COALESCE(shop_id, ''), LOWER(BTRIM(alias_text)), sku_id) DO NOTHING
        RETURNING *
        """,
        (shop_id, alias_text.strip(), language.strip(), sku_id),
    )
    return await cur.fetchone()


# ---------------------------------------------------------------------------
# Inbound messages (deterministic deduplication)
# ---------------------------------------------------------------------------


async def record_inbound_message(
    conn: psycopg.AsyncConnection,
    *,
    message_id: str,
    phone: str,
    chat_id: str,
    message_type: str,
    received_at: datetime,
    shop_id: str | None = None,
    text: str | None = None,
    media_content_type: str | None = None,
    has_media: bool = False,
    status: str = "received",
) -> tuple[dict[str, Any], bool]:
    """Insert an inbound message idempotently by unique message_id.

    Returns (row, inserted). If inserted is False, the message is a duplicate.
    """
    cur = await conn.execute(
        """
        INSERT INTO inbound_messages (
            message_id, phone, chat_id, shop_id, type, text,
            media_content_type, has_media, status, received_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (message_id) DO NOTHING
        RETURNING *
        """,
        (
            message_id,
            phone,
            chat_id,
            shop_id,
            message_type,
            text,
            media_content_type,
            has_media,
            status,
            received_at,
        ),
    )
    inserted_row = await cur.fetchone()
    if inserted_row is not None:
        return inserted_row, True

    existing = await get_inbound_message(conn, message_id)
    assert existing is not None
    return existing, False


async def get_inbound_message(
    conn: psycopg.AsyncConnection,
    message_id: str,
) -> dict[str, Any] | None:
    cur = await conn.execute(
        "SELECT * FROM inbound_messages WHERE message_id = %s",
        (message_id,),
    )
    return await cur.fetchone()


async def update_inbound_message_status(
    conn: psycopg.AsyncConnection,
    message_id: str,
    *,
    status: str,
    intent: str | None = None,
    outcome: str | None = None,
    error_summary: str | None = None,
    shop_id: str | None = None,
) -> dict[str, Any] | None:
    cur = await conn.execute(
        """
        UPDATE inbound_messages
        SET status = %s,
            intent = COALESCE(%s, intent),
            outcome = COALESCE(%s, outcome),
            error_summary = COALESCE(%s, error_summary),
            shop_id = COALESCE(%s, shop_id),
            updated_at = NOW()
        WHERE message_id = %s
        RETURNING *
        """,
        (status, intent, outcome, error_summary, shop_id, message_id),
    )
    return await cur.fetchone()


# ---------------------------------------------------------------------------
# Orders, order_lines, and order_events (audit trail)
# ---------------------------------------------------------------------------


async def create_order_with_lines(
    conn: psycopg.AsyncConnection,
    *,
    order_id: str,
    shop_id: str,
    source_message_id: str | None,
    status: str,
    currency: str,
    subtotal: Decimal,
    tax_total: Decimal,
    grand_total: Decimal,
    lines: list[dict[str, Any]],
    delivery_date: date | None = None,
    notes: str | None = None,
    clarify_rounds: int = 0,
    actor_type: str = "system",
    actor_id: str = "order_desk",
    initial_event_type: str = "order_created",
    event_details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cur = await conn.execute(
        """
        INSERT INTO orders (
            order_id, shop_id, source_message_id, status, currency,
            subtotal, tax_total, grand_total, delivery_date, notes, clarify_rounds
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING *
        """,
        (
            order_id,
            shop_id,
            source_message_id,
            status,
            currency,
            subtotal,
            tax_total,
            grand_total,
            delivery_date,
            notes,
            clarify_rounds,
        ),
    )
    order_row = await cur.fetchone()
    assert order_row is not None

    for idx, line in enumerate(lines, start=1):
        await conn.execute(
            """
            INSERT INTO order_lines (
                order_id, line_no, sku_id, product_name, pack_size, quantity,
                unit, unit_price, tax_rate, line_subtotal, line_tax, line_total
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                order_id,
                idx,
                line["sku_id"],
                line["product_name"],
                line["pack_size"],
                line["quantity"],
                line["unit"],
                line["unit_price"],
                line["tax_rate"],
                line["line_subtotal"],
                line["line_tax"],
                line["line_total"],
            ),
        )

    await append_order_event(
        conn,
        order_id=order_id,
        event_type=initial_event_type,
        actor_type=actor_type,
        actor_id=actor_id,
        message_id=source_message_id,
        details=event_details or {"status": status, "line_count": len(lines)},
    )
    return order_row


async def get_order_with_lines(
    conn: psycopg.AsyncConnection,
    order_id: str,
) -> dict[str, Any] | None:
    cur = await conn.execute("SELECT * FROM orders WHERE order_id = %s", (order_id,))
    order = await cur.fetchone()
    if order is None:
        return None

    lines_cur = await conn.execute(
        "SELECT * FROM order_lines WHERE order_id = %s ORDER BY line_no ASC",
        (order_id,),
    )
    events_cur = await conn.execute(
        "SELECT * FROM order_events WHERE order_id = %s ORDER BY created_at ASC, id ASC",
        (order_id,),
    )
    order["lines"] = await lines_cur.fetchall()
    order["events"] = await events_cur.fetchall()
    return order


async def list_recent_orders_for_shop(
    conn: psycopg.AsyncConnection,
    shop_id: str,
    *,
    limit: int,
) -> list[dict[str, Any]]:
    cur = await conn.execute(
        """
        SELECT * FROM orders
        WHERE shop_id = %s
        ORDER BY created_at DESC, order_id DESC
        LIMIT %s
        """,
        (shop_id, limit),
    )
    orders = await cur.fetchall()
    for order in orders:
        lines_cur = await conn.execute(
            """
            SELECT sku_id, product_name, pack_size, quantity, unit
            FROM order_lines
            WHERE order_id = %s
            ORDER BY line_no ASC
            """,
            (order["order_id"],),
        )
        order["lines"] = await lines_cur.fetchall()
    return orders


async def append_order_event(
    conn: psycopg.AsyncConnection,
    *,
    order_id: str,
    event_type: str,
    actor_type: str,
    actor_id: str,
    message_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cur = await conn.execute(
        """
        INSERT INTO order_events (
            order_id, event_type, actor_type, actor_id, message_id, details_json
        )
        VALUES (%s, %s, %s, %s, %s, %s)
        RETURNING *
        """,
        (order_id, event_type, actor_type, actor_id, message_id, Jsonb(details or {})),
    )
    row = await cur.fetchone()
    assert row is not None
    return row


async def commit_order_and_decrement_stock(
    conn: psycopg.AsyncConnection,
    order_id: str,
    *,
    actor_type: str,
    actor_id: str,
    message_id: str | None = None,
) -> dict[str, Any]:
    """Atomically lock product rows, verify stock, decrement stock, and confirm order.

    Must run inside a transaction (uses a nested savepoint if already inside one).
    """
    async with conn.transaction():
        cur = await conn.execute(
            "SELECT * FROM orders WHERE order_id = %s FOR UPDATE",
            (order_id,),
        )
        order = await cur.fetchone()
        if order is None:
            raise OrderNotFoundError(f"Order {order_id} not found")

        lines_cur = await conn.execute(
            """
            SELECT sku_id, SUM(quantity) AS qty
            FROM order_lines
            WHERE order_id = %s
            GROUP BY sku_id
            ORDER BY sku_id ASC
            """,
            (order_id,),
        )
        demand_rows = await lines_cur.fetchall()
        sku_ids = [row["sku_id"] for row in demand_rows]

        locked_cur = await conn.execute(
            """
            SELECT sku_id, stock, is_active
            FROM products
            WHERE sku_id = ANY(%s)
            ORDER BY sku_id ASC
            FOR UPDATE
            """,
            (sku_ids,),
        )
        locked = {row["sku_id"]: row for row in await locked_cur.fetchall()}

        for demand in demand_rows:
            sku_id = demand["sku_id"]
            requested = int(demand["qty"])
            product = locked.get(sku_id)
            available = int(product["stock"]) if product and product["is_active"] else 0
            if available < requested:
                raise InsufficientStockError(sku_id=sku_id, requested=requested, available=available)

        for demand in demand_rows:
            await conn.execute(
                """
                UPDATE products
                SET stock = stock - %s,
                    updated_at = NOW()
                WHERE sku_id = %s
                """,
                (int(demand["qty"]), demand["sku_id"]),
            )

        updated_cur = await conn.execute(
            """
            UPDATE orders
            SET status = 'confirmed',
                updated_at = NOW()
            WHERE order_id = %s
            RETURNING *
            """,
            (order_id,),
        )
        updated_order = await updated_cur.fetchone()
        assert updated_order is not None

        await append_order_event(
            conn,
            order_id=order_id,
            event_type="order_confirmed",
            actor_type=actor_type,
            actor_id=actor_id,
            message_id=message_id,
            details={"items": [{"sku_id": r["sku_id"], "qty": int(r["qty"])} for r in demand_rows]},
        )
        return updated_order


# ---------------------------------------------------------------------------
# Staff queue
# ---------------------------------------------------------------------------


async def enqueue_staff_item(
    conn: psycopg.AsyncConnection,
    *,
    phone: str,
    reason_code: str,
    summary: str,
    message_id: str | None = None,
    order_id: str | None = None,
    shop_id: str | None = None,
    chat_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cur = await conn.execute(
        """
        INSERT INTO staff_queue (
            message_id, order_id, shop_id, phone, chat_id,
            reason_code, summary, details_json
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING *
        """,
        (
            message_id,
            order_id,
            shop_id,
            phone,
            chat_id,
            reason_code,
            summary,
            Jsonb(details or {}),
        ),
    )
    row = await cur.fetchone()
    assert row is not None
    return row


async def get_staff_queue_item(
    conn: psycopg.AsyncConnection,
    item_id: int,
) -> dict[str, Any] | None:
    cur = await conn.execute("SELECT * FROM staff_queue WHERE id = %s", (item_id,))
    return await cur.fetchone()


async def list_staff_queue(
    conn: psycopg.AsyncConnection,
    *,
    status: str | None = "open",
    limit: int = 50,
) -> list[dict[str, Any]]:
    if status is None:
        cur = await conn.execute(
            "SELECT * FROM staff_queue ORDER BY created_at DESC, id DESC LIMIT %s",
            (limit,),
        )
    else:
        cur = await conn.execute(
            """
            SELECT * FROM staff_queue
            WHERE status = %s
            ORDER BY created_at ASC, id ASC
            LIMIT %s
            """,
            (status, limit),
        )
    return await cur.fetchall()


async def resolve_staff_queue_item(
    conn: psycopg.AsyncConnection,
    item_id: int,
    *,
    status: str,
    assigned_to: str,
    resolution_action: str,
    resolution_note: str | None = None,
) -> dict[str, Any] | None:
    cur = await conn.execute(
        """
        UPDATE staff_queue
        SET status = %s,
            assigned_to = %s,
            resolution_action = %s,
            resolution_note = %s,
            resolved_at = NOW(),
            updated_at = NOW()
        WHERE id = %s
        RETURNING *
        """,
        (status, assigned_to, resolution_action, resolution_note, item_id),
    )
    return await cur.fetchone()


async def dismiss_open_errors(
    conn: psycopg.AsyncConnection,
    *,
    assigned_to: str,
) -> int:
    """Resolve all open/in_review unhandled_error rows without touching order threads."""
    cur = await conn.execute(
        """
        UPDATE staff_queue
        SET status = 'resolved',
            assigned_to = %s,
            resolution_action = 'dismissed_error',
            resolution_note = 'Bulk-dismissed from staff dashboard',
            resolved_at = NOW(),
            updated_at = NOW()
        WHERE status IN ('open', 'in_review')
          AND reason_code = 'unhandled_error'
        """,
        (assigned_to,),
    )
    return cur.rowcount or 0


# ---------------------------------------------------------------------------
# Shop threads (one open LangGraph thread per shop)
# ---------------------------------------------------------------------------


async def get_open_thread_for_shop(
    conn: psycopg.AsyncConnection,
    shop_id: str,
) -> dict[str, Any] | None:
    cur = await conn.execute(
        """
        SELECT * FROM shop_threads
        WHERE shop_id = %s AND status <> 'closed'
        """,
        (shop_id,),
    )
    return await cur.fetchone()


async def open_shop_thread(
    conn: psycopg.AsyncConnection,
    *,
    shop_id: str,
    thread_id: str,
    status: str = "open",
    active_order_id: str | None = None,
) -> dict[str, Any]:
    cur = await conn.execute(
        """
        INSERT INTO shop_threads (shop_id, thread_id, status, active_order_id)
        VALUES (%s, %s, %s, %s)
        RETURNING *
        """,
        (shop_id, thread_id, status, active_order_id),
    )
    row = await cur.fetchone()
    assert row is not None
    return row


async def update_shop_thread_status(
    conn: psycopg.AsyncConnection,
    thread_id: str,
    *,
    status: str,
    active_order_id: str | None = None,
    clarify_rounds: int | None = None,
) -> dict[str, Any] | None:
    cur = await conn.execute(
        """
        UPDATE shop_threads
        SET status = %s,
            active_order_id = COALESCE(%s, active_order_id),
            clarify_rounds = COALESCE(%s, clarify_rounds),
            updated_at = NOW(),
            closed_at = CASE WHEN %s = 'closed' THEN NOW() ELSE closed_at END
        WHERE thread_id = %s
        RETURNING *
        """,
        (status, active_order_id, clarify_rounds, status, thread_id),
    )
    return await cur.fetchone()


async def close_shop_thread(
    conn: psycopg.AsyncConnection,
    thread_id: str,
) -> dict[str, Any] | None:
    return await update_shop_thread_status(conn, thread_id, status="closed")


# ---------------------------------------------------------------------------
# Order desk graph helpers (usual qty, idempotent save, cancel)
# ---------------------------------------------------------------------------


async def get_usual_qty_by_sku(
    conn: psycopg.AsyncConnection,
    shop_id: str,
) -> dict[str, Decimal]:
    """Return average quantity per SKU across this shop's confirmed orders."""
    cur = await conn.execute(
        """
        SELECT ol.sku_id, AVG(ol.quantity) AS avg_qty
        FROM order_lines ol
        JOIN orders o ON o.order_id = ol.order_id
        WHERE o.shop_id = %s AND o.status = 'confirmed'
        GROUP BY ol.sku_id
        """,
        (shop_id,),
    )
    rows = await cur.fetchall()
    return {row["sku_id"]: Decimal(str(row["avg_qty"])) for row in rows}


async def save_confirmed_order_idempotent(
    conn: psycopg.AsyncConnection,
    *,
    draft_id: str,
    shop_id: str,
    source_message_id: str | None,
    lines: list[dict[str, Any]],
    delivery_date: date | None,
    notes: str | None,
    actor_id: str,
    thread_id: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Idempotently confirm an order keyed by draft_id, reserving stock atomically.

    Returns (order_row, created). If draft_id was already confirmed, returns the
    existing order without decrementing stock a second time.
    """
    async with conn.transaction():
        existing_cur = await conn.execute(
            "SELECT * FROM orders WHERE order_id = %s FOR UPDATE",
            (draft_id,),
        )
        existing = await existing_cur.fetchone()
        if existing is not None and existing["status"] == "confirmed":
            return existing, False

        # Aggregate requested quantity per SKU deterministically.
        demand_by_sku: dict[str, int] = {}
        for line in lines:
            sku_id = str(line["sku_id"])
            qty = int(line["quantity"])
            if qty <= 0:
                raise ValueError(f"Invalid quantity {qty} for {sku_id}")
            demand_by_sku[sku_id] = demand_by_sku.get(sku_id, 0) + qty

        ordered_skus = sorted(demand_by_sku.keys())
        locked_cur = await conn.execute(
            """
            SELECT sku_id, name, pack_size, unit, price, tax_rate, currency, stock, is_active
            FROM products
            WHERE sku_id = ANY(%s)
            ORDER BY sku_id ASC
            FOR UPDATE
            """,
            (ordered_skus,),
        )
        locked = {row["sku_id"]: row for row in await locked_cur.fetchall()}

        for sku_id in ordered_skus:
            requested = demand_by_sku[sku_id]
            product = locked.get(sku_id)
            available = int(product["stock"]) if product and product["is_active"] else 0
            if available < requested:
                raise InsufficientStockError(
                    sku_id=sku_id,
                    requested=requested,
                    available=available,
                )

        # Recompute totals strictly from locked DB prices (never trust caller/LLM prices).
        priced_lines: list[dict[str, Any]] = []
        subtotal = Decimal("0.00")
        tax_total = Decimal("0.00")
        currency = locked[ordered_skus[0]]["currency"] if ordered_skus else ""

        for sku_id in ordered_skus:
            product = locked[sku_id]
            qty = demand_by_sku[sku_id]
            unit_price = Decimal(str(product["price"]))
            tax_rate = Decimal(str(product["tax_rate"]))
            line_subtotal = _q2(unit_price * qty)
            line_tax = _q2(line_subtotal * tax_rate)
            line_total = _q2(line_subtotal + line_tax)
            subtotal += line_subtotal
            tax_total += line_tax
            priced_lines.append(
                {
                    "sku_id": sku_id,
                    "product_name": product["name"],
                    "pack_size": product["pack_size"],
                    "quantity": qty,
                    "unit": product["unit"],
                    "unit_price": unit_price,
                    "tax_rate": tax_rate,
                    "line_subtotal": line_subtotal,
                    "line_tax": line_tax,
                    "line_total": line_total,
                }
            )

        subtotal = _q2(subtotal)
        tax_total = _q2(tax_total)
        grand_total = _q2(subtotal + tax_total)

        for sku_id in ordered_skus:
            await conn.execute(
                """
                UPDATE products
                SET stock = stock - %s,
                    updated_at = NOW()
                WHERE sku_id = %s
                """,
                (demand_by_sku[sku_id], sku_id),
            )

        if existing is None:
            order_cur = await conn.execute(
                """
                INSERT INTO orders (
                    order_id, shop_id, source_message_id, status, currency,
                    subtotal, tax_total, grand_total, delivery_date, notes
                )
                VALUES (%s, %s, %s, 'confirmed', %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    draft_id,
                    shop_id,
                    source_message_id,
                    currency,
                    subtotal,
                    tax_total,
                    grand_total,
                    delivery_date,
                    notes,
                ),
            )
        else:
            await conn.execute("DELETE FROM order_lines WHERE order_id = %s", (draft_id,))
            order_cur = await conn.execute(
                """
                UPDATE orders
                SET status = 'confirmed',
                    currency = %s,
                    subtotal = %s,
                    tax_total = %s,
                    grand_total = %s,
                    delivery_date = %s,
                    notes = %s,
                    updated_at = NOW()
                WHERE order_id = %s
                RETURNING *
                """,
                (currency, subtotal, tax_total, grand_total, delivery_date, notes, draft_id),
            )

        order_row = await order_cur.fetchone()
        assert order_row is not None

        for idx, line in enumerate(priced_lines, start=1):
            await conn.execute(
                """
                INSERT INTO order_lines (
                    order_id, line_no, sku_id, product_name, pack_size, quantity,
                    unit, unit_price, tax_rate, line_subtotal, line_tax, line_total
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    draft_id,
                    idx,
                    line["sku_id"],
                    line["product_name"],
                    line["pack_size"],
                    line["quantity"],
                    line["unit"],
                    line["unit_price"],
                    line["tax_rate"],
                    line["line_subtotal"],
                    line["line_tax"],
                    line["line_total"],
                ),
            )

        await append_order_event(
            conn,
            order_id=draft_id,
            event_type="order_confirmed",
            actor_type="shop",
            actor_id=actor_id,
            message_id=source_message_id,
            details={"grand_total": str(grand_total), "line_count": len(priced_lines)},
        )

        if thread_id is not None:
            await update_shop_thread_status(
                conn,
                thread_id,
                status="closed",
                active_order_id=draft_id,
            )

        return order_row, True


async def find_latest_cancellable_order(
    conn: psycopg.AsyncConnection,
    shop_id: str,
) -> dict[str, Any] | None:
    cur = await conn.execute(
        """
        SELECT * FROM orders
        WHERE shop_id = %s
          AND status IN ('draft', 'needs_clarification', 'awaiting_confirmation', 'confirmed')
        ORDER BY created_at DESC, order_id DESC
        LIMIT 1
        """,
        (shop_id,),
    )
    return await cur.fetchone()


async def cancel_order_with_event(
    conn: psycopg.AsyncConnection,
    order_id: str,
    *,
    actor_type: str,
    actor_id: str,
    message_id: str | None = None,
) -> dict[str, Any] | None:
    """Atomically cancel a non-dispatched order and restore stock if it was confirmed."""
    async with conn.transaction():
        existing_cur = await conn.execute(
            "SELECT * FROM orders WHERE order_id = %s FOR UPDATE",
            (order_id,),
        )
        existing = await existing_cur.fetchone()
        if existing is None or existing["status"] in {"dispatched", "cancelled"}:
            return None

        previous_status = str(existing["status"])
        if previous_status == "confirmed":
            lines_cur = await conn.execute(
                """
                SELECT sku_id, quantity
                FROM order_lines
                WHERE order_id = %s
                ORDER BY sku_id ASC
                """,
                (order_id,),
            )
            order_lines = await lines_cur.fetchall()
            for line in order_lines:
                await conn.execute(
                    """
                    UPDATE products
                    SET stock = stock + %s,
                        updated_at = NOW()
                    WHERE sku_id = %s
                    """,
                    (int(line["quantity"]), line["sku_id"]),
                )

        cur = await conn.execute(
            """
            UPDATE orders
            SET status = 'cancelled',
                updated_at = NOW()
            WHERE order_id = %s
            RETURNING *
            """,
            (order_id,),
        )
        row = await cur.fetchone()
        assert row is not None
        await append_order_event(
            conn,
            order_id=order_id,
            event_type="order_cancelled",
            actor_type=actor_type,
            actor_id=actor_id,
            message_id=message_id,
            details={"status": "cancelled", "previous_status": previous_status},
        )
        return row


# ---------------------------------------------------------------------------
# Draft persistence, unanswered drafts, and staff case follow-up notes
# ---------------------------------------------------------------------------


async def upsert_order_draft(
    conn: psycopg.AsyncConnection,
    *,
    draft_id: str,
    shop_id: str,
    source_message_id: str | None,
    status: str,
    currency: str,
    subtotal: Decimal,
    tax_total: Decimal,
    grand_total: Decimal,
    delivery_date: date | None,
    notes: str | None,
    clarify_rounds: int,
    draft_version: int,
    lines: list[dict[str, Any]],
) -> dict[str, Any]:
    """Insert or update a non-confirmed draft order (silence never confirms)."""
    async with conn.transaction():
        cur = await conn.execute(
            """
            INSERT INTO orders (
                order_id, shop_id, source_message_id, status, currency,
                subtotal, tax_total, grand_total, delivery_date, notes,
                clarify_rounds, draft_version
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (order_id) DO UPDATE SET
                status = EXCLUDED.status,
                currency = EXCLUDED.currency,
                subtotal = EXCLUDED.subtotal,
                tax_total = EXCLUDED.tax_total,
                grand_total = EXCLUDED.grand_total,
                delivery_date = EXCLUDED.delivery_date,
                notes = EXCLUDED.notes,
                clarify_rounds = EXCLUDED.clarify_rounds,
                draft_version = EXCLUDED.draft_version,
                updated_at = NOW()
            WHERE orders.status <> 'confirmed'
            RETURNING *
            """,
            (
                draft_id,
                shop_id,
                source_message_id,
                status,
                currency,
                subtotal,
                tax_total,
                grand_total,
                delivery_date,
                notes,
                clarify_rounds,
                draft_version,
            ),
        )
        order_row = await cur.fetchone()
        if order_row is None:
            existing_cur = await conn.execute("SELECT * FROM orders WHERE order_id = %s", (draft_id,))
            order_row = await existing_cur.fetchone()
            assert order_row is not None
            return order_row

        await conn.execute("DELETE FROM order_lines WHERE order_id = %s", (draft_id,))
        for idx, line in enumerate(lines, start=1):
            await conn.execute(
                """
                INSERT INTO order_lines (
                    order_id, line_no, sku_id, product_name, pack_size, quantity,
                    unit, unit_price, tax_rate, line_subtotal, line_tax, line_total
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    draft_id,
                    idx,
                    line["sku_id"],
                    line["product_name"],
                    line.get("pack_size", line["unit"]),
                    int(line["quantity"]),
                    line["unit"],
                    Decimal(str(line["unit_price"])),
                    Decimal(str(line["tax_rate"])),
                    Decimal(str(line["line_subtotal"])),
                    Decimal(str(line["line_tax"])),
                    Decimal(str(line["line_total"])),
                ),
            )
        return order_row


async def list_unanswered_drafts(
    conn: psycopg.AsyncConnection,
    *,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """List drafts awaiting shop clarification or confirmation (for staff dashboard)."""
    cur = await conn.execute(
        """
        SELECT o.*, s.shop_name, s.phone
        FROM orders o
        JOIN shops s ON s.shop_id = o.shop_id
        WHERE o.status IN ('needs_clarification', 'awaiting_confirmation')
        ORDER BY o.updated_at ASC, o.order_id ASC
        LIMIT %s
        """,
        (limit,),
    )
    return await cur.fetchall()


async def find_open_staff_item_for_shop(
    conn: psycopg.AsyncConnection,
    *,
    shop_id: str | None,
    phone: str,
) -> dict[str, Any] | None:
    if shop_id is not None:
        cur = await conn.execute(
            """
            SELECT * FROM staff_queue
            WHERE shop_id = %s AND status IN ('open', 'in_review')
            ORDER BY created_at DESC, id DESC
            LIMIT 1
            """,
            (shop_id,),
        )
    else:
        cur = await conn.execute(
            """
            SELECT * FROM staff_queue
            WHERE phone = %s AND status IN ('open', 'in_review')
            ORDER BY created_at DESC, id DESC
            LIMIT 1
            """,
            (phone,),
        )
    return await cur.fetchone()


async def find_open_registration_for_phone(
    conn: psycopg.AsyncConnection,
    phone: str,
) -> dict[str, Any] | None:
    cur = await conn.execute(
        """
        SELECT * FROM staff_queue
        WHERE phone = %s
          AND reason_code = 'shop_registration'
          AND status IN ('open', 'in_review')
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        (phone,),
    )
    return await cur.fetchone()


async def ensure_shop_for_phone(
    conn: psycopg.AsyncConnection,
    *,
    shop_id: str,
    phone: str,
    chat_id: str | None,
    shop_name: str,
    currency: str,
    credit_limit: Decimal,
    max_order_total: Decimal,
) -> dict[str, Any]:
    """Return existing shop for phone or atomically create a ready-to-order shop."""
    cur = await conn.execute(
        """
        INSERT INTO shops (
            shop_id, shop_name, phone, chat_id,
            currency, credit_limit, max_order_total, balance_due,
            is_active, can_order
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, 0, TRUE, TRUE)
        ON CONFLICT (phone) DO UPDATE SET
            chat_id = COALESCE(shops.chat_id, EXCLUDED.chat_id),
            updated_at = shops.updated_at
        RETURNING *
        """,
        (shop_id, shop_name, phone, chat_id, currency, credit_limit, max_order_total),
    )
    row = await cur.fetchone()
    assert row is not None
    return row


async def create_or_activate_shop(
    conn: psycopg.AsyncConnection,
    *,
    shop_id: str,
    phone: str,
    chat_id: str | None,
    shop_name: str,
    currency: str,
    credit_limit: Decimal,
    max_order_total: Decimal,
) -> dict[str, Any]:
    """Create a new active shop or reactivate an existing shop with the same phone."""
    existing = await get_shop_by_phone(conn, phone)
    if existing is not None:
        cur = await conn.execute(
            """
            UPDATE shops
            SET shop_name = %s,
                chat_id = COALESCE(%s, chat_id),
                currency = %s,
                credit_limit = %s,
                max_order_total = %s,
                is_active = TRUE,
                can_order = TRUE,
                updated_at = NOW()
            WHERE shop_id = %s
            RETURNING *
            """,
            (shop_name, chat_id, currency, credit_limit, max_order_total, existing["shop_id"]),
        )
        row = await cur.fetchone()
        assert row is not None
        return row
    return await upsert_shop(
        conn,
        {
            "shop_id": shop_id,
            "shop_name": shop_name,
            "phone": phone,
            "chat_id": chat_id,
            "currency": currency,
            "credit_limit": credit_limit,
            "max_order_total": max_order_total,
            "balance_due": Decimal("0.00"),
            "is_active": True,
            "can_order": True,
        },
    )


async def set_staff_case_thread_id(
    conn: psycopg.AsyncConnection,
    queue_item_id: int,
    thread_id: str,
) -> dict[str, Any] | None:
    cur = await conn.execute(
        """
        UPDATE staff_queue
        SET details_json = jsonb_set(
                COALESCE(details_json, '{}'::jsonb),
                '{thread_id}',
                to_jsonb(%s::text),
                TRUE
            ),
            updated_at = NOW()
        WHERE id = %s
        RETURNING *
        """,
        (thread_id, queue_item_id),
    )
    return await cur.fetchone()


async def append_staff_case_message(
    conn: psycopg.AsyncConnection,
    queue_item_id: int,
    *,
    message_id: str | None,
    text: str | None,
    has_media: bool,
    received_at_iso: str,
) -> dict[str, Any] | None:
    """Append a shop follow-up message to an open staff_queue case."""
    note_entry = {
        "message_id": message_id,
        "text": text,
        "has_media": has_media,
        "received_at": received_at_iso,
    }
    cur = await conn.execute(
        """
        UPDATE staff_queue
        SET details_json = jsonb_set(
                COALESCE(details_json, '{}'::jsonb),
                '{followup_messages}',
                COALESCE(details_json->'followup_messages', '[]'::jsonb) || jsonb_build_array(%s::jsonb),
                TRUE
            ),
            updated_at = NOW()
        WHERE id = %s
        RETURNING *
        """,
        (Jsonb(note_entry), queue_item_id),
    )
    return await cur.fetchone()


# ---------------------------------------------------------------------------
# Staff dashboard helpers (case media, atomic resolution, dispatch, daily orders)
# ---------------------------------------------------------------------------


async def save_case_media(
    conn: psycopg.AsyncConnection,
    *,
    message_id: str,
    media_content_type: str,
    media_bytes: bytes,
) -> dict[str, Any]:
    cur = await conn.execute(
        """
        INSERT INTO case_media (message_id, media_content_type, media_bytes)
        VALUES (%s, %s, %s)
        ON CONFLICT (message_id) DO UPDATE SET
            media_content_type = EXCLUDED.media_content_type,
            media_bytes = EXCLUDED.media_bytes
        RETURNING id, message_id, media_content_type, created_at
        """,
        (message_id, media_content_type, media_bytes),
    )
    row = await cur.fetchone()
    assert row is not None
    return row


async def get_case_media(
    conn: psycopg.AsyncConnection,
    message_id: str,
) -> dict[str, Any] | None:
    cur = await conn.execute(
        """
        SELECT message_id, media_content_type, media_bytes, created_at
        FROM case_media
        WHERE message_id = %s
        """,
        (message_id,),
    )
    return await cur.fetchone()


async def claim_and_resolve_staff_item(
    conn: psycopg.AsyncConnection,
    item_id: int,
    *,
    status: str,
    assigned_to: str,
    resolution_action: str,
    resolution_note: str | None = None,
) -> dict[str, Any] | None:
    """Atomically resolve an open/in_review staff_queue item (prevents double submit)."""
    cur = await conn.execute(
        """
        UPDATE staff_queue
        SET status = %s,
            assigned_to = %s,
            resolution_action = %s,
            resolution_note = %s,
            resolved_at = NOW(),
            updated_at = NOW()
        WHERE id = %s AND status IN ('open', 'in_review')
        RETURNING *
        """,
        (status, assigned_to, resolution_action, resolution_note, item_id),
    )
    return await cur.fetchone()


async def find_latest_dispatched_order(
    conn: psycopg.AsyncConnection,
    shop_id: str,
) -> dict[str, Any] | None:
    cur = await conn.execute(
        """
        SELECT * FROM orders
        WHERE shop_id = %s AND status = 'dispatched'
        ORDER BY dispatched_at DESC NULLS LAST, updated_at DESC
        LIMIT 1
        """,
        (shop_id,),
    )
    return await cur.fetchone()


async def mark_order_dispatched(
    conn: psycopg.AsyncConnection,
    order_id: str,
    *,
    staff_user: str,
) -> dict[str, Any] | None:
    """Atomically mark a confirmed order as dispatched (prevents double submit)."""
    async with conn.transaction():
        cur = await conn.execute(
            """
            UPDATE orders
            SET status = 'dispatched',
                dispatched_at = NOW(),
                dispatched_by = %s,
                updated_at = NOW()
            WHERE order_id = %s AND status = 'confirmed'
            RETURNING *
            """,
            (staff_user, order_id),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        await append_order_event(
            conn,
            order_id=order_id,
            event_type="order_dispatched",
            actor_type="staff",
            actor_id=staff_user,
            details={"status": "dispatched"},
        )
        return row


async def list_orders_for_date(
    conn: psycopg.AsyncConnection,
    *,
    start_utc: datetime,
    end_utc: datetime,
) -> list[dict[str, Any]]:
    cur = await conn.execute(
        """
        SELECT o.*, s.shop_name, s.phone
        FROM orders o
        JOIN shops s ON s.shop_id = o.shop_id
        WHERE o.status IN ('confirmed', 'dispatched')
          AND o.updated_at >= %s
          AND o.updated_at < %s
        ORDER BY o.created_at ASC, o.order_id ASC
        """,
        (start_utc, end_utc),
    )
    orders = await cur.fetchall()
    for order in orders:
        lines_cur = await conn.execute(
            "SELECT sku_id, product_name, pack_size, quantity, unit, line_total FROM order_lines WHERE order_id = %s ORDER BY line_no ASC",
            (order["order_id"],),
        )
        order["lines"] = await lines_cur.fetchall()
    return orders
