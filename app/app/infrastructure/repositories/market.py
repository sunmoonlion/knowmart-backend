"""供需市场的 PostgreSQL 实现（SDD 0018 第十一节）。

一个实例对应一次请求的数据库会话；transaction 可嵌套，最外层提交、出错回滚。回的都是字典
（字段同表），由服务层决定给谁看哪些。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Any

from sqlalchemy import case, false, func, or_, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.knowbots.catalog import CATEGORIES
from app.domain.knowbots.manifest import SCHEMA_V3
from app.infrastructure.models.auth import AuthUser
from app.infrastructure.models.knowbots import (
    Knowbot,
    KnowbotVersion,
    Publisher,
    PublisherLicense,
)
from app.infrastructure.models.market import (
    Demand,
    DemandResponse,
    FormalAcquisition,
    FormalListing,
    HouseRules,
    KnowledgeListing,
    MarketMessage,
    MarketReport,
    MethodClassification,
    PublisherChange,
    PublisherDocument,
    Shop,
    ShopEvent,
    Trade,
    TradeRequestAlias,
    TradeReview,
)
from app.infrastructure.repositories.knowbots import (
    license_valid,
    public_to_others,
    shop_suspended,
)

# 要证照的类目
LICENSED = tuple(c.code for c in CATEGORIES if c.license)


def _row(obj: Any, *, skip: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        c.key: getattr(obj, c.key) for c in obj.__table__.columns if c.key not in skip
    }


def knowledge_on_market(today: date) -> list[Any]:
    """在知识市场上的条目：上架了；卖家现在仍有资格（主体实名审过，类目要证照的还有
    有效证照；Astra 评审 F06：不等每天扫表，失去资格的当下就不在市场上）；卖家的小店
    没被停（SDD 0018 第十一节第 7 之二小节）。"""
    return [
        KnowledgeListing.status == "listed",
        select(Publisher.id)
        .where(
            Publisher.id == KnowledgeListing.publisher_id,
            Publisher.review_status == "approved",
            Publisher.real_name_verified.is_(True),
        )
        .exists(),
        or_(
            KnowledgeListing.category.not_in(LICENSED),
            select(PublisherLicense.id)
            .where(
                PublisherLicense.publisher_id == KnowledgeListing.publisher_id,
                PublisherLicense.category == KnowledgeListing.category,
                PublisherLicense.review_status == "approved",
                or_(
                    PublisherLicense.valid_until.is_(None),
                    PublisherLicense.valid_until >= today,
                ),
            )
            .exists(),
        ),
        ~shop_suspended(KnowledgeListing.seller_subject),
    ]


def public_formal_listing(today: date):
    publisher = (
        select(Publisher.id)
        .where(
            Publisher.id == FormalListing.publisher_id,
            Publisher.review_status == "approved",
            Publisher.real_name_verified.is_(True),
        )
        .exists()
    )
    license = (
        select(PublisherLicense.id)
        .where(
            PublisherLicense.publisher_id == FormalListing.publisher_id,
            PublisherLicense.category == FormalListing.category,
            license_valid(today),
        )
        .exists()
    )
    return (
        (FormalListing.scope == "public")
        & publisher
        & ~shop_suspended(FormalListing.owner_subject)
        & or_(FormalListing.category.not_in(LICENSED), license)
    )


def _id(value: str | uuid.UUID) -> uuid.UUID | None:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


class SqlMarketRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self._depth = 0

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        outer = self._depth == 0
        self._depth += 1
        try:
            yield
            if outer:
                await self.session.commit()
        except BaseException:
            if outer:
                await self.session.rollback()
            raise
        finally:
            self._depth -= 1

    async def pending_formal_listings(self, offset, limit):
        stmt = (
            select(FormalListing)
            .where(
                FormalListing.status == "pending",
                FormalListing.variant_of_listing_id.is_(None),
            )
            .order_by(FormalListing.id)
        )
        return [
            _row(row)
            for row in await self.session.scalars(stmt.offset(offset).limit(limit))
        ]

    async def submit_formal_listing(self, fields):
        await self.session.execute(
            pg_insert(FormalListing)
            .values(**fields)
            .on_conflict_do_nothing(
                index_elements=["owner_subject", "method_id", "version", "scope"]
            )
        )
        row = (
            await self.session.execute(
                select(FormalListing)
                .where(
                    FormalListing.owner_subject == fields["owner_subject"],
                    FormalListing.method_id == fields["method_id"],
                    FormalListing.version == fields["version"],
                    FormalListing.scope == fields["scope"],
                )
                .with_for_update()
            )
        ).scalar_one()
        if row.digest == fields["digest"]:
            changed = False
            if row.method_kind is None and fields.get("method_kind"):
                row.method_kind = fields["method_kind"]
                changed = True
            if not row.public_contract and fields.get("public_contract"):
                row.public_contract = fields["public_contract"]
                changed = True
            if row.directory_category is None and fields.get("directory_category"):
                row.directory_category = fields["directory_category"]
                changed = True
            if not row.domain_tags and fields.get("domain_tags"):
                row.domain_tags = fields["domain_tags"]
                changed = True
            if row.variant_of_listing_id is None and fields.get(
                "variant_of_listing_id"
            ):
                row.variant_of_listing_id = fields["variant_of_listing_id"]
                changed = True
            if changed:
                await self.session.flush()
        return _row(row)

    @staticmethod
    def classification_join():
        return (
            (MethodClassification.owner_subject == FormalListing.owner_subject)
            & (MethodClassification.method_id == FormalListing.method_id)
            & (MethodClassification.version == FormalListing.version)
            & (MethodClassification.digest == FormalListing.digest)
        )

    @staticmethod
    def directory_category():
        # Regulated category governs licences; directory_category/classification
        # governs discovery facets for both tools and experts.
        return case(
            (
                FormalListing.method_kind == "tool",
                func.coalesce(
                    MethodClassification.code,
                    FormalListing.directory_category,
                    "uncategorized",
                ),
            ),
            else_=func.coalesce(
                MethodClassification.code,
                FormalListing.directory_category,
                FormalListing.category,
            ),
        )

    async def directory_labels(self, subject, references, today, public):
        if not references:
            return []
        owner = FormalListing.owner_subject == subject
        purchased = (
            select(FormalAcquisition.listing_id)
            .where(
                FormalAcquisition.listing_id
                == func.coalesce(
                    FormalListing.variant_of_listing_id, FormalListing.id
                ),
                FormalAcquisition.buyer_subject == subject,
            )
            .exists()
        )
        visible = owner
        if public:
            visible = or_(
                owner,
                public_formal_listing(today)
                & (
                    (FormalListing.status == "listed")
                    | ((FormalListing.status == "withdrawn") & purchased)
                ),
            )
        pin = (FormalListing.method_id, FormalListing.version, FormalListing.digest)
        stmt = (
            select(
                *pin,
                FormalListing.method_kind,
                self.directory_category().label("category"),
            )
            .outerjoin(MethodClassification, self.classification_join())
            .where(
                visible,
                tuple_(*pin).in_(
                    [(r.method_id, r.version, r.digest) for r in references]
                ),
            )
            .distinct(*pin)
            .order_by(
                *pin,
                case(
                    (
                        (FormalListing.status == "listed")
                        & (public_formal_listing(today) if public else false()),
                        0,
                    ),
                    (
                        (FormalListing.status == "listed")
                        & (FormalListing.scope == "self"),
                        1,
                    ),
                    else_=2,
                ),
                FormalListing.scope,
                FormalListing.id,
            )
        )
        return [dict(r) for r in (await self.session.execute(stmt)).mappings()]

    async def classify_method(self, row, code):
        values = {
            k: row[k] for k in ("owner_subject", "method_id", "version", "digest")
        }
        await self.session.execute(
            pg_insert(MethodClassification)
            .values(**values, code=code)
            .on_conflict_do_update(index_elements=list(values), set_={"code": code})
        )
        await self.session.execute(
            update(FormalListing)
            .where(
                or_(
                    (
                        (FormalListing.owner_subject == row["owner_subject"])
                        & (FormalListing.method_id == row["method_id"])
                        & (FormalListing.version == row["version"])
                        & (FormalListing.digest == row["digest"])
                    ),
                    FormalListing.variant_of_listing_id == row["id"],
                )
            )
            .values(directory_category=code, updated_at=func.now())
        )

    async def catalog_methods(
        self,
        viewer,
        method_kind,
        *,
        public,
        today,
        words,
        since,
        codes,
        sort,
        offset,
        limit,
    ):
        visible = (FormalListing.scope == "self") & (
            FormalListing.owner_subject == viewer
        )
        if public:
            visible = or_(visible, public_formal_listing(today))
        acquired = (
            select(FormalAcquisition.listing_id)
            .where(
                FormalAcquisition.listing_id == FormalListing.id,
                FormalAcquisition.buyer_subject == viewer,
            )
            .exists()
        )
        stmt = (
            select(
                FormalListing.method_id,
                FormalListing.version,
                FormalListing.digest,
                FormalListing.title,
                FormalListing.purpose,
                self.directory_category().label("category"),
                FormalListing.method_kind,
                FormalListing.reviewed_at,
                FormalListing.id,
                FormalListing.owner_subject,
                FormalListing.scope,
                FormalListing.price,
                FormalListing.public_contract,
                acquired.label("acquired"),
            )
            .distinct(FormalListing.method_id)
            .where(
                visible,
                FormalListing.method_kind == method_kind,
                FormalListing.status == "listed",
                FormalListing.variant_of_listing_id.is_(None),
            )
            .order_by(
                FormalListing.method_id,
                FormalListing.version.desc(),
                FormalListing.scope,
                FormalListing.id,
            )
        )
        stmt = stmt.outerjoin(MethodClassification, self.classification_join())
        latest = stmt.subquery()
        matches = select(latest)
        if words:
            matches = matches.where(
                func.strpos(func.lower(latest.c.title + "\n" + latest.c.purpose), words)
                > 0
            )
        if since:
            matches = matches.where(latest.c.reviewed_at >= since)
        found = matches.subquery()
        grouped = await self.session.execute(
            select(found.c.category, func.count()).group_by(found.c.category)
        )
        counts = {code: n for code, n in grouped}
        page = select(found)
        if codes is not None:
            page = page.where(found.c.category.in_(codes))
        order = (
            found.c.title.collate("C")
            if sort == "name"
            else found.c.reviewed_at.desc().nulls_last()
        )
        result = await self.session.execute(
            page.order_by(order, found.c.id).offset(offset).limit(limit)
        )
        return [dict(row) for row in result.mappings()], counts

    async def owner_formal_listings(self, subject, after, limit):
        stmt = (
            select(
                FormalListing,
                func.coalesce(
                    MethodClassification.code, FormalListing.directory_category
                ),
            )
            .outerjoin(MethodClassification, self.classification_join())
            .where(
                FormalListing.owner_subject == subject,
                FormalListing.variant_of_listing_id.is_(None),
            )
        )
        if after:
            stmt = stmt.where(FormalListing.id > after)
        rows = await self.session.execute(
            stmt.order_by(FormalListing.id).limit(limit + 1)
        )
        return [{**_row(row), "tool_category": code} for row, code in rows]

    async def incubation_listings(self, query, today, platform_code):
        acquired = (
            select(FormalAcquisition.listing_id)
            .where(
                FormalAcquisition.buyer_subject == query.subject,
                FormalAcquisition.listing_id == FormalListing.id,
            )
            .exists()
        )
        stmt = select(FormalListing).where(
            FormalListing.scope == "public",
            FormalListing.status == "listed",
            FormalListing.method_kind == "tool",
            FormalListing.owner_subject != query.subject,
            or_(
                FormalListing.incubation_scope == "platform",
                (FormalListing.incubation_scope == "acquired") & acquired,
            ),
        )
        # Apply every public and platform qualification before paging grants.
        platform = (
            select(Publisher.id)
            .where(
                Publisher.id == FormalListing.publisher_id,
                Publisher.kind == "organization",
                func.upper(Publisher.credit_code) == platform_code.strip().upper(),
            )
            .exists()
        )
        stmt = stmt.where(
            public_formal_listing(today),
            or_(
                FormalListing.incubation_scope != "platform",
                platform if platform_code.strip() else false(),
            ),
        )
        if query.after:
            stmt = stmt.where(FormalListing.id > query.after)
        if query.reference:
            ref = query.reference
            stmt = stmt.where(
                FormalListing.method_id == ref.method_id,
                FormalListing.version == ref.version,
                FormalListing.digest == ref.digest,
            )
        if query.topic_terms:
            ranked = stmt.add_columns(
                func.coalesce(
                    MethodClassification.code, FormalListing.directory_category
                )
            ).outerjoin(MethodClassification, self.classification_join())
            result = await self.session.execute(
                ranked.order_by(FormalListing.id).limit(query.limit + 1)
            )
            return [{**_row(row), "tool_category": code} for row, code in result]
        rows = await self.session.scalars(
            stmt.order_by(FormalListing.id).limit(query.limit + 1)
        )
        return [_row(row) for row in rows]

    async def usable_formal_pins(
        self,
        owner,
        *,
        today,
        public,
        include_acquired,
        codes=None,
        references=None,
        offset=0,
        limit=None,
    ):
        # Apply public qualification before slicing, so unrelated listings and
        # suspended publishers consume none of this buyer's planning window.
        qualified = FormalListing.scope == "self"
        if public:
            qualified = or_(qualified, public_formal_listing(today))
        pin = (FormalListing.method_id, FormalListing.version, FormalListing.digest)
        base = select(*pin).where(qualified)
        if codes is not None:
            base = base.outerjoin(
                MethodClassification, self.classification_join()
            ).where(
                func.coalesce(
                    MethodClassification.code, FormalListing.directory_category
                ).in_(codes)
            )
        if references is not None:
            base = base.where(
                tuple_(*pin).in_(
                    [(r.method_id, r.version, r.digest) for r in references]
                )
            )
        owned = base.where(
            FormalListing.owner_subject == owner, FormalListing.status == "listed"
        )
        if public and include_acquired:
            acquired = base.join(
                FormalAcquisition,
                FormalAcquisition.listing_id
                == func.coalesce(
                    FormalListing.variant_of_listing_id, FormalListing.id
                ),
            ).where(
                FormalAcquisition.buyer_subject == owner,
                FormalListing.scope == "public",
                FormalListing.status.in_(("listed", "withdrawn")),
            )
            versions = owned.union(acquired).subquery()
        else:
            versions = owned.distinct().subquery()
        stmt = select(versions).order_by(
            versions.c.method_id, versions.c.version, versions.c.digest
        )
        if limit is not None:
            stmt = stmt.offset(offset).limit(limit)
        rows = (await self.session.execute(stmt)).mappings()
        return [dict(row) for row in rows]

    async def formal_listing(self, listing_id, *, lock=True):
        stmt = select(FormalListing).where(FormalListing.id == listing_id)
        if lock:
            stmt = stmt.with_for_update()
        row = await self.session.scalar(stmt.execution_options(populate_existing=True))
        return _row(row) if row else None

    async def update_formal_listing(self, listing_id, **changes):
        await self.session.execute(
            update(FormalListing)
            .where(FormalListing.id == listing_id)
            .values(updated_at=func.now(), **changes)
        )

    async def acquire_formal_listing(self, listing_id, buyer):
        await self.session.execute(
            pg_insert(FormalAcquisition)
            .values(listing_id=listing_id, buyer_subject=buyer)
            .on_conflict_do_nothing()
        )

    async def has_formal_acquisition(self, listing_id, buyer):
        return (
            await self.session.get(FormalAcquisition, (listing_id, buyer)) is not None
        )

    async def formal_versions_of_method(
        self,
        owner_subject: str,
        method_id: uuid.UUID,
        viewer: str,
        *,
        public: bool,
        today: date,
    ) -> list[dict[str, Any]]:
        if owner_subject == viewer:
            visible = FormalListing.owner_subject == owner_subject
        elif public:
            acquired = (
                select(FormalAcquisition.listing_id)
                .where(
                    FormalAcquisition.listing_id == FormalListing.id,
                    FormalAcquisition.buyer_subject == viewer,
                )
                .exists()
            )
            visible = public_formal_listing(today) & (
                (FormalListing.status == "listed")
                | ((FormalListing.status == "withdrawn") & acquired)
            )
        else:
            return []
        stmt = (
            select(FormalListing)
            .where(
                FormalListing.owner_subject == owner_subject,
                FormalListing.method_id == method_id,
                FormalListing.variant_of_listing_id.is_(None),
                visible,
            )
            .order_by(FormalListing.version.desc(), FormalListing.scope)
        )
        return [_row(r) for r in await self.session.scalars(stmt)]

    async def public_formal_listings_of_owner(
        self, owner: str, today: date
    ) -> list[dict[str, Any]]:
        stmt = (
            select(
                FormalListing,
                self.directory_category().label("resolved_directory_category"),
            )
            .outerjoin(MethodClassification, self.classification_join())
            .where(
                FormalListing.owner_subject == owner,
                FormalListing.status == "listed",
                FormalListing.variant_of_listing_id.is_(None),
                public_formal_listing(today),
            )
            .order_by(
                FormalListing.method_id,
                FormalListing.version.desc(),
                FormalListing.id,
            )
            .distinct(FormalListing.method_id)
        )
        rows = await self.session.execute(stmt)
        return [{**_row(r), "resolved_directory_category": cat} for r, cat in rows]

    async def public_formal_by_publisher(
        self, publisher_id: uuid.UUID, category: str | None
    ) -> list[dict[str, Any]]:
        where = [
            FormalListing.publisher_id == publisher_id,
            FormalListing.scope == "public",
            FormalListing.status.in_(("pending", "listed")),
            FormalListing.variant_of_listing_id.is_(None),
        ]
        if category is not None:
            where.append(FormalListing.category == category)
        rows = await self.session.scalars(select(FormalListing).where(*where))
        return [_row(r) for r in rows]

    async def formal_listing_by_pin(
        self, owner_subject: str, method_id: uuid.UUID, version: int, *, scope: str
    ) -> dict[str, Any] | None:
        row = await self.session.scalar(
            select(FormalListing).where(
                FormalListing.owner_subject == owner_subject,
                FormalListing.method_id == method_id,
                FormalListing.version == version,
                FormalListing.scope == scope,
            )
        )
        return None if row is None else _row(row)

    async def formal_variants_of_listing(
        self, parent_listing_id: uuid.UUID, *, lock: bool = False
    ) -> list[dict[str, Any]]:
        stmt = (
            select(FormalListing)
            .where(FormalListing.variant_of_listing_id == parent_listing_id)
            .order_by(FormalListing.id)
        )
        if lock:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return [_row(r) for r in await self.session.scalars(stmt)]

    async def cascade_formal_variants(
        self,
        parent_listing_id: uuid.UUID,
        *,
        exclude_taken_down: bool = False,
        **changes: Any,
    ) -> None:
        where = [FormalListing.variant_of_listing_id == parent_listing_id]
        if exclude_taken_down:
            where.append(FormalListing.status != "taken_down")
        await self.session.execute(
            update(FormalListing).where(*where).values(updated_at=func.now(), **changes)
        )

    # ---------- 发布主体与资质 ----------
    async def publisher_of(
        self, subject: str, *, lock: bool = False
    ) -> dict[str, Any] | None:
        stmt = select(Publisher).where(Publisher.owner_subject == subject)
        if lock:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        return None if row is None else _row(row, skip=("id_number_hash",))

    async def get_publisher(self, publisher_id: str) -> dict[str, Any] | None:
        key = _id(publisher_id)
        row = await self.session.get(Publisher, key) if key else None
        return None if row is None else _row(row, skip=("id_number_hash",))

    async def publisher_with_id_hash(self, id_hash: str, *, other_than: str) -> bool:
        found = await self.session.execute(
            select(Publisher.id).where(
                Publisher.id_number_hash == id_hash,
                Publisher.owner_subject != other_than,
            )
        )
        return found.first() is not None

    async def save_publisher(
        self, subject: str, fields: dict[str, Any]
    ) -> dict[str, Any]:
        row = (
            await self.session.execute(
                select(Publisher).where(Publisher.owner_subject == subject)
            )
        ).scalar_one_or_none()
        if row is None:
            row = Publisher(id=uuid.uuid4(), owner_subject=subject, **fields)
            self.session.add(row)
        else:
            for key, value in fields.items():
                setattr(row, key, value)
        await self.session.flush()
        await self.session.refresh(row)
        return _row(row, skip=("id_number_hash",))

    async def review_publisher(self, publisher_id: str, **fields: Any) -> None:
        key = _id(publisher_id)
        await self.session.execute(
            update(Publisher).where(Publisher.id == key).values(**fields)
        )

    async def approved_publishers(self) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(Publisher)
                .where(Publisher.review_status == "approved")
                .order_by(Publisher.reviewed_at.desc())
            )
        ).scalars()
        return [_row(r, skip=("id_number_hash",)) for r in rows]

    async def pending_publishers(self) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(Publisher)
                .where(Publisher.review_status == "pending")
                .order_by(Publisher.updated_at)
            )
        ).scalars()
        return [_row(r, skip=("id_number_hash",)) for r in rows]

    async def add_document(self, fields: dict[str, Any]) -> dict[str, Any]:
        row = PublisherDocument(id=uuid.uuid4(), **fields)
        self.session.add(row)
        await self.session.flush()
        await self.session.refresh(row)
        return _row(row, skip=("content",))

    async def documents_of(self, publisher_id: str) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(PublisherDocument)
                .where(PublisherDocument.publisher_id == _id(publisher_id))
                .order_by(PublisherDocument.created_at)
            )
        ).scalars()
        return [_row(r, skip=("content",)) for r in rows]

    async def get_document(self, document_id: str) -> dict[str, Any] | None:
        key = _id(document_id)
        row = await self.session.get(PublisherDocument, key) if key else None
        return None if row is None else _row(row)

    async def keep_documents_until(
        self, document_ids: Sequence[uuid.UUID], until: datetime
    ) -> None:
        if document_ids:
            await self.session.execute(
                update(PublisherDocument)
                .where(
                    PublisherDocument.id.in_(list(document_ids)),
                    PublisherDocument.purge_after.is_(None),
                )
                .values(purge_after=until)
            )

    async def purge_documents(self, now: datetime) -> int:
        result = await self.session.execute(
            update(PublisherDocument)
            .where(
                PublisherDocument.purge_after < now,
                PublisherDocument.content.is_not(None),
            )
            .values(content=None, purged_at=now)
        )
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    async def add_license(self, fields: dict[str, Any]) -> dict[str, Any]:
        row = PublisherLicense(id=uuid.uuid4(), review_status="pending", **fields)
        self.session.add(row)
        await self.session.flush()
        await self.session.refresh(row)
        return _row(row)

    async def licenses_of(self, publisher_id: str) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(PublisherLicense)
                .where(PublisherLicense.publisher_id == _id(publisher_id))
                .order_by(PublisherLicense.created_at)
            )
        ).scalars()
        return [_row(r) for r in rows]

    async def get_license(self, license_id: str) -> dict[str, Any] | None:
        key = _id(license_id)
        row = await self.session.get(PublisherLicense, key) if key else None
        return None if row is None else _row(row)

    async def review_license(self, license_id: str, **fields: Any) -> None:
        await self.session.execute(
            update(PublisherLicense)
            .where(PublisherLicense.id == _id(license_id))
            .values(**fields)
        )

    async def pending_licenses(self) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(PublisherLicense)
                .where(PublisherLicense.review_status == "pending")
                .order_by(PublisherLicense.created_at)
            )
        ).scalars()
        return [_row(r) for r in rows]

    async def has_valid_license(
        self, publisher_id: uuid.UUID, category: str, today: date
    ) -> bool:
        found = await self.session.execute(
            select(PublisherLicense.id).where(
                PublisherLicense.publisher_id == publisher_id,
                PublisherLicense.category == category,
                license_valid(today),
            )
        )
        return found.first() is not None

    async def licenses_expiring(self, until: date) -> list[dict[str, Any]]:
        """审过的、到期日在 until 以前、还没提醒过的。"""
        rows = (
            await self.session.execute(
                select(PublisherLicense).where(
                    PublisherLicense.review_status == "approved",
                    PublisherLicense.valid_until.is_not(None),
                    PublisherLicense.valid_until <= until,
                    PublisherLicense.reminded_at.is_(None),
                )
            )
        ).scalars()
        return [_row(r) for r in rows]

    async def licenses_expired(self, today: date) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(PublisherLicense).where(
                    PublisherLicense.review_status == "approved",
                    PublisherLicense.valid_until < today,
                )
            )
        ).scalars()
        return [_row(r) for r in rows]

    async def valid_license_categories(
        self, publisher_id: uuid.UUID, today: date
    ) -> list[str]:
        rows = await self.session.execute(
            select(PublisherLicense.category)
            .where(
                PublisherLicense.publisher_id == publisher_id,
                PublisherLicense.review_status == "approved",
                or_(
                    PublisherLicense.valid_until.is_(None),
                    PublisherLicense.valid_until >= today,
                ),
            )
            .distinct()
        )
        return sorted(str(c) for c in rows.scalars())

    async def add_publisher_change(self, fields: dict[str, Any]) -> None:
        self.session.add(PublisherChange(id=uuid.uuid4(), **fields))
        await self.session.flush()

    async def publisher_changes(self, publisher_id: str) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(PublisherChange)
                .where(PublisherChange.publisher_id == _id(publisher_id))
                .order_by(PublisherChange.created_at, PublisherChange.id)
            )
        ).scalars()
        return [_row(r) for r in rows]

    # ---------- 小店 ----------
    async def nickname_of(self, subject: str) -> str | None:
        row = (
            await self.session.execute(
                select(AuthUser.display_name, AuthUser.username)
                .where(AuthUser.subject == subject)
                .limit(1)
            )
        ).first()
        if row is None:
            return None
        return row[0] or row[1]

    async def shop_of(self, subject: str) -> dict[str, Any] | None:
        row = (
            await self.session.execute(
                select(Shop).where(Shop.owner_subject == subject)
            )
        ).scalar_one_or_none()
        return None if row is None else _row(row)

    async def get_shop(self, shop_id: str) -> dict[str, Any] | None:
        key = _id(shop_id)
        row = await self.session.get(Shop, key) if key else None
        return None if row is None else _row(row)

    async def add_shop(self, subject: str, name: str) -> dict[str, Any]:
        await self.session.execute(
            pg_insert(Shop)
            .values(id=uuid.uuid4(), owner_subject=subject, name=name, status="open")
            .on_conflict_do_nothing(index_elements=[Shop.owner_subject])
        )
        found = await self.shop_of(subject)
        assert found is not None
        return found

    async def update_shop(self, shop_id: uuid.UUID, **fields: Any) -> None:
        await self.session.execute(
            update(Shop)
            .where(Shop.id == shop_id)
            .values(updated_at=func.now(), **fields)
        )

    async def add_shop_event(self, fields: dict[str, Any]) -> None:
        self.session.add(ShopEvent(id=uuid.uuid4(), **fields))
        await self.session.flush()

    async def shop_events(
        self, shop_id: uuid.UUID, limit: int = 50
    ) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(ShopEvent)
                .where(ShopEvent.shop_id == shop_id)
                .order_by(ShopEvent.created_at.desc(), ShopEvent.id)
                .limit(limit)
            )
        ).scalars()
        return [_row(r) for r in rows]

    async def shops_of(self, subjects: Sequence[str]) -> dict[str, dict[str, Any]]:
        if not subjects:
            return {}
        rows = (
            await self.session.execute(
                select(Shop).where(Shop.owner_subject.in_(list(set(subjects))))
            )
        ).scalars()
        return {r.owner_subject: _row(r) for r in rows}

    async def all_shops(
        self, *, q: str | None, status: str | None, limit: int, offset: int
    ) -> list[dict[str, Any]]:
        query = select(Shop)
        if q:
            query = query.where(or_(Shop.name.ilike(f"%{q}%"), Shop.owner_subject == q))
        if status:
            query = query.where(Shop.status == status)
        rows = (
            await self.session.execute(
                query.order_by(Shop.updated_at.desc(), Shop.id)
                .limit(limit)
                .offset(offset)
            )
        ).scalars()
        return [_row(r) for r in rows]

    async def shop_supply(
        self, *, public_market: bool, today: date, owner: str | None = None
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        knowledge = select(
            KnowledgeListing.seller_subject,
            KnowledgeListing.category,
            KnowledgeListing.updated_at,
        ).where(*knowledge_on_market(today))
        if owner is not None:
            knowledge = knowledge.where(KnowledgeListing.seller_subject == owner)
        for who, category, at in (await self.session.execute(knowledge)).all():
            out.append(
                {"owner": who, "kind": "knowledge", "category": category, "at": at}
            )
        if public_market:
            experts = select(
                Knowbot.owner_subject, Knowbot.category, Knowbot.updated_at
            ).where(public_to_others(today))
            if owner is not None:
                experts = experts.where(Knowbot.owner_subject == owner)
            for who, category, at in (await self.session.execute(experts)).all():
                out.append(
                    {"owner": who, "kind": "expert", "category": category, "at": at}
                )
            formal = (
                select(
                    FormalListing.owner_subject,
                    FormalListing.method_kind,
                    FormalListing.category,
                    func.coalesce(
                        FormalListing.reviewed_at,
                        FormalListing.updated_at,
                        FormalListing.created_at,
                    ),
                )
                .where(
                    FormalListing.status == "listed",
                    FormalListing.variant_of_listing_id.is_(None),
                    public_formal_listing(today),
                )
                .distinct(FormalListing.owner_subject, FormalListing.method_id)
            )
            if owner is not None:
                formal = formal.where(FormalListing.owner_subject == owner)
            for who, m_kind, category, at in (await self.session.execute(formal)).all():
                out.append(
                    {
                        "owner": who,
                        "kind": "tool" if m_kind == "tool" else "expert",
                        "category": category,
                        "at": at,
                    }
                )
        demands = select(Demand.buyer_subject, Demand.created_at).where(
            Demand.shop_public.is_(True),
            Demand.status == "open",
            Demand.deadline >= today,
        )
        if owner is not None:
            demands = demands.where(Demand.buyer_subject == owner)
        for who, at in (await self.session.execute(demands)).all():
            out.append({"owner": who, "kind": "demand", "category": None, "at": at})
        return out

    async def public_experts(self, owner: str, today: date) -> list[dict[str, Any]]:
        bots = [
            _row(r)
            for r in (
                await self.session.execute(
                    select(Knowbot)
                    .where(Knowbot.owner_subject == owner, public_to_others(today))
                    .order_by(Knowbot.updated_at.desc(), Knowbot.id)
                )
            ).scalars()
        ]
        if not bots:
            return []
        versions = (
            await self.session.execute(
                select(KnowbotVersion.knowbot_id, KnowbotVersion.version).where(
                    KnowbotVersion.knowbot_id.in_([b["id"] for b in bots]),
                    KnowbotVersion.public_allowed.is_(True),
                    KnowbotVersion.manifest["schema"].astext == SCHEMA_V3,
                    KnowbotVersion.status == "active",
                )
            )
        ).all()
        latest: dict[uuid.UUID, str] = {}
        for bot_id, version in versions:
            if bot_id not in latest or int(version) > int(latest[bot_id]):
                latest[bot_id] = version
        return [{**b, "version": latest.get(b["id"])} for b in bots]

    async def reviews_of_seller(self, subject: str, limit: int) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(TradeReview, Trade)
                .join(Trade, Trade.id == TradeReview.trade_id)
                .where(Trade.seller_subject == subject)
                .order_by(TradeReview.created_at.desc())
                .limit(limit)
            )
        ).all()
        return [
            {**_row(review), "title": trade.title, "kind": trade.kind}
            for review, trade in rows
        ]

    # ---------- 专家条目 ----------
    async def get_knowbot(self, knowbot_id: str) -> dict[str, Any] | None:
        key = _id(knowbot_id)
        row = await self.session.get(Knowbot, key) if key else None
        return None if row is None else _row(row)

    async def knowbots_of(self, subject: str) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(Knowbot)
                .where(Knowbot.owner_subject == subject)
                .order_by(Knowbot.created_at, Knowbot.id)
            )
        ).scalars()
        return [_row(r) for r in rows]

    async def update_knowbot(self, knowbot_id: uuid.UUID, **fields: Any) -> None:
        await self.session.execute(
            update(Knowbot).where(Knowbot.id == knowbot_id).values(**fields)
        )

    async def pending_experts(self) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(Knowbot)
                .where(Knowbot.listing_status == "pending")
                .order_by(Knowbot.updated_at)
            )
        ).scalars()
        return [_row(r) for r in rows]

    async def public_experts_of(
        self, publisher_id: uuid.UUID, category: str | None
    ) -> list[dict[str, Any]]:
        """这个发布主体公开着的专家；类目不给就是全部。"""
        where = [Knowbot.publisher_id == publisher_id, Knowbot.visibility == "public"]
        if category is not None:
            where.append(Knowbot.category == category)
        rows = (await self.session.execute(select(Knowbot).where(*where))).scalars()
        return [_row(r) for r in rows]

    # ---------- 知识条目 ----------
    async def add_listing(self, fields: dict[str, Any]) -> dict[str, Any]:
        row = KnowledgeListing(id=uuid.uuid4(), **fields)
        self.session.add(row)
        await self.session.flush()
        await self.session.refresh(row)
        return _row(row)

    async def get_listing(
        self, listing_id: str, *, lock: bool = False
    ) -> dict[str, Any] | None:
        key = _id(listing_id)
        row = (
            await self.session.get(
                KnowledgeListing, key, with_for_update=lock, populate_existing=lock
            )
            if key
            else None
        )
        return None if row is None else _row(row)

    async def update_listing(self, listing_id: uuid.UUID, **fields: Any) -> None:
        await self.session.execute(
            update(KnowledgeListing)
            .where(KnowledgeListing.id == listing_id)
            .values(updated_at=func.now(), **fields)
        )

    async def listings_of(self, subject: str) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(KnowledgeListing)
                .where(KnowledgeListing.seller_subject == subject)
                .order_by(KnowledgeListing.updated_at.desc())
            )
        ).scalars()
        return [_row(r) for r in rows]

    async def listed_knowledge(
        self,
        *,
        q: str | None,
        category: str | None,
        limit: int,
        offset: int,
        today: date,
        seller: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        where = knowledge_on_market(today)
        if seller is not None:  # 一家小店的
            where.append(KnowledgeListing.seller_subject == seller)
        if q:
            like = f"%{q}%"
            where.append(
                or_(
                    KnowledgeListing.title.ilike(like),
                    KnowledgeListing.description.ilike(like),
                )
            )
        if category:
            where.append(
                or_(
                    KnowledgeListing.category == category,
                    KnowledgeListing.category.like(f"{category}.%"),
                )
            )
        total = (
            await self.session.execute(
                select(func.count()).select_from(KnowledgeListing).where(*where)
            )
        ).scalar_one()
        rows = (
            await self.session.execute(
                select(KnowledgeListing)
                .where(*where)
                .order_by(KnowledgeListing.updated_at.desc(), KnowledgeListing.id)
                .limit(limit)
                .offset(offset)
            )
        ).scalars()
        return [_row(r) for r in rows], int(total)

    async def pending_listings(self) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(KnowledgeListing)
                .where(KnowledgeListing.status == "pending")
                .order_by(KnowledgeListing.updated_at)
            )
        ).scalars()
        return [_row(r) for r in rows]

    async def listings_up(self) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(KnowledgeListing)
                .where(KnowledgeListing.status.in_(("pending", "listed")))
                .order_by(KnowledgeListing.updated_at, KnowledgeListing.id)
            )
        ).scalars()
        return [_row(r) for r in rows]

    async def listed_by_publisher(
        self, publisher_id: uuid.UUID, category: str | None
    ) -> list[dict[str, Any]]:
        """这个发布主体在架的知识条目；类目不给就是全部。"""
        where = [
            KnowledgeListing.publisher_id == publisher_id,
            KnowledgeListing.status.in_(("pending", "listed")),
        ]
        if category is not None:
            where.append(KnowledgeListing.category == category)
        rows = (
            await self.session.execute(select(KnowledgeListing).where(*where))
        ).scalars()
        return [_row(r) for r in rows]

    # ---------- 需求与响应 ----------
    async def add_demand(self, fields: dict[str, Any]) -> dict[str, Any]:
        row = Demand(id=uuid.uuid4(), **fields)
        self.session.add(row)
        await self.session.flush()
        await self.session.refresh(row)
        return _row(row)

    async def get_demand(
        self, demand_id: str, *, lock: bool = False
    ) -> dict[str, Any] | None:
        key = _id(demand_id)
        row = (
            await self.session.get(
                Demand, key, with_for_update=lock, populate_existing=lock
            )
            if key
            else None
        )
        return None if row is None else _row(row)

    async def update_demand(self, demand_id: uuid.UUID, **fields: Any) -> None:
        await self.session.execute(
            update(Demand)
            .where(Demand.id == demand_id)
            .values(updated_at=func.now(), **fields)
        )

    async def demands_of(self, subject: str) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(Demand)
                .where(Demand.buyer_subject == subject)
                .order_by(Demand.created_at.desc())
            )
        ).scalars()
        return [_row(r) for r in rows]

    async def open_demands(
        self,
        *,
        kind: str | None,
        q: str | None,
        today: date,
        limit: int,
        offset: int,
    ) -> tuple[list[dict[str, Any]], int]:
        # 停了的小店的需求也不在需求大厅（SDD 0018 第十一节第 7 之二小节）
        where = [
            Demand.status == "open",
            Demand.deadline >= today,
        ]
        if kind:
            where.append(Demand.kind == kind)
        if q:
            like = f"%{q}%"
            where.append(or_(Demand.title.ilike(like), Demand.problem.ilike(like)))
        total = (
            await self.session.execute(
                select(func.count()).select_from(Demand).where(*where)
            )
        ).scalar_one()
        rows = (
            await self.session.execute(
                select(Demand)
                .where(*where)
                .order_by(Demand.created_at.desc(), Demand.id)
                .limit(limit)
                .offset(offset)
            )
        ).scalars()
        return [_row(r) for r in rows], int(total)

    async def add_response(self, fields: dict[str, Any]) -> dict[str, Any]:
        row = DemandResponse(id=uuid.uuid4(), **fields)
        self.session.add(row)
        await self.session.flush()
        await self.session.refresh(row)
        return _row(row)

    async def get_response(
        self, response_id: str, *, lock: bool = False
    ) -> dict[str, Any] | None:
        key = _id(response_id)
        row = (
            await self.session.get(
                DemandResponse, key, with_for_update=lock, populate_existing=lock
            )
            if key
            else None
        )
        return None if row is None else _row(row)

    async def responses_to(self, demand_id: uuid.UUID) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(DemandResponse)
                .where(DemandResponse.demand_id == demand_id)
                .order_by(DemandResponse.created_at)
            )
        ).scalars()
        return [_row(r) for r in rows]

    async def responses_of(self, subject: str) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(DemandResponse)
                .where(DemandResponse.seller_subject == subject)
                .order_by(DemandResponse.created_at.desc())
            )
        ).scalars()
        return [_row(r) for r in rows]

    async def update_response(self, response_id: uuid.UUID, **fields: Any) -> None:
        await self.session.execute(
            update(DemandResponse)
            .where(DemandResponse.id == response_id)
            .values(**fields)
        )

    async def close_other_responses(
        self, demand_id: uuid.UUID, chosen: uuid.UUID
    ) -> None:
        await self.session.execute(
            update(DemandResponse)
            .where(
                DemandResponse.demand_id == demand_id,
                DemandResponse.id != chosen,
                DemandResponse.status == "open",
            )
            .values(status="not_chosen")
        )

    # ---------- 交易与评价 ----------
    async def pending_purchase_revocations(self) -> list[dict[str, Any]]:
        rows = await self.session.scalars(
            select(Trade)
            .where(
                Trade.kind == "knowledge", Trade.failure == "violation_revoke_pending"
            )
            .order_by(Trade.revoke_attempted_at.asc().nulls_first(), Trade.id)
            .limit(100)
        )
        return [_row(r) for r in rows]

    async def trades_for_listing(self, listing_id: str) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(Trade).where(
                    Trade.listing_ref == listing_id,
                    Trade.kind == "knowledge",
                )
            )
        ).scalars()
        return [_row(r) for r in rows]

    async def expert_trade(self, buyer: str, listing_ref: str) -> dict[str, Any] | None:
        row = (
            await self.session.execute(
                select(Trade).where(
                    Trade.buyer_subject == buyer,
                    Trade.listing_ref == listing_ref,
                    Trade.kind == "expert",
                    Trade.duplicate_of.is_(None),
                )
            )
        ).scalar_one_or_none()
        return _row(row) if row is not None else None

    async def trades_for_formal(self, method_ref_prefix: str) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(Trade).where(
                    Trade.kind.in_(("formal_expert", "formal_tool")),
                    or_(
                        Trade.listing_ref == method_ref_prefix,
                        Trade.listing_ref.like(f"{method_ref_prefix}@%"),
                    ),
                )
            )
        ).scalars()
        return [_row(r) for r in rows]

    async def add_trade(self, fields: dict[str, Any]) -> dict[str, Any]:
        if fields.get("kind") == "expert":
            trade_id = uuid.uuid4()
            await self.session.execute(
                pg_insert(Trade)
                .values(id=trade_id, **fields)
                .on_conflict_do_nothing(
                    index_elements=[Trade.buyer_subject, Trade.listing_ref],
                    index_where=(Trade.kind == "expert") & Trade.duplicate_of.is_(None),
                )
            )
            row = (
                await self.session.execute(
                    select(Trade).where(
                        Trade.buyer_subject == fields["buyer_subject"],
                        Trade.listing_ref == fields["listing_ref"],
                        Trade.kind == "expert",
                        Trade.duplicate_of.is_(None),
                    )
                )
            ).scalar_one()
            return _row(row)
        if fields.get("kind") in ("formal_expert", "formal_tool"):
            trade_id = uuid.uuid4()
            await self.session.execute(
                pg_insert(Trade)
                .values(id=trade_id, **fields)
                .on_conflict_do_nothing(
                    index_elements=[Trade.buyer_subject, Trade.listing_ref],
                    index_where=Trade.kind.in_(("formal_expert", "formal_tool")),
                )
            )
            row = (
                await self.session.execute(
                    select(Trade).where(
                        Trade.buyer_subject == fields["buyer_subject"],
                        Trade.listing_ref == fields["listing_ref"],
                        Trade.kind.in_(("formal_expert", "formal_tool")),
                    )
                )
            ).scalar_one()
            return _row(row)
        row = Trade(**({"id": uuid.uuid4()} | fields))
        self.session.add(row)
        await self.session.flush()
        await self.session.refresh(row)
        return _row(row)

    async def start_trade(self, fields: dict[str, Any]) -> dict[str, Any]:
        """落一笔带幂等键的成交；同一买家同一个键已经有了就回那一笔（并发也只有一笔）。"""
        await self.session.execute(
            pg_insert(Trade)
            .values(id=uuid.uuid4(), **fields)
            .on_conflict_do_nothing(
                index_elements=[Trade.buyer_subject, Trade.request_key],
                index_where=Trade.request_key.is_not(None),
            )
        )
        found = await self.trade_by_request(
            fields["buyer_subject"], fields["request_key"]
        )
        assert found is not None
        return found

    async def trade_by_request(
        self, buyer: str, request_key: str
    ) -> dict[str, Any] | None:
        row = (
            await self.session.execute(
                select(Trade).where(
                    Trade.buyer_subject == buyer, Trade.request_key == request_key
                )
            )
        ).scalar_one_or_none()
        if row is None:  # 换键接手时记下的新键
            row = (
                await self.session.execute(
                    select(Trade)
                    .join(TradeRequestAlias, TradeRequestAlias.trade_id == Trade.id)
                    .where(
                        TradeRequestAlias.buyer_subject == buyer,
                        TradeRequestAlias.request_key == request_key,
                    )
                )
            ).scalar_one_or_none()
        return None if row is None else _row(row)

    async def add_request_alias(
        self, buyer: str, request_key: str, trade_id: uuid.UUID
    ) -> None:
        await self.session.execute(
            pg_insert(TradeRequestAlias)
            .values(buyer_subject=buyer, request_key=request_key, trade_id=trade_id)
            .on_conflict_do_nothing()
        )

    async def granting_trade(
        self, buyer: str, request_digest: str
    ) -> dict[str, Any] | None:
        """这个买家同样参数、还没办完的那一笔（换了幂等键重来时接着做）。"""
        row = (
            await self.session.execute(
                select(Trade)
                .where(
                    Trade.buyer_subject == buyer,
                    Trade.request_digest == request_digest,
                    Trade.status == "granting",
                )
                .order_by(Trade.created_at)
                .limit(1)
            )
        ).scalar_one_or_none()
        return None if row is None else _row(row)

    async def update_trade(self, trade_id: uuid.UUID, **fields: Any) -> None:
        await self.session.execute(
            update(Trade).where(Trade.id == trade_id).values(**fields)
        )

    async def get_trade(
        self, trade_id: str | uuid.UUID, *, for_update: bool = False
    ) -> dict[str, Any] | None:
        key = _id(trade_id)
        if key is None:
            return None
        row = await self.session.get(
            Trade, key, with_for_update=for_update, populate_existing=for_update
        )
        return None if row is None else _row(row)

    async def trades(
        self,
        *,
        buyer: str | None = None,
        seller: str | None = None,
        limit: int = 200,
        offset: int = 0,
        granting: bool = False,
    ) -> list[dict[str, Any]]:
        where = [] if granting else [Trade.status != "granting"]
        if buyer is not None:
            where.append(Trade.buyer_subject == buyer)
        if seller is not None:
            where.append(Trade.seller_subject == seller)
        rows = (
            await self.session.execute(
                select(Trade)
                .where(*where)
                .order_by(Trade.created_at.desc(), Trade.id)
                .limit(limit)
                .offset(offset)
            )
        ).scalars()
        return [_row(r) for r in rows]

    async def bought_without_resale(self, buyer: str) -> set[str]:
        """这个人买来、不许转卖的知识的内容摘要（上架时不许拿它们再卖）。

        按成交那一刻卖家写的算，不按条目现在的勾选（Fable 评审 P2-16）；办到一半的
        也算。
        """
        rows = (
            await self.session.execute(
                select(Trade.granted).where(
                    Trade.buyer_subject == buyer,
                    Trade.kind == "knowledge",
                    Trade.resale_allowed.is_not(True),
                )
            )
        ).scalars()
        return {
            item["sha256"]
            for granted in rows
            for item in granted or []
            if item.get("sha256")
        }

    async def add_review(self, fields: dict[str, Any]) -> dict[str, Any]:
        row = TradeReview(**fields)
        self.session.add(row)
        await self.session.flush()
        await self.session.refresh(row)
        return _row(row)

    async def get_review(self, trade_id: uuid.UUID) -> dict[str, Any] | None:
        row = await self.session.get(TradeReview, trade_id)
        return None if row is None else _row(row)

    async def update_review(self, trade_id: uuid.UUID, **fields: Any) -> None:
        await self.session.execute(
            update(TradeReview).where(TradeReview.trade_id == trade_id).values(**fields)
        )

    async def reviews_for(self, listing_prefix: str) -> list[dict[str, Any]]:
        """一个条目的评价：知识按条目编号；专家按「专家编号@」开头（各版本合起来）。"""
        rows = (
            await self.session.execute(
                select(TradeReview, Trade)
                .join(Trade, Trade.id == TradeReview.trade_id)
                .where(
                    or_(
                        Trade.listing_ref == listing_prefix,
                        Trade.listing_ref.like(f"{listing_prefix}@%"),
                    )
                )
                .order_by(TradeReview.created_at.desc())
            )
        ).all()
        return [
            {**_row(review), "listing_ref": trade.listing_ref} for review, trade in rows
        ]

    # ---------- 留言 ----------
    async def add_message(self, fields: dict[str, Any]) -> dict[str, Any]:
        row = MarketMessage(id=uuid.uuid4(), **fields)
        self.session.add(row)
        await self.session.flush()
        await self.session.refresh(row)
        return _row(row)

    async def messages(
        self, thread_kind: str, thread_id: uuid.UUID
    ) -> list[dict[str, Any]]:
        rows = (
            await self.session.execute(
                select(MarketMessage)
                .where(
                    MarketMessage.thread_kind == thread_kind,
                    MarketMessage.thread_id == thread_id,
                    MarketMessage.hidden.is_(False),
                )
                .order_by(MarketMessage.created_at, MarketMessage.id)
            )
        ).scalars()
        return [_row(r) for r in rows]

    async def get_message(self, message_id: str) -> dict[str, Any] | None:
        key = _id(message_id)
        row = await self.session.get(MarketMessage, key) if key else None
        return None if row is None else _row(row)

    async def hide_message(self, message_id: uuid.UUID) -> None:
        await self.session.execute(
            update(MarketMessage)
            .where(MarketMessage.id == message_id)
            .values(hidden=True)
        )

    # ---------- 驻场规则、举报 ----------
    async def current_rules(self) -> dict[str, Any] | None:
        row = (
            await self.session.execute(
                select(HouseRules).order_by(HouseRules.version.desc()).limit(1)
            )
        ).scalar_one_or_none()
        return None if row is None else _row(row)

    async def add_rules(self, body: str, created_by: str) -> dict[str, Any]:
        # Serialize the first version as well as later appends; readers can still read.
        await self.session.execute(
            text("LOCK TABLE house_rules IN SHARE ROW EXCLUSIVE MODE")
        )
        current = await self.current_rules()
        row = HouseRules(
            version=(current["version"] if current else 0) + 1,
            body=body,
            created_by=created_by,
        )
        self.session.add(row)
        await self.session.flush()
        await self.session.refresh(row)
        return _row(row)

    async def add_report(self, fields: dict[str, Any]) -> dict[str, Any]:
        row = MarketReport(id=uuid.uuid4(), **fields)
        self.session.add(row)
        await self.session.flush()
        await self.session.refresh(row)
        return _row(row)

    async def get_report(
        self, report_id: str, *, for_update: bool = False
    ) -> dict[str, Any] | None:
        key = _id(report_id)
        row = (
            await self.session.get(
                MarketReport,
                key,
                with_for_update=for_update,
                populate_existing=for_update,
            )
            if key
            else None
        )
        return None if row is None else _row(row)

    async def reports(self, status: str | None) -> list[dict[str, Any]]:
        query = select(MarketReport).order_by(MarketReport.created_at)
        if status:
            query = query.where(MarketReport.status == status)
        rows = (await self.session.execute(query)).scalars()
        return [_row(r) for r in rows]

    async def update_report(self, report_id: uuid.UUID, **fields: Any) -> None:
        await self.session.execute(
            update(MarketReport).where(MarketReport.id == report_id).values(**fields)
        )
