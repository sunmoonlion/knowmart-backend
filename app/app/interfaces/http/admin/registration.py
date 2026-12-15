"""The governance desk can check a registration receipt, never create a shop."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.security import Principal
from app.infrastructure.repositories.registration import inspect_registration
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.http.middleware.auth import require_knowmart_admin

router = APIRouter(prefix="/admin/v1/knowmart/market", tags=["Registration receipts"])


class RegistrationLookup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: UUID


@router.post("/registration-checks")
async def verify_shop_registration(
    body: RegistrationLookup,
    response: Response,
    operator: Annotated[Principal, Depends(require_knowmart_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
):
    response.headers["Cache-Control"] = "private, no-store"
    return await inspect_registration(db, operator, body.event_id)
