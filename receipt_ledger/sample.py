"""Sample receipts from a three-day client trip, so a new install has something to try.
Everything here is marked source='sample' and can be cleared in Settings → Data."""
import io

from . import audit, db, ledger

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # pragma: no cover
    Image = None

TRIP = [
    # (file name, vendor, lines, total, kind)
    ("2026-11-03_alaska-airlines_286.40.pdf", "Alaska Airlines", ["Flight SFO to PDX", "Main cabin, 1 adult",
                                                                  "Taxes and fees 32.40"], 286.40, "pdf"),
    ("lyft_2026-11-03_38.12.png", "Lyft", ["PDX Airport to Hotel Lucia", "Ride fare 31.12", "Tip 7.00"], 38.12, "img"),
    ("Invoice_HotelLucia_2026-11-03_438.00.pdf", "Hotel Lucia", ["2 nights, Nov 3–5", "Room 2 × 190.00",
                                                                 "Room service 58.00"], 438.00, "pdf"),
    ("IMG_2041_blue-star-donuts_2026-11-04_14.75.jpg", "Blue Star Donuts", ["Blueberry bourbon basil", "Coffee"], 14.75, "img"),
    ("andina dinner 11-04-2026 92.30.jpg", "Andina", ["Dinner for 2", "Subtotal 76.00", "Tax 0.00",
                                                      "Tip 16.30"], 92.30, "img"),
    ("figma-invoice-2026-11-04-45.00.pdf", "Figma", ["Professional plan", "1 editor, monthly"], 45.00, "pdf"),
    ("staples_2026_11_05_27.48.jpg", "Staples", ["Notebooks ×3", "Sharpies"], 27.48, "img"),
    ("lyft_2026-11-03_38.12 (1).png", "Lyft", ["PDX Airport to Hotel Lucia", "Ride fare 31.12", "Tip 7.00"], 38.12,
     "img-dup"),
    ("scan_0042.jpg", "", ["(faded thermal paper)"], 0, "img-faded"),
]


def _font(size):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # older Pillow
        return ImageFont.load_default()


