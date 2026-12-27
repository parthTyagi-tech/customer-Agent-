from pathlib import Path
from typing import Any

from langgraph.types import Command

from app.graph.store import GraphDataStore, load_guest_shop_defaults
from app.llm.service import OrderDeskLLM
from app.whatsapp.burst import BurstBatch, BurstStore
from app.whatsapp.client import WhatsAppClient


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

        # Case 1: Pending staff_review interrupt — append to case, notify shop, keep paused.
        if pending is not None and pending.get("kind") == "staff_review":
            queue_item_id = pending.get("queue_item_id")
            for item in batch.items:
                received_at = item.row.get("received_at")
                received_iso = (
                    received_at.isoformat()
                    if hasattr(received_at, "isoformat")
                    else str(received_at)
                )
                await self._graph_store.append_staff_followup(
                    queue_item_id=int(queue_item_id) if queue_item_id is not None else None,
                    shop_id=shop_id,
                    phone=batch.phone,
                    message_id=str(item.row["message_id"]),
                    text=item.row.get("text"),
                    has_media=bool(item.media_base64 or item.row.get("has_media")),
                    received_at_iso=received_iso,
                )
            composed = await self._llm.compose_reply(
                language="en",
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

        # Case 2: Pending shop interrupt — resume via Command(resume=...).
        if pending is not None:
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

        # Case 3: No pending interrupt — start a new run.
        received_at = batch.items[-1].row.get("received_at")
        received_iso = (
            received_at.isoformat() if hasattr(received_at, "isoformat") else str(received_at)
        )
        initial_state: dict[str, Any] = {
            "thread_id": thread_id,
            "phone": batch.phone,
            "chat_id": batch.chat_id,
            "messages": texts,
            "message_ids": message_ids,
            "audio_attachments": audios,
            "image_attachments": images,
            "received_at_iso": received_iso,
        }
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
