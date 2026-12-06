"""Add variant_of_listing_id and co-listing constraints to formal_method_listing."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261202_0026"
down_revision = "20261128_0025"
branch_labels = None
depends_on = None
table = "formal_method_listing"


def upgrade() -> None:
    op.add_column(
        table,
        sa.Column(
            "variant_of_listing_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
    )
    op.create_foreign_key(
        "fk_formal_listing_variant_parent",
        table,
        table,
        ["variant_of_listing_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(
        "ix_formal_listing_variant_parent",
        table,
        ["variant_of_listing_id"],
    )
    op.create_check_constraint(
        "ck_formal_variant_listing",
        table,
        "variant_of_listing_id IS NULL OR ("
        "method_kind = 'expert' "
        "AND incubation_scope = 'none' "
        "AND price IS NULL "
        "AND variant_of_listing_id <> id"
        ")",
    )
    op.execute(
        """
        CREATE FUNCTION check_formal_variant_parent() RETURNS trigger AS $$
        DECLARE
            parent_row formal_method_listing%ROWTYPE;
        BEGIN
            IF NEW.variant_of_listing_id IS NULL THEN
                RETURN NEW;
            END IF;
            SELECT * INTO parent_row
            FROM formal_method_listing
            WHERE id = NEW.variant_of_listing_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'variant parent listing not found: %', NEW.variant_of_listing_id;
            END IF;
            IF parent_row.variant_of_listing_id IS NOT NULL THEN
                RAISE EXCEPTION 'nested formal variant listing is forbidden';
            END IF;
            IF parent_row.method_kind IS DISTINCT FROM 'tool' THEN
                RAISE EXCEPTION 'formal variant parent must be a tool listing';
            END IF;
            IF NEW.owner_subject IS DISTINCT FROM parent_row.owner_subject
               OR NEW.scope IS DISTINCT FROM parent_row.scope
               OR NEW.category IS DISTINCT FROM parent_row.category
               OR NEW.publisher_id IS DISTINCT FROM parent_row.publisher_id THEN
                RAISE EXCEPTION 'formal variant listing must match parent owner, scope, category, and publisher';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_formal_variant_parent
        BEFORE INSERT OR UPDATE ON formal_method_listing
        FOR EACH ROW
        WHEN (NEW.variant_of_listing_id IS NOT NULL)
        EXECUTE FUNCTION check_formal_variant_parent();
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS trg_formal_variant_parent ON formal_method_listing"
    )
    op.execute("DROP FUNCTION IF EXISTS check_formal_variant_parent()")
    op.execute(
        "DELETE FROM formal_method_listing WHERE variant_of_listing_id IS NOT NULL"
    )
    op.drop_constraint("ck_formal_variant_listing", table, type_="check")
    op.drop_index("ix_formal_listing_variant_parent", table_name=table)
    op.drop_constraint(
        "fk_formal_listing_variant_parent", table, type_="foreignkey"
    )
    op.drop_column(table, "variant_of_listing_id")
