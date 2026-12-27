from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Literal

from app.schemas import (
    LineIssueCode,
    OrderDraft,
    OrderDraftLine,
    OrderDraftStatus,
    ValidationIssue,
    ValidationIssueCode,
    ValidationIssueSeverity,
)

RouteDecision = Literal["clarify", "staff_review", "shop_confirm"]
_MONEY_QUANT = Decimal("0.01")


def _q2(value: Decimal) -> Decimal:
    return value.quantize(_MONEY_QUANT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class ValidationOutcome:
    priced_draft: OrderDraft | None
    issues: list[ValidationIssue]
    route: RouteDecision
    effective_delivery_date: date
    cutoff_moved: bool


def _compute_delivery_date(
    *,
    requested: date | None,
    now_local: datetime,
    cutoff_time: time,
    issues: list[ValidationIssue],
) -> tuple[date, bool]:
    today_local = now_local.date()
    cutoff_moved = False

    if requested is None:
        if now_local.time() > cutoff_time:
            effective = today_local + timedelta(days=1)
            cutoff_moved = True
            issues.append(
                ValidationIssue(
                    code=ValidationIssueCode.AFTER_CUTOFF,
                    severity=ValidationIssueSeverity.WARNING,
                    message=(
                        f"Order received after daily cutoff ({cutoff_time.isoformat(timespec='minutes')}); "
                        f"delivery moved to {effective.isoformat()}."
                    ),
                )
            )
            return effective, cutoff_moved
        return today_local, False

    if requested < today_local:
        effective = today_local + timedelta(days=1) if now_local.time() > cutoff_time else today_local
        cutoff_moved = True
        issues.append(
            ValidationIssue(
                code=ValidationIssueCode.PAST_DELIVERY_DATE,
                severity=ValidationIssueSeverity.WARNING,
                message=(
                    f"Requested date {requested.isoformat()} is in the past; "
                    f"moved to {effective.isoformat()}."
                ),
            )
        )
        return effective, cutoff_moved

    if requested == today_local and now_local.time() > cutoff_time:
        effective = today_local + timedelta(days=1)
        cutoff_moved = True
        issues.append(
            ValidationIssue(
                code=ValidationIssueCode.AFTER_CUTOFF,
                severity=ValidationIssueSeverity.WARNING,
                message=(
                    f"Order received after daily cutoff ({cutoff_time.isoformat(timespec='minutes')}); "
                    f"delivery moved to {effective.isoformat()}."
                ),
            )
        )
        return effective, cutoff_moved

    return requested, False


def validate_order_draft(
    *,
    draft_id: str,
    shop: dict[str, Any],
    draft_lines: list[dict[str, Any]],
    products_by_sku: dict[str, dict[str, Any]],
    usual_qty_by_sku: dict[str, Decimal],
    requested_delivery_date: date | None,
    unreadable_parts: list[str],
    notes: str | None,
    now_local: datetime,
    cutoff_time: time,
    large_order_multiplier: Decimal,
    clarify_rounds: int,
    max_clarify_rounds: int,
) -> ValidationOutcome:
    """Pure deterministic validator over typed order data (zero LLM, Decimal math only)."""
    issues: list[ValidationIssue] = []
    risky_staff_review = False
    currency = str(shop["currency"])

    # Shop permissions
    if not bool(shop.get("is_active", False)):
        issues.append(
            ValidationIssue(
                code=ValidationIssueCode.SHOP_INACTIVE,
                severity=ValidationIssueSeverity.BLOCKING,
                message="Shop account is inactive.",
            )
        )
        risky_staff_review = True
    elif not bool(shop.get("can_order", False)):
        issues.append(
            ValidationIssue(
                code=ValidationIssueCode.SHOP_CANNOT_ORDER,
                severity=ValidationIssueSeverity.BLOCKING,
                message="Ordering is currently paused for this shop account.",
            )
        )
        risky_staff_review = True

    # Unreadable inputs always go to staff review
    if unreadable_parts:
        issues.append(
            ValidationIssue(
                code=ValidationIssueCode.UNREADABLE_INPUT,
                severity=ValidationIssueSeverity.BLOCKING,
                message=f"Unreadable parts detected: {', '.join(unreadable_parts)}",
            )
        )
        risky_staff_review = True

    effective_date, cutoff_moved = _compute_delivery_date(
        requested=requested_delivery_date,
        now_local=now_local,
        cutoff_time=cutoff_time,
        issues=issues,
    )

    if not draft_lines:
        issues.append(
            ValidationIssue(
                code=ValidationIssueCode.OTHER,
                severity=ValidationIssueSeverity.BLOCKING,
                message="No order lines were extracted from the message.",
            )
        )

    priced_lines: list[OrderDraftLine] = []
    total_qty_by_sku: dict[str, int] = {}

    for idx, line in enumerate(draft_lines):
        sku_id = line.get("sku_id")
        candidates = list(line.get("candidate_sku_ids") or [])
        qty_raw = line.get("quantity")
        unit = line.get("unit")
        line_issue = line.get("issue")
        raw_phrase = str(line.get("raw_phrase") or "")

        if line_issue == LineIssueCode.UNREADABLE.value:
            issues.append(
                ValidationIssue(
                    code=ValidationIssueCode.UNREADABLE_INPUT,
                    severity=ValidationIssueSeverity.BLOCKING,
                    message=f"Could not read item: {raw_phrase}",
                    line_index=idx,
                )
            )
            risky_staff_review = True
            continue

        if line_issue == LineIssueCode.NOT_CARRIED.value:
            issues.append(
                ValidationIssue(
                    code=ValidationIssueCode.NOT_CARRIED,
                    severity=ValidationIssueSeverity.BLOCKING,
                    message=f"We do not carry '{raw_phrase}' — we supply non-alcoholic cold drinks and beverages only.",
                    line_index=idx,
                )
            )
            continue

        if sku_id is None:
            if len(candidates) > 1 or line_issue == LineIssueCode.AMBIGUOUS_SKU.value:
                issues.append(
                    ValidationIssue(
                        code=ValidationIssueCode.AMBIGUOUS_SKU,
                        severity=ValidationIssueSeverity.BLOCKING,
                        message=f"Multiple products match '{raw_phrase}': {', '.join(candidates)}",
                        line_index=idx,
                    )
                )
            else:
                issues.append(
                    ValidationIssue(
                        code=ValidationIssueCode.UNKNOWN_SKU,
                        severity=ValidationIssueSeverity.BLOCKING,
                        message=f"Unknown product for '{raw_phrase}'",
                        line_index=idx,
                    )
                )
            continue

        product = products_by_sku.get(str(sku_id))
        if product is None:
            issues.append(
                ValidationIssue(
                    code=ValidationIssueCode.UNKNOWN_SKU,
                    severity=ValidationIssueSeverity.BLOCKING,
                    message=f"SKU {sku_id} does not exist in the catalog.",
                    line_index=idx,
                    sku_id=str(sku_id),
                )
            )
            continue

        if not bool(product.get("is_active", False)):
            issues.append(
                ValidationIssue(
                    code=ValidationIssueCode.INACTIVE_SKU,
                    severity=ValidationIssueSeverity.BLOCKING,
                    message=f"SKU {sku_id} ({product['name']}) is currently inactive.",
                    line_index=idx,
                    sku_id=str(sku_id),
                )
            )
            continue

        if qty_raw is None or line_issue == LineIssueCode.MISSING_QUANTITY.value:
            issues.append(
                ValidationIssue(
                    code=ValidationIssueCode.MISSING_QUANTITY,
                    severity=ValidationIssueSeverity.BLOCKING,
                    message=f"Quantity is missing for {product['name']} ({product['pack_size']}).",
                    line_index=idx,
                    sku_id=str(sku_id),
                )
            )
            continue

        qty = int(qty_raw)
        if qty <= 0 or line_issue == LineIssueCode.INVALID_QUANTITY.value:
            issues.append(
                ValidationIssue(
                    code=ValidationIssueCode.INVALID_QUANTITY,
                    severity=ValidationIssueSeverity.BLOCKING,
                    message=f"Quantity must be positive for {product['name']}.",
                    line_index=idx,
                    sku_id=str(sku_id),
                )
            )
            continue

        if not unit or not str(unit).strip() or line_issue in {
            LineIssueCode.MISSING_UNIT.value,
            LineIssueCode.AMBIGUOUS_UNIT.value,
        }:
            issues.append(
                ValidationIssue(
                    code=ValidationIssueCode.OTHER,
                    severity=ValidationIssueSeverity.BLOCKING,
                    message=f"Unit/pack is missing or ambiguous for {product['name']} ({product['pack_size']}).",
                    line_index=idx,
                    sku_id=str(sku_id),
                )
            )
            continue

        stock = int(product["stock"])
        total_qty_by_sku[str(sku_id)] = total_qty_by_sku.get(str(sku_id), 0) + qty
        cumulative_qty = total_qty_by_sku[str(sku_id)]

        if stock == 0:
            issues.append(
                ValidationIssue(
                    code=ValidationIssueCode.OUT_OF_STOCK,
                    severity=ValidationIssueSeverity.BLOCKING,
                    message=f"{product['name']} ({product['pack_size']}) is out of stock.",
                    line_index=idx,
                    sku_id=str(sku_id),
                )
            )
        elif cumulative_qty > stock:
            issues.append(
                ValidationIssue(
                    code=ValidationIssueCode.INSUFFICIENT_STOCK,
                    severity=ValidationIssueSeverity.BLOCKING,
                    message=(
                        f"Only {stock} {product['unit']}(s) available for "
                        f"{product['name']} ({product['pack_size']}), requested {cumulative_qty}."
                    ),
                    line_index=idx,
                    sku_id=str(sku_id),
                )
            )

        max_qty = product.get("max_qty_per_order")
        if max_qty is not None and cumulative_qty > int(max_qty):
            issues.append(
                ValidationIssue(
                    code=ValidationIssueCode.EXCEEDS_SKU_MAX_QTY,
                    severity=ValidationIssueSeverity.BLOCKING,
                    message=(
                        f"Requested {cumulative_qty} exceeds max {max_qty} per order "
                        f"for {product['name']} ({product['pack_size']})."
                    ),
                    line_index=idx,
                    sku_id=str(sku_id),
                )
            )
            risky_staff_review = True

        usual_qty = usual_qty_by_sku.get(str(sku_id))
        if usual_qty is not None and usual_qty > Decimal("0"):
            threshold = usual_qty * large_order_multiplier
            if Decimal(cumulative_qty) > threshold:
                issues.append(
                    ValidationIssue(
                        code=ValidationIssueCode.LARGE_ORDER,
                        severity=ValidationIssueSeverity.WARNING,
                        message=(
                            f"Quantity {cumulative_qty} for {product['name']} exceeds usual "
                            f"order {usual_qty.quantize(Decimal('0.01'))} x {large_order_multiplier}."
                        ),
                        line_index=idx,
                        sku_id=str(sku_id),
                    )
                )
                risky_staff_review = True

        unit_price = Decimal(str(product["price"]))
        tax_rate = Decimal(str(product["tax_rate"]))
        line_subtotal = _q2(unit_price * qty)
        line_tax = _q2(line_subtotal * tax_rate)
        line_total = _q2(line_subtotal + line_tax)
        priced_lines.append(
            OrderDraftLine(
                sku_id=str(sku_id),
                product_name=str(product["name"]),
                quantity=qty,
                unit=str(product["unit"]),
                unit_price=unit_price,
                tax_rate=tax_rate,
                line_subtotal=line_subtotal,
                line_tax=line_tax,
                line_total=line_total,
            )
        )

    subtotal = _q2(sum((item.line_subtotal for item in priced_lines), Decimal("0.00")))
    tax_total = _q2(sum((item.line_tax for item in priced_lines), Decimal("0.00")))
    grand_total = _q2(subtotal + tax_total)

    max_order_total = Decimal(str(shop["max_order_total"]))
    credit_limit = Decimal(str(shop["credit_limit"]))
    balance_due = Decimal(str(shop.get("balance_due", "0.00")))

    if grand_total > max_order_total:
        issues.append(
            ValidationIssue(
                code=ValidationIssueCode.EXCEEDS_ORDER_LIMIT,
                severity=ValidationIssueSeverity.BLOCKING,
                message=(
                    f"Order total {currency} {grand_total} exceeds per-order limit "
                    f"{currency} {max_order_total}."
                ),
            )
        )
        risky_staff_review = True

    if balance_due + grand_total > credit_limit:
        issues.append(
            ValidationIssue(
                code=ValidationIssueCode.EXCEEDS_CREDIT_LIMIT,
                severity=ValidationIssueSeverity.BLOCKING,
                message=(
                    f"Balance {currency} {balance_due} + order {currency} {grand_total} "
                    f"exceeds credit limit {currency} {credit_limit}."
                ),
            )
        )
        risky_staff_review = True

    has_blocking = any(issue.severity == ValidationIssueSeverity.BLOCKING for issue in issues)
    if risky_staff_review:
        route: RouteDecision = "staff_review"
        draft_status = OrderDraftStatus.AWAITING_STAFF
    elif has_blocking:
        if clarify_rounds >= max_clarify_rounds:
            route = "staff_review"
            draft_status = OrderDraftStatus.AWAITING_STAFF
        else:
            route = "clarify"
            draft_status = OrderDraftStatus.NEEDS_CLARIFICATION
    else:
        route = "shop_confirm"
        draft_status = OrderDraftStatus.AWAITING_CONFIRMATION

    priced_draft: OrderDraft | None = None
    if priced_lines or draft_status not in {
        OrderDraftStatus.AWAITING_CONFIRMATION,
        OrderDraftStatus.CONFIRMED,
    }:
        priced_draft = OrderDraft(
            draft_id=draft_id,
            shop_id=str(shop["shop_id"]),
            status=draft_status,
            lines=priced_lines,
            currency=currency,
            subtotal=subtotal,
            tax_total=tax_total,
            grand_total=grand_total,
            delivery_date=effective_date,
            notes=notes,
            issues=issues,
            clarify_rounds=clarify_rounds,
        )

    return ValidationOutcome(
        priced_draft=priced_draft,
        issues=issues,
        route=route,
        effective_delivery_date=effective_date,
        cutoff_moved=cutoff_moved,
    )
