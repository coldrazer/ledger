"""End-to-end in a real browser (spec item 115): first run, add a receipt, read it, verify it with the keyboard,
add mileage, seal the packet, approve it, record the payment — plus the settings hub, both themes, dark mode and the
phone layout. Screenshots land in $RL_SHOTS (default: a temp folder).

Opt in with RL_E2E=1 (it needs Playwright and Chrome or Chromium):  RL_E2E=1 python -m pytest tests/test_browser.py
"""
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("RL_E2E") != "1", reason="browser test: set RL_E2E=1 to run")
ROOT = Path(__file__).resolve().parents[1]


def _free():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _chrome():
    for p in (os.environ.get("RL_CHROME"), shutil.which("google-chrome"), shutil.which("chromium"),
              shutil.which("chromium-browser")):
        if p and Path(p).exists():
            return p
    return None


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    from tests import fake_gemini
    home = tmp_path_factory.mktemp("e2e-home")
    ai_port, port = _free(), _free()
    threading.Thread(target=fake_gemini.serve, args=(ai_port,), daemon=True).start()
    env = {**os.environ, "RL_HOME": str(home), "RL_SANDBOX": "0", "RL_NO_KEYCHAIN": "1", "RL_GEMINI_RETRIES": "0",
           "PYTHONPATH": str(ROOT)}
    env.pop("GEMINI_API_KEY", None)
    # point the AI client at the fake before the server starts (the setting isn't on the settings page)
    subprocess.run([sys.executable, "-c", "from receipt_ledger import db; c=db.configure(); "
                    f"db.set_setting('ai_base_url', 'http://127.0.0.1:{ai_port}', c)"], env=env, check=True, cwd=ROOT)
    log = open(home / "server.log", "wb")
    env["RL_LOG_LEVEL"] = "INFO"
    proc = subprocess.Popen([sys.executable, "-m", "receipt_ledger", "serve", "--port", str(port)], env=env, cwd=ROOT,
                            stdout=log, stderr=subprocess.STDOUT)
    import urllib.request
    for _ in range(100):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1)
            break
        except Exception:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.fail("server didn't start: " + (home / "server.log").read_text()[-2000:])
    yield f"http://127.0.0.1:{port}", home
    proc.terminate()
    proc.wait(10)


@pytest.fixture(scope="module")
def browser():
    pw = pytest.importorskip("playwright.sync_api")
    exe = _chrome()
    with pw.sync_playwright() as p:
        b = p.chromium.launch(executable_path=exe, args=["--no-sandbox"]) if exe else p.chromium.launch()
        yield b
        b.close()


def _receipt(path):
    from tests.conftest import make_image
    path.write_bytes(make_image("POWELL'S BOOKS  TOTAL 18.50"))
    return path


