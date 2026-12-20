# AI hỗ trợ phiên livestream bán hàng

Hệ thống AI Agent, Vector RAG, Auto-Order khép kín, Báo cáo 5 phân hệ chuẩn TPos, Database Multi-Tenant và Chrome Extension cho đồ án tốt nghiệp **“Xây dựng AI Agent hỗ trợ phiên livestream bán hàng”** theo mô hình **Tự động hóa vận hành có rào chắn an toàn (Guardrailed Autonomous Sales Agent)**.

---

## Kiến trúc 4 tầng (4-Layer Clean Architecture)

Hệ thống được tổ chức tách biệt thành **4 tầng** rõ ràng từ giao diện thu thập dữ liệu đến tầng AI/nghiệp vụ và tầng lưu trữ đa gian hàng:

```mermaid
flowchart TD
    L1["Tầng 1: Presentation & Client<br/>Chrome Extension (extension/) · Operator Console & TPos Reports (/dashboard) · Order Form (/confirm)"]
    L2["Tầng 2: API Gateway & Application<br/>FastAPI Entrypoint (backend/main.py) · Modular Routers (backend/routes/) · AppRuntime · Schemas · Chat Safety"]
    L3["Tầng 3: Business Domain & AI Agent<br/>Order Parser · 3-Lane Comment Classifier · Order Lifecycle Service · TPos Reporting Service · ai/ (Multi-Agent, Vector RAG, Tools, Summarizer)"]
    L4["Tầng 4: Data Access & Persistence<br/>Repositories (tenant, catalog, livestream) · StoreDatabaseFacade · MongoDB (13 collections / Embedded Disk DB) · Redis (7 key patterns)"]

    L1 -->|HTTPS / REST JSON / CSV / HTML| L2
    L2 -->|Orchestration & Guardrails| L3
    L3 -->|TenantContext & Repository Contracts| L4
```

### Chi tiết các tầng trong mã nguồn

1. **Tầng 1 — Tầng Giao diện & Tương tác Khách hàng (Presentation & Client Layer)**
   - **YouTube Live Chrome Extension (`extension/`)**:
     - Thu thập bình luận thời gian thực (bao gồm Super Chat / `Paid Messages` và tin nhắn `AutoMod` trên YouTube Studio) với **2 công tắc độc lập** (`Collector` và `Auto-Reply` lưu qua `chrome.storage.local`) trên thanh player video, thanh công cụ đầu khung chat (`#livestream-ai-chat-toolbar`) và Popup (`popup.html`).
     - Tự động tách câu trả lời dài theo ranh giới từng món (`; `) thành nhiều tin nhắn liên tiếp (`[1/N]`, `[2/N]`...) phù hợp giới hạn 200 ký tự của YouTube Live Chat, kèm chống vòng lặp tự trả lời (`Anti-Echo Loop`) và tuân thủ tuyệt đối luồng `silent_drop`.
   - **Operator Console & Hệ thống Báo cáo chuẩn TPos (`backend/dashboard.html`)**:
     - Giao diện Vanilla HTML/JS thuần tại `/dashboard` (không phụ thuộc React/Node.js/CDN) gồm 2 phân khu: **Vận hành Live** (bình luận hiển thị rõ badge nguồn xử lý Hybrid AI `⚡ Rules` / `🤖 Local ML (conf)` / `🧠 Ollama LLM` / `📚 RAG Grounded` / `🛒 Order Engine` kèm độ trễ `⏱ ms`, thread, đơn hàng, Multi-Agent, Vector RAG, DB overview) và **Báo cáo chuẩn TPos (5 Phân hệ)** với biểu đồ SVG Cột+Đường, Donut, Xuất–Nhập–Tồn, CRM Bom hàng, xuất CSV UTF-8 BOM & In A4 PDF (`/reports/print`).
   - **Form Xác nhận Đơn hàng Khách hàng (`backend/order_confirm_form.html`)**:
     - Trang `/confirm/{order_id}?token=...` ký bảo mật HMAC-SHA256, khóa cố định **Mã đơn + Tên sản phẩm** (và **ẩn hoàn toàn trường số lượng** nếu khách đã nêu rõ số lượng trên live chat, đồng thời vẫn khóa cứng `409 quantity_locked` ở backend), tự tính lại Freeship (`>= $30.00`).
     - **Chống mạo danh tuyệt đối (không cho phép khách tự nhập `@handle`):**
       - Khi cấu hình `GOOGLE_OAUTH_CLIENT_ID`: bắt buộc **xác thực chủ kênh YouTube OAuth (`youtube.readonly`)** đối chiếu trực tiếp từ Google API (`403` nếu sai chủ kênh).
       - Khi chưa cấu hình OAuth (mặc định zero-config): dùng **Live Chat OTP Challenge** (`POST /api/orders/{order_id}/verification-challenge` sinh mã `XN-xxxx` gắn với `challenge_secret` chỉ lưu trên trình duyệt người mở form; backend chỉ xác thực khi **đúng tài khoản YouTube đã đặt đơn** bình luận mã đó trên live chat).
     - **Khóa vĩnh viễn sau 1 lần xác nhận** (`409` + che PII), đổi địa chỉ qua `?mode=change_address` bắt buộc xác thực chính chủ + nhập đúng SĐT cũ (`previous_phone`), kèm rate-limit chống dò theo IP.

