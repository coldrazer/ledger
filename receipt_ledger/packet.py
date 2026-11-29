"""Reimbursement packets (spec items 16-18, 57, 76-79): a PDF with a summary and every document stamped with its
REC number, a ZIP with originals, a manifest and the seal, accounting CSVs and an Excel workbook, and
verification of a packet someone hands back.

The summary's rows link to the pages of each receipt and the PDF has a bookmark per line. A line with no
receipt gets a signed declaration page. Packets for submitted versions are built as background jobs and kept;
downloads go through links that expire after five minutes."""
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import tempfile
import time
import zipfile
from datetime import datetime, timezone

from . import __version__, audit, db, events, jobs, ledger, money, pages, projects, storage, vault

try:
    from fpdf import FPDF
    from fpdf.enums import XPos, YPos
except ImportError:  # pragma: no cover
    FPDF = None
try:
    from pypdf import PdfReader, PdfWriter
    from pypdf.annotations import Link
except ImportError:  # pragma: no cover
    PdfReader = PdfWriter = Link = None
try:
    from PIL import Image, ImageDraw
except ImportError:  # pragma: no cover
    Image = None

FORMAT = "receipt-ledger-packet/2"
FONT_CANDIDATES = [
    (os.environ.get("RL_PDF_FONT"), os.environ.get("RL_PDF_FONT_BOLD")),
    ("/Library/Fonts/Arial Unicode.ttf", None),
    ("/System/Library/Fonts/Supplemental/Arial Unicode.ttf", None),
    ("/System/Library/Fonts/Supplemental/Arial.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
]
GREEN = (0, 70, 60)
INK = (20, 28, 26)
MUTE = (95, 108, 104)
PT = 72 / 25.4  # points per millimetre
LETTER_H_PT = 792
DL_SECONDS = 300


def m(cents, cur="USD"):
    return money.fmt(cents or 0, cur)


def fmt_date(iso, fmt="MM/DD/YYYY"):
    if not iso:
        return ""
    y, mo, d = iso.split("-")
    return {"MM/DD/YYYY": f"{mo}/{d}/{y}", "DD/MM/YYYY": f"{d}/{mo}/{y}"}.get(fmt, iso)


def _safe(s, n=40):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s or "")[:n].strip("_") or "file"


# ---------------------------------------------------------------- data
def _norm_snapshot_line(s):
    """Snapshots written before v2 kept decimals and older names; read them as v2 lines."""
    if "claim_cents" in s:
        return s
    amt = money.to_cents(str(s.get("amount") or 0)) or 0
    allocs = [{"allocation_type": "business", "category_key": x.get("category"), "work_tag": x.get("project"),
               "amount_cents": money.to_cents(str(x.get("amount") or 0)) or 0} for x in s.get("splits") or []]
    return {**s, "claim_cents": amt, "amount_cents": amt, "total_cents": amt, "txn_date": s.get("date"),
            "category_key": s.get("category"), "work_tag": s.get("project"), "allocations": allocs,
            "kind": "per_diem" if s.get("kind") == "perdiem" else s.get("kind")}


def packet_data(project_id, version=None, c=None):
    """(project, lines, categories, version row). Submitted projects use the frozen snapshot of the version;
    drafts use the lines as they are now."""
    c = c or db.conn()
    p = projects.get_project(project_id, c)
    live = {l["id"]: l for l in p["items"]}
    v = None
    if version is not None:
        v = next((x for x in p["versions"] if x["version"] == int(version)), None)
        if not v:
            raise ledger.NotFound("No such version")
    elif p["status"] in ledger.LOCKED and p["versions"]:
        v = p["versions"][0]
    if v:
        snap = json.loads(c.execute("SELECT snapshot FROM project_versions WHERE id=?", (v["id"],)).fetchone()["snapshot"])
        lines = []
        for s in snap:
            s = _norm_snapshot_line(s)
            cur = live.get(s["id"], {})
            pg = [{"file_sha": x["file_sha"], "page": x["page_no"]} for x in
                  c.execute("SELECT file_sha, page_no FROM entry_page_links WHERE entry_id=? ORDER BY ord", (s["id"],))]
            lines.append(s | {"rec": s.get("rec") or ledger.rec_code(s.get("rec_no"), c), "policy": cur.get("policy", []),
                              "redactions": cur.get("redactions", []), "file": cur.get("file"),
                              "pages": pg or cur.get("pages", [])})
    else:
        lines = [dict(l) for l in p["lines"]]
    lines.sort(key=lambda s: (s.get("rec_no") or 10 ** 9, s.get("txn_date") or "", s["id"]))
    cats = {x["key"]: x for x in ledger.categories(c, include_archived=True)}
    return p, lines, cats, v


# ---------------------------------------------------------------- redaction
def redact_image(img, boxes, page=0):
    img = img.convert("RGB").copy()
    d = ImageDraw.Draw(img)
    W, H = img.size
    for b in boxes:
        if (b[4] if len(b) > 4 else 0) != page:
            continue
        x, y, w, h = b[:4]
        d.rectangle([x * W, y * H, (x + w) * W, (y + h) * H], fill=(0, 0, 0))
    return img


def redacted_copy(line, c=None):
    """(sha, bytes, mime) of a redacted copy of a line's pages, stored once, or None."""
    boxes = line.get("redactions") or []
    pgs = line.get("pages") or []
    if not boxes or not pgs or not Image:
        return None
    imgs = []
    for i, p in enumerate(pgs):
        img = pages.image(p["file_sha"], p["page"], 150, c)
        if img is not None:
            imgs.append(redact_image(img, boxes, i))
    if not imgs:
        return None
    pdf = FPDF(unit="pt")
    for img in imgs:
        w, h = img.size[0] * 72 / 150, img.size[1] * 72 / 150
        pdf.add_page(format=(w, h))
        pdf.image(img, 0, 0, w, h)
    data = bytes(pdf.output())
    rsha, _ = vault.store(data, f"{(line.get('file_sha') or 'x')[:12]}.redacted.pdf", "application/pdf",
                          channel="derived", c=c)
    return rsha, data, "application/pdf"


