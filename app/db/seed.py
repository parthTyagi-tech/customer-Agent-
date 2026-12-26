import asyncio
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
import json
import os
from pathlib import Path
import sys
from typing import Any

from dotenv import load_dotenv
import psycopg
from psycopg.types.json import Jsonb

from app.db.pool import connect_direct

_MONEY_QUANT = Decimal("0.01")


def _q2(value: Decimal) -> Decimal:
    return value.quantize(_MONEY_QUANT, rounding=ROUND_HALF_UP)


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


async def seed_all(
    conn: psycopg.AsyncConnection,
    data_dir: Path = Path("data"),
    *,
    safe: bool = False,
) -> dict[str, int]:
    """Load products, shops, aliases, and past orders from JSON files.

    When safe=True (used on production deploys):
    - Existing products and shops are NEVER overwritten (ON CONFLICT DO NOTHING).
    - Synthetic past_orders are inserted ONLY if the orders table is completely empty.
    """
    products: list[dict[str, Any]] = _load_json(data_dir / "products.json")
    shops: list[dict[str, Any]] = _load_json(data_dir / "shops.json")
    aliases: list[dict[str, Any]] = _load_json(data_dir / "shop_aliases.json")
    past_orders: list[dict[str, Any]] = _load_json(data_dir / "past_orders.json")

    products_by_sku = {item["sku_id"]: item for item in products}

    counts = {
        "products": 0,
        "shops": 0,
        "shop_aliases_inserted": 0,
        "past_orders_inserted": 0,
    }

    product_conflict = (
        "ON CONFLICT (sku_id) DO NOTHING"
        if safe
        else """ON CONFLICT (sku_id) DO UPDATE SET
                    name = EXCLUDED.name,
                    brand = EXCLUDED.brand,
                    pack_size = EXCLUDED.pack_size,
                    units_per_case = EXCLUDED.units_per_case,
                    unit = EXCLUDED.unit,
                    price = EXCLUDED.price,
                    tax_rate = EXCLUDED.tax_rate,
                    stock = EXCLUDED.stock,
                    max_qty_per_order = EXCLUDED.max_qty_per_order,
                    currency = EXCLUDED.currency,
                    is_active = EXCLUDED.is_active,
                    updated_at = NOW()"""
    )
    shop_conflict = (
        "ON CONFLICT (shop_id) DO NOTHING"
        if safe
        else """ON CONFLICT (shop_id) DO UPDATE SET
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
                    updated_at = NOW()"""
    )

    async with conn.transaction():
        for item in products:
            cur = await conn.execute(
                f"""
                INSERT INTO products (
                    sku_id, name, brand, pack_size, units_per_case, unit,
                    price, tax_rate, stock, max_qty_per_order, currency, is_active
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                {product_conflict}
                RETURNING sku_id
                """,
                (
                    item["sku_id"],
                    item["name"],
                    item["brand"],
                    item["pack_size"],
                    int(item["units_per_case"]),
                    item["unit"],
                    Decimal(str(item["price"])),
                    Decimal(str(item["tax_rate"])),
                    int(item["stock"]),
                    item.get("max_qty_per_order"),
                    item["currency"],
                    bool(item.get("is_active", True)),
                ),
            )
            if await cur.fetchone() is not None:
                counts["products"] += 1

        for shop in shops:
            cur = await conn.execute(
                f"""
                INSERT INTO shops (
                    shop_id, shop_name, owner_name, phone, chat_id, address, city, tax_id,
                    currency, credit_limit, max_order_total, balance_due,
                    is_active, can_order, notes
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                {shop_conflict}
                RETURNING shop_id
                """,
                (
                    shop["shop_id"],
                    shop["shop_name"],
                    shop.get("owner_name"),
                    shop["phone"],
                    shop.get("chat_id"),
                    shop.get("address"),
                    shop.get("city"),
                    shop.get("tax_id"),
                    shop["currency"],
                    Decimal(str(shop["credit_limit"])),
                    Decimal(str(shop["max_order_total"])),
                    Decimal(str(shop.get("balance_due", "0.00"))),
                    bool(shop.get("is_active", True)),
                    bool(shop.get("can_order", True)),
                    shop.get("notes"),
                ),
            )
            if await cur.fetchone() is not None:
                counts["shops"] += 1

        for alias in aliases:
            cur = await conn.execute(
                """
                INSERT INTO shop_aliases (shop_id, alias_text, language, sku_id)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (COALESCE(shop_id, ''), LOWER(BTRIM(alias_text)), sku_id) DO NOTHING
                RETURNING id
                """,
                (
                    alias.get("shop_id"),
                    alias["alias_text"].strip(),
                    alias["language"].strip(),
                    alias["sku_id"],
                ),
            )
            if await cur.fetchone() is not None:
                counts["shop_aliases_inserted"] += 1

        load_past_orders = True
        if safe:
            order_count_cur = await conn.execute("SELECT COUNT(*) AS cnt FROM orders")
            order_count_row = await order_count_cur.fetchone()
            load_past_orders = (order_count_row["cnt"] == 0) if order_count_row else True

        for order in (past_orders if load_past_orders else ()):
            computed_lines: list[dict[str, Any]] = []
            subtotal = Decimal("0.00")
            tax_total = Decimal("0.00")

            for raw_line in order["lines"]:
                sku_id = raw_line["sku_id"]
                product = products_by_sku[sku_id]
                qty = int(raw_line["quantity"])
                unit_price = Decimal(str(product["price"]))
                tax_rate = Decimal(str(product["tax_rate"]))
                line_subtotal = _q2(unit_price * qty)
                line_tax = _q2(line_subtotal * tax_rate)
                line_total = _q2(line_subtotal + line_tax)
                subtotal += line_subtotal
                tax_total += line_tax
                computed_lines.append(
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

            if "expected_grand_total" in order:
                expected = _q2(Decimal(str(order["expected_grand_total"])))
                if grand_total != expected:
                    raise ValueError(
                        f"Seed order {order['order_id']} total mismatch: "
                        f"computed {grand_total} != expected {expected}"
                    )

            created_at = datetime.fromisoformat(order["created_at"])
            delivery_date = (
                date.fromisoformat(order["delivery_date"])
                if order.get("delivery_date")
                else None
            )

            cur = await conn.execute(
                """
                INSERT INTO orders (
                    order_id, shop_id, source_message_id, status, currency,
                    subtotal, tax_total, grand_total, delivery_date, notes,
                    created_at, updated_at
                )
                VALUES (%s, %s, NULL, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (order_id) DO NOTHING
                RETURNING order_id
                """,
                (
                    order["order_id"],
                    order["shop_id"],
                    order["status"],
                    order["currency"],
                    subtotal,
                    tax_total,
                    grand_total,
                    delivery_date,
                    order.get("notes"),
                    created_at,
                    created_at,
                ),
            )
            if await cur.fetchone() is None:
                continue

            for idx, line in enumerate(computed_lines, start=1):
                await conn.execute(
                    """
                    INSERT INTO order_lines (
                        order_id, line_no, sku_id, product_name, pack_size, quantity,
                        unit, unit_price, tax_rate, line_subtotal, line_tax, line_total
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        order["order_id"],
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

            await conn.execute(
                """
                INSERT INTO order_events (
                    order_id, event_type, actor_type, actor_id, details_json, created_at
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    order["order_id"],
                    "seed_order_loaded",
                    "system",
                    "seed_script",
                    Jsonb({"source": "data/past_orders.json", "status": order["status"]}),
                    created_at,
                ),
            )
            counts["past_orders_inserted"] += 1

    return counts


async def _main() -> None:
    load_dotenv()
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        raise SystemExit("DATABASE_URL must be set in environment or .env")

    safe_mode = "--safe" in sys.argv[1:]
    async with await connect_direct(database_url) as conn:
        counts = await seed_all(conn, safe=safe_mode)

    print(f"Seed complete (safe={safe_mode}): {counts}")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(_main())
