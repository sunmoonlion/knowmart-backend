"""KnowMart only needs an independently checked result for one operation."""

from datetime import UTC, datetime
from functools import lru_cache

from pydantic import ValidationError

from app.application.dto.relationship import ConflictReceipt, MarketCheck
from app.application.errors.exceptions import (
    BadGatewayError,
    ServiceUnavailableError,
)
from app.infrastructure.external.service_client import ServiceClient, service_relation


@lru_cache(maxsize=1)
def _client() -> ServiceClient:
    relation = service_relation("knowservice", "market-conflict")
    if not relation:
        raise ServiceUnavailableError(code="market_check_unconfigured")
    return ServiceClient(relation, timeout=5)


async def verify_relationship(check: MarketCheck) -> ConflictReceipt:
    try:
        status, body = await _client().request(
            "POST",
            "/api/internal/v1/accounts/market-conflict",
            json=check.model_dump(mode="json"),
        )
        receipt = ConflictReceipt.model_validate(body)
    except (ValidationError, BadGatewayError, ServiceUnavailableError):
        raise ServiceUnavailableError(code="conflict_unavailable") from None
    age = (datetime.now(UTC) - receipt.checked_at).total_seconds()
    if (
        status != 200
        or not receipt.covers(check.source, check.issue)
        or not -5 <= age <= 30
        or (receipt.result != "unknown" and receipt.revision == 0)
    ):
        raise ServiceUnavailableError(code="conflict_unavailable")
    return receipt
