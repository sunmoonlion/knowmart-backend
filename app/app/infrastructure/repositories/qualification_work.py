"""Market assignment, evidence access and decisions share the original transaction."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.qualifications import WorkCommand, WorkRef
from app.application.dto.relationship import AccountRef, ConflictReceipt, MarketCheck
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.application.services.market import (
    MarketAdmin,
    document_view,
    license_view,
    publisher_view,
)
from app.domain.market import ReviewDecision, RevokeIn
from app.domain.security import Principal
from app.infrastructure.external.relationship import verify_relationship
from app.infrastructure.repositories.market import SqlMarketRepository
from app.infrastructure.storage.postgres import get_postgres

REVIEWER = "knowmart.qualification"
LEAD = "knowmart.manager"
Check = Callable[[MarketCheck], Awaitable[ConflictReceipt]]
Action = Literal[
    "queue",
    "claim",
    "inspect",
    "document",
    "handover",
    "receive",
    "decision",
    "receipt",
]
Scope = Literal["mine", "available", "supervise", "approved"]
SOURCE = """
    SELECT w.*,u.subject AS owner_sub,u.issuer AS owner_issuer,
      u.organization AS owner_org,
      u.id AS owner_actor,p.kind AS identity_kind, p.review_status AS publisher_status,
      l.review_status AS license_status, l.document_id
    FROM qualification_work w
      JOIN publisher p ON p.id=w.publisher
      JOIN auth_user u ON u.subject=p.owner_subject
        AND u.active AND u.surface='web'
      LEFT JOIN publisher_license l ON w.kind='license'
        AND l.publisher_id=p.id AND w.target=l.id
"""
STALE = """
    WITH returned AS (
      UPDATE qualification_work w SET revision=revision+1,assignee=NULL,
        assigned_epoch=NULL,assignment_until=NULL
      FROM auth_user a WHERE w.assignee=a.id AND
        (NOT a.active OR a.session_epoch<>w.assigned_epoch
          OR w.assignment_until<=clock_timestamp()
          OR (w.assignee=:lost AND w.assigned_epoch=:lost_epoch))
      RETURNING w.id,w.revision,w.generation,w.stage,a.id AS old
    ) INSERT INTO qualification_action(operation,work,previous_actor,role,generation,
        revision,action,digest,result)
      SELECT gen_random_uuid(),id,old,'knowmart.qualification',generation,revision,
        'released',repeat('0',64),stage FROM returned
