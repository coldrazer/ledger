"""The ledger: lines, REC numbers, cents, duplicates, allocations, projects, packets, guards, migration."""
import io
import re
import sqlite3
import zipfile

import pytest

from receipt_ledger import audit, db, fx, ledger, money, packet, parsing, policy, projects, reconcile, splitter
from tests.conftest import refused, owner_sql, A, make_image, make_pdf, make_pdf_pages


def test_parse_names_and_text():
    d, amt, v = parsing.parse_name("Invoice_HotelLucia_2026-11-03_438.00.pdf")
    assert (d, amt, v) == ("2026-11-03", 438.0, "Hotel Lucia")
    assert parsing.parse_name("andina dinner 11-04-2026 92.30.jpg")[:2] == ("2026-11-04", 92.3)
    assert parsing.text_total("Subtotal 10.00\nTax 0.80\nTOTAL $10.80") == 10.8
    assert money.to_cents("$1,234.56") == 123456 and money.from_cents(123456) == "1234.56"
    assert money.split_by_weights(10000, [1, 1, 1]) == [3334, 3333, 3333]


def test_ingest_rec_numbers_and_duplicate_flags(app_db, owner, project):
    img = make_image("lyft")
    a = ledger.ingest(img, "lyft_2026-11-03_38.12.jpg", A)
    b = ledger.ingest(img, "lyft_2026-11-03_38.12 (1).jpg", A)
    c = ledger.ingest(make_image("other"), "2026-11-03_lyft_38.12.png", A)
    assert (a["rec"], b["rec"], c["rec"]) == ("REC-001", "REC-002", "REC-003")
    assert b["duplicate_of"] == a["entry_id"] and not b["new_file"]
    eb = ledger.get_entry(b["entry_id"])
    assert eb["status"] == "dup" and eb["duplicates"][0]["match_type"] == "same_file"
    ec = ledger.get_entry(c["entry_id"])  # same vendor/date/amount, different file
    assert ec["status"] == "dup" and ec["dup_of"] == a["entry_id"]
    for d in ec["duplicates"]:  # it matches both earlier copies; a person clears each pairing
        ec = ledger.resolve_duplicate(d["flag_id"], "dismissed", owner, A)
    assert ec["status"] != "dup"
    ledger.after_change(app_db, c["entry_id"])  # recomputing keeps a person's decision
    assert ledger.get_entry(c["entry_id"])["status"] != "dup"
    assert ledger.preflight([__import__("hashlib").sha256(img).hexdigest()])


def test_rec_numbers_close_up_until_submitted_then_freeze(app_db, owner, project):
    ids = [ledger.ingest(make_image(f"r{i}"), f"2026-11-0{i + 1}_shop{i}_{i + 1}.00.jpg", A)["entry_id"] for i in range(3)]
    ledger.delete_entry(ids[0], A)
    recs = {e["id"]: e["rec"] for e in projects.get_project(project["id"])["items"]}
    assert recs == {ids[1]: "REC-001", ids[2]: "REC-002"}
    for i in ids[1:]:
        ledger.verify_entry(i, owner, A)
    projects.submit_project(project["id"], owner, A)
    projects.reopen_project(project["id"], owner, A)
    ledger.delete_entry(ids[1], A)
    p = projects.get_project(project["id"])
    assert [e["rec"] for e in p["items"]] == ["REC-002"]
    assert p["voids"] == [{"rec_no": 1, "rec": "REC-001", "reason": "deleted", "entry_id": ids[1], "vendor": "Shop1"}]
    new = ledger.ingest(make_image("late"), "2026-11-09_late_5.00.jpg", A)
    assert new["rec"] == "REC-003"


def test_near_duplicate_photo(app_db, owner, project):
    base = make_image("cafe", seed=1)
    from PIL import Image
    im = Image.open(io.BytesIO(base)).resize((598, 897))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=70)
    ledger.ingest(base, "2026-11-04_cafe.jpg", A)
    b = ledger.ingest(buf.getvalue(), "IMG_2042.jpg", A)
    ledger.update_entry(b["entry_id"], {"date": "2026-11-04"}, A)
    e = ledger.get_entry(b["entry_id"])
    assert any(d["match_type"] == "look_alike" for d in e["duplicates"]) and "Possible duplicate" in e["reasons"]


