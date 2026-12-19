"""TPos Module 5 exporters: UTF-8 BOM CSV files and A4 printable HTML/PDF summary."""

from __future__ import annotations

import csv
import html
import io
from typing import Any, Iterable

STATUS_LABELS_VI: dict[str, str] = {
    "pending": "Chờ xác nhận",
    "confirmed": "Đã chốt COD",
    "packing": "Đang đóng gói",
    "shipped": "Đang giao hàng",
    "delivered": "Giao thành công",
    "cancelled": "Đã hủy / Quá hạn",
    "refund_requested": "Yêu cầu hoàn",
    "refunded": "Đã hoàn tiền",
}


def _write_utf8_bom_csv(headers: list[str], rows: Iterable[list[Any]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


def export_cod_orders_csv(
    report: dict[str, Any],
    *,
    status_filter: str | None = None,
) -> bytes:
    """UTF-8 BOM CSV for GHN / GHTK / Viettel Post shipping reconciliation, optionally filtered by status."""
    headers = [
        "Mã đơn hàng",
        "Phiên live",
        "Khách hàng",
        "YouTube Handle",
        "Trạng thái đơn",
        "Thanh toán",
        "Sản phẩm",
        "Tiền hàng ($)",
        "Phí ship ($)",
        "Giảm giá ($)",
        "Tổng thu hộ COD ($)",
        "Địa chỉ & SĐT giao hàng",
        "Ghi chú",
        "Thời gian tạo",
    ]
    norm_status = (status_filter or "").strip().lower()
    rows = []
    for o in report.get("raw_orders", []):
        if norm_status and norm_status != "all":
            if str(o.get("status", "")).strip().lower() != norm_status:
                continue
        items_str = "; ".join(
            f"{it['product_name']} x{it['quantity']}" for it in o.get("items", [])
        )
        rows.append(
            [
                o.get("order_id", ""),
                o.get("session_id", ""),
                o.get("customer_name", ""),
                o.get("customer_handle", ""),
                STATUS_LABELS_VI.get(o.get("status", ""), o.get("status", "")),
                o.get("payment_status", ""),
                items_str,
                f"{float(o.get('subtotal', 0)):.2f}",
                f"{float(o.get('shipping_fee', 0)):.2f}",
                f"{float(o.get('discount_amount', 0)):.2f}",
                f"{float(o.get('total_amount', 0)):.2f}",
                o.get("shipping_address", ""),
                o.get("notes", ""),
                o.get("created_at", ""),
            ]
        )
    return _write_utf8_bom_csv(headers, rows)


def export_product_revenue_csv(report: dict[str, Any]) -> bytes:
    headers = [
        "Mã SKU",
        "Tên sản phẩm",
        "Số lượng bán",
        "Doanh thu ($)",
        "Tỷ trọng doanh thu (%)",
        "Lợi nhuận gộp ước tính ($)",
        "Tồn kho hiện tại",
    ]
    rows = [
        [
            p.get("sku_code", ""),
            p.get("product_name", ""),
            p.get("sold_qty", 0),
            f"{float(p.get('revenue', 0)):.2f}",
            f"{float(p.get('revenue_share_pct', 0)):.1f}%",
            f"{float(p.get('gross_profit', 0)):.2f}",
            p.get("closing_stock", 0),
        ]
        for p in report.get("products_and_inventory", {}).get("top_products", [])
    ]
    return _write_utf8_bom_csv(headers, rows)


def export_inventory_ledger_csv(report: dict[str, Any]) -> bytes:
    headers = [
        "Mã SKU",
        "Tên sản phẩm",
        "Giá bán ($)",
        "Giá vốn ($)",
        "Tồn đầu kỳ",
        "Xuất bán trong kỳ",
        "Hoàn kho (đơn hủy/quá hạn)",
        "Tồn cuối kỳ",
        "Giá trị tồn kho ($)",
        "Cảnh báo",
    ]
    rows = [
        [
            row.get("sku_code", ""),
            row.get("product_name", ""),
            f"{float(row.get('price', 0)):.2f}",
            f"{float(row.get('cost_price', 0)):.2f}",
            row.get("opening_stock", 0),
            row.get("sold_qty", 0),
            row.get("returned_qty", 0),
            row.get("closing_stock", 0),
            f"{float(row.get('inventory_value', 0)):.2f}",
            row.get("alert_label", ""),
        ]
        for row in report.get("products_and_inventory", {}).get("inventory_ledger", [])
    ]
    return _write_utf8_bom_csv(headers, rows)


def render_printable_a4_report_html(report: dict[str, Any]) -> str:
    """Render an A4-ready @media print HTML summary report for PDF export via window.print()."""
    esc = html.escape
    kpis = report["sales_and_profit"]["kpis"]
    cod = report["orders_and_cod"]["cod_reconciliation"]
    funnel = report["orders_and_cod"]["conversion_funnel"]
    eng = report["engagement_and_crm"]["engagement"]
    crm = report["engagement_and_crm"]["crm"]
    incidents = report["engagement_and_crm"]["incidents"]
    ledger = report["products_and_inventory"]["inventory_ledger"]
    top_prods = report["products_and_inventory"]["top_products"]
    filters = report["filters"]

    top_rows = "".join(
        f"<tr><td>{esc(p['sku_code'])}</td><td>{esc(p['product_name'])}</td>"
        f"<td class='num'>{p['sold_qty']}</td><td class='num'>${p['revenue']:.2f}</td>"
        f"<td class='num'>{p['revenue_share_pct']}%</td><td class='num'>${p['gross_profit']:.2f}</td></tr>"
        for p in top_prods
    ) or "<tr><td colspan='6' style='text-align:center;color:#64748b'>Chưa có sản phẩm bán trong kỳ</td></tr>"

    ledger_rows = "".join(
        f"<tr><td>{esc(r['sku_code'])}</td><td>{esc(r['product_name'])}</td>"
        f"<td class='num'>{r['opening_stock']}</td><td class='num'>{r['sold_qty']}</td>"
        f"<td class='num'>{r['returned_qty']}</td><td class='num'><strong>{r['closing_stock']}</strong></td>"
        f"<td class='num'>${r['inventory_value']:.2f}</td><td>{esc(r['alert_label'])}</td></tr>"
        for r in ledger
    )

    risk_rows = "".join(
        f"<tr><td>{esc(r['customer_handle'])}</td><td>{esc(r['customer_name'])}</td>"
        f"<td class='num'>{r['total_orders']}</td><td class='num'>{r['cancelled_or_expired_orders']}</td>"
        f"<td class='num'>{r['cancel_rate_pct']}%</td><td>{esc(r['risk_label'])}</td></tr>"
        for r in crm["risk_profiles"][:12]
    ) or "<tr><td colspan='6' style='text-align:center;color:#64748b'>Chưa có dữ liệu khách hàng</td></tr>"

    incident_rows = "".join(
        f"<tr><td>{esc(inc['sender'])}</td><td>{esc(inc['intent'])}</td>"
        f"<td>{esc(inc['text'])}</td><td>{esc(inc.get('auto_reply') or '')}</td></tr>"
        for inc in incidents[:15]
    ) or "<tr><td colspan='4' style='text-align:center;color:#64748b'>Không có sự cố / khiếu nại phát sinh trong phiên</td></tr>"

    return f"""<!doctype html>
<html lang="vi">
<head>
  <meta charset="UTF-8" />
  <title>Báo Cáo Tổng Kết Phiên Livestream (Chuẩn TPos)</title>
  <style>
    @page {{ size: A4 portrait; margin: 14mm; }}
    * {{ box-sizing: border-box; }}
    body {{
      font-family: 'Segoe UI', Arial, sans-serif;
      color: #111827;
      margin: 0;
      padding: 20px;
      background: #f1f5f9;
      font-size: 12px;
      line-height: 1.45;
    }}
    .sheet {{
      max-width: 210mm;
      margin: 0 auto;
      background: #ffffff;
      padding: 24px 28px;
      box-shadow: 0 2px 10px rgba(0,0,0,0.08);
    }}
    .no-print {{
      display: flex;
      justify-content: flex-end;
      gap: 10px;
      margin-bottom: 14px;
    }}
    .btn {{
      padding: 8px 16px;
      border-radius: 6px;
      border: none;
      background: #4f46e5;
      color: #fff;
      font-weight: 600;
      cursor: pointer;
    }}
    .btn-sec {{ background: #475569; }}
    h1 {{ margin: 0 0 4px; font-size: 20px; color: #1e1b4b; }}
    h2 {{ margin: 18px 0 8px; font-size: 14px; color: #312e81; border-bottom: 1.5px solid #e2e8f0; padding-bottom: 4px; }}
    .meta {{ color: #475569; font-size: 11px; margin-bottom: 14px; }}
    .kpi-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-bottom: 12px; }}
    .kpi {{ border: 1px solid #cbd5e1; border-radius: 6px; padding: 8px 10px; background: #f8fafc; }}
    .kpi-label {{ font-size: 10px; color: #64748b; text-transform: uppercase; font-weight: 700; }}
    .kpi-val {{ font-size: 16px; font-weight: 700; color: #0f172a; margin-top: 2px; }}
    table {{ width: 100%; border-collapse: collapse; margin-top: 6px; font-size: 11px; }}
    th, td {{ border: 1px solid #cbd5e1; padding: 5px 7px; text-align: left; vertical-align: top; }}
    th {{ background: #eef2ff; color: #1e1b4b; font-weight: 700; }}
    td.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
    .sign-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 24px; margin-top: 28px; text-align: center; page-break-inside: avoid; }}
    .sign-box {{ padding-top: 4px; }}
    .sign-space {{ height: 56px; }}
    @media print {{
      body {{ background: #ffffff; padding: 0; }}
      .sheet {{ box-shadow: none; padding: 0; max-width: none; }}
      .no-print {{ display: none !important; }}
    }}
  </style>
</head>
<body>
  <div class="sheet">
    <div class="no-print">
      <button class="btn" onclick="window.print()">In / Xuất PDF (A4)</button>
      <button class="btn btn-sec" onclick="window.close()">Đóng</button>
    </div>

    <h1>BÁO CÁO TỔNG KẾT PHIÊN LIVESTREAM (CHUẨN TPOS)</h1>
    <div class="meta">
      Phiên live: <strong>{esc(str(filters.get('session_id', 'all')))}</strong> |
      Khoảng thời gian: <strong>{esc(str(filters.get('date_range', 'all')))}</strong> |
      Thời điểm xuất: <strong>{esc(str(report.get('generated_at', ''))[:19].replace('T', ' '))} UTC</strong>
    </div>

    <h2>1. Kết quả kinh doanh &amp; Lợi nhuận</h2>
    <div class="kpi-grid">
      <div class="kpi"><div class="kpi-label">Tổng doanh thu gộp (GMV)</div><div class="kpi-val">${kpis['gmv']:.2f}</div></div>
      <div class="kpi"><div class="kpi-label">Doanh thu thuần (Net)</div><div class="kpi-val">${kpis['net_revenue']:.2f}</div></div>
      <div class="kpi"><div class="kpi-label">Lợi nhuận gộp ước tính</div><div class="kpi-val">${kpis['gross_profit']:.2f} ({kpis['gross_margin_pct']}%)</div></div>
      <div class="kpi"><div class="kpi-label">Tổng đơn / Tỷ lệ chốt COD</div><div class="kpi-val">{kpis['total_orders']} đơn ({kpis['confirmed_rate_pct']}%)</div></div>
      <div class="kpi"><div class="kpi-label">Giá trị đơn TB (AOV)</div><div class="kpi-val">${kpis['aov']:.2f}</div></div>
      <div class="kpi"><div class="kpi-label">Phí ship / Giá vốn (COGS)</div><div class="kpi-val">${kpis['total_shipping_fee']:.2f} / ${kpis['cogs']:.2f}</div></div>
    </div>

    <h2>2. Đối soát dòng tiền COD &amp; Phễu chuyển đổi</h2>
    <table>
      <tr>
        <th>COD dự kiến thu hộ</th><th>Đã thực thu (Paid)</th><th>Chưa thanh toán (Pending)</th><th>Đã hủy</th><th>Hoàn trả</th>
      </tr>
      <tr>
        <td class="num">${cod['cod_expected']:.2f}</td>
        <td class="num">${cod['paid_collected']:.2f}</td>
        <td class="num">${cod['unpaid_pending']:.2f}</td>
        <td class="num">${cod['cancelled_amount']:.2f}</td>
        <td class="num">${cod['refunded_amount']:.2f}</td>
      </tr>
    </table>
    <div style="margin-top:6px;font-size:11px;color:#334155;">
      <strong>Phễu Livestream:</strong> {funnel['total_comments']} bình luận ({eng['unique_viewers']} viewer duy nhất, {eng['paid_messages_count']} Paid Messages)
      &rarr; {funnel['hot_leads']} Hot Leads ({funnel['lead_rate_pct']}%)
      &rarr; {funnel['orders_created']} đơn tạo ra
      &rarr; {funnel['cod_confirmed']} đơn chốt COD ({funnel['confirm_rate_pct']}%) |
      AI Auto-Reply: <strong>{eng['auto_reply_success_rate_pct']}%</strong> (Auto-Answer: {eng['lane_counts']['auto_answer']}, Policy Deflection: {eng['lane_counts']['policy_deflection']}, Silent Drop: {eng['lane_counts']['silent_drop']}).
    </div>

    <h2>3. Top sản phẩm bán chạy</h2>
    <table>
      <tr><th>SKU</th><th>Sản phẩm</th><th class="num">SL bán</th><th class="num">Doanh thu</th><th class="num">Tỷ trọng</th><th class="num">Lãi gộp</th></tr>
      {top_rows}
    </table>

    <h2>4. Sổ Xuất – Nhập – Tồn kho</h2>
    <table>
      <tr><th>SKU</th><th>Sản phẩm</th><th class="num">Tồn đầu</th><th class="num">Xuất bán</th><th class="num">Hoàn kho</th><th class="num">Tồn cuối</th><th class="num">Giá trị tồn</th><th>Cảnh báo</th></tr>
      {ledger_rows}
    </table>

    <h2>5. Cảnh báo Bom hàng (CRM) &amp; Sự cố / Khiếu nại sau phiên live</h2>
    <table>
      <tr><th>YouTube Handle</th><th>Khách hàng</th><th class="num">Tổng đơn</th><th class="num">Hủy / Quá hạn</th><th class="num">Tỷ lệ hủy</th><th>Đánh giá rủi ro</th></tr>
      {risk_rows}
    </table>

    <h2 style="margin-top:14px;">Danh sách Sự cố / Khiếu nại cần hậu kiểm</h2>
    <table>
      <tr><th>Khách hàng</th><th>Loại ý định</th><th>Nội dung bình luận</th><th>AI đã điều hướng</th></tr>
      {incident_rows}
    </table>

    <div class="sign-grid">
      <div class="sign-box">
        <strong>Người lập báo cáo / Vận hành Live</strong>
        <div class="sign-space"></div>
        <div>(Ký và ghi rõ họ tên)</div>
      </div>
      <div class="sign-box">
        <strong>Chủ shop / Kế toán đối soát COD</strong>
        <div class="sign-space"></div>
        <div>(Ký và xác nhận)</div>
      </div>
    </div>
  </div>
</body>
</html>
"""
