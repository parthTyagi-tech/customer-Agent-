from pathlib import Path
from typing import Any
import uuid

from langgraph.types import Command

from app.graph.builder import _build_catalogue_overview, _decode_attachments
from app.graph.store import GraphDataStore, load_guest_shop_defaults, load_policies
from app.llm.service import OrderDeskLLM
from app.schemas import Intent, RouterLane, StoreInfoKind
from app.whatsapp.burst import BurstBatch, BurstStore
from app.whatsapp.client import WhatsAppClient

_READ_ONLY_INTENTS = frozenset(
    {
        Intent.STOCK_OR_PRICE_QUERY,
        Intent.ORDER_STATUS,
        Intent.GREETING,
    }
)
_NEW_TRANSACTION_INTENTS = frozenset(
    {
        Intent.NEW_ORDER,
        Intent.MODIFY_ORDER,
        Intent.CANCEL_ORDER,
    }
)


def _fresh_turn_state(
    *,
    thread_id: str,
    phone: str,
    chat_id: str,
    texts: list[str],
    message_ids: list[str],
    audios: list[dict[str, str]],
    images: list[dict[str, str]],
    received_iso: str,
) -> dict[str, Any]:
    """Explicitly clear per-turn/per-order fields so prior runs on the same thread never leak."""
    return {
        "thread_id": thread_id,
        "phone": phone,
        "chat_id": chat_id,
        "messages": texts,
        "message_ids": message_ids,
        "audio_attachments": audios,
        "image_attachments": images,
        "received_at_iso": received_iso,
        "router_lane": None,
        "store_info_kind": None,
        "guardrail_reason": None,
        "guardrail_item": None,
        "pre_routed_decision": None,
        "intent": None,
        "intent_reason": None,
        "parsed_order": None,
        "draft_id": None,
        "draft_version": 0,
        "sent_summary_version": None,
        "expected_draft_version": None,
        "confirm_is_stale": False,
        "draft_lines": [],
        "priced_draft": None,
        "delivery_date": None,
        "cutoff_moved": False,
        "cutoff_note": None,
        "notes": None,
        "unreadable_parts": [],
        "not_carried_items": [],
        "validation_issues": [],
        "clarify_rounds": 0,
        "pending_question": None,
        "allowed_sku_ids": None,
        "cancel_target_order_id": None,
        "staff_queue_item_id": None,
        "staff_decision": None,
        "route_decision": None,
        "reply_kind": None,
        "reply_selected_sku_id": None,
        "reply_choice_index": None,
        "reply_correction_text": None,
        "resume_event": None,
        "reply_text": None,
        "outcome": None,
        "confirmed_order_id": None,
        "staff_reason": None,
        "error_detail": None,
    }


def _extract_pending_interrupt(snapshot: Any) -> dict[str, Any] | None:
    tasks = getattr(snapshot, "tasks", None) or ()
    for task in tasks:
        interrupts = getattr(task, "interrupts", None) or ()
        if interrupts:
            value = getattr(interrupts[0], "value", None)
            if isinstance(value, dict):
                return value
    return None


def _split_burst_inputs(batch: BurstBatch) -> tuple[list[str], list[dict[str, str]], list[dict[str, str]], list[str]]:
    texts: list[str] = []
    audios: list[dict[str, str]] = []
    images: list[dict[str, str]] = []
    message_ids: list[str] = []

    for item in batch.items:
        row = item.row
        message_ids.append(str(row["message_id"]))
        text = row.get("text")
        if isinstance(text, str) and text.strip():
            texts.append(text.strip())
        if item.media_base64:
            mime = str(row.get("media_content_type") or "")
            if row.get("type") == "audio":
                audios.append({"base64": item.media_base64, "mime_type": mime or "audio/ogg"})
            elif row.get("type") == "image":
                images.append({"base64": item.media_base64, "mime_type": mime or "image/jpeg"})
    return texts, audios, images, message_ids


