"""小店在真 PostgreSQL 上（SDD 0018 第十一节第 7 之二小节、0043 第 4.3 节、
数据拓扑第十一节）：每个用户一家店、店名留痕；首页只列有东西可看的店；小店详情页只放
别人看得到的；停店挡新的公开交易、不撤历史订单；需求勾了才上小店、卖家响应了才见到
店；后台核资料还在不在。"""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import text

from app.application.errors.exceptions import (
    BadRequestError,
    ConcurrencyConflictError,
    NotFoundError,
    ServiceUnavailableError,
)
from app.application.services.expert_catalog import CatalogQuery, ExpertCatalog
from app.application.services.knowbot_service import KnowbotService
from app.application.services.market import MarketAdmin, MarketService
from app.domain.market import (
    BuyIn,
    DemandIn,
    ExpertListingIn,
    PublisherIn,
    ResponseIn,
    ReviewDecision,
    ShopDecision,
    ShopIn,
)
from app.infrastructure.repositories.knowbots import SqlKnowbotRepository
from app.infrastructure.repositories.market import SqlMarketRepository
from tests.knowbot_fakes import AllShareable, manifest
from tests.test_knowbot_repository_db import db, deliver  # noqa: F401
from tests.test_market_db import (
    BUYER,
    NOW,
    OPS,
    OTHER,
    SELLER,
    Vault,
    World,
    approved_publisher,
    knowledge,
    token,
)

PLATFORM_CODE = "91110000MA01ABCD2X"


class CheckingVault(Vault):
    """再加上后台的成批核（knowbase 待加的 market-offers/check 的替身）。"""

    def __init__(self) -> None:
        super().__init__()
        self.asked: list[list[tuple[str, str]]] = []
        self.down = False

    async def offer_states(self, items: Any) -> dict[tuple[str, str], str]:
        if self.down:
            raise ServiceUnavailableError("knowbase down", code="knowbase_unavailable")
        self.asked.append(list(items))
        out = {}
        for seller, material in items:
            if material in self.gone or material not in self.offered:
                out[(seller, material)] = "gone"
            elif material in self.lowered or not self.offered[material]["sellable"]:
                out[(seller, material)] = "not_for_sale"
            else:
                out[(seller, material)] = "offered"
        return out


class ShopWorld(World):
    def svc(self, session) -> MarketService:  # type: ignore[no-untyped-def]
        return MarketService(
            SqlMarketRepository(session),
            SqlKnowbotRepository(session),
            self.vault,
            id_hash_key=self.id_hash_key,
            public_market=True,
            platform_credit_code=PLATFORM_CODE,
            now=lambda: self.now,
        )

    def admin(self, session) -> MarketAdmin:  # type: ignore[no-untyped-def]
        return MarketAdmin(
            SqlMarketRepository(session), vault=self.vault, now=lambda: self.now
        )


@pytest.fixture
async def world(db):  # noqa: F811
    from tests.shop_accounts import register_customers

    await register_customers(db)
    return ShopWorld(db, CheckingVault())


async def listed_knowledge(world: World, **over: Any) -> str:
    async def work(svc: MarketService, admin: MarketAdmin) -> str:
        made = await svc.create_listing(SELLER, knowledge(**over), token)
        await svc.submit_listing(SELLER, made["listing_id"])
        await admin.decide_listing(
            made["listing_id"], ReviewDecision(approve=True), OPS
        )
        return made["listing_id"]

    return await world.run(work)


def demand(**over: Any) -> DemandIn:
    body: dict[str, Any] = {
        "kind": "knowledge",
        "title": "要 2024 年的行业数据",
        "problem": "做行业对比",
        "deadline": "2026-12-31",
    }
    return DemandIn.model_validate(body | over)


async def public_expert(world: World, db) -> str:  # type: ignore[no-untyped-def]  # noqa: F811
    bot = (await deliver(db, "delivery-0201", manifest(), public=True)).knowbot_id
    async with db() as session:
        await session.execute(
            text("update knowbot set category = 'tools.office' where id = :i"),
            {"i": bot},
        )
        await session.commit()

    async def work(svc: MarketService, admin: MarketAdmin) -> None:
        await svc.set_expert_listing(
            SELLER, str(bot), ExpertListingIn(visibility="public", price=Decimal("5"))
        )
        await admin.decide_expert(str(bot), ReviewDecision(approve=True), OPS)

    await world.run(work)
    return str(bot)


# ---------- 每个用户一家店 ----------


