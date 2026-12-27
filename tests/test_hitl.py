import asyncio
from datetime import datetime, timezone
import os
import sys
from typing import Any
import uuid

from dotenv import load_dotenv
import httpx
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Command
import pytest

from app.db.pool import create_checkpoint_pool
from app.graph.builder import GraphDeps, build_order_desk_graph
from app.graph.runner import OrderDeskRunner
from app.main import create_app
from app.schemas import (
    ClarifyInterruptPayload,
    Intent,
    IntentResult,
    LineIssueCode,
    ParsedLine,
    ParsedOrder,
    ReplyInterpretation,
    ReplyKind,
    ShopConfirmInterruptPayload,
    StaffDecision,
    StaffDecisionAction,
    StaffReviewInterruptPayload,
)
from app.whatsapp.burst import BurstBatch, BurstItem
from tests.test_graph import FakeLLM, FakeWhatsApp, InMemoryGraphStore, _settings
from tests.test_whatsapp import InMemoryWebhookAndBurstStore

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

load_dotenv()
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
requires_db = pytest.mark.skipif(not DATABASE_URL, reason="DATABASE_URL not configured")

UTC_NOW = datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)


def _batch(
    message_id: str,
    text: str,
    *,
    phone: str = "+910000000001",
    shop_id: str | None = "SHP-001",
    expected_draft_version: int | None = None,
) -> BurstBatch:
    row: dict[str, Any] = {
        "id": 1,
        "message_id": message_id,
        "phone": phone,
        "chat_id": f"{phone.lstrip('+')}@s.whatsapp.net",
        "shop_id": shop_id,
        "type": "text",
        "text": text,
        "has_media": False,
        "received_at": UTC_NOW,
    }
    if expected_draft_version is not None:
        row["expected_draft_version"] = expected_draft_version
    return BurstBatch(
        phone=phone,
        chat_id=row["chat_id"],
        shop_id=shop_id,
        items=[BurstItem(row=row)],
    )


async def test_clarify_then_confirm_payloads_and_no_resend() -> None:
    store = InMemoryGraphStore()
    burst_store = InMemoryWebhookAndBurstStore()
    wa = FakeWhatsApp()
    llm = FakeLLM(
        intent=IntentResult(intent=Intent.NEW_ORDER, language="en", reason="order"),
        parsed_orders=[
            ParsedOrder(
                lines=[
                    ParsedLine(
                        raw_phrase="2 cola",
                        sku_id=None,
                        candidate_sku_ids=["COLA-300", "COLA-750"],
                        quantity=2,
                        unit="case",
                        issue=LineIssueCode.AMBIGUOUS_SKU,
                    )
                ]
            )
        ],
        replies=[
            ReplyInterpretation(kind=ReplyKind.CHOICE, selected_sku_id="COLA-300", language="en", reason="300ml"),
            ReplyInterpretation(kind=ReplyKind.YES, language="en", reason="yes"),
        ],
    )
    graph = build_order_desk_graph(
        GraphDeps(store=store, llm=llm, whatsapp=wa, settings=_settings(), now_fn=lambda: UTC_NOW),
        checkpointer=MemorySaver(),
    )
    runner = OrderDeskRunner(graph=graph, graph_store=store, burst_store=burst_store, llm=llm, whatsapp=wa)

    burst_store.messages["M-1"] = {"status": "processing"}
    r1 = await runner.handle_batch(_batch("M-1", "2 cola"))
    c_payload = ClarifyInterruptPayload.model_validate(r1["__interrupt__"][0].value)
    assert c_payload.draft_version == 1

    burst_store.messages["M-2"] = {"status": "processing"}
    r2 = await runner.handle_batch(_batch("M-2", "300ml cans"))
    s_payload = ShopConfirmInterruptPayload.model_validate(r2["__interrupt__"][0].value)
    assert s_payload.draft_version == 2

    burst_store.messages["M-3"] = {"status": "processing"}
    r3 = await runner.handle_batch(_batch("M-3", "yes"))
    assert r3["outcome"] == "confirmed_order"
    assert llm.compose_goals.count("ask_shop_to_clarify_order_issues") == 1
    assert llm.compose_goals.count("present_order_summary_and_ask_confirmation") == 1
    assert store.products["COLA-300"]["stock"] == 18


