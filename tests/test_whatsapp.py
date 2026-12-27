import asyncio
import base64
from datetime import datetime, timezone
from decimal import Decimal
import json
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.main import create_app
from app.schemas import InboundMessage
from app.whatsapp.burst import BurstBatch
from app.whatsapp.client import BridgeWhatsAppClient

UTC_NOW = datetime(2026, 12, 26, 17, 0, tzinfo=timezone.utc)
VALID_AUDIO_B64 = base64.b64encode(b"fake-ogg-audio").decode("ascii")
VALID_IMAGE_B64 = base64.b64encode(b"fake-jpeg-image").decode("ascii")
BRIDGE_SECRET = "unit-test-bridge-secret"


def _make_settings(burst_wait_seconds: float = 0.05) -> Settings:
    return Settings(
        _env_file=None,
        bridge_shared_secret=BRIDGE_SECRET,
        bridge_url="http://127.0.0.1:3001",
        backend_url="http://127.0.0.1:8000",
        session_dir="./data/wa_session",
        public_base_url="https://orders.example.test",
        google_api_key="test-key",
        database_url="postgresql://user:pass@localhost:5432/testdb",
        model_main="test-main",
        model_fast="test-fast",
        dashboard_user="staff",
        dashboard_password="staff-password",
        burst_wait_seconds=burst_wait_seconds,
        order_cutoff_time="17:00",
        timezone="UTC",
        large_order_multiplier=Decimal("2.5"),
        max_clarify_rounds=2,
    )


class FakeWhatsAppClient:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send_text(self, chat_id: str, text: str) -> str | None:
        self.sent.append((chat_id, text))
        return f"OUT-{len(self.sent)}"


class InMemoryWebhookAndBurstStore:
    def __init__(self) -> None:
        self.shops = {"+910000000001": "SHP-001"}
        self.messages: dict[str, dict[str, Any]] = {}
        self.staff_queue: list[dict[str, Any]] = []
        self._seq = 0

    async def lookup_shop_id(self, phone: str) -> str | None:
        return self.shops.get(phone)

    async def persist_inbound(
        self,
        message: InboundMessage,
        *,
        shop_id: str | None,
    ) -> tuple[dict[str, Any], bool]:
        if message.message_id in self.messages:
            return self.messages[message.message_id], False
        self._seq += 1
        row = {
            "id": self._seq,
            "message_id": message.message_id,
            "phone": message.phone,
            "chat_id": message.chat_id,
            "shop_id": shop_id,
            "type": message.type.value,
            "text": message.text,
            "media_content_type": message.media_content_type,
            "has_media": message.media_base64 is not None,
            "status": "received",
            "received_at": message.received_at,
        }
        self.messages[message.message_id] = row
        return row, True

    async def claim_pending_for_phone(
        self,
        phone: str,
        *,
        lock_key: str,
        include_processing: bool = False,
    ) -> list[dict[str, Any]]:
        allowed = {"received", "processing"} if include_processing else {"received"}
        claimed = [
            row
            for row in self.messages.values()
            if row["phone"] == phone and row["status"] in allowed
        ]
        for row in claimed:
            row["status"] = "processing"
        claimed.sort(key=lambda r: (r["received_at"], r["id"]))
        return claimed

    async def list_phones_with_unprocessed(self) -> list[tuple[str, str | None]]:
        grouped: dict[str, str | None] = {}
        for row in self.messages.values():
            if row["status"] in {"received", "processing"}:
                grouped[row["phone"]] = row["shop_id"]
        return list(grouped.items())

    async def mark_batch_status(
        self,
        message_ids: list[str],
        *,
        status: str,
        outcome: str | None = None,
        error_summary: str | None = None,
    ) -> None:
        for msg_id in message_ids:
            self.messages[msg_id]["status"] = status
            self.messages[msg_id]["outcome"] = outcome
            self.messages[msg_id]["error_summary"] = error_summary

    async def record_unhandled_error(
        self,
        *,
        phone: str,
        chat_id: str,
        shop_id: str | None,
        message_ids: list[str],
        error_summary: str,
    ) -> None:
        await self.mark_batch_status(
            message_ids,
            status="failed_queued",
            outcome="staff_queue",
            error_summary=error_summary,
        )
        self.staff_queue.append(
            {
                "phone": phone,
                "chat_id": chat_id,
                "shop_id": shop_id,
                "message_ids": message_ids,
                "error_summary": error_summary,
            }
        )