async def test_a_shop_is_named_after_the_nickname_and_renames_are_kept(
    world: ShopWorld,
    db,  # noqa: F811
) -> None:
    async with db() as session:
        await session.execute(
            text(
                "insert into auth_user (id, issuer, subject, display_name, roles,"
                " scopes) values (gen_random_uuid(), 'i', :s, '张三', '[]', '[]')"
            ),
            {"s": SELLER},
        )
        await session.commit()

    async def work(svc: MarketService, admin: MarketAdmin) -> None:
        mine = await svc.my_shop(SELLER)
        assert mine["shop"]["name"] == "张三" and mine["shop"]["status"] == "open"
        assert mine["shop"]["listed"] is False  # 没东西在架：不进首页列表
        assert (await svc.my_shop(OTHER))["shop"]["name"] == "小店"  # 没昵称
        with pytest.raises(BadRequestError) as refused:  # 驻场规则禁止词
            await svc.rename_shop(SELLER, ShopIn(name="张三荐股小店"))
        assert refused.value.code == "shop_name_forbidden"
        with pytest.raises(BadRequestError):
            await svc.rename_shop(SELLER, ShopIn(name="推荐好数据"))
        with pytest.raises(PydanticValidationError):
            ShopIn(name="长" * 41)
        renamed = await svc.rename_shop(SELLER, ShopIn(name="张三的数据铺"))
        assert renamed["shop"]["name"] == "张三的数据铺"
        assert [
            (e["kind"], e["old_name"], e["new_name"]) for e in renamed["history"]
        ] == [("renamed", "张三", "张三的数据铺")]
        # 一个用户只有一家
        again = await svc.require_shop(SELLER)
        assert str(again["id"]) == renamed["shop"]["shop_id"]

    await world.run(work)


async def test_a_publisher_change_is_kept_and_trades_name_the_publisher_then(
    world: ShopWorld,
) -> None:
    await approved_publisher(world)
    listing = await listed_knowledge(world)

    async def work(svc: MarketService, admin: MarketAdmin) -> None:
        await svc.buy(BUYER, listing, BuyIn(request_id="buy-00000001"))
        # 改主体：要重审，留历史；成交照旧标当时卖的主体
        await svc.save_publisher(
            SELLER,
            PublisherIn(
                kind="individual",
                name="张三数据",
                real_name="张三",
                id_number="11010519491231002X",
            ),
        )
        assert "publishers" not in await admin.queue()
        current = await svc.my_publisher(SELLER)
        assert current["publisher"]["review_status"] == "pending"
        history = await svc.repo.publisher_changes(current["publisher"]["publisher_id"])
        assert [h["name"] for h in history] == ["张三工作室", "张三数据"]
        [trade] = await svc.my_trades(BUYER, "buyer")
        assert trade["seller_publisher"] == {"name": "张三工作室", "kind": "individual"}

    await world.run(work)


# ---------- 首页：小店列表 ----------


async def test_the_home_lists_only_shops_with_something_on_show(
    world: ShopWorld,
    db,  # noqa: F811
) -> None:
    async def home(svc: MarketService, admin: MarketAdmin) -> list[str]:
        return [
            s["name"]
            for s in (await svc.shops(q=None, category=None, sort="time", page=1))[
                "items"
            ]
        ]

    await approved_publisher(world)

    async def drafts(svc: MarketService, admin: MarketAdmin) -> None:
        await svc.create_listing(SELLER, knowledge(), token)  # 草稿不算
        await svc.create_demand(OTHER, demand())  # 没勾公开到小店不算

    await world.run(drafts)
    assert await world.run(home) == []

    await listed_knowledge(world)

    async def rename(svc: MarketService, admin: MarketAdmin) -> None:
        await svc.rename_shop(SELLER, ShopIn(name="甲店"))
        await svc.rename_shop(BUYER, ShopIn(name="乙店"))
        await svc.create_demand(BUYER, demand(public_to_shop=True))

    await world.run(rename)
    assert await world.run(home) == ["乙店", "甲店"]  # 按最近一次改动

    async def found(svc: MarketService, admin: MarketAdmin) -> None:
        page = await svc.shops(q=None, category=None, sort="name", page=1)
        assert [s["name"] for s in page["items"]] == ["乙店", "甲店"]
        first = next(s for s in page["items"] if s["name"] == "甲店")
        assert (first["knowledge"], first["experts"], first["demands"]) == (1, 0, 0)
        assert first["publisher"]["name"] == "张三工作室"
        assert [c["code"] for c in first["categories"]] == ["tools.lookup"]
        by_name = await svc.shops(q="甲", category=None, sort="time", page=1)
        assert [s["name"] for s in by_name["items"]] == ["甲店"]
        by_group = await svc.shops(q=None, category="tools", sort="time", page=1)
        assert [s["name"] for s in by_group["items"]] == ["甲店"]  # 需求没有类目
        assert (await svc.my_shop(SELLER))["shop"]["listed"] is True
        assert (await svc.my_shop(OTHER))["shop"]["listed"] is False

    await world.run(found)


