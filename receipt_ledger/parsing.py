"""Pull dates, totals and vendors out of file names and receipt text; normalise merchant names."""
import re
from difflib import SequenceMatcher

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}

CATEGORY_PRESETS = {
    "personal": [
        ("travel", "Travel", "#7cc4ff"), ("lodging", "Lodging", "#ffb86b"), ("meals", "Meals", "#f6c945"),
        ("software", "Software", "#7fe0bd"), ("supplies", "Supplies", "#c9b8ff"), ("unsorted", "Unsorted", "#e6f5c8"),
    ],
    "business": [
        ("travel", "Travel", "#7cc4ff"), ("lodging", "Lodging", "#ffb86b"), ("meals", "Meals", "#f6c945"),
        ("client", "Client entertainment", "#ff9ec4"), ("software", "Software", "#7fe0bd"),
        ("equipment", "Equipment", "#d7c3a3"), ("training", "Training & events", "#a8e6a1"),
        ("supplies", "Supplies", "#c9b8ff"), ("unsorted", "Unsorted", "#e6f5c8"),
    ],
}

DEFAULT_KEYWORDS = {
    "travel": "uber lyft airline airlines delta united alaska southwest jetblue american amtrak taxi cab parking "
              "shell chevron arco exxon gas fuel hertz avis enterprise national toll bart metro caltrain clipper",
    "lodging": "hotel inn marriott hilton hyatt airbnb vrbo lodge suites motel westin sheraton ihg",
    "meals": "cafe coffee starbucks restaurant grill donut donuts pizza bar kitchen bistro doordash grubhub "
             "ubereats taqueria deli diner bakery sushi ramen burger tavern brewing eatery dinner lunch breakfast brunch",
    "client": "",
    "software": "figma notion github adobe aws google openai anthropic slack zoom vercel apple microsoft dropbox "
                "linear atlassian jetbrains cloudflare digitalocean heroku netlify",
    "equipment": "bestbuy b&h apple store dell lenovo logitech",
    "training": "conference summit workshop course udemy coursera ticket eventbrite luma",
    "supplies": "staples office depot amazon ikea hardware target costco walmart fedex ups usps",
    "unsorted": "",
}

_NOISE = re.compile(r"\b(receipt|invoice|inv|scan|scanned|img|image|photo|copy|final|paid|usd|pdf|doc|document|"
                    r"order|confirmation|payment)\b", re.I)