def test_math_check_reasons_and_history(app_db, owner, project):
    r = ledger.ingest(make_image("x"), "scan_0042.jpg", A)
    e = ledger.get_entry(r["entry_id"])
    assert {"No vendor", "No date", "No amount"} <= set(e["reasons"]) and e["status"] == "review"
    e = ledger.update_entry(r["entry_id"], {"vendor": "Powell's", "date": "2026-11-05", "total": "18.50",
                                            "subtotal": "17.00", "tax": "1.00"}, A)
    assert e["math_status"] == "mismatch" and e["math_diff_cents"] == 50
    assert any(x.startswith("Totals don't add up") for x in e["reasons"])
    e = ledger.update_entry(r["entry_id"], {"tax": "1.50"}, A, expect_version=e["row_version"])
    assert e["math_status"] == "ok" and e["status"] == "ok" and e["total_cents"] == 1850
    with pytest.raises(ledger.VersionConflict):
        ledger.update_entry(r["entry_id"], {"note": "stale"}, A, expect_version=1)
    hist = audit.history("entry", r["entry_id"])
    assert hist[0]["action"] == "entry.update" and hist[0]["data"]["tax_cents"] == [100, 150]
    assert audit.verify()["ok"]


def test_audit_chain_and_guards(app_db, owner, project):
    r = ledger.ingest(make_image("x"), "2026-11-05_staples_27.48.jpg", A)
    ledger.update_entry(r["entry_id"], {"total": "30.00"}, A)
    for sql in ("UPDATE audit_events SET data='{}'", "DELETE FROM audit_events"):
        refused(lambda: app_db.execute(sql), "append-only")
    tamper = "UPDATE audit_events SET data=replace(data,'3000','300') WHERE action='entry.update'"
    if app_db.pg:   # someone with the schema owner's password still can't hide it
        owner_sql("ALTER TABLE audit_events DISABLE TRIGGER audit_append_only", tamper)
    else:           # nor can someone with the raw file
        app_db.execute("DROP TRIGGER audit_no_update")
        app_db.execute(tamper)
    v = audit.verify()
    assert not v["ok"] and v["broken_at"] is not None


def test_locked_project_refused_by_database(app_db, owner, project):
    e = ledger.ingest(make_image("lock"), "2026-11-05_staples_27.48.jpg", A)["entry_id"]
    ledger.verify_entry(e, owner, A)
    projects.submit_project(project["id"], owner, A)
    for sql, args in (("UPDATE ledger_entries SET total_cents=1 WHERE id=?", (e,)),
                      ("DELETE FROM ledger_entries WHERE id=?", (e,)),
                      ("INSERT INTO ledger_allocations(entry_id,amount_cents,category_key) VALUES(?,1,'meals')", (e,)),
                      ("INSERT INTO ledger_entries(project_id,total_cents,created_at) VALUES(?,5,'x')", (project["id"],)),
                      ("UPDATE project_versions SET seal='x'", ()), ("DELETE FROM packet_entry_snapshots", ())):
        refused(lambda: app_db.execute(sql, args), "locked|frozen")
    with pytest.raises(ledger.Locked):
        ledger.update_entry(e, {"note": "x"}, A)
    projects.reopen_project(project["id"], owner, A)
    ledger.update_entry(e, {"note": "fine once returned"}, A)


