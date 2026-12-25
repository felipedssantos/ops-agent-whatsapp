from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class DecisionOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    intent: str = Field(..., min_length=1, max_length=64)
    action: Literal["REPLY", "ASK_INFO", "HANDOFF"]
    confidence: float = Field(..., ge=0.0, le=1.0)
    reply_text: str = Field(..., min_length=1)
    policy_ref: str | None = None
    handoff_reason: str | None = None
