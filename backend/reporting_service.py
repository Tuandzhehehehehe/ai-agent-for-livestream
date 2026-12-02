"""TPos-style 5-module Livestream Reporting Service (Sales/Profit, COD Reconciliation,
Products & Inventory Ledger, Engagement/CRM/Bom-hang Risk, CSV UTF-8 BOM & A4 Print Report)."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from ai.data import load_synthetic_data
from ai.operations import SimulatedComment, summarize_session
from backend.database.contracts import StoreDatabaseFacade
from backend.database.models import (
    CustomerDocument,
    InventoryDocument,
    LivestreamCommentDocument,
    OrderDocument,
    ProductDocument,
    TenantContext,
    utc_now,
)
from backend.database.mongodb import DatabaseError
from backend.reporting_exports import (
    STATUS_LABELS_VI,
    export_cod_orders_csv,
    export_inventory_ledger_csv,
    export_product_revenue_csv,
    render_printable_a4_report_html,
)

VALID_REVENUE_STATUSES = frozenset({"confirmed", "packing", "shipped", "delivered"})

__all__ = [
    "STATUS_LABELS_VI",
    "VALID_REVENUE_STATUSES",
    "build_tpos_report",
    "export_cod_orders_csv",
    "export_inventory_ledger_csv",
    "export_product_revenue_csv",
    "render_printable_a4_report_html",
]


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_date_bounds(
    date_range: str,
    start_date: str | None,
    end_date: str | None,
) -> tuple[datetime | None, datetime | None]:
    now = utc_now()
    rng = (date_range or "all").strip().lower()
    if rng == "today":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return start, now + timedelta(days=1)
    if rng == "7d":
        return now - timedelta(days=7), now + timedelta(days=1)
    if rng == "month":
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return start, now + timedelta(days=1)
    if rng == "custom":
        s_dt: datetime | None = None
        e_dt: datetime | None = None
        if start_date:
            try:
                s_dt = datetime.fromisoformat(start_date.strip()).replace(tzinfo=timezone.utc)
            except ValueError:
                s_dt = None
        if end_date:
            try:
                e_dt = datetime.fromisoformat(end_date.strip()).replace(tzinfo=timezone.utc) + timedelta(days=1)
            except ValueError:
                e_dt = None
        return s_dt, e_dt
    return None, None


def _in_range(dt: datetime, start: datetime | None, end: datetime | None) -> bool:
    val = _ensure_utc(dt)
    if start is not None and val < start:
        return False
    if end is not None and val > end:
        return False
    return True


async def build_tpos_report(
    facade: StoreDatabaseFacade | None,
    tenant_ctx: TenantContext,
    *,
    fallback_orders: Sequence[OrderDocument] = (),
    fallback_comments: Sequence[Any] = (),
    in_memory_stock_sold: dict[str, int] | None = None,
    date_range: str = "all",
    start_date: str | None = None,
    end_date: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Assemble all 5 TPos reporting modules from MongoDB/EmbeddedMongo + live fallback."""
    start_dt, end_dt = _parse_date_bounds(date_range, start_date, end_date)
    filter_session = (session_id or "").strip()
    if filter_session.lower() in {"", "all"}:
        filter_session = ""

    orders: list[OrderDocument] = []
    products: list[ProductDocument] = []
    inventories: list[InventoryDocument] = []
    comments_docs: list[LivestreamCommentDocument] = []
    customers: list[CustomerDocument] = []
    sessions_meta: list[dict[str, str]] = []

    if facade is not None:
        try:
            orders = await facade.orders.list_orders(tenant_ctx, limit=2000)
            products = await facade.products.list_active_products(tenant_ctx, limit=500)
            inventories = await facade.products.list_inventory_for_store(tenant_ctx, limit=500)
            customers = await facade.customers.list_in_tenant(tenant_ctx, limit=2000)
            sessions = await facade.sessions.list_sessions(tenant_ctx, limit=100)
            sessions_meta = [
                {
                    "session_id": s.session_id,
                    "title": s.title,
                    "status": s.status,
                }
                for s in sessions
            ]
            if filter_session:
                comments_docs = await facade.comments.list_recent_for_session(
                    tenant_ctx, filter_session, limit=2000
                )
            else:
                comments_docs = await facade.comments.list_in_tenant(
                    tenant_ctx, sort=[("timestamp", -1)], limit=2000
                )
        except DatabaseError:
            pass

    if not orders and fallback_orders:
        orders = list(fallback_orders)

    dataset = load_synthetic_data()
    sold_mem = in_memory_stock_sold or {}
    if not products:
        products = [
            ProductDocument(
                store_id=tenant_ctx.store_id,
                product_id=p.id,
                sku_code=f"SKU-{p.id.replace('SYN-', '')}",
                name=p.name,
                category=p.category,
                price=p.price,
                cost_price=round(float(p.price) * 0.58, 2),
                currency="USD",
                short_description=p.description,
                attributes=dict(p.attributes),
                is_active=True,
            )
            for p in dataset.products
        ]

    # Build unified comment views (merging DB + in-memory ClassifiedLiveComment metadata)
    mem_by_cid = {
        getattr(c, "comment_id", ""): c for c in fallback_comments if getattr(c, "comment_id", None)
    }
    comment_rows: list[dict[str, Any]] = []
    seen_cids: set[str] = set()
    for doc in comments_docs:
        if filter_session and doc.session_id != filter_session:
            continue
        if not _in_range(doc.timestamp, start_dt, end_dt):
            continue
        mem = mem_by_cid.get(doc.comment_id)
        lane = doc.action_lane or (getattr(mem, "action_lane", None) if mem else None)
        if not lane:
            if doc.safety_blocked or doc.intent in {"spam_or_irrelevant", "prompt_injection"}:
                lane = "silent_drop"
            elif doc.intent in {"refund_request", "complaint", "price_change_request"}:
                lane = "policy_deflection"
            else:
                lane = "auto_answer"
        comment_rows.append(
            {
                "comment_id": doc.comment_id,
                "session_id": doc.session_id,
                "sender": doc.user_handle,
                "text": doc.message,
                "timestamp": _ensure_utc(doc.timestamp),
                "intent": doc.intent or "unknown",
                "lead_label": doc.lead_label or "cold",
                "lead_score": doc.lead_score or 0,
                "action_lane": lane,
                "is_paid_message": bool(
                    doc.is_paid_message or (getattr(mem, "is_paid_message", False) if mem else False)
                ),
                "safety_blocked": bool(doc.safety_blocked),
                "safety_reason": doc.safety_reason,
                "auto_reply": (
                    mem.answer_draft.answer if mem and mem.answer_draft else None
                ),
                "has_auto_order": bool(mem and mem.auto_order),
            }
        )
        seen_cids.add(doc.comment_id)

    for mem in fallback_comments:
        cid = getattr(mem, "comment_id", None)
        if not cid or cid in seen_cids:
            continue
        ts_dt = datetime.fromtimestamp(getattr(mem, "timestamp", 0) / 1000.0, tz=timezone.utc)
        if not _in_range(ts_dt, start_dt, end_dt):
            continue
        comment_rows.append(
            {
                "comment_id": cid,
                "session_id": filter_session or "youtube-live",
                "sender": getattr(mem, "sender", "@viewer"),
                "text": getattr(mem, "text", ""),
                "timestamp": ts_dt,
                "intent": getattr(mem, "intent", "unknown"),
                "lead_label": getattr(mem, "lead_label", "cold"),
                "lead_score": getattr(mem, "lead_score", 0),
                "action_lane": getattr(mem, "action_lane", "auto_answer"),
                "is_paid_message": bool(getattr(mem, "is_paid_message", False)),
                "safety_blocked": getattr(mem, "moderation_status", "allowed") == "blocked",
                "safety_reason": getattr(mem, "moderation_reason", None),
                "auto_reply": mem.answer_draft.answer if getattr(mem, "answer_draft", None) else None,
                "has_auto_order": bool(getattr(mem, "auto_order", None)),
            }
        )

    # Filter orders by global filter
    filtered_orders = [
        o
        for o in orders
        if (not filter_session or o.session_id == filter_session)
        and _in_range(o.created_at, start_dt, end_dt)
    ]

    # Product cost lookup
    prod_by_id: dict[str, ProductDocument] = {p.product_id: p for p in products}
    inv_by_pid: dict[str, InventoryDocument] = {
        inv.product_id: inv for inv in inventories if inv.variant_id is None
    }
    cost_by_pid: dict[str, float] = {
        p.product_id: (p.cost_price if p.cost_price > 0 else round(float(p.price) * 0.58, 2))
        for p in products
    }

    # =========================================================================
    # MODULE 1: Sales & Profit Report (Doanh thu & Kết quả kinh doanh)
    # =========================================================================
    gmv = 0.0
    net_revenue = 0.0
    total_shipping_fee = 0.0
    total_discount = 0.0
    cogs = 0.0
    valid_orders: list[OrderDocument] = []
    confirmed_cod_orders = 0

    use_hourly = (date_range == "today") or bool(filter_session)
    bucket_rev: dict[str, float] = defaultdict(float)
    bucket_ord: dict[str, int] = defaultdict(int)

    for o in filtered_orders:
        gmv += float(o.subtotal)
        dt_utc = _ensure_utc(o.created_at)
        dt_local = dt_utc + timedelta(hours=7)
        b_key = dt_local.strftime("%H:00") if use_hourly else dt_local.strftime("%Y-%m-%d")
        bucket_ord[b_key] += 1

        if o.status in VALID_REVENUE_STATUSES:
            valid_orders.append(o)
            net_revenue += float(o.total_amount)
            total_shipping_fee += float(o.shipping_fee)
            total_discount += float(o.discount_amount)
            bucket_rev[b_key] += float(o.total_amount)
            if o.payment_status in {"cod", "paid"}:
                confirmed_cod_orders += 1
            for it in o.items:
                unit_cost = cost_by_pid.get(it.product_id, round(float(it.unit_price) * 0.58, 2))
                cogs += unit_cost * int(it.quantity)

    total_orders_count = len(filtered_orders)
    valid_orders_count = len(valid_orders)
    confirmed_rate_pct = (
        round((valid_orders_count / total_orders_count) * 100.0, 1)
        if total_orders_count > 0
        else 0.0
    )
    aov = round(net_revenue / valid_orders_count, 2) if valid_orders_count > 0 else 0.0
    gross_profit = round(net_revenue - total_shipping_fee - cogs, 2)
    gross_margin_pct = (
        round((gross_profit / net_revenue) * 100.0, 1) if net_revenue > 0 else 0.0
    )

    series = [
        {
            "label": k,
            "revenue": round(bucket_rev.get(k, 0.0), 2),
            "orders": bucket_ord.get(k, 0),
        }
        for k in sorted(bucket_ord.keys())
    ]

    sales_and_profit = {
        "kpis": {
            "gmv": round(gmv, 2),
            "net_revenue": round(net_revenue, 2),
            "total_orders": total_orders_count,
            "valid_orders": valid_orders_count,
            "confirmed_rate_pct": confirmed_rate_pct,
            "aov": aov,
            "total_shipping_fee": round(total_shipping_fee, 2),
            "total_discount": round(total_discount, 2),
            "cogs": round(cogs, 2),
            "gross_profit": gross_profit,
            "gross_margin_pct": gross_margin_pct,
        },
        "granularity": "hourly" if use_hourly else "daily",
        "series": series,
    }

    # =========================================================================
    # MODULE 2: Orders & COD Reconciliation (Hóa đơn & Đối soát COD)
    # =========================================================================
    status_counts: Counter[str] = Counter()
    status_amounts: dict[str, float] = defaultdict(float)
    cod_expected = 0.0
    paid_collected = 0.0
    unpaid_pending = 0.0
    refunded_amount = 0.0
    cancelled_amount = 0.0

    for o in filtered_orders:
        status_counts[o.status] += 1
        status_amounts[o.status] += float(o.total_amount)
        if o.status == "cancelled":
            cancelled_amount += float(o.total_amount)
        elif o.payment_status == "refunded" or o.status in {"refund_requested", "refunded"}:
            refunded_amount += float(o.total_amount)
        elif o.payment_status == "paid":
            paid_collected += float(o.total_amount)
        elif o.payment_status == "cod":
            cod_expected += float(o.total_amount)
        else:
            unpaid_pending += float(o.total_amount)

    status_breakdown = [
        {
            "status": st,
            "label": STATUS_LABELS_VI.get(st, st),
            "count": status_counts.get(st, 0),
            "amount": round(status_amounts.get(st, 0.0), 2),
        }
        for st in (
            "pending",
            "confirmed",
            "packing",
            "shipped",
            "delivered",
            "cancelled",
            "refund_requested",
            "refunded",
        )
        if status_counts.get(st, 0) > 0 or st in {"pending", "confirmed", "delivered", "cancelled"}
    ]

    hot_leads_count = sum(1 for c in comment_rows if c["lead_label"] == "hot")
    total_comments_count = len(comment_rows)
    conversion_funnel = {
        "total_comments": total_comments_count,
        "hot_leads": hot_leads_count,
        "orders_created": total_orders_count,
        "cod_confirmed": valid_orders_count,
        "lead_rate_pct": (
            round((hot_leads_count / total_comments_count) * 100.0, 1)
            if total_comments_count
            else 0.0
        ),
        "order_conversion_pct": (
            round((total_orders_count / hot_leads_count) * 100.0, 1)
            if hot_leads_count
            else 0.0
        ),
        "confirm_rate_pct": confirmed_rate_pct,
    }

    orders_and_cod = {
        "status_breakdown": status_breakdown,
        "cod_reconciliation": {
            "cod_expected": round(cod_expected, 2),
            "paid_collected": round(paid_collected, 2),
            "unpaid_pending": round(unpaid_pending, 2),
            "refunded_amount": round(refunded_amount, 2),
            "cancelled_amount": round(cancelled_amount, 2),
        },
        "conversion_funnel": conversion_funnel,
    }

    # =========================================================================
    # MODULE 3: Products & Inventory (Sản phẩm bán chạy & Xuất – Nhập – Tồn)
    # =========================================================================
    sold_qty_by_pid: Counter[str] = Counter()
    rev_by_pid: dict[str, float] = defaultdict(float)
    cancelled_qty_by_pid: Counter[str] = Counter()

    for o in filtered_orders:
        if o.status == "cancelled":
            for it in o.items:
                cancelled_qty_by_pid[it.product_id] += int(it.quantity)
        elif o.status in VALID_REVENUE_STATUSES or o.status == "pending":
            for it in o.items:
                sold_qty_by_pid[it.product_id] += int(it.quantity)
                if o.status in VALID_REVENUE_STATUSES:
                    rev_by_pid[it.product_id] += float(it.line_total)

    total_prod_revenue = sum(rev_by_pid.values())
    top_products: list[dict[str, Any]] = []
    inventory_ledger: list[dict[str, Any]] = []

    syn_stock_map = {p.id: p.stock_quantity for p in dataset.products}
    for p in products:
        pid = p.product_id
        inv = inv_by_pid.get(pid)
        closing_stock = (
            inv.quantity_on_hand
            if inv is not None
            else max(0, syn_stock_map.get(pid, 0) - sold_mem.get(pid, 0))
        )
        sold_in_period = sold_qty_by_pid.get(pid, 0)
        returned_in_period = cancelled_qty_by_pid.get(pid, 0)
        if inv is not None and inv.opening_quantity is not None:
            opening_stock = inv.opening_quantity
            sold_ledger = max(inv.sold_quantity, sold_in_period)
            returned_ledger = max(inv.returned_quantity, returned_in_period)
        else:
            sold_ledger = sold_in_period
            returned_ledger = returned_in_period
            opening_stock = max(closing_stock, closing_stock + sold_ledger - returned_ledger)

        rev = round(rev_by_pid.get(pid, 0.0), 2)
        unit_cost = cost_by_pid.get(pid, round(float(p.price) * 0.58, 2))
        prod_profit = round(rev - unit_cost * sold_in_period, 2) if rev > 0 else 0.0
        rev_share = (
            round((rev / total_prod_revenue) * 100.0, 1)
            if total_prod_revenue > 0
            else 0.0
        )

        if closing_stock <= 0:
            alert_code, alert_label = "out_of_stock", "Hết hàng"
        elif closing_stock <= 5:
            alert_code, alert_label = "low_stock", "Sắp hết"
        elif closing_stock >= 15 and sold_in_period == 0:
            alert_code, alert_label = "slow_moving", "Bán chậm"
        else:
            alert_code, alert_label = "healthy", "Ổn định"

        inventory_ledger.append(
            {
                "product_id": pid,
                "sku_code": p.sku_code,
                "product_name": p.name,
                "category": p.category,
                "price": float(p.price),
                "cost_price": unit_cost,
                "opening_stock": opening_stock,
                "sold_qty": sold_ledger,
                "returned_qty": returned_ledger,
                "closing_stock": closing_stock,
                "inventory_value": round(closing_stock * float(p.price), 2),
                "inventory_cost_value": round(closing_stock * unit_cost, 2),
                "alert_code": alert_code,
                "alert_label": alert_label,
            }
        )

        if sold_in_period > 0 or rev > 0:
            top_products.append(
                {
                    "product_id": pid,
                    "sku_code": p.sku_code,
                    "product_name": p.name,
                    "sold_qty": sold_in_period,
                    "revenue": rev,
                    "revenue_share_pct": rev_share,
                    "gross_profit": prod_profit,
                    "closing_stock": closing_stock,
                }
            )

    top_products.sort(key=lambda item: (-item["revenue"], -item["sold_qty"]))
    inventory_ledger.sort(key=lambda item: (item["closing_stock"], item["sku_code"]))

    products_and_inventory = {
        "top_products": top_products[:10],
        "inventory_ledger": inventory_ledger,
        "summary": {
            "total_skus": len(inventory_ledger),
            "out_of_stock_count": sum(1 for x in inventory_ledger if x["alert_code"] == "out_of_stock"),
            "low_stock_count": sum(1 for x in inventory_ledger if x["alert_code"] == "low_stock"),
            "slow_moving_count": sum(1 for x in inventory_ledger if x["alert_code"] == "slow_moving"),
            "total_inventory_value": round(sum(x["inventory_value"] for x in inventory_ledger), 2),
        },
    }

    # =========================================================================
    # MODULE 4: Livestream Engagement, AI Performance, Incidents & CRM Bom-hàng
    # =========================================================================
    unique_viewers = len({c["sender"].casefold() for c in comment_rows if c["sender"]})
    paid_messages_count = sum(1 for c in comment_rows if c["is_paid_message"])
    intent_counts = Counter(c["intent"] for c in comment_rows)
    lane_counts = Counter(c["action_lane"] for c in comment_rows)
    blocked_count = sum(
        1 for c in comment_rows if c["safety_blocked"] or c["action_lane"] == "silent_drop"
    )
    actionable_comments = sum(
        1 for c in comment_rows if c["action_lane"] in {"auto_answer", "policy_deflection"}
    )
    auto_reply_success_rate_pct = (
        round((actionable_comments / max(1, total_comments_count - blocked_count)) * 100.0, 1)
        if total_comments_count > blocked_count
        else 100.0
    )

    # Leverage existing ai.operations.session_summarizer directly!
    sim_comments = [
        SimulatedComment(comment_id=c["comment_id"], text=c["text"])
        for c in comment_rows
        if c["text"].strip()
    ]
    ops_summary = summarize_session(
        sim_comments,
        dataset=dataset,
        minimum_question_frequency=1,
    )
    session_insights = {
        "overview": ops_summary.overview,
        "frequent_questions": [
            {"question": fq.normalized_question, "count": fq.count}
            for fq in ops_summary.frequent_questions[:8]
        ],
        "recurring_issues": [
            {"issue_type": ri.issue_type, "count": ri.count, "source_type": ri.source_type}
            for ri in ops_summary.recurring_issues[:8]
        ],
        "recommendations": [
            {"text": rec.text, "reason": rec.reason}
            for rec in ops_summary.recommendations[:6]
        ],
    }

    incidents = [
        {
            "comment_id": c["comment_id"],
            "sender": c["sender"],
            "intent": c["intent"],
            "text": c["text"],
            "auto_reply": c["auto_reply"],
            "timestamp": c["timestamp"].isoformat(),
        }
        for c in comment_rows
        if c["action_lane"] == "policy_deflection"
    ][:50]

    # CRM & Bom hàng Risk Scoring across FULL customer order history
    cust_by_handle: dict[str, CustomerDocument] = {
        c.platform_user_handle.lstrip("@").casefold(): c for c in customers
    }
    orders_by_handle: dict[str, list[OrderDocument]] = defaultdict(list)
    for o in orders:
        orders_by_handle[o.customer_handle.lstrip("@").casefold()].append(o)

    risk_profiles: list[dict[str, Any]] = []
    returning_customers = 0
    new_customers = 0

    for h_key, cust_orders in orders_by_handle.items():
        sample_o = cust_orders[0]
        cust_doc = cust_by_handle.get(h_key)
        total_o = len(cust_orders)
        if total_o >= 2:
            returning_customers += 1
        else:
            new_customers += 1

        completed_or_confirmed = sum(
            1 for o in cust_orders if o.status in VALID_REVENUE_STATUSES
        )
        cancelled_or_expired = sum(
            1
            for o in cust_orders
            if o.status == "cancelled" or "[auto_expired_pending" in (o.notes or "")
        )
        pending_o = sum(1 for o in cust_orders if o.status == "pending")
        spent = round(
            sum(float(o.total_amount) for o in cust_orders if o.status in VALID_REVENUE_STATUSES),
            2,
        )
        cancel_rate_pct = (
            round((cancelled_or_expired / total_o) * 100.0, 1) if total_o > 0 else 0.0
        )

        if cancelled_or_expired >= 2 or cancel_rate_pct >= 50.0:
            risk_level, risk_label = "red_high_risk", "🔴 Nguy cơ bom hàng"
        elif pending_o >= 1 or cancel_rate_pct >= 20.0:
            risk_level, risk_label = "yellow_watch", "🟡 Cần chú ý"
        elif completed_or_confirmed >= 1 and cancel_rate_pct < 20.0:
            risk_level, risk_label = "green_trusted", "🟢 Uy tín"
        else:
            risk_level, risk_label = "yellow_watch", "🟡 Khách mới"

        risk_profiles.append(
            {
                "customer_handle": sample_o.customer_handle,
                "customer_name": (
                    cust_doc.display_name if cust_doc and cust_doc.display_name else sample_o.customer_name
                ),
                "total_orders": total_o,
                "confirmed_orders": completed_or_confirmed,
                "cancelled_or_expired_orders": cancelled_or_expired,
                "pending_orders": pending_o,
                "total_spent": spent,
                "cancel_rate_pct": cancel_rate_pct,
                "risk_level": risk_level,
                "risk_label": risk_label,
                "has_saved_shipping": bool(
                    cust_doc and cust_doc.default_phone and cust_doc.default_shipping_address
                ),
            }
        )

    vip_customers = sorted(
        risk_profiles, key=lambda r: (-r["total_spent"], -r["confirmed_orders"])
    )[:10]
    risk_sorted = sorted(
        risk_profiles,
        key=lambda r: (
            0 if r["risk_level"] == "red_high_risk" else (1 if r["risk_level"] == "yellow_watch" else 2),
            -r["cancel_rate_pct"],
            -r["total_orders"],
        ),
    )

    engagement_and_crm = {
        "engagement": {
            "total_comments": total_comments_count,
            "unique_viewers": unique_viewers,
            "paid_messages_count": paid_messages_count,
            "hot_leads_count": hot_leads_count,
            "intent_counts": dict(intent_counts),
            "lane_counts": {
                "auto_answer": lane_counts.get("auto_answer", 0),
                "policy_deflection": lane_counts.get("policy_deflection", 0),
                "silent_drop": lane_counts.get("silent_drop", 0),
            },
            "blocked_count": blocked_count,
            "auto_reply_success_rate_pct": auto_reply_success_rate_pct,
        },
        "session_insights": session_insights,
        "incidents": incidents,
        "crm": {
            "total_buyers": len(risk_profiles),
            "new_buyers": new_customers,
            "returning_buyers": returning_customers,
            "high_risk_count": sum(1 for r in risk_profiles if r["risk_level"] == "red_high_risk"),
            "trusted_count": sum(1 for r in risk_profiles if r["risk_level"] == "green_trusted"),
            "vip_customers": vip_customers,
            "risk_profiles": risk_sorted,
        },
    }

    return {
        "generated_at": utc_now().isoformat(),
        "filters": {
            "date_range": date_range,
            "start_date": start_date,
            "end_date": end_date,
            "session_id": filter_session or "all",
        },
        "available_sessions": sessions_meta or [{"session_id": "youtube-live", "title": "YouTube Live Session", "status": "live"}],
        "sales_and_profit": sales_and_profit,
        "orders_and_cod": orders_and_cod,
        "products_and_inventory": products_and_inventory,
        "engagement_and_crm": engagement_and_crm,
        "raw_orders": [o.model_dump(mode="json") for o in filtered_orders],
    }
