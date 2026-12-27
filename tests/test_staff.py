from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

import httpx
from langgraph.checkpoint.memory import MemorySaver

from app.graph.builder import GraphDeps, build_order_desk_graph
from app.main import create_app
from app.schemas import Intent, IntentResult
from tests.test_graph import FakeLLM, FakeWhatsApp, InMemoryGraphStore, _settings
from tests.test_whatsapp import InMemoryWebhookAndBurstStore

NOW_UTC = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
STAFF_AUTH = ("staff", "staff-password")


class InMemoryStaffStore:
    def __init__(self) -> None:
        self.queue: list[dict[str, Any]] = []
        self.drafts: list[dict[str, Any]] = []
        self.orders: dict[str, dict[str, Any]] = {}
        self.media: dict[str, dict[str, Any]] = {}
        self.threads: dict[str, str] = {}
        self.catalogue: list[dict[str, Any]] = [
            {
                "sku_id": "COLA-300",
                "name": "Classic Cola",
                "brand": "SolSpark",
                "pack_size": "300ml x 24 cans",
                "units_per_case": 24,
                "unit": "case",
                "price": Decimal("480.00"),
                "tax_rate": Decimal("0.2800"),
                "stock": 20,
                "currency": "INR",
                "is_active": True,
            },
            {
                "sku_id": "COLA-750",
                "name": "Classic Cola",
                "brand": "SolSpark",
                "pack_size": "750ml x 12 bottles",
                "units_per_case": 12,
                "unit": "case",
                "price": Decimal("420.00"),
                "tax_rate": Decimal("0.2800"),
                "stock": 10,
                "currency": "INR",
                "is_active": True,
            },
        ]

    async def list_open_queue(self, *, limit: int = 100) -> list[dict[str, Any]]:
        open_items = [i for i in self.queue if i["status"] in {"open", "in_review"}]
        open_items.sort(key=lambda i: (i["created_at"], i["id"]))
        return open_items[:limit]

    async def list_unanswered_drafts(self, *, limit: int = 100) -> list[dict[str, Any]]:
        items = sorted(self.drafts, key=lambda d: (d["updated_at"], d["order_id"]))
        return items[:limit]

    async def get_case(self, item_id: int) -> dict[str, Any] | None:
        return next((i for i in self.queue if i["id"] == item_id), None)

    async def get_shop(self, shop_id: str) -> dict[str, Any] | None:
        return {"shop_id": shop_id, "shop_name": "Sunrise Mart", "phone": "+910000000001"}

    async def get_message(self, message_id: str) -> dict[str, Any] | None:
        return None

    async def get_open_thread_id(self, shop_id: str) -> str | None:
        return self.threads.get(shop_id)

    async def get_media(self, message_id: str) -> dict[str, Any] | None:
        return self.media.get(message_id)

    async def list_catalogue(self) -> list[dict[str, Any]]:
        return list(self.catalogue)

    async def claim_and_resolve_case(
        self,
        item_id: int,
        *,
        status: str,
        assigned_to: str,
        resolution_action: str,
        resolution_note: str | None,
    ) -> dict[str, Any] | None:
        case = await self.get_case(item_id)
        if case is None or case["status"] not in {"open", "in_review"}:
            return None
        case["status"] = status
        case["assigned_to"] = assigned_to
        case["resolution_action"] = resolution_action
        case["resolution_note"] = resolution_note
        return case

    async def dismiss_open_errors(self, *, assigned_to: str) -> int:
        count = 0
        for item in self.queue:
            if item["status"] in {"open", "in_review"} and item["reason_code"] == "unhandled_error":
                item["status"] = "resolved"
                item["assigned_to"] = assigned_to
                item["resolution_action"] = "dismissed_error"
                item["resolution_note"] = "Bulk-dismissed from staff dashboard"
                count += 1
        return count

    async def update_draft_for_approval(self, **kwargs: Any) -> dict[str, Any]:
        self.orders[kwargs["draft_id"]] = {**kwargs, "status": "awaiting_staff"}
        return self.orders[kwargs["draft_id"]]

    async def list_orders_for_day(self, *, start_utc: datetime, end_utc: datetime) -> list[dict[str, Any]]:
        return [
            o
            for o in self.orders.values()
            if o["status"] in {"confirmed", "dispatched"}
        ]

    async def mark_dispatched(self, order_id: str, *, staff_user: str) -> dict[str, Any] | None:
        order = self.orders.get(order_id)
        if order is None or order["status"] != "confirmed":
            return None
        order["status"] = "dispatched"
        order["dispatched_by"] = staff_user
        return order


