/**
 * Google Apps Script — Xác thực đơn hàng bằng tài khoản Google đã xác minh
 * Hỗ trợ chạy trực tiếp từ Google Form (Apps Script -> Trigger: On form submit).
 */

const BACKEND_WEBHOOK_URL = "https://artificial-usually-caps-sending.trycloudflare.com/api/webhooks/google-form/confirm-order";
const WEBHOOK_SECRET = ""; // Để trống nếu không đặt GOOGLE_FORM_WEBHOOK_SECRET trong .env

function onFormSubmit(e) {
  let respondentEmail = "";
  const answers = {};

  // 1. Đọc trực tiếp từ Google Form event (e.response)
  if (e && e.response) {
    try {
      respondentEmail = String(e.response.getRespondentEmail() || "").trim();
    } catch (_) {}
    try {
      const itemResponses = e.response.getItemResponses() || [];
      for (const ir of itemResponses) {
        const title = String(ir.getItem().getTitle() || "").trim();
        const val = String(ir.getResponse() || "").trim();
        if (title && val) answers[title] = val;
      }
    } catch (_) {}
  }

  // 2. Fallback nếu chạy từ Google Sheets trigger (e.namedValues)
  if (e && e.namedValues) {
    for (const k of Object.keys(e.namedValues)) {
      const val = (e.namedValues[k] && e.namedValues[k][0]) || "";
      if (String(val).trim() && !answers[k]) {
        answers[k] = String(val).trim();
      }
    }
  }

  const first = (keys) => {
    for (const k of keys) {
      for (const fieldName of Object.keys(answers)) {
        if (fieldName.toLowerCase().indexOf(k.toLowerCase()) !== -1) {
          return answers[fieldName];
        }
      }
    }
    return "";
  };

  if (!respondentEmail) {
    respondentEmail = first(["email", "địa chỉ email"]);
  }

  const handle = first(["tên kênh", "handle", "youtube"]);
  const phone = first(["số điện thoại", "sdt", "sđt", "phone"]);
  const address = first(["địa chỉ giao", "địa chỉ", "address"]);
  const qtyRaw = first(["số lượng", "quantity"]);

  const payload = {
    customer_email: respondentEmail,
    customer_handle: handle || null,
    phone: phone,
    shipping_address: address,
    allow_address_change: true,
    save_as_default: true,
    source: "google_form"
  };

  const qtyNum = parseInt(qtyRaw, 10);
  if (!isNaN(qtyNum) && qtyNum >= 1 && qtyNum <= 20) {
    payload.quantity = qtyNum;
  }

  const headers = { "Content-Type": "application/json" };
  if (WEBHOOK_SECRET) {
    headers["X-Webhook-Secret"] = WEBHOOK_SECRET;
  }

  const resp = UrlFetchApp.fetch(BACKEND_WEBHOOK_URL, {
    method: "post",
    contentType: "application/json",
    headers: headers,
    payload: JSON.stringify(payload),
    muteHttpExceptions: true
  });

  Logger.log("Verified Google Form (" + respondentEmail + ") -> HTTP " + resp.getResponseCode() + ": " + resp.getContentText());
}
