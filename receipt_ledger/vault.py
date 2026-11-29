"""Content-addressed originals. A file is stored once per organization, named by its SHA-256, and never
modified. Thumbnails, page images, perceptual hashes and extracted text are derived data.

Uploads are checked before anything is written (spec item 68): the type comes from the file's own bytes,
PDFs over 50 pages and oversized images are refused, ZIPs are unpacked with size and ratio limits, and if a
virus scanner (ClamAV) is installed every file is scanned."""
import email
import email.policy
import hashlib
import html
import io
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

from . import db, storage
from .config import MAX_PDF_PAGES, MAX_UPLOAD_BYTES

try:
    from PIL import Image, ImageOps
    Image.MAX_IMAGE_PIXELS = 80_000_000
except ImportError:  # pragma: no cover
    Image = None
try:
    import pillow_heif  # HEIC photos from iPhone
    pillow_heif.register_heif_opener()
except Exception:  # pragma: no cover
    pass
try:
    import pypdfium2 as pdfium
except ImportError:  # pragma: no cover
    pdfium = None
try:
    from pypdf import PdfReader
except ImportError:  # pragma: no cover
    PdfReader = None

EXT_BY_MIME = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif",
               "image/heic": ".heic", "application/pdf": ".pdf", "text/plain": ".txt", "text/csv": ".csv",
               "message/rfc822": ".eml", "text/html": ".html", "application/zip": ".zip"}
MIME_BY_EXT = {v: k for k, v in EXT_BY_MIME.items()} | {".jpeg": "image/jpeg", ".heif": "image/heic", ".htm": "text/html"}
MAX_PIXELS = 80_000_000
ZIP_MAX_FILES = 300
ZIP_MAX_TOTAL = 400 * 1024 * 1024
ZIP_MAX_RATIO = 120


class RejectedFile(ValueError):
    pass


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sniff(data: bytes, name: str = "") -> str:
    head = data[:16]
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head.startswith(b"%PDF"):
        return "application/pdf"
    if head[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"mif1", b"msf1", b"hevc"):
        return "image/heic"
    if head.startswith(b"PK\x03\x04"):
        return "application/zip"
    ext = Path(name).suffix.lower()
    if ext in MIME_BY_EXT and ext not in (".jpg", ".jpeg", ".png", ".pdf", ".webp", ".gif", ".heic", ".zip"):
        return MIME_BY_EXT[ext]
    sample = data[:2048].decode("utf-8", "ignore").lower()
    if "<html" in sample or "<body" in sample:
        return "text/html"
    if re.search(r"^(from|received|message-id|subject):", sample, re.M):
        return "message/rfc822"
    return "text/plain"


# ---------------------------------------------------------------- checks
def check_pdf(data: bytes):
    try:
        n = pdf_page_count(data)
    except Exception as exc:
        raise RejectedFile("That PDF can't be opened. It may be damaged or password-protected.") from exc
    if n > MAX_PDF_PAGES:
        raise RejectedFile(f"That PDF has {n} pages; the limit is {MAX_PDF_PAGES}. Split it and add the parts.")
    return n


def check_image(data: bytes):
    if not Image:
        return
    try:
        with Image.open(io.BytesIO(data)) as im:
            w, h = im.size
    except Image.DecompressionBombError as exc:
        raise RejectedFile("That image is too large to open safely.") from exc
    except Exception as exc:
        raise RejectedFile("That image can't be opened. It may be damaged.") from exc
    if w * h > MAX_PIXELS:
        raise RejectedFile("That image is too large to open safely.")


def scanner() -> list | None:
    for name, args in (("clamdscan", ["--no-summary", "--fdpass", "-"]), ("clamscan", ["--no-summary", "-"])):
        p = shutil.which(name)
        if p:
            return [p, *args]
    return None