def _make_app(
    staff_store: InMemoryStaffStore,
    *,
    bridge_connected: bool = True,
    graph: Any = None,
    whatsapp_client: Any = None,
):
    async def health() -> dict[str, Any]:
        return {
            "connected": bridge_connected,
            "connection": "open" if bridge_connected else "close",
            "error": None if bridge_connected else "Bridge disconnected",
        }

    wh = InMemoryWebhookAndBurstStore()
    return create_app(
        settings=_settings(),
        webhook_repo=wh,
        burst_store=wh,
        staff_store=staff_store,
        whatsapp_client=whatsapp_client or FakeWhatsApp(),
        graph=graph,
        bridge_health_fn=health,
        now_fn=lambda: NOW_UTC,
        staff_followup_text="Staff will follow up.",
    )


async def test_basic_auth_required() -> None:
    app = _make_app(InMemoryStaffStore())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            r_missing = await client.get("/staff/needs-attention")
            r_wrong = await client.get("/staff/needs-attention", auth=("staff", "wrong"))
            r_ok = await client.get("/staff/needs-attention", auth=STAFF_AUTH)

    assert r_missing.status_code == 401
    assert r_wrong.status_code == 401
    assert r_ok.status_code == 200
    assert 'name="viewport"' in r_ok.text


async def test_needs_attention_oldest_first_and_bridge_disconnected_banner() -> None:
    store = InMemoryStaffStore()
    store.queue = [
        {"id": 2, "status": "open", "reason_code": "large_order", "summary": "Newer case", "phone": "+910000000002", "created_at": datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)},
        {"id": 1, "status": "open", "reason_code": "complaint", "summary": "Older case", "phone": "+910000000001", "created_at": datetime(2026, 12, 26, 8, 0, tzinfo=timezone.utc)},
    ]
    store.drafts = [
        {"order_id": "D-OLD", "shop_name": "Sunrise Mart", "phone": "+910000000001", "status": "awaiting_confirmation", "currency": "INR", "grand_total": Decimal("500.00"), "draft_version": 1, "updated_at": datetime(2026, 12, 26, 7, 0, tzinfo=timezone.utc)},
        {"order_id": "D-NEW", "shop_name": "Corner Basket", "phone": "+910000000002", "status": "needs_clarification", "currency": "INR", "grand_total": Decimal("0.00"), "draft_version": 1, "updated_at": datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)},
    ]
    app = _make_app(store, bridge_connected=False)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/staff/needs-attention", auth=STAFF_AUTH)

    assert resp.status_code == 200
    assert "WhatsApp Bridge Disconnected" in resp.text
    assert resp.text.index("Older case") < resp.text.index("Newer case")
    assert resp.text.index("D-OLD") < resp.text.index("D-NEW")


