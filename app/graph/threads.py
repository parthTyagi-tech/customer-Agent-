import uuid

import psycopg

from app.db.repository import get_open_thread_for_shop, open_shop_thread


async def get_or_open_thread(
    conn: psycopg.AsyncConnection,
    shop_id: str,
) -> str:
    """Return the shop's open LangGraph thread_id from shop_threads, or open a new one."""
    existing = await get_open_thread_for_shop(conn, shop_id)
    if existing is not None:
        return str(existing["thread_id"])
    thread_id = f"ord-{shop_id}-{uuid.uuid4().hex[:12]}"
    created = await open_shop_thread(conn, shop_id=shop_id, thread_id=thread_id)
    return str(created["thread_id"])
