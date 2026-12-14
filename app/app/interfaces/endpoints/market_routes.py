"""供需市场的接口（SDD 0018 第十一节）：web端给买卖双方，管理端给运营。

谁能看什么由 MarketService / MarketAdmin 判；这里只取会话里的人、转请求、包回信封。
"""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Path, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import AppException
from app.application.services.market import MarketAdmin, MarketService
from app.bootstrap.knowbots import market_admin, market_service
from app.domain.market import (
    DOCUMENT_MAX_BYTES,
    BuyIn,
    DemandIn,
    ExpertListingIn,
    FormalListingIn,
    IncubationPermission,
    KnowledgeListingIn,
    LicenseIn,
    MessageIn,
    MethodCategoryIn,
    OfferIn,
    PublisherIn,
    ReplyIn,
    ReportDecision,
    ReportIn,
    ResponseIn,
    ReviewDecision,
    ReviewIn,
    RevokeIn,
    RulesIn,
    ShopDecision,
    ShopIn,
)
from app.domain.security import Principal
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.http.middleware.auth import (
    get_admin_current_user,
    get_web_current_user,
    get_web_knowbase_token,
    require_knowmart_admin,
)
from core.config import Settings, get_settings

CONTRACT_VERSION = 1
NO_STORE = {"Cache-Control": "no-store"}

web_router = APIRouter(prefix="/web/v1/knowmart/market", tags=["Market"])
admin_router = APIRouter(
    prefix="/admin/v1/knowmart/market",
    tags=["Market admin"],
    dependencies=[Depends(require_knowmart_admin)],
)


def _service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> MarketService:
    return market_service(session)


def _admin(session: Annotated[AsyncSession, Depends(get_db_session)]) -> MarketAdmin:
    return market_admin(session)


def _token(token: Annotated[str, Depends(get_web_knowbase_token)]):  # type: ignore[no-untyped-def]
    async def provide() -> str:
        return token

    return provide


Service = Annotated[MarketService, Depends(_service)]
Admin = Annotated[MarketAdmin, Depends(_admin)]
User = Annotated[Principal, Depends(get_web_current_user)]
Operator = Annotated[Principal, Depends(get_admin_current_user)]
Id = Annotated[str, Path(min_length=1, max_length=160)]
Page = Annotated[int, Query(ge=1, le=10000)]


def ok(body: Any, status_code: int = 200) -> JSONResponse:
    content = body if isinstance(body, dict) else {"items": body}
    return JSONResponse(
        {"contract_version": CONTRACT_VERSION, **content},
        status_code=status_code,
        headers=NO_STORE,
    )


# ======================= web端 =======================


@web_router.get("/rules")
async def rules(_: User, svc: Service) -> JSONResponse:
    """驻场规则（平台定）：当前这一版。"""
    return ok(await svc.rules())


@web_router.get("/shops")
async def shops(
    _: User,
    svc: Service,
    q: Annotated[str | None, Query(max_length=40)] = None,
    category: Annotated[str | None, Query(max_length=64, pattern=r"^[a-z_.]+$")] = None,
    sort: Literal["time", "name", "category"] = "time",
    page: Page = 1,
) -> JSONResponse:
    """首页：小店列表（有在架供给或公开需求的店）；按店名、类目找，按时间或店名排。"""
    return ok(await svc.shops(q=q, category=category, sort=sort, page=page))


@web_router.get("/shops/{shop_id}")
async def shop(principal: User, svc: Service, shop_id: Id) -> JSONResponse:
    """小店详情页（对外）：店主、在架的专家与知识、公开的需求、评价。"""
    return ok(await svc.shop(principal.subject, shop_id))


@web_router.get("/shop")
async def my_shop(principal: User, svc: Service) -> JSONResponse:
    """我的小店：店名、处置状态、在不在首页列表上、店主资料、留痕。"""
    return ok(await svc.my_shop(principal.subject))


