"""Closed-loop livestream order lifecycle: auto-order, merging, confirmation, and auto-expiry."""

from __future__ import annotations

import asyncio
from datetime import timezone
import hmac
import json
import logging
import re
import secrets
import time
from typing import TYPE_CHECKING, Any, Literal
import urllib.error
import urllib.request

from fastapi import HTTPException

from ai.data import load_synthetic_data
from backend.comment_classifier import make_live_reply
from backend.database import (
    CustomerDocument,
    DatabaseError,
    OrderDocument,
    OrderItemSnapshot,
    OrderStatus,
    PaymentStatus,
    utc_now,
)
from backend.order_parser import (
    LABELED_PHONE_PATTERN,
    PHONE_PATTERN,
    OrderParseAttempt,
    extract_phone_number,
    extract_shipping_address,
    is_vietnamese_text,
    looks_like_standalone_address,
    normalize_phone_digits,
    to_safe_id,
)
from backend.schemas import (
    ORDER_MERGE_WINDOW_HOURS,
    ORDER_PENDING_EXPIRY_MINUTES,
    SUPPORT_CONTACT,
    AnswerSourceResponse,
    ClassifiedLiveComment,
    LiveCommentPayload,
    OrderConfirmFormRequest,
    OrderUpdateStatusRequest,
    ProfileUpdateRequest,
)

if TYPE_CHECKING:
    from backend.runtime import AppRuntime

logger = logging.getLogger(__name__)

_FREESHIP_THRESHOLD = 30.0
_STANDARD_SHIPPING_FEE = 4.99
_CHALLENGE_TTL_SECONDS = 600
_CHALLENGE_CODE_PATTERN = re.compile(r"\b(XN-\d{4})\b", re.IGNORECASE)
_LOCKED_ORDER_STATUSES = frozenset(
    {
        "cancelled",
        "packing",
        "shipped",
        "delivered",
        "refund_requested",
        "refunded",
    }
)


def calculate_shipping_fee(subtotal: float) -> float:
    return 0.0 if subtotal >= _FREESHIP_THRESHOLD else _STANDARD_SHIPPING_FEE


def order_needs_shipping_info(order_doc: OrderDocument) -> bool:
    addr_low = (order_doc.shipping_address or "").strip().lower()
    return (
        not addr_low
        or addr_low.startswith("pending")
        or "(phone: pending)" in addr_low
    )


def is_order_locked_for_confirm(order_doc: OrderDocument) -> bool:
    if order_doc.status in _LOCKED_ORDER_STATUSES:
        return True
    if order_doc.status == "confirmed":
        if not order_needs_shipping_info(order_doc) or "[confirmed_via:" in (order_doc.notes or ""):
            return True
    return False


def detect_order_language(order_doc: OrderDocument) -> Literal["vi", "en"]:
    """Determine order language ('vi' or 'en') using the same is_vietnamese_text system as live chat."""
    notes = order_doc.notes or ""
    if "[lang:vi]" in notes:
        return "vi"
    if "[lang:en]" in notes:
        return "en"
    return "vi" if is_vietnamese_text(notes) else "en"


def _extract_locked_qty_product_ids(notes: str | None) -> set[str]:
    if not notes:
        return set()
    locked: set[str] = set()
    for match in re.findall(r"\[qty_locked:([^\]]+)\]", notes):
        for pid in match.split(","):
            cleaned = pid.strip()
            if cleaned:
                locked.add(cleaned)
    return locked


def _merge_locked_qty_tag(notes: str | None, new_locked_pids: set[str]) -> str:
    combined = _extract_locked_qty_product_ids(notes) | set(new_locked_pids)
    cleaned_notes = re.sub(r"\s*\[qty_locked:[^\]]+\]", "", notes or "").strip()
    if not combined:
        return cleaned_notes[:1000]
    tag = f"[qty_locked:{','.join(sorted(combined))}]"
    return f"{tag} {cleaned_notes}".strip()[:1000]


def mask_handle(raw: str) -> str:
    clean = (raw or "").strip()
    if not clean:
        return "***"
    prefix = "@" if clean.startswith("@") else ""
    body = clean.lstrip("@")
    if len(body) <= 4:
        return f"{prefix}{body[:1]}***"
    return f"{prefix}{body[:3]}***{body[-3:]}"


def mask_shipping_info(raw: str) -> str:
    clean = (raw or "").strip()
    if not clean or clean.lower().startswith("pending"):
        return "Pending customer phone & shipping address"
    masked = re.sub(r"(\d{3})\d{3,6}(\d{3})", r"\1****\2", clean)
    addr_part = re.sub(r"\s*\(Phone:[^)]*\)\s*$", "", masked).strip()
    phone_match = re.search(r"\(Phone:\s*([^)]+)\)", masked)
    phone_display = f" (Phone: {phone_match.group(1).strip()})" if phone_match else ""
    if len(addr_part) > 10:
        addr_part = f"{addr_part[:6]}***{addr_part[-4:]}"
    return f"{addr_part}{phone_display}"


def normalize_account_key(val: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (val or "").strip().lstrip("@").casefold())


def _prune_expired_challenges(rt: AppRuntime) -> None:
    now = time.time()
    expired = [
        secret
        for secret, rec in rt.order_verification_challenges.items()
        if rec.get("used") or float(rec.get("expires_at", 0.0)) <= now
    ]
    for secret in expired:
        rt.order_verification_challenges.pop(secret, None)


def create_order_verification_challenge(
    rt: AppRuntime,
    order_doc: OrderDocument,
) -> dict[str, Any]:
    """Create a one-time live-chat OTP challenge bound to a secret browser token."""
    _prune_expired_challenges(rt)
    active_codes = {
        str(rec.get("code", "")).upper()
        for rec in rt.order_verification_challenges.values()
        if not rec.get("used")
    }
    code = ""
    for _ in range(30):
        candidate = f"XN-{secrets.randbelow(9000) + 1000}"
        if candidate not in active_codes:
            code = candidate
            break
    if not code:
        code = f"XN-{secrets.randbelow(9000) + 1000}"

    challenge_secret = secrets.token_urlsafe(24)
    expected_keys = {
        k
        for k in (
            normalize_account_key(order_doc.customer_handle),
            normalize_account_key(order_doc.customer_name),
        )
        if k
    }
    rt.order_verification_challenges[challenge_secret] = {
        "order_id": order_doc.order_id,
        "code": code,
        "expected_keys": expected_keys,
        "expires_at": time.time() + _CHALLENGE_TTL_SECONDS,
        "verified": False,
        "verified_by": None,
        "used": False,
    }
    return {
        "order_id": order_doc.order_id,
        "code": code,
        "challenge_secret": challenge_secret,
        "expires_in_seconds": _CHALLENGE_TTL_SECONDS,
        "verified": False,
    }


def get_order_verification_status(
    rt: AppRuntime,
    order_id: str,
    challenge_secret: str,
) -> dict[str, Any]:
    """Return whether a browser's live-chat OTP challenge has been verified by the real owner."""
    _prune_expired_challenges(rt)
    rec = rt.order_verification_challenges.get((challenge_secret or "").strip())
    if (
        rec is None
        or rec.get("order_id") != order_id
        or rec.get("used")
        or float(rec.get("expires_at", 0.0)) <= time.time()
    ):
        return {"valid": False, "verified": False}
    verified_by = rec.get("verified_by")
    return {
        "valid": True,
        "verified": bool(rec.get("verified")),
        "verified_by": mask_handle(str(verified_by)) if verified_by else None,
        "code": str(rec.get("code") or ""),
    }


def verify_live_chat_challenge_comment(
    rt: AppRuntime,
    sender: str,
    text: str,
) -> str | None:
    """Verify an active order OTP challenge when the real YouTube account comments the code."""
    matches = _CHALLENGE_CODE_PATTERN.findall(text or "")
    if not matches:
        return None
    sender_key = normalize_account_key(sender)
    if not sender_key:
        return None
    _prune_expired_challenges(rt)
    matched_codes = {m.upper() for m in matches}
    now = time.time()
    for rec in rt.order_verification_challenges.values():
        if rec.get("used") or rec.get("verified") or float(rec.get("expires_at", 0.0)) <= now:
            continue
        if str(rec.get("code", "")).upper() not in matched_codes:
            continue
        expected_keys = rec.get("expected_keys") or set()
        if sender_key in expected_keys:
            rec["verified"] = True
            rec["verified_by"] = (sender or "").strip()
            return str(rec.get("order_id") or rec.get("profile_key") or "verified")
    return None


