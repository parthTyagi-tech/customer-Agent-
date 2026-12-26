from collections.abc import Callable
import csv
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import io
from typing import Any
from zoneinfo import ZoneInfo

_MONEY_QUANT = Decimal("0.01")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _q2(value: Decimal) -> Decimal:
    return value.quantize(_MONEY_QUANT, rounding=ROUND_HALF_UP)


def today_utc_bounds(tzinfo: ZoneInfo, now_fn: Callable[[], datetime]) -> tuple[datetime, datetime, str]:
    """Return (start_utc, end_utc, iso_date) for today in the configured timezone."""
    now_local = now_fn().astimezone(tzinfo)
    local_date = now_local.date()
    start_local = datetime.combine(local_date, time.min, tzinfo=tzinfo)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc), local_date.isoformat()


def _safe_csv_cell(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in _FORMULA_PREFIXES:
        return f"'{text}"
    return text


def render_orders_csv(orders: list[dict[str, Any]]) -> str:
    """Render today's orders as formula-safe CSV text."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "order_id",
            "shop_name",
            "phone",
            "status",
            "currency",
            "subtotal",
            "tax_total",
            "grand_total",
            "delivery_date",
            "dispatched_by",
            "items",
        ]
    )
    for order in orders:
        items_summary = "; ".join(
            f"{line['sku_id']} x {line['quantity']}" for line in (order.get("lines") or [])
        )
        writer.writerow(
            [
                _safe_csv_cell(order.get("order_id")),
                _safe_csv_cell(order.get("shop_name")),
                _safe_csv_cell(order.get("phone")),
                _safe_csv_cell(order.get("status")),
                _safe_csv_cell(order.get("currency")),
                _safe_csv_cell(order.get("subtotal")),
                _safe_csv_cell(order.get("tax_total")),
                _safe_csv_cell(order.get("grand_total")),
                _safe_csv_cell(order.get("delivery_date")),
                _safe_csv_cell(order.get("dispatched_by")),
                _safe_csv_cell(items_summary),
            ]
        )
    return buf.getvalue()


def parse_and_price_edited_lines(
    *,
    sku_ids: list[str],
    quantities: list[str],
    removals: set[str],
    catalogue_by_sku: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], Decimal, Decimal, Decimal]:
    """Deterministically validate edited form rows and price them from DB catalogue."""
    priced_lines: list[dict[str, Any]] = []
    subtotal = Decimal("0.00")
    tax_total = Decimal("0.00")

    for idx, (raw_sku, raw_qty) in enumerate(zip(sku_ids, quantities, strict=False)):
        if str(idx) in removals:
            continue
        sku_id = raw_sku.strip()
        qty_text = raw_qty.strip()
        if not sku_id and not qty_text:
            continue
        if sku_id not in catalogue_by_sku:
            raise ValueError(f"Unknown SKU selected: {sku_id}")
        try:
            qty = int(qty_text)
        except ValueError as exc:
            raise ValueError(f"Quantity must be a positive whole number for {sku_id}") from exc
        if qty <= 0:
            raise ValueError(f"Quantity must be greater than zero for {sku_id}")

        product = catalogue_by_sku[sku_id]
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
                "product_name": str(product["name"]),
                "pack_size": str(product["pack_size"]),
                "quantity": qty,
                "unit": str(product["unit"]),
                "unit_price": unit_price,
                "tax_rate": tax_rate,
                "line_subtotal": line_subtotal,
                "line_tax": line_tax,
                "line_total": line_total,
            }
        )

    subtotal = _q2(subtotal)
    tax_total = _q2(tax_total)
    return priced_lines, subtotal, tax_total, _q2(subtotal + tax_total)
