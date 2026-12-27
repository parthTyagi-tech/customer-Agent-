import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import logging
import time
from typing import Any, Protocol

from psycopg_pool import AsyncConnectionPool

from app.db.repository import (
    enqueue_staff_item,
    update_inbound_message_status,
)
from app.whatsapp.client import WhatsAppClient

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BurstItem:
    row: dict[str, Any]
    media_base64: str | None = None


@dataclass(frozen=True)
class BurstBatch:
    phone: str
    chat_id: str
    shop_id: str | None
    items: list[BurstItem]


BatchHandler = Callable[[BurstBatch], Awaitable[None]]


class BurstStore(Protocol):
    """Persistence contract needed by BurstProcessor."""

    async def claim_pending_for_phone(
        self,
        phone: str,
        *,
        lock_key: str,
        include_processing: bool = False,
    ) -> list[dict[str, Any]]: ...

    async def list_phones_with_unprocessed(self) -> list[tuple[str, str | None]]: ...

    async def mark_batch_status(
        self,
        message_ids: list[str],
        *,
        status: str,
        outcome: str | None = None,
        error_summary: str | None = None,
    ) -> None: ...

    async def record_unhandled_error(
        self,
        *,
        phone: str,
        chat_id: str,
        shop_id: str | None,
        message_ids: list[str],
        error_summary: str,
    ) -> None: ...


