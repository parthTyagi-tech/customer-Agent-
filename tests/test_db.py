import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import uuid

from dotenv import load_dotenv
import psycopg
from psycopg.errors import UniqueViolation
import pytest

from app.db.migrate import run_migrations
from app.db.pool import connect_direct
from app.db.repository import (
    InsufficientStockError,
    add_shop_alias,
    close_shop_thread,
    commit_order_and_decrement_stock,
    create_order_with_lines,
    enqueue_staff_item,
    get_inbound_message,
    get_open_thread_for_shop,
    get_order_with_lines,
    get_product_by_sku,
    get_products_by_skus,
    get_shop_by_id,
    get_shop_by_phone,
    get_staff_queue_item,
    list_aliases_for_shop,
    list_products,
    list_recent_orders_for_shop,
    list_staff_queue,
    open_shop_thread,
    record_inbound_message,
    resolve_staff_queue_item,
    update_inbound_message_status,
    update_shop_thread_status,
    upsert_shop,
)
from app.db.seed import seed_all

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

load_dotenv()
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
requires_db = pytest.mark.skipif(not DATABASE_URL, reason="DATABASE_URL not configured")


def test_seed_data_files_cover_required_scenarios() -> None:
    data_dir = Path("data")
    products = json.loads((data_dir / "products.json").read_text(encoding="utf-8"))
    shops = json.loads((data_dir / "shops.json").read_text(encoding="utf-8"))
    aliases = json.loads((data_dir / "shop_aliases.json").read_text(encoding="utf-8"))
    past_orders = json.loads((data_dir / "past_orders.json").read_text(encoding="utf-8"))

    assert len(products) == 40
    assert len({p["sku_id"] for p in products}) == 40
    assert len([p for p in products if p["stock"] == 0]) >= 3
    assert len([p for p in products if 0 < p["stock"] <= 8]) >= 4
    # Multiple pack sizes & brands share identical names for ambiguity testing
    names = [p["name"] for p in products]
    assert len(names) > len(set(names))

    assert len(shops) == 8
    assert len({s["phone"] for s in shops}) == 8

    languages = {a["language"] for a in aliases}
    assert {"en", "hi", "kn"}.issubset(languages)
    # Global ambiguous aliases exist
    global_counts: dict[str, int] = {}
    for alias in aliases:
        if alias["shop_id"] is None:
            key = alias["alias_text"].strip().lower()
            global_counts[key] = global_counts.get(key, 0) + 1
    assert any(count > 1 for count in global_counts.values())

    sku_ids = {p["sku_id"] for p in products}
    shop_ids = {s["shop_id"] for s in shops}
    assert all(a["sku_id"] in sku_ids for a in aliases)
    assert all(a["shop_id"] is None or a["shop_id"] in shop_ids for a in aliases)

    assert len(past_orders) >= 8
    for order in past_orders:
        assert order["shop_id"] in shop_ids
        assert all(line["sku_id"] in sku_ids and line["quantity"] > 0 for line in order["lines"])


@requires_db
async def test_migrations_and_seed_are_repeatable_and_idempotent() -> None:
    async with await connect_direct(DATABASE_URL) as conn:
        await run_migrations(conn)
        second_applied = await run_migrations(conn)
        assert second_applied == []

        await seed_all(conn)
        second_counts = await seed_all(conn)
        assert second_counts["products"] == 40
        assert second_counts["shops"] == 8
        assert second_counts["shop_aliases_inserted"] == 0
        assert second_counts["past_orders_inserted"] == 0

        products = await list_products(conn)
        assert len(products) == 40