async def test_change_after_summary_updates_version_and_never_confirms_old_draft() -> None:
    store = InMemoryGraphStore()
    burst_store = InMemoryWebhookAndBurstStore()
    wa = FakeWhatsApp()
    llm = FakeLLM(
        parsed_orders=[
            ParsedOrder(lines=[ParsedLine(raw_phrase="2 cola", sku_id="COLA-300", quantity=2, unit="case")]),
            ParsedOrder(lines=[ParsedLine(raw_phrase="4 cola", sku_id="COLA-300", quantity=4, unit="case")]),
        ],
        replies=[
            ReplyInterpretation(kind=ReplyKind.CORRECTION, correction_text="make it 4 cases", language="en", reason="changed qty"),
            ReplyInterpretation(kind=ReplyKind.YES, language="en", reason="confirmed v2"),
        ],
    )
    graph = build_order_desk_graph(
        GraphDeps(store=store, llm=llm, whatsapp=wa, settings=_settings(), now_fn=lambda: UTC_NOW),
        checkpointer=MemorySaver(),
    )
    runner = OrderDeskRunner(graph=graph, graph_store=store, burst_store=burst_store, llm=llm, whatsapp=wa)

    burst_store.messages["M-1"] = {"status": "processing"}
    p1 = await runner.handle_batch(_batch("M-1", "2 cases cola"))
    v1 = ShopConfirmInterruptPayload.model_validate(p1["__interrupt__"][0].value)
    assert v1.draft_version == 1

    burst_store.messages["M-2"] = {"status": "processing"}
    p2 = await runner.handle_batch(_batch("M-2", "make it 4 cases"))
    v2 = ShopConfirmInterruptPayload.model_validate(p2["__interrupt__"][0].value)
    assert v2.draft_version == 2
    assert store.products["COLA-300"]["stock"] == 20  # v1 was never confirmed

    burst_store.messages["M-3"] = {"status": "processing"}
    done = await runner.handle_batch(_batch("M-3", "yes"))
    assert done["outcome"] == "confirmed_order"
    assert store.products["COLA-300"]["stock"] == 16  # 4 cases reserved


async def test_yes_arriving_for_old_draft_version_resends_latest_summary() -> None:
    store = InMemoryGraphStore()
    burst_store = InMemoryWebhookAndBurstStore()
    wa = FakeWhatsApp()
    llm = FakeLLM(
        parsed_orders=[
            ParsedOrder(lines=[ParsedLine(raw_phrase="2 cola", sku_id="COLA-300", quantity=2, unit="case")]),
            ParsedOrder(lines=[ParsedLine(raw_phrase="5 cola", sku_id="COLA-300", quantity=5, unit="case")]),
        ],
        replies=[
            ReplyInterpretation(kind=ReplyKind.CORRECTION, correction_text="5 cases", language="en", reason="change"),
            ReplyInterpretation(kind=ReplyKind.YES, language="en", reason="stale yes for v1"),
            ReplyInterpretation(kind=ReplyKind.YES, language="en", reason="fresh yes for v2"),
        ],
    )
    graph = build_order_desk_graph(
        GraphDeps(store=store, llm=llm, whatsapp=wa, settings=_settings(), now_fn=lambda: UTC_NOW),
        checkpointer=MemorySaver(),
    )
    runner = OrderDeskRunner(graph=graph, graph_store=store, burst_store=burst_store, llm=llm, whatsapp=wa)

    for mid in ("M-1", "M-2", "M-3", "M-4"):
        burst_store.messages[mid] = {"status": "processing"}

    await runner.handle_batch(_batch("M-1", "2 cases cola"))
    await runner.handle_batch(_batch("M-2", "make it 5 cases"))

    # Stale yes referencing draft_version=1 MUST NOT confirm v2!
    repaused = await runner.handle_batch(_batch("M-3", "yes", expected_draft_version=1))
    assert "__interrupt__" in repaused
    payload = ShopConfirmInterruptPayload.model_validate(repaused["__interrupt__"][0].value)
    assert payload.draft_version == 2
    assert store.products["COLA-300"]["stock"] == 20
    assert llm.compose_goals.count("present_order_summary_and_ask_confirmation") == 3

    # Fresh yes referencing v2 confirms cleanly
    done = await runner.handle_batch(_batch("M-4", "yes", expected_draft_version=2))
    assert done["outcome"] == "confirmed_order"
    assert store.products["COLA-300"]["stock"] == 15