class PostgresBurstStore:
    """PostgreSQL BurstStore safe for Neon PgBouncer transaction pooling."""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def claim_pending_for_phone(
        self,
        phone: str,
        *,
        lock_key: str,
        include_processing: bool = False,
    ) -> list[dict[str, Any]]:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                lock_cur = await conn.execute(
                    "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0)) AS locked",
                    (lock_key,),
                )
                lock_row = await lock_cur.fetchone()
                if not lock_row or not lock_row["locked"]:
                    return []

                if include_processing:
                    # Only reclaim 'processing' rows older than 60s so overlapping deploys
                    # never steal an active in-flight LLM turn and send duplicate replies.
                    cur = await conn.execute(
                        """
                        UPDATE inbound_messages
                        SET status = 'processing',
                            updated_at = NOW()
                        WHERE phone = %s
                          AND (
                              status = 'received'
                              OR (status = 'processing' AND updated_at < NOW() - INTERVAL '60 seconds')
                          )
                        RETURNING *
                        """,
                        (phone,),
                    )
                else:
                    cur = await conn.execute(
                        """
                        UPDATE inbound_messages
                        SET status = 'processing',
                            updated_at = NOW()
                        WHERE phone = %s AND status = 'received'
                        RETURNING *
                        """,
                        (phone,),
                    )
                rows = await cur.fetchall()

        rows.sort(key=lambda r: (r["received_at"], r["id"]))
        return rows

    async def list_phones_with_unprocessed(self) -> list[tuple[str, str | None]]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT phone, MAX(shop_id) AS shop_id
                FROM inbound_messages
                WHERE status = 'received'
                   OR (status = 'processing' AND updated_at < NOW() - INTERVAL '60 seconds')
                GROUP BY phone
                ORDER BY MIN(received_at) ASC
                """
            )
            rows = await cur.fetchall()
        return [(row["phone"], row["shop_id"]) for row in rows]

    async def mark_batch_status(
        self,
        message_ids: list[str],
        *,
        status: str,
        outcome: str | None = None,
        error_summary: str | None = None,
    ) -> None:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                for msg_id in message_ids:
                    await update_inbound_message_status(
                        conn,
                        msg_id,
                        status=status,
                        outcome=outcome,
                        error_summary=error_summary,
                    )

    async def record_unhandled_error(
        self,
        *,
        phone: str,
        chat_id: str,
        shop_id: str | None,
        message_ids: list[str],
        error_summary: str,
    ) -> None:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                for msg_id in message_ids:
                    await update_inbound_message_status(
                        conn,
                        msg_id,
                        status="failed_queued",
                        outcome="staff_queue",
                        error_summary=error_summary,
                    )
                await enqueue_staff_item(
                    conn,
                    message_id=message_ids[0] if message_ids else None,
                    shop_id=shop_id,
                    phone=phone,
                    chat_id=chat_id,
                    reason_code="unhandled_error",
                    summary="Unhandled error while processing inbound message batch",
                    details={"message_ids": message_ids, "error": error_summary},
                )


class BurstProcessor:
    """Groups rapid messages from the same shop behind a per-shop advisory DB lock."""

    def __init__(
        self,
        *,
        store: BurstStore,
        whatsapp_client: WhatsAppClient,
        burst_wait_seconds: float,
        staff_followup_text: str,
        batch_handler: BatchHandler | None = None,
    ) -> None:
        self._store = store
        self._whatsapp_client = whatsapp_client
        self._burst_wait_seconds = burst_wait_seconds
        self._staff_followup_text = staff_followup_text
        self._batch_handler = batch_handler or self._default_batch_handler
        self._last_arrival: dict[str, float] = {}
        self._shop_keys: dict[str, str] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._media_cache: dict[str, str] = {}

    def cache_media(self, message_id: str, media_base64: str) -> None:
        self._media_cache[message_id] = media_base64

    def schedule(
        self,
        phone: str,
        shop_id: str | None = None,
        *,
        immediate: bool = False,
        include_processing: bool = False,
    ) -> None:
        """Register a new message arrival and ensure one debounced worker runs for this phone."""
        self._last_arrival[phone] = time.monotonic() - (
            self._burst_wait_seconds if immediate else 0.0
        )
        if shop_id:
            self._shop_keys[phone] = shop_id

        existing = self._tasks.get(phone)
        if existing is not None and not existing.done():
            return

        task = asyncio.create_task(
            self._run_for_phone(phone, include_processing=include_processing)
        )
        self._tasks[phone] = task

    async def flush_all(self) -> None:
        """Await all currently scheduled burst tasks (used on shutdown and in tests)."""
        while True:
            pending = [task for task in self._tasks.values() if not task.done()]
            if not pending:
                return
            await asyncio.gather(*pending, return_exceptions=True)

    async def recover_unprocessed_messages(self) -> int:
        """Pick up any messages left in received/processing state after restart."""
        pending = await self._store.list_phones_with_unprocessed()
        for phone, shop_id in pending:
            self.schedule(
                phone,
                shop_id=shop_id,
                immediate=True,
                include_processing=True,
            )
        return len(pending)

    async def _wait_for_quiet_window(self, phone: str) -> None:
        if self._burst_wait_seconds <= 0:
            return
        while True:
            last = self._last_arrival.get(phone, 0.0)
            elapsed = time.monotonic() - last
            remaining = self._burst_wait_seconds - elapsed
            if remaining <= 0:
                return
            await asyncio.sleep(remaining)

    async def _run_for_phone(
        self,
        phone: str,
        *,
        include_processing: bool = False,
    ) -> None:
        try:
            first_pass = True
            while True:
                await self._wait_for_quiet_window(phone)
                claim_started_at = self._last_arrival.get(phone, 0.0)
                lock_key = f"wa_burst:{self._shop_keys.get(phone) or phone}"
                claimed = await self._store.claim_pending_for_phone(
                    phone,
                    lock_key=lock_key,
                    include_processing=include_processing and first_pass,
                )
                first_pass = False
                if not claimed:
                    return

                message_ids = [row["message_id"] for row in claimed]
                items = [
                    BurstItem(
                        row=row,
                        media_base64=self._media_cache.pop(row["message_id"], None),
                    )
                    for row in claimed
                ]
                chat_id = claimed[-1]["chat_id"]
                shop_id = claimed[-1].get("shop_id") or self._shop_keys.get(phone)
                batch = BurstBatch(
                    phone=phone,
                    chat_id=chat_id,
                    shop_id=shop_id,
                    items=items,
                )

                try:
                    await self._batch_handler(batch)
                except Exception as exc:  # noqa: BLE001 — Rule 7 fail-safe
                    error_summary = f"{type(exc).__name__}: {exc}"
                    logger.exception("Unhandled error processing burst batch for %s", phone)
                    await self._store.record_unhandled_error(
                        phone=phone,
                        chat_id=chat_id,
                        shop_id=shop_id,
                        message_ids=message_ids,
                        error_summary=error_summary,
                    )
                    try:
                        await self._whatsapp_client.send_text(chat_id, self._staff_followup_text)
                    except Exception:  # noqa: BLE001 — best-effort follow-up notification
                        logger.exception("Failed to send staff follow-up reply to %s", chat_id)

                # If another message arrived while we were processing, handle it right away.
                if self._last_arrival.get(phone, 0.0) <= claim_started_at:
                    return
        finally:
            self._tasks.pop(phone, None)

    async def _default_batch_handler(self, batch: BurstBatch) -> None:
        message_ids = [item.row["message_id"] for item in batch.items]
        await self._store.mark_batch_status(
            message_ids,
            status="processed",
            outcome="received_batch",
        )