def create_profile_verification_challenge(
    rt: AppRuntime,
    handle: str,
) -> dict[str, Any]:
    """Create a one-time live-chat OTP challenge for updating a customer's default shipping profile."""
    _prune_expired_challenges(rt)
    active_codes = {
        str(rec.get("code", "")).upper()
        for rec in rt.order_verification_challenges.values()
        if not rec.get("used")
    }
    code = ""
    for _ in range(30):
        candidate = f"XN-{secrets.randbelow(9000) + 1000}"
        if candidate not in active_codes:
            code = candidate
            break
    if not code:
        code = f"XN-{secrets.randbelow(9000) + 1000}"

    challenge_secret = secrets.token_urlsafe(24)
    profile_key = normalize_account_key(handle)
    rt.order_verification_challenges[challenge_secret] = {
        "target_type": "profile",
        "profile_key": profile_key,
        "code": code,
        "expected_keys": {profile_key} if profile_key else set(),
        "expires_at": time.time() + _CHALLENGE_TTL_SECONDS,
        "verified": False,
        "verified_by": None,
        "used": False,
    }
    return {
        "handle": mask_handle(handle),
        "code": code,
        "challenge_secret": challenge_secret,
        "expires_in_seconds": _CHALLENGE_TTL_SECONDS,
        "verified": False,
    }


def get_profile_verification_status(
    rt: AppRuntime,
    handle: str,
    challenge_secret: str,
) -> dict[str, Any]:
    """Return whether a browser's profile live-chat OTP challenge has been verified."""
    _prune_expired_challenges(rt)
    profile_key = normalize_account_key(handle)
    rec = rt.order_verification_challenges.get((challenge_secret or "").strip())
    if (
        rec is None
        or rec.get("target_type") != "profile"
        or rec.get("profile_key") != profile_key
        or rec.get("used")
        or float(rec.get("expires_at", 0.0)) <= time.time()
    ):
        return {"valid": False, "verified": False}
    verified_by = rec.get("verified_by")
    return {
        "valid": True,
        "verified": bool(rec.get("verified")),
        "verified_by": mask_handle(str(verified_by)) if verified_by else None,
        "code": str(rec.get("code") or ""),
    }


async def get_public_profile_summary(
    rt: AppRuntime,
    handle: str,
) -> dict[str, Any]:
    """Return masked customer shipping profile summary for the standalone /profile form."""
    clean_handle = (handle or "").strip()
    clean_name = clean_handle.lstrip("@").strip() or "Viewer"
    customer_id = to_safe_id(f"cust-{clean_name.lower()}")
    saved_phone, saved_addr, _ = await get_customer_saved_shipping(rt, customer_id, clean_handle)
    has_saved = bool(saved_phone and saved_addr)
    masked_current = (
        mask_shipping_info(f"{saved_addr} (Phone: {saved_phone})")
        if has_saved
        else None
    )
    return {
        "customer_handle": mask_handle(clean_handle),
        "has_saved_profile": has_saved,
        "has_saved_phone": bool(saved_phone),
        "current_shipping_masked": masked_current,
    }


async def update_customer_profile_from_form(
    rt: AppRuntime,
    payload: ProfileUpdateRequest,
    *,
    client_ip: str = "unknown",
) -> dict[str, Any]:
    """Securely update a customer's default shipping phone/address without touching past orders."""
    clean_handle = (payload.handle or "").strip()
    if not clean_handle or not rt.verify_profile_token(clean_handle, payload.profile_token):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "invalid_profile_token",
                "message": "Link cập nhật hồ sơ không hợp lệ hoặc đã bị thay đổi.",
            },
        )

    norm_phone = normalize_phone_digits(payload.phone)
    digit_only_phone = re.sub(r"\D+", "", norm_phone)
    if len(digit_only_phone) < 8 or len(digit_only_phone) > 15:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_phone",
                "message": "Vui lòng nhập số điện thoại hợp lệ (8-15 chữ số).",
            },
        )

    clean_addr = re.sub(r"\s+", " ", payload.shipping_address).strip(" ,;:-.")
    if len(clean_addr) < 4:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_address",
                "message": "Vui lòng nhập đầy đủ địa chỉ giao hàng.",
            },
        )

    profile_key = normalize_account_key(clean_handle)
    expected_keys = {profile_key} if profile_key else set()

    def _record_auth_failure() -> None:
        retry_after = rt.confirm_fail_limiter.consume(f"{client_ip}::profile::{profile_key}")
        if retry_after is not None:
            raise HTTPException(
                status_code=429,
                detail={
                    "code": "too_many_failed_attempts",
                    "message": "Bạn đã nhập sai thông tin xác thực quá nhiều lần. Vui lòng thử lại sau 5 phút.",
                },
                headers={"Retry-After": str(retry_after)},
            )

    clean_name = (payload.customer_name or "").strip() or clean_handle.lstrip("@").strip() or "Viewer"
    customer_id = to_safe_id(f"cust-{clean_handle.lstrip('@').lower()}")

    async with rt.order_lock:
        existing_phone, _, _ = await get_customer_saved_shipping(rt, customer_id, clean_handle)
        verified_challenge: dict[str, Any] | None = None

        if rt.youtube_oauth_client_id:
            if not (payload.youtube_access_token or "").strip():
                _record_auth_failure()
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "youtube_oauth_required",
                        "message": "Vui lòng đăng nhập & xác thực chính chủ kênh YouTube trước khi cập nhật.",
                    },
                )
            await verify_youtube_oauth_owner(payload.youtube_access_token or "", expected_keys)
        else:
            _prune_expired_challenges(rt)
            secret_key = (payload.challenge_secret or "").strip()
            rec = rt.order_verification_challenges.get(secret_key) if secret_key else None
            if (
                rec is None
                or rec.get("target_type") != "profile"
                or rec.get("profile_key") != profile_key
                or rec.get("used")
                or float(rec.get("expires_at", 0.0)) <= time.time()
                or not rec.get("verified")
            ):
                _record_auth_failure()
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "live_chat_verification_required",
                        "message": "Chưa xác thực chính chủ! Vui lòng bình luận mã xác thực trong Live Chat YouTube bằng đúng tài khoản của bạn.",
                    },
                )
            verified_challenge = rec
            if existing_phone:
                existing_digits = re.sub(r"\D+", "", normalize_phone_digits(existing_phone))
                provided_prev_digits = re.sub(
                    r"\D+", "", normalize_phone_digits(payload.previous_phone or "")
                )
                if (
                    not provided_prev_digits
                    or not hmac.compare_digest(provided_prev_digits, existing_digits)
                ):
                    _record_auth_failure()
                    raise HTTPException(
                        status_code=403,
                        detail={
                            "code": "invalid_previous_phone",
                            "message": "Số điện thoại cũ không khớp với hồ sơ đã lưu. Không thể cập nhật!",
                        },
                    )

        await save_customer_default_shipping(
            rt,
            customer_id=customer_id,
            handle=clean_handle,
            display_name=clean_name,
            phone=norm_phone,
            address=clean_addr,
            extra_tags=("livestream_buyer", "verified_buyer"),
        )
        if verified_challenge is not None:
            verified_challenge["used"] = True

        return {
            "updated": True,
            "profile": {
                "customer_handle": clean_handle,
                "customer_name": clean_name,
                "phone": norm_phone,
                "shipping_address": clean_addr,
            },
        }


def _fetch_youtube_channel_identities_sync(access_token: str) -> tuple[list[str], str]:
    """Query Google YouTube Data API v3 on the server to get the authenticated user's channel handle/title."""
    req = urllib.request.Request(
        "https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true",
        headers={"Authorization": f"Bearer {access_token}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "invalid_youtube_token",
                    "message": "Phiên đăng nhập YouTube đã hết hạn hoặc không hợp lệ. Vui lòng đăng nhập lại.",
                },
            ) from exc
        raise HTTPException(
            status_code=502,
            detail={
                "code": "youtube_api_error",
                "message": "Không thể xác thực kênh YouTube với Google lúc này. Vui lòng thử lại.",
            },
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "code": "youtube_api_error",
                "message": "Lỗi kết nối máy chủ xác thực YouTube. Vui lòng thử lại.",
            },
        ) from exc

    items = data.get("items") or []
    identities: list[str] = []
    display_label = ""
    for item in items:
        snippet = item.get("snippet") or {}
        custom_url = str(snippet.get("customUrl") or "").strip()
        title = str(snippet.get("title") or "").strip()
        if custom_url:
            identities.append(custom_url)
            if not display_label:
                display_label = custom_url
        if title:
            identities.append(title)
            if not display_label:
                display_label = title
    return identities, display_label


