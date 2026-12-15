"""Only navigate to an existing item. Opening an account never creates a shop."""

from datetime import date
from uuid import UUID

from sqlalchemy import false, or_, select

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


async def revision(p: Principal, page: str, selectors: dict[str, str]) -> str:
    async with get_postgres().session_factory() as db:
        if page == "shop":
            value = await db.scalar(
                select(Shop.updated_at).where(
                    Shop.owner_subject == p.subject,
                    Shop.registration_issuer == p.issuer,
                )
            )
            return str(value or "unregistered")
        if "/" not in page or page.startswith("publish/"):
            return "home"
        try:
            key = UUID(page.split("/")[-1])
        except ValueError:
            raise NotFoundError() from None
        today = date.today()
        public = get_settings().public_market_enabled
        if page.startswith("knowbots/formal/"):
            query = select(FormalListing.updated_at).where(
                FormalListing.id == key,
                or_(
                    FormalListing.owner_subject == p.subject,
                    public_formal_listing(today) if public else false(),
                ),
            )
        elif page.startswith("knowbots/"):
            query = select(Knowbot.updated_at).where(
                Knowbot.id == key,
                or_(
                    Knowbot.owner_subject == p.subject,
                    public_to_others(today) if public else false(),
                ),
            )
        elif page.startswith("knowledge/"):
            query = select(KnowledgeListing.updated_at).where(
                KnowledgeListing.id == key, *knowledge_on_market(today)
            )
        elif page.startswith("demands/"):
            query = select(Demand.updated_at).where(
                Demand.id == key,
                or_(
                    Demand.buyer_subject == p.subject,
                    (Demand.status == "open") & (Demand.deadline >= today),
                ),
            )
        else:
            query = select(Shop.updated_at).where(Shop.id == key, Shop.status == "open")
        value = await db.scalar(query)
        if value is None:
            raise NotFoundError()
        return str(value)