def test_first_run_to_paid_packet(site, browser, tmp_path):
    url, home = site
    shots = Path(os.environ.get("RL_SHOTS") or tmp_path / "shots")
    shots.mkdir(parents=True, exist_ok=True)
    errors = []
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: m.type == "error" and errors.append(m.text))
    shot = lambda name: page.screenshot(path=str(shots / f"{name}.png"))  # noqa: E731

    # -- first run: the two hero cards, then the questions for personal mode
    page.goto(url)
    page.get_by_role("button", name="Personal").wait_for()
    shot("01-welcome")
    page.get_by_role("button", name="Personal").click()
    page.get_by_label("Your name").fill("Lennie Guerrero")
    page.get_by_role("button", name="Continue").click()
    page.get_by_label("AI provider").select_option("gemini")
    page.get_by_label("Gemini API key").fill("test-key")
    page.get_by_role("button", name="Check connection").click()
    page.get_by_text("Connected. Reading with").wait_for()
    page.get_by_role("button", name="Continue").click()
    page.get_by_label("First project (optional)").fill("Portland onsite")
    page.get_by_label("Client").fill("Northwind Studio")
    page.get_by_text("Add a sample trip").click()   # untick: start empty
    shot("02-wizard-last")
    page.get_by_role("button", name="Open my ledger").click()
    page.get_by_role("heading", name="Dashboard").wait_for()
    shot("03-dashboard-empty")

    # -- add a receipt through the file picker; Gemini (the fake) reads it
    with page.expect_file_chooser() as fc:
        page.get_by_role("button", name="Add receipts").first.click()
    fc.value.set_files(str(_receipt(tmp_path / "powells.jpg")))
    page.get_by_text("REC-001").first.wait_for(timeout=15000)
    page.locator(".folder").first.wait_for()
    page.wait_for_timeout(700)
    shot("04-dashboard-folders")

    # -- the workspace: document on the left, ledger and form on the right
    page.get_by_role("link", name="Portland onsite").first.click()
    page.get_by_role("tab", name="All").wait_for()
    page.locator(".lrow[role=row]", has_text="Powell's Books").first.wait_for(timeout=20000)
    page.locator(".lrow[role=row]", has_text="Powell's Books").first.click()
    page.locator("#f-vendor").wait_for()
    assert page.locator("#f-vendor").input_value() == "Powell's Books"
    page.locator("#f-txn_date").focus()
    page.locator(".bbox.on").wait_for()            # lock-on: the date's box is highlighted on the page
    shot("05-workspace-lockon")
    page.locator("#f-purpose").fill("Field guide for the site survey")
    page.locator("#f-purpose").blur()
    page.get_by_text("Saved business purpose").wait_for()
    page.keyboard.press("Control+Enter")            # verify (works from anywhere)
    page.locator(".lrow[role=row]", has_text="Powell's Books").get_by_text("Verified").wait_for()
    shot("06-verified")

    # -- mileage line from the Add line menu
    page.get_by_role("button", name="Add line").first.click()
    page.get_by_role("menuitem", name="Mileage").click()
    page.get_by_label("Miles driven").fill("42")
    page.get_by_label("From", exact=True).fill("Office")
    page.get_by_label("To", exact=True).fill("Northwind HQ")
    page.get_by_role("button", name="Add line").last.click()
    page.locator(".lrow[role=row]", has_text="mileage").first.wait_for()
    page.keyboard.press("Enter")                     # verify the mileage line with plain Enter
    page.locator(".lrow[role=row]", has_text="mileage").get_by_text("Verified").wait_for()

    # -- the same receipt again: the pre-flight prompt holds it back (spec item 24)
    with page.expect_file_chooser() as fc:
        page.get_by_role("button", name="Add receipts").first.click()
    fc.value.set_files(str(tmp_path / "powells.jpg"))
    page.get_by_text("1 file is already in the ledger").wait_for()
    shot("07a-duplicate-prompt")
    page.get_by_role("button", name="Keep existing").click()
    page.get_by_text("Skipped — already in the ledger").wait_for()

    # -- a messy folder: a bundled three-receipt PDF, a phone photo and some junk (spec item 1)
    from tests import fake_gemini
    from tests.conftest import make_image, make_pdf_pages
    fake_gemini.VARY["on"] = True
    messy = tmp_path / "messy"
    messy.mkdir()
    (messy / "bundle.pdf").write_bytes(make_pdf_pages([["RADIO CAB", "Fare 23.00"], ["HOTEL LUCIA", "Room 189.00"],
                                                       ["LARDO", "Lunch 14.00"]]))
    (messy / "taxi.jpg").write_bytes(make_image("CAB RECEIPT", seed=7))
    (messy / ".DS_Store").write_bytes(b"junk")
    page.keyboard.press("Control+k")
    page.get_by_placeholder("Search lines, REC numbers").fill("folder")
    with page.expect_file_chooser() as fc:
        page.get_by_role("option", name="Add a whole folder").click()
    fc.value.set_files(str(messy))
    page.locator(".lrow[role=row]", has_text="REC-004").wait_for(timeout=20000)
    assert not page.locator(".lrow[role=row]", has_text="REC-005").count()   # .DS_Store was left out
    page.wait_for_function("() => !document.querySelector('.lrow[role=row] .vendor small')?.textContent.includes('Reading')",
                           timeout=20000)

    # -- split the bundle into its three receipts with the page slicer (spec item 33)
    rows = page.locator(".lrow[role=row]:not(.head)")
    for i in range(rows.count()):
        rows.nth(i).click()
        if page.get_by_role("button", name="Split pages").count():
            break
    page.get_by_role("button", name="Split pages").click()
    for cut in page.locator(".slicer .cut").all():
        if cut.get_attribute("aria-pressed") != "true":
            cut.click()
    shot("07b-slicer")
    page.get_by_role("button", name="Split into 3").click()
    page.get_by_text("Split into 3 lines").wait_for()
    page.locator(".lrow[role=row]", has_text="REC-006").wait_for(timeout=20000)
    assert not page.locator(".lrow[role=row]", has_text="Duplicate").count()

    # -- verify everything left with the keyboard alone
    page.get_by_role("tab", name="Not verified").click()
    body_rows = page.locator(".lrow[role=row]:not(.head)")
    for _ in range(12):
        if body_rows.count() == 0:
            break
        body_rows.first.click()
        page.keyboard.press("Enter")
        page.wait_for_timeout(300)
    shot("07c-after-verify")
    assert body_rows.count() == 0
    page.get_by_role("tab", name="All").click()

    # -- seal and generate the packet, preview it, approve it, get paid
    page.get_by_role("button", name="Generate packet").click()
    page.get_by_text("Everything checks out.").wait_for()
    shot("07-gate")
    page.get_by_role("button", name="Seal and generate the packet").click()
    page.locator(".lockbar").wait_for()
    page.get_by_role("button", name="Packet").click()
    page.get_by_role("navigation", name="Packet index").wait_for()
    page.get_by_text("Copy a 5-minute PDF link").wait_for(timeout=20000)
    shot("08-preview")
    page.keyboard.press("Escape")
    page.get_by_role("button", name="Approve or return").click()
    page.get_by_role("button", name="Approve and lock").click()
    page.get_by_role("button", name="Record payment").wait_for()
    page.get_by_role("button", name="Record payment").click()
    page.get_by_role("button", name="Record payment").last.click()
    page.get_by_text("Paid in full.").wait_for()
    shot("09-paid")

    # -- the downloads parse cleanly (spec item 88): PDF with a bookmark per line, CSV that adds up, ZIP that verifies
    import csv
    import io
    import zipfile
    from pypdf import PdfReader
    pid = page.url.split("/p/")[1].split("?")[0]
    got = {}
    for name, label in (("pdf", "Packet PDF"), ("csv", "CSV"), ("zip", "Evidence ZIP (originals, manifest, seal)")):
        page.get_by_role("button", name="More project actions").click()
        with page.expect_download() as dl:
            page.get_by_role("menuitem", name=label, exact=True).click()
        got[name] = Path(dl.value.path()).read_bytes()
    rd = PdfReader(io.BytesIO(got["pdf"]))
    n_lines = len(rd.outline[1])
    assert n_lines == 6 and len(rd.pages) >= 1 + 5    # summary + Powell's, the photo and the bundle's three (mileage has no page)
    rows = list(csv.reader(io.StringIO(got["csv"].decode("utf-8-sig"))))
    total = rows[-1][rows[0].index("amount")]
    proj = page.request.get(f"{url}/api/projects/{pid}").json()
    assert total == f"{proj['total_cents'] // 100}.{proj['total_cents'] % 100:02d}"
    names = zipfile.ZipFile(io.BytesIO(got["zip"])).namelist()
    assert "manifest.json" in names and any(n.endswith("_REC-001.jpg") for n in names), names
    check = page.request.post(f"{url}/api/verify", headers={"x-rl": "1"},
                              multipart={"file": {"name": "packet.zip", "mimeType": "application/zip", "buffer": got["zip"]}})
    assert check.json()["ok"], check.json()

    # -- settings hub, both themes, dark mode
    page.goto(url + "/settings/categories")
    page.get_by_role("heading", name="Categories & cost codes").wait_for()
    shot("10-settings-categories")
    page.goto(url + "/settings/organization")
    page.get_by_role("button", name="Editorial").click()
    page.goto(url + "/p/1?line=1")
    page.locator("#f-vendor").wait_for()
    shot("11-editorial-workspace")
    page.emulate_media(color_scheme="dark")
    page.wait_for_timeout(400)                      # let colour transitions finish
    shot("12-editorial-dark")
    page.goto(url + "/")
    page.get_by_role("heading", name="Dashboard").wait_for()
    page.wait_for_timeout(700)                      # folders spring in
    shot("13-editorial-dashboard-dark")

    # -- every other screen renders without errors; the palette and the shortcut sheet open from the keyboard
    page.emulate_media(color_scheme="light")
    for path, text in [("/projects", "Portland onsite"), ("/inbox", "Nothing here"), ("/review", "Needs review"),
                       ("/lines", "Powell's Books"), ("/reconcile", "Import a card or bank statement"),
                       ("/verify", "Drop a packet ZIP"), ("/pilot", "Ask about your receipts"),
                       ("/settings/team", "Team & roles"), ("/settings/inbound", "Forwarding addresses"),
                       ("/settings/packet", "Spending rules"), ("/settings/rates", "Mileage rates"),
                       ("/settings/capture", "Watched folders"), ("/settings/ai", "Usage this month"),
                       ("/settings/jobs", "Jobs & queue"), ("/settings/data", "Backups")]:
        page.goto(url + path)
        page.get_by_text(text).first.wait_for()
    shot("16-settings-data")
    page.goto(url + "/settings/ai")                         # every model priced, with where the price comes from
    prices = page.get_by_role("table", name="Prices per million tokens")
    prices.get_by_role("row", name="gemini-3.8-flash").get_by_text("Google's list").wait_for()
    prices.get_by_role("row", name="gemini-3.8-flash").scroll_into_view_if_needed()
    shot("16b-settings-prices")
    page.goto(url + "/settings/jobs")                       # runtime switches (spec item 100)
    page.get_by_text("Switches").first.wait_for()
    page.get_by_role("switch", name="Find several receipts in one PDF").click()
    page.get_by_text("your choice").first.wait_for()
    page.get_by_role("button", name="Use default").click()
    page.get_by_role("button", name="Use default").wait_for(state="detached")
    shot("16a-settings-switches")
    page.keyboard.press("Control+k")
    page.get_by_placeholder("Search lines, REC numbers").fill("powell")
    page.get_by_role("option", name="REC-001").wait_for()
    shot("17-palette")
    page.keyboard.press("Escape")
    page.keyboard.press("?")
    page.get_by_role("heading", name="Keyboard shortcuts").wait_for()
    page.keyboard.press("Escape")

    # -- the phone page
    phone = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    phone.goto(url + "/capture")
    phone.get_by_text("Take a photo of a receipt").wait_for()
    phone.screenshot(path=str(shots / "14-phone-capture.png"))
    phone.goto(url + "/p/1")
    phone.locator(".lrow[role=row]").first.wait_for()
    phone.screenshot(path=str(shots / "15-phone-workspace.png"), full_page=True)
    phone.close()

    assert not [e for e in errors if "favicon" not in e], errors


