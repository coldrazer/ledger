"""AI work on top of the provider client (Gemini or Muse Ember via provider.py), run as background jobs:
reading receipts (with a box for every field), spotting several receipts in one file, embeddings for meaning
search, and redaction suggestions.

Every read keeps the raw answer in the extractions table, so a reading can be checked or replayed later,
and counts towards metering. Gemini reads use the daily page cap; Ember reads are braked by the governor."""
import hashlib
import json
import os
import time

from . import db, events, flags, jobs, ledger, metering, pages, provider, telemetry


def configured(c=None):
    return provider.configured(c)


# ---------------------------------------------------------------- reading
def queue_reads(ids, lane="fast", c=None) -> int:
    c = c or db.conn()
    n = 0
    for eid in ids:
        e = c.execute("SELECT id, file_sha, project_id, row_version FROM ledger_entries WHERE id=? AND deleted_at IS NULL",
                      (eid,)).fetchone()
        if not e or not e["file_sha"] or ledger.project_locked(c, e["project_id"]):
            continue
        ledger.set_ai_state(eid, "queued", None, c)
        jobs.enqueue("read", {"entry_id": eid}, entry_id=eid, project_id=e["project_id"], lane=lane,
                     idempotency_key=f"read:{eid}:{e['row_version']}:{int(time.time() // 5)}", c=c)
        n += 1
    return n


def entry_page_images(c, e, dpi=150) -> list[bytes]:
    out = []
    for p in c.execute("SELECT file_sha, page_no FROM entry_page_links WHERE entry_id=? ORDER BY ord", (e["id"],)):
        img = pages.jpeg(e["display_sha"] or p["file_sha"], p["page_no"] if not e["display_sha"] else 0, dpi, c)
        if img:
            out.append(img)
        if e["display_sha"]:
            break
    return out


def read(eid, job_id=None, c=None):
    """Read one line with the configured provider and apply what it found."""
    c = c or db.conn()
    e = c.execute("SELECT e.*, f.mime, f.text FROM ledger_entries e LEFT JOIN source_files f ON f.sha256=e.file_sha "
                  "WHERE e.id=?", (eid,)).fetchone()
    if not e or e["deleted_at"] or not e["file_sha"]:
        return None
    if ledger.project_locked(c, e["project_id"]):
        return None
    if not provider.configured(c):
        if not provider.offline_fallback_allowed(c):
            ledger.set_ai_state(eid, "none", None, c)
            return None
        use_ember = False
        offline_only = True
    else:
        offline_only = False
    if not flags.on("ai_reading", c):   # switched off (an outage): wait in the queue rather than fail
        ledger.set_ai_state(eid, "queued", "Reading is paused for now; it resumes on its own.", c)
        raise jobs.Defer("AI reading is switched off", seconds=300)
    if not offline_only:
        use_ember = provider.name(c) == "ember"
    else:
        use_ember = False
    if use_ember:
        from . import governor
        tripped, why = governor.tripped(c)
        if tripped:
            ledger.set_ai_state(eid, "queued", why, c)
            raise jobs.Defer(why, seconds=3600)
    else:
        cap = int(db.get_setting("ai_daily_page_cap", c) or 0)
        if cap and metering.pages_today(c) >= cap:
            ledger.set_ai_state(eid, "queued", "Daily page limit reached; reading resumes tomorrow.", c)
            raise jobs.Defer("Daily page cap reached", seconds=3600)
    ledger.set_ai_state(eid, "running", None, c)
    events.publish(db.current_org.get(), "entry", {"id": eid, "ai_state": "running"})
    if use_ember:
        model = db.get_setting("ai_model_ember", c) or "muse-ember-1.0"
        client = None
    else:
        from . import gemini
        fallback = flags.on("ocr_fallback", c) and provider.fallback_allowed()
        model = db.get_setting("ai_model_fallback" if fallback else "ai_model_read", c)
        client = gemini.Client(base=os.environ["RL_AI_FALLBACK_BASE_URL"], c=c) \
            if fallback and os.environ.get("RL_AI_FALLBACK_BASE_URL") else None
    if offline_only:
        model = "paddle-ocr (offline)"
        client = None
    tok = metering.current_project.set(e["project_id"] or 0)
    t0 = time.monotonic()
    try:
        imgs = entry_page_images(c, e)
        cats = ledger.categories(c)
        if offline_only:
            from . import paddle_fallback
            data, raw = paddle_fallback.read_receipt_paddle(imgs, e["text"], cats,
                                                             ledger.base_currency(c, e["project_id"]), c=c)
        else:
            try:
                data, raw = provider.read_receipt(imgs, e["text"], cats,
                                                  ledger.base_currency(c, e["project_id"]), model, client=client)
            except provider.AI_ERRORS as ex:
                if provider.offline_fallback_allowed(c):
                    from . import paddle_fallback
                    try:
                        data, raw = paddle_fallback.read_receipt_paddle(imgs, e["text"], cats,
                                                                         ledger.base_currency(c, e["project_id"]), c=c)
                        model = "paddle-ocr (offline)"
                    except Exception:
                        raise ex from None
                else:
                    raise
        usage = (raw or {}).get("usageMetadata") or {}
        with db.tx(c):
            xid = c.insert("extractions", {
                "entry_id": eid, "file_sha": e["file_sha"], "job_id": job_id, "model": model,
                "raw_json": json.dumps(raw)[:500000], "fields_json": json.dumps(data, default=str)[:100000],
                "latency_ms": int((time.monotonic() - t0) * 1000), "tokens_in": usage.get("promptTokenCount"),
                "tokens_out": (usage.get("candidatesTokenCount") or 0) + (usage.get("thoughtsTokenCount") or 0),
                "created_at": db.now()})
        out = ledger.apply_ai(eid, data, model, xid, c)
        events.publish(db.current_org.get(), "entry", {"id": eid, "ai_state": "done"})
        telemetry.READY_SECONDS.observe(telemetry._age(e["created_at"]))
        if (data.get("receipt_count") or 1) > 1 and (e["mime"] == "application/pdf") and db.get_setting("split_detect", c) \
                and flags.on("auto_split", c):
            jobs.enqueue("split_detect", {"entry_id": eid}, entry_id=eid, project_id=e["project_id"],
                         idempotency_key=f"split:{eid}", c=c)
        if db.get_setting("ai_auto_embed", c):
            jobs.enqueue("embed", {}, lane="bulk", idempotency_key=f"embed:{int(time.time() // 60)}", c=c)
        return {"entry_id": eid, "vendor": out and out["vendor"], "total_cents": out and out["total_cents"]}
    except jobs.Defer:
        raise
    except Exception as ex:
        ledger.set_ai_state(eid, "error", str(ex)[:400], c)
        events.publish(db.current_org.get(), "entry", {"id": eid, "ai_state": "error", "error": str(ex)[:200]})
        if isinstance(ex, provider.AI_ERRORS) and ("API key" in str(ex) or "API key" in str(ex)):
            raise jobs.Permanent(str(ex)) from ex
        raise
    finally:
        metering.current_project.reset(tok)


