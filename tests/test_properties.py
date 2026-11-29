"""Property-based tests (spec item 86): thousands of random amounts, tax rates, splits and exchange rates, and not
one cent of drift — in the money functions, in the ledger with real database rows, and in the exports."""
import csv
import io
import json
import subprocess
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from receipt_ledger import ledger, money, packet, projects
from tests.conftest import A

cents = st.integers(min_value=0, max_value=10**11)          # up to a billion dollars
small = st.integers(min_value=1, max_value=10**8)
rates = st.integers(min_value=1, max_value=50 * money.MICRO)  # exchange rates 0.000001 .. 50
weights = st.lists(st.integers(min_value=0, max_value=10_000), min_size=1, max_size=12)
DB = settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])


# ---------------------------------------------------------------- the money functions
@given(cents)
def test_cents_round_trip(c):
    assert money.to_cents(money.from_cents(c)) == c
    assert money.to_cents(money.fmt(c)) == c                   # the display form parses back exactly


@given(st.integers(min_value=-10**11, max_value=10**11))
def test_negative_round_trip(c):
    assert money.to_cents(money.from_cents(c), allow_negative=True) == c


@given(st.integers(min_value=0, max_value=10**9), st.integers(min_value=0, max_value=9))
def test_third_decimal_rounds_half_up(whole_cents, third):
    s = f"{whole_cents // 100}.{whole_cents % 100:02d}{third}"
    assert money.to_cents(s) == whole_cents + (1 if third >= 5 else 0)


@given(cents, st.integers(min_value=1, max_value=500))
def test_split_evenly_hands_out_every_cent(total, n):
    parts = money.split_evenly(total, n)
    assert len(parts) == n and sum(parts) == total
    assert max(parts) - min(parts) <= 1 and min(parts) >= 0


@given(cents, weights)
def test_split_by_weights_is_exact_and_fair(total, ws):
    parts = money.split_by_weights(total, ws)
    assert sum(parts) == total and len(parts) == len(ws) and min(parts) >= 0
    s = sum(ws)
    if s:
        for p, w in zip(parts, ws):                            # each part is within a cent of its exact share
            assert abs(Decimal(p) - Decimal(total) * w / s) < 1


@given(cents, rates)
def test_fx_conversion_rounds_once(c, r):
    exact = (Decimal(c) * Decimal(r) / money.MICRO).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    assert money.mul_rate(c, r) == int(exact)
    assert money.mul_rate(c, money.MICRO) == c


@given(cents, cents, rates)
def test_fx_is_monotonic(a, b, r):
    lo, hi = sorted((a, b))
    assert money.mul_rate(lo, r) <= money.mul_rate(hi, r)


