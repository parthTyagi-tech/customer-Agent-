import base64
from datetime import date
import logging
from typing import Any

from pydantic import BaseModel
import pytest

from app.llm.errors import (
    LLMInvalidOutputError,
    LLMInvocationError,
    LLMUnknownSkuError,
)
from app.llm.models import LLMRetryConfig, MediaAttachment
from app.llm.prompts import load_prompt
from app.llm.service import OrderDeskLLM
from app.schemas import (
    ComposedReply,
    Intent,
    IntentResult,
    LineIssueCode,
    ParsedLine,
    ParsedOrder,
    ReplyInterpretation,
    ReplyKind,
)

SAMPLE_CATALOGUE = [
    {
        "sku_id": "SKU-COLA-300",
        "name": "Classic Cola",
        "brand": "SolSpark",
        "pack_size": "300ml x 24 cans",
        "units_per_case": 24,
        "unit": "case",
        "price": "480.00",
        "stock": 50,
    },
    {
        "sku_id": "SKU-COLA-750",
        "name": "Classic Cola",
        "brand": "SolSpark",
        "pack_size": "750ml x 12 bottles",
        "units_per_case": 12,
        "unit": "case",
        "price": "420.00",
        "stock": 40,
    },
]

SAMPLE_ALIASES = [
    {"alias_text": "kala soda", "language": "hi", "sku_id": "SKU-COLA-300"},
]

SAMPLE_RECENT_ORDERS = [
    {"order_id": f"ORD-{i}", "status": "confirmed"} for i in range(1, 8)
]


class FakeStructuredRunnable:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[list[Any]] = []

    async def ainvoke(self, input: list[Any]) -> Any:
        self.calls.append(input)
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeModelFactory:
    def __init__(self, mapping: dict[tuple[str, type[BaseModel]], list[Any]]) -> None:
        self.runnables: dict[tuple[str, type[BaseModel]], FakeStructuredRunnable] = {
            key: FakeStructuredRunnable(val) for key, val in mapping.items()
        }
        self.requested: list[tuple[str, type[BaseModel]]] = []

    def build_structured(
        self,
        model_name: str,
        schema: type[BaseModel],
    ) -> FakeStructuredRunnable:
        self.requested.append((model_name, schema))
        return self.runnables[(model_name, schema)]


def _make_llm(
    factory: FakeModelFactory,
    *,
    sleeps: list[float] | None = None,
    max_attempts: int = 3,
) -> OrderDeskLLM:
    async def fake_sleep(delay: float) -> None:
        if sleeps is not None:
            sleeps.append(delay)

    return OrderDeskLLM(
        model_factory=factory,
        model_fast="fast-model",
        model_main="main-model",
        retry_config=LLMRetryConfig(
            max_attempts=max_attempts,
            base_delay_seconds=0.1,
            max_delay_seconds=1.0,
        ),
        sleep=fake_sleep,
    )


def test_prompt_files_exist_and_frame_untrusted_data() -> None:
    for name in ("route_message", "classify_intent", "parse_order", "interpret_reply"):
        text = load_prompt(name)
        assert "<untrusted_shop_message>" in text
    compose = load_prompt("compose_reply")
    assert "facts" in compose.lower()


async def test_classify_intent_uses_fast_model_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    expected = IntentResult(
        intent=Intent.NEW_ORDER,
        language="hi",
        reason="Shop requested cola cases",
    )
    factory = FakeModelFactory({("fast-model", IntentResult): [expected]})
    llm = _make_llm(factory)

    with caplog.at_level(logging.INFO, logger="app.llm.service"):
        result = await llm.classify_intent(
            messages=["5 case kala soda bhejo"],
            pending_question="Which pack size?",
        )

    assert result == expected
    assert factory.requested == [("fast-model", IntentResult)]
    human_blocks = factory.runnables[("fast-model", IntentResult)].calls[0][1].content
    human_text = "".join(b["text"] for b in human_blocks if b["type"] == "text")
    assert "<untrusted_shop_message>" in human_text
    assert "Which pack size?" in human_text
    assert "model=fast-model" in caplog.text
    assert "latency_ms=" in caplog.text
    assert "new_order" in caplog.text