def scan(data: bytes) -> str:
    """'clean', 'infected', or 'unscanned' when no scanner is installed."""
    cmd = scanner()
    if not cmd:
        return "unscanned"
    try:
        r = subprocess.run(cmd, input=data, capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return "unscanned"
    return "infected" if r.returncode == 1 else "clean" if r.returncode == 0 else "unscanned"


def unzip_safely(data: bytes) -> list[tuple[str, bytes]]:
    """Members of an uploaded ZIP, refusing zip bombs: file count, total size and per-file ratio limits."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise RejectedFile("That ZIP file can't be opened.") from exc
    members = [i for i in z.infolist() if not i.is_dir() and not Path(i.filename).name.startswith(".")
               and "__MACOSX" not in i.filename]
    if len(members) > ZIP_MAX_FILES:
        raise RejectedFile(f"That ZIP holds {len(members)} files; the limit is {ZIP_MAX_FILES}.")
    total = 0
    out = []
    for i in members:
        if i.file_size > MAX_UPLOAD_BYTES:
            raise RejectedFile(f"{Path(i.filename).name} is over 25 MB.")
        if i.compress_size and i.file_size / max(1, i.compress_size) > ZIP_MAX_RATIO:
            raise RejectedFile("That ZIP expands far more than real receipts do, so it wasn't opened.")
        total += i.file_size
        if total > ZIP_MAX_TOTAL:
            raise RejectedFile("That ZIP is too large once unpacked.")
        with z.open(i) as fh:
            body = fh.read(MAX_UPLOAD_BYTES + 1)
        if len(body) > MAX_UPLOAD_BYTES:
            raise RejectedFile(f"{Path(i.filename).name} is over 25 MB.")
        out.append((Path(i.filename).name, body))
    return out


# ---------------------------------------------------------------- store & read
def _key(sha, ext):
    st = storage.get()
    return f"o/{db.current_org.get()}/{sha[:2]}/{sha}{ext}" if st.kind == "s3" else f"{sha[:2]}/{sha}{ext}"


def store(data: bytes, name: str = "", mime: str | None = None, channel="upload", uploaded_by=None, c=None):
    """Store bytes once. Returns (sha256, created). Raises RejectedFile before writing anything unsafe."""
    c = c or db.conn()
    sha = sha256(data)
    if c.execute("SELECT 1 FROM source_files WHERE sha256=?", (sha,)).fetchone():
        return sha, False
    mime = sniff(data, name) if not mime or mime in ("application/octet-stream", "binary/octet-stream") else mime
    real = sniff(data, name)
    if real in ("image/jpeg", "image/png", "application/pdf", "image/webp", "image/gif", "image/heic"):
        mime = real  # the bytes decide, not the name or the browser's guess
    if mime == "application/pdf":
        check_pdf(data)
    elif mime.startswith("image/"):
        check_image(data)
    status = scan(data)
    if status == "infected":
        raise RejectedFile("The virus scanner flagged that file, so it wasn't stored.")
    ext = EXT_BY_MIME.get(mime, Path(name).suffix.lower()[:6] or ".bin")
    key = _key(sha, ext)
    storage.get().put(key, data, mime)
    info = analyze(data, mime, sha)
    with db.tx(c):
        c.execute("INSERT INTO source_files(sha256,storage_key,mime,size,original_name,ingest_channel,uploaded_by,dhash,"
                  "text,pages,width,height,has_thumb,scan_status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                  "ON CONFLICT DO NOTHING",
                  (sha, key, mime, len(data), (name or "")[:200], channel, uploaded_by, info.get("dhash"),
                   info.get("text"), info.get("pages"), info.get("width"), info.get("height"),
                   int(info.get("thumb", False)), status, db.now()))
    return sha, True


def file_row(sha: str, c=None):
    return (c or db.conn()).execute("SELECT * FROM source_files WHERE sha256=?", (sha,)).fetchone()


def read(sha: str, c=None) -> bytes:
    r = file_row(sha, c)
    if not r:
        raise FileNotFoundError(sha)
    return storage.get().get(r["storage_key"])


def thumb(sha: str) -> bytes | None:
    key = f"thumbs/{sha}.jpg"
    st = storage.get()
    return st.get(key) if st.exists(key) else None


def _save_thumb(img, sha):
    t = img.convert("RGB")
    t.thumbnail((640, 640))
    buf = io.BytesIO()
    t.save(buf, "JPEG", quality=82)
    storage.get().put(f"thumbs/{sha}.jpg", buf.getvalue(), "image/jpeg", readonly=False)


def analyze(data: bytes, mime: str, sha: str) -> dict:
    out = {}
    try:
        if mime.startswith("image/") and Image:
            img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
            out.update(width=img.width, height=img.height, dhash=dhash(img), pages=1)
            _save_thumb(img, sha)
            out["thumb"] = True
        elif mime == "application/pdf":
            from . import sandbox
            info = sandbox.pdf_info(data)
            out["text"], out["pages"] = info["text"], info["pages"]
            png = sandbox.pdf_page_png(data, 0, 72)
            img = Image.open(io.BytesIO(png)) if png else None
            if img:
                out.update(dhash=dhash(img), width=img.width, height=img.height)
                _save_thumb(img, sha)
                out["thumb"] = True
        elif mime == "message/rfc822":
            out["text"] = mask_cards(eml_text(data)[:20000])
        elif mime == "text/html":
            out["text"] = mask_cards(html_text(data.decode("utf-8", "ignore"))[:20000])
        else:
            out["text"] = mask_cards(data.decode("utf-8", "ignore")[:20000])
        if out.get("text"):
            out["text"] = mask_cards(out["text"])
    except Exception as e:  # damaged files are still stored as evidence
        out["text"] = out.get("text") or ""
        out["error"] = str(e)
    return out


# ---------------------------------------------------------------- derived data
_PAN = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def mask_cards(text: str) -> str:
    """Card numbers in extracted text are masked to the last four digits (spec item 85)."""
    def sub(m):
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19 and _luhn(digits):
            return "•••• " + digits[-4:]
        return m.group(0)
    return _PAN.sub(sub, text or "")


def quality(data: bytes) -> dict:
    """Blur gate (#5): Laplacian-style sharpness from edge variance. Blurry when score is low."""
    if not Image:
        return {"blurry": False, "sharpness": None}
    try:
        from PIL import ImageFilter
        img = Image.open(io.BytesIO(data)).convert("L")
        img.thumbnail((600, 600))
        edges = img.filter(ImageFilter.FIND_EDGES)
        w, h = edges.size
        if w > 20 and h > 20:
            edges = edges.crop((w // 10, h // 10, w - w // 10, h - h // 10))  # drop border artifacts
        vals = list(edges.getdata())
        var = sum((v - sum(vals) / max(1, len(vals))) ** 2 for v in vals) / max(1, len(vals))
        return {"blurry": var < 100, "sharpness": round(float(var), 2)}
    except Exception:
        return {"blurry": False, "sharpness": None}


def dhash(img, size=8) -> str:
    g = img.convert("L").resize((size + 1, size), Image.LANCZOS)
    px = list(g.get_flattened_data() if hasattr(g, "get_flattened_data") else g.getdata())
    bits = 0
    for row in range(size):
        for col in range(size):
            bits = (bits << 1) | int(px[row * (size + 1) + col] > px[row * (size + 1) + col + 1])
    return f"{bits:016x}"


def hamming(a: str | None, b: str | None) -> int:
    if not a or not b:
        return 64
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def pdf_text(data: bytes, max_pages=50):
    if not PdfReader:
        return "", None
    r = PdfReader(io.BytesIO(data))
    pages = len(r.pages)
    text = []
    for p in r.pages[:max_pages]:
        try:
            text.append(p.extract_text() or "")
        except Exception:
            text.append("")
    joined = "\f".join(text)[:60000]
    # Docling pre-pass (#2): use layout-aware extraction when pypdf text is thin.
    if len(joined.strip()) < 50 * max(1, pages):
        try:
            from . import docling_adapter
            got = docling_adapter.extract_text(data)
            if got and len(got[0].strip()) > len(joined.strip()):
                return got
        except Exception:
            pass
    return joined, pages


def pdf_page_texts(text: str) -> list[str]:
    return (text or "").split("\f")


def render_pdf_page(data: bytes, index=0, dpi=144):
    if not pdfium:
        return None
    doc = pdfium.PdfDocument(data)
    try:
        if index >= len(doc):
            return None
        page = doc[index]
        img = page.render(scale=dpi / 72).to_pil()
        page.close()
        return img
    finally:
        doc.close()


def pdf_page_count(data: bytes) -> int:
    if pdfium:
        doc = pdfium.PdfDocument(data)
        n = len(doc)
        doc.close()
        return n
    return len(PdfReader(io.BytesIO(data)).pages) if PdfReader else 0


def html_text(s: str) -> str:
    s = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h\d)>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n", s).strip()


def eml_text(data: bytes) -> str:
    msg = email.message_from_bytes(data, policy=email.policy.default)
    head = f"From: {msg.get('From', '')}\nDate: {msg.get('Date', '')}\nSubject: {msg.get('Subject', '')}\n"
    body = msg.get_body(preferencelist=("plain", "html"))
    txt = ""
    if body is not None:
        try:
            content = body.get_content()
        except Exception:
            content = body.get_payload(decode=True).decode("utf-8", "ignore")
        txt = html_text(content) if body.get_content_type() == "text/html" else content
    return head + "\n" + txt


def image_for(sha: str, page=0, dpi=144):
    """A PIL image of one page of the file, or None (text, email and HTML files have no image)."""
    from . import pages as _pages
    return _pages.image(sha, page, dpi)
