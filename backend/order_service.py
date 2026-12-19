"""Closed-loop livestream order lifecycle: auto-order, merging, confirmation, and auto-expiry."""

from __future__ import annotations

from datetime import timezone
import logging
import re
from typing import TYPE_CHECKING, Any, Literal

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
    AnswerSourceResponse,
    ClassifiedLiveComment,
    LiveCommentPayload,
    OrderConfirmFormRequest,
    OrderUpdateStatusRequest,
)

if TYPE_CHECKING:
    from backend.runtime import AppRuntime

logger = logging.getLogger(__name__)

_FREESHIP_THRESHOLD = 30.0
_STANDARD_SHIPPING_FEE = 4.99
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


def _youtube_handle_matches_email(handle_or_name: str, email: str) -> bool:
    """Match verified Google email local-part against YouTube @handle (tolerating YouTube's random -xxx suffix)."""
    if not email or "@" not in email or not handle_or_name:
        return False
    email_local = email.split("@", 1)[0].strip().casefold()
    email_key = normalize_account_key(email_local)
    if not email_key:
        return False
    raw_handle = handle_or_name.strip().lstrip("@").casefold()
    handle_key = normalize_account_key(raw_handle)
    if handle_key == email_key:
        return True
    # Strip YouTube's auto-generated suffix like "-d8c" or "-gc7jy" (e.g. @MinhDuyHoang-d8c vs minhduyhoang9118@gmail.com)
    stripped_handle = re.sub(r"-[a-z0-9]{2,6}$", "", raw_handle)
    base_handle_key = normalize_account_key(stripped_handle)
    email_alpha = re.sub(r"\d+$", "", email_key)
    handle_alpha = re.sub(r"\d+$", "", base_handle_key)
    if base_handle_key and base_handle_key == email_key:
        return True
    if len(handle_alpha) >= 6 and handle_alpha == email_alpha:
        return True
    return False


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
    if order_attempt.phone or order_attempt.shipping_address:
        apply_shipping_update_to_order(
            rt, merge_target, order_attempt.phone, order_attempt.shipping_address, comment_id
        )
    tag_merge = f"[merged_order] [comment_id:{comment_id}]"
    if tag_merge not in (merge_target.notes or ""):
        merge_target.notes = f"{tag_merge} {merge_target.notes or ''}".strip()[:1000]

    rt.sync_live_order(merge_target)
    if rt.facade is not None:
        try:
            await rt.facade.orders.upsert_order(rt.tenant_ctx, merge_target)
        except DatabaseError as exc:
            logger.warning("Failed to persist merged order %s: %s", merge_target.order_id, exc)
    if order_attempt.phone and order_attempt.shipping_address:
        await save_customer_default_shipping(
            rt,
            customer_id=customer_id,
            handle=clean_handle,
            display_name=clean_name,
            phone=order_attempt.phone,
            address=order_attempt.shipping_address,
        )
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
    eff_phone = order_attempt.phone
    eff_addr = order_attempt.shipping_address
    if not (eff_phone and eff_addr):
        saved_phone, saved_addr, _ = await get_customer_saved_shipping(
            rt, customer_id, clean_handle
        )
        if saved_phone and saved_addr:
            eff_phone = eff_phone or saved_phone
            eff_addr = eff_addr or saved_addr
            was_returning_auto_confirmed = True

    has_shipping_details = bool(eff_phone and eff_addr)
    order_status: OrderStatus = "confirmed" if has_shipping_details else "pending"
    pay_status: PaymentStatus = "cod" if has_shipping_details else "unpaid"
    if has_shipping_details:
        ship_addr = f"{eff_addr} (Phone: {eff_phone})"
    elif eff_addr:
        ship_addr = f"{eff_addr} (Phone: pending)"
    elif eff_phone:
        ship_addr = f"Pending shipping address (Phone: {eff_phone})"
    else:
        ship_addr = "Pending customer phone & shipping address"

    returning_tag = "[returning_auto_confirmed] " if was_returning_auto_confirmed else ""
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
        notes=f"{returning_tag}[comment_id:{comment_id}] Auto-order from comment: {raw_text[:200]}",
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

    if order_attempt.phone and order_attempt.shipping_address:
        await save_customer_default_shipping(
            rt,
            customer_id=customer_id,
            handle=clean_handle,
            display_name=clean_name,
            phone=order_attempt.phone,
            address=order_attempt.shipping_address,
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
        product_summary=items_desc,
        customer_handle=order_doc.customer_handle,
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
            order_doc = apply_shipping_update_to_order(
                rt, existing_dup, order_attempt.phone, order_attempt.shipping_address, result.comment_id
            )
            if rt.facade is not None:
                try:
                    await rt.facade.orders.upsert_order(rt.tenant_ctx, order_doc)
                except DatabaseError as exc:
                    logger.warning("Failed to update duplicate order %s: %s", order_doc.order_id, exc)
            if order_attempt.phone and order_attempt.shipping_address:
                await save_customer_default_shipping(
                    rt,
                    customer_id=customer_id,
                    handle=clean_handle,
                    display_name=clean_name,
                    phone=order_attempt.phone,
                    address=order_attempt.shipping_address,
                )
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
        result.auto_order = order_doc.model_dump(mode="json")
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
            r"(?:đổi\s+địa\s+chỉ|doi\s+dia\s+chi|địa\s+chỉ\s+khác|dia\s+chi\s+khac|sửa\s+địa\s+chỉ|sua\s+dia\s+chi|change\s+(?:my\s+)?(?:shipping\s+)?address|different\s+address|update\s+(?:my\s+)?address)",
            payload.text,
            flags=re.IGNORECASE,
        )
    )
    if not (follow_phone or follow_addr or maybe_standalone_addr or asks_change_address):
        return

    async with rt.order_lock:
        clean_handle = payload.sender.strip() or "@viewer"
        if asks_change_address and not (follow_phone or follow_addr):
            latest_ord = await find_viewer_mergeable_order(rt, clean_handle)
            if latest_ord is None:
                return
            is_vi = is_vietnamese_text(payload.text)
            confirm_url = rt.build_order_confirm_url(
                latest_ord.order_id,
                product_summary=", ".join(f"{it.quantity}x {it.product_name}" for it in latest_ord.items),
                customer_handle=latest_ord.customer_handle,
            )
            link_part = (
                f" Bạn vui lòng điền địa chỉ mới tại Google Form: {confirm_url}"
                if confirm_url
                else " Bạn vui lòng nhắn trực tiếp SĐT + địa chỉ mới tại đây để shop cập nhật nhé!"
            )
            reply_msg = (
                f"Dạ, để đổi địa chỉ giao cho đơn #{latest_ord.order_id},{link_part}"
                if is_vi
                else (
                    f"To update the shipping address for Order #{latest_ord.order_id}, please submit the Google Form: {confirm_url}"
                    if confirm_url
                    else f"To update the shipping address for Order #{latest_ord.order_id}, please reply with your new phone & address."
                )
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
        if not pending_list and asks_change_address:
            mergeable = await find_viewer_mergeable_order(rt, clean_handle)
            if mergeable is not None:
                pending_list = [mergeable]
        if not pending_list:
            return

        if maybe_standalone_addr and not follow_addr:
            follow_addr = payload.text.strip(" ,;:-.")

        target_ord = apply_shipping_update_to_order(
            rt, pending_list[0], follow_phone, follow_addr, result.comment_id
        )
        if rt.facade is not None:
            try:
                await rt.facade.orders.upsert_order(rt.tenant_ctx, target_ord)
            except DatabaseError as exc:
                logger.warning(
                    "Failed to persist follow-up shipping update for %s: %s",
                    target_ord.order_id,
                    exc,
                )

        if target_ord.status == "confirmed":
            saved_p = extract_phone_number(target_ord.shipping_address or "")
            saved_a = re.sub(
                r"\s*\(Phone:[^)]*\)\s*$", "", target_ord.shipping_address or ""
            ).strip()
            if saved_p and saved_a and not saved_a.lower().startswith("pending"):
                await save_customer_default_shipping(
                    rt,
                    customer_id=target_ord.customer_id or to_safe_id(f"cust-{clean_handle.lstrip('@').lower()}"),
                    handle=clean_handle,
                    display_name=target_ord.customer_name,
                    phone=saved_p,
                    address=saved_a,
                )

        is_vi = is_vietnamese_text(payload.text) or is_vietnamese_text(target_ord.notes or "")
        items_desc = ", ".join(f"{it.quantity}x {it.product_name}" for it in target_ord.items)
        if is_vi:
            status_note = (
                "Đã xác nhận thông tin giao hàng COD."
                if target_ord.status == "confirmed"
                else (
                    "Vui lòng bổ sung SĐT (VD: o912 345 678 để tránh YouTube ẩn tin)."
                    if "(Phone: pending)" in (target_ord.shipping_address or "")
                    else "Vui lòng bổ sung địa chỉ nhận hàng."
                )
            )
            confirm_text = (
                f"Đã cập nhật đơn #{target_ord.order_id} ({items_desc}, tổng ${target_ord.total_amount:.2f}). {status_note}"
            )
        else:
            status_note = (
                "Confirmed COD with shipping details."
                if target_ord.status == "confirmed"
                else (
                    "Please reply with phone (e.g. o912 345 678 to avoid YouTube filter)."
                    if "(Phone: pending)" in (target_ord.shipping_address or "")
                    else "Please reply with your shipping address."
                )
            )
            confirm_text = (
                f"Updated Order #{target_ord.order_id} ({items_desc}, total ${target_ord.total_amount:.2f}). {status_note}"
            )

        result.auto_order = target_ord.model_dump(mode="json")
        result.intent = "consequential_action"
        result.action_lane = "auto_answer"
        result.incident_logged = False
        result.lead_score = 98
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
    enriched_items: list[dict[str, Any]] = []
    for it in order_doc.items:
        item_dict = it.model_dump(mode="json")
        avail_extra = await rt.get_live_stock(
            it.product_id, default_stock_by_id.get(it.product_id, 20)
        )
        item_dict["available_extra_stock"] = avail_extra
        item_dict["max_quantity"] = max(it.quantity, min(20, avail_extra + it.quantity))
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

    return {
        "order_id": order_doc.order_id,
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
        "can_change_address": order_doc.status == "confirmed" and not needs_shipping,
        "confirm_url": rt.build_order_confirm_url(order_doc.order_id),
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
    customer_handle: str | None = None,
    customer_email: str | None = None,
) -> OrderDocument | None:
    facade = rt.facade
    cleaned_oid = (order_id or "").strip().lstrip("#").strip()
    if cleaned_oid:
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

    cleaned_handle = (customer_handle or "").strip()
    cleaned_email = (customer_email or "").strip().lower()
    email_key = normalize_account_key(cleaned_email.split("@", 1)[0]) if "@" in cleaned_email else ""
    bound_handles_for_email: set[str] = set()
    if cleaned_email and facade is not None:
        try:
            all_custs = await facade.customers.list_customers(rt.tenant_ctx, limit=500)
            for cust in all_custs:
                if (cust.default_email or "").strip().lower() == cleaned_email:
                    bound_handles_for_email.add(normalize_account_key(cust.platform_user_handle))
        except Exception:
            pass
    if cleaned_handle or email_key or bound_handles_for_email:
        norm_no_at = cleaned_handle.lstrip("@").casefold()
        norm_handle_key = normalize_account_key(cleaned_handle)

        def _owner_matches(o: OrderDocument) -> bool:
            if cleaned_handle and (
                o.customer_handle.lstrip("@").casefold() == norm_no_at
                or o.customer_name.lstrip("@").casefold() == norm_no_at
                or (norm_handle_key and normalize_account_key(o.customer_handle) == norm_handle_key)
            ):
                return True
            if bound_handles_for_email and normalize_account_key(o.customer_handle) in bound_handles_for_email:
                return True
            if email_key:
                if (
                    _youtube_handle_matches_email(o.customer_handle, cleaned_email)
                    or _youtube_handle_matches_email(o.customer_name, cleaned_email)
                ):
                    return True
                if cleaned_email and f"[buyer_email:{cleaned_email}]" in (o.notes or "").lower():
                    return True
            return False

        def _is_open_for_confirm(o: OrderDocument) -> bool:
            return o.status == "pending" or (
                o.status == "confirmed" and order_needs_shipping_info(o)
            )

        candidates: list[OrderDocument] = []
        seen_ids: set[str] = set()
        if facade is not None:
            try:
                db_orders = await facade.orders.list_orders(rt.tenant_ctx, limit=500)
                for o in db_orders:
                    if _owner_matches(o) and o.order_id not in seen_ids:
                        candidates.append(o)
                        seen_ids.add(o.order_id)
            except DatabaseError:
                pass
        for o in rt.live_orders:
            if _owner_matches(o) and o.order_id not in seen_ids:
                candidates.append(o)
                seen_ids.add(o.order_id)

        open_candidates = [o for o in candidates if _is_open_for_confirm(o)]
        if open_candidates:
            return open_candidates[0]
        active_candidates = [o for o in candidates if o.status != "cancelled"]
        if active_candidates:
            return active_candidates[0]
    return None


async def confirm_order_from_form(
    rt: AppRuntime,
    payload: OrderConfirmFormRequest,
    *,
    default_source: Literal["google_form"] = "google_form",
) -> dict[str, Any]:
    verified_email: str | None = (payload.customer_email or "").strip().lower() or None
    if (
        not (payload.order_id or "").strip()
        and not (payload.customer_handle or "").strip()
        and not verified_email
    ):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "missing_order_identifier",
                "message": "Không xác định được tài khoản đặt hàng. Vui lòng bật Thu thập Email Google đã xác minh trên Google Form.",
            },
        )

    norm_phone = normalize_phone_digits(payload.phone)
    digit_only_phone = re.sub(r"\D+", "", norm_phone)
    if len(digit_only_phone) < 8 or len(digit_only_phone) > 15:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_phone",
                "message": "Please enter a valid phone number (8-15 digits).",
            },
        )

    clean_addr = re.sub(r"\s+", " ", payload.shipping_address).strip(" ,;:-.")
    if len(clean_addr) < 4:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_address",
                "message": "Please enter a complete shipping address.",
            },
        )

    source_label = payload.source or default_source
    facade = rt.facade
    async with rt.order_lock:
        target_order = await lookup_order_for_confirmation(
            rt,
            order_id=payload.order_id,
            customer_handle=payload.customer_handle,
            customer_email=verified_email,
        )
        if target_order is None:
            if verified_email:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "unauthorized_google_account",
                        "message": f"Tài khoản Google ({verified_email}) không khớp với tài khoản đã bình luận đặt hàng trên livestream!",
                    },
                )
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "order_not_found",
                    "message": "No matching livestream order found. Please check your Order ID or YouTube @handle.",
                },
            )
        if verified_email and "@" in verified_email:
            _, _, bound_email = await get_customer_saved_shipping(
                rt, target_order.customer_id or "", target_order.customer_handle
            )
            bound_email_norm = (bound_email or "").strip().lower()
            stored_email_match = (
                (bound_email_norm and bound_email_norm == verified_email)
                or f"[buyer_email:{verified_email}]" in (target_order.notes or "").lower()
            )
            handle_match = _youtube_handle_matches_email(
                target_order.customer_handle, verified_email
            ) or _youtube_handle_matches_email(
                target_order.customer_name, verified_email
            )
            # If this YouTube channel is ALREADY bound to a different Google email -> strictly block!
            if bound_email_norm and bound_email_norm != verified_email:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "unauthorized_google_account",
                        "message": f"Tài khoản Google ({verified_email}) không khớp với email đã liên kết của kênh {target_order.customer_handle}!",
                    },
                )
            # If not bound yet, require either handle-email match OR explicit matching customer_handle on 1st-time bind
            explicit_handle_match = bool(
                payload.customer_handle
                and normalize_account_key(payload.customer_handle)
                == normalize_account_key(target_order.customer_handle)
            )
            if not stored_email_match and not handle_match and not explicit_handle_match:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "unauthorized_google_account",
                        "message": f"Tài khoản Google ({verified_email}) không khớp với chủ đơn hàng #{target_order.order_id}!",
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
        if payload.confirm_token is not None and payload.confirm_token.strip():
            if not rt.verify_confirm_token(target_order.order_id, payload.confirm_token):
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "invalid_confirm_token",
                        "message": "Mã bảo mật (token) không hợp lệ. Vui lòng mở đúng link xác nhận đơn hàng của bạn.",
                    },
                )

        if payload.verify_handle is not None and payload.verify_handle.strip():
            expected_keys = {
                k
                for k in (
                    normalize_account_key(target_order.customer_handle),
                    normalize_account_key(target_order.customer_name),
                )
                if k
            }
            provided_key = normalize_account_key(payload.verify_handle)
            if not provided_key or provided_key not in expected_keys:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "unauthorized_buyer_handle",
                        "message": "Tên kênh YouTube (@handle) không khớp với tài khoản đã đặt đơn này. Chỉ chính chủ đơn hàng mới được xác nhận hoặc đổi địa chỉ!",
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

        verified_email: str | None = (payload.customer_email or "").strip().lower() or None

        requested_qty_map: dict[str, int] = {}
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
            dataset = load_synthetic_data()
            default_stock_by_id = {p.id: p.stock_quantity for p in dataset.products}
            planned_deltas: list[tuple[OrderItemSnapshot, int, int]] = []
            for it in target_order.items:
                if it.product_id in requested_qty_map:
                    new_qty = requested_qty_map[it.product_id]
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
        if verified_email:
            note_parts.append(f"[buyer_email:{verified_email}]")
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
                    email=verified_email,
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