async def test_case_view_renders_media_transcript_and_resumes_graph_once() -> None:
    graph_store = InMemoryGraphStore()
    wa = FakeWhatsApp()
    llm = FakeLLM(intent=IntentResult(intent=Intent.COMPLAINT, language="en", reason="damaged"))
    graph = build_order_desk_graph(
        GraphDeps(store=graph_store, llm=llm, whatsapp=wa, settings=_settings(), now_fn=lambda: NOW_UTC),
        checkpointer=MemorySaver(),
    )
    thread_id = "thr-staff-1"
    await graph.ainvoke(
        {
            "thread_id": thread_id,
            "phone": "+910000000001",
            "chat_id": "910000000001@s.whatsapp.net",
            "messages": ["bottles leaked"],
            "message_ids": ["M-AUDIO-1", "M-IMG-1"],
            "audio_attachments": [],
            "image_attachments": [],
            "received_at_iso": NOW_UTC.isoformat(),
        },
        {"configurable": {"thread_id": thread_id}},
    )

    staff_store = InMemoryStaffStore()
    staff_store.threads["SHP-001"] = thread_id
    staff_store.queue = [
        {
            "id": 1,
            "status": "open",
            "shop_id": "SHP-001",
            "phone": "+910000000001",
            "message_id": "M-AUDIO-1",
            "order_id": None,
            "reason_code": "complaint",
            "summary": "damaged",
            "created_at": NOW_UTC,
            "details_json": {
                "thread_id": thread_id,
                "messages": ["bottles leaked"],
                "followup_messages": [{"message_id": "M-IMG-1", "text": "photo attached", "received_at": NOW_UTC.isoformat()}],
                "transcript": "two bottles leaked in crate",
                "issues": [{"code": "unreadable_input", "message": "smudged note"}],
                "draft": {"currency": "INR", "lines": [{"sku_id": "COLA-300", "quantity": 2}]},
            },
        }
    ]
    staff_store.media = {
        "M-AUDIO-1": {"media_content_type": "audio/ogg", "media_bytes": b"OGGDATA"},
        "M-IMG-1": {"media_content_type": "image/jpeg", "media_bytes": b"JPEGDATA"},
    }

    app = _make_app(staff_store, graph=graph, whatsapp_client=wa)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            view = await client.get("/staff/cases/1", auth=STAFF_AUTH)
            assert view.status_code == 200
            assert "<audio controls" in view.text
            assert "/staff/media/M-AUDIO-1" in view.text
            assert "/staff/media/M-IMG-1" in view.text
            assert "two bottles leaked in crate" in view.text

            media_res = await client.get("/staff/media/M-AUDIO-1", auth=STAFF_AUTH)
            assert media_res.status_code == 200
            assert media_res.headers["x-content-type-options"] == "nosniff"
            assert media_res.content == b"OGGDATA"

            # First decision succeeds
            r1 = await client.post(
                "/staff/cases/1/decide",
                auth=STAFF_AUTH,
                data={"action": "reject", "note": "Need clearer photo", "reply_text": "Please resend photo"},
                follow_redirects=False,
            )
            # Second identical submit is blocked cleanly
            r2 = await client.post(
                "/staff/cases/1/decide",
                auth=STAFF_AUTH,
                data={"action": "reject", "note": "Duplicate"},
                follow_redirects=False,
            )

    assert r1.status_code == 303
    assert "decision_saved" in r1.headers["location"]
    assert r2.status_code == 303
    assert "already_handled" in r2.headers["location"]
    assert staff_store.queue[0]["status"] == "rejected"


async def test_decide_surfaces_send_failure_clearly() -> None:
    class FailingGraph:
        async def aupdate_state(self, *args: Any) -> None:
            return None

        async def ainvoke(self, *args: Any) -> Any:
            raise RuntimeError("bridge offline")

    store = InMemoryStaffStore()
    store.threads["SHP-001"] = "thr-fail-1"
    store.queue = [
        {
            "id": 7,
            "status": "open",
            "shop_id": "SHP-001",
            "phone": "+910000000001",
            "order_id": None,
            "reason_code": "complaint",
            "summary": "test",
            "created_at": NOW_UTC,
            "details_json": {"thread_id": "thr-fail-1"},
        }
    ]
    app = _make_app(store, graph=FailingGraph())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/staff/cases/7/decide",
                auth=STAFF_AUTH,
                data={"action": "approve"},
                follow_redirects=False,
            )

    assert resp.status_code == 303
    assert "error=" in resp.headers["location"]
    assert "bridge" in resp.headers["location"]


