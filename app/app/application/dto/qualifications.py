"""Each command names the same application version and assignment as the page."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class WorkRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generation: int = Field(ge=1, strict=True)
    revision: int = Field(ge=1, strict=True)


class WorkCommand(WorkRef):
    operation: UUID
    action: Literal["claim", "handover", "approve", "reject", "revoke"]
    note: str = Field(default="", max_length=2000)
    recipient: UUID | None = None

    @model_validator(mode="after")
    def validate_parameters(self):
        if (self.action == "handover") != (self.recipient is not None):
            raise ValueError("Only handover requires a recipient")
        if self.action in ("reject", "revoke", "handover") and not self.note.strip():
            raise ValueError("Reason required")
        if self.action == "claim" and self.note:
            raise ValueError("Claim accepts no comments")
        return self
