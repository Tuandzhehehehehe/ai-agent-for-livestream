"""Routes for the 5-module TPos Reporting System (overview, CSV UTF-8 BOM exports, A4 print)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Query
from fastapi.responses import HTMLResponse, Response

from backend.reporting_service import (
    build_tpos_report,
    export_cod_orders_csv,
    export_inventory_ledger_csv,
    export_product_revenue_csv,
    render_printable_a4_report_html,
)

if TYPE_CHECKING:
    from backend.runtime import AppRuntime


def build_reports_router(rt: AppRuntime) -> APIRouter:
    router = APIRouter(tags=["reports"])

    async def _compute_report(
        *,
        date_range: str,
        start_date: str | None,
        end_date: str | None,
        session_id_filter: str | None,
    ) -> dict[str, Any]:
        return await build_tpos_report(
            rt.facade,
            rt.tenant_ctx,
            fallback_orders=rt.live_orders,
            fallback_comments=list(rt.recent_comments),
            in_memory_stock_sold=rt.in_memory_stock_sold,
            date_range=date_range,
            start_date=start_date,
            end_date=end_date,
            session_id=session_id_filter,
        )

    @router.get("/api/reports/tpos/overview")
    async def get_tpos_report_overview(
        date_range: str = Query(default="all"),
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        session_id_filter: str | None = Query(default=None, alias="session_id"),
    ) -> dict[str, Any]:
        report = await _compute_report(
            date_range=date_range,
            start_date=start_date,
            end_date=end_date,
            session_id_filter=session_id_filter,
        )
        return {k: v for k, v in report.items() if k != "raw_orders"}

    @router.get("/api/reports/tpos/export/cod-orders.csv")
    async def download_cod_orders_csv(
        date_range: str = Query(default="all"),
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        session_id_filter: str | None = Query(default=None, alias="session_id"),
        status_filter: str | None = Query(default=None, alias="status"),
    ) -> Response:
        report = await _compute_report(
            date_range=date_range,
            start_date=start_date,
            end_date=end_date,
            session_id_filter=session_id_filter,
        )
        clean_status = (status_filter or "").strip().lower()
        suffix = f"_{clean_status}" if clean_status and clean_status != "all" else ""
        return Response(
            content=export_cod_orders_csv(report, status_filter=clean_status or None),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="tpos_cod_orders{suffix}.csv"'
            },
        )

    @router.get("/api/reports/tpos/export/product-revenue.csv")
    async def download_product_revenue_csv(
        date_range: str = Query(default="all"),
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        session_id_filter: str | None = Query(default=None, alias="session_id"),
    ) -> Response:
        report = await _compute_report(
            date_range=date_range,
            start_date=start_date,
            end_date=end_date,
            session_id_filter=session_id_filter,
        )
        return Response(
            content=export_product_revenue_csv(report),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="tpos_product_revenue.csv"'},
        )

    @router.get("/api/reports/tpos/export/inventory-ledger.csv")
    async def download_inventory_ledger_csv(
        date_range: str = Query(default="all"),
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        session_id_filter: str | None = Query(default=None, alias="session_id"),
    ) -> Response:
        report = await _compute_report(
            date_range=date_range,
            start_date=start_date,
            end_date=end_date,
            session_id_filter=session_id_filter,
        )
        return Response(
            content=export_inventory_ledger_csv(report),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="tpos_inventory_ledger.csv"'},
        )

    @router.get("/reports/print", response_class=HTMLResponse)
    async def serve_printable_tpos_report(
        date_range: str = Query(default="all"),
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        session_id_filter: str | None = Query(default=None, alias="session_id"),
    ) -> HTMLResponse:
        report = await _compute_report(
            date_range=date_range,
            start_date=start_date,
            end_date=end_date,
            session_id_filter=session_id_filter,
        )
        return HTMLResponse(render_printable_a4_report_html(report))

    return router
