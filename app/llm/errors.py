class LLMError(Exception):
    """Base typed error for all LLM layer failures."""


class LLMInvocationError(LLMError):
    """Raised when calling the LLM fails after all retry attempts."""


class LLMInvalidOutputError(LLMError):
    """Raised when the LLM returns missing or schema-invalid output after retries."""


class LLMUnknownSkuError(LLMInvalidOutputError):
    """Raised when the LLM emits SKU IDs that do not exist in the DB catalogue."""

    def __init__(self, unknown_sku_ids: list[str], message: str | None = None) -> None:
        self.unknown_sku_ids = sorted(set(unknown_sku_ids))
        detail = message or f"LLM emitted unknown SKU IDs: {', '.join(self.unknown_sku_ids)}"
        super().__init__(detail)
