"""Logging (spec items 80 and 85): one JSON line per event with the request's correlation id, and card
numbers masked before anything is written."""
import json
import logging
import sys

from . import db


class Scrub(logging.Filter):
    def filter(self, record):
        from .vault import mask_cards
        if isinstance(record.msg, str):
            record.msg = mask_cards(record.msg)
        if record.args:
            record.args = tuple(mask_cards(a) if isinstance(a, str) else a for a in record.args)
        record.correlation_id = db.correlation.get() or "-"
        record.org_id = db.current_org.get()
        from . import telemetry
        ids = telemetry.current_ids()
        record.trace_id, record.span_id = ids.get("trace_id"), ids.get("span_id")
        return True


class JsonFormat(logging.Formatter):
    def format(self, r):
        out = {"ts": self.formatTime(r, "%Y-%m-%dT%H:%M:%S"), "level": r.levelname, "logger": r.name,
               "msg": r.getMessage(), "correlation_id": getattr(r, "correlation_id", "-"), "org": getattr(r, "org_id", None)}
        if getattr(r, "trace_id", None):
            out["trace_id"], out["span_id"] = r.trace_id, r.span_id
        if r.exc_info:
            out["exc"] = self.formatException(r.exc_info)
        return json.dumps(out)


def install(level="INFO", json_lines=False):
    log = logging.getLogger("receipt_ledger")
    if getattr(log, "_rl_installed", False):
        return log
    h = logging.StreamHandler(sys.stderr)
    h.addFilter(Scrub())
    h.setFormatter(JsonFormat() if json_lines else logging.Formatter("%(levelname)s %(correlation_id)s %(message)s"))
    log.addHandler(h)
    log.setLevel(level)
    log._rl_installed = True
    return log
