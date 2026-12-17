"""Only navigate to an existing item. Opening an account never creates a shop."""

from datetime import date
from uuid import UUID

from sqlalchemy import false, or_, select

from app.application.dto.topic_contract import Kind
from app.application.dto.visit_snapshot import Snapshot, Visitor, selected
from app.application.errors.exceptions import NotFoundError
from app.domain.security import Principal
from app.infrastructure.models.knowbots import Knowbot
from app.infrastructure.models.market import (
    Demand,
    FormalListing,
    KnowledgeListing,
    Shop,
)
from app.infrastructure.repositories.knowbots import public_to_others
from app.infrastructure.repositories.market import (
    knowledge_on_market,
    public_formal_listing,
)
from app.infrastructure.storage.postgres import get_postgres
from core.config import get_settings

ID = r"[a-fA-F0-9-]{36}"
PAGES = (
    r"(?:home|shop|rules|publish/[a-z-]+|"
    rf"(?:demands|knowbots|knowledge)(?:/{ID})?|knowbots/formal/{ID}|shops/{ID})"
)
SELECTORS = {"version", "demand", "response", "category", "kind"}


async def inspect_position(
    p: Principal | Visitor, page: str, selectors: dict[str, str]
) -> Snapshot:
    async with get_postgres().session_factory() as db:
        if page == "shop":
            row = (
                await db.execute(
                    select(Shop.updated_at, Shop.id, Shop.name).where(
                        Shop.owner_subject == p.subject,
                        Shop.registration_issuer == p.issuer,
                    )
                )
            ).one_or_none()
            return (
                selected(row[0], "shop", row[1], row[2])
                if row
                else Snapshot("unregistered")
            )
        if "/" not in page or page.startswith("publish/"):
            return Snapshot("home")
        try:
            key = UUID(page.split("/")[-1])
        except ValueError:
            raise NotFoundError() from None
        today = date.today()
        public = get_settings().public_market_enabled
        kind: Kind
        if page.startswith("knowbots/formal/"):
            kind = "listing"
            query = select(FormalListing.updated_at, FormalListing.title).where(
                FormalListing.id == key,
                or_(
                    FormalListing.owner_subject == p.subject,
                    public_formal_listing(today) if public else false(),
                ),
            )
        elif page.startswith("knowbots/"):
            kind = "expert"
            query = select(Knowbot.updated_at, Knowbot.name).where(
                Knowbot.id == key,
                or_(
                    Knowbot.owner_subject == p.subject,
                    public_to_others(today) if public else false(),
                ),
            )
        elif page.startswith("knowledge/"):
            kind = "knowledge"
            query = select(KnowledgeListing.updated_at, KnowledgeListing.title).where(
                KnowledgeListing.id == key, *knowledge_on_market(today)
            )
        elif page.startswith("demands/"):
            kind = "demand"
            query = select(Demand.updated_at, Demand.title).where(
                Demand.id == key,
                or_(
                    Demand.buyer_subject == p.subject,
                    (Demand.status == "open") & (Demand.deadline >= today),
                ),
            )
        else:
            kind = "shop"
            query = select(Shop.updated_at, Shop.name).where(
                Shop.id == key, Shop.status == "open"
            )
        row = (await db.execute(query)).one_or_none()
        if row is None:
            raise NotFoundError()
        return selected(row[0], kind, key, row[1])