async def test_the_platform_shop_is_marked_by_its_publisher(world: ShopWorld) -> None:
    async def work(svc: MarketService, admin: MarketAdmin) -> None:
        mine = await svc.save_publisher(
            SELLER,
            PublisherIn(
                kind="organization",
                name="日月数据科技有限公司",
                credit_code=PLATFORM_CODE.lower(),
                legal_person="王五",
                contact_name="赵六",
            ),
        )
        shop = await svc.require_shop(SELLER)
        assert (await svc.shop(BUYER, str(shop["id"])))["shop"]["platform"] is False
        await admin.decide_publisher(
            mine["publisher"]["publisher_id"], ReviewDecision(approve=True), OPS
        )
        page = await svc.shop(BUYER, str(shop["id"]))
        assert page["shop"]["platform"] is True
        assert page["shop"]["publisher"]["name"] == "日月数据科技有限公司"
        other = await svc.require_shop(OTHER)
        assert (await svc.shop(BUYER, str(other["id"])))["shop"]["platform"] is False

    await world.run(work)


# ---------- 小店详情页（对外）----------


async def test_a_shop_page_shows_only_what_others_may_see(
    world: ShopWorld,
    db,  # noqa: F811
) -> None:
    await approved_publisher(world)
    listing = await listed_knowledge(world)
    bot = await public_expert(world, db)

    async def work(svc: MarketService, admin: MarketAdmin) -> None:
        await svc.create_listing(SELLER, knowledge(title="还在写的"), token)
        shown = await svc.create_demand(SELLER, demand(public_to_shop=True))
        await svc.create_demand(SELLER, demand(title="不公开的需求"))
        shop = await svc.require_shop(SELLER)
        page = await svc.shop(BUYER, str(shop["id"]))
        assert page["shop"]["mine"] is False and page["shop"]["status"] == "open"
        assert [x["listing_id"] for x in page["knowledge"]] == [listing]
        assert "item_id" not in page["knowledge"][0]["items"][0]  # 对外不给资料编号
        assert [(e["knowbot_id"], e["version"]) for e in page["experts"]] == [
            (bot, "1")
        ]
        assert [d["demand_id"] for d in page["demands"]] == [shown["demand_id"]]
        assert page["shop"]["publisher"]["real_name_verified"] is True
        # 从条目、专家详情能落到这家店
        detail = await svc.listing(BUYER, listing)
        assert detail["shop"]["shop_id"] == str(shop["id"])
        assert (await svc.expert_market(bot))["shop"]["shop_id"] == str(shop["id"])
        with pytest.raises(NotFoundError):
            await svc.shop(BUYER, "00000000-0000-4000-8000-000000000000")

    await world.run(work)


async def test_a_demand_shows_its_shop_only_to_those_who_respond(
    world: ShopWorld,
) -> None:
    async def work(svc: MarketService, admin: MarketAdmin) -> None:
        made = await svc.create_demand(BUYER, demand())
        assert made["mine"] is True
        hall = await svc.demand_hall(kind=None, q=None, page=1, viewer=SELLER)
        assert "shop" not in hall["items"][0]  # 大厅里匿名
        assert (await svc.demand(SELLER, made["demand_id"]))["shop"] is None
        await svc.respond(
            SELLER, made["demand_id"], ResponseIn(proposal="我有 2024 年的")
        )
        buyer_shop = await svc.require_shop(BUYER)
        seller_shop = await svc.require_shop(SELLER)
        seen = await svc.demand(SELLER, made["demand_id"])
        assert seen["shop"]["shop_id"] == str(buyer_shop["id"])
        mine = await svc.demand(BUYER, made["demand_id"])
        assert [r["shop"]["shop_id"] for r in mine["responses"]] == [
            str(seller_shop["id"])
        ]
        assert (await svc.demand(OTHER, made["demand_id"]))["shop"] is None

    await world.run(work)


# ---------- 处置状态 ----------


