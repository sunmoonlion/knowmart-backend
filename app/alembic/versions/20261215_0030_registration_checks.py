"""Keep rejected deliveries and receipt lookups separate from shops."""

import sqlalchemy as sa

from alembic import op

revision = "20261215_0030"
down_revision = "20261215_0029"


def upgrade():
    op.execute("""
        CREATE TABLE registration_dispute (
          event_id uuid NOT NULL, fingerprint char(64) NOT NULL,
          observed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          PRIMARY KEY(event_id, fingerprint)
        )
    """)
    op.execute("""
        CREATE TABLE registration_lookup (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          event_id uuid NOT NULL, actor uuid NOT NULL REFERENCES auth_user(id),
          duty text NOT NULL CHECK(duty='knowmart.governance'),
          outcome text NOT NULL CHECK(outcome IN ('verified','missing','conflict')),
          checked_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)


def downgrade():
    op.execute(
        "LOCK TABLE registration_dispute,registration_lookup IN ACCESS EXCLUSIVE MODE"
    )
    if op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS(SELECT FROM registration_dispute)
            OR EXISTS(SELECT FROM registration_lookup)
    """)
    ):
        raise RuntimeError("Retain the lookup trail and unresolved deliveries")
    op.drop_table("registration_lookup")
    op.drop_table("registration_dispute")
