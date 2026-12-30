# Generated from knowbase-app/contracts/method-holdings/v1. Change the provider.
import asyncio
import hashlib
import json
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.application.errors.exceptions import BadGatewayError, ServiceUnavailableError
from app.infrastructure.external.service_client import ServiceClient, service_relation

Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
Subject = Annotated[str, Field(min_length=1, max_length=512, pattern=r"^\S+$")]
Description = Annotated[str, Field(pattern=r"\S", max_length=20000)]
Kind = Literal["tool", "expert"]
Source = Literal["author", "market"]


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Reference(Closed):
    method_id: UUID
    version: int = Field(strict=True, ge=1, le=2147483647)
    digest: Digest
    kind: Kind


class DescriptionFields(Closed):
    title: Description
    purpose: Description
    inputs: list[Description] = Field(max_length=100)
    outputs: list[Description] = Field(max_length=100)
    conditions: list[Description] = Field(max_length=60)


class HoldingNotice(Reference, DescriptionFields):
    operation: UUID
    subject: Subject
    author: Subject
    proof: Digest
    issued_at: AwareDatetime


class HoldingReceipt(Reference):
    operation: UUID
    holding_id: UUID
    origin_id: UUID
    proof: Digest
    payload_sha256: Digest
    conflict: bool = Field(strict=True)


def fingerprint(document: object) -> str:
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


class MissingReceipt(ValueError):
    pass


async def handoff(n: HoldingNotice, *, record_new: bool = False) -> HoldingReceipt:
    relation = service_relation("knowbase", "user-data-purchase")
    if relation is None:
        raise ServiceUnavailableError("Missing service relation")
    client = ServiceClient(relation, timeout=5)
    path = "/api/internal/v1/method-holdings/market"
    doc = n.model_dump(mode="json")
    async with asyncio.timeout(12):
        status, body = await client.request(
            "GET", f"{path}/{n.operation}", accept=(404,)
        )
        if (
            status == 404
            and isinstance(body, dict)
            and body.get("code") == "holding_receipt_missing"
        ):
            if not record_new:
                raise MissingReceipt
            status, body = await client.request("POST", path, json=doc)
        if status != 200:
            raise ValueError("No confirmed receipt")
        receipt = HoldingReceipt.model_validate(body)
        if (
            receipt.conflict
            or receipt.payload_sha256 != fingerprint(doc)
            or receipt.method_id != n.method_id
            or receipt.version != n.version
            or receipt.digest != n.digest
            or receipt.kind != n.kind
            or receipt.proof != n.proof
            or receipt.operation != n.operation
        ):
            raise ValueError("Inconsistent holding receipt")
        return receipt


async def report(n: HoldingNotice, *, record_new: bool) -> None:
    print("交接号", n.operation, flush=True)
    try:
        receipt = await handoff(n, record_new=record_new)
    except MissingReceipt:
        raise SystemExit("查无原回执。若曾发起交接，继续核查，勿重发。") from None
    except BadGatewayError:
        raise SystemExit("请求被拒，请核对权限和原版记录。") from None
    except TimeoutError:
        raise SystemExit("核对超时，请只查原回执。") from None
    except ServiceUnavailableError:
        raise SystemExit("交接服务不可用，恢复后只查原回执。") from None
    except ValueError:
        raise SystemExit("回执内容无法核实，请按交接号查证。") from None
    print("持有记录", receipt.holding_id, "来源记录", receipt.origin_id)
