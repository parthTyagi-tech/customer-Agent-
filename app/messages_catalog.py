import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class PromptTemplates(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    analyze_inbound_system: str = Field(min_length=1)
    interpret_confirmation_system: str = Field(min_length=1)
    answer_question_system: str = Field(min_length=1)


class ReplyTemplates(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    staff_followup: str = Field(min_length=1)
    order_confirmation_header: str = Field(min_length=1)
    order_confirmation_body: str = Field(min_length=1)
    order_confirmation_footer: str = Field(min_length=1)
    order_confirmation_line: str = Field(min_length=1)
    order_confirmed: str = Field(min_length=1)
    order_cancelled: str = Field(min_length=1)


class MessagesCatalog(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    prompts: PromptTemplates
    replies: ReplyTemplates


def load_messages_catalog(path: Path) -> MessagesCatalog:
    """Load and validate externalized prompts and reply copy."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    return MessagesCatalog.model_validate(raw)
