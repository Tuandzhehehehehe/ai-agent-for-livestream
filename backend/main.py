"""FastAPI entrypoint for the Guardrailed Autonomous Livestream AI Sales Assistant."""

from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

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

    app.include_router(build_store_and_agent_router(rt))
    app.include_router(build_comments_router(rt))
    app.include_router(build_orders_router(rt))
    app.include_router(build_reports_router(rt))

    return app


app = create_app()
