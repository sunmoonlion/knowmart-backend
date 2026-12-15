"""Bind market reviewers to a single publisher submission or license."""

import sqlalchemy as sa

from alembic import op

revision = "20261215_0029"
down_revision = "20261215_0028"


def upgrade():
    op.execute("""
        CREATE TABLE qualification_work (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          publisher uuid NOT NULL,
          kind text NOT NULL CHECK(kind IN ('publisher','license')),
          target uuid NOT NULL,
          stage text NOT NULL
            CHECK(stage IN ('pending','approved','rejected','revoked')),
          generation bigint NOT NULL DEFAULT 1 CHECK(generation>0),
          revision bigint NOT NULL DEFAULT 1 CHECK(revision>0),
          received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          due_at timestamptz,
          assignee uuid REFERENCES auth_user(id),
          assigned_epoch bigint,
          assignment_until timestamptz,
          UNIQUE(kind,target),
          CHECK((assignee IS NULL)=(assigned_epoch IS NULL)
            AND (assignee IS NULL)=(assignment_until IS NULL)),
          CHECK(kind='license' OR publisher=target)
        )
    """)
    op.execute("""
        CREATE INDEX qualification_owner ON qualification_work
          (stage,assignee,due_at,received_at,id)
    """)
    op.execute("""
        CREATE TABLE qualification_action (
          operation uuid PRIMARY KEY, work uuid NOT NULL REFERENCES qualification_work,
          actor uuid REFERENCES auth_user(id), role text NOT NULL,
          previous_actor uuid REFERENCES auth_user(id),
          recipient uuid REFERENCES auth_user(id),
          generation bigint NOT NULL, revision bigint NOT NULL,
          action text NOT NULL, reason text NOT NULL DEFAULT '',
          check_id uuid, pair_revision bigint, digest char(64) NOT NULL,
          result text NOT NULL, at timestamptz NOT NULL DEFAULT clock_timestamp(),
          notified_at timestamptz,
          UNIQUE(work, revision)
        )
    """)
    op.execute("""
        CREATE TABLE qualification_inspection (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          work uuid NOT NULL REFERENCES qualification_work,
          actor uuid NOT NULL REFERENCES auth_user(id),
          revision bigint NOT NULL, generation bigint NOT NULL, document uuid,
          check_id uuid NOT NULL, pair_revision bigint NOT NULL,
          at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    # The source transaction and its assignment move together. A changed
    # submission invalidates the old holder even if its status stays pending.
    op.execute("""
      CREATE FUNCTION sync_qualification_work() RETURNS trigger
      LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
      DECLARE owner_id uuid;
      BEGIN
        IF TG_TABLE_NAME='publisher_document' THEN
          UPDATE qualification_work SET revision=revision+1, generation=generation+1,
            assignee=NULL,assigned_epoch=NULL,assignment_until=NULL
          WHERE publisher=NEW.publisher_id AND kind='publisher' AND stage='pending'
            AND NEW.kind <> 'license';
          RETURN NEW;
        END IF;
        IF TG_TABLE_NAME='publisher' THEN owner_id:=NEW.id;
        ELSE owner_id:=NEW.publisher_id; END IF;
        INSERT INTO qualification_work(publisher,kind,target,stage)
          VALUES(owner_id,TG_ARGV[0],NEW.id,NEW.review_status)
        ON CONFLICT (kind,target) DO UPDATE SET
          stage=EXCLUDED.stage,revision=qualification_work.revision+1,
          generation=qualification_work.generation+(EXCLUDED.stage='pending')::int,
          received_at=CASE WHEN EXCLUDED.stage='pending' THEN clock_timestamp()
                           ELSE qualification_work.received_at END,
          assignee=NULL,assigned_epoch=NULL,assignment_until=NULL;
        RETURN NEW;
      END $$
    """)
    for table, columns, kind in (
        (
            "publisher",
            "review_status,kind,name,real_name,id_number_hash,credit_code,legal_person,contact_name,owner_subject",
            "publisher",
        ),
        (
            "publisher_license",
            "review_status,license_name,license_no,category,valid_until,document_id",
            "license",
        ),
    ):
        op.execute(f"""
            CREATE TRIGGER sync_work AFTER INSERT OR UPDATE OF {columns}
            ON {table} FOR EACH ROW EXECUTE FUNCTION sync_qualification_work('{kind}')
        """)
    op.execute("""
        CREATE TRIGGER sync_work AFTER INSERT ON publisher_document
          FOR EACH ROW EXECUTE FUNCTION sync_qualification_work()
    """)
    op.execute("""
        INSERT INTO qualification_work(publisher,kind,target,stage,received_at)
        SELECT id,'publisher',id,review_status,updated_at FROM publisher
        UNION ALL
        SELECT publisher_id,'license',id,review_status,created_at FROM publisher_license
    """)


def downgrade():
    op.execute(
        "LOCK TABLE publisher,publisher_license,publisher_document "
        "IN SHARE ROW EXCLUSIVE MODE"
    )
    op.execute(
        "LOCK TABLE qualification_work,qualification_action,"
        "qualification_inspection IN ACCESS EXCLUSIVE MODE"
    )
    if op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS(SELECT FROM qualification_action)
            OR EXISTS(SELECT FROM qualification_inspection)
            OR EXISTS(SELECT FROM qualification_work WHERE assignee IS NOT NULL)
    """)
    ):
        raise RuntimeError(
            "Preserve reviewer history and original receipts before downgrade"
        )
    for table in ("publisher", "publisher_license", "publisher_document"):
        op.execute(f"DROP TRIGGER sync_work ON {table}")
    op.execute("DROP FUNCTION sync_qualification_work()")
    op.drop_table("qualification_inspection")
    op.drop_table("qualification_action")
    op.drop_table("qualification_work")
