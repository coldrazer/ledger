"""Every cost figure comes from a real price: Google's published price for the model on the day of the call, or the
organization's own. A model with neither is reported as unpriced, never as free."""
import pytest

from receipt_ledger import db, metering, pricing
from tests.conftest import H, onboard


def test_published_prices_by_model_and_date():
    assert pricing.published("gemini-3.8-flash", "2026-11-28") == (0.75, 3.75)
    assert pricing.published("gemini-3.8-flash", "2026-12-31") == (0.75, 3.75)
    assert pricing.published("gemini-3.8-flash", "2027-01-01") == (1.50, 7.50)    # the announced step-up
    assert pricing.published("models/Gemini-3.8-Flash-001", "2026-11-28") == (0.75, 3.75)
    assert pricing.published("gemini-3.8-flash-lite") is None                       # never priced as plain Flash
    assert pricing.published("gemini-embedding-2") == (0.20, 0.0)
    for key in ("ai_model_read", "ai_model_pilot", "ai_model_embed", "ai_model_fallback"):
        assert pricing.published(db.DEFAULTS[key]), f"default {key} has no published price"


def test_cost_is_exact_and_unknown_models_are_unpriced(app_db):
    # 1,000,000 tokens in at $0.75 and 100,000 out at $3.75 = $1.125 = 1,125,000 micro-dollars
    assert pricing.cost_micros("gemini-3.8-flash", 1_000_000, 100_000, day="2026-11-28") == 1_125_000
    assert pricing.cost_micros("gemini-3.8-flash", 1_000_000, 100_000, day="2027-02-01") == 2_250_000
    assert pricing.cost_micros("gemini-4-argon", 1000, 1000) is None
    with db.tx(app_db):
        db.set_setting("ai_prices", {"gemini-4-argon": {"in": 2.0, "out": 12.0}}, app_db)
    assert pricing.cost_micros("gemini-4-argon", 1_000_000, 0) == 2_000_000
    assert pricing.price("gemini-4-argon")["source"] == "yours"


def test_metering_never_counts_an_unpriced_call_as_free(app_db):
    usage = {"promptTokenCount": 2000, "candidatesTokenCount": 100, "thoughtsTokenCount": 50}
    metering.record("ai_read", "gemini-3.8-flash", usage, pages=1, c=app_db)
    metering.record("ai_read", "some-new-model", usage, pages=1, c=app_db)
    s = metering.summary()
    rows = {r["model"]: r for r in s["rows"]}
    # 2,000 in × $0.75 + 150 out (thinking counts as output) × $3.75 = 1,500 + 562.5 → 2,063 micro-dollars
    assert rows["gemini-3.8-flash"]["cost_micros"] == 2063
    assert rows["some-new-model"]["cost_micros"] is None and rows["some-new-model"]["unpriced_calls"] == 1
    assert s["unpriced_calls"] == 1 and s["partial"] is True
    assert s["per_page"]["cost_micros"] == 2063                  # from the priced reading only, not diluted
    listed = {p["model"]: p for p in s["prices"]}
    assert listed["some-new-model"]["price"] is None
    assert listed["gemini-3.8-flash"]["next"] == {"from": "2027-01-01", "in": 1.5, "out": 7.5}


def test_prices_api_validates_and_clears(client):
    onboard(client)
    bad = [{"gemini-x": {"in": -1, "out": 2}}, {"gemini-x": {"in": "free", "out": 2}}, {"gemini-x": {"in": 1}},
           {"no spaces please": {"in": 1, "out": 1}}, ["not", "a", "dict"]]
    for v in bad:
        assert client.patch("/api/settings", json={"ai_prices": v}, headers=H).status_code == 400, v
    r = client.patch("/api/settings", json={"ai_prices": {"Models/Gemini-4-Argon": {"in": "2.5", "out": 15}}},
                     headers=H)
    assert r.status_code == 200 and r.json()["ai_prices"] == {"gemini-4-argon": {"in": 2.5, "out": 15.0}}
    usage = client.get("/api/usage").json()
    assert any(p["model"] == "gemini-3.8-flash" and p["price"]["source"] == "published" for p in usage["prices"])
    r = client.patch("/api/settings", json={"ai_prices": {"gemini-4-argon": None}}, headers=H)
    assert r.json()["ai_prices"] == {}


@pytest.mark.parametrize("old_key", ["ai_price_in_per_mtok", "ai_price_out_per_mtok"])
def test_the_old_flat_price_settings_are_gone(old_key):
    assert old_key not in db.DEFAULTS     # one price pair for every model was the bug: embeddings aren't Flash


def test_embeddings_are_costed_even_though_gemini_reports_no_tokens(client, fake_port):
    from receipt_ledger import gemini
    onboard(client)
    client.patch("/api/settings", json={"ai_key": "test-key", "ai_base_url": f"http://127.0.0.1:{fake_port}"}, headers=H)
    gemini.Client().embed(["dinner with the Acme team " * 10], "gemini-embedding-2")   # 260 characters
    row = next(r for r in metering.summary()["rows"] if r["kind"] == "ai_embed")
    assert row["tokens_in"] == 65 and row["cost_micros"] == 13      # 65 tokens × $0.20 per million = 13 micro-dollars
