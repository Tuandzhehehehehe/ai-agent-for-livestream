"""Routes for order listing, status transitions, public /confirm forms, webhooks, and auto-expiry."""

from __future__ import annotations

import hmac
import os
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import Response

from backend.database import DatabaseError, OrderStatus
from backend.order_service import (
    confirm_order_from_form,
    expire_stale_pending_orders,
    lookup_order_for_confirmation,
    public_order_summary,
    update_order_status,
)
from backend.qr_generator import render_qr_svg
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

    @router.get("/api/orders/qr.svg")
    async def get_confirm_qr_svg(
        order_id: str | None = Query(default=None),
    ) -> Response:
        """Render a crisp offline SVG QR code pointing to the public /confirm URL (for OBS & TV viewers)."""
        if order_id and order_id.strip():
            target_url = rt.build_order_confirm_url(order_id.strip())
        else:
            custom_gf = rt.form_settings.get("google_form_url", "").strip()
            if custom_gf:
                target_url = custom_gf
            else:
                base = (
                    rt.form_settings.get("public_base_url", "http://127.0.0.1:8000")
                    .strip()
                    .rstrip("/")
                    or "http://127.0.0.1:8000"
                )
                target_url = base if "/confirm" in base else f"{base}/confirm"
        svg = render_qr_svg(target_url, box_size=8, quiet_zone=3)
        return Response(content=svg, media_type="image/svg+xml")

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
        _verify_webhook_secret("GOOGLE_FORM_WEBHOOK_SECRET", x_webhook_secret, "X-Webhook-Secret")
        return await confirm_order_from_form(rt, payload, default_source="google_form")

    @router.post("/api/webhooks/zalo/confirm-order")
    async def confirm_order_via_zalo_miniapp_webhook(
        payload: OrderConfirmFormRequest,
        x_zalo_webhook_secret: str | None = Header(default=None, alias="X-Zalo-Webhook-Secret"),
    ) -> dict[str, Any]:
        """Tier 3 Vietnam Market Webhook: receive 1-tap verified phone from Zalo Mini App getPhoneNumber."""
        _verify_webhook_secret(
            "ZALO_WEBHOOK_SECRET", x_zalo_webhook_secret, "X-Zalo-Webhook-Secret"
        )
        return await confirm_order_from_form(rt, payload, default_source="zalo_miniapp")

    return router