2. **Tầng 2 — Tầng API & Điều phối Ứng dụng (API Gateway & Application Layer)**
   - **FastAPI Entrypoint (`backend/main.py`) & 4 Modular Routers (`backend/routes/`)**:
     - `backend/routes/comments.py`: Tiếp nhận comment (`POST /api/plugin/comments`), truy vấn danh sách, ghi chú thread nội bộ (`/thread`) và thống kê `/api/plugin/summary`.
     - `backend/routes/orders.py`: Danh sách đơn, cập nhật trạng thái/hoàn kho (`/api/store/orders/{order_id}/status`), tra cứu, tạo/kiểm tra Live Chat OTP Challenge (`/verification-challenge`, `/verification-status`) & xác nhận form `/confirm` (kèm HMAC token, YouTube OAuth/Live Chat OTP & rate-limit IP), cấu hình URL public (`/api/settings/form-url`) và hết hạn đơn giữ hàng (`/api/orders/expire-pending`).
     - `backend/routes/reports.py`: Báo cáo tổng hợp TPos (`GET /api/reports/tpos/overview`), 3 API tải CSV UTF-8 BOM (`cod-orders.csv`, `product-revenue.csv`, `inventory-ledger.csv`) và trang in A4 (`GET /reports/print`).
     - `backend/routes/store_and_agent.py`: Phục vụ giao diện HTML, `/health`, Multi-Agent (`/api/agent/*`), Vector RAG (`/api/agent/rag/search`), sản phẩm (`/api/store/products`), seed và `/api/database/overview`.
   - **Runtime, Schemas & Guardrails**: `backend/runtime.py` (`AppRuntime`, quản lý vòng đời DB + vòng lặp nền tự hủy đơn treo), `backend/schemas.py` (Pydantic v2 contracts & ngưỡng cấu hình) và `backend/chat_safety.py` (rate limiting & content moderation).

