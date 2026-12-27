from datetime import date, datetime
from decimal import Decimal
from typing import Any, Protocol

from psycopg_pool import AsyncConnectionPool

from app.db.repository import (
    claim_and_resolve_staff_item,
    create_or_activate_shop,
    dismiss_open_errors as repo_dismiss_open_errors,
    get_case_media,
    get_inbound_message,
    get_open_thread_for_shop,
    get_shop_by_id,
    get_staff_queue_item,
    list_orders_for_date,
    list_products,
    list_staff_queue,
    list_unanswered_drafts,
    mark_order_dispatched,
    upsert_order_draft,
)


class StaffDashboardStore(Protocol):
    async def list_open_queue(self, *, limit: int = 100) -> list[dict[str, Any]]: ...

    async def list_unanswered_drafts(self, *, limit: int = 100) -> list[dict[str, Any]]: ...

    async def get_case(self, item_id: int) -> dict[str, Any] | None: ...

    async def get_shop(self, shop_id: str) -> dict[str, Any] | None: ...

    async def get_message(self, message_id: str) -> dict[str, Any] | None: ...

    async def get_open_thread_id(self, shop_id: str) -> str | None: ...

    async def get_media(self, message_id: str) -> dict[str, Any] | None: ...

    async def list_catalogue(self) -> list[dict[str, Any]]: ...

    async def claim_and_resolve_case(
        self,
        item_id: int,
        *,
        status: str,
        assigned_to: str,
        resolution_action: str,
        resolution_note: str | None,
    ) -> dict[str, Any] | None: ...

    async def dismiss_open_errors(self, *, assigned_to: str) -> int: ...

    async def update_draft_for_approval(
        self,
        *,
        draft_id: str,
        shop_id: str,
        source_message_id: str | None,
        currency: str,
        subtotal: Decimal,
        tax_total: Decimal,
        grand_total: Decimal,
        delivery_date: date | None,
        notes: str | None,
        draft_version: int,
        lines: list[dict[str, Any]],
    ) -> dict[str, Any]: ...

    async def list_orders_for_day(
        self,
        *,
        start_utc: datetime,
        end_utc: datetime,
    ) -> list[dict[str, Any]]: ...

    async def mark_dispatched(
        self,
        order_id: str,
        *,
        staff_user: str,
    ) -> dict[str, Any] | None: ...

    async def create_shop_from_registration(
        self,
        *,
        shop_id: str,
        phone: str,
        chat_id: str | None,
        shop_name: str,
        currency: str,
        credit_limit: Decimal,
        max_order_total: Decimal,
    ) -> dict[str, Any]: ...


class PostgresStaffDashboardStore:
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def list_open_queue(self, *, limit: int = 100) -> list[dict[str, Any]]:
        async with self._pool.connection() as conn:
            return await list_staff_queue(conn, status="open", limit=limit)

    async def list_unanswered_drafts(self, *, limit: int = 100) -> list[dict[str, Any]]:
        async with self._pool.connection() as conn:
            return await list_unanswered_drafts(conn, limit=limit)

    async def get_case(self, item_id: int) -> dict[str, Any] | None:
        async with self._pool.connection() as conn:
            return await get_staff_queue_item(conn, item_id)

    async def get_shop(self, shop_id: str) -> dict[str, Any] | None:
        async with self._pool.connection() as conn:
            return await get_shop_by_id(conn, shop_id)

    async def get_message(self, message_id: str) -> dict[str, Any] | None:
        async with self._pool.connection() as conn:
            return await get_inbound_message(conn, message_id)

    async def get_open_thread_id(self, shop_id: str) -> str | None:
        async with self._pool.connection() as conn:
            row = await get_open_thread_for_shop(conn, shop_id)
        return str(row["thread_id"]) if row else None

    async def get_media(self, message_id: str) -> dict[str, Any] | None:
        async with self._pool.connection() as conn:
            return await get_case_media(conn, message_id)

    async def list_catalogue(self) -> list[dict[str, Any]]:
        async with self._pool.connection() as conn:
            return await list_products(conn, active_only=True)

    async def claim_and_resolve_case(
        self,
        item_id: int,
        *,
        status: str,
        assigned_to: str,
        resolution_action: str,
        resolution_note: str | None,
    ) -> dict[str, Any] | None:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                return await claim_and_resolve_staff_item(
                    conn,
                    item_id,
                    status=status,
                    assigned_to=assigned_to,
                    resolution_action=resolution_action,
                    resolution_note=resolution_note,
                )

    async def dismiss_open_errors(self, *, assigned_to: str) -> int:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                return await repo_dismiss_open_errors(conn, assigned_to=assigned_to)

    async def update_draft_for_approval(
        self,
        *,
        draft_id: str,
        shop_id: str,
        source_message_id: str | None,
        currency: str,
        subtotal: Decimal,
        tax_total: Decimal,
        grand_total: Decimal,
        delivery_date: date | None,
        notes: str | None,
        draft_version: int,
        lines: list[dict[str, Any]],
    ) -> dict[str, Any]:
        async with self._pool.connection() as conn:
            return await upsert_order_draft(
                conn,
                draft_id=draft_id,
                shop_id=shop_id,
                source_message_id=source_message_id,
                status="awaiting_staff",
                currency=currency,
                subtotal=subtotal,
                tax_total=tax_total,
                grand_total=grand_total,
                delivery_date=delivery_date,
                notes=notes,
                clarify_rounds=0,
                draft_version=draft_version,
                lines=lines,
            )

    async def list_orders_for_day(
        self,
        *,
        start_utc: datetime,
        end_utc: datetime,
    ) -> list[dict[str, Any]]:
        async with self._pool.connection() as conn:
            return await list_orders_for_date(conn, start_utc=start_utc, end_utc=end_utc)

    async def mark_dispatched(
        self,
        order_id: str,
        *,
        staff_user: str,
    ) -> dict[str, Any] | None:
        async with self._pool.connection() as conn:
            return await mark_order_dispatched(conn, order_id, staff_user=staff_user)

    async def create_shop_from_registration(
        self,
        *,
        shop_id: str,
        phone: str,
        chat_id: str | None,
        shop_name: str,
        currency: str,
        credit_limit: Decimal,
        max_order_total: Decimal,
    ) -> dict[str, Any]:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                return await create_or_activate_shop(
                    conn,
                    shop_id=shop_id,
                    phone=phone,
                    chat_id=chat_id,
                    shop_name=shop_name,
                    currency=currency,
                    credit_limit=credit_limit,
                    max_order_total=max_order_total,
                )