async def verify_youtube_oauth_owner(
    access_token: str,
    expected_keys: set[str],
) -> str:
    """Verify server-side that the YouTube OAuth token belongs to the channel that placed the order."""
    identities, display_label = await asyncio.to_thread(
        _fetch_youtube_channel_identities_sync, access_token.strip()
    )
    verified_keys = {normalize_account_key(val) for val in identities if normalize_account_key(val)}
    if not verified_keys or not (verified_keys & expected_keys):
        shown = display_label or "tài khoản hiện tại"
        raise HTTPException(
            status_code=403,
            detail={
                "code": "unauthorized_youtube_account",
                "message": f"Kênh YouTube bạn vừa đăng nhập ({shown}) không khớp với kênh đã đặt đơn hàng này!",
            },
        )
    return display_label or identities[0]


def apply_shipping_update_to_order(
    rt: AppRuntime,
    ord_doc: OrderDocument,
    new_phone: str | None,
    new_addr: str | None,
    comment_id: str,
) -> OrderDocument:
    prev_addr_raw = ord_doc.shipping_address or ""
    prev_phone = extract_phone_number(prev_addr_raw)
    prev_addr: str | None = None
    if prev_addr_raw and not prev_addr_raw.lower().startswith("pending"):
        stripped_prev = re.sub(r"\s*\(Phone:[^)]*\)\s*$", "", prev_addr_raw).strip()
        if stripped_prev and not stripped_prev.lower().startswith("pending"):
            prev_addr = stripped_prev

    merged_phone = new_phone or prev_phone
    merged_addr = new_addr or prev_addr
    if merged_phone and merged_addr:
        ord_doc.shipping_address = f"{merged_addr} (Phone: {merged_phone})"[:500]
        ord_doc.status = "confirmed"
        ord_doc.payment_status = "cod"
    elif merged_addr:
        ord_doc.shipping_address = f"{merged_addr} (Phone: pending)"[:500]
    elif merged_phone:
        ord_doc.shipping_address = f"Pending shipping address (Phone: {merged_phone})"[:500]

    tag = f"[comment_id:{comment_id}]"
    if tag not in (ord_doc.notes or ""):
        ord_doc.notes = f"{tag} {ord_doc.notes or ''}".strip()[:1000]
    rt.sync_live_order(ord_doc)
    return ord_doc


async def save_customer_default_shipping(
    rt: AppRuntime,
    *,
    customer_id: str,
    handle: str,
    display_name: str,
    phone: str | None = None,
    address: str | None = None,
    email: str | None = None,
    extra_tags: tuple[str, ...] = ("livestream_buyer",),
) -> None:
    """Persist buyer's default phone/address/email for returning customer auto-confirmation."""
    facade = rt.facade
    if facade is None or not (phone or address or email):
        return
    try:
        existing = await facade.customers.get_by_id(rt.tenant_ctx, customer_id)
        if existing is None:
            existing = await facade.customers.get_by_platform_identity(
                rt.tenant_ctx, "youtube", handle
            )
        tags = sorted(set((existing.tags if existing else [])) | set(extra_tags))
        notes = (existing.notes or "") if existing else ""
        if email:
            email_tag = f"[buyer_email:{email}]"
            if email_tag not in notes:
                notes = f"{email_tag} {notes}".strip()[:2000]
        await facade.customers.upsert_customer_profile(
            rt.tenant_ctx,
            CustomerDocument(
                store_id=rt.store_id,
                customer_id=(
                    existing.customer_id
                    if existing
                    else (customer_id or to_safe_id(f"cust-{handle.lstrip('@').lower()}"))
                ),
                platform="youtube",
                platform_user_handle=handle[:256],
                display_name=(display_name or handle.lstrip("@") or "Viewer")[:200],
                default_phone=phone or (existing.default_phone if existing else None),
                default_shipping_address=(
                    (address[:500] if address else None)
                    or (existing.default_shipping_address if existing else None)
                ),
                default_email=email or (existing.default_email if existing else None),
                tags=tags,
                notes=notes or None,
            ),
        )
    except DatabaseError as exc:
        logger.warning("Failed to save customer default shipping profile %s: %s", handle, exc)


async def get_customer_saved_shipping(
    rt: AppRuntime,
    customer_id: str,
    handle: str,
) -> tuple[str | None, str | None, str | None]:
    facade = rt.facade
    saved_phone: str | None = None
    saved_addr: str | None = None
    saved_email: str | None = None
    if facade is not None:
        try:
            cust_doc = await facade.customers.get_by_id(rt.tenant_ctx, customer_id)
            if cust_doc is None:
                cust_doc = await facade.customers.get_by_platform_identity(
                    rt.tenant_ctx, "youtube", handle
                )
            if cust_doc is not None:
                saved_phone = cust_doc.default_phone
                saved_addr = cust_doc.default_shipping_address
                saved_email = cust_doc.default_email
                if saved_phone and saved_addr:
                    return saved_phone, saved_addr, saved_email
        except DatabaseError:
            pass

    # Fallback: check the buyer's previously verified orders for legacy accounts
    norm_handle = handle.strip().casefold()
    order_candidates = [o for o in rt.live_orders if o.customer_handle.casefold() == norm_handle]
    if facade is not None:
        try:
            order_candidates.extend(
                await facade.orders.list_orders(rt.tenant_ctx, customer_handle=handle, limit=15)
            )
        except DatabaseError:
            pass
    for ord_doc in order_candidates:
        if ord_doc.status not in {"confirmed", "packing", "shipped", "delivered"}:
            continue
        if order_needs_shipping_info(ord_doc):
            continue
        raw_addr = ord_doc.shipping_address or ""
        ord_phone = extract_phone_number(raw_addr)
        ord_addr = re.sub(r"\s*\(Phone:[^)]*\)\s*$", "", raw_addr).strip()
        if ord_phone and ord_addr and not ord_addr.lower().startswith("pending"):
            return saved_phone or ord_phone, saved_addr or ord_addr, saved_email

    return saved_phone, saved_addr, saved_email


async def find_viewer_pending_orders(
    rt: AppRuntime,
    handle: str,
    *,
    include_confirmed_missing_shipping: bool = False,
) -> list[OrderDocument]:
    candidates: list[OrderDocument] = []
    seen_ids: set[str] = set()
    norm_handle = handle.casefold()

    def _eligible(o: OrderDocument) -> bool:
        if o.customer_handle.casefold() != norm_handle:
            return False
        if o.status == "pending":
            return True
        return bool(
            include_confirmed_missing_shipping
            and o.status == "confirmed"
            and order_needs_shipping_info(o)
        )

    for o in rt.live_orders:
        if _eligible(o) and o.order_id not in seen_ids:
            candidates.append(o)
            seen_ids.add(o.order_id)

    facade = rt.facade
    if facade is not None:
        try:
            db_orders = await facade.orders.list_orders(
                rt.tenant_ctx, customer_handle=handle, limit=20
            )
            for o in db_orders:
                if _eligible(o) and o.order_id not in seen_ids:
                    candidates.append(o)
                    seen_ids.add(o.order_id)
        except DatabaseError:
            pass
    return candidates


async def find_viewer_mergeable_order(
    rt: AppRuntime,
    handle: str,
) -> OrderDocument | None:
    """Return the viewer's recent unshipped order in the current live window (never locked/old orders)."""
    norm_handle = handle.strip().casefold()
    candidates: list[OrderDocument] = []
    seen_ids: set[str] = set()
    now = utc_now()
    merge_window_seconds = float(ORDER_MERGE_WINDOW_HOURS) * 3600.0

    def _can_merge(o: OrderDocument) -> bool:
        if (
            o.customer_handle.casefold() != norm_handle
            or o.session_id != rt.session_id
            or o.status not in {"pending", "confirmed"}
            or o.order_id in seen_ids
        ):
            return False
        if "[confirmed_via:" in (o.notes or ""):
            return False
        created = o.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return (now - created).total_seconds() <= merge_window_seconds

    for o in rt.live_orders:
        if _can_merge(o):
            candidates.append(o)
            seen_ids.add(o.order_id)

    facade = rt.facade
    if facade is not None:
        try:
            db_orders = await facade.orders.list_orders(
                rt.tenant_ctx, customer_handle=handle, limit=20
            )
            for o in db_orders:
                if _can_merge(o):
                    candidates.append(o)
                    seen_ids.add(o.order_id)
        except DatabaseError:
            pass
    return candidates[0] if candidates else None


