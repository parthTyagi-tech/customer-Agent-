import asyncio
from decimal import Decimal
import io
import json
import logging
import os
from pathlib import Path
import sys

from dotenv import load_dotenv
import pytest

from app.db.pool import connect_direct
from app.db.seed import seed_all
from app.logging_config import JsonLogFormatter, SecretRedactionFilter

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

load_dotenv()
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
requires_db = pytest.mark.skipif(not DATABASE_URL, reason="DATABASE_URL not configured")


def test_structured_json_logger_redacts_secrets() -> None:
    secret_a = "super-secret-gemini-token"
    secret_b = "bridge-shared-secret-value"
    redactor = SecretRedactionFilter([secret_a, secret_b])
    formatter = JsonLogFormatter(redactor)

    record = logging.LogRecord(
        name="app.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Calling API with key=%s and bridge=%s",
        args=(secret_a, secret_b),
        exc_info=None,
    )
    assert redactor.filter(record) is True
    rendered = formatter.format(record)
    parsed = json.loads(rendered)

    assert parsed["level"] == "INFO"
    assert parsed["logger"] == "app.test"
    assert secret_a not in rendered
    assert secret_b not in rendered
    assert "[REDACTED]" in parsed["message"]

    try:
        raise RuntimeError(f"failed using {secret_a}")
    except RuntimeError:
        exc_record = logging.LogRecord(
            name="app.test",
            level=logging.ERROR,
            pathname=__file__,
            lineno=2,
            msg="Unhandled failure",
            args=(),
            exc_info=sys.exc_info(),
        )
    exc_rendered = formatter.format(exc_record)
    assert secret_a not in exc_rendered
    assert "[REDACTED]" in exc_rendered


def test_deploy_artifacts_exist_and_avoid_secrets() -> None:
    for rel in ("Dockerfile", "wa-bridge/Dockerfile", ".dockerignore", "render.yaml", "DEPLOY.md"):
        assert Path(rel).is_file(), f"Missing {rel}"

    render_yaml = Path("render.yaml").read_text(encoding="utf-8")
    assert "type: pserv" in render_yaml
    assert "mountPath: /data" in render_yaml
    assert "python -m app.db.migrate && python -m app.db.seed --safe" in render_yaml
    assert "healthCheckPath: /health" in render_yaml
    assert "numInstances: 1" in render_yaml
    assert "npg_" not in render_yaml
    assert "AQ.Ab8RN6" not in render_yaml


@requires_db
async def test_safe_seed_does_not_overwrite_live_data() -> None:
    async with await connect_direct(DATABASE_URL) as conn:
        try:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE products SET stock = 777, price = 999.00 WHERE sku_id = 'SS-COLA-300-CS24'"
                )
                await conn.execute(
                    "UPDATE shops SET balance_due = 12345.00 WHERE shop_id = 'SHP-001'"
                )
                counts = await seed_all(conn, safe=True)
                assert counts["products"] == 0
                assert counts["shops"] == 0
                assert counts["past_orders_inserted"] == 0

                p_cur = await conn.execute(
                    "SELECT stock, price FROM products WHERE sku_id = 'SS-COLA-300-CS24'"
                )
                p = await p_cur.fetchone()
                assert p["stock"] == 777
                assert Decimal(str(p["price"])) == Decimal("999.00")

                s_cur = await conn.execute(
                    "SELECT balance_due FROM shops WHERE shop_id = 'SHP-001'"
                )
                s = await s_cur.fetchone()
                assert Decimal(str(s["balance_due"])) == Decimal("12345.00")

                raise _RollbackSafeSeedTest()
        except _RollbackSafeSeedTest:
            pass


class _RollbackSafeSeedTest(Exception):
    pass
