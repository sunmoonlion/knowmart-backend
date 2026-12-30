"""Only public-card fields may cross into the market. Never forward raw replies."""

from typing import TypeVar
from urllib.parse import urlencode
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.application.errors.exceptions import AppException, BadGatewayError
from app.infrastructure.external.knowbase_user_data import (
    KnowbaseLibrary,
    KnowbaseRefused,
)


class SaveOriginal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: UUID
    material_id: UUID
    version_no: int = Field(strict=True, ge=1, le=2147483647)
    revision: int = Field(strict=True, ge=0, le=2147483646)


class Receipt(SaveOriginal):
    model_config = ConfigDict(extra="ignore")
    saved: StrictBool


class Original(BaseModel):
    material_id: UUID
    version_no: int = Field(strict=True, ge=1)
    name: str = Field(min_length=1, max_length=200)
    channel: str
    revision: int = Field(strict=True, ge=0)
    saved: StrictBool


class Cards(BaseModel):
    items: list[Original] = Field(max_length=20)
    more: StrictBool


Reply = TypeVar("Reply", Cards, Receipt)


class PublicOriginals(KnowbaseLibrary):
    async def _request(
        self,
        token: str,
        path: str,
        model: type[Reply],
        body: SaveOriginal | None = None,
    ) -> Reply:
        try:
            raw = await self._send(
                "POST" if body else "GET",
                path,
                token,
                json=body.model_dump(mode="json") if body else None,
            )
            return model.model_validate(raw)
        except KnowbaseRefused as exc:
            if exc.status not in (400, 401, 403, 404, 409, 422):
                raise BadGatewayError() from None
            raise AppException(
                status_code=exc.status, code="original_refused"
            ) from None
        except ValueError:
            raise BadGatewayError() from None

    async def browse(self, token: str, q: str, page: int) -> Cards:
        return await self._request(
            token, "/public-cards?" + urlencode({"page": page, "q": q}), Cards
        )

    async def save(self, token: str, req: SaveOriginal) -> Receipt:
        receipt = await self._request(token, "/favorites", Receipt, req)
        if not receipt.saved or receipt.model_dump(
            exclude={"saved"}
        ) != req.model_dump() | {"revision": req.revision + 1}:
            raise BadGatewayError()
        return receipt

    async def lookup(self, token: str, operation: UUID) -> Receipt:
        receipt = await self._request(token, f"/favorites/{operation}", Receipt)
        if receipt.operation != operation or not receipt.saved:
            raise BadGatewayError()
        return receipt
