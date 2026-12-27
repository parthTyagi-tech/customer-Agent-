import base64
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.schemas import (
    GuardrailReason,
    InboundMessage,
    Intent,
    IntentResult,
    LineIssueCode,
    MessageType,
    OrderDraft,
    OrderDraftLine,
    OrderDraftStatus,
    ParsedLine,
    ParsedOrder,
    RouterDecision,
    RouterLane,
    ShopRegistration,
    StaffDecision,
    StaffDecisionAction,
    ValidationIssue,
    ValidationIssueCode,
    ValidationIssueSeverity,
)

UTC_NOW = datetime(2026, 12, 26, 14, 0, tzinfo=timezone.utc)
VALID_AUDIO_B64 = base64.b64encode(b"fake-ogg-bytes").decode("ascii")
VALID_IMAGE_B64 = base64.b64encode(b"fake-jpeg-bytes").decode("ascii")


def test_intent_enum_has_exact_expected_members() -> None:
    assert {item.value for item in Intent} == {
        "new_order",
        "modify_order",
        "cancel_order",
        "confirm",
        "reject",
        "answer_question",
        "order_status",
        "stock_or_price_query",
        "greeting",
        "register_shop",
        "complaint",
        "other",
    }


def test_router_decision_guardrail_consistency() -> None:
    ok = RouterDecision(
        lane=RouterLane.GUARDRAIL_OUT_OF_SCOPE_OR_INJECTION,
        guardrail_reason=GuardrailReason.PROMPT_INJECTION,
        language="en",
        reason="injection attempt",
    )
    assert ok.lane == RouterLane.GUARDRAIL_OUT_OF_SCOPE_OR_INJECTION
    with pytest.raises(ValidationError):
        RouterDecision(
            lane=RouterLane.GUARDRAIL_OUT_OF_SCOPE_OR_INJECTION,
            guardrail_reason=GuardrailReason.NONE,
            language="en",
            reason="missing reason",
        )
    with pytest.raises(ValidationError):
        RouterDecision(
            lane=RouterLane.GREETING_AND_STORE_INFO,
            guardrail_reason=GuardrailReason.OUT_OF_SCOPE_PRODUCT,
            language="en",
            reason="invalid combo",
        )


def test_inbound_message_valid_text() -> None:
    msg = InboundMessage(
        message_id="BAE5F1234567890",
        phone="+919876543210",
        chat_id="919876543210@s.whatsapp.net",
        type=MessageType.TEXT,
        text="Need 5 cases of cola",
        received_at=UTC_NOW,
    )
    assert msg.message_id == "BAE5F1234567890"
    assert msg.phone == "+919876543210"
    assert msg.chat_id == "919876543210@s.whatsapp.net"
    assert msg.media_base64 is None


def test_inbound_message_valid_audio_and_image_base64() -> None:
    audio = InboundMessage(
        message_id="BAE5AUDIO1",
        phone="+919876543210",
        chat_id="919876543210@s.whatsapp.net",
        type=MessageType.AUDIO,
        media_base64=VALID_AUDIO_B64,
        media_content_type="audio/ogg",
        received_at=UTC_NOW,
    )
    assert audio.media_base64 == VALID_AUDIO_B64

    image = InboundMessage(
        message_id="BAE5IMAGE1",
        phone="+919876543210",
        chat_id="919876543210@s.whatsapp.net",
        type=MessageType.IMAGE,
        media_base64=VALID_IMAGE_B64,
        media_content_type="image/jpeg",
        received_at=UTC_NOW,
    )
    assert image.media_content_type == "image/jpeg"