async def find_viewer_address_editable_order(
    rt: AppRuntime,
    handle: str,
    *,
    current_session_only: bool = True,
) -> tuple[OrderDocument | None, str | None]:
    """Find viewer's latest order eligible for address update in the active livestream session.

    Returns (order, None) if editable, or (None, 'locked_in_fulfillment') if the latest order in this session is already packing/shipped/delivered.
    """
    norm_handle = handle.strip().casefold()
    candidates: list[OrderDocument] = []
    seen_ids: set[str] = set()

    def _matches_scope(o: OrderDocument) -> bool:
        if o.customer_handle.casefold() != norm_handle or o.order_id in seen_ids:
            return False
        if current_session_only and o.session_id != rt.session_id:
            return False
        return True

    for o in rt.live_orders:
        if _matches_scope(o):
            candidates.append(o)
            seen_ids.add(o.order_id)

    facade = rt.facade
    if facade is not None:
        try:
            db_orders = await facade.orders.list_orders(
                rt.tenant_ctx, customer_handle=handle, limit=20
            )
            for o in db_orders:
                if _matches_scope(o):
                    candidates.append(o)
                    seen_ids.add(o.order_id)
        except DatabaseError:
            pass

    for o in candidates:
        if o.status in {"pending", "confirmed"}:
            return o, None
    for o in candidates:
        if o.status in {"packing", "shipped", "delivered"}:
            return None, "locked_in_fulfillment"
    return None, None


async def _adjust_stock_safe(
    rt: AppRuntime,
    *,
    product_id: str,
    delta_on_hand: int,
    movement_type: str | None = None,
    order_id: str | None = None,
    session_id: str | None = None,
    reason: str | None = None,
) -> None:
    """Update both in-memory fallback stock counter and MongoDB inventory ledger."""
    rt.in_memory_stock_sold[product_id] = max(
        0, rt.in_memory_stock_sold.get(product_id, 0) - delta_on_hand
    )
    facade = rt.facade
    if facade is not None:
        try:
            await facade.products.adjust_inventory_quantity(
                rt.tenant_ctx,
                product_id=product_id,
                delta_on_hand=delta_on_hand,
                movement_type=movement_type,
                order_id=order_id,
                session_id=session_id,
                reason=reason,
            )
        except DatabaseError as exc:
            logger.warning(
                "Failed to adjust stock for product %s (order %s): %s",
                product_id,
                order_id,
                exc,
            )


async def _merge_items_into_order(
    rt: AppRuntime,
    merge_target: OrderDocument,
    order_attempt: OrderParseAttempt,
    *,
    comment_id: str,
    customer_id: str,
    clean_handle: str,
    clean_name: str,
) -> OrderDocument:
    """TPos Order Merging (Dồn đơn): merge additional items into an existing active order."""
    items_by_pid = {it.product_id: it for it in merge_target.items}
    for prod, qty in order_attempt.items:
        if prod.id in items_by_pid:
            it_snap = items_by_pid[prod.id]
            new_q = min(20, it_snap.quantity + qty)
            added_q = new_q - it_snap.quantity
            it_snap.quantity = new_q
            it_snap.line_total = round(float(it_snap.unit_price) * new_q, 2)
        else:
            added_q = qty
            new_snap = OrderItemSnapshot(
                product_id=prod.id,
                sku_code=f"SKU-{prod.id.replace('SYN-', '')}",
                product_name=prod.name,
                quantity=qty,
                unit_price=float(prod.price),
                line_total=round(float(prod.price) * qty, 2),
            )
            merge_target.items.append(new_snap)
            items_by_pid[prod.id] = new_snap

        if added_q > 0:
            await _adjust_stock_safe(
                rt,
                product_id=prod.id,
                delta_on_hand=-added_q,
                movement_type="order_merge_sale",
                order_id=merge_target.order_id,
                session_id=rt.session_id,
                reason=f"Merged from comment {comment_id}",
            )

    new_sub = round(sum(float(it.line_total) for it in merge_target.items), 2)
    new_ship = calculate_shipping_fee(new_sub)
    merge_target.subtotal = new_sub
    merge_target.shipping_fee = new_ship
    merge_target.total_amount = round(
        new_sub + new_ship - float(merge_target.discount_amount or 0.0), 2
    )
    tag_merge = f"[merged_order] [comment_id:{comment_id}]"
    if tag_merge not in (merge_target.notes or ""):
        merge_target.notes = f"{tag_merge} {merge_target.notes or ''}".strip()[:1000]
    if order_attempt.explicit_qty_product_ids:
        merge_target.notes = _merge_locked_qty_tag(
            merge_target.notes, order_attempt.explicit_qty_product_ids
        )

    rt.sync_live_order(merge_target)
    if rt.facade is not None:
        try:
            await rt.facade.orders.upsert_order(rt.tenant_ctx, merge_target)
        except DatabaseError as exc:
            logger.warning("Failed to persist merged order %s: %s", merge_target.order_id, exc)
    return merge_target


async def _create_new_live_order(
    rt: AppRuntime,
    order_attempt: OrderParseAttempt,
    *,
    comment_id: str,
    raw_text: str,
    customer_id: str,
    clean_handle: str,
    clean_name: str,
) -> tuple[OrderDocument, bool]:
    """Create a brand new order, auto-confirming COD if customer has saved default shipping."""
    order_id = await rt.next_order_id()
    snapshots: list[OrderItemSnapshot] = []
    subtotal = 0.0
    for prod, qty in order_attempt.items:
        line_total = round(float(prod.price) * qty, 2)
        subtotal = round(subtotal + line_total, 2)
        snapshots.append(
            OrderItemSnapshot(
                product_id=prod.id,
                sku_code=f"SKU-{prod.id.replace('SYN-', '')}",
                product_name=prod.name,
                quantity=qty,
                unit_price=float(prod.price),
                line_total=line_total,
            )
        )
    shipping_fee = calculate_shipping_fee(subtotal)
    total_amount = round(subtotal + shipping_fee, 2)

    was_returning_auto_confirmed = False
    eff_phone: str | None = None
    eff_addr: str | None = None
    saved_phone, saved_addr, _ = await get_customer_saved_shipping(
        rt, customer_id, clean_handle
    )
    if saved_phone and saved_addr:
        eff_phone = saved_phone
        eff_addr = saved_addr
        was_returning_auto_confirmed = True

    has_shipping_details = bool(eff_phone and eff_addr)
    order_status: OrderStatus = "confirmed" if has_shipping_details else "pending"
    pay_status: PaymentStatus = "cod" if has_shipping_details else "unpaid"
    if has_shipping_details:
        ship_addr = f"{eff_addr} (Phone: {eff_phone})"
    else:
        ship_addr = "Pending customer phone & shipping address"

    returning_tag = "[returning_auto_confirmed] " if was_returning_auto_confirmed else ""
    lang_tag = "[lang:vi] " if is_vietnamese_text(raw_text) else "[lang:en] "
    base_notes = f"{lang_tag}{returning_tag}[comment_id:{comment_id}] Auto-order from comment: {raw_text[:200]}"
    if order_attempt.explicit_qty_product_ids:
        base_notes = _merge_locked_qty_tag(base_notes, order_attempt.explicit_qty_product_ids)
    order_doc = OrderDocument(
        store_id=rt.store_id,
        order_id=order_id,
        session_id=rt.session_id,
        customer_id=customer_id,
        customer_handle=clean_handle[:256],
        customer_name=clean_name[:256],
        platform="youtube",
        status=order_status,
        payment_status=pay_status,
        items=snapshots,
        subtotal=subtotal,
        shipping_fee=shipping_fee,
        discount_amount=0.0,
        total_amount=total_amount,
        currency="USD",
        shipping_address=ship_addr[:500],
        notes=base_notes,
    )
    rt.live_orders.insert(0, order_doc)

    if rt.facade is not None:
        try:
            await rt.facade.orders.upsert_order(rt.tenant_ctx, order_doc)
        except DatabaseError as exc:
            logger.warning("Failed to persist auto-order %s: %s", order_id, exc)

    for prod, qty in order_attempt.items:
        await _adjust_stock_safe(
            rt,
            product_id=prod.id,
            delta_on_hand=-qty,
            movement_type="sale_out",
            order_id=order_id,
            session_id=rt.session_id,
            reason=f"Auto-order from {clean_handle}",
        )
    return order_doc, was_returning_auto_confirmed


