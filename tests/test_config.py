from datetime import time
from decimal import Decimal
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.messages_catalog import load_messages_catalog

BASE_ENV = {
    "BRIDGE_SHARED_SECRET": "test-bridge-secret",
    "BRIDGE_URL": "http://localhost:3001",
    "BACKEND_URL": "http://localhost:8000",
    "SESSION_DIR": "./data/wa_session",
    "PUBLIC_BASE_URL": "https://orders.example.test",
    "GOOGLE_API_KEY": "test-google-key",
    "DATABASE_URL": "postgresql://user:pass@localhost:5432/orderdesk",
    "MODEL_MAIN": "test-main-model",
    "MODEL_FAST": "test-fast-model",
    "DASHBOARD_USER": "staff",
    "DASHBOARD_PASSWORD": "strong-test-password",
    "BURST_WAIT_SECONDS": "5",
    "ORDER_CUTOFF_TIME": "17:30",
    "TIMEZONE": "Asia/Kolkata",
    "LARGE_ORDER_MULTIPLIER": "2.5",
    "MAX_CLARIFY_ROUNDS": "3",
}


def _set_base_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in BASE_ENV.items():
        monkeypatch.setenv(key, value)


def test_settings_loads_all_required_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_base_env(monkeypatch)
    settings = Settings(_env_file=None)

    assert settings.bridge_shared_secret.get_secret_value() == BASE_ENV["BRIDGE_SHARED_SECRET"]
    assert str(settings.bridge_url).rstrip("/") == BASE_ENV["BRIDGE_URL"]
    assert str(settings.backend_url).rstrip("/") == BASE_ENV["BACKEND_URL"]
    assert settings.session_dir == Path("./data/wa_session")
    assert str(settings.public_base_url).rstrip("/") == BASE_ENV["PUBLIC_BASE_URL"]
    assert settings.google_api_key.get_secret_value() == BASE_ENV["GOOGLE_API_KEY"]
    assert settings.database_url.get_secret_value() == BASE_ENV["DATABASE_URL"]
    assert settings.model_main == "test-main-model"
    assert settings.model_fast == "test-fast-model"
    assert settings.dashboard_user == "staff"
    assert settings.dashboard_password.get_secret_value() == "strong-test-password"
    assert settings.burst_wait_seconds == 5.0
    assert settings.order_cutoff_time == time(17, 30)
    assert settings.timezone == "Asia/Kolkata"
    assert settings.tzinfo.key == "Asia/Kolkata"
    assert settings.large_order_multiplier == Decimal("2.5")
    assert settings.max_clarify_rounds == 3


def test_settings_deduplicates_fallback_google_api_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_base_env(monkeypatch)
    monkeypatch.setenv("GOOGLE_API_FALLBACK_KEYS", '["test-key-2", "test-google-key", "test-key-3"]')
    settings = Settings(_env_file=None)

    assert [k.get_secret_value() for k in settings.all_google_api_keys] == [
        "test-google-key",
        "test-key-2",
        "test-key-3",
    ]


def test_settings_rejects_blank_fallback_google_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_base_env(monkeypatch)
    monkeypatch.setenv("GOOGLE_API_FALLBACK_KEYS", '["valid-key", "   "]')
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_settings_allows_burst_wait_without_hardcoded_upper_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_base_env(monkeypatch)
    monkeypatch.setenv("BURST_WAIT_SECONDS", "600")
    settings = Settings(_env_file=None)
    assert settings.burst_wait_seconds == 600.0


def test_settings_rejects_missing_required_values(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in BASE_ENV:
        monkeypatch.delenv(key, raising=False)

    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.parametrize(
    "secret_key",
    ["BRIDGE_SHARED_SECRET", "GOOGLE_API_KEY", "DATABASE_URL", "DASHBOARD_PASSWORD"],
)
def test_settings_rejects_blank_secrets(monkeypatch: pytest.MonkeyPatch, secret_key: str) -> None:
    _set_base_env(monkeypatch)
    monkeypatch.setenv(secret_key, "   ")

    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.parametrize(
    "key,bad_value",
    [
        ("DATABASE_URL", "sqlite:///local.db"),
        ("BRIDGE_URL", "not-a-url"),
        ("BACKEND_URL", "ftp://backend.local"),
        ("SESSION_DIR", "   "),
        ("PUBLIC_BASE_URL", "not-a-url"),
        ("TIMEZONE", "Mars/Olympus_Mons"),
        ("ORDER_CUTOFF_TIME", "25:99"),
        ("BURST_WAIT_SECONDS", "-1"),
        ("LARGE_ORDER_MULTIPLIER", "0"),
        ("LARGE_ORDER_MULTIPLIER", "-2"),
        ("MAX_CLARIFY_ROUNDS", "0"),
    ],
)
def test_settings_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    bad_value: str,
) -> None:
    _set_base_env(monkeypatch)
    monkeypatch.setenv(key, bad_value)

    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_messages_catalog_validates() -> None:
    catalog = load_messages_catalog(Path("data/messages.json"))
    assert catalog.prompts.analyze_inbound_system
    assert catalog.replies.staff_followup


def test_external_data_files_exist_and_are_valid_json() -> None:
    for name in ("products.json", "shops.json", "policies.json", "messages.json"):
        path = Path("data") / name
        assert path.exists(), f"Missing {path}"
        parsed = json.loads(path.read_text(encoding="utf-8"))
        assert parsed
