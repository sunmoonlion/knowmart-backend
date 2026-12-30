"""Personal actions on publicly sourced originals are separate from offers."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from app.infrastructure.external.public_originals import PublicOriginals, SaveOriginal
from app.interfaces.endpoints.market_routes import ok
from app.interfaces.http.middleware.auth import get_web_knowbase_token

router = APIRouter(prefix="/web/v1/knowmart/market", tags=["Market"])
Token = Annotated[str, Depends(get_web_knowbase_token)]


def _provider() -> PublicOriginals:
    return PublicOriginals()


Provider = Annotated[PublicOriginals, Depends(_provider)]


@router.get("/originals")
async def browse(
    token: Token,
    kb: Provider,
    q: Annotated[str, Query(max_length=100)] = "",
    page: Annotated[int, Query(ge=1, le=1000000)] = 1,
) -> JSONResponse:
    return ok((await kb.browse(token, q, page)).model_dump(mode="json"))


@router.post("/favorites")
async def save(token: Token, kb: Provider, req: SaveOriginal) -> JSONResponse:
    return ok((await kb.save(token, req)).model_dump(mode="json"))


@router.get("/favorites/{operation}")
async def lookup(token: Token, kb: Provider, operation: UUID) -> JSONResponse:
    return ok((await kb.lookup(token, operation)).model_dump(mode="json"))