@pytest.mark.parametrize(
    "kwargs",
    [
        # Twilio prefix rejected
        dict(message_id="M1", phone="whatsapp:+919876543210", chat_id="c1", type=MessageType.TEXT, text="hi", received_at=UTC_NOW),
        # Invalid E.164 phone
        dict(message_id="M1", phone="919876543210", chat_id="c1", type=MessageType.TEXT, text="hi", received_at=UTC_NOW),
        dict(message_id="M1", phone="+12345", chat_id="c1", type=MessageType.TEXT, text="hi", received_at=UTC_NOW),
        # Blank chat_id
        dict(message_id="M1", phone="+919876543210", chat_id="   ", type=MessageType.TEXT, text="hi", received_at=UTC_NOW),
        # Naive datetime
        dict(message_id="M1", phone="+919876543210", chat_id="c1", type=MessageType.TEXT, text="hi", received_at=datetime(2026, 12, 26, 14, 0)),
        # Missing text for text message
        dict(message_id="M1", phone="+919876543210", chat_id="c1", type=MessageType.TEXT, text=None, received_at=UTC_NOW),
        # Missing media for audio/image
        dict(message_id="M1", phone="+919876543210", chat_id="c1", type=MessageType.AUDIO, received_at=UTC_NOW),
        dict(message_id="M1", phone="+919876543210", chat_id="c1", type=MessageType.IMAGE, received_at=UTC_NOW),
        # Invalid base64
        dict(message_id="M1", phone="+919876543210", chat_id="c1", type=MessageType.IMAGE, media_base64="not!base64!!!", media_content_type="image/jpeg", received_at=UTC_NOW),
        # Unpaired media fields
        dict(message_id="M1", phone="+919876543210", chat_id="c1", type=MessageType.TEXT, text="photo", media_base64=VALID_IMAGE_B64, received_at=UTC_NOW),
        dict(message_id="M1", phone="+919876543210", chat_id="c1", type=MessageType.TEXT, text="photo", media_content_type="image/jpeg", received_at=UTC_NOW),
        # Extra field rejected
        dict(message_id="M1", phone="+919876543210", chat_id="c1", type=MessageType.TEXT, text="hi", received_at=UTC_NOW, message_sid="SM1"),
    ],
)
def test_inbound_message_validators_reject_invalid_inputs(kwargs: dict) -> None:
    with pytest.raises(ValidationError):
        InboundMessage(**kwargs)


def test_intent_result_valid_and_rejects_extra_or_blank() -> None:
    result = IntentResult(intent=Intent.NEW_ORDER, language="en", reason="Shop requested drinks")
    assert result.intent == Intent.NEW_ORDER

    with pytest.raises(ValidationError):
        IntentResult(intent=Intent.NEW_ORDER, language="   ", reason="ok")

    with pytest.raises(ValidationError):
        IntentResult(intent=Intent.NEW_ORDER, language="en", reason="ok", price=0)  # type: ignore[call-arg]


def test_parsed_line_dedupes_candidates_and_rejects_injection_fields() -> None:
    line = ParsedLine(
        raw_phrase="5 cases cola",
        sku_id="SKU-1",
        candidate_sku_ids=["SKU-1", "SKU-2", "SKU-1"],
        quantity=5,
        unit="case",
    )
    assert line.candidate_sku_ids == ["SKU-1", "SKU-2"]

    with pytest.raises(ValidationError):
        ParsedLine(raw_phrase="cola", sku_id="SKU-1", quantity=1, price="1.00")  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        ParsedLine(raw_phrase="cola", sku_id="SKU-9", candidate_sku_ids=["SKU-1", "SKU-2"], quantity=1)

    with pytest.raises(ValidationError):
        ParsedLine(raw_phrase="water", sku_id=None, candidate_sku_ids=["SKU-1", "SKU-2"], quantity=2)

    ambiguous = ParsedLine(
        raw_phrase="water",
        sku_id=None,
        candidate_sku_ids=["SKU-1", "SKU-2"],
        quantity=2,
        issue=LineIssueCode.AMBIGUOUS_SKU,
    )
    assert ambiguous.issue == LineIssueCode.AMBIGUOUS_SKU

    with pytest.raises(ValidationError):
        ParsedLine(raw_phrase="cola", sku_id="SKU-1", quantity=0)


def test_parsed_order_validation() -> None:
    order = ParsedOrder(
        lines=[ParsedLine(raw_phrase="2 cola", sku_id="SKU-1", quantity=2, unit="case")],
        delivery_date=date(2026, 12, 27),
        transcript="two cases of cola tomorrow",
    )
    assert order.delivery_date == date(2026, 12, 27)

    with pytest.raises(ValidationError):
        ParsedOrder()

    with pytest.raises(ValidationError):
        ParsedOrder(unreadable_parts=["   "])


