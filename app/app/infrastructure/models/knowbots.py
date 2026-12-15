"""分身与它的版本（SDD 0027）。版本只插不改；停用只改状态。"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.models.base import Base, TimestampMixin


class Knowbot(TimestampMixin, Base):
    __tablename__ = "knowbot"

    # 由应用生成（模板不装 uuid-ossp）
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)

    owner_subject: Mapped[str] = mapped_column(String(512), nullable=False)
    # knowlab 那边这个分身的稳定引用；同一个引用永远是同一个分身
    source_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    tagline: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    current_version: Mapped[str | None] = mapped_column(String(16))
    # 专家目录（SDD 0032）：类目、可见范围（自用 / 公开）、发布主体（公开才有）
    category: Mapped[str] = mapped_column(
        String(64), nullable=False, default="uncategorized"
    )
    visibility: Mapped[str] = mapped_column(
        String(16), nullable=False, default="private"
    )
    publisher_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("publisher.id", ondelete="RESTRICT")
    )
    # 供需市场（SDD 0018 第十一节）：每次请的价格（空是免费）、上架审核
    price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    listing_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="self"
    )
    listing_review_note: Mapped[str | None] = mapped_column(Text)
    listing_reviewed_by: Mapped[str | None] = mapped_column(String(512))
    listing_reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )

    __table_args__ = (
        UniqueConstraint("source_ref", name="uq_knowbot_source_ref"),
        CheckConstraint(
            "listing_status IN ('self', 'pending', 'public', 'rejected', 'taken_down')",
            name="ck_knowbot_listing_status",
        ),
        Index("ix_knowbot_owner_subject", "owner_subject"),
        CheckConstraint(
            "visibility IN ('private', 'public')", name="ck_knowbot_visibility"
        ),
        CheckConstraint(
            "visibility = 'private' OR publisher_id IS NOT NULL",
            name="ck_knowbot_public_has_publisher",
        ),
        CheckConstraint(
            "visibility = 'private' OR category <> 'uncategorized'",
            name="ck_knowbot_public_has_category",
        ),
    )


class Publisher(TimestampMixin, Base):
    """发布主体：个人或非个人（SDD 0032，照腾讯 WorkBuddy 开放平台）。

    现在不开放入驻。"""

    __tablename__ = "publisher"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    real_name_verified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    credit_code: Mapped[str | None] = mapped_column(String(32))
    # 供需市场（SDD 0018 第十一节第 5 小节）：按用户一条，运营审过才算实名
    owner_subject: Mapped[str | None] = mapped_column(String(512))
    review_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending"
    )
    review_note: Mapped[str | None] = mapped_column(Text)
    reviewed_by: Mapped[str | None] = mapped_column(String(512))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    real_name: Mapped[str | None] = mapped_column(String(100))
    id_number_masked: Mapped[str | None] = mapped_column(String(32))
    id_number_hash: Mapped[str | None] = mapped_column(String(64))
    legal_person: Mapped[str | None] = mapped_column(String(100))
    contact_name: Mapped[str | None] = mapped_column(String(100))

    __table_args__ = (
        CheckConstraint(
            "kind IN ('individual', 'organization')", name="ck_publisher_kind"
        ),
        CheckConstraint(
            "review_status IN ('pending', 'approved', 'rejected', 'revoked')",
            name="ck_publisher_review_status",
        ),
    )


class PublisherLicense(Base):
    """发布主体按类目的资质；审核通过、未过期才算数。现在不开放上传。"""

    __tablename__ = "publisher_license"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    publisher_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("publisher.id", ondelete="RESTRICT"),
        nullable=False,
    )
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    license_name: Mapped[str] = mapped_column(String(200), nullable=False)
    license_no: Mapped[str] = mapped_column(String(100), nullable=False)
    valid_until: Mapped[date | None] = mapped_column(Date)
    review_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending"
    )
    reviewed_by: Mapped[str | None] = mapped_column(String(512))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # 证照照片、审核说明、到期前提醒过的时间（SDD 0018 第十一节第 5 小节）
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("publisher_document.id", ondelete="SET NULL")
    )
    review_note: Mapped[str | None] = mapped_column(Text)
    reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "review_status IN ('pending', 'approved', 'rejected', 'revoked')",
            name="ck_publisher_license_review_status",
        ),
        Index("ix_publisher_license_publisher_category", "publisher_id", "category"),
    )


class KnowbotVersion(Base):
    __tablename__ = "knowbot_version"

    knowbot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("knowbot.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    version: Mapped[str] = mapped_column(String(16), primary_key=True)
    digest: Mapped[str] = mapped_column(String(80), nullable=False)
    manifest: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    delivery_options: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    delivery_id: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    delivered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # knowlab 运营把这一版审成「公开」的才给别人看、给别人请（Fable 评审 P2-2）
    public_allowed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # 待处理（held）的原因与时刻：所绑数据失效（0043 第 4.3 节，迁移 20261030_0013）
    held_reason: Mapped[str | None] = mapped_column(String(32))
    held_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("delivery_id", name="uq_knowbot_version_delivery_id"),
        CheckConstraint(
            "status IN ('active', 'held', 'stopped')",
            name="ck_knowbot_version_status",
        ),
        CheckConstraint(
            "(status = 'held') = (held_reason IS NOT NULL)",
            name="ck_knowbot_version_held_reason",
        ),
    )


class KnowbotUnlistedVersion(Base):
    """knowlab 测试通过、没上架的那几版的结局（SDD 0037 第三节）：详情页写明空号那一版。

    knowlab 按版本逐条交来；只记结局（用户不要 / 运营审核没过），理由在 knowlab。
    """

    __tablename__ = "knowbot_unlisted_version"

    source_ref: Mapped[str] = mapped_column(String(128), primary_key=True)
    version: Mapped[str] = mapped_column(String(16), primary_key=True)
    owner_subject: Mapped[str] = mapped_column(String(512), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "outcome IN ('declined', 'rejected')",
            name="ck_knowbot_unlisted_version_outcome",
        ),
    )
