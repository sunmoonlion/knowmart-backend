"""Atomic account-to-shop registration. Never change an existing shop on replay."""

import hashlib
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.registration import Registration
from app.application.errors.exceptions import ConcurrencyConflictError, ForbiddenError
from app.domain.market import default_shop_name
from app.domain.security import Principal
from app.infrastructure.repositories.market import SqlMarketRepository


async def register_shop(session: AsyncSession, event: Registration) -> UUID:
    digest = hashlib.sha256(event.model_dump_json().encode()).hexdigest()
    try:
        return await _deliver(session, event, digest)
    except ConcurrencyConflictError:
        # The creation attempt has rolled back. Never overwrite the original
        # receipt, even if the same registration number arrives with new data.
        async with session.begin():
            await session.execute(
                text("""
              INSERT INTO registration_dispute(event_id,fingerprint)
              VALUES (:event,:digest) ON CONFLICT DO NOTHING
            """),
                dict(event=event.event_id, digest=digest),
            )
        raise


async def _deliver(session: AsyncSession, event: Registration, digest: str) -> UUID:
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


async def inspect_registration(
    session: AsyncSession, operator: Principal, event_id: UUID
):
    """One exact reference only. Never return account fields or reissue a shop."""
    if not (
        operator.app == "knowmart"
        and operator.surface == "admin"
        and operator.roles == ("knowmart.governance",)
        and operator.actor_id
        and operator.session_epoch
    ):
        raise ForbiddenError()
    async with session.begin():
        row = (
            await session.execute(
                text("""
            WITH checked AS (
               SELECT CASE
                 WHEN EXISTS(SELECT FROM registration_dispute WHERE event_id=:event)
                   THEN 'conflict'
                 WHEN NOT EXISTS (SELECT FROM shop_registration WHERE event_id=:event)
                   THEN 'missing'
                 WHEN EXISTS(
                   SELECT FROM shop_registration r JOIN shop s ON s.id=r.shop_id
                    AND s.owner_subject=r.subject AND s.registration_issuer=r.issuer
                   WHERE r.event_id=:event
                 ) THEN 'verified'
                 ELSE 'conflict' END AS outcome
            )
            INSERT INTO registration_lookup(event_id,actor,duty,outcome)
            SELECT :event,u.id,'knowmart.governance',c.outcome
            FROM auth_user u CROSS JOIN checked c
            WHERE u.id=:actor AND u.active AND u.surface='admin'
              AND u.organization='sunmoon-staff' AND u.session_epoch=:epoch
              AND u.subject=:subject AND u.issuer=:issuer
            RETURNING id,outcome,checked_at
        """),
                dict(
                    event=event_id,
                    actor=operator.actor_id,
                    epoch=operator.session_epoch,
                    issuer=operator.issuer,
                    subject=operator.subject,
                ),
            )
        ).one_or_none()
        if not row:
            raise ForbiddenError()
        return dict(check_id=row.id, outcome=row.outcome, checked_at=row.checked_at)