def test_allocations_fx_mileage_per_diem(app_db, owner, project):
    h = ledger.ingest(make_pdf(["HOTEL LUCIA", "Room 2 nights 380.00", "Room service 58.00", "Total: $438.00"]),
                      "hotel-lucia-2026-11-03.pdf", A)["entry_id"]
    e = ledger.get_entry(h)
    assert e["total_cents"] == 43800 and e["category_key"] == "lodging"
    with pytest.raises(ledger.LedgerError, match="Assign"):
        ledger.set_allocations(h, [{"category_key": "lodging", "amount": "380.00"}], A)
    e = ledger.set_allocations(h, [{"category_key": "lodging", "amount": "380.00"},
                                   {"allocation_type": "personal", "category_key": "meals", "amount": "58.00"}], A)
    assert e["claim_cents"] == 38000 and sum(a["amount_cents"] for a in e["allocations"]) == 43800
    e = ledger.split_evenly(h, ["lodging", "meals", "travel"], A)
    assert [a["amount_cents"] for a in e["allocations"]] == [14600, 14600, 14600]
    f = ledger.ingest(make_image("eur"), "cafe.jpg", A)["entry_id"]
    e = ledger.update_entry(f, {"vendor": "Café Paris", "date": "2026-11-04", "currency": "EUR", "total": "20.00"}, A)
    assert e["amount_cents"] == 0 and "Needs an exchange rate" in e["reasons"]
    e = ledger.update_entry(f, {"fx_rate": "1.0875"}, A)
    assert e["amount_cents"] == 2175 and e["fx_source"] == "manual" and e["fx_rate"] == "1.0875"
    m = ledger.add_line("mileage", {"date": "2026-11-05", "miles": "120.5"}, A)
    assert m["total_cents"] == 9158 and m["rate"] == "0.76"
    m = ledger.add_line("mileage", {"date": "2026-03-05", "miles": "10"}, A)
    assert m["rate"] == "0.725" and m["total_cents"] == 725
    p = ledger.add_line("per_diem", {"date": "2026-11-05", "days": "2.5", "rate": "59", "location": "Portland"}, A)
    assert p["total_cents"] == 14750
    with pytest.raises(ledger.LedgerError, match="why"):
        ledger.add_line("missing", {"date": "2026-11-05", "amount": "5"}, A)
    with pytest.raises(db.integrity_errors()):
        app_db.execute("INSERT INTO ledger_entries(kind,total_cents,created_at,updated_at) VALUES('missing',100,'x','x')")


def test_exchange_rates_from_the_ecb_table(app_db, owner, project):
    csv = ("Date,USD,JPY,GBP,\n2026-11-04,1.0800,170.10,0.8600,\n2026-11-03,1.0750,169.90,0.8580,\n")
    assert fx.import_ecb(csv) == 6
    got = fx.lookup("EUR", "USD", "2026-11-04")
    assert got["rate_micros"] == 1080000 and got["source"] == "ecb"
    weekend = fx.lookup("GBP", "USD", "2026-11-07")  # Saturday: uses Wednesday's rates
    assert weekend["day"] == "2026-11-04" and weekend["rate_micros"] == 1255814
    f = ledger.ingest(make_image("gbp"), "pub.jpg", A)["entry_id"]
    e = ledger.update_entry(f, {"vendor": "The Crown", "date": "2026-11-04", "currency": "GBP", "total": "10.00"}, A)
    assert e["fx_source"] == "ecb" and e["amount_cents"] == 1256 and "Needs an exchange rate" not in e["reasons"]


def test_policy_rules_in_cents(app_db, owner, project):
    policy.replace_policies(policy.PRESETS["business"])
    ledger.save_categories([*ledger.categories(), {"key": "client", "name": "Client entertainment"}], A)
    a = ledger.ingest(make_image("m1"), "2026-11-04_andina_92.30.jpg", A, category="meals")["entry_id"]
    e = ledger.get_entry(a)
    assert e["status"] == "policy" and e["policy"][0]["over_by_cents"] == 1730
    e = ledger.update_entry(a, {"justification": "Client dinner, approved by Sam"}, A)
    assert e["status"] == "ok"
    t = ledger.ingest(make_image("tip"), "2026-11-05_bar_50.00.jpg", A, category="meals")["entry_id"]
    e = ledger.update_entry(t, {"tip": "15.00"}, A)
    assert any(p["kind"] == "tip_max_pct" and p["tip_pct"] == 42.9 for p in e["policy"])


