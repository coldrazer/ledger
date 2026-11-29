"""Receipt-reading benchmark, regression gate, correction telemetry and latency/cost report (spec items 91-95).

    rl bench make --out bench/golden [--n 150]      a synthetic golden set (repeatable; a stand-in until real
                                                     receipts are added — see bench/README.md)
    rl bench run --set bench/golden [--reader gemini|simulated] [--gate baseline.json] [--save-baseline b.json]
    rl corrections [--days 90] [--promote bench/real]

A golden set is a folder of files plus expected.json:
    [{"file": "r001.jpg", "tags": ["thermal", "faded"],
      "truth": {"is_receipt": true, "receipt_count": 1, "vendor": "Blue Star Donuts", "txn_date": "2026-11-04",
                "currency": "USD", "total_cents": 1475, "tax_cents": 0, "subtotal_cents": 1475, "tip_cents": 0}}, ...]
Bundles carry "receipt_count": n and "receipts": [{...per receipt..., "pages": [0]}]; junk carries "is_receipt": false.

Every item runs through the app's own pipeline — ingest, page rendering, the reader, apply_ai — in a throwaway
ledger, so the numbers describe what a person would actually see, not just the model."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import random
import shutil
import statistics
import sys
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path

FIELDS = ("total_cents", "tax_cents", "txn_date", "vendor", "currency")
CONF = {"total_cents": "total", "tax_cents": "tax", "txn_date": "date", "vendor": "vendor", "currency": "currency"}

# ================================================================ synthetic golden set
SHOPS = [  # name, category, typical items
    ("Blue Star Donuts", "meals", ["Raspberry Rosemary", "Blueberry Bourbon", "Coffee"]),
    ("Radio Cab", "travel", ["Fare", "Airport fee"]), ("Ace Hardware #4021", "supplies", ["Zip ties", "Duct tape", "Drill bit"]),
    ("Lardo", "meals", ["Pork meatball banh mi", "Fries", "Lemonade"]), ("Staples", "supplies", ["Copy paper", "Binder clips"]),
    ("Hotel Lucia", "lodging", ["Room", "Occupancy tax"]), ("Union Station Parking", "travel", ["Parking 4 hrs"]),
    ("Stumptown Coffee", "meals", ["Latte", "Cold brew", "Croissant"]), ("Home Depot #8834", "supplies", ["2x4 stud", "Screws"]),
    ("Alaska Airlines", "travel", ["Fare SFO-PDX", "Bag fee"]), ("FedEx Office", "supplies", ["Color prints", "Binding"]),
    ("Andina", "meals", ["Ceviche", "Lomo saltado", "Pisco sour"]),
]
FOREIGN = {"EUR": ("€", "Café de Flore", 0.10, "eu"), "GBP": ("£", "Pret A Manger", 0.20, "uk"),
           "JPY": ("¥", "Lawson", 0.10, "jp"), "CAD": ("CA$", "Tim Hortons", 0.13, "us")}
STYLES = ["thermal", "thermal", "thermal", "faded", "crumpled", "rotated", "handwritten_tip", "foreign", "foreign",
          "invoice", "bundle", "junk", "email", "clean", "clean"]


def _font(size, kind="sans"):
    from PIL import ImageFont
    names = {"mono": ["DejaVuSansMono.ttf", "LiberationMono-Regular.ttf", "Menlo.ttc", "Courier New.ttf", "cour.ttf"],
             "hand": ["DejaVuSerif-Italic.ttf", "LiberationSerif-Italic.ttf", "Georgia Italic.ttf", "Bradley Hand Bold.ttf"],
             "sans": ["DejaVuSans.ttf", "LiberationSans-Regular.ttf", "Arial.ttf", "Helvetica.ttc"]}[kind]
    for n in names:
        try:
            return ImageFont.truetype(n, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size)
    except TypeError:
        return ImageFont.load_default()


def _money(cents, cur):
    sym = FOREIGN.get(cur, ("$",))[0]
    if cur == "JPY":
        return f"{sym}{cents // 100:,}"
    s = f"{cents // 100:,}.{cents % 100:02d}"
    return f"{s.replace(',', ' ').replace('.', ',')} {sym}" if cur == "EUR" else f"{sym}{s}"


def _printed_date(d: date, style, rnd):
    if style == "eu":
        return d.strftime("%d.%m.%Y")
    if style == "uk":
        return d.strftime("%d/%m/%Y")
    if style == "jp":
        return d.strftime("%Y/%m/%d")
    return rnd.choice([d.strftime("%m/%d/%Y"), d.strftime("%Y-%m-%d"), d.strftime("%b %d, %Y").replace(" 0", " "),
                       d.strftime("%m/%d/%y")])


def _truth(rnd, style):
    day = date(2026, 9, 1) + timedelta(days=rnd.randint(0, 87))
    if style == "foreign":
        cur = rnd.choice(list(FOREIGN))
        sym, shop, rate, dstyle = FOREIGN[cur]
        items = [(n, rnd.randint(250, 2400) * (100 if cur == "JPY" else 1)) for n in ("Item A", "Item B")[: rnd.randint(1, 2)]]
        cat = "meals"
    else:
        cur, dstyle = "USD", "us"
        shop, cat, pool = rnd.choice(SHOPS)
        items = [(n, rnd.randint(150, 9000)) for n in rnd.sample(pool, rnd.randint(1, len(pool)))]
        rate = rnd.choice([0.0, 0.0, 0.0775, 0.0825, 0.1, 0.06])
    if cur == "JPY":
        items = [(n, (p // 100) * 100) for n, p in items]
    sub = sum(p for _, p in items)
    tax = 0 if rate == 0 else (int(round(sub * rate / 100.0)) * 100 if cur == "JPY" else int(round(sub * rate)))
    tip = int(round(sub * rnd.choice([0.15, 0.18, 0.2]))) if style == "handwritten_tip" else 0
    return {"is_receipt": True, "receipt_count": 1, "vendor": shop, "txn_date": day.isoformat(), "currency": cur,
            "subtotal_cents": sub, "tax_cents": tax, "tip_cents": tip, "total_cents": sub + tax + tip,
            "category": cat, "_items": items, "_date_style": dstyle, "_printed_date": _printed_date(day, dstyle, rnd)}


def _render(t, style, rnd):
    """A receipt as a phone photo or scan would show it."""
    from PIL import Image, ImageDraw, ImageFilter
    mono, big, hand = _font(22, "mono"), _font(30, "mono"), _font(30, "hand")
    w = 560
    lines = [("center", t["vendor"].upper(), big), ("center", rnd.choice(["123 SW Main St", "Portland OR 97204",
                                                                           "Terminal C", "Shop 4, Station Road"]), mono),
             ("left", f"Date: {t['_printed_date']}  {rnd.randint(7, 21):02d}:{rnd.randint(0, 59):02d}", mono), ("rule",)]
    for name, p in t["_items"]:
        lines.append(("pair", name, _money(p, t["currency"]), mono))
    lines += [("rule",), ("pair", "Subtotal", _money(t["subtotal_cents"], t["currency"]), mono)]
    if t["tax_cents"]:
        lines.append(("pair", "Tax" if t["currency"] != "EUR" else "TVA", _money(t["tax_cents"], t["currency"]), mono))
    if style == "handwritten_tip":
        lines += [("pair", "Tip", "", mono), ("pair", "TOTAL", "", big), ("hand", _money(t["tip_cents"], t["currency"]),
                                                                          _money(t["total_cents"], t["currency"]))]
    else:
        lines.append(("pair", "TOTAL", _money(t["total_cents"], t["currency"]), big))
    lines += [("left", f"VISA **** {rnd.randint(1000, 9999)}", mono), ("center", "THANK YOU", mono)]
    h = 60 + 42 * len(lines) + 60
    paper = (250, 249, 244) if style != "faded" else (247, 244, 236)
    ink = (25, 25, 25) if style != "faded" else (150, 146, 140)
    img = Image.new("RGB", (w, h), paper)
    d = ImageDraw.Draw(img)
    y, tip_y, total_y = 40, 0, 0
    for ln in lines:
        if ln[0] == "rule":
            d.line([(30, y + 18), (w - 30, y + 18)], fill=ink, width=2)
        elif ln[0] == "center":
            tw = d.textlength(ln[1], font=ln[2])
            d.text(((w - tw) / 2, y), ln[1], fill=ink, font=ln[2])
        elif ln[0] == "left":
            d.text((30, y), ln[1], fill=ink, font=ln[2])
        elif ln[0] == "pair":
            d.text((30, y), ln[1], fill=ink, font=ln[3])
            if ln[2]:
                tw = d.textlength(ln[2], font=ln[3])
                d.text((w - 30 - tw, y), ln[2], fill=ink, font=ln[3])
            if ln[1] == "Tip":
                tip_y = y
            if ln[1] == "TOTAL":
                total_y = y
        elif ln[0] == "hand":   # a tip and total written in by hand, slightly crooked, in blue ink
            for val, yy in ((ln[1], tip_y), (ln[2], total_y)):
                layer = Image.new("RGBA", (260, 50), (0, 0, 0, 0))
                ImageDraw.Draw(layer).text((5, 5), val, fill=(30, 50, 160, 255), font=hand)
                layer = layer.rotate(rnd.uniform(-6, 6), expand=True)
                img.paste(layer, (w - 250, yy - 8), layer)
            continue
        y += 42
    if style in ("crumpled", "faded"):
        noise = Image.effect_noise((w, h), 24).convert("RGB")
        img = Image.blend(img, noise, 0.10 if style == "crumpled" else 0.06)
    if style == "crumpled":
        img = img.rotate(rnd.uniform(-5, 5), expand=True, fillcolor=(90, 90, 85)).filter(ImageFilter.GaussianBlur(0.7))
        dx, dy = img.width * 0.04, img.height * 0.03
        img = img.transform(img.size, Image.Transform.QUAD,
                            (rnd.uniform(0, dx), rnd.uniform(0, dy), rnd.uniform(0, dx), img.height - rnd.uniform(0, dy),
                             img.width - rnd.uniform(0, dx), img.height - rnd.uniform(0, dy), img.width - rnd.uniform(0, dx),
                             rnd.uniform(0, dy)), fillcolor=(90, 90, 85))
    if style == "rotated":
        img = img.rotate(90, expand=True)
    return img


def _jpeg(img, q=82):
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=q)
    return buf.getvalue()


def _pdf_of_images(imgs):
    from fpdf import FPDF
    pdf = FPDF(unit="pt")
    for im in imgs:
        pdf.add_page(format=(im.width * 0.75, im.height * 0.75))
        pdf.image(im, 0, 0, im.width * 0.75, im.height * 0.75)
    return bytes(pdf.output())


def _invoice_pdf(t, rnd):
    """A two-page contractor invoice: line items run onto page two, where the totals are."""
    from fpdf import FPDF
    pdf = FPDF()
    pdf.set_auto_page_break(True, margin=20)
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 16)
    pdf.cell(0, 10, t["vendor"], new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", size=10)
    pdf.cell(0, 6, f"INVOICE #{rnd.randint(1000, 9999)}    Date: {t['_printed_date']}", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 6, "Bill to: Northwind Studio, Portland OR", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(6)
    for i in range(34):   # enough rows to spill onto page two
        name, p = t["_items"][i % len(t["_items"])]
        pdf.cell(140, 7, f"{i + 1:02d}  {name} - labour and materials" if i else f"{i + 1:02d}  {name}")
        pdf.cell(0, 7, _money(p if i < len(t["_items"]) else 0, t["currency"]) if i < len(t["_items"]) else "-",
                 align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)
    for label, v in (("Subtotal", t["subtotal_cents"]), ("Tax", t["tax_cents"]), ("TOTAL DUE", t["total_cents"])):
        pdf.set_font("Helvetica", "B" if label == "TOTAL DUE" else "", 11)
        pdf.cell(140, 8, label)
        pdf.cell(0, 8, _money(v, t["currency"]), align="R", new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def _email_html(t):
    rows = "".join(f"<tr><td>{n}</td><td align=right>{_money(p, t['currency'])}</td></tr>" for n, p in t["_items"])
    return (f"<html><body><h2>Your receipt from {t['vendor']}</h2><p>{t['_printed_date']}</p><table>{rows}"
            f"<tr><td>Subtotal</td><td align=right>{_money(t['subtotal_cents'], t['currency'])}</td></tr>"
            f"<tr><td>Tax</td><td align=right>{_money(t['tax_cents'], t['currency'])}</td></tr>"
            f"<tr><td><b>Total</b></td><td align=right><b>{_money(t['total_cents'], t['currency'])}</b></td></tr>"
            "</table><p>Paid with Visa ending 4417</p></body></html>").encode()


def _junk(rnd):
    from PIL import Image, ImageDraw
    if rnd.random() < 0.5:   # a meeting agenda, not a receipt
        img = Image.new("RGB", (900, 1100), (255, 255, 255))
        d = ImageDraw.Draw(img)
        f = _font(26)
        for i, line in enumerate(["Project kickoff — agenda", "1. Introductions", "2. Site survey plan",
                                  "3. Timeline and milestones", "4. Open questions", "Next meeting Thursday"]):
            d.text((60, 80 + i * 60), line, fill=(20, 20, 20), font=f)
        return img
    img = Image.new("RGB", (1000, 700))   # a photo of nothing in particular
    d = ImageDraw.Draw(img)
    for y in range(700):
        d.line([(0, y), (1000, y)], fill=(80 + y // 8, 120 + y // 10, 160 - y // 9))
    for _ in range(14):
        x, y = rnd.randint(0, 900), rnd.randint(0, 600)
        d.ellipse([x, y, x + rnd.randint(30, 160), y + rnd.randint(30, 160)], fill=(rnd.randint(0, 255),) * 3)
    return img


def make_set(out, n=150, seed=7):
    """Write a repeatable synthetic golden set: thermal paper, faded ink, crumpled photos, sideways photos,
    hand-written tips, foreign currencies, two-page invoices, bundled multi-receipt PDFs, email receipts and junk."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    rnd = random.Random(seed)
    items = []
    for i in range(n):
        style = STYLES[i % len(STYLES)]
        name = f"r{i + 1:03d}_{style}"
        if style == "junk":
            (out / f"{name}.jpg").write_bytes(_jpeg(_junk(rnd)))
            items.append({"file": f"{name}.jpg", "tags": ["junk"], "truth": {"is_receipt": False, "receipt_count": 0}})
            continue
        if style == "bundle":
            parts = [_truth(rnd, "thermal") for _ in range(rnd.randint(2, 4))]
            (out / f"{name}.pdf").write_bytes(_pdf_of_images([_render(t, "clean", rnd) for t in parts]))
            items.append({"file": f"{name}.pdf", "tags": ["bundle", "multipage"],
                          "truth": {"is_receipt": True, "receipt_count": len(parts),
                                    "receipts": [{**_public(t), "pages": [k]} for k, t in enumerate(parts)]}})
            continue
        t = _truth(rnd, style)
        if style == "invoice":
            (out / f"{name}.pdf").write_bytes(_invoice_pdf(t, rnd))
            fname, tags = f"{name}.pdf", ["invoice", "multipage"]
        elif style == "email":
            (out / f"{name}.html").write_bytes(_email_html(t))
            fname, tags = f"{name}.html", ["email"]
        else:
            img = _render(t, style, rnd)
            fname = f"{name}.{'png' if style == 'clean' and i % 2 else 'jpg'}"
            (out / fname).write_bytes(_jpeg(img) if fname.endswith(".jpg") else _png(img))
            tags = [style] + (["thermal"] if style in ("faded", "crumpled", "rotated") else [])
            if style == "foreign":
                tags.append(t["currency"].lower())
        items.append({"file": fname, "tags": tags, "truth": _public(t)})
    (out / "expected.json").write_text(json.dumps(items, indent=1))
    (out / "README.txt").write_text("Synthetic golden set made by `rl bench make` (seed %d). Add real receipts to a\n"
                                    "separate folder with the same expected.json format, or promote corrected lines with\n"
                                    "`rl corrections --promote <folder>`.\n" % seed)
    return items