3. **Tầng 3 — Tầng Nghiệp vụ & Trí tuệ nhân tạo (Business Domain & AI Agent Layer)**
   - **Dịch vụ nghiệp vụ (`backend/`)**:
     - `backend/order_parser.py`: Bộ trích xuất NLP song ngữ Anh/Việt (có dấu & không dấu), lọc false positive, tách địa chỉ hai chiều, chống lọc SĐT YouTube (`0`/`o`/`không`), và phân biệt số nhà/thông số kỹ thuật (`65W`) với số lượng đặt (`2x`, `3c`, số từ `một`..`mười`).
     - `backend/comment_classifier.py`: Bộ phân loại hành động tự động **3 luồng có rào chắn**, câu phản hồi định tuyến CSKH, liệt kê **đầy đủ danh sách sản phẩm còn hàng** và Q&A giá/tồn kho/ship/COD trực tiếp từ kho thực tế.
     - `backend/order_service.py`: Xử lý vòng đời đơn hàng khép kín gồm chốt đơn với `asyncio.Lock`, tự động chốt COD cho khách cũ, **dồn đơn kiểu TPos**, cập nhật thông tin giao hàng qua form/chat và tự động hủy đơn quá hạn hoàn kho.
     - `backend/reporting_service.py` & `backend/reporting_exports.py`: Tổng hợp số liệu 5 phân hệ TPos, chấm điểm **Cảnh báo Bom hàng (CRM)**, xuất CSV UTF-8 BOM và render HTML khổ in A4.
   - **Gói AI Core (`ai/`) & Mô hình cục bộ**:
     - `ai/multi_agent.py`: **Multi-Agent StateGraph Orchestrator** điều phối **3 tác tử thời gian thực** (`IntentTriageAgent`, `ToolCallingRAGAgent`, `AnswerSynthesisReviewAgent`, cùng tác tử phân tích phiên offline `OperationsAnalyticsAgent`) trên `LangGraph` (có fallback `builtin_stategraph`).
     - `ai/vector_rag.py`: **Hybrid Vector RAG** dùng `FAISS IndexFlatIP` (chuẩn hóa L2 = Cosine Similarity) trên 27 tài liệu (sản phẩm, FAQ, chính sách), có fallback `ChromaDB` và vector nội bộ.
     - `ai/agent_tools.py`: Schema & bộ thực thi 8 công cụ Function/Tool Calling (`search_products`, `get_product_inventory`, `get_shipping_policy`, `get_return_policy`, `get_order_status`, `aggregate_frequent_questions_tool`, `identify_recurring_issues`, `summarize_livestream_session`).
     - `ai/customer_qa/`, `ai/operations/` (`comment_classifier`, `aggregation`, `session_summarizer`) & `ai/evaluation/`.
     - `backend/local_model.py`: Bộ phân loại ý định cục bộ `char_wb (2,5)` TF-IDF + `LogisticRegression` huấn luyện trên **650 mẫu cân bằng song ngữ Anh–Việt** (`SYN-LOCAL-INTENT-TRAIN-004`, 50 mẫu/nhãn × 13 nhãn) đạt **Accuracy `84.6%`**, **Macro Precision `94.9%`**, **Macro F1 `87.2%`**, **Selective Accuracy `100.0%`** (`76.9%` coverage) và **Unknown False-Accept `0.0%`**.
     - `backend/ollama_provider.py`: Client **Hybrid Local LLM qua Ollama** (`qwen2.5:1.5b-instruct` / `qwen2.5:3b-instruct`, hỗ trợ GPU CUDA) dùng cho Tool Calling & tổng hợp câu trả lời bám sát bằng chứng RAG, tự fallback về Grounded Synthesis khi Ollama tắt hoặc timeout.

4. **Tầng 4 — Tầng Truy cập & Lưu trữ Dữ liệu (Data Access & Persistence Layer)**
   - **Multi-Tenant Repositories (`backend/repositories/`)**: Tách biệt hoàn toàn khỏi gói `ai.*`, gồm `base.py` (`BaseRepository`, `BaseTenantRepository`), `tenant.py` (`CustomerRepository` lưu địa chỉ/SĐT/email mặc định), `catalog.py` (`ProductRepository` ghi sổ biến động `movements` Xuất–Nhập–Tồn) và `livestream.py` (`OrderRepository`, `CommentRepository`, `AnswerRepository`, `LivestreamRepository`).
   - **Database, Cache & Corpus (`backend/database/`, `backend/infrastructure/`, `ai/data/`)**:
     - `StoreDatabaseFacade` (`contracts.py`) kết nối **MongoDB 7.0 (`livestream_sales_db` — 13 collections)** + **Redis (7 mẫu khóa: `Hash`, `List`, `Stream`, `Pub/Sub`, `String`)** qua `cache.py` & `streams.py`.
     - Khi chạy độc lập không bật Docker, hệ thống tự kích hoạt `EmbeddedMongoDatabaseManager` lưu bền vững xuống đĩa (`backend/database/.local_db/livestream_sales_db.json`) và `EmbeddedRedisManager`.