async def test_route_message_and_classify_intent_send_audio_blocks() -> None:
    from app.schemas import GuardrailReason, RouterDecision, RouterLane

    audio_bytes = b"fake-voice-note-ogg"
    route_expected = RouterDecision(
        lane=RouterLane.BEVERAGE_ORDER_AND_QUERY,
        guardrail_reason=GuardrailReason.NONE,
        language="en",
        transcript="two orange drinks of 12 tetra packs",
        reason="spoken drink order",
    )
    intent_expected = IntentResult(
        intent=Intent.NEW_ORDER,
        language="en",
        transcript="two orange drinks of 12 tetra packs",
        reason="spoken drink order",
    )
    factory = FakeModelFactory(
        {
            ("fast-model", RouterDecision): [route_expected],
            ("fast-model", IntentResult): [intent_expected],
        }
    )
    llm = _make_llm(factory)
    audio = MediaAttachment(data=audio_bytes, mime_type="audio/ogg")

    route_res = await llm.route_message(messages=[], audio_attachments=[audio])
    intent_res = await llm.classify_intent(messages=[], audio_attachments=[audio])

    assert route_res == route_expected
    assert intent_res == intent_expected
    route_blocks = factory.runnables[("fast-model", RouterDecision)].calls[0][1].content
    intent_blocks = factory.runnables[("fast-model", IntentResult)].calls[0][1].content
    assert next(b for b in route_blocks if b["type"] == "audio")["mime_type"] == "audio/ogg"
    assert next(b for b in intent_blocks if b["type"] == "audio")["mime_type"] == "audio/ogg"


async def test_parse_order_uses_main_model_multimodal_blocks_and_caps_recent_orders(
    caplog: pytest.LogCaptureFixture,
) -> None:
    audio_bytes = b"fake-ogg-voice-note"
    image_bytes = b"fake-jpeg-order-photo"
    expected = ParsedOrder(
        lines=[
            ParsedLine(
                raw_phrase="cola",
                sku_id=None,
                candidate_sku_ids=["SKU-COLA-300", "SKU-COLA-750"],
                quantity=None,
                issue=LineIssueCode.AMBIGUOUS_SKU,
            )
        ],
        transcript="voice: need cola; image: cola",
        unreadable_parts=["bottom smudged line"],
    )
    factory = FakeModelFactory({("main-model", ParsedOrder): [expected]})
    llm = _make_llm(factory)

    with caplog.at_level(logging.INFO, logger="app.llm.service"):
        result = await llm.parse_order(
            text_messages=["see photo and audio"],
            audio_attachments=[MediaAttachment(data=audio_bytes, mime_type="audio/ogg")],
            image_attachments=[MediaAttachment(data=image_bytes, mime_type="image/jpeg")],
            catalogue=SAMPLE_CATALOGUE,
            shop_aliases=SAMPLE_ALIASES,
            recent_orders=SAMPLE_RECENT_ORDERS,
            today=date(2026, 12, 26),
        )

    assert result == expected
    assert factory.requested == [("main-model", ParsedOrder)]

    blocks = factory.runnables[("main-model", ParsedOrder)].calls[0][1].content
    audio_block = next(b for b in blocks if b["type"] == "audio")
    image_block = next(b for b in blocks if b["type"] == "image")
    assert audio_block["mime_type"] == "audio/ogg"
    assert base64.b64decode(audio_block["base64"]) == audio_bytes
    assert image_block["mime_type"] == "image/jpeg"
    assert base64.b64decode(image_block["base64"]) == image_bytes

    context_text = blocks[0]["text"]
    assert "2026-12-26" in context_text
    assert "kala soda" in context_text
    assert "ORD-5" in context_text
    assert "ORD-6" not in context_text  # capped to last 5 orders
    # Raw media base64 must never be logged
    assert audio_block["base64"] not in caplog.text
    assert image_block["base64"] not in caplog.text


async def test_parse_order_rejects_unknown_sku_and_retries() -> None:
    bad_order = ParsedOrder(
        lines=[ParsedLine(raw_phrase="cola", sku_id="INVENTED-SKU", quantity=2)]
    )
    good_order = ParsedOrder(
        lines=[ParsedLine(raw_phrase="cola", sku_id="SKU-COLA-300", quantity=2)]
    )
    sleeps: list[float] = []
    factory = FakeModelFactory({("main-model", ParsedOrder): [bad_order, good_order]})
    llm = _make_llm(factory, sleeps=sleeps)

    result = await llm.parse_order(
        text_messages=["2 cases cola"],
        catalogue=SAMPLE_CATALOGUE,
        shop_aliases=SAMPLE_ALIASES,
        recent_orders=[],
        today=date(2026, 12, 26),
    )
    assert result == good_order
    assert sleeps == [0.1]

    # Exhausting retries raises typed LLMUnknownSkuError (including unknown candidate SKU)
    bad_candidate = ParsedOrder(
        lines=[
            ParsedLine(
                raw_phrase="cola",
                sku_id=None,
                candidate_sku_ids=["SKU-COLA-300", "FAKE-SKU"],
                issue=LineIssueCode.AMBIGUOUS_SKU,
            )
        ]
    )
    factory_fail = FakeModelFactory(
        {("main-model", ParsedOrder): [bad_candidate, bad_candidate]}
    )
    llm_fail = _make_llm(factory_fail, max_attempts=2)
    with pytest.raises(LLMUnknownSkuError) as exc_info:
        await llm_fail.parse_order(
            text_messages=["cola"],
            catalogue=SAMPLE_CATALOGUE,
            shop_aliases=[],
            recent_orders=[],
            today=date(2026, 12, 26),
        )
    assert exc_info.value.unknown_sku_ids == ["FAKE-SKU"]


