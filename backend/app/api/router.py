from fastapi import APIRouter

from app.api.routes.admin import router as admin_router
from app.api.routes.health import router as health_router
from app.api.routes.public import router as public_router
from app.api.routes.registration_cleanup import router as registration_cleanup_router

api_router = APIRouter()
api_router.include_router(health_router, tags=["system"])
api_router.include_router(public_router, tags=["participant"])
api_router.include_router(admin_router, tags=["admin"])
api_router.include_router(registration_cleanup_router, tags=["admin"])
