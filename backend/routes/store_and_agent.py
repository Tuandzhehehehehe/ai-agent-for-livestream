"""Routes for HTML UI pages, health checks, Multi-Agent/RAG endpoints, store catalog, and DB overview."""

from __future__ import annotations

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
from backend.comment_classifier import (
    build_policy_deflection_reply,
    enhance_vietnamese_and_live_stock_qa,
    process_comment,
)
from backend.local_model import MODEL_NAME
from backend.ollama_provider import get_ollama_provider
from backend.order_parser import is_vietnamese_text, to_safe_id
from backend.schemas import (
    POLICY_DEFLECTION_INTENTS,
    AgentChatRequest,
    LiveCommentPayload,
    VectorRAGSearchRequest,
)

if TYPE_CHECKING:
    from backend.runtime import AppRuntime

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_DASHBOARD_PATH = _BACKEND_DIR / "dashboard.html"
_ORDER_CONFIRM_FORM_PATH = _BACKEND_DIR / "order_confirm_form.html"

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
        if _ORDER_CONFIRM_FORM_PATH.is_file():
            return HTMLResponse(_ORDER_CONFIRM_FORM_PATH.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>Order confirmation form is unavailable</h1>", status_code=404)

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
    async def run_multi_agent_chat(payload: AgentChatRequest) -> dict[str, Any]:
        cid = to_safe_id(f"agent-{int(time.time() * 1000)}")
        exec_result = rt.orchestrator.run(
            text=payload.text,
            session_id=payload.session_id or rt.session_id,
            comment_id=cid,
            sender=payload.sender,
            author_type=payload.author_type,
        )
        state = dict(exec_result.state)
        if is_vietnamese_text(payload.text):
            live_payload = LiveCommentPayload(
                id=cid,
                sender=payload.sender,
                text=payload.text,
                authorType=payload.author_type,
                timestamp=int(time.time() * 1000),
            )
            vi_result = process_comment(
                live_payload,
                session_id=payload.session_id or rt.session_id,
                intent_model=rt.intent_model,
                moderator=rt.moderator,
            )
            await enhance_vietnamese_and_live_stock_qa(rt, payload.text, vi_result)
            if vi_result.answer_draft and vi_result.answer_draft.answer:
                state["intent"] = vi_result.intent
                state["intent_source"] = vi_result.intent_source
                state["lead_score"] = max(int(state.get("lead_score") or 0), vi_result.lead_score)
                state["lead_label"] = vi_result.lead_label
                state["needs_human_review"] = vi_result.needs_human_review
                state["draft_reply"] = vi_result.answer_draft.answer
                state["answer_draft"] = {
                    "answer": vi_result.answer_draft.answer,
                    "intent": vi_result.intent,
                    "status": vi_result.answer_draft.status,
                    "needs_human_review": vi_result.needs_human_review,
                    "reason": vi_result.reason,
                    "is_draft": True,
                    "sources": [s.model_dump(mode="json") for s in vi_result.answer_draft.sources],
                }
                trace = list(state.get("agent_trace") or [])
                trace.append(
                    {
                        "agent": "VietnameseLocalizationGate",
                        "action": "localize_and_ground_vi",
                        "detail": f"Vietnamese reply grounded: intent={vi_result.intent}, sources={len(vi_result.answer_draft.sources)}.",
                    }
                )
                state["agent_trace"] = trace
            elif state.get("intent") in POLICY_DEFLECTION_INTENTS:
                vi_deflect = build_policy_deflection_reply(state["intent"], payload.text)
                state["draft_reply"] = vi_deflect
                state["answer_draft"] = {
                    "answer": vi_deflect,
                    "intent": state["intent"],
                    "status": "needs_review",
                    "needs_human_review": True,
                    "reason": state.get("review_reason"),
                    "is_draft": True,
                    "sources": [],
                }
                state["needs_human_review"] = True

        return {
            "orchestrator_backend": exec_result.orchestrator_backend,
            "vector_backend": exec_result.vector_backend,
            "state": state,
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
