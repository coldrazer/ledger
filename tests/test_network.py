"""The app reaches a model server on this machine even when the environment routes HTTP through a proxy.

This is what failed on a machine whose shell set HTTP(S)_PROXY with a NO_PROXY that didn't name 127.0.0.1: every
call to the test suite's stand-in Gemini went to the proxy, so the crash-recovery, timeout/dead-letter and fallback
tests (and the rest that read receipts) failed for a reason that had nothing to do with what they test."""
from receipt_ledger import gemini, jobs
from tests.conftest import H, make_image, onboard

PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")


def test_reading_bypasses_the_proxy_for_this_machine(client, fake_port, monkeypatch):
    for k in PROXY_VARS:
        monkeypatch.setenv(k, "http://127.0.0.1:9")      # a proxy that isn't there...
    for k in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(k, "localhost")               # ...and an exemption that forgot 127.0.0.1
    onboard(client)
    client.patch("/api/settings", json={"ai_key": "test-key", "ai_base_url": f"http://127.0.0.1:{fake_port}"},
                 headers=H)
    eid = client.post("/api/uploads", files={"file": ("2026-11-05_x_1.00.jpg", make_image("proxied"), "image/jpeg")},
                      headers=H).json()[0]["entry_id"]
    jobs.run_pending()
    e = client.get(f"/api/entries/{eid}").json()
    assert e["vendor"] == "Powell's Books" and e["ai_state"] == "done"


def test_only_this_machine_skips_the_proxy():
    for url in ("http://127.0.0.1:8799/v1beta/x", "http://127.5.6.7/", "http://[::1]:80/", "http://localhost:1/",
                "http://api.localhost/"):
        assert gemini._loopback(url), url
    for url in ("https://generativelanguage.googleapis.com/v1beta/models", "http://10.0.0.5/", "http://192.168.1.4/",
                "http://localhost.example.com/", "http://[2001:db8::1]/"):
        assert not gemini._loopback(url), url
