"""Routes for HTML UI pages, health checks, Multi-Agent/RAG endpoints, store catalog, and DB overview."""

from __future__ import annotations

import html
from pathlib import Path
import time
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from ai.agent_tools import get_tool_definitions
from ai.data import load_synthetic_data
from backend.database import (
    COLL_ANSWER_DRAFTS,
    COLL_CUSTOMERS,
    COLL_FAQS,
    COLL_INVENTORY,
    COLL_LIVESTREAM_COMMENTS,
    COLL_LIVESTREAM_SESSIONS,
    COLL_ORDERS,
    COLL_PRODUCT_VARIANTS,
    COLL_PRODUCTS,
    COLL_SALES_POLICIES,
    COLL_STORE_MEMBERSHIPS,
    COLL_STORES,
    COLL_USERS,
    AnswerDraftDocument,
    CustomerDocument,
    DatabaseError,
    FAQDocument,
    InventoryDocument,
    LivestreamCommentDocument,
    LivestreamSessionDocument,
    OrderDocument,
    ProductDocument,
    ProductVariantDocument,
    SalesPolicyDocument,
    StoreDocument,
    StoreMembershipDocument,
    UserDocument,
)
from backend.database.seed import load_demo_orders, seed_demo_store_data
from backend.infrastructure.cache import RedisKeys
from backend.local_model import MODEL_NAME
from backend.ollama_provider import get_ollama_provider
from backend.order_parser import to_safe_id
from backend.schemas import AgentChatRequest, VectorRAGSearchRequest

if TYPE_CHECKING:
    from backend.runtime import AppRuntime

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_DASHBOARD_PATH = _BACKEND_DIR / "dashboard.html"
_CONFIRM_FORM_PATH = _BACKEND_DIR / "order_confirm_form.html"

_COLLECTION_SPECS: tuple[tuple[str, str, type[Any]], ...] = (
    (COLL_USERS, "UserDocument", UserDocument),
    (COLL_STORES, "StoreDocument", StoreDocument),
    (COLL_STORE_MEMBERSHIPS, "StoreMembershipDocument", StoreMembershipDocument),
    (COLL_PRODUCTS, "ProductDocument", ProductDocument),
    (COLL_PRODUCT_VARIANTS, "ProductVariantDocument", ProductVariantDocument),
    (COLL_INVENTORY, "InventoryDocument", InventoryDocument),
    (COLL_FAQS, "FAQDocument", FAQDocument),
    (COLL_SALES_POLICIES, "SalesPolicyDocument", SalesPolicyDocument),
    (COLL_CUSTOMERS, "CustomerDocument", CustomerDocument),
    (COLL_LIVESTREAM_SESSIONS, "LivestreamSessionDocument", LivestreamSessionDocument),
    (COLL_LIVESTREAM_COMMENTS, "LivestreamCommentDocument", LivestreamCommentDocument),
    (COLL_ANSWER_DRAFTS, "AnswerDraftDocument", AnswerDraftDocument),
    (COLL_ORDERS, "OrderDocument", OrderDocument),
)


