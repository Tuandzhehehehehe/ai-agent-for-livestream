"""Vietnamese & English NLP parsing for livestream orders, phone numbers, and shipping addresses."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import re
from typing import Any
import unicodedata

from ai.data import load_synthetic_data
from backend.database.models import utc_now

_BOT_ECHO_PATTERN = re.compile(
    r"^\s*(?:🤖|\[AI\])"
    r"|Order\s+#ORD-(?:LIVE|DEMO)-\d+\s+created!"
    r"|Updated\s+Order\s+#ORD-(?:LIVE|DEMO)-\d+"
    r"|Merged\s+into\s+Order\s+#ORD-(?:LIVE|DEMO)-\d+"
    r"|Auto-confirmed\s+COD\s+Order\s+#ORD-(?:LIVE|DEMO)-\d+"
    r"|Đã\s+(?:tạo|chốt|chốt\s+thẳng|cập\s+nhật|dồn\s+thêm\s+vào|tự\s+động\s+chốt\s+thẳng)\s+(?:đơn\s+(?:COD\s+)?)?#ORD-(?:LIVE|DEMO)-\d+"
    r"|/confirm/ORD-(?:LIVE|DEMO)-\d+"
    r"|Điền\s+SĐT\s*&\s*địa\s+chỉ\s+tại:|Confirm\s+phone\s*&\s*address:|theo\s+SĐT\s+\*\*\*\d{3}\s*&\s*địa\s+chỉ\s+cũ"
    r"|^(?:@[A-Za-z0-9_.-]+\s+)?(?:Draft\s*\(synthetic\s+demo\s+data\)|Bản\s+nháp\s*\(dữ\s+liệu\s+mô\s+phỏng\)|Draft:\s*(?:Order|Updated\s+Order)\s+#ORD-|Bản\s+nháp:\s*Đã\s+(?:tạo|chốt|cập\s+nhật)\s+đơn\s+#ORD-)"
    r"|the\s+catalog\s+lists\s+\d+\s+simulated\s+units\s+for"
    r"|In\s+stock\s*\(\d+\):|Shop\s+còn\s+\d+\s+SP:"
    r"|có\s+giá\s+niêm\s+yết\s+là\s+\$\d+\.\d{2}\s*\((?:còn|hiện)",
    re.IGNORECASE,
)

GREETING_PATTERN = re.compile(
    r"^\s*(?:hello|hi|hey|yo|good\s+(?:morning|afternoon|evening)|xin\s+chào|chào(?:\s+shop|\s+ad)?|hi\s+shop|hello\s+shop)[!.,?\s]*$",
    re.IGNORECASE,
)
GENERAL_POLICY_PATTERN = re.compile(
    r"\b(?:purchasing|purchase|buying|store|sales|order|shop)?\s*polic(?:y|ies)\b|\bchính\s+sách\b",
    re.IGNORECASE,
)
EXPLICIT_QUESTION_CUE_PATTERN = re.compile(
    r"[?？]|\b(?:what|how|which|where|when|who|why|can|could|does|do|is|are|tell\s+me|giá|gia|bao\s+nhiêu|bao\s+nhieu|còn\s+hàng|con\s+hang|còn\s+không|con\s+khong|hết\s+hàng|het\s+hang|phí\s+ship|phi\s+ship|freeship|cod|đổi\s+trả|doi\s+tra|trả\s+hàng|tra\s+hang|đổi\s+hàng|doi\s+hang|hoàn\s+trả|hoan\s+tra|chính\s+sách|chinh\s+sach|bảo\s+hành|bao\s+hanh|được\s+không|duoc\s+khong|duoc\s+ko|thông\s+tin|thong\s+tin|thông\s+số|thong\s+so|chất\s+liệu|chat\s+lieu|kích\s+thước|kich\s+thuoc|công\s+suất|cong\s+suat|màu\s+gì|mau\s+gi|dùng\s+sao|như\s+thế\s+nào|nhu\s+the\s+nao|tư\s+vấn|tu\s+van|cho\s+hỏi|cho\s+em\s+hỏi|cho\s+minh\s+hoi)\b",
    re.IGNORECASE,
)
COMPLIMENT_ONLY_PATTERN = re.compile(
    r"\b(?:đẹp\s+quá|dep\s+qua|xịn\s+ghê|xin\s+ghe|xịn\s+quá|xin\s+qua|xinh\s+quá|xinh\s+qua|dễ\s+thương|de\s+thuong|ưng\s+quá|ung\s+qua|thích\s+quá|thich\s+qua|tuyệt\s+vời|tuyet\s+voi|nhìn\s+(?:đẹp|xịn|xinh|sang|ưng)|nhin\s+(?:dep|xin|xinh|sang|ung)|looks?\s+(?:so\s+)?(?:good|great|nice|awesome|pretty|cool)|love\s+this|so\s+(?:pretty|cute|nice))\b",
    re.IGNORECASE,
)
_VIETNAMESE_DIACRITIC_PATTERN = re.compile(
    r"[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]",
    re.IGNORECASE,
)
VIETNAMESE_CHAR_PATTERN = _VIETNAMESE_DIACRITIC_PATTERN

_VI_STRONG_WORDS: frozenset[str] = frozenset({
    "khong", "duoc", "nhung", "nguoi", "muon", "nhieu", "chot", "giao", "hoan",
    "chinh", "sach", "thong", "khuyen", "sdt", "nhanh", "thich", "truoc", "duoi",
    "ngoai", "nhau", "cung", "phai", "ngay", "thang", "tuan", "chiec", "gium",
    "giup", "kiem", "chua", "dang", "xong", "hinh", "nhin", "chac", "biet", "hieu",
    "thay", "luon", "nua", "vay", "nhe", "nhi", "voi", "cua", "minh", "toi", "tui",
    "mua", "gia", "tien", "doi", "hanh", "chao", "diachi", "dienthoai", "sanpham",
    "baonhieu", "conhang", "hethang", "doitra", "baohanh",
})
_VI_SOFT_WORDS: frozenset[str] = frozenset({
    "cho", "dat", "lay", "ban", "con", "het", "hang", "phi", "tra", "bao", "em",
    "anh", "chi", "ko", "dc", "kh", "gi", "nao", "sao", "cai", "nay", "kia", "do",
    "day", "dau", "co", "khac", "mau", "loai", "mon", "don", "san", "pham", "dia",
    "tu", "van", "tin", "may", "mot", "hai", "ba", "bon", "nam", "sau", "bay",
    "tam", "chin", "muoi", "den", "quat", "coc", "binh", "tui", "am", "khan",
    "sac", "son", "bot", "dep", "tot", "xin", "cam", "nha", "oi", "sp", "them",
    "tat", "ca", "dung", "lau", "ship",
})
_EN_STOPWORDS: frozenset[str] = frozenset({
    "the", "is", "are", "was", "were", "what", "how", "where", "when", "which",
    "who", "why", "does", "do", "did", "can", "could", "would", "should", "will",
    "this", "that", "these", "those", "have", "has", "had", "my", "your", "our",
    "their", "you", "we", "they", "please", "thank", "thanks", "want", "need",
    "like", "buy", "order", "price", "stock", "available", "shipping", "delivery",
    "return", "refund", "address", "change", "update", "much", "many", "sell",
    "products", "product", "items", "item", "about", "more", "info", "information",
    "details", "for", "with", "from",
})
ORDER_ACTION_PATTERN = re.compile(
    r"\b(?:buy|purchase|checkout|book|order|place\s+an?\s+order|i\s+want\s+to\s+(?:buy|order)|i'?d\s+like\s+to\s+(?:buy|order)|i'?ll\s+take|i\s+will\s+take|chốt|chot|chốt\s+đơn|chot\s+don|lên\s+đơn|len\s+don|mua|đặt|dat|đặt\s+hàng|dat\s+hang|lấy|lay|cho\s+(?:em|mình|minh|anh|chị|chi|tôi|toi|shop)\s+(?:mua|đặt|dat|lấy|lay|chốt|chot|\d+|một|mot|hai|ba|bốn|bon|năm|nam))\b",
    re.IGNORECASE,
)
_NEGATIVE_ORDER_PATTERN = re.compile(
    r"\b(?:don'?t|do\s+not|never|not|won'?t|wouldn'?t|shouldn'?t|cannot|can'?t)\s+(?:buy|order|purchase|take|get|book)\b"
    r"|\b(?:buy|order|purchase)\s+(?:something|anything)?\s*later\b"
    r"|\b(?:maybe\s+later|give\s+me\s+a\s+(?:shoutout|hand|break|second|minute))\b"
    r"|\b(?:đừng|dung|không|khong|chưa|chua|chẳng|chang|ko|k)\s*(?:muốn\s+|muon\s+|nên\s+|nen\s+|định\s+|dinh\s+|cần\s+|can\s+)?(?:mua|chốt|chot|đặt|dat|lấy|lay)\b"
    r"|\b(?:phân\s+vân|phan\s+van|suy\s+nghĩ\s+thêm|suy\s+nghi\s+them)\b"
    r"|\b(?:mua|đặt|dat)\s+sau(?!\s+(?:cái|cai|chiếc|chiec|hộp|hop|bình|binh|cây|cay|thỏi|thoi|bộ|bo|túi|tui|ly|cốc|coc|đèn|den|quạt|quat|khăn|khan|son|mic|ấm|am|bột|bot|củ|cu|sạc|sac)\b)\b",
    re.IGNORECASE,
)
_PAST_OR_INQUIRY_ORDER_PATTERN = re.compile(
    r"\b(?:already\s+(?:bought|ordered|purchased)|bought|ordered\s+(?:last|yesterday|a\s+week|two\s+days)|purchased\s+(?:last|yesterday)|where\s+is\s+my\s+order|track\s+my\s+order|check\s+my\s+order|my\s+order\s+status|order\s+status|take\s+a\s+look|take\s+care|take\s+time)\b"
    r"|\b(?:đã\s+(?:mua|đặt|nhận)|mua\s+(?:tuần\s+trước|tuan\s+truoc|hôm\s+qua|hom\s+qua|lần\s+trước|lan\s+truoc|tháng\s+trước|thang\s+truoc|hôm\s+trước|hom\s+truoc)|đơn\s+(?:hàng\s+)?của\s+(?:mình|tôi|em)\s+(?:đâu|ở\s+đâu|sao\s+rồi|khi\s+nào\s+giao)|don\s+(?:hang\s+)?cua\s+(?:minh|toi|em)\s+(?:dau|o\s+dau|sao\s+roi|khi\s+nao\s+giao))\b",
    re.IGNORECASE,
)
# Unaccented past-tense check (requires subject pronoun before 'da' so polite 'dạ mua ...' is never mistaken for 'đã mua')
_UNACCENTED_PAST_ORDER_PATTERN = re.compile(
    r"\b(?:toi|minh|em|anh|chi)\s+da\s+(?:mua|dat|nhan)\b",
    re.IGNORECASE,
)
_BUY_ALL_PATTERN = re.compile(
    r"\b(?:tất\s+cả|tat\s+ca|toàn\s+bộ|toan\s+bo|hết\s+luôn|het\s+luon|(?:mua|chốt|chot|đặt|dat|lấy|lay)\s+hết|(?:mua|chot|dat|lay)\s+het|all\s+(?:of\s+)?(?:the\s+|remaining\s+)?|buy\s+all|take\s+all|order\s+all|everything\s+left|all\s+remaining)\b",
    re.IGNORECASE,
)
# NOTE (interim workaround): Expanding _INFO_INQUIRY_PATTERN is a temporary regex hack
# to reduce false-positive orders on inquiry comments containing buy verbs (e.g. "mua ... co freeship ko").
# Regex rules cannot exhaustively cover natural-language ambiguity; an LLM-based intent
# disambiguation layer is needed for a proper root-cause solution.
_INFO_INQUIRY_PATTERN = re.compile(
    r"\b(?:how\s+much|what\s+is|what\s+are|how\s+long|when\s+will|where\s+is|is\s+it\s+in\s+stock|in\s+stock\s*\?|do\s+you\s+have\s+any"
    r"|gia\s+bao\s+nhieu|bao\s+nhieu\s+tien|gia\s+sao|con\s+hang\s+(?:khong|ko|k)|con\s+(?:khong|ko|k)|het\s+hang\s+chua"
    r"|phi\s+ship|tien\s+ship|ton\s+ship|tinh\s+ship|ship\s+bao\s+(?:nhieu|lau)|giao\s+bao\s+lau|bao\s+lau\s+(?:nhan|giao|toi|ve)|may\s+ngay\s+(?:nhan|giao|toi)"
    r"|co\s+(?:duoc\s+)?(?:freeship|free\s+ship|mien\s+phi|bao\s+hanh|doi\s+tra|giam\s+gia|tang\s+kem|ton\s+ship|ship\s+cod)\b"
    r"|bao\s+hanh\s+(?:khong|ko|k|bao\s+lau|may\s+thang)"
    r"|doi\s+tra\s+(?:khong|ko|k|duoc|nhu\s+the\s+nao))\b",
    re.IGNORECASE,
)
PHONE_PATTERN = re.compile(
    r"(?<!\d)(?:\+84|0)\d(?:[\s.\-/_]?\d){7,9}(?!\d)"
    r"|(?<![A-Za-z0-9])[oO]\s*[2-9](?:[\s.\-/_]?\d){7,9}(?!\d)"
    r"|\b(?:không|khong|ko)\s+[2-9](?:[\s.\-/_]?\d){7,9}(?!\d)"
    r"|(?<!\d)\+\d{1,3}[\s.\-/_]?\d{2,4}[\s.\-/_]?\d{3,4}[\s.\-/_]?\d{3,4}(?!\d)"
    r"|(?<!\d)\d{3}[\s.\-/_]\d{3}[\s.\-/_]\d{4}(?!\d)",
    re.IGNORECASE,
)
LABELED_PHONE_PATTERN = re.compile(
    r"\b(?:sđt|sdt|số\s+điện\s+thoại|so\s+dien\s+thoai|điện\s+thoại|dien\s+thoai|phone(?:\s+number)?|tel|mobile|call)\b\s*(?:is|là|la)?\s*[:\-]?\s*((?:\+|(?:không|khong|ko)\s+|[oO]\s*)?\d(?:[\s.\-/_]?\d){7,11})(?!\d)",
    re.IGNORECASE,
)
_ADDRESS_MARKER_START_PATTERN = re.compile(
    r"\b(?:địa\s+chỉ(?:\s+(?:giao\s+hàng|nhận\s+hàng|mới|khác))?|dia\s+chi(?:\s+(?:giao\s+hang|nhan\s+hang|moi|khac))?|đ/c|d/c|shipping\s+address|address|deliver\s+to|delivery\s+to|live\s+at|giao\s+tới|giao\s+toi|giao\s+đến|giao\s+den|giao\s+về|giao\s+ve|ship\s+to|ship\s+tới|ship\s+toi|nhận\s+tại|nhan\s+tai)\b\s*(?:is|là|la)?\s*[:\-]?\s*",
    re.IGNORECASE,
)
_ORDER_CLAUSE_BOUNDARY_IN_ADDRESS_PATTERN = re.compile(
    r"(?:[,;.\-]|\s)+\b(?:chốt|chot|chốt\s+đơn|chot\s+don|lên\s+đơn|len\s+don|mua|đặt|dat|đặt\s+hàng|dat\s+hang|lấy|lay|buy|purchase|order|checkout|book|i\s+want\s+to\s+(?:buy|order)|i'?ll\s+take|cho\s+(?:em|mình|minh|anh|chị|chi|tôi|toi|shop)\s+(?:mua|đặt|dat|lấy|lay|chốt|chot|\d+|một|mot|hai|ba|bốn|bon|năm|nam))\b",
    re.IGNORECASE,
)
_DEFERRED_OR_INVALID_ADDRESS_PATTERN = re.compile(
    r"\b(?:nhắn\s+sau|nhan\s+sau|gửi\s+sau|gui\s+sau|bổ\s+sung\s+sau|bo\s+sung\s+sau|inbox|ib\b|nhắn\s+riêng|nhan\s+rieng|chưa\s+có|chua\s+co|shop\s+ở\s+đâu|shop\s+o\s+dau|ở\s+đâu\s+vậy|o\s+dau\s+vay)\b",
    re.IGNORECASE,
)
_ADDRESS_LOCATION_HINT_PATTERN = re.compile(
    r"\b(?:quận|quan|q\.?\d+|phường|phuong|p\.?\d+|huyện|huyen|tỉnh|tinh|tp\.?|hcm|hà\s+nội|ha\s+noi|đà\s+nẵng|da\s+nang|đường|duong|phố|pho|ngõ|ngo|hẻm|hem|số\s+nhà|so\s+nha|street|st|dist|district|ward|city)\b",
    re.IGNORECASE,
)
_FAN_PERSON_IDIOM_PATTERN = re.compile(
    r"\b(?:huge|big|biggest|super|loyal|true|real|diehard|a|your|his|her|our|their)\s+fan\b|\bfan\s+(?:of|club)\b",
    re.IGNORECASE,
)
_SON_ENGLISH_KINSHIP_PATTERN = re.compile(
    r"\b(?:my|our|his|her|your|their|a|the|oldest|youngest|little|dear)\s+son\b|\bson\s+(?:loves|likes|wants|is|was|has)\b",
    re.IGNORECASE,
)

_PRODUCT_ALIASES: dict[str, tuple[str, ...]] = {
    "SYN-PROD-001": ("lumanest", "desk lamp", "lamp", "đèn bàn", "den ban"),
    "SYN-PROD-002": ("pebblebrook", "ceramic mug", "mug", "cốc sứ", "coc su", "ly sứ", "ly su", "cốc"),
    "SYN-PROD-003": ("kettle fern", "mini kettle", "kettle", "ấm đun", "am dun", "ấm siêu tốc", "am sieu toc"),
    "SYN-PROD-004": ("cloudstep", "canvas tote", "tote bag", "tote", "túi tote", "tui tote", "túi vải", "tui vai"),
    "SYN-PROD-005": ("northstar", "knit scarf", "scarf", "khăn choàng", "khan choang", "khăn len", "khan len", "khăn", "khan"),
    "SYN-PROD-006": ("morrow", "desk charger", "usb charger", "65w charger", "charger", "củ sạc", "cu sac", "sạc usb", "sac usb", "sạc nhanh", "sac nhanh"),
    "SYN-PROD-007": ("aurora", "studio ringlight", "ringlight", "ring light", "đèn livestream", "den livestream", "đèn ringlight", "den ringlight"),
    "SYN-PROD-008": ("velvet", "matte lipstick", "lipstick", "son môi", "son moi", "son lì", "son li", "son kem", "thỏi son", "thoi son", "cây son", "cay son", "son"),
    "SYN-PROD-009": ("breeze", "portable fan", "handheld fan", "mini fan", "quạt cầm tay", "quat cam tay", "quạt mini", "quat mini", "quạt", "quat", "fan"),
    "SYN-PROD-010": ("zenith", "wireless microphone", "microphone", "lavalier", "mic không dây", "mic khong day", "micro không dây", "micro khong day", "micro", "mic"),
    "SYN-PROD-011": ("matcha glow", "collagen powder", "matcha", "collagen", "bột matcha", "bot matcha", "bột collagen", "bot collagen"),
    "SYN-PROD-012": ("solaris", "insulated bottle", "thermal flask", "bottle", "bình giữ nhiệt", "binh giu nhiet"),
}
_EN_WORD_QTY: dict[str, int] = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}
_VI_ACCENTED_WORD_QTY: dict[str, int] = {
    "một": 1,
    "hai": 2,
    "bốn": 4,
    "năm": 5,
    "sáu": 6,
    "bảy": 7,
    "tám": 8,
    "chín": 9,
    "mười": 10,
}
_VI_UNACCENTED_WORD_QTY: dict[str, int] = {
    "mot": 1,
    "hai": 2,
    "ba": 3,
    "bon": 4,
    "nam": 5,
    "sau": 6,
    "bay": 7,
    "tam": 8,
    "chin": 9,
    "muoi": 10,
}
_ORDER_BLOCKED_KEYWORDS = (
    "refund",
    "return",
    "cancel",
    "damaged",
    "broken",
    "hoàn tiền",
    "hoan tien",
    "hủy đơn",
    "huy don",
    "đổi trả",
    "doi tra",
)


class OrderParseAttempt:
    """Structured result of parsing a livestream comment for purchase intent."""

    def __init__(
        self,
        items: list[tuple[Any, int]],
        *,
        invalid_quantity_reason: str | None = None,
        phone: str | None = None,
        shipping_address: str | None = None,
        explicit_qty_product_ids: set[str] | None = None,
        buy_all_product_ids: set[str] | None = None,
    ) -> None:
        self.items = items
        self.invalid_quantity_reason = invalid_quantity_reason
        self.phone = phone
        self.shipping_address = shipping_address
        self.explicit_qty_product_ids: set[str] = set(explicit_qty_product_ids or ())
        self.buy_all_product_ids: set[str] = set(buy_all_product_ids or ())


def to_safe_id(raw_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._@-]+", "_", raw_id.strip()).strip("_")
    if not cleaned:
        return "id"
    if len(cleaned) <= 128:
        return cleaned
    digest = hashlib.sha1(cleaned.encode("utf-8")).hexdigest()[:12]
    return f"{cleaned[:115]}_{digest}"


def safe_timestamp_to_datetime(timestamp_ms: int) -> datetime:
    try:
        return datetime.fromtimestamp(timestamp_ms / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return utc_now()


def strip_accents(text: str) -> str:
    decomp = unicodedata.normalize("NFD", text)
    stripped = "".join(ch for ch in decomp if unicodedata.category(ch) != "Mn")
    return stripped.replace("đ", "d").replace("Đ", "D")


def is_bot_echo_text(text: str) -> bool:
    return bool(_BOT_ECHO_PATTERN.search(text.strip()))


def is_vietnamese_text(text: str) -> bool:
    """Detect Vietnamese text across NFC/NFD accented input and unaccented Vietnamese."""
    if not text:
        return False
    normalized = unicodedata.normalize("NFC", text)
    if _VIETNAMESE_DIACRITIC_PATTERN.search(normalized):
        return True
    tokens = re.findall(r"[a-z]+", normalized.casefold())
    if not tokens:
        return False
    strong_vi = sum(1 for tok in tokens if tok in _VI_STRONG_WORDS)
    en_hits = sum(1 for tok in tokens if tok in _EN_STOPWORDS)
    if strong_vi >= 1 and en_hits <= strong_vi + 1:
        return True
    soft_vi = sum(1 for tok in tokens if tok in _VI_SOFT_WORDS)
    return soft_vi >= 2 and en_hits == 0


def is_pure_compliment(text: str) -> bool:
    if "?" in text or "？" in text:
        return False
    low = text.casefold()
    unacc = strip_accents(low)
    if EXPLICIT_QUESTION_CUE_PATTERN.search(low) or EXPLICIT_QUESTION_CUE_PATTERN.search(unacc):
        return False
    if ORDER_ACTION_PATTERN.search(low) or ORDER_ACTION_PATTERN.search(unacc):
        return False
    return bool(COMPLIMENT_ONLY_PATTERN.search(low) or COMPLIMENT_ONLY_PATTERN.search(unacc))


def normalize_phone_digits(raw: str) -> str:
    cleaned = raw.strip()
    cleaned = re.sub(r"^(?:không|khong|ko)\s+", "0", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^[oO]\s*", "0", cleaned)
    return re.sub(r"[\s.\-/_]+", "", cleaned)


def extract_phone_number(text: str) -> str | None:
    match = PHONE_PATTERN.search(text)
    if match:
        return normalize_phone_digits(match.group(0))
    labeled = LABELED_PHONE_PATTERN.search(text)
    if labeled:
        return normalize_phone_digits(labeled.group(1))
    return None


def looks_like_standalone_address(text: str) -> bool:
    """Detect an unlabeled street/location address (e.g. '123 Nguyen Hue, District 1, HCM') for an open order."""
    cleaned = text.strip()
    if len(cleaned) < 6 or len(cleaned) > 250 or "?" in cleaned or "？" in cleaned:
        return False
    if _DEFERRED_OR_INVALID_ADDRESS_PATTERN.search(cleaned) or _DEFERRED_OR_INVALID_ADDRESS_PATTERN.search(
        strip_accents(cleaned)
    ):
        return False
    if _INFO_INQUIRY_PATTERN.search(cleaned) or _INFO_INQUIRY_PATTERN.search(strip_accents(cleaned)):
        return False
    if is_pure_compliment(cleaned):
        return False
    dataset = load_synthetic_data()
    if find_all_products_in_text(cleaned, dataset.products):
        return False
    has_location_hint = bool(
        _ADDRESS_LOCATION_HINT_PATTERN.search(cleaned)
        or _ADDRESS_LOCATION_HINT_PATTERN.search(strip_accents(cleaned))
    )
    has_street_number = bool(
        re.search(r"\b\d+[A-Za-z]?(?:/\d+[A-Za-z]?)?\s+[A-Za-zÀ-ỹ]{2,}", cleaned)
    )
    word_count = len(cleaned.split())
    return (has_location_hint and word_count >= 2) or (has_street_number and word_count >= 3)


def locate_address_span(text: str) -> tuple[str | None, tuple[int, int] | None]:
    """Locate (cleaned_shipping_address, (span_start, span_end)) without swallowing trailing product clauses."""
    match = _ADDRESS_MARKER_START_PATTERN.search(text)
    if not match:
        return None, None

    marker_start = match.start()
    content_start = match.end()
    tail = text[content_start:]
    cut_idx = len(tail)

    for candidate_tail in (tail, strip_accents(tail)):
        b_match = _ORDER_CLAUSE_BOUNDARY_IN_ADDRESS_PATTERN.search(candidate_tail)
        if b_match and b_match.start() > 0:
            cut_idx = min(cut_idx, b_match.start())

    dataset = load_synthetic_data()
    for cm in re.finditer(r"[,;]+", tail[:cut_idx]):
        if cm.start() < 3:
            continue
        after_delim = tail[cm.end() : cut_idx]
        first_piece = re.split(r"[,;]", after_delim)[0].strip()
        if not first_piece:
            continue
        if not _ADDRESS_LOCATION_HINT_PATTERN.search(first_piece) and not _ADDRESS_LOCATION_HINT_PATTERN.search(
            strip_accents(first_piece)
        ):
            if match_product_in_segment(first_piece, dataset.products, full_text=first_piece) is not None:
                cut_idx = min(cut_idx, cm.start())
                break

    undelim_qty_pattern = re.compile(
        r"\s+(?:\d+\s*(?:x|c|cái|cai|chiếc|chiec|hộp|hop|bình|binh|cây|cay|thỏi|thoi|bộ|bo|túi|tui|ly|cốc|coc)\b"
        r"|(?:một|mot|hai|ba|bốn|bon|năm|nam|sáu|sau)\s+(?:cái|cai|chiếc|chiec|hộp|hop|bình|binh|cây|cay|thỏi|thoi|bộ|bo|túi|tui|ly|cốc|coc)\b)",
        re.IGNORECASE,
    )
    for qm in undelim_qty_pattern.finditer(tail[:cut_idx]):
        if qm.start() < 5:
            continue
        trailing_seg = tail[qm.start() : cut_idx].strip()
        if match_product_in_segment(trailing_seg, dataset.products, full_text=trailing_seg) is not None:
            cut_idx = min(cut_idx, qm.start())
            break

    raw_addr = tail[:cut_idx]
    span = (marker_start, content_start + cut_idx)

    if _DEFERRED_OR_INVALID_ADDRESS_PATTERN.search(raw_addr) or _DEFERRED_OR_INVALID_ADDRESS_PATTERN.search(
        strip_accents(raw_addr)
    ):
        return None, span

    cleaned_addr = PHONE_PATTERN.sub(" ", raw_addr)
    cleaned_addr = LABELED_PHONE_PATTERN.sub(" ", cleaned_addr)
    cleaned_addr = re.sub(
        r"\b(?:sđt|sdt|số\s+điện\s+thoại|so\s+dien\s+thoai|điện\s+thoại|dien\s+thoai|phone(?:\s+number)?|tel|mobile|liên\s+hệ|lien\s+he)\b\s*[:\-]?",
        " ",
        cleaned_addr,
        flags=re.IGNORECASE,
    )
    cleaned_addr = re.sub(r"\s+", " ", cleaned_addr).strip(" ,;:-.")
    return (cleaned_addr if len(cleaned_addr) >= 3 else None), span


def extract_shipping_address(text: str) -> str | None:
    addr_val, _ = locate_address_span(text)
    return addr_val


def strip_shipping_and_phone_spans(text: str) -> str:
    """Remove only the address span and phone numbers from order text while preserving product clauses."""
    _, addr_span = locate_address_span(text)
    if addr_span is not None:
        s_idx, e_idx = addr_span
        without_addr = f"{text[:s_idx]} , {text[e_idx:]}"
    else:
        without_addr = text
    without_phone = PHONE_PATTERN.sub(" ", without_addr)
    without_phone = LABELED_PHONE_PATTERN.sub(" ", without_phone)
    without_labels = re.sub(
        r"\b(?:sđt|sdt|số\s+điện\s+thoại|so\s+dien\s+thoai|điện\s+thoại|dien\s+thoai|phone|tel|địa\s+chỉ|dia\s+chi)\b\s*[:\-]?",
        " ",
        without_phone,
        flags=re.IGNORECASE,
    )
    without_loc = re.sub(
        r"\b(?:ở|o|tại|tai)?\s*(?:quận|quan|q\.?|phường|phuong|p\.?|huyện|huyen)\s*\d+[a-z]?\b",
        " ",
        without_labels,
        flags=re.IGNORECASE,
    )
    return re.sub(r"\s+", " ", without_loc).strip()


def _alias_allowed_in_context(alias: str, full_text: str) -> bool:
    low = full_text.casefold()
    if alias == "fan" and _FAN_PERSON_IDIOM_PATTERN.search(low):
        return False
    if alias == "son":
        if _SON_ENGLISH_KINSHIP_PATTERN.search(low):
            return False
        if not is_vietnamese_text(full_text):
            return False
    return True


def match_product_in_segment(
    segment: str,
    products: tuple[Any, ...],
    *,
    full_text: str | None = None,
) -> Any | None:
    ctx_text = full_text if full_text is not None else segment
    lowered = segment.casefold()
    unaccented = strip_accents(lowered)
    matched = None
    best_len = 0
    for product in products:
        prod_name_low = product.name.casefold()
        if product.id.casefold() in lowered or prod_name_low in lowered:
            if len(prod_name_low) > best_len:
                matched = product
                best_len = len(prod_name_low)
            continue
        for alias in _PRODUCT_ALIASES.get(product.id, ()):
            if not _alias_allowed_in_context(alias, ctx_text):
                continue
            alias_unacc = strip_accents(alias)
            if (
                re.search(rf"\b{re.escape(alias)}\b", lowered)
                or re.search(rf"\b{re.escape(alias_unacc)}\b", unaccented)
            ) and len(alias) > best_len:
                matched = product
                best_len = len(alias)
    return matched


def find_all_products_in_text(text: str, products: tuple[Any, ...]) -> list[Any]:
    lowered = text.casefold()
    unaccented = strip_accents(lowered)
    found: list[tuple[int, Any]] = []
    for product in products:
        prod_name_low = product.name.casefold()
        pos = lowered.find(prod_name_low)
        if pos != -1:
            found.append((pos, product))
            continue
        id_pos = lowered.find(product.id.casefold())
        if id_pos != -1:
            found.append((id_pos, product))
            continue
        best_pos = -1
        best_len = 0
        for alias in _PRODUCT_ALIASES.get(product.id, ()):
            if not _alias_allowed_in_context(alias, text):
                continue
            m = re.search(rf"\b{re.escape(alias)}\b", lowered)
            if not m:
                alias_unacc = strip_accents(alias)
                m = re.search(rf"\b{re.escape(alias_unacc)}\b", unaccented)
            if m and len(alias) > best_len:
                best_pos = m.start()
                best_len = len(alias)
        if best_pos != -1:
            found.append((best_pos, product))
    found.sort(key=lambda item: item[0])
    return [p for _, p in found]


def _find_product_span_in_segment(segment: str, product: Any | None) -> tuple[int, int] | None:
    if product is None:
        return None
    lowered = segment.casefold()
    unaccented = strip_accents(lowered)
    prod_name_low = product.name.casefold()
    pos = lowered.find(prod_name_low)
    if pos != -1:
        return (pos, pos + len(prod_name_low))
    id_low = product.id.casefold()
    id_pos = lowered.find(id_low)
    if id_pos != -1:
        return (id_pos, id_pos + len(id_low))
    best_span: tuple[int, int] | None = None
    best_len = 0
    for alias in _PRODUCT_ALIASES.get(product.id, ()):
        m = re.search(rf"\b{re.escape(alias)}\b", lowered)
        if not m:
            alias_unacc = strip_accents(alias)
            m = re.search(rf"\b{re.escape(alias_unacc)}\b", unaccented)
        if m and len(alias) > best_len:
            best_span = (m.start(), m.end())
            best_len = len(alias)
    return best_span


def extract_quantity_from_segment(
    segment: str,
    product: Any | None = None,
) -> tuple[int, bool, bool]:
    """Return (quantity, is_valid, is_explicit). Numbers outside 1..20 return (raw_num, False, True)."""
    cleaned_seg = strip_shipping_and_phone_spans(segment).casefold()
    cleaned_seg = re.sub(
        r"\b(?:syn-prod-\d+|sku-[a-z0-9-]+|ord-(?:live|demo)-\d+|var-[a-z0-9-]+)\b",
        " ",
        cleaned_seg,
        flags=re.IGNORECASE,
    )
    cleaned_seg = re.sub(
        r"\b\d+\s*(?:w|v|mah|ml|l|gb|mb|kg|g|cm|mm|inch|%|k|đ|vnd|usd)\b",
        " ",
        cleaned_seg,
        flags=re.IGNORECASE,
    )

    x_prefix_match = re.search(r"(?<![A-Za-z0-9_-])x\s*(-?\d+)\b", cleaned_seg)
    num_matches = re.findall(
        r"(?<![A-Za-z0-9_-])(-?\d+)(?:\s*(?:x|c|cái|cai|chiếc|chiec|sp|món|mon|hộp|hop|bình|binh|cây|cay|thỏi|thoi|bộ|bo|túi|tui|ly|cốc|coc))?(?![A-Za-z0-9_-])",
        cleaned_seg,
    )
    if num_matches:
        parsed_num = int(num_matches[0])
        return parsed_num, 1 <= parsed_num <= 20, True
    if x_prefix_match:
        parsed_num = int(x_prefix_match.group(1))
        return parsed_num, 1 <= parsed_num <= 20, True

    prod_span = _find_product_span_in_segment(cleaned_seg, product)
    before_prod = cleaned_seg[: prod_span[0]] if prod_span is not None else cleaned_seg
    before_prod = re.sub(
        r"\b(?:cho|tặng|tang|biếu|bieu|của|cua|gửi|gui)\s+(?:ba\s+mẹ|ba\s+me|ba\s+má|ba\s+ma|ba|nam)\b",
        " ",
        before_prod,
        flags=re.IGNORECASE,
    )
    before_prod = re.sub(
        r"\b(?:hôm|hom|lần|lan|bữa|bua|tuần|tuan|tháng|thang|cổng|cong|phía|phia|đằng|dang|trả|tra|giao|nhận|nhan)\s+sau\b"
        r"|\b(?:miền|mien|việt|viet|phía|phia)\s+nam\b"
        r"|\b(?:ngã|nga|thứ|thu)\s+ba\b"
        r"|\b(?:sân|san)\s+bay\b",
        " ",
        before_prod,
        flags=re.IGNORECASE,
    )
    before_prod = re.sub(r"\s+", " ", before_prod).strip()

    if re.search(r"\b(?:buy|order|take|purchase)\s+zero\s*$", before_prod) or re.search(
        r"\b(?:mua|chốt|chot|đặt|dat|lấy|lay|lên\s+đơn|len\s+don|số\s+lượng|so\s+luong)\s+(?:không|khong)(?:\s+(?:cái|cai|chiếc|chiec|hộp|hop|bình|binh|cây|cay|thỏi|thoi|bộ|bo|túi|tui|ly|cốc|coc|sp|sản\s*phẩm|san\s*pham|món|mon))?\s*$",
        before_prod,
    ):
        return 0, False, True

    for en_word, val in _EN_WORD_QTY.items():
        if en_word != "zero" and re.search(rf"\b{re.escape(en_word)}\b", before_prod):
            return val, True, True

    for vi_word, val in _VI_ACCENTED_WORD_QTY.items():
        if re.search(
            rf"(?:^\s*|\b(?:mua|chốt|chot|đặt|dat|lấy|lay|lên\s+đơn|len\s+don|cho\s+\S+|và|va|với|voi|kèm|kem|thêm|them)\s+){re.escape(vi_word)}(?:\s+(?:cái|cai|chiếc|chiec|hộp|hop|bình|binh|cây|cay|thỏi|thoi|bộ|bo|túi|tui|ly|cốc|coc|sp|sản\s*phẩm|món|mon))?\s*$",
            before_prod,
        ):
            return val, True, True

    has_diacritics = bool(
        re.search(
            r"[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]",
            segment.casefold(),
        )
    )
    if re.search(
        r"(?:^\s*|\b(?:mua|chốt|chot|đặt|dat|lấy|lay|lên\s+đơn|len\s+don|cho\s+(?:em|mình|minh|anh|chị|chi|tôi|toi|shop)|và|va|với|voi|kèm|kem|thêm|them)\s+)ba(?:\s+(?:cái|cai|chiếc|chiec|hộp|hop|bình|binh|cây|cay|thỏi|thoi|bộ|bo|túi|tui|ly|cốc|coc|sp|sản\s*phẩm|món|mon))?\s*$",
        before_prod,
    ):
        return 3, True, True

    if not has_diacritics:
        unacc_before = strip_accents(before_prod)
        for unacc_word, val in _VI_UNACCENTED_WORD_QTY.items():
            if re.search(
                rf"(?:^\s*|\b(?:mua|chot|dat|lay|len\s+don|cho\s+(?:em|minh|anh|chi|toi|shop)|va|voi|kem|them)\s+){re.escape(unacc_word)}(?:\s+(?:cai|chiec|hop|binh|cay|thoi|bo|tui|ly|coc|sp|san\s*pham|mon))?\s*$",
                unacc_before,
            ):
                return val, True, True

    return 1, True, False


def _format_invalid_qty_reason(prod_name: str, qty: int, *, is_vi: bool) -> str:
    if is_vi:
        return f"Số lượng đặt ({qty}) cho sản phẩm {prod_name} không hợp lệ (phải từ 1 đến 20)."
    return f"Invalid order quantity ({qty}) for {prod_name}. Quantity must be between 1 and 20."


def parse_order_request(text: str) -> OrderParseAttempt | None:
    """Parse single- or multi-item purchase requests while filtering out negations and invalid quantities."""
    cleaned = text.strip()
    if not cleaned or is_bot_echo_text(cleaned):
        return None
    lowered = cleaned.casefold()
    unaccented = strip_accents(lowered)

    if any(blocked in lowered or blocked in unaccented for blocked in _ORDER_BLOCKED_KEYWORDS):
        return None
    if _NEGATIVE_ORDER_PATTERN.search(lowered):
        return None
    has_diacritics = bool(
        re.search(
            r"[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]",
            lowered,
        )
    )
    if _PAST_OR_INQUIRY_ORDER_PATTERN.search(lowered):
        return None
    if not has_diacritics and _UNACCENTED_PAST_ORDER_PATTERN.search(unaccented):
        return None
    if _INFO_INQUIRY_PATTERN.search(lowered) or _INFO_INQUIRY_PATTERN.search(unaccented):
        return None
    if not (ORDER_ACTION_PATTERN.search(lowered) or ORDER_ACTION_PATTERN.search(unaccented)):
        return None

    dataset = load_synthetic_data()
    phone_val = extract_phone_number(cleaned)
    addr_val = extract_shipping_address(cleaned)
    order_core = strip_shipping_and_phone_spans(cleaned)
    is_vi = is_vietnamese_text(cleaned)

    def _has_buy_all(seg: str) -> bool:
        return bool(_BUY_ALL_PATTERN.search(seg) or _BUY_ALL_PATTERN.search(strip_accents(seg)))

    clauses = re.split(
        r"\s*(?:,|;|\+|&|\band\b|\bwith\b|\bvà\b|\bva\b|\bvới\b|\bvoi\b|\bkèm\b|\bkem\b|\bthêm\b|\bthem\b)\s*",
        order_core,
        flags=re.IGNORECASE,
    )
    aggregated: dict[str, tuple[Any, int]] = {}
    explicit_qty_pids: set[str] = set()
    buy_all_pids: set[str] = set()
    for clause in clauses:
        if not clause.strip():
            continue
        prod = match_product_in_segment(clause, dataset.products, full_text=cleaned)
        if prod is None:
            continue
        qty, is_valid, is_explicit = extract_quantity_from_segment(clause, product=prod)
        if not is_valid:
            return OrderParseAttempt([], invalid_quantity_reason=_format_invalid_qty_reason(prod.name, qty, is_vi=is_vi))
        if not is_explicit and _has_buy_all(clause):
            buy_all_pids.add(prod.id)
            explicit_qty_pids.add(prod.id)
        elif is_explicit:
            explicit_qty_pids.add(prod.id)
        if prod.id in aggregated:
            prev_prod, prev_qty = aggregated[prod.id]
            new_qty = prev_qty + qty
            if new_qty > 20:
                return OrderParseAttempt(
                    [],
                    invalid_quantity_reason=f"Total quantity ({new_qty}) for {prod.name} exceeds per-order limit of 20.",
                )
            aggregated[prod.id] = (prev_prod, new_qty)
        else:
            aggregated[prod.id] = (prod, qty)

    if not aggregated:
        prod = match_product_in_segment(order_core, dataset.products, full_text=cleaned)
        if prod is None:
            return None
        qty, is_valid, is_explicit = extract_quantity_from_segment(order_core, product=prod)
        if not is_valid:
            return OrderParseAttempt([], invalid_quantity_reason=_format_invalid_qty_reason(prod.name, qty, is_vi=is_vi))
        if not is_explicit and _has_buy_all(order_core):
            buy_all_pids.add(prod.id)
            explicit_qty_pids.add(prod.id)
        elif is_explicit:
            explicit_qty_pids.add(prod.id)
        aggregated[prod.id] = (prod, qty)

    return OrderParseAttempt(
        list(aggregated.values()),
        phone=phone_val,
        shipping_address=addr_val,
        explicit_qty_product_ids=explicit_qty_pids,
        buy_all_product_ids=buy_all_pids,
    )