async def test_orders_csv_export_and_double_dispatch_guard() -> None:
    store = InMemoryStaffStore()
    store.orders["ORD-1"] = {
        "order_id": "ORD-1",
        "shop_name": "=HYPERLINK('bad')",
        "phone": "+910000000001",
        "status": "confirmed",
        "currency": "INR",
        "subtotal": Decimal("480.00"),
        "tax_total": Decimal("134.40"),
        "grand_total": Decimal("614.40"),
        "delivery_date": date(2026, 12, 27),
        "lines": [{"sku_id": "COLA-300", "product_name": "Classic Cola", "pack_size": "300ml", "quantity": 1}],
    }
    app = _make_app(store)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            page = await client.get("/staff/orders", auth=STAFF_AUTH)
            csv_res = await client.get("/staff/orders.csv", auth=STAFF_AUTH)
            d1 = await client.post("/staff/orders/ORD-1/dispatch", auth=STAFF_AUTH, follow_redirects=False)
            d2 = await client.post("/staff/orders/ORD-1/dispatch", auth=STAFF_AUTH, follow_redirects=False)

    assert page.status_code == 200
    assert "ORD-1" in page.text
    assert csv_res.status_code == 200
    assert "text/csv" in csv_res.headers["content-type"]
    # Formula injection neutralized
    assert "'=HYPERLINK" in csv_res.text
    assert d1.status_code == 303 and "marked_dispatched" in d1.headers["location"]
    assert d2.status_code == 303 and "already_dispatched" in d2.headers["location"]
    assert store.orders["ORD-1"]["status"] == "dispatched"


async def test_change_after_dispatch_refused_and_sent_to_staff_queue() -> None:
    graph_store = InMemoryGraphStore()
    graph_store.orders["ORD-DISP-1"] = {
        "order_id": "ORD-DISP-1",
        "shop_id": "SHP-001",
        "status": "dispatched",
        "currency": "INR",
    }
    wa = FakeWhatsApp()
    llm = FakeLLM(intent=IntentResult(intent=Intent.CANCEL_ORDER, language="en", reason="wants cancel"))
    graph = build_order_desk_graph(
        GraphDeps(store=graph_store, llm=llm, whatsapp=wa, settings=_settings(), now_fn=lambda: NOW_UTC),
        checkpointer=MemorySaver(),
    )
    paused = await graph.ainvoke(
        {
            "thread_id": "thr-disp-1",
            "phone": "+910000000001",
            "chat_id": "910000000001@s.whatsapp.net",
            "messages": ["cancel my order"],
            "message_ids": ["MD-1"],
            "audio_attachments": [],
            "image_attachments": [],
            "received_at_iso": NOW_UTC.isoformat(),
        },
        {"configurable": {"thread_id": "thr-disp-1"}},
    )
    assert paused["__interrupt__"][0].value["kind"] == "staff_review"
    assert paused["__interrupt__"][0].value["reason_code"] == "change_after_dispatch"
    assert graph_store.orders["ORD-DISP-1"]["status"] == "dispatched"


