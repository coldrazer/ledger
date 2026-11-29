"""What each Gemini call cost, so the cost figures prove something (spec items 80 and 95).

Google's published standard (paid tier) prices per million tokens, by model and by the date each price applies
from, as checked on CHECKED. A call is costed at the price in force on its day, so the step-up Google has announced
for 1 January 2027 lands on its own. Output includes thinking tokens (metering counts them as output).

Embedding answers report no token counts, so those calls are costed on an estimate of four characters a token.

An organization can set its own price for a model (Settings → AI: a negotiated rate, or a model not listed here).
A model with neither is *unpriced*: its calls are counted, never costed as $0, and Settings and the metrics say so
until a price is set. Nothing here falls back to zero."""
from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal

from . import db

CHECKED = "2026-11-28"
SOURCE = "https://ai.google.dev/gemini-api/docs/pricing"

# model → [(applies from: ISO date, or None = since launch), USD per 1M input tokens, USD per 1M output tokens)]
PUBLISHED: dict[str, list[tuple[str | None, float, float]]] = {
    "gemini-3.8-flash": [(None, 0.75, 3.75), ("2027-01-01", 1.50, 7.50)],   # introductory rate until 2026-12-31
    "gemini-3.7-flash": [(None, 0.75, 3.75), ("2027-01-01", 1.50, 7.50)],
    "gemini-3.6-flash": [(None, 0.75, 3.75), ("2027-01-01", 1.50, 7.50)],
    "gemini-3.5-flash": [(None, 1.50, 9.00)],
    "gemini-3.1-flash-lite": [(None, 0.25, 1.50)],
    "gemini-3-flash-preview": [(None, 0.50, 3.00)],
    "gemini-embedding-2": [(None, 0.20, 0.00)],                               # text input; embeddings have no output
    "muse-ember-1.0": [(None, 0.10, 0.50)],                                    # Meta Model API list (addon.md item 3)
}


def normalize(model: str | None) -> str:
    m = (model or "").strip().lower()
    return m[7:] if m.startswith("models/") else m


def _published_rows(model):
    m = normalize(model)
    # exact names only (plus a version or -latest suffix): "gemini-3.8-flash-lite" must never be priced as Flash
    return PUBLISHED.get(m) or PUBLISHED.get(re.sub(r"-(\d{3}|latest)$", "", m))


def published(model, day: str | None = None) -> tuple[float, float] | None:
    rows = _published_rows(model)
    if not rows:
        return None
    day = day or db.today()
    best = None
    for start, pin, pout in rows:
        if start is None or day >= start:
            best = (pin, pout)
    return best


def overrides(c=None) -> dict:
    return {normalize(k): v for k, v in (db.get_setting("ai_prices", c) or {}).items()
            if isinstance(v, dict) and v.get("in") is not None and v.get("out") is not None}


def price(model, day: str | None = None, c=None) -> dict | None:
    """{"in", "out", "source": "yours" | "published"} in USD per 1M tokens, or None when the model is unpriced."""
    mine = overrides(c).get(normalize(model))
    if mine:
        return {"in": float(mine["in"]), "out": float(mine["out"]), "source": "yours"}
    p = published(model, day)
    return {"in": p[0], "out": p[1], "source": "published"} if p else None


def cost_micros(model, tokens_in: int, tokens_out: int, day: str | None = None, c=None) -> int | None:
    """Micro-dollars ($/Mtok × tokens, half-up like every other amount in the app), or None when nobody has said
    what the model costs."""
    p = price(model, day, c)
    if p is None:
        return None
    exact = Decimal(int(tokens_in or 0)) * Decimal(str(p["in"])) + Decimal(int(tokens_out or 0)) * Decimal(str(p["out"]))
    return int(exact.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def describe(model, c=None) -> dict:
    """For Settings: today's price, where it comes from, and the next published change if one is scheduled."""
    today = db.today()
    p = price(model, today, c)
    out = {"model": normalize(model), "price": p, "checked": CHECKED, "source_url": SOURCE}
    rows = _published_rows(model) or []
    nxt = next(((s, i, o) for s, i, o in rows if s and s > today), None)
    if nxt and (not p or p["source"] == "published"):
        out["next"] = {"from": nxt[0], "in": nxt[1], "out": nxt[2]}
    return out


def validate(value) -> dict:
    """An organization's own prices: {model: {"in": usd, "out": usd} | None}; None or {} removes one."""
    if not isinstance(value, dict):
        raise ValueError("Prices must be a list of models with an input and an output price.")
    clean = {}
    for model, v in value.items():
        m = normalize(model)
        if not m or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,80}", m):
            raise ValueError(f"“{model}” isn't a model name.")
        if v in (None, {}):
            continue
        try:
            pin, pout = float(v["in"]), float(v["out"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{m}: give both an input and an output price, in dollars per million tokens.") from exc
        if not (0 <= pin <= 1000 and 0 <= pout <= 1000):
            raise ValueError(f"{m}: prices are dollars per million tokens, between 0 and 1,000.")
        clean[m] = {"in": pin, "out": pout}
    return clean
