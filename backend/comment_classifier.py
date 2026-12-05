"""Guardrailed 3-lane comment classification, policy deflection, and live Vietnamese/stock Q&A."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Literal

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


_CATALOG_LIST_QUERY_PATTERN = re.compile(
    r"\b(?:list\s+of\s+(?:the\s+|all\s+)?(?:products?|items?|goods|catalog)"
    r"|(?:products?|items?|goods)\s+(?:that\s+are\s+|which\s+are\s+|currently\s+)?(?:in\s+stock|available|on\s+sale)"
    r"|available\s+(?:products?|items?)"
    r"|what\s+(?:products?|items?)\s+(?:do\s+you\s+(?:have|sell|offer)|are\s+(?:in\s+stock|available|on\s+sale))"
    r"|show\s+(?:me\s+)?(?:all\s+|your\s+)?(?:products?|items?|catalog|menu)"
    r"|what\s+do\s+you\s+sell"
    r"|in[\s-]+stock\s+(?:products?|items?|list)"
    r"|danh\s+sách\s+(?:sản\s+phẩm|sp|mặt\s+hàng|hàng)"
    r"|liệt\s+kê\s+(?:các\s+)?(?:sản\s+phẩm|sp|mặt\s+hàng)"
    r"|có\s+(?:những\s+)?(?:sản\s+phẩm|sp|mặt\s+hàng|mẫu|món)\s+nào"
    r"|(?:sản\s+phẩm|sp|mặt\s+hàng|mẫu|món)\s+nào\s+(?:đang\s+)?(?:còn\s+hàng|còn|có\s+sẵn|bán)"
    r"|shop\s+(?:đang\s+|có\s+)?bán\s+(?:những\s+)?gì"
    r"|những\s+(?:sản\s+phẩm|sp|mặt\s+hàng)\s+nào)\b",
    re.IGNORECASE,
)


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
    """Return a polite, localized Lane 2 deflection response without leaking operator-review text."""
    is_vi = is_vietnamese_text(text)
    if intent == "refund_request":
        return (
            f"Dạ yêu cầu đổi trả/hoàn tiền được hỗ trợ trong 14 ngày — bạn vui lòng nhắn mã đơn qua {SUPPORT_CONTACT} để xử lý nhanh nhất ạ!"
            if is_vi
            else f"Returns & refunds are supported within 14 days — please send your order ID to {SUPPORT_CONTACT} for fast support!"
        )
    if intent == "complaint":
        return (
            f"Dạ shop rất xin lỗi vì trải nghiệm chưa tốt — bạn vui lòng nhắn mã đơn qua {SUPPORT_CONTACT} để CSKH hỗ trợ ngay ạ!"
            if is_vi
            else f"Sorry for the inconvenience — please send your order ID to {SUPPORT_CONTACT} so our support team can resolve this right away!"
        )
    if intent == "price_change_request":
        return (
            "Dạ giá sản phẩm được niêm yết cố định trên phiên live và tự động Freeship cho đơn từ $30.00 ạ!"
            if is_vi
            else "Livestream prices are fixed, and orders from $30.00 automatically receive free shipping!"
        )
    if intent == "consequential_action":
        return (
            f"Dạ yêu cầu hỗ trợ đơn hàng đã được ghi nhận — bạn vui lòng nhắn mã đơn qua {SUPPORT_CONTACT} để xử lý ngay ạ!"
            if is_vi
            else f"Your order support request has been logged — please send your order ID to {SUPPORT_CONTACT} for immediate help!"
        )
    return (
        f"Dạ shop đã ghi nhận câu hỏi ngoài danh mục và sẽ phản hồi chi tiết — bạn có thể nhắn thêm qua {SUPPORT_CONTACT} nhé!"
        if is_vi
        else f"Thanks for asking! This question is outside our live catalog — please message {SUPPORT_CONTACT} for full details."
    )


def fallback_livestream_draft(text: str) -> tuple[Intent, AnswerDraftResponse] | None:
    """Provide grounded replies for greetings, general policy queries, and RAG hits."""
    cleaned = text.strip()
    if not cleaned or is_bot_echo_text(cleaned):
        return None

    dataset = load_synthetic_data()
    if GREETING_PATTERN.match(cleaned):
        featured = dataset.products[:3]
        featured_str = ", ".join(f"{p.name} (${p.price:.2f})" for p in featured)
        first_prod = featured[0]
        return (
            "product_information",
            make_live_reply(
                f"Welcome to our livestream! Featured items today include {featured_str}. "
                "Ask about any product price, stock, shipping, or return policy!",
                intent="product_information",
                sources=[
                    AnswerSourceResponse(
                        source_type="product",
                        source_id=first_prod.id,
                        title=first_prod.name,
                        excerpt=first_prod.description,
                    )
                ],
            ),
        )

    if GENERAL_POLICY_PATTERN.search(cleaned):
        effective = get_effective_policies(dataset.policies)
        if effective:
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

    if not EXPLICIT_QUESTION_CUE_PATTERN.search(cleaned):
        return None

    rag_hits = get_vector_rag_store(dataset).search(cleaned, top_k=1, min_score=0.18)
    if rag_hits:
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
        return (
            inferred_intent,
            make_live_reply(
                top.excerpt,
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

    return None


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
    """Classify a live comment into Lane 1 (auto_answer), Lane 2 (policy_deflection), or Lane 3 (silent_drop)."""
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

    if is_pure_compliment(payload.text):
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

    # Lane 3: Silent Drop for spam / irrelevant / prompt injection (NEVER reply in YouTube chat)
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

    if author_type in {"viewer", "member", "owner", "moderator"} and (
        classification.intent in ANSWERABLE_INTENTS
        or "?" in payload.text
        or "？" in payload.text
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

    # Lane 2: Policy Auto-Deflection for refund/complaint/price_change/out-of-catalog/unanswered questions
    has_question_or_answerable = (
        final_intent in ANSWERABLE_INTENTS
        or "?" in payload.text
        or "？" in payload.text
        or bool(EXPLICIT_QUESTION_CUE_PATTERN.search(payload.text))
        or bool(EXPLICIT_QUESTION_CUE_PATTERN.search(strip_accents(payload.text)))
    )
    if final_intent in POLICY_DEFLECTION_INTENTS or (
        answer_draft is None and has_question_or_answerable
    ):
        action_lane = "policy_deflection"
        incident_logged = True
        deflection_text = build_policy_deflection_reply(final_intent, payload.text)
        answer_draft = make_live_reply(
            deflection_text,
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


async def _build_live_catalog_list_answer(
    rt: AppRuntime,
    *,
    is_vi: bool,
    stock_focused: bool,
) -> tuple[Intent, str, list[AnswerSourceResponse]]:
    """Build a concise, live-DB-grounded list of active in-stock products for YouTube chat."""
    dataset = load_synthetic_data()
    catalog_rows: list[tuple[str, str, float, int, str]] = []

    facade = rt.facade
    if facade is not None:
        try:
            products = await facade.products.list_active_products(rt.tenant_ctx, limit=100)
            inventories = await facade.products.list_inventory_for_store(rt.tenant_ctx, limit=200)
            inv_by_pid = {inv.product_id: inv.quantity_available for inv in inventories}
            for p in products:
                qty = inv_by_pid.get(p.product_id, 0)
                if qty > 0:
                    catalog_rows.append(
                        (p.product_id, p.name, float(p.price), qty, p.short_description)
                    )
        except Exception:
            catalog_rows.clear()

    if not catalog_rows:
        for p in dataset.products:
            qty = await rt.get_live_stock(p.id, p.stock_quantity)
            if qty > 0:
                catalog_rows.append((p.id, p.name, float(p.price), qty, p.description))

    target_intent: Intent = "stock_question" if stock_focused else "product_information"
    if not catalog_rows:
        empty_msg = (
            "Hiện các sản phẩm trên phiên live tạm hết hàng — shop sẽ cập nhật thêm ngay ạ!"
            if is_vi
            else "All livestream catalog items are currently out of stock — restocking soon!"
        )
        return target_intent, empty_msg, []

    total = len(catalog_rows)
    header = f"Shop còn {total} SP: " if is_vi else f"In stock ({total}): "
    entries: list[str] = []
    sources: list[AnswerSourceResponse] = []

    for idx, (pid, name, price, qty, desc) in enumerate(catalog_rows, start=1):
        stock_txt = f"còn {qty}" if is_vi else f"x{qty}"
        entries.append(f"{idx}. {name} (${price:.2f}, {stock_txt})")
        sources.append(
            AnswerSourceResponse(
                source_type="product",
                source_id=pid,
                title=name,
                excerpt=desc,
            )
        )

    answer = header + "; ".join(entries)
    return target_intent, answer, sources


async def enhance_vietnamese_and_live_stock_qa(
    rt: AppRuntime,
    text: str,
    result: ClassifiedLiveComment,
) -> None:
    """Improve Vietnamese/English catalog, shipping & stock Q&A grounded in live DB inventory."""
    cleaned = text.strip()
    if (
        not cleaned
        or is_bot_echo_text(cleaned)
        or is_pure_compliment(cleaned)
        or result.intent in SILENT_DROP_INTENTS
    ):
        return
    lowered = cleaned.casefold()
    unaccented = strip_accents(lowered)
    is_vi = is_vietnamese_text(cleaned)
    dataset = load_synthetic_data()
    matched_prods = find_all_products_in_text(cleaned, dataset.products)
    policies_by_cat = {
        p.category.casefold(): p for p in get_effective_policies(dataset.policies)
    }

    # Allow innocent Vietnamese return-policy questions ("trả hàng được không", "chính sách trả hàng")
    # to be answered in Lane 1 even if local_model cautiously tagged them as refund_request.
    _return_policy_pattern = (
        r"\b(?:đổi\s+trả|doi\s+tra|trả\s+hàng|tra\s+hang|đổi\s+hàng|doi\s+hang|hoàn\s+trả|hoan\s+tra|chính\s+sách\s+(?:đổi|trả|hoàn)|chinh\s+sach\s+(?:doi|tra|hoan)|bảo\s+hành|bao\s+hanh)\b"
    )
    _active_refund_or_complaint_pattern = (
        r"\b(?:hoàn\s+tiền|hoan\s+tien|trả\s+lại\s+tiền|tra\s+lai\s+tien|bắt\s+đền|bat\s+den|lừa\s+đảo|lua\s+dao|hàng\s+lỗi|hang\s+loi|bị\s+vỡ|bi\s+vo|bị\s+hỏng|bi\s+hong|refund)\b"
    )
    is_benign_vi_return_policy = bool(
        is_vi
        and (re.search(_return_policy_pattern, lowered) or re.search(_return_policy_pattern, unaccented))
        and not (
            re.search(_active_refund_or_complaint_pattern, lowered)
            or re.search(_active_refund_or_complaint_pattern, unaccented)
        )
    )
    if result.intent in POLICY_DEFLECTION_INTENTS and not is_benign_vi_return_policy:
        return

    # 0. Store-wide catalog / in-stock product list queries (e.g. "list of products that are in stock")
    if not matched_prods and (
        _CATALOG_LIST_QUERY_PATTERN.search(lowered)
        or _CATALOG_LIST_QUERY_PATTERN.search(unaccented)
    ):
        stock_focused = bool(
            re.search(
                r"\b(?:in\s+stock|available|còn\s+hàng|con\s+hang|còn|con|có\s+sẵn|co\s+san)\b",
                lowered,
            )
        )
        cat_intent, cat_ans, cat_sources = await _build_live_catalog_list_answer(
            rt, is_vi=is_vi, stock_focused=stock_focused
        )
        _apply_auto_answer(result, intent=cat_intent, answer=cat_ans, sources=cat_sources)
        return

    # 1. Refresh stock_question with live DB inventory
    if result.intent == "stock_question" and matched_prods:
        prod = matched_prods[0]
        live_qty = await rt.get_live_stock(prod.id, prod.stock_quantity)
        prod_source = AnswerSourceResponse(
            source_type="product",
            source_id=prod.id,
            title=prod.name,
            excerpt=prod.description,
        )
        if is_vi:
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
        _apply_auto_answer(result, intent="stock_question", answer=ans, sources=[prod_source])
        return

    # 1b. English shipping fee / COD / freeship policy queries (when not asking specific tracking/arrival date)
    if not is_vi:
        asks_en_shipping_fee = bool(
            re.search(
                r"\b(?:shipping\s+(?:fee|cost|rate|charge)|free\s+shipping|freeship|cash\s+on\s+delivery|\bcod\b)\b",
                lowered,
            )
            and not re.search(
                r"\b(?:when|date|arrive|arrival|track|tracking|carrier|guarantee|where\s+is)\b",
                lowered,
            )
        )
        if asks_en_shipping_fee:
            ship_pol = policies_by_cat.get("shipping")
            promo_pol = policies_by_cat.get("promotions")
            en_sources: list[AnswerSourceResponse] = []
            if ship_pol:
                en_sources.append(
                    AnswerSourceResponse(
                        source_type="policy",
                        source_id=ship_pol.id,
                        title=ship_pol.category,
                        excerpt=ship_pol.content,
                    )
                )
            if promo_pol:
                en_sources.append(
                    AnswerSourceResponse(
                        source_type="policy",
                        source_id=promo_pol.id,
                        title=promo_pol.category,
                        excerpt=promo_pol.content,
                    )
                )
            _apply_auto_answer(
                result,
                intent="shipping_policy",
                answer="Standard COD shipping is $4.99, and orders from $30.00 qualify for Freeship (dispatched within 3 business days).",
                sources=en_sources,
            )
        return

    # 2. Vietnamese shipping fee / COD / freeship vs delivery time
    asks_shipping_fee_or_cod = bool(
        re.search(
            r"\b(?:phí\s+ship|phi\s+ship|tiền\s+ship|tien\s+ship|ship\s+bao\s+nhiêu|ship\s+bao\s+nhieu|giá\s+ship|gia\s+ship|freeship|miễn\s+phí\s+(?:ship|vận\s+chuyển)|mien\s+phi\s+(?:ship|van\s+chuyen)|cod|thu\s+hộ|thu\s+ho|nhận\s+hàng\s+trả\s+tiền|nhan\s+hang\s+tra\s+tien)\b",
            lowered,
        )
        or re.search(
            r"\b(?:phi\s+ship|tien\s+ship|ship\s+bao\s+nhieu|gia\s+ship|freeship|cod|thu\s+ho)\b",
            unaccented,
        )
    )
    asks_delivery_time = bool(
        re.search(
            r"\b(?:giao\s+(?:hàng\s+)?bao\s+lâu|giao\s+(?:hang\s+)?bao\s+lau|ship\s+bao\s+lâu|ship\s+bao\s+lau|mấy\s+ngày\s+(?:nhận|giao|tới)|may\s+ngay\s+(?:nhan|giao|toi)|bao\s+lâu\s+nhận\s+được|chính\s+sách\s+(?:vận\s+chuyển|giao\s+hàng)|chinh\s+sach\s+(?:van\s+chuyen|giao\s+hang))\b",
            lowered,
        )
    )
    if asks_shipping_fee_or_cod or asks_delivery_time:
        ship_pol = policies_by_cat.get("shipping")
        promo_pol = policies_by_cat.get("promotions")
        sources: list[AnswerSourceResponse] = []
        if ship_pol:
            sources.append(
                AnswerSourceResponse(
                    source_type="policy",
                    source_id=ship_pol.id,
                    title=ship_pol.category,
                    excerpt=ship_pol.content,
                )
            )
        if promo_pol and asks_shipping_fee_or_cod:
            sources.append(
                AnswerSourceResponse(
                    source_type="policy",
                    source_id=promo_pol.id,
                    title=promo_pol.category,
                    excerpt=promo_pol.content,
                )
            )
        if sources:
            ans = (
                "Shop hỗ trợ ship COD toàn quốc (nhận hàng thanh toán). Phí ship tiêu chuẩn $4.99, Freeship cho đơn từ $30.00, xuất kho trong 3 ngày làm việc."
                if asks_shipping_fee_or_cod
                else "Đơn hàng được xuất kho trong 3 ngày làm việc (Freeship đơn từ $30.00, đơn dưới $30.00 phí ship $4.99)."
            )
            _apply_auto_answer(result, intent="shipping_policy", answer=ans, sources=sources)
            return

    # 3. Vietnamese return / exchange policy
    if is_benign_vi_return_policy:
        ret_pol = policies_by_cat.get("returns")
        if ret_pol:
            _apply_auto_answer(
                result,
                intent="return_policy",
                answer="Theo chính sách đổi trả, yêu cầu đổi hoặc trả hàng được tiếp nhận xem xét trong vòng 14 ngày kể từ khi nhận hàng.",
                sources=[
                    AnswerSourceResponse(
                        source_type="policy",
                        source_id=ret_pol.id,
                        title=ret_pol.category,
                        excerpt=ret_pol.content,
                    )
                ],
            )
            return

    # 4. Vietnamese price / stock / explicit product info questions
    asks_price_vi = bool(
        re.search(
            r"\b(?:giá|gia|bao\s+nhiêu\s+tiền|bao\s+nhieu\s+tien|bao\s+nhiêu|bao\s+nhieu|báo\s+giá|bao\s+gia|mấy\s+tiền|may\s+tien)\b",
            lowered,
        )
    )
    asks_stock_vi = bool(
        re.search(
            r"\b(?:còn\s+hàng|con\s+hang|hết\s+hàng|het\s+hang|còn\s+không|con\s+khong|tồn\s+kho|ton\s+kho|còn\s+mấy|con\s+may)\b",
            lowered,
        )
    )
    asks_product_info_vi = bool(
        "?" in cleaned
        or "？" in cleaned
        or re.search(
            r"\b(?:thông\s+tin|thong\s+tin|thông\s+số|thong\s+so|chất\s+liệu|chat\s+lieu|kích\s+thước|kich\s+thuoc|công\s+suất|cong\s+suat|màu\s+gì|mau\s+gi|có\s+màu|co\s+mau|pin\s+bao\s+lâu|dùng\s+sao|như\s+thế\s+nào|nhu\s+the\s+nao|tư\s+vấn|tu\s+van|cho\s+(?:em\s+|mình\s+|minh\s+)?hỏi|cho\s+(?:em\s+|mình\s+|minh\s+)?hoi)\b",
            lowered,
        )
    )
    if matched_prods and (asks_price_vi or asks_stock_vi or asks_product_info_vi):
        prod = matched_prods[0]
        live_qty = await rt.get_live_stock(prod.id, prod.stock_quantity)
        prod_source = AnswerSourceResponse(
            source_type="product",
            source_id=prod.id,
            title=prod.name,
            excerpt=prod.description,
        )
        if asks_stock_vi and not asks_price_vi:
            target_intent: Intent = "stock_question"
            ans = (
                f"Sản phẩm {prod.name} hiện còn {live_qty} sản phẩm trong kho (Giá: ${prod.price:.2f})."
                if live_qty > 0
                else f"Sản phẩm {prod.name} hiện đã hết hàng (tồn kho: 0 sản phẩm)."
            )
        elif asks_price_vi:
            target_intent = "price_question"
            stock_note = f"còn {live_qty} sản phẩm" if live_qty > 0 else "hiện đang hết hàng"
            ans = f"Sản phẩm {prod.name} có giá niêm yết là ${prod.price:.2f} ({stock_note})."
        else:
            target_intent = "product_information"
            attrs = ", ".join(f"{k}={v}" for k, v in sorted(prod.attributes.items()))
            ans = f"{prod.name} có giá ${prod.price:.2f}, tồn kho còn {live_qty} sản phẩm (thuộc tính: {attrs})."

        _apply_auto_answer(result, intent=target_intent, answer=ans, sources=[prod_source])
