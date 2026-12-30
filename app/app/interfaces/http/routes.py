from fastapi import APIRouter

from app.interfaces.endpoints.expert_routes import router as expert_router
from app.interfaces.endpoints.knowbot_routes import (
    internal_router as knowbot_internal_router,
)
from app.interfaces.endpoints.knowbot_routes import web_router as knowbot_web_router
from app.interfaces.endpoints.market_routes import admin_router as market_admin_router
from app.interfaces.endpoints.market_routes import web_router as market_web_router
from app.interfaces.endpoints.public_originals import router as originals_router
from app.interfaces.http.admin.auth import router as admin_auth_router
from app.interfaces.http.admin.diagnostics import router as admin_diagnostics_router
from app.interfaces.http.admin.qualification import router as qualification_router
from app.interfaces.http.admin.registration import router as registration_check_router
from app.interfaces.http.admin.selection import router as staff_router
from app.interfaces.http.internal.delivery_metrics import (
    router as delivery_metrics_router,
)
from app.interfaces.http.internal.registration import router as registration_router
from app.interfaces.http.internal.visit_topics import router as visit_topics_router
from app.interfaces.http.web.auth import router as web_auth_router
from app.interfaces.http.web.cross_app import router as web_cross_app_router
from app.interfaces.http.web.interactions import router as web_interactions_router
from app.interfaces.http.web.platform_preferences import router as preferences_router
from app.interfaces.http.web.visits import router as visits_router

router = APIRouter()
router.include_router(qualification_router)
router.include_router(registration_check_router)
router.include_router(admin_auth_router)
router.include_router(staff_router)
router.include_router(web_auth_router)
router.include_router(admin_diagnostics_router)
router.include_router(delivery_metrics_router)
router.include_router(web_interactions_router)
router.include_router(web_cross_app_router)
router.include_router(knowbot_internal_router)
router.include_router(knowbot_web_router)
router.include_router(expert_router)
router.include_router(market_web_router)
router.include_router(originals_router)
router.include_router(market_admin_router)
router.include_router(registration_router)
router.include_router(preferences_router)
router.include_router(visit_topics_router)
router.include_router(visits_router)
