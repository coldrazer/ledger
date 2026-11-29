"""Page images (spec items 47 and 69). Every page of every stored file gets a record in document_pages and a
normalized image derivative, made once and cached: photos are turned upright (EXIF), HEIC becomes PNG, PDFs
are rendered at 200 DPI, and slightly crooked scans are straightened. Field boxes from the reader are
relative to this derivative, so the viewer, the reader and the packet all agree on where things are."""
import io
import math

from . import db, storage

try:
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover
    Image = None

BASE_DPI = 200
MAX_SIDE = 2400


def _key(sha, page):
    return f"derived/{sha[:2]}/{sha}-p{page}.png"


def _row(c, sha, page):
    return c.execute("SELECT * FROM document_pages WHERE file_sha=? AND page_no=?", (sha, page)).fetchone()


def page_count(sha, c=None) -> int:
    c = c or db.conn()
    f = c.execute("SELECT mime, pages FROM source_files WHERE sha256=?", (sha,)).fetchone()
    if not f:
        return 0
    if f["mime"] == "application/pdf":
        return int(f["pages"] or 1)
    return 1 if (f["mime"] or "").startswith("image/") else 0


def _render_original(sha, page, c):
    from . import vault
    f = c.execute("SELECT mime FROM source_files WHERE sha256=?", (sha,)).fetchone()
    if not f or not Image:
        return None
    data = vault.read(sha, c)
    if f["mime"].startswith("image/"):
        if page != 0:
            return None
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
        img.load()
        return img
    if f["mime"] == "application/pdf":
        from . import sandbox
        png = sandbox.pdf_page_png(data, page, BASE_DPI)
        if not png:
            return None
        img = Image.open(io.BytesIO(png))
        img.load()
        return img
    return None


def estimate_skew(img) -> float:
    """Small-angle skew in degrees (|angle| <= 4), from the sharpness of the row profile of the text.
    Cheap: runs on a 600 px grey copy and tries 0.5 degree steps."""
    g = img.convert("L")
    g.thumbnail((600, 600))
    g = ImageOps.autocontrast(g)
    bw = g.point(lambda v: 255 if v < 128 else 0)
    if bw.getbbox() is None:
        return 0.0

    def score(angle):
        r = bw.rotate(angle, resample=Image.NEAREST, expand=False, fillcolor=0)
        rows = list(r.resize((1, r.height), Image.BOX).tobytes())  # mean ink per row, computed in C
        return sum((rows[i + 1] - rows[i]) ** 2 for i in range(len(rows) - 1))

    best, best_s = 0.0, score(0.0)
    for a in [x / 2 for x in range(-8, 9) if x]:
        s = score(a)
        if s > best_s * 1.02:
            best, best_s = a, s
    return best


def ensure(sha, page=0, c=None):
    """Create the page record and its normalized derivative if missing. Returns the document_pages row."""
    c = c or db.conn()
    r = _row(c, sha, page)
    st = storage.get()
    if r and r["image_key"] and st.exists(r["image_key"]):
        return r
    img = _render_original(sha, page, c)
    if img is None:
        return None
    img = img.convert("RGB")
    if max(img.size) > MAX_SIDE:
        img.thumbnail((MAX_SIDE, MAX_SIDE))
    skew = 0.0
    try:
        skew = estimate_skew(img)
        if abs(skew) >= 0.5:
            img = img.rotate(skew, resample=Image.BICUBIC, expand=True, fillcolor=(255, 255, 255))
    except Exception:
        skew = 0.0
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    key = _key(sha, page)
    st.put(key, buf.getvalue(), "image/png", readonly=False)
    with db.tx(c):
        c.execute("INSERT INTO document_pages(file_sha,page_no,width,height,dpi,skew,image_key,created_at) "
                  "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(org_id, file_sha, page_no) DO UPDATE SET width=excluded.width,"
                  " height=excluded.height, dpi=excluded.dpi, skew=excluded.skew, image_key=excluded.image_key",
                  (sha, page, img.width, img.height, BASE_DPI, skew, key, db.now()))
    return _row(c, sha, page)


def image(sha, page=0, dpi=144, c=None):
    """The normalized page as a PIL image at roughly `dpi`, with the user's rotation applied."""
    c = c or db.conn()
    r = ensure(sha, page, c)
    if not r:
        return None
    img = Image.open(io.BytesIO(storage.get().get(r["image_key"])))
    img.load()
    if dpi and dpi < BASE_DPI:
        s = dpi / BASE_DPI
        img = img.resize((max(1, int(img.width * s)), max(1, int(img.height * s))), Image.LANCZOS)
    if r["rotation"]:
        img = img.rotate(-r["rotation"], expand=True)
    return img


def jpeg(sha, page=0, dpi=144, c=None) -> bytes | None:
    img = image(sha, page, dpi, c)
    if img is None:
        return None
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=86)
    return buf.getvalue()


def rotate(sha, page, degrees, c=None):
    """Turn a page in 90 degree steps (the viewer's R key); stored, so every view and the packet agree."""
    c = c or db.conn()
    r = ensure(sha, page, c)
    if not r:
        return None
    new = (int(r["rotation"] or 0) + int(degrees)) % 360
    if new not in (0, 90, 180, 270):
        raise ValueError("Rotate in steps of 90 degrees")
    with db.tx(c):
        c.execute("UPDATE document_pages SET rotation=? WHERE file_sha=? AND page_no=?", (new, sha, page))
    return new


def describe(sha, c=None) -> list[dict]:
    """Page list for the viewer: size and rotation of each page (rendering pages that don't exist yet)."""
    c = c or db.conn()
    out = []
    for p in range(page_count(sha, c)):
        r = ensure(sha, p, c)
        if r:
            out.append({"page": p, "width": r["width"], "height": r["height"], "rotation": r["rotation"],
                        "skew": round(r["skew"] or 0, 1)})
    return out


def radians(deg):  # pragma: no cover - tiny helper kept for the box maths in the viewer docs
    return deg * math.pi / 180