def _format_order_reply_text(
    rt: AppRuntime,
    order_doc: OrderDocument,
    *,
    is_vi: bool,
    was_merged: bool,
    was_returning_auto_confirmed: bool,
) -> str:
    items_desc = ", ".join(f"{it.quantity}x {it.product_name}" for it in order_doc.items)
    confirm_url = rt.build_order_confirm_url(
        order_doc.order_id,
        lang="vi" if is_vi else "en",
    )
    needs_link = order_doc.status != "confirmed"
    max_items_len = 24 if (needs_link and len(confirm_url) > 45) else 46
    short_items_desc = (
        items_desc
        if len(items_desc) <= max_items_len
        else f"{items_desc[: max_items_len - 3].rstrip()}..."
    )
    freeship_tag = " (Freeship!)" if order_doc.shipping_fee == 0.0 else ""

    if was_merged:
        if is_vi:
            status_note = (
                "Đã xác nhận COD."
                if order_doc.status == "confirmed"
                else (f"Xác nhận: {confirm_url}" if confirm_url else "Vui lòng nhắn SĐT + địa chỉ để xác nhận COD.")
            )
            return f"Đã dồn thêm vào đơn #{order_doc.order_id} ({short_items_desc}, ${order_doc.total_amount:.2f}{freeship_tag}). {status_note}"
        status_note = (
            "Confirmed COD."
            if order_doc.status == "confirmed"
            else (f"Confirm: {confirm_url}" if confirm_url else "Please reply with phone & address to confirm COD.")
        )
        return f"Merged into Order #{order_doc.order_id}! {short_items_desc} (${order_doc.total_amount:.2f}{freeship_tag}). {status_note}"

    if was_returning_auto_confirmed:
        saved_digits = re.sub(r"\D+", "", extract_phone_number(order_doc.shipping_address or "") or "")
        phone_hint = f"***{saved_digits[-3:]}" if len(saved_digits) >= 3 else "đã lưu"
        return (
            f"Đã chốt thẳng đơn COD #{order_doc.order_id} ({short_items_desc}, ${order_doc.total_amount:.2f}{freeship_tag}) theo SĐT {phone_hint} & địa chỉ cũ!"
            if is_vi
            else f"Auto-confirmed COD Order #{order_doc.order_id}! {short_items_desc} (${order_doc.total_amount:.2f}{freeship_tag}) via saved phone ({phone_hint}) & address!"
        )

    if is_vi:
        status_note = (
            "Đã xác nhận giao hàng COD."
            if order_doc.status == "confirmed"
            else (f"Xác nhận: {confirm_url}" if confirm_url else "Vui lòng nhắn SĐT + địa chỉ để xác nhận COD.")
        )
        return f"Đã tạo đơn #{order_doc.order_id} ({short_items_desc}, ${order_doc.total_amount:.2f}{freeship_tag}). {status_note}"

    status_note = (
        "Confirmed COD."
        if order_doc.status == "confirmed"
        else (f"Confirm: {confirm_url}" if confirm_url else "Please reply with phone & address to confirm COD.")
    )
    return f"Order #{order_doc.order_id} created! {short_items_desc} (${order_doc.total_amount:.2f}{freeship_tag}). {status_note}"


async def process_auto_order_intent(
    rt: AppRuntime,
    payload: LiveCommentPayload,
    order_attempt: OrderParseAttempt,
    result: ClassifiedLiveComment,
) -> None:
    """Handle parsed purchase intent: validate qty/stock, dedupe/merge/create, and populate result."""
    is_vi = is_vietnamese_text(payload.text)
    if order_attempt.invalid_quantity_reason is not None:
        result.action_lane = "policy_deflection"
        result.incident_logged = True
        result.needs_human_review = False
        result.reason = order_attempt.invalid_quantity_reason
        result.answer_draft = make_live_reply(
            order_attempt.invalid_quantity_reason,
            intent="consequential_action",
            reason=order_attempt.invalid_quantity_reason,
        )
        return

    if not order_attempt.items:
        return

    async with rt.order_lock:
        buy_all_capped_notes: list[str] = []
        if order_attempt.buy_all_product_ids:
            resolved_items: list[tuple[Any, int]] = []
            for prod, qty in order_attempt.items:
                if prod.id in order_attempt.buy_all_product_ids:
                    avail_qty = await rt.get_live_stock(prod.id, prod.stock_quantity)
                    if avail_qty <= 0:
                        resolved_items.append((prod, 1))
                    elif avail_qty > 20:
                        resolved_items.append((prod, 20))
                        buy_all_capped_notes.append(
                            f"tối đa 20 SP/đơn (kho còn {avail_qty})"
                            if is_vi
                            else f"capped at max 20/order ({avail_qty} in stock)"
                        )
                    else:
                        resolved_items.append((prod, avail_qty))
                else:
                    resolved_items.append((prod, qty))
            order_attempt.items = resolved_items

        clean_handle = payload.sender.strip() or "@viewer"
        clean_name = clean_handle.lstrip("@").strip() or "Livestream Buyer"
        customer_id = to_safe_id(f"cust-{clean_name.lower()}")
        requested_sig = tuple(sorted((p.id, int(q)) for p, q in order_attempt.items))

        existing_dup: OrderDocument | None = None
        for prev_ord in await find_viewer_pending_orders(rt, clean_handle):
            prev_sig = tuple(sorted((it.product_id, int(it.quantity)) for it in prev_ord.items))
            if prev_sig == requested_sig:
                existing_dup = prev_ord
                break

        merge_target = (
            await find_viewer_mergeable_order(rt, clean_handle)
            if existing_dup is None
            else None
        )

        is_followup_shipping_update = bool(
            existing_dup is not None
            and (order_attempt.phone or order_attempt.shipping_address)
        )
        out_of_stock_items: list[Any] = []
        insufficient_items: list[tuple[Any, int, int]] = []
        if not is_followup_shipping_update:
            for prod, qty in order_attempt.items:
                avail_qty = await rt.get_live_stock(prod.id, prod.stock_quantity)
                if avail_qty <= 0:
                    out_of_stock_items.append(prod)
                elif qty > avail_qty and existing_dup is None:
                    insufficient_items.append((prod, qty, avail_qty))

        if out_of_stock_items:
            oos_names = ", ".join(p.name for p in out_of_stock_items)
            oos_msg = (
                f"Rất tiếc, sản phẩm {oos_names} hiện đã hết hàng (tồn kho: 0) nên chưa thể lên đơn."
                if is_vi
                else f"Sorry, {oos_names} is currently out of stock (0 available) and cannot be ordered right now."
            )
            result.intent = "stock_question"
            result.action_lane = "auto_answer"
            result.incident_logged = False
            result.needs_human_review = False
            result.reason = None
            result.answer_draft = make_live_reply(
                oos_msg,
                intent="stock_question",
                sources=[
                    AnswerSourceResponse(
                        source_type="product",
                        source_id=p.id,
                        title=p.name,
                        excerpt=p.description,
                    )
                    for p in out_of_stock_items
                ],
            )
            return

        if insufficient_items:
            prod, req_qty, avail_qty = insufficient_items[0]
            ins_reason = (
                f"Số lượng đặt ({req_qty}) cho {prod.name} vượt quá tồn kho hiện tại (chỉ còn {avail_qty} sản phẩm)."
                if is_vi
                else f"Requested quantity ({req_qty}) for {prod.name} exceeds available stock ({avail_qty} remaining)."
            )
            result.intent = "stock_question"
            result.action_lane = "auto_answer"
            result.incident_logged = False
            result.needs_human_review = False
            result.reason = ins_reason
            result.answer_draft = make_live_reply(
                ins_reason,
                intent="stock_question",
                sources=[
                    AnswerSourceResponse(
                        source_type="product",
                        source_id=prod.id,
                        title=prod.name,
                        excerpt=prod.description,
                    )
                ],
                reason=ins_reason,
            )
            return

        was_merged = False
        was_returning_auto_confirmed = False
        if existing_dup is not None:
            order_doc = existing_dup
        elif merge_target is not None:
            was_merged = True
            order_doc = await _merge_items_into_order(
                rt,
                merge_target,
                order_attempt,
                comment_id=result.comment_id,
                customer_id=customer_id,
                clean_handle=clean_handle,
                clean_name=clean_name,
            )
        else:
            order_doc, was_returning_auto_confirmed = await _create_new_live_order(
                rt,
                order_attempt,
                comment_id=result.comment_id,
                raw_text=payload.text,
                customer_id=customer_id,
                clean_handle=clean_handle,
                clean_name=clean_name,
            )

        confirm_text = _format_order_reply_text(
            rt,
            order_doc,
            is_vi=is_vi,
            was_merged=was_merged,
            was_returning_auto_confirmed=was_returning_auto_confirmed,
        )
        if buy_all_capped_notes:
            confirm_text = f"{confirm_text} ({'; '.join(buy_all_capped_notes)})"
        result.auto_order = order_doc.model_dump(mode="json")
        result.intent = "consequential_action"
        result.action_lane = "auto_answer"
        result.incident_logged = False
        result.lead_score = 98
        result.lead_label = "hot"
        result.needs_human_review = False
        result.reason = None
        result.answer_draft = make_live_reply(
            confirm_text,
            intent=result.intent,
            sources=[
                AnswerSourceResponse(
                    source_type="product",
                    source_id=prod.id,
                    title=prod.name,
                    excerpt=prod.description,
                )
                for prod, _ in order_attempt.items
            ],
        )