@jobs.register("read", lane="fast", max_attempts=4)
def _read_job(job):
    return read(job["payload"].get("entry_id") or job["entry_id"], job["id"])


@jobs.register("pages", lane="bulk", max_attempts=3)
def _pages_job(job):
    sha = job["payload"]["sha"]
    return {"pages": len(pages.describe(sha))}


# ---------------------------------------------------------------- embeddings & meaning search
def _doc(r, cats):
    meta = json.loads(r.get("ai_meta") or "{}") or {}
    bits = [r.get("txn_date") or "", cats.get(r.get("category_key"), r.get("category_key") or ""),
            f"{(r.get('total_cents') or 0) / 100:.2f}", r.get("purpose") or "", r.get("attendees") or "",
            r.get("note") or "", r.get("work_tag") or "", r.get("location") or "",
            " ".join(meta.get("items") or [])[:600], (r.get("text") or "")[:600]]
    return " · ".join(b for b in bits if b)


def embed_missing(limit=200, c=None):
    c = c or db.conn()
    ok, _why = provider.embeddings_available(c)
    if not ok or not provider.configured(c):
        return 0
    model = db.get_setting("ai_model_embed", c)
    dims = int(db.get_setting("ai_embed_dims", c) or 768)
    cats = {x["key"]: x["name"] for x in ledger.categories(c, True)}
    rs = c.execute("SELECT r.*, f.text, e.text_hash FROM ledger_entries r LEFT JOIN source_files f ON "
                   "f.sha256=r.file_sha LEFT JOIN embeddings e ON e.entry_id=r.id WHERE r.deleted_at IS NULL").fetchall()
    todo = []
    for r in rs:
        title = r.get("vendor") or "none"
        body = _doc(r, cats)
        text = f"title: {title} | text: {body}" if "embedding-001" not in model else f"{title}. {body}"
        h = hashlib.sha256((model + str(dims) + text).encode()).hexdigest()
        if r["text_hash"] != h:
            todo.append((r["id"], text, h))
    todo = todo[:limit]
    if not todo:
        return 0
    mod = provider.module(c)
    vecs = mod.Client(c=c).embed([t for _, t, _ in todo], model, dims, task="RETRIEVAL_DOCUMENT")
    from . import vectors
    with db.tx(c):
        for (eid, _, h), v in zip(todo, vecs):
            c.execute("INSERT INTO embeddings(entry_id,model,dims,text_hash,vec) VALUES(?,?,?,?,?) ON CONFLICT"
                      "(entry_id) DO UPDATE SET model=excluded.model,dims=excluded.dims,text_hash=excluded.text_hash,"
                      "vec=excluded.vec", (eid, model, len(v), h, mod.pack(v)))
            vectors.upsert(c, eid, model, len(v), v, mod.pack(v))
    return len(todo)