async def test_interpret_reply_supports_audio_and_rejects_disallowed_sku() -> None:
    good = ReplyInterpretation(
        kind=ReplyKind.CHOICE,
        selected_sku_id="SKU-COLA-300",
        language="kn",
        transcript="can wala kodi",
        reason="Shop selected 300ml can pack",
    )
    bad = ReplyInterpretation(
        kind=ReplyKind.CHOICE,
        selected_sku_id="WRONG-SKU",
        language="kn",
        reason="Wrong SKU",
    )
    factory = FakeModelFactory({("fast-model", ReplyInterpretation): [bad, good]})
    llm = _make_llm(factory, max_attempts=2)

    result = await llm.interpret_reply(
        pending_question="300ml cans or 750ml bottles?",
        audio_attachments=[MediaAttachment(data=b"audio", mime_type="audio/ogg")],
        allowed_sku_ids=["SKU-COLA-300", "SKU-COLA-750"],
    )
    assert result == good
    blocks = factory.runnables[("fast-model", ReplyInterpretation)].calls[0][1].content
    assert any(b["type"] == "audio" for b in blocks)


async def test_compose_reply_uses_fast_model_with_facts_only() -> None:
    expected = ComposedReply(text="Your order total is INR 500.00.", language="en")
    factory = FakeModelFactory({("fast-model", ComposedReply): [expected]})
    llm = _make_llm(factory)

    result = await llm.compose_reply(
        language="en",
        goal="confirm_total",
        facts={"currency": "INR", "grand_total": "500.00"},
    )
    assert result == expected
    assert factory.requested == [("fast-model", ComposedReply)]


async def test_retries_and_typed_errors_on_invocation_and_invalid_output() -> None:
    sleeps: list[float] = []
    factory_err = FakeModelFactory(
        {
            ("fast-model", IntentResult): [
                TimeoutError("timeout 1"),
                TimeoutError("timeout 2"),
            ]
        }
    )
    llm_err = _make_llm(factory_err, sleeps=sleeps, max_attempts=2)
    with pytest.raises(LLMInvocationError):
        await llm_err.classify_intent(messages=["hi"])
    assert sleeps == [0.1]

    factory_bad = FakeModelFactory(
        {("fast-model", IntentResult): [None, {"intent": "not_real"}]}
    )
    llm_bad = _make_llm(factory_bad, max_attempts=2)
    with pytest.raises(LLMInvalidOutputError):
        await llm_bad.classify_intent(messages=["hi"])


async def test_gemini_model_factory_rotates_and_fails_over_without_logging_keys(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from pydantic import SecretStr

    from app.llm.models import GeminiModelFactory

    used_keys: list[str] = []
    call_count = 0

    class SlotFake:
        def __init__(self, key_value: str) -> None:
            self._key_value = key_value

        async def ainvoke(self, input: list[Any]) -> IntentResult:
            nonlocal call_count
            call_count += 1
            used_keys.append(self._key_value)
            if call_count == 1:
                raise RuntimeError("429 quota exceeded")
            return IntentResult(intent=Intent.GREETING, language="en", reason="ok")

    factory = GeminiModelFactory(
        api_keys=[SecretStr("secret-k1"), SecretStr("secret-k2"), SecretStr("secret-k3")],
        timeout_seconds=10.0,
        model_builder=lambda model_name, schema, api_key: SlotFake(api_key.get_secret_value()),
    )
    llm = OrderDeskLLM(
        model_factory=factory,
        model_fast="fast-model",
        model_main="main-model",
        retry_config=LLMRetryConfig(max_attempts=3, base_delay_seconds=0.0, max_delay_seconds=0.0),
    )

    with caplog.at_level(logging.INFO, logger="app.llm.models"):
        res1 = await llm.classify_intent(messages=["hello"])
        res2 = await llm.classify_intent(messages=["hi again"])

    assert res1.intent == Intent.GREETING
    assert res2.intent == Intent.GREETING
    assert used_keys == ["secret-k1", "secret-k2", "secret-k3"]
    assert "key_slot=1 status=error" in caplog.text
    assert "key_slot=2 status=ok" in caplog.text
    assert "key_slot=3 status=ok" in caplog.text
    for raw_key in ("secret-k1", "secret-k2", "secret-k3"):
        assert raw_key not in caplog.text
