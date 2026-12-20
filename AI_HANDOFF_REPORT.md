# Báo cáo bàn giao AI, Backend, Database & Extension

## 1. Trạng thái bàn giao thực tế

Workspace hiện bao gồm đầy đủ 4 thành phần đã tích hợp đồng bộ:
1. **Package `ai` (Multi-Agent, Vector RAG, Tool Calling, Customer Q&A, Operations, Evaluation)**:
   - `ai.multi_agent`: Hệ thống điều phối đa tác tử (`MultiAgentOrchestrator` tương thích `LangGraph` StateGraph kèm bộ thực thi đồ thị dự phòng) gồm **3 tác tử thời gian thực** (`IntentTriageAgent`, `ToolCallingRAGAgent`, `AnswerSynthesisReviewAgent`) và tác tử phân tích phiên offline `OperationsAnalyticsAgent`.
   - `ai.vector_rag`: Kho truy xuất ngữ nghĩa Hybrid Vector RAG (`FAISS`, `ChromaDB` và cosine similarity nội bộ) trên catalog sản phẩm, FAQ và chính sách bán hàng đang hiệu lực.
   - `ai.agent_tools`: Bộ công cụ Function Calling (`search_catalog_products`, `check_product_inventory`, `lookup_order_status`, `get_shipping_and_return_policy`, `search_knowledge_base_rag`).
   - `ai.customer_qa` & `ai.operations`: Phân loại ý định theo tập luật, truy xuất bằng chứng có mã nguồn (`source_id`), tạo bản nháp câu trả lời (`CustomerAnswerDraft` với `is_draft=True`), cổng kiểm duyệt an toàn và tổng hợp thống kê vận hành phiên livestream.
2. **FastAPI Backend & Database Layer (`backend/`)**:
   - `backend.main` được nối trực tiếp với tầng cơ sở dữ liệu đa gian hàng **MongoDB (`livestream_sales_db` gồm đủ 13 collections)** & **Redis (đủ 7 cấu trúc dữ liệu `Hash`, `List`, `Stream`, `Pub/Sub`, `String`)** thông qua `StoreDatabaseFacade` (`backend.database`, `backend.repositories`, `backend.infrastructure`, `backend.database.embedded_engine`) cho cả chiều **ghi** và chiều **đọc**:
     - `POST /api/plugin/comments`: Nhận bình luận, kiểm tra rate-limit/moderation, phân loại intent (hỗ trợ đầy đủ Q&A tiếng Việt về giá, tồn kho thời gian thực, phí ship COD/freeship, thời gian giao hàng, đổi trả), chấm điểm tiềm năng mua hàng (`lead_score`, `lead_label`), nhận diện yêu cầu mua hàng hợp lệ để **Auto Lên Đơn Hàng (`auto_order`)** (kiểm tra tồn kho thực tế `stock > 0` và `qty <= stock`, hỗ trợ chốt nhiều sản phẩm trong 1 câu và câu có dấu `?`, lọc câu phủ định/quá khứ/hỏi đơn, từ chối số lượng ngoài `1..20`, chống trùng đơn liên tiếp từ cùng viewer, đặt trạng thái `pending`/`unpaid` khi chưa có SĐT+địa chỉ và `confirmed`/`cod` khi đã có SĐT+địa chỉ, sinh `order_id` chống đè từ DB), sinh bản nháp câu trả lời và lưu vào MongoDB (`CustomerRepository`, `LivestreamCommentRepository`, `AnswerDraftRepository`, `OrderRepository`, kèm lưu bền vững xuống đĩa `backend/database/.local_db/livestream_sales_db.json` khi chạy Embedded DB), cập nhật `LivestreamSessionRepository.increment_metrics` và đồng bộ Redis.
     - `GET /api/plugin/comments` & `GET /api/plugin/summary`: Đọc danh sách bình luận, bản nháp, thông tin `auto_order` (khôi phục từ `OrderRepository` qua tag `[comment_id:...]` ngay cả sau khi restart server) và thống kê trực tiếp từ MongoDB Repository (`_load_comments_from_repository`) kèm trường `storage_mode="mongodb"`.
     - `POST /api/plugin/comments/{comment_id}/thread`: Lưu trao đổi/ghi chú nội bộ của Moderator trong bộ nhớ runtime (`threads_by_comment`) và cập nhật trạng thái duyệt nháp (`record_seller_action`: `approved` hoặc `edited`) trong MongoDB.
     - `GET /api/store/products`, `GET /api/store/orders`, `POST / PATCH /api/store/orders/{order_id}/status`, `POST /api/store/seed`: Đọc/ghi sản phẩm, biến thể, tồn kho (bảo toàn tồn kho đã trừ khi restart server) và quản lý trạng thái đơn hàng livestream (`Confirm COD` / `Cancel Order` kèm hoàn kho tự động).
     - `GET /api/database/overview`: Trả về cấu trúc chi tiết và số lượng bản ghi thời gian thực của toàn bộ **13 MongoDB collections** trong `livestream_sales_db` cùng **7 mẫu khóa Redis**.
   - `backend.local_model`: Mô hình TF-IDF character n-gram (`char_wb (2,5)`) + Logistic Regression huấn luyện từ **650 mẫu cân bằng song ngữ Anh/Việt** (`SYN-LOCAL-INTENT-TRAIN-004`, 50 mẫu/nhãn × 13 nhãn) và đánh giá trên 65 mẫu holdout độc lập.
