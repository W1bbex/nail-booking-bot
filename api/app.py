from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from api.routes_admin_bookings import router as admin_bookings_router
from api.routes_admin_catalog import router as admin_catalog_router
from api.routes_admin_salon import router as admin_salon_router
from api.routes_admin_schedule import router as admin_schedule_router
from api.routes_client import router as client_router
from api.schemas import HealthCheckResponse
from core.config import init_config, is_configured_bot_token, settings
from core.database import close_db, get_db, init_db
from core.exceptions import (
    BookingConflictError,
    DomainError,
    DomainPermissionError,
    EntityNotFoundError,
)
from core.logger import setup_logger
from core.salon_settings_service import SalonSettingsConflictError

logger = setup_logger("api.app")

BASE_DIR = Path(__file__).resolve().parent.parent
MINIAPP_DIR = BASE_DIR / "miniapp"
db_ready_event = asyncio.Event()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    init_config()
    logger.info("FastAPI application starting up...")
    await init_db()
    db_ready_event.set()
    try:
        yield
    finally:
        db_ready_event.clear()
        await close_db()


app = FastAPI(
    title="Nail Atelier Booking API",
    description="Backend API and Mini App service for Nail Salon Telegram Bot",
    version="1.0.0",
    lifespan=lifespan,
)
app.state.telegram_ready = None

class _UnhandledErrorMiddleware:
    """Convert unhandled HTTP errors to JSON 500 once inside CORS without re-raising."""

    def __init__(self, asgi_app: ASGIApp) -> None:
        self.asgi_app = asgi_app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.asgi_app(scope, receive, send)
            return
        response_started = False

        async def _send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.asgi_app(scope, receive, _send)
        except Exception:
            if response_started:
                raise
            logger.exception("Unhandled API error on %s %s", scope.get("method"), scope.get("path"))
            response = JSONResponse(
                status_code=500,
                content={"detail": "Внутренняя ошибка сервера. Пожалуйста, попробуйте позже."},
            )
            await response(scope, receive, send)


# Registered before CORS so unexpected 500 responses still carry CORS headers.
app.add_middleware(_UnhandledErrorMiddleware)

# Explicit CORS policy restricted to trusted Mini App origins
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=[
        "Content-Type",
        "X-Telegram-Init-Data",
        "X-Dev-User-Id",
        "Authorization",
        "Accept",
        "Accept-Language",
        "Cache-Control",
        "Pragma",
        "If-None-Match",
        "X-Requested-With",
        "Idempotency-Key",
    ],
)

# Mount API routers
app.include_router(client_router)
app.include_router(admin_schedule_router)
app.include_router(admin_bookings_router)
app.include_router(admin_catalog_router)
app.include_router(admin_salon_router)

# Mount Telegram Mini App static assets
if MINIAPP_DIR.is_dir():
    app.mount("/miniapp", StaticFiles(directory=str(MINIAPP_DIR), html=True), name="miniapp")


@app.exception_handler(DomainPermissionError)
async def handle_permission_error(request: Request, exc: DomainPermissionError) -> JSONResponse:
    return JSONResponse(status_code=403, content={"detail": str(exc)})


@app.exception_handler(EntityNotFoundError)
async def handle_lookup_error(request: Request, exc: EntityNotFoundError) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(BookingConflictError)
@app.exception_handler(SalonSettingsConflictError)
async def handle_conflict_error(
    request: Request,
    exc: BookingConflictError | SalonSettingsConflictError,
) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(DomainError)
async def handle_domain_error(request: Request, exc: DomainError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.get("/", include_in_schema=False)
async def root_redirect() -> RedirectResponse:
    return RedirectResponse(url="/miniapp/")


def _resolve_telegram_health(request: Request) -> tuple[str, bool]:
    if settings.dev_mode:
        return "disabled", True
    if not is_configured_bot_token(settings.bot_token):
        return "not_configured", False
    ready = getattr(request.app.state, "telegram_ready", None)
    if ready is True:
        return "ok", True
    if ready is False:
        return "error", False
    return "starting", False


@app.get("/api/live", response_model=HealthCheckResponse)
async def liveness_check(request: Request, db: Annotated[AsyncSession, Depends(get_db)]) -> JSONResponse:
    telegram_status, _ = _resolve_telegram_health(request)
    try:
        await db.execute(text("SELECT 1"))
        return JSONResponse(
            status_code=200,
            content={
                "status": "ok",
                "service": "nail-booking-bot",
                "dev_mode": settings.dev_mode,
                "database": "ok",
                "telegram": telegram_status,
            },
        )
    except Exception as exc:
        logger.error(f"Liveness database probe failed: {exc}")
        return JSONResponse(
            status_code=503,
            content={
                "status": "degraded",
                "service": "nail-booking-bot",
                "dev_mode": settings.dev_mode,
                "database": "error",
                "telegram": telegram_status,
            },
        )


@app.get("/api/health", response_model=HealthCheckResponse)
async def health_check(request: Request, db: Annotated[AsyncSession, Depends(get_db)]) -> JSONResponse:
    telegram_status, telegram_ready = _resolve_telegram_health(request)
    try:
        await db.execute(text("SELECT 1"))
    except Exception as exc:
        logger.error(f"Healthcheck database probe failed: {exc}")
        return JSONResponse(
            status_code=503,
            content={
                "status": "degraded",
                "service": "nail-booking-bot",
                "dev_mode": settings.dev_mode,
                "database": "error",
                "telegram": telegram_status,
            },
        )
    is_ready = settings.dev_mode or telegram_ready
    return JSONResponse(
        status_code=200 if is_ready else 503,
        content={
            "status": "ok" if is_ready else "degraded",
            "service": "nail-booking-bot",
            "dev_mode": settings.dev_mode,
            "database": "ok",
            "telegram": telegram_status,
        },
    )
