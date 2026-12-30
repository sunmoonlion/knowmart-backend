"""供需市场在真 PostgreSQL 上（SDD 0018 第十一节）：发布主体与资质、专家与知识两种供给、
需求与响应、成交与评价、留言、举报、定时活、驻场规则。"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import text

from app.application.errors.exceptions import (
    AppException,
    BadRequestError,
    ConcurrencyConflictError,
    NotFoundError,
    ServiceUnavailableError,
)
from app.application.services.expert_catalog import ExpertCatalog
from app.application.services.knowbot_service import KnowbotService
from app.application.services.market import MarketAdmin, MarketService
from app.domain.market import (
    BuyIn,
    DemandIn,
    ExpertListingIn,
    FormalListingIn,
    FormalPlanningWindow,
    KnowledgeListingIn,
    LicenseIn,
    MessageIn,
    OfferIn,
    PublisherIn,
    ReplyIn,
    ReportDecision,
    ReportIn,
    ResponseIn,
    ReviewDecision,
    ReviewIn,
    RevokeIn,
    hash_id,
)
from app.infrastructure.repositories.knowbots import SqlKnowbotRepository
from app.infrastructure.repositories.market import SqlMarketRepository
from tests.knowbot_fakes import AllShareable, manifest
from tests.test_knowbot_repository_db import OWNER, db, deliver  # noqa: F401

SELLER = OWNER
BUYER = "8b1f5c1e-0000-4000-8000-000000000002"
OTHER = "8b1f5c1e-0000-4000-8000-000000000003"
OPS = "ops-1"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100
NOW = datetime(2026, 10, 23, 12, tzinfo=UTC)


class Vault:
    """knowbase 的替身（user-data/v2）：卖家交给 knowmart 的资料（knowmart 栏），成交时
    给买家建使用权（不复制）。"""

    def __init__(self) -> None:
        self.offered = {
            "d1": {
                "name": "行业数据 2024.xlsx",
                "media_type": "application/vnd.ms-excel",
                "size_bytes": 10,
                "sha256": "a" * 64,
                "sellable": True,
            },
            "d2": {
                "name": "样张.csv",
                "media_type": "text/csv",
                "size_bytes": 4,
                "sha256": "b" * 64,
                "sellable": True,
            },
        }
        self.purchases: list[dict[str, Any]] = []  # 新建的使用权
        self.holdings: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.fail_on: list[str] = []  # 建这几份时依次失败一次
        self.gone: set[str] = set()  # 卖家删了的
        self.lowered: set[str] = set()  # 卖家上架后改低了许可的

    async def materials(self, user_token: str) -> list[dict[str, Any]]:
        return [{"material_id": k, **v} for k, v in self.offered.items()]

    async def revoke_purchase(self, **terms):
        self.holdings.pop(
            (terms["buyer"], terms["material_id"], terms["transaction_ref"]), None
        )

    async def purchase_locations(self, role, items):
        return {
            row["transaction_ref"]: str(
                uuid.uuid5(uuid.NAMESPACE_URL, role + row["transaction_ref"])
            )
            if (row["buyer"], row["material_id"], row["transaction_ref"])
            in self.holdings
            else None
            for row in items
        }

    async def purchase(self, **kw: Any) -> dict[str, Any]:
        """同 knowbase：按买家、资料与交易编号幂等，重发回已建的那条。"""
        material = kw["material_id"]
        if material in self.fail_on:
            self.fail_on.remove(material)
            raise ServiceUnavailableError("knowbase down", code="knowbase_unavailable")
        if material in self.gone:
            raise NotFoundError("gone", code="item_gone")
        if material in self.lowered:
            raise ConcurrencyConflictError("lowered", code="item_not_for_sale")
        key = (kw["buyer"], material, kw["transaction_ref"])
        if key not in self.holdings:
            self.purchases.append(kw)
            self.holdings[key] = {
                "material_id": material,
                "buyer": kw["buyer"],
                "version_no": self.offered[material].get("version_no", 1),
                "sha256": self.offered[material]["sha256"],
                "license": "sale" if kw["resale_allowed"] else "self",
            }
        return self.holdings[key]


async def token() -> str:
    return "user-token"


class World:
    def __init__(self, db, vault: Vault) -> None:  # noqa: F811
        self.db = db
        self.vault = vault
        self.now = NOW
        self.id_hash_key = "test-only-id-hash-key"

    def svc(self, session) -> MarketService:  # type: ignore[no-untyped-def]
        return MarketService(
            SqlMarketRepository(session),
            SqlKnowbotRepository(session),
            self.vault,
            id_hash_key=self.id_hash_key,
            now=lambda: self.now,
        )

    def admin(self, session) -> MarketAdmin:  # type: ignore[no-untyped-def]
        return MarketAdmin(SqlMarketRepository(session), now=lambda: self.now)

    async def run(self, work):  # type: ignore[no-untyped-def]
        async with self.db() as session:
            return await work(self.svc(session), self.admin(session))


@pytest.fixture
async def world(db):  # noqa: F811
    from tests.shop_accounts import register_customers

    await register_customers(db)
    return World(db, Vault())


async def approved_publisher(world: World, subject: str = SELLER) -> str:
    async def work(svc: MarketService, admin: MarketAdmin):
        mine = await svc.save_publisher(
            subject,
            PublisherIn(
                kind="individual",
                name="张三工作室",
                real_name="张三",
                id_number="11010519491231002X",
            ),
        )
        await svc.add_document(subject, "id_front", "image/png", PNG)
        await admin.decide_publisher(
            mine["publisher"]["publisher_id"], ReviewDecision(approve=True), OPS
        )
        return mine["publisher"]["publisher_id"]

    return await world.run(work)


# ---------- 发布主体与资质 ----------


async def test_a_publisher_is_reviewed_before_it_counts(world: World) -> None:
    async def work(svc: MarketService, admin: MarketAdmin):
        mine = await svc.save_publisher(
            SELLER,
            PublisherIn(
                kind="individual",
                name="张三工作室",
                real_name="张三",
                id_number="11010519491231002x",
            ),
        )
        p = mine["publisher"]
        assert (
            p["review_status"] == "pending"
            and p["id_number_masked"] == "110***********002X"
        )
        assert "id_number_hash" not in p and p["real_name_verified"] is False
        # 同一个身份证号别的账号不能再用
        with pytest.raises(ConcurrencyConflictError):
            await svc.save_publisher(
                OTHER,
                PublisherIn(
                    kind="individual",
                    name="冒用",
                    real_name="李四",
                    id_number="11010519491231002X",
                ),
            )
        with pytest.raises(BadRequestError):
            await svc.add_document(SELLER, "id_front", "image/gif", PNG)
        doc = await svc.add_document(SELLER, "id_front", "image/png", PNG)
        assert {"publishers", "licenses", "approved_publishers"}.isdisjoint(
            await admin.queue()
        )
        mine = await svc.my_publisher(SELLER)
        assert mine["publisher"]["publisher_id"] == p["publisher_id"]
        assert mine["documents"][0]["document_id"] == doc["document_id"]
        assert (await admin.document(doc["document_id"]))["content"] == PNG
        with pytest.raises(PydanticValidationError):  # 不通过要写理由
            ReviewDecision(approve=False)
        await admin.decide_publisher(
            p["publisher_id"], ReviewDecision(approve=True), OPS
        )
        after = (await svc.my_publisher(SELLER))["publisher"]
        assert (
            after["review_status"] == "approved" and after["real_name_verified"] is True
        )
        # 要证照的类目：传证照、审过才算
        license_doc = await svc.add_document(
            SELLER, "license", "application/pdf", b"%PDF-1"
        )
        lic = await svc.add_license(
            SELLER,
            LicenseIn(
                category="finance.securities_advisory",
                license_name="经营证券期货业务许可证",
                license_no="000001",
                valid_until=date(2027, 1, 1),
                document_id=license_doc["document_id"],
            ),
        )
        assert lic["review_status"] == "pending"
        await admin.decide_license(lic["license_id"], ReviewDecision(approve=True), OPS)
        with pytest.raises(BadRequestError):  # 不要证照的类目不收证照
            await svc.add_license(
                SELLER,
                LicenseIn(
                    category="tools.office",
                    license_name="x",
                    license_no="1",
                    document_id=license_doc["document_id"],
                ),
            )

    await world.run(work)


# ---------- 专家条目 ----------


async def test_reviewed_expert_is_visible_without_recording_a_trade(
    world: World,
    db,  # noqa: F811
) -> None:
    bot = (await deliver(db, "delivery-0101", manifest(), public=True)).knowbot_id
    async with db() as session:
        await session.execute(
            text("update knowbot set category = :c where id = :i"),
            {"c": "tools.office", "i": bot},
        )
        await session.commit()

    async def no_publisher(svc: MarketService, admin: MarketAdmin):
        with pytest.raises(BadRequestError) as refused:
            await svc.set_expert_listing(
                SELLER,
                str(bot),
                ExpertListingIn(visibility="public", price=Decimal("9.9")),
            )
        assert refused.value.code == "publisher_required"

    await world.run(no_publisher)
    await approved_publisher(world)

    async def go_public(svc: MarketService, admin: MarketAdmin):
        assert [e["knowbot_id"] for e in await svc.my_experts(SELLER)] == [str(bot)]
        assert (await svc.my_experts(SELLER))[0]["held"] == []
        listing = await svc.set_expert_listing(
            SELLER,
            str(bot),
            ExpertListingIn(visibility="public", price=Decimal("9.90")),
        )
        assert (listing["listing_status"], listing["visibility"], listing["price"]) == (
            "pending",
            "private",
            "9.90",
        )
        assert [e["knowbot_id"] for e in (await admin.queue())["experts"]] == [str(bot)]
        await admin.decide_expert(str(bot), ReviewDecision(approve=True), OPS)

    await world.run(go_public)
    async with db() as session:
        knowbots = ExpertCatalog(SqlKnowbotRepository(session), public_market=True)
        found = await knowbots.detail(BUYER, str(bot), "1")
        assert found["version"] == "1"
        closed = ExpertCatalog(SqlKnowbotRepository(session), public_market=False)
        with pytest.raises(NotFoundError):  # 平台没开公开：别人请不了
            await closed.detail(BUYER, str(bot), "1")

    async def trade(svc: MarketService, admin: MarketAdmin):
        # 「找专家」看的（decisions 10-29「AI 请专家」）：公开信息、价格、免不免费请
        seen = [{"knowbot_id": str(bot), "version": "1", "owned": False}]
        [entry] = await svc.expert_terms(BUYER, seen)
        assert (entry["knowbot_id"], entry["version"], entry["owned"]) == (
            str(bot),
            "1",
            False,
        )
        assert (entry["price"], entry["free"]) == ("9.90", False)
        assert not await svc.my_trades(BUYER, "buyer")
        # Seed a receipt for review/reply checks. Browsing can no longer issue it.
        from app.infrastructure.models.market import Trade

        async with db() as session, session.begin():
            session.add(
                Trade(
                    id=uuid.uuid4(),
                    kind="expert",
                    buyer_subject=BUYER,
                    seller_subject=SELLER,
                    listing_ref=f"{bot}@1",
                    title="Test",
                    price=Decimal("9.90"),
                )
            )
        [made] = await svc.my_trades(BUYER, "buyer")
        assert made["price"] == "9.90" and made["listing_ref"] == f"{bot}@1"
        assert (await svc.expert_terms(BUYER, seen))[0]["free"] is True
        await svc.review(BUYER, made["trade_id"], ReviewIn(rating=4, text="好用"))
        with pytest.raises(ConcurrencyConflictError):
            await svc.review(BUYER, made["trade_id"], ReviewIn(rating=5))
        await svc.reply(SELLER, made["trade_id"], ReplyIn(reply="谢谢"))
        market = await svc.expert_market(str(bot))
        assert market["rating"] == {"count": 1, "average": 4.0}
        assert market["reviews"][0]["reply"] == "谢谢"
        # 平台下架：不再公开
        await admin.take_down("expert", f"{bot}@1", "被举报核实", OPS)

    await world.run(trade)

    async def on_hold(svc: MarketService, admin: MarketAdmin):
        # 所绑数据失效转待处理：作者在「我的专家」看得到原因，别人找不到这一版
        async with db() as session:
            repo = SqlKnowbotRepository(session)
            async with repo.transaction():
                await repo.hold_version(bot, "1", "binding_deleted", NOW)
            catalog = ExpertCatalog(repo, public_market=True, now=lambda: NOW)
            with pytest.raises(NotFoundError):
                await catalog.detail(BUYER, str(bot), "1")
            assert (await catalog.detail(SELLER, str(bot), "1"))["versions"][0][
                "status"
            ] == "held"
        [mine] = await svc.my_experts(SELLER)
        assert [(h["version"], h["reason"]) for h in mine["held"]] == [
            ("1", "binding_deleted")
        ]

    await world.run(on_hold)
    async with db() as session:
        knowbots = ExpertCatalog(SqlKnowbotRepository(session), public_market=True)
        with pytest.raises(NotFoundError):
            await knowbots.detail(BUYER, str(bot), "1")


async def test_knowlab_asks_public_on_delivery_only_qualified_go_to_review(
    world: World,
    db,  # noqa: F811
) -> None:
    bot = (await deliver(db, "delivery-0201", manifest())).knowbot_id
    async with db() as session:
        await session.execute(
            text("update knowbot set category = :c where id = :i"),
            {"c": "tools.office", "i": bot},
        )
        await session.commit()

    async def ask(svc: MarketService, admin: MarketAdmin) -> str:
        return await svc.ask_public_on_delivery(SELLER, str(bot))

    assert await world.run(ask) == "not_qualified"  # 没有发布主体：留自用，照实回
    await approved_publisher(world)
    assert await world.run(ask) == "pending"
    assert await world.run(ask) == "pending"

    async def others(svc: MarketService, admin: MarketAdmin) -> None:
        with pytest.raises(NotFoundError):
            await svc.ask_public_on_delivery(OTHER, str(bot))
        assert [e["knowbot_id"] for e in (await admin.queue())["experts"]] == [str(bot)]

    await world.run(others)


@pytest.mark.parametrize(
    ("category", "status"),
    [
        ("tools.office", "public"),
        ("tools.calculator", "pending"),
        ("finance.securities_advisory", "not_qualified"),
    ],
)
async def test_new_delivery_rechecks_category_before_reusing_public_listing(
    world: World,
    db,  # noqa: F811
    category: str,
    status: str,
) -> None:
    bot = (await deliver(db, "category-v1", manifest(), public=True)).knowbot_id
    await approved_publisher(world)

    async def publish(svc: MarketService, admin: MarketAdmin):
        await svc.set_expert_listing(
            SELLER,
            str(bot),
            ExpertListingIn(visibility="public", category="tools.office"),
        )
        await admin.decide_expert(str(bot), ReviewDecision(approve=True), OPS)

    await world.run(publish)
    async with db() as session:
        svc = KnowbotService(SqlKnowbotRepository(session), bindings=AllShareable())
        await svc.deliver(
            delivery_id="category-v2",
            owner_subject=SELLER,
            knowbot_ref="lab-bot-1",
            manifest=manifest("2"),
            request_public=True,
            category=category,
        )

    async def check(svc: MarketService, admin: MarketAdmin):
        assert await svc.ask_public_on_delivery(SELLER, str(bot)) == status
        row = await svc.repo.get_knowbot(str(bot))
        assert row["visibility"] == ("public" if status == "public" else "private")
        assert row["listing_status"] == (
            "self" if status == "not_qualified" else status
        )

    await world.run(check)
    async with db() as session:
        svc = ExpertCatalog(SqlKnowbotRepository(session), public_market=True)
        # 保留作者使用和不可变版本；其他用户必须等新类目审核完成。
        assert (await svc.detail(SELLER, str(bot), "2"))["name"] == manifest("2")[
            "name"
        ]
        if status == "public":
            await svc.detail(BUYER, str(bot), "2")
        else:
            with pytest.raises(NotFoundError):
                await svc.detail(BUYER, str(bot), "2")


@pytest.mark.parametrize("old_status", ["pending", "public", "taken_down"])
async def test_public_delivery_rejects_stale_qualification_without_reviving_takedown(
    world: World,
    db,  # noqa: F811
    old_status: str,
) -> None:
    bot = (await deliver(db, "stale-listing", manifest(), public=True)).knowbot_id
    publisher = await approved_publisher(world)
    # 复现旧版已留下的错误状态：条目声称公开，但当前类目没有许可。
    async with db() as session:
        await session.execute(
            text(
                "UPDATE knowbot SET category='finance.securities_advisory', "
                "publisher_id=:p, listing_status=:s, visibility=:v WHERE id=:i"
            ),
            {
                "p": publisher,
                "s": old_status,
                "v": "public" if old_status == "public" else "private",
                "i": bot,
            },
        )
        await session.commit()

    async def check(svc: MarketService, admin: MarketAdmin):
        expected = "taken_down" if old_status == "taken_down" else "not_qualified"
        assert await svc.ask_public_on_delivery(SELLER, str(bot)) == expected
        row = await svc.repo.get_knowbot(str(bot))
        assert row["visibility"] == "private"
        assert row["listing_status"] == (
            "taken_down" if old_status == "taken_down" else "self"
        )

    await world.run(check)


async def test_owner_changing_public_category_requires_new_listing_review(
    world: World,
    db,  # noqa: F811
) -> None:
    bot = (await deliver(db, "owner-category", manifest(), public=True)).knowbot_id
    await approved_publisher(world)

    async def change(svc: MarketService, admin: MarketAdmin):
        await svc.set_expert_listing(
            SELLER,
            str(bot),
            ExpertListingIn(visibility="public", category="tools.office"),
        )
        await admin.decide_expert(str(bot), ReviewDecision(approve=True), OPS)
        row = await svc.set_expert_listing(
            SELLER,
            str(bot),
            ExpertListingIn(visibility="public", category="tools.calculator"),
        )
        assert (row["listing_status"], row["visibility"]) == ("pending", "private")
        await admin.decide_expert(str(bot), ReviewDecision(approve=True), OPS)

    await world.run(change)
    async with db() as session:
        await ExpertCatalog(SqlKnowbotRepository(session), public_market=True).detail(
            BUYER, str(bot), "1"
        )


# ---------- 知识条目、需求与响应 ----------


def knowledge(**over: Any) -> KnowledgeListingIn:
    body: dict[str, Any] = {
        "title": "2024 行业数据",
        "category": "tools.lookup",
        "description": "一份表，覆盖 2024 年各月",
        "items": [{"item_id": "d1"}],
        "sample": "月份,销量\n1,10",
        "rights_statement": "我自己整理，有权出售",
        "price": "50",
    }
    return KnowledgeListingIn.model_validate(body | over)


async def test_an_expert_without_a_category_gets_one_when_going_public(
    world: World,
    db,  # noqa: F811
) -> None:
    """knowlab 交来的专家起初没有类目：交付时照实回 category_needed；卖家申请公开时选
    类目；被平台下架的点「只自用」也不冲掉下架（Fable 评审 P2-1、P2-10）。"""
    bot = (await deliver(db, "delivery-0401", manifest(), ref="knowlab-r4")).knowbot_id
    await approved_publisher(world)

    async def ask(svc: MarketService, admin: MarketAdmin) -> str:
        return await svc.ask_public_on_delivery(SELLER, str(bot))

    assert await world.run(ask) == "category_needed"

    async def go_public(svc: MarketService, admin: MarketAdmin) -> None:
        with pytest.raises(BadRequestError) as refused:
            await svc.set_expert_listing(
                SELLER, str(bot), ExpertListingIn(visibility="public")
            )
        assert refused.value.code == "category_invalid"
        listing = await svc.set_expert_listing(
            SELLER,
            str(bot),
            ExpertListingIn(visibility="public", category="tools.office"),
        )
        assert listing["listing_status"] == "pending"
        mine = {e["knowbot_id"]: e for e in await svc.my_experts(SELLER)}
        assert mine[str(bot)]["category"]["code"] == "tools.office"
        await admin.take_down("expert", f"{bot}@1", "被举报核实", OPS)
        kept = await svc.set_expert_listing(
            SELLER, str(bot), ExpertListingIn(visibility="private")
        )
        assert kept["listing_status"] == "taken_down"

    await world.run(go_public)


async def test_knowledge_is_reviewed_listed_bought_and_not_resold(world: World) -> None:
    async def draft(svc: MarketService, admin: MarketAdmin):
        made = await svc.create_listing(SELLER, knowledge(), token)
        assert made["status"] == "draft" and made["items"][0]["item_id"] == "d1"
        assert [m["material_id"] for m in await svc.materials(token)] == ["d1", "d2"]
        # 不是交给 knowmart 的、不许出售的（不是自己的、许可不是「可以出售」）都不能上架
        with pytest.raises(NotFoundError) as missing:
            await svc.create_listing(
                SELLER, knowledge(items=[{"item_id": "nope"}]), token
            )
        assert missing.value.code == "item_not_found"
        world.vault.offered["d3"] = {
            **world.vault.offered["d2"],
            "sha256": "c" * 64,
            "sellable": False,
        }
        with pytest.raises(BadRequestError) as unsellable:
            await svc.create_listing(
                SELLER, knowledge(items=[{"item_id": "d3"}]), token
            )
        assert unsellable.value.code == "item_not_for_sale"
        with pytest.raises(BadRequestError) as refused:
            await svc.submit_listing(SELLER, made["listing_id"])
        assert refused.value.code == "publisher_required"
        return made["listing_id"]

    listing_id = await world.run(draft)
    await approved_publisher(world)

    async def review(svc: MarketService, admin: MarketAdmin):
        assert (await svc.submit_listing(SELLER, listing_id))["status"] == "pending"
        with pytest.raises(NotFoundError):  # 审过之前别人看不到
            await svc.listing(BUYER, listing_id)
        queue = await admin.queue()
        assert [k["listing_id"] for k in queue["knowledge"]] == [listing_id]
        await admin.decide_listing(listing_id, ReviewDecision(approve=True), OPS)
        market = await svc.knowledge_market(q="行业", category="tools", page=1)
        assert [i["listing_id"] for i in market["items"]] == [listing_id]
        assert (
            "item_id" not in market["items"][0]["items"][0]
        )  # 买家看不到卖家的资料编号

    await world.run(review)

    async def buy(svc: MarketService, admin: MarketAdmin):
        with pytest.raises(BadRequestError):
            await svc.buy(SELLER, listing_id, BuyIn(request_id="buy-0001"))
        trade = await svc.buy(BUYER, listing_id, BuyIn(request_id="buy-0002"))
        # 资料不分区（user-data/v2）：新成交不记放进哪个应用
        assert (trade["kind"], trade["price"], trade["target_app"]) == (
            "knowledge",
            "50.00",
            None,
        )
        # 使用权建在卖家那份资料上，不复制
        assert [c["item_id"] for c in trade["granted"]] == ["d1"]
        assert world.vault.purchases[0]["buyer"] == BUYER
        assert world.vault.purchases[0]["material_id"] == "d1"
        assert [t["trade_id"] for t in await svc.my_trades(BUYER, "buyer")] == [
            trade["trade_id"]
        ]
        assert [t["trade_id"] for t in await svc.my_trades(SELLER, "seller")] == [
            trade["trade_id"]
        ]
        # 买来、不许转卖的：下载了再传的同样内容（按摘要）拿来上架不行
        with pytest.raises(BadRequestError) as refused:
            await svc.create_listing(BUYER, knowledge(), token)
        assert refused.value.code == "resale_not_allowed"
        # 建使用权时带上「不许转卖」；卖家事后改勾也不影响已买的（按成交那一刻，P2-16）
        assert world.vault.purchases[0]["resale_allowed"] is False
        await svc.repo.update_listing(listing_id, resale_allowed=True)
        with pytest.raises(BadRequestError):
            await svc.create_listing(BUYER, knowledge(), token)
        # 卖家下架：买家那份照旧在（成交记录还在）
        assert (await svc.delist_listing(SELLER, listing_id))["status"] == "delisted"
        assert len(await svc.my_trades(BUYER, "buyer")) == 1

    await world.run(buy)


async def _edit_publisher(world: World) -> None:
    """卖家改了主体资料：回到待审、不算实名。"""

    async def work(svc: MarketService, admin: MarketAdmin) -> None:
        await svc.save_publisher(
            SELLER,
            PublisherIn(
                kind="individual",
                name="张三工作室（改名）",
                real_name="张三",
                id_number="11010519491231002X",
            ),
        )

    await world.run(work)


async def _reapprove(world: World, publisher_id: str) -> None:
    async def work(svc: MarketService, admin: MarketAdmin) -> None:
        await admin.decide_publisher(publisher_id, ReviewDecision(approve=True), OPS)

    await world.run(work)


async def test_knowledge_needs_a_qualified_seller_when_approved_and_bought(
    world: World,
) -> None:
    """资格不只在提交时核：运营批准、市场列出、买的那一刻都现核（Astra 评审 F06）。"""
    publisher_id = await approved_publisher(world)

    async def submit(svc: MarketService, admin: MarketAdmin) -> str:
        made = await svc.create_listing(SELLER, knowledge(), token)
        await svc.submit_listing(SELLER, made["listing_id"])
        return made["listing_id"]

    listing_id = await world.run(submit)
    await _edit_publisher(world)

    async def approve(svc: MarketService, admin: MarketAdmin) -> None:
        await admin.decide_listing(listing_id, ReviewDecision(approve=True), OPS)

    with pytest.raises(ConcurrencyConflictError) as refused:
        await world.run(approve)
    assert refused.value.code == "publisher_not_qualified"
    await _reapprove(world, publisher_id)
    await world.run(approve)
    await _edit_publisher(world)

    async def unqualified(svc: MarketService, admin: MarketAdmin) -> None:
        market = await svc.knowledge_market(q=None, category=None, page=1)
        assert market["items"] == [] and market["total"] == 0
        with pytest.raises(ConcurrencyConflictError) as refused:
            await svc.buy(BUYER, listing_id, BuyIn(request_id="buy-0003"))
        assert refused.value.code == "listing_unavailable"
        assert world.vault.purchases == []

    await world.run(unqualified)
    await _reapprove(world, publisher_id)

    async def again(svc: MarketService, admin: MarketAdmin) -> None:
        market = await svc.knowledge_market(q=None, category=None, page=1)
        assert [i["listing_id"] for i in market["items"]] == [listing_id]
        await svc.buy(BUYER, listing_id, BuyIn(request_id="buy-0004"))

    await world.run(again)


async def test_a_licensed_expert_still_needs_an_approved_publisher(
    world: World,
    db,  # noqa: F811
) -> None:
    """有证照的类目也要主体审过；证照过期不等每天扫表就请不了（Astra 评审 F06）。"""
    bot = (
        await deliver(db, "delivery-0301", manifest(), ref="lab-bot-3", public=True)
    ).knowbot_id
    async with db() as session:
        await session.execute(
            text("update knowbot set category = :c where id = :i"),
            {"c": "finance.securities_advisory", "i": bot},
        )
        await session.commit()
    publisher_id = await approved_publisher(world)

    async def go_public(svc: MarketService, admin: MarketAdmin) -> None:
        doc = await svc.add_document(SELLER, "license", "application/pdf", b"%PDF-1")
        lic = await svc.add_license(
            SELLER,
            LicenseIn(
                category="finance.securities_advisory",
                license_name="许可证",
                license_no="9",
                valid_until=date(2026, 12, 31),
                document_id=doc["document_id"],
            ),
        )
        await admin.decide_license(lic["license_id"], ReviewDecision(approve=True), OPS)
        await svc.set_expert_listing(
            SELLER, str(bot), ExpertListingIn(visibility="public")
        )

    await world.run(go_public)
    await _edit_publisher(world)

    async def approve(svc: MarketService, admin: MarketAdmin) -> None:
        await admin.decide_expert(str(bot), ReviewDecision(approve=True), OPS)

    with pytest.raises(ConcurrencyConflictError) as refused:
        await world.run(approve)
    assert refused.value.code == "publisher_not_qualified"
    await _reapprove(world, publisher_id)
    await world.run(approve)

    async def read_listing(at: datetime) -> None:
        async with db() as session:
            await ExpertCatalog(
                SqlKnowbotRepository(session), public_market=True, now=lambda: at
            ).detail(BUYER, str(bot), "1")

    await read_listing(NOW)
    await _edit_publisher(world)
    with pytest.raises(NotFoundError):
        await read_listing(NOW)
    await _reapprove(world, publisher_id)
    await read_listing(NOW)
    with pytest.raises(NotFoundError):  # 证照过期，扫表还没跑
        await read_listing(datetime(2027, 1, 2, tzinfo=UTC))


async def test_buying_resumes_where_it_stopped(world: World) -> None:
    """买知识可恢复（Astra 评审 F07）：第二份没建成，重来接着做那一笔，使用权不多出来；
    同一个键换了参数拒；换了键同样参数接着做没办完的；并发重来也只有一笔。"""
    await approved_publisher(world)

    async def listed(svc: MarketService, admin: MarketAdmin) -> str:
        made = await svc.create_listing(
            SELLER, knowledge(items=[{"item_id": "d1"}, {"item_id": "d2"}]), token
        )
        await svc.submit_listing(SELLER, made["listing_id"])
        await admin.decide_listing(
            made["listing_id"], ReviewDecision(approve=True), OPS
        )
        return made["listing_id"]

    listing_id = await world.run(listed)
    body = BuyIn(request_id="retry-0001")
    world.vault.fail_on = ["d2"]

    async def buy(svc: MarketService, admin: MarketAdmin) -> dict[str, Any]:
        return await svc.buy(BUYER, listing_id, body)

    with pytest.raises(ServiceUnavailableError):
        await world.run(buy)

    async def halfway(svc: MarketService, admin: MarketAdmin) -> None:
        [pending] = await svc.my_trades(BUYER, "buyer")
        assert pending["status"] == "granting" and pending["granted"][0]["holding_id"]
        assert pending["pending_files"] == [world.vault.offered["d2"]["name"]]
        assert await svc.my_trades(BUYER, "buyer", request_id=body.request_id) == [
            pending
        ]
        assert not await svc.my_trades(OTHER, "buyer", request_id=body.request_id)
        assert not await svc.my_trades(BUYER, "buyer", request_id="other-request")
        with pytest.raises(BadRequestError):
            await svc.my_trades(SELLER, "seller", request_id=body.request_id)
        assert len(world.vault.purchases) == 1
        with pytest.raises(ConcurrencyConflictError):
            await svc.review(BUYER, pending["trade_id"], ReviewIn(rating=4))
        [trade] = await admin.trades(1)
        assert trade["status"] == "granting" and len(trade["granted"]) == 1
        # 办到一半的也算买了：不许转卖照样挡
        with pytest.raises(BadRequestError) as refused:
            await svc.create_listing(BUYER, knowledge(), token)
        assert refused.value.code == "resale_not_allowed"
        with pytest.raises(ConcurrencyConflictError) as reused:
            await svc.buy(
                BUYER,
                listing_id,
                BuyIn(request_id="retry-0001", demand_id=str(uuid.uuid4())),
            )
        assert reused.value.code == "request_reused"

    await world.run(halfway)
    done = await world.run(buy)
    assert done["status"] == "done" and [c["item_id"] for c in done["granted"]] == [
        "d1",
        "d2",
    ]
    assert len(world.vault.purchases) == 2
    again = await world.run(buy)  # 回执丢了再发：同一笔
    assert again["trade_id"] == done["trade_id"]

    # 换了键、同样参数：上一笔没办完就接着做那一笔
    world.vault.fail_on = ["d1"]
    second = BuyIn(request_id="retry-0002")

    async def buy_second(svc: MarketService, admin: MarketAdmin) -> dict[str, Any]:
        return await svc.buy(BUYER, listing_id, second)

    with pytest.raises(ServiceUnavailableError):
        await world.run(buy_second)
    second = BuyIn(request_id="retry-0003")
    resumed = await world.run(buy_second)
    assert resumed["status"] == "done" and len(world.vault.purchases) == 4
    # 接手时用的新键也记在这笔上：用它再发，回的还是这一笔，不再买一遍（Fable P2-7）
    again = await world.run(buy_second)
    assert again["trade_id"] == resumed["trade_id"] and len(world.vault.purchases) == 4

    # 并发重来：一笔
    third = BuyIn(request_id="retry-0004")

    async def buy_third(svc: MarketService, admin: MarketAdmin) -> dict[str, Any]:
        return await svc.buy(BUYER, listing_id, third)

    got = await asyncio.gather(world.run(buy_third), world.run(buy_third))
    assert got[0]["trade_id"] == got[1]["trade_id"]
    assert len(world.vault.purchases) == 6

    async def tally(svc: MarketService, admin: MarketAdmin) -> None:
        buyer_rows = await svc.my_trades(BUYER, "buyer")
        assert len(buyer_rows) == 3
        item = buyer_rows[0]["granted"][0]
        assert item["version_no"] == 1 and item["holding_id"]
        assert "transaction_ref" not in item and "sha256" not in item
        seller_rows = await svc.my_trades(SELLER, "seller")
        assert seller_rows[0]["granted"][0]["holding_id"] != item["holding_id"]
        ref = "knowmart-trade:" + buyer_rows[0]["trade_id"] + ":0"
        del world.vault.holdings[(BUYER, item["item_id"], ref)]
        after = await svc.my_trades(BUYER, "buyer")
        assert after[0]["granted"][0]["access"] == "unavailable"
        assert after[0]["granted"][0].get("holding_id") is None
        assert after[1]["granted"][0]["holding_id"]
        svc.vault = None
        offline = await svc.my_trades(BUYER, "buyer")
        assert all(t["granted"][0]["access"] == "unconfirmed" for t in offline)
        assert len(world.vault.purchases) == 6

    await world.run(tally)


async def test_a_lost_or_lowered_material_ends_the_trade(world: World) -> None:
    """卖家在 knowbase 删了那份、或上架后改低了许可：这笔记失败、照实说，可以再买
    （Fable 评审 P1-2）。"""
    await approved_publisher(world)

    async def listed(svc: MarketService, admin: MarketAdmin) -> str:
        made = await svc.create_listing(
            SELLER, knowledge(items=[{"item_id": "d1"}, {"item_id": "d2"}]), token
        )
        await svc.submit_listing(SELLER, made["listing_id"])
        await admin.decide_listing(
            made["listing_id"], ReviewDecision(approve=True), OPS
        )
        return made["listing_id"]

    listing_id = await world.run(listed)
    world.vault.gone = {"d2"}

    async def buy(svc: MarketService, admin: MarketAdmin) -> dict[str, Any]:
        return await svc.buy(BUYER, listing_id, BuyIn(request_id="gone-0001"))

    failed = await world.run(buy)
    assert (failed["status"], failed["failure"]) == ("failed", "item_gone")
    assert [c["item_id"] for c in failed["granted"]] == ["d1"]  # 已建的照旧归他
    again = await world.run(buy)  # 同键重来：还是那一笔，不再接手
    assert again["trade_id"] == failed["trade_id"] and again["status"] == "failed"

    async def mine(svc: MarketService, admin: MarketAdmin) -> None:
        [shown] = await svc.my_trades(BUYER, "buyer")
        assert shown["status"] == "failed"

    await world.run(mine)

    async def seller_sees(svc: MarketService, admin: MarketAdmin) -> dict[str, Any]:
        [shown] = await svc.my_listings(SELLER)
        return shown

    # 资料没了：条目自动下架、写明原因（所有者 10-29）
    off = await world.run(seller_sees)
    assert (off["status"], off["delist_reason"]) == ("delisted", "item_gone")
    world.vault.gone = set()

    async def relist(svc: MarketService, admin: MarketAdmin) -> None:
        await svc.submit_listing(SELLER, listing_id)
        await admin.decide_listing(listing_id, ReviewDecision(approve=True), OPS)

    await world.run(relist)
    assert (await world.run(seller_sees))["delist_reason"] is None

    async def rebuy(svc: MarketService, admin: MarketAdmin) -> dict[str, Any]:
        return await svc.buy(BUYER, listing_id, BuyIn(request_id="gone-0002"))

    fresh = await world.run(rebuy)  # 失败的不再被捞回，换键另起一笔
    assert fresh["trade_id"] != failed["trade_id"] and fresh["status"] == "done"
    world.vault.lowered = {"d1"}

    async def lowered(svc: MarketService, admin: MarketAdmin) -> dict[str, Any]:
        return await svc.buy(BUYER, listing_id, BuyIn(request_id="gone-0003"))

    refused = await world.run(lowered)
    assert (refused["status"], refused["failure"]) == ("failed", "item_not_for_sale")
    off = await world.run(seller_sees)
    assert (off["status"], off["delist_reason"]) == ("delisted", "item_not_for_sale")


async def test_a_listing_is_taken_off_when_its_material_is_gone(world: World) -> None:
    """卖家在 knowbase 删了条目里的资料、或改成不出售：还没人来买，卖家打开「我的
    条目」时就自动下架、写明原因；knowbase 连不上时不核，条目照常列（所有者 10-29）。"""
    await approved_publisher(world)

    async def listed(svc: MarketService, admin: MarketAdmin) -> str:
        made = await svc.create_listing(
            SELLER, knowledge(items=[{"item_id": "d1"}]), token
        )
        await svc.submit_listing(SELLER, made["listing_id"])
        await admin.decide_listing(
            made["listing_id"], ReviewDecision(approve=True), OPS
        )
        return made["listing_id"]

    await world.run(listed)

    async def mine(svc: MarketService, admin: MarketAdmin) -> dict[str, Any]:
        [shown] = await svc.my_listings(SELLER, token)
        return shown

    assert (await world.run(mine))["status"] == "listed"
    world.vault.offered["d1"]["sellable"] = False
    off = await world.run(mine)
    assert (off["status"], off["delist_reason"]) == ("delisted", "item_not_for_sale")

    async def down(user_token: str) -> list[dict[str, Any]]:
        raise ServiceUnavailableError("knowbase down", code="knowbase_unavailable")

    world.vault.offered["d1"]["sellable"] = True
    second = await world.run(listed)
    world.vault.offered.pop("d1")
    world.vault.materials = down  # type: ignore[method-assign]

    async def listing_of(svc: MarketService, admin: MarketAdmin) -> dict[str, Any]:
        return next(
            x for x in await svc.my_listings(SELLER, token) if x["listing_id"] == second
        )

    assert (await world.run(listing_of))["status"] == "listed"  # 连不上：不核


async def test_an_approved_publisher_or_license_can_be_revoked(
    world: World,
    db,  # noqa: F811
) -> None:
    """撤销审过的主体、证照：即刻生效，公开的专家改回自用、知识下架（Fable P2-8）。"""
    bot = (
        await deliver(db, "delivery-0501", manifest(), ref="lab-bot-5", public=True)
    ).knowbot_id
    async with db() as session:
        await session.execute(
            text("update knowbot set category = :c where id = :i"),
            {"c": "finance.securities_advisory", "i": bot},
        )
        await session.commit()
    publisher_id = await approved_publisher(world)

    async def go_up(svc: MarketService, admin: MarketAdmin) -> tuple[str, str]:
        doc = await svc.add_document(SELLER, "license", "application/pdf", b"%PDF-1")
        lic = await svc.add_license(
            SELLER,
            LicenseIn(
                category="finance.securities_advisory",
                license_name="许可证",
                license_no="9",
                valid_until=None,
                document_id=doc["document_id"],
            ),
        )
        await admin.decide_license(lic["license_id"], ReviewDecision(approve=True), OPS)
        await svc.set_expert_listing(
            SELLER, str(bot), ExpertListingIn(visibility="public")
        )
        await admin.decide_expert(str(bot), ReviewDecision(approve=True), OPS)
        made = await svc.create_listing(SELLER, knowledge(), token)
        await svc.submit_listing(SELLER, made["listing_id"])
        await admin.decide_listing(
            made["listing_id"], ReviewDecision(approve=True), OPS
        )
        shown = await svc.my_publisher(SELLER)
        assert shown["publisher"]["review_status"] == "approved"
        assert shown["licenses"][0]["review_status"] == "approved"
        assert "approved_publishers" not in await admin.queue()
        assert [x["license_id"] for x in shown["licenses"]] == [lic["license_id"]]
        return lic["license_id"], made["listing_id"]

    license_id, listing_id = await world.run(go_up)

    async def revoke_license(svc: MarketService, admin: MarketAdmin) -> None:
        await admin.revoke_license(license_id, RevokeIn(note="证照伪造"), OPS)
        found = await svc.repo.get_knowbot(str(bot))
        assert (found["visibility"], found["listing_status"]) == ("private", "self")
        assert "证照伪造" in found["listing_review_note"]
        listing = await svc.repo.get_listing(listing_id)
        assert listing["status"] == "listed"  # 不要证照的类目不受影响
        with pytest.raises(NotFoundError):  # 撤过的不能再撤
            await admin.revoke_license(license_id, RevokeIn(note="再来"), OPS)

    await world.run(revoke_license)

    async def revoke_publisher(svc: MarketService, admin: MarketAdmin) -> None:
        await admin.revoke_publisher(publisher_id, RevokeIn(note="身份证伪造"), OPS)
        listing = await svc.repo.get_listing(listing_id)
        assert listing["status"] == "delisted"
        mine = await svc.my_publisher(SELLER)
        assert mine["publisher"]["review_status"] == "revoked"
        with pytest.raises(BadRequestError) as refused:
            await svc.submit_listing(SELLER, listing_id)
        assert refused.value.code == "publisher_not_approved"
        assert "approved_publishers" not in await admin.queue()

    await world.run(revoke_publisher)


async def test_a_chosen_demand_can_be_settled_or_closed(
    world: World,
    db,  # noqa: F811
) -> None:
    """选定之后：补附条目再成交、请专家记在需求上、或买家直接关（Fable P2-9）。"""
    await approved_publisher(world)
    bot = (
        await deliver(db, "delivery-0601", manifest(), ref="lab-bot-6", public=True)
    ).knowbot_id

    def demand_in(kind: str, title: str) -> DemandIn:
        return DemandIn(
            kind=kind,
            title=title,
            problem="做行业对比",
            deadline=date(2026, 11, 30),
            budget=Decimal("80"),
        )

    async def flow(svc: MarketService, admin: MarketAdmin) -> None:
        # 先谈好、做好上架再附：补附条目，买家照它买，需求关掉
        want = await svc.create_demand(BUYER, demand_in("knowledge", "要一份数据"))
        offer = await svc.respond(
            SELLER, want["demand_id"], ResponseIn(proposal="我来整理")
        )
        await svc.choose_response(BUYER, want["demand_id"], offer["response_id"])
        listing = await svc.create_listing(SELLER, knowledge(), token)
        await svc.submit_listing(SELLER, listing["listing_id"])
        await admin.decide_listing(
            listing["listing_id"], ReviewDecision(approve=True), OPS
        )
        with pytest.raises(NotFoundError):  # 只有那位卖家能附
            await svc.attach_offer(
                OTHER,
                offer["response_id"],
                OfferIn(listing_kind="knowledge", listing_ref=listing["listing_id"]),
            )
        await svc.attach_offer(
            SELLER,
            offer["response_id"],
            OfferIn(listing_kind="knowledge", listing_ref=listing["listing_id"]),
        )
        await svc.buy(
            BUYER,
            listing["listing_id"],
            BuyIn(
                request_id="settle-01",
                demand_id=want["demand_id"],
            ),
        )
        assert (await svc.demand(BUYER, want["demand_id"]))["status"] == "closed"
        # 专家类：选中的那家附的是这位专家，请了就记在需求上、关掉
        ask = await svc.create_demand(BUYER, demand_in("expert", "要一位专家"))
        pitch = await svc.respond(
            SELLER,
            ask["demand_id"],
            ResponseIn(listing_kind="expert", listing_ref=f"{bot}@1", proposal="请它"),
        )
        await svc.choose_response(BUYER, ask["demand_id"], pitch["response_id"])
        another = await svc.create_demand(BUYER, demand_in("expert", "另一项委托"))
        other_offer = await svc.respond(
            SELLER,
            another["demand_id"],
            ResponseIn(
                listing_kind="expert", listing_ref=f"{bot}@1", proposal="同一专家"
            ),
        )
        await svc.choose_response(
            BUYER, another["demand_id"], other_offer["response_id"]
        )
        # These selections cannot create a new trade via old expert references.
        before = await svc.my_trades(BUYER, "buyer")
        for demand in (ask, another):
            assert (await svc.demand(BUYER, demand["demand_id"]))["status"] == "chosen"
        assert (await svc.close_demand(BUYER, ask["demand_id"]))["status"] == "closed"
        assert (await svc.demand(BUYER, another["demand_id"]))["status"] == "chosen"
        assert await svc.my_trades(BUYER, "buyer") == before
        # 选定了但不在这里成交：买家直接关
        idle = await svc.create_demand(BUYER, demand_in("knowledge", "不要了"))
        one = await svc.respond(SELLER, idle["demand_id"], ResponseIn(proposal="可以"))
        await svc.choose_response(BUYER, idle["demand_id"], one["response_id"])
        closed = await svc.close_demand(BUYER, idle["demand_id"])
        assert closed["status"] == "closed"

    await world.run(flow)


async def test_a_demand_gets_responses_and_the_buyer_chooses_one(world: World) -> None:
    await approved_publisher(world)

    async def flow(svc: MarketService, admin: MarketAdmin):
        listing = await svc.create_listing(SELLER, knowledge(), token)
        await svc.submit_listing(SELLER, listing["listing_id"])
        await admin.decide_listing(
            listing["listing_id"], ReviewDecision(approve=True), OPS
        )
        demand = await svc.create_demand(
            BUYER,
            DemandIn(
                kind="knowledge",
                title="要 2024 行业数据",
                problem="做行业对比",
                deadline=date(2026, 11, 30),
                budget=Decimal("80"),
            ),
        )
        assert [
            d["demand_id"]
            for d in (
                await svc.demand_hall(kind="knowledge", q=None, page=1, viewer=OTHER)
            )["items"]
        ] == [demand["demand_id"]]
        with pytest.raises(BadRequestError):
            await svc.respond(
                BUYER, demand["demand_id"], ResponseIn(proposal="自己响应自己")
            )
        offer = await svc.respond(
            SELLER,
            demand["demand_id"],
            ResponseIn(
                listing_kind="knowledge",
                listing_ref=listing["listing_id"],
                proposal="现成的",
                price=Decimal("50"),
            ),
        )
        other = await svc.respond(
            OTHER, demand["demand_id"], ResponseIn(proposal="我可以做一份", days=7)
        )
        with pytest.raises(ConcurrencyConflictError):
            await svc.respond(
                OTHER, demand["demand_id"], ResponseIn(proposal="再来一次")
            )
        # 响应只有需求方与那位卖家看得到；别人只看到有几个
        seen_by_other = await svc.demand(OTHER, demand["demand_id"])
        assert seen_by_other["response_count"] == 2
        assert [r["response_id"] for r in seen_by_other["responses"]] == [
            other["response_id"]
        ]
        assert len((await svc.demand(BUYER, demand["demand_id"]))["responses"]) == 2
        # 留言：响应下的只有两位能看能说
        await svc.post_message(
            BUYER, "response", offer["response_id"], MessageIn(body="能先看样张吗")
        )
        with pytest.raises(NotFoundError):
            await svc.messages(OTHER, "response", offer["response_id"])
        said = await svc.messages(SELLER, "response", offer["response_id"])
        assert [(m["role"], m["mine"]) for m in said] == [("buyer", False)]
        await svc.post_message(
            OTHER, "demand", demand["demand_id"], MessageIn(body="期限能延吗")
        )
        assert len(await svc.messages(BUYER, "demand", demand["demand_id"])) == 1
        # 选一家：别的结束
        chosen = await svc.choose_response(
            BUYER, demand["demand_id"], offer["response_id"]
        )
        assert chosen["status"] == "chosen"
        assert {r["response_id"]: r["status"] for r in chosen["responses"]} == {
            offer["response_id"]: "chosen",
            other["response_id"]: "not_chosen",
        }
        trade = await svc.buy(
            BUYER,
            listing["listing_id"],
            BuyIn(
                request_id="buy-0005",
                demand_id=demand["demand_id"],
            ),
        )
        assert trade["demand_id"] == demand["demand_id"]
        assert (await svc.demand(BUYER, demand["demand_id"]))["status"] == "closed"
        mine = await svc.my_responses(SELLER)
        assert mine[0]["demand"]["title"] == "要 2024 行业数据"

    await world.run(flow)


# ---------- 举报、定时活、驻场规则 ----------


async def test_reports_take_things_down(world: World) -> None:
    await approved_publisher(world)

    async def flow(svc: MarketService, admin: MarketAdmin):
        listing = await svc.create_listing(
            SELLER, knowledge(description="稳赚不赔的目标价"), token
        )
        await svc.submit_listing(SELLER, listing["listing_id"])
        queue = await admin.queue()
        assert set(queue["knowledge"][0]["flagged"]) >= {"稳赚", "目标价"}
        await admin.decide_listing(
            listing["listing_id"], ReviewDecision(approve=True), OPS
        )
        report = await svc.report(
            BUYER,
            ReportIn(
                target_kind="knowledge",
                target_id=listing["listing_id"],
                reason="有收益承诺",
            ),
        )
        assert [r["report_id"] for r in await admin.reports("open")] == [
            report["report_id"]
        ]
        await admin.decide_report(
            report["report_id"], ReportDecision(uphold=True, note="核实"), OPS
        )
        with pytest.raises(NotFoundError):
            await svc.listing(BUYER, listing["listing_id"])
        assert (await svc.listing(SELLER, listing["listing_id"]))[
            "status"
        ] == "taken_down"

    await world.run(flow)


async def test_licenses_expire_and_photos_are_purged(world: World, db) -> None:  # noqa: F811
    bot = (await deliver(db, "delivery-0201", manifest(), ref="lab-bot-2")).knowbot_id
    async with db() as session:
        await session.execute(
            text("update knowbot set category = :c where id = :i"),
            {"c": "finance.securities_advisory", "i": bot},
        )
        await session.commit()
    await approved_publisher(world)

    async def license_and_list(svc: MarketService, admin: MarketAdmin):
        doc = await svc.add_document(SELLER, "license", "application/pdf", b"%PDF-1")
        lic = await svc.add_license(
            SELLER,
            LicenseIn(
                category="finance.securities_advisory",
                license_name="许可证",
                license_no="9",
                valid_until=date(2026, 11, 10),
                document_id=doc["document_id"],
            ),
        )
        await admin.decide_license(lic["license_id"], ReviewDecision(approve=True), OPS)
        await svc.set_expert_listing(
            SELLER, str(bot), ExpertListingIn(visibility="public")
        )
        await admin.decide_expert(str(bot), ReviewDecision(approve=True), OPS)
        assert (await admin.sweep())["reminded"] == 1  # 30 天内到期：提醒
        assert (await admin.sweep())["reminded"] == 0  # 提醒过不再提醒
        lics = (await svc.my_publisher(SELLER))["licenses"]
        assert lics[0]["expiring"] is True

    await world.run(license_and_list)
    world.now = NOW + timedelta(days=30)

    async def expired(svc: MarketService, admin: MarketAdmin):
        result = await admin.sweep()
        assert result["expired"] == 1
        found = await svc.repo.get_knowbot(str(bot))
        assert (found["visibility"], found["listing_status"]) == ("private", "self")

    await world.run(expired)
    world.now = NOW + timedelta(days=400)

    async def purged(svc: MarketService, admin: MarketAdmin):
        assert (await admin.sweep())["purged"] >= 1
        docs = (await svc.my_publisher(SELLER))["documents"]
        assert all(d["purged"] for d in docs if d["kind"] != "license")

    await world.run(purged)


async def test_house_rules_have_versions(world: World) -> None:
    async def flow(svc: MarketService, admin: MarketAdmin):
        first = await svc.rules()
        assert first["version"] == 0 and first["body"].startswith("# 驻场规则")
        await admin.publish_rules("# 驻场规则（第 2 版）\n\n改了一条。", OPS)
        assert (await svc.rules())["version"] == 1

    await world.run(flow)


async def test_id_numbers_are_kept_as_a_keyed_digest(world: World, db) -> None:  # noqa: F811
    """身份证号只存遮罩与带钥匙的摘要（Kimi 评审第 5 条）；没配钥匙个人入驻不了。"""
    await approved_publisher(world)
    async with db() as session:
        stored = (
            await session.execute(
                text("select id_number_hash from publisher where kind = 'individual'")
            )
        ).scalar_one()
    assert stored == hash_id("11010519491231002X", world.id_hash_key)
    assert stored != hashlib.sha256(b"11010519491231002X").hexdigest()
    world.id_hash_key = ""

    async def unconfigured(svc: MarketService, admin: MarketAdmin) -> None:
        await svc.save_publisher(
            OTHER,
            PublisherIn(
                kind="individual",
                name="李四",
                real_name="李四",
                id_number="11010519491231002X",
            ),
        )

    with pytest.raises(AppException) as refused:
        await world.run(unconfigured)
    assert refused.value.code == "publisher_unconfigured"


def test_id_numbers_are_checked() -> None:
    with pytest.raises(PydanticValidationError):
        PublisherIn(
            kind="individual", name="x", real_name="x", id_number="12345678901234567A"
        )
    with pytest.raises(PydanticValidationError):
        PublisherIn(
            kind="organization", name="某公司", credit_code="91110000000000000X"
        )


@pytest.mark.parametrize("kind", ["formal_expert", "formal_tool", "expert"])
async def test_trade_is_unique_per_buyer_and_version_with_generic_plan(world, kind):
    async with world.db() as session:
        await session.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
        repo = SqlMarketRepository(session)
        fields = {
            "kind": kind,
            "seller_subject": SELLER,
            "buyer_subject": BUYER,
            "listing_ref": "test-method@1",
            "title": "Test",
        }
        if kind == "expert":
            with pytest.raises(ValueError, match="formal"):
                await repo.add_formal_trade(fields)
            assert await session.scalar(text("SELECT count(*) FROM trade")) == 0
            return
        first = await repo.add_formal_trade(fields)
        retry = await repo.add_formal_trade(fields)
        revised = await repo.add_formal_trade(dict(fields, listing_ref="test-method@2"))
        another = await repo.add_formal_trade(dict(fields, buyer_subject=OTHER))
        assert first["id"] == retry["id"]
        assert len({first["id"], revised["id"], another["id"]}) == 3
        assert await session.scalar(text("SELECT count(*) FROM trade")) == 3


async def test_formal_acquire_requires_current_authority_and_exact_buyer(world):
    reference = {
        "method_id": str(uuid.uuid4()),
        "version": 1,
        "digest": "sha256:" + "1" * 64,
    }
    body = FormalListingIn(reference=reference, category="tools.office")

    started, resume = asyncio.Event(), asyncio.Event()

    class Runtime:
        slow = False
        allowed = True

        async def check(self, owner, ref, skill):
            if self.slow:
                started.set()
                await resume.wait()
            assert owner == SELLER and ref == reference
            if not self.allowed:
                raise NotFoundError("Expired dependency license")
            return {
                "title": "Synthetic Skill",
                "method_kind": "tool",
                "purpose": "Verify delivery",
                "skill_dependencies": [],
                "delivery_digest": "sha256:" + "2" * 64,
                "package": {"method": skill, "files": ["runtime only"]},
            }

    runtime = Runtime()

    async def call(method, *args, **kwargs):
        async with world.db() as session:
            service = world.svc(session)
            service.public_market = True

            async def check(*args):
                assert not session.in_transaction()
                return await runtime.check(*args)

            service.formal_delivery = SimpleNamespace(check=check)
            return await getattr(service, method)(*args, **kwargs)

    with pytest.raises(BadRequestError):
        await call("submit_formal", SELLER, body)
    await approved_publisher(world)
    with pytest.raises(BadRequestError):
        await call(
            "submit_formal",
            SELLER,
            body.model_copy(update={"category": "finance.securities_advisory"}),
        )

    async def catalog(public):
        async with world.db() as session:
            rows, _ = await SqlMarketRepository(session).catalog_methods(
                OTHER,
                "tool",
                public=public,
                today=NOW.date(),
                words="",
                since=None,
                codes=None,
                sort="name",
                offset=0,
                limit=24,
            )
            return rows

    pending = await call("submit_formal", SELLER, body)
    listing = uuid.UUID(pending["listing_id"])
    assert await call("submit_formal", SELLER, body) == pending
    with pytest.raises(NotFoundError):
        await call("acquire_formal", BUYER, listing)
    assert not await catalog(True)
    await call("review_formal", OPS, listing, ReviewDecision(approve=True))

    assert len(await catalog(True)) == 1 and not await catalog(False)

    async def planning(subject):
        eligible = await call(
            "eligible_formal_refs", subject, [body.reference], include_acquired=True
        )
        page = await call(
            "planning_window", FormalPlanningWindow(owner_subject=subject, limit=1)
        )
        assert page == {"owner_subject": subject, "references": eligible, "more": False}
        return eligible

    from app.domain.market import DirectoryLabels

    async def buyer_revision():
        response = await call(
            "directory_labels",
            DirectoryLabels(
                purpose="planning_scope", owner_subject=BUYER, references=[]
            ),
        )
        return response["planning_revision"]

    assert not await planning(BUYER)
    empty_revision = await buyer_revision()

    with pytest.raises(NotFoundError):
        await call("acquire_formal", BUYER, listing, runtime=True, skill=reference)
    from app.domain.market import IncubationPermission, IncubationToolsQuery

    async def shared(subject):
        return (
            await call(
                "incubation_tools",
                IncubationToolsQuery(subject=subject, reference=body.reference),
            )
        )["items"]

    assert not await shared(BUYER)
    with pytest.raises(NotFoundError):
        await call(
            "permit_incubation", BUYER, listing, IncubationPermission(scope="acquired")
        )
    with pytest.raises(BadRequestError):
        await call(
            "permit_incubation", SELLER, listing, IncubationPermission(scope="platform")
        )
    first, second = await asyncio.gather(
        *(call("acquire_formal", BUYER, listing) for _ in range(2))
    )
    assert (
        first == second and first["reference"] == reference and "package" not in first
    )
    async with world.db() as session:
        assert (
            await session.scalar(text("SELECT count(*) FROM formal_method_acquisition"))
            == 1
        )
    assert "package" in await call(
        "acquire_formal", BUYER, listing, runtime=True, skill=reference
    )
    assert await planning(BUYER) == [reference]
    assert not await planning(OTHER)
    acquired_revision = await buyer_revision()
    assert acquired_revision != empty_revision
    assert not await shared(BUYER)
    await call(
        "permit_incubation", SELLER, listing, IncubationPermission(scope="acquired")
    )
    assert (await shared(BUYER))[0]["reference"] == reference and not await shared(
        OTHER
    )
    owned = (await call("owner_formal_listings", SELLER, None))["items"]
    assert (
        next(row for row in owned if row["listing_id"] == str(listing))[
            "incubation_scope"
        ]
        == "acquired"
    )
    assert not (await call("owner_formal_listings", OTHER, None))["items"]
    await call("permit_incubation", SELLER, listing, IncubationPermission(scope="none"))
    assert not await shared(BUYER)
    await call(
        "permit_incubation", SELLER, listing, IncubationPermission(scope="acquired")
    )
    with pytest.raises(NotFoundError):
        await call("acquire_formal", OTHER, listing, runtime=True)
    runtime.allowed = False
    with pytest.raises(NotFoundError):
        await call("acquire_formal", BUYER, listing, runtime=True, skill=reference)
    runtime.allowed = True
    runtime.slow = True
    fetching = asyncio.create_task(call("acquire_formal", OTHER, listing))
    try:
        async with asyncio.timeout(5):
            await started.wait()
            await call("withdraw_formal", SELLER, listing)
    finally:
        resume.set()
    with pytest.raises(NotFoundError):
        await fetching
    assert await planning(BUYER) == [reference]
    assert not await planning(OTHER)
    assert await buyer_revision() == acquired_revision
    assert not await catalog(True)
    runtime.slow = False
    assert not await shared(BUYER)
    with pytest.raises(NotFoundError):
        await call("acquire_formal", OTHER, listing)
    assert "package" in await call(
        "acquire_formal", BUYER, listing, runtime=True, skill=reference
    )
    await _edit_publisher(world)
    assert not await planning(BUYER)
    assert await buyer_revision() == empty_revision
    with pytest.raises(NotFoundError):
        await call("acquire_formal", BUYER, listing)
    with pytest.raises(NotFoundError):
        await call("withdraw_formal", BUYER, listing)
    await call("withdraw_formal", SELLER, listing)
    with pytest.raises(NotFoundError):
        await call("acquire_formal", BUYER, listing, runtime=True)


async def test_self_listing_exact_owner_retry_review_and_withdrawal(world):
    from app.domain.market import FormalSelfListingIn

    body = FormalSelfListingIn(
        owner_subject=SELLER,
        reference={
            "method_id": str(uuid.uuid4()),
            "version": 1,
            "digest": "sha256:" + "a" * 64,
        },
        title="Owner method",
        purpose="Test",
        review_findings=["outputs_missing"],
    )

    async def call(method, *args, **kwargs):
        async with world.db() as session:
            return await getattr(world.svc(session), method)(*args, **kwargs)

    async def eligible(subject, reference):
        return reference.model_dump(mode="json") in await call(
            "eligible_formal_refs", subject, [reference]
        )

    assert not await eligible(SELLER, body.reference)
    first, retry = await asyncio.gather(
        *(call("submit_formal_self", body) for _ in range(2))
    )
    assert first == retry and first["status"] == "pending"
    listing = uuid.UUID(first["listing_id"])
    mine = await call("owner_formal_listings", SELLER, None)
    assert [(r["listing_id"], r["scope"], r["status"]) for r in mine["items"]] == [
        (str(listing), "self", "pending")
    ]
    assert (await call("owner_formal_listings", BUYER, None))["items"] == []
    assert not await eligible(SELLER, body.reference)
    with pytest.raises(BadRequestError):
        await call("review_formal", SELLER, listing, ReviewDecision(approve=True))
    await call("review_formal", OPS, listing, ReviewDecision(approve=True))
    assert await eligible(SELLER, body.reference)
    # Two eligible versions of the same method must cross a window boundary in
    # stable order while an unlisted version stays out of both pages.
    other_version = body.model_copy(
        update={"reference": body.reference.model_copy(update={"version": 3})}
    )
    listed = await call("submit_formal_self", other_version)
    await call(
        "review_formal",
        OPS,
        uuid.UUID(listed["listing_id"]),
        ReviewDecision(approve=True),
    )
    for offset, ref, more in [
        (0, body.reference, True),
        (1, other_version.reference, False),
    ]:
        page = await call(
            "planning_window",
            FormalPlanningWindow(owner_subject=SELLER, offset=offset, limit=1),
        )
        assert (
            page["references"] == [ref.model_dump(mode="json")] and page["more"] is more
        )

    assert not await eligible(BUYER, body.reference)
    assert not await eligible(SELLER, body.reference.model_copy(update={"version": 2}))
    assert not await eligible(
        SELLER,
        body.reference.model_copy(update={"digest": "sha256:" + "2" * 64}),
    )
    with pytest.raises(NotFoundError):
        await call("acquire_formal", BUYER, listing)
    await call("withdraw_formal", SELLER, listing)
    assert not await eligible(SELLER, body.reference)
    assert (await call("withdraw_formal", SELLER, listing))["status"] == "withdrawn"
    page = await call("owner_formal_listings", SELLER, None, 1)
    next_page = await call("owner_formal_listings", SELLER, uuid.UUID(page["next"]), 1)
    states = {
        row["listing_id"]: row["status"] for row in page["items"] + next_page["items"]
    }
    assert states == {str(listing): "withdrawn", listed["listing_id"]: "listed"}
    assert (await call("submit_formal_self", body))["status"] == "withdrawn"
    other = body.model_copy(
        update={
            "review_findings": [],
            "reference": body.reference.model_copy(update={"version": 2}),
        }
    )
    assert (await call("submit_formal_self", other))["status"] == "listed"


async def test_typed_catalog_uses_frozen_kind_and_visible_listings(world):
    from app.application.services.expert_catalog import CatalogQuery
    from app.domain.market import FormalSelfListingIn

    async def scenario(svc, admin):
        def listed(name, kind):
            return FormalSelfListingIn(
                owner_subject=SELLER,
                reference={
                    "method_id": str(uuid.uuid4()),
                    "version": 1,
                    "digest": "sha256:" + "b" * 64,
                },
                title=name,
                purpose="test",
                review_findings=[],
                method_kind=kind,
            )

        tool = listed("a", "tool")
        expert = listed("b", "expert")
        original = await svc.submit_formal_self(
            tool.model_copy(update={"method_kind": None})
        )
        assert (await svc.submit_formal_self(tool))["listing_id"] == original[
            "listing_id"
        ]
        await svc.submit_formal_self(expert)
        await svc.submit_formal_self(
            tool.model_copy(
                update={"reference": tool.reference.model_copy(update={"version": 2})}
            )
        )
        directory = ExpertCatalog(svc.knowbots, now=lambda: NOW)

        async def read(subject, kind, category=None):
            return await directory.method_directory(
                subject, CatalogQuery(category=category), kind, svc.repo
            )

        tools = await read(SELLER, "tool")
        assert [r["reference"]["version"] for r in tools["items"]] == [2]
        assert tools["categories"][0]["group"] == "uncategorized"
        listing_id = tools["items"][0]["listing_id"]
        with pytest.raises(NotFoundError):
            await svc.classify_method(OTHER, listing_id, "results.aggregate")
        from app.domain.market import DirectoryLabels, FormalPlanningWindow

        async def revision(subject):
            view = await svc.directory_labels(
                DirectoryLabels(
                    owner_subject=subject, purpose="planning_scope", references=[]
                )
            )
            assert view["items"] == [] and len(view["planning_revision"]) == 64
            return view["planning_revision"]

        before, other = await revision(SELLER), await revision(OTHER)
        assert before == await revision(SELLER)
        with pytest.raises(ValueError):
            DirectoryLabels(
                owner_subject=SELLER,
                purpose="planning_scope",
                references=[expert.reference],
            )
        await svc.classify_method(SELLER, listing_id, "results.aggregate")
        assert before != await revision(SELLER)
        assert other == await revision(OTHER)

        query = FormalPlanningWindow(
            owner_subject=SELLER, limit=10, topic_terms=["汇总"]
        )
        assert (await svc.planning_window(query))["references"] == [
            tools["items"][0]["reference"]
        ]
        assert not (
            await svc.planning_window(query.model_copy(update={"owner_subject": OTHER}))
        )["references"]
        for who, expected in [(SELLER, 1), (OTHER, 0)]:
            tags = await svc.directory_labels(
                DirectoryLabels(
                    owner_subject=who,
                    purpose="labels",
                    references=[tools["items"][0]["reference"]],
                )
            )
            assert tags["planning_revision"] is None
            assert len(tags["items"]) == expected
            assert {c["group"] for c in tags["categories"]["tool"]} >= {
                "results",
                "financial",
            }
        assert (await read(SELLER, "tool", "results"))["total"] == 1
        assert (await read(SELLER, "tool", "results.aggregate"))["items"][0][
            "category"
        ]["name"] == "汇总与报告"
        assert (await read(SELLER, "tool", "financial"))["total"] == 0
        assert (await read(SELLER, "expert", "results"))["total"] == 0
        assert (await read(OTHER, "tool"))["total"] == 0
        experts = await read(SELLER, "expert", "uncategorized")
        assert experts["total"] == experts["categories"][0]["count"] == 1
        assert experts["items"][0]["reference"] == expert.reference.model_dump(
            mode="json"
        )
        assert (await read(SELLER, "expert", "finance"))["total"] == 0

        await svc.classify_method(
            SELLER, experts["items"][0]["listing_id"], "analysis.statements"
        )
        assert (await read(SELLER, "expert", "analysis"))["total"] == 1
        expert_tags = await svc.directory_labels(
            DirectoryLabels(
                owner_subject=SELLER, purpose="labels", references=[expert.reference]
            )
        )
        assert expert_tags["items"][0]["category"] == "analysis.statements"
        for number in range(26):
            await svc.submit_formal_self(listed(f"report {number:02}", "expert"))
        pages = [
            await directory.method_directory(
                SELLER,
                CatalogQuery(q="report", page=page, sort="name"),
                "expert",
                svc.repo,
            )
            for page in (1, 2)
        ]
        assert [r["name"] for page in pages for r in page["items"]] == [
            f"report {number:02}" for number in range(26)
        ]
        assert all(page["total"] == 26 for page in pages)

    await world.run(scenario)


async def test_uploaded_document_kind_matches_current_publisher(world: World) -> None:
    await approved_publisher(world)

    async def change(svc: MarketService, admin: MarketAdmin):
        with pytest.raises(BadRequestError) as caught:
            await svc.add_document(SELLER, "business_license", "image/png", PNG)
        assert caught.value.code == "document_kind_invalid"
        await svc.save_publisher(
            SELLER,
            PublisherIn(
                kind="organization",
                name="某公司",
                credit_code="91110000000000000X",
                legal_person="甲",
                contact_name="乙",
            ),
        )
        for kind in ("id_front", "id_back"):
            with pytest.raises(BadRequestError) as caught:
                await svc.add_document(SELLER, kind, "image/png", PNG)
            assert caught.value.code == "document_kind_invalid"
        for kind in ("business_license", "license"):
            doc = await svc.add_document(SELLER, kind, "image/png", PNG)
            assert doc["kind"] == kind

    await world.run(change)
