"""Routes for order listing, status transitions, public /confirm forms, webhooks, and auto-expiry."""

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
                    "items": [o.model_dump(mode="json") for o in orders],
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
            "items": [o.model_dump(mode="json") for o in filtered_orders],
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
    async def get_public_order_form_config() -> dict[str, Any]:
        client_id = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip()
        return {
            "google_oauth_client_id": client_id,
            "requires_google_signin": bool(client_id),
        }

    @router.get("/api/orders/lookup")
    async def lookup_public_order(
        order_id: str | None = Query(default=None),
        customer_handle: str | None = Query(default=None),
    ) -> dict[str, Any]:
        found = await lookup_order_for_confirmation(
            rt, order_id=order_id, customer_handle=customer_handle
        )
        if found is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "order_not_found", "message": "No matching order found."},
            )
        return {"found": True, "order": await public_order_summary(rt, found)}

    @router.get("/api/orders/{order_id}/public")
    async def get_public_order(order_id: str) -> dict[str, Any]:
        found = await lookup_order_for_confirmation(rt, order_id=order_id)
        if found is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "order_not_found", "message": f"Order {order_id} not found."},
            )
        return {"found": True, "order": await public_order_summary(rt, found)}

    @router.get("/api/settings/form-url")
    async def get_form_url_settings() -> dict[str, str]:
        return {
            "public_base_url": rt.form_settings["google_form_url"]
            or rt.form_settings["public_base_url"],
            "sample_confirm_url": rt.build_order_confirm_url("ORD-LIVE-0001"),
        }

    @router.post("/api/settings/form-url")
    async def update_form_url_settings(payload: FormUrlSettingsRequest) -> dict[str, str]:
        cleaned = payload.public_base_url.strip().rstrip("/")
        if not cleaned.startswith(("http://", "https://")):
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_url", "message": "URL must start with http:// or https://"},
            )
        if "docs.google.com/forms" in cleaned or "forms.gle/" in cleaned:
            rt.form_settings["google_form_url"] = cleaned
        else:
            rt.form_settings["google_form_url"] = ""
            rt.form_settings["public_base_url"] = cleaned
        return {
            "public_base_url": rt.form_settings["google_form_url"]
            or rt.form_settings["public_base_url"],
            "sample_confirm_url": rt.build_order_confirm_url("ORD-LIVE-0001"),
        }

    @router.post("/api/orders/confirm")
    async def confirm_order_via_web_form(
        payload: OrderConfirmFormRequest,
    ) -> dict[str, Any]:
        return await confirm_order_from_form(rt, payload, default_source="web_form")

    @router.post("/api/webhooks/google-form/confirm-order")
    async def confirm_order_via_google_form_webhook(
        payload: OrderConfirmFormRequest,
        x_webhook_secret: str | None = Header(default=None, alias="X-Webhook-Secret"),
    ) -> dict[str, Any]:
        expected_secret = os.getenv("GOOGLE_FORM_WEBHOOK_SECRET", "").strip()
        if expected_secret:
            provided = (x_webhook_secret or "").strip()
            if not provided or not hmac.compare_digest(provided, expected_secret):
                raise HTTPException(
                    status_code=401,
                    detail={
                        "code": "invalid_webhook_secret",
                        "message": "Invalid or missing X-Webhook-Secret header.",
                    },
                )
        return await confirm_order_from_form(rt, payload, default_source="google_form")

    return router
