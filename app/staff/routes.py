from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from langgraph.types import Command
from pydantic import ValidationError

from app.schemas import StaffDecision, StaffDecisionAction
from app.staff.auth import require_staff_user
from app.staff.service import (
    parse_and_price_edited_lines,
    render_orders_csv,
    today_utc_bounds,
)
from app.staff.store import StaffDashboardStore

_TEMPLATES_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

router = APIRouter(
    prefix="/staff",
    dependencies=[Depends(require_staff_user)],
)


async def _fetch_bridge_health(request: Request) -> dict[str, Any]:
    health_fn = getattr(request.app.state, "bridge_health_fn", None)
    if health_fn is not None:
        return await health_fn()
    client = getattr(request.app.state, "whatsapp_client", None)
    get_health = getattr(client, "get_health", None)
    if get_health is not None:
        return await get_health()
    return {"connected": False, "connection": "unknown", "error": "Health check unavailable"}


async def _fetch_bridge_qr(request: Request) -> dict[str, Any]:
    client = getattr(request.app.state, "whatsapp_client", None)
    get_qr = getattr(client, "get_qr", None)
    if get_qr is not None:
        return await get_qr()
    return {
        "connected": False,
        "connection": "unavailable",
        "has_qr": False,
        "qr_svg": None,
        "updated_at": None,
        "error": "QR endpoint unavailable",
    }


def _now_utc(request: Request) -> datetime:
    now_fn = getattr(request.app.state, "now_fn", None)
    return now_fn() if now_fn is not None else datetime.now(timezone.utc)


def _get_store(request: Request) -> StaffDashboardStore:
    store = getattr(request.app.state, "staff_store", None)
    if store is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Staff dashboard store is not configured",
        )
    return store


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
@router.get("/needs-attention", response_class=HTMLResponse)
async def needs_attention(request: Request) -> HTMLResponse:
    store = _get_store(request)
    queue_items = await store.list_open_queue()
    unanswered_drafts = await store.list_unanswered_drafts()
    error_count = sum(1 for item in queue_items if item.get("reason_code") == "unhandled_error")
    bridge_health = await _fetch_bridge_health(request)
    return templates.TemplateResponse(
        request=request,
        name="needs_attention.html",
        context={
            "active_tab": "needs_attention",
            "bridge_health": bridge_health,
            "queue_items": queue_items,
            "unanswered_drafts": unanswered_drafts,
            "error_count": error_count,
            "notice": request.query_params.get("notice"),
            "error": request.query_params.get("error"),
        },
    )