3. **Giao diện Operator Dashboard (`backend/dashboard.html`) & Order Form (`backend/order_confirm_form.html`)**:
   - Giao diện bảng điều khiển phục vụ trực tiếp tại `GET /dashboard` bằng **Vanilla HTML/JS thuần** (không phụ thuộc React/Node.js/CDN) cho phép theo dõi bình luận thời gian thực kèm **badge nguồn xử lý Hybrid AI** (`⚡ Rules`, `🤖 Local ML (conf)`, `🧠 Ollama LLM`, `📚 RAG Grounded`, `🛒 Order Engine`) và độ trễ `⏱ ms`, xác nhận/hủy đơn hàng Auto-Order (`Confirm COD` / `Cancel Order`), kiểm thử Multi-Agent + Tool Calling, tìm kiếm Vector RAG, Báo cáo 5 phân hệ chuẩn TPos và giám sát trực tiếp 13 MongoDB Collections + 7 Redis Key Patterns.
   - Trang `/confirm/{order_id}?token=...` ký HMAC-SHA256, chống mạo danh tuyệt đối bằng **YouTube OAuth** hoặc **Live Chat OTP Challenge** (`XN-xxxx` + `challenge_secret`, không cho phép tự nhập `@handle`), ẩn hoàn toàn trường số lượng khi khách đã nêu rõ số lượng trong live chat và khóa vĩnh viễn sau 1 lần xác nhận (`409`).
4. **Chrome Extension YouTube Live (`extension/`)**:
   - Thu thập bình luận thời gian thực từ YouTube Live, cung cấp 2 công tắc tách biệt (**`Enable Collector`** và **`Auto-Reply in Chat`** — mặc định tắt auto-reply) trên cả trình phát video, thanh công cụ đầu khung chat (`#livestream-ai-chat-toolbar` cho Popout Chat / YouTube Studio) và trong Extension Popup (`popup.js`). Hiển thị thanh chip lọc bình luận quan trọng và hộp thoại chi tiết với nhãn **`Draft Ready`**, **`Needs Review`**, **`Order #ORD-LIVE-...`** và trạng thái gửi chat **`Chat: Sent ✓ / Send Failed ⚠ / Restricted ⛔`**. Nút **`Save Note`** chỉ lưu ghi chú nội bộ vào `/thread`; cơ chế chống **Infinite Echo Loop 3 lớp** (đọc thẻ `<img alt="🤖">`, đối chiếu chữ ký chuẩn hóa `sentAiSignatures`, bỏ qua `owner`/`moderator`) ngăn chặn hoàn toàn việc bot tự đọc lại tin nhắn của chính mình.

