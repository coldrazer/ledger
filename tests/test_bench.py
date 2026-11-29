"""The benchmark harness (spec items 91-95): a synthetic golden set, field accuracy and calibration through the real
pipeline, the regression gate, correction telemetry with promotion of hard examples, latency and cost."""
import json

from receipt_ledger import bench, db, ledger
from tests.conftest import A, make_image


def test_golden_set_scores_and_gates(tmp_path, app_db):
    items = bench.make_set(tmp_path / "golden", n=30, seed=3)
    assert len(items) == 30 and (tmp_path / "golden" / "expected.json").exists()
    tags = {t for i in items for t in i["tags"]}
    assert {"thermal", "faded", "crumpled", "rotated", "handwritten_tip", "invoice", "bundle", "junk", "email"} <= tags
    rep = bench.run(tmp_path / "golden", reader="simulated", progress=None)
    assert rep["items"] == 30 and not rep["errors"]
    for f in bench.FIELDS:
        v = rep["fields"][f]
        assert v["n"] > 15 and 0 <= v["exact"] <= 1 and (v["ece"] is None or 0 <= v["ece"] <= 1)
    assert rep["junk_caught"] is not None and rep["bundles_split_right"] is not None
    assert rep["latency_ms_per_page"]["p50"] and rep["latency_ms_per_page"]["p95"] >= rep["latency_ms_per_page"]["p50"]
    assert rep["cost_per_100_receipts_usd"] > 0
    # the same set and reader give the same scores (a gate needs a stable baseline)
    again = bench.run(tmp_path / "golden", reader="simulated", progress=None)
    assert again["fields"] == rep["fields"] and again["high_conf_errors"] == rep["high_conf_errors"]
    assert bench.gate(rep, rep) == []
    better = json.loads(json.dumps(rep))
    better["fields"]["total_cents"]["exact"] = min(1.0, rep["fields"]["total_cents"]["exact"] + 0.05)
    assert any("Total exact-match fell" in f for f in bench.gate(rep, better))
    calmer = json.loads(json.dumps(rep))
    calmer["high_conf_errors_per_100"] = -1
    assert any("High-confidence errors rose" in f for f in bench.gate(rep, calmer))
    assert "exact" in bench.summary_text(rep)
    # the app's database is back where it was
    assert db.conn().execute("SELECT count(*) AS n FROM users").fetchone()["n"] == 1


def test_ece_and_percentiles():
    assert bench._ece([(0.95, True)] * 95 + [(0.95, False)] * 5) < 0.01          # well calibrated
    assert bench._ece([(0.99, False)] * 50 + [(0.99, True)] * 50) > 0.4           # confidently wrong half the time
    assert bench._pct([1, 2, 3, 4, 100], 0.5) == 3 and bench._pct([], 0.5) is None


def _read_and_fix(app_db, owner, name, ai_vals, human, tip=0):
    """A line Gemini read (ai_vals) that a person then corrected (human) and verified."""
    r = ledger.ingest(make_image(name), f"{name}.jpg", A)
    eid = r["entry_id"]
    with db.tx(app_db):
        app_db.insert("extractions", {"entry_id": eid, "file_sha": r["sha"], "model": "gemini-3.8-flash", "raw_json": "{}",
                                      "fields_json": json.dumps(ai_vals), "latency_ms": 1800, "tokens_in": 2000,
                                      "tokens_out": 150, "created_at": db.now()})
    ledger.update_entry(eid, human, A)
    ledger.verify_entry(eid, owner, A)
    return eid


def test_correction_telemetry_and_promotion(app_db, owner, project, tmp_path):
    _read_and_fix(app_db, owner, "swap", {"vendor": "Lardo", "date": "2026-04-11", "total": 23.4, "currency": "USD"},
                  {"vendor": "Lardo", "txn_date": "2026-11-04", "total": "23.40"})
    _read_and_fix(app_db, owner, "tip", {"vendor": "Radio Cab", "date": "2026-11-02", "total": 30.0, "currency": "USD"},
                  {"vendor": "Radio Cab", "txn_date": "2026-11-02", "total": "36.00", "tip": "6.00", "subtotal": "30.00"})
    _read_and_fix(app_db, owner, "fine", {"vendor": "Staples", "date": "2026-11-03", "total": 12.0, "currency": "USD"},
                  {"vendor": "Staples", "txn_date": "2026-11-03", "total": "12.00"})
    rep = bench.corrections(90)
    assert rep["verified_lines_read_by_ai"] == 3
    assert rep["fields"]["txn_date"]["patterns"] == {"day/month swapped": 1}
    assert rep["fields"]["total_cents"]["patterns"] == {"missed the tip": 1}
    assert rep["fields"]["vendor"]["corrected"] == 0 and rep["fields"]["total_cents"]["checked"] == 3
    assert len(rep["hard_examples"]) == 2 and "lardo" in rep["vendors"]
    anon = bench.corrections(90, anonymize=True)
    assert "lardo" not in anon["vendors"] and len(anon["vendors"]) == 2
    assert "day/month swapped" in bench.corrections_text(rep)
    n = bench.promote(rep, tmp_path / "real")
    items = json.loads((tmp_path / "real" / "expected.json").read_text())
    assert n == 2 and len(items) == 2 and all((tmp_path / "real" / i["file"]).exists() for i in items)
    assert {i["truth"]["total_cents"] for i in items} == {2340, 3600}
    assert bench.promote(rep, tmp_path / "real") == 0                            # promoting twice adds nothing
    live = bench.live_latency(31)
    # 2,000 tokens in and 150 out at $0.75 / $3.75 per million = $0.0020625 a reading, $0.20625 per 100
    assert live["readings"] == 3 and live["p50_ms_per_page"] == 1800 and live["unpriced_readings"] == 0
    assert live["cost_per_100_receipts_usd"] == 0.2063