# ---------------------------------------------------------------- PDF building blocks
class _Doc(FPDF if FPDF else object):
    def __init__(self, footer_text=""):
        super().__init__(format="Letter", unit="mm")
        self.footer_text = footer_text
        self.set_auto_page_break(True, 16)
        self.set_margins(16, 16, 16)
        self.uni = False
        for reg, bold in FONT_CANDIDATES:
            if reg and os.path.exists(reg):
                try:
                    self.add_font("rl", "", reg)
                    self.add_font("rl", "B", bold if bold and os.path.exists(bold) else reg)
                    self.uni = True
                    break
                except Exception:
                    continue
        self.fam = "rl" if self.uni else "Helvetica"

    def t(self, s):
        s = "" if s is None else str(s)
        if not self.uni:
            s = s.replace("—", "-").replace("–", "-").replace("·", "-").replace("→", "->").replace("…", "...")
            s = s.replace("•", "*").replace("€", "EUR ").replace("×", "x")
            return s.encode("latin-1", "replace").decode("latin-1")
        return s

    def font(self, size, bold=False, color=INK):
        self.set_font(self.fam, "B" if bold else "", size)
        self.set_text_color(*color)

    def footer(self):
        if not self.footer_text:
            return
        self.set_y(-11)
        self.font(7, color=MUTE)
        self.cell(0, 5, self.t(f"{self.footer_text}   ·   page {self.page_no()}"), align="C")

    def line_text(self, txt, size=10, bold=False, color=INK, h=5.2):
        self.font(size, bold, color)
        self.multi_cell(0, h, self.t(txt), new_x=XPos.LMARGIN, new_y=YPos.NEXT)


