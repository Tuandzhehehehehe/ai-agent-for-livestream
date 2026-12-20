"""FastAPI entrypoint for the Guardrailed Autonomous Livestream AI Sales Assistant."""

from __future__ import annotations

from pathlib import Path
import hmac

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from backend.chat_safety import ContentModerator, ViewerRateLimiter
from backend.database import StoreDatabaseFacade
from backend.local_model import LocalIntentModel
from backend.order_service import expire_stale_pending_orders
from backend.routes import (
    build_comments_router,
    build_orders_router,
    build_reports_router,
    build_store_and_agent_router,
)
from backend.runtime import AppRuntime
from backend.schemas import (
    MAX_COMMENT_LENGTH,
    MAX_STORED_COMMENTS,
    ORDER_PENDING_EXPIRY_MINUTES,
    SUPPORT_CONTACT,
    AgentChatRequest,
    AnswerDraftResponse,
    AnswerSourceResponse,
    ClassifiedLiveComment,
    FormUrlSettingsRequest,
    LiveCommentPayload,
    OrderConfirmFormRequest,
    OrderUpdateStatusRequest,
    ThreadMessage,
    VectorRAGSearchRequest,
)

load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)

__all__ = [
    "MAX_COMMENT_LENGTH",
    "MAX_STORED_COMMENTS",
    "ORDER_PENDING_EXPIRY_MINUTES",
    "SUPPORT_CONTACT",
    "AgentChatRequest",
    "AnswerDraftResponse",
    "AnswerSourceResponse",
    "ClassifiedLiveComment",
    "FormUrlSettingsRequest",
    "LiveCommentPayload",
    "OrderConfirmFormRequest",
    "OrderUpdateStatusRequest",
    "ThreadMessage",
    "VectorRAGSearchRequest",
    "app",
    "create_app",
]


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})


def _is_public_customer_path(path: str) -> bool:
    if path in {
        "/health",
        "/confirm",
        "/profile",
        "/api/orders/public-config",
        "/api/orders/lookup",
        "/api/orders/confirm",
        "/api/profile/lookup",
        "/api/profile/verification-challenge",
        "/api/profile/verification-status",
        "/api/profile/update",
    }:
        return True
    if path.startswith("/confirm/"):
        return True
    if path.startswith("/api/orders/") and (
        path.endswith("/public")
        or path.endswith("/verification-challenge")
        or path.endswith("/verification-status")
    ):
        return True
    return False


def _is_local_operator_request(request: Request) -> bool:
    for header_name in ("cf-connecting-ip", "x-forwarded-for", "x-real-ip"):
        raw = (request.headers.get(header_name) or "").split(",")[0].strip().lower()
        if raw and raw not in _LOOPBACK_HOSTS:
            return False
    client_host = (request.client.host if request.client else "").strip().lower()
    return client_host in _LOOPBACK_HOSTS


def create_app(
    *,
    local_model: LocalIntentModel | None = None,
    rate_limiter: ViewerRateLimiter | None = None,
    content_moderator: ContentModerator | None = None,
    db_facade: StoreDatabaseFacade | None = None,
) -> FastAPI:
    """Build the FastAPI application wired to MongoDB/Redis with in-memory fallback."""
    rt = AppRuntime(
        local_model=local_model,
        rate_limiter=rate_limiter,
        content_moderator=content_moderator,
        db_facade=db_facade,
    )
    lifespan = rt.build_lifespan(
        expire_pending_callback=lambda: expire_stale_pending_orders(rt),
    )

    app = FastAPI(title="Livestream AI Backend", version="0.2.0", lifespan=lifespan)
    app.state.db = db_facade
    app.state.runtime = rt
    rt.app = app

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def guard_operator_routes(request: Request, call_next):
        if request.method == "OPTIONS" or _is_public_customer_path(request.url.path):
            return await call_next(request)
        if _is_local_operator_request(request):
            return await call_next(request)
        expected_key = rt.operator_api_key
        provided_key = (
            request.headers.get("x-operator-key")
            or request.query_params.get("operator_key")
            or ""
        ).strip()
        if expected_key and provided_key and hmac.compare_digest(provided_key, expected_key):
            return await call_next(request)
        return JSONResponse(
            status_code=403,
            content={
                "detail": {
                    "code": "operator_auth_required",
                    "message": "Operator endpoint is restricted to localhost or requires a valid X-Operator-Key header.",
                }
            },
        )

    app.include_router(build_store_and_agent_router(rt))
    app.include_router(build_comments_router(rt))
    app.include_router(build_orders_router(rt))
    app.include_router(build_reports_router(rt))

    return app


app = create_app()