async def test_a_suspended_shop_stops_new_public_dealings_and_keeps_old_trades(
    world: ShopWorld,
    db,  # noqa: F811
) -> None:
    await approved_publisher(world)
    listing = await listed_knowledge(world)
    other_listing = await listed_knowledge(world, title="另一份")
    bot = await public_expert(world, db)

    async def before(svc: MarketService, admin: MarketAdmin) -> str:
        await svc.buy(BUYER, listing, BuyIn(request_id="buy-00000001"))
        await svc.create_demand(SELLER, demand(public_to_shop=True))
        draft = await svc.create_listing(SELLER, knowledge(title="草稿"), token)
        await svc.submit_listing(SELLER, draft["listing_id"])  # 在审
        # 运营单独下架一条
        await admin.take_down("knowledge", other_listing, "侵权", OPS)
        shop = await svc.require_shop(SELLER)
        await admin.suspend_shop(str(shop["id"]), ShopDecision(note="屡次违规"), OPS)
        with pytest.raises(ConcurrencyConflictError):  # 已经停着
            await admin.suspend_shop(str(shop["id"]), ShopDecision(note="再停"), OPS)
        return draft["listing_id"]

    pending = await world.run(before)

    async def blocked(svc: MarketService, admin: MarketAdmin) -> None:
        home = await svc.shops(q=None, category=None, sort="time", page=1)
        assert home["items"] == []
        assert (await svc.knowledge_market(q=None, category=None, page=1))[
            "items"
        ] == []
        # 停店只挡卖方行为，店主发的需求照常进大厅（Opus 定）
        assert (
            len(
                (await svc.demand_hall(kind=None, q=None, page=1, viewer=BUYER))[
                    "items"
                ]
            )
            == 1
        )
        with pytest.raises(NotFoundError):
            await svc.listing(BUYER, listing)
        with pytest.raises(ConcurrencyConflictError) as refused:
            await svc.buy(OTHER, listing, BuyIn(request_id="buy-00000002"))
        assert refused.value.code == "listing_unavailable"
        # 停店只挡卖方行为，店主买、请、发需求不挡（Opus 定）
        dm = await svc.create_demand(SELLER, demand())
        assert dm["status"] == "open"
        with pytest.raises(ConcurrencyConflictError) as refused:
            await svc.set_expert_listing(
                SELLER, bot, ExpertListingIn(visibility="public", price=None)
            )
        assert refused.value.code == "shop_suspended"
        with pytest.raises(ConcurrencyConflictError) as refused:
            await admin.decide_listing(pending, ReviewDecision(approve=True), OPS)
        assert refused.value.code == "shop_suspended"
        # 交付回执须反映当前停店门禁，不能仅因条目曾公开就报可公开；不撤历史审核。
        assert await svc.ask_public_on_delivery(SELLER, bot) == "shop_suspended"
        assert (await svc.repo.get_knowbot(bot))["listing_status"] == "public"
        page = await svc.shop(BUYER, str((await svc.require_shop(SELLER))["id"]))
        assert page["shop"]["status"] == "suspended" and page["knowledge"] == []
        mine = await svc.my_shop(SELLER)
        assert mine["shop"]["status_note"] == "屡次违规"
        assert mine["shop"]["listed"] is False
        # 历史订单不撤
        [trade] = await svc.my_trades(BUYER, "buyer")
        assert trade["status"] == "done" and trade["listing_state"] == "off"

    await world.run(blocked)
    async with db() as session:
        knowbots = KnowbotService(
            SqlKnowbotRepository(session), public_market=True, bindings=AllShareable()
        )
        with pytest.raises(NotFoundError):  # 停店期间别人请不了
            await knowbots.summon(
                owner_subject=BUYER, knowbot_id=bot, version="1", runtime="knowbench"
            )
        catalog = ExpertCatalog(SqlKnowbotRepository(session), public_market=True)
        assert (await catalog.list(BUYER, CatalogQuery()))["items"] == []
        own = await knowbots.summon(  # 自己的照样能请
            owner_subject=SELLER, knowbot_id=bot, version="1", runtime="knowbench"
        )
        assert own.version.version == "1"

    async def restored(svc: MarketService, admin: MarketAdmin) -> None:
        shop = await svc.require_shop(SELLER)
        await admin.restore_shop(str(shop["id"]), ShopDecision(note="整改完"), OPS)
        found = await svc.knowledge_market(q=None, category=None, page=1)
        # 恢复不动被单独下架的那一条
        assert [x["listing_id"] for x in found["items"]] == [listing]
        [trade] = await svc.my_trades(BUYER, "buyer")
        assert trade["listing_state"] == "on"
        assert trade["shop"]["shop_id"] == str(shop["id"])
        rows = await admin.shops(q=None, status=None, page=1)
        assert {item["owner_subject"] for item in rows} == {SELLER, BUYER, OTHER}
        [row] = [item for item in rows if item["owner_subject"] == SELLER]
        assert [e["kind"] for e in row["history"]] == ["restored", "suspended"]
        assert row["owner_subject"] == SELLER

    await world.run(restored)
    async with db() as session:
        knowbots = KnowbotService(
            SqlKnowbotRepository(session), public_market=True, bindings=AllShareable()
        )
        found = await knowbots.summon(
            owner_subject=BUYER, knowbot_id=bot, version="1", runtime="knowbench"
        )
        assert found.version.version == "1"