AXE = ROOT / "web" / "node_modules" / "axe-core" / "axe.min.js"
ROUTES = ["/", "/projects", "/lines", "/review", "/inbox", "/reconcile", "/verify", "/pilot", "/capture",
          "/settings/organization", "/settings/team", "/settings/categories", "/settings/inbound",
          "/settings/packet", "/settings/rates", "/settings/capture", "/settings/ai", "/settings/jobs", "/settings/data"]


@pytest.mark.skipif(not AXE.exists(), reason="axe-core isn't installed (npm ci in web/)")
def test_every_screen_passes_axe(site, browser):
    """WCAG 2.2 A/AA rules from axe-core on every screen, in both themes, light and dark (runs after the walkthrough,
    so the screens have lines, a project and a packet in them)."""
    import json as _json
    import urllib.request
    url, _ = site
    pid = _json.load(urllib.request.urlopen(url + "/api/projects"))[0]["id"]
    axe = AXE.read_text()
    found = []
    for theme, mode in (("glass", "light"), ("glass", "dark"), ("editorial", "light"), ("editorial", "dark")):
        ctx = browser.new_context(viewport={"width": 1440, "height": 900}, reduced_motion="reduce", bypass_csp=True)
        ctx.add_init_script(f"localStorage.setItem('rl.theme','{theme}');localStorage.setItem('rl.mode','{mode}')")
        page = ctx.new_page()
        for r in (ROUTES + [f"/p/{pid}", f"/p/{pid}?line=1"]) if mode == "light" else ["/", f"/p/{pid}", "/settings/ai"]:
            page.goto(url + r)
            page.wait_for_load_state("networkidle")
            page.add_script_tag(content=axe)
            for v in page.evaluate("""async () => (await axe.run(document, {runOnly: {type: 'tag', values:
                    ['wcag2a','wcag2aa','wcag21a','wcag21aa','wcag22aa']}})).violations
                    .map(v => `${v.id}: ${v.nodes.length} × ${(v.nodes[0] || {}).target}`)"""):
                found.append(f"{r} [{theme}/{mode}] {v}")
        if mode == "light":   # every control on the workspace shows where focus is
            page.goto(url + f"/p/{pid}")
            page.wait_for_load_state("networkidle")
            unseen = page.evaluate("""() => [...document.querySelectorAll('a[href],button,input,select,textarea,[tabindex]:not([tabindex="-1"])')]
                .filter(el => { el.focus(); const cs = getComputedStyle(el); return document.activeElement === el &&
                  cs.outlineStyle === 'none' && cs.boxShadow === 'none'; }).map(el => el.outerHTML.slice(0, 100))""")
            found += [f"no focus style [{theme}]: {x}" for x in unseen]
        ctx.close()
    assert not found, "\n".join(found)