@requires_db
async def test_repository_end_to_end_rolled_back() -> None:
    tag = uuid.uuid4().hex[:8]
    test_shop_id = f"SHP-TEST-{tag}"
    test_phone = f"+999{str(uuid.uuid4().int)[:10]}"
    test_msg_id = f"MSG-TEST-{tag}"
    test_order_id = f"ORD-TEST-{tag}"
    test_thread_id = f"THR-TEST-{tag}"
    test_thread_id_2 = f"THR-TEST2-{tag}"
    now = datetime(2026, 12, 26, 16, 0, tzinfo=timezone.utc)

    async with await connect_direct(DATABASE_URL) as conn:
        try:
            async with conn.transaction():
                # Shop upsert & lookup
                shop = await upsert_shop(
                    conn,
                    {
                        "shop_id": test_shop_id,
                        "shop_name": "Test Drinks Shop",
                        "phone": test_phone,
                        "chat_id": f"{test_phone[1:]}@s.whatsapp.net",
                        "currency": "INR",
                        "credit_limit": "25000.00",
                        "max_order_total": "15000.00",
                    },
                )
                assert shop["shop_id"] == test_shop_id
                assert (await get_shop_by_phone(conn, test_phone))["shop_id"] == test_shop_id
                assert (await get_shop_by_id(conn, test_shop_id))["phone"] == test_phone

                # Product lookup
                cola = await get_product_by_sku(conn, "SS-COLA-300-CS24")
                assert cola is not None
                zero_item = await get_product_by_sku(conn, "VF-SODA-750-CS12")
                assert zero_item is not None and zero_item["stock"] == 0
                fetched = await get_products_by_skus(conn, ["SS-COLA-300-CS24", "VF-SODA-750-CS12"])
                assert set(fetched.keys()) == {"SS-COLA-300-CS24", "VF-SODA-750-CS12"}

                # Shop aliases (global + shop-specific)
                inserted_alias = await add_shop_alias(
                    conn,
                    shop_id=test_shop_id,
                    alias_text="my test cola",
                    language="en",
                    sku_id="SS-COLA-300-CS24",
                )
                assert inserted_alias is not None
                dup_alias = await add_shop_alias(
                    conn,
                    shop_id=test_shop_id,
                    alias_text="  MY TEST COLA ",
                    language="en",
                    sku_id="SS-COLA-300-CS24",
                )
                assert dup_alias is None
                aliases = await list_aliases_for_shop(conn, test_shop_id)
                assert any(a["alias_text"] == "my test cola" for a in aliases)
                assert any(a["language"] == "hi" for a in aliases)
                assert any(a["language"] == "kn" for a in aliases)

                # Inbound message deduplication & status update
                row1, inserted1 = await record_inbound_message(
                    conn,
                    message_id=test_msg_id,
                    phone=test_phone,
                    chat_id=shop["chat_id"],
                    message_type="text",
                    received_at=now,
                    shop_id=test_shop_id,
                    text="2 cases cola",
                )
                row2, inserted2 = await record_inbound_message(
                    conn,
                    message_id=test_msg_id,
                    phone=test_phone,
                    chat_id=shop["chat_id"],
                    message_type="text",
                    received_at=now,
                    shop_id=test_shop_id,
                    text="2 cases cola",
                )
                assert inserted1 is True
                assert inserted2 is False
                assert row1["message_id"] == row2["message_id"]

                updated_msg = await update_inbound_message_status(
                    conn,
                    test_msg_id,
                    status="processed",
                    intent="new_order",
                    outcome="confirmed",
                )
                assert updated_msg is not None and updated_msg["status"] == "processed"
                assert (await get_inbound_message(conn, test_msg_id))["intent"] == "new_order"

                # Order creation, lines, audit trail & atomic stock decrement
                orig_stock = int(cola["stock"])
                qty = 2
                unit_price = Decimal(str(cola["price"]))
                tax_rate = Decimal(str(cola["tax_rate"]))
                sub = (unit_price * qty).quantize(Decimal("0.01"))
                tax = (sub * tax_rate).quantize(Decimal("0.01"))
                grand = sub + tax

                await create_order_with_lines(
                    conn,
                    order_id=test_order_id,
                    shop_id=test_shop_id,
                    source_message_id=test_msg_id,
                    status="awaiting_confirmation",
                    currency="INR",
                    subtotal=sub,
                    tax_total=tax,
                    grand_total=grand,
                    delivery_date=date(2026, 12, 27),
                    lines=[
                        {
                            "sku_id": cola["sku_id"],
                            "product_name": cola["name"],
                            "pack_size": cola["pack_size"],
                            "quantity": qty,
                            "unit": cola["unit"],
                            "unit_price": unit_price,
                            "tax_rate": tax_rate,
                            "line_subtotal": sub,
                            "line_tax": tax,
                            "line_total": grand,
                        }
                    ],
                )
                loaded = await get_order_with_lines(conn, test_order_id)
                assert loaded is not None
                assert len(loaded["lines"]) == 1
                assert len(loaded["events"]) == 1

                recent = await list_recent_orders_for_shop(conn, test_shop_id, limit=5)
                assert [o["order_id"] for o in recent] == [test_order_id]

                confirmed = await commit_order_and_decrement_stock(
                    conn,
                    test_order_id,
                    actor_type="shop",
                    actor_id=test_shop_id,
                    message_id=test_msg_id,
                )
                assert confirmed["status"] == "confirmed"
                after_cola = await get_product_by_sku(conn, cola["sku_id"])
                assert after_cola["stock"] == orig_stock - qty
                loaded_after = await get_order_with_lines(conn, test_order_id)
                assert len(loaded_after["events"]) == 2

                # Insufficient stock rolls back without mutating stock or order
                bad_order_id = f"ORD-OOS-{tag}"
                await create_order_with_lines(
                    conn,
                    order_id=bad_order_id,
                    shop_id=test_shop_id,
                    source_message_id=test_msg_id,
                    status="awaiting_confirmation",
                    currency="INR",
                    subtotal=Decimal("210.00"),
                    tax_total=Decimal("37.80"),
                    grand_total=Decimal("247.80"),
                    lines=[
                        {
                            "sku_id": zero_item["sku_id"],
                            "product_name": zero_item["name"],
                            "pack_size": zero_item["pack_size"],
                            "quantity": 1,
                            "unit": zero_item["unit"],
                            "unit_price": Decimal("210.00"),
                            "tax_rate": Decimal("0.1800"),
                            "line_subtotal": Decimal("210.00"),
                            "line_tax": Decimal("37.80"),
                            "line_total": Decimal("247.80"),
                        }
                    ],
                )
                with pytest.raises(InsufficientStockError):
                    await commit_order_and_decrement_stock(
                        conn,
                        bad_order_id,
                        actor_type="shop",
                        actor_id=test_shop_id,
                    )
                assert (await get_order_with_lines(conn, bad_order_id))["status"] == "awaiting_confirmation"
                assert (await get_product_by_sku(conn, zero_item["sku_id"]))["stock"] == 0

                # Staff queue lifecycle
                q_item = await enqueue_staff_item(
                    conn,
                    phone=test_phone,
                    chat_id=shop["chat_id"],
                    shop_id=test_shop_id,
                    message_id=test_msg_id,
                    order_id=bad_order_id,
                    reason_code="out_of_stock",
                    summary="Club Soda requested but stock is 0",
                )
                open_items = await list_staff_queue(conn, status="open", limit=200)
                assert any(item["id"] == q_item["id"] for item in open_items)
                resolved = await resolve_staff_queue_item(
                    conn,
                    q_item["id"],
                    status="resolved",
                    assigned_to="ops_user",
                    resolution_action="reply",
                    resolution_note="Offered alternative",
                )
                assert resolved["status"] == "resolved"
                assert (await get_staff_queue_item(conn, q_item["id"]))["assigned_to"] == "ops_user"

                # Shop threads: only one open thread per shop at a time
                t1 = await open_shop_thread(
                    conn,
                    shop_id=test_shop_id,
                    thread_id=test_thread_id,
                    active_order_id=test_order_id,
                )
                assert t1["status"] == "open"
                assert (await get_open_thread_for_shop(conn, test_shop_id))["thread_id"] == test_thread_id

                with pytest.raises(UniqueViolation):
                    async with conn.transaction():
                        await open_shop_thread(
                            conn,
                            shop_id=test_shop_id,
                            thread_id=test_thread_id_2,
                        )

                await update_shop_thread_status(
                    conn,
                    test_thread_id,
                    status="awaiting_confirmation",
                    clarify_rounds=1,
                )
                assert (await get_open_thread_for_shop(conn, test_shop_id))["clarify_rounds"] == 1

                closed = await close_shop_thread(conn, test_thread_id)
                assert closed["status"] == "closed" and closed["closed_at"] is not None
                assert await get_open_thread_for_shop(conn, test_shop_id) is None

                t2 = await open_shop_thread(
                    conn,
                    shop_id=test_shop_id,
                    thread_id=test_thread_id_2,
                )
                assert t2["thread_id"] == test_thread_id_2

                # Force full rollback so Neon keeps only clean seed data
                raise _RollbackTestTransaction()
        except _RollbackTestTransaction:
            pass

        # Confirm cleanup left no synthetic shop behind
        assert await get_shop_by_id(conn, test_shop_id) is None


class _RollbackTestTransaction(Exception):
    pass