---

## Tính năng cốt lõi & Mô hình Tự động hóa có Rào chắn an toàn (Guardrailed Autonomous Sales Agent)

### 1. Phân loại hành động tự động 3 luồng (thay thế cơ chế chờ duyệt thủ công)
- **Luồng 1 — Tự động trả lời ngay (`auto_answer`)**: Toàn bộ câu hỏi tiếng Việt (có dấu & không dấu) và tiếng Anh về **danh sách sản phẩm còn hàng** (liệt kê đầy đủ kèm giá & số lượng tồn thực), **giá bán**, **tồn kho từng món (`get_live_stock`)**, **thông tin sản phẩm**, **phí ship COD (`$4.99` / Freeship từ `\$30.00`)**, **thời gian xuất kho (3 ngày làm việc)** và **chính sách đổi trả (14 ngày)** được AI trả lời thẳng ra YouTube Live Chat kèm mã nguồn trích dẫn (`source_id`).
- **Luồng 2 — Định tuyến ngoại lệ theo chính sách (`policy_deflection`)**: Với các bình luận nhạy cảm như **yêu cầu hoàn tiền**, **khiếu nại**, **mặc cả giảm giá**, **đặt quá số lượng cho phép**, hoặc **câu hỏi ngoài catalog**, AI phản hồi lịch sự theo kịch bản định tuyến (VD: hướng dẫn nhắn mã đơn qua Hotline/Zalo CSKH `SUPPORT_HOTLINE_ZALO` hoặc nêu rõ giá niêm yết & Freeship), đồng thời tự động ghi nhận vào danh sách **Sự cố / Khiếu nại (`incidents`)** trong báo cáo phiên live để chủ shop hậu kiểm.
- **Luồng 3 — Chặn im lặng (`silent_drop`)**: Spam link, từ ngữ thô tục, tấn công `prompt_injection`, bình luận chủ kênh/echo và câu khen ngợi thuần túy (*"đèn bàn đẹp quá"*, *"quạt nhìn xịn ghê"*) bị bỏ qua im lặng — tuyệt đối không trả lời ra khung chat và chỉ tăng bộ đếm thống kê an toàn.

### 2. Khép kín tự động hóa luồng đơn hàng & Kiến trúc 4 tầng thu thập thông tin khách hàng
Để giải quyết triệt để bài toán *"khách ngại gõ nhiều ô thông tin"*, hệ thống kết hợp **4 tầng tự động hóa truy xuất thông tin khách hàng**:

1. **Tầng 1 — Khách cũ: Tự động hóa 100% ("1 comment là xong đơn")**:
   - Lưu `default_phone`, `default_shipping_address`, `default_email` vào hồ sơ khách hàng (`customers`) ngay sau lần xác nhận đầu tiên qua `/confirm`, đối thoại chat hoặc webhook.
   - Từ lần mua thứ 2 trở đi (trong cùng buổi live hoặc các buổi live sau), khách chỉ cần bình luận `"chốt 1 đèn bàn"` → hệ thống tự tra DB, tạo đơn mới riêng biệt ở trạng thái `confirmed / cod` và báo rõ *"Đã chốt thẳng đơn COD #ORD-LIVE-xxxx ... theo SĐT \*\*\*678 & địa chỉ cũ!"*.