async def test_pending_staff_review_appends_message_and_keeps_paused() -> None:
    store = InMemoryGraphStore()
    burst_store = InMemoryWebhookAndBurstStore()
    wa = FakeWhatsApp()
    llm = FakeLLM(intent=IntentResult(intent=Intent.COMPLAINT, language="en", reason="damaged crate"))
    graph = build_order_desk_graph(
        GraphDeps(store=store, llm=llm, whatsapp=wa, settings=_settings(), now_fn=lambda: UTC_NOW),
        checkpointer=MemorySaver(),
    )
    runner = OrderDeskRunner(graph=graph, graph_store=store, burst_store=burst_store, llm=llm, whatsapp=wa)

    burst_store.messages["M-1"] = {"status": "processing"}
    paused = await runner.handle_batch(_batch("M-1", "bottles broke"))
    sr_payload = StaffReviewInterruptPayload.model_validate(paused["__interrupt__"][0].value)
    assert sr_payload.queue_item_id == 1

    # Shop sends follow-up while staff_review is paused
    burst_store.messages["M-2"] = {"status": "processing"}
    followup_res = await runner.handle_batch(_batch("M-2", "3 cans leaked too"))
    assert followup_res["action"] == "appended_to_staff_case"
    assert store.staff_queue[0]["details"]["followup_messages"][0]["text"] == "3 cans leaked too"
    assert "acknowledge_staff_still_checking_case" in llm.compose_goals

    # staff_review interrupt is still paused and can be resolved by staff
    thread_id = store.threads["SHP-001"]
    decision = StaffDecision(
        queue_item_id=1,
        action=StaffDecisionAction.REPLY,
        decided_by="ops_1",
        reply_text="Replacement crate scheduled.",
        decided_at=UTC_NOW,
    )
    resolved = await graph.ainvoke(
        Command(resume=decision.model_dump(mode="json")),
        {"configurable": {"thread_id": thread_id}},
    )
    assert resolved["outcome"] == "answered_question"
    assert store.staff_queue[0]["status"] == "resolved"


async def test_duplicate_webhook_during_pause_does_not_double_resume() -> None:
    store = InMemoryGraphStore()
    webhook_store = InMemoryWebhookAndBurstStore()
    wa = FakeWhatsApp()
    llm = FakeLLM(
        parsed_orders=[
            ParsedOrder(lines=[ParsedLine(raw_phrase="2 cola", sku_id="COLA-300", quantity=2, unit="case")])
        ],
        replies=[ReplyInterpretation(kind=ReplyKind.YES, language="en", reason="yes")],
    )
    graph = build_order_desk_graph(
        GraphDeps(store=store, llm=llm, whatsapp=wa, settings=_settings(burst_wait_seconds=0.01), now_fn=lambda: UTC_NOW),
        checkpointer=MemorySaver(),
    )
    runner = OrderDeskRunner(graph=graph, graph_store=store, burst_store=webhook_store, llm=llm, whatsapp=wa)
    settings = _settings(burst_wait_seconds=0.01)
    app = create_app(
        settings=settings,
        webhook_repo=webhook_store,
        burst_store=webhook_store,
        whatsapp_client=wa,
        batch_handler=runner.handle_batch,
        staff_followup_text="Staff will follow up.",
    )
    headers = {"X-Bridge-Secret": settings.bridge_shared_secret.get_secret_value()}

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            r1 = await client.post(
                "/webhook",
                headers=headers,
                json={
                    "message_id": "DUP-1",
                    "phone": "+910000000001",
                    "chat_id": "910000000001@s.whatsapp.net",
                    "type": "text",
                    "text": "2 cases cola",
                    "received_at": UTC_NOW.isoformat(),
                },
            )
            await asyncio.sleep(0.03)
            await app.state.burst_processor.flush_all()

            r_dup = await client.post(
                "/webhook",
                headers=headers,
                json={
                    "message_id": "DUP-1",
                    "phone": "+910000000001",
                    "chat_id": "910000000001@s.whatsapp.net",
                    "type": "text",
                    "text": "2 cases cola",
                    "received_at": UTC_NOW.isoformat(),
                },
            )
            await app.state.burst_processor.flush_all()

    assert r1.status_code == 202
    assert r_dup.status_code == 200
    assert r_dup.json()["status"] == "duplicate"
    # Silence confirms nothing; unanswered draft visible in dashboard query
    unanswered = await store.list_unanswered_drafts()
    assert len(unanswered) == 1
    assert unanswered[0]["status"] == "awaiting_confirmation"
    assert store.products["COLA-300"]["stock"] == 20


