"""Pydantic request/response schemas and shared constants for the Livestream AI API."""

from __future__ import annotations

import os
import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ai.customer_qa.schemas import AnswerStatus, Intent, SourceType
from backend.database.models import OrderStatus, PaymentStatus

MAX_STORED_COMMENTS = 1000
MAX_COMMENT_LENGTH = 16_384
SUPPORT_CONTACT = os.getenv("SUPPORT_HOTLINE_ZALO", "Hotline/Zalo 0900-888-999").strip()
ORDER_PENDING_EXPIRY_MINUTES = max(
    1, int(os.getenv("ORDER_PENDING_EXPIRY_MINUTES", "20"))
)
ORDER_MERGE_WINDOW_HOURS = max(
    0.5, float(os.getenv("ORDER_MERGE_WINDOW_HOURS", "4"))
)

POLICY_DEFLECTION_INTENTS = frozenset(
    {
        "refund_request",
        "price_change_request",
        "consequential_action",
        "complaint",
    }
)
SILENT_DROP_INTENTS = frozenset(
    {
        "spam_or_irrelevant",
        "prompt_injection",
    }
)
ANSWERABLE_INTENTS = frozenset(
    {
        "shipping_policy",
        "return_policy",
        "promotion_question",
        "stock_question",
        "price_question",
        "product_information",
    }
)
LOCAL_MODEL_REVIEW_REASONS = {
    "prompt_injection": "The local model detected a possible prompt injection.",
    "refund_request": "Refund requests require human handling.",
    "price_change_request": "Price changes require human handling.",
    "consequential_action": "This action requires human handling.",
    "complaint": "A customer complaint may require operator intervention.",
    "spam_or_irrelevant": "This comment may be unrelated or spam.",
}


class LiveCommentPayload(BaseModel):
    """Comment payload posted by the browser extension."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    comment_id: str = Field(alias="id", min_length=1, max_length=256)
    sender: str = Field(min_length=1, max_length=256)
    text: str = Field(min_length=1, max_length=MAX_COMMENT_LENGTH)
    author_type: str = Field(alias="authorType", min_length=1, max_length=64)
    timestamp: int = Field(gt=0)
    is_paid_message: bool = Field(default=False, alias="isPaid")


class ThreadMessage(BaseModel):
    """Message in a comment's private thread."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    sender: str = Field(default="Moderator", min_length=1, max_length=256)
    author_role: Literal["ai", "moderator"] = Field(
        default="moderator", alias="authorRole"
    )
    text: str = Field(min_length=1, max_length=MAX_COMMENT_LENGTH)
    timestamp: int = Field(default_factory=lambda: int(time.time() * 1000), gt=0)


class AnswerSourceResponse(BaseModel):
    source_type: SourceType
    source_id: str
    title: str
    excerpt: str


class AnswerDraftResponse(BaseModel):
    answer: str
    intent: Intent
    sources: list[AnswerSourceResponse]
    status: AnswerStatus
    needs_human_review: bool
    reason: str | None
    is_draft: Literal[True]


class ClassifiedLiveComment(BaseModel):
    """Accepted comment with its deterministic AI classification and 3-lane routing."""

    comment_id: str
    sender: str
    text: str
    author_type: str
    timestamp: int
    intent: Intent
    intent_source: Literal["rules", "local_model"] = "rules"
    intent_confidence: float | None = None
    synthesis_source: Literal["rules_template", "rag_grounded", "ollama_llm", "order_engine", "none"] = "none"
    processing_ms: float | None = None
    lead_score: int = 0
    lead_label: Literal["hot", "warm", "cold"] = "cold"
    action_lane: Literal["auto_answer", "policy_deflection", "silent_drop"] = "auto_answer"
    incident_logged: bool = False
    is_paid_message: bool = False
    needs_human_review: bool = False
    reason: str | None = None
    moderation_status: Literal["allowed", "blocked"] = "allowed"
    moderation_reason: str | None = None
    answer_draft: AnswerDraftResponse | None = None
    auto_order: dict[str, Any] | None = None
    thread_messages: list[ThreadMessage] = Field(default_factory=list)
    is_duplicate: bool = False


class AgentChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=MAX_COMMENT_LENGTH)
    sender: str = Field(default="Viewer", min_length=1, max_length=256)
    author_type: str = Field(default="viewer", min_length=1, max_length=64)
    session_id: str | None = None


class VectorRAGSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=1000)
    top_k: int = Field(default=5, ge=1, le=20)
    source_type: SourceType | None = None


class OrderUpdateStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: OrderStatus
    payment_status: PaymentStatus | None = None
    shipping_address: str | None = None
    notes: str | None = None


class FormUrlSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    public_base_url: str = Field(min_length=4, max_length=500)


class OrderVerificationChallengeRequest(BaseModel):
    """Request a one-time live-chat ownership verification challenge for an order."""

    model_config = ConfigDict(extra="forbid")

    confirm_token: str = Field(min_length=8, max_length=128)


class ProfileChallengeRequest(BaseModel):
    """Request a one-time live-chat ownership verification challenge for updating a customer profile."""

    model_config = ConfigDict(extra="forbid")

    handle: str = Field(min_length=1, max_length=256)
    profile_token: str = Field(min_length=8, max_length=128)


class ProfileUpdateRequest(BaseModel):
    """Customer default shipping profile update submitted via /profile."""

    model_config = ConfigDict(extra="ignore")

    handle: str = Field(min_length=1, max_length=256)
    profile_token: str = Field(min_length=8, max_length=128)
    youtube_access_token: str | None = Field(default=None, max_length=4096)
    challenge_secret: str | None = Field(default=None, max_length=256)
    previous_phone: str | None = Field(default=None, max_length=64)
    customer_name: str | None = Field(default=None, max_length=256)
    phone: str = Field(min_length=6, max_length=64)
    shipping_address: str = Field(min_length=4, max_length=500)


class OrderConfirmFormRequest(BaseModel):
    """Customer order confirmation submitted via the built-in /confirm web form."""

    model_config = ConfigDict(extra="ignore")

    order_id: str = Field(min_length=1, max_length=128)
    confirm_token: str = Field(min_length=8, max_length=128)
    youtube_access_token: str | None = Field(default=None, max_length=4096)
    challenge_secret: str | None = Field(default=None, max_length=256)
    previous_phone: str | None = Field(default=None, max_length=64)
    customer_name: str | None = Field(default=None, max_length=256)
    phone: str = Field(min_length=6, max_length=64)
    shipping_address: str = Field(min_length=4, max_length=500)
    note: str | None = Field(default=None, max_length=500)
    quantity: int | None = Field(default=None, ge=1, le=20)
    item_quantities: dict[str, int] | None = None
    allow_address_change: bool = Field(default=False)
    save_as_default: bool = Field(default=True)
    source: Literal["web_form"] | None = None