2. **Tầng 2 — Khách mới: Giảm thao tác xuống 1–2 chạm**:
   - **Autofill trình duyệt & `localStorage` trên `/confirm`**: [order_confirm_form.html](backend/order_confirm_form.html) chuẩn hóa `autocomplete="name"`, `autocomplete="tel"`, `autocomplete="street-address"`, ẩn trường số lượng nếu đã chốt trên live chat và lưu `localStorage` (`ls_confirm_buyer_profile_v1`) để tự điền chỉ bằng 1 chạm trên Chrome/Safari di động.
   - **Tự động dồn đơn kiểu TPos (Order Merging)**: Nếu cùng `@handle` chốt thêm sản phẩm trong cùng phiên live (`ORDER_MERGE_WINDOW_HOURS = 4` giờ, chưa khóa form/chưa giao), hệ thống gộp vào 1 đơn chung, trừ đúng tồn kho phát sinh và tự tính lại Freeship (`>= $30.00`).
   - **Tự động hủy đơn treo quá hạn (Auto-Expiry)**: Tác vụ nền (mặc định 20 phút, `ORDER_PENDING_EXPIRY_MINUTES` hoặc `POST /api/orders/expire-pending`) tự hủy đơn `pending` chưa điền SĐT/địa chỉ và hoàn tồn kho về kho.
3. **Tầng 3 — Tối ưu thị trường Việt Nam: Zalo OA / Zalo Mini App**:
   - Sẵn sàng tích hợp webhook nhận SĐT xác thực 1 chạm từ API `getPhoneNumber` của Zalo Mini App và tự động chốt COD vào hệ thống.
4. **Tầng 4 — Hướng mở rộng đa nền tảng (Multi-Platform Adapter)**:
   - Kiến trúc tách rời Tầng 2 (`backend/routes/`) và Tầng 3 (`backend/order_service.py`) sẵn sàng mở rộng kết nối **YouTube Shopping** (Shopify/Shopee), **Facebook Graph API** (tự nhắn Messenger khi khách comment) và **TikTok Shop API** trên cùng lõi AI Agent & MongoDB Multi-Tenant.

### 3. Hệ thống Báo cáo chuẩn TPos (5 Phân hệ — `/dashboard` tab Báo cáo TPos)
1. **Doanh thu & Kết quả kinh doanh**: 6 thẻ KPI (`GMV`, `Net Revenue`, `Tổng đơn & tỷ lệ chốt COD`, `AOV`, `Phí ship & Giảm giá`, `Lợi nhuận gộp ước tính` theo `cost_price`) + Biểu đồ kết hợp Cột + Đường (SVG) theo giờ/ngày với bộ lọc toàn cục theo ngày và phiên live.
2. **Hóa đơn & Đối soát COD**: Biểu đồ Donut (SVG) phân bổ trạng thái đơn, bảng đối soát dòng tiền (`COD dự kiến`, `Đã thực thu`, `Treo chưa thanh toán`, `Đã hủy`, `Hoàn trả`) và Phễu chuyển đổi phiên live (`Comments -> Hot Leads -> Auto-Orders -> Confirmed COD`).
3. **Sản phẩm bán chạy & Sổ Xuất – Nhập – Tồn**: Top sản phẩm bán chạy theo doanh thu & tỷ trọng %, cùng bảng Xuất–Nhập–Tồn (`Tồn đầu | Xuất bán | Hoàn kho | Tồn cuối | Giá trị tồn | Cảnh báo`: Hết hàng / Sắp hết / Bán chậm / Ổn định).
4. **Tương tác YouTube Live, AI 3 luồng & Cảnh báo Bom hàng (CRM)**: Tích hợp trực tiếp `ai.operations.session_summarizer` (câu hỏi lặp lại & khuyến nghị), nhật ký Sự cố/Khiếu nại, chỉ số tương đương YouTube (`Total Comments`, `Unique Viewers`, `Paid Messages / Super Chat`), và chấm điểm **Cảnh báo Bom hàng** (`🟢 Uy tín`, `🟡 Cần chú ý`, `🔴 Nguy cơ bom hàng`).
5. **Xuất báo cáo & In PDF A4**: Xuất 3 file `.csv` chuẩn UTF-8 BOM mở tiếng Việt trên Excel (`Đơn COD`, `Doanh thu SP`, `Xuất–Nhập–Tồn`) và trang **In / Xuất PDF tổng kết phiên live khổ A4** (`GET /reports/print`).