def test_project_lifecycle_versions_and_payouts(app_db, owner, project):
    ids = [ledger.ingest(make_image(f"x{i}"), f"2026-11-0{i + 3}_shop{i}_{10 + i}.00.jpg", A)["entry_id"]
           for i in range(2)]
    gate = projects.readiness(project["id"])
    assert not gate["ready"] and gate["unverified"] == 2 and gate["can_force"]
    for i in ids:
        ledger.verify_entry(i, owner, A)
    p = projects.submit_project(project["id"], owner, A)
    assert p["status"] == "ready_for_review" and p["versions"][0]["version"] == 1 and p["locked"]
    assert len(app_db.execute("SELECT * FROM packet_entry_snapshots").fetchall()) == 2
    seal1 = p["versions"][0]["seal"]
    with pytest.raises(ledger.Forbidden):
        projects.decide_project(project["id"], "approved", owner, "ai:gemini|user:1:Lennie")
    p = projects.decide_project(project["id"], "returned", owner, A, note="Add the parking")
    assert p["status"] == "returned"
    ledger.add_line("missing", {"date": "2026-11-05", "amount": "12.00", "vendor": "Garage",
                                "missing_reason": "Machine printed none"}, A)
    for l in projects.get_project(project["id"])["lines"]:
        ledger.verify_entry(l["id"], owner, A)
    p = projects.submit_project(project["id"], owner, A)
    assert p["versions"][0]["version"] == 2 and p["versions"][0]["seal"] != seal1
    d = projects.version_diff(project["id"], 2)
    assert len(d["added"]) == 1 and d["added"][0]["rec"] == "REC-003"
    p = projects.decide_project(project["id"], "approved", owner, A)
    assert p["status"] == "approved_locked" and p["approved_total_cents"] == 3300
    p = projects.record_payout(project["id"], "20.00", A, "2026-11-20", "ACH-1")
    assert p["status"] == "approved_locked" and p["balance_cents"] == 1300
    p = projects.complete_payment(project["id"], A)
    assert p["status"] == "paid" and p["short_paid"]


def test_business_gate_is_hard(app_db, owner, project):
    with db.tx(app_db):
        db.set_setting("mode", "business", app_db)
    ledger.ingest(make_image("u"), "2026-11-03_shop_10.00.jpg", A)
    with pytest.raises(ledger.LedgerError) as ex:
        projects.submit_project(project["id"], owner, A, force=True)
    assert ex.value.detail["blockers"][0]["code"] == "unverified" and not ex.value.detail["can_force"]


def test_reconcile_statement_and_card_fx(app_db, owner, project):
    ledger.ingest(make_image("lyft"), "lyft_2026-11-03_38.12.jpg", A)
    e = ledger.ingest(make_image("eur"), "cafe.jpg", A)["entry_id"]
    ledger.update_entry(e, {"vendor": "Cafe Lumiere", "date": "2026-11-04", "currency": "EUR", "total": "20.00"}, A)
    csv = (b"Date,Description,Amount\n11/03/2026,LYFT *RIDE SFO,-38.12\n11/04/2026,CAFE LUMIERE PARIS,-21.86\n"
           b"11/05/2026,MYSTERY,-9.00\n11/06/2026,PAYMENT THANK YOU,500.00\n")
    res = reconcile.import_statement(csv, "card.csv", A)
    assert res["lines"] == 3 and res["matched"] == 2
    got = ledger.get_entry(e)
    assert got["fx_source"] == "card statement" and got["amount_cents"] == 2186
    s = reconcile.summary()
    assert len(s["unmatched"]) == 1 and s["totals"]["unmatched_cents"] == 900
    m = reconcile.declare_missing(s["unmatched"][0]["id"], A, "Lost it")
    assert m["kind"] == "missing" and m["missing_reason"] == "Lost it"
    assert reconcile.import_statement(csv, "card.csv", A)["lines"] == 0