def _png(img):
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _public(t):
    return {k: v for k, v in t.items() if not k.startswith("_")}


# ================================================================ the simulated reader (CI without a key)
SIM = {"truth": None, "rnd": None}
BASE_ERR = {"vendor": 0.03, "date": 0.04, "total": 0.02, "tax": 0.05, "currency": 0.01}
TAG_X = {"faded": 3.0, "crumpled": 3.0, "rotated": 2.0, "thermal": 1.3, "handwritten_tip": 1.0, "foreign": 2.5}


def _simulated_read(page_images, text, categories, home_currency, model, client=None):
    """Reads the item's ground truth back with realistic, repeatable mistakes and confidences: faded and crumpled
    paper fail more, hand-written tips are often missed, foreign decimal commas sometimes shift."""
    t, tags, rnd = SIM["truth"], SIM["tags"], SIM["rnd"]
    pages = max(1, len(page_images or []))
    usage = {"promptTokenCount": 1100 + 850 * pages, "candidatesTokenCount": 180}
    if not t.get("is_receipt", True):     # junk is recognised as junk nine times in ten
        return ({"is_receipt": rnd.random() < 0.1, "receipt_count": 0, "vendor": None, "date": None, "total": None,
                 "confidence": {"vendor": 0.3}}, {"usageMetadata": usage})
    if t.get("receipts"):                  # a bundle reads as its first receipt, and says how many it saw
        first = dict(t["receipts"][0])
        t = {**first, "receipt_count": t["receipt_count"]}
    mult = max([TAG_X.get(x, 1.0) for x in tags] + [1.0])
    data, conf = {}, {}

    def field(key, right, wrong):
        bad = rnd.random() < min(0.9, BASE_ERR[key] * mult * (12 if key == "total" and "handwritten_tip" in tags else 1))
        data[key] = wrong() if bad else right
        conf[key] = round(rnd.uniform(0.35, 0.93) if bad else min(0.995, rnd.uniform(0.86, 1.0)), 3)

    cur = t["currency"]
    unit = 1
    field("vendor", t["vendor"], lambda: t["vendor"].split()[0] + " " + rnd.choice(["Co", "Store", "Inc"]))
    field("date", t["txn_date"], lambda: (lambda d: f"{d[:4]}-{d[8:10]}-{d[5:7]}" if int(d[8:10]) <= 12 else
                                          f"{int(d[:4]) - 1}{d[4:]}")(t["txn_date"]))
    field("total", t["total_cents"] / 100 * unit,
          lambda: ((t["total_cents"] - t["tip_cents"]) / 100 if t["tip_cents"] else
                   (t["total_cents"] / 10000 if cur in ("EUR",) and rnd.random() < 0.5 else (t["total_cents"] + 100) / 100)))
    field("tax", t["tax_cents"] / 100, lambda: round(t["tax_cents"] / 100 + 0.01, 2))
    field("currency", cur, lambda: "USD" if cur != "USD" else "CAD")
    return ({"is_receipt": True, "receipt_count": t.get("receipt_count", 1), "vendor": data["vendor"], "date": data["date"],
             "currency": data["currency"], "total": data["total"], "subtotal": t["subtotal_cents"] / 100,
             "tax": data["tax"], "tip": t["tip_cents"] / 100 or None, "category": t.get("category"),
             "confidence": conf, "boxes": {}}, {"usageMetadata": usage})