### 4. Chống vòng lặp tự trả lời (Anti-Echo Loop) & Hàng đợi gửi chat tuần tự
- **Chống Infinite Echo Loop 3 lớp**:
  1. Hàm `extractCommentText` trong `extension/src/content/content.js` đọc thuộc tính `alt` của thẻ `<img class="emoji" alt="🤖">` do YouTube Live render.
  2. So khớp cả văn bản gốc lẫn chữ ký đã chuẩn hóa (`sentAiSignatures`), bỏ qua bình luận từ chủ kênh/quản trị viên (`authorType === 'owner' | 'moderator'`).
  3. Backend (`is_bot_echo_text`) chặn mọi văn bản mang mẫu phản hồi của bot hoặc bình luận từ `owner`/`moderator`.
- **Hàng đợi gửi tin đa đoạn (`chatSendQueue`)**: Sử dụng khóa mutex `isProcessingChatQueue`, khoảng nghỉ `CHAT_SEND_COOLDOWN_MS = 1800ms`, phát sự kiện `InputEvent` (`composed: true`), bảo toàn chữ streamer đang gõ dở, tự tách tin nhắn dài theo `; ` (`<= 195` ký tự mỗi đoạn `[i/N]`) và cập nhật trạng thái `Chat: Sent ✓` / `Chat: Send Failed ⚠` / `Chat: Restricted ⛔`.

---

## Cấu trúc thư mục

```text
ai/
  multi_agent.py          # Multi-Agent StateGraph orchestrator (3 tác tử real-time + analytics offline)
  vector_rag.py           # Hybrid Vector RAG (FAISS / ChromaDB / cosine fallback)
  agent_tools.py          # Function-calling tool definitions & executor
  customer_qa/            # schemas, intent, safety, retrieval, answer service
  data/                   # models, loading, access, search, synthetic JSON (products, faqs, policies, orders)
  evaluation/             # scenarios.json, runner.py, metrics.py
  operations/             # schemas, comment_classifier, aggregation, session_summarizer
backend/
  main.py                 # FastAPI entrypoint & router registration
  schemas.py              # Pydantic v2 request/response schemas & constants
  runtime.py              # AppRuntime, DB lifespan, in-memory fallbacks, auto-expiry loop
  order_parser.py         # Bilingual NLP parser (products, quantities, phone, shipping address)
  comment_classifier.py   # Guardrailed 3-lane classifier, catalog list & live stock/shipping Q&A
  order_service.py        # Closed-loop order lifecycle, merging, /confirm, returning buyers, expiry
  reporting_service.py    # TPos 5-module reporting aggregation & CRM Bom-hang risk scoring
  reporting_exports.py    # UTF-8 BOM CSV exporters & A4 printable HTML/PDF renderer
  routes/                 # FastAPI routers: comments.py, orders.py, reports.py, store_and_agent.py
  chat_safety.py          # Viewer rate limiter & content moderation
  local_model.py          # Local TF-IDF + LogisticRegression bilingual intent classifier
  ollama_provider.py      # Optional local Ollama LLM client
  dashboard.html          # Zero-dependency Vanilla JS Operator Console & TPos 5-Module Reporting UI (/dashboard)
  order_confirm_form.html # Locked customer confirmation form UI (/confirm/{order_id})
  e2e_verification.py     # End-to-end & 300-comment long-session verification runner
  database/               # MongoDB/Redis managers, embedded disk-persistent engine, 13 models, seed, facade
  repositories/           # Multi-tenant repositories (base, tenant, catalog, livestream)
  infrastructure/         # Redis operational cache, key patterns, Redis Streams
extension/                # Chrome Extension YouTube Live (Watch page, Popout Chat, Studio toolbar & Popup)
tests/                    # 15 automated end-to-end tests in test_e2e_livestream_pipeline.py
docs/                     # Kiến trúc, hợp đồng tích hợp, hướng dẫn DB, Google Form script & báo cáo
reports/                  # JSON evaluation & E2E verification reports
docker-compose.yml        # MongoDB 7.0 & Redis 7.2 local infrastructure
.env.example              # Cấu hình môi trường mẫu
AI_HANDOFF_REPORT.md      # Báo cáo bàn giao chi tiết
pyproject.toml
```