def _receipt_image(vendor, lines, total, date, faded=False, seed=0):
    w, h = 640, 980
    img = Image.new("RGB", (w, h), (252, 251, 246))
    d = ImageDraw.Draw(img)
    ink = (170, 170, 165) if faded else (25, 25, 25)
    y = 60
    if vendor:
        d.text((w // 2, y), vendor.upper(), fill=ink, font=_font(40), anchor="mm")
    y += 60
    d.text((w // 2, y), "Portland, OR", fill=ink, font=_font(22), anchor="mm")
    y += 50
    if date:
        d.text((60, y), f"Date {date}", fill=ink, font=_font(24))
    y += 50
    d.line([(50, y), (w - 50, y)], fill=ink, width=2)
    y += 30
    for line in lines:
        d.text((60, y), line, fill=ink, font=_font(26))
        y += 44
    y += 20
    d.line([(50, y), (w - 50, y)], fill=ink, width=2)
    y += 30
    if total:
        d.text((60, y), "TOTAL", fill=ink, font=_font(34))
        d.text((w - 60, y), f"${total:,.2f}", fill=ink, font=_font(34), anchor="ra")
        y += 70
        d.text((60, y), "VISA ************4417", fill=ink, font=_font(24))
    for i in range(seed % 5):
        d.point((40 + i * 13, h - 40), fill=ink)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=88)
    return buf.getvalue()


def _invoice_pdf(vendor, lines, total, date):
    from fpdf import FPDF
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 22)
    pdf.cell(0, 14, vendor, new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", size=11)
    pdf.cell(0, 8, f"Invoice date: {date}", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 8, "Billed to: Receipt Ledger sample", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(6)
    for line in lines:
        safe = line.replace("→", "->").replace("–", "-").replace("×", "x")
        pdf.cell(0, 8, safe.encode("latin-1", "replace").decode("latin-1"), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)
    pdf.set_font("Helvetica", "B", 14)
    pdf.cell(0, 10, f"Total: ${total:,.2f}", new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def load(actor_name):
    from . import parsing, projects
    c = db.conn()
    pr = projects.create_project("Client onsite, Portland (sample)", actor_name, client_name="Northwind Studio",
                                 purpose="Three-day onsite with a client in Portland", c=c)
    projects.set_active(pr["id"], c)
    for i, (name, vendor, lines, total, kind) in enumerate(TRIP):
        date = parsing.parse_name(name)[0]
        if kind == "pdf":
            data = _invoice_pdf(vendor, lines, total, date)
        else:
            data = _receipt_image(vendor, lines, total, date if kind != "img-faded" else "", kind == "img-faded",
                                  seed=i + (7 if kind == "img-dup" else 0))
        res = ledger.ingest(data, name, actor_name, source="sample", project_id=pr["id"], c=c)
        with db.tx(c):
            c.execute("UPDATE ledger_entries SET ai_state='none' WHERE id=?", (res["entry_id"],))
    def find(v):
        r = c.execute("SELECT id FROM ledger_entries WHERE vendor=? AND source='sample' AND deleted_at IS NULL "
                      "ORDER BY id LIMIT 1", (v,)).fetchone()
        return r and r["id"]
    hotel = find("Hotel Lucia")
    if hotel:
        ledger.update_entry(hotel, {"days": "2"}, actor_name, c=c)
        ledger.set_allocations(hotel, [{"category_key": "lodging", "amount": "380.00", "note": "2 nights"},
                                       {"category_key": "meals", "amount": "58.00", "note": "Room service"}],
                               actor_name, c=c)
    andina = find("Andina")
    if andina:
        ledger.update_entry(andina, {"subtotal": "76.00", "tax": "0.00", "tip": "16.30",
                                     "purpose": "Dinner with the client team", "attendees": "Sam Rivera"}, actor_name, c=c)
    ledger.add_line("mileage", {"date": "2026-11-05", "miles": "14.2", "origin": "Hotel Lucia",
                                "destination": "Client office (round trip)", "purpose": "Onsite workshop",
                                "project_id": pr["id"]}, actor_name, c=c)
    ledger.add_line("missing", {"date": "2026-11-04", "amount": "18.00", "vendor": "SmartPark garage",
                                "missing_reason": "The pay machine didn't print a receipt.", "purpose": "Client visit",
                                "project_id": pr["id"]}, actor_name, c=c)
    with db.tx(c):
        c.execute("UPDATE ledger_entries SET source='sample' WHERE project_id=? AND kind IN ('mileage','missing')",
                  (pr["id"],))
    audit.log(actor_name, "app.sample", "project", pr["id"], {}, c)
    return pr["id"]


def clear(actor_name):
    c = db.conn()
    ids = [r["id"] for r in c.execute("SELECT id FROM ledger_entries WHERE source='sample' AND deleted_at IS NULL")]
    projs = {r["project_id"] for r in c.execute("SELECT DISTINCT project_id FROM ledger_entries WHERE source='sample'")}
    with db.tx(c):
        sample_only = [pid for pid in projs if pid and not c.execute(
            "SELECT 1 FROM ledger_entries WHERE project_id=? AND coalesce(source,'')<>'sample' AND deleted_at IS NULL",
            (pid,)).fetchone()]
        for pid in sample_only:  # a sample project someone submitted is unlocked first, so the guards allow it
            c.execute("UPDATE projects SET status='draft' WHERE id=? AND status<>'draft'", (pid,))
        for eid in ids:
            c.execute("UPDATE ledger_entries SET deleted_at=? WHERE id=?", (db.now(), eid))
            ledger.index_entry(c, eid)
        for pid in sample_only:
            c.execute("UPDATE projects SET status='archived' WHERE id=?", (pid,))
            if db.get_setting("active_project_id", c) == pid:
                db.set_setting("active_project_id", None, c)
        audit.log(actor_name, "app.sample_clear", "settings", None, {"entries": len(ids)}, c)
    return {"cleared": len(ids)}
