from collections.abc import Callable, Sequence
from dataclasses import dataclass
import logging
from typing import Any, Protocol

from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import BaseModel, SecretStr

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MediaAttachment:
    data: bytes
    mime_type: str


@dataclass(frozen=True)
class LLMRetryConfig:
    max_attempts: int = 3
    base_delay_seconds: float = 0.5
    max_delay_seconds: float = 4.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.base_delay_seconds < 0:
            raise ValueError("base_delay_seconds must be >= 0")
        if self.max_delay_seconds < self.base_delay_seconds:
            raise ValueError("max_delay_seconds must be >= base_delay_seconds")


class StructuredModelProtocol(Protocol):
    """Protocol implemented by structured LLM runnables and test fakes."""

    async def ainvoke(self, input: list[Any]) -> Any: ...


class ModelFactoryProtocol(Protocol):
    def build_structured(
        self,
        model_name: str,
        schema: type[BaseModel],
    ) -> StructuredModelProtocol: ...


def build_gemini_model(
    *,
    model_name: str,
    api_key: SecretStr,
    timeout_seconds: float,
    temperature: float = 0.0,
) -> ChatGoogleGenerativeAI:
    """Build a ChatGoogleGenerativeAI instance using verified langchain-google-genai 4.x args.

    max_retries=0 disables hidden SDK retries so OrderDeskLLM owns backoff, logging, and errors.
    """
    return ChatGoogleGenerativeAI(
        model=model_name,
        google_api_key=api_key,
        temperature=temperature,
        timeout=timeout_seconds,
        max_retries=0,
    )


SingleModelBuilder = Callable[[str, type[BaseModel], SecretStr], StructuredModelProtocol]


class _RotatingStructuredRunnable:
    """Dispatches calls round-robin across configured Gemini API key slots.

    Never logs raw API key values — only 1-based slot numbers.
    """

    def __init__(
        self,
        *,
        factory: "GeminiModelFactory",
        model_name: str,
        schema: type[BaseModel],
    ) -> None:
        self._factory = factory
        self._model_name = model_name
        self._schema = schema

    async def ainvoke(self, input: list[Any]) -> Any:
        slot = self._factory.next_key_slot()
        runnable = self._factory.get_slot_runnable(slot, self._model_name, self._schema)
        try:
            result = await runnable.ainvoke(input)
            logger.info(
                "llm_key_used model=%s schema=%s key_slot=%d status=ok",
                self._model_name,
                self._schema.__name__,
                slot + 1,
            )
            return result
        except Exception:
            logger.warning(
                "llm_key_used model=%s schema=%s key_slot=%d status=error",
                self._model_name,
                self._schema.__name__,
                slot + 1,
            )
            raise


class GeminiModelFactory:
    """Builds structured Gemini runnables rotating across one or more API keys."""

    def __init__(
        self,
        *,
        api_key: SecretStr | None = None,
        api_keys: Sequence[SecretStr] | None = None,
        timeout_seconds: float,
        temperature: float = 0.0,
        model_builder: SingleModelBuilder | None = None,
    ) -> None:
        candidates: list[SecretStr] = []
        if api_keys is not None:
            candidates.extend(api_keys)
        elif api_key is not None:
            candidates.append(api_key)

        seen: set[str] = set()
        deduped: list[SecretStr] = []
        for candidate in candidates:
            raw = candidate.get_secret_value().strip()
            if not raw:
                raise ValueError("Gemini API key must not be empty")
            if raw not in seen:
                seen.add(raw)
                deduped.append(candidate)

        if not deduped:
            raise ValueError("At least one Gemini API key is required")

        self._api_keys = deduped
        self._timeout_seconds = timeout_seconds
        self._temperature = temperature
        self._model_builder = model_builder or self._default_build
        self._slot_cursor = 0
        self._slot_cache: dict[tuple[int, str, type[BaseModel]], StructuredModelProtocol] = {}

    def _default_build(
        self,
        model_name: str,
        schema: type[BaseModel],
        api_key: SecretStr,
    ) -> StructuredModelProtocol:
        model = build_gemini_model(
            model_name=model_name,
            api_key=api_key,
            timeout_seconds=self._timeout_seconds,
            temperature=self._temperature,
        )
        return model.with_structured_output(schema, method="json_schema")

    def next_key_slot(self) -> int:
        slot = self._slot_cursor % len(self._api_keys)
        self._slot_cursor = (self._slot_cursor + 1) % len(self._api_keys)
        return slot

    def get_slot_runnable(
        self,
        slot: int,
        model_name: str,
        schema: type[BaseModel],
    ) -> StructuredModelProtocol:
        key = (slot, model_name, schema)
        if key not in self._slot_cache:
            self._slot_cache[key] = self._model_builder(
                model_name,
                schema,
                self._api_keys[slot],
            )
        return self._slot_cache[key]

    def build_structured(
        self,
        model_name: str,
        schema: type[BaseModel],
    ) -> StructuredModelProtocol:
        return _RotatingStructuredRunnable(
            factory=self,
            model_name=model_name,
            schema=schema,
        )
