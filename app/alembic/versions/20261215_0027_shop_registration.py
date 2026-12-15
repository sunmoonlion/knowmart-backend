"""Keep registration receipts separate from mutable shop details."""

from alembic import op

revision = "20261215_0027"
down_revision = "20261202_0026"


def upgrade() -> None:
    op.execute("ALTER TABLE shop ADD COLUMN registration_issuer text")
    op.execute("""
        UPDATE shop SET registration_issuer = u.issuer
        FROM auth_user u WHERE u.subject=shop.owner_subject AND btrim(u.issuer)<>''
    """)
    op.execute("""
        CREATE TABLE shop_registration (
          event_id uuid PRIMARY KEY, account_id uuid UNIQUE NOT NULL,
          shop_id uuid UNIQUE NOT NULL REFERENCES shop(id),
          issuer text NOT NULL, organization text NOT NULL,
          subject varchar(512) UNIQUE NOT NULL,
          fingerprint varchar(64) NOT NULL,
          received_at timestamptz NOT NULL DEFAULT now()
        )
    """)


def downgrade() -> None:
    import sqlalchemy as sa

    op.execute("LOCK TABLE shop_registration IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM shop_registration)")):
        raise RuntimeError("Restore registration receipts with shops")
    op.drop_table("shop_registration")
    op.drop_column("shop", "registration_issuer")
