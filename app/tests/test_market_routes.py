"""供需市场的接口（SDD 0018 第十一节）：要会话、信封、状态码；管理端要运营。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

import app.interfaces.http.middleware.auth as auth_middleware
from app.interfaces.endpoints import market_routes
from app.main import app
from tests.staff_fixtures import assign_case, directory, staff_login
from tests.test_auth_routes_security import FakeAuthService, session
from tests.test_knowbot_routes import CSRF, ORIGIN


class FakeMarket:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def rules(self) -> dict[str, Any]:
        return {"version": 0, "body": "# 驻场规则", "created_at": None}

    async def knowledge_market(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(("knowledge_market", kw))
        return {"items": [], "total": 0, "page": kw["page"], "page_size": 24}

    async def create_demand(self, subject: str, body: Any) -> dict[str, Any]:
        self.calls.append(("create_demand", subject, body.title))
        return {"demand_id": "d1", "title": body.title}

    async def my_trades(
        self, subject: str, role: str, *, request_id: str | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append(("my_trades", subject, role, request_id))
        return []

    async def shops(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(("shops", kw))
        return {"items": [], "total": 0, "page": kw["page"], "page_size": 24}

    async def my_shop(self, subject: str) -> dict[str, Any]:
        self.calls.append(("my_shop", subject))
        return {"shop": {"name": "小店"}}

    async def rename_shop(self, subject: str, body: Any) -> dict[str, Any]:
        self.calls.append(("rename_shop", subject, body.name))
        return {"shop": {"name": body.name}}

    async def materials(self, user_token: Any) -> list[dict[str, Any]]:
        self.calls.append(("materials", await user_token()))
        return [{"material_id": "m1", "name": "行业数据.csv", "sellable": True}]


class FakeAdmin:
    async def queue(self) -> dict[str, Any]:
        return {"publishers": [], "licenses": [], "knowledge": [], "experts": []}

    async def trades(self, page: int):
        return {"page": page, "items": []}

    async def reports(self, status: str):
        return {"status": status, "items": []}


@pytest.fixture
def market(monkeypatch: pytest.MonkeyPatch):
    directory(
        monkeypatch,
        "market",
        "qualification",
        "product",
        "trade",
        "governance",
        "finance",
        "review",
    )
    fake = FakeMarket()
    fake_auth = FakeAuthService(
        {
            "member": session("web", "profile:read"),
            "operator": staff_login(session("admin"), "market"),
            "investigator": staff_login(session("admin"), "governance"),
            "trade": staff_login(session("admin"), "trade"),
            "finance": staff_login(session("admin"), "finance"),
            "independent": staff_login(session("admin"), "review"),
            "reviewer": staff_login(
                session("admin"), "product", subject="staff-product"
            ),
            "staff": staff_login(session("admin"), "qualification"),
            "unassigned": session("admin"),
        }
    )
    monkeypatch.setattr(auth_middleware, "web_auth_service", fake_auth)
    monkeypatch.setattr(auth_middleware, "admin_auth_service", fake_auth, raising=False)
    app.dependency_overrides[market_routes._service] = lambda: fake
    app.dependency_overrides[market_routes._admin] = lambda: FakeAdmin()
    yield fake
    app.dependency_overrides.clear()


def client(cookie: str | None = "member", name: str = "sunmoonai_knowmart_web_sid"):
    c = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    )
    if cookie:
        c.cookies.set(name, cookie)
    return c


BASE = "/api/web/v1/knowmart/market"


async def test_web_endpoints_need_a_session_and_answer_in_an_envelope(market) -> None:
    async with client(None) as c:
        assert (await c.get(f"{BASE}/rules")).status_code == 401
    async with client() as c:
        rules = await c.get(f"{BASE}/rules")
        assert rules.status_code == 200 and rules.headers["cache-control"] == "no-store"
        assert rules.json()["contract_version"] == 1 and rules.json()["version"] == 0
        listed = await c.get(f"{BASE}/knowledge", params={"q": "行业", "page": 2})
        assert listed.json()["page"] == 2
        assert market.calls[0] == (
            "knowledge_market",
            {"q": "行业", "category": None, "page": 2},
        )
        trades = await c.get(f"{BASE}/trades", params={"role": "seller"})
        assert trades.json()["items"] == []
        assert market.calls[-1] == ("my_trades", "user-123", "seller", None)
        assert (await c.get(f"{BASE}/trades?request_id=retry-0001")).status_code == 200
        assert market.calls[-1] == ("my_trades", "user-123", "buyer", "retry-0001")
        assert (
            await c.get(f"{BASE}/trades?request_id=retry-0001&request_id=retry-0002")
        ).status_code == 422
        headers = {"Origin": ORIGIN, "X-CSRF-Token": CSRF}
        bad = await c.post(
            f"{BASE}/demands", json={"kind": "expert", "title": "x"}, headers=headers
        )
        assert bad.status_code == 422
        made = await c.post(
            f"{BASE}/demands",
            json={
                "kind": "expert",
                "title": "要一位看财报的专家",
                "problem": "看三年财报",
                "deadline": "2099-01-01",
            },
            headers=headers,
        )
        assert made.status_code == 201 and made.json()["demand"]["demand_id"] == "d1"
        assert market.calls[-1] == ("create_demand", "user-123", "要一位看财报的专家")


async def test_admin_endpoints_are_not_for_web_users(market) -> None:
    async with client() as c:
        denied = await c.get("/api/admin/v1/knowmart/market/queue")
        assert denied.status_code in (401, 403)


async def test_materials_come_from_knowbase_with_the_users_token(market) -> None:
    """写知识条目选的资料：用户交给 knowmart 的（user-data/v2 的 knowmart 栏）。"""

    async def provide() -> str:
        return "knowbase-token"

    app.dependency_overrides[market_routes._token] = lambda: provide
    async with client() as c:
        got = await c.get(f"{BASE}/knowledge/materials")
        assert got.status_code == 200 and got.headers["cache-control"] == "no-store"
        assert [m["material_id"] for m in got.json()["items"]] == ["m1"]
        assert market.calls[-1] == ("materials", "knowbase-token")
        # 资料不分应用：买知识不再收「放进哪个应用」
        refused = await c.post(
            f"{BASE}/knowledge/l1/buy",
            json={"request_id": "buy-00001", "target_app": "knowbench"},
            headers={"Origin": ORIGIN, "X-CSRF-Token": CSRF},
        )
        assert refused.status_code == 422


async def test_shop_endpoints(market) -> None:
    """小店：首页列表按店名、类目找，按时间或店名排；我的小店改店名要 CSRF。"""
    async with client() as c:
        assert (
            await c.get(f"{BASE}/formal-methods/incubation-permissions")
        ).status_code == 404
        listed = await c.get(f"{BASE}/shops", params={"q": "张", "sort": "name"})
        assert listed.status_code == 200
        assert market.calls[-1] == (
            "shops",
            {"q": "张", "category": None, "sort": "name", "page": 1},
        )
        assert (
            await c.get(f"{BASE}/shops", params={"sort": "sales"})
        ).status_code == 422
        assert (await c.get(f"{BASE}/shop")).json()["shop"]["name"] == "小店"
        assert (await c.put(f"{BASE}/shop", json={"name": "甲店"})).status_code == 403
        headers = {"Origin": ORIGIN, "X-CSRF-Token": CSRF}
        renamed = await c.put(f"{BASE}/shop", json={"name": "甲店"}, headers=headers)
        assert renamed.json()["shop"]["name"] == "甲店"
        assert market.calls[-1] == ("rename_shop", "user-123", "甲店")


async def test_the_old_manual_sweep_is_gone(market) -> None:
    async with client("operator", "sunmoonai_knowmart_admin_sid") as c:
        swept = await c.post(
            "/api/admin/v1/knowmart/market/sweep",
            headers={"Origin": "http://localhost:5173", "X-CSRF-Token": CSRF},
        )
        assert swept.status_code == 404, swept.text


@pytest.mark.parametrize(
    "account,allowed",
    [
        ("operator", None),
        ("trade", "trades"),
        ("finance", None),
        ("investigator", "reports"),
        ("independent", None),
    ],
)
async def test_admin_reads_follow_business_assignment(market, account, allowed):
    async with client(account, "sunmoonai_knowmart_admin_sid") as c:
        for page in ("trades", "reports"):
            answer = await c.get("/api/admin/v1/knowmart/market/" + page)
            assert answer.status_code == (200 if allowed == page else 403), answer.text


@pytest.mark.parametrize("violation", [None, True])
async def test_takedown_default_and_explicit_violation_reach_existing_admin_service(
    market, violation
):
    calls = []

    class Admin:
        async def take_down(self, kind, target_id, note, reviewer, *, violation=False):
            calls.append((kind, target_id, note, reviewer, violation))

    app.dependency_overrides[market_routes._admin] = lambda: Admin()
    body = {"kind": "knowledge", "target_id": "synthetic", "note": "test reason"}
    if violation is not None:
        body["violation"] = violation
    async with client("operator", "sunmoonai_knowmart_admin_sid") as c:
        denied = await c.post(
            "/api/admin/v1/knowmart/market/takedown",
            json=body,
            headers={"Origin": "http://localhost:5173", "X-CSRF-Token": CSRF},
        )
        assert denied.status_code == 403 and not calls
    async with client("investigator", "sunmoonai_knowmart_admin_sid") as c:
        response = await c.post(
            "/api/admin/v1/knowmart/market/takedown",
            json=body,
            headers={"Origin": "http://localhost:5173", "X-CSRF-Token": CSRF},
        )
    assert response.status_code == 204, response.text
    assert len(calls) == 1 and calls[0][-1] is bool(violation)


async def test_formal_acquisition_and_independent_review(market, monkeypatch, tmp_path):
    from uuid import UUID

    listing = UUID("ac013a6a-a246-49e3-b422-042ba0a71152")

    async def acquire(subject, listing_id):
        assert subject == "user-123" and listing_id == listing
        return {"listing_id": str(listing), "status": "acquired"}

    async def review(subject, listing_id, decision):
        assert subject == "staff-product" and listing_id == listing and decision.approve
        return {"listing_id": str(listing), "status": "listed"}

    market.acquire_formal = acquire
    market.review_formal = review
    path = f"{BASE}/formal-methods/listings/{listing}/acquisitions"
    admin = f"/api/admin/v1/knowmart/market/formal-methods/listings/{listing}/review"
    async with client() as c:
        resp = await c.post(path, headers={"Origin": ORIGIN, "X-CSRF-Token": CSRF})
        assert resp.status_code == 200 and resp.json()["status"] == "acquired"
        assert (await c.post(admin, json={"approve": True})).status_code in (401, 403)
    async with client("reviewer", "sunmoonai_knowmart_admin_sid") as c:
        denied = await c.post(
            admin,
            json={"approve": True},
            headers={"Origin": "http://localhost:5173", "X-CSRF-Token": CSRF},
        )
        assert denied.status_code == 403
        assign_case(
            monkeypatch, tmp_path, "review_formal", "staff-product", listing_id=listing
        )
        resp = await c.post(
            admin,
            json={"approve": True},
            headers={"Origin": "http://localhost:5173", "X-CSRF-Token": CSRF},
        )
        assert resp.status_code == 200


def test_runtime_file_paths_versions_and_notices_are_verbatim():
    from app.infrastructure.external.formal_method_delivery import DeliveredSkill

    reference = {
        "method_id": "ac013a6a-a246-49e3-b422-042ba0a71152",
        "version": 1,
        "digest": "sha256:" + "1" * 64,
    }
    packet = {
        "method": reference,
        "version": "v1 ",
        "manifest_digest": reference["digest"],
        "terms": {"origin": "test/package", "notices": ["  作者声明\n"]},
        "files": [
            {
                "path": "assets/notice ",
                "size": 0,
                "sha256": "2" * 64,
                "media_type": "text/plain",
                "data_base64": "",
            }
        ],
    }
    assert DeliveredSkill.model_validate(packet).model_dump(mode="json") == packet


async def test_scoped_market_staff_queue_and_revocation(market, monkeypatch):
    class Queue:
        async def queue(self):
            return {
                k: [k]
                for k in (
                    "publishers",
                    "licenses",
                    "approved_publishers",
                    "knowledge",
                    "experts",
                    "formal_listings",
                )
            }

    app.dependency_overrides[market_routes._admin] = Queue
    async with client("staff", "sunmoonai_knowmart_admin_sid") as c:
        url = "/api/admin/v1/knowmart/market/queue"
        reply = await c.get(url)
        assert reply.status_code == 403
        assert (
            await c.get("/api/admin/v1/knowmart/market/documents/old")
        ).status_code == 404
        c.cookies.set("sunmoonai_knowmart_admin_sid", "reviewer")
        data = (await c.get(url)).json()
        assert data["formal_listings"]
        assert {"publishers", "licenses", "approved_publishers"}.isdisjoint(data)

        async def clear(sid, session, role):
            assert role is None
            return session.model_copy(update={"selected_job": None})

        monkeypatch.setattr(auth_middleware, "store_selection", clear)
        directory(monkeypatch, "qualification")
        assert (await c.get(url)).status_code == 403
        directory(monkeypatch)
        assert (await c.get(url)).status_code == 403


def test_public_review_duty_never_discloses_private_assignment():
    from app.application.services.market import formal_contract_view

    for value in ("isolated_reviewer", "different_model_family", "private"):
        public = formal_contract_view(
            {
                "review_requirement": value,
                "human_role": "operator",
                "ai_role": "reviewer",
                "agent_dispatch": {"model_connection": "secret"},
            },
            method_kind="expert",
            title="test",
            purpose="test",
        )
        assert public.get("review_requirement") == (
            None if value == "private" else value
        )
        assert not {"human_role", "ai_role", "agent_dispatch"}.intersection(public)


async def test_originals_require_session_csrf_and_personal_identity(market):
    from uuid import uuid4

    from app.interfaces.endpoints.public_originals import get_web_knowbase_token

    body = dict(
        operation=str(uuid4()), material_id=str(uuid4()), version_no=1, revision=0
    )
    async with client(None) as c:
        assert (await c.get(BASE + "/originals")).status_code == 401
    async with client() as c:
        assert (await c.post(BASE + "/favorites", json=body)).status_code == 403
        app.dependency_overrides[get_web_knowbase_token] = lambda: "delegated-user"
        assert (
            await c.post(BASE + "/favorites", json=dict(body, subject="other"))
        ).status_code == 422
