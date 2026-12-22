"""Guardrailed 3-lane comment classification and extensible live Q&A handler pipeline."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import re
from typing import TYPE_CHECKING, Any, Literal

from ai.customer_qa import CustomerQuestionRequest, draft_customer_answer
from ai.customer_qa.safety import MAX_CUSTOMER_MESSAGE_LENGTH
from ai.customer_qa.schemas import Intent
from ai.data import get_effective_policies, load_synthetic_data
from ai.multi_agent import compute_lead_score
from ai.operations import CommentClassification, SimulatedComment, classify_comment
from ai.vector_rag import get_vector_rag_store
from backend.chat_safety import ContentModerator
from backend.local_model import LocalIntentModel
from backend.order_parser import (
    EXPLICIT_QUESTION_CUE_PATTERN,
    GENERAL_POLICY_PATTERN,
    GREETING_PATTERN,
    find_all_products_in_text,
    is_bot_echo_text,
    is_pure_compliment,
    is_vietnamese_text,
    strip_accents,
    to_safe_id,
)
from backend.schemas import (
    ANSWERABLE_INTENTS,
    LOCAL_MODEL_REVIEW_REASONS,
    POLICY_DEFLECTION_INTENTS,
    SILENT_DROP_INTENTS,
    SUPPORT_CONTACT,
    AnswerDraftResponse,
    AnswerSourceResponse,
    ClassifiedLiveComment,
    LiveCommentPayload,
)

if TYPE_CHECKING:
    from backend.runtime import AppRuntime

# Single source of truth for store policy numbers & bilingual deflection templates
STORE_POLICY = {
    "shipping_fee": 4.99,
    "freeship_threshold": 30.00,
    "dispatch_days": 3,
    "return_days": 14,
}

POLICY_DEFLECTION_TEMPLATES: dict[str, tuple[str, str]] = {
    "refund_request": (
        "Dạ yêu cầu đổi trả/hoàn tiền được hỗ trợ trong {return_days} ngày — bạn vui lòng nhắn mã đơn qua {contact} để xử lý nhanh nhất ạ!",
        "Returns & refunds are supported within {return_days} days — please send your order ID to {contact} for fast support!",
    ),
    "complaint": (
        "Dạ shop rất xin lỗi vì trải nghiệm chưa tốt — bạn vui lòng nhắn mã đơn qua {contact} để CSKH hỗ trợ ngay ạ!",
        "Sorry for the inconvenience — please send your order ID to {contact} so our support team can resolve this right away!",
    ),
    "price_change_request": (
        "Dạ giá sản phẩm được niêm yết cố định trên phiên live và tự động Freeship cho đơn từ ${freeship:.2f} ạ!",
        "Livestream prices are fixed, and orders from ${freeship:.2f} automatically receive free shipping!",
    ),
    "_default": (
        "Dạ hiện tại shop chưa có thông tin hoặc chưa kinh doanh sản phẩm này trên phiên live. Bạn có thể hỏi \"Shop có những sản phẩm nào?\" để xem danh mục đang bán nhé!",
        "Sorry, we don't have that product or information in our current livestream catalog. Ask \"What products do you sell?\" to see all available items!",
    ),
}

# Declarative bilingual Q&A matchers (extend by adding an entry + handler)
QA_PATTERNS: dict[str, re.Pattern[str]] = {
    "catalog_list": re.compile(
        r"\b(?:list\s+of\s+(?:the\s+|all\s+)?(?:products?|items?|goods|catalog)"
        r"|(?:products?|items?|goods)\s+(?:that\s+are\s+|which\s+are\s+|currently\s+)?(?:in\s+stock|available|on\s+sale)"
        r"|available\s+(?:products?|items?)"
        r"|what\s+(?:products?|items?)\s+(?:do\s+you\s+(?:have|sell|offer)|are\s+(?:in\s+stock|available|on\s+sale))"
        r"|(?:are\s+there\s+|do\s+you\s+have\s+)?(?:any\s+)?other\s+(?:products?|items?|goods|options)"
        r"|what\s+else\s+(?:do\s+you\s+(?:have|sell|offer)|is\s+(?:in\s+stock|available))"
        r"|show\s+(?:me\s+)?(?:all\s+|your\s+)?(?:products?|items?|catalog|menu)"
        r"|what\s+do\s+you\s+sell|in[\s-]+stock\s+(?:products?|items?|list)"
        r"|danh\s+sach\s+(?:san\s+pham|sp|mat\s+hang|hang)"
        r"|liet\s+ke\s+(?:cac\s+)?(?:san\s+pham|sp|mat\s+hang)"
        r"|(?:co|con)\s+(?:nhung\s+)?(?:san\s+pham|sp|mat\s+hang|mau|mon|hang)\s+(?:nao(?:\s+khac)?|khac)"
        r"|(?:san\s+pham|sp|mat\s+hang|mau|mon)\s+nao\s+(?:dang\s+)?(?:con\s+hang|con|co\s+san|ban)"
        r"|shop\s+(?:dang\s+|co\s+|con\s+)?ban\s+(?:nhung\s+)?gi"
        r"|nhung\s+(?:san\s+pham|sp|mat\s+hang)\s+nao)\b",
        re.IGNORECASE,
    ),
    "shipping_fee_or_cod": re.compile(
        r"\b(?:phi\s+ship|tien\s+ship|ship\s+bao\s+nhieu|gia\s+ship|freeship|free\s+shipping"
        r"|mien\s+phi\s+(?:ship|van\s+chuyen)|shipping\s+(?:fee|cost|rate|charge)"
        r"|cash\s+on\s+delivery|\bcod\b|thu\s+ho|nhan\s+hang\s+tra\s+tien)\b",
        re.IGNORECASE,
    ),
    "delivery_time_vi": re.compile(
        r"\b(?:giao\s+(?:hang\s+)?bao\s+lau|ship\s+bao\s+lau|may\s+ngay\s+(?:nhan|giao|toi)"
        r"|bao\s+lau\s+nhan\s+duoc|chinh\s+sach\s+(?:van\s+chuyen|giao\s+hang))\b",
        re.IGNORECASE,
    ),
    "en_tracking_or_date": re.compile(
        r"\b(?:when|date|arrive|arrival|track|tracking|carrier|guarantee|where\s+is)\b",
        re.IGNORECASE,
    ),
    "return_policy_vi": re.compile(
        r"\b(?:doi\s+tra|tra\s+hang|doi\s+hang|hoan\s+tra|chinh\s+sach\s+(?:doi|tra|hoan)|bao\s+hanh)\b",
        re.IGNORECASE,
    ),
    "active_refund_or_complaint": re.compile(
        r"\b(?:hoan\s+tien|tra\s+lai\s+tien|bat\s+den|lua\s+dao|hang\s+loi|bi\s+vo|bi\s+hong|refund)\b",
        re.IGNORECASE,
    ),
    "price_vi": re.compile(
        r"\b(?:gia|bao\s+nhieu\s+tien|bao\s+nhieu|bao\s+gia|may\s+tien)\b",
        re.IGNORECASE,
    ),
    "stock_vi": re.compile(
        r"\b(?:con\s+hang|het\s+hang|con\s+khong|ton\s+kho|con\s+may)\b",
        re.IGNORECASE,
    ),
    "product_info_vi": re.compile(
        r"\b(?:thong\s+tin|thong\s+so|chat\s+lieu|kich\s+thuoc|cong\s+suat|mau\s+gi|co\s+mau"
        r"|pin\s+bao\s+lau|dung\s+sao|nhu\s+the\s+nao|tu\s+van|cho\s+(?:em\s+|minh\s+)?hoi)\b",
        re.IGNORECASE,
    ),
    "product_info_en": re.compile(
        r"\b(?:information|info|details?|specs?|specifications?|features?|describe|description"
        r"|tell\s+me\s+(?:more\s+)?about|overview\s+of)\b",
        re.IGNORECASE,
    ),
}


@dataclass(slots=True)
class LiveQAContext:
    """Shared context passed through the ordered live Q&A handler pipeline."""

    rt: AppRuntime
    raw_text: str
    lowered: str
    unaccented: str
    is_vi: bool
    matched_products: list[Any]
    policies_by_cat: dict[str, Any]
    result: ClassifiedLiveComment


LiveQAHandler = Callable[[LiveQAContext], Awaitable[bool]]


def make_live_reply(
    answer: str,
    *,
    intent: Intent,
    sources: list[AnswerSourceResponse] | None = None,
    reason: str | None = None,
) -> AnswerDraftResponse:
    """Create a standardized auto-ready reply payload for live chat."""
    return AnswerDraftResponse(
        answer=answer,
        intent=intent,
        sources=sources or [],
        status="answered",
        needs_human_review=False,
        reason=reason,
        is_draft=True,
    )


def clean_live_answer_text(raw: str) -> str:
    cleaned = re.sub(
        r"^(?:Draft|Bản nháp)\s*(?:\([^)]*\))?\s*:\s*",
        "",
        str(raw or "").strip(),
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s*This is a fictional demo price\.?", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*This is not live inventory\.?", "", cleaned, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", cleaned).strip()


def build_policy_deflection_reply(intent: Intent, text: str) -> str:
    """Return a polite, localized Lane 2 deflection response from the template table."""
    is_vi = is_vietnamese_text(text)
    vi_tpl, en_tpl = POLICY_DEFLECTION_TEMPLATES.get(
        intent, POLICY_DEFLECTION_TEMPLATES["_default"]
    )
    template = vi_tpl if is_vi else en_tpl
    return template.format(
        contact=SUPPORT_CONTACT,
        return_days=STORE_POLICY["return_days"],
        freeship=STORE_POLICY["freeship_threshold"],
    )


def _has_question_intent(text: str) -> bool:
    """True only when the viewer is genuinely asking a question (never casual chatter/greetings)."""
    if "?" in text or "？" in text:
        return True
    unacc = strip_accents(text.casefold())
    return bool(
        EXPLICIT_QUESTION_CUE_PATTERN.search(text)
        or EXPLICIT_QUESTION_CUE_PATTERN.search(unacc)
        or GENERAL_POLICY_PATTERN.search(text)
        or GENERAL_POLICY_PATTERN.search(unacc)
        or QA_PATTERNS["catalog_list"].search(unacc)
    )


def fallback_livestream_draft(text: str) -> tuple[Intent, AnswerDraftResponse] | None:
    """Provide grounded replies for explicit policy queries and RAG hits (never pure greetings)."""
    cleaned = text.strip()
    if not cleaned or is_bot_echo_text(cleaned) or GREETING_PATTERN.match(cleaned):
        return None

    dataset = load_synthetic_data()
    is_vi = is_vietnamese_text(cleaned)
    if GENERAL_POLICY_PATTERN.search(cleaned):
        effective = get_effective_policies(dataset.policies)
        if effective:
            if is_vi:
                summaries = (
                    f"Chính sách shop: Giao hàng COD toàn quốc (phí ship ${STORE_POLICY['shipping_fee']:.2f}, "
                    f"Freeship đơn từ ${STORE_POLICY['freeship_threshold']:.2f}, xuất kho trong {STORE_POLICY['dispatch_days']} ngày làm việc) "
                    f"và hỗ trợ đổi trả trong vòng {STORE_POLICY['return_days']} ngày kể từ khi nhận hàng."
                )
            else:
                summaries = " ".join(p.content for p in effective[:2])
            return (
                "shipping_policy",
                make_live_reply(
                    summaries,
                    intent="shipping_policy",
                    sources=[
                        AnswerSourceResponse(
                            source_type="policy",
                            source_id=p.id,
                            title=p.category,
                            excerpt=p.content,
                        )
                        for p in effective[:2]
                    ],
                ),
            )

    if not _has_question_intent(cleaned):
        return None

    rag_hits = get_vector_rag_store(dataset).search(cleaned, top_k=1, min_score=0.18)
    if not rag_hits:
        return None

    top = rag_hits[0]
    inferred_intent: Intent = (
        "shipping_policy"
        if top.source_type == "policy" and "ship" in top.title.casefold()
        else (
            "return_policy"
            if top.source_type == "policy" and "return" in top.title.casefold()
            else "product_information"
        )
    )
    if is_vi:
        if inferred_intent == "shipping_policy":
            reply_body = (
                f"Shop hỗ trợ giao COD toàn quốc: phí ship ${STORE_POLICY['shipping_fee']:.2f}, "
                f"Freeship đơn từ ${STORE_POLICY['freeship_threshold']:.2f}, xuất kho trong {STORE_POLICY['dispatch_days']} ngày làm việc."
            )
        elif inferred_intent == "return_policy":
            reply_body = (
                f"Shop hỗ trợ xem xét đổi/trả hàng trong vòng {STORE_POLICY['return_days']} ngày kể từ khi nhận hàng."
            )
        else:
            from backend.ollama_provider import generate_answer_with_ollama

            ollama_vi = generate_answer_with_ollama(
                cleaned,
                evidence=(f"[{top.source_type}:{top.source_id}] {top.title}: {top.excerpt}",),
            )
            reply_body = ollama_vi or f"Thông tin {top.title}: {top.excerpt}"
    else:
        reply_body = top.excerpt
    return (
        inferred_intent,
        make_live_reply(
            reply_body,
            intent=inferred_intent,
            sources=[
                AnswerSourceResponse(
                    source_type=top.source_type,
                    source_id=top.source_id,
                    title=top.title,
                    excerpt=top.excerpt,
                )
            ],
        ),
    )


def _build_silent_drop_comment(
    payload: LiveCommentPayload,
    safe_comment_id: str,
    *,
    intent: Intent = "unknown",
    intent_source: Literal["rules", "local_model"] = "rules",
    intent_confidence: float | None = None,
    lead_score: int = 0,
    lead_label: Literal["hot", "warm", "cold"] = "cold",
    reason: str | None = None,
    moderation_status: Literal["allowed", "blocked"] = "allowed",
    moderation_reason: str | None = None,
) -> ClassifiedLiveComment:
    return ClassifiedLiveComment(
        comment_id=safe_comment_id,
        sender=payload.sender,
        text=payload.text,
        author_type=payload.author_type,
        timestamp=payload.timestamp,
        intent=intent,
        intent_source=intent_source,
        intent_confidence=intent_confidence,
        lead_score=lead_score,
        lead_label=lead_label,
        action_lane="silent_drop",
        incident_logged=False,
        is_paid_message=payload.is_paid_message,
        needs_human_review=False,
        reason=reason,
        moderation_status=moderation_status,
        moderation_reason=moderation_reason,
        answer_draft=None,
    )


def process_comment(
    payload: LiveCommentPayload,
    *,
    session_id: str,
    intent_model: LocalIntentModel,
    moderator: ContentModerator,
) -> ClassifiedLiveComment:
    """Classify a live comment into Lane 1 (auto_answer), Lane 2 (policy_deflection), or Lane 3 (silent_drop).

    Strictly skips replying (silent_drop) to non-questions, pure greetings, compliments, echoes, and spam.
    """
    safe_comment_id = to_safe_id(payload.comment_id)
    author_type = payload.author_type.casefold()

    if is_bot_echo_text(payload.text) or author_type in {"owner", "moderator"}:
        return _build_silent_drop_comment(payload, safe_comment_id)

    moderation = moderator.inspect(payload.text)
    if not moderation.allowed:
        return _build_silent_drop_comment(
            payload,
            safe_comment_id,
            intent="spam_or_irrelevant",
            reason="Comment silently dropped by chat moderation.",
            moderation_status="blocked",
            moderation_reason=moderation.reason,
        )

    if is_pure_compliment(payload.text) or GREETING_PATTERN.match(payload.text.strip()):
        return _build_silent_drop_comment(payload, safe_comment_id)

    classification = classify_comment(
        SimulatedComment(comment_id=safe_comment_id, text=payload.text)
    )
    intent_source: Literal["rules", "local_model"] = "rules"
    intent_confidence = None
    if classification.intent == "unknown" and len(payload.text) <= MAX_CUSTOMER_MESSAGE_LENGTH:
        prediction = intent_model.predict(payload.text)
        intent_confidence = prediction.confidence
        if prediction.intent != "unknown":
            intent_source = "local_model"
            review_reason = LOCAL_MODEL_REVIEW_REASONS.get(prediction.intent)
            classification = CommentClassification(
                comment_id=safe_comment_id,
                intent=prediction.intent,
                needs_human_review=review_reason is not None,
                reason=review_reason,
            )

    answer_draft: AnswerDraftResponse | None = None
    final_intent = classification.intent
    reason = classification.reason

    if final_intent in SILENT_DROP_INTENTS:
        lead_score, lead_label = compute_lead_score(payload.text, final_intent)
        return _build_silent_drop_comment(
            payload,
            safe_comment_id,
            intent=final_intent,
            intent_source=intent_source,
            intent_confidence=intent_confidence,
            lead_score=lead_score,
            lead_label=lead_label,
            reason=reason or "Silently dropped by guardrail filter.",
        )

    is_question = _has_question_intent(payload.text)
    if author_type in {"viewer", "member", "owner", "moderator"} and (
        classification.intent in ANSWERABLE_INTENTS or is_question
    ):
        draft = draft_customer_answer(
            CustomerQuestionRequest(
                session_id=session_id,
                comment_id=safe_comment_id,
                text=payload.text,
            ),
            intent_override=(
                classification.intent if intent_source == "local_model" else None
            ),
        )
        if final_intent == "unknown" and draft.intent != "unknown":
            final_intent = draft.intent
        if final_intent in SILENT_DROP_INTENTS:
            lead_score, lead_label = compute_lead_score(payload.text, final_intent)
            return _build_silent_drop_comment(
                payload,
                safe_comment_id,
                intent=final_intent,
                intent_source=intent_source,
                intent_confidence=intent_confidence,
                lead_score=lead_score,
                lead_label=lead_label,
                reason=draft.reason or "Silently dropped by guardrail filter.",
            )

        if draft.status == "answered" and not draft.needs_human_review:
            answer_draft = make_live_reply(
                clean_live_answer_text(draft.answer),
                intent=draft.intent,
                sources=[
                    AnswerSourceResponse(
                        source_type=source.source_type,
                        source_id=source.source_id,
                        title=source.title,
                        excerpt=source.excerpt,
                    )
                    for source in draft.sources
                ],
            )
            reason = None
        elif draft.status != "answered" or draft.needs_human_review:
            reason = draft.reason or reason

    if (
        answer_draft is None
        and final_intent == "unknown"
        and is_question
        and len(payload.text) <= MAX_CUSTOMER_MESSAGE_LENGTH
    ):
        fallback = fallback_livestream_draft(payload.text)
        if fallback is not None:
            final_intent, fb_draft = fallback
            answer_draft = make_live_reply(
                clean_live_answer_text(fb_draft.answer),
                intent=fb_draft.intent,
                sources=fb_draft.sources,
            )
            reason = None

    action_lane: Literal["auto_answer", "policy_deflection", "silent_drop"] = "auto_answer"
    incident_logged = False

    if final_intent == "consequential_action" and answer_draft is None:
        action_lane = "silent_drop"
    elif final_intent in POLICY_DEFLECTION_INTENTS or (
        answer_draft is None and (final_intent in ANSWERABLE_INTENTS or is_question)
    ):
        action_lane = "policy_deflection"
        incident_logged = True
        answer_draft = make_live_reply(
            build_policy_deflection_reply(final_intent, payload.text),
            intent=final_intent,
            reason=reason or LOCAL_MODEL_REVIEW_REASONS.get(final_intent),
        )
    elif answer_draft is None:
        action_lane = "silent_drop"

    lead_score, lead_label = compute_lead_score(payload.text, final_intent)

    return ClassifiedLiveComment(
        comment_id=safe_comment_id,
        sender=payload.sender,
        text=payload.text,
        author_type=payload.author_type,
        timestamp=payload.timestamp,
        intent=final_intent,
        intent_source=intent_source,
        intent_confidence=intent_confidence,
        lead_score=lead_score,
        lead_label=lead_label,
        action_lane=action_lane,
        incident_logged=incident_logged,
        is_paid_message=payload.is_paid_message,
        needs_human_review=False,
        reason=reason,
        moderation_status="allowed",
        answer_draft=answer_draft,
    )


def _apply_auto_answer(
    result: ClassifiedLiveComment,
    *,
    intent: Intent,
    answer: str,
    sources: list[AnswerSourceResponse],
) -> None:
    result.intent = intent
    result.action_lane = "auto_answer"
    result.incident_logged = False
    result.needs_human_review = False
    result.reason = None
    result.answer_draft = make_live_reply(answer, intent=intent, sources=sources)


def _policy_sources(policies_by_cat: dict[str, Any], *categories: str) -> list[AnswerSourceResponse]:
    sources: list[AnswerSourceResponse] = []
    for cat in categories:
        pol = policies_by_cat.get(cat)
        if pol is not None:
            sources.append(
                AnswerSourceResponse(
                    source_type="policy",
                    source_id=pol.id,
                    title=pol.category,
                    excerpt=pol.content,
                )
            )
    return sources


async def _handle_catalog_list_qa(ctx: LiveQAContext) -> bool:
    if not QA_PATTERNS["catalog_list"].search(ctx.unaccented):
        return False
    asking_other_items = bool(
        re.search(
            r"\b(?:other|else|besides|apart\s+from|ngoai|khac)\b",
            ctx.unaccented,
            re.IGNORECASE,
        )
    )
    if ctx.matched_products and not asking_other_items:
        return False
    excluded_ids = {p.id for p in ctx.matched_products} if asking_other_items else set()

    dataset = load_synthetic_data()
    catalog_rows: list[tuple[str, str, float, int, str]] = []
    if ctx.rt.facade is not None:
        try:
            products = await ctx.rt.facade.products.list_active_products(ctx.rt.tenant_ctx, limit=100)
            inventories = await ctx.rt.facade.products.list_inventory_for_store(ctx.rt.tenant_ctx, limit=200)
            inv_by_pid = {inv.product_id: inv.quantity_available for inv in inventories}
            for p in products:
                if p.product_id in excluded_ids:
                    continue
                qty = inv_by_pid.get(p.product_id, 0)
                if qty > 0:
                    catalog_rows.append((p.product_id, p.name, float(p.price), qty, p.short_description))
        except Exception:
            catalog_rows.clear()

    if not catalog_rows:
        for p in dataset.products:
            if p.id in excluded_ids:
                continue
            qty = await ctx.rt.get_live_stock(p.id, p.stock_quantity)
            if qty > 0:
                catalog_rows.append((p.id, p.name, float(p.price), qty, p.description))

    stock_focused = bool(re.search(r"\b(?:in\s+stock|available|con\s+hang|con|co\s+san)\b", ctx.unaccented))
    target_intent: Intent = "stock_question" if stock_focused else "product_information"
    if not catalog_rows:
        empty_msg = (
            "Hiện các sản phẩm trên phiên live tạm hết hàng — shop sẽ cập nhật thêm ngay ạ!"
            if ctx.is_vi
            else "All livestream catalog items are currently out of stock — restocking soon!"
        )
        _apply_auto_answer(ctx.result, intent=target_intent, answer=empty_msg, sources=[])
        return True

    header = f"Shop còn {len(catalog_rows)} SP: " if ctx.is_vi else f"In stock ({len(catalog_rows)}): "
    entries: list[str] = []
    sources: list[AnswerSourceResponse] = []
    for idx, (pid, name, price, qty, desc) in enumerate(catalog_rows, start=1):
        stock_txt = f"còn {qty}" if ctx.is_vi else f"x{qty}"
        entries.append(f"{idx}. {name} (${price:.2f}, {stock_txt})")
        sources.append(AnswerSourceResponse(source_type="product", source_id=pid, title=name, excerpt=desc))

    _apply_auto_answer(ctx.result, intent=target_intent, answer=header + "; ".join(entries), sources=sources)
    return True


async def _handle_product_live_qa(ctx: LiveQAContext) -> bool:
    if not ctx.matched_products:
        return False

    prod = ctx.matched_products[0]
    asks_stock = ctx.result.intent == "stock_question" or (
        ctx.is_vi and bool(QA_PATTERNS["stock_vi"].search(ctx.unaccented))
    )
    asks_price = ctx.is_vi and bool(QA_PATTERNS["price_vi"].search(ctx.unaccented))
    asks_info = (
        ctx.is_vi
        and (
            "?" in ctx.raw_text
            or "？" in ctx.raw_text
            or bool(QA_PATTERNS["product_info_vi"].search(ctx.unaccented))
            or bool(QA_PATTERNS["product_info_en"].search(ctx.unaccented))
        )
    ) or (
        (not ctx.is_vi) and bool(QA_PATTERNS["product_info_en"].search(ctx.unaccented))
    )
    if not (asks_stock or asks_price or asks_info):
        return False

    live_qty = await ctx.rt.get_live_stock(prod.id, prod.stock_quantity)
    source = AnswerSourceResponse(
        source_type="product",
        source_id=prod.id,
        title=prod.name,
        excerpt=prod.description,
    )
    if asks_stock and not asks_price:
        target_intent: Intent = "stock_question"
        if ctx.is_vi:
            ans = (
                f"Sản phẩm {prod.name} hiện còn {live_qty} sản phẩm trong kho (Giá: ${prod.price:.2f})."
                if live_qty > 0
                else f"Sản phẩm {prod.name} hiện đã hết hàng (tồn kho: 0 sản phẩm)."
            )
        else:
            ans = (
                f"{prod.name} currently has {live_qty} units in stock (Price: ${prod.price:.2f})."
                if live_qty > 0
                else f"{prod.name} is currently out of stock (0 units available)."
            )
    elif asks_price:
        target_intent = "price_question"
        stock_note = f"còn {live_qty} sản phẩm" if live_qty > 0 else "hiện đang hết hàng"
        ans = f"Sản phẩm {prod.name} có giá niêm yết là ${prod.price:.2f} ({stock_note})."
    else:
        target_intent = "product_information"
        attrs = ", ".join(f"{k}={v}" for k, v in sorted(prod.attributes.items()))
        if ctx.is_vi:
            ans = f"{prod.name} có giá ${prod.price:.2f}, tồn kho còn {live_qty} sản phẩm (thuộc tính: {attrs})."
        else:
            stock_txt = f"{live_qty} in stock" if live_qty > 0 else "out of stock"
            ans = f"{prod.name}: {prod.description} Price: ${prod.price:.2f}, {stock_txt} ({attrs})."

    _apply_auto_answer(ctx.result, intent=target_intent, answer=ans, sources=[source])
    return True


async def _handle_shipping_policy_qa(ctx: LiveQAContext) -> bool:
    asks_fee_or_cod = bool(QA_PATTERNS["shipping_fee_or_cod"].search(ctx.unaccented))
    asks_delivery_vi = ctx.is_vi and bool(QA_PATTERNS["delivery_time_vi"].search(ctx.unaccented))
    if not ctx.is_vi and QA_PATTERNS["en_tracking_or_date"].search(ctx.unaccented):
        return False
    if not (asks_fee_or_cod or asks_delivery_vi):
        return False

    sources = _policy_sources(ctx.policies_by_cat, "shipping", *(["promotions"] if asks_fee_or_cod else []))
    if not sources:
        return False

    fee = STORE_POLICY["shipping_fee"]
    free = STORE_POLICY["freeship_threshold"]
    days = STORE_POLICY["dispatch_days"]
    if ctx.is_vi:
        ans = (
            f"Shop hỗ trợ ship COD toàn quốc (nhận hàng thanh toán). Phí ship tiêu chuẩn ${fee:.2f}, Freeship cho đơn từ ${free:.2f}, xuất kho trong {days} ngày làm việc."
            if asks_fee_or_cod
            else f"Đơn hàng được xuất kho trong {days} ngày làm việc (Freeship đơn từ ${free:.2f}, đơn dưới ${free:.2f} phí ship ${fee:.2f})."
        )
    else:
        ans = f"Standard COD shipping is ${fee:.2f}, and orders from ${free:.2f} qualify for Freeship (dispatched within {days} business days)."

    _apply_auto_answer(ctx.result, intent="shipping_policy", answer=ans, sources=sources)
    return True


async def _handle_return_policy_qa(ctx: LiveQAContext) -> bool:
    if not ctx.is_vi or not QA_PATTERNS["return_policy_vi"].search(ctx.unaccented):
        return False
    if QA_PATTERNS["active_refund_or_complaint"].search(ctx.unaccented):
        return False

    sources = _policy_sources(ctx.policies_by_cat, "returns")
    if not sources:
        return False

    days = STORE_POLICY["return_days"]
    _apply_auto_answer(
        ctx.result,
        intent="return_policy",
        answer=f"Theo chính sách đổi trả, yêu cầu đổi hoặc trả hàng được tiếp nhận xem xét trong vòng {days} ngày kể từ khi nhận hàng.",
        sources=sources,
    )
    return True


_UNAVAILABLE_PRODUCT_QUERY_PATTERN = re.compile(
    r"\b(?:do\s+you\s+(?:have|sell|carry|stock)|got\s+any|how\s+much|price|cost|in\s+stock|available"
    r"|information|info|details?|specs?|features?|tell\s+me\s+(?:more\s+)?about"
    r"|want\s+to\s+(?:buy|order)|would\s+like\s+to\s+(?:buy|order)|sell\s+me|can\s+i\s+(?:buy|order|get)"
    r"|i\s+(?:want|need)\s+(?:a|an|one|\d+)|looking\s+for"
    r"|co\s+ban|co\s+hang|con\s+hang|gia\s+bao\s+nhieu|bao\s+nhieu\s+tien|thong\s+tin|tu\s+van"
    r"|muon\s+mua|can\s+mua|dat\s+mua|chot\s+don|ban\s+(?:cho|minh|em|toi)"
    r"|cho\s+(?:minh|em|anh|chi|toi)\s+(?:mua|lay|dat|xem|xin))\b",
    re.IGNORECASE,
)


async def _handle_unavailable_product_qa(ctx: LiveQAContext) -> bool:
    """Politely inform the viewer when they ask about or try to buy a product not in our catalog."""
    if ctx.matched_products:
        return False
    if ctx.result.action_lane == "auto_answer" and ctx.result.answer_draft is not None:
        return False
    if re.search(
        r"\b(?:ord[-_]|doi\s+dia\s+chi|dia\s+chi|address|sđt|sdt|phone|da\s+mua|already\s+bought"
        r"|change\s+(?:the\s+|my\s+)?address|update\s+(?:the\s+|my\s+)?address)\b",
        ctx.unaccented,
        re.IGNORECASE,
    ):
        return False
    if not _UNAVAILABLE_PRODUCT_QUERY_PATTERN.search(ctx.unaccented):
        return False
    if len(ctx.unaccented.split()) < 3:
        return False

    is_vi_reply = ctx.is_vi or bool(
        re.search(
            r"\b(?:co\s+ban|co\s+hang|con\s+hang|gia\s+bao\s+nhieu|bao\s+nhieu|thong\s+tin|tu\s+van|muon\s+mua|dat\s+mua|chot\s+don|khong)\b",
            ctx.unaccented,
        )
    )
    ans = (
        "Dạ hiện tại shop chưa có thông tin hoặc chưa kinh doanh sản phẩm này trên phiên live. Bạn có thể hỏi \"Shop có những sản phẩm nào?\" để xem danh mục đang bán nhé!"
        if is_vi_reply
        else "Sorry, we don't have that product or information in our current livestream catalog. Ask \"What products do you sell?\" to see all available items!"
    )
    _apply_auto_answer(ctx.result, intent="product_information", answer=ans, sources=[])
    return True


# Ordered extensible live Q&A pipeline — add new Q&A capabilities here
_LIVE_QA_HANDLERS: tuple[LiveQAHandler, ...] = (
    _handle_catalog_list_qa,
    _handle_shipping_policy_qa,
    _handle_return_policy_qa,
    _handle_product_live_qa,
    _handle_unavailable_product_qa,
)


async def enhance_vietnamese_and_live_stock_qa(
    rt: AppRuntime,
    text: str,
    result: ClassifiedLiveComment,
) -> None:
    """Run the ordered live Q&A pipeline grounded in real DB inventory and store policies."""
    cleaned = text.strip()
    if (
        not cleaned
        or is_bot_echo_text(cleaned)
        or is_pure_compliment(cleaned)
        or GREETING_PATTERN.match(cleaned)
        or result.intent in SILENT_DROP_INTENTS
    ):
        return

    lowered = cleaned.casefold()
    unaccented = strip_accents(lowered)
    is_vi = is_vietnamese_text(cleaned)

    # Do not override real policy deflections (refund/complaint/discount), except benign VI return-policy queries
    is_benign_vi_return = bool(
        is_vi
        and QA_PATTERNS["return_policy_vi"].search(unaccented)
        and not QA_PATTERNS["active_refund_or_complaint"].search(unaccented)
    )
    if result.intent in POLICY_DEFLECTION_INTENTS and not is_benign_vi_return:
        return

    dataset = load_synthetic_data()
    ctx = LiveQAContext(
        rt=rt,
        raw_text=cleaned,
        lowered=lowered,
        unaccented=unaccented,
        is_vi=is_vi,
        matched_products=find_all_products_in_text(cleaned, dataset.products),
        policies_by_cat={p.category.casefold(): p for p in get_effective_policies(dataset.policies)},
        result=result,
    )
    for handler in _LIVE_QA_HANDLERS:
        if await handler(ctx):
            return