def test_packet_pdf_zip_xlsx_and_verify(app_db, owner, project):
    from pypdf import PdfReader
    h = ledger.ingest(make_pdf(["HOTEL LUCIA", "Total: $438.00"]), "hotel-lucia-2026-11-03.pdf", A)["entry_id"]
    ledger.update_entry(h, {"vendor": "=HYPERLINK(\"http://x\")"}, A)
    ledger.ingest(make_image("lyft"), "lyft_2026-11-03_38.12.jpg", A)
    ledger.add_line("missing", {"date": "2026-11-04", "amount": "18.00", "vendor": "Garage",
                                "missing_reason": "No receipt printed"}, A)
    for l in projects.get_project(project["id"])["lines"]:
        ledger.verify_entry(l["id"], owner, A)
    projects.submit_project(project["id"], owner, A)
    pdf, seal, p, lines, n = packet.build_pdf(project["id"])
    r = PdfReader(io.BytesIO(pdf))
    assert len(r.pages) == n and [o.title for o in r.outline[1]][:1][0].startswith("REC-001")
    text = "".join(pg.extract_text() or "" for pg in r.pages)
    assert "REC-002 — Page 1 of 1" in text.replace("—", "—") or "REC-002 - Page 1 of 1" in text
    assert "Missing receipt declaration" in text
    links = [a for pg in r.pages[:2] for a in (pg.get("/Annots") or [])]
    assert links, "summary rows should link to their pages"
    path, seal2, p, pdf_sha, zip_sha, pages, _ = packet.build_zip(project["id"])
    data = open(path, "rb").read()
    z = zipfile.ZipFile(io.BytesIO(data))
    names = z.namelist()
    assert any(re.fullmatch(r"documents/\d{4}-\d{2}-\d{2}_[A-Za-z0-9]+_\d+\.\d{2}_REC-001\.\w+", n) for n in names), names
    assert "ledger.xlsx" in names
    assert "'=HYPERLINK" in z.read("ledger.csv").decode()
    from openpyxl import load_workbook
    ws = load_workbook(io.BytesIO(z.read("ledger.xlsx"))).active
    assert ws["C2"].data_type == "s" and ws["C2"].value.startswith("=HYPERLINK")
    v = packet.verify_zip(data)
    assert v["ok"] and v["seal"] == seal and v["known_version"]["version"] == 1
    bad = io.BytesIO()
    with zipfile.ZipFile(bad, "w") as out:
        for n in names:
            body = z.read(n)
            if "_REC-002." in n:
                body += b"tampered"
            out.writestr(n, body)
    assert not packet.verify_zip(bad.getvalue())["ok"]


def test_stored_packet_job_and_download_tokens(app_db, owner, project):
    from receipt_ledger import jobs
    e = ledger.ingest(make_image("a"), "2026-11-03_shop_10.00.jpg", A)["entry_id"]
    ledger.verify_entry(e, owner, A)
    projects.submit_project(project["id"], owner, A)
    assert jobs.run_pending() >= 1
    pk = projects.get_project(project["id"])["packets"][0]
    assert pk["status"] == "ready" and pk["pdf_pages"] >= 2
    tok = packet.download_token(pk["id"], "pdf")
    org, pid, kind = packet.check_token(tok)
    assert (org, pid, kind) == (1, pk["id"], "pdf")
    with pytest.raises(ledger.Forbidden):
        packet.check_token(tok[:-1] + ("0" if tok[-1] != "0" else "1"))
    data, name, mime = packet.packet_file(pk["id"], "pdf")
    assert data[:4] == b"%PDF" and name.endswith("_v1_packet.pdf")


def test_split_multi_receipt_pdf(app_db, owner, project):
    pdf = make_pdf_pages([["ACME HARDWARE", "2026-11-03", "Total: $12.00"], ["BLUE CAB", "2026-11-04", "Total: $30.00"],
                          ["continued: items list"], ["FIGMA", "2026-11-05", "Total: $45.00"]])
    e = ledger.ingest(pdf, "scan-batch.pdf", A)["entry_id"]
    s = splitter.suggest(e)
    assert s["groups"] == [[0], [1, 2], [3]] and s["source"] == "text"
    out = splitter.split(e, s["groups"], A)
    assert len(out["created"]) == 2
    got = [ledger.get_entry(i) for i in [e, *out["created"]]]
    assert [g["pages"] for g in got][1] == [{"file_sha": got[0]["file_sha"], "page": 1},
                                            {"file_sha": got[0]["file_sha"], "page": 2}]
    assert all(g["status"] != "dup" for g in got) and [g["rec"] for g in got] == ["REC-001", "REC-002", "REC-003"]
    with pytest.raises(ledger.LedgerError):
        splitter.split(e, [[0], [0]], A)