class OrderDeskRunner:
    """Dispatches inbound BurstBatch events against the compiled LangGraph workflow."""

    def __init__(
        self,
        *,
        graph: Any,
        graph_store: GraphDataStore,
        burst_store: BurstStore,
        llm: OrderDeskLLM,
        whatsapp: WhatsAppClient,
        data_dir: Path = Path("data"),
    ) -> None:
        self._graph = graph
        self._graph_store = graph_store
        self._burst_store = burst_store
        self._llm = llm
        self._whatsapp = whatsapp
        self._data_dir = data_dir

    async def _run_ephemeral_lane(
        self,
        *,
        prefix: str,
        shop_id: str,
        batch: BurstBatch,
        texts: list[str],
        message_ids: list[str],
        audios: list[dict[str, str]],
        images: list[dict[str, str]],
        received_iso: str,
        pre_routed: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        eph_thread = f"{prefix}-{shop_id}-{uuid.uuid4().hex[:8]}"
        state = _fresh_turn_state(
            thread_id=eph_thread,
            phone=batch.phone,
            chat_id=batch.chat_id,
            texts=texts,
            message_ids=message_ids,
            audios=audios,
            images=images,
            received_iso=received_iso,
        )
        if pre_routed is not None:
            state["pre_routed_decision"] = pre_routed
        result = await self._graph.ainvoke(state, {"configurable": {"thread_id": eph_thread}})
        await self._burst_store.mark_batch_status(
            message_ids,
            status="processed",
            outcome=result.get("outcome"),
        )
        return result

    async def handle_batch(self, batch: BurstBatch) -> dict[str, Any]:
        texts, audios, images, message_ids = _split_burst_inputs(batch)
        shop_id = batch.shop_id
        if not shop_id:
            defaults = load_guest_shop_defaults(self._data_dir)
            shop_row = await self._graph_store.ensure_shop_for_phone(
                batch.phone,
                chat_id=batch.chat_id,
                defaults=defaults,
            )
            shop_id = str(shop_row["shop_id"])
        thread_id = await self._graph_store.get_or_open_thread_id(shop_id)

        config = {"configurable": {"thread_id": thread_id}}
        snapshot = await self._graph.aget_state(config)
        pending = _extract_pending_interrupt(snapshot)
        received_at = batch.items[-1].row.get("received_at")
        received_iso = (
            received_at.isoformat() if hasattr(received_at, "isoformat") else str(received_at)
        )
        assortment_policy = next(
            (
                str(p["body"])
                for p in load_policies(self._data_dir)
                if p.get("policy_key") == "product_assortment" and p.get("is_active", True) and p.get("body")
            ),
            None,
        )

        # Case 1: Pending staff_review interrupt — run 3-lane router first (text, voice notes & images)
        # so greetings, out-of-scope requests, prompt injections, queries, and new orders never get trapped.
        if pending is not None and pending.get("kind") == "staff_review":
            queue_item_id = pending.get("queue_item_id")
            decoded_audios = _decode_attachments(audios)
            decoded_images = _decode_attachments(images)
            effective_texts = list(texts)
            if texts or decoded_audios or decoded_images:
                catalogue = await self._graph_store.load_catalogue()
                route = await self._llm.route_message(
                    messages=texts,
                    audio_attachments=decoded_audios,
                    image_attachments=decoded_images,
                    assortment_policy=assortment_policy,
                    catalogue_overview=_build_catalogue_overview(catalogue),
                    has_pending_order_question=False,
                    pending_question_summary=pending.get("summary"),
                )
                if not effective_texts and route.transcript:
                    effective_texts = [route.transcript]
                if route.lane == RouterLane.GUARDRAIL_OUT_OF_SCOPE_OR_INJECTION:
                    return await self._run_ephemeral_lane(
                        prefix="grd",
                        shop_id=shop_id,
                        batch=batch,
                        texts=effective_texts,
                        message_ids=message_ids,
                        audios=[],
                        images=[],
                        received_iso=received_iso,
                        pre_routed=route.model_dump(mode="json"),
                    )
                if route.lane == RouterLane.GREETING_AND_STORE_INFO:
                    if route.store_info_kind == StoreInfoKind.LANGUAGE_SWITCH:
                        await self._graph.aupdate_state(config, {"language": route.language})
                    return await self._run_ephemeral_lane(
                        prefix="info",
                        shop_id=shop_id,
                        batch=batch,
                        texts=effective_texts,
                        message_ids=message_ids,
                        audios=[],
                        images=[],
                        received_iso=received_iso,
                        pre_routed=route.model_dump(mode="json"),
                    )

            intent_result = await self._llm.classify_intent(
                messages=effective_texts,
                audio_attachments=decoded_audios,
                image_attachments=decoded_images,
                current_draft=None,
                pending_question=pending.get("summary"),
                assortment_policy=assortment_policy,
            )
            if not effective_texts and intent_result.transcript:
                effective_texts = [intent_result.transcript]

            # Case 1a: Read-only query — answer on an ephemeral thread, keeping staff_review paused.
            if intent_result.intent in _READ_ONLY_INTENTS:
                return await self._run_ephemeral_lane(
                    prefix="qry",
                    shop_id=shop_id,
                    batch=batch,
                    texts=effective_texts,
                    message_ids=message_ids,
                    audios=audios,
                    images=images,
                    received_iso=received_iso,
                )

            # Case 1b: New order / modify / cancel — pin old thread on the staff case so staff
            # can still resolve it, rotate shop_threads to a fresh thread, and proceed immediately.
            if intent_result.intent in _NEW_TRANSACTION_INTENTS:
                if queue_item_id is not None:
                    await self._graph_store.pin_staff_case_thread(int(queue_item_id), thread_id)
                await self._graph_store.close_thread(thread_id)
                fresh_thread = await self._graph_store.get_or_open_thread_id(shop_id)
                fresh_config = {"configurable": {"thread_id": fresh_thread}}
                result = await self._graph.ainvoke(
                    _fresh_turn_state(
                        thread_id=fresh_thread,
                        phone=batch.phone,
                        chat_id=batch.chat_id,
                        texts=effective_texts,
                        message_ids=message_ids,
                        audios=audios,
                        images=images,
                        received_iso=received_iso,
                    ),
                    fresh_config,
                )
                if "__interrupt__" in result:
                    kind = result["__interrupt__"][0].value.get("kind")
                    status = "queued_for_staff" if kind == "staff_review" else "awaiting_reply"
                else:
                    status = "processed"
                await self._burst_store.mark_batch_status(
                    message_ids,
                    status=status,
                    outcome=result.get("outcome"),
                )
                return result

            # Case 1c: Confirm/reject while only staff_review is open — be honest that staff must review it.
            if intent_result.intent in {Intent.CONFIRM, Intent.REJECT}:
                composed = await self._llm.compose_reply(
                    language=intent_result.language,
                    goal="explain_order_is_under_staff_review_cannot_self_confirm",
                    facts={"queue_item_id": queue_item_id},
                )
                await self._whatsapp.send_text(batch.chat_id, composed.text)
                await self._burst_store.mark_batch_status(
                    message_ids,
                    status="queued_for_staff",
                    outcome="staff_review_pending",
                )
                return {"action": "staff_review_pending", "queue_item_id": queue_item_id}

            # Case 1d: Follow-up / complaint / other — append to open staff case and keep paused.
            for item in batch.items:
                item_received = item.row.get("received_at")
                item_received_iso = (
                    item_received.isoformat()
                    if hasattr(item_received, "isoformat")
                    else str(item_received)
                )
                await self._graph_store.append_staff_followup(
                    queue_item_id=int(queue_item_id) if queue_item_id is not None else None,
                    shop_id=shop_id,
                    phone=batch.phone,
                    message_id=str(item.row["message_id"]),
                    text=item.row.get("text") or (
                        effective_texts[0] if effective_texts and not texts else None
                    ),
                    has_media=bool(item.media_base64 or item.row.get("has_media")),
                    received_at_iso=item_received_iso,
                )
            composed = await self._llm.compose_reply(
                language=intent_result.language,
                goal="acknowledge_staff_still_checking_case",
                facts={"queue_item_id": queue_item_id},
            )
            await self._whatsapp.send_text(batch.chat_id, composed.text)
            await self._burst_store.mark_batch_status(
                message_ids,
                status="queued_for_staff",
                outcome="appended_to_staff_case",
            )
            return {"action": "appended_to_staff_case", "queue_item_id": queue_item_id}

        # Case 2: Pending shop interrupt (clarify / shop_confirm / confirm_cancel).
        # Run 3-lane router natively on text, voice notes & images first so greetings,
        # store-info enquiries, brand/option questions, out-of-scope items (e.g. beer),
        # and prompt injections NEVER pollute or escalate the active order draft.
        if pending is not None:
            decoded_audios = _decode_attachments(audios)
            decoded_images = _decode_attachments(images)
            if texts or decoded_audios or decoded_images:
                catalogue = await self._graph_store.load_catalogue()
                route = await self._llm.route_message(
                    messages=texts,
                    audio_attachments=decoded_audios,
                    image_attachments=decoded_images,
                    assortment_policy=assortment_policy,
                    catalogue_overview=_build_catalogue_overview(catalogue),
                    has_pending_order_question=True,
                    pending_question_summary=str(
                        pending.get("question") or pending.get("summary") or ""
                    ),
                )
                eph_texts = list(texts) or ([route.transcript] if route.transcript else [])
                if route.lane == RouterLane.GUARDRAIL_OUT_OF_SCOPE_OR_INJECTION:
                    return await self._run_ephemeral_lane(
                        prefix="grd",
                        shop_id=shop_id,
                        batch=batch,
                        texts=eph_texts,
                        message_ids=message_ids,
                        audios=[],
                        images=[],
                        received_iso=received_iso,
                        pre_routed=route.model_dump(mode="json"),
                    )
                if route.lane == RouterLane.GREETING_AND_STORE_INFO:
                    if route.store_info_kind == StoreInfoKind.LANGUAGE_SWITCH:
                        await self._graph.aupdate_state(config, {"language": route.language})
                    return await self._run_ephemeral_lane(
                        prefix="info",
                        shop_id=shop_id,
                        batch=batch,
                        texts=eph_texts,
                        message_ids=message_ids,
                        audios=[],
                        images=[],
                        received_iso=received_iso,
                        pre_routed=route.model_dump(mode="json"),
                    )

            resume_event: dict[str, Any] = {
                "messages": texts,
                "text": "\n".join(texts) if texts else None,
                "message_ids": message_ids,
                "audio_attachments": audios,
                "image_attachments": images,
            }
            if "expected_draft_version" in batch.items[-1].row:
                resume_event["expected_draft_version"] = batch.items[-1].row["expected_draft_version"]
            result = await self._graph.ainvoke(Command(resume=resume_event), config)
            status = "awaiting_reply" if "__interrupt__" in result else "processed"
            await self._burst_store.mark_batch_status(
                message_ids,
                status=status,
                outcome=result.get("outcome"),
            )
            return result

        # Case 3: No pending interrupt — start a clean new run (graph runs 3-lane route_message).
        initial_state = _fresh_turn_state(
            thread_id=thread_id,
            phone=batch.phone,
            chat_id=batch.chat_id,
            texts=texts,
            message_ids=message_ids,
            audios=audios,
            images=images,
            received_iso=received_iso,
        )
        result = await self._graph.ainvoke(initial_state, config)
        if "__interrupt__" in result:
            kind = result["__interrupt__"][0].value.get("kind")
            status = "queued_for_staff" if kind == "staff_review" else "awaiting_reply"
        else:
            status = "processed"
        await self._burst_store.mark_batch_status(
            message_ids,
            status=status,
            outcome=result.get("outcome"),
        )
        return result
