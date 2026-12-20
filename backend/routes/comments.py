"""Routes for YouTube Live comment ingestion, classification, threads, and live summaries."""

from __future__ import annotations

from collections import Counter
import logging
import time
from typing import TYPE_CHECKING

from fastapi import APIRouter, HTTPException, Query
from pydantic import ValidationError

from backend.comment_classifier import (
    enhance_vietnamese_and_live_stock_qa,
    process_comment,
)
from backend.database import (
    AnswerDraftDocument,
    CustomerDocument,
    DatabaseError,
    EvidenceSourceSnapshot,
    LivestreamCommentDocument,
)
from backend.order_parser import (
    is_bot_echo_text,
    parse_order_request,
    safe_timestamp_to_datetime,
    to_safe_id,
)
from backend.order_service import (
    process_auto_order_intent,
    process_followup_shipping_comment,
    verify_live_chat_challenge_comment,
)
from backend.schemas import (
    MAX_STORED_COMMENTS,
    ClassifiedLiveComment,
    LiveCommentPayload,
    ThreadMessage,
)

if TYPE_CHECKING:
    from backend.runtime import AppRuntime

logger = logging.getLogger(__name__)


async def _persist_comment_to_repository(
    rt: AppRuntime,
    payload: LiveCommentPayload,
    result: ClassifiedLiveComment,
) -> None:
    facade = rt.facade
    if facade is None:
        return
    try:
        clean_handle = payload.sender.strip() or "@viewer"
        clean_name = clean_handle.lstrip("@").strip() or "Viewer"
        customer_id = to_safe_id(f"cust-{clean_name.lower()}")
        await facade.customers.upsert_customer_profile(
            rt.tenant_ctx,
            CustomerDocument(
                store_id=rt.store_id,
                customer_id=customer_id,
                platform="youtube",
                platform_user_handle=clean_handle[:256],
                display_name=clean_name[:200],
                tags=["livestream_viewer", *(["hot_lead"] if result.lead_label == "hot" else [])],
            ),
        )
        matched_prod_ids = [
            to_safe_id(s.source_id)
            for s in (result.answer_draft.sources if result.answer_draft else [])
            if s.source_type == "product"
        ]
        persistence = await facade.record_comment_with_operational_sync(
            rt.tenant_ctx,
            LivestreamCommentDocument(
                store_id=rt.store_id,
                session_id=rt.session_id,
                comment_id=result.comment_id,
                customer_id=customer_id,
                platform="youtube",
                user_handle=result.sender[:256],
                message=result.text[:1000],
                timestamp=safe_timestamp_to_datetime(result.timestamp),
                intent=result.intent,
                intent_confidence=result.intent_confidence,
                lead_label=result.lead_label,
                lead_score=result.lead_score,
                matched_product_ids=matched_prod_ids,
                action_lane=result.action_lane,
                is_paid_message=result.is_paid_message,
                safety_blocked=result.moderation_status == "blocked",
                safety_reason=result.moderation_reason,
            ),
        )
        if persistence.inserted_into_mongo and (
            result.lead_label == "hot" or result.answer_draft is not None
        ):
            updated_sess = await facade.sessions.increment_metrics(
                rt.tenant_ctx,
                rt.session_id,
                high_lead_comments=1 if result.lead_label == "hot" else 0,
                drafts_generated=1 if result.answer_draft is not None else 0,
                drafts_approved=0,
            )
            if facade.cache is not None and updated_sess is not None:
                await facade.cache.cache_session(rt.tenant_ctx, updated_sess)
                await facade.cache.publish_dashboard_notification(
                    rt.tenant_ctx,
                    rt.session_id,
                    {
                        "event": "comment.ingested",
                        "comment_id": result.comment_id,
                        "intent": result.intent,
                        "lead_label": result.lead_label,
                    },
                )
        if (
            persistence.inserted_into_mongo
            and result.answer_draft
            and result.answer_draft.answer
        ):
            await facade.answer_drafts.save_draft(
                rt.tenant_ctx,
                AnswerDraftDocument(
                    store_id=rt.store_id,
                    session_id=rt.session_id,
                    draft_id=to_safe_id(f"draft-{result.comment_id}"),
                    comment_id=result.comment_id,
                    suggested_reply=result.answer_draft.answer[:10000],
                    confidence=1.0 if result.answer_draft.status == "answered" else 0.0,
                    grounding_passed=not result.answer_draft.needs_human_review,
                    fallback_used=result.answer_draft.status != "answered",
                    seller_action="pending",
                    final_reply_text=None,
                    acted_by_user_id=None,
                    acted_at=None,
                    sources=[
                        EvidenceSourceSnapshot(
                            source_type=s.source_type,
                            source_id=to_safe_id(s.source_id),
                            title=s.title[:256],
                            snippet=s.excerpt[:1000],
                        )
                        for s in result.answer_draft.sources
                    ],
                ),
            )
    except (DatabaseError, ValidationError) as exc:
        logger.warning("Failed to persist comment %s: %s", result.comment_id, exc)


