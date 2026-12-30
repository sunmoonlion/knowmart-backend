"""Check one historical buyer receipt. Only --record-new can create a holding."""

import argparse
import asyncio
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy import String, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import AppException
from app.infrastructure.external.method_holding import HoldingNotice, report
from app.infrastructure.models.market import FormalAcquisition, FormalListing, Trade
from app.infrastructure.storage.postgres import get_postgres


async def buyer_notice(session: AsyncSession, trade_id: UUID) -> HoldingNotice:
    row = (
        await session.execute(
            select(Trade, FormalListing, FormalAcquisition)
            .join(
                FormalListing,
                Trade.granted[0]["item_id"].astext == FormalListing.id.cast(String),
            )
            .join(
                FormalAcquisition,
                (FormalAcquisition.listing_id == FormalListing.id)
                & (FormalAcquisition.buyer_subject == Trade.buyer_subject),
            )
            .where(Trade.id == trade_id)
        )
    ).one_or_none()
    if row is None:
        raise ValueError("Missing acquisition")
    t, listing, acquired = row
    kind = listing.method_kind
    if (
        kind not in ("tool", "expert")
        or t.kind != f"formal_{kind}"
        or t.status != "done"
        or t.duplicate_of is not None
        or t.failure is not None
        or t.listing_ref != f"{listing.method_id}@{listing.version}"
        or t.granted != [{"name": listing.title, "item_id": str(listing.id)}]
        or t.buyer_subject == t.seller_subject
        or t.seller_subject != listing.owner_subject
        or listing.scope != "public"
        or listing.publisher_id is None
        or listing.variant_of_listing_id is not None
        or listing.status not in ("listed", "withdrawn")
        or not listing.delivery_digest
    ):
        raise ValueError("Inconsistent trade")
    public = listing.public_contract
    texts = TypeAdapter(list[str])
    applies = texts.validate_python(public.get("applies_when", []), strict=True)
    excludes = texts.validate_python(public.get("excludes", []), strict=True)
    return HoldingNotice(
        method_id=listing.method_id,
        version=listing.version,
        digest=listing.digest,
        kind=kind,
        operation=t.id,
        subject=acquired.buyer_subject,
        author=listing.owner_subject,
        proof=listing.delivery_digest,
        issued_at=t.created_at,
        title=listing.title,
        purpose=listing.purpose,
        inputs=[i["description"] for i in public.get("public_inputs", [])],
        outputs=[i["description"] for i in public.get("what_to_return", [])],
        conditions=[
            *applies,
            *[f"不适用 · {v}" for v in excludes],
        ],
    )


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trade-id", required=True, type=UUID)
    parser.add_argument("--record-new", action="store_true")
    args = parser.parse_args()
    db = get_postgres()
    try:
        await db.init()
        async with db.session_factory() as session:
            notice = await buyer_notice(session, args.trade_id)
    except (SQLAlchemyError, OSError):
        raise SystemExit("来源库不可用，未发起交接。") from None
    except (AppException, ValueError, KeyError, TypeError):
        raise SystemExit("原始依据不足，未发起交接。") from None
    finally:
        await db.shutdown()
    await report(notice, record_new=args.record_new)


if __name__ == "__main__":
    asyncio.run(main())
