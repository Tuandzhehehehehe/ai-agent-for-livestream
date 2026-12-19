"""Routes for order listing, status transitions, Google Form settings & webhook, and auto-expiry."""

from __future__ import annotations

import hmac
import os
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Header, HTTPException, Query

from backend.database import DatabaseError, OrderStatus
from backend.order_service import (
    confirm_order_from_form,
    expire_stale_pending_orders,
    lookup_order_for_confirmation,
    public_order_summary,
    update_order_status,
)
from backend.schemas import (
    ORDER_PENDING_EXPIRY_MINUTES,
    FormUrlSettingsRequest,
    OrderConfirmFormRequest,
    OrderUpdateStatusRequest,
)

if TYPE_CHECKING:
    from backend.runtime import AppRuntime


def build_orders_router(rt: AppRuntime) -> APIRouter:
    router = APIRouter(tags=["orders"])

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

    @router.get("/api/orders/lookup")
    async def lookup_public_order(
        order_id: str | None = Query(default=None),
        customer_handle: str | None = Query(default=None),
        token: str | None = Query(default=None),
        from_web: bool = Query(default=False),
    ) -> dict[str, Any]:
        found = await lookup_order_for_confirmation(
            rt, order_id=order_id, customer_handle=customer_handle
        )
        if found is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "order_not_found", "message": "No matching order found."},
            )
        if token is not None and token.strip():
            if not rt.verify_confirm_token(found.order_id, token):
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "invalid_confirm_token",
                        "message": "Mã bảo mật (token) của link đơn hàng không hợp lệ. Không thể truy cập đơn hàng của người khác.",
                    },
                )
        elif from_web and order_id and not customer_handle:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "missing_confirm_token",
                    "message": "Link xác nhận thiếu mã bảo mật (token). Vui lòng mở đúng link có ?token=... hoặc tra cứu bằng @handle của bạn.",
                },
            )
        return {"found": True, "order": await public_order_summary(rt, found)}

    @router.get("/api/orders/{order_id}/public")
    async def get_public_order(
        order_id: str,
        token: str | None = Query(default=None),
        from_web: bool = Query(default=False),
    ) -> dict[str, Any]:
        found = await lookup_order_for_confirmation(rt, order_id=order_id)
        if found is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "order_not_found", "message": f"Order {order_id} not found."},
            )
        if token is not None and token.strip():
            if not rt.verify_confirm_token(found.order_id, token):
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "invalid_confirm_token",
                        "message": "Mã bảo mật (token) của link đơn hàng không hợp lệ.",
                    },
                )
        elif from_web:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "missing_confirm_token",
                    "message": "Link xác nhận thiếu mã bảo mật (token). Không thể truy cập bằng mã đơn đoán ngẫu nhiên.",
                },
            )
        return {"found": True, "order": await public_order_summary(rt, found)}

    @router.get("/api/settings/form-url")
    async def get_form_url_settings() -> dict[str, str]:
        return {
            "public_base_url": rt.form_settings["google_form_url"],
            "sample_confirm_url": rt.build_order_confirm_url("ORD-LIVE-0001"),
        }

    @router.post("/api/settings/form-url")
    async def update_form_url_settings(payload: FormUrlSettingsRequest) -> dict[str, str]:
        cleaned = payload.public_base_url.strip().rstrip("/")
        if not cleaned.startswith(("http://", "https://")) or (
            "docs.google.com/forms" not in cleaned and "forms.gle/" not in cleaned
        ):
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "invalid_google_form_url",
                    "message": "Vui lòng nhập link Google Form hợp lệ (https://docs.google.com/forms/... hoặc https://forms.gle/...).",
                },
            )
        rt.form_settings["google_form_url"] = cleaned
        return {
            "public_base_url": rt.form_settings["google_form_url"],
            "sample_confirm_url": rt.build_order_confirm_url("ORD-LIVE-0001"),
        }

    def _verify_webhook_secret(env_var: str, provided_secret: str | None, header_label: str) -> None:
        expected_secret = os.getenv(env_var, "").strip()
        if expected_secret:
            provided = (provided_secret or "").strip()
            if not provided or not hmac.compare_digest(provided, expected_secret):
                raise HTTPException(
                    status_code=401,
                    detail={
                        "code": "invalid_webhook_secret",
                        "message": f"Invalid or missing {header_label} header.",
                    },
                )

    @router.post("/api/webhooks/google-form/confirm-order")
    async def confirm_order_via_google_form_webhook(
        payload: OrderConfirmFormRequest,
        x_webhook_secret: str | None = Header(default=None, alias="X-Webhook-Secret"),
    ) -> dict[str, Any]:
        _verify_webhook_secret("GOOGLE_FORM_WEBHOOK_SECRET", x_webhook_secret, "X-Webhook-Secret")
        return await confirm_order_from_form(rt, payload, default_source="google_form")

    return router
