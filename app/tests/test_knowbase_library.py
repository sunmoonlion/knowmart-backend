"""knowbase 资料库客户端（契约 user-data/v2，SDD 0043 第 4.3 节）：本人列 knowmart 栏、
成交以服务身份建使用权、后台以服务身份成批核资料还在不在。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx
import jsonschema
import pytest

from app.application.errors.exceptions import (
    BadGatewayError,
    ConcurrencyConflictError,
    NotFoundError,
    ServiceUnavailableError,
)
from app.infrastructure.external.knowbase_user_data import (
    KnowbaseLibrary,
    KnowbaseRefused,
    KnowbaseVault,
    material_view,
)

URL = "https://knowbase.internal"
PREFIX = "KNOWBASE_USER_DATA_PURCHASE_SERVICE_"


def environ(**changes: str) -> dict[str, str]:
    return {
        "KNOWBASE_INTERNAL_URL": URL,
        PREFIX + "CLIENT_ID": "purchase-client",
        PREFIX + "CLIENT_SECRET": "secret",
        PREFIX + "SCOPE": "knowbase:user-data-purchase",
        PREFIX
        + "DISCOVERY_URL": "https://casdoor.internal/.well-known/openid-configuration",
        PREFIX + "BACKCHANNEL_ENDPOINT": "https://casdoor.internal",
    } | changes


class FakeOidc:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def exchange_client_credentials(self, **values: str) -> dict[str, object]:
        self.calls.append(values["scope"])
        return {"access_token": f"svc-{values['scope']}", "expires_in": 300}


def client(answer, **env: str) -> tuple[KnowbaseLibrary, list[httpx.Request], FakeOidc]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(request)

    oidc = FakeOidc()
    return (
        KnowbaseLibrary(
            environ(**env), transport=httpx.MockTransport(handler), oidc_client=oidc
        ),
        seen,
        oidc,
    )


def entry(
    material_id: str = "m1",
    *,
    mine: bool = True,
    license_: str = "sale",
    deleted: bool = False,
) -> dict[str, object]:
    """knowbase 书架条目（ShelfEntryRead）里小店用得到的几样。"""
    return {
        "category": "uploaded" if mine else "purchased",
        "material": {
            "material_id": material_id,
            "name": "茅台年报.pdf",
            "mine": mine,
            "license": license_,
            "deleted": deleted,
        },
        "holding": {"basis": "upload", "license": license_, "version_no": None},
        "version": {
            "version_no": 2,
            "sha256": "ab" * 32,
            "size_bytes": 1024,
            "media_type": "application/pdf",
        },
    }


async def test_the_column_is_read_with_the_users_token():
    kb, seen, oidc = client(lambda r: httpx.Response(200, json=[entry()]))
    assert await kb.column("user-tok") == [entry()]
    request = seen[0]
    assert request.method == "GET"
    assert request.url.path == "/api/internal/v2/user-data/columns/knowmart"
    assert request.headers["authorization"] == "Bearer user-tok"
    assert oidc.calls == []  # 用户的事不用服务身份


async def test_purchases_use_the_purchase_relation_and_cache_the_token():
    kb, seen, oidc = client(
        lambda r: httpx.Response(
            201,
            json={
                "material_id": "m1",
                "buyer": "b",
                "version_no": 2,
                "license": "self",
            },
        )
    )
    for n in range(2):
        got = await kb.purchase(
            seller="s", material_id="m1", buyer="b", transaction_ref=f"tx:{n}"
        )
    assert got["version_no"] == 2
    assert oidc.calls == ["knowbase:user-data-purchase"]
    assert seen[0].url.path == "/api/internal/v2/user-data/purchases"
    assert seen[0].headers["authorization"] == "Bearer svc-knowbase:user-data-purchase"
    assert json.loads(seen[0].content) == {
        "seller": "s",
        "material_id": "m1",
        "buyer": "b",
        "transaction_ref": "tx:0",
        "resale_allowed": False,
    }


async def test_refusals_keep_knowbases_code_and_failures_are_unavailable():
    kb, _, _ = client(
        lambda r: httpx.Response(403, json={"code": "column_denied", "message": "x"})
    )
    with pytest.raises(KnowbaseRefused) as refused:
        await kb.column("user-tok")
    assert (refused.value.status, refused.value.code) == (403, "column_denied")
    kb, _, _ = client(lambda r: httpx.Response(503, json={}))
    with pytest.raises(ServiceUnavailableError) as down:
        await kb.column("user-tok")
    assert down.value.code == "knowbase_unavailable"

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    kb, _, _ = client(unreachable)
    with pytest.raises(ServiceUnavailableError):
        await kb.column("user-tok")


@pytest.mark.parametrize(
    "env",
    [
        {"KNOWBASE_INTERNAL_URL": ""},
        {"KNOWBASE_INTERNAL_URL": "http://knowbase.internal"},  # 只走 https
    ],
)
async def test_without_a_knowbase_address_nothing_is_sent(env):
    kb, seen, _ = client(lambda r: httpx.Response(200, json=[]), **env)
    with pytest.raises(ServiceUnavailableError) as caught:
        await kb.column("user-tok")
    assert caught.value.code == "knowbase_unconfigured" and seen == []


async def test_a_missing_purchase_relation_is_unconfigured():
    kb, seen, _ = client(
        lambda r: httpx.Response(201, json={}),
        **{PREFIX + "SCOPE": "knowbase:something-else"},
    )
    with pytest.raises(ServiceUnavailableError) as caught:
        await kb.purchase(seller="s", material_id="m", buyer="b", transaction_ref="t")
    assert caught.value.code == "knowbase_unconfigured" and seen == []


def test_only_own_live_material_licensed_for_sale_is_sellable():
    view = material_view(entry())
    assert view == {
        "material_id": "m1",
        "name": "茅台年报.pdf",
        "version_no": 2,
        "media_type": "application/pdf",
        "size_bytes": 1024,
        "sha256": "ab" * 32,
        "license": "sale",
        "mine": True,
        "sellable": True,
    }
    assert not material_view(entry(license_="self"))["sellable"]
    assert not material_view(entry(mine=False))["sellable"]  # 买来的不能再卖
    assert not material_view(entry(deleted=True))["sellable"]


async def test_the_vault_turns_knowbase_refusals_into_market_errors():
    vault = KnowbaseVault(
        client(lambda r: httpx.Response(404, json={"code": "not_found"}))[0]
    )
    with pytest.raises(NotFoundError) as gone:
        await vault.purchase(
            seller="s", material_id="m", buyer="b", transaction_ref="t"
        )
    assert gone.value.code == "item_gone"
    vault = KnowbaseVault(
        client(lambda r: httpx.Response(409, json={"code": "not_for_sale"}))[0]
    )
    with pytest.raises(ConcurrencyConflictError) as lowered:
        await vault.purchase(
            seller="s", material_id="m", buyer="b", transaction_ref="t"
        )
    assert lowered.value.code == "item_not_for_sale"
    vault = KnowbaseVault(
        client(lambda r: httpx.Response(403, json={"code": "column_denied"}))[0]
    )
    with pytest.raises(BadGatewayError):
        await vault.materials("user-tok")
    vault = KnowbaseVault(
        client(lambda r: httpx.Response(200, json=[entry(), entry("m2", mine=False)]))[
            0
        ]
    )
    assert [m["sellable"] for m in await vault.materials("user-tok")] == [True, False]


async def test_offers_are_checked_in_batches_with_the_purchase_relation():
    """后台没有卖家本人的令牌：用同一个服务身份成批问（knowbase 待加的
    market-offers/check）；只认问过的、认得的状态。"""

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "items": [
                    {"seller": "s", "material_id": "m1", "state": "offered"},
                    {"seller": "s", "material_id": "m2", "state": "gone"},
                    {"seller": "s", "material_id": "m3", "state": "something"},
                    {"seller": "x", "material_id": "m9", "state": "gone"},
                ]
            },
        )

    kb, seen, oidc = client(answer)
    states = await KnowbaseVault(kb).offer_states(
        [("s", "m1"), ("s", "m2"), ("s", "m3")]
    )
    assert states == {("s", "m1"): "offered", ("s", "m2"): "gone"}
    assert oidc.calls == ["knowbase:user-data-purchase"]
    assert seen[0].method == "POST"
    assert seen[0].url.path == "/api/internal/v2/user-data/service/market-offers/check"
    assert json.loads(seen[0].content) == {
        "items": [
            {"seller": "s", "material_id": "m1"},
            {"seller": "s", "material_id": "m2"},
            {"seller": "s", "material_id": "m3"},
        ]
    }
    assert await KnowbaseVault(kb).offer_states([]) == {}
    assert len(seen) == 1  # 没有要核的不发请求
    # knowbase 还没有这个接口（404）或拒了：转成市场的错，后台这一轮不核
    vault = KnowbaseVault(
        client(lambda r: httpx.Response(404, json={"code": "not_found"}))[0]
    )
    with pytest.raises(BadGatewayError):
        await vault.offer_states([("s", "m1")])


class TradingAuth:
    def __init__(self) -> None:
        self.calls: list[tuple[str | None, str]] = []

    async def user_token(self, session_id: str | None, *, audience: str) -> str:
        self.calls.append((session_id, audience))
        return "for-knowbase"


async def test_the_web_dependency_trades_this_sessions_token(monkeypatch):
    from types import SimpleNamespace

    from app.interfaces.http.middleware import auth as middleware
    from tests.test_auth_routes_security import session

    trading = TradingAuth()
    monkeypatch.setattr(middleware, "web_auth_service", trading)
    monkeypatch.setattr(
        middleware,
        "get_settings",
        lambda: SimpleNamespace(knowbase_user_audience="knowbase-client"),
    )
    token = await middleware.get_web_knowbase_token(
        session=session("web"), session_id="sid"
    )
    assert token == "for-knowbase"
    assert trading.calls == [("sid", "knowbase-client")]
    monkeypatch.setattr(
        middleware, "get_settings", lambda: SimpleNamespace(knowbase_user_audience="")
    )
    with pytest.raises(ServiceUnavailableError) as caught:
        await middleware.get_web_knowbase_token(
            session=session("web"), session_id="sid"
        )
    assert caught.value.code == "knowbase_unconfigured"


@pytest.mark.parametrize(
    "reply",
    [
        [{"transaction_ref": "other", "holding_id": None}],
        [{"transaction_ref": "tx"}],
        [{"transaction_ref": "tx", "holding_id": "bad"}],
        [{"transaction_ref": "tx", "holding_id": None}] * 2,
        [],
    ],
)
async def test_purchase_locations_reject_incomplete_or_unrelated_reply(reply):
    kb, _, _ = client(lambda _: httpx.Response(200, json={"items": reply}))
    with pytest.raises(BadGatewayError):
        await KnowbaseVault(kb).purchase_locations("buyer", [{"transaction_ref": "tx"}])


async def test_purchase_locations_use_read_only_relation_call():
    holding = "0a4195f6-0d03-464a-997f-693a27ef287e"
    reply = {
        "items": [
            {"transaction_ref": "tx", "holding_id": holding},
            {"transaction_ref": "gone", "holding_id": None},
        ]
    }
    kb, seen, oidc = client(lambda _: httpx.Response(200, json=reply))
    lines = [
        dict(
            seller="s",
            buyer="b",
            material_id="m1",
            transaction_ref=ref,
            version_no=1,
            sha256="a" * 64,
        )
        for ref in ("tx", "gone")
    ]
    assert await KnowbaseVault(kb).purchase_locations("seller", lines) == {
        "tx": holding,
        "gone": None,
    }
    assert oidc.calls == ["knowbase:user-data-purchase"]
    [request] = seen
    assert request.url.path == "/api/internal/v2/user-data/service/purchases/check"
    body = json.loads(request.content)
    assert body == {"role": "seller", "items": lines}
    check_purchase_contract(body, reply)


def check_purchase_contract(body: dict, reply: dict) -> None:
    check_provider_contract("PurchaseChecksIn", body)
    check_provider_contract("PurchaseLocationsRead", reply)


def check_provider_contract(model: str, data: dict) -> None:
    root = Path(__file__).resolve().parents[3]
    pin = json.loads((root / "contracts/knowbase-user-data-lock.json").read_text())
    raw = (root.parent / pin["provider"] / pin["schema"]).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == pin["sha256"]
    schema = json.loads(raw)
    jsonschema.validate(data, schema | {"$ref": f"#/$defs/{model}"})


async def test_market_favorites_use_subject_exchange_and_no_raw_reply():
    from uuid import uuid4

    from app.infrastructure.external.public_originals import (
        PublicOriginals,
        SaveOriginal,
    )

    request = SaveOriginal(
        operation=uuid4(), material_id=uuid4(), version_no=3, revision=2
    )
    body = request.model_dump(mode="json")
    reply = dict(body, saved=True, revision=3)
    cards = {
        "items": [
            dict(
                material_id=body["material_id"],
                version_no=3,
                name="data.csv",
                channel="feed",
                revision=2,
                saved=False,
            )
        ],
        "more": False,
    }
    for model, data in [
        ("FavoriteDecision", body),
        ("FavoriteReceipt", reply),
        ("PublicCards", cards),
    ]:
        check_provider_contract(model, data)
    seen = []

    def respond(req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer delegated-user"
        seen.append(req.method)
        if req.url.path.endswith("/public-cards"):
            assert req.url.params["q"] == "?&q=x"
            return httpx.Response(200, json=cards | {"shop": "private"})
        if req.method == "POST":
            assert json.loads(req.content) == body
        return httpx.Response(200, json=reply)

    kb = PublicOriginals(
        {"KNOWBASE_INTERNAL_URL": URL}, transport=httpx.MockTransport(respond)
    )
    assert (await kb.browse("delegated-user", "?&q=x", 1)).model_dump(
        mode="json"
    ) == cards
    assert (await kb.save("delegated-user", request)).model_dump(mode="json") == reply
    assert (await kb.lookup("delegated-user", request.operation)).model_dump(
        mode="json"
    ) == reply
    reply["operation"] = str(uuid4())
    with pytest.raises(BadGatewayError):
        await kb.save("delegated-user", request)
    with pytest.raises(BadGatewayError):
        await kb.lookup("delegated-user", request.operation)
    assert seen == ["GET", "POST", "GET", "POST", "GET"]
