from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class Registration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["knowservice.account.registered.v1"]
    event_id: UUID
    account_id: UUID
    issuer: str = Field(min_length=1, max_length=2048)
    organization: str = Field(min_length=1, max_length=255)
    subject: str = Field(pattern=r"^\S+$", max_length=512)
    nickname: str | None = Field(max_length=256)
