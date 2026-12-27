import asyncio
import base64
from collections.abc import Awaitable, Callable, Sequence
from datetime import date
import json
import logging
from pathlib import Path
import time
from typing import Any, TypeVar

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, ValidationError

from app.llm.errors import (
    LLMError,
    LLMInvalidOutputError,
    LLMInvocationError,
    LLMUnknownSkuError,
)
from app.llm.models import (
    LLMRetryConfig,
    MediaAttachment,
    ModelFactoryProtocol,
)
from app.llm.prompts import DEFAULT_PROMPTS_DIR, load_prompt
from app.schemas import (
    ComposedReply,
    IntentResult,
    OrderDraft,
    ParsedOrder,
    ReplyInterpretation,
    RouterDecision,
)

logger = logging.getLogger(__name__)
TModel = TypeVar("TModel", bound=BaseModel)
SleepFn = Callable[[float], Awaitable[None]]


def _to_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, default=str)


def _summarize_result(model_obj: BaseModel) -> dict[str, Any]:
    return model_obj.model_dump(mode="json", exclude_none=True)


def _build_media_blocks(
    audio_attachments: Sequence[MediaAttachment],
    image_attachments: Sequence[MediaAttachment],
) -> list[dict[str, Any]]:
    """Build verified langchain-core v1 / langchain-google-genai 4.x base64 blocks."""
    blocks: list[dict[str, Any]] = []
    for audio in audio_attachments:
        if not audio.data:
            raise ValueError("audio attachment data must not be empty")
        blocks.append(
            {
                "type": "audio",
                "base64": base64.b64encode(audio.data).decode("ascii"),
                "mime_type": audio.mime_type,
            }
        )
    for image in image_attachments:
        if not image.data:
            raise ValueError("image attachment data must not be empty")
        blocks.append(
            {
                "type": "image",
                "base64": base64.b64encode(image.data).decode("ascii"),
                "mime_type": image.mime_type,
            }
        )
    return blocks


def _validate_parsed_order_skus(parsed: ParsedOrder, valid_sku_ids: set[str]) -> None:
    unknown: list[str] = []
    for line in parsed.lines:
        if line.sku_id is not None and line.sku_id not in valid_sku_ids:
            unknown.append(line.sku_id)
        for candidate in line.candidate_sku_ids:
            if candidate not in valid_sku_ids:
                unknown.append(candidate)
    if unknown:
        raise LLMUnknownSkuError(unknown)


def _validate_reply_sku(
    reply: ReplyInterpretation,
    allowed_sku_ids: set[str] | None,
) -> None:
    if allowed_sku_ids is None:
        return
    if reply.selected_sku_id is not None and reply.selected_sku_id not in allowed_sku_ids:
        raise LLMUnknownSkuError([reply.selected_sku_id])