@router.post("/cases/dismiss-errors")
async def dismiss_error_cases(
    request: Request,
    staff_user: Annotated[str, Depends(require_staff_user)],
) -> RedirectResponse:
    store = _get_store(request)
    await store.dismiss_open_errors(assigned_to=staff_user)
    return RedirectResponse(
        url="/staff/needs-attention?notice=dismissed_errors",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/cases/{item_id}", response_class=HTMLResponse)
async def case_view(request: Request, item_id: int) -> HTMLResponse:
    store = _get_store(request)
    case = await store.get_case(item_id)
    if case is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Case not found")

    shop = await store.get_shop(case["shop_id"]) if case.get("shop_id") else None
    details = case.get("details_json") or case.get("details") or {}
    draft = details.get("draft") or {}
    catalogue = await store.list_catalogue()

    media_items: list[dict[str, str]] = []
    candidate_msg_ids: list[str] = []
    if case.get("message_id"):
        candidate_msg_ids.append(str(case["message_id"]))
    for msg_id in details.get("message_ids") or []:
        if msg_id:
            candidate_msg_ids.append(str(msg_id))
    for followup in details.get("followup_messages") or []:
        if followup.get("message_id"):
            candidate_msg_ids.append(str(followup["message_id"]))
    seen_ids: set[str] = set()
    for msg_id in candidate_msg_ids:
        if msg_id in seen_ids:
            continue
        seen_ids.add(msg_id)
        media = await store.get_media(msg_id)
        if media is not None:
            mime = str(media["media_content_type"])
            media_items.append(
                {
                    "message_id": msg_id,
                    "mime_type": mime,
                    "kind": "audio" if mime.startswith("audio/") else "image",
                }
            )

    bridge_health = await _fetch_bridge_health(request)
    parsed_lines = list(draft.get("lines") or [])
    transcript = details.get("transcript") or (details.get("parsed_order") or {}).get("transcript")

    return templates.TemplateResponse(
        request=request,
        name="case_view.html",
        context={
            "active_tab": "needs_attention",
            "bridge_health": bridge_health,
            "case": case,
            "shop": shop,
            "details": details,
            "draft": draft,
            "parsed_lines": parsed_lines,
            "transcript": transcript,
            "media_items": media_items,
            "catalogue": catalogue,
            "notice": request.query_params.get("notice"),
            "error": request.query_params.get("error"),
        },
    )


@router.post("/cases/{item_id}/decide")
async def decide_case(
    request: Request,
    item_id: int,
    staff_user: Annotated[str, Depends(require_staff_user)],
) -> RedirectResponse:
    store = _get_store(request)
    case = await store.get_case(item_id)
    if case is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Case not found")

    form = await request.form()
    raw_action = str(form.get("action", "")).strip()
    note = str(form.get("note", "")).strip() or None
    reply_text = str(form.get("reply_text", "")).strip() or None

    try:
        action = StaffDecisionAction(raw_action)
        decision = StaffDecision(
            queue_item_id=item_id,
            action=action,
            decided_by=staff_user,
            note=note,
            reply_text=reply_text,
            decided_at=_now_utc(request),
        )
    except (ValueError, ValidationError) as exc:
        return RedirectResponse(
            url=f"/staff/cases/{item_id}?error={quote(str(exc))}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    is_shop_registration = case.get("reason_code") == "shop_registration"
    reg_payload: dict[str, Any] | None = None
    if is_shop_registration and decision.action in {
        StaffDecisionAction.APPROVE,
        StaffDecisionAction.APPROVE_WITH_NOTE,
    }:
        shop_name = str(form.get("shop_name", "")).strip()
        currency = str(form.get("currency", "")).strip().upper()
        raw_credit = str(form.get("credit_limit", "")).strip()
        raw_max_order = str(form.get("max_order_total", "")).strip()
        try:
            credit_limit = Decimal(raw_credit)
            max_order_total = Decimal(raw_max_order)
        except InvalidOperation:
            return RedirectResponse(
                url=f"/staff/cases/{item_id}?error={quote('Credit limit and max order total must be valid numbers.')}",
                status_code=status.HTTP_303_SEE_OTHER,
            )
        if not shop_name or not currency or credit_limit < 0 or max_order_total < 0:
            return RedirectResponse(
                url=f"/staff/cases/{item_id}?error={quote('Shop name, currency, and non-negative limits are required.')}",
                status_code=status.HTTP_303_SEE_OTHER,
            )
        reg_payload = {
            "shop_id": f"SHP-{uuid.uuid4().hex[:8].upper()}",
            "phone": str(case["phone"]),
            "chat_id": case.get("chat_id"),
            "shop_name": shop_name,
            "currency": currency,
            "credit_limit": credit_limit,
            "max_order_total": max_order_total,
        }

    details = case.get("details_json") or case.get("details") or {}
    draft = details.get("draft") or {}

    # Validate edited lines BEFORE atomically claiming/resolving the case so an
    # invalid form edit never hides an unresolved item from /staff/needs-attention.
    parsed_edit: tuple[list[dict[str, Any]], Decimal, Decimal, Decimal] | None = None
    resolved_currency: str | None = str(draft["currency"]) if draft.get("currency") else None
    if not is_shop_registration and decision.action in {
        StaffDecisionAction.APPROVE,
        StaffDecisionAction.APPROVE_WITH_NOTE,
    }:
        sku_ids = [str(v) for v in form.getlist("sku_id")]
        quantities = [str(v) for v in form.getlist("quantity")]
        removals = {str(v) for v in form.getlist("remove_index")}
        if sku_ids:
            catalogue = await store.list_catalogue()
            catalogue_by_sku = {str(p["sku_id"]): p for p in catalogue}
            try:
                parsed_edit = parse_and_price_edited_lines(
                    sku_ids=sku_ids,
                    quantities=quantities,
                    removals=removals,
                    catalogue_by_sku=catalogue_by_sku,
                )
            except ValueError as exc:
                return RedirectResponse(
                    url=f"/staff/cases/{item_id}?error={quote(str(exc))}",
                    status_code=status.HTTP_303_SEE_OTHER,
                )
            if parsed_edit[0] and not resolved_currency:
                first_sku = str(parsed_edit[0][0]["sku_id"])
                db_currency = str(catalogue_by_sku[first_sku].get("currency") or "").strip()
                if not db_currency:
                    return RedirectResponse(
                        url=f"/staff/cases/{item_id}?error={quote('Order currency is missing from draft and catalogue.')}",
                        status_code=status.HTTP_303_SEE_OTHER,
                    )
                resolved_currency = db_currency

    # Double-submission guard: atomic DB claim on open/in_review only.
    new_status = "rejected" if decision.action == StaffDecisionAction.REJECT else "resolved"
    claimed = await store.claim_and_resolve_case(
        item_id,
        status=new_status,
        assigned_to=staff_user,
        resolution_action=decision.action.value,
        resolution_note=decision.note or decision.reply_text,
    )
    if claimed is None:
        return RedirectResponse(
            url=f"/staff/cases/{item_id}?notice=already_handled",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    if is_shop_registration:
        if reg_payload is not None:
            activated = await store.create_shop_from_registration(**reg_payload)
            wa_client = getattr(request.app.state, "whatsapp_client", None)
            chat_id = reg_payload.get("chat_id") or activated.get("chat_id")
            if wa_client is not None and chat_id:
                welcome = decision.reply_text or (
                    f"Your shop '{activated['shop_name']}' is now registered and active. "
                    "You can send your order or ask about stock and prices anytime."
                )
                try:
                    await wa_client.send_text(str(chat_id), welcome)
                except Exception as exc:  # noqa: BLE001 — never hide send failure from staff
                    return RedirectResponse(
                        url=f"/staff/cases/{item_id}?error={quote(f'Shop activated, but WhatsApp notification failed: {exc}')}",
                        status_code=status.HTTP_303_SEE_OTHER,
                    )
        return RedirectResponse(
            url=f"/staff/cases/{item_id}?notice=decision_saved",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    edited_lines_payload: dict[str, Any] | None = None
    if parsed_edit is not None:
        priced_lines, subtotal, tax_total, grand_total = parsed_edit
        if priced_lines and case.get("order_id") and case.get("shop_id") and resolved_currency:
            currency = resolved_currency
            draft_version = int(details.get("draft_version") or 1) + 1
            await store.update_draft_for_approval(
                draft_id=str(case["order_id"]),
                shop_id=str(case["shop_id"]),
                source_message_id=case.get("message_id"),
                currency=currency,
                subtotal=subtotal,
                tax_total=tax_total,
                grand_total=grand_total,
                delivery_date=None,
                notes=decision.note,
                draft_version=draft_version,
                lines=priced_lines,
            )
            edited_lines_payload = {
                **draft,
                "currency": currency,
                "subtotal": str(subtotal),
                "tax_total": str(tax_total),
                "grand_total": str(grand_total),
                "lines": [
                    {
                        **line,
                        "unit_price": str(line["unit_price"]),
                        "tax_rate": str(line["tax_rate"]),
                        "line_subtotal": str(line["line_subtotal"]),
                        "line_tax": str(line["line_tax"]),
                        "line_total": str(line["line_total"]),
                    }
                    for line in priced_lines
                ],
            }

    # Resume paused LangGraph staff_review interrupt with validated StaffDecision.
    # Never fall back to an unrelated open thread when resolving unhandled_error rows.
    graph = getattr(request.app.state, "graph", None)
    thread_id: str | None = details.get("thread_id")
    if (
        thread_id is None
        and case.get("shop_id")
        and case.get("reason_code") != "unhandled_error"
    ):
        thread_id = await store.get_open_thread_id(str(case["shop_id"]))

    if graph is not None and thread_id:
        config = {"configurable": {"thread_id": thread_id}}
        try:
            if edited_lines_payload is not None:
                await graph.aupdate_state(config, {"priced_draft": edited_lines_payload})
            await graph.ainvoke(Command(resume=decision.model_dump(mode="json")), config)
        except Exception as exc:  # noqa: BLE001 — never hide bridge send failure from staff
            return RedirectResponse(
                url=f"/staff/cases/{item_id}?error={quote(f'Decision saved, but WhatsApp send/resume failed: {exc}')}",
                status_code=status.HTTP_303_SEE_OTHER,
            )
    elif decision.reply_text:
        wa_client = getattr(request.app.state, "whatsapp_client", None)
        chat_id = case.get("chat_id")
        if wa_client is not None and chat_id:
            try:
                await wa_client.send_text(str(chat_id), decision.reply_text)
            except Exception as exc:  # noqa: BLE001 — never hide bridge send failure from staff
                return RedirectResponse(
                    url=f"/staff/cases/{item_id}?error={quote(f'Decision saved, but WhatsApp send failed: {exc}')}",
                    status_code=status.HTTP_303_SEE_OTHER,
                )
        else:
            return RedirectResponse(
                url=f"/staff/cases/{item_id}?error={quote('Decision saved, but no WhatsApp chat_id is recorded for this case.')}",
                status_code=status.HTTP_303_SEE_OTHER,
            )

    return RedirectResponse(
        url=f"/staff/cases/{item_id}?notice=decision_saved",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/media/{message_id}")
async def serve_case_media(request: Request, message_id: str) -> Response:
    store = _get_store(request)
    media = await store.get_media(message_id)
    if media is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Media not found")
    return Response(
        content=bytes(media["media_bytes"]),
        media_type=str(media["media_content_type"]),
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.get("/wa-qr", response_class=HTMLResponse)
async def whatsapp_qr_page(request: Request) -> HTMLResponse:
    qr_state = await _fetch_bridge_qr(request)
    bridge_health = await _fetch_bridge_health(request)
    return templates.TemplateResponse(
        request=request,
        name="wa_qr.html",
        context={
            "active_tab": "wa_qr",
            "bridge_health": bridge_health,
            "qr_state": qr_state,
            "cache_bust": int(_now_utc(request).timestamp()),
            "notice": request.query_params.get("notice"),
            "error": request.query_params.get("error"),
        },
    )


@router.get("/wa-qr.svg")
async def whatsapp_qr_svg(request: Request) -> Response:
    qr_state = await _fetch_bridge_qr(request)
    qr_svg = qr_state.get("qr_svg")
    if not qr_state.get("has_qr") or not isinstance(qr_svg, str):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No QR code available")
    return Response(
        content=qr_svg,
        media_type="image/svg+xml",
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/orders", response_class=HTMLResponse)
async def todays_orders(request: Request) -> HTMLResponse:
    store = _get_store(request)
    settings = request.app.state.settings
    start_utc, end_utc, iso_date = today_utc_bounds(settings.tzinfo, lambda: _now_utc(request))
    orders = await store.list_orders_for_day(start_utc=start_utc, end_utc=end_utc)
    bridge_health = await _fetch_bridge_health(request)
    return templates.TemplateResponse(
        request=request,
        name="orders.html",
        context={
            "active_tab": "orders",
            "bridge_health": bridge_health,
            "today_iso": iso_date,
            "orders": orders,
            "notice": request.query_params.get("notice"),
            "error": request.query_params.get("error"),
        },
    )


@router.get("/orders.csv")
async def export_orders_csv(request: Request) -> Response:
    store = _get_store(request)
    settings = request.app.state.settings
    start_utc, end_utc, iso_date = today_utc_bounds(settings.tzinfo, lambda: _now_utc(request))
    orders = await store.list_orders_for_day(start_utc=start_utc, end_utc=end_utc)
    csv_text = render_orders_csv(orders)
    return Response(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="orders-{iso_date}.csv"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/orders/{order_id}/dispatch")
async def dispatch_order(
    request: Request,
    order_id: str,
    staff_user: Annotated[str, Depends(require_staff_user)],
) -> RedirectResponse:
    store = _get_store(request)
    updated = await store.mark_dispatched(order_id, staff_user=staff_user)
    if updated is None:
        return RedirectResponse(
            url="/staff/orders?notice=already_dispatched",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    return RedirectResponse(
        url="/staff/orders?notice=marked_dispatched",
        status_code=status.HTTP_303_SEE_OTHER,
    )