---

## 2. Kết quả xác minh & Kiểm thử thực tế

Các lệnh kiểm chứng đã chạy thành công trên workspace:

| Lệnh | Kết quả thực tế |
| --- | --- |
| `python -m compileall -q ai backend tests` | Hoàn tất thành công; exit code 0 |
| `python -m ai.evaluation.runner` | Hoàn tất thành công; xuất `reports/evaluation_report.json` và `docs/EVALUATION_REPORT.md` |
| `python -m backend.local_model` | Huấn luyện 650 mẫu, đo holdout 65 mẫu (Accuracy `84.6%`, Selective Accuracy `100.0%`); xuất `reports/local_intent_model_report.json` và `docs/LOCAL_MODEL_EVALUATION.md` |
| `python -m backend.e2e_verification` | Kiểm thử End-to-End & phiên livestream dài 300 bình luận liên tục; xuất `reports/e2e_verification_report.json` và `docs/E2E_VERIFICATION_REPORT.md` |
| `python -m unittest discover -s tests -v` | Toàn bộ 15 kịch bản kiểm thử E2E, Auto-Order (tồn kho, tiếng Việt không dấu, phân biệt số nhà/mã SP/số lượng `2x`/`3c`, dồn đơn TPos, khách cũ tự chốt COD, tự hủy đơn quá hạn, xác thực Live Chat OTP chống mạo danh, ẩn/khóa số lượng), chống Echo Loop, chặn spam câu khen, Q&A tiếng Việt, báo cáo TPos & lưu trữ đĩa qua restart đều PASS (`OK`) |

### 2.1. Kết quả Kiểm thử End-to-End & Phiên Livestream Dài (`docs/E2E_VERIFICATION_REPORT.md`)

| Chỉ số kiểm chứng | Kết quả đo được |
| --- | ---: |
| Cơ sở dữ liệu MongoDB (`database_name`) | `livestream_sales_db` (`13 / 13` collections) |
| Cấu trúc dữ liệu Redis (`total_redis_key_patterns`) | `7 / 7` (`Hash`, `List`, `Stream`, `Pub/Sub`, `String`) |
| Số bình luận duy nhất gửi liên tục (`POST /api/plugin/comments`) | 300 / 300 (HTTP 200) |
| Số bản tin gửi lặp ID (`DOM re-render deduplication`) | 25 |
| Số bình luận lưu trong MongoDB Repository (`LivestreamCommentRepository`) | 300 |
| Số bình luận đọc qua `GET /api/plugin/comments` (`storage_mode="mongodb"`) | 300 |
| Số bình luận khôi phục khi khởi động lại (`Cold-Start Repository Read`) | 300 |
| Số bình luận bị mất (`Lost comments`) | **0** |
| Số bản ghi bị nhân đôi (`Duplicate records`) | **0** |
| Đơn hàng tự động lên đơn trong phiên (`auto_orders_created_in_session`) | **9** đơn (đặt `2x Aurora Studio Ringlight` mỗi đơn cho tới khi hết sạch tồn kho `18 -> 0`; các yêu cầu đặt tiếp khi `stock = 0` bị từ chối an toàn) |
| Độ trễ xử lý trung bình (`Mean latency / p50 / p95 / p99`) | `3.65 ms / 3.51 ms / 8.53 ms / 10.97 ms` |
| Kiểm thử Burst Rate Limit (6 bình luận liên tiếp / 1 viewer) | `[200, 200, 200, 200, 200, 429]` |
| Cập nhật trạng thái duyệt nháp qua thread (`record_seller_action`) | `pending` $\rightarrow$ `approved` / `edited` |
| Số lần xuất hiện nhãn `Auto Replied` trong Extension | **0** (đã thay bằng `Draft Ready`) |