def _text_payload(message_id: str, **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "message_id": message_id,
        "phone": "+910000000001",
        "chat_id": "910000000001@s.whatsapp.net",
        "type": "text",
        "text": "5 cases cola",
        "media_base64": None,
        "media_content_type": None,
        "received_at": UTC_NOW.isoformat(),
    }
    data.update(overrides)
    return data


async def test_webhook_rejects_wrong_and_missing_secret() -> None:
    store = InMemoryWebhookAndBurstStore()
    app = create_app(
        settings=_make_settings(),
        webhook_repo=store,
        burst_store=store,
        whatsapp_client=FakeWhatsAppClient(),
        staff_followup_text="Staff will follow up.",
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            r1 = await client.post("/webhook", json=_text_payload("M-BAD-1"))
            r2 = await client.post(
                "/webhook",
                headers={"X-Bridge-Secret": "wrong-secret"},
                json=_text_payload("M-BAD-2"),
            )
    assert r1.status_code == 401
    assert r2.status_code == 401
    assert store.messages == {}


@pytest.mark.parametrize(
    "chat_id",
    [
        "120363000000000000@g.us",
        "status@broadcast",
        "123456@broadcast",
        "120363200000000000@newsletter",
    ],
)
async def test_webhook_ignores_non_direct_chats(chat_id: str) -> None:
    store = InMemoryWebhookAndBurstStore()
    app = create_app(
        settings=_make_settings(),
        webhook_repo=store,
        burst_store=store,
        whatsapp_client=FakeWhatsAppClient(),
        staff_followup_text="Staff will follow up.",
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/webhook",
                headers={"X-Bridge-Secret": BRIDGE_SECRET},
                json=_text_payload("M-GRP", chat_id=chat_id),
            )
    assert resp.status_code == 200
    assert resp.json()["status"] == "ignored"
    assert store.messages == {}


async def test_webhook_accepts_text_audio_image_and_deduplicates() -> None:
    store = InMemoryWebhookAndBurstStore()
    received_batches: list[BurstBatch] = []

    async def handler(batch: BurstBatch) -> None:
        received_batches.append(batch)
        await store.mark_batch_status(
            [item.row["message_id"] for item in batch.items],
            status="processed",
        )

    app = create_app(
        settings=_make_settings(burst_wait_seconds=0.05),
        webhook_repo=store,
        burst_store=store,
        whatsapp_client=FakeWhatsAppClient(),
        batch_handler=handler,
        staff_followup_text="Staff will follow up.",
    )
    headers = {"X-Bridge-Secret": BRIDGE_SECRET}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            r_text = await client.post("/webhook", headers=headers, json=_text_payload("M-1"))
            r_dup = await client.post("/webhook", headers=headers, json=_text_payload("M-1"))
            r_audio = await client.post(
                "/webhook",
                headers=headers,
                json=_text_payload(
                    "M-2",
                    type="audio",
                    text=None,
                    media_base64=VALID_AUDIO_B64,
                    media_content_type="audio/ogg",
                ),
            )
            r_image = await client.post(
                "/webhook",
                headers=headers,
                json=_text_payload(
                    "M-3",
                    type="image",
                    text="handwritten list",
                    media_base64=VALID_IMAGE_B64,
                    media_content_type="image/jpeg",
                ),
            )
            await app.state.burst_processor.flush_all()

    assert r_text.status_code == 202
    assert r_dup.status_code == 200
    assert r_dup.json()["status"] == "duplicate"
    assert r_audio.status_code == 202
    assert r_image.status_code == 202

    # All 3 unique messages arrived within the burst window -> 1 grouped batch
    assert len(received_batches) == 1
    batch = received_batches[0]
    assert [item.row["message_id"] for item in batch.items] == ["M-1", "M-2", "M-3"]
    assert batch.items[1].media_base64 == VALID_AUDIO_B64
    assert batch.items[2].media_base64 == VALID_IMAGE_B64
    assert batch.shop_id == "SHP-001"
    # Media cache cleared after processing
    assert app.state.burst_processor._media_cache == {}


async def test_startup_recovery_picks_up_unprocessed_messages() -> None:
    store = InMemoryWebhookAndBurstStore()
    store.messages["M-STALE"] = {
        "id": 1,
        "message_id": "M-STALE",
        "phone": "+910000000001",
        "chat_id": "910000000001@s.whatsapp.net",
        "shop_id": "SHP-001",
        "type": "text",
        "text": "missed message before restart",
        "status": "received",
        "received_at": UTC_NOW,
    }
    recovered: list[str] = []

    async def handler(batch: BurstBatch) -> None:
        recovered.extend(item.row["message_id"] for item in batch.items)
        await store.mark_batch_status(recovered, status="processed")

    app = create_app(
        settings=_make_settings(burst_wait_seconds=0.05),
        webhook_repo=store,
        burst_store=store,
        whatsapp_client=FakeWhatsAppClient(),
        batch_handler=handler,
        staff_followup_text="Staff will follow up.",
    )
    async with app.router.lifespan_context(app):
        await app.state.burst_processor.flush_all()

    assert recovered == ["M-STALE"]
    assert store.messages["M-STALE"]["status"] == "processed"


async def test_unhandled_handler_error_queues_staff_and_notifies_shop() -> None:
    store = InMemoryWebhookAndBurstStore()
    wa = FakeWhatsAppClient()

    async def failing_handler(batch: BurstBatch) -> None:
        raise RuntimeError("boom")

    app = create_app(
        settings=_make_settings(burst_wait_seconds=0.01),
        webhook_repo=store,
        burst_store=store,
        whatsapp_client=wa,
        batch_handler=failing_handler,
        staff_followup_text="A team member will follow up.",
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/webhook",
                headers={"X-Bridge-Secret": BRIDGE_SECRET},
                json=_text_payload("M-ERR"),
            )
            await asyncio.sleep(0.05)
            await app.state.burst_processor.flush_all()

    assert resp.status_code == 202
    assert store.messages["M-ERR"]["status"] == "failed_queued"
    assert len(store.staff_queue) == 1
    assert store.staff_queue[0]["message_ids"] == ["M-ERR"]
    assert wa.sent == [("910000000001@s.whatsapp.net", "A team member will follow up.")]


async def test_bridge_whatsapp_client_sends_plain_text_with_secret() -> None:
    captured: dict[str, Any] = {}

    def mock_handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["secret"] = request.headers.get("X-Bridge-Secret")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"status": "sent", "message_id": "BAE-123"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_handler)) as http_client:
        client = BridgeWhatsAppClient(
            http_client,
            bridge_url="http://127.0.0.1:3001/",
            shared_secret=BRIDGE_SECRET,
        )
        msg_id = await client.send_text("910000000001@s.whatsapp.net", "Order received")

    assert msg_id == "BAE-123"
    assert captured["url"] == "http://127.0.0.1:3001/send"
    assert captured["secret"] == BRIDGE_SECRET
    assert captured["body"] == {
        "chat_id": "910000000001@s.whatsapp.net",
        "text": "Order received",
    }

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_handler)) as http_client:
        client = BridgeWhatsAppClient(
            http_client,
            bridge_url="http://127.0.0.1:3001",
            shared_secret=BRIDGE_SECRET,
        )
        with pytest.raises(ValueError):
            await client.send_text("120363000000000000@g.us", "Should block group")


async def test_message_arriving_during_processing_is_picked_up() -> None:
    store = InMemoryWebhookAndBurstStore()
    seen_batches: list[list[str]] = []
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    async def handler(batch: BurstBatch) -> None:
        ids = [item.row["message_id"] for item in batch.items]
        seen_batches.append(ids)
        if ids == ["M-A"]:
            first_entered.set()
            await release_first.wait()
        await store.mark_batch_status(ids, status="processed")

    app = create_app(
        settings=_make_settings(burst_wait_seconds=0.02),
        webhook_repo=store,
        burst_store=store,
        whatsapp_client=FakeWhatsAppClient(),
        batch_handler=handler,
        staff_followup_text="Staff will follow up.",
    )
    headers = {"X-Bridge-Secret": BRIDGE_SECRET}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            await client.post("/webhook", headers=headers, json=_text_payload("M-A"))
            await first_entered.wait()
            # Arrive while M-A is already processing inside batch_handler!
            await client.post("/webhook", headers=headers, json=_text_payload("M-B"))
            release_first.set()
            await app.state.burst_processor.flush_all()

    assert seen_batches == [["M-A"], ["M-B"]]
    assert store.messages["M-A"]["status"] == "processed"
    assert store.messages["M-B"]["status"] == "processed"
