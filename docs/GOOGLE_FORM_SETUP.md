# Hướng dẫn xác nhận đơn hàng Livestream qua Form (Tích hợp sẵn & Google Form thật)

Hệ thống hỗ trợ **2 cách** để khách hàng tự điền SĐT & địa chỉ giao hàng COD (không cần nhắn SĐT công khai trên YouTube Live Chat, tránh bị YouTube ẩn tin):

---

## Cách 1: Dùng ngay Form xác nhận tích hợp sẵn trên Backend (Không cần cài đặt thêm)

- **Link Form chung (để ghim trên YouTube Live Chat / mô tả live):**
  - Chạy local: `http://127.0.0.1:8000/confirm`
  - Chạy public qua Cloudflare Tunnel: `https://<your-tunnel>.trycloudflare.com/confirm`
- **Link Form điền sẵn mã đơn:**
  - `http://127.0.0.1:8000/confirm/ORD-LIVE-0009`
- Trên **Dashboard** (`/dashboard`), bấm nút **Copy Form Link** ở khung *Livestream Customer Orders* để lấy link ghim.
- Khi khách đặt hàng trên YouTube Live, AI tự tạo đơn `pending` và trả lời mã đơn `#ORD-LIVE-xxxx` + nhắc khách điền vào Form đã ghim.
- Khách nhập **Mã đơn** (hoặc **@handle YouTube**), **SĐT**, **Địa chỉ** → bấm **Xác nhận đơn hàng COD** → Dashboard tự động cập nhật sang `confirmed / cod` kèm đầy đủ SĐT & địa chỉ ngay lập tức.

---

## Cách 2: Nối Google Form thật (`forms.gle/...`) về Backend qua Webhook

### Bước 1: Tạo Google Form gồm các câu hỏi sau
1. **Mã đơn hàng (Order ID)** — *Trả lời ngắn* (VD: `ORD-LIVE-0009`)
2. **Tên kênh YouTube (@handle)** — *Trả lời ngắn* (VD: `@minhduyhoang9118`)
3. **Họ và tên người nhận** — *Trả lời ngắn* *(không bắt buộc)*
4. **Số điện thoại (SĐT)** — *Trả lời ngắn* *(bắt buộc)*
5. **Địa chỉ giao hàng** — *Đoạn* *(bắt buộc)*
6. **Ghi chú** — *Trả lời ngắn* *(không bắt buộc)*

### Bước 2: Mở public URL cho backend local (nếu chạy trên máy cá nhân)
Chạy một lệnh Cloudflare Quick Tunnel (miễn phí, không cần tài khoản):
```powershell
cloudflared tunnel --url http://127.0.0.1:8000
```
Copy URL trả về (ví dụ `https://abc-xyz.trycloudflare.com`).

### Bước 3: Dán Apps Script & bật Trigger `On form submit`
1. Trong Google Form, bấm biểu tượng **⋮ (Thêm)** ở góc trên bên phải → **Trình chỉnh sửa tập lệnh (Apps Script)**.
2. Copy toàn bộ nội dung file `docs/google_form_apps_script.gs` dán vào.
3. Sửa `BACKEND_WEBHOOK_URL` thành `https://<your-tunnel>.trycloudflare.com/api/webhooks/google-form/confirm-order` (và điền `WEBHOOK_SECRET` nếu bạn có đặt `GOOGLE_FORM_WEBHOOK_SECRET` trong file `.env`).
4. Ở cột trái Apps Script, vào **Triggers (Biểu tượng đồng hồ)** → **Add Trigger**:
   - Function: `onFormSubmit`
   - Event source: `From form`
   - Event type: `On form submit`
5. Bấm **Save** và cấp quyền cho Script.

Từ giờ mỗi khi khách điền Google Form (`forms.gle/...`), đơn hàng tương ứng trên **Dashboard** sẽ tự động cập nhật SĐT, địa chỉ và chuyển sang trạng thái **`confirmed / cod`**!
