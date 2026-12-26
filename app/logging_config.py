from collections.abc import Sequence
from datetime import datetime, timezone
import json
import logging
import sys
from typing import Any


def _redact_text(text: str, secrets: tuple[str, ...]) -> str:
    cleaned = text
    for secret in secrets:
        if secret and secret in cleaned:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


class SecretRedactionFilter(logging.Filter):
    """Redacts exact configured secret values from log messages and args (zero regex)."""

    def __init__(self, secrets: Sequence[str] = ()) -> None:
        super().__init__()
        self._secrets = tuple(sorted({s.strip() for s in secrets if s and s.strip()}, key=len, reverse=True))

    def redact(self, text: str) -> str:
        return _redact_text(text, self._secrets)

    def filter(self, record: logging.LogRecord) -> bool:
        if self._secrets:
            if isinstance(record.msg, str):
                record.msg = self.redact(record.msg)
            if record.args:
                if isinstance(record.args, dict):
                    record.args = {
                        k: self.redact(v) if isinstance(v, str) else v
                        for k, v in record.args.items()
                    }
                elif isinstance(record.args, tuple):
                    record.args = tuple(
                        self.redact(a) if isinstance(a, str) else a
                        for a in record.args
                    )
        return True


class JsonLogFormatter(logging.Formatter):
    """Single-line structured JSON log formatter with secret redaction."""

    def __init__(self, redactor: SecretRedactionFilter) -> None:
        super().__init__()
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": self._redactor.redact(record.getMessage()),
        }
        if record.exc_info:
            payload["exception"] = self._redactor.redact(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str = "INFO", secrets: Sequence[str] = ()) -> SecretRedactionFilter:
    """Configure root logger for structured, secret-redacted JSON logs."""
    redactor = SecretRedactionFilter(secrets)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonLogFormatter(redactor))
    handler.addFilter(redactor)

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    return redactor
