"""Metrics and traces (spec items 96-97).

Metrics: Prometheus text at /metrics. Request rate, errors and latency by route; jobs by kind and outcome; Gemini
calls, latency, tokens and spend (spend by organization, so one customer's runaway bill raises an alert); time from
upload to a read line; packet builds; and, read at scrape time, queue depth, queue lag, stuck jobs and the dead-letter
list. Organization ids are the only tenant detail in any metric.

Traces: OpenTelemetry spans for each request, each job, each Gemini call and each packet build, all carrying the
same `rl.correlation_id` (the request id, handed on to the jobs it queues) plus `rl.org_id` and `rl.project_id`, so a
slow upload or a failed packet can be followed stage by stage. Spans are exported only when
OTEL_EXPORTER_OTLP_ENDPOINT is set and the OpenTelemetry SDK is installed (requirements-hosted.txt); otherwise they
cost next to nothing. Everything here degrades to no-ops if the libraries are missing."""
from __future__ import annotations

import logging
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone

log = logging.getLogger("receipt_ledger")

try:
    from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest
    from prometheus_client.core import GaugeMetricFamily
    PROM = True
except ImportError:  # pragma: no cover - the Mac app can run without it
    PROM = False
    CONTENT_TYPE_LATEST = "text/plain; version=0.0.4; charset=utf-8"


class _Nop:
    def labels(self, *a, **k):
        return self

    def inc(self, *a, **k):
        pass

    def observe(self, *a, **k):
        pass


if PROM:
    REGISTRY = CollectorRegistry(auto_describe=True)
    _c = lambda name, doc, labels: Counter(name, doc, labels, registry=REGISTRY)  # noqa: E731
    _h = lambda name, doc, labels, buckets: Histogram(name, doc, labels, buckets=buckets, registry=REGISTRY)  # noqa: E731
    HTTP = _c("rl_http_requests_total", "HTTP requests by route and status", ["method", "route", "status"])
    HTTP_SECONDS = _h("rl_http_request_seconds", "HTTP request time by route", ["route"],
                      (.005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10, 30))
    JOBS = _c("rl_jobs_total", "Jobs finished, by kind and outcome (done, retry, dead, deferred)", ["kind", "outcome"])
    JOB_SECONDS = _h("rl_job_seconds", "Job run time", ["kind"], (.1, .25, .5, 1, 2, 5, 10, 30, 60, 120, 300, 600))
    AI = _c("rl_ai_requests_total", "Gemini requests by operation and outcome (ok, error)", ["op", "outcome"])
    AI_SECONDS = _h("rl_ai_request_seconds", "Gemini request time", ["op"], (.25, .5, 1, 2, 4, 8, 15, 30, 60, 120))
    AI_TOKENS = _c("rl_ai_tokens_total", "Gemini tokens", ["direction"])
    AI_SPEND = _c("rl_ai_spend_usd_total", "Gemini spend in US dollars, by organization", ["org_id"])
    AI_UNPRICED = _c("rl_ai_unpriced_calls_total", "Gemini calls to a model with no price on file", ["model"])
    READY_SECONDS = _h("rl_upload_ready_seconds", "From a file's upload to its line being read and ready", [],
                       (1, 2, 5, 10, 20, 30, 60, 120, 300, 900, 3600))
    UPLOADS = _c("rl_uploads_total", "Files received, by channel and outcome (new, known, rejected)", ["channel", "outcome"])
    PACKETS = _c("rl_packets_total", "Packet builds by outcome (ok, failed)", ["outcome"])
else:  # pragma: no cover
    HTTP = HTTP_SECONDS = JOBS = JOB_SECONDS = AI = AI_SECONDS = AI_TOKENS = AI_SPEND = AI_UNPRICED = READY_SECONDS = \
        UPLOADS = PACKETS = _Nop()


def _age(ts: str | None) -> float:
    if not ts:
        return 0.0
    try:
        t = datetime.fromisoformat(ts)
    except ValueError:
        return 0.0
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - t).total_seconds())