---

## Môi trường và chạy kiểm chứng trên Windows

Yêu cầu Python **3.11 trở lên**. Cài đặt dependencies cho backend và công cụ kiểm thử:

```powershell
python -m pip install -e ".[server]"
```

Chạy toàn bộ các lệnh biên dịch, đánh giá mô hình và kiểm thử End-to-End tại thư mục gốc repository:

```powershell
python -m compileall -q ai backend tests
python -m ai.evaluation.runner
python -m backend.local_model
python -m backend.e2e_verification
python -m unittest discover -s tests -v
```

- `python -m ai.evaluation.runner`: Chạy bộ golden cases và cập nhật `reports/evaluation_report.json` cùng `docs/EVALUATION_REPORT.md`.
- `python -m backend.local_model`: Huấn luyện và đánh giá mô hình phân loại ý định trên tập holdout độc lập, xuất `reports/local_intent_model_report.json` và `docs/LOCAL_MODEL_EVALUATION.md`.
- `python -m backend.e2e_verification`: Chạy kiểm thử toàn trình (End-to-End) và phiên livestream dài (300 bình luận liên tục + 25 bản tin trùng lặp DOM + kiểm tra đọc/ghi MongoDB Repository + Multi-Agent/RAG + kiểm tra hợp đồng an toàn Extension), xuất `reports/e2e_verification_report.json` và `docs/E2E_VERIFICATION_REPORT.md`.
- `python -m unittest discover -s tests -v`: Chạy toàn bộ **15 bộ kiểm thử tự động** trong `tests/test_e2e_livestream_pipeline.py` (bao gồm 3 luồng tự động hóa, liệt kê danh sách sản phẩm còn hàng, khách cũ tự chốt COD, dồn đơn TPos đạt Freeship, tự hủy đơn quá hạn hoàn kho, báo cáo 5 phân hệ TPos & cảnh báo Bom hàng, xuất CSV UTF-8 BOM & in A4, tiếng Việt không dấu, chống Echo Loop và lưu trữ bền vững qua restart).

---

## Khởi động Hạ tầng Database, Backend và Tunnel công khai

### 1. Khởi động MongoDB & Redis (Tùy chọn)

```powershell
docker compose up -d
```

Khi khởi động, `backend.main` tự động kết nối MongoDB/Redis, khởi tạo schema validators/indexes và nạp dữ liệu mẫu (`seed_demo_store_data` — bảo toàn tồn kho và đơn hàng đã có). Nếu không chạy Docker, backend tự động sử dụng `EmbeddedMongoDatabaseManager` lưu bền vững vào `backend/database/.local_db/livestream_sales_db.json`.

### 2. Chạy FastAPI Backend & Operator Console

```powershell
python -m uvicorn backend.main:app --host 0.0.0.0 --port 8000
```

