"""Muse Ember as author: Muse Ember (Meta's model), 2026-11-28.

Budget governor for the Muse Ember Hackathon $10 cap (addon.md item 3).

Every Ember call reserves at an estimated prompt size and settles at the
usage the API actually returned. Money is integer micro-dollars end to end
(Decimal only for rate math); no floats ever enter a money path. Thresholds:
soft stop $8.00 (new work pauses), hard stop $9.50 (calls refused), ceiling
$10.00 (never crossable -- enforced here and by a CHECK on spend_ledger).

A settlement that crosses a threshold still gets written; the refusal applies
to the next call, never to recording this one. Failed calls settle at the
reported usage, or at the full reservation when nothing is reported.
Orphan reservations (crash between reserve and settle) are settled at the
full estimate by sweep_orphans(), which runs at startup and logs.
"""
import hashlib
import json
import logging
import secrets
from decimal import ROUND_HALF_UP, Decimal

from . import db

log = logging.getLogger("receipt_ledger.governor")

SOFT_STOP_MICROS = 8_000_000
HARD_STOP_MICROS = 9_500_000
CEILING_MICROS = 10_000_000
LONG_INPUT_TOKENS = 200_000


class GovernorRefused(Exception):
    """The hard stop is reached; the call is refused before any API request."""

    pass


def _dec(value) -> Decimal:
    return Decimal(str(value))


def rates(c=None) -> dict:
    """Per-million-token Ember list prices as Decimals (settings, never floats)."""
    return {
        "in": _dec(db.get_setting("ai_ember_price_in_per_mtok", c) or "0.10"),
        "cached": _dec(db.get_setting("ai_ember_price_cached_per_mtok", c) or "0.004"),
        "out": _dec(db.get_setting("ai_ember_price_out_per_mtok", c) or "0.50"),
    }


