from typing import Any, Protocol

from fastapi import APIRouter, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app.schemas import InboundMessage
from app.whatsapp.auth import is_direct_chat_jid, verify_bridge_secret
from app.whatsapp.burst import BurstProcessor

router = APIRouter()


class WebhookRepository(Protocol):
    async def lookup_shop_id(self, phone: str) -> str | None: ...

    async def persist_inbound(
        self,
        message: InboundMessage,
        *,
        shop_id: str | None,
    ) -> tuple[dict[str, Any], bool]: ...


@router.post("/webhook")
async def receive_webhook(
    request: Request,
    x_bridge_secret: str | None = Header(default=None, alias="X-Bridge-Secret"),
) -> JSONResponse:
    expected_secret: str = request.app.state.bridge_shared_secret
    if not verify_bridge_secret(x_bridge_secret, expected_secret):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid bridge secret",
        )

    try:
        raw_payload = await request.json()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="invalid JSON payload",
        ) from exc

    if isinstance(raw_payload, dict):
        chat_id = raw_payload.get("chat_id")
        if isinstance(chat_id, str) and not is_direct_chat_jid(chat_id):
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={"status": "ignored", "reason": "non_direct_chat"},
            )

    try:
        message = InboundMessage.model_validate(raw_payload)
    except ValidationError as exc:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"detail": exc.errors()},
        )

    repo: WebhookRepository = request.app.state.webhook_repo
    processor: BurstProcessor = request.app.state.burst_processor

    shop_id = await repo.lookup_shop_id(message.phone)
    _, inserted = await repo.persist_inbound(message, shop_id=shop_id)
    if not inserted:
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"status": "duplicate", "message_id": message.message_id},
        )

    if message.media_base64 is not None:
        processor.cache_media(message.message_id, message.media_base64)
    processor.schedule(message.phone, shop_id=shop_id)

    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content={"status": "accepted", "message_id": message.message_id},
    )
