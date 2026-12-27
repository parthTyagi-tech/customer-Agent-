import base64
import binascii
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_MONEY_QUANT = Decimal("0.01")


def _quantize_money(value: Decimal) -> Decimal:
    return value.quantize(_MONEY_QUANT, rounding=ROUND_HALF_UP)


def _normalize_e164_phone(raw: str) -> str:
    value = raw.strip()
    if not value.startswith("+"):
        raise ValueError("phone must be in E.164 format starting with '+'")
    digits = value[1:]
    if not (7 <= len(digits) <= 15 and digits.isascii() and digits.isdigit()):
        raise ValueError("phone must contain 7 to 15 ASCII digits after '+'")
    return value


def _validate_base64_payload(raw: str) -> str:
    try:
        decoded = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("media_base64 must be valid base64") from exc
    if not decoded:
        raise ValueError("media_base64 must not decode to empty bytes")
    return raw


def _require_aware_datetime(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return value


def _dedupe_non_blank(values: list[str], field_name: str) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in values:
        cleaned = item.strip()
        if not cleaned:
            raise ValueError(f"{field_name} must not contain blank entries")
        if cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


class StrictModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        frozen=True,
    )


class MessageType(str, Enum):
    TEXT = "text"
    AUDIO = "audio"
    IMAGE = "image"
    DOCUMENT = "document"
    LOCATION = "location"
    INTERACTIVE = "interactive"
    OTHER = "other"