@web_router.put("/shop")
async def rename_shop(principal: User, body: ShopIn, svc: Service) -> JSONResponse:
    """改店名（受驻场规则禁止词约束，留痕）。"""
    return ok(await svc.rename_shop(principal.subject, body))


@web_router.get("/publisher")
async def my_publisher(principal: User, svc: Service) -> JSONResponse:
    """我的发布主体：实名材料（只给本人看）、照片、资质。"""
    return ok(await svc.my_publisher(principal.subject))


@web_router.put("/publisher")
async def save_publisher(
    principal: User, body: PublisherIn, svc: Service
) -> JSONResponse:
    """入驻或改资料：改了就重新审。"""
    return ok(await svc.save_publisher(principal.subject, body))


@web_router.post("/publisher/documents", status_code=201)
async def add_document(
    principal: User,
    request: Request,
    svc: Service,
    kind: Annotated[str, Query(max_length=32)],
    content_type: Annotated[str, Header(alias="Content-Type")] = "",
) -> JSONResponse:
    """传一张证件照片（JPEG、PNG 或 PDF，不超过 5 MB）。

    请求体就是文件本身；只给运营看。
    """
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > DOCUMENT_MAX_BYTES:
            raise AppException(
                code="document_too_large", status_code=413, msg="too large"
            )
        chunks.append(chunk)
    found = await svc.add_document(
        principal.subject, kind, content_type, b"".join(chunks)
    )
    return ok({"document": found}, status_code=201)


@web_router.post("/publisher/licenses", status_code=201)
async def add_license(principal: User, body: LicenseIn, svc: Service) -> JSONResponse:
    return ok(
        {"license": await svc.add_license(principal.subject, body)}, status_code=201
    )


@web_router.get("/experts/mine")
async def my_experts(principal: User, svc: Service) -> JSONResponse:
    """我的专家：上架状态与价格。"""
    return ok(await svc.my_experts(principal.subject))


@web_router.put("/experts/{knowbot_id}/listing")
async def expert_listing(
    principal: User, body: ExpertListingIn, svc: Service, knowbot_id: Id
) -> JSONResponse:
    """专家条目：自用，或申请公开（要资质，运营审过才公开）；每次请的价格。"""
    return ok(
        {"listing": await svc.set_expert_listing(principal.subject, knowbot_id, body)}
    )


@web_router.get("/experts/{knowbot_id}/market")
async def expert_market(_: User, svc: Service, knowbot_id: Id) -> JSONResponse:
    """专家详情页上的市场部分：价格、评价。"""
    return ok(await svc.expert_market(knowbot_id))


@web_router.get("/knowledge")
async def knowledge_market(
    _: User,
    svc: Service,
    q: Annotated[str | None, Query(max_length=100)] = None,
    category: Annotated[str | None, Query(max_length=64, pattern=r"^[a-z_.]+$")] = None,
    page: Page = 1,
) -> JSONResponse:
    """市场里的知识：上架的，按类目、关键词找。"""
    return ok(await svc.knowledge_market(q=q, category=category, page=page))


@web_router.get("/knowledge/mine")
async def my_listings(
    principal: User, svc: Service, token: Annotated[Any, Depends(_token)]
) -> JSONResponse:
    """我的条目；用到的资料没了或不再出售的，顺带自动下架、写明原因。"""
    return ok(await svc.my_listings(principal.subject, token))


@web_router.get("/knowledge/materials")
async def my_materials(
    _: User, svc: Service, token: Annotated[Any, Depends(_token)]
) -> JSONResponse:
    """写条目时选的资料：在 knowbase 总栏交给 knowmart 的那些（user-data/v2 的
    knowmart 栏），每份标能不能卖（自己的、许可是「可以出售」）。"""
    return ok(await svc.materials(token))


