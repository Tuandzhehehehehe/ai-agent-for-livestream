"""Routes for order listing, status transitions, secure /confirm web form, and auto-expiry."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from backend.database import DatabaseError, OrderStatus
from backend.order_service import (
    confirm_order_from_form,
    create_order_verification_challenge,
    create_profile_verification_challenge,
    expire_stale_pending_orders,
    get_order_verification_status,
    get_profile_verification_status,
    get_public_profile_summary,
    lookup_order_for_confirmation,
    public_order_summary,
    update_customer_profile_from_form,
    update_order_status,
)
from backend.schemas import (
    ORDER_PENDING_EXPIRY_MINUTES,
    FormUrlSettingsRequest,
    OrderConfirmFormRequest,
    OrderUpdateStatusRequest,
    OrderVerificationChallengeRequest,
    ProfileChallengeRequest,
    ProfileUpdateRequest,
)

if TYPE_CHECKING:
    from backend.runtime import AppRuntime


def _client_key(request: Request) -> str:
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if forwarded:
        return forwarded
    return request.client.host if request.client else "unknown"


def build_orders_router(rt: AppRuntime) -> APIRouter:
    router = APIRouter(tags=["orders"])

    def _enforce_confirm_rate_limit(request: Request) -> str:
        ip = _client_key(request)
        retry_after = rt.confirm_rate_limiter.consume(ip)
        if retry_after is not None:
            raise HTTPException(
                status_code=429,
                detail={
                    "code": "rate_limited",
                    "message": "Bạn thao tác quá nhanh. Vui lòng thử lại sau ít phút.",
                },
                headers={"Retry-After": str(retry_after)},
            )
        return ip

    @router.get("/api/store/orders")
    async def list_store_orders(
        status: OrderStatus | None = None,
        customer_handle: str | None = None,
    ) -> dict[str, Any]:
        facade = rt.facade
        if facade is not None:
            try:
                orders = await facade.orders.list_orders(
                    rt.tenant_ctx, status=status, customer_handle=customer_handle
                )
                return {
                    "count": len(orders),
                    "storage_mode": "mongodb",
                    "items": [
                        {
                            **o.model_dump(mode="json"),
                            "confirm_url": rt.build_order_confirm_url(o.order_id),
                        }
                        for o in orders
                    ],
                }
            except DatabaseError:
                pass

        filtered_orders = list(rt.live_orders)
        if status is not None:
            filtered_orders = [o for o in filtered_orders if o.status == status]
        if customer_handle:
            handle_norm = customer_handle.strip().casefold()
            filtered_orders = [
                o for o in filtered_orders if o.customer_handle.casefold() == handle_norm
            ]
        return {
            "count": len(filtered_orders),
            "storage_mode": "synthetic_memory",
            "items": [
                {
                    **o.model_dump(mode="json"),
                    "confirm_url": rt.build_order_confirm_url(o.order_id),
                }
                for o in filtered_orders
            ],
        }

    @router.post("/api/store/orders/{order_id}/status")
    @router.patch("/api/store/orders/{order_id}/status")
    async def update_store_order_status(
        order_id: str,
        payload: OrderUpdateStatusRequest,
    ) -> dict[str, Any]:
        return await update_order_status(rt, order_id, payload)

    @router.post("/api/orders/expire-pending")
    async def expire_pending_orders_endpoint(
        max_age_minutes: float | None = Query(default=None, ge=0.0, le=10080.0),
    ) -> dict[str, Any]:
        expired = await expire_stale_pending_orders(rt, max_age_minutes=max_age_minutes)
        return {
            "expired_count": len(expired),
            "expiry_minutes": (
                max_age_minutes
                if max_age_minutes is not None
                else ORDER_PENDING_EXPIRY_MINUTES
            ),
            "expired_orders": expired,
        }

    @router.get("/api/orders/public-config")
    async def get_order_public_config() -> dict[str, Any]:
        client_id = rt.youtube_oauth_client_id
        return {
            "youtube_oauth_client_id": client_id,
            "require_youtube_oauth": bool(client_id),
            "verification_mode": "youtube_oauth" if client_id else "live_chat_otp",
        }

    @router.post("/api/orders/{order_id}/verification-challenge")
    async def create_order_challenge(
        request: Request,
        order_id: str,
        payload: OrderVerificationChallengeRequest,
    ) -> dict[str, Any]:
        _enforce_confirm_rate_limit(request)
        found = await lookup_order_for_confirmation(rt, order_id=order_id)
        if found is None or not rt.verify_confirm_token(found.order_id, payload.confirm_token):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "invalid_confirm_token",
                    "message": "Mã đơn hàng hoặc mã bảo mật (token) không hợp lệ.",
                },
            )
        return create_order_verification_challenge(rt, found)

    @router.get("/api/orders/{order_id}/verification-status")
    async def check_order_challenge_status(
        order_id: str,
        token: str = Query(..., min_length=8),
        challenge_secret: str = Query(..., min_length=8),
    ) -> dict[str, Any]:
        found = await lookup_order_for_confirmation(rt, order_id=order_id)
        if found is None or not rt.verify_confirm_token(found.order_id, token):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "invalid_confirm_token",
                    "message": "Mã đơn hàng hoặc mã bảo mật (token) không hợp lệ.",
                },
            )
        return get_order_verification_status(rt, found.order_id, challenge_secret)

    @router.get("/api/orders/lookup")
    async def lookup_public_order(
        request: Request,
        order_id: str = Query(..., min_length=1),
        token: str = Query(..., min_length=8),
    ) -> dict[str, Any]:
        _enforce_confirm_rate_limit(request)
        found = await lookup_order_for_confirmation(rt, order_id=order_id)
        if found is None or not rt.verify_confirm_token(found.order_id, token):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "invalid_confirm_token",
                    "message": "Mã đơn hàng hoặc mã bảo mật (token) không hợp lệ.",
                },
            )
        return {"found": True, "order": await public_order_summary(rt, found)}

    @router.get("/api/orders/{order_id}/public")
    async def get_public_order(
        request: Request,
        order_id: str,
        token: str = Query(..., min_length=8),
    ) -> dict[str, Any]:
        _enforce_confirm_rate_limit(request)
        found = await lookup_order_for_confirmation(rt, order_id=order_id)
        if found is None or not rt.verify_confirm_token(found.order_id, token):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "invalid_confirm_token",
                    "message": "Mã đơn hàng hoặc mã bảo mật (token) không hợp lệ.",
                },
            )
        return {"found": True, "order": await public_order_summary(rt, found)}

    @router.post("/api/orders/confirm")
    async def confirm_order_via_web_form(
        request: Request,
        payload: OrderConfirmFormRequest,
    ) -> dict[str, Any]:
        client_ip = _enforce_confirm_rate_limit(request)
        return await confirm_order_from_form(
            rt,
            payload,
            client_ip=client_ip,
        )

    @router.get("/profile", response_class=HTMLResponse)
    async def profile_update_page() -> HTMLResponse:
        form_path = Path(__file__).resolve().parents[1] / "profile_update_form.html"
        return HTMLResponse(content=form_path.read_text(encoding="utf-8"))

    @router.get("/api/profile/lookup")
    async def lookup_public_profile(
        request: Request,
        handle: str = Query(..., min_length=1),
        token: str = Query(..., min_length=8),
    ) -> dict[str, Any]:
        _enforce_confirm_rate_limit(request)
        if not rt.verify_profile_token(handle, token):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "invalid_profile_token",
                    "message": "Link cập nhật hồ sơ không hợp lệ hoặc thiếu mã bảo mật.",
                },
            )
        return {"found": True, "profile": await get_public_profile_summary(rt, handle)}

    @router.post("/api/profile/verification-challenge")
    async def create_profile_challenge(
        request: Request,
        payload: ProfileChallengeRequest,
    ) -> dict[str, Any]:
        _enforce_confirm_rate_limit(request)
        if not rt.verify_profile_token(payload.handle, payload.profile_token):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "invalid_profile_token",
                    "message": "Link cập nhật hồ sơ không hợp lệ.",
                },
            )
        return create_profile_verification_challenge(rt, payload.handle)

    @router.get("/api/profile/verification-status")
    async def check_profile_challenge_status(
        handle: str = Query(..., min_length=1),
        token: str = Query(..., min_length=8),
        challenge_secret: str = Query(..., min_length=8),
    ) -> dict[str, Any]:
        if not rt.verify_profile_token(handle, token):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "invalid_profile_token",
                    "message": "Link cập nhật hồ sơ không hợp lệ.",
                },
            )
        return get_profile_verification_status(rt, handle, challenge_secret)

    @router.post("/api/profile/update")
    async def update_profile_via_web_form(
        request: Request,
        payload: ProfileUpdateRequest,
    ) -> dict[str, Any]:
        client_ip = _enforce_confirm_rate_limit(request)
        return await update_customer_profile_from_form(
            rt,
            payload,
            client_ip=client_ip,
        )

    @router.get("/api/settings/form-url")
    async def get_form_url_settings() -> dict[str, str]:
        return {
            "public_base_url": rt.form_settings["public_base_url"],
            "sample_confirm_url": rt.build_order_confirm_url("ORD-LIVE-0001"),
        }

    @router.post("/api/settings/form-url")
    async def update_form_url_settings(payload: FormUrlSettingsRequest) -> dict[str, str]:
        cleaned = payload.public_base_url.strip().rstrip("/")
        if not cleaned.startswith(("http://", "https://")):
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "invalid_base_url",
                    "message": "Vui lòng nhập URL hợp lệ bắt đầu bằng http:// hoặc https:// (VD: https://your-tunnel.trycloudflare.com).",
                },
            )
        rt.form_settings["public_base_url"] = cleaned
        return {
            "public_base_url": rt.form_settings["public_base_url"],
            "sample_confirm_url": rt.build_order_confirm_url("ORD-LIVE-0001"),
        }

    return router