class InboundMessage(StrictModel):
    message_id: str = Field(min_length=1)
    phone: str = Field(min_length=1)
    chat_id: str = Field(min_length=1)
    type: MessageType
    text: str | None = Field(default=None, min_length=1)
    media_base64: str | None = Field(default=None, min_length=1)
    media_content_type: str | None = Field(default=None, min_length=1)
    received_at: datetime

    @field_validator("phone")
    @classmethod
    def _validate_phone(cls, value: str) -> str:
        return _normalize_e164_phone(value)

    @field_validator("media_base64")
    @classmethod
    def _validate_media_base64(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_base64_payload(value)

    @field_validator("received_at")
    @classmethod
    def _validate_received_at(cls, value: datetime) -> datetime:
        return _require_aware_datetime(value)

    @model_validator(mode="after")
    def _validate_payload_shape(self) -> "InboundMessage":
        has_media = self.media_base64 is not None
        has_type = self.media_content_type is not None
        if has_media != has_type:
            raise ValueError("media_base64 and media_content_type must both be set or both be null")
        if self.type == MessageType.TEXT and self.text is None:
            raise ValueError("text message must include non-empty text")
        if self.type in {MessageType.AUDIO, MessageType.IMAGE, MessageType.DOCUMENT} and not has_media:
            raise ValueError(f"{self.type.value} message must include media_base64 and media_content_type")
        return self


class Intent(str, Enum):
    NEW_ORDER = "new_order"
    MODIFY_ORDER = "modify_order"
    CANCEL_ORDER = "cancel_order"
    CONFIRM = "confirm"
    REJECT = "reject"
    ANSWER_QUESTION = "answer_question"
    ORDER_STATUS = "order_status"
    STOCK_OR_PRICE_QUERY = "stock_or_price_query"
    GREETING = "greeting"
    REGISTER_SHOP = "register_shop"
    COMPLAINT = "complaint"
    OTHER = "other"


class IntentResult(StrictModel):
    intent: Intent
    language: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    transcript: str | None = Field(default=None, min_length=1)


class RouterLane(str, Enum):
    BEVERAGE_ORDER_AND_QUERY = "beverage_order_and_query"
    GREETING_AND_STORE_INFO = "greeting_and_store_info"
    GUARDRAIL_OUT_OF_SCOPE_OR_INJECTION = "guardrail_out_of_scope_or_injection"


class GuardrailReason(str, Enum):
    NONE = "none"
    PROMPT_INJECTION = "prompt_injection"
    DATA_EXFILTRATION = "data_exfiltration"
    OUT_OF_SCOPE_PRODUCT = "out_of_scope_product"


class StoreInfoKind(str, Enum):
    NONE = "none"
    GREETING = "greeting"
    MENU = "menu"
    LANGUAGE_SWITCH = "language_switch"


class RouterDecision(StrictModel):
    lane: RouterLane
    guardrail_reason: GuardrailReason = GuardrailReason.NONE
    store_info_kind: StoreInfoKind = StoreInfoKind.NONE
    language: str = Field(min_length=1)
    requested_item: str | None = Field(default=None, min_length=1)
    transcript: str | None = Field(default=None, min_length=1)
    reason: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_guardrail_consistency(self) -> "RouterDecision":
        if (
            self.lane == RouterLane.GUARDRAIL_OUT_OF_SCOPE_OR_INJECTION
            and self.guardrail_reason == GuardrailReason.NONE
        ):
            raise ValueError("guardrail lane requires a non-none guardrail_reason")
        if (
            self.lane != RouterLane.GUARDRAIL_OUT_OF_SCOPE_OR_INJECTION
            and self.guardrail_reason != GuardrailReason.NONE
        ):
            raise ValueError("guardrail_reason must be none outside the guardrail lane")
        return self


class LineIssueCode(str, Enum):
    UNKNOWN_SKU = "unknown_sku"
    NOT_CARRIED = "not_carried"
    AMBIGUOUS_SKU = "ambiguous_sku"
    MISSING_QUANTITY = "missing_quantity"
    INVALID_QUANTITY = "invalid_quantity"
    MISSING_UNIT = "missing_unit"
    AMBIGUOUS_UNIT = "ambiguous_unit"
    UNREADABLE = "unreadable"
    OTHER = "other"


class ParsedLine(StrictModel):
    raw_phrase: str = Field(min_length=1)
    sku_id: str | None = Field(default=None, min_length=1)
    candidate_sku_ids: list[str] = Field(default_factory=list)
    quantity: int | None = Field(default=None, gt=0)
    unit: str | None = Field(default=None, min_length=1)
    issue: LineIssueCode | None = None

    @field_validator("candidate_sku_ids")
    @classmethod
    def _validate_candidates(cls, values: list[str]) -> list[str]:
        return _dedupe_non_blank(values, "candidate_sku_ids")

    @model_validator(mode="after")
    def _validate_sku_consistency(self) -> "ParsedLine":
        if self.sku_id is not None and self.candidate_sku_ids and self.sku_id not in self.candidate_sku_ids:
            raise ValueError("sku_id must be present in candidate_sku_ids when candidates are provided")
        if self.sku_id is None and len(self.candidate_sku_ids) > 1 and self.issue is None:
            raise ValueError("ambiguous candidate_sku_ids require an issue code")
        return self


class ParsedOrder(StrictModel):
    # Keep transcript and unreadable_parts FIRST so structured JSON generation
    # assesses image/audio legibility honestly BEFORE emitting any order lines.
    transcript: str | None = Field(default=None, min_length=1)
    unreadable_parts: list[str] = Field(default_factory=list)
    lines: list[ParsedLine] = Field(default_factory=list)
    delivery_date: date | None = None
    notes: str | None = Field(default=None, min_length=1)

    @field_validator("unreadable_parts")
    @classmethod
    def _validate_unreadable_parts(cls, values: list[str]) -> list[str]:
        return _dedupe_non_blank(values, "unreadable_parts")

    @model_validator(mode="after")
    def _validate_not_empty(self) -> "ParsedOrder":
        if not any((self.lines, self.unreadable_parts, self.notes, self.transcript)):
            raise ValueError("ParsedOrder must contain at least one of lines, unreadable_parts, notes, or transcript")
        return self


class ValidationIssueSeverity(str, Enum):
    BLOCKING = "blocking"
    WARNING = "warning"


class ValidationIssueCode(str, Enum):
    UNKNOWN_SKU = "unknown_sku"
    NOT_CARRIED = "not_carried"
    INACTIVE_SKU = "inactive_sku"
    AMBIGUOUS_SKU = "ambiguous_sku"
    MISSING_QUANTITY = "missing_quantity"
    INVALID_QUANTITY = "invalid_quantity"
    OUT_OF_STOCK = "out_of_stock"
    INSUFFICIENT_STOCK = "insufficient_stock"
    EXCEEDS_SKU_MAX_QTY = "exceeds_sku_max_qty"
    EXCEEDS_ORDER_LIMIT = "exceeds_order_limit"
    EXCEEDS_CREDIT_LIMIT = "exceeds_credit_limit"
    SHOP_NOT_REGISTERED = "shop_not_registered"
    SHOP_INACTIVE = "shop_inactive"
    SHOP_CANNOT_ORDER = "shop_cannot_order"
    PAST_DELIVERY_DATE = "past_delivery_date"
    AFTER_CUTOFF = "after_cutoff"
    LARGE_ORDER = "large_order"
    UNREADABLE_INPUT = "unreadable_input"
    DUPLICATE_LINE = "duplicate_line"
    OTHER = "other"


class ValidationIssue(StrictModel):
    code: ValidationIssueCode
    severity: ValidationIssueSeverity
    message: str = Field(min_length=1)
    line_index: int | None = Field(default=None, ge=0)
    sku_id: str | None = Field(default=None, min_length=1)


class OrderDraftStatus(str, Enum):
    DRAFT = "draft"
    NEEDS_CLARIFICATION = "needs_clarification"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    AWAITING_STAFF = "awaiting_staff"
    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


class OrderDraftLine(StrictModel):
    sku_id: str = Field(min_length=1)
    product_name: str = Field(min_length=1)
    quantity: int = Field(gt=0)
    unit: str = Field(min_length=1)
    unit_price: Decimal = Field(ge=Decimal("0"), allow_inf_nan=False)
    tax_rate: Decimal = Field(ge=Decimal("0"), le=Decimal("1"), allow_inf_nan=False)
    line_subtotal: Decimal = Field(ge=Decimal("0"), allow_inf_nan=False)
    line_tax: Decimal = Field(ge=Decimal("0"), allow_inf_nan=False)
    line_total: Decimal = Field(ge=Decimal("0"), allow_inf_nan=False)

    @model_validator(mode="after")
    def _validate_line_totals(self) -> "OrderDraftLine":
        expected_total = _quantize_money(self.line_subtotal + self.line_tax)
        if _quantize_money(self.line_total) != expected_total:
            raise ValueError("line_total must equal line_subtotal + line_tax")
        return self


class OrderDraft(StrictModel):
    draft_id: str | None = Field(default=None, min_length=1)
    shop_id: str = Field(min_length=1)
    status: OrderDraftStatus = OrderDraftStatus.DRAFT
    lines: list[OrderDraftLine] = Field(default_factory=list)
    currency: str
    subtotal: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0"), allow_inf_nan=False)
    tax_total: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0"), allow_inf_nan=False)
    grand_total: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0"), allow_inf_nan=False)
    delivery_date: date | None = None
    notes: str | None = Field(default=None, min_length=1)
    issues: list[ValidationIssue] = Field(default_factory=list)
    clarify_rounds: int = Field(default=0, ge=0)

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        if not (len(value) == 3 and value.isascii() and value.isalpha() and value.isupper()):
            raise ValueError("currency must be a 3-letter uppercase ISO code")
        return value

    @model_validator(mode="after")
    def _validate_totals_and_status(self) -> "OrderDraft":
        expected_subtotal = _quantize_money(
            sum((line.line_subtotal for line in self.lines), Decimal("0.00"))
        )
        expected_tax = _quantize_money(
            sum((line.line_tax for line in self.lines), Decimal("0.00"))
        )
        expected_grand = _quantize_money(expected_subtotal + expected_tax)

        if _quantize_money(self.subtotal) != expected_subtotal:
            raise ValueError("subtotal must equal the sum of line_subtotal values")
        if _quantize_money(self.tax_total) != expected_tax:
            raise ValueError("tax_total must equal the sum of line_tax values")
        if _quantize_money(self.grand_total) != expected_grand:
            raise ValueError("grand_total must equal subtotal + tax_total")

        if self.status in {OrderDraftStatus.AWAITING_CONFIRMATION, OrderDraftStatus.CONFIRMED}:
            if not self.lines:
                raise ValueError(f"status {self.status.value} requires at least one order line")
            has_blocking = any(issue.severity == ValidationIssueSeverity.BLOCKING for issue in self.issues)
            if has_blocking:
                raise ValueError(f"status {self.status.value} cannot have blocking validation issues")
        return self


class StaffDecisionAction(str, Enum):
    APPROVE = "approve"
    APPROVE_WITH_NOTE = "approve_with_note"
    REJECT = "reject"
    REPLY = "reply"
    ESCALATE = "escalate"


class StaffDecision(StrictModel):
    queue_item_id: int = Field(gt=0)
    action: StaffDecisionAction
    decided_by: str = Field(min_length=1)
    note: str | None = Field(default=None, min_length=1)
    reply_text: str | None = Field(default=None, min_length=1)
    decided_at: datetime

    @field_validator("decided_at")
    @classmethod
    def _validate_decided_at(cls, value: datetime) -> datetime:
        return _require_aware_datetime(value)

    @model_validator(mode="after")
    def _validate_action_requirements(self) -> "StaffDecision":
        if self.action == StaffDecisionAction.REJECT and not (self.note or self.reply_text):
            raise ValueError("reject decision requires a note or reply_text")
        if self.action == StaffDecisionAction.APPROVE_WITH_NOTE and self.note is None:
            raise ValueError("approve_with_note decision requires a note")
        if self.action == StaffDecisionAction.REPLY and self.reply_text is None:
            raise ValueError("reply decision requires reply_text")
        return self


class ShopRegistration(StrictModel):
    shop_name: str = Field(min_length=1)
    owner_name: str | None = Field(default=None, min_length=1)
    phone: str = Field(min_length=1)
    address: str | None = Field(default=None, min_length=1)
    city: str | None = Field(default=None, min_length=1)
    tax_id: str | None = Field(default=None, min_length=1)
    notes: str | None = Field(default=None, min_length=1)

    @field_validator("phone")
    @classmethod
    def _validate_phone(cls, value: str) -> str:
        return _normalize_e164_phone(value)


class ReplyKind(str, Enum):
    YES = "yes"
    NO = "no"
    CHOICE = "choice"
    CORRECTION = "correction"
    NEW_REQUEST = "new_request"
    UNCLEAR = "unclear"


class ReplyInterpretation(StrictModel):
    kind: ReplyKind
    selected_sku_id: str | None = Field(default=None, min_length=1)
    choice_index: int | None = Field(default=None, ge=1)
    correction_text: str | None = Field(default=None, min_length=1)
    language: str = Field(min_length=1)
    transcript: str | None = Field(default=None, min_length=1)
    reason: str = Field(min_length=1)


class ComposedReply(StrictModel):
    text: str = Field(min_length=1)
    language: str = Field(min_length=1)


class ClarifyInterruptPayload(StrictModel):
    kind: Literal["clarify"] = "clarify"
    draft_id: str | None = Field(default=None, min_length=1)
    draft_version: int = Field(ge=0)
    question: str = Field(min_length=1)
    allowed_sku_ids: list[str] = Field(default_factory=list)


class ShopConfirmInterruptPayload(StrictModel):
    kind: Literal["shop_confirm"] = "shop_confirm"
    draft_id: str = Field(min_length=1)
    draft_version: int = Field(ge=1)
    summary: str = Field(min_length=1)
    grand_total: str = Field(min_length=1)
    currency: str = Field(min_length=1)
    delivery_date: str | None = None


class StaffReviewInterruptPayload(StrictModel):
    kind: Literal["staff_review"] = "staff_review"
    queue_item_id: int | None = Field(default=None, gt=0)
    draft_id: str | None = Field(default=None, min_length=1)
    draft_version: int = Field(ge=0)
    reason_code: str = Field(min_length=1)
    summary: str = Field(min_length=1)


class RegisterInterruptPayload(StrictModel):
    kind: Literal["register_shop"] = "register_shop"
    question: str = Field(min_length=1)


class CancelConfirmInterruptPayload(StrictModel):
    kind: Literal["confirm_cancel"] = "confirm_cancel"
    order_id: str = Field(min_length=1)
    question: str = Field(min_length=1)
