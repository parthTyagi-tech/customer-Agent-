from datetime import date
from decimal import Decimal
import json
from pathlib import Path
from typing import Any, Protocol
import uuid

from psycopg_pool import AsyncConnectionPool

from app.db.repository import (
    append_staff_case_message,
    cancel_order_with_event,
    close_shop_thread,
    enqueue_staff_item,
    ensure_shop_for_phone as db_ensure_shop_for_phone,
    find_latest_cancellable_order,
    find_latest_dispatched_order,
    find_open_staff_item_for_shop,
    get_shop_by_phone,
    get_usual_qty_by_sku,
    list_aliases_for_shop,
    list_products,
    list_recent_orders_for_shop,
    list_unanswered_drafts,
    resolve_staff_queue_item,
    save_confirmed_order_idempotent,
    set_staff_case_thread_id,
    upsert_order_draft,
)
from app.graph.threads import get_or_open_thread


class GraphDataStore(Protocol):
    async def load_shop_by_phone(self, phone: str) -> dict[str, Any] | None: ...

    async def ensure_shop_for_phone(
        self,
        phone: str,
        *,
        chat_id: str | None,
        defaults: dict[str, Any],
    ) -> dict[str, Any]: ...

    async def get_or_open_thread_id(self, shop_id: str) -> str: ...

    async def close_thread(self, thread_id: str) -> None: ...

    async def pin_staff_case_thread(self, queue_item_id: int, thread_id: str) -> None: ...

    async def load_catalogue(self) -> list[dict[str, Any]]: ...

    async def load_aliases_for_shop(self, shop_id: str) -> list[dict[str, Any]]: ...

    async def load_recent_orders(self, shop_id: str, *, limit: int = 5) -> list[dict[str, Any]]: ...

    async def load_usual_qty_by_sku(self, shop_id: str) -> dict[str, Decimal]: ...

    async def upsert_draft(
        self,
        *,
        draft_id: str,
        shop_id: str,
        source_message_id: str | None,
        status: str,
        currency: str,
        subtotal: Decimal,
        tax_total: Decimal,
        grand_total: Decimal,
        delivery_date: date | None,
        notes: str | None,
        clarify_rounds: int,
        draft_version: int,
        lines: list[dict[str, Any]],
    ) -> dict[str, Any]: ...

    async def list_unanswered_drafts(self, *, limit: int = 50) -> list[dict[str, Any]]: ...

    async def save_confirmed_order(
        self,
        *,
        draft_id: str,
        shop_id: str,
        source_message_id: str | None,
        lines: list[dict[str, Any]],
        delivery_date: date | None,
        notes: str | None,
        actor_id: str,
        thread_id: str | None,
    ) -> tuple[dict[str, Any], bool]: ...

    async def find_cancellable_order(self, shop_id: str) -> dict[str, Any] | None: ...

    async def find_dispatched_order(self, shop_id: str) -> dict[str, Any] | None: ...

    async def cancel_order(
        self,
        order_id: str,
        *,
        actor_id: str,
        message_id: str | None,
    ) -> dict[str, Any] | None: ...

    async def enqueue_staff(
        self,
        *,
        phone: str,
        chat_id: str | None,
        shop_id: str | None,
        message_id: str | None,
        order_id: str | None,
        reason_code: str,
        summary: str,
        details: dict[str, Any],
    ) -> dict[str, Any]: ...

    async def append_staff_followup(
        self,
        *,
        queue_item_id: int | None,
        shop_id: str | None,
        phone: str,
        message_id: str | None,
        text: str | None,
        has_media: bool,
        received_at_iso: str,
    ) -> dict[str, Any] | None: ...

    async def resolve_staff_item(
        self,
        queue_item_id: int,
        *,
        status: str,
        assigned_to: str,
        resolution_action: str,
        resolution_note: str | None,
    ) -> dict[str, Any] | None: ...


