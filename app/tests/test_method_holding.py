from uuid import UUID, uuid4

import pytest

from app.infrastructure.models.market import FormalAcquisition, FormalListing, Trade
from scripts.record_method_holding import buyer_notice
from tests.test_knowbot_repository_db import db  # noqa: F401
from tests.test_market_db import SELLER, World, approved_publisher, world  # noqa: F401


@pytest.mark.asyncio
async def test_exact_buyer_and_original_sale(world: World):  # noqa: F811
    publisher = UUID(str(await approved_publisher(world)))
    async with world.db() as session:
        item = FormalListing(
            id=uuid4(),
            owner_subject=SELLER,
            method_id=uuid4(),
            version=1,
            digest="sha256:" + "a" * 64,
            delivery_digest="sha256:" + "b" * 64,
            method_kind="expert",
            scope="public",
            publisher_id=publisher,
            category="financial",
            title="年度报告",
            purpose="分析",
            status="withdrawn",
            public_contract={
                "public_inputs": [{"description": "公司", "name": "company"}],
                "what_to_return": [{"description": "趋势", "name": "trend"}],
                "note": "internal",
            },
        )
        trade = Trade(
            id=uuid4(),
            kind="formal_expert",
            buyer_subject="buyer",
            seller_subject=SELLER,
            listing_ref=f"{item.method_id}@1",
            title="年度报告 v1",
            granted=[{"name": item.title, "item_id": str(item.id)}],
        )
        session.add_all([item, trade])
        await session.flush()
        with pytest.raises(ValueError):
            await buyer_notice(session, trade.id)
        sale = FormalAcquisition(listing_id=item.id, buyer_subject="buyer")
        session.add(sale)
        await session.flush()
        n = await buyer_notice(session, trade.id)
        assert n.subject == "buyer" and n.operation == trade.id
        assert (
            n.outputs == ["趋势"]
            and n.inputs == ["公司"]
            and "internal" not in n.model_dump_json()
        )
        for row, key, value in [
            (item, "status", "taken_down"),
            (item, "public_contract", {"excludes": [{"private": "hidden"}]}),
            (item, "public_contract", {"applies_when": "string"}),
            (trade, "listing_ref", f"{item.method_id}@2"),
            (trade, "buyer_subject", "other"),
            (trade, "status", "failed"),
            (trade, "kind", "expert"),
        ]:
            old = getattr(row, key)
            setattr(row, key, value)
            await session.flush()
            with pytest.raises(ValueError):
                await buyer_notice(session, trade.id)
            setattr(row, key, old)