def build_comments_router(rt: AppRuntime) -> APIRouter:
    router = APIRouter(tags=["comments"])

    @router.post("/api/plugin/comments", response_model=ClassifiedLiveComment)
    async def receive_comment(payload: LiveCommentPayload) -> ClassifiedLiveComment:
        started_at = time.perf_counter()
        safe_incoming_id = to_safe_id(payload.comment_id)
        for existing in rt.recent_comments:
            if existing.comment_id == safe_incoming_id:
                return existing.model_copy(update={"is_duplicate": True})

        author_type = payload.author_type.casefold()
        if author_type in {"viewer", "member"}:
            retry_after = rt.viewer_rate_limiter.consume(payload.sender)
            if retry_after is not None:
                raise HTTPException(
                    status_code=429,
                    detail={
                        "code": "viewer_rate_limited",
                        "message": "Too many comments from this viewer. Try again later.",
                    },
                    headers={"Retry-After": str(retry_after)},
                )

        result = process_comment(
            payload,
            session_id=rt.session_id,
            intent_model=rt.intent_model,
            moderator=rt.moderator,
        )

        verified_order_id = (
            verify_live_chat_challenge_comment(rt, payload.sender, payload.text)
            if result.moderation_status == "allowed" and author_type not in {"owner", "moderator"}
            else None
        )

        if verified_order_id is not None:
            result.intent = "consequential_action"
            result.action_lane = "silent_drop"
            result.incident_logged = False
            result.needs_human_review = False
            result.reason = f"Verified order #{verified_order_id} ownership via live chat OTP"
            result.answer_draft = None
        else:
            if result.moderation_status == "allowed" and author_type not in {"owner", "moderator"}:
                await enhance_vietnamese_and_live_stock_qa(rt, payload.text, result)

            can_attempt_order = (
                result.moderation_status == "allowed"
                and author_type not in {"owner", "moderator"}
                and not is_bot_echo_text(payload.text)
            )
            order_attempt = parse_order_request(payload.text) if can_attempt_order else None

            if order_attempt is not None:
                await process_auto_order_intent(rt, payload, order_attempt, result)
            elif can_attempt_order:
                await process_followup_shipping_comment(rt, payload, result)

        thread = rt.threads_by_comment.setdefault(result.comment_id, [])
        draft_ready = bool(
            result.answer_draft
            and result.answer_draft.status == "answered"
            and not result.needs_human_review
            and not result.answer_draft.needs_human_review
            and result.answer_draft.answer
        )
        if draft_ready and not any(m.author_role == "ai" for m in thread):
            thread.append(
                ThreadMessage(
                    sender="AI Draft",
                    author_role="ai",
                    text=result.answer_draft.answer,
                )
            )
        if result.auto_order is not None:
            result.synthesis_source = "order_engine"
        elif result.answer_draft and result.answer_draft.reason and "ollama" in result.answer_draft.reason.casefold():
            result.synthesis_source = "ollama_llm"
        elif result.answer_draft and result.answer_draft.sources:
            result.synthesis_source = "rag_grounded"
        elif result.answer_draft and result.answer_draft.answer:
            result.synthesis_source = "rules_template"
        else:
            result.synthesis_source = "none"
        result.processing_ms = round((time.perf_counter() - started_at) * 1000.0, 2)

        result.thread_messages = thread
        rt.upsert_recent_comment(result)

        await _persist_comment_to_repository(rt, payload, result)
        return result

    @router.get("/api/plugin/comments", response_model=list[ClassifiedLiveComment])
    async def list_comments(
        limit: int = Query(default=100, ge=1, le=MAX_STORED_COMMENTS),
    ) -> list[ClassifiedLiveComment]:
        facade = rt.facade
        if facade is not None:
            try:
                repo_items = await rt.load_comments_from_repository(facade, limit=limit)
                for item in reversed(repo_items):
                    rt.upsert_recent_comment(item)
                return repo_items[:limit]
            except DatabaseError as exc:
                logger.warning("Repository comment read failed, using in-memory fallback: %s", exc)
        return list(reversed(rt.recent_comments))[:limit]

    @router.post(
        "/api/plugin/comments/{comment_id:path}/thread",
        response_model=list[ThreadMessage],
    )
    async def post_comment_thread_message(
        comment_id: str,
        payload: ThreadMessage,
    ) -> list[ThreadMessage]:
        safe_comment_id = to_safe_id(comment_id)
        thread = rt.threads_by_comment.setdefault(safe_comment_id, [])
        thread.append(payload)

        facade = rt.facade
        if facade is not None:
            try:
                draft = await facade.answer_drafts.get_latest_for_comment(
                    rt.tenant_ctx, safe_comment_id
                )
                if draft is not None:
                    was_pending = draft.seller_action == "pending"
                    await facade.answer_drafts.record_seller_action(
                        rt.tenant_ctx,
                        draft.draft_id,
                        action="approved" if payload.author_role == "ai" else "edited",
                        final_reply_text=payload.text[:5000],
                    )
                    if was_pending:
                        await facade.sessions.increment_metrics(
                            rt.tenant_ctx,
                            rt.session_id,
                            drafts_approved=1,
                        )
            except DatabaseError as exc:
                logger.warning("Failed to persist thread reply for %s: %s", safe_comment_id, exc)

        return thread

    @router.post("/api/plugin/comments/{comment_id:path}/review")
    async def review_comment_item(
        comment_id: str,
        payload: dict[str, str],
    ) -> dict[str, object]:
        """Resolve a Needs Human Review comment via Approve, Edit & Reply, or Dismiss."""
        safe_comment_id = to_safe_id(comment_id)
        action = str(payload.get("action") or "approve").strip().lower()
        reply_text = str(payload.get("reply_text") or "").strip()

        target = next(
            (c for c in rt.recent_comments if c.comment_id == safe_comment_id),
            None,
        )
        if target is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "comment_not_found", "message": f"Comment {safe_comment_id} not found."},
            )

        final_reply = reply_text or (target.answer_draft.answer if target.answer_draft else "")
        if action in {"approve", "edit"} and final_reply:
            thread = rt.threads_by_comment.setdefault(safe_comment_id, [])
            thread.append(
                ThreadMessage(
                    sender="Operator (Reviewed)",
                    author_role="moderator",
                    text=final_reply,
                )
            )
            target.thread_messages = thread
            if target.answer_draft is not None:
                target.answer_draft.answer = final_reply
                target.answer_draft.needs_human_review = False
                target.answer_draft.status = "answered"

        target.needs_human_review = False
        target.reason = f"Reviewed ({action}) by operator."

        facade = rt.facade
        if facade is not None:
            try:
                draft = await facade.answer_drafts.get_latest_for_comment(
                    rt.tenant_ctx, safe_comment_id
                )
                db_action = "dismissed" if action == "dismiss" else ("edited" if action == "edit" else "approved")
                if draft is not None:
                    was_pending = draft.seller_action == "pending"
                    await facade.answer_drafts.record_seller_action(
                        rt.tenant_ctx,
                        draft.draft_id,
                        action=db_action,
                        final_reply_text=(final_reply or "[dismissed]")[:5000],
                    )
                    if was_pending and db_action != "dismissed":
                        await facade.sessions.increment_metrics(
                            rt.tenant_ctx,
                            rt.session_id,
                            drafts_approved=1,
                        )
            except DatabaseError as exc:
                logger.warning("Failed to persist review action for %s: %s", safe_comment_id, exc)

        return {"reviewed": True, "comment_id": safe_comment_id, "action": action}

    @router.get("/api/plugin/summary")
    async def summarize_comments() -> dict[str, object]:
        facade = rt.facade
        source_comments: list[ClassifiedLiveComment] = list(rt.recent_comments)
        storage_mode = "in_memory"
        if facade is not None:
            try:
                source_comments = await rt.load_comments_from_repository(
                    facade, limit=MAX_STORED_COMMENTS
                )
                storage_mode = "mongodb"
            except DatabaseError as exc:
                logger.warning("Repository summary read failed, using in-memory fallback: %s", exc)

        intent_counts = Counter(comment.intent for comment in source_comments)
        lead_counts = Counter(comment.lead_label for comment in source_comments)
        return {
            "storage_mode": storage_mode,
            "comment_count": len(source_comments),
            "moderated_comment_count": sum(
                comment.moderation_status == "blocked" for comment in source_comments
            ),
            "needs_human_review_count": sum(
                comment.needs_human_review for comment in source_comments
            ),
            "hot_lead_count": lead_counts.get("hot", 0),
            "lead_counts": dict(sorted(lead_counts.items())),
            "intent_counts": dict(sorted(intent_counts.items())),
        }

    return router