def build_store_and_agent_router(rt: AppRuntime) -> APIRouter:
    router = APIRouter(tags=["store-and-agent"])

    @router.get("/", response_class=HTMLResponse, include_in_schema=False)
    @router.get("/dashboard", response_class=HTMLResponse)
    def serve_dashboard() -> HTMLResponse:
        if _DASHBOARD_PATH.is_file():
            return HTMLResponse(_DASHBOARD_PATH.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>Livestream AI Backend is running</h1>")

    @router.get("/confirm", response_class=HTMLResponse)
    @router.get("/confirm/{order_id}", response_class=HTMLResponse)
    def serve_order_confirm_form(order_id: str | None = None) -> HTMLResponse:
        if _CONFIRM_FORM_PATH.is_file():
            return HTMLResponse(_CONFIRM_FORM_PATH.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>Order Confirmation Form unavailable</h1>", status_code=404)

    @router.get("/obs-qr", response_class=HTMLResponse)
    def serve_obs_qr_overlay() -> HTMLResponse:
        """Tier 2 OBS Browser Source widget: permanent scannable QR code pinned on Livestream video."""
        custom_gf = rt.form_settings.get("google_form_url", "").strip()
        base = (
            rt.form_settings.get("public_base_url", "http://127.0.0.1:8000").strip().rstrip("/")
            or "http://127.0.0.1:8000"
        )
        target_url = custom_gf or (base if "/confirm" in base else f"{base}/confirm")
        escaped_url = html.escape(target_url)
        return HTMLResponse(
            f"""<!doctype html>
<html lang="vi">
<head>
  <meta charset="UTF-8" />
  <meta http-equiv="refresh" content="30" />
  <title>OBS Livestream QR Code</title>
  <style>
    body {{ margin: 0; padding: 12px; background: transparent; font-family: 'Segoe UI', Arial, sans-serif; }}
    .obs-card {{
      width: 230px;
      background: rgba(15, 23, 42, 0.92);
      border: 2px solid #818cf8;
      border-radius: 16px;
      padding: 14px;
      text-align: center;
      color: #f8fafc;
      box-shadow: 0 10px 28px rgba(0,0,0,0.45);
    }}
    .title {{ font-size: 13px; font-weight: 800; color: #c4b5fd; margin-bottom: 8px; letter-spacing: 0.3px; }}
    .qr-wrap {{ background: #ffffff; border-radius: 10px; padding: 8px; display: inline-block; }}
    .qr-wrap img {{ display: block; width: 170px; height: 170px; }}
    .sub {{ font-size: 11px; color: #cbd5e1; margin-top: 8px; line-height: 1.35; }}
    .url {{ font-size: 10px; color: #93c5fd; word-break: break-all; margin-top: 4px; }}
  </style>
</head>
<body>
  <div class="obs-card">
    <div class="title">QUÉT QR XÁC NHẬN ĐƠN COD</div>
    <div class="qr-wrap"><img src="/api/orders/qr.svg" alt="QR Xác Nhận Đơn Hàng" /></div>
    <div class="sub">Chốt đơn trên chat xong, quét QR điền SĐT &amp; địa chỉ 1 chạm!</div>
    <div class="url">{escaped_url}</div>
  </div>
</body>
</html>"""
        )

    @router.get("/health")
    async def health() -> dict[str, str | int | bool | None]:
        ollama = get_ollama_provider()
        facade = rt.facade
        mongo_ping = (
            await facade.mongo.ping()
            if facade is not None and getattr(facade, "mongo", None) is not None
            else await rt.mongo_manager.ping()
        )
        redis_ping = (
            await facade.redis.ping()
            if facade is not None and getattr(facade, "redis", None) is not None
            else await rt.redis_manager.ping()
        )
        return {
            "status": "ok",
            "ai_status": "ready",
            "ai_model": MODEL_NAME,
            "training_examples": rt.intent_model.training_example_count,
            "ollama_enabled": ollama.enabled,
            "ollama_configured": ollama.is_configured,
            "ollama_model": ollama.model or None,
            "mongo_status": mongo_ping.get("status"),
            "redis_status": redis_ping.get("status"),
            "orchestrator_backend": rt.orchestrator.architecture_summary["orchestrator_backend"],
            "vector_rag_backend": rt.vector_store.backend,
        }

    @router.get("/api/agent/architecture")
    def get_agent_architecture() -> dict[str, Any]:
        return rt.orchestrator.architecture_summary

    @router.get("/api/agent/tools")
    def list_tools() -> dict[str, Any]:
        tools = get_tool_definitions()
        return {"count": len(tools), "tools": tools}

    @router.post("/api/agent/chat")
    def run_multi_agent_chat(payload: AgentChatRequest) -> dict[str, Any]:
        exec_result = rt.orchestrator.run(
            text=payload.text,
            session_id=payload.session_id or rt.session_id,
            comment_id=to_safe_id(f"agent-{int(time.time() * 1000)}"),
            sender=payload.sender,
            author_type=payload.author_type,
        )
        return {
            "orchestrator_backend": exec_result.orchestrator_backend,
            "vector_backend": exec_result.vector_backend,
            "state": exec_result.state,
        }

    @router.post("/api/agent/rag/search")
    def search_vector_rag(payload: VectorRAGSearchRequest) -> dict[str, Any]:
        hits = rt.vector_store.search(
            payload.query,
            top_k=payload.top_k,
            source_type=payload.source_type,
        )
        return {
            "query": payload.query,
            "backend": rt.vector_store.backend,
            "count": len(hits),
            "hits": [
                {
                    "source_type": hit.source_type,
                    "source_id": hit.source_id,
                    "title": hit.title,
                    "excerpt": hit.excerpt,
                    "score": hit.score,
                    "backend": hit.backend,
                }
                for hit in hits
            ],
        }

    @router.get("/api/store/products")
    async def list_store_products() -> dict[str, Any]:
        facade = rt.facade
        if facade is not None:
            try:
                products = await facade.products.list_active_products(rt.tenant_ctx)
                inventories = await facade.products.list_inventory_for_store(rt.tenant_ctx)
                inv_by_prod = {inv.product_id: inv for inv in inventories}
                items = [
                    {
                        "product_id": p.product_id,
                        "sku_code": p.sku_code,
                        "name": p.name,
                        "category": p.category,
                        "price": p.price,
                        "currency": p.currency,
                        "description": p.short_description,
                        "stock_quantity": inv_by_prod[p.product_id].quantity_available
                        if p.product_id in inv_by_prod
                        else 0,
                        "in_stock": inv_by_prod[p.product_id].in_stock
                        if p.product_id in inv_by_prod
                        else False,
                        "attributes": p.attributes,
                        "storage_mode": "mongodb",
                    }
                    for p in products
                ]
                return {"count": len(items), "storage_mode": "mongodb", "items": items}
            except DatabaseError:
                pass

        dataset = load_synthetic_data()
        items = [
            {
                "product_id": p.id,
                "sku_code": f"SKU-{p.id.replace('SYN-', '')}",
                "name": p.name,
                "category": p.category,
                "price": p.price,
                "currency": "USD",
                "description": p.description,
                "stock_quantity": max(0, p.stock_quantity - rt.in_memory_stock_sold.get(p.id, 0)),
                "in_stock": max(0, p.stock_quantity - rt.in_memory_stock_sold.get(p.id, 0)) > 0,
                "attributes": dict(p.attributes),
                "storage_mode": "synthetic_memory",
            }
            for p in dataset.products
        ]
        return {"count": len(items), "storage_mode": "synthetic_memory", "items": items}

    @router.post("/api/store/seed")
    async def trigger_seed() -> dict[str, Any]:
        facade = rt.facade
        if facade is not None:
            counts = await seed_demo_store_data(facade, rt.tenant_ctx, session_id=rt.session_id)
            return {"seeded": True, "storage_mode": "mongodb", "counts": counts}
        dataset = load_synthetic_data()
        orders = load_demo_orders(store_id=rt.store_id, session_id=rt.session_id)
        return {
            "seeded": True,
            "storage_mode": "synthetic_memory",
            "counts": {
                "products": len(dataset.products),
                "faqs": len(dataset.faqs),
                "policies": len(dataset.policies),
                "orders": len(orders),
            },
        }

    @router.get("/api/database/overview")
    async def get_database_overview() -> dict[str, Any]:
        """Return Section 3.2.4 Database Design overview (13 MongoDB collections + 7 Redis structures)."""
        facade = rt.facade
        collection_schemas: list[dict[str, Any]] = []
        for coll_name, model_name, model_cls in _COLLECTION_SPECS:
            count_val = 0
            if facade is not None:
                try:
                    count_val = int(await facade.mongo.database[coll_name].count_documents({}))
                except Exception:
                    count_val = 0
            collection_schemas.append(
                {
                    "name": coll_name,
                    "model": model_name,
                    "fields": list(model_cls.model_fields.keys()),
                    "document_count": count_val,
                }
            )

        sid = rt.store_id
        sess = rt.session_id
        redis_structures = [
            {
                "key_pattern": "store:{store_id}:session:{session_id}:state",
                "concrete_key": RedisKeys.session_state(sid, sess),
                "data_structure": "Hash",
                "purpose": "Stores active livestream session state.",
            },
            {
                "key_pattern": "store:{store_id}:session:{session_id}:comments",
                "concrete_key": RedisKeys.session_comments(sid, sess),
                "data_structure": "List",
                "purpose": "Caches recent livestream comments.",
            },
            {
                "key_pattern": "store:{store_id}:session:{session_id}:events",
                "concrete_key": RedisKeys.session_events_stream(sid, sess),
                "data_structure": "Stream",
                "purpose": "Stores livestream event records.",
            },
            {
                "key_pattern": "store:{store_id}:session:{session_id}:pubsub",
                "concrete_key": RedisKeys.session_pubsub_channel(sid, sess),
                "data_structure": "Pub/Sub",
                "purpose": "Distributes dashboard notifications.",
            },
            {
                "key_pattern": "store:{store_id}:session:{session_id}:dedupe:{event_id}",
                "concrete_key": RedisKeys.session_dedupe(sid, sess, "sample-event"),
                "data_structure": "String",
                "purpose": "Prevents duplicate event processing.",
            },
            {
                "key_pattern": "store:{store_id}:cache:product:{product_id}",
                "concrete_key": RedisKeys.product_cache(sid, "SYN-PROD-001"),
                "data_structure": "String",
                "purpose": "Caches product information.",
            },
            {
                "key_pattern": "store:{store_id}:cache:session:{session_id}",
                "concrete_key": RedisKeys.session_cache(sid, sess),
                "data_structure": "String",
                "purpose": "Caches livestream session information.",
            },
        ]

        return {
            "database_name": rt.db_settings.mongo.database,
            "total_collections": len(collection_schemas),
            "collections": collection_schemas,
            "total_redis_patterns": len(redis_structures),
            "redis_structures": redis_structures,
            "in_memory_runtime": {
                "private_thread_conversations": len(rt.threads_by_comment),
                "recent_comments_buffer_size": len(rt.recent_comments),
            },
        }

    return router
