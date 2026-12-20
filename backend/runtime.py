"""Application runtime state, database lifespan, and shared repository helpers."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
import hashlib
import hmac
import logging
import os
import re
from typing import Any, Literal

from fastapi import FastAPI

from ai.customer_qa.schemas import Intent
from ai.multi_agent import MultiAgentOrchestrator
from ai.vector_rag import get_vector_rag_store
from backend.chat_safety import (
    ContentModerator,
    ViewerRateLimiter,
    configured_rate_limiter,
)
from backend.database import (
    DEFAULT_LOCAL_DB_PATH,
    AnswerDraftDocument,
    DatabaseError,
    DatabaseSettings,
    EmbeddedMongoDatabaseManager,
    EmbeddedRedisManager,
    MongoDatabaseManager,
    OrderDocument,
    RedisManager,
    StoreDatabaseFacade,
    TenantContext,
    initialize_database,
)
from backend.database.seed import load_demo_orders, seed_demo_store_data
from backend.local_model import LocalIntentModel, get_local_intent_model
from backend.order_parser import to_safe_id
from backend.schemas import (
    ANSWERABLE_INTENTS,
    LOCAL_MODEL_REVIEW_REASONS,
    MAX_STORED_COMMENTS,
    AnswerDraftResponse,
    AnswerSourceResponse,
    ClassifiedLiveComment,
    ThreadMessage,
)

logger = logging.getLogger(__name__)


class AppRuntime:
    """Encapsulates per-application runtime state, database access, and in-memory fallbacks."""

    def __init__(
        self,
        *,
        local_model: LocalIntentModel | None = None,
        rate_limiter: ViewerRateLimiter | None = None,
        content_moderator: ContentModerator | None = None,
        db_facade: StoreDatabaseFacade | None = None,
    ) -> None:
        self.recent_comments: deque[ClassifiedLiveComment] = deque(maxlen=MAX_STORED_COMMENTS)
        self.threads_by_comment: dict[str, list[ThreadMessage]] = {}
        self.intent_model = local_model or get_local_intent_model()
        self.viewer_rate_limiter = rate_limiter or configured_rate_limiter()
        self.moderator = content_moderator or ContentModerator.from_environment()
        self.custom_db_facade = db_facade

        self.store_id = to_safe_id(os.getenv("LIVESTREAM_STORE_ID", "default-store"))
        self.session_id = to_safe_id(os.getenv("LIVESTREAM_SESSION_ID", "youtube-live"))
        self.tenant_ctx = TenantContext.system_context(self.store_id)
        self.db_settings = DatabaseSettings.from_env()
        self.mongo_manager = MongoDatabaseManager(self.db_settings.mongo)
        self.redis_manager = RedisManager(self.db_settings.redis)

        self.live_orders: list[OrderDocument] = list(
            load_demo_orders(store_id=self.store_id, session_id=self.session_id)
        )
        self.in_memory_stock_sold: dict[str, int] = {}
        self.order_lock = asyncio.Lock()
        self.form_settings: dict[str, str] = {
            "public_base_url": os.getenv(
                "ORDER_CONFIRM_BASE_URL",
                "http://127.0.0.1:8000",
            ).strip().rstrip("/"),
        }
        self.youtube_oauth_client_id: str = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip()
        self.operator_api_key: str = os.getenv("OPERATOR_API_KEY", "").strip()
        self.confirm_token_secret: bytes = os.getenv(
            "ORDER_CONFIRM_SECRET", "livestream-ai-confirm-secret-v1"
        ).encode("utf-8")
        self.confirm_rate_limiter = ViewerRateLimiter(max_comments=20, window_seconds=60)
        self.confirm_fail_limiter = ViewerRateLimiter(max_comments=5, window_seconds=300)
        self.order_verification_challenges: dict[str, dict[str, Any]] = {}

        self.orchestrator = MultiAgentOrchestrator(
            intent_model=self.intent_model,
            moderator=self.moderator,
        )
        self.vector_store = get_vector_rag_store()
        self.app: FastAPI | None = None

    @property
    def facade(self) -> StoreDatabaseFacade | None:
        if self.app is not None:
            return getattr(self.app.state, "db", None)
        return self.custom_db_facade

    def generate_confirm_token(self, order_id: str) -> str:
        clean_id = (order_id or "").strip().lstrip("#").upper()
        return hmac.new(
            self.confirm_token_secret,
            clean_id.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:16]

    def verify_confirm_token(self, order_id: str, token: str | None) -> bool:
        provided = (token or "").strip().lower()
        if not provided:
            return False
        expected = self.generate_confirm_token(order_id)
        return hmac.compare_digest(provided, expected)

    def build_order_confirm_url(
        self,
        order_id: str,
        *,
        mode: str | None = None,
        lang: str | None = None,
    ) -> str:
        from urllib.parse import quote

        base = self.form_settings.get("public_base_url", "").strip().rstrip("/")
        if not base:
            return ""
        clean_id = (order_id or "").strip().lstrip("#")
        token = self.generate_confirm_token(clean_id)
        url = f"{base}/confirm/{quote(clean_id, safe='')}?token={token}"
        if mode == "change_address":
            url += "&mode=change_address"
        if lang in ("vi", "en"):
            url += f"&lang={lang}"
        return url

    def generate_profile_token(self, handle: str) -> str:
        norm = re.sub(r"[^a-z0-9]+", "", (handle or "").strip().lstrip("@").casefold())
        return hmac.new(
            self.confirm_token_secret,
            f"profile::{norm}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:16]

    def verify_profile_token(self, handle: str, token: str | None) -> bool:
        provided = (token or "").strip().lower()
        if not provided or not (handle or "").strip():
            return False
        expected = self.generate_profile_token(handle)
        return hmac.compare_digest(provided, expected)

    def build_profile_update_url(
        self,
        handle: str,
        *,
        lang: str | None = None,
    ) -> str:
        from urllib.parse import quote

        base = self.form_settings.get("public_base_url", "").strip().rstrip("/")
        clean_handle = (handle or "").strip()
        if not base or not clean_handle:
            return ""
        token = self.generate_profile_token(clean_handle)
        url = f"{base}/profile?handle={quote(clean_handle, safe='')}&token={token}"
        if lang in ("vi", "en"):
            url += f"&lang={lang}"
        return url

    def upsert_recent_comment(self, item: ClassifiedLiveComment) -> None:
        for idx, existing in enumerate(self.recent_comments):
            if existing.comment_id == item.comment_id:
                self.recent_comments[idx] = item
                return
        if len(self.recent_comments) == MAX_STORED_COMMENTS:
            evicted = self.recent_comments[0]
            if evicted.comment_id != item.comment_id:
                self.threads_by_comment.pop(evicted.comment_id, None)
        self.recent_comments.append(item)

    def sync_live_order(
        self,
        updated_doc: OrderDocument,
        *,
        refresh_comments: bool = False,
    ) -> dict[str, Any] | None:
        for idx, existing_ord in enumerate(self.live_orders):
            if existing_ord.order_id == updated_doc.order_id:
                self.live_orders[idx] = updated_doc
                break
        else:
            self.live_orders.insert(0, updated_doc)

        if not refresh_comments:
            return None

        order_dump = updated_doc.model_dump(mode="json")
        for comment in self.recent_comments:
            if comment.auto_order and comment.auto_order.get("order_id") == updated_doc.order_id:
                comment.auto_order = order_dump
        return order_dump

    async def get_live_stock(self, product_id: str, default_stock: int) -> int:
        facade = self.facade
        if facade is not None:
            try:
                inv = await facade.products.get_inventory(
                    self.tenant_ctx, product_id=product_id
                )
                if inv is not None:
                    return inv.quantity_available
            except DatabaseError:
                pass
        return max(0, default_stock - self.in_memory_stock_sold.get(product_id, 0))

    async def next_order_id(self) -> str:
        facade = self.facade
        max_seq = 0
        candidates: list[OrderDocument] = list(self.live_orders)
        if facade is not None:
            try:
                db_orders = await facade.orders.list_orders(self.tenant_ctx, limit=500)
                candidates.extend(db_orders)
            except DatabaseError:
                pass
        for ord_doc in candidates:
            m = re.search(r"ORD-(?:LIVE|DEMO)-(\d+)", ord_doc.order_id)
            if m:
                max_seq = max(max_seq, int(m.group(1)))
        next_seq = max(max_seq + 1, len(self.live_orders) + 1)
        while True:
            candidate_id = to_safe_id(f"ORD-LIVE-{next_seq:04d}")
            if any(o.order_id == candidate_id for o in self.live_orders):
                next_seq += 1
                continue
            if facade is not None:
                try:
                    if await facade.orders.get_by_id(self.tenant_ctx, candidate_id) is not None:
                        next_seq += 1
                        continue
                except DatabaseError:
                    pass
            return candidate_id

    async def load_comments_from_repository(
        self,
        facade: StoreDatabaseFacade,
        *,
        limit: int = MAX_STORED_COMMENTS,
    ) -> list[ClassifiedLiveComment]:
        db_comments = await facade.comments.list_recent_for_session(
            self.tenant_ctx, self.session_id, limit=limit
        )
        db_drafts = await facade.answer_drafts.list_for_session(
            self.tenant_ctx, self.session_id, limit=min(limit * 2, MAX_STORED_COMMENTS * 2)
        )
        draft_by_comment: dict[str, AnswerDraftDocument] = {}
        for draft_doc in db_drafts:
            draft_by_comment.setdefault(draft_doc.comment_id, draft_doc)

        order_by_comment: dict[str, dict[str, Any]] = {}
        try:
            db_orders = await facade.orders.list_orders(self.tenant_ctx, limit=500)
            for ord_doc in db_orders:
                for cid_match in re.findall(r"\[comment_id:([^\]]+)\]", ord_doc.notes or ""):
                    order_by_comment.setdefault(cid_match, ord_doc.model_dump(mode="json"))
        except DatabaseError:
            pass

        memory_by_id = {c.comment_id: c for c in self.recent_comments}
        items: list[ClassifiedLiveComment] = []

        for doc in db_comments:
            mem_item = memory_by_id.get(doc.comment_id)
            draft_doc = draft_by_comment.get(doc.comment_id)
            intent_val: Intent = (
                doc.intent  # type: ignore[assignment]
                if doc.intent in LOCAL_MODEL_REVIEW_REASONS
                or doc.intent in ANSWERABLE_INTENTS
                or doc.intent == "unknown"
                else (mem_item.intent if mem_item else "unknown")
            )
            answer_draft: AnswerDraftResponse | None = None
            if draft_doc is not None:
                draft_needs_review = not draft_doc.grounding_passed or draft_doc.fallback_used
                draft_reason = (
                    mem_item.answer_draft.reason
                    if mem_item and mem_item.answer_draft
                    else (
                        "Draft requires operator verification before sending."
                        if draft_needs_review
                        else None
                    )
                )
                answer_draft = AnswerDraftResponse(
                    answer=draft_doc.suggested_reply,
                    intent=intent_val,
                    sources=[
                        AnswerSourceResponse(
                            source_type=(
                                src.source_type  # type: ignore[arg-type]
                                if src.source_type in {"product", "faq", "policy"}
                                else "product"
                            ),
                            source_id=src.source_id,
                            title=src.title,
                            excerpt=src.snippet,
                        )
                        for src in draft_doc.sources
                    ],
                    status="needs_review" if draft_needs_review else "answered",
                    needs_human_review=draft_needs_review,
                    reason=draft_reason,
                    is_draft=True,
                )
            elif mem_item is not None:
                answer_draft = mem_item.answer_draft

            needs_review = (
                True
                if doc.safety_blocked
                else (
                    answer_draft.needs_human_review
                    if answer_draft is not None
                    else (
                        mem_item.needs_human_review
                        if mem_item is not None
                        else intent_val in LOCAL_MODEL_REVIEW_REASONS
                    )
                )
            )
            reason = (
                "Comment blocked by chat moderation."
                if doc.safety_blocked
                else (
                    mem_item.reason
                    if mem_item is not None
                    else (
                        answer_draft.reason
                        if answer_draft is not None
                        else LOCAL_MODEL_REVIEW_REASONS.get(intent_val)
                    )
                )
            )

            thread = self.threads_by_comment.get(doc.comment_id)
            if thread is None:
                reconstructed_thread: list[ThreadMessage] = []
                ts_ms = int(doc.timestamp.timestamp() * 1000)
                if (
                    answer_draft is not None
                    and answer_draft.status == "answered"
                    and not needs_review
                    and answer_draft.answer
                ):
                    reconstructed_thread.append(
                        ThreadMessage(
                            sender="AI Draft",
                            author_role="ai",
                            text=answer_draft.answer,
                            timestamp=ts_ms,
                        )
                    )
                if (
                    draft_doc is not None
                    and draft_doc.seller_action in {"approved", "edited"}
                    and draft_doc.final_reply_text
                    and (
                        not reconstructed_thread
                        or draft_doc.final_reply_text != reconstructed_thread[0].text
                    )
                ):
                    acted_ms = (
                        int(draft_doc.acted_at.timestamp() * 1000)
                        if draft_doc.acted_at
                        else ts_ms
                    )
                    reconstructed_thread.append(
                        ThreadMessage(
                            sender="Moderator",
                            author_role="moderator",
                            text=draft_doc.final_reply_text,
                            timestamp=acted_ms,
                        )
                    )
                self.threads_by_comment[doc.comment_id] = reconstructed_thread
                thread = reconstructed_thread

            lead_label_val: Literal["hot", "warm", "cold"] = (
                doc.lead_label  # type: ignore[assignment]
                if doc.lead_label in {"hot", "warm", "cold"}
                else (mem_item.lead_label if mem_item else "cold")
            )
            action_lane_val: Literal["auto_answer", "policy_deflection", "silent_drop"] = (
                doc.action_lane  # type: ignore[assignment]
                if doc.action_lane in {"auto_answer", "policy_deflection", "silent_drop"}
                else (mem_item.action_lane if mem_item else "auto_answer")
            )
            reconstructed_order = (
                order_by_comment.get(doc.comment_id)
                or (mem_item.auto_order if mem_item else None)
            )
            inferred_synthesis: Literal["rules_template", "rag_grounded", "ollama_llm", "order_engine", "none"] = (
                mem_item.synthesis_source
                if mem_item is not None
                else (
                    "order_engine"
                    if reconstructed_order is not None
                    else (
                        "ollama_llm"
                        if (answer_draft and answer_draft.reason and "ollama" in answer_draft.reason.casefold())
                        else (
                            "rag_grounded"
                            if (answer_draft and answer_draft.sources)
                            else ("rules_template" if (answer_draft and answer_draft.answer) else "none")
                        )
                    )
                )
            )
            items.append(
                ClassifiedLiveComment(
                    comment_id=doc.comment_id,
                    sender=doc.user_handle,
                    text=doc.message,
                    author_type=mem_item.author_type if mem_item else "viewer",
                    timestamp=int(doc.timestamp.timestamp() * 1000),
                    intent=intent_val,
                    intent_source=mem_item.intent_source if mem_item else "rules",
                    intent_confidence=doc.intent_confidence,
                    synthesis_source=inferred_synthesis,
                    processing_ms=mem_item.processing_ms if mem_item else None,
                    lead_score=doc.lead_score if doc.lead_score is not None else 0,
                    lead_label=lead_label_val,
                    action_lane=action_lane_val,
                    incident_logged=mem_item.incident_logged if mem_item else (action_lane_val == "policy_deflection"),
                    is_paid_message=bool(doc.is_paid_message),
                    needs_human_review=needs_review,
                    reason=reason,
                    moderation_status="blocked" if doc.safety_blocked else "allowed",
                    moderation_reason=doc.safety_reason,
                    answer_draft=answer_draft,
                    auto_order=reconstructed_order,
                    thread_messages=list(thread),
                )
            )
        return items

    def build_lifespan(
        self,
        *,
        expire_pending_callback: Callable[[], Awaitable[list[dict[str, Any]]]],
    ):
        @asynccontextmanager
        async def lifespan(app: FastAPI):
            self.app = app
            if self.custom_db_facade is not None:
                app.state.db = self.custom_db_facade
                try:
                    existing = await self.load_comments_from_repository(
                        self.custom_db_facade, limit=MAX_STORED_COMMENTS
                    )
                    for item in reversed(existing):
                        self.upsert_recent_comment(item)
                except DatabaseError as exc:
                    logger.warning("Failed to hydrate initial comments from custom facade: %s", exc)
                yield
                return

            app.state.db = None
            mongo_connected = False
            redis_connected = False
            active_mongo: Any = self.mongo_manager
            active_redis: Any = self.redis_manager
            try:
                await self.mongo_manager.connect()
                await initialize_database(self.mongo_manager.database)
                mongo_connected = True
            except DatabaseError as exc:
                logger.info(
                    "External MongoDB unavailable (%s); activating persistent local livestream_sales_db engine.",
                    exc,
                )
                active_mongo = EmbeddedMongoDatabaseManager(
                    self.db_settings.mongo.database,
                    persist_path=DEFAULT_LOCAL_DB_PATH,
                )
                await active_mongo.connect()
                await initialize_database(active_mongo.database)

            if mongo_connected:
                try:
                    await self.redis_manager.connect()
                    redis_connected = True
                except DatabaseError as exc:
                    logger.info(
                        "External Redis unavailable (%s); activating embedded Redis engine.",
                        exc,
                    )
                    active_redis = EmbeddedRedisManager()
                    await active_redis.connect()
            else:
                active_redis = EmbeddedRedisManager()
                await active_redis.connect()

            try:
                facade = StoreDatabaseFacade(active_mongo, active_redis)
                await seed_demo_store_data(facade, self.tenant_ctx, session_id=self.session_id)
                app.state.db = facade
                db_orders = await facade.orders.list_orders(self.tenant_ctx, limit=500)
                if db_orders:
                    self.live_orders.clear()
                    self.live_orders.extend(db_orders)
                existing = await self.load_comments_from_repository(
                    facade, limit=MAX_STORED_COMMENTS
                )
                for item in reversed(existing):
                    self.upsert_recent_comment(item)
            except DatabaseError as exc:
                logger.warning("Database session initialization failed, using in-memory mode: %s", exc)

            async def _auto_expiry_loop() -> None:
                while True:
                    try:
                        await asyncio.sleep(60)
                        await expire_pending_callback()
                    except asyncio.CancelledError:
                        break
                    except Exception as exc:
                        logger.debug("Auto-expiry sweep error: %s", exc)

            expiry_task = asyncio.create_task(_auto_expiry_loop())
            try:
                yield
            finally:
                expiry_task.cancel()
                try:
                    await expiry_task
                except asyncio.CancelledError:
                    pass
                if not redis_connected and hasattr(active_redis, "close"):
                    await active_redis.close()
                if not mongo_connected and hasattr(active_mongo, "close"):
                    await active_mongo.close()
                if redis_connected:
                    await self.redis_manager.close()
                if mongo_connected:
                    await self.mongo_manager.close()

        return lifespan
