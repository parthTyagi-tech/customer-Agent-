from typing import Any, Protocol

import httpx

from app.whatsapp.auth import is_direct_chat_jid


class WhatsAppClient(Protocol):
    """Single outbound WhatsApp interface (plain text replies only)."""

    async def send_text(self, chat_id: str, text: str) -> str | None:
        """Send a plain text message to a direct chat and return provider message_id."""


class BridgeWhatsAppClient:
    """HTTP client calling the local Node.js Baileys bridge POST /send and GET /health."""

    def __init__(
        self,
        http_client: httpx.AsyncClient,
        *,
        bridge_url: str,
        shared_secret: str,
    ) -> None:
        self._http_client = http_client
        self._bridge_url = bridge_url.rstrip("/")
        self._shared_secret = shared_secret

    async def send_text(self, chat_id: str, text: str) -> str | None:
        cleaned_chat = chat_id.strip()
        cleaned_text = text.strip()
        if not cleaned_chat or not cleaned_text:
            raise ValueError("chat_id and text must be non-empty")
        if not is_direct_chat_jid(cleaned_chat):
            raise ValueError("outbound WhatsApp replies are restricted to direct chats")

        response = await self._http_client.post(
            f"{self._bridge_url}/send",
            headers={"X-Bridge-Secret": self._shared_secret},
            json={"chat_id": cleaned_chat, "text": cleaned_text},
        )
        response.raise_for_status()
        data = response.json()
        message_id = data.get("message_id")
        return str(message_id) if message_id is not None else None

    async def get_health(self) -> dict[str, Any]:
        """Return live bridge connection state without failing silently."""
        try:
            response = await self._http_client.get(
                f"{self._bridge_url}/health",
                timeout=3.0,
            )
            response.raise_for_status()
            data = response.json()
            connection = str(data.get("connection", "unknown"))
            return {
                "connected": bool(data.get("connected", False)),
                "connection": connection,
                "error": None,
            }
        except Exception as exc:  # noqa: BLE001 — surface disconnect clearly in dashboard
            return {
                "connected": False,
                "connection": "unreachable",
                "error": str(exc),
            }