### 2.2. Kết quả Golden-Case Evaluation (`docs/EVALUATION_REPORT.md`)

Evaluation gồm 19 customer Q&A cases, 13 comment-classification cases và 6 operations cases:

| Metric | Kết quả đo được |
| --- | ---: |
| Intent classification accuracy | 32 / 32 |
| Customer Q&A outcome accuracy | 19 / 19 |
| Human-review escalation recall | 20 / 20 |
| Unsupported-answer rate | 0 / 11 |
| Source-reference coverage cho Q&A được trả lời | 5 / 5 |
| Operations case accuracy | 6 / 6 |
| Duplicate-handling correctness | 2 / 2 |
| Operations recommendation source traceability | 7 / 7 |
| Operations summary source traceability | 12 / 12 |

### 2.3. Kết quả Local Intent Model (`docs/LOCAL_MODEL_EVALUATION.md`)

- Corpus train: `backend/intent_training_data.json` (`SYN-LOCAL-INTENT-TRAIN-004`, **650 mẫu** cân bằng song ngữ Anh/Việt; 50 mẫu mỗi intent × 13 intent).
- Holdout: `backend/intent_holdout_data.json` (**65 mẫu** synthetic độc lập; 5 mẫu mỗi intent).
- Kết quả trên holdout: **Accuracy `84.6%`**, **Macro Precision `94.9%`**, **Macro F1 `87.2%`**, **Decision Coverage `76.9%`**, **Answerable Coverage `83.3%`**, **Selective Accuracy `100.0%`**, **Unknown False-Accept Rate `0.0%`**.

---

## 3. Tóm tắt Public API & Routes

### 3.1. Python API (`ai.*`)
- **Multi-Agent & Tool Calling**:
  - `ai.multi_agent.MultiAgentOrchestrator`, `compute_lead_score(text, intent)`
  - `ai.vector_rag.VectorRAGStore`, `get_vector_rag_store(dataset=None)`
  - `ai.agent_tools.get_tool_definitions()`, `execute_agent_tool(tool_name, ...)`
- **Customer Q&A**:
  - `CustomerQuestionRequest`, `CustomerAnswerDraft`, `classify_intent`, `retrieve_evidence`, `draft_customer_answer`
- **Operations**:
  - `SimulatedComment`, `SimulatedEvent`, `classify_comment`, `summarize_session`
- **Data**:
  - `load_synthetic_data`, `load_products`, `load_faqs`, `load_policies`, `get_effective_policies`, `search_records`

### 3.2. HTTP Backend Routes (`backend.main`)
- `GET /dashboard` (và `GET /`): Giao diện Operator Console Dashboard & Báo cáo chuẩn TPos (5 phân hệ).
- `GET /confirm` & `GET /confirm/{order_id}`: Form xác nhận đơn hàng COD cho khách hàng (ký HMAC `?token=...`, xác thực YouTube OAuth hoặc Live Chat OTP, ẩn trường số lượng khi đã chốt trên chat).
- `GET /health`: Trạng thái AI model, Ollama, MongoDB, Redis, Multi-Agent orchestrator và Vector RAG.
- `POST /api/plugin/comments`: Nhận bình luận từ Extension, phân loại 3 luồng có rào chắn (`auto_answer`, `policy_deflection`, `silent_drop`), gắn `intent_source`, `synthesis_source`, `processing_ms`, xác thực mã OTP live chat (nếu có), tự động tạo/dồn đơn COD và lưu vào MongoDB/Redis.
- `GET /api/plugin/comments` & `GET /api/plugin/summary`: Đọc danh sách bình luận, nguồn xử lý Hybrid AI, đơn hàng tự động và thống kê phiên livestream.
- `POST /api/plugin/comments/{comment_id}/thread`: Lưu ghi chú/phê duyệt bản nháp nội bộ và cập nhật `seller_action` trong MongoDB.
- `GET /api/orders/public-config`, `GET /api/orders/{order_id}/public`, `POST /api/orders/{order_id}/verification-challenge`, `GET /api/orders/{order_id}/verification-status`, `POST /api/orders/confirm`, `POST /api/orders/expire-pending`: Toàn bộ luồng tra cứu, xác thực chính chủ, xác nhận khóa đơn, đổi địa chỉ và tự hủy đơn quá hạn.
- `GET /api/reports/tpos/overview`, `GET /api/reports/tpos/export/*.csv`, `GET /reports/print`: Báo cáo 5 phân hệ chuẩn TPos, xuất CSV UTF-8 BOM và trang in A4 PDF.
- `GET /api/agent/architecture`, `GET /api/agent/tools`, `POST /api/agent/chat`, `POST /api/agent/rag/search`: Các route Multi-Agent và Vector RAG.
- `GET /api/store/products`, `GET /api/store/orders`, `POST / PATCH /api/store/orders/{order_id}/status`, `POST /api/store/seed`: Các route truy vấn sản phẩm, tồn kho, danh sách đơn hàng và cập nhật trạng thái xác nhận/hủy đơn từ MongoDB Repository.
- `GET /api/database/overview`: Trả về cấu trúc chi tiết và số lượng bản ghi của 13 MongoDB collections và 7 mẫu khóa Redis.