@web_router.post("/knowledge", status_code=201)
async def create_listing(
    principal: User,
    body: KnowledgeListingIn,
    svc: Service,
    token: Annotated[Any, Depends(_token)],
) -> JSONResponse:
    """写一条知识条目（草稿）：资料从自己交给 knowmart 的资料里选。"""
    found = await svc.create_listing(principal.subject, body, token)
    return ok({"listing": found}, status_code=201)


@web_router.get("/knowledge/{listing_id}")
async def listing(principal: User, svc: Service, listing_id: Id) -> JSONResponse:
    return ok({"listing": await svc.listing(principal.subject, listing_id)})


@web_router.put("/knowledge/{listing_id}")
async def update_listing(
    principal: User,
    body: KnowledgeListingIn,
    svc: Service,
    listing_id: Id,
    token: Annotated[Any, Depends(_token)],
) -> JSONResponse:
    found = await svc.update_listing(principal.subject, listing_id, body, token)
    return ok({"listing": found})


@web_router.post("/knowledge/{listing_id}/submit")
async def submit_listing(principal: User, svc: Service, listing_id: Id) -> JSONResponse:
    """交运营审核。"""
    return ok({"listing": await svc.submit_listing(principal.subject, listing_id)})


@web_router.post("/knowledge/{listing_id}/delist")
async def delist_listing(principal: User, svc: Service, listing_id: Id) -> JSONResponse:
    """下架：买家那份照旧在。"""
    return ok({"listing": await svc.delist_listing(principal.subject, listing_id)})


@web_router.post("/knowledge/{listing_id}/buy", status_code=201)
async def buy(
    principal: User, body: BuyIn, svc: Service, listing_id: Id
) -> JSONResponse:
    """买知识：knowbase 给你建这份的使用权，进你总栏的「买来的」；本期标价、记成交，
    不收钱。"""
    found = await svc.buy(principal.subject, listing_id, body)
    return ok({"trade": found}, status_code=201)


@web_router.get("/demands")
async def demand_hall(
    principal: User,
    svc: Service,
    kind: Literal["expert", "knowledge"] | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    page: Page = 1,
) -> JSONResponse:
    """需求大厅：还在收响应的。"""
    return ok(
        await svc.demand_hall(kind=kind, q=q, page=page, viewer=principal.subject)
    )


@web_router.get("/demands/mine")
async def my_demands(principal: User, svc: Service) -> JSONResponse:
    return ok(await svc.my_demands(principal.subject))


@web_router.post("/demands", status_code=201)
async def create_demand(principal: User, body: DemandIn, svc: Service) -> JSONResponse:
    found = await svc.create_demand(principal.subject, body)
    return ok({"demand": found}, status_code=201)


@web_router.get("/demands/{demand_id}")
async def demand(principal: User, svc: Service, demand_id: Id) -> JSONResponse:
    """一条需求：响应只有需求方与那位卖家看得到，别人只看到有几个。"""
    return ok({"demand": await svc.demand(principal.subject, demand_id)})


@web_router.post("/demands/{demand_id}/close")
async def close_demand(principal: User, svc: Service, demand_id: Id) -> JSONResponse:
    return ok({"demand": await svc.close_demand(principal.subject, demand_id)})


@web_router.post("/demands/{demand_id}/responses", status_code=201)
async def respond(
    principal: User, body: ResponseIn, svc: Service, demand_id: Id
) -> JSONResponse:
    found = await svc.respond(principal.subject, demand_id, body)
    return ok({"response": found}, status_code=201)


@web_router.post("/demands/{demand_id}/choose/{response_id}")
async def choose(
    principal: User, svc: Service, demand_id: Id, response_id: Id
) -> JSONResponse:
    """买家选一家：别的响应结束。"""
    return ok(
        {"demand": await svc.choose_response(principal.subject, demand_id, response_id)}
    )


@web_router.get("/responses/mine")
async def my_responses(principal: User, svc: Service) -> JSONResponse:
    return ok(await svc.my_responses(principal.subject))


@web_router.post("/responses/{response_id}/withdraw")
async def withdraw(principal: User, svc: Service, response_id: Id) -> JSONResponse:
    return ok({"response": await svc.withdraw_response(principal.subject, response_id)})


