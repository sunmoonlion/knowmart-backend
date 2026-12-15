"""Local users in PostgreSQL."""

from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy import text

from app.application.errors.exceptions import ForbiddenError
from app.infrastructure.storage.postgres import get_postgres

UPSERT_USER = text(
    """
    INSERT INTO auth_user (
        id, issuer, subject, username, email, display_name, roles, scopes
    )
    VALUES (
        :id, :issuer, :subject, :username, :email, :display_name,
        CAST(:roles AS jsonb), CAST(:scopes AS jsonb)
    )
    ON CONFLICT (subject) DO UPDATE SET
        username = EXCLUDED.username,
        email = EXCLUDED.email,
        display_name = EXCLUDED.display_name,
        roles = EXCLUDED.roles,
        scopes = EXCLUDED.scopes,
        updated_at = NOW()
    WHERE auth_user.issuer=EXCLUDED.issuer
    RETURNING id, email, display_name, roles, scopes
    """
)


class SqlUserDirectory:
    """Looks the pool up on every call: it is built before PostgreSQL is initialized."""

    async def upsert(
        self,
        *,
        issuer: str,
        subject: str,
        username: str,
        email: str | None,
        display_name: str | None,
        roles: list[str],
        scopes: list[str],
    ) -> dict[str, Any]:
        async with get_postgres().session_factory() as session:
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:s,0))"),
                {"s": subject},
            )
            if await session.scalar(
                text("""
                SELECT EXISTS (SELECT 1 FROM shop WHERE owner_subject=:s
                AND registration_issuer IS DISTINCT FROM :issuer)
            """),
                {"s": subject, "issuer": issuer},
            ):
                raise ForbiddenError(code="binding_unavailable")
            result = await session.execute(
                UPSERT_USER,
                {
                    "id": uuid.uuid4(),
                    "issuer": issuer,
                    "subject": subject,
                    "username": username,
                    "email": email,
                    "display_name": display_name,
                    "roles": json.dumps(roles, separators=(",", ":")),
                    "scopes": json.dumps(scopes, separators=(",", ":")),
                },
            )
            row = result.mappings().one_or_none()
            if row is None:
                raise ForbiddenError(code="binding_unavailable")
            await session.commit()
        return dict(row)
