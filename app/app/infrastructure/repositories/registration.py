"""Atomic account-to-shop registration. Never change an existing shop on replay."""

import hashlib
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.registration import Registration
from app.application.errors.exceptions import ConcurrencyConflictError
from app.domain.market import default_shop_name
from app.infrastructure.repositories.market import SqlMarketRepository


async def register_shop(session: AsyncSession, event: Registration) -> UUID:
    digest = hashlib.sha256(event.model_dump_json().encode()).hexdigest()
    repo = SqlMarketRepository(session)
    async with repo.transaction():
        # The owner uniqueness constraint serializes concurrent first deliveries.
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:s,0))"),
            {"s": event.subject},
        )
        previous = await session.scalar(
            text("""
                SELECT EXISTS(SELECT 1 FROM auth_user WHERE subject=:s
                  AND (NOT active OR surface IS DISTINCT FROM 'web'
                       OR organization IS DISTINCT FROM :organization
                       OR issuer IS DISTINCT FROM :issuer))
            """),
            {
                "s": event.subject,
                "organization": event.organization,
                "issuer": event.issuer,
            },
        )
        shop = await repo.add_shop(
            event.subject, default_shop_name(event.nickname), event.issuer
        )
        if shop["registration_issuer"] != event.issuer or previous:
            raise ConcurrencyConflictError(
                "Unverified existing owner", code="registration_conflict"
            )
        params = dict(
            event_id=event.event_id,
            account_id=event.account_id,
            issuer=event.issuer,
            organization=event.organization,
            subject=event.subject,
            shop_id=shop["id"],
            fingerprint=digest,
        )
        await session.execute(
            text("""
            INSERT INTO shop_registration
              (event_id,account_id,issuer,organization,subject,shop_id,fingerprint)
            VALUES (:event_id,:account_id,:issuer,:organization,
                    :subject,:shop_id,:fingerprint)
            ON CONFLICT DO NOTHING
        """),
            params,
        )
        stored = await session.scalar(
            text("""
            SELECT shop_id FROM shop_registration
            WHERE event_id=:event_id AND fingerprint=:fingerprint AND shop_id=:shop_id
        """),
            params,
        )
        if stored is None:
            raise ConcurrencyConflictError(
                "Registration binding conflict", code="registration_conflict"
            )
        return UUID(str(stored))