@requires_db
async def test_restart_app_between_question_and_answer_neon() -> None:
    thread_id = f"thr-restart-{uuid.uuid4().hex[:10]}"
    store = InMemoryGraphStore()
    store.threads["SHP-001"] = thread_id
    burst_store = InMemoryWebhookAndBurstStore()
    wa = FakeWhatsApp()
    llm = FakeLLM(
        parsed_orders=[
            ParsedOrder(lines=[ParsedLine(raw_phrase="2 cola", sku_id="COLA-300", quantity=2, unit="case")])
        ],
        replies=[ReplyInterpretation(kind=ReplyKind.YES, language="en", reason="yes")],
    )

    # Instance 1: sends summary and pauses at shop_confirm, then shuts down completely
    pool1 = create_checkpoint_pool(DATABASE_URL, min_size=1, max_size=2)
    await pool1.open()
    try:
        saver1 = AsyncPostgresSaver(pool1)
        await saver1.setup()
        graph1 = build_order_desk_graph(
            GraphDeps(store=store, llm=llm, whatsapp=wa, settings=_settings(), now_fn=lambda: UTC_NOW),
            checkpointer=saver1,
        )
        runner1 = OrderDeskRunner(graph=graph1, graph_store=store, burst_store=burst_store, llm=llm, whatsapp=wa)
        burst_store.messages["MR-1"] = {"status": "processing"}
        paused = await runner1.handle_batch(_batch("MR-1", "2 cases cola"))
        assert paused["__interrupt__"][0].value["kind"] == "shop_confirm"
    finally:
        await pool1.close()

    # Instance 2: brand new pool, saver, graph, and runner after "restart"
    pool2 = create_checkpoint_pool(DATABASE_URL, min_size=1, max_size=2)
    await pool2.open()
    try:
        saver2 = AsyncPostgresSaver(pool2)
        graph2 = build_order_desk_graph(
            GraphDeps(store=store, llm=llm, whatsapp=wa, settings=_settings(), now_fn=lambda: UTC_NOW),
            checkpointer=saver2,
        )
        runner2 = OrderDeskRunner(graph=graph2, graph_store=store, burst_store=burst_store, llm=llm, whatsapp=wa)
        burst_store.messages["MR-2"] = {"status": "processing"}
        done = await runner2.handle_batch(_batch("MR-2", "yes"))
        assert done["outcome"] == "confirmed_order"
        assert store.products["COLA-300"]["stock"] == 18
        assert llm.compose_goals.count("present_order_summary_and_ask_confirmation") == 1

        async with pool2.connection() as conn:
            await conn.execute("DELETE FROM checkpoint_writes WHERE thread_id = %s", (thread_id,))
            await conn.execute("DELETE FROM checkpoint_blobs WHERE thread_id = %s", (thread_id,))
            await conn.execute("DELETE FROM checkpoints WHERE thread_id = %s", (thread_id,))
    finally:
        await pool2.close()