@jobs.register("embed", lane="bulk", max_attempts=3)
def _embed_job(job):
    return {"embedded": embed_missing(limit=300)}


def semantic_search(q, limit=20, project="all", c=None):
    c = c or db.conn()
    ok, _why = provider.embeddings_available(c)
    if not ok:
        return []
    embed_missing(limit=300, c=c)
    model = db.get_setting("ai_model_embed", c)
    dims = int(db.get_setting("ai_embed_dims", c) or 768)
    text = q if "embedding-001" in model else f"task: search result | query: {q}"
    qv = provider.module(c).Client(c=c).embed([text], model, dims, task="RETRIEVAL_QUERY")[0]
    from . import vectors
    # vectors.search returns (entry_id, score); the brute force fallback below builds (score, entry_id)
    scores = [(score, eid) for eid, score in vectors.search(c, list(qv), model, limit)]
    if not scores:
        for e in c.execute("SELECT e.entry_id, e.vec FROM embeddings e JOIN ledger_entries r ON r.id=e.entry_id "
                           "WHERE r.deleted_at IS NULL AND e.model=?", (model,)):
            v = provider.module(c).unpack(bytes(e["vec"]))
            if len(v) != len(qv):
                continue
            scores.append((sum(a * b for a, b in zip(qv, v)), e["entry_id"]))
        scores.sort(reverse=True)
    out = []
    for s, eid in scores[: limit * 3]:
        r = ledger.get_entry(eid, c)
        if project not in (None, "all") and str(r["project_id"] or "inbox") != str(project):
            continue
        out.append(r | {"score": round(s, 3)})
        if len(out) >= limit:
            break
    return out


def redactions_for(eid, page=0, c=None):
    c = c or db.conn()
    r = ledger.get_entry(eid, c)
    # page is the index into this line's own pages (as the viewer and the packet count them), not the file's
    pgs = [{"file_sha": r["display_sha"], "page": 0}] if r["display_sha"] else (
        r["pages"] or ([{"file_sha": r["file_sha"], "page": 0}] if r["file_sha"] else []))
    if not pgs:
        raise ledger.LedgerError("This line has no document.")
    i = max(0, min(len(pgs) - 1, int(page or 0)))
    img = pages.jpeg(pgs[i]["file_sha"], pgs[i]["page"], 150, c)
    if img is None:
        raise ledger.LedgerError("Only photos and PDFs can be redacted.")
    if provider.name(c) == "ember":
        boxes = provider.suggest_redactions(img, db.get_setting("ai_model_ember", c))
    else:
        boxes = provider.suggest_redactions(img, db.get_setting("ai_model_read", c))
    return [{"label": b["label"], "box": b["box"] + [i]} for b in boxes]


def check_key(key=None, c=None, provider_name=None, base_url=None, model=None):
    """Validate a key, list usable models and pick sensible defaults (provider-aware).

    provider_name/base_url/model override the stored settings for the pre-
    onboarding wizard (no DB row exists yet). Returns models plus a selected
    model for the green-light picker.
    """
    c = c or db.conn()
    prov = (provider_name or provider.name(c)).lower()
    import receipt_ledger.ember as _ember
    import receipt_ledger.gemini as _gemini
    mod = _ember if prov == "ember" else _gemini
    if prov == "ember":
        client = mod.Client(key=key, base=base_url, c=c, timeout=30)
    else:
        client = mod.Client(key=key, c=c, timeout=30)
    models = client.list_models()
    gen = [m["name"] for m in models if any("generatecontent" in x.lower() for x in m["methods"])]
    emb = [m["name"] for m in models if any("embedcontent" in x.lower() for x in m["methods"])]
    if prov == "ember":
        want = model or "muse-ember-1.0"
        read = mod.pick_model(models, want)
        return {"ok": True, "provider": "ember", "generate_models": gen, "embed_models": emb,
                "models": gen, "selected": read,
                "read": read, "pilot": read,
                "embed": mod.pick_model(models, db.get_setting("ai_model_embed", c), "embed"),
                "connected": True}
    return {"ok": True, "provider": "gemini", "generate_models": gen, "embed_models": emb,
            "models": gen, "selected": mod.pick_model(models, db.get_setting("ai_model_read", c)),
            "read": mod.pick_model(models, db.get_setting("ai_model_read", c)),
            "pilot": mod.pick_model(models, db.get_setting("ai_model_pilot", c)),
            "embed": mod.pick_model(models, db.get_setting("ai_model_embed", c), "embed"),
            "connected": True}


def status(c=None):
    c = c or db.conn()
    s = jobs.summary(c)
    q = sum(v.get("queued", 0) + v.get("running", 0) for v in s["lanes"].values())
    return {"queued": q, **s}
