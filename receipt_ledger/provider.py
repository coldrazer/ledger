"""Muse Ember as author: Muse Ember (Meta's model), 2026-11-28.

Provider resolution for the app's AI. ai.py, agent.py and server.py resolve
the provider through here instead of importing gemini directly, so the product
build (Gemini) and the hackathon submission (Muse Ember) share one switch.

Settings: ai_provider = gemini (default) or ember. RL_SUBMISSION=1 forces
Ember, refuses AI work when the stored provider says otherwise, blocks Gemini
construction, disables the RL_AI_FALLBACK_BASE_URL fallback, and disables
embeddings / AI control on paths the Meta API does not support (never falls
back to Gemini).
"""
import logging
import os

from . import db

log = logging.getLogger("receipt_ledger.provider")


def submission() -> bool:
    return os.environ.get("RL_SUBMISSION") == "1"


def name(c=None) -> str:
    if submission():
        return "ember"
    return str(db.get_setting("ai_provider", c) or "gemini").lower()


def module(c=None):
    if name(c) == "ember":
        from . import ember
        return ember
    from . import gemini
    return gemini


def client(c=None, **kw):
    return module(c).Client(c=c, **kw)


def configured(c=None) -> bool:
    return module(c).configured(c)


def read_receipt(*a, **kw):
    return module().read_receipt(*a, **kw)


def find_receipts(*a, **kw):
    return module().find_receipts(*a, **kw)


def suggest_redactions(*a, **kw):
    return module().suggest_redactions(*a, **kw)


def pick_model(models, want, purpose="generate"):
    return module().pick_model(models, want, purpose)


def receipt_schema(category_keys):
    from . import gemini
    return gemini.receipt_schema(category_keys)


# Re-exported so callers have one error to catch.
from .ember import EmberError  # noqa: E402
from .gemini import GeminiError  # noqa: E402

AI_ERRORS = (EmberError, GeminiError)


def fallback_allowed() -> bool:
    """The RL_AI_FALLBACK_BASE_URL fallback is a rule breach in submission mode."""
    return not submission()


def offline_fallback_allowed(c=None) -> bool:
    """PaddleOCR offline fallback is only for the offline app, never submission mode."""
    if submission():
        return False
    try:
        if not bool(db.get_setting("ocr_offline_fallback", c)):
            return False
    except Exception:
        pass
    from . import paddle_fallback
    return paddle_fallback.available()


def configured_or_offline(c=None) -> bool:
    if configured(c):
        return True
    return offline_fallback_allowed(c)


def embeddings_available(c=None) -> tuple[bool, str]:
    """(available, reason). The Meta catalog has no embedding model."""
    if submission():
        return False, "Search by meaning is off in submission mode: the Meta Model API offers no embedding model."
    if name(c) == "ember":
        return False, "Search by meaning is off: the Meta Model API offers no embedding model."
    return True, ""


def control_available(c=None) -> tuple[bool, str]:
    """(available, reason). Ember supports tool calling via Chat Completions."""
    if name(c) == "ember":
        return True, ""
    return True, ""


def submission_config_warning(c=None) -> str:
    """If RL_SUBMISSION is set but the stored provider says otherwise, say why."""
    if not submission():
        return ""
    stored = db.get_setting("ai_provider", c) if c is not None else None
    # get_setting returns ember in submission, so check the raw row.
    if c is not None:
        r = c.execute("SELECT value FROM settings WHERE key='ai_provider'").fetchone()
        stored = r["value"] if r else None
        import json
        stored = json.loads(stored) if stored else None
    if stored and stored != "ember":
        log.warning("RL_SUBMISSION=1 but ai_provider is %r — forcing Ember; set ai_provider=ember.", stored)
        return (f"RL_SUBMISSION=1 requires ai_provider=ember (found {stored!r}); "
                "Ember is being used anyway. Set ai_provider=ember in Settings.")
    return ""


def assert_gemini_allowed():
    if submission():
        raise GeminiError("Gemini is disabled in submission mode (RL_SUBMISSION=1); Muse Ember is forced.")
