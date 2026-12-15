"""Only the KnowService registration dispatcher can deliver confirmed accounts."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.registration import Registration
from app.application.errors.exceptions import ForbiddenError
from app.domain.security import Principal
from app.infrastructure.repositories.registration import register_shop
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.http.internal.host_guard import internal_host_only
from app.interfaces.http.middleware.auth import require_internal_scopes
from core.config import get_settings

router = APIRouter(
    dependencies=[Depends(internal_host_only)], prefix="/internal/v1/market"
)
sender = require_internal_scopes("knowmart:register-shop")


@router.post("/registrations")
async def register(
    event: Registration,
    response: Response,
    caller: Annotated[Principal, Depends(sender)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, UUID]:
    if (
        caller.issuer != event.issuer
        or event.organization not in get_settings().allowed_organizations("web")
    ):
        raise ForbiddenError(code="untrusted_registration")
    response.headers["Cache-Control"] = "no-store"
    return {"event_id": event.event_id, "shop_id": await register_shop(session, event)}