def _simulated_find(page_images, model, client=None):
    t, rnd = SIM["truth"], SIM["rnd"]
    rec = t.get("receipts") or [{"pages": [i]} for i in range(len(page_images))]
    groups = [r["pages"] for r in rec]
    if rnd.random() < 0.1 and len(groups) > 1:   # sometimes two receipts are read as one
        groups = [groups[0] + groups[1]] + groups[2:]
    return [{"pages": g} for g in groups]


# ================================================================ running a set
def _same(field, got, want):
    from . import parsing
    if want is None:
        return None
    if field == "vendor":
        return bool(got) and parsing.normalize_vendor(got) == parsing.normalize_vendor(want)
    return got == want


def run(set_dir, reader="gemini", limit=None, threshold=0.9, model=None, progress=print):
    """Run every item through the app's pipeline in a throwaway ledger; returns the report."""
    from . import ai, db, gemini, ledger, pricing, splitter, storage
    set_dir = Path(set_dir)
    items = json.loads((set_dir / "expected.json").read_text())[: limit or None]
    tmp = Path(tempfile.mkdtemp(prefix="rl-bench-"))
    saved = {k: getattr(gemini, k) for k in ("read_receipt", "find_receipts", "configured")}
    old_state = (db.paths.root, db._state.get("url"))
    results = []
    try:
        storage.use(storage.LocalStorage())
        c = db.configure(tmp, url="")
        with db.tx(c):
            db.add_user("Benchmark", "owner", c=c)
            db.set_setting("split_detect", False, c)
            db.set_setting("ai_auto_embed", False, c)
            if model:
                db.set_setting("ai_model_read", model, c)
        ledger.seed_categories("business", c)
        if reader == "simulated":
            gemini.read_receipt, gemini.find_receipts = _simulated_read, _simulated_find
            gemini.configured = lambda c=None: True
        elif not gemini.configured(c):
            raise SystemExit("No Gemini key: set GEMINI_API_KEY (or use --reader simulated).")
        for n, item in enumerate(items, 1):
            data = (set_dir / item["file"]).read_bytes()
            t = item["truth"]
            # seeded by the item's name, not its bytes, so the simulated reader makes the same mistakes on every
            # machine even where fonts render the synthetic receipts slightly differently
            SIM.update(truth=t, tags=item.get("tags") or [], rnd=random.Random(f"sim:{item['file']}"))
            r = {"file": item["file"], "tags": item.get("tags") or [], "truth": t}
            t0 = time.monotonic()
            try:
                ing = ledger.ingest(data, item["file"], "bench", c=c)
                eid = ing["entry_id"]
                ai.read(eid, c=c)
                x = c.execute("SELECT * FROM extractions WHERE entry_id=? ORDER BY id DESC LIMIT 1", (eid,)).fetchone()
                got = json.loads(x["fields_json"]) if x else {}
                e = ledger.get_entry(eid, c)
                r["pages"] = max(1, len(e["pages"]))
                r["wall_ms"] = int((time.monotonic() - t0) * 1000)
                r["model_ms"] = x["latency_ms"] if x and reader != "simulated" else int(600 + 450 * r["pages"]
                                                                                         + SIM["rnd"].uniform(-150, 250))
                r["tokens_in"], r["tokens_out"] = (x or {}).get("tokens_in") or 0, (x or {}).get("tokens_out") or 0
                r["model"] = (x or {}).get("model")
                r["cost_micros"] = pricing.cost_micros(r["model"], r["tokens_in"], r["tokens_out"], c=c)
                r["is_receipt"] = got.get("is_receipt", True) is not False
                if t.get("receipt_count", 1) > 1:
                    sug = splitter.suggest(eid, c=c) if r["pages"] > 1 else {"groups": [[0]]}
                    r["receipt_count"] = len(sug.get("groups") or [])
                    r["groups_ok"] = sorted(map(tuple, sug.get("groups") or [])) == sorted(tuple(x["pages"]) for x in t["receipts"])
                elif t.get("is_receipt", True):
                    conf = got.get("confidence") or {}
                    r["fields"] = {f: {"got": e.get(f), "want": t.get(f), "ok": _same(f, e.get(f), t.get(f)),
                                       "conf": conf.get(CONF[f])} for f in FIELDS}
            except Exception as ex:  # noqa: BLE001 — a crash on one item is a result, not the end of the run
                r["error"] = f"{type(ex).__name__}: {ex}"
                r.setdefault("wall_ms", int((time.monotonic() - t0) * 1000))
            results.append(r)
            if progress and (n % 10 == 0 or n == len(items)):
                progress(f"  {n}/{len(items)}")
    finally:
        for k, v in saved.items():
            setattr(gemini, k, v)
        db.configure(old_state[0], url=old_state[1] or "")
        shutil.rmtree(tmp, ignore_errors=True)
    rep = score(results, threshold)
    rep.update(reader=reader, set=str(set_dir), items=len(results), threshold=threshold,
               model=model or "(app setting)", ran_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
    rep["results"] = results
    return rep


def _ece(pairs, bins=10):
    """Expected Calibration Error: how far stated confidence is from how often the field is actually right."""
    pairs = [(c, ok) for c, ok in pairs if c is not None]
    if not pairs:
        return None
    total, err = len(pairs), 0.0
    for b in range(bins):
        lo, hi = b / bins, (b + 1) / bins
        bucket = [(c, ok) for c, ok in pairs if (lo <= c < hi) or (b == bins - 1 and c == 1.0)]
        if bucket:
            err += len(bucket) / total * abs(sum(ok for _, ok in bucket) / len(bucket) - sum(c for c, _ in bucket) / len(bucket))
    return round(err, 4)


def _pct(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    k = (len(xs) - 1) * p
    lo, hi = math.floor(k), math.ceil(k)
    return round(xs[lo] + (xs[hi] - xs[lo]) * (k - lo), 1)


def score(results, threshold=0.9):
    rec = [r for r in results if r.get("fields")]
    out = {"fields": {}, "errors": [r["file"] for r in results if r.get("error")]}
    hi_conf_total = 0
    for f in FIELDS:
        rows = [r["fields"][f] for r in rec if r["fields"][f]["ok"] is not None]
        wrong = [x for x in rows if not x["ok"]]
        flagged = [x for x in rows if x["conf"] is not None and x["conf"] < threshold]
        hi = [x for x in wrong if x["conf"] is not None and x["conf"] >= threshold]
        hi_conf_total += len(hi)
        out["fields"][f] = {
            "n": len(rows), "exact": round(sum(x["ok"] for x in rows) / len(rows), 4) if rows else None,
            "ece": _ece([(x["conf"], x["ok"]) for x in rows]),
            "flag_precision": round(sum(not x["ok"] for x in flagged) / len(flagged), 4) if flagged else None,
            "flag_recall": round(sum(x in flagged for x in wrong) / len(wrong), 4) if wrong else None,
            "high_conf_errors": len(hi)}
    out["all_fields_right"] = round(sum(all(v["ok"] is not False for v in r["fields"].values()) for r in rec) / len(rec), 4) if rec else None
    out["high_conf_errors"] = hi_conf_total
    out["high_conf_errors_per_100"] = round(hi_conf_total * 100 / len(rec), 2) if rec else None
    junk = [r for r in results if r["truth"].get("is_receipt") is False]
    out["junk_caught"] = round(sum(not r.get("is_receipt", True) for r in junk) / len(junk), 4) if junk else None
    bundles = [r for r in results if r["truth"].get("receipt_count", 1) > 1]
    out["bundles_split_right"] = round(sum(bool(r.get("groups_ok")) for r in bundles) / len(bundles), 4) if bundles else None
    by_tag = {}
    for r in rec:
        for tag in r["tags"]:
            b = by_tag.setdefault(tag, [0, 0])
            b[0] += 1
            b[1] += bool(r["fields"]["total_cents"]["ok"])
    out["total_exact_by_tag"] = {k: round(v[1] / v[0], 3) for k, v in sorted(by_tag.items())}
    per_page = [r["model_ms"] / r["pages"] for r in results if r.get("model_ms")]
    out["latency_ms_per_page"] = {"p50": _pct(per_page, 0.5), "p95": _pct(per_page, 0.95)}
    walls = [r["wall_ms"] / max(1, r.get("pages", 1)) for r in results if r.get("wall_ms")]
    out["pipeline_ms_per_page"] = {"p50": _pct(walls, 0.5), "p95": _pct(walls, 0.95)}
    costs = [r["cost_micros"] for r in results if r.get("cost_micros") is not None]
    out["cost_per_100_receipts_usd"] = round(statistics.mean(costs) * 100 / 1e6, 4) if costs else None
    out["unpriced_models"] = sorted({r.get("model") or "?" for r in results if "cost_micros" in r
                                     and r["cost_micros"] is None})
    return out


def gate(report, baseline, tol=0.005, ece_tol=0.03):
    """Spec item 93: block if exact-match on totals drops, or high-confidence errors rise."""
    fails = []
    a, b = report["fields"]["total_cents"]["exact"], baseline["fields"]["total_cents"]["exact"]
    if a is not None and b is not None and a < b - tol:
        fails.append(f"Total exact-match fell from {b:.1%} to {a:.1%}")
    a, b = report.get("high_conf_errors_per_100"), baseline.get("high_conf_errors_per_100")
    if a is not None and b is not None and a > b + 1e-9:
        fails.append(f"High-confidence errors rose from {b} to {a} per 100 receipts")
    a, b = report["fields"]["total_cents"]["ece"], baseline["fields"]["total_cents"]["ece"]
    if a is not None and b is not None and a > b + ece_tol:
        fails.append(f"Calibration on totals got worse (ECE {b} → {a})")
    if len(report.get("errors") or []) > len(baseline.get("errors") or []):
        fails.append(f"{len(report['errors'])} items crashed (baseline {len(baseline.get('errors') or [])})")
    return fails


def summary_text(rep):
    f = rep["fields"]
    pct = lambda v: "—" if v is None else f"{v:.1%}"  # noqa: E731
    lines = [f"Receipt-reading benchmark · {rep['items']} items · reader {rep['reader']} · model {rep['model']}",
             f"{'field':<12}{'exact':>9}{'ECE':>8}{'flag prec':>11}{'flag recall':>13}{'hi-conf err':>13}"]
    for k in FIELDS:
        v = f[k]
        lines.append(f"{k:<12}{pct(v['exact']):>9}{(v['ece'] if v['ece'] is not None else '—'):>8}"
                     f"{pct(v['flag_precision']):>11}{pct(v['flag_recall']):>13}{v['high_conf_errors']:>13}")
    lines += [f"all fields right: {pct(rep['all_fields_right'])} · junk caught: {pct(rep['junk_caught'])} · "
              f"bundles split right: {pct(rep['bundles_split_right'])}",
              f"latency per page: p50 {rep['latency_ms_per_page']['p50']} ms, p95 {rep['latency_ms_per_page']['p95']} ms"
              f"{' (simulated model)' if rep['reader'] == 'simulated' else ''} · pipeline p50 "
              f"{rep['pipeline_ms_per_page']['p50']} ms · cost per 100 receipts: "
              f"{'—' if rep['cost_per_100_receipts_usd'] is None else '$%.2f' % rep['cost_per_100_receipts_usd']}"
              f"{' (no price for ' + ', '.join(rep['unpriced_models']) + ')' if rep.get('unpriced_models') else ''}",
              "totals right by tag: " + ", ".join(f"{k} {v:.0%}" for k, v in rep["total_exact_by_tag"].items())]
    if rep["errors"]:
        lines.append(f"crashed: {', '.join(rep['errors'][:8])}")
    return "\n".join(lines)


# ================================================================ live latency (spec item 95)
def live_latency(days=31, c=None):
    """Per-page reading latency (p50/p95) and cost per 100 receipts from the app's own recent readings."""
    from . import db, pricing
    c = c or db.conn()
    since = db.days_ago(days).isoformat()
    rows = c.execute("SELECT x.model, x.created_at, x.latency_ms, x.tokens_in, x.tokens_out, (SELECT count(*) FROM "
                     "entry_page_links l WHERE l.entry_id=x.entry_id) AS pages FROM extractions x WHERE x.created_at>=? "
                     "AND x.latency_ms IS NOT NULL", (since,)).fetchall()
    per = [r["latency_ms"] / max(1, r["pages"]) for r in rows]
    costs = [pricing.cost_micros(r["model"], r["tokens_in"], r["tokens_out"], day=(r["created_at"] or "")[:10] or None,
                                 c=c) for r in rows]
    priced = [x for x in costs if x is not None]
    return {"readings": len(rows), "p50_ms_per_page": _pct(per, 0.5), "p95_ms_per_page": _pct(per, 0.95),
            "cost_per_100_receipts_usd": round(statistics.mean(priced) * 100 / 1e6, 4) if priced else None,
            "unpriced_readings": len(costs) - len(priced)}


# ================================================================ correction telemetry (spec item 94)
def _date_pattern(ai, human):
    if not ai or not human:
        return "missing"
    if ai[:4] == human[:4] and ai[5:7] == human[8:10] and ai[8:10] == human[5:7]:
        return "day/month swapped"
    if ai[4:] == human[4:]:
        return "wrong year"
    return "other date"


def _total_pattern(ai, human, tip):
    if ai is None:
        return "missing"
    if tip and human - ai == tip:
        return "missed the tip"
    if ai and (ai * 100 == human or human * 100 == ai):
        return "decimal shifted"
    if abs(ai - human) <= max(2, human // 100):
        return "off by a little"
    return "other amount"


def corrections(days=90, c=None, anonymize=False):
    """Where people had to fix what the reader found: field-level diffs between each line's latest AI reading and
    its human-verified values, aggregated by field, pattern, vendor and file type (no notes, no purposes)."""
    from . import db, money, parsing
    c = c or db.conn()
    since = db.days_ago(days).isoformat()
    rows = c.execute(
        "SELECT e.id, e.vendor, e.txn_date, e.total_cents, e.tax_cents, e.tip_cents, e.currency, e.file_sha, "
        "f.mime, f.ingest_channel, x.fields_json, x.model FROM ledger_entries e "
        "JOIN extractions x ON x.id=(SELECT max(id) FROM extractions WHERE entry_id=e.id) "
        "LEFT JOIN source_files f ON f.sha256=e.file_sha "
        "WHERE e.verification_status='verified' AND e.deleted_at IS NULL AND x.created_at>=?", (since,)).fetchall()
    fields = {f: {"checked": 0, "corrected": 0, "patterns": {}} for f in FIELDS}
    vendors, kinds, hard = {}, {}, []
    for r in rows:
        try:
            got = json.loads(r["fields_json"] or "{}")
        except ValueError:
            continue
        ai = {"vendor": got.get("vendor"), "txn_date": got.get("date"), "currency": got.get("currency"),
              "total_cents": _cents(got.get("total"), money), "tax_cents": _cents(got.get("tax"), money)}
        fixed = []
        for f in FIELDS:
            human = r[f]
            if human in (None, "") or ai[f] in (None, ""):
                continue
            fields[f]["checked"] += 1
            same = parsing.normalize_vendor(ai[f]) == parsing.normalize_vendor(human) if f == "vendor" else ai[f] == human
            if same:
                continue
            fields[f]["corrected"] += 1
            pat = (_date_pattern(ai[f], human) if f == "txn_date" else
                   _total_pattern(ai[f], human, r["tip_cents"]) if f in ("total_cents", "tax_cents") else
                   "different name" if f == "vendor" else "different currency")
            fields[f]["patterns"][pat] = fields[f]["patterns"].get(pat, 0) + 1
            fixed.append(f)
        if fixed:
            v = parsing.normalize_vendor(r["vendor"]) or "(unknown)"
            v = hashlib.sha256(v.encode()).hexdigest()[:10] if anonymize else v
            vendors[v] = vendors.get(v, 0) + 1
            k = r["mime"] or "none"
            kinds[k] = kinds.get(k, 0) + 1
            hard.append({"entry_id": r["id"], "fields": fixed, "file_sha": r["file_sha"], "model": r["model"]})
    for f in fields.values():
        f["rate"] = round(f["corrected"] / f["checked"], 4) if f["checked"] else None
    hard.sort(key=lambda h: -len(h["fields"]))
    return {"days": days, "verified_lines_read_by_ai": len(rows), "fields": fields,
            "vendors": dict(sorted(vendors.items(), key=lambda kv: -kv[1])[:15]),
            "file_types": kinds, "hard_examples": hard[:50]}


def _cents(v, money):
    try:
        return money.to_cents(v) if v not in (None, "") else None
    except money.MoneyError:
        return None


def promote(report, dest, top=25, c=None):
    """Copy the hardest corrected receipts, with their human-verified values as ground truth, into a golden set."""
    from . import db, ledger, vault
    c = c or db.conn()
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    exp_path = dest / "expected.json"
    items = json.loads(exp_path.read_text()) if exp_path.exists() else []
    have = {i.get("sha256") for i in items}
    added = 0
    for h in report["hard_examples"][:top]:
        if not h["file_sha"] or h["file_sha"] in have:
            continue
        e = ledger.get_entry(h["entry_id"], c)
        ext = Path((e.get("file") or {}).get("name") or "x.bin").suffix or ".bin"
        name = f"promoted_{h['entry_id']}{ext}"
        (dest / name).write_bytes(vault.read(h["file_sha"], c))
        items.append({"file": name, "sha256": h["file_sha"], "tags": ["promoted"] + h["fields"], "truth": {
            "is_receipt": True, "receipt_count": 1, "vendor": e["vendor"], "txn_date": e["txn_date"],
            "currency": e["currency"], "total_cents": e["total_cents"], "tax_cents": e["tax_cents"],
            "subtotal_cents": e["subtotal_cents"], "tip_cents": e["tip_cents"]}})
        added += 1
    exp_path.write_text(json.dumps(items, indent=1))
    return added


def corrections_text(rep):
    lines = [f"Corrections over the last {rep['days']} days · {rep['verified_lines_read_by_ai']} verified lines read by AI"]
    for f, v in rep["fields"].items():
        if v["checked"]:
            pats = ", ".join(f"{k} {n}" for k, n in sorted(v["patterns"].items(), key=lambda kv: -kv[1]))
            lines.append(f"  {f:<12} {v['corrected']:>4}/{v['checked']:<5} fixed ({v['rate']:.1%})  {pats}")
    if rep["vendors"]:
        lines.append("  most-fixed vendors: " + ", ".join(f"{k} ({n})" for k, n in list(rep["vendors"].items())[:8]))
    if rep["file_types"]:
        lines.append("  by file type: " + ", ".join(f"{k} {n}" for k, n in rep["file_types"].items()))
    return "\n".join(lines)


# ================================================================ CLI
def main(argv=None):
    p = argparse.ArgumentParser(prog="rl bench", description="Receipt-reading benchmark and regression gate")
    sub = p.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("make", help="write the synthetic golden set")
    m.add_argument("--out", default="bench/golden")
    m.add_argument("--n", type=int, default=150)
    m.add_argument("--seed", type=int, default=7)
    r = sub.add_parser("run", help="score a golden set (and gate it against a baseline)")
    r.add_argument("--set", default="bench/golden")
    r.add_argument("--reader", choices=["gemini", "simulated"], default="gemini")
    r.add_argument("--model")
    r.add_argument("--limit", type=int)
    r.add_argument("--threshold", type=float, default=0.9)
    r.add_argument("--out", help="write the full report (JSON) here")
    r.add_argument("--gate", help="baseline report to compare against; exits 1 on a regression")
    r.add_argument("--save-baseline", help="write this run's scores as the new baseline")
    a = p.parse_args(argv)
    if a.cmd == "make":
        items = make_set(a.out, a.n, a.seed)
        print(f"Wrote {len(items)} items to {a.out}")
        return 0
    if not (Path(a.set) / "expected.json").exists():
        print(f"No golden set at {a.set}. Make one with: rl bench make --out {a.set}", file=sys.stderr)
        return 2
    rep = run(a.set, a.reader, a.limit, a.threshold, a.model)
    print(summary_text(rep))
    slim = {k: v for k, v in rep.items() if k != "results"}
    if a.out:
        Path(a.out).write_text(json.dumps(rep, indent=1, default=str))
    if a.save_baseline:
        Path(a.save_baseline).write_text(json.dumps(slim, indent=1))
        print(f"Saved baseline to {a.save_baseline}")
    if a.gate:
        fails = gate(rep, json.loads(Path(a.gate).read_text()))
        if fails:
            print("GATE FAILED:\n  " + "\n  ".join(fails), file=sys.stderr)
            return 1
        print("Gate passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
