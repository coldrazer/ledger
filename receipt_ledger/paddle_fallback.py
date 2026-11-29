"""Offline OCR fallback via PaddleOCR. Separate from the API path.

Runs only when the API provider is unconfigured or fails, and never in
submission mode. Returns the same (data, raw) shape as the provider
readers so ledger.apply_ai works unchanged.
"""
# Muse Ember as co-author: Muse Ember (Meta's model), 2026-11-28. Main author: Apex Studio.
import io

from . import db, parsing

MODEL = "paddle-ocr (offline)"


class PaddleUnavailable(Exception):
    pass


def available() -> bool:
    try:
        import paddleocr  # noqa: F401
        return True
    except ImportError:
        return False


def _engine():
    from paddleocr import PaddleOCR
    return PaddleOCR(use_angle_cls=True, lang="en")


def _ocr_lines(page_images) -> list:
    """[(page, text, prob, x, y, w, h in 0-1)]."""
    from PIL import Image
    engine = _engine()
    out = []
    for pi, data in enumerate(page_images or []):
        img = Image.open(io.BytesIO(data))
        w, h = img.size or (1, 1)
        res = engine.ocr(data, cls=True)
        # Paddle returns [[line, ...]] per image, or [line, ...].
        pages = res if (res and isinstance(res[0], list) and res[0] and isinstance(res[0][0], list)) else [res]
        for page in pages:
            for line in page or []:
                box, (txt, prob) = line[0], line[1]
                xs = [p[0] for p in box]
                ys = [p[1] for p in box]
                x0, y0, x1, y1 = min(xs) / w, min(ys) / h, max(xs) / w, max(ys) / h
                out.append((pi, txt, float(prob or 0), max(0.0, x0), max(0.0, y0),
                            min(1.0, x1 - x0), min(1.0, y1 - y0)))
    return out


def _box_for(lines, needle) -> dict:
    for pi, txt, prob, x, y, w, h in lines:
        if str(needle).lower() in txt.lower():
            return {"page": pi, "box": [round(x, 4), round(y, 4), round(w, 4), round(h, 4)]}
    return {}


def read_receipt_paddle(page_images, text_hint, categories, home_currency, c=None):
    c = c or db.conn()
    lines = []
    if page_images and available():
        try:
            lines = _ocr_lines(page_images)
        except Exception as e:
            raise PaddleUnavailable(f"PaddleOCR failed: {e}") from e
    ocr_text = "\n".join(t for _, t, *_ in lines)
    text = (text_hint or ocr_text or "").strip()
    if not text:
        if page_images and not available():
            raise PaddleUnavailable("PaddleOCR is not installed; install requirements-ocr.txt for offline OCR.")
        raise PaddleUnavailable("Nothing readable in this file.")
    vendor = parsing.text_vendor(text) or None
    date = parsing.find_date(text) or None
    total = parsing.text_total(text) or None
    currency = parsing.text_currency(text) or (home_currency or "USD")
    cat_keys = [x["key"] for x in categories] if categories else []
    try:
        category = parsing.guess_category(f"{vendor or ''} {text}", categories or []) if categories else None
    except Exception:
        category = None
    if category not in cat_keys:
        category = cat_keys[0] if cat_keys else "unsorted"
    boxes = {}
    if vendor:
        boxes["vendor"] = _box_for(lines, vendor)
    if date:
        boxes["date"] = _box_for(lines, date)
    if total is not None:
        for pi, txt, prob, x, y, w, h in lines:
            if str(total) in txt.replace(",", ""):
                boxes["total"] = {"page": pi, "box": [round(x, 4), round(y, 4), round(w, 4), round(h, 4)]}
                break
    data = {"is_receipt": True, "receipt_count": 1, "vendor": vendor, "date": date,
            "currency": currency, "total": total, "subtotal": None, "tax": None, "tip": None, "fees": None,
            "payment_method": None, "card_last4": None, "invoice_number": None, "category": category,
            "line_items": [], "confidence": {"vendor": 0.6, "date": 0.6 if date else 0.0,
                                              "total": 0.6 if total is not None else 0.0, "currency": 0.6,
                                              "category": 0.5},
            "boxes": boxes, "notes": "Read offline with PaddleOCR (no API). Fields are low-confidence; verify."}
    raw = {"usageMetadata": {"promptTokenCount": 0, "candidatesTokenCount": 0, "thoughtsTokenCount": 0},
           "ocr": MODEL, "lines": [{"page": p, "text": t, "prob": pr} for p, t, pr, *_ in lines]}
    return data, raw
