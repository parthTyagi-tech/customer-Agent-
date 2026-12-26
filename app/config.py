from datetime import time
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AnyHttpUrl, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _require_non_empty_secret(value: SecretStr, field_name: str) -> SecretStr:
    if not value.get_secret_value().strip():
        raise ValueError(f"{field_name} must not be empty")
    return value


class Settings(BaseSettings):
    """Runtime settings loaded strictly from environment variables / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    bridge_shared_secret: SecretStr
    bridge_url: AnyHttpUrl
    backend_url: AnyHttpUrl
    session_dir: Path
    public_base_url: AnyHttpUrl
    google_api_key: SecretStr
    google_api_fallback_keys: list[SecretStr] = Field(default_factory=list)
    database_url: SecretStr
    model_main: str = Field(min_length=1)
    model_fast: str = Field(min_length=1)
    dashboard_user: str = Field(min_length=1)
    dashboard_password: SecretStr
    burst_wait_seconds: float = Field(ge=0.0, allow_inf_nan=False)
    order_cutoff_time: time
    timezone: str = Field(min_length=1)
    large_order_multiplier: Decimal = Field(gt=Decimal("0"), allow_inf_nan=False)
    max_clarify_rounds: int = Field(ge=1)

    @field_validator(
        "model_main",
        "model_fast",
        "dashboard_user",
        "timezone",
        mode="before",
    )
    @classmethod
    def _strip_strings(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("session_dir", mode="before")
    @classmethod
    def _validate_session_dir(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("session_dir must not be empty")
            return stripped
        if isinstance(value, Path) and not str(value).strip():
            raise ValueError("session_dir must not be empty")
        return value

    @field_validator("bridge_shared_secret", "google_api_key", "dashboard_password")
    @classmethod
    def _validate_secret_non_empty(cls, value: SecretStr, info) -> SecretStr:
        return _require_non_empty_secret(value, info.field_name)

    @field_validator("google_api_fallback_keys")
    @classmethod
    def _validate_fallback_keys(cls, values: list[SecretStr]) -> list[SecretStr]:
        cleaned: list[SecretStr] = []
        for idx, value in enumerate(values, start=1):
            cleaned.append(_require_non_empty_secret(value, f"google_api_fallback_keys[{idx}]"))
        return cleaned

    @property
    def all_google_api_keys(self) -> list[SecretStr]:
        """Return primary and fallback Gemini API keys, deduplicated preserving order."""
        seen: set[str] = set()
        result: list[SecretStr] = []
        for key in (self.google_api_key, *self.google_api_fallback_keys):
            raw = key.get_secret_value().strip()
            if raw not in seen:
                seen.add(raw)
                result.append(key)
        return result

    @field_validator("database_url")
    @classmethod
    def _validate_database_url(cls, value: SecretStr) -> SecretStr:
        _require_non_empty_secret(value, "database_url")
        raw = value.get_secret_value().strip()
        if not (raw.startswith("postgresql://") or raw.startswith("postgres://")):
            raise ValueError("database_url must start with postgresql:// or postgres://")
        return SecretStr(raw)

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"invalid IANA timezone: {value}") from exc
        return value

    @property
    def tzinfo(self) -> ZoneInfo:
        """Return validated ZoneInfo object for the configured timezone."""
        return ZoneInfo(self.timezone)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime settings instance."""
    return Settings()
