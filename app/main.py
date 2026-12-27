import base64
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
import httpx
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool

from app.api.webhook import WebhookRepository, router as webhook_router
from app.config import Settings, get_settings
from app.db.pool import create_app_pool, create_checkpoint_pool
from app.db.repository import get_shop_by_phone, record_inbound_message, save_case_media
from app.graph.builder import GraphDeps, build_order_desk_graph
from app.graph.runner import OrderDeskRunner
from app.graph.store import PostgresGraphDataStore
from app.llm.models import GeminiModelFactory
from app.llm.service import OrderDeskLLM
from app.logging_config import configure_logging
from app.messages_catalog import load_messages_catalog
from app.schemas import InboundMessage
from app.staff.routes import router as staff_router
from app.staff.store import PostgresStaffDashboardStore, StaffDashboardStore
from app.whatsapp.burst import BatchHandler, BurstProcessor, BurstStore, PostgresBurstStore
from app.whatsapp.client import BridgeWhatsAppClient, WhatsAppClient

_STAFF_STATIC_DIR = Path(__file__).parent / "staff" / "static"


class PostgresWebhookRepository:
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def lookup_shop_id(self, phone: str) -> str | None:
        async with self._pool.connection() as conn:
            shop = await get_shop_by_phone(conn, phone)
        return shop["shop_id"] if shop else None

    async def persist_inbound(
        self,
        message: InboundMessage,
        *,
        shop_id: str | None,
    ) -> tuple[dict[str, Any], bool]:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                row, inserted = await record_inbound_message(
                    conn,
                    message_id=message.message_id,
                    phone=message.phone,
                    chat_id=message.chat_id,
                    message_type=message.type.value,
                    received_at=message.received_at,
                    shop_id=shop_id,
                    text=message.text,
                    media_content_type=message.media_content_type,
                    has_media=message.media_base64 is not None,
                )
                if inserted and message.media_base64 and message.media_content_type:
                    await save_case_media(
                        conn,
                        message_id=message.message_id,
                        media_content_type=message.media_content_type,
                        media_bytes=base64.b64decode(message.media_base64),
                    )
                return row, inserted


def create_app(
    *,
    settings: Settings | None = None,
    webhook_repo: WebhookRepository | None = None,
    burst_store: BurstStore | None = None,
    staff_store: StaffDashboardStore | None = None,
    whatsapp_client: WhatsAppClient | None = None,
    batch_handler: BatchHandler | None = None,
    graph: Any = None,
    bridge_health_fn: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    now_fn: Callable[[], datetime] | None = None,
    staff_followup_text: str | None = None,
) -> FastAPI:
    resolved_settings = settings or get_settings()
    followup_text = staff_followup_text
    if followup_text is None:
        catalog = load_messages_catalog(Path("data/messages.json"))
        followup_text = catalog.replies.staff_followup

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        secrets = [
            resolved_settings.database_url.get_secret_value(),
            resolved_settings.bridge_shared_secret.get_secret_value(),
            resolved_settings.dashboard_password.get_secret_value(),
            *(k.get_secret_value() for k in resolved_settings.all_google_api_keys),
        ]
        configure_logging("INFO", secrets=secrets)
        pool: AsyncConnectionPool | None = None
        checkpoint_pool: AsyncConnectionPool | None = None
        http_client: httpx.AsyncClient | None = None

        if webhook_repo is None or burst_store is None:
            pool = create_app_pool(resolved_settings.database_url.get_secret_value())
            await pool.open()

        active_repo: WebhookRepository = webhook_repo or PostgresWebhookRepository(pool)  # type: ignore[arg-type]
        active_store: BurstStore = burst_store or PostgresBurstStore(pool)  # type: ignore[arg-type]
        active_staff_store: StaffDashboardStore | None = (
            staff_store if staff_store is not None else (PostgresStaffDashboardStore(pool) if pool is not None else None)
        )

        active_client: WhatsAppClient
        if whatsapp_client is not None:
            active_client = whatsapp_client
        else:
            http_client = httpx.AsyncClient(timeout=15.0)
            active_client = BridgeWhatsAppClient(
                http_client,
                bridge_url=str(resolved_settings.bridge_url),
                shared_secret=resolved_settings.bridge_shared_secret.get_secret_value(),
            )

        active_graph = graph
        active_batch_handler = batch_handler
        if pool is not None and active_graph is None and active_batch_handler is None:
            checkpoint_pool = create_checkpoint_pool(
                resolved_settings.database_url.get_secret_value()
            )
            await checkpoint_pool.open()
            checkpointer = AsyncPostgresSaver(checkpoint_pool)
            await checkpointer.setup()

            model_factory = GeminiModelFactory(
                api_keys=resolved_settings.all_google_api_keys,
                timeout_seconds=30.0,
            )
            llm = OrderDeskLLM(
                model_factory=model_factory,
                model_fast=resolved_settings.model_fast,
                model_main=resolved_settings.model_main,
            )
            graph_store = PostgresGraphDataStore(pool)
            active_graph = build_order_desk_graph(
                GraphDeps(
                    store=graph_store,
                    llm=llm,
                    whatsapp=active_client,
                    settings=resolved_settings,
                    now_fn=now_fn or (lambda: datetime.now(timezone.utc)),
                ),
                checkpointer=checkpointer,
            )
            runner = OrderDeskRunner(
                graph=active_graph,
                graph_store=graph_store,
                burst_store=active_store,
                llm=llm,
                whatsapp=active_client,
            )
            active_batch_handler = runner.handle_batch

        processor = BurstProcessor(
            store=active_store,
            whatsapp_client=active_client,
            burst_wait_seconds=resolved_settings.burst_wait_seconds,
            staff_followup_text=followup_text,
            batch_handler=active_batch_handler,
        )

        app.state.settings = resolved_settings
        app.state.bridge_shared_secret = (
            resolved_settings.bridge_shared_secret.get_secret_value()
        )
        app.state.webhook_repo = active_repo
        app.state.burst_store = active_store
        app.state.staff_store = active_staff_store
        app.state.whatsapp_client = active_client
        app.state.burst_processor = processor
        app.state.graph = active_graph
        app.state.bridge_health_fn = bridge_health_fn
        app.state.now_fn = now_fn

        await processor.recover_unprocessed_messages()
        try:
            yield
        finally:
            await processor.flush_all()
            if http_client is not None:
                await http_client.aclose()
            if checkpoint_pool is not None:
                await checkpoint_pool.close()
            if pool is not None:
                await pool.close()

    app = FastAPI(title="WhatsApp Order Desk", lifespan=lifespan)
    app.mount("/staff/static", StaticFiles(directory=str(_STAFF_STATIC_DIR)), name="staff_static")
    app.include_router(webhook_router)
    app.include_router(staff_router)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app
