"""Metrics and traces (spec items 96-97): one correlation id from the upload request through the read job and the
Gemini call; organization and project on every span; Prometheus metrics for the SLOs and alerts."""
import json
import logging
import re

import pytest

from receipt_ledger import db, jobs, ledger, logs, projects, telemetry
from tests.conftest import A, H, make_image, onboard


@pytest.fixture()
def spans():
    sdk = pytest.importorskip("opentelemetry.sdk.trace")
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    exporter = InMemorySpanExporter()
    provider = sdk.TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    telemetry._state["tracer"] = provider.get_tracer("test")
    yield exporter
    telemetry._state["tracer"] = None


def metric(text, name, **labels):
    """The value of the first sample of `name` whose labels include `labels`, from Prometheus text; else None."""
    for line in text.splitlines():
        m = re.match(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})? (\S+)$", line)
        if not m or m.group(1) != name:
            continue
        have = dict(re.findall(r'(\w+)="((?:[^"\\]|\\.)*)"', m.group(2) or ""))
        if all(have.get(k) == str(v) for k, v in labels.items()):
            return float(m.group(3))
    return None


def test_one_correlation_id_from_upload_to_gemini(client, fake_port, spans):
    onboard(client)
    client.patch("/api/settings", json={"ai_key": "test-key", "ai_base_url": f"http://127.0.0.1:{fake_port}"}, headers=H)
    r = client.post("/api/uploads", files={"file": ("2026-11-05_powells_18.50.jpg", make_image("trace"), "image/jpeg")},
                    headers={**H, "X-Request-ID": "req-trace-42"})
    eid = r.json()[0]["entry_id"]
    assert r.headers["x-request-id"] == "req-trace-42"
    jobs.run_pending()
    by_name = {}
    for s in spans.get_finished_spans():
        by_name.setdefault(s.name, []).append(s)
    up = by_name["POST /api/uploads"][0]
    assert up.attributes["rl.correlation_id"] == "req-trace-42" and up.attributes["http.status_code"] == 200
    assert up.attributes["rl.org_id"] == 1
    job = by_name["job read"][0]
    assert job.attributes["rl.correlation_id"] == "req-trace-42"          # handed on through the queue
    assert job.attributes["rl.entry_id"] == eid and job.attributes["rl.org_id"] == 1
    call = next(s for s in by_name["gemini read"])
    assert call.parent.span_id == job.context.span_id                      # the Gemini call sits inside the job
    assert call.attributes["rl.correlation_id"] == "req-trace-42" and call.attributes["gen_ai.usage.input_tokens"] > 0
    assert call.attributes["rl.project_id"] == job.attributes["rl.project_id"]


def test_failed_stages_are_marked_on_their_span(client, fake_port, spans):
    from tests import fake_gemini
    onboard(client)
    client.patch("/api/settings", json={"ai_key": "test-key", "ai_base_url": f"http://127.0.0.1:{fake_port}"}, headers=H)
    fake_gemini.FAULTS.update(fail_next=50)
    try:
        client.post("/api/uploads", files={"file": ("x.jpg", make_image("fail-trace"), "image/jpeg")}, headers=H)
        jobs.run_pending()
    finally:
        fake_gemini.FAULTS.update(fail_next=0)
    failed = [s for s in spans.get_finished_spans() if s.name in ("gemini read", "job read")]
    assert failed and all(s.status.status_code.name == "ERROR" for s in failed)
    assert any(e.name == "exception" for s in failed for e in s.events)


def test_packet_build_span_carries_the_project(app_db, owner, project, spans):
    e = ledger.ingest(make_image("packet-trace"), "2026-11-03_shop_10.00.jpg", A)["entry_id"]
    ledger.verify_entry(e, owner, A)
    projects.submit_project(project["id"], owner, A)
    jobs.run_pending()
    s = next(s for s in spans.get_finished_spans() if s.name == "packet.build")
    assert s.attributes["rl.project_id"] == project["id"] and s.attributes["rl.version"] == 1
    assert next(x for x in spans.get_finished_spans() if x.name == "job packet").context.span_id == s.parent.span_id


def test_metrics_endpoint_and_what_it_counts(client, fake_port, monkeypatch):
    onboard(client)
    client.patch("/api/settings", json={"ai_key": "test-key", "ai_base_url": f"http://127.0.0.1:{fake_port}"}, headers=H)
    before = client.get("/metrics").text
    client.post("/api/uploads", files={"file": ("2026-11-05_m_1.00.jpg", make_image("metrics"), "image/jpeg")}, headers=H)
    client.get("/api/entries/999999")
    jobs.run_pending()
    text = client.get("/metrics").text
    up0 = metric(before, "rl_uploads_total", channel="upload", outcome="new") or 0
    assert metric(text, "rl_uploads_total", channel="upload", outcome="new") == up0 + 1
    assert metric(text, "rl_http_requests_total", method="GET", route="/api/entries/{eid}", status="404") >= 1
    assert metric(text, "rl_jobs_total", kind="read", outcome="done") >= 1
    assert metric(text, "rl_ai_requests_total", op="read", outcome="ok") >= 1
    assert metric(text, "rl_ai_spend_usd_total", org_id="1") > 0
    assert metric(text, "rl_upload_ready_seconds_count") >= 1
    for name in ("rl_queue_jobs", "rl_queue_lag_seconds", "rl_jobs_stuck", "rl_queue_paused"):
        assert f"# TYPE {name} gauge" in text
    assert not re.search(r'route="/api/entries/\d', text)                 # routes, never raw paths (cardinality)
    monkeypatch.setenv("RL_METRICS_TOKEN", "s3cret")
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer s3cret"}).status_code == 200


def test_metrics_are_closed_on_the_hosted_service_without_a_token(client, monkeypatch):
    from receipt_ledger import server
    monkeypatch.setattr(server, "HOSTED", True)
    monkeypatch.delenv("RL_METRICS_TOKEN", raising=False)
    assert client.get("/metrics").status_code == 404


def test_stuck_jobs_and_queue_lag_are_measured(app_db):
    @jobs.register("telemetry_probe")
    def _probe(job):
        return {}

    jobs.enqueue("telemetry_probe")
    j = jobs.enqueue("telemetry_probe")
    with db.tx(app_db):
        app_db.execute("UPDATE jobs SET run_after='2000-01-01T00:00:00+00:00' WHERE id<>?", (j,))
        app_db.execute("UPDATE jobs SET status='running', locked_at='2000-01-01T00:00:00+00:00' WHERE id=?", (j,))
    text = telemetry.render().decode()
    assert metric(text, "rl_jobs_stuck", lane="fast") == 1
    assert metric(text, "rl_queue_lag_seconds", lane="fast") > 3600 * 24 * 365


def test_json_logs_carry_trace_and_correlation_ids(spans):
    rec = logging.LogRecord("receipt_ledger", logging.INFO, __file__, 1, "card 4111 1111 1111 1111 seen", None, None)
    tok = db.correlation.set("req-log-1")
    try:
        with telemetry.span("unit"):
            logs.Scrub().filter(rec)
    finally:
        db.correlation.reset(tok)
    out = json.loads(logs.JsonFormat().format(rec))
    assert out["correlation_id"] == "req-log-1" and len(out["trace_id"]) == 32 and len(out["span_id"]) == 16
    assert "4111 1111 1111 1111" not in out["msg"]
