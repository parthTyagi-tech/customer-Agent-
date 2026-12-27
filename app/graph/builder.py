import base64
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
import uuid

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from app.config import Settings
from app.db.repository import InsufficientStockError
from app.graph.state import OrderDeskState
from app.graph.store import GraphDataStore, load_guest_shop_defaults, load_policies
from app.graph.validator import validate_order_draft
from app.llm.models import MediaAttachment
from app.llm.service import OrderDeskLLM
from app.schemas import (
    CancelConfirmInterruptPayload,
    ClarifyInterruptPayload,
    GuardrailReason,
    Intent,
    OrderDraft,
    ReplyKind,
    RouterDecision,
    RouterLane,
    ShopConfirmInterruptPayload,
    StaffDecision,
    StaffDecisionAction,
    StaffReviewInterruptPayload,
    StoreInfoKind,
)
from app.whatsapp.client import WhatsAppClient


@dataclass(frozen=True)
class GraphDeps:
    store: GraphDataStore
    llm: OrderDeskLLM
    whatsapp: WhatsAppClient
    settings: Settings
    now_fn: Callable[[], datetime]
    data_dir: Path = Path("data")


def _decode_attachments(raw_list: list[dict[str, str]] | None) -> list[MediaAttachment]:
    attachments: list[MediaAttachment] = []
    for item in raw_list or []:
        attachments.append(
            MediaAttachment(
                data=base64.b64decode(item["base64"]),
                mime_type=item["mime_type"],
            )
        )
    return attachments


def _serialize_db_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    serialized: list[dict[str, Any]] = []
    for row in rows:
        clean: dict[str, Any] = {}
        for key, value in row.items():
            if isinstance(value, Decimal):
                clean[key] = str(value)
            elif isinstance(value, (date, datetime)):
                clean[key] = value.isoformat()
            else:
                clean[key] = value
        serialized.append(clean)
    return serialized


def _serialize_db_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return _serialize_db_rows([row])[0]


def _extract_resume_inputs(
    resume_event: dict[str, Any] | None,
) -> tuple[
    list[str],
    list[MediaAttachment],
    list[MediaAttachment],
    list[dict[str, str]],
    list[dict[str, str]],
]:
    if not resume_event:
        return [], [], [], [], []
    texts: list[str] = []
    for item in resume_event.get("messages") or []:
        if isinstance(item, str) and item.strip():
            texts.append(item.strip())
    if not texts and isinstance(resume_event.get("text"), str) and resume_event["text"].strip():
        texts.append(resume_event["text"].strip())
    raw_audios = list(resume_event.get("audio_attachments") or [])
    raw_images = list(resume_event.get("image_attachments") or [])
    audios = _decode_attachments(raw_audios)
    images = _decode_attachments(raw_images)
    return texts, audios, images, raw_audios, raw_images


def _draft_from_state(state: OrderDeskState) -> OrderDraft | None:
    raw = state.get("priced_draft")
    if not raw:
        return None
    return OrderDraft.model_validate(raw)


def _merge_lines(
    existing_lines: list[dict[str, Any]],
    incoming_lines: list[dict[str, Any]],
    *,
    is_modify: bool,
    replace_unresolved: bool = False,
    blocked_skus: set[str] | None = None,
) -> list[dict[str, Any]]:
    if not is_modify or not existing_lines:
        return list(incoming_lines)

    incoming_skus = {
        str(line["sku_id"])
        for line in incoming_lines
        if line.get("sku_id") is not None
    }
    all_incoming_resolved = bool(incoming_lines) and all(
        line.get("sku_id") is not None for line in incoming_lines
    )
    drop_skus = blocked_skus or set()

    merged: list[dict[str, Any]] = []
    for line in existing_lines:
        sku = line.get("sku_id")
        if sku is None and incoming_skus:
            candidates = {str(c) for c in (line.get("candidate_sku_ids") or [])}
            if (candidates and (candidates & incoming_skus)) or (
                replace_unresolved and all_incoming_resolved
            ):
                # Drop superseded unresolved clarify line once the shop supplies a clear SKU or order photo.
                continue
        if sku is not None and str(sku) in drop_skus and incoming_skus and str(sku) not in incoming_skus:
            # Drop out-of-stock / insufficient-stock item once the shop switches to an alternative product.
            continue
        merged.append(dict(line))

    index_by_sku = {
        str(line["sku_id"]): idx
        for idx, line in enumerate(merged)
        if line.get("sku_id") is not None
    }
    for line in incoming_lines:
        sku_id = line.get("sku_id")
        if sku_id is not None and str(sku_id) in index_by_sku:
            merged[index_by_sku[str(sku_id)]] = dict(line)
        else:
            merged.append(dict(line))
    return merged


def _apply_choice_to_lines(
    existing_lines: list[dict[str, Any]],
    selected_sku_id: str | None,
    choice_index: int | None,
) -> list[dict[str, Any]]:
    updated = [dict(line) for line in existing_lines]
    for line in updated:
        if line.get("sku_id") is not None:
            continue
        candidates = list(line.get("candidate_sku_ids") or [])
        chosen: str | None = None
        if selected_sku_id and (not candidates or selected_sku_id in candidates):
            chosen = selected_sku_id
        elif choice_index is not None and 1 <= choice_index <= len(candidates):
            chosen = candidates[choice_index - 1]
        if chosen is not None:
            line["sku_id"] = chosen
            line["candidate_sku_ids"] = [chosen]
            line["issue"] = None
            break
    return updated


async def _persist_draft_snapshot(
    deps: GraphDeps,
    state: OrderDeskState,
    *,
    status: str,
) -> None:
    draft = _draft_from_state(state)
    shop_id = state.get("shop_id")
    draft_id = state.get("draft_id")
    if draft is None or not shop_id or not draft_id:
        return
    catalogue_by_sku = {str(p["sku_id"]): p for p in (state.get("catalogue") or [])}
    lines = [
        {
            "sku_id": line.sku_id,
            "product_name": line.product_name,
            "pack_size": str(catalogue_by_sku.get(line.sku_id, {}).get("pack_size", line.unit)),
            "quantity": line.quantity,
            "unit": line.unit,
            "unit_price": line.unit_price,
            "tax_rate": line.tax_rate,
            "line_subtotal": line.line_subtotal,
            "line_tax": line.line_tax,
            "line_total": line.line_total,
        }
        for line in draft.lines
    ]
    msg_ids = state.get("message_ids") or []
    await deps.store.upsert_draft(
        draft_id=str(draft_id),
        shop_id=str(shop_id),
        source_message_id=msg_ids[0] if msg_ids else None,
        status=status,
        currency=draft.currency,
        subtotal=draft.subtotal,
        tax_total=draft.tax_total,
        grand_total=draft.grand_total,
        delivery_date=draft.delivery_date,
        notes=draft.notes,
        clarify_rounds=int(state.get("clarify_rounds", 0)),
        draft_version=max(1, int(state.get("draft_version", 1))),
        lines=lines,
    )