@web_router.post("/responses/{response_id}/offer")
async def attach_offer(
    principal: User, body: OfferIn, svc: Service, response_id: Id
) -> JSONResponse:
    """被选中的卖家补附条目（Fable 评审 P2-9）。"""
    return ok(
        {"response": await svc.attach_offer(principal.subject, response_id, body)}
    )


@web_router.get("/trades")
async def my_trades(
    principal: User, svc: Service, role: Literal["buyer", "seller"] = "buyer"
) -> JSONResponse:
    """小店「交易记录」：买入的（buyer）、卖出的（seller）。"""
    return ok(await svc.my_trades(principal.subject, role))


@web_router.post("/trades/{trade_id}/review", status_code=201)
async def review(
    principal: User, body: ReviewIn, svc: Service, trade_id: Id
) -> JSONResponse:
    found = await svc.review(principal.subject, trade_id, body)
    return ok({"review": found}, status_code=201)


@web_router.post("/trades/{trade_id}/reply")
async def reply(
    principal: User, body: ReplyIn, svc: Service, trade_id: Id
) -> JSONResponse:
    return ok({"review": await svc.reply(principal.subject, trade_id, body)})


@web_router.get("/messages/{thread_kind}/{thread_id}")
async def messages(
    principal: User,
    svc: Service,
    thread_kind: Literal["demand", "response"],
    thread_id: Id,
) -> JSONResponse:
    return ok(await svc.messages(principal.subject, thread_kind, thread_id))


@web_router.post("/messages/{thread_kind}/{thread_id}", status_code=201)
async def post_message(
    principal: User,
    body: MessageIn,
    svc: Service,
    thread_kind: Literal["demand", "response"],
    thread_id: Id,
) -> JSONResponse:
    """平台内留言，不显示联系方式。"""
    found = await svc.post_message(principal.subject, thread_kind, thread_id, body)
    return ok({"message": found}, status_code=201)


@web_router.post("/reports", status_code=201)
async def report(principal: User, body: ReportIn, svc: Service) -> JSONResponse:
    """举报：运营核实后下架。"""
    return ok(await svc.report(principal.subject, body), status_code=201)


# ======================= 管理端 =======================


class TakeDownIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal[
        "expert", "formal_method", "knowledge", "demand", "response", "message"
    ]
    target_id: str = Field(min_length=1, max_length=160)
    note: str = Field(min_length=1, max_length=2000)

    violation: bool = Field(default=False, strict=True)


class FormalSummonReturnIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(alias="from", min_length=1, max_length=64)
    ref: str | None = Field(default=None, max_length=256)
    variant_listing_id: UUID | None = None


@admin_router.get("/shops")
async def admin_shops(
    admin: Admin,
    q: Annotated[str | None, Query(max_length=512)] = None,
    status: Literal["open", "suspended"] | None = None,
    page: Page = 1,
) -> JSONResponse:
    """全部小店：按店名或店主找，可只看停了的；带留痕。"""
    return ok(await admin.shops(q=q, status=status, page=page))


@admin_router.post("/shops/{shop_id}/suspension", status_code=204)
async def suspend_shop(
    admin: Admin, operator: Operator, body: ShopDecision, shop_id: Id
) -> Response:
    """停店：停着时公开列表、条目发布、审核转公开、下单、请专家都不过；历史订单不撤。"""
    await admin.suspend_shop(shop_id, body, operator.subject)
    return Response(status_code=204, headers=NO_STORE)


@admin_router.post("/shops/{shop_id}/restoration", status_code=204)
async def restore_shop(
    admin: Admin, operator: Operator, body: ShopDecision, shop_id: Id
) -> Response:
    """恢复小店：被单独下架的条目不跟着恢复。"""
    await admin.restore_shop(shop_id, body, operator.subject)
    return Response(status_code=204, headers=NO_STORE)