def test_order_draft_line_and_draft_arithmetic_invariants() -> None:
    line = OrderDraftLine(
        sku_id="SKU-1",
        product_name="Classic Cola",
        quantity=2,
        unit="case",
        unit_price=Decimal("100.00"),
        tax_rate=Decimal("0.1800"),
        line_subtotal=Decimal("200.00"),
        line_tax=Decimal("36.00"),
        line_total=Decimal("236.00"),
    )
    draft = OrderDraft(
        shop_id="SHP-1",
        status=OrderDraftStatus.AWAITING_CONFIRMATION,
        lines=[line],
        currency="INR",
        subtotal=Decimal("200.00"),
        tax_total=Decimal("36.00"),
        grand_total=Decimal("236.00"),
    )
    assert draft.grand_total == Decimal("236.00")

    # Line total mismatch
    with pytest.raises(ValidationError):
        OrderDraftLine(
            sku_id="SKU-1",
            product_name="Classic Cola",
            quantity=2,
            unit="case",
            unit_price=Decimal("100.00"),
            tax_rate=Decimal("0.1800"),
            line_subtotal=Decimal("200.00"),
            line_tax=Decimal("36.00"),
            line_total=Decimal("200.00"),
        )

    # Draft total mismatch
    with pytest.raises(ValidationError):
        OrderDraft(
            shop_id="SHP-1",
            lines=[line],
            currency="INR",
            subtotal=Decimal("200.00"),
            tax_total=Decimal("36.00"),
            grand_total=Decimal("999.00"),
        )

    # Invalid currency
    with pytest.raises(ValidationError):
        OrderDraft(shop_id="SHP-1", currency="inr")

    # Empty lines cannot be confirmed
    with pytest.raises(ValidationError):
        OrderDraft(shop_id="SHP-1", status=OrderDraftStatus.CONFIRMED, currency="INR")

    # Blocking issue prevents confirmation
    with pytest.raises(ValidationError):
        OrderDraft(
            shop_id="SHP-1",
            status=OrderDraftStatus.AWAITING_CONFIRMATION,
            lines=[line],
            currency="INR",
            subtotal=Decimal("200.00"),
            tax_total=Decimal("36.00"),
            grand_total=Decimal("236.00"),
            issues=[
                ValidationIssue(
                    code=ValidationIssueCode.INSUFFICIENT_STOCK,
                    severity=ValidationIssueSeverity.BLOCKING,
                    message="Only 1 case left",
                    line_index=0,
                    sku_id="SKU-1",
                )
            ],
        )


def test_validation_issue_constraints() -> None:
    issue = ValidationIssue(
        code=ValidationIssueCode.LARGE_ORDER,
        severity=ValidationIssueSeverity.WARNING,
        message="Order exceeds usual volume",
        line_index=0,
        sku_id="SKU-1",
    )
    assert issue.line_index == 0

    with pytest.raises(ValidationError):
        ValidationIssue(
            code=ValidationIssueCode.OTHER,
            severity=ValidationIssueSeverity.WARNING,
            message="bad index",
            line_index=-1,
        )


def test_staff_decision_validators() -> None:
    decision = StaffDecision(
        queue_item_id=10,
        action=StaffDecisionAction.APPROVE,
        decided_by="ops_alice",
        decided_at=UTC_NOW,
    )
    assert decision.action == StaffDecisionAction.APPROVE

    with pytest.raises(ValidationError):
        StaffDecision(
            queue_item_id=10,
            action=StaffDecisionAction.REJECT,
            decided_by="ops_alice",
            decided_at=UTC_NOW,
        )

    with pytest.raises(ValidationError):
        StaffDecision(
            queue_item_id=10,
            action=StaffDecisionAction.APPROVE_WITH_NOTE,
            decided_by="ops_alice",
            decided_at=UTC_NOW,
        )

    with pytest.raises(ValidationError):
        StaffDecision(
            queue_item_id=10,
            action=StaffDecisionAction.REPLY,
            decided_by="ops_alice",
            decided_at=UTC_NOW,
        )

    with pytest.raises(ValidationError):
        StaffDecision(
            queue_item_id=10,
            action=StaffDecisionAction.APPROVE,
            decided_by="ops_alice",
            decided_at=datetime(2026, 12, 26, 14, 0),
        )


def test_shop_registration_validators() -> None:
    reg = ShopRegistration(
        shop_name="Metro Drinks Corner",
        owner_name="Ravi",
        phone="+919876543211",
        city="Pune",
    )
    assert reg.phone == "+919876543211"

    short = ShopRegistration(shop_name="M", phone="+919876543211")
    assert short.shop_name == "M"

    with pytest.raises(ValidationError):
        ShopRegistration(shop_name="   ", phone="+919876543211")

    with pytest.raises(ValidationError):
        ShopRegistration(shop_name="Good Shop", phone="whatsapp:+919876543211")

    with pytest.raises(ValidationError):
        ShopRegistration(shop_name="Good Shop", phone="not-e164")
