"""The parser sandbox, run for real (the rest of the suite parses in-process for speed)."""
import sys
import time

import pytest

from receipt_ledger import sandbox
from tests.conftest import make_pdf

pytestmark = pytest.mark.skipif(not sys.platform.startswith(("linux", "darwin")), reason="POSIX limits")


def test_reads_pdfs_in_a_child(monkeypatch, tmp_path):
    monkeypatch.setenv("RL_SANDBOX", "1")
    monkeypatch.chdir(tmp_path)          # the child must find the app without the current folder's help
    info = sandbox.pdf_info(make_pdf(["Blue Bottle", "Total: $5.25"]))
    assert info["pages"] == 1 and "Total: $5.25" in info["text"]
    png = sandbox.pdf_page_png(make_pdf(["page"]), 0, 40)
    assert png.startswith(b"\x89PNG")
    assert sandbox.pdf_page_png(make_pdf(["page"]), 5, 40) is None


def test_the_child_is_jailed(monkeypatch):
    monkeypatch.setenv("SECRET_TOKEN", "do-not-leak")
    out = sandbox.run("jail", b"", _selftest=True)
    assert {out[k] for k in ("socket", "subprocess", "write", "remove")} == {"blocked"}, out
    assert out["env"] == ["LANG", "PATH", "RL_SANDBOX_SELFTEST"] and out["cwd_files"] == []


def test_selftests_need_the_parents_say_so():
    with pytest.raises(sandbox.SandboxError):
        sandbox.run("jail", b"")


def test_runaway_parsers_are_stopped(monkeypatch):
    monkeypatch.setattr(sandbox, "TIMEOUT", 2)
    t = time.monotonic()
    with pytest.raises(sandbox.SandboxError, match="too long"):
        sandbox.run("spin", b"", _selftest=True)
    assert time.monotonic() - t < 6


def test_garbage_and_oversized_input_fail_closed(monkeypatch):
    monkeypatch.setenv("RL_SANDBOX", "1")
    with pytest.raises(sandbox.SandboxError):
        sandbox.pdf_info(b"%PDF-1.7 not really a pdf" * 10)
    monkeypatch.setattr(sandbox, "MAX_INPUT", 10)
    with pytest.raises(sandbox.SandboxError, match="too large"):
        sandbox.pdf_info(b"x" * 11)


def test_describe_reports_the_layers(monkeypatch):
    monkeypatch.setenv("RL_SANDBOX", "1")
    d = sandbox.describe()
    assert d["enabled"] and d["python_jail"] and isinstance(d["network_namespace"], bool)
    monkeypatch.setenv("RL_SANDBOX", "0")
    assert not sandbox.describe()["enabled"]