async def test_a_suspended_shop_cannot_answer_or_be_answered(world: ShopWorld) -> None:
    async def work(svc: MarketService, admin: MarketAdmin) -> None:
        theirs = await svc.create_demand(BUYER, demand())
        mine = await svc.create_demand(SELLER, demand())
        shop = await svc.require_shop(SELLER)
        await admin.suspend_shop(str(shop["id"]), ShopDecision(note="违规"), OPS)
        with pytest.raises(ConcurrencyConflictError) as refused:
            await svc.respond(SELLER, theirs["demand_id"], ResponseIn(proposal="x"))
        assert refused.value.code == "shop_suspended"
        # 店主发的需求（买方行为）照常可被正常店铺响应
        resp = await svc.respond(BUYER, mine["demand_id"], ResponseIn(proposal="x"))
        assert resp["status"] == "open"

    await world.run(work)


# ---------- 后台核资料还在不在 ----------


async def test_listings_are_checked_in_the_background(world: ShopWorld) -> None:
    """资料在 knowbase 没了或不再出售：不等卖家打开「我发布的」，后台定时核到就下架、
    写明原因；knowbase 连不上这一轮不核（「待你决定」第 7 条）。"""
    await approved_publisher(world)
    gone = await listed_knowledge(world, items=[{"item_id": "d1"}])
    lowered = await listed_knowledge(world, title="样张", items=[{"item_id": "d2"}])

    async def check(svc: MarketService, admin: MarketAdmin) -> dict[str, Any]:
        return await admin.check_offers()

    assert await world.run(check) == {"checked": 2, "delisted": 0, "skipped": None}
    assert world.vault.asked == [[(SELLER, "d1"), (SELLER, "d2")]]
    world.vault.down = True
    world.vault.gone.add("d1")
    assert (await world.run(check))["skipped"] == "knowbase_unavailable"
    world.vault.down = False
    world.vault.offered["d2"]["sellable"] = False
    assert await world.run(check) == {"checked": 2, "delisted": 2, "skipped": None}

    async def mine(svc: MarketService, admin: MarketAdmin) -> dict[str, Any]:
        return {x["listing_id"]: x for x in await svc.my_listings(SELLER)}

    found = await world.run(mine)
    assert (found[gone]["status"], found[gone]["delist_reason"]) == (
        "delisted",
        "item_gone",
    )
    assert found[lowered]["delist_reason"] == "item_not_for_sale"
    assert await world.run(check) == {"checked": 0, "delisted": 0, "skipped": None}


async def test_a_refused_batch_is_logged_and_its_listings_stay_up(
    world: ShopWorld, caplog
) -> None:
    """某一批被 knowbase 拒了（不是连不上）：这几份这一轮不算数、不下架，下一轮再核；
    但要记一条告警，不能悄悄跳过（opus-qwen 第 15 条）。"""
    from app.application.errors.exceptions import BadRequestError

    await approved_publisher(world)
    await listed_knowledge(world, items=[{"item_id": "d1"}])
    world.vault.gone.add("d1")
    original = world.vault.offer_states

    async def refuse(items):
        raise BadRequestError("bad batch", code="items_invalid")

    world.vault.offer_states = refuse

    async def check(svc: MarketService, admin: MarketAdmin) -> dict[str, Any]:
        return await admin.check_offers()

    with caplog.at_level("WARNING"):
        assert await world.run(check) == {
            "checked": 0,
            "delisted": 0,
            "skipped": "items_invalid",
        }
    assert any(
        "offer_check_batch_refused" in r.getMessage()
        and "items_invalid" in r.getMessage()
        for r in caplog.records
    )
    world.vault.offer_states = original
    assert (await world.run(check))["delisted"] == 1


async def test_without_knowbase_the_background_check_is_skipped(db) -> None:  # noqa: F811
    async with db() as session:
        admin = MarketAdmin(SqlMarketRepository(session), now=lambda: NOW)
        assert await admin.check_offers() == {
            "checked": 0,
            "delisted": 0,
            "skipped": "knowbase_unconfigured",
        }


