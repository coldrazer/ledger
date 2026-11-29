"""Daily exchange rates (spec items 14 and 75). The European Central Bank publishes one reference rate per
currency per business day, against the euro; any pair is the ratio of two of them. Rates are cached in the
fx_rates table, so a line dated last March converts at last March's rate, offline, every time.

`rl fx refresh` downloads the full history (one small ZIP); `rl fx import <file>` loads a saved copy. A rate
someone types for a day (source 'manual') wins over the ECB rate for that day."""
import csv
import io
import zipfile
from datetime import date as Date
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from . import db, money

ECB_HISTORY = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip"
LOOKBACK_DAYS = 7  # weekends and holidays use the latest earlier business day


class FXError(RuntimeError):
    pass


def import_ecb(data: bytes | str, c=None) -> int:
    """Load the ECB history CSV (or the ZIP it ships in). Returns the number of rates stored."""
    c = c or db.conn()
    if isinstance(data, bytes) and data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
            data = z.read(name)
    text = data.decode("utf-8-sig") if isinstance(data, bytes) else data
    rows = csv.reader(io.StringIO(text))
    header = [h.strip() for h in next(rows)]
    n = 0
    now = db.now()
    with db.tx(c):
        for row in rows:
            if not row or not row[0].strip():
                continue
            day = row[0].strip()
            for cur, val in zip(header[1:], row[1:]):
                val = (val or "").strip()
                if not cur or not val or val.upper() == "N/A":
                    continue
                try:
                    micros = money.to_micros(val)
                except money.MoneyError:
                    continue
                if not micros:
                    continue
                c.execute("INSERT INTO fx_rates(day,base,quote,rate_micros,source,fetched_at) VALUES(?,?,?,?,?,?) "
                          "ON CONFLICT(day, base, quote, source) DO UPDATE SET rate_micros=excluded.rate_micros, "
                          "fetched_at=excluded.fetched_at", (day, "EUR", cur, micros, "ecb", now))
                n += 1
    return n


def refresh(c=None, timeout=30) -> int:
    """Download the ECB history and store it. Needs internet access."""
    import httpx
    try:
        r = httpx.get(ECB_HISTORY, timeout=timeout, follow_redirects=True)
        r.raise_for_status()
    except Exception as e:
        raise FXError(f"Couldn't download exchange rates from the ECB ({e}).") from e
    return import_ecb(r.content, c)


def set_manual(day: str, currency: str, base: str, rate, c=None):
    """A rate typed by a person: 1 `currency` = `rate` `base` on `day`."""
    c = c or db.conn()
    micros = money.to_micros(rate)
    if not micros:
        raise FXError("Enter a rate above zero.")
    with db.tx(c):
        c.execute("INSERT INTO fx_rates(day,base,quote,rate_micros,source,fetched_at) VALUES(?,?,?,?,'manual',?) "
                  "ON CONFLICT(day, base, quote, source) DO UPDATE SET rate_micros=excluded.rate_micros",
                  (day, currency.upper(), base.upper(), micros, db.now()))
    return micros


def _eur(c, quote, day):
    if quote == "EUR":
        return day, Decimal(1)
    start = (Date.fromisoformat(day) - timedelta(days=LOOKBACK_DAYS)).isoformat()
    r = c.execute("SELECT day, rate_micros FROM fx_rates WHERE base='EUR' AND quote=? AND source='ecb' AND day<=? "
                  "AND day>=? ORDER BY day DESC LIMIT 1", (quote, day, start)).fetchone()
    return (r["day"], Decimal(r["rate_micros"]) / money.MICRO) if r else (None, None)


def lookup(currency: str, base: str, day: str, c=None):
    """{'rate_micros', 'day', 'source'} to convert 1 unit of `currency` into `base` on `day`, or None."""
    c = c or db.conn()
    currency, base = (currency or "").upper(), (base or "").upper()
    if not currency or not base or not day:
        return None
    if currency == base:
        return {"rate_micros": money.MICRO, "day": day, "source": "same"}
    m = c.execute("SELECT day, rate_micros FROM fx_rates WHERE source='manual' AND base=? AND quote=? AND day=?",
                  (currency, base, day)).fetchone()
    if m:
        return {"rate_micros": m["rate_micros"], "day": m["day"], "source": "manual"}
    try:
        d1, eur_cur = _eur(c, currency, day)
        d2, eur_base = _eur(c, base, day)
    except ValueError:
        return None
    if not eur_cur or not eur_base:
        return None
    rate = (eur_base / eur_cur * money.MICRO).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return {"rate_micros": int(rate), "day": min(d for d in (d1, d2) if d), "source": "ecb"}


def coverage(c=None) -> dict:
    c = c or db.conn()
    r = c.execute("SELECT min(day) AS first, max(day) AS last, count(*) AS n FROM fx_rates WHERE source='ecb'").fetchone()
    return {"first": r["first"], "last": r["last"], "rates": r["n"]}