async def process_followup_shipping_comment(
    rt: AppRuntime,
    payload: LiveCommentPayload,
    result: ClassifiedLiveComment,
) -> None:
    """Attach standalone phone / shipping address follow-up comments to the viewer's open order."""
    follow_phone = extract_phone_number(payload.text)
    follow_addr = extract_shipping_address(payload.text)
    if follow_phone and not follow_addr:
        rem = PHONE_PATTERN.sub(" ", payload.text)
        rem = LABELED_PHONE_PATTERN.sub(" ", rem)
        rem = re.sub(
            r"\b(?:sđt|sdt|số\s+điện\s+thoại|so\s+dien\s+thoai|điện\s+thoại|dien\s+thoai|phone(?:\s+number)?|tel|mobile|my|is|là|la|của\s+mình|của\s+em|confirm|xác\s+nhận|xac\s+nhan|địa\s+chỉ|dia\s+chi|address|and|và|va)\b\s*[:\-]?",
            " ",
            rem,
            flags=re.IGNORECASE,
        )
        rem = re.sub(r"\s+", " ", rem).strip(" ,;:-.")
        if len(rem) >= 4 and "?" not in rem and "？" not in rem:
            follow_addr = rem

    maybe_standalone_addr = (
        not follow_phone
        and not follow_addr
        and looks_like_standalone_address(payload.text)
    )
    asks_change_address = bool(
        re.search(
            r"(?:đổi\s+(?:địa\s+chỉ|sđt|số\s+điện\s+thoại|thông\s+tin)|doi\s+(?:dia\s+chi|sdt|so\s+dien\s+thoai|thong\s+tin)|địa\s+chỉ\s+khác|dia\s+chi\s+khac|(?:sửa|cập\s+nhật)\s+(?:địa\s+chỉ|thông\s+tin|sđt)|(?:sua|cap\s+nhat)\s+(?:dia\s+chi|thong\s+tin|sdt)|change\s+(?:the\s+|my\s+)?(?:shipping\s+)?(?:address|phone|info|details)|different\s+address|update\s+(?:the\s+|my\s+)?(?:shipping\s+)?(?:address|phone|info|details))",
            payload.text,
            flags=re.IGNORECASE,
        )
    )
    if not (follow_phone or follow_addr or maybe_standalone_addr or asks_change_address):
        return

    async with rt.order_lock:
        clean_handle = payload.sender.strip() or "@viewer"
        if asks_change_address:
            latest_ord, lock_reason = await find_viewer_address_editable_order(
                rt, clean_handle, current_session_only=True
            )
            is_vi = is_vietnamese_text(payload.text)
            profile_url = rt.build_profile_update_url(
                clean_handle,
                lang="vi" if is_vi else "en",
            )
            if latest_ord is None:
                if lock_reason == "locked_in_fulfillment":
                    locked_msg = (
                        f"Đơn hàng gần nhất trong phiên này đã chuyển sang đóng gói/vận chuyển nên không thể tự đổi địa chỉ (liên hệ {SUPPORT_CONTACT}). Nếu muốn đổi địa chỉ mặc định cho các đơn sau, cập nhật tại: {profile_url}"
                        if is_vi
                        else f"Your latest order in this stream is already being packed/shipped (please contact {SUPPORT_CONTACT}). To update your default address for future orders: {profile_url}"
                    )
                    result.intent = "consequential_action"
                    result.action_lane = "policy_deflection"
                    result.incident_logged = True
                    result.needs_human_review = False
                    result.reason = None
                    result.answer_draft = make_live_reply(locked_msg, intent="consequential_action")
                    return
                # No order in the current livestream session -> send standalone /profile form (never touch past-session orders!)
                profile_msg = (
                    f"Dạ, bạn vui lòng cập nhật SĐT & địa chỉ giao hàng mặc định tại đây: {profile_url}"
                    if is_vi
                    else f"Please update your default shipping phone & address here: {profile_url}"
                )
                result.intent = "consequential_action"
                result.action_lane = "auto_answer"
                result.incident_logged = False
                result.lead_score = 88
                result.lead_label = "warm"
                result.needs_human_review = False
                result.reason = None
                result.answer_draft = make_live_reply(profile_msg, intent="consequential_action")
                return
            url_mode = "change_address" if latest_ord.status == "confirmed" else None
            confirm_url = rt.build_order_confirm_url(
                latest_ord.order_id,
                mode=url_mode,
                lang="vi" if is_vi else "en",
            )
            reply_msg = (
                f"Dạ, bạn vui lòng cập nhật thông tin cho đơn #{latest_ord.order_id} tại form: {confirm_url}"
                if is_vi
                else f"Please update your details for Order #{latest_ord.order_id} via the form: {confirm_url}"
            )
            result.auto_order = latest_ord.model_dump(mode="json")
            result.intent = "consequential_action"
            result.action_lane = "auto_answer"
            result.incident_logged = False
            result.lead_score = 95
            result.lead_label = "hot"
            result.needs_human_review = False
            result.reason = None
            result.answer_draft = make_live_reply(reply_msg, intent="consequential_action")
            return

        pending_list = await find_viewer_pending_orders(
            rt, clean_handle, include_confirmed_missing_shipping=True
        )
        if not pending_list:
            return

        # Privacy-first: NEVER accept or confirm private phone/address from public live chat;
        # redirect the buyer to their secure /confirm form instead.
        target_ord = pending_list[0]
        is_vi = is_vietnamese_text(payload.text) or is_vietnamese_text(target_ord.notes or "")
        confirm_url = rt.build_order_confirm_url(
            target_ord.order_id,
            lang="vi" if is_vi else "en",
        )
        if is_vi:
            confirm_text = (
                f"Để bảo mật SĐT & địa chỉ, vui lòng không nhắn công khai trên chat. Bạn xác nhận đơn #{target_ord.order_id} tại link riêng: {confirm_url}"
            )
        else:
            confirm_text = (
                f"For your privacy, please do not share your phone/address in public chat. Confirm Order #{target_ord.order_id} securely here: {confirm_url}"
            )

        result.auto_order = target_ord.model_dump(mode="json")
        result.intent = "consequential_action"
        result.action_lane = "auto_answer"
        result.incident_logged = False
        result.lead_score = 95
        result.lead_label = "hot"
        result.needs_human_review = False
        result.reason = None
        result.answer_draft = make_live_reply(confirm_text, intent="consequential_action")