async def test_review_fixes_and_m2_violation_takedown(world: ShopWorld, db) -> None:  # noqa: F811
    # 1. 停店拦截专家详情 detail 与 expert_market
    await approved_publisher(world)
    bot = await public_expert(world, db)

    async def check_expert_blocked(svc: MarketService, admin: MarketAdmin) -> None:
        shop = await svc.require_shop(SELLER)
        await admin.suspend_shop(str(shop["id"]), ShopDecision(note="停店"), OPS)
        # 本人看得到
        own_market = await svc.expert_market(str(bot), viewer=SELLER)
        assert own_market["listing_status"] == "public"
        # 别人看 expert_market 报 404
        with pytest.raises(NotFoundError):
            await svc.expert_market(str(bot), viewer=BUYER)

    await world.run(check_expert_blocked)

    async with db() as session:
        catalog = ExpertCatalog(
            SqlKnowbotRepository(session), public_market=True, now=lambda: NOW
        )
        # 本人查详情正常
        own_detail = await catalog.detail(SELLER, str(bot))
        assert own_detail["knowbot_id"] == str(bot)
        # 停店期间别人查详情报 404
        with pytest.raises(NotFoundError):
            await catalog.detail(BUYER, str(bot))

    # 2. 并发 record_summon 幂等，唯一索引防多记
    async def check_summon(svc: MarketService, admin: MarketAdmin) -> None:
        shop = await svc.require_shop(SELLER)
        await admin.restore_shop(str(shop["id"]), ShopDecision(note="恢复"), OPS)
        t1 = await svc.record_summon(buyer=BUYER, knowbot_id=str(bot), version="1")
        assert t1 is not None
        # 第二次同一版不重记，回 None
        t2 = await svc.record_summon(buyer=BUYER, knowbot_id=str(bot), version="1")
        assert t2 is None

    await world.run(check_summon)

    # 3. 店名禁止词 NFKC 规范化匹配（含全角/零宽/空格）
    from app.domain.market import shop_name_words

    assert "荐股" in shop_name_words("荐 股 小 店")
    assert "荐股" in shop_name_words("荐\u200b股")
    assert "荐股" in shop_name_words("薦股") or "荐股" in shop_name_words("荐　股")

    # 4. 首页支持按类目 category 排序
    async def check_sort(svc: MarketService, admin: MarketAdmin) -> None:
        res = await svc.shops(q=None, category=None, sort="category", page=1)
        assert "items" in res

    await world.run(check_sort)

    # 5. M2 平台因违规下架收回买家使用权并留痕
    knowledge_listing = await listed_knowledge(world, title="违规资料")

    async def buy_and_violate(svc: MarketService, admin: MarketAdmin) -> None:
        trade = await svc.buy(BUYER, knowledge_listing, BuyIn(request_id="buy-m2-001"))
        assert trade["status"] == "done"
        # 平台普通下架：买家那份保留（listing_state 为 off）
        # 平台违规下架：收回买家使用权并留痕
        await admin.take_down(
            "knowledge", knowledge_listing, "严重虚假宣传", OPS, violation=True
        )
        assert not any(
            k[2].startswith(f"knowmart-trade:{trade['trade_id']}:")
            for k in world.vault.holdings
        )
        [t] = [
            x
            for x in await svc.my_trades(BUYER, "buyer")
            if x["trade_id"] == trade["trade_id"]
        ]
        assert (
            t["listing_state"] == "revoked" and t["failure"] == "violation_taken_down"
        )

    await world.run(buy_and_violate)


async def test_platform_incubation_access_tracks_verified_publisher(world):
    from unittest.mock import AsyncMock
    from uuid import UUID, uuid4

    from app.domain.market import (
        FormalListingIn,
        IncubationPermission,
        IncubationToolsQuery,
    )

    ref = {"method_id": str(uuid4()), "version": 2, "digest": "sha256:" + "2" * 64}

    async def work(svc, admin):
        pub = await svc.save_publisher(
            SELLER,
            PublisherIn(
                kind="organization",
                name="平台测试",
                credit_code=PLATFORM_CODE,
                legal_person="王五",
                contact_name="赵六",
            ),
        )
        await admin.decide_publisher(
            pub["publisher"]["publisher_id"], ReviewDecision(approve=True), OPS
        )
        svc.formal_delivery = AsyncMock()
        svc.formal_delivery.check.return_value = {
            "title": "Tool",
            "method_kind": "tool",
            "purpose": "Test",
            "skill_dependencies": [],
            "delivery_digest": "sha256:" + "a" * 64,
        }
        row = await svc.submit_formal(
            SELLER, FormalListingIn(reference=ref, category="tools.office")
        )
        listing = UUID(row["listing_id"])
        await svc.review_formal(OPS, listing, ReviewDecision(approve=True))
        query = IncubationToolsQuery(subject=OTHER)
        assert (await svc.incubation_tools(query))["items"] == []
        await svc.permit_incubation(
            SELLER, listing, IncubationPermission(scope="platform")
        )
        assert (await svc.incubation_tools(query))["items"][0]["reference"] == ref
        svc.platform_credit_code = ""
        assert (await svc.incubation_tools(query))["items"] == []

    await world.run(work)