---

## 4. Lưu ý vận hành & Giới hạn an toàn

- `pyproject.toml` đã khai báo đầy đủ package data cho cả `ai` (`data/synthetic/*.json`, `evaluation/*.json`) và `backend` (`*.json`, `*.html`).
- Hệ thống vận hành theo mô hình **Guardrailed Autonomous Sales Agent (3 luồng có rào chắn)**:
  - Tự động trả lời câu hỏi bám sát bằng chứng (giá, tồn kho thực tế, ship/COD, đổi trả) và hỗ trợ lên đơn COD qua link `/confirm` (khóa tồn kho bằng `asyncio.Lock`).
  - Định tuyến các yêu cầu nhạy cảm (hoàn tiền, khiếu nại, mặc cả giá) sang kênh CSKH và ghi nhận `incidents` để chủ shop hậu kiểm; tuyệt đối không tự hoàn tiền hay tự sửa giá niêm yết.
  - Bỏ qua im lặng (`silent_drop`) đối với spam, prompt injection, câu khen thuần túy và chống echo loop 3 lớp.
- Bảo mật form `/confirm`: sử dụng token HMAC-SHA256, rate-limit theo IP, **không cho phép khách tự nhập `@handle`** (bắt buộc xác thực chính chủ qua YouTube OAuth hoặc Live Chat OTP Challenge gắn `challenge_secret`), khóa vĩnh viễn sau 1 lần xác nhận và che PII khi tra cứu lại.
- Các route quản trị (`/api/store/*`, `/api/reports/*`) hiện hướng tới môi trường vận hành nội bộ (`127.0.0.1:8000`); nếu triển khai công khai qua mạng cần bổ sung lớp xác thực HTTP/JWT kết hợp với `StoreDatabaseFacade.authorize_tenant(...)`.

## 5. Tài liệu liên quan

- [README dự án](README.md)
- [Kiến trúc AI, Backend & Extension](docs/AI_ARCHITECTURE.md)
- [Hợp đồng tích hợp API & Runtime](docs/AI_INTEGRATION_CONTRACT.md)
- [Hướng dẫn tích hợp Database & Redis Multi-Tenant](docs/DATABASE_INTEGRATION_GUIDE.md)
- [Kiến trúc Extension YouTube Live](docs/YOUTUBE_LIVE_EXTENSION_PLAN.md)
- [Báo cáo kiểm thử End-to-End & Phiên Livestream dài](docs/E2E_VERIFICATION_REPORT.md)
- [Báo cáo đánh giá Golden Cases](docs/EVALUATION_REPORT.md)
- [Báo cáo đánh giá Local Intent Model](docs/LOCAL_MODEL_EVALUATION.md)