@admin_router.get("/queue")
async def queue(admin: Admin, operator: Operator) -> JSONResponse:
    """等审核的：发布主体、资质、知识条目、申请公开的专家（带标出的禁止类词）。"""
    items = await admin.queue()
    roles = set(operator.roles)
    if not roles.intersection({"admin", "operator"}):
        visible = set()
        if "knowmart.qualification" in roles:
            visible.update(("publishers", "approved_publishers", "licenses"))
        if "knowmart.product" in roles:
            visible.update(("knowledge", "experts", "formal_listings"))
        items = {key: rows if key in visible else [] for key, rows in items.items()}
    return ok(items)


@admin_router.get("/documents/{document_id}")
async def document(admin: Admin, document_id: Id) -> Response:
    """证件照片原件：只给运营看，不缓存。"""
    found = await admin.document(document_id)
    return Response(
        content=found["content"],
        media_type=found["media_type"],
        headers={**NO_STORE, "Content-Disposition": "inline"},
    )


@admin_router.post("/publishers/{publisher_id}/decision", status_code=204)
async def decide_publisher(
    admin: Admin, operator: Operator, body: ReviewDecision, publisher_id: Id
) -> Response:
    await admin.decide_publisher(publisher_id, body, operator.subject)
    return Response(status_code=204, headers=NO_STORE)


@admin_router.post("/licenses/{license_id}/decision", status_code=204)
async def decide_license(
    admin: Admin, operator: Operator, body: ReviewDecision, license_id: Id
) -> Response:
    await admin.decide_license(license_id, body, operator.subject)
    return Response(status_code=204, headers=NO_STORE)


@admin_router.post("/publishers/{publisher_id}/revocation", status_code=204)
async def revoke_publisher(
    admin: Admin, operator: Operator, body: RevokeIn, publisher_id: Id
) -> Response:
    """撤销审过的发布主体（Fable 评审 P2-8）。"""
    await admin.revoke_publisher(publisher_id, body, operator.subject)
    return Response(status_code=204, headers=NO_STORE)


@admin_router.post("/licenses/{license_id}/revocation", status_code=204)
async def revoke_license(
    admin: Admin, operator: Operator, body: RevokeIn, license_id: Id
) -> Response:
    """撤销审过的证照（Fable 评审 P2-8）。"""
    await admin.revoke_license(license_id, body, operator.subject)
    return Response(status_code=204, headers=NO_STORE)


@admin_router.post("/knowledge/{listing_id}/decision", status_code=204)
async def decide_listing(
    admin: Admin, operator: Operator, body: ReviewDecision, listing_id: Id
) -> Response:
    await admin.decide_listing(listing_id, body, operator.subject)
    return Response(status_code=204, headers=NO_STORE)


@admin_router.post("/experts/{knowbot_id}/decision", status_code=204)
async def decide_expert(
    admin: Admin, operator: Operator, body: ReviewDecision, knowbot_id: Id
) -> Response:
    await admin.decide_expert(knowbot_id, body, operator.subject)
    return Response(status_code=204, headers=NO_STORE)


@admin_router.post("/takedown", status_code=204)
async def take_down(admin: Admin, operator: Operator, body: TakeDownIn) -> Response:
    """平台下架：违规下架收回买家使用权；专家下架后不能再请，在跑的跑完。"""
    await admin.take_down(
        body.kind, body.target_id, body.note, operator.subject, violation=body.violation
    )
    return Response(status_code=204, headers=NO_STORE)


@admin_router.get("/reports")
async def reports(
    admin: Admin, status: Literal["open", "upheld", "dismissed"] | None = "open"
) -> JSONResponse:
    return ok(await admin.reports(status))


@admin_router.post("/reports/{report_id}/decision", status_code=204)
async def decide_report(
    admin: Admin, operator: Operator, body: ReportDecision, report_id: Id
) -> Response:
    await admin.decide_report(report_id, body, operator.subject)
    return Response(status_code=204, headers=NO_STORE)