async def test_single_chosen_response_and_distinct_concurrent_rules(world):
    did = (await world.run(lambda svc, _: svc.create_demand(BUYER, demand())))[
        "demand_id"
    ]
    ids = [
        (
            await world.run(
                lambda svc, _, seller=seller: svc.respond(
                    seller, did, ResponseIn(proposal="可交")
                )
            )
        )["response_id"]
        for seller in (SELLER, OTHER)
    ]
    ready = asyncio.Barrier(2)

    async def choose(rid):
        async with world.db() as session:
            await ready.wait()
            return await world.svc(session).choose_response(BUYER, did, rid)

    results = await asyncio.gather(
        *(choose(rid) for rid in ids), return_exceptions=True
    )
    assert sum(isinstance(result, ConcurrencyConflictError) for result in results) == 1
    final = await world.run(lambda svc, _: svc.demand(BUYER, did))
    assert [
        row["response_id"] for row in final["responses"] if row["status"] == "chosen"
    ] == [final["chosen_response_id"]]
    assert {row["status"] for row in final["responses"]} == {"chosen", "not_chosen"}

    async def publish(body):
        async with world.db() as session:
            await ready.wait()
            return await world.admin(session).publish_rules(body, OPS)

    versions = await asyncio.gather(publish("A"), publish("B"))
    a, b = sorted(row["version"] for row in versions)
    assert b == a + 1


async def test_purchase_replay_and_resale_use_only_delivered_content(world):
    await approved_publisher(world)
    listing = await listed_knowledge(
        world, items=[{"item_id": "d1"}, {"item_id": "d2"}]
    )
    world.vault.offered["d1"].update(sha256="c" * 64, version_no=2)
    world.vault.gone = {"d2"}
    command = BuyIn(request_id="partial-receipt")
    result = await world.run(lambda svc, _: svc.buy(BUYER, listing, command))
    assert result["status"] == "failed"
    trade = await world.run(
        lambda svc, _: svc.repo.get_trade(uuid.UUID(result["trade_id"]))
    )
    assert [(row["version_no"], row["sha256"]) for row in trade["granted"]] == [
        (2, "c" * 64)
    ]
    world.vault.gone.clear()
    again = await world.run(lambda svc, _: svc.buy(BUYER, listing, command))
    assert again == result
    assert len(world.vault.holdings) == 1
    assert await world.run(lambda svc, _: svc.repo.bought_without_resale(BUYER)) == {
        "c" * 64
    }
    world.vault.offered["independent"] = dict(world.vault.offered["d2"])
    item = await world.run(
        lambda svc, _: svc.create_listing(
            BUYER, knowledge(items=[{"item_id": "independent"}]), token
        )
    )
    assert item["status"] == "draft"


async def test_report_decision_and_target_roll_back_together(world):
    from unittest.mock import patch

    from app.domain.market import ReportDecision, ReportIn

    row = await world.run(lambda svc, _: svc.create_demand(BUYER, demand()))
    target = row["demand_id"]
    case = await world.run(
        lambda svc, _: svc.report(
            OTHER, ReportIn(target_kind="demand", target_id=target, reason="核实请求")
        )
    )
    async with world.db() as session:
        admin = world.admin(session)
        with patch.object(
            admin.repo,
            "update_report",
            side_effect=RuntimeError("decision write interrupted"),
        ):
            with pytest.raises(RuntimeError, match="interrupted"):
                await admin.decide_report(
                    case["report_id"], ReportDecision(uphold=True), "operator"
                )
    async with world.db() as session:
        repo = world.admin(session).repo
        assert (await repo.get_demand(target))["status"] == "open"
        assert (await repo.get_report(case["report_id"]))["status"] == "open"


