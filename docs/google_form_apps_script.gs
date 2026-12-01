/**
 * Google Apps Script — Auto-confirm Livestream Orders from Google Form
 *
 * Attach this script to your Google Form (Menu ⋮ -> Script editor / Apps Script)
 * OR to the linked Google Sheet (Extensions -> Apps Script), then add an
 * installable trigger:
 *   Function: onFormSubmit
 *   Event source: From form (or From spreadsheet)
 *   Event type: On form submit
 */

// 1. Replace with your public backend URL (e.g. Cloudflare Tunnel / ngrok URL)
const BACKEND_WEBHOOK_URL = 'https://YOUR-PUBLIC-URL.trycloudflare.com/api/webhooks/google-form/confirm-order';

// 2. Optional: if you set GOOGLE_FORM_WEBHOOK_SECRET in backend .env, put the same value here
const WEBHOOK_SECRET = '';

function pickField(map, candidates) {
  const keys = Object.keys(map);
  for (var i = 0; i < candidates.length; i++) {
    var needle = candidates[i].toLowerCase();
    for (var j = 0; j < keys.length; j++) {
      var k = keys[j];
      if (k.toLowerCase().indexOf(needle) !== -1) {
        var val = map[k];
        if (Array.isArray(val)) val = val.join(', ');
        val = String(val || '').trim();
        if (val) return val;
      }
    }
  }
  return '';
}

function extractAnswersMap(e) {
  // Case A: Trigger attached to Google Sheet (e.namedValues)
  if (e && e.namedValues) {
    return e.namedValues;
  }
  // Case B: Trigger attached directly to Google Form (e.response)
  var map = {};
  if (e && e.response && typeof e.response.getItemResponses === 'function') {
    var items = e.response.getItemResponses();
    for (var i = 0; i < items.length; i++) {
      var title = items[i].getItem().getTitle();
      var ans = items[i].getResponse();
      map[title] = Array.isArray(ans) ? ans.join(', ') : String(ans || '');
    }
  }
  return map;
}

function extractRespondentEmail(e, answers) {
  // Verified Google email collected automatically when Form has "Collect email addresses -> Verified" enabled
  if (e && e.response && typeof e.response.getRespondentEmail === 'function') {
    var formEmail = String(e.response.getRespondentEmail() || '').trim();
    if (formEmail) return formEmail;
  }
  return pickField(answers, ['email address', 'địa chỉ email', 'email']);
}

function onFormSubmit(e) {
  var answers = extractAnswersMap(e);

  var rawQty = pickField(answers, ['số lượng', 'so luong', 'quantity', 'qty']);
  var parsedQty = rawQty ? parseInt(rawQty, 10) : null;

  var payload = {
    order_id: pickField(answers, ['mã đơn', 'ma don', 'order id', 'order_id', 'order code']) || null,
    customer_handle: pickField(answers, ['youtube', 'handle', 'tên kênh', 'ten kenh', 'tài khoản', 'tai khoan']) || null,
    customer_email: extractRespondentEmail(e, answers) || null,
    customer_name: pickField(answers, ['họ tên', 'ho ten', 'họ và tên', 'full name', 'recipient', 'tên người nhận']) || null,
    phone: pickField(answers, ['điện thoại', 'dien thoai', 'sđt', 'sdt', 'phone', 'mobile']),
    shipping_address: pickField(answers, ['địa chỉ', 'dia chi', 'address', 'giao hàng', 'shipping']),
    note: pickField(answers, ['ghi chú', 'ghi chu', 'note']) || null,
    quantity: parsedQty && parsedQty >= 1 && parsedQty <= 20 ? parsedQty : null,
    source: 'google_form'
  };

  if (!payload.phone || !payload.shipping_address) {
    Logger.log('Skipped submission: missing phone or shipping_address. Answers: ' + JSON.stringify(answers));
    return;
  }

  var headers = { 'Content-Type': 'application/json' };
  if (WEBHOOK_SECRET) {
    headers['X-Webhook-Secret'] = WEBHOOK_SECRET;
  }

  var response = UrlFetchApp.fetch(BACKEND_WEBHOOK_URL, {
    method: 'post',
    contentType: 'application/json',
    headers: headers,
    payload: JSON.stringify(payload),
    muteHttpExceptions: true
  });

  Logger.log('Webhook status ' + response.getResponseCode() + ': ' + response.getContentText());
}