async def update_order_status(
    rt: AppRuntime,
    order_id: str,
    payload: OrderUpdateStatusRequest,
) -> dict[str, Any]:
    safe_order_id = to_safe_id(order_id)
    facade = rt.facade
    async with rt.order_lock:
        target_order: OrderDocument | None = None
        if facade is not None:
            try:
                target_order = await facade.orders.get_by_id(rt.tenant_ctx, safe_order_id)
            except DatabaseError:
                target_order = None
        if target_order is None:
            target_order = next((o for o in rt.live_orders if o.order_id == safe_order_id), None)
        if target_order is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "order_not_found", "message": f"Order {safe_order_id} not found."},
            )

        previous_status = target_order.status
        if previous_status == "cancelled" and payload.status != "cancelled":
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "order_already_cancelled",
                    "message": f"Đơn hàng #{safe_order_id} đã bị hủy và đã hoàn kho, không thể mở lại.",
                },
            )
        target_order.status = payload.status
        if payload.payment_status is not None:
            target_order.payment_status = payload.payment_status
        elif payload.status == "confirmed" and target_order.payment_status == "unpaid":
            target_order.payment_status = "cod"
        elif payload.status == "cancelled" and target_order.payment_status == "unpaid":
            target_order.payment_status = "unpaid"

        if payload.shipping_address is not None:
            target_order.shipping_address = payload.shipping_address[:500]
        if payload.notes is not None:
            target_order.notes = payload.notes[:1000]

        if previous_status != "cancelled" and payload.status == "cancelled":
            for item in target_order.items:
                await _adjust_stock_safe(
                    rt,
                    product_id=item.product_id,
                    delta_on_hand=item.quantity,
                    movement_type="cancel_return",
                    order_id=safe_order_id,
                    session_id=target_order.session_id,
                    reason="Order cancelled by operator",
                )

        if facade is not None:
            try:
                target_order = await facade.orders.upsert_order(rt.tenant_ctx, target_order)
            except DatabaseError as exc:
                logger.warning("Failed to persist status update for order %s: %s", safe_order_id, exc)

        order_dump = rt.sync_live_order(target_order, refresh_comments=True)
        return {"updated": True, "order": order_dump}


async def public_order_summary(
    rt: AppRuntime,
    order_doc: OrderDocument,
    *,
    reveal_sensitive: bool = False,
) -> dict[str, Any]:
    dataset = load_synthetic_data()
    default_stock_by_id = {p.id: p.stock_quantity for p in dataset.products}
    needs_shipping = order_needs_shipping_info(order_doc)
    is_locked = is_order_locked_for_confirm(order_doc)
    locked_qty_pids = _extract_locked_qty_product_ids(order_doc.notes)
    enriched_items: list[dict[str, Any]] = []
    for it in order_doc.items:
        item_dict = it.model_dump(mode="json")
        avail_extra = await rt.get_live_stock(
            it.product_id, default_stock_by_id.get(it.product_id, 20)
        )
        item_dict["available_extra_stock"] = avail_extra
        item_dict["max_quantity"] = max(it.quantity, min(20, avail_extra + it.quantity))
        item_dict["quantity_locked"] = it.product_id in locked_qty_pids
        enriched_items.append(item_dict)

    if reveal_sensitive:
        shipping_display = (
            order_doc.shipping_address
            if not needs_shipping
            else "Pending customer phone & shipping address"
        )
    elif is_locked and not needs_shipping:
        shipping_display = mask_shipping_info(order_doc.shipping_address or "")
    else:
        shipping_display = "Pending customer phone & shipping address"

    order_lang = detect_order_language(order_doc)
    return {
        "order_id": order_doc.order_id,
        "language": order_lang,
        "customer_name": (
            order_doc.customer_name
            if reveal_sensitive
            else mask_handle(order_doc.customer_handle or order_doc.customer_name)
        ),
        "customer_handle": (
            order_doc.customer_handle
            if reveal_sensitive
            else mask_handle(order_doc.customer_handle)
        ),
        "status": order_doc.status,
        "payment_status": order_doc.payment_status,
        "is_locked": is_locked,
        "all_quantities_locked": bool(enriched_items) and all(it["quantity_locked"] for it in enriched_items),
        "can_change_address": order_doc.status == "confirmed" and not needs_shipping,
        "confirm_url": rt.build_order_confirm_url(order_doc.order_id, lang=order_lang),
        "items": enriched_items,
        "subtotal": order_doc.subtotal,
        "shipping_fee": order_doc.shipping_fee,
        "total_amount": order_doc.total_amount,
        "currency": order_doc.currency,
        "needs_shipping_info": needs_shipping,
        "shipping_address": shipping_display,
    }


async def lookup_order_for_confirmation(
    rt: AppRuntime,
    *,
    order_id: str | None = None,
) -> OrderDocument | None:
    facade = rt.facade
    cleaned_oid = (order_id or "").strip().lstrip("#").strip()
    if not cleaned_oid:
        return None
    oid_upper = to_safe_id(cleaned_oid.upper())
    if facade is not None:
        try:
            found = await facade.orders.get_by_id(rt.tenant_ctx, oid_upper)
            if found is not None:
                return found
        except DatabaseError:
            pass
        try:
            all_orders = await facade.orders.list_orders(rt.tenant_ctx, limit=500)
            for o in all_orders:
                if o.order_id.casefold() == cleaned_oid.casefold():
                    return o
        except DatabaseError:
            pass
    for o in rt.live_orders:
        if o.order_id.casefold() == cleaned_oid.casefold():
            return o
    return None


