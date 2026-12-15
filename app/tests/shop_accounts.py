"""Explicit registrations for market scenarios with established customers."""

import uuid

from app.application.dto.registration import Registration
from app.infrastructure.repositories.registration import register_shop


def registration(subject: str, nickname: str | None = None) -> Registration:
    return Registration(
        kind="knowservice.account.registered.v1",
        event_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        issuer="https://identity.example.test",
        organization="customers",
        subject=subject,
        nickname=nickname,
    )


async def register_customers(db):
    from tests.test_market_db import BUYER, OTHER, SELLER

    async with db() as session:
        for subject in (SELLER, OTHER, BUYER):
            await register_shop(
                session, registration(subject, "张三" if subject == SELLER else None)
            )
