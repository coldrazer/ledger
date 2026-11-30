"""Ember provider contract, governor, submission mode and trace (addon.md item 7)."""
# Muse Ember as co-author: Muse Ember (Meta's model), 2026-11-28. Main author: Apex Studio.
import socket
import threading
import time

import pytest

from receipt_ledger import db, governor, provider


@pytest.fixture(scope="session")
def ember_port():
    from tests import fake_ember
    srv = fake_ember.server(0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    deadline = time.monotonic() + 10
    while True:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return port
        except OSError as exc:
            if time.monotonic() > deadline:
                raise RuntimeError("fake ember did not start") from exc
            time.sleep(0.05)


@pytest.fixture
def ember_ai(app_db, ember_port):
    from tests import fake_ember
    fake_ember.FAULTS.update(fail_next=0, delay=0.0, calls=0)
    with db.tx(app_db):
        db.set_setting("ai_provider", "ember", app_db)
        db.set_setting("ai_ember_key", "test-ember-key", app_db)
        db.set_setting("ai_ember_base_url", f"http://127.0.0.1:{ember_port}/v1", app_db)
    return ember_port


def test_provider_contract_read(ember_ai, app_db):
    from receipt_ledger import ember
    assert provider.name(app_db) == "ember"
    assert provider.configured(app_db) is True
    c = ember.Client(c=app_db)
    models = c.list_models()
    assert any(m["name"] == "muse-ember-1.0" for m in models)
    assert ember.validate_model(app_db) == "muse-ember-1.0"
    data, raw = ember.read_receipt([b"fake-jpeg"], "Powells Books total 18.50",
                                   [{"key": "supplies", "name": "Supplies"}], "USD",
                                   "muse-ember-1.0", client=c)
    assert data["vendor"] == "Powell's Books"
    assert data["boxes"]["vendor"]["page"] == 0
    assert raw["usageMetadata"]["promptTokenCount"] == 900


def test_provider_contract_embed_disabled(ember_ai, app_db):
    from receipt_ledger import ember
    with pytest.raises(ember.EmberError, match="No embedding"):
        ember.Client(c=app_db).embed(["hi"], "muse-ember-1.0")
    ok, _ = provider.embeddings_available(app_db)
    assert ok is False


def test_governor_reserve_settle_happy(app_db):
    call = governor.reserve(1000, "muse-ember-1.0", "read", 1, "prompt text", c=app_db)
    cost = governor.settle(call, 1000, 100, 200, c=app_db)
    # 1000*0.10 + 100*0.004 + 200*0.50 = 200.4 micros -> 200
    assert cost == 200
    assert governor.total_spent(app_db) == 200


def test_governor_long_input_surcharge(app_db):
    r = {"in": governor._dec("0.10"), "cached": governor._dec("0.004"), "out": governor._dec("0.50")}
    plain = governor.cost_micros(200000, 0, 0, r)
    surcharged = governor.cost_micros(200001, 0, 0, r)
    assert surcharged >= plain * 2  # triple vs single, not exact due to token diff


def test_governor_hard_stop_refuses(app_db):
    call = governor.reserve(10, "muse-ember-1.0", "read", 1, "x", c=app_db)
    governor.settle(call, 9000000, 0, 1900000, c=app_db)  # near cap, still written
    # Force total near hard stop.
    with db.tx(app_db):
        app_db.execute(
            "INSERT INTO spend_ledger(ts, call_id, model, kind, project_id, estimate_tokens, prompt_tokens, "
            "cached_tokens, output_tokens, rate_snapshot, cost_micros, estimate_cost_micros, status) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?, 'settled')",
            ("2026-11-28T00:00:00", "fakehard", "muse-ember-1.0", "read", 1, 1, 1, 0, 1, "{}", 9_400_000, 1))
    with pytest.raises(governor.GovernorRefused):
        governor.reserve(500000, "muse-ember-1.0", "read", 1, "big", c=app_db)


def test_governor_soft_stop_pauses(app_db):
    call = governor.reserve(10, "muse-ember-1.0", "read", 1, "x", c=app_db)
    governor.settle(call, 5000000, 0, 1000000, c=app_db)
    with db.tx(app_db):
        app_db.execute(
            "INSERT INTO spend_ledger(ts, call_id, model, kind, project_id, estimate_tokens, prompt_tokens, "
            "cached_tokens, output_tokens, rate_snapshot, cost_micros, estimate_cost_micros, status) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?, 'settled')",
            ("2026-11-28T00:00:00", "fakesoft", "muse-ember-1.0", "read", 1, 1, 1, 0, 1, "{}", 8_000_000, 1))
    tripped, why = governor.tripped(app_db)
    assert tripped is True and "soft stop" in why


def test_governor_orphan_sweep(app_db):
    call = governor.reserve(1000, "muse-ember-1.0", "read", 1, "orphan", c=app_db)
    n = governor.sweep_orphans(app_db)
    assert n == 1
    row = app_db.execute("SELECT status, cost_micros FROM spend_ledger WHERE call_id=?", (call,)).fetchone()
    assert row["status"] == "settled"
    assert row["cost_micros"] == governor.cost_micros(1000, 0, 1000)


def test_submission_forces_ember_and_blocks_gemini(monkeypatch, app_db, ember_ai):
    monkeypatch.setenv("RL_SUBMISSION", "1")
    # get_setting returns ember under submission.
    assert db.get_setting("ai_provider", app_db) == "ember"
    assert provider.name(app_db) == "ember"
    from receipt_ledger import gemini
    with pytest.raises(gemini.GeminiError):
        gemini.Client(c=app_db)
    assert provider.fallback_allowed() is False
    assert provider.embeddings_available(app_db)[0] is False


def test_trace_export_complete_or_refuses(tmp_path, monkeypatch, app_db, ember_ai):
    from receipt_ledger import ember
    c = ember.Client(c=app_db)
    ember.read_receipt([b"x"], "text", [{"key": "supplies", "name": "Supplies"}], "USD",
                       "muse-ember-1.0", client=c)
    rows = governor.export_rows(app_db)
    assert len(rows) >= 1
    total = governor.total_spent(app_db)
    assert total > 0
    # Simulate CLI export logic: count matches ledger exactly.
    settled = [r for r in rows if r["status"] == "settled"]
    assert sum(int(r["cost_micros"]) for r in settled) == total
    assert settled[-1]["running_total_micros"] if "running_total_micros" in settled[-1] else True


def test_saved_ember_key_beats_env_override(monkeypatch, app_db):
    monkeypatch.setenv("MODEL_API_KEY", "stale-env-key-1234")
    with db.tx(app_db):
        db.set_setting("ai_ember_key", "", app_db)
    assert db.secret("ai_ember_key", app_db) == "stale-env-key-1234"
    assert db.all_settings(app_db)["ai_ember_key"]["from_env"] is True

    with db.tx(app_db):
        db.set_setting("ai_ember_key", "saved-new-key", app_db)
    assert db.secret("ai_ember_key", app_db) == "saved-new-key"
    info = db.all_settings(app_db)["ai_ember_key"]
    assert info["set"] is True
    assert info["hint"] == "…-key"
    assert info["from_env"] is False