async def test_pending_staff_review_does_not_trap_query_or_new_order() -> None:
    store = InMemoryGraphStore()
    burst_store = InMemoryWebhookAndBurstStore()
    wa = FakeWhatsApp()
    llm = FakeLLM(
        intents=[
            # Turn 1: policy/other -> opens staff_review #1 on T1
            IntentResult(intent=Intent.OTHER, language="en", reason="unhandled inquiry"),
            # Turn 2: runner check for read-only stock query
            IntentResult(intent=Intent.STOCK_OR_PRICE_QUERY, language="en", reason="stock"),
            # Turn 2: graph classify_intent inside ephemeral query thread
            IntentResult(intent=Intent.STOCK_OR_PRICE_QUERY, language="en", reason="stock"),
            # Turn 3: runner check for new order -> rotates shop_threads off T1
            IntentResult(intent=Intent.NEW_ORDER, language="en", reason="new order"),
            # Turn 3: graph classify_intent on fresh thread T2
            IntentResult(intent=Intent.NEW_ORDER, language="en", reason="new order"),
        ],
        parsed_orders=[
            ParsedOrder(lines=[ParsedLine(raw_phrase="2 cola", sku_id="COLA-300", quantity=2, unit="case")])
        ],
        replies=[ReplyInterpretation(kind=ReplyKind.YES, language="en", reason="confirmed")],
    )
    graph = build_order_desk_graph(
        GraphDeps(store=store, llm=llm, whatsapp=wa, settings=_settings(), now_fn=lambda: UTC_NOW),
        checkpointer=MemorySaver(),
    )
    runner = OrderDeskRunner(graph=graph, graph_store=store, burst_store=burst_store, llm=llm, whatsapp=wa)

    # Turn 1: Escalates to staff_review #1 and stores thread_id in details
    burst_store.messages["MT-1"] = {"status": "processing"}
    paused = await runner.handle_batch(_batch("MT-1", "can I get a custom rebate?"))
    assert paused["__interrupt__"][0].value["kind"] == "staff_review"
    old_thread = store.threads["SHP-001"]
    assert store.staff_queue[0]["details"]["thread_id"] == old_thread

    # Turn 2: Stock query is answered immediately without appending to staff_queue #1
    burst_store.messages["MT-2"] = {"status": "processing"}
    q_res = await runner.handle_batch(_batch("MT-2", "do you have classic cola?"))
    assert q_res["outcome"] == "answered_question"
    assert "followup_messages" not in store.staff_queue[0]["details"]
    query_facts = llm.compose_facts[-1]
    assert query_facts["order_cutoff_time"] == "17:00"
    assert query_facts["timezone"] == "Asia/Kolkata"

    # Turn 3: New order rotates to a fresh thread, includes brand & pack_size, and confirms cleanly
    burst_store.messages["MT-3"] = {"status": "processing"}
    o_paused = await runner.handle_batch(_batch("MT-3", "send 2 cases SolSpark Classic Cola 300ml cans"))
    assert o_paused["__interrupt__"][0].value["kind"] == "shop_confirm"
    new_thread = store.threads["SHP-001"]
    assert new_thread != old_thread
    assert store.staff_queue[0]["details"]["thread_id"] == old_thread
    confirm_line = llm.compose_facts[-1]["order"]["lines"][0]
    assert confirm_line["brand"] == "SolSpark"
    assert confirm_line["pack_size"] == "300ml x 24 cans"

    burst_store.messages["MT-4"] = {"status": "processing"}
    o_done = await runner.handle_batch(_batch("MT-4", "yes"))
    assert o_done["outcome"] == "confirmed_order"
    assert store.products["COLA-300"]["stock"] == 18

    # Old staff case #1 is still independently resumable via its pinned thread_id
    decision = StaffDecision(
        queue_item_id=1,
        action=StaffDecisionAction.REPLY,
        decided_by="ops_1",
        reply_text="Rebate denied; catalog pricing applies.",
        decided_at=UTC_NOW,
    )
    resolved = await graph.ainvoke(
        Command(resume=decision.model_dump(mode="json")),
        {"configurable": {"thread_id": old_thread}},
    )
    assert resolved["outcome"] == "answered_question"
    assert store.staff_queue[0]["status"] == "resolved"


