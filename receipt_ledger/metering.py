"""Usage, cost and speed of AI work (spec items 80 and 95), per organization, day, project, kind and model.
Cost comes from pricing.py: Google's published price for the model on the day of the call, or the organization's
own price for it. A call to a model nobody has priced is counted as unpriced, never as free. A daily page cap keeps
a runaway import from spending without limit: reads over the cap wait until the next day."""
import contextvars

from . import db

current_project: contextvars.ContextVar[int] = contextvars.ContextVar("rl_meter_project", default=0)


def record(kind, model, usage=None, ok=True, latency_ms=0, pages=0, project_id=None, c=None):
    c = c or db.conn()
    usage = usage or {}
    tin = int(usage.get("promptTokenCount") or 0)
    tout = int((usage.get("candidatesTokenCount") or 0) + (usage.get("thoughtsTokenCount") or 0))
    pid = int(project_id if project_id is not None else current_project.get() or 0)
    from . import pricing, telemetry
    cost = pricing.cost_micros(model, tin, tout, c=c)
    telemetry.AI_TOKENS.labels("in").inc(tin)
    telemetry.AI_TOKENS.labels("out").inc(tout)
    if cost is None:
        telemetry.AI_UNPRICED.labels(pricing.normalize(model) or "unknown").inc()
    else:
        telemetry.AI_SPEND.labels(str(db.current_org.get())).inc(cost / 1e6)
    with db.tx(c):
        c.execute("INSERT INTO metering(day,project_id,kind,model,calls,failures,pages,tokens_in,tokens_out,cost_micros,"
                  "latency_ms,unpriced_calls) VALUES(?,?,?,?,1,?,?,?,?,?,?,?) ON CONFLICT(org_id, day, project_id, kind, "
                  "model) DO UPDATE SET calls=metering.calls+1, failures=metering.failures+excluded.failures, "
                  "pages=metering.pages+excluded.pages, tokens_in=metering.tokens_in+excluded.tokens_in, "
                  "tokens_out=metering.tokens_out+excluded.tokens_out, cost_micros=metering.cost_micros+"
                  "excluded.cost_micros, latency_ms=metering.latency_ms+excluded.latency_ms, "
                  "unpriced_calls=metering.unpriced_calls+excluded.unpriced_calls",
                  (db.today(), pid, kind, model or "", 0 if ok else 1, int(pages or 0), tin, tout,
                   cost or 0, int(latency_ms or 0), 1 if cost is None else 0))


def pages_today(c=None) -> int:
    c = c or db.conn()
    r = c.execute("SELECT coalesce(sum(pages),0) AS n FROM metering WHERE day=? AND kind='ai_read'", (db.today(),)).fetchone()
    return int(r["n"] or 0)


def anomaly(c=None) -> dict:
    """Cost anomaly (#7): today vs 28-day median, plus governor soft-stop."""
    c = c or db.conn()
    rows = [int(r["n"] or 0) for r in c.execute(
        "SELECT day, coalesce(sum(cost_micros),0) AS n FROM metering WHERE day >= ? GROUP BY day ORDER BY day",
        (db.days_ago(28).isoformat(),)).fetchall()]
    today = rows[-1] if rows else 0
    hist = sorted(rows[:-1]) if len(rows) > 1 else []
    median = hist[len(hist) // 2] if hist else 0
    from . import governor
    tripped, why = governor.tripped(c)
    anomaly_flag = bool(median and today > 5 * median) or tripped
    reason = why or (f"Today ${today / 1e6:.2f} vs median ${median / 1e6:.4f}" if median else None)
    return {"anomaly": anomaly_flag, "today_micros": today, "median_micros": median, "reason": reason,
            "ember_tripped": tripped}


def summary(days=31, c=None) -> dict:
    """Totals for Settings: this month by kind and model, by project, and the cost and speed per page."""
    c = c or db.conn()
    since = db.days_ago(days).isoformat()
    rows = c.execute("SELECT kind, model, sum(calls) AS calls, sum(failures) AS failures, sum(pages) AS pages, "
                     "sum(tokens_in) AS tokens_in, sum(tokens_out) AS tokens_out, sum(cost_micros) AS cost_micros, "
                     "sum(latency_ms) AS latency_ms, sum(unpriced_calls) AS unpriced_calls FROM metering WHERE day>=? "
                     "GROUP BY kind, model ORDER BY kind, model", (since,)).fetchall()
    for r in rows:   # a row whose every call was unpriced has no cost, not a cost of $0
        if r["unpriced_calls"] and r["unpriced_calls"] >= r["calls"]:
            r["cost_micros"] = None
    by_project = c.execute("SELECT m.project_id, p.title, sum(m.pages) AS pages, sum(m.cost_micros) AS cost_micros, "
                           "sum(m.calls) AS calls FROM metering m LEFT JOIN projects p ON p.id=m.project_id WHERE "
                           "m.day>=? GROUP BY m.project_id, p.title ORDER BY cost_micros DESC", (since,)).fetchall()
    from . import pricing
    reads = [r for r in rows if r["kind"] == "ai_read"]
    priced = [r for r in reads if not r["unpriced_calls"]]       # cost per page only from fully priced readings
    pages = sum(r["pages"] or 0 for r in reads)
    ppages = sum(r["pages"] or 0 for r in priced)
    cost = sum(r["cost_micros"] or 0 for r in priced)
    pcalls = sum(r["calls"] or 0 for r in priced)
    lat = sum(r["latency_ms"] or 0 for r in reads)
    unpriced = sum(r["unpriced_calls"] or 0 for r in rows)
    models = {r["model"] for r in rows if r["model"]} | {db.get_setting(k, c) for k in
                                                        ("ai_model_read", "ai_model_fallback", "ai_model_pilot",
                                                         "ai_model_embed")} - {None, ""}
    return {
        "since": since, "rows": rows, "by_project": by_project,
        "per_page": {"cost_micros": round(cost / ppages) if ppages else None,
                     "latency_ms": round(lat / pages) if pages else None},
        "per_100_receipts_micros": round(cost / pcalls * 100) if pcalls else None,
        "unpriced_calls": unpriced, "partial": bool(unpriced),
        "prices": sorted((pricing.describe(m, c) for m in models), key=lambda p: p["model"]),
        "pages_today": pages_today(c), "daily_page_cap": int(db.get_setting("ai_daily_page_cap", c) or 0),
    }
