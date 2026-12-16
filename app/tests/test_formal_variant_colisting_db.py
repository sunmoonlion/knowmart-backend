"""Verify co-listing, merged review, single-card trades and cascades."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from app.application.errors.exceptions import (
    BadRequestError,
    NotFoundError,
)
from app.application.services.expert_catalog import CatalogQuery, ExpertCatalog
from app.application.services.market import MarketAdmin, MarketService
from app.domain.market import (
    FormalListingIn,
    FormalReference,
    FormalSelfListingIn,
    FormalSelfVariantIn,
    LicenseIn,
    ReviewDecision,
    RevokeIn,
)
from tests.test_knowbot_repository_db import db  # noqa: F401
from tests.test_market_db import BUYER, OPS, OTHER, PNG, SELLER, approved_publisher
from tests.test_shop_db import CheckingVault, ShopWorld


@pytest.fixture
async def world(db):  # noqa: F811
    from tests.shop_accounts import register_customers

    await register_customers(db)
    return ShopWorld(db, CheckingVault())


def _pin(seed: str, version: int = 1) -> dict:
    return {
        "method_id": str(uuid.uuid4()),
        "version": version,
        "digest": "sha256:" + (seed * 64)[:64],
    }


def _contract(
    method_kind: str,
    title: str,
    purpose: str,
    *,
    applies_when: list[str] | None = None,
    input_name: str = "statement_rows",
) -> dict:
    return {
        "method_kind": method_kind,
        "title": title,
        "purpose": purpose,
        "applies_when": applies_when or ["已提供标准化财务报表行"],
        "excludes": ["不做投资买卖评级"],
        "promises": {"reconciled": "输出资产负债平衡核验回执"},
        "public_inputs": [
            {
                "name": input_name,
                "description": "输入槽",
                "required": True,
                "schema_type": "array" if input_name == "statement_rows" else "object",
                "domain_id": "fin.statement.row",
                "domain_label": "报表输入",
            }
        ],
        "what_to_return": [
            {
                "name": "reconciliation_report",
                "description": "核验回执",
                "required": True,
                "schema_type": "object",
                "domain_id": "audit.check_receipt",
                "domain_label": "核验回执",
            }
        ],
        "access_summary": [],
        "v0_check_kinds": ["numeric_identity"],
        "has_blind_review": False,
        "per_action_approval_count": 0,
        "domain_tags": ["fin.statement.row", "audit.check_receipt"],
    }


@pytest.mark.asyncio
async def test_self_and_public_colisting_single_card_summon_trade_and_cascades(
    world: ShopWorld,
) -> None:
    await approved_publisher(world)

    q01_ref = _pin("1")
    direct_ref = _pin("2")
    supply_ref = _pin("3")

    direct_variant_meta = {
        "variant_of": q01_ref,
        "variant_kind": "direct",
        "label": "直接传入标准化报表行",
    }
    supply_variant_meta = {
        "variant_of": q01_ref,
        "variant_kind": "supply",
        "label": "从授权财报自动取数",
    }

    async def check_delivery(owner, ref, skill=None):
        assert owner == SELLER
        if ref == q01_ref:
            return {
                "title": "资产负债表平衡核验算子",
                "purpose": "执行资产等于负债加股东权益恒等核验",
                "method_kind": "tool",
                "public_contract": _contract(
                    "tool",
                    "资产负债表平衡核验算子",
                    "执行资产等于负债加股东权益恒等核验",
                ),
                "variants": [
                    {
                        "reference": direct_ref,
                        "title": "资产负债表平衡核验算子 · 直接传入报表行",
                        "purpose": "直接传入标准化报表行完成勾稽核验",
                        "method_kind": "expert",
                        "public_contract": _contract(
                            "expert",
                            "资产负债表平衡核验算子 · 直接传入报表行",
                            "直接传入标准化报表行完成勾稽核验",
                            applies_when=["调用方已备齐结构化报表行"],
                            input_name="statement_rows",
                        ),
                        "variant": direct_variant_meta,
                        "skill_dependencies": [],
                        "delivery_digest": "sha256:" + "b" * 64,
                    },
                    {
                        "reference": supply_ref,
                        "title": "资产负债表平衡核验算子 · 从财报取数",
                        "purpose": "从受管财报资料提取并完成勾稽核验",
                        "method_kind": "expert",
                        "public_contract": _contract(
                            "expert",
                            "资产负债表平衡核验算子 · 从财报取数",
                            "从受管财报资料提取并完成勾稽核验",
                            # Intentional prohibited term to verify merged queue scan!
                            applies_when=["委托人已授权原始年报资料，保证收益翻倍"],
                            input_name="report_material",
                        ),
                        "variant": supply_variant_meta,
                        "skill_dependencies": [],
                        "delivery_digest": "sha256:" + "c" * 64,
                    },
                ],
                "skill_dependencies": [],
                "delivery_digest": "sha256:" + "a" * 64,
            }
        if ref == direct_ref:
            return {
                "title": "资产负债表平衡核验算子 · 直接传入报表行",
                "purpose": "直接传入标准化报表行完成勾稽核验",
                "method_kind": "expert",
                "public_contract": _contract(
                    "expert",
                    "资产负债表平衡核验算子 · 直接传入报表行",
                    "直接传入标准化报表行完成勾稽核验",
                ),
                "variant": direct_variant_meta,
                "skill_dependencies": [],
                "delivery_digest": "sha256:" + "b" * 64,
            }
        if ref == supply_ref:
            return {
                "title": "资产负债表平衡核验算子 · 从财报取数",
                "purpose": "从受管财报资料提取并完成勾稽核验",
                "method_kind": "expert",
                "public_contract": _contract(
                    "expert",
                    "资产负债表平衡核验算子 · 从财报取数",
                    "从受管财报资料提取并完成勾稽核验",
                    input_name="report_material",
                ),
                "variant": supply_variant_meta,
                "skill_dependencies": [],
                "delivery_digest": "sha256:" + "c" * 64,
            }
        raise AssertionError(f"unexpected ref {ref}")

    state: dict[str, str] = {}

    async def phase_one(svc: MarketService, admin: MarketAdmin):
        svc.formal_delivery = SimpleNamespace(check=check_delivery)

        # 1. Self-use co-listing atomically registers parent + 2 child variants!
        self_res = await svc.submit_formal_self(
            FormalSelfListingIn(
                owner_subject=SELLER,
                reference=q01_ref,
                title="资产负债表平衡核验算子",
                purpose="执行资产等于负债加股东权益恒等核验",
                review_findings=[],
                method_kind="tool",
                public_contract=_contract(
                    "tool",
                    "资产负债表平衡核验算子",
                    "执行资产等于负债加股东权益恒等核验",
                ),
                variants=[
                    FormalSelfVariantIn(
                        reference=direct_ref,
                        title="资产负债表平衡核验算子 · 直接传入报表行",
                        purpose="直接传入标准化报表行完成勾稽核验",
                        public_contract=_contract(
                            "expert",
                            "资产负债表平衡核验算子 · 直接传入报表行",
                            "直接传入标准化报表行完成勾稽核验",
                        ),
                        variant=direct_variant_meta,
                    ),
                    FormalSelfVariantIn(
                        reference=supply_ref,
                        title="资产负债表平衡核验算子 · 从财报取数",
                        purpose="从受管财报资料提取并完成勾稽核验",
                        public_contract=_contract(
                            "expert",
                            "资产负债表平衡核验算子 · 从财报取数",
                            "从受管财报资料提取并完成勾稽核验",
                            input_name="report_material",
                        ),
                        variant=supply_variant_meta,
                    ),
                ],
            )
        )
        assert self_res["status"] == "listed"
        assert len(self_res["variants"]) == 2

        # Three eligible pins share one shop row.
        all_pins = [
            FormalReference.model_validate(r) for r in (q01_ref, direct_ref, supply_ref)
        ]
        allowed_self = await svc.eligible_formal_refs(
            SELLER, all_pins, include_acquired=False
        )
        assert {r["method_id"] for r in allowed_self} == {
            q01_ref["method_id"],
            direct_ref["method_id"],
            supply_ref["method_id"],
        }
        own_rows = (await svc.owner_formal_listings(SELLER, None))["items"]
        assert [r["listing_id"] for r in own_rows] == [self_res["listing_id"]]

        # 2. Standalone public submit of a child variant is rejected!
        doc = await svc.add_document(SELLER, "license", "application/pdf", PNG)
        lic = await svc.add_license(
            SELLER,
            LicenseIn(
                category="finance.securities_advisory",
                license_name="经营证券期货业务许可证",
                license_no="LIC-VAR-1",
                valid_until=world.now.date() + timedelta(days=10),
                document_id=doc["document_id"],
            ),
        )
        await admin.decide_license(lic["license_id"], ReviewDecision(approve=True), OPS)
        state["lic_id"] = lic["license_id"]

        with pytest.raises(BadRequestError) as exc_standalone:
            await svc.submit_formal(
                SELLER,
                FormalListingIn(
                    reference=supply_ref,
                    category="finance.securities_advisory",
                ),
            )
        assert exc_standalone.value.code == "variant_requires_parent_listing"

        # 3. Public submit on parent Q01 co-lists parent + 2 child variants as 1 ticket!
        pub_res = await svc.submit_formal(
            SELLER,
            FormalListingIn(
                reference=q01_ref,
                category="finance.securities_advisory",
                directory_category="financial.reconciliation",
                price=Decimal("18.00"),
            ),
        )
        parent_id = uuid.UUID(pub_res["listing_id"])
        state["parent_id"] = str(parent_id)
        assert len(pub_res["variants"]) == 2
        direct_listing_id = uuid.UUID(pub_res["variants"][0]["listing_id"])
        supply_listing_id = uuid.UUID(pub_res["variants"][1]["listing_id"])
        state["supply_listing_id"] = str(supply_listing_id)

        q = await admin.queue()
        assert [x["listing_id"] for x in q["formal_listings"]] == [str(parent_id)]
        ticket = q["formal_listings"][0]
        assert len(ticket["variants"]) == 2
        assert set(ticket["flagged"]) >= {"保证收益", "翻倍"}

        # Reviewing a child directly is blocked; approving parent approves all!
        with pytest.raises(BadRequestError) as exc_rev:
            await svc.review_formal(
                OPS, supply_listing_id, ReviewDecision(approve=True)
            )
        assert exc_rev.value.code == "variant_requires_parent_listing"

        await svc.review_formal(OPS, parent_id, ReviewDecision(approve=True))

        # 4. Zero duplicate counts in directory & shop!
        cat_svc = ExpertCatalog(svc.knowbots, public_market=True, now=svc.now)
        tool_dir = await cat_svc.method_directory(
            BUYER, CatalogQuery(), "tool", svc.repo
        )
        expert_dir = await cat_svc.method_directory(
            BUYER, CatalogQuery(), "expert", svc.repo
        )
        assert tool_dir["total"] == 1
        assert tool_dir["items"][0]["summonable"] is True
        assert len(tool_dir["items"][0]["public_contract"]["intake_modes"]) == 2
        assert expert_dir["total"] == 0

        shops_page = await svc.shops(q=None, category=None, sort="time", page=1)
        assert shops_page["items"][0]["tools"] == 1
        assert shops_page["items"][0]["experts"] == 0

        # 5. Child listing cannot be opened or bought standalone!
        with pytest.raises(NotFoundError):
            await svc.formal_detail(BUYER, direct_listing_id)
        with pytest.raises(BadRequestError) as exc_buy_child:
            await svc.acquire_formal(BUYER, supply_listing_id)
        assert exc_buy_child.value.code == "variant_requires_parent_listing"

        # 6. Tool detail is summonable; summoning supply mode acquires Q01 & redirects!
        detail_before = await svc.formal_detail(BUYER, parent_id)
        assert detail_before["summonable"] is True
        assert detail_before["acquired"] is False
        assert [
            m["variant_kind"] for m in detail_before["public_contract"]["intake_modes"]
        ] == ["direct", "supply"]

        from app.domain.cross_app import Source

        summoned = await svc.formal_summon_return(
            BUYER,
            parent_id,
            "knowbench",
            None,
            {
                "knowbench": Source(
                    app="knowbench",
                    return_url="https://bench.example.test/workbench?mode=chat&ref=expert&formal_method=old&knowbot=old",
                )
            },
            variant_listing_id=supply_listing_id,
        )
        query = parse_qs(urlsplit(summoned["return_url"]).query)
        [returned] = query["formal_method"]
        assert json.loads(returned) == supply_ref
        assert query["mode"] == ["expert"]
        assert set(query) == {"formal_method", "mode"}

        # One trade grants the buyer all three references.
        trades = await svc.my_trades(BUYER, "buyer")
        assert len(trades) == 1
        assert trades[0]["kind"] == "formal_tool"
        assert trades[0]["price"] == "18.00"

        buyer_allowed = await svc.eligible_formal_refs(
            BUYER, all_pins, include_acquired=True
        )
        assert {r["method_id"] for r in buyer_allowed} == {
            q01_ref["method_id"],
            direct_ref["method_id"],
            supply_ref["method_id"],
        }

        # Runtime delivery on child variant works via parent acquisition!
        rt = await svc.acquire_formal(BUYER, supply_listing_id, runtime=True)
        assert rt["status"] == "acquired"

        # 7. Re-classification cascades to child variants; seller withdraw cascades too!
        await svc.classify_method(SELLER, parent_id, "financial.ratios")
        await svc.withdraw_formal(SELLER, parent_id)
        # Buyer who already acquired Q01 still retains withdrawn variants!
        still_allowed = await svc.eligible_formal_refs(
            BUYER, all_pins, include_acquired=True
        )
        assert len(still_allowed) == 3
        # Unacquired visitor cannot see withdrawn Q01
        with pytest.raises(NotFoundError):
            await svc.formal_detail(OTHER, parent_id)

        # Re-submit & re-approve so we can test license expiry & violation takedown!
        await svc.submit_formal(
            SELLER,
            FormalListingIn(
                reference=q01_ref,
                category="finance.securities_advisory",
                directory_category="financial.ratios",
                price=Decimal("18.00"),
            ),
        )
        await svc.review_formal(OPS, parent_id, ReviewDecision(approve=True))

    await world.run(phase_one)

    # Advance clock past license expiry -> sweep cascades withdrawn to children!
    world.now = world.now + timedelta(days=15)

    async def phase_two(svc: MarketService, admin: MarketAdmin):
        svc.formal_delivery = SimpleNamespace(check=check_delivery)
        parent_id = uuid.UUID(state["parent_id"])
        supply_listing_id = uuid.UUID(state["supply_listing_id"])
        all_pins = [
            FormalReference.model_validate(r) for r in (q01_ref, direct_ref, supply_ref)
        ]

        res = await admin.sweep()
        assert res["expired"] == 1
        children_after_sweep = await svc.repo.formal_variants_of_listing(
            parent_id, lock=False
        )
        assert all(
            c["status"] == "withdrawn" and c["delist_reason"] == "license_expired"
            for c in children_after_sweep
        )

        # Revoking a renewed license cascades qualification_revoked.
        doc = await svc.add_document(SELLER, "license", "application/pdf", PNG)
        lic2 = await svc.add_license(
            SELLER,
            LicenseIn(
                category="finance.securities_advisory",
                license_name="经营证券期货业务许可证",
                license_no="LIC-VAR-2",
                valid_until=world.now.date() + timedelta(days=365),
                document_id=doc["document_id"],
            ),
        )
        await admin.decide_license(
            lic2["license_id"], ReviewDecision(approve=True), OPS
        )
        await svc.submit_formal(
            SELLER,
            FormalListingIn(
                reference=q01_ref,
                category="finance.securities_advisory",
                price=Decimal("18.00"),
            ),
        )
        await svc.review_formal(OPS, parent_id, ReviewDecision(approve=True))
        await admin.revoke_license(lic2["license_id"], RevokeIn(note="吊销"), OPS)
        children_after_revoke = await svc.repo.formal_variants_of_listing(
            parent_id, lock=False
        )
        assert all(
            c["status"] == "withdrawn" and c["delist_reason"] == "qualification_revoked"
            for c in children_after_revoke
        )

        # Child takedown covers the parent, siblings and trade.
        await admin.take_down(
            "formal_method",
            str(supply_listing_id),
            "违规保本承诺",
            OPS,
            violation=True,
        )
        parent_after_td = await svc.repo.formal_listing(parent_id, lock=False)
        assert parent_after_td is not None and parent_after_td["status"] == "taken_down"
        children_after_td = await svc.repo.formal_variants_of_listing(
            parent_id, lock=False
        )
        assert all(c["status"] == "taken_down" for c in children_after_td)
        assert (
            await svc.eligible_formal_refs(BUYER, all_pins, include_acquired=True) == []
        )
        [buyer_trade] = await svc.my_trades(BUYER, "buyer")
        assert buyer_trade["listing_state"] == "revoked"

    await world.run(phase_two)