def find_date(t: str) -> str:
    if not t:
        return ""
    m = re.search(r"(20\d{2})[-_. /](\d{1,2})[-_. /](\d{1,2})(?!\d)", t)
    if m and _valid(m[1], m[2], m[3]):
        return f"{m[1]}-{int(m[2]):02d}-{int(m[3]):02d}"
    m = re.search(r"(?<!\d)(\d{1,2})[-_./](\d{1,2})[-_./](20\d{2})(?!\d)", t)
    if m and _valid(m[3], m[1], m[2]):
        return f"{m[3]}-{int(m[1]):02d}-{int(m[2]):02d}"
    m = re.search(r"(?<!\d)(\d{1,2})/(\d{1,2})/(\d{2})(?!\d)", t)
    if m and _valid("20" + m[3], m[1], m[2]):
        return f"20{m[3]}-{int(m[1]):02d}-{int(m[2]):02d}"
    m = re.search(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d{2})\b", t)
    if m and m[1][:3].lower() in MONTHS and _valid(m[3], MONTHS[m[1][:3].lower()], m[2]):
        return f"{m[3]}-{MONTHS[m[1][:3].lower()]:02d}-{int(m[2]):02d}"
    m = re.search(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\.?,?\s+(20\d{2})\b", t)
    if m and m[2][:3].lower() in MONTHS and _valid(m[3], MONTHS[m[2][:3].lower()], m[1]):
        return f"{m[3]}-{MONTHS[m[2][:3].lower()]:02d}-{int(m[1]):02d}"
    m = re.search(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)", t)
    if m and _valid(m[1], m[2], m[3]):
        return f"{m[1]}-{m[2]}-{m[3]}"
    return ""


def _valid(y, mo, d):
    try:
        y, mo, d = int(y), int(mo), int(d)
        return 2000 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31
    except (TypeError, ValueError):
        return False


def parse_name(name: str):
    """'2026-11-03_lyft_38.12.png' -> ('2026-11-03', 38.12, 'Lyft')."""
    base = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", name or "")
    base = re.sub(r"\s*\(\d+\)$", "", base)
    date = find_date(base)
    amts = re.findall(r"\$?(\d{1,6}[.,]\d{2})(?!\d)", base)
    amount = float(amts[-1].replace(",", ".")) if amts else 0.0
    v = re.sub(r"(20\d{2})[-_. ]?\d{1,2}[-_. ]?\d{1,2}|\d{1,2}[-_.]\d{1,2}[-_.]20\d{2}", " ", base)
    v = re.sub(r"\$?\d{1,6}[.,]\d{2}", " ", v)
    v = re.sub(r"[_\-.#()\[\]]+", " ", v)
    v = re.sub(r"([a-z])([A-Z])", r"\1 \2", v)
    v = _NOISE.sub(" ", v)
    v = re.sub(r"\b\d+\b", " ", v)
    vendor = " ".join(w[:1].upper() + w[1:] for w in v.split())
    return date, round(amount, 2), vendor


_TOTAL = re.compile(r"(?:grand\s*total|amount\s*(?:due|paid|charged)|total\s*(?:paid|charged|due)?|balance\s*due)"
                    r"[^\d\n\-]{0,24}(?:[A-Z]{3}|\$|€|£|¥)?\s*(\d{1,3}(?:,\d{3})*(?:\.\d{2})|\d+\.\d{2})", re.I)


def text_total(t: str) -> float:
    if not t:
        return 0.0
    hits = [float(m.replace(",", "")) for m in _TOTAL.findall(t)]
    grand = re.findall(r"grand\s*total[^\d\n]{0,24}(?:USD|\$)?\s*(\d{1,3}(?:,\d{3})*\.\d{2})", t, re.I)
    if grand:
        return float(grand[-1].replace(",", ""))
    return max(hits) if hits else 0.0


_CUR_SYMBOL = {"€": "EUR", "£": "GBP", "¥": "JPY", "₹": "INR", "C$": "CAD", "CA$": "CAD", "A$": "AUD", "MX$": "MXN"}
_CUR_CODES = ("EUR", "GBP", "CAD", "AUD", "NZD", "JPY", "CHF", "SEK", "NOK", "DKK", "MXN", "SGD", "HKD", "INR", "USD")


def text_currency(t: str) -> str | None:
    """Currency printed on a receipt (ISO code or symbol), or None."""
    if not t:
        return None
    for line in t.splitlines():
        if re.search(r"total|amount|balance|due|paid", line, re.I):
            for code in _CUR_CODES:
                if re.search(rf"\b{code}\b", line):
                    return code
            for sym, code in _CUR_SYMBOL.items():
                if sym in line:
                    return code
    for code in _CUR_CODES:
        if re.search(rf"\b{code}\b", t):
            return code
    for sym, code in _CUR_SYMBOL.items():
        if sym in t:
            return code
    return None


def text_vendor(t: str) -> str:
    for line in (t or "").splitlines():
        s = line.strip()
        if 2 < len(s) < 48 and re.search(r"[A-Za-z]{3}", s) and not re.search(r"receipt|invoice|order|subject:|from:|to:|date:", s, re.I):
            return s.title() if s.isupper() else s
    return ""


def guess_category(text: str, categories: list) -> str:
    t = (text or "").lower()
    keys = [c["key"] for c in categories]
    for c in categories:
        words = (c.get("keywords") or DEFAULT_KEYWORDS.get(c["key"], "")).split()
        for w in words:
            if re.search(r"(?<![a-z])" + re.escape(w.lower()) + r"(?![a-z])", t):
                return c["key"]
    return "unsorted" if "unsorted" in keys else (keys[-1] if keys else "unsorted")


_PREFIX = re.compile(r"^(sq|tst|pp|paypal|sp|py|in|ck|dd|bt|gglpay|apl\*?pay|google)\s*\*\s*", re.I)
_ALIASES = {"amzn": "amazon", "amazon mktp": "amazon", "amazon com": "amazon", "uber trip": "uber",
            "uber eats": "ubereats", "lyft ride": "lyft", "dd doordash": "doordash", "msft": "microsoft",
            "goog": "google", "apple com bill": "apple"}
_TAIL = re.compile(r"\b(inc|llc|ltd|co|corp|the|ride|trip|tue|wed|thu|fri|sat|sun|mon|[a-z]{2}\s*$)\b")


def normalize_vendor(v: str) -> str:
    s = (v or "").lower().strip()
    s = _PREFIX.sub("", s)
    s = re.sub(r"[*#.,'&/\\-]", " ", s)
    s = re.sub(r"\d+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    for k, val in _ALIASES.items():
        if s.startswith(k):
            return val
    words = [w for w in s.split() if w not in {"inc", "llc", "ltd", "co", "corp", "the", "ride", "trip", "www", "com",
                                                "tue", "wed", "thu", "fri", "sat", "sun", "mon", "pm", "am", "usa"}]
    return " ".join(words[:3])


def vendor_similarity(a: str, b: str) -> float:
    a, b = normalize_vendor(a), normalize_vendor(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a.startswith(b) or b.startswith(a):
        return 0.9
    ta, tb = set(a.split()), set(b.split())
    jac = len(ta & tb) / max(1, len(ta | tb))
    return max(jac, SequenceMatcher(None, a, b).ratio())
