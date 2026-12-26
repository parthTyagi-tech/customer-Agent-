import hmac

_NON_DIRECT_SUFFIXES = (
    "@g.us",
    "@broadcast",
    "@newsletter",
    "@c.us",
)


def verify_bridge_secret(provided: str | None, expected: str) -> bool:
    """Constant-time verification of the shared secret header from wa-bridge."""
    if not provided or not expected:
        return False
    return hmac.compare_digest(
        provided.encode("utf-8"),
        expected.encode("utf-8"),
    )


def is_direct_chat_jid(chat_id: str | None) -> bool:
    """Return True only for direct WhatsApp chats (drops groups, status, broadcasts, channels)."""
    if not chat_id:
        return False
    cleaned = chat_id.strip().lower()
    if not cleaned:
        return False
    if cleaned == "status@broadcast":
        return False
    if any(cleaned.endswith(suffix) for suffix in _NON_DIRECT_SUFFIXES):
        return False
    return True