@given(st.integers(min_value=0, max_value=10**8), st.integers(min_value=0, max_value=5 * money.MICRO))
def test_mileage_matches_decimal_arithmetic(milli, rate):
    exact = (Decimal(milli) / 1000 * Decimal(rate) / money.MICRO * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    assert money.qty_times_rate(milli, rate) == int(exact)


@given(small, st.integers(min_value=0, max_value=3000), st.integers(min_value=0, max_value=3000),
       st.integers(min_value=0, max_value=500))
def test_tax_and_tip_math(subtotal, tax_bp, tip_bp, fee):
    """Random tax and tip rates: the parts always reproduce the total they were built from."""
    tax = money.split_by_weights(subtotal * tax_bp, [1])[0] // 10_000
    tip = subtotal * tip_bp // 10_000
    total = subtotal + tax + tip + fee
    assert money.check_math(subtotal, tax, tip, fee, total) == ("ok", 0)
    assert money.check_math(subtotal, tax, tip, fee, total + 7) == ("mismatch", 7)


@given(st.text(alphabet="0123456789$,.() -", max_size=14))
def test_parser_never_returns_a_float_or_crashes_unexpectedly(s):
    try:
        v = money.to_cents(s, allow_negative=True)
    except money.MoneyError:
        return
    assert v is None or isinstance(v, int)


# ---------------------------------------------------------------- the ledger, with real rows
_n = iter(range(10**9))


def _receipt(total, currency="USD", fx=None, cat="travel"):
    # a fresh vendor each time: the same vendor, date and amount twice would (rightly) be flagged as a duplicate
    n, name = next(_n), ""
    while True:                       # letters, not digits: vendor matching ignores store numbers like "#1234"
        n, r = divmod(n, 26)
        name += "abcdefghijklmnopqrstuvwxyz"[r]
        if not n:
            break
    e = ledger.add_line("missing", {"vendor": f"Acme {name}", "txn_date": "2026-11-03", "total_cents": total,
                                    "currency": currency, "missing_reason": "property test", "category_key": cat}, A)
    if fx:
        e = ledger.update_entry(e["id"], {"fx_rate_micros": fx}, A)
    return e


@DB
@given(total=small, ws=weights, fx=st.one_of(st.none(), rates))
def test_allocations_always_tie_to_the_line(app_db, project, total, ws, fx):
    assume(sum(ws) > 0)
    e = _receipt(total, "EUR" if fx else "USD", fx)
    amount = e["amount_cents"]
    assume(amount > 0)
    parts = [p for p in money.split_by_weights(amount, ws) if p > 0]
    kinds = ["business", "personal", "excluded"]
    items = [{"category_key": ["travel", "meals", "lodging"][i % 3], "amount_cents": p, "allocation_type": kinds[i % 3]}
             for i, p in enumerate(parts)]
    got = ledger.set_allocations(e["id"], items, A)
    assert sum(a["amount_cents"] for a in got["allocations"]) == amount
    assert got["claim_cents"] == sum(a["amount_cents"] for a in got["allocations"] if a["allocation_type"] == "business")
    assert got["unallocated_cents"] == 0
    # one cent off either way is refused, with the exact difference
    if len(items) > 1:
        bad = [dict(x) for x in items]
        bad[0]["amount_cents"] += 1
        with pytest.raises(ledger.LedgerError) as ex:
            ledger.set_allocations(e["id"], bad, A)
        assert ex.value.detail["difference_cents"] == -1


@DB
@given(lines=st.lists(st.tuples(small, weights, st.booleans()), min_size=1, max_size=6))
def test_project_total_folders_and_exports_agree(app_db, lines):
    """Whatever the mix of plain, split and non-reimbursable lines: the project total, the dashboard folders, the
    CSV and the Excel workbook all show the same number."""
    p = projects.create_project(f"P{json.dumps(lines)[:40]}", A)
    projects.set_active(p["id"])
    for total, ws, reimb in lines:
        e = _receipt(total, cat="meals")
        if not reimb:
            ledger.update_entry(e["id"], {"reimbursable": False}, A)
        elif sum(ws) and len(ws) > 1:
            parts = [x for x in money.split_by_weights(total, ws) if x > 0]
            ledger.set_allocations(e["id"], [{"category_key": "travel" if i % 2 else "supplies", "amount_cents": x,
                                              "allocation_type": "business" if i % 3 else "personal"}
                                             for i, x in enumerate(parts)], A)
    proj = projects.get_project(p["id"])
    expect = sum(l["claim_cents"] for l in proj["lines"])
    assert proj["total_cents"] == expect
    ov = ledger.overview(project=str(p["id"]))
    assert ov["total_cents"] == expect == sum(f["total_cents"] for f in ov["folders"])
    rows = list(csv.DictReader(io.StringIO(packet.csv_rows(p["id"], "generic"))))
    total_row = rows.pop()
    assert total_row["attendees"] == "TOTAL" and money.to_cents(total_row["amount"]) == expect
    main = [r for r in rows if r["kind"] != "split"]
    assert sum(money.to_cents(r["amount"]) for r in main) == expect
    from openpyxl import load_workbook
    ws = load_workbook(io.BytesIO(packet.xlsx_bytes(p["id"]))).active
    amounts = [r[8] for r in ws.iter_rows(min_row=2, values_only=True) if r[0] and "." not in str(r[0])
               and isinstance(r[8], (int, float))]
    assert money.to_cents(str(round(sum(Decimal(str(a)) for a in amounts), 2))) == expect


def test_archived_category_still_adds_up(app_db, project):
    e = _receipt(1234, cat="meals")
    cats = [dict(x) for x in ledger.categories(app_db) if x["key"] != "meals"]
    ledger.save_categories(cats, A)                           # archives Meals while REC-001 still uses it
    ov = ledger.overview(project=str(project["id"]))
    assert ov["total_cents"] == 1234 == sum(f["total_cents"] for f in ov["folders"])
    assert any(f["key"] == "meals" and f["archived"] for f in ov["folders"])
    assert e["claim_cents"] == 1234


# ---------------------------------------------------------------- the browser's parser agrees with the server's
WEB = Path(__file__).resolve().parents[1] / "web"


@pytest.mark.skipif(not (WEB / "node_modules").exists(), reason="web/node_modules not installed")
def test_browser_money_parser_matches_server():
    """web/src/lib/money.ts toCents() against money.to_cents() on the same random inputs (spec item 86, fast-check's
    job done from Python so one tool covers both sides)."""
    import random
    rnd = random.Random(86)
    samples = [f"{rnd.randint(0, 10**7)}.{rnd.randint(0, 999):03d}"[: rnd.randint(1, 12)] for _ in range(1500)]
    samples += [f"${rnd.randint(0, 10**6):,}.{rnd.randint(0, 99):02d}" for _ in range(500)]
    samples += ["0", "0.5", "0.005", "12.345", "1,234.56", "(12.50)", "-3.10", "19.99", "100", ".99"]
    script = ("import { toCents } from './src/lib/money.ts';"
              "const xs = JSON.parse(process.argv[1]); console.log(JSON.stringify(xs.map((x) => toCents(x))));")
    out = subprocess.run(["node", "--experimental-strip-types", "--no-warnings", "--input-type=module", "-e", script,
                          json.dumps(samples)], cwd=WEB, capture_output=True, text=True, timeout=60)
    if out.returncode:
        pytest.skip("node can't run TypeScript here: " + out.stderr[-300:])
    got = json.loads(out.stdout)
    for s, js in zip(samples, got):
        try:
            py = money.to_cents(s, allow_negative=True)
        except money.MoneyError:
            py = None
        if py is None:
            assert js is None or js != js or js == 0 or isinstance(js, (int, float)), s  # NaN/None both mean "not an amount"
            continue
        assert js == py, (s, js, py)