async def test_wa_qr_page_and_svg_require_auth_and_render_safely() -> None:
    class FakeQrWhatsApp(FakeWhatsApp):
        async def get_qr(self) -> dict[str, Any]:
            return {
                "connected": False,
                "connection": "connecting",
                "has_qr": True,
                "qr_svg": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10" fill="#ffffff"/></svg>',
                "updated_at": "2026-12-27T00:00:00.000Z",
                "error": None,
            }

    app = _make_app(
        InMemoryStaffStore(),
        bridge_connected=False,
        whatsapp_client=FakeQrWhatsApp(),
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            r_unauth = await client.get("/staff/wa-qr")
            r_page = await client.get("/staff/wa-qr", auth=STAFF_AUTH)
            r_svg = await client.get("/staff/wa-qr.svg", auth=STAFF_AUTH)

    assert r_unauth.status_code == 401
    assert r_page.status_code == 200
    assert "/staff/wa-qr.svg" in r_page.text
    assert r_svg.status_code == 200
    assert r_svg.headers["content-type"].startswith("image/svg+xml")
    assert r_svg.headers["cache-control"] == "no-store"
    assert r_svg.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in r_svg.headers["content-security-policy"]
    assert r_svg.text.startswith("<svg ")


async def test_approve_shop_registration_creates_shop_and_notifies_whatsapp() -> None:
    store = InMemoryStaffStore()
    created_shops: list[dict[str, Any]] = []

    async def create_shop_from_registration(**kwargs: Any) -> dict[str, Any]:
        created_shops.append(kwargs)
        return dict(kwargs)

    store.create_shop_from_registration = create_shop_from_registration  # type: ignore[attr-defined]
    store.queue = [
        {
            "id": 170,
            "status": "open",
            "reason_code": "shop_registration",
            "summary": "New shop registration request: Arvendra Cola",
            "phone": "+919457394775",
            "chat_id": "919457394775@s.whatsapp.net",
            "shop_id": None,
            "details_json": {"submitted_shop_name": "Arvendra Cola"},
            "created_at": NOW_UTC,
        }
    ]
    wa = FakeWhatsApp()
    app = _make_app(store, whatsapp_client=wa)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            page = await client.get("/staff/cases/170", auth=STAFF_AUTH)
            resp = await client.post(
                "/staff/cases/170/decide",
                auth=STAFF_AUTH,
                data={
                    "action": "approve",
                    "shop_name": "Arvendra Cola",
                    "currency": "INR",
                    "credit_limit": "25000",
                    "max_order_total": "10000",
                },
                follow_redirects=False,
            )

    assert page.status_code == 200
    assert "Shop Registration Details" in page.text
    assert resp.status_code == 303 and "decision_saved" in resp.headers["location"]
    assert len(created_shops) == 1
    assert created_shops[0]["shop_name"] == "Arvendra Cola"
    assert created_shops[0]["phone"] == "+919457394775"
    assert len(wa.sent) == 1
    assert "Arvendra Cola" in wa.sent[0][1]


async def test_reply_on_non_graph_case_sends_whatsapp_message() -> None:
    store = InMemoryStaffStore()
    store.queue = [
        {
            "id": 9,
            "status": "open",
            "reason_code": "unhandled_error",
            "summary": "Unhandled error while processing inbound message batch",
            "phone": "+918840700137",
            "chat_id": "152643322290352@lid",
            "shop_id": None,
            "details_json": {"error": "old error"},
            "created_at": NOW_UTC,
        }
    ]
    wa = FakeWhatsApp()
    app = _make_app(store, whatsapp_client=wa)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            page = await client.get("/staff/cases/9", auth=STAFF_AUTH)
            resp = await client.post(
                "/staff/cases/9/decide",
                auth=STAFF_AUTH,
                data={"action": "reply", "reply_text": "sorry"},
                follow_redirects=False,
            )

    assert page.status_code == 200
    assert 'id="decision-action"' in page.text
    assert resp.status_code == 303 and "decision_saved" in resp.headers["location"]
    assert wa.sent == [("152643322290352@lid", "sorry")]


async def test_dismiss_open_errors_leaves_real_cases_visible() -> None:
    store = InMemoryStaffStore()
    store.queue = [
        {
            "id": 10,
            "status": "open",
            "reason_code": "unhandled_error",
            "summary": "Unhandled error while processing inbound message batch",
            "phone": "+919160001281",
            "chat_id": "919160001281@s.whatsapp.net",
            "shop_id": "SHP-ERR",
            "details_json": {"error": "old 404"},
            "created_at": NOW_UTC,
        },
        {
            "id": 182,
            "status": "open",
            "reason_code": "unreadable_input",
            "summary": "Blurry photo",
            "phone": "+918840700137",
            "chat_id": "152643322290352@lid",
            "shop_id": "SHP-1",
            "order_id": "DRF-BLUR-1",
            "details_json": {"unreadable_parts": ["Line 1 blurry"]},
            "created_at": NOW_UTC,
        },
    ]
    store.threads["SHP-ERR"] = "thr-err"
    wa = FakeWhatsApp()
    app = _make_app(store, whatsapp_client=wa)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            before = await client.get("/staff/needs-attention", auth=STAFF_AUTH)
            assert "Dismiss All Error Alerts" in before.text
            resp = await client.post("/staff/cases/dismiss-errors", auth=STAFF_AUTH, follow_redirects=False)
            after = await client.get("/staff/needs-attention", auth=STAFF_AUTH)

    assert resp.status_code == 303 and "dismissed_errors" in resp.headers["location"]
    assert "DRF-BLUR-1" in after.text
    assert "Dismiss All Error Alerts" not in after.text
    assert store.queue[0]["status"] == "resolved"
    assert store.queue[1]["status"] == "open"
    assert wa.sent == []