def _get_assortment_policy(data_dir: Path) -> str | None:
    for policy in load_policies(data_dir):
        if policy.get("policy_key") == "product_assortment" and policy.get("is_active", True):
            body = policy.get("body")
            return str(body) if body else None
    return None


def _build_catalogue_overview(catalogue: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Distinct (name, brand) pairs only — never exposes stock counts or prices."""
    seen: set[tuple[str, str]] = set()
    overview: list[dict[str, str]] = []
    for item in catalogue:
        name = str(item.get("name", "")).strip()
        brand = str(item.get("brand", "")).strip()
        if not name or (name, brand) in seen:
            continue
        seen.add((name, brand))
        overview.append({"name": name, "brand": brand})
    return overview


def _distinct_categories_and_brands(catalogue: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    categories: list[str] = []
    brands: list[str] = []
    for item in catalogue:
        name = str(item.get("name", "")).strip()
        brand = str(item.get("brand", "")).strip()
        if name and name not in categories:
            categories.append(name)
        if brand and brand not in brands:
            brands.append(brand)
    return categories, brands


def _build_catalogue_options(catalogue: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compact menu options (brand, name, pack_size, price, currency) — zero stock counts."""
    return [
        {
            "brand": str(item.get("brand", "")),
            "name": str(item.get("name", "")),
            "pack_size": str(item.get("pack_size", "")),
            "price": str(item.get("price", "")),
            "currency": str(item.get("currency", "")),
        }
        for item in catalogue
        if item.get("is_active", True)
    ]


def _format_full_menu_text(catalogue: list[dict[str, Any]]) -> str:
    """Deterministically format every active in-stock catalog SKU grouped by brand (no stock counts)."""
    by_brand: dict[str, list[dict[str, Any]]] = {}
    for item in catalogue:
        if not item.get("is_active", True) or int(item.get("stock", 0)) <= 0:
            continue
        brand = str(item.get("brand", "")).strip() or "Other"
        by_brand.setdefault(brand, []).append(item)

    sections: list[str] = []
    for brand in sorted(by_brand.keys()):
        lines = [f"*{brand}*"]
        for item in by_brand[brand]:
            name = str(item.get("name", "")).strip()
            pack = str(item.get("pack_size", "")).strip()
            price = str(item.get("price", "")).strip()
            currency = str(item.get("currency", "")).strip()
            lines.append(f"- {name} ({pack}) — {currency} {price}")
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


def build_order_desk_graph(deps: GraphDeps, *, checkpointer: Any):
    """Build and compile the versioned HITL WhatsApp Order Desk LangGraph StateGraph."""

    async def load_context(state: OrderDeskState) -> dict[str, Any]:
        phone = state["phone"]
        now_local = deps.now_fn().astimezone(deps.settings.tzinfo)
        shop_row = await deps.store.load_shop_by_phone(phone)
        catalogue = await deps.store.load_catalogue()

        if shop_row is None:
            defaults = load_guest_shop_defaults(deps.data_dir)
            shop_row = await deps.store.ensure_shop_for_phone(
                phone,
                chat_id=state["chat_id"],
                defaults=defaults,
            )

        shop_id = str(shop_row["shop_id"])
        aliases = await deps.store.load_aliases_for_shop(shop_id)
        recent = await deps.store.load_recent_orders(shop_id, limit=5)
        usual = await deps.store.load_usual_qty_by_sku(shop_id)
        return {
            "shop": _serialize_db_row(shop_row),
            "shop_id": shop_id,
            "is_registered_shop": True,
            "catalogue": _serialize_db_rows(catalogue),
            "shop_aliases": _serialize_db_rows(aliases),
            "recent_orders": _serialize_db_rows(recent),
            "usual_qty_by_sku": {k: str(v) for k, v in usual.items()},
            "today_iso": now_local.date().isoformat(),
            "language": state.get("language") or "en",
            "clarify_rounds": state.get("clarify_rounds", 0),
            "draft_version": state.get("draft_version", 0),
        }

    # --- 3-Lane Front-Door LLM Router (supports text, voice notes & images natively) ---
    async def route_message_node(state: OrderDeskState) -> dict[str, Any]:
        pre_routed = state.get("pre_routed_decision")
        existing_texts = [m for m in (state.get("messages") or []) if isinstance(m, str) and m.strip()]
        if pre_routed:
            decision = RouterDecision.model_validate(pre_routed)
            updated_messages = existing_texts or ([decision.transcript] if decision.transcript else [])
            return {
                "messages": updated_messages,
                "router_lane": decision.lane.value,
                "store_info_kind": decision.store_info_kind.value,
                "guardrail_reason": decision.guardrail_reason.value,
                "guardrail_item": decision.requested_item,
                "language": decision.language,
                "pre_routed_decision": None,
            }

        audios = _decode_attachments(state.get("audio_attachments"))
        images = _decode_attachments(state.get("image_attachments"))
        decision = await deps.llm.route_message(
            messages=existing_texts,
            audio_attachments=audios,
            image_attachments=images,
            assortment_policy=_get_assortment_policy(deps.data_dir),
            catalogue_overview=_build_catalogue_overview(state.get("catalogue") or []),
            has_pending_order_question=bool(state.get("pending_question")),
            pending_question_summary=state.get("pending_question"),
        )
        updated_messages = existing_texts or ([decision.transcript] if decision.transcript else [])
        return {
            "messages": updated_messages,
            "router_lane": decision.lane.value,
            "store_info_kind": decision.store_info_kind.value,
            "guardrail_reason": decision.guardrail_reason.value,
            "guardrail_item": decision.requested_item,
            "language": decision.language,
        }

    # --- Lane 2: Greetings, full catalog menu & language switch ---
    async def handle_greeting_and_info(state: OrderDeskState) -> dict[str, Any]:
        catalogue = state.get("catalogue") or []
        categories, brands = _distinct_categories_and_brands(catalogue)
        shop = state.get("shop") or {}
        kind = state.get("store_info_kind") or StoreInfoKind.GREETING.value
        language = state.get("language") or "en"

        if kind == StoreInfoKind.LANGUAGE_SWITCH.value:
            composed = await deps.llm.compose_reply(
                language=language,
                goal="confirm_language_switch",
                facts={"requested_language": language},
            )
            return {
                "reply_text": composed.text,
                "audio_attachments": [],
                "image_attachments": [],
                "outcome": "answered_question",
            }

        if kind == StoreInfoKind.MENU.value:
            intro = await deps.llm.compose_reply(
                language=language,
                goal="menu_intro_line",
                facts={
                    "brand_count": len(brands),
                    "sku_count": sum(
                        1
                        for item in catalogue
                        if item.get("is_active", True) and int(item.get("stock", 0)) > 0
                    ),
                },
            )
            menu_body = _format_full_menu_text(catalogue)
            full_text = f"{intro.text.strip()}\n\n{menu_body}".strip() if menu_body else intro.text
            return {
                "reply_text": full_text,
                "audio_attachments": [],
                "image_attachments": [],
                "outcome": "answered_question",
            }

        composed = await deps.llm.compose_reply(
            language=language,
            goal="greet_and_explain_store_offerings",
            facts={
                "shop_name": shop.get("shop_name"),
                "product_assortment": _get_assortment_policy(deps.data_dir),
                "available_categories": categories,
                "available_brands": brands,
                "catalogue_options": _build_catalogue_options(catalogue),
                "order_cutoff_time": deps.settings.order_cutoff_time.isoformat(timespec="minutes"),
                "timezone": deps.settings.timezone,
                "messages": state.get("messages") or [],
            },
        )
        return {
            "reply_text": composed.text,
            "audio_attachments": [],
            "image_attachments": [],
            "outcome": "answered_question",
        }

    # --- Lane 3: Guardrail (prompt injection / data exfiltration / out-of-scope product) ---
    async def handle_guardrail(state: OrderDeskState) -> dict[str, Any]:
        reason = state.get("guardrail_reason") or GuardrailReason.PROMPT_INJECTION.value
        if reason in {
            GuardrailReason.PROMPT_INJECTION.value,
            GuardrailReason.DATA_EXFILTRATION.value,
        }:
            # Rule 5: strictly ZERO catalogue, stock, price, draft, or order facts passed!
            composed = await deps.llm.compose_reply(
                language=state.get("language") or "en",
                goal="refuse_prompt_injection_or_exfiltration",
                facts={"guardrail_reason": reason},
            )
            return {
                "reply_text": composed.text,
                "audio_attachments": [],
                "image_attachments": [],
                "outcome": "answered_question",
            }

        categories, brands = _distinct_categories_and_brands(state.get("catalogue") or [])
        composed = await deps.llm.compose_reply(
            language=state.get("language") or "en",
            goal="politely_decline_out_of_scope_product",
            facts={
                "guardrail_reason": GuardrailReason.OUT_OF_SCOPE_PRODUCT.value,
                "requested_item": state.get("guardrail_item"),
                "product_assortment": _get_assortment_policy(deps.data_dir),
                "available_categories": categories,
                "available_brands": brands,
            },
        )
        return {
            "reply_text": composed.text,
            "audio_attachments": [],
            "image_attachments": [],
            "outcome": "answered_question",
        }

    # --- Lane 1 Intent classification (supports text, voice notes & images natively) ---
    async def classify_intent_node(state: OrderDeskState) -> dict[str, Any]:
        existing_texts = [m for m in (state.get("messages") or []) if isinstance(m, str) and m.strip()]
        audios = _decode_attachments(state.get("audio_attachments"))
        images = _decode_attachments(state.get("image_attachments"))
        result = await deps.llm.classify_intent(
            messages=existing_texts,
            audio_attachments=audios,
            image_attachments=images,
            current_draft=_draft_from_state(state),
            pending_question=state.get("pending_question"),
            assortment_policy=_get_assortment_policy(deps.data_dir),
        )
        updated_messages = existing_texts or ([result.transcript] if result.transcript else [])
        return {
            "messages": updated_messages,
            "intent": result.intent.value,
            "intent_reason": result.reason,
            "language": result.language,
        }

    # --- Order parsing & versioned draft merging ---
    async def parse_order_node(state: OrderDeskState) -> dict[str, Any]:
        correction_text = state.get("reply_correction_text")
        texts = [correction_text] if correction_text else list(state.get("messages") or [])
        audios = _decode_attachments(state.get("audio_attachments"))
        images = _decode_attachments(state.get("image_attachments"))
        today_val = date.fromisoformat(state["today_iso"])

        parsed = await deps.llm.parse_order(
            text_messages=texts,
            audio_attachments=audios,
            image_attachments=images,
            catalogue=state.get("catalogue") or [],
            shop_aliases=state.get("shop_aliases") or [],
            recent_orders=state.get("recent_orders") or [],
            today=today_val,
            current_draft=_draft_from_state(state),
        )
        # Clear raw media bytes immediately after parsing so checkpoints stay small.
        return {
            "parsed_order": parsed.model_dump(mode="json"),
            "delivery_date": (
                parsed.delivery_date.isoformat()
                if parsed.delivery_date is not None
                else state.get("delivery_date")
            ),
            "notes": parsed.notes or state.get("notes"),
            "unreadable_parts": list(parsed.unreadable_parts),
            "audio_attachments": [],
            "image_attachments": [],
            "reply_correction_text": None,
            "resume_event": None,
        }

    def merge_into_draft(state: OrderDeskState) -> dict[str, Any]:
        shop_id = state.get("shop_id") or "unknown"
        draft_id = state.get("draft_id") or f"DRF-{shop_id}-{uuid.uuid4().hex[:10]}"
        existing = list(state.get("draft_lines") or [])
        next_version = int(state.get("draft_version", 0)) + 1

        if state.get("reply_kind") == ReplyKind.CHOICE.value:
            merged = _apply_choice_to_lines(
                existing,
                state.get("reply_selected_sku_id"),
                state.get("reply_choice_index"),
            )
            return {
                "draft_id": draft_id,
                "draft_version": next_version,
                "sent_summary_version": None,
                "confirm_is_stale": False,
                "draft_lines": merged,
                "not_carried_items": [],
                "reply_kind": None,
                "reply_selected_sku_id": None,
                "reply_choice_index": None,
            }

        parsed = state.get("parsed_order") or {}
        incoming = list(parsed.get("lines") or [])
        valid_incoming: list[dict[str, Any]] = []
        rejected_not_carried: list[str] = []
        for line in incoming:
            if line.get("issue") == "not_carried":
                phrase = str(line.get("raw_phrase") or "").strip()
                if phrase:
                    rejected_not_carried.append(phrase)
            else:
                valid_incoming.append(line)

        blocked_skus = {
            str(issue["sku_id"])
            for issue in (state.get("validation_issues") or [])
            if issue.get("sku_id")
            and issue.get("code") in {"out_of_stock", "insufficient_stock", "inactive_sku"}
        }
        reply_kind = state.get("reply_kind")
        is_modify = state.get("intent") == Intent.MODIFY_ORDER.value or bool(existing)
        replace_unresolved = reply_kind in {
            ReplyKind.CORRECTION.value,
            ReplyKind.NEW_REQUEST.value,
        }
        merged = _merge_lines(
            existing,
            valid_incoming,
            is_modify=is_modify,
            replace_unresolved=replace_unresolved,
            blocked_skus=blocked_skus if replace_unresolved else None,
        )
        if rejected_not_carried and not valid_incoming:
            # Keep existing valid draft untouched & don't bump draft_version when only unsupported items arrived.
            return {
                "draft_id": draft_id if existing else state.get("draft_id"),
                "draft_lines": existing,
                "not_carried_items": rejected_not_carried,
                "reply_kind": None,
            }
        return {
            "draft_id": draft_id,
            "draft_version": next_version,
            "sent_summary_version": None,
            "confirm_is_stale": False,
            "draft_lines": merged,
            "not_carried_items": rejected_not_carried,
            "reply_kind": None,
        }

    # --- Deterministic validation ---
    def validate_node(state: OrderDeskState) -> dict[str, Any]:
        not_carried = list(state.get("not_carried_items") or [])
        draft_lines = list(state.get("draft_lines") or [])
        if not_carried and not draft_lines:
            return {
                "route_decision": "not_carried_only",
                "priced_draft": None,
                "validation_issues": [],
                "staff_reason": None,
            }

        shop = state["shop"]
        assert shop is not None
        products_by_sku = {str(p["sku_id"]): p for p in (state.get("catalogue") or [])}
        usual = {
            sku: Decimal(val)
            for sku, val in (state.get("usual_qty_by_sku") or {}).items()
        }
        requested_date = (
            date.fromisoformat(state["delivery_date"])
            if state.get("delivery_date")
            else None
        )
        now_local = deps.now_fn().astimezone(deps.settings.tzinfo)
        draft_id = state.get("draft_id") or f"DRF-{shop['shop_id']}-{uuid.uuid4().hex[:10]}"

        outcome = validate_order_draft(
            draft_id=draft_id,
            shop=shop,
            draft_lines=draft_lines,
            products_by_sku=products_by_sku,
            usual_qty_by_sku=usual,
            requested_delivery_date=requested_date,
            unreadable_parts=list(state.get("unreadable_parts") or []),
            notes=state.get("notes"),
            now_local=now_local,
            cutoff_time=deps.settings.order_cutoff_time,
            large_order_multiplier=deps.settings.large_order_multiplier,
            clarify_rounds=int(state.get("clarify_rounds", 0)),
            max_clarify_rounds=deps.settings.max_clarify_rounds,
        )

        cutoff_note = next(
            (i.message for i in outcome.issues if i.code.value in {"after_cutoff", "past_delivery_date"}),
            None,
        )
        candidate_skus: list[str] = []
        for line in state.get("draft_lines") or []:
            if line.get("sku_id") is None:
                for cand in line.get("candidate_sku_ids") or []:
                    if cand not in candidate_skus:
                        candidate_skus.append(str(cand))

        return {
            "draft_id": draft_id,
            "priced_draft": (
                outcome.priced_draft.model_dump(mode="json")
                if outcome.priced_draft is not None
                else None
            ),
            "validation_issues": [issue.model_dump(mode="json") for issue in outcome.issues],
            "delivery_date": outcome.effective_delivery_date.isoformat(),
            "cutoff_moved": outcome.cutoff_moved,
            "cutoff_note": cutoff_note,
            "allowed_sku_ids": candidate_skus or None,
            "route_decision": outcome.route,
            "staff_reason": (
                outcome.issues[0].code.value
                if outcome.route == "staff_review" and outcome.issues
                else None
            ),
        }

    # --- Interrupt 1: clarify (send strictly BEFORE interrupt) ---
    async def prepare_clarify(state: OrderDeskState) -> dict[str, Any]:
        catalogue_by_sku = {str(p["sku_id"]): p for p in (state.get("catalogue") or [])}
        allowed = state.get("allowed_sku_ids") or []
        candidate_details = [
            {
                "sku_id": sku,
                "name": catalogue_by_sku[sku]["name"],
                "brand": catalogue_by_sku[sku]["brand"],
                "pack_size": catalogue_by_sku[sku]["pack_size"],
                "currency": catalogue_by_sku[sku].get("currency")
                or (state.get("shop") or {}).get("currency"),
                "price": catalogue_by_sku[sku]["price"],
                "stock": catalogue_by_sku[sku]["stock"],
            }
            for sku in allowed
            if sku in catalogue_by_sku
        ]
        next_rounds = int(state.get("clarify_rounds", 0)) + 1
        await _persist_draft_snapshot(
            deps,
            {**state, "clarify_rounds": next_rounds},
            status="needs_clarification",
        )
        catalogue_list = state.get("catalogue") or []
        categories, brands = _distinct_categories_and_brands(catalogue_list)
        clarify_facts: dict[str, Any] = {
            "draft_id": state.get("draft_id"),
            "draft_version": int(state.get("draft_version", 1)),
            "issues": state.get("validation_issues") or [],
            "not_carried_items": state.get("not_carried_items") or [],
            "policies": load_policies(deps.data_dir),
            "candidate_products": candidate_details,
            "delivery_date": state.get("delivery_date"),
            "cutoff_note": state.get("cutoff_note"),
            "notes": state.get("notes"),
            "has_past_orders": any(
                o.get("status") in {"confirmed", "dispatched"} and bool(o.get("lines"))
                for o in (state.get("recent_orders") or [])
            ),
        }
        if not candidate_details:
            clarify_facts["available_brands"] = brands
            clarify_facts["available_categories"] = categories
            clarify_facts["catalogue_options"] = _build_catalogue_options(catalogue_list)
        composed = await deps.llm.compose_reply(
            language=state.get("language") or "en",
            goal="ask_shop_to_clarify_order_issues",
            facts=clarify_facts,
        )
        await deps.whatsapp.send_text(state["chat_id"], composed.text)
        return {
            "pending_question": composed.text,
            "clarify_rounds": next_rounds,
            "not_carried_items": [],
            "outcome": "awaiting_user",
        }

    def clarify_node(state: OrderDeskState) -> dict[str, Any]:
        # Rule 6: strictly ZERO side effects before interrupt().
        payload = ClarifyInterruptPayload(
            draft_id=state.get("draft_id"),
            draft_version=int(state.get("draft_version", 0)),
            question=state.get("pending_question") or "Please clarify your order.",
            allowed_sku_ids=list(state.get("allowed_sku_ids") or []),
        ).model_dump(mode="json")
        resume_payload = interrupt(payload)
        return {"resume_event": resume_payload}

    async def interpret_clarify_reply(state: OrderDeskState) -> dict[str, Any]:
        texts, audios, images, raw_audios, raw_images = _extract_resume_inputs(
            state.get("resume_event")
        )
        reply = await deps.llm.interpret_reply(
            pending_question=state.get("pending_question") or "",
            text_messages=texts,
            audio_attachments=audios,
            image_attachments=images,
            allowed_sku_ids=state.get("allowed_sku_ids"),
            current_draft=_draft_from_state(state),
            previous_language=state.get("language"),
        )
        keep_media = reply.kind in {ReplyKind.CORRECTION, ReplyKind.NEW_REQUEST}
        return {
            "reply_kind": reply.kind.value,
            "reply_selected_sku_id": reply.selected_sku_id,
            "reply_choice_index": reply.choice_index,
            "reply_correction_text": reply.correction_text or (" ".join(texts) if texts else reply.transcript),
            "audio_attachments": raw_audios if keep_media else [],
            "image_attachments": raw_images if keep_media else [],
            "language": reply.language,
            "pending_question": None,
            "resume_event": None,
            "staff_reason": "unclear_clarification_reply" if reply.kind == ReplyKind.UNCLEAR else None,
        }

    # --- Interrupt 2: shop_confirm (send strictly BEFORE interrupt, version-tracked) ---
    async def prepare_confirm(state: OrderDeskState) -> dict[str, Any]:
        draft = state.get("priced_draft") or {}
        catalogue_by_sku = {str(p["sku_id"]): p for p in (state.get("catalogue") or [])}
        enriched_lines = [
            {
                **line,
                "brand": str(catalogue_by_sku.get(str(line.get("sku_id")), {}).get("brand", "")),
                "pack_size": str(catalogue_by_sku.get(str(line.get("sku_id")), {}).get("pack_size", "")),
            }
            for line in (draft.get("lines") or [])
        ]
        enriched_draft = {**draft, "lines": enriched_lines}
        current_version = max(1, int(state.get("draft_version", 1)))
        await _persist_draft_snapshot(deps, state, status="awaiting_confirmation")
        not_carried = list(state.get("not_carried_items") or [])
        facts: dict[str, Any] = {
            "draft_id": state.get("draft_id"),
            "draft_version": current_version,
            "order": enriched_draft,
            "delivery_date": state.get("delivery_date"),
            "cutoff_moved": bool(state.get("cutoff_moved")),
            "cutoff_note": state.get("cutoff_note"),
        }
        if not_carried:
            facts["not_carried_items"] = not_carried
            facts["policies"] = load_policies(deps.data_dir)
        composed = await deps.llm.compose_reply(
            language=state.get("language") or "en",
            goal="present_order_summary_and_ask_confirmation",
            facts=facts,
        )
        await deps.whatsapp.send_text(state["chat_id"], composed.text)
        return {
            "pending_question": composed.text,
            "sent_summary_version": current_version,
            "confirm_is_stale": False,
            "not_carried_items": [],
            "outcome": "awaiting_user",
        }

    def shop_confirm_node(state: OrderDeskState) -> dict[str, Any]:
        # Rule 6: strictly ZERO side effects before interrupt().
        draft = state.get("priced_draft") or {}
        payload = ShopConfirmInterruptPayload(
            draft_id=str(state["draft_id"]),
            draft_version=max(1, int(state.get("sent_summary_version") or state.get("draft_version", 1))),
            summary=state.get("pending_question") or "Please confirm your order.",
            grand_total=str(draft.get("grand_total", "0.00")),
            currency=str(draft.get("currency", "INR")),
            delivery_date=state.get("delivery_date"),
        ).model_dump(mode="json")
        resume_payload = interrupt(payload)
        return {"resume_event": resume_payload}

    async def interpret_confirm_reply(state: OrderDeskState) -> dict[str, Any]:
        resume_event = state.get("resume_event") or {}
        texts, audios, images, raw_audios, raw_images = _extract_resume_inputs(resume_event)
        expected_version = resume_event.get("expected_draft_version")
        sent_version = state.get("sent_summary_version")
        current_version = int(state.get("draft_version", 0))

        reply = await deps.llm.interpret_reply(
            pending_question=state.get("pending_question") or "",
            text_messages=texts,
            audio_attachments=audios,
            image_attachments=images,
            current_draft=_draft_from_state(state),
            previous_language=state.get("language"),
        )

        is_stale = False
        if reply.kind == ReplyKind.YES:
            if sent_version is None or sent_version != current_version:
                is_stale = True
            elif expected_version is not None and int(expected_version) != sent_version:
                is_stale = True

        keep_media = reply.kind in {ReplyKind.CORRECTION, ReplyKind.NEW_REQUEST}
        return {
            "reply_kind": reply.kind.value,
            "reply_correction_text": reply.correction_text or (" ".join(texts) if texts else reply.transcript),
            "audio_attachments": raw_audios if keep_media else [],
            "image_attachments": raw_images if keep_media else [],
            "expected_draft_version": int(expected_version) if expected_version is not None else None,
            "confirm_is_stale": is_stale,
            "language": reply.language,
            "pending_question": None,
            "resume_event": None,
            "staff_reason": "unclear_confirmation_reply" if reply.kind == ReplyKind.UNCLEAR else None,
        }

    # --- Idempotent transactional save_order (runs ONLY after explicit version-matched yes or staff approve) ---
    async def save_order_node(state: OrderDeskState) -> dict[str, Any]:
        draft = state.get("priced_draft") or {}
        draft_id = str(state["draft_id"])
        shop_id = str(state["shop_id"])
        msg_ids = state.get("message_ids") or []
        delivery_date = (
            date.fromisoformat(state["delivery_date"])
            if state.get("delivery_date")
            else None
        )
        lines = list(draft.get("lines") or [])

        try:
            order_row, _ = await deps.store.save_confirmed_order(
                draft_id=draft_id,
                shop_id=shop_id,
                source_message_id=msg_ids[0] if msg_ids else None,
                lines=lines,
                delivery_date=delivery_date,
                notes=state.get("notes"),
                actor_id=shop_id,
                thread_id=state.get("thread_id"),
            )
        except InsufficientStockError as exc:
            return {
                "confirmed_order_id": None,
                "staff_reason": "insufficient_stock_on_confirm",
                "error_detail": str(exc),
                "outcome": "staff_queue",
            }

        catalogue_by_sku = {str(p["sku_id"]): p for p in (state.get("catalogue") or [])}
        confirmed_lines = [
            {
                "sku_id": line.get("sku_id"),
                "brand": str(catalogue_by_sku.get(str(line.get("sku_id")), {}).get("brand", "")),
                "product_name": line.get("product_name"),
                "pack_size": str(catalogue_by_sku.get(str(line.get("sku_id")), {}).get("pack_size", "")),
                "quantity": line.get("quantity"),
                "unit": line.get("unit"),
                "line_total": str(line.get("line_total")),
            }
            for line in lines
        ]
        composed = await deps.llm.compose_reply(
            language=state.get("language") or "en",
            goal="order_confirmed_receipt",
            facts={
                "order_id": order_row["order_id"],
                "lines": confirmed_lines,
                "currency": order_row["currency"],
                "subtotal": str(order_row["subtotal"]),
                "tax_total": str(order_row["tax_total"]),
                "grand_total": str(order_row["grand_total"]),
                "delivery_date": (
                    order_row["delivery_date"].isoformat()
                    if isinstance(order_row.get("delivery_date"), date)
                    else order_row.get("delivery_date")
                ),
            },
        )
        return {
            "confirmed_order_id": str(order_row["order_id"]),
            "reply_text": composed.text,
            "outcome": "confirmed_order",
            "error_detail": None,
        }

    async def cancel_draft(state: OrderDeskState) -> dict[str, Any]:
        composed = await deps.llm.compose_reply(
            language=state.get("language") or "en",
            goal="pending_draft_cancelled",
            facts={"draft_id": state.get("draft_id")},
        )
        return {
            "reply_text": composed.text,
            "outcome": "cancelled_order",
            "draft_lines": [],
            "priced_draft": None,
            "pending_question": None,
            "sent_summary_version": None,
        }

    # --- Cancel existing order flow ---
    async def find_cancel_order(state: OrderDeskState) -> dict[str, Any]:
        shop_id = state.get("shop_id")
        target = await deps.store.find_cancellable_order(str(shop_id)) if shop_id else None
        if target is None:
            dispatched = (
                await deps.store.find_dispatched_order(str(shop_id))
                if shop_id
                else None
            )
            if dispatched is not None:
                return {
                    "cancel_target_order_id": str(dispatched["order_id"]),
                    "staff_reason": "change_after_dispatch",
                    "error_detail": (
                        f"Order {dispatched['order_id']} is already dispatched; "
                        "changes are refused automatically and escalated to staff."
                    ),
                }
            composed = await deps.llm.compose_reply(
                language=state.get("language") or "en",
                goal="no_cancellable_order_found",
                facts={"shop_id": shop_id},
            )
            return {
                "cancel_target_order_id": None,
                "staff_reason": None,
                "reply_text": composed.text,
                "outcome": "answered_question",
            }
        return {
            "cancel_target_order_id": str(target["order_id"]),
            "staff_reason": None,
        }

    async def prepare_cancel_confirm(state: OrderDeskState) -> dict[str, Any]:
        composed = await deps.llm.compose_reply(
            language=state.get("language") or "en",
            goal="ask_confirm_cancel_order",
            facts={"order_id": state.get("cancel_target_order_id")},
        )
        await deps.whatsapp.send_text(state["chat_id"], composed.text)
        return {
            "pending_question": composed.text,
            "outcome": "awaiting_user",
        }

    def await_cancel_reply(state: OrderDeskState) -> dict[str, Any]:
        # Rule 6: strictly ZERO side effects before interrupt().
        payload = CancelConfirmInterruptPayload(
            order_id=str(state["cancel_target_order_id"]),
            question=state.get("pending_question") or "Please confirm cancellation.",
        ).model_dump(mode="json")
        resume_payload = interrupt(payload)
        return {"resume_event": resume_payload}

    async def interpret_cancel_reply(state: OrderDeskState) -> dict[str, Any]:
        texts, audios, images, _, _ = _extract_resume_inputs(state.get("resume_event"))
        reply = await deps.llm.interpret_reply(
            pending_question=state.get("pending_question") or "",
            text_messages=texts,
            audio_attachments=audios,
            image_attachments=images,
        )
        return {
            "reply_kind": reply.kind.value,
            "language": reply.language,
            "audio_attachments": [],
            "image_attachments": [],
            "pending_question": None,
            "resume_event": None,
            "staff_reason": "unclear_cancel_reply" if reply.kind == ReplyKind.UNCLEAR else None,
        }

    async def execute_cancel(state: OrderDeskState) -> dict[str, Any]:
        order_id = str(state["cancel_target_order_id"])
        shop_id = str(state["shop_id"])
        msg_ids = state.get("message_ids") or []
        cancelled = await deps.store.cancel_order(
            order_id,
            actor_id=shop_id,
            message_id=msg_ids[0] if msg_ids else None,
        )
        if cancelled is None:
            return {
                "staff_reason": "change_after_dispatch",
                "error_detail": (
                    f"Order {order_id} could not be cancelled (already dispatched or cancelled); "
                    "escalated to staff."
                ),
                "outcome": "staff_queue",
            }
        composed = await deps.llm.compose_reply(
            language=state.get("language") or "en",
            goal="order_cancelled_confirmation",
            facts={"order_id": order_id},
        )
        return {
            "staff_reason": None,
            "reply_text": composed.text,
            "outcome": "cancelled_order",
        }

    async def keep_order_reply(state: OrderDeskState) -> dict[str, Any]:
        composed = await deps.llm.compose_reply(
            language=state.get("language") or "en",
            goal="order_kept_not_cancelled",
            facts={"order_id": state.get("cancel_target_order_id")},
        )
        return {
            "reply_text": composed.text,
            "outcome": "answered_question",
        }

    async def reply_not_carried_only(state: OrderDeskState) -> dict[str, Any]:
        categories, brands = _distinct_categories_and_brands(state.get("catalogue") or [])
        not_carried = list(state.get("not_carried_items") or [])
        composed = await deps.llm.compose_reply(
            language=state.get("language") or "en",
            goal="politely_decline_out_of_scope_product",
            facts={
                "guardrail_reason": GuardrailReason.OUT_OF_SCOPE_PRODUCT.value,
                "requested_item": ", ".join(not_carried) if not_carried else None,
                "product_assortment": _get_assortment_policy(deps.data_dir),
                "available_categories": categories,
                "available_brands": brands,
            },
        )
        return {
            "reply_text": composed.text,
            "not_carried_items": [],
            "outcome": "answered_question",
        }

    # --- Answer strictly from DB ---
    async def answer_from_db(state: OrderDeskState) -> dict[str, Any]:
        intent = state.get("intent") or Intent.OTHER.value
        # Keep stock/price/policy answers focused — don't inject alcohol disclaimer or unrelated orders.
        policies = [
            p
            for p in load_policies(deps.data_dir)
            if p.get("policy_key") != "product_assortment"
        ]
        now_local = deps.now_fn().astimezone(deps.settings.tzinfo)
        shop = state.get("shop") or {}
        facts: dict[str, Any] = {
            "intent": intent,
            "shop_name": shop.get("shop_name"),
            "order_cutoff_time": deps.settings.order_cutoff_time.isoformat(timespec="minutes"),
            "timezone": deps.settings.timezone,
            "today_iso": now_local.date().isoformat(),
            "current_local_time": now_local.time().isoformat(timespec="minutes"),
            "catalogue": state.get("catalogue") or [],
            "policies": policies,
            "messages": state.get("messages") or [],
        }
        if intent == Intent.ORDER_STATUS.value:
            facts["recent_orders"] = state.get("recent_orders") or []
        composed = await deps.llm.compose_reply(
            language=state.get("language") or "en",
            goal=f"answer_{intent}_from_database_facts_only",
            facts=facts,
        )
        return {
            "reply_text": composed.text,
            "audio_attachments": [],
            "image_attachments": [],
            "outcome": "answered_question",
        }

    # --- Interrupt 3: staff_review (enqueue & notify strictly BEFORE interrupt) ---
    async def prepare_staff_review(state: OrderDeskState) -> dict[str, Any]:
        reason_code = state.get("staff_reason") or state.get("intent") or "staff_review"
        msg_ids = state.get("message_ids") or []
        summary = state.get("error_detail") or state.get("intent_reason") or f"Escalated: {reason_code}"
        queue_item = await deps.store.enqueue_staff(
            phone=state["phone"],
            chat_id=state["chat_id"],
            shop_id=state.get("shop_id"),
            message_id=msg_ids[0] if msg_ids else None,
            order_id=state.get("draft_id") or state.get("cancel_target_order_id"),
            reason_code=reason_code,
            summary=summary,
            details={
                "thread_id": state.get("thread_id"),
                "intent": state.get("intent"),
                "draft_version": int(state.get("draft_version", 0)),
                "issues": state.get("validation_issues") or [],
                "unreadable_parts": state.get("unreadable_parts") or [],
                "messages": state.get("messages") or [],
                "message_ids": list(msg_ids),
                "draft": state.get("priced_draft"),
            },
        )
        composed = await deps.llm.compose_reply(
            language=state.get("language") or "en",
            goal="escalated_to_staff_followup",
            facts={"reason_code": reason_code, "reference_id": state.get("draft_id")},
        )
        await deps.whatsapp.send_text(state["chat_id"], composed.text)
        return {
            "staff_queue_item_id": int(queue_item["id"]),
            "staff_reason": reason_code,
            "pending_question": summary,
            "outcome": "staff_queue",
        }

    def staff_review_node(state: OrderDeskState) -> dict[str, Any]:
        # Rule 6: strictly ZERO side effects before interrupt().
        payload = StaffReviewInterruptPayload(
            queue_item_id=state.get("staff_queue_item_id"),
            draft_id=state.get("draft_id"),
            draft_version=int(state.get("draft_version", 0)),
            reason_code=state.get("staff_reason") or "staff_review",
            summary=state.get("pending_question") or "Pending staff review",
        ).model_dump(mode="json")
        decision_payload = interrupt(payload)
        return {"staff_decision": decision_payload}

    async def apply_staff_decision(state: OrderDeskState) -> dict[str, Any]:
        decision = StaffDecision.model_validate(state["staff_decision"])
        await deps.store.resolve_staff_item(
            decision.queue_item_id,
            status="rejected" if decision.action == StaffDecisionAction.REJECT else "resolved",
            assigned_to=decision.decided_by,
            resolution_action=decision.action.value,
            resolution_note=decision.note,
        )
        if decision.action == StaffDecisionAction.REPLY:
            return {"reply_text": decision.reply_text, "outcome": "answered_question"}
        if decision.action == StaffDecisionAction.REJECT:
            return {
                "reply_text": decision.reply_text or decision.note,
                "outcome": "cancelled_order",
            }
        return {"reply_text": decision.reply_text, "outcome": "staff_approved"}

    # --- Single outbound reply sender ---
    async def send_reply(state: OrderDeskState) -> dict[str, Any]:
        text = state.get("reply_text")
        if text:
            await deps.whatsapp.send_text(state["chat_id"], text)
        return {}

    # --- Deterministic typed routing functions (Rule 3) ---
    def route_after_router(state: OrderDeskState) -> str:
        lane = state.get("router_lane")
        if lane == RouterLane.GREETING_AND_STORE_INFO.value:
            return "handle_greeting_and_info"
        if lane == RouterLane.GUARDRAIL_OUT_OF_SCOPE_OR_INJECTION.value:
            return "handle_guardrail"
        return "classify_intent"

    def route_after_intent(state: OrderDeskState) -> str:
        intent = state.get("intent")
        if intent in {Intent.NEW_ORDER.value, Intent.MODIFY_ORDER.value}:
            return "parse_order"
        if intent == Intent.CANCEL_ORDER.value:
            return "find_cancel_order"
        if intent in {
            Intent.ORDER_STATUS.value,
            Intent.STOCK_OR_PRICE_QUERY.value,
            Intent.GREETING.value,
        }:
            return "answer_from_db"
        return "prepare_staff_review"

    def route_after_validate(state: OrderDeskState) -> str:
        decision = state.get("route_decision")
        if decision == "not_carried_only":
            return "reply_not_carried_only"
        if decision == "shop_confirm":
            return "prepare_confirm"
        if decision == "clarify":
            return "prepare_clarify"
        return "prepare_staff_review"

    def route_after_clarify_reply(state: OrderDeskState) -> str:
        kind = state.get("reply_kind")
        if kind == ReplyKind.CHOICE.value:
            return "merge_into_draft"
        if kind in {ReplyKind.CORRECTION.value, ReplyKind.NEW_REQUEST.value}:
            return "parse_order"
        if kind == ReplyKind.NO.value:
            return "cancel_draft"
        return "prepare_staff_review"

    def route_after_confirm_reply(state: OrderDeskState) -> str:
        kind = state.get("reply_kind")
        if kind == ReplyKind.YES.value:
            if state.get("confirm_is_stale"):
                return "prepare_confirm"
            return "save_order"
        if kind in {ReplyKind.CORRECTION.value, ReplyKind.NEW_REQUEST.value}:
            return "parse_order"
        if kind == ReplyKind.NO.value:
            return "cancel_draft"
        return "prepare_staff_review"

    def route_after_save_order(state: OrderDeskState) -> str:
        return "send_reply" if state.get("confirmed_order_id") else "prepare_staff_review"

    def route_after_find_cancel(state: OrderDeskState) -> str:
        if state.get("staff_reason") == "change_after_dispatch":
            return "prepare_staff_review"
        return "prepare_cancel_confirm" if state.get("cancel_target_order_id") else "send_reply"

    def route_after_cancel_reply(state: OrderDeskState) -> str:
        kind = state.get("reply_kind")
        if kind == ReplyKind.YES.value:
            return "execute_cancel"
        if kind == ReplyKind.NO.value:
            return "keep_order_reply"
        return "prepare_staff_review"

    def route_after_execute_cancel(state: OrderDeskState) -> str:
        return "prepare_staff_review" if state.get("staff_reason") == "change_after_dispatch" else "send_reply"

    def route_after_staff_decision(state: OrderDeskState) -> str:
        raw = state.get("staff_decision") or {}
        action = raw.get("action")
        if action in {StaffDecisionAction.APPROVE.value, StaffDecisionAction.APPROVE_WITH_NOTE.value}:
            if state.get("priced_draft"):
                return "save_order"
        return "send_reply"

    # --- Assemble StateGraph ---
    builder = StateGraph(OrderDeskState)
    builder.add_node("load_context", load_context)
    builder.add_node("route_message", route_message_node)
    builder.add_node("handle_greeting_and_info", handle_greeting_and_info)
    builder.add_node("handle_guardrail", handle_guardrail)
    builder.add_node("classify_intent", classify_intent_node)
    builder.add_node("parse_order", parse_order_node)
    builder.add_node("merge_into_draft", merge_into_draft)
    builder.add_node("validate", validate_node)
    builder.add_node("prepare_clarify", prepare_clarify)
    builder.add_node("clarify", clarify_node)
    builder.add_node("interpret_clarify_reply", interpret_clarify_reply)
    builder.add_node("prepare_confirm", prepare_confirm)
    builder.add_node("shop_confirm", shop_confirm_node)
    builder.add_node("interpret_confirm_reply", interpret_confirm_reply)
    builder.add_node("save_order", save_order_node)
    builder.add_node("cancel_draft", cancel_draft)
    builder.add_node("find_cancel_order", find_cancel_order)
    builder.add_node("prepare_cancel_confirm", prepare_cancel_confirm)
    builder.add_node("await_cancel_reply", await_cancel_reply)
    builder.add_node("interpret_cancel_reply", interpret_cancel_reply)
    builder.add_node("execute_cancel", execute_cancel)
    builder.add_node("keep_order_reply", keep_order_reply)
    builder.add_node("answer_from_db", answer_from_db)
    builder.add_node("reply_not_carried_only", reply_not_carried_only)
    builder.add_node("prepare_staff_review", prepare_staff_review)
    builder.add_node("staff_review", staff_review_node)
    builder.add_node("apply_staff_decision", apply_staff_decision)
    builder.add_node("send_reply", send_reply)

    builder.add_edge(START, "load_context")
    builder.add_edge("load_context", "route_message")
    builder.add_conditional_edges(
        "route_message",
        route_after_router,
        {
            "classify_intent": "classify_intent",
            "handle_greeting_and_info": "handle_greeting_and_info",
            "handle_guardrail": "handle_guardrail",
        },
    )
    builder.add_edge("handle_greeting_and_info", "send_reply")
    builder.add_edge("handle_guardrail", "send_reply")

    builder.add_conditional_edges(
        "classify_intent",
        route_after_intent,
        {
            "parse_order": "parse_order",
            "find_cancel_order": "find_cancel_order",
            "answer_from_db": "answer_from_db",
            "prepare_staff_review": "prepare_staff_review",
        },
    )
    builder.add_edge("parse_order", "merge_into_draft")
    builder.add_edge("merge_into_draft", "validate")
    builder.add_conditional_edges(
        "validate",
        route_after_validate,
        {
            "reply_not_carried_only": "reply_not_carried_only",
            "prepare_confirm": "prepare_confirm",
            "prepare_clarify": "prepare_clarify",
            "prepare_staff_review": "prepare_staff_review",
        },
    )
    builder.add_edge("reply_not_carried_only", "send_reply")

    builder.add_edge("prepare_clarify", "clarify")
    builder.add_edge("clarify", "interpret_clarify_reply")
    builder.add_conditional_edges(
        "interpret_clarify_reply",
        route_after_clarify_reply,
        {
            "merge_into_draft": "merge_into_draft",
            "parse_order": "parse_order",
            "cancel_draft": "cancel_draft",
            "prepare_staff_review": "prepare_staff_review",
        },
    )

    builder.add_edge("prepare_confirm", "shop_confirm")
    builder.add_edge("shop_confirm", "interpret_confirm_reply")
    builder.add_conditional_edges(
        "interpret_confirm_reply",
        route_after_confirm_reply,
        {
            "save_order": "save_order",
            "prepare_confirm": "prepare_confirm",
            "parse_order": "parse_order",
            "cancel_draft": "cancel_draft",
            "prepare_staff_review": "prepare_staff_review",
        },
    )
    builder.add_conditional_edges(
        "save_order",
        route_after_save_order,
        {"send_reply": "send_reply", "prepare_staff_review": "prepare_staff_review"},
    )
    builder.add_edge("cancel_draft", "send_reply")

    builder.add_conditional_edges(
        "find_cancel_order",
        route_after_find_cancel,
        {
            "prepare_cancel_confirm": "prepare_cancel_confirm",
            "prepare_staff_review": "prepare_staff_review",
            "send_reply": "send_reply",
        },
    )
    builder.add_edge("prepare_cancel_confirm", "await_cancel_reply")
    builder.add_edge("await_cancel_reply", "interpret_cancel_reply")
    builder.add_conditional_edges(
        "interpret_cancel_reply",
        route_after_cancel_reply,
        {
            "execute_cancel": "execute_cancel",
            "keep_order_reply": "keep_order_reply",
            "prepare_staff_review": "prepare_staff_review",
        },
    )
    builder.add_conditional_edges(
        "execute_cancel",
        route_after_execute_cancel,
        {"prepare_staff_review": "prepare_staff_review", "send_reply": "send_reply"},
    )
    builder.add_edge("keep_order_reply", "send_reply")

    builder.add_edge("prepare_staff_review", "staff_review")
    builder.add_edge("staff_review", "apply_staff_decision")
    builder.add_conditional_edges(
        "apply_staff_decision",
        route_after_staff_decision,
        {"save_order": "save_order", "send_reply": "send_reply"},
    )

    builder.add_edge("answer_from_db", "send_reply")
    builder.add_edge("send_reply", END)

    return builder.compile(checkpointer=checkpointer)