"""


async def release_review_work(principal: Principal, roles: tuple[str, ...]):
    if REVIEWER in roles or not principal.actor_id:
        return
    async with get_postgres().session_factory() as db, db.begin():
        await db.execute(
            text(STALE),
            {"lost": principal.actor_id, "lost_epoch": principal.session_epoch},
        )


def _summary(row) -> dict[str, Any]:
    return dict(
        id=row.id,
        publisher_id=row.publisher,
        kind=row.kind,
        revision=row.revision,
        generation=row.generation,
        received_at=row.received_at,
        due_at=row.due_at,
        stage=row.stage,
        assigned=row.assignee is not None,
    )


class QualificationWork:
    def __init__(
        self, db: AsyncSession, operator: Principal, check: Check = verify_relationship
    ):
        if (
            operator.app != "knowmart"
            or operator.surface != "admin"
            or operator.roles not in ((REVIEWER,), (LEAD,))
            or not operator.actor_id
            or not operator.session_epoch
        ):
            raise ForbiddenError()
        self.db = db
        self.p = operator
        self.lead = operator.roles == (LEAD,)
        self.check = check

    async def _independent(self, row, person: Principal, action: Action):
        if (
            not person.actor_id
            or person.issuer != row.owner_issuer
            or person.subject == row.owner_sub
        ):
            return None
        result = await self.check(
            MarketCheck(
                source="knowmart",
                issue=row.id,
                revision=row.revision,
                action=action,
                candidate=AccountRef(
                    issuer=person.issuer,
                    organization="sunmoon-staff",
                    subject=person.subject,
                ),
                reporter=AccountRef(
                    issuer=row.owner_issuer,
                    organization=row.owner_org,
                    subject=row.owner_sub,
                ),
            )
        )
        return result if result.result == "different" and result.revision > 0 else None

    async def _assert_actor(self, person: Principal):
        if (
            person.app != "knowmart"
            or person.surface != "admin"
            or person.expires_at <= datetime.now(UTC)
            or not person.actor_id
            or not person.session_epoch
            or not await self.db.scalar(
                text("""
              SELECT id FROM auth_user WHERE id=:actor AND active AND surface='admin'
                AND organization='sunmoon-staff' AND session_epoch=:epoch
                AND issuer=:issuer AND subject=:subject FOR SHARE
            """),
                dict(
                    actor=person.actor_id,
                    epoch=person.session_epoch,
                    issuer=person.issuer,
                    subject=person.subject,
                ),
            )
        ):
            raise ForbiddenError()

    async def queue(self, scope: Scope, *, page: int, limit: int, soon: bool = False):
        if (scope == "supervise") != self.lead:
            raise ForbiddenError()
        await self._assert_actor(self.p)
        await self.db.execute(text(STALE), {"lost": None, "lost_epoch": None})
        rows = (
            await self.db.execute(
                text(
                    SOURCE
                    + """
          WHERE w.stage IN ('pending','approved')
            AND (:lead OR (:approved AND w.stage='approved'
                  AND (w.assignee IS NULL OR w.assignee=:actor))
                OR (NOT :approved AND w.stage='pending'
                  AND ((:mine AND w.assignee=:actor)
                    OR (NOT :mine AND w.assignee IS NULL))))
            AND (NOT :soon OR w.due_at<=clock_timestamp()+interval '24 hours')
          ORDER BY CASE WHEN :approved THEN
             CASE WHEN w.kind='license' THEN l.reviewed_at ELSE p.reviewed_at END
          END DESC NULLS LAST,w.received_at,w.publisher,w.generation,w.id
        """
                ),
                dict(
                    actor=self.p.actor_id,
                    lead=self.lead,
                    approved=scope == "approved",
                    mine=scope == "mine",
                    soon=soon,
                ),
            )
        ).all()
        groups: dict[UUID, list[dict[str, Any]]] = {}
        for row in rows:
            if (
                row.publisher_status if row.kind == "publisher" else row.license_status
            ) != row.stage:
                continue
            if await self._independent(row, self.p, "queue"):
                groups.setdefault(row.publisher, []).append(_summary(row))
            elif self._mine(row):
                await self.db.execute(
                    text("""
                  WITH changed AS (
                    UPDATE qualification_work SET revision=revision+1,assignee=NULL,
                      assigned_epoch=NULL, assignment_until=NULL
                    WHERE id=:id AND revision=:rev AND assignee=:actor
                    RETURNING id,revision,generation,stage
                  ) INSERT INTO qualification_action
                    (operation,work,previous_actor,role,generation,revision,
                      action,digest,result)
                  SELECT gen_random_uuid(),id,:actor,'knowmart.qualification',
                    generation,revision,'recused',repeat('0',64),stage FROM changed
                """),
                    dict(id=row.id, rev=row.revision, actor=self.p.actor_id),
                )
        offset = (page - 1) * limit
        page_groups = list(groups.values())[offset : offset + limit]
        return dict(
            items=[item for group in page_groups for item in group],
            total=sum(map(len, groups.values())),
            page=page,
            at=datetime.now(UTC),
            more=len(groups) > offset + limit,
        )

    async def _load(self, work_id: UUID):
        # Lock in the same order as seller edits, uploads and decisions.
        source = (
            await self.db.execute(
                text("""
            SELECT publisher,kind,target FROM qualification_work
            WHERE id=:id
        """),
                {"id": work_id},
            )
        ).first()
        if not source:
            raise NotFoundError()
        await self.db.execute(
            text("SELECT id FROM publisher WHERE id=:id FOR UPDATE"),
            {"id": source.publisher},
        )
        if source.kind == "license":
            await self.db.execute(
                text("SELECT id FROM publisher_license WHERE id=:id FOR UPDATE"),
                {"id": source.target},
            )
        row = (
            await self.db.execute(
                text(
                    SOURCE
                    + """
            WHERE w.id=:id FOR UPDATE OF w FOR SHARE OF u
        """
                ),
                {"id": work_id},
            )
        ).first()
        if (
            not row
            or (row.publisher_status if row.kind == "publisher" else row.license_status)
            != row.stage
        ):
            raise NotFoundError()
        return row

    @staticmethod
    def _version(row, ref: WorkRef):
        if (
            row.generation != ref.generation
            or row.revision != ref.revision
            or row.stage not in ("pending", "approved")
        ):
            raise AppException("application_changed", 409)

    def _mine(self, row):
        return (
            row.assignee == self.p.actor_id
            and row.assigned_epoch == self.p.session_epoch
            and row.assignment_until is not None
            and row.assignment_until > datetime.now(UTC)
        )

    async def inspect(
        self, work_id: UUID, ref: WorkRef, document: UUID | None = None
    ) -> dict[str, Any]:
        row = await self._load(work_id)
        if (self.lead and document) or (not self.lead and not self._mine(row)):
            raise NotFoundError()
        self._version(row, ref)
        receipt = await self._independent(
            row, self.p, "document" if document else "inspect"
        )
        if not receipt:
            raise ForbiddenError(code="independent_review_required")
        await self._assert_actor(self.p)
        if not self.lead and not self._mine(row):
            raise ForbiddenError()
        repo = SqlMarketRepository(self.db)
        if document:
            doc = await self.db.scalar(
                text("""
                SELECT id FROM publisher_document
                WHERE id=:id AND publisher_id=:publisher
                  AND content IS NOT NULL AND purged_at IS NULL AND
                  ((:subject AND kind<>'license')
                  OR (NOT :subject AND kind='license' AND id=:license))
                FOR SHARE
            """),
                dict(
                    id=document,
                    publisher=row.publisher,
                    subject=row.kind == "publisher",
                    license=row.document_id,
                ),
            )
            if doc is None:
                raise NotFoundError()
        await self.db.execute(
            text("""
            INSERT INTO qualification_inspection
              (work,actor,revision,generation,document,check_id,pair_revision)
              VALUES (:work,:actor,:rev,:gen,:doc,:cid,:pair)
        """),
            dict(
                work=row.id,
                actor=self.p.actor_id,
                rev=row.revision,
                gen=row.generation,
                doc=document,
                cid=receipt.check_id,
                pair=receipt.revision,
            ),
        )
        if document:
            return await MarketAdmin(repo).document(str(document))
        item = _summary(row)
        if not self.lead:
            publisher = await repo.get_publisher(str(row.publisher))
            if not publisher:
                raise NotFoundError()
            item["publisher"] = publisher_view(publisher, own=row.kind == "publisher")
            if row.kind == "publisher":
                item["publisher_history"] = [
                    dict(name=v["name"], kind=v["kind"], at=v["created_at"])
                    for v in await repo.publisher_changes(str(row.publisher))
                ]
            if row.kind == "license":
                lic = await repo.get_license(str(row.target))
                if not lic:
                    raise NotFoundError()
                item["license"] = license_view(lic, today=datetime.now(UTC).date())
            item["documents"] = [
                document_view(doc)
                for doc in await repo.documents_of(str(row.publisher))
                if (
                    doc["kind"] != "license"
                    if row.kind == "publisher"
                    else doc["id"] == row.document_id
                )
            ]
        item["history"] = [
            dict(event._mapping)
            for event in (
                await self.db.execute(
                    text("""
          SELECT action,at,revision FROM qualification_action
          WHERE work=:work AND generation=:gen ORDER BY revision
        """),
                    dict(work=row.id, gen=row.generation),
                )
            ).all()
        ]
        return item

    async def submit(
        self,
        work_id: UUID,
        cmd: WorkCommand,
        receiver: Callable[[UUID], Awaitable[Principal]],
    ):
        if self.lead != (cmd.action == "handover"):
            raise ForbiddenError()
        row = await self._load(work_id)
        digest = sha256(cmd.model_dump_json().encode()).hexdigest()
        prior = (
            await self.db.execute(
                text("""
              SELECT * FROM qualification_action WHERE operation=:op
        """),
                dict(op=cmd.operation),
            )
        ).first()
        if prior and (
            prior.actor != self.p.actor_id
            or prior.role != self.p.roles[0]
            or prior.digest != digest
            or prior.work != work_id
        ):
            raise AppException("operation_conflict", 409)
        intent: Action = "decision"
        if cmd.action in ("claim", "handover"):
            intent = cmd.action
        receipt = await self._independent(row, self.p, "receipt" if prior else intent)
        if not receipt:
            raise ForbiddenError(code="independent_review_required")
        await self._assert_actor(self.p)
        if prior:
            if prior.action in ("claim", "handover") and (
                prior.revision != row.revision
                or row.assignee != prior.recipient
                or row.assignment_until <= datetime.now(UTC)
            ):
                raise AppException("application_changed", 409)
            return dict(
                receipt=prior.operation, revision=prior.revision, stage=prior.result
            )
        self._version(row, cmd)
        target = None
        if cmd.action in ("claim", "handover"):
            if cmd.action == "claim":
                if row.assignee:
                    raise AppException("application_changed", 409)
                target = self.p
            else:
                assert cmd.recipient
                if cmd.recipient in (self.p.actor_id, row.assignee):
                    raise ForbiddenError()
                target = await receiver(cmd.recipient)
                if (
                    target.actor_id != cmd.recipient
                    or target.roles != (REVIEWER,)
                    or not (await self._independent(row, target, "receive"))
                ):
                    raise ForbiddenError(code="independent_review_required")
                await self._assert_actor(target)
            await self.db.execute(
                text("""
                UPDATE qualification_work SET revision=revision+1,assignee=:actor,
                  assigned_epoch=:epoch,assignment_until=:until WHERE id=:work
            """),
                dict(
                    actor=target.actor_id,
                    epoch=target.session_epoch,
                    until=target.expires_at,
                    work=row.id,
                ),
            )
        else:
            if not self._mine(row):
                raise ForbiddenError()
            if (cmd.action == "revoke") != (row.stage == "approved"):
                raise AppException("application_changed", 409)
            repo = SqlMarketRepository(self.db)
            admin = MarketAdmin(repo)
            # Use the existing domain decision, including the document retention
            # and withdrawal rules. The caller commits the receipt in this transaction.
            async with repo.transaction():
                if cmd.action == "revoke":
                    revoke = RevokeIn(note=cmd.note)
                    if row.kind == "publisher":
                        await admin.revoke_publisher(
                            str(row.target), revoke, self.p.subject
                        )
                    else:
                        await admin.revoke_license(
                            str(row.target), revoke, self.p.subject
                        )
                else:
                    decision = ReviewDecision(
                        approve=cmd.action == "approve", note=cmd.note
                    )
                    if row.kind == "publisher":
                        await admin.decide_publisher(
                            str(row.target), decision, self.p.subject
                        )
                    else:
                        await admin.decide_license(
                            str(row.target), decision, self.p.subject
                        )
                return await self._record(row, cmd, receipt, digest, None)
        return await self._record(row, cmd, receipt, digest, target.actor_id)

    async def _record(self, row, cmd, check, digest, recipient):
        record = (
            await self.db.execute(
                text("""
          INSERT INTO qualification_action
            (operation,work,actor,role,previous_actor,recipient,generation,revision,
              action,reason,check_id,pair_revision,digest,result)
          SELECT :op,id,:actor,:role,:previous,:recipient,generation,revision,
              :action,:reason,:cid,:pair,:digest,stage FROM qualification_work
          WHERE id=:work AND generation=:gen AND revision=:next
          RETURNING operation,revision,result
        """),
                dict(
                    op=cmd.operation,
                    actor=self.p.actor_id,
                    role=self.p.roles[0],
                    previous=row.assignee,
                    recipient=recipient,
                    action=cmd.action,
                    reason=cmd.note,
                    cid=check.check_id,
                    pair=check.revision,
                    digest=digest,
                    work=row.id,
                    gen=row.generation,
                    next=row.revision + 1,
                ),
            )
        ).one_or_none()
        if not record:
            raise AppException("application_changed", 409)
        return dict(
            receipt=record.operation, revision=record.revision, stage=record.result
        )

    async def can_receive(
        self, work_id: UUID, revision: int, person: Principal
    ) -> bool:
        if not self.lead or person.roles != (REVIEWER,):
            return False
        row = await self._load(work_id)
        return bool(
            row.revision == revision
            and row.assignee != person.actor_id
            and await self._independent(row, person, "receive")
        )