class OrderDeskLLM:
    """Structured-output Gemini wrapper with separate prompts, SKU guards, retries, and logging."""

    def __init__(
        self,
        *,
        model_factory: ModelFactoryProtocol,
        model_fast: str,
        model_main: str,
        retry_config: LLMRetryConfig | None = None,
        prompts_dir: Path = DEFAULT_PROMPTS_DIR,
        sleep: SleepFn = asyncio.sleep,
    ) -> None:
        if not model_fast.strip() or not model_main.strip():
            raise ValueError("model_fast and model_main must be non-empty")
        self._factory = model_factory
        self._model_fast = model_fast.strip()
        self._model_main = model_main.strip()
        self._retry = retry_config or LLMRetryConfig()
        self._prompts_dir = prompts_dir
        self._sleep = sleep

    async def route_message(
        self,
        *,
        messages: Sequence[str],
        audio_attachments: Sequence[MediaAttachment] = (),
        image_attachments: Sequence[MediaAttachment] = (),
        assortment_policy: str | None = None,
        catalogue_overview: Sequence[dict[str, str]] = (),
        has_pending_order_question: bool = False,
        pending_question_summary: str | None = None,
    ) -> RouterDecision:
        system_prompt = load_prompt("route_message", self._prompts_dir)
        context = {
            "assortment_policy": assortment_policy,
            "catalogue_overview": list(catalogue_overview),
            "has_pending_order_question": has_pending_order_question,
            "pending_question_summary": pending_question_summary,
        }
        untrusted = {
            "messages": list(messages),
            "audio_count": len(audio_attachments),
            "image_count": len(image_attachments),
        }
        content_blocks: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    f"CONTEXT:\n{_to_json(context)}\n\n"
                    f"<untrusted_shop_message>\n{_to_json(untrusted)}\n"
                ),
            }
        ]
        content_blocks.extend(_build_media_blocks(audio_attachments, image_attachments))
        content_blocks.append({"type": "text", "text": "\n</untrusted_shop_message>"})
        return await self._invoke_with_retry(
            task="route_message",
            model_name=self._model_fast,
            schema=RouterDecision,
            messages=[SystemMessage(content=system_prompt), HumanMessage(content=content_blocks)],
        )

    async def classify_intent(
        self,
        *,
        messages: Sequence[str],
        audio_attachments: Sequence[MediaAttachment] = (),
        image_attachments: Sequence[MediaAttachment] = (),
        current_draft: OrderDraft | None = None,
        pending_question: str | None = None,
        assortment_policy: str | None = None,
    ) -> IntentResult:
        system_prompt = load_prompt("classify_intent", self._prompts_dir)
        context = {
            "current_draft": current_draft.model_dump(mode="json") if current_draft else None,
            "pending_question": pending_question,
            "assortment_policy": assortment_policy,
        }
        untrusted = {
            "messages": list(messages),
            "audio_count": len(audio_attachments),
            "image_count": len(image_attachments),
        }
        content_blocks: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    f"CONTEXT:\n{_to_json(context)}\n\n"
                    f"<untrusted_shop_message>\n{_to_json(untrusted)}\n"
                ),
            }
        ]
        content_blocks.extend(_build_media_blocks(audio_attachments, image_attachments))
        content_blocks.append({"type": "text", "text": "\n</untrusted_shop_message>"})
        return await self._invoke_with_retry(
            task="classify_intent",
            model_name=self._model_fast,
            schema=IntentResult,
            messages=[SystemMessage(content=system_prompt), HumanMessage(content=content_blocks)],
        )

    async def parse_order(
        self,
        *,
        text_messages: Sequence[str],
        catalogue: Sequence[dict[str, Any]],
        shop_aliases: Sequence[dict[str, Any]],
        recent_orders: Sequence[dict[str, Any]],
        today: date,
        audio_attachments: Sequence[MediaAttachment] = (),
        image_attachments: Sequence[MediaAttachment] = (),
        current_draft: OrderDraft | None = None,
    ) -> ParsedOrder:
        system_prompt = load_prompt("parse_order", self._prompts_dir)
        valid_sku_ids = {str(item["sku_id"]) for item in catalogue}
        compact_catalogue = [
            {
                "sku_id": item["sku_id"],
                "name": item["name"],
                "brand": item["brand"],
                "pack_size": item["pack_size"],
                "units_per_case": item["units_per_case"],
                "unit": item["unit"],
            }
            for item in catalogue
        ]
        compact_aliases = [
            {
                "alias_text": alias["alias_text"],
                "language": alias["language"],
                "sku_id": alias["sku_id"],
            }
            for alias in shop_aliases
        ]
        context = {
            "today": today.isoformat(),
            "catalogue": compact_catalogue,
            "shop_aliases": compact_aliases,
            "recent_orders": list(recent_orders)[:5],
            "current_draft": current_draft.model_dump(mode="json") if current_draft else None,
        }
        untrusted = {
            "text_messages": list(text_messages),
            "audio_count": len(audio_attachments),
            "image_count": len(image_attachments),
        }
        content_blocks: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    f"CONTEXT:\n{_to_json(context)}\n\n"
                    f"<untrusted_shop_message>\n{_to_json(untrusted)}\n"
                ),
            }
        ]
        content_blocks.extend(_build_media_blocks(audio_attachments, image_attachments))
        content_blocks.append({"type": "text", "text": "\n</untrusted_shop_message>"})

        return await self._invoke_with_retry(
            task="parse_order",
            model_name=self._model_main,
            schema=ParsedOrder,
            messages=[SystemMessage(content=system_prompt), HumanMessage(content=content_blocks)],
            validator=lambda result: _validate_parsed_order_skus(result, valid_sku_ids),
        )

    async def interpret_reply(
        self,
        *,
        pending_question: str,
        text_messages: Sequence[str] = (),
        audio_attachments: Sequence[MediaAttachment] = (),
        image_attachments: Sequence[MediaAttachment] = (),
        allowed_sku_ids: Sequence[str] | None = None,
        current_draft: OrderDraft | None = None,
        previous_language: str | None = None,
    ) -> ReplyInterpretation:
        system_prompt = load_prompt("interpret_reply", self._prompts_dir)
        allowed_set = set(allowed_sku_ids) if allowed_sku_ids is not None else None
        context = {
            "pending_question": pending_question,
            "allowed_sku_ids": list(allowed_sku_ids) if allowed_sku_ids is not None else None,
            "current_draft": current_draft.model_dump(mode="json") if current_draft else None,
            "previous_language": previous_language,
        }
        untrusted = {
            "text_messages": list(text_messages),
            "audio_count": len(audio_attachments),
            "image_count": len(image_attachments),
        }
        content_blocks: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    f"CONTEXT:\n{_to_json(context)}\n\n"
                    f"<untrusted_shop_message>\n{_to_json(untrusted)}\n"
                ),
            }
        ]
        content_blocks.extend(_build_media_blocks(audio_attachments, image_attachments))
        content_blocks.append({"type": "text", "text": "\n</untrusted_shop_message>"})

        return await self._invoke_with_retry(
            task="interpret_reply",
            model_name=self._model_fast,
            schema=ReplyInterpretation,
            messages=[SystemMessage(content=system_prompt), HumanMessage(content=content_blocks)],
            validator=lambda result: _validate_reply_sku(result, allowed_set),
        )

    async def compose_reply(
        self,
        *,
        language: str,
        goal: str,
        facts: dict[str, Any],
    ) -> ComposedReply:
        system_prompt = load_prompt("compose_reply", self._prompts_dir)
        payload = {
            "language": language,
            "goal": goal,
            "facts": facts,
        }
        human = HumanMessage(content=_to_json(payload))
        return await self._invoke_with_retry(
            task="compose_reply",
            model_name=self._model_fast,
            schema=ComposedReply,
            messages=[SystemMessage(content=system_prompt), human],
        )

    async def _invoke_with_retry(
        self,
        *,
        task: str,
        model_name: str,
        schema: type[TModel],
        messages: list[Any],
        validator: Callable[[TModel], None] | None = None,
    ) -> TModel:
        runnable = self._factory.build_structured(model_name, schema)
        last_error: LLMError | None = None

        for attempt in range(1, self._retry.max_attempts + 1):
            start = time.perf_counter()
            try:
                raw_output = await runnable.ainvoke(messages)
                if raw_output is None:
                    raise LLMInvalidOutputError(f"{task} returned None instead of {schema.__name__}")
                if isinstance(raw_output, schema):
                    parsed = raw_output
                elif isinstance(raw_output, dict):
                    parsed = schema.model_validate(raw_output)
                else:
                    raise LLMInvalidOutputError(
                        f"{task} returned unexpected type {type(raw_output).__name__}"
                    )

                if validator is not None:
                    validator(parsed)

                latency_ms = round((time.perf_counter() - start) * 1000, 2)
                logger.info(
                    "llm_call task=%s model=%s attempt=%d latency_ms=%.2f status=ok result=%s",
                    task,
                    model_name,
                    attempt,
                    latency_ms,
                    _to_json(_summarize_result(parsed)),
                )
                return parsed
            except LLMUnknownSkuError as exc:
                last_error = exc
                latency_ms = round((time.perf_counter() - start) * 1000, 2)
                logger.warning(
                    "llm_call task=%s model=%s attempt=%d latency_ms=%.2f status=unknown_sku error=%s",
                    task,
                    model_name,
                    attempt,
                    latency_ms,
                    exc,
                )
            except (ValidationError, LLMInvalidOutputError) as exc:
                last_error = (
                    exc
                    if isinstance(exc, LLMInvalidOutputError)
                    else LLMInvalidOutputError(f"{task} output failed validation: {exc}")
                )
                latency_ms = round((time.perf_counter() - start) * 1000, 2)
                logger.warning(
                    "llm_call task=%s model=%s attempt=%d latency_ms=%.2f status=invalid_output error=%s",
                    task,
                    model_name,
                    attempt,
                    latency_ms,
                    last_error,
                )
            except Exception as exc:  # noqa: BLE001 — wrap SDK/network errors into typed LLMError
                last_error = LLMInvocationError(f"{task} failed on model {model_name}: {exc}")
                latency_ms = round((time.perf_counter() - start) * 1000, 2)
                logger.warning(
                    "llm_call task=%s model=%s attempt=%d latency_ms=%.2f status=error error=%s",
                    task,
                    model_name,
                    attempt,
                    latency_ms,
                    exc,
                )

            if attempt < self._retry.max_attempts:
                delay = min(
                    self._retry.max_delay_seconds,
                    self._retry.base_delay_seconds * (2 ** (attempt - 1)),
                )
                await self._sleep(delay)

        assert last_error is not None
        raise last_error