def test_formula_safe_csv_and_pdf_page_cap(app_db, owner, project):
    assert packet.cell_safe("=1+2") == "'=1+2" and packet.cell_safe("-12.50") == "-12.50"
    with pytest.raises(ledger.LedgerError, match="limit is 50"):
        ledger.ingest(make_pdf_pages(51), "statement.pdf", A)
    from receipt_ledger import vault
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("bomb.txt", b"0" * 20_000_000)
    with pytest.raises(vault.RejectedFile, match="expands"):
        vault.unzip_safely(buf.getvalue())


def test_card_numbers_masked_in_text(app_db, owner, project):
    from receipt_ledger import vault
    assert vault.mask_cards("VISA 4111 1111 1111 1111 thanks") == "VISA •••• 1111 thanks"
    assert vault.mask_cards("Order 1234567890123") == "Order 1234567890123"  # not a card (fails Luhn)


def test_secrets_go_to_keychain_when_available(app_db, owner):
    from receipt_ledger import secrets_store

    class Fake:
        store = {}

        def set_password(self, s, a, v):
            self.store[(s, a)] = v

        def get_password(self, s, a):
            return self.store.get((s, a))

        def delete_password(self, s, a):
            self.store.pop((s, a), None)

    with db.tx(app_db):
        db.set_setting("ai_key", "plain-before-keychain", app_db)
    secrets_store._override = Fake()
    if app_db.pg:   # hosted: secrets stay in the organization's own rows, never in a machine-wide keychain
        try:
            assert db.move_secrets_to_keychain(app_db) == 0 and not Fake.store
        finally:
            secrets_store._override = None
        return
    try:
        assert db.move_secrets_to_keychain(app_db) == 1
        raw = app_db.execute("SELECT value FROM settings WHERE key='ai_key'").fetchone()["value"]
        assert "plain-before-keychain" not in raw and db.get_setting("ai_key", app_db) == "plain-before-keychain"
    finally:
        secrets_store._override = None


def test_v1_database_converts_to_v2(tmp_path):
    """A real data folder made by the v1 app converts in place: ids, history and the audit chain survive."""
    from pathlib import Path
    home = tmp_path / "v1"
    with zipfile.ZipFile(Path(__file__).parent / "fixtures" / "v1_home.zip") as z:
        z.extractall(home)
    c = db.configure(home, url="")
    from receipt_ledger import migrate
    assert c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"] == str(migrate.latest())
    assert list((home / "backups").glob("before-v2-*.db"))
    assert audit.verify()["ok"]
    ps = {p["title"]: p for p in projects.list_projects()}
    v1 = projects.get_project(ps["Portland onsite (v1)"]["id"])
    assert v1["status"] == "approved_locked" and v1["paid_cents"] == 30000
    assert [l["rec"] for l in v1["items"]][:2] == ["REC-001", "REC-002"]
    hotel = next(l for l in v1["items"] if l["vendor"] == "Hotel Lucia")
    assert hotel["total_cents"] == 43800 and sum(a["amount_cents"] for a in hotel["allocations"]) == 43800
    cafe = next(l for l in v1["items"] if l["vendor"] == "Cafe Paris")
    assert cafe["currency"] == "EUR" and cafe["total_cents"] == 2000 and cafe["fx_rate"] == "1.08"
    assert any(l["status"] == "dup" for l in v1["items"])
    assert projects.get_project(ps["Draft claim (v1)"]["id"])["status"] == "draft"
    zpath, *_ = packet.build_zip(v1["id"])
    assert packet.verify_zip(open(zpath, "rb").read())["ok"]
    assert len(reconcile.summary()["matched"]) == 1
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("DELETE FROM audit_events")