@admin_router.get("/rules")
async def current_rules(admin: Admin) -> JSONResponse:
    return ok(await admin.rules())


@admin_router.put("/rules")
async def publish_rules(
    admin: Admin, operator: Operator, body: RulesIn
) -> JSONResponse:
    """改驻场规则：出一个新版本，旧的留着。"""
    return ok(await admin.publish_rules(body.body, operator.subject))


@admin_router.get("/trades")
async def trades(admin: Admin, page: Page = 1) -> JSONResponse:
    return ok(await admin.trades(page))


@admin_router.post("/sweep")
async def sweep(admin: Admin) -> JSONResponse:
    """手动跑一次资质到期与照片清理、核一遍条目里的资料（定时任务也跑）。"""
    return ok({**await admin.sweep(), "offers": await admin.check_offers()})


@web_router.get("/formal-methods/listings")
async def owner_formal_listings(
    principal: User, svc: Service, after: UUID | None = None
):
    return ok(await svc.owner_formal_listings(principal.subject, after))


@web_router.post("/formal-methods/listings")
async def submit_formal(principal: User, body: FormalListingIn, svc: Service):
    return ok(await svc.submit_formal(principal.subject, body))


@web_router.put("/formal-methods/listings/{listing_id}/incubation-permission")
async def permit_incubation(
    principal: User, listing_id: UUID, body: IncubationPermission, svc: Service
):
    return ok(await svc.permit_incubation(principal.subject, listing_id, body))


@web_router.put("/formal-methods/listings/{listing_id}/directory-category")
async def classify_method(
    principal: User, listing_id: UUID, body: MethodCategoryIn, svc: Service
):
    return ok(await svc.classify_method(principal.subject, listing_id, body.code))


@web_router.delete("/formal-methods/listings/{listing_id}")
async def withdraw_formal(principal: User, listing_id: UUID, svc: Service):
    return ok(await svc.withdraw_formal(principal.subject, listing_id))


@web_router.get("/formal-methods/listings/{listing_id}")
async def formal_detail(principal: User, listing_id: UUID, svc: Service):
    return ok({"listing": await svc.formal_detail(principal.subject, listing_id)})


@web_router.post("/formal-methods/listings/{listing_id}/summon-return")
async def formal_summon_return(
    principal: User,
    listing_id: UUID,
    body: FormalSummonReturnIn,
    svc: Service,
    settings: Annotated[Settings, Depends(get_settings)],
):
    return ok(
        await svc.formal_summon_return(
            principal.subject,
            listing_id,
            body.source,
            body.ref,
            settings.cross_app_sources(),
            variant_listing_id=body.variant_listing_id,
        )
    )


@admin_router.get("/formal-methods/listings")
async def pending_formal(_: Operator, svc: Admin, page: Page = 1):
    return ok(await svc.pending_formal(page))


@admin_router.post("/formal-methods/listings/{listing_id}/review")
async def review_formal(
    principal: Operator, listing_id: UUID, body: ReviewDecision, svc: Service
):
    return ok(await svc.review_formal(principal.subject, listing_id, body))


@admin_router.post("/formal-methods/{listing_id}/decision", status_code=204)
async def decide_formal_listing(
    principal: Operator, listing_id: UUID, body: ReviewDecision, svc: Service
) -> Response:
    await svc.review_formal(principal.subject, listing_id, body)
    return Response(status_code=204, headers=NO_STORE)


@web_router.post("/formal-methods/listings/{listing_id}/acquisitions")
async def acquire_formal(
    principal: User,
    listing_id: UUID,
    svc: Service,
    demand_id: Annotated[str | None, Query(min_length=36, max_length=36)] = None,
):
    if demand_id is not None:
        return ok(
            await svc.acquire_formal(principal.subject, listing_id, demand_id=demand_id)
        )
    return ok(await svc.acquire_formal(principal.subject, listing_id))