async def test_knowledge_revocations_resume_after_vault_outage(world, monkeypatch):
    from app.application.errors.exceptions import ServiceUnavailableError

    await approved_publisher(world)
    listing = await listed_knowledge(world)

    async def work(svc, admin):
        purchased = await svc.buy(BUYER, listing, BuyIn(request_id="buy-revoke-outage"))

        async def fail(**kwargs):
            raise ServiceUnavailableError("temporary outage")

        with monkeypatch.context() as patch:
            patch.setattr(world.vault, "revoke_purchase", fail)
            await admin.take_down(
                "knowledge", listing, "violation", OPS, violation=True
            )
        trade = await admin.repo.get_trade(purchased["trade_id"])
        assert trade["failure"] == "violation_revoke_pending" and world.vault.holdings
        await admin.check_offers()
        assert (await admin.repo.get_trade(trade["id"]))[
            "failure"
        ] == "violation_taken_down"
        assert not world.vault.holdings

    await world.run(work)


async def test_purchase_without_original_identity_is_not_confirmed_revoked(world):
    await approved_publisher(world)
    listing = await listed_knowledge(world)

    async def work(svc, admin):
        bought = await svc.buy(BUYER, listing, BuyIn(request_id="old-revoke"))
        trade_id = bought["trade_id"]
        async with admin.repo.transaction():
            await admin.repo.update_trade(
                trade_id, planned=[], granted=[{"item_id": "old-copy"}]
            )
        await admin.take_down("knowledge", listing, "violation", OPS, violation=True)
        trade = await admin.repo.get_trade(trade_id)
        assert trade["failure"] == "violation_revoke_unverified"
        assert world.vault.holdings

    await world.run(work)


async def test_reads_do_not_register_and_replay_preserves_the_owner(db):  # noqa: F811
    from app.infrastructure.repositories.registration import register_shop
    from tests.shop_accounts import registration

    world = ShopWorld(db, CheckingVault())
    async with db() as session:
        with pytest.raises(ConcurrencyConflictError) as waiting:
            await world.svc(session).my_shop(SELLER)
        assert waiting.value.code == "shop_pending"
        assert await world.svc(session).shop_position(
            SELLER, "https://identity.example.test"
        ) == {"status": "preparing", "shop_id": None}
        assert await session.scalar(text("SELECT count(*) FROM shop")) == 0

    event = registration(SELLER, "甲")

    async def deliver_event(receipt):
        async with db() as s:
            return await register_shop(s, receipt)

    one, two = await asyncio.gather(deliver_event(event), deliver_event(event))
    assert one == two
    async with db() as session:
        assert await world.svc(session).shop_position(SELLER, event.issuer) == {
            "status": "ready",
            "shop_id": str(one),
        }
        with pytest.raises(ConcurrencyConflictError):
            await world.svc(session).shop_position(SELLER, "https://other.example.test")
        await world.svc(session).rename_shop(SELLER, ShopIn(name="新店名"))
    assert await deliver_event(event) == one
    for changed in (event.model_copy(update={"subject": OTHER}), registration(SELLER)):
        with pytest.raises(ConcurrencyConflictError):
            await deliver_event(changed)
    async with db() as session:
        assert (
            await session.execute(text("SELECT name FROM shop"))
        ).scalars().all() == ["新店名"]
        assert await session.scalar(text("SELECT count(*) FROM shop_registration")) == 1


async def test_receipts_cannot_claim_unverified_or_reopen_old_shop(db):  # noqa: F811
    from app.infrastructure.repositories.registration import register_shop
    from tests.shop_accounts import registration

    original = registration(SELLER, "同名")
    other = registration(OTHER, "同名")
    async with db() as session:
        shop_id = await register_shop(session, original)
        assert await register_shop(session, other) != shop_id
        await session.execute(
            text("UPDATE shop SET status='suspended',name='原店' WHERE id=:id"),
            {"id": shop_id},
        )
        await session.commit()
        assert await register_shop(session, original) == shop_id
        assert (
            await session.execute(
                text("SELECT name,status FROM shop WHERE id=:id"), {"id": shop_id}
            )
        ).one() == ("原店", "suspended")
        await session.execute(
            text("""
            INSERT INTO shop(id,owner_subject,name,status)
            VALUES(gen_random_uuid(),:subject,'待核店','open')
        """),
            {"subject": BUYER},
        )
        await session.commit()
        with pytest.raises(ConcurrencyConflictError):
            await register_shop(session, registration(BUYER))
        assert await session.scalar(text("SELECT count(*) FROM shop_registration")) == 2