class QueueCollector:
    """Read at scrape time, across every organization (counts only)."""

    @staticmethod
    def _families():
        return (GaugeMetricFamily("rl_queue_jobs", "Jobs by lane and status", labels=["lane", "status"]),
                GaugeMetricFamily("rl_queue_lag_seconds", "How long the oldest due job has waited", labels=["lane"]),
                GaugeMetricFamily("rl_jobs_stuck", "Jobs running longer than a worker should take", labels=["lane"]),
                GaugeMetricFamily("rl_queue_paused", "1 when a lane is paused for everybody", labels=["lane"]))

    def describe(self):   # registering must not touch the database
        return list(self._families())

    def collect(self):
        from . import db, jobs
        depth, lag, stuck, paused = self._families()
        try:
            c = db.conn()
            now = db.now()
            for r in c.execute("SELECT lane, status, count(*) AS n FROM jobs WHERE status IN ('queued','running','dead') "
                               "GROUP BY lane, status"):
                depth.add_metric([r["lane"], r["status"]], r["n"])
            seen = set()
            for r in c.execute("SELECT lane, min(run_after) AS t FROM jobs WHERE status='queued' AND run_after<=? "
                               "GROUP BY lane", (now,)):
                lag.add_metric([r["lane"]], _age(r["t"]))
                seen.add(r["lane"])
            for lane in set(jobs.LANES) - seen:
                lag.add_metric([lane], 0.0)
            cutoff = (datetime.now(timezone.utc) - jobs.STALE_AFTER).replace(microsecond=0).isoformat()
            counts = {r["lane"]: r["n"] for r in c.execute(
                "SELECT lane, count(*) AS n FROM jobs WHERE status='running' AND locked_at<? GROUP BY lane", (cutoff,))}
            everywhere = set(jobs.paused_everywhere(c))
            for lane in jobs.LANES:
                stuck.add_metric([lane], counts.get(lane, 0))
                paused.add_metric([lane], 1 if lane in everywhere else 0)
        except Exception as e:  # noqa: BLE001 — a scrape must never take the app down
            log.warning("queue metrics unavailable: %s", e)
        yield from (depth, lag, stuck, paused)


if PROM:
    REGISTRY.register(QueueCollector())


def render() -> bytes:
    return generate_latest(REGISTRY) if PROM else b""


# ---------------------------------------------------------------- tracing
_state = {"tracer": None}


class _NopSpan:
    def set_attribute(self, *a):
        pass

    def record_exception(self, *a, **k):
        pass

    def set_status(self, *a, **k):
        pass

    def update_name(self, *a):
        pass


def _setup():
    """The tracer: exporting over OTLP when configured, else OpenTelemetry's no-op (or ours, without the API)."""
    try:
        from opentelemetry import trace
    except ImportError:
        return None
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor

            from . import __version__
            provider = TracerProvider(resource=Resource.create({
                "service.name": os.environ.get("OTEL_SERVICE_NAME", "receipt-ledger"), "service.version": __version__,
                "deployment.environment": os.environ.get("RL_ENV", "production")}))
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
            trace.set_tracer_provider(provider)
        except ImportError:
            log.warning("OTEL_EXPORTER_OTLP_ENDPOINT is set but the OpenTelemetry SDK isn't installed; no traces")
    return trace.get_tracer("receipt_ledger")


def tracer():
    if _state["tracer"] is None:
        _state["tracer"] = _setup() or False
    return _state["tracer"] or None


def _context_attrs():
    from . import db, metering
    out = {"rl.org_id": db.current_org.get()}
    if db.correlation.get():
        out["rl.correlation_id"] = db.correlation.get()
    pid = metering.current_project.get()
    if pid:
        out["rl.project_id"] = int(pid)
    return out


@contextmanager
def span(name, **attrs):
    """A span named `name`, tagged with the correlation id, organization and project in effect, plus attrs
    (keys without a dot get an `rl.` prefix). Exceptions are recorded and re-raised."""
    t = tracer()
    if t is None:
        yield _NopSpan()
        return
    with t.start_as_current_span(name, record_exception=False, set_status_on_exception=False) as s:
        for k, v in {**_context_attrs(), **{(k if "." in k else f"rl.{k}"): v for k, v in attrs.items()}}.items():
            if v is not None:
                s.set_attribute(k, v)
        try:
            yield s
        except BaseException as e:
            from opentelemetry.trace import Status, StatusCode
            s.record_exception(e)
            s.set_status(Status(StatusCode.ERROR, f"{type(e).__name__}: {e}"[:200]))
            raise


def tag(**attrs):
    """Add attributes to the span in progress (e.g. the organization, once the caller is known)."""
    t = tracer()
    if t is None:
        return
    from opentelemetry import trace
    s = trace.get_current_span()
    for k, v in attrs.items():
        if v is not None:
            s.set_attribute(k if "." in k else f"rl.{k}", v)


def current_ids() -> dict:
    """trace_id and span_id of the span in progress, for log lines."""
    t = tracer()
    if t is None:
        return {}
    from opentelemetry import trace
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return {}
    return {"trace_id": f"{ctx.trace_id:032x}", "span_id": f"{ctx.span_id:016x}"}


@contextmanager
def timed(hist, *labels):
    t0 = time.monotonic()
    try:
        yield
    finally:
        (hist.labels(*labels) if labels else hist).observe(time.monotonic() - t0)