async def confirm_order_from_form(
    rt: AppRuntime,
    payload: OrderConfirmFormRequest,
    *,
    default_source: Literal["web_form"] = "web_form",
    client_ip: str = "unknown",
) -> dict[str, Any]:
    norm_phone = normalize_phone_digits(payload.phone)
    digit_only_phone = re.sub(r"\D+", "", norm_phone)
    if len(digit_only_phone) < 8 or len(digit_only_phone) > 15:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_phone",
                "message": "Vui lòng nhập số điện thoại hợp lệ (8-15 chữ số).",
            },
        )

    clean_addr = re.sub(r"\s+", " ", payload.shipping_address).strip(" ,;:-.")
    if len(clean_addr) < 4:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_address",
                "message": "Vui lòng nhập đầy đủ địa chỉ giao hàng.",
            },
        )

    source_label = payload.source or default_source
    facade = rt.facade

    def _record_auth_failure(order_key: str) -> None:
        retry_after = rt.confirm_fail_limiter.consume(f"{client_ip}::{order_key}")
        if retry_after is not None:
            raise HTTPException(
                status_code=429,
                detail={
                    "code": "too_many_failed_attempts",
                    "message": "Bạn đã nhập sai thông tin xác thực quá nhiều lần. Vui lòng thử lại sau 5 phút.",
                },
                headers={"Retry-After": str(retry_after)},
            )

    async with rt.order_lock:
        target_order = await lookup_order_for_confirmation(rt, order_id=payload.order_id)
        if target_order is None or not rt.verify_confirm_token(
            target_order.order_id, payload.confirm_token
        ):
            _record_auth_failure((payload.order_id or "unknown").strip().upper())
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "invalid_confirm_token",
                    "message": "Mã đơn hàng hoặc mã bảo mật (token) không hợp lệ.",
                },
            )

        if target_order.status == "cancelled":
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "order_cancelled",
                    "message": f"Đơn hàng #{target_order.order_id} đã bị hủy và không thể xác nhận.",
                },
            )

        is_address_change = bool(
            payload.allow_address_change and target_order.status == "confirmed"
        )
        if is_order_locked_for_confirm(target_order) and not is_address_change:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "order_already_confirmed",
                    "message": f"Đơn hàng #{target_order.order_id} đã được xác nhận và khóa, không thể chỉnh sửa hoặc gửi lại.",
                },
            )

        expected_keys = {
            k
            for k in (
                normalize_account_key(target_order.customer_handle),
                normalize_account_key(target_order.customer_name),
            )
            if k
        }

        verified_yt_channel: str | None = None
        verified_challenge: dict[str, Any] | None = None
        if rt.youtube_oauth_client_id:
            if not (payload.youtube_access_token or "").strip():
                _record_auth_failure(target_order.order_id)
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "youtube_oauth_required",
                        "message": "Vui lòng đăng nhập & xác thực chính chủ kênh YouTube trước khi xác nhận đơn.",
                    },
                )
            verified_yt_channel = await verify_youtube_oauth_owner(
                payload.youtube_access_token or "", expected_keys
            )
        else:
            _prune_expired_challenges(rt)
            secret_key = (payload.challenge_secret or "").strip()
            rec = rt.order_verification_challenges.get(secret_key) if secret_key else None
            if (
                rec is None
                or rec.get("order_id") != target_order.order_id
                or rec.get("used")
                or float(rec.get("expires_at", 0.0)) <= time.time()
                or not rec.get("verified")
            ):
                _record_auth_failure(target_order.order_id)
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "live_chat_verification_required",
                        "message": "Chưa xác thực chính chủ! Vui lòng bình luận mã xác thực trong Live Chat YouTube bằng đúng tài khoản đã đặt đơn (không thể tự nhập tên kênh).",
                    },
                )
            verified_challenge = rec
            if is_address_change:
                existing_phone = extract_phone_number(target_order.shipping_address or "")
                existing_digits = re.sub(r"\D+", "", normalize_phone_digits(existing_phone or ""))
                provided_prev_digits = re.sub(
                    r"\D+", "", normalize_phone_digits(payload.previous_phone or "")
                )
                if (
                    not existing_digits
                    or not provided_prev_digits
                    or not hmac.compare_digest(provided_prev_digits, existing_digits)
                ):
                    _record_auth_failure(target_order.order_id)
                    raise HTTPException(
                        status_code=403,
                        detail={
                            "code": "invalid_previous_phone",
                            "message": "Số điện thoại cũ không khớp với đơn hàng này. Không thể đổi địa chỉ giao hàng!",
                        },
                    )

        requested_qty_map: dict[str, int] = {}
        if not is_address_change:
            if payload.item_quantities:
                for pid, raw_q in payload.item_quantities.items():
                    q_int = int(raw_q)
                    if q_int < 1 or q_int > 20:
                        raise HTTPException(
                            status_code=422,
                            detail={
                                "code": "invalid_quantity",
                                "message": "Số lượng mỗi sản phẩm phải từ 1 đến 20.",
                            },
                        )
                    requested_qty_map[str(pid).strip()] = q_int
            elif payload.quantity is not None and len(target_order.items) == 1:
                requested_qty_map[target_order.items[0].product_id] = int(payload.quantity)

        if requested_qty_map:
            locked_qty_pids = _extract_locked_qty_product_ids(target_order.notes)
            dataset = load_synthetic_data()
            default_stock_by_id = {p.id: p.stock_quantity for p in dataset.products}
            planned_deltas: list[tuple[OrderItemSnapshot, int, int]] = []
            for it in target_order.items:
                if it.product_id in requested_qty_map:
                    new_qty = requested_qty_map[it.product_id]
                    if it.product_id in locked_qty_pids and new_qty != it.quantity:
                        raise HTTPException(
                            status_code=409,
                            detail={
                                "code": "quantity_locked",
                                "message": f"Số lượng {it.product_name} đã được chốt cố định ({it.quantity}) theo bình luận trên livestream, không thể thay đổi.",
                            },
                        )
                    delta = new_qty - it.quantity
                    if delta > 0:
                        avail = await rt.get_live_stock(
                            it.product_id, default_stock_by_id.get(it.product_id, 20)
                        )
                        if delta > avail:
                            max_allowed = avail + it.quantity
                            raise HTTPException(
                                status_code=409,
                                detail={
                                    "code": "insufficient_stock",
                                    "message": f"Số lượng {it.product_name} vượt quá tồn kho (tối đa đặt được {max_allowed} sản phẩm).",
                                },
                            )
                    planned_deltas.append((it, new_qty, delta))

            if planned_deltas:
                for it, new_qty, delta in planned_deltas:
                    it.quantity = new_qty
                    it.line_total = round(float(it.unit_price) * new_qty, 2)
                    if delta != 0:
                        await _adjust_stock_safe(
                            rt,
                            product_id=it.product_id,
                            delta_on_hand=-delta,
                            movement_type="form_qty_adjust",
                            order_id=target_order.order_id,
                            session_id=target_order.session_id,
                            reason="Quantity updated via confirmation form",
                        )
                new_subtotal = round(sum(float(it.line_total) for it in target_order.items), 2)
                new_shipping_fee = calculate_shipping_fee(new_subtotal)
                target_order.subtotal = new_subtotal
                target_order.shipping_fee = new_shipping_fee
                target_order.total_amount = round(
                    new_subtotal + new_shipping_fee - float(target_order.discount_amount or 0.0),
                    2,
                )

        target_order.shipping_address = f"{clean_addr} (Phone: {norm_phone})"[:500]
        target_order.status = "confirmed"
        if target_order.payment_status == "unpaid":
            target_order.payment_status = "cod"
        if payload.customer_name and payload.customer_name.strip():
            target_order.customer_name = payload.customer_name.strip()[:256]

        note_parts = [f"[confirmed_via:{source_label}]"]
        if is_address_change:
            note_parts.append("[address_updated]")
        if verified_yt_channel:
            note_parts.append(f"[yt_verified:{verified_yt_channel}]")
        if verified_challenge is not None:
            verified_challenge["used"] = True
            verified_by = str(verified_challenge.get("verified_by") or target_order.customer_handle)
            note_parts.append(f"[live_chat_verified:{verified_by}]")
        if payload.note and payload.note.strip():
            note_parts.append(f"Customer note: {payload.note.strip()}")
        if target_order.notes:
            note_parts.append(target_order.notes)
        target_order.notes = " ".join(note_parts).strip()[:1000]

        if facade is not None:
            try:
                target_order = await facade.orders.upsert_order(rt.tenant_ctx, target_order)
            except DatabaseError as exc:
                logger.warning(
                    "Failed to persist form confirmation for order %s: %s",
                    target_order.order_id,
                    exc,
                )
            if payload.save_as_default:
                await save_customer_default_shipping(
                    rt,
                    customer_id=target_order.customer_id or to_safe_id(f"cust-{target_order.customer_handle.lstrip('@').lower()}"),
                    handle=target_order.customer_handle,
                    display_name=target_order.customer_name,
                    phone=norm_phone,
                    address=clean_addr,
                    extra_tags=("livestream_buyer", "verified_buyer"),
                )

        rt.sync_live_order(target_order, refresh_comments=True)
        return {
            "confirmed": True,
            "source": source_label,
            "order": await public_order_summary(rt, target_order, reveal_sensitive=True),
        }


async def expire_stale_pending_orders(
    rt: AppRuntime,
    *,
    max_age_minutes: float | None = None,
) -> list[dict[str, Any]]:
    """Auto-cancel unconfirmed pending orders past cutoff and restore reserved inventory."""
    cutoff_minutes = (
        float(max_age_minutes)
        if max_age_minutes is not None
        else float(ORDER_PENDING_EXPIRY_MINUTES)
    )
    facade = rt.facade
    now = utc_now()
    expired_orders: list[dict[str, Any]] = []

    async with rt.order_lock:
        candidates: list[OrderDocument] = []
        seen_ids: set[str] = set()
        if facade is not None:
            try:
                db_pending = await facade.orders.list_orders(
                    rt.tenant_ctx, status="pending", limit=500
                )
                for o in db_pending:
                    if o.order_id not in seen_ids:
                        candidates.append(o)
                        seen_ids.add(o.order_id)
            except DatabaseError:
                pass
        for o in rt.live_orders:
            if o.status == "pending" and o.order_id not in seen_ids:
                candidates.append(o)
                seen_ids.add(o.order_id)

        for ord_doc in candidates:
            if not order_needs_shipping_info(ord_doc):
                continue
            created = ord_doc.created_at
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if (now - created).total_seconds() < cutoff_minutes * 60.0:
                continue

            ord_doc.status = "cancelled"
            ord_doc.payment_status = "unpaid"
            exp_tag = f"[auto_expired_pending:{int(cutoff_minutes)}m]"
            if exp_tag not in (ord_doc.notes or ""):
                ord_doc.notes = f"{exp_tag} {ord_doc.notes or ''}".strip()[:1000]

            for item in ord_doc.items:
                await _adjust_stock_safe(
                    rt,
                    product_id=item.product_id,
                    delta_on_hand=item.quantity,
                    movement_type="expiry_return",
                    order_id=ord_doc.order_id,
                    session_id=ord_doc.session_id,
                    reason="Auto-expired unconfirmed pending order",
                )

            if facade is not None:
                try:
                    ord_doc = await facade.orders.upsert_order(rt.tenant_ctx, ord_doc)
                except DatabaseError as exc:
                    logger.warning(
                        "Failed to persist auto-expired order %s: %s",
                        ord_doc.order_id,
                        exc,
                    )
            ord_dump = rt.sync_live_order(ord_doc, refresh_comments=True)
            if ord_dump is not None:
                expired_orders.append(ord_dump)

    return expired_orders