def _summary(p, lines, cats, version, seal, head, packet_label, owner_name, c):
    """Cover + folders + line table (+ the position of each row, for links) + notes + history + seal."""
    cur = p.get("base_currency") or ledger.home_currency(c)
    show_tips = db.get_setting("packet_show_tips", c)
    show_fees = db.get_setting("packet_show_fees", c)
    footer = db.get_setting("packet_footer", c) or ""
    pdf = _Doc(f"{packet_label} · seal {seal[:16]}" + (f" · {footer}" if footer else ""))
    pdf.add_page()
    pdf.set_fill_color(*GREEN)
    pdf.rect(0, 0, 216, 54, "F")
    logo = db.get_setting("packet_logo_sha", c)
    x0 = 16
    if logo:
        try:
            img = pages.image(logo, 0, 150, c)
            if img is not None:
                r = min(30 / img.width, 22 / img.height)
                pdf.image(img.convert("RGB"), 16, 12, img.width * r, img.height * r)
                x0 = 16 + img.width * r + 6
        except Exception:
            pass
    pdf.set_xy(x0, 13)
    pdf.font(10, True, (230, 245, 200))
    pdf.cell(0, 6, pdf.t("Expense reimbursement request"), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(x0)
    pdf.font(22, True, (255, 255, 255))
    pdf.multi_cell(200 - x0, 9, pdf.t(p["title"]), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    sub = " · ".join(x for x in (p.get("client_name"), p.get("purpose")) if x)
    if sub:
        pdf.set_x(x0)
        pdf.font(10, color=(207, 227, 218))
        pdf.multi_cell(200 - x0, 5, pdf.t(sub), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    total = sum(l["claim_cents"] for l in lines)
    dates = sorted(l["txn_date"] for l in lines if l.get("txn_date"))
    facts = [("Submitted by", p.get("submitter") or owner_name or "—"), ("Total requested", m(total, cur)),
             ("Period", f"{dates[0]} – {dates[-1]}" if dates else "—"), ("Lines", str(len(lines))),
             ("Status", projects.LABELS.get(p["status"], p["status"]) + (f" · v{version['version']}" if version else "")),
             ("Reviewer", p.get("reviewer") or "____________________")]
    w = (216 - 32) / 3
    for i, (k, v) in enumerate(facts):
        x, y = 16 + (i % 3) * w, 60 + (i // 3) * 15
        pdf.set_xy(x, y)
        pdf.font(8, color=MUTE)
        pdf.cell(w, 4, pdf.t(k))
        pdf.set_xy(x, y + 4.5)
        pdf.font(12, True)
        pdf.cell(w, 6, pdf.t(v))
    pdf.set_y(94)
    pdf.line_text("By folder", 11, True, GREEN)
    by = {}
    for l in lines:
        if l.get("allocations"):
            for a in l["allocations"]:
                if a["allocation_type"] == "business":
                    by[a["category_key"]] = by.get(a["category_key"], 0) + a["amount_cents"]
        elif l.get("claim_cents"):
            by[l["category_key"]] = by.get(l["category_key"], 0) + l["claim_cents"]
    mx = max(list(by.values()) + [1])
    for k, v in sorted(by.items(), key=lambda x: -x[1]):
        if not v:
            continue
        y = pdf.get_y() + 1
        pdf.font(9)
        pdf.set_xy(16, y)
        pdf.cell(40, 5, pdf.t(cats.get(k, {}).get("name", k)))
        col = (cats.get(k, {}).get("color") or "#7cc4ff").lstrip("#")
        try:
            pdf.set_fill_color(*(int(col[i:i + 2], 16) for i in (0, 2, 4)))
        except ValueError:
            pdf.set_fill_color(124, 196, 255)
        pdf.rect(58, y + 1.2, max(1, 100 * v / mx), 2.8, "F")
        pdf.set_xy(160, y)
        pdf.cell(40, 5, pdf.t(m(v, cur)), align="R")
        pdf.ln(5.5)
    pdf.ln(4)
    pdf.line_text("Line items", 11, True, GREEN)
    cols = [("REC", 20, "L"), ("Date", 21, "L"), ("Vendor", 58, "L"), ("Category", 30, "L"), ("Amount", 28, "R"),
            ("Fingerprint", 27, "L")]
    row_pos = {}

    def header():
        pdf.set_fill_color(236, 242, 238)
        pdf.font(8.5, True, GREEN)
        pdf.set_x(16)
        for name, wd, al in cols:
            pdf.cell(wd, 6.4, pdf.t(name), align=al, fill=True)
        pdf.ln(6.4)

    header()
    for n, l in enumerate(lines):
        if pdf.get_y() > 252:
            pdf.add_page()
            header()
        kind = {"mileage": " (mileage)", "per_diem": " (per diem)", "missing": " (no receipt)"}.get(l.get("kind"), "")
        amount = m(l["claim_cents"], cur)
        if l.get("currency") and l["currency"] != cur and l.get("total_cents"):
            amount = f"{amount}*"
        fill = n % 2 == 1
        pdf.set_fill_color(247, 250, 248)
        y = pdf.get_y()
        pdf.set_x(16)
        pdf.font(8.5, True, GREEN)
        pdf.cell(cols[0][1], 6, pdf.t(l.get("rec") or "—"), fill=fill)
        pdf.font(8.5)
        pdf.cell(cols[1][1], 6, pdf.t(l.get("txn_date") or "—"), fill=fill)
        pdf.cell(cols[2][1], 6, pdf.t(((l.get("vendor") or "Unknown") + kind)[:40]), fill=fill)
        pdf.cell(cols[3][1], 6, pdf.t(cats.get(l.get("category_key"), {}).get("name", l.get("category_key") or "")[:20]),
                 fill=fill)
        pdf.cell(cols[4][1], 6, pdf.t(amount), align="R", fill=fill)
        pdf.font(7.5, color=MUTE)
        pdf.cell(cols[5][1], 6, (l.get("line_hash") or "")[:12], fill=fill)
        pdf.ln(6)
        row_pos[l["id"]] = (pdf.page_no() - 1, y, y + 6)
    pdf.set_draw_color(214, 222, 217)
    pdf.line(16, pdf.get_y(), 200, pdf.get_y())
    pdf.font(9, True)
    pdf.set_x(16)
    pdf.cell(129, 7, pdf.t("Total"))
    pdf.cell(28, 7, pdf.t(m(total, cur)), align="R")
    pdf.ln(8)
    pdf.font(7.5, color=MUTE)
    pdf.multi_cell(0, 3.8, pdf.t("Click a REC number to jump to its pages. * converted from another currency; see the "
                                 "notes."), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    vs = projects.voids(c, p, p["items"]) if not version or version.get("version") == (p["versions"][0]["version"]
                                                                                     if p["versions"] else None) else []
    if vs:
        pdf.ln(2)
        pdf.line_text("Void numbers", 10, True, GREEN)
        for vd in vs:
            pdf.line_text(f"{vd['rec']} — void ({vd['reason']}{', ' + vd['vendor'] if vd.get('vendor') else ''})",
                          8.5, color=MUTE, h=4.4)
    notes = []
    for l in lines:
        bits = []
        if l.get("kind") == "mileage":
            bits.append(f"{money.milli_str(l.get('miles_milli'))} mi × ${money.micros_str(l.get('rate_micros'))}/mi, "
                        f"{l.get('origin') or '?'} → {l.get('destination') or '?'}")
        if l.get("kind") == "per_diem":
            bits.append(f"{money.milli_str(l.get('days_milli'))} day(s) × ${money.micros_str(l.get('rate_micros'))} in "
                        f"{l.get('location') or '—'}")
        if l.get("currency") and l["currency"] != cur and l.get("total_cents"):
            bits.append(f"{m(l['total_cents'], l['currency'])} at {money.micros_str(l.get('fx_rate_micros'))} "
                        f"({l.get('fx_source') or 'rate'}{', ' + l['fx_date'] if l.get('fx_date') else ''})")
        if show_tips and l.get("tip_cents"):
            bits.append(f"Tip {m(l['tip_cents'], l.get('currency') or cur)}")
        if show_fees and l.get("fee_cents"):
            bits.append(f"Fees {m(l['fee_cents'], l.get('currency') or cur)}")
        if l.get("purpose"):
            bits.append(f"Purpose: {l['purpose']}")
        if l.get("attendees"):
            bits.append(f"Attendees: {l['attendees']}")
        if l.get("kind") == "missing":
            bits.append(f"No receipt: {l.get('missing_reason') or ''}")
        for pol in l.get("policy") or []:
            bits.append(f"Policy: {pol['label']}" + (f" (over by {m(pol['over_by_cents'], cur)})"
                                                    if pol.get("over_by_cents") else ""))
        if l.get("justification"):
            bits.append(f"Justification: {l['justification']}")
        parts = [a for a in l.get("allocations") or []]
        if parts:
            bits.append("Split: " + "; ".join(
                f"{m(a['amount_cents'], cur)} {a['allocation_type']} {cats.get(a['category_key'], {}).get('name', a['category_key'])}"
                + (f" ({a['work_tag']})" if a.get("work_tag") else "") for a in parts))
        if bits:
            notes.append(f"{l.get('rec') or ''} {l.get('vendor') or ''} — " + " · ".join(bits))
    if notes:
        pdf.ln(3)
        pdf.line_text("Notes, purposes and policy exceptions", 11, True, GREEN)
        for t in notes:
            pdf.line_text(t, 8.5, h=4.4)
    changes = audit.changes_for_entries([l["id"] for l in lines], c)
    if changes:
        pdf.ln(3)
        pdf.line_text("Change history", 11, True, GREEN)
        rec_of = {l["id"]: l.get("rec") or f"line {l['id']}" for l in lines}

        def show(v):
            if v in (None, ""):
                return "—"
            if isinstance(v, list):
                return f"{len(v)} item{'s' if len(v) != 1 else ''}"
            return str(v)[:40]
        for ch in changes[-60:]:
            d = ch["data"]
            desc = ", ".join(f"{k.replace('_cents', '')}: {show(v[0])} → {show(v[1])}" for k, v in d.items()
                             if isinstance(v, list) and len(v) == 2) if isinstance(d, dict) else ""
            if ch["action"].endswith(("splits", "allocations")):
                desc = f"split into {len(d.get('allocations') or d.get('splits') or [])} part(s)"
            pdf.line_text(f"{ch['ts'][:16].replace('T', ' ')}  {rec_of.get(ch['entity_id'])}  "
                          f"{ch['action'].split('.')[-1]}  by {ch['actor'].split('|')[-1].split(':')[-1]}  {desc[:150]}",
                          7.5, color=MUTE, h=3.8)
    pdf.ln(4)
    if pdf.get_y() > 236:
        pdf.add_page()
    y = pdf.get_y()
    pdf.set_draw_color(*GREEN)
    pdf.rect(16, y, 184, 27)
    pdf.set_xy(20, y + 3)
    pdf.font(10, True, GREEN)
    pdf.cell(0, 5, pdf.t(f"Ledger seal (SHA-256) · {packet_label}"), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(20)
    pdf.font(8.5)
    pdf.cell(0, 5, seal, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(20)
    pdf.font(7.5, color=MUTE)
    pdf.multi_cell(176, 3.8, pdf.t("Covers every line's file fingerprint, date, vendor and amount. Change any file or "
                                   f"figure and the seal changes. History head: {head[:24]}…"))
    return pdf, row_pos


def _stamp_overlay(w_pt, h_pt, text):
    o = _Doc()
    o.set_auto_page_break(False)
    o.add_page(format=(w_pt / PT, h_pt / PT))
    o.set_fill_color(255, 255, 255)
    o.rect(0, h_pt / PT - 7, w_pt / PT, 7, "F")
    o.set_xy(4, h_pt / PT - 6)
    o.font(6.5, True, GREEN)
    o.cell(0, 5, o.t(text))
    return PdfReader(io.BytesIO(bytes(o.output()))).pages[0]


def _image_pages(images, caption, stamps):
    pdf = _Doc()
    pdf.set_auto_page_break(False)
    for img, stamp in zip(images, stamps):
        pdf.add_page()
        pdf.font(10, True, GREEN)
        pdf.cell(0, 6, pdf.t(caption), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        img = img.convert("RGB")
        maxw, maxh = 184, 226
        r = min(maxw / img.width, maxh / img.height)
        w, h = img.width * r, img.height * r
        pdf.image(img, 16 + (maxw - w) / 2, 26, w, h)
        pdf.set_xy(16, 266)
        pdf.font(7, True, GREEN)
        pdf.cell(0, 5, pdf.t(stamp))
    return bytes(pdf.output())


def _text_pages(text, caption, stamp):
    pdf = _Doc(stamp)
    pdf.add_page()
    pdf.line_text(caption, 10, True, GREEN)
    pdf.ln(2)
    pdf.line_text(text[:12000], 8.5, h=4.2)
    return bytes(pdf.output())


def _affidavit(l, p, cur, stamp, owner_name):
    """Spec item 13: a declaration for an expense whose receipt is missing, printed for signature."""
    pdf = _Doc(stamp)
    pdf.add_page()
    pdf.line_text(f"{l.get('rec') or ''} · Missing receipt declaration", 14, True, GREEN)
    pdf.ln(3)
    rows = [("Merchant", l.get("vendor") or "—"), ("Date", l.get("txn_date") or "—"),
            ("Amount", m(l.get("total_cents"), l.get("currency") or cur)), ("Project", p["title"]),
            ("Business purpose", l.get("purpose") or "—"), ("Why there is no receipt", l.get("missing_reason") or "—")]
    for k, v in rows:
        pdf.font(9, color=MUTE)
        pdf.cell(48, 6, pdf.t(k))
        pdf.font(10)
        pdf.multi_cell(0, 6, pdf.t(v), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(6)
    pdf.line_text("I declare that I incurred this expense for the purpose stated, that a receipt is not available "
                  "for the reason given, and that I have not claimed it elsewhere.", 10, h=5.4)
    pdf.ln(18)
    pdf.set_draw_color(*INK)
    y = pdf.get_y()
    pdf.line(16, y, 100, y)
    pdf.line(120, y, 190, y)
    pdf.set_y(y + 1)
    pdf.font(8, color=MUTE)
    pdf.cell(104, 5, pdf.t(f"Signature — {p.get('submitter') or owner_name or ''}"))
    pdf.cell(0, 5, pdf.t("Date"))
    return bytes(pdf.output())


# ---------------------------------------------------------------- the packet PDF
def build_pdf(project_id, version=None, redact=None, packet_label=None, c=None):
    """Returns (pdf bytes, seal, project, lines, page count)."""
    c = c or db.conn()
    if FPDF is None or PdfWriter is None:
        raise ledger.LedgerError("PDF export needs fpdf2 and pypdf installed.")
    redact = db.get_setting("export_redact", c) if redact is None else redact
    p, lines, cats, v = packet_data(project_id, version, c)
    if not lines:
        raise ledger.LedgerError("This project has no lines to export.")
    seal = v["seal"] if v else ledger.seal(lines)
    head = v["audit_head"] if v else audit.head(c)
    label = packet_label or (f"Packet {p['id']}-v{v['version']}" if v else f"Draft packet {p['id']}")
    own = db.owner(c)
    cur = p.get("base_currency") or ledger.home_currency(c)
    summary, row_pos = _summary(p, lines, cats, v, seal, head, label, own and own["name"], c)
    writer = PdfWriter()
    writer.append(PdfReader(io.BytesIO(bytes(summary.output()))))
    first_page = {}
    for l in lines:
        rec = l.get("rec") or f"line {l['id']}"
        caption = f"{rec} · {l.get('vendor') or ''} · {m(l['claim_cents'], cur)} · {l.get('txn_date') or ''}"
        sha = l.get("file_sha")
        start = len(writer.pages)
        if l.get("kind") == "missing" and not sha:
            writer.append(PdfReader(io.BytesIO(_affidavit(l, p, cur, f"{rec} — Page 1 of 1 · seal {seal[:12]}",
                                                          own and own["name"]))))
        elif sha:
            f = vault.file_row(sha, c)
            pgs = l.get("pages") or [{"file_sha": sha, "page": 0}]
            n = len(pgs)
            stamps = [f"{rec} — Page {i + 1} of {n} · SHA-256 {sha[:16]}… · seal {seal[:12]}" for i in range(n)]
            boxes = (l.get("redactions") or []) if redact else []
            if f and f["mime"] == "application/pdf" and not boxes:
                src = PdfReader(io.BytesIO(vault.read(sha, c)))
                for i, pg in enumerate(pgs):
                    if pg["page"] >= len(src.pages):
                        continue
                    page = src.pages[pg["page"]]
                    rot = (c.execute("SELECT rotation FROM document_pages WHERE file_sha=? AND page_no=?",
                                     (pg["file_sha"], pg["page"])).fetchone() or {}).get("rotation") or 0
                    wp = writer.add_page(page)
                    if rot:
                        wp.rotate(rot)
                    box = wp.mediabox
                    wp.merge_page(_stamp_overlay(float(box.width), float(box.height), stamps[i]))
            elif f and (f["mime"].startswith("image/") or f["mime"] == "application/pdf"):
                imgs = []
                for i, pg in enumerate(pgs):
                    img = pages.image(pg["file_sha"], pg["page"], 150, c)
                    if img is not None:
                        imgs.append(redact_image(img, boxes, i) if boxes else img)
                if imgs:
                    writer.append(PdfReader(io.BytesIO(_image_pages(imgs, caption, stamps[:len(imgs)]))))
            elif f:
                writer.append(PdfReader(io.BytesIO(_text_pages(f["text"] or "", caption, stamps[0]))))
        if len(writer.pages) > start:
            first_page[l["id"]] = start
    # Bookmarks: the summary, then one per line pointing at its first page (or its row in the summary).
    root = writer.add_outline_item("Summary", 0)
    for l in lines:
        title = f"{l.get('rec') or ''} {l.get('vendor') or ''} · {m(l['claim_cents'], cur)}".strip()
        target = first_page.get(l["id"], row_pos.get(l["id"], (0,))[0])
        writer.add_outline_item(title, target, parent=root)
    # Row-to-page links: each REC cell on the summary jumps to that line's pages.
    for l in lines:
        if l["id"] in first_page and l["id"] in row_pos:
            page_i, y0, y1 = row_pos[l["id"]]
            rect = (16 * PT, LETTER_H_PT - y1 * PT, 36 * PT, LETTER_H_PT - y0 * PT)
            writer.add_annotation(page_number=page_i, annotation=Link(rect=rect, target_page_index=first_page[l["id"]]))
    # A local link must name its page by reference (an integer is only valid for remote files): fix them up so every
    # viewer, not just the forgiving ones, follows the row to its receipt.
    from pypdf.generic import NumberObject
    for pg in writer.pages:
        for a in pg.get("/Annots") or []:
            a = a.get_object()
            d = a.get("/Dest")
            if d is not None and len(d) and isinstance(d[0], NumberObject) and 0 <= int(d[0]) < len(writer.pages):
                d[0] = writer.pages[int(d[0])].indirect_reference
    writer.add_metadata({"/Title": f"Reimbursement packet — {p['title']}", "/Producer": f"Receipt Ledger {__version__}",
                         "/Subject": f"{label} · seal {seal}"})
    writer.page_mode = "/UseOutlines"
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue(), seal, p, lines, len(writer.pages)


# ---------------------------------------------------------------- CSV and Excel
_NUMBER = re.compile(r"-?\d+(\.\d+)?")


def cell_safe(v):
    """Neutralize spreadsheet formulas (CSV injection). Text that starts with = + - @ or a tab/CR gets a leading
    apostrophe, so Excel, Numbers and Sheets show it as text. Plain numbers like -12.50 pass unchanged."""
    if isinstance(v, str) and v and v[0] in "=+-@\t\r" and not _NUMBER.fullmatch(v):
        return "'" + v
    return v


class SafeWriter:
    def __init__(self, out):
        self._w = csv.writer(out)

    def writerow(self, row):
        self._w.writerow([cell_safe(v) for v in row])


def _desc(l, cats, vendor=True):
    cat = cats.get(l.get("category_key"), {})
    parts = [l.get("rec") or "", l.get("vendor") if vendor else "", cat.get("name"), l.get("purpose"),
             l.get("work_tag")]
    return " · ".join(p for p in parts if p)


def rows_for(lines, cats, cur):
    """Generic rows shared by CSV and Excel: one per line, plus one per split part."""
    out = []
    for l in lines:
        cat = cats.get(l.get("category_key"), {})
        out.append({"rec": l.get("rec") or "", "date": l.get("txn_date") or "", "vendor": l.get("vendor") or "",
                    "folder": cat.get("name", l.get("category_key") or ""), "gl_code": cat.get("gl_code") or "",
                    "work": l.get("work_tag") or "", "purpose": l.get("purpose") or "",
                    "attendees": l.get("attendees") or "", "amount_cents": l["claim_cents"], "currency": cur,
                    "original_cents": l.get("total_cents") if l.get("currency") != cur else None,
                    "original_currency": l.get("currency") if l.get("currency") != cur else "",
                    "fx_rate": money.micros_str(l.get("fx_rate_micros")) if l.get("currency") != cur else "",
                    "fx_source": l.get("fx_source") or "", "kind": l.get("kind"),
                    "status": "policy exception" if l.get("policy") else "ok",
                    "file": (l.get("file") or {}).get("name") or "", "sha256": l.get("line_hash") or "", "part": ""})
        for i, a in enumerate(l.get("allocations") or []):
            sc = cats.get(a["category_key"], {})
            out.append({"rec": f"{l.get('rec') or ''}.{i + 1}", "date": l.get("txn_date") or "",
                        "vendor": l.get("vendor") or "", "folder": sc.get("name", a["category_key"]),
                        "gl_code": sc.get("gl_code") or "", "work": a.get("work_tag") or "", "purpose": "",
                        "attendees": "", "amount_cents": a["amount_cents"], "currency": cur, "original_cents": None,
                        "original_currency": "", "fx_rate": "", "fx_source": "", "kind": "split",
                        "status": a["allocation_type"], "file": "", "sha256": l.get("line_hash") or "",
                        "part": a["allocation_type"]})
    return out


def csv_rows(project_id, preset="generic", c=None, version=None):
    c = c or db.conn()
    p, lines, cats, v = packet_data(project_id, version, c)
    fmt = db.get_setting("export_date_format", c)
    cur = p.get("base_currency") or ledger.home_currency(c)
    out = io.StringIO()
    w = SafeWriter(out)
    if preset == "quickbooks3":
        w.writerow(["Date", "Description", "Amount"])
        for l in lines:
            w.writerow([fmt_date(l.get("txn_date"), fmt), _desc(l, cats), "-" + money.from_cents(l["claim_cents"])])
    elif preset == "quickbooks4":
        w.writerow(["Date", "Description", "Credit", "Debit"])
        for l in lines:
            w.writerow([fmt_date(l.get("txn_date"), fmt), _desc(l, cats), "", money.from_cents(l["claim_cents"])])
    elif preset == "xero":
        w.writerow(["Date", "Amount", "Payee", "Description", "Reference"])
        for l in lines:
            w.writerow([fmt_date(l.get("txn_date"), fmt), "-" + money.from_cents(l["claim_cents"]), l.get("vendor") or "",
                        _desc(l, cats, vendor=False), l.get("rec") or (l.get("line_hash") or "")[:12]])
    else:
        heads = ["rec", "date", "vendor", "category", "gl_code", "work", "purpose", "attendees", "amount", "currency",
                 "original_amount", "original_currency", "fx_rate", "fx_source", "kind", "status", "file", "sha256"]
        w.writerow(heads)
        for r in rows_for(lines, cats, cur):
            w.writerow([r["rec"], r["date"], r["vendor"], r["folder"], r["gl_code"], r["work"], r["purpose"],
                        r["attendees"], money.from_cents(r["amount_cents"]), r["currency"],
                        money.from_cents(r["original_cents"]) if r["original_cents"] is not None else "",
                        r["original_currency"], r["fx_rate"], r["fx_source"], r["kind"], r["status"], r["file"],
                        r["sha256"]])
        total = sum(l["claim_cents"] for l in lines)
        w.writerow(["", "", "", "", "", "", "", "TOTAL", money.from_cents(total), cur, "", "", "", "", "", "", "",
                    ledger.seal(lines)])
    return out.getvalue()


def xlsx_bytes(project_id, c=None, version=None) -> bytes:
    """An Excel workbook (spec item 17): typed numbers with currency formats, every text cell stored as text so
    nothing in it can run as a formula, and a totals row computed by Excel."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    c = c or db.conn()
    p, lines, cats, v = packet_data(project_id, version, c)
    cur = p.get("base_currency") or ledger.home_currency(c)
    wb = Workbook()
    ws = wb.active
    ws.title = "Ledger"
    heads = ["REC", "Date", "Vendor", "Category", "Cost code", "Work", "Purpose", "Attendees", f"Amount ({cur})",
             "Original amount", "Original currency", "FX rate", "FX source", "Kind", "Status", "SHA-256"]
    ws.append(heads)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="00463C")
        cell.fill = PatternFill("solid", fgColor="ECF2EE")
    fmt = '"$"#,##0.00' if cur == "USD" else f'#,##0.00 "{cur}"'

    def text(cell, value):
        cell.value = value
        if isinstance(value, str):
            cell.data_type = "s"

    for r in rows_for(lines, cats, cur):
        ws.append([None] * len(heads))
        row = ws.max_row
        vals = [r["rec"], r["date"], r["vendor"], r["folder"], r["gl_code"], r["work"], r["purpose"], r["attendees"]]
        for i, val in enumerate(vals, 1):
            text(ws.cell(row, i), val)
        a = ws.cell(row, 9, r["amount_cents"] / 100)
        a.number_format = fmt
        if r["original_cents"] is not None:
            ws.cell(row, 10, r["original_cents"] / 100).number_format = "#,##0.00"
        for i, val in ((11, r["original_currency"]), (12, r["fx_rate"]), (13, r["fx_source"]), (14, r["kind"]),
                       (15, r["status"]), (16, r["sha256"])):
            text(ws.cell(row, i), val)
    last = ws.max_row
    ws.append([None] * len(heads))
    text(ws.cell(last + 1, 8), "TOTAL")
    ws.cell(last + 1, 8).font = Font(bold=True)
    tot = ws.cell(last + 1, 9, f"=SUMIFS(I2:I{last},N2:N{last},\"<>split\")")
    tot.number_format = fmt
    tot.font = Font(bold=True)
    for i, wdt in enumerate((10, 11, 28, 18, 10, 14, 30, 22, 14, 14, 9, 10, 14, 10, 14, 66), 1):
        ws.column_dimensions[get_column_letter(i)].width = wdt
    ws.freeze_panes = "A2"
    info = wb.create_sheet("Packet")
    for k, val in (("Project", p["title"]), ("Client", p.get("client_name") or ""), ("Status", projects.LABELS[p["status"]]),
                   ("Version", v["version"] if v else "draft"), ("Seal", v["seal"] if v else ledger.seal(lines)),
                   ("Generated", datetime.now(timezone.utc).replace(microsecond=0).isoformat())):
        info.append([None, None])
        text(info.cell(info.max_row, 1), k)
        text(info.cell(info.max_row, 2), str(val))
    info.column_dimensions["A"].width = 12
    info.column_dimensions["B"].width = 70
    for row in info.iter_rows():
        for cell in row:
            cell.alignment = Alignment(vertical="top")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------- ZIP + manifest
def packet_filename(p, v, ext):
    stem = f"{_safe(p['title'], 50)}_{'v' + str(v['version']) if v else 'draft'}_packet"
    return f"{stem}.{ext}"


def _camel(s, n=30):
    """'Home Depot #4021' -> 'HomeDepot4021'; accents folded, anything path-like or reserved dropped."""
    import unicodedata
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    out = "".join(w[:1].upper() + w[1:] for w in re.split(r"[^A-Za-z0-9]+", s) if w)
    return out[:n] or "Unknown"


def doc_name(l, ext):
    """Evidence file names (spec item 18): documents/2026-11-12_HomeDepot_142.50_REC-001.pdf"""
    day = l.get("txn_date") if re.fullmatch(r"\d{4}-\d{2}-\d{2}", l.get("txn_date") or "") else "nodate"
    amt = money.from_cents(l.get("total_cents") or 0)
    return f"documents/{day}_{_camel(l.get('vendor'))}_{amt}_{_safe(l.get('rec') or 'line', 12)}{ext}"


def build_zip(project_id, version=None, redact=None, include_originals=None, dest=None, c=None):
    """Write the packet ZIP to `dest` (a path) a file at a time, so a large packet never sits in memory.
    Returns (path, seal, project, pdf_sha, zip_sha, pdf_pages)."""
    c = c or db.conn()
    redact = db.get_setting("export_redact", c) if redact is None else redact
    include_originals = db.get_setting("export_include_originals", c) if include_originals is None else include_originals
    pdf_bytes, seal, p, lines, n_pages = build_pdf(project_id, version, redact, c=c)
    _, _, cats, v = packet_data(project_id, version, c)
    cur = p.get("base_currency") or ledger.home_currency(c)
    if dest is None:
        fd, dest = tempfile.mkstemp(suffix=".zip", dir=str(db.paths.exports))
        os.close(fd)
    pdf_name = packet_filename(p, v, "pdf")
    entries = []
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(pdf_name, pdf_bytes)
        for l in lines:
            e = {"rec": l.get("rec"), **{k: l.get(k) for k in (
                "id", "kind", "txn_date", "vendor", "category_key", "claim_cents", "total_cents", "currency",
                "fx_rate_micros", "fx_date", "fx_source", "purpose", "attendees", "justification", "missing_reason",
                "miles_milli", "rate_micros", "days_milli", "location", "origin", "destination", "work_tag")},
                 "folder": cats.get(l.get("category_key"), {}).get("name"), "line_hash": l.get("line_hash"),
                 "allocations": l.get("allocations") or [], "policy": [x["label"] for x in l.get("policy") or []],
                 "pages": [x["page"] for x in l.get("pages") or []], "file": None, "redacted": None}
            sha = l.get("file_sha")
            if sha:
                row = vault.file_row(sha, c)
                ext = vault.EXT_BY_MIME.get(row["mime"], ".bin") if row else ".bin"
                red = redacted_copy(l, c) if (redact and l.get("redactions")) else None
                if red:
                    rname = doc_name(l, ".redacted.pdf")
                    z.writestr(rname, red[1])
                    e["redacted"] = {"path": rname, "sha256": red[0]}
                e["file"] = {"sha256": sha, "original_name": row["original_name"] if row else None,
                             "mime": row["mime"] if row else None, "path": None}
                if row and (include_originals or not red):
                    oname = doc_name(l, ext)
                    if oname in z.namelist():
                        oname = doc_name(l, f"_{sha[:6]}{ext}")
                    with z.open(oname, "w") as fh:
                        fh.write(vault.read(sha, c))
                    e["file"]["path"] = oname
            entries.append(e)
        manifest = {
            "format": FORMAT, "generator": f"Receipt Ledger {__version__}",
            "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "project": {"id": p["id"], "title": p["title"], "client_name": p.get("client_name"),
                        "purpose": p.get("purpose"), "status": p["status"], "submitter": p.get("submitter"),
                        "reviewer": p.get("reviewer"), "version": v["version"] if v else None,
                        "submitted_at": v["submitted_at"] if v else None, "decision": v["decision"] if v else None},
            "currency": cur, "total_cents": sum(l["claim_cents"] for l in lines), "seal": seal,
            "seal_method": "sha256 of lines 'line_hash|date|vendor|amount(2dp)' joined by newline, in listed order",
            "audit_head": v["audit_head"] if v else audit.head(c),
            "packet_pdf": {"path": pdf_name, "sha256": hashlib.sha256(pdf_bytes).hexdigest(), "pages": n_pages},
            "lines": entries,
        }
        z.writestr("manifest.json", json.dumps(manifest, indent=2))
        z.writestr("ledger.csv", csv_rows(project_id, "generic", c, version))
        z.writestr("ledger.xlsx", xlsx_bytes(project_id, c, version))
        z.writestr("README.txt", f"Reimbursement packet from Receipt Ledger.\n\n{pdf_name} - summary + every document, "
                   "stamped with its REC number and SHA-256 fingerprint; bookmarks per line\nmanifest.json - machine-"
                   "readable lines, fingerprints and seal\nledger.csv, ledger.xlsx - the same lines for spreadsheets\n"
                   "documents/ - the documents, named by REC number (redacted copies where marked)\n\nTo verify: open "
                   "Receipt Ledger > Verify and drop this ZIP, or run\n  rl verify this.zip\n")
    zip_sha = hashlib.sha256(open(dest, "rb").read()).hexdigest()
    return dest, seal, p, hashlib.sha256(pdf_bytes).hexdigest(), zip_sha, n_pages, pdf_bytes


# ---------------------------------------------------------------- stored packets (built as jobs)
def build_packet(project_id, version, user_id=None, c=None, force=False):
    """Build and keep the packet for a submitted version. Idempotent: a ready packet for the version is reused, unless
    `force` (a manual rebuild, e.g. after its stored files went missing): then the old one is set aside and a new one
    built from the same frozen version, so its seal comes out the same."""
    c = c or db.conn()
    ex = c.execute("SELECT * FROM packets WHERE project_id=? AND version=? AND status='ready' ORDER BY id DESC LIMIT 1",
                   (project_id, version)).fetchone()
    if ex and not force:
        return ex
    if ex:
        with db.tx(c):
            c.execute("UPDATE packets SET status='failed', error='Replaced by a manual rebuild' WHERE id=?", (ex["id"],))
            audit.log("system", "packet.rebuild", "project", project_id, {"replaced": ex["id"], "version": version}, c)
    with db.tx(c):
        pid = c.insert("packets", {"project_id": project_id, "version": version, "status": "building",
                                   "built_by": user_id, "created_at": db.now()})
    events.publish(db.current_org.get(), "packet", {"id": pid, "project_id": project_id, "status": "building"})
    try:
        path, seal, p, pdf_sha, zip_sha, n_pages, pdf_bytes = build_zip(project_id, version, c=c)
        st = storage.get()
        st.put(f"packets/{pdf_sha}.pdf", pdf_bytes, "application/pdf", readonly=False)
        with open(path, "rb") as fh:
            st.put(f"packets/{zip_sha}.zip", fh.read(), "application/zip", readonly=False)
        os.remove(path)
        v = next(x for x in p["versions"] if x["version"] == version)
        with db.tx(c):
            c.execute("UPDATE packets SET status='ready', pdf_sha=?, zip_sha=?, pdf_pages=?, entry_count=?, total_cents=?, "
                      "seal=?, finished_at=? WHERE id=?", (pdf_sha, zip_sha, n_pages, v["entry_count"], v["total_cents"],
                                                           seal, db.now(), pid))
            audit.log("system", "packet.built", "project", project_id,
                      {"packet_id": pid, "version": version, "pdf_sha": pdf_sha, "zip_sha": zip_sha, "pages": n_pages}, c)
        events.publish(db.current_org.get(), "packet", {"id": pid, "project_id": project_id, "status": "ready"})
    except Exception as e:
        with db.tx(c):
            c.execute("UPDATE packets SET status='failed', error=?, finished_at=? WHERE id=?", (str(e)[:500], db.now(), pid))
        events.publish(db.current_org.get(), "packet", {"id": pid, "project_id": project_id, "status": "failed"})
        raise
    return c.execute("SELECT * FROM packets WHERE id=?", (pid,)).fetchone()


@jobs.register("packet", lane="fast", max_attempts=3)
def _packet_job(job):
    from . import telemetry
    pl = job["payload"]
    try:
        with telemetry.span("packet.build", project_id=int(pl["project_id"]), version=int(pl["version"])):
            r = build_packet(int(pl["project_id"]), int(pl["version"]))
    except Exception:
        telemetry.PACKETS.labels("failed").inc()
        raise
    telemetry.PACKETS.labels("ok").inc()
    return {"packet_id": r["id"], "pdf_sha": r["pdf_sha"]}


def packet_file(packet_id, kind, c=None):
    """(bytes, filename, mime) of a stored packet's PDF or ZIP."""
    c = c or db.conn()
    r = c.execute("SELECT * FROM packets WHERE id=? AND status='ready'", (packet_id,)).fetchone()
    if not r:
        raise ledger.NotFound("That packet isn't ready.")
    p = c.execute("SELECT * FROM projects WHERE id=?", (r["project_id"],)).fetchone()
    v = {"version": r["version"]}
    if kind == "pdf":
        return storage.get().get(f"packets/{r['pdf_sha']}.pdf"), packet_filename(p, v, "pdf"), "application/pdf"
    return storage.get().get(f"packets/{r['zip_sha']}.zip"), packet_filename(p, v, "zip"), "application/zip"


# ---------------------------------------------------------------- short-lived download links (spec item 79)
def _dl_secret(c):
    env = os.environ.get("RL_DOWNLOAD_SECRET")
    if env:
        return env.encode()
    r = c.execute("SELECT value FROM meta WHERE key='download_secret'").fetchone()
    if r:
        return json.loads(r["value"]).encode()
    s = secrets.token_hex(32)
    with db.tx(c):
        c.execute("INSERT INTO meta(key,value) VALUES('download_secret',?) ON CONFLICT(key) DO NOTHING", (json.dumps(s),))
    return json.loads(c.execute("SELECT value FROM meta WHERE key='download_secret'").fetchone()["value"]).encode()


def download_token(packet_id, kind, seconds=DL_SECONDS, c=None) -> str:
    c = c or db.conn()
    exp = int(time.time()) + seconds
    body = f"{db.current_org.get()}.{int(packet_id)}.{kind}.{exp}"
    sig = hmac.new(_dl_secret(c), body.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{body}.{sig}"


def check_token(token: str, c=None):
    """(org, packet_id, kind) for a valid, unexpired token; raises otherwise."""
    c = c or db.conn()
    try:
        org, pid, kind, exp, sig = token.split(".")
        body = f"{org}.{pid}.{kind}.{exp}"
    except ValueError as exc:
        raise ledger.Forbidden("That download link isn't valid.") from exc
    want = hmac.new(_dl_secret(c), body.encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(want, sig):
        raise ledger.Forbidden("That download link isn't valid.")
    if int(exp) < time.time():
        raise ledger.Forbidden("That download link has expired. Open the packet again for a fresh one.")
    if kind not in ("pdf", "zip"):
        raise ledger.Forbidden("That download link isn't valid.")
    return int(org), int(pid), kind


# ---------------------------------------------------------------- verify
VERIFY_MAX_ZIP = 200 * 1024 * 1024        # the upload itself
VERIFY_MAX_UNPACKED = 600 * 1024 * 1024   # what its members claim to unpack to (all are read, in 1 MB pieces)
VERIFY_MAX_MANIFEST = 20 * 1024 * 1024


def _member_sha(z, name):
    """SHA-256 of one member, read in 1 MB pieces so a large original never sits in memory whole."""
    h = hashlib.sha256()
    with z.open(name) as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_zip(data, c=None):
    """`data` is the packet's bytes or an open binary file (the upload, spooled to disk)."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data) if isinstance(data, (bytes, bytearray)) else data)
    except zipfile.BadZipFile as e:
        raise ledger.LedgerError("That isn't a ZIP file.") from e
    if sum(i.file_size for i in z.infolist()) > VERIFY_MAX_UNPACKED or len(z.infolist()) > 5000:
        raise ledger.LedgerError("That ZIP is too large to check here.")
    try:
        info = z.getinfo("manifest.json")
    except KeyError as e:
        raise ledger.LedgerError("No manifest.json in that ZIP — is it a Receipt Ledger packet?") from e
    if info.file_size > VERIFY_MAX_MANIFEST:
        raise ledger.LedgerError("That manifest is too large to be a Receipt Ledger packet.")
    try:
        mf = json.loads(z.read("manifest.json"))
    except ValueError as e:
        raise ledger.LedgerError("manifest.json isn't valid JSON.") from e
    names = set(z.namelist())
    v1 = mf.get("format") == "receipt-ledger-packet/1"
    results, ok_all = [], True
    for e in mf.get("lines", []):
        cents = (money.to_cents(str(e.get("amount") or 0)) or 0) if v1 else int(e.get("claim_cents") or 0)
        res = {"n": e.get("n"), "rec": e.get("rec"), "vendor": e.get("vendor"), "amount_cents": cents,
               "date": e.get("txn_date") or e.get("date"), "line_hash": e["line_hash"], "checks": []}
        f = e.get("file")
        if f:
            if f["sha256"] != e["line_hash"]:
                res["checks"].append(("fail", "Line fingerprint doesn't match its file fingerprint"))
            if f.get("path"):
                if f["path"] in names:
                    got = _member_sha(z, f["path"])
                    res["checks"].append(("ok", "Original matches its fingerprint") if got == f["sha256"]
                                         else ("fail", f"Original was changed (now {got[:12]}…)"))
                else:
                    res["checks"].append(("fail", "Original listed but missing from the ZIP"))
            if e.get("redacted"):
                r = e["redacted"]
                if r["path"] in names:
                    got = _member_sha(z, r["path"])
                    res["checks"].append(("ok", "Redacted copy matches its fingerprint") if got == r["sha256"]
                                         else ("fail", "Redacted copy was changed"))
                else:
                    res["checks"].append(("fail", "Redacted copy missing"))
                if not f.get("path"):
                    res["checks"].append(("info", "Original withheld for privacy; its fingerprint is listed"))
        else:
            res["checks"].append(("info", "No document (mileage, per diem or declared missing receipt)"))
        res["ok"] = not any(s == "fail" for s, _ in res["checks"])
        ok_all &= res["ok"]
        results.append(res)
    recomputed = ledger.seal([{"line_hash": r["line_hash"], "txn_date": r["date"], "vendor": r["vendor"],
                               "claim_cents": r["amount_cents"]} for r in results])
    seal_ok = recomputed == mf.get("seal")
    total = (money.to_cents(str(mf.get("total") or 0)) or 0) if v1 else int(mf.get("total_cents") or 0)
    total_ok = sum(r["amount_cents"] for r in results) == total
    pdf_ok = None
    pdf_path = (mf.get("packet_pdf") or {}).get("path")
    if pdf_path in names:
        pdf_ok = _member_sha(z, pdf_path) == mf["packet_pdf"]["sha256"]
    known = None
    c = c or db.conn()
    try:
        known = c.execute("SELECT pv.version, pv.submitted_at, pv.decision, p.title, p.id FROM project_versions pv "
                          "JOIN projects p ON p.id=pv.project_id WHERE pv.seal=?", (mf.get("seal"),)).fetchone()
    except Exception:
        pass
    ok = ok_all and seal_ok and total_ok and pdf_ok is not False
    return {"ok": ok, "seal": mf.get("seal"), "seal_ok": seal_ok, "recomputed_seal": recomputed,
            "total_cents": total, "total_ok": total_ok, "pdf_ok": pdf_ok,
            "project": mf.get("project") or mf.get("claim"), "generated_at": mf.get("generated_at"), "lines": results,
            "known_version": known, "format": mf.get("format"),
            "note": "A matching seal proves the packet is internally consistent. Compare it with the seal on the "
                    "approved project to prove nothing changed after approval."}
