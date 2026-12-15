"""KnowMart application queue. Old attachment links cannot confer authority."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.qualifications import WorkCommand, WorkRef
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    UnauthorizedError,
)
from app.domain.security import Principal
from app.infrastructure.repositories.qualification_work import (
    LEAD,
    REVIEWER,
    QualificationWork,
    Scope,
)
from app.infrastructure.security.staff import live_staff, selected_staff
from app.infrastructure.storage.postgres import get_db_session
from app.infrastructure.storage.redis import get_redis
from app.interfaces.http.middleware.auth import (
    admin_auth_service,
    require_knowmart_admin,
)
from core.config import get_settings

router = APIRouter(
    prefix="/admin/v1/knowmart/market/qualifications",
    tags=["Qualification assignments"],
)
PrincipalArg = Annotated[Principal, Depends(require_knowmart_admin)]
Database = Annotated[AsyncSession, Depends(get_db_session)]
PRESENCE = "knowmart:qualification:online:"


async def receiver(actor: UUID):
    sid = await get_redis().client.get(PRESENCE + str(actor))
    session = await admin_auth_service.get_browser_session(sid) if sid else None
    if not session or session.principal.actor_id != actor:
        raise ForbiddenError()
    roles = await live_staff(
        session, get_settings(), authority=admin_auth_service, session_id=sid
    )
    person = selected_staff(session, roles).principal
    if person.roles != (REVIEWER,):
        raise ForbiddenError()
    return person


@router.get("")
async def qualification_queue(
    request: Request,
    response: Response,
    operator: PrincipalArg,
    db: Database,
    view: Scope = "mine",
    page: int = Query(default=1, ge=1, le=100000),
    limit: int = Query(default=15, ge=1, le=50),
    soon: bool = False,
):
    response.headers["Cache-Control"] = "private, no-store"
    sid = request.cookies.get(
        get_settings().browser_profile("admin").session_cookie_name
    )
    if not sid:
        raise UnauthorizedError()
    desk = QualificationWork(db, operator)
    if operator.roles == (REVIEWER,):
        await get_redis().client.set(PRESENCE + str(operator.actor_id), sid, ex=90)
    async with db.begin():
        return await desk.queue(view, page=page, limit=limit, soon=soon)


@router.get("/{work_id}")
async def inspect_qualification(
    work_id: UUID,
    revision: Annotated[int, Query(ge=1)],
    generation: Annotated[int, Query(ge=1)],
    response: Response,
    operator: PrincipalArg,
    db: Database,
):
    response.headers["Cache-Control"] = "private, no-store"
    desk = QualificationWork(db, operator)
    async with db.begin():
        detail = await desk.inspect(
            work_id, WorkRef(revision=revision, generation=generation)
        )
    if operator.roles == (LEAD,):
        people = []
        async for key in get_redis().client.scan_iter(match=PRESENCE + "*", count=40):
            actor = UUID(key.removeprefix(PRESENCE))
            if actor == operator.actor_id:
                continue
            try:
                person = await receiver(actor)
            except (ForbiddenError, UnauthorizedError):
                continue
            async with db.begin():
                if await desk.can_receive(work_id, detail["revision"], person):
                    people.append(
                        dict(id=actor, name=person.display_name or str(actor))
                    )
        detail["people"] = people
    return detail


@router.get("/{work_id}/documents/{document}")
async def qualification_document(
    work_id: UUID,
    document: UUID,
    revision: Annotated[int, Query(ge=1)],
    generation: Annotated[int, Query(ge=1)],
    operator: PrincipalArg,
    db: Database,
):
    async with db.begin():
        found = await QualificationWork(db, operator).inspect(
            work_id, WorkRef(revision=revision, generation=generation), document
        )
    return Response(
        content=found["content"],
        media_type=found["media_type"],
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": "inline",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


@router.post("/{work_id}")
async def handle_qualification(
    work_id: UUID,
    command: WorkCommand,
    response: Response,
    operator: PrincipalArg,
    db: Database,
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        result = await QualificationWork(db, operator).submit(
            work_id, command, receiver
        )
        await db.commit()
        return result
    except IntegrityError as exc:
        await db.rollback()
        if getattr(exc.orig, "sqlstate", None) == "23505":
            raise AppException("operation_conflict", 409) from None
        raise
