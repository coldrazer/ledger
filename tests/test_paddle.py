"""PaddleOCR offline fallback: separate, OCR-only, never in submission mode."""
# Muse Ember as co-author: Muse Ember (Meta's model), 2026-11-28. Main author: Apex Studio.
import sys
import types

import pytest

from receipt_ledger import ai, db, ledger, paddle_fallback, provider


def test_available_false_without_install():
    assert paddle_fallback.available() is False


def test_text_only_fallback_parses(monkeypatch, app_db):
    monkeys = types.ModuleType("paddleocr")
    monkeys.PaddleOCR = object
    monkeypatch.setitem(sys.modules, "paddleocr", monkeys)
    monkeypatch.setattr(paddle_fallback, "available", lambda: True)
    cats = ledger.categories(app_db)
    data, raw = paddle_fallback.read_receipt_paddle([], "Acme Books\nDate 11/05/2026\nGrand Total $18.50", cats, "USD", c=app_db)
    assert data["vendor"] == "Acme Books"
    assert data["total"] == 18.5
    assert raw["ocr"] == "paddle-ocr (offline)"


def test_ai_read_falls_back_when_api_fails(monkeypatch, app_db, project):
    from tests.conftest import make_image
    img = make_image("POWELLS")
    r = ledger.ingest(img, "powells.jpg", "test", mime="image/jpeg", project_id=project["id"], c=app_db)
    eid = r["entry_id"]
    with db.tx(app_db):
        db.set_setting("ai_provider", "ember", app_db)
        db.set_setting("ai_ember_key", "bad-key", app_db)
        db.set_setting("ocr_offline_fallback", True, app_db)

    class Boom:
        def __init__(self, *a, **k):
            raise provider.EmberError("Ember 402: billing")

    monkeys = types.ModuleType("paddleocr")
    monkeys.PaddleOCR = object
    monkeypatch.setitem(sys.modules, "paddleocr", monkeys)
    monkeypatch.setattr(paddle_fallback, "available", lambda: True)
    monkeypatch.setattr(paddle_fallback, "_ocr_lines",
                        lambda imgs: [(0, "Acme Books", 0.9, 0.1, 0.1, 0.5, 0.1),
                                      (0, "Grand Total $18.50", 0.9, 0.1, 0.5, 0.5, 0.1)])
    monkeypatch.setattr(provider, "offline_fallback_allowed", lambda c=None: True)
    # Force provider read to fail by patching module's read_receipt.

    def failing(*a, **k):
        raise provider.EmberError("Ember 402: billing")

    monkeypatch.setattr(provider, "read_receipt", failing)
    out = ai.read(eid, c=app_db)
    assert out is not None
    e = ledger.get_entry(eid, app_db)
    assert e["ai_state"] == "done"
    assert e["ai_model"] == "paddle-ocr (offline)"


def test_submission_disables_fallback(monkeypatch, app_db):
    monkeypatch.setenv("RL_SUBMISSION", "1")
    assert provider.offline_fallback_allowed(app_db) is False
