"""FastAPI application entrypoint.

Lifespan manages startup/shutdown of all service connections.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_fastapi_instrumentator import Instrumentator

from app.api.v1.admins import router as admins_router
from app.api.v1.alerts import router as alerts_router
from app.api.v1.analytics import router as analytics_router
from app.api.v1.auth import router as auth_router
from app.api.v1.campaigns import router as campaigns_router
from app.api.v1.contacts import router as contacts_router
from app.api.v1.conversations import router as conversations_router
from app.api.v1.dashboard import router as dashboard_router
from app.api.v1.dossiers import router as dossiers_router
from app.api.v1.escalation import router as escalation_router
from app.api.v1.feedback import router as feedback_router
from app.api.v1.health import router as health_router
from app.api.v1.kb import router as kb_router
from app.api.v1.learning import router as learning_router
from app.api.v1.notifications import router as notifications_router
from app.api.v1.public_chat import router as public_chat_router
from app.api.v1.rag_evaluations import router as rag_evaluations_router
from app.api.v1.tenant import router as tenant_router
from app.api.v1.webhook import router as webhook_router
from app.api.v1.whatsapp_operations import router as whatsapp_operations_router
from app.api.v1.whitelist import router as whitelist_router
from app.api.ws.escalation_ws import escalation_ws_endpoint
from app.core.arq import close_arq_pool, init_arq_pool
from app.core.audit_middleware import AuditMiddleware
from app.core.config import get_settings
from app.core.contact_upload_limit import ContactUploadLimitMiddleware
from app.core.database import close_engine, get_engine
from app.core.exceptions import (
    AccountLockedError,
    AuthenticationError,
    AuthorizationError,
    CRIBaseException,
    DuplicateResourceError,
    DuplicateTenantError,
    EmbeddingError,
    EscalationConflictError,
    GeminiError,
    RateLimitExceededError,
    ResourceNotFoundError,
    TenantInactiveError,
    TenantLifecycleBusyError,
    TenantNotFoundError,
    TenantResolutionError,
    TenantRetentionConflictError,
    ValidationError,
)
from app.core.logging import setup_logging
from app.core.middleware import TenantMiddleware
from app.core.minio import init_minio
from app.core.qdrant import close_qdrant, init_qdrant
from app.core.redis import close_redis, init_redis
from app.core.trusted_proxy import TrustedProxyIPMiddleware

logger = structlog.get_logger()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """Startup and shutdown logic."""
    # --- Startup ---
    setup_logging()
    settings = get_settings()
    logger.info("starting_application", environment=settings.environment)

    # Initialize connections (order matters)
    get_engine()  # SQLAlchemy engine (lazy, but validates URL)
    logger.info("database_engine_created")

    from app.services.crypto.startup_guard import verify_kms_on_startup

    await verify_kms_on_startup()

    from app.services.whatsapp.config_startup_guard import verify_channel_configs_on_startup

    await verify_channel_configs_on_startup()

    await init_redis()
    logger.info("redis_connected")

    await init_qdrant()
    logger.info("qdrant_connected")

    init_minio()
    logger.info("minio_connected")

    await init_arq_pool()
    logger.info("arq_pool_connected")

    logger.info("application_started", environment=settings.environment)

    yield  # Application runs here

    # --- Shutdown ---
    logger.info("shutting_down_application")
    await close_arq_pool()
    await close_qdrant()
    await close_redis()
    await close_engine()
    logger.info("application_stopped")


def create_app() -> FastAPI:
    """Factory function to create the FastAPI application."""
    settings = get_settings()
    if settings.runtime_role != "api":
        raise RuntimeError("API requires the api runtime role")

    app = FastAPI(
        title="CRI Chatbot Platform API",
        description=(
            "Multi-tenant RAG chatbot platform for " "Centres Régionaux d'Investissement du Maroc"
        ),
        version="0.3.0-rc.1",
        docs_url="/docs" if not settings.is_production else None,
        redoc_url="/redoc" if not settings.is_production else None,
        lifespan=lifespan,
    )

    # Bound this upload before multipart parsing; CORS wraps early rejections.
    app.add_middleware(ContactUploadLimitMiddleware)

    # --- CORS ---
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[settings.backoffice_url],
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization", "X-Tenant-ID", "Idempotency-Key"],
    )

    # --- Tenant resolution middleware ---
    app.add_middleware(TenantMiddleware)

    # --- Audit trail middleware (runs after TenantMiddleware, before Prometheus) ---
    app.add_middleware(AuditMiddleware)

    # Installed outside the audit/auth middlewares so both HTTP and websocket
    # scopes see the same authenticated client address.
    app.add_middleware(TrustedProxyIPMiddleware, secret=settings.trusted_proxy_ip_secret)

    # --- Prometheus metrics ---
    Instrumentator(
        should_group_status_codes=True,
        should_group_untemplated=True,
        excluded_handlers=["/health", "/metrics"],
    ).instrument(app).expose(app, endpoint="/metrics")

    # --- Exception handlers ---
    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        if (
            request.url.path.startswith("/api/v1/auth/")
            and request.method in {"POST", "PUT", "PATCH"}
        ) or (
            request.url.path.startswith("/api/v1/tenants/")
            and request.method in {"POST", "PUT", "PATCH"}
        ):
            # FastAPI's default validation response can echo submitted input.
            return JSONResponse(
                status_code=422,
                content={"error": "ValidationError", "message": "Données invalides"},
            )
        return await request_validation_exception_handler(request, exc)

    @app.exception_handler(CRIBaseException)
    async def cri_exception_handler(request: Request, exc: CRIBaseException) -> JSONResponse:
        logger.warning(
            "cri_exception",
            error_type=type(exc).__name__,
            message=exc.message,
            details=exc.details,
            # Query strings may contain webhook verification credentials.
            path=request.url.path,
        )
        status_code = _get_status_code(exc)
        return JSONResponse(
            status_code=status_code,
            content={
                "error": type(exc).__name__,
                "message": exc.message,
                "details": exc.details,
            },
        )

    # --- Routes ---
    app.include_router(admins_router, prefix="/api/v1")
    app.include_router(alerts_router, prefix="/api/v1")
    app.include_router(analytics_router, prefix="/api/v1")
    app.include_router(auth_router, prefix="/api/v1")
    app.include_router(campaigns_router, prefix="/api/v1")
    app.include_router(contacts_router, prefix="/api/v1")
    app.include_router(conversations_router, prefix="/api/v1")
    app.include_router(dashboard_router, prefix="/api/v1")
    app.include_router(dossiers_router, prefix="/api/v1")
    app.include_router(escalation_router, prefix="/api/v1")
    app.include_router(feedback_router, prefix="/api/v1")
    app.include_router(health_router, prefix="/api/v1", tags=["health"])
    app.include_router(kb_router, prefix="/api/v1")
    app.include_router(learning_router, prefix="/api/v1")
    app.include_router(notifications_router, prefix="/api/v1")
    app.include_router(public_chat_router, prefix="/api/v1")
    app.include_router(rag_evaluations_router, prefix="/api/v1")
    app.include_router(tenant_router, prefix="/api/v1")
    app.include_router(webhook_router, prefix="/api/v1")
    app.include_router(whatsapp_operations_router, prefix="/api/v1")
    app.include_router(whitelist_router, prefix="/api/v1")

    # --- WebSocket routes ---
    app.add_api_websocket_route(
        "/ws/escalations/{tenant_id}",
        escalation_ws_endpoint,
    )

    return app


def _get_status_code(exc: CRIBaseException) -> int:
    """Map exception types to HTTP status codes."""
    mapping: dict[type[CRIBaseException], int] = {
        TenantResolutionError: 400,
        AuthenticationError: 401,
        AuthorizationError: 403,
        TenantInactiveError: 403,
        TenantLifecycleBusyError: 409,
        TenantRetentionConflictError: 409,
        TenantNotFoundError: 404,
        ResourceNotFoundError: 404,
        DuplicateResourceError: 409,
        DuplicateTenantError: 409,
        EscalationConflictError: 409,
        ValidationError: 422,
        AccountLockedError: 429,
        RateLimitExceededError: 429,
        GeminiError: 502,
        EmbeddingError: 502,
    }
    return mapping.get(type(exc), 500)


app = create_app()