- Mở **`http://127.0.0.1:8000/dashboard`** để theo dõi bình luận/đơn hàng thời gian thực (có badge nguồn Hybrid AI & độ trễ) và xem tab **Báo cáo chuẩn TPos (5 Phân hệ)**.
- Để khách hàng ngoài mạng truy cập được link form `/confirm/{order_id}`, chạy **Cloudflare Quick Tunnel** (`cloudflared tunnel --url http://127.0.0.1:8000`) và cập nhật URL công khai vào ô **Form URL Settings** trên Dashboard (hoặc `POST /api/settings/form-url`). Các route quản trị (`/dashboard`, `/api/store/*`, `/api/reports/*`...) tự động chặn truy cập ngoài `localhost` (`403`) trừ khi có header `X-Operator-Key` khớp `OPERATOR_API_KEY`.

### 3. Cấu hình Hybrid Ollama Local LLM (Khuyến nghị khi có GPU/RAM)

Mặc định hệ thống chạy hoàn toàn độc lập bằng Rules + Local ML (650 mẫu) + Grounded Synthesis. Để bật chế độ **Hybrid Local LLM** (dùng Ollama `qwen2.5:1.5b-instruct` hoặc `qwen2.5:3b-instruct` cho Tool Calling & tổng hợp câu trả lời bám sát bằng chứng RAG), tạo file `.env` và chạy `uvicorn` kèm `--env-file .env`:

```env
OLLAMA_ENABLED=true
OLLAMA_BASE_URL=http://127.0.0.1:11434
OLLAMA_MODEL=qwen2.5:1.5b-instruct
OLLAMA_TIMEOUT_SECONDS=20
```

```powershell
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --env-file .env
```

---

## Cài đặt và sử dụng Extension YouTube Live

1. Mở trình duyệt Chrome / Brave / Edge, truy cập `chrome://extensions/`.
2. Bật **Developer mode** (Chế độ cho nhà phát triển) ở góc trên bên phải.
3. Nhấn **Load unpacked** (Tải tiện ích đã giải nén) và chọn thư mục `extension/` trong dự án (bấm **Reload `↻`** mỗi khi cập nhật mã Extension).
4. Mở một video YouTube Live, cửa sổ **Popout Chat (`/live_chat`)** hoặc **YouTube Studio Live Control Room**:
   - Bật **`Collector`** và **`Auto-Reply`** thông qua nút **AI** trên player video, thanh công cụ **`AI Live`** ở đầu khung chat, hoặc Popup của Extension.
   - Khi khán giả bình luận, extension gửi về `POST /api/plugin/comments` và hiển thị chip lọc bình luận kèm trạng thái gửi (`✓`, `⚠`, `⛔`, `⏳`).
   - Các bình luận thuộc Luồng 1 (`auto_answer`) hoặc Luồng 2 (`policy_deflection`) sẽ được AI tự động trả lời thẳng ra YouTube Live Chat (tự chia `[1/N]` nếu vượt giới hạn 200 ký tự); Luồng 3 (`silent_drop`) bị bỏ qua im lặng.

---

## Tài liệu chi tiết

- [Kiến trúc AI, Backend & Extension](docs/AI_ARCHITECTURE.md)
- [Hợp đồng tích hợp API & Runtime](docs/AI_INTEGRATION_CONTRACT.md)
- [Hướng dẫn tích hợp Database & Redis Multi-Tenant](docs/DATABASE_INTEGRATION_GUIDE.md)
- [Kiến trúc Extension YouTube Live](docs/YOUTUBE_LIVE_EXTENSION_PLAN.md)
- [Báo cáo kiểm thử End-to-End & Phiên Livestream dài](docs/E2E_VERIFICATION_REPORT.md)
- [Báo cáo đánh giá Golden Cases](docs/EVALUATION_REPORT.md)
- [Báo cáo đánh giá Local Intent Model](docs/LOCAL_MODEL_EVALUATION.md)
- [Báo cáo bàn giao chi tiết](AI_HANDOFF_REPORT.md)
