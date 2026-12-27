from typing import Any, TypedDict


class OrderDeskState(TypedDict, total=False):
    """JSON-serializable state persisted per order conversation thread."""

    thread_id: str
    phone: str
    chat_id: str
    shop_id: str | None
    shop: dict[str, Any] | None
    is_registered_shop: bool

    messages: list[str]
    message_ids: list[str]
    audio_attachments: list[dict[str, str]]
    image_attachments: list[dict[str, str]]
    received_at_iso: str
    today_iso: str

    language: str
    router_lane: str | None
    store_info_kind: str | None
    guardrail_reason: str | None
    guardrail_item: str | None
    pre_routed_decision: dict[str, Any] | None
    intent: str | None
    intent_reason: str | None

    catalogue: list[dict[str, Any]]
    shop_aliases: list[dict[str, Any]]
    recent_orders: list[dict[str, Any]]
    usual_qty_by_sku: dict[str, str]

    parsed_order: dict[str, Any] | None
    draft_id: str | None
    draft_version: int
    sent_summary_version: int | None
    expected_draft_version: int | None
    confirm_is_stale: bool
    draft_lines: list[dict[str, Any]]
    priced_draft: dict[str, Any] | None
    delivery_date: str | None
    cutoff_moved: bool
    cutoff_note: str | None
    notes: str | None
    unreadable_parts: list[str]
    not_carried_items: list[str]

    validation_issues: list[dict[str, Any]]
    clarify_rounds: int
    pending_question: str | None
    allowed_sku_ids: list[str] | None
    cancel_target_order_id: str | None
    staff_queue_item_id: int | None
    staff_decision: dict[str, Any] | None

    route_decision: str | None
    reply_kind: str | None
    reply_selected_sku_id: str | None
    reply_choice_index: int | None
    reply_correction_text: str | None
    resume_event: dict[str, Any] | None

    reply_text: str | None
    outcome: str | None
    confirmed_order_id: str | None
    staff_reason: str | None
    error_detail: str | None