class PostgresGraphDataStore:
    """Async PostgreSQL GraphDataStore backed by Neon-safe pool."""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def load_shop_by_phone(self, phone: str) -> dict[str, Any] | None:
        async with self._pool.connection() as conn:
            return await get_shop_by_phone(conn, phone)

    async def ensure_shop_for_phone(
        self,
        phone: str,
        *,
        chat_id: str | None,
        defaults: dict[str, Any],
    ) -> dict[str, Any]:
        template = str(defaults["shop_name_template"])
        async with self._pool.connection() as conn:
            async with conn.transaction():
                return await db_ensure_shop_for_phone(
                    conn,
                    shop_id=f"SHP-{uuid.uuid4().hex[:8].upper()}",
                    phone=phone,
                    chat_id=chat_id,
                    shop_name=template.format(phone=phone),
                    currency=str(defaults["currency"]),
                    credit_limit=Decimal(str(defaults["credit_limit"])),
                    max_order_total=Decimal(str(defaults["max_order_total"])),
                )

    async def get_or_open_thread_id(self, shop_id: str) -> str:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                return await get_or_open_thread(conn, shop_id)

    async def close_thread(self, thread_id: str) -> None:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                await close_shop_thread(conn, thread_id)

    async def pin_staff_case_thread(self, queue_item_id: int, thread_id: str) -> None:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                await set_staff_case_thread_id(conn, queue_item_id, thread_id)

    async def load_catalogue(self) -> list[dict[str, Any]]:
        async with self._pool.connection() as conn:
            return await list_products(conn, active_only=True)

    async def load_aliases_for_shop(self, shop_id: str) -> list[dict[str, Any]]:
        async with self._pool.connection() as conn:
            return await list_aliases_for_shop(conn, shop_id)

    async def load_recent_orders(self, shop_id: str, *, limit: int = 5) -> list[dict[str, Any]]:
        async with self._pool.connection() as conn:
            return await list_recent_orders_for_shop(conn, shop_id, limit=limit)

    async def load_usual_qty_by_sku(self, shop_id: str) -> dict[str, Decimal]:
        async with self._pool.connection() as conn:
            return await get_usual_qty_by_sku(conn, shop_id)

    async def upsert_draft(
        self,
        *,
        draft_id: str,
        shop_id: str,
        source_message_id: str | None,
        status: str,
        currency: str,
        subtotal: Decimal,
        tax_total: Decimal,
        grand_total: Decimal,
        delivery_date: date | None,
        notes: str | None,
        clarify_rounds: int,
        draft_version: int,
        lines: list[dict[str, Any]],
    ) -> dict[str, Any]:
        async with self._pool.connection() as conn:
            return await upsert_order_draft(
                conn,
                draft_id=draft_id,
                shop_id=shop_id,
                source_message_id=source_message_id,
                status=status,
                currency=currency,
                subtotal=subtotal,
                tax_total=tax_total,
                grand_total=grand_total,
                delivery_date=delivery_date,
                notes=notes,
                clarify_rounds=clarify_rounds,
                draft_version=draft_version,
                lines=lines,
            )

    async def list_unanswered_drafts(self, *, limit: int = 50) -> list[dict[str, Any]]:
        async with self._pool.connection() as conn:
            return await list_unanswered_drafts(conn, limit=limit)

    async def save_confirmed_order(
        self,
        *,
        draft_id: str,
        shop_id: str,
        source_message_id: str | None,
        lines: list[dict[str, Any]],
        delivery_date: date | None,
        notes: str | None,
        actor_id: str,
        thread_id: str | None,
    ) -> tuple[dict[str, Any], bool]:
        async with self._pool.connection() as conn:
            return await save_confirmed_order_idempotent(
                conn,
                draft_id=draft_id,
                shop_id=shop_id,
                source_message_id=source_message_id,
                lines=lines,
                delivery_date=delivery_date,
                notes=notes,
                actor_id=actor_id,
                thread_id=thread_id,
            )

    async def find_cancellable_order(self, shop_id: str) -> dict[str, Any] | None:
        async with self._pool.connection() as conn:
            return await find_latest_cancellable_order(conn, shop_id)

    async def find_dispatched_order(self, shop_id: str) -> dict[str, Any] | None:
        async with self._pool.connection() as conn:
            return await find_latest_dispatched_order(conn, shop_id)

    async def cancel_order(
        self,
        order_id: str,
        *,
        actor_id: str,
        message_id: str | None,
    ) -> dict[str, Any] | None:
        async with self._pool.connection() as conn:
            return await cancel_order_with_event(
                conn,
                order_id,
                actor_type="shop",
                actor_id=actor_id,
                message_id=message_id,
            )

    async def enqueue_staff(
        self,
        *,
        phone: str,
        chat_id: str | None,
        shop_id: str | None,
        message_id: str | None,
        order_id: str | None,
        reason_code: str,
        summary: str,
        details: dict[str, Any],
    ) -> dict[str, Any]:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                return await enqueue_staff_item(
                    conn,
                    phone=phone,
                    chat_id=chat_id,
                    shop_id=shop_id,
                    message_id=message_id,
                    order_id=order_id,
                    reason_code=reason_code,
                    summary=summary,
                    details=details,
                )

    async def append_staff_followup(
        self,
        *,
        queue_item_id: int | None,
        shop_id: str | None,
        phone: str,
        message_id: str | None,
        text: str | None,
        has_media: bool,
        received_at_iso: str,
    ) -> dict[str, Any] | None:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                target_id = queue_item_id
                if target_id is None:
                    existing = await find_open_staff_item_for_shop(
                        conn, shop_id=shop_id, phone=phone
                    )
                    if existing is None:
                        return None
                    target_id = int(existing["id"])
                return await append_staff_case_message(
                    conn,
                    target_id,
                    message_id=message_id,
                    text=text,
                    has_media=has_media,
                    received_at_iso=received_at_iso,
                )

    async def resolve_staff_item(
        self,
        queue_item_id: int,
        *,
        status: str,
        assigned_to: str,
        resolution_action: str,
        resolution_note: str | None,
    ) -> dict[str, Any] | None:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                return await resolve_staff_queue_item(
                    conn,
                    queue_item_id,
                    status=status,
                    assigned_to=assigned_to,
                    resolution_action=resolution_action,
                    resolution_note=resolution_note,
                )


def load_policies(data_dir: Path) -> list[dict[str, Any]]:
    path = data_dir / "policies.json"
    if not path.is_file():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def load_guest_shop_defaults(data_dir: Path) -> dict[str, Any]:
    path = data_dir / "guest_shop_defaults.json"
    if not path.is_file():
        raise FileNotFoundError(f"Missing guest shop defaults file: {path}")
    return json.loads(path.read_text(encoding="utf-8"))