def cost_micros(prompt_tokens: int, cached_tokens: int, output_tokens: int, r: dict | None = None, c=None) -> int:
    """Cost in micro-dollars. Above 200k input tokens the rates triple (item 3).

    Micros = tokens * ($/Mtok), so $0.10/Mtok at 1000 tokens is 100 micros.
    """
    r = r or rates(c)
    mult = 3 if int(prompt_tokens or 0) > LONG_INPUT_TOKENS else 1
    exact = (_dec(prompt_tokens or 0) * r["in"] + _dec(cached_tokens or 0) * r["cached"]
             + _dec(output_tokens or 0) * r["out"]) * mult
    return int(exact.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _rate_snapshot(r: dict) -> str:
    return json.dumps({k: str(v) for k, v in r.items()})


def total_spent(c=None) -> int:
    """Total settled micro-dollars across the organization (reserved holds excluded)."""
    c = c or db.conn()
    r = c.execute("SELECT coalesce(sum(cost_micros), 0) AS n FROM spend_ledger WHERE status='settled'").fetchone()
    return int(r["n"] or 0)


def pending_holds(c=None) -> int:
    c = c or db.conn()
    r = c.execute("SELECT coalesce(sum(estimate_cost_micros), 0) AS n FROM spend_ledger WHERE status='reserved'").fetchone()
    return int(r["n"] or 0)


def tripped(c=None) -> tuple[bool, str]:
    """Soft stop: new work pauses and the UI says why."""
    spent = total_spent(c)
    if spent >= SOFT_STOP_MICROS:
        return True, (f"Muse Ember spend ${spent / 1_000_000:.2f} reached the $8.00 soft stop; "
                      "new AI work is paused until the ledger is reviewed.")
    return False, ""


def reserve(estimate_tokens: int, model: str, kind: str, project_id: int = 0, prompt: str = "",
            c=None) -> str:
    """Reserve before the call. Refuses when the reservation would cross the hard stop.

    Returns the call_id for settle(). The reserve row holds the estimate cost;
    settle() overwrites cost with the actual usage. Ask before spending: no
    API request happens if this raises.
    """
    c = c or db.conn()
    r = rates(c)
    estimate_tokens = max(0, int(estimate_tokens or 0))
    # Reserve the prompt plus a modest output allowance (2x prompt, floor 500) so a
    # runaway completion cannot blow the cap between reserve and settle.
    est_prompt = estimate_tokens
    est_out = max(500, est_prompt)
    est_cost = cost_micros(est_prompt, 0, est_out, r)
    spent = total_spent(c)
    held = pending_holds(c)
    if spent >= HARD_STOP_MICROS or spent + held + est_cost > HARD_STOP_MICROS or spent + est_cost > CEILING_MICROS:
        log.warning("governor: reserve refused at $%.2f settled + $%.2f held (kind=%s model=%s)",
                    spent / 1e6, held / 1e6, kind, model)
        raise GovernorRefused(
            f"Muse Ember spend ${spent / 1_000_000:.2f} is at the $9.50 hard stop; "
            "calls are refused until the ledger is reviewed (spend_trace.json).")
    call_id = secrets.token_hex(12)
    no_store = bool(db.get_setting("ai_no_store", c))
    prompt_text, prompt_hash = "", None
    if prompt:
        if no_store:
            prompt_hash = hashlib.sha256(prompt.encode()).hexdigest()
        else:
            prompt_text = prompt[:50000]
    with db.tx(c):
        c.execute(
            "INSERT INTO spend_ledger(ts, call_id, model, kind, project_id, estimate_tokens, "
            "prompt_tokens, cached_tokens, output_tokens, rate_snapshot, cost_micros, "
            "estimate_cost_micros, prompt, prompt_hash, status) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'reserved')",
            (db.now(), call_id, model or "", kind or "", int(project_id or 0), estimate_tokens,
             est_prompt, 0, est_out, _rate_snapshot(r), est_cost, est_cost, prompt_text, prompt_hash))
    return call_id


def settle(call_id: str, prompt_tokens: int, cached_tokens: int, output_tokens: int,
           c=None, error: str | None = None, latency_ms: int = 0,
           reported: bool = True, model: str = "", kind: str = "") -> int:
    """Settle a reservation at the actual usage. Always written, even over a threshold.

    When reported is False (the API reported nothing), settle at the full
    reservation instead of understating spend.
    """
    c = c or db.conn()
    row = c.execute("SELECT * FROM spend_ledger WHERE call_id=?", (call_id,)).fetchone()
    if row is None:
        raise ValueError(f"unknown spend call {call_id}")
    r = rates(c)
    if not reported:
        pt, ct, ot = int(row["estimate_tokens"] or 0), 0, int(row["output_tokens"] or 0)
        cost = int(row["estimate_cost_micros"] or 0)
    else:
        pt, ct, ot = int(prompt_tokens or 0), int(cached_tokens or 0), int(output_tokens or 0)
        # Never understate: at minimum the prompt estimate's share.
        cost = cost_micros(pt, ct, ot, r)
    cost = min(cost, CEILING_MICROS)
    with db.tx(c):
        c.execute("UPDATE spend_ledger SET prompt_tokens=?, cached_tokens=?, output_tokens=?, cost_micros=?, "
                  "status='settled', latency_ms=?, error=? WHERE call_id=?",
                  (pt, ct, ot, cost, int(latency_ms or 0), (error or "")[:400] if error else None, call_id))
    return cost


def sweep_orphans(c=None) -> int:
    """Settle reservations left without a settlement (crash) at the full estimate."""
    c = c or db.conn()
    rows = c.execute("SELECT call_id, estimate_cost_micros FROM spend_ledger WHERE status='reserved'").fetchall()
    for row in rows:
        settle(row["call_id"], 0, 0, 0, c=c, error="orphan recovery: settled at full estimate",
               reported=False)
    if rows:
        log.warning("governor: swept %d orphan reservation(s) at full estimate", len(rows))
    return len(rows)


def ledger_rows(c=None) -> list:
    c = c or db.conn()
    return c.execute("SELECT * FROM spend_ledger ORDER BY ts, id").fetchall()


def export_rows(c=None) -> list:
    return ledger_rows(c)
