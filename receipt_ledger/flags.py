"""Runtime feature flags (spec item 100) for the paths that can go wrong in ways a restart shouldn't be needed for.

    ai_reading      new files are read by Gemini. Off: reads wait in the queue (deferred, not failed) until it's on.
    ocr_fallback    read with the fallback model (ai_model_fallback), and RL_AI_FALLBACK_BASE_URL if the operator set
                    one, instead of the primary. The switch for a provider or model outage.
    inbound_email   forwarded email (the webhook) and IMAP import. Off: the webhook answers 503 so mail providers
                    retry later, and IMAP sync is skipped. Nothing is lost.
    auto_split      after reading, look for several receipts in one PDF.
    direct_uploads  hosted: browsers upload straight to object storage (off: through the app).

Where a value comes from, first match wins: the organization's own choice (only for flags marked `tenant`, from
Settings or PATCH /api/flags) → an operator's choice for everybody (`rl flags set NAME on|off --all`, kept in meta,
which in PostgreSQL only the schema owner can write) → RL_FLAG_<NAME>=on|off in the environment → the default.
Values are cached for a few seconds, so a switch takes effect everywhere within FLAG_TTL seconds."""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass

from . import db

FLAG_TTL = 5.0


@dataclass(frozen=True)
class Flag:
    default: bool
    tenant: bool
    label: str


FLAGS = {
    "ai_reading": Flag(True, False, "Read new files with Gemini"),
    "ocr_fallback": Flag(False, False, "Read with the fallback model"),
    "inbound_email": Flag(True, True, "Import receipts from email"),
    "auto_split": Flag(True, True, "Find several receipts in one PDF"),
    "direct_uploads": Flag(True, False, "Upload straight to storage (hosted)"),
}

_cache: dict = {}


class FlagError(ValueError):
    pass


def _check(name):
    if name not in FLAGS:
        raise FlagError(f"No flag called {name}. Flags: {', '.join(FLAGS)}")


def _env(name):
    v = (os.environ.get(f"RL_FLAG_{name.upper()}") or "").strip().lower()
    return {"on": True, "1": True, "true": True, "off": False, "0": False, "false": False}.get(v)


def _everyone(c) -> dict:
    hit = _cache.get("*")
    if hit and time.monotonic() - hit[0] < FLAG_TTL:
        return hit[1]
    r = c.execute("SELECT value FROM meta WHERE key='flags'").fetchone()
    val = json.loads(r["value"]) if r else {}
    _cache["*"] = (time.monotonic(), val)
    return val


def _org(c) -> dict:
    key = ("org", db.current_org.get())
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < FLAG_TTL:
        return hit[1]
    val = db.get_setting("flags", c) or {}
    _cache[key] = (time.monotonic(), val)
    return val


def resolve(name, c=None) -> tuple[bool, str]:
    """(value, where it came from: organization | everyone | environment | default)."""
    _check(name)
    c = c or db.conn()
    f = FLAGS[name]
    if f.tenant and name in _org(c):
        return bool(_org(c)[name]), "organization"
    if name in _everyone(c):
        return bool(_everyone(c)[name]), "everyone"
    env = _env(name)
    if env is not None:
        return env, "environment"
    return f.default, "default"


def on(name, c=None) -> bool:
    return resolve(name, c)[0]


def listing(c=None) -> list[dict]:
    c = c or db.conn()
    out = []
    for name, f in FLAGS.items():
        value, source = resolve(name, c)
        out.append({"name": name, "label": f.label, "value": value, "source": source, "default": f.default,
                    "tenant": f.tenant})
    return out


def set_for_org(name, value: bool | None, c=None):
    """The organization's own choice (None clears it). Only for tenant flags."""
    _check(name)
    if not FLAGS[name].tenant:
        raise FlagError(f"{name} can only be switched by the operator.")
    c = c or db.conn()
    cur = dict(db.get_setting("flags", c) or {})
    if value is None:
        cur.pop(name, None)
    else:
        cur[name] = bool(value)
    with db.tx(c):
        db.set_setting("flags", cur, c)
    _cache.clear()


def set_for_everyone(name, value: bool | None, c=None):
    """The operator's choice for every organization (None clears it)."""
    _check(name)
    c = c or db.conn()
    cur = dict(_everyone(c))
    if value is None:
        cur.pop(name, None)
    else:
        cur[name] = bool(value)
    try:
        with db.tx(c):
            c.execute("INSERT INTO meta(key,value) VALUES('flags',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (json.dumps(cur),))
    except Exception as e:
        if db.is_privilege_error(e):
            raise FlagError("Switching a flag for every organization needs the schema owner's database connection "
                            "(run the command in the migrate task).") from e
        raise
    _cache.clear()