async def test_sequential_runs_on_same_thread_reset_stale_state() -> None:
    store = InMemoryGraphStore()
    burst_store = InMemoryWebhookAndBurstStore()
    wa = FakeWhatsApp()
    llm = FakeLLM(
        intents=[
            IntentResult(intent=Intent.NEW_ORDER, language="en", reason="first order"),
            IntentResult(intent=Intent.NEW_ORDER, language="en", reason="second order"),
        ],
        parsed_orders=[
            ParsedOrder(lines=[ParsedLine(raw_phrase="2 cola", sku_id="COLA-300", quantity=2, unit="case")]),
            ParsedOrder(lines=[ParsedLine(raw_phrase="1 cola", sku_id="COLA-750", quantity=1, unit="case")]),
        ],
        replies=[
            ReplyInterpretation(kind=ReplyKind.NO, language="en", reason="cancel draft"),
            ReplyInterpretation(kind=ReplyKind.YES, language="en", reason="confirm second"),
        ],
    )
    graph = build_order_desk_graph(
        GraphDeps(store=store, llm=llm, whatsapp=wa, settings=_settings(), now_fn=lambda: UTC_NOW),
        checkpointer=MemorySaver(),
    )
    runner = OrderDeskRunner(graph=graph, graph_store=store, burst_store=burst_store, llm=llm, whatsapp=wa)

    burst_store.messages["MS-1"] = {"status": "processing"}
    await runner.handle_batch(_batch("MS-1", "2 cola 300ml"))
    burst_store.messages["MS-2"] = {"status": "processing"}
    cancelled = await runner.handle_batch(_batch("MS-2", "no cancel"))
    assert cancelled["outcome"] == "cancelled_order"

    # Second order on SAME thread must start at draft_version=1 with ONLY COLA-750 (no stale COLA-300!).
    burst_store.messages["MS-3"] = {"status": "processing"}
    paused2 = await runner.handle_batch(_batch("MS-3", "1 cola 750ml"))
    assert paused2["__interrupt__"][0].value["draft_version"] == 1
    assert [line["sku_id"] for line in paused2["priced_draft"]["lines"]] == ["COLA-750"]

    burst_store.messages["MS-4"] = {"status": "processing"}
    done2 = await runner.handle_batch(_batch("MS-4", "yes"))
    assert done2["outcome"] == "confirmed_order"
    assert store.products["COLA-300"]["stock"] == 20
    assert store.products["COLA-750"]["stock"] == 9


async def test_execute_cancel_refuses_when_dispatched_mid_confirm() -> None:
    store = InMemoryGraphStore()
    store.orders["ORD-RACE-1"] = {
        "order_id": "ORD-RACE-1",
        "shop_id": "SHP-001",
        "status": "confirmed",
        "currency": "INR",
    }
    wa = FakeWhatsApp()
    llm = FakeLLM(
        intent=IntentResult(intent=Intent.CANCEL_ORDER, language="en", reason="cancel"),
        replies=[ReplyInterpretation(kind=ReplyKind.YES, language="en", reason="yes cancel")],
    )
    graph = build_order_desk_graph(
        GraphDeps(store=store, llm=llm, whatsapp=wa, settings=_settings(), now_fn=lambda: UTC_NOW),
        checkpointer=MemorySaver(),
    )
    config = {"configurable": {"thread_id": "thr-race-1"}}
    paused = await graph.ainvoke(
        {
            "thread_id": "thr-race-1",
            "phone": "+910000000001",
            "chat_id": "910000000001@s.whatsapp.net",
            "messages": ["cancel my order"],
            "message_ids": ["MR-C1"],
            "audio_attachments": [],
            "image_attachments": [],
            "received_at_iso": UTC_NOW.isoformat(),
        },
        config,
    )
    assert paused["__interrupt__"][0].value["kind"] == "confirm_cancel"

    # Staff dispatches the order before shop replies "yes".
    store.orders["ORD-RACE-1"]["status"] = "dispatched"
    res = await graph.ainvoke(Command(resume={"text": "yes", "messages": ["yes"]}), config)
    assert res["__interrupt__"][0].value["kind"] == "staff_review"
    assert res["__interrupt__"][0].value["reason_code"] == "change_after_dispatch"
    assert store.orders["ORD-RACE-1"]["status"] == "dispatched"
    assert "ORD-RACE-1" not in store.cancelled
