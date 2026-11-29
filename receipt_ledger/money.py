"""Money as integer cents. Exchange and mileage rates are integer micros (rate x 1,000,000).

Nothing in the ledger is ever a float: amounts are parsed from text into cents, multiplied with Decimal and
rounded half-up once, and splits hand out every cent (largest remainder), so totals always tie."""
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

MICRO = 1_000_000
_CLEAN = re.compile(r"[^\d.\-]")


class MoneyError(ValueError):
    pass


def to_cents(v, *, allow_negative=False) -> int | None:
    """'12.5' -> 1250, '$1,234.56' -> 123456, 12.345 -> 1235 (half-up), None/'' -> None."""
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        raise MoneyError("Not an amount")
    if isinstance(v, int):
        d = Decimal(v)
    else:
        s = str(v).strip()
        neg = s.startswith("(") and s.endswith(")")
        s = _CLEAN.sub("", s)
        if s in ("", "-", ".", "-."):
            raise MoneyError(f"'{v}' isn't an amount")
        try:
            d = Decimal(s)
        except InvalidOperation as exc:
            raise MoneyError(f"'{v}' isn't an amount") from exc
        if neg:
            d = -d
    cents = int((d * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    if cents < 0 and not allow_negative:
        raise MoneyError("Amounts can't be negative")
    return cents


def from_cents(c: int | None) -> str:
    """1250 -> '12.50' (exact, no float)."""
    if c is None:
        return ""
    sign = "-" if c < 0 else ""
    c = abs(int(c))
    return f"{sign}{c // 100}.{c % 100:02d}"


def fmt(c: int | None, currency: str = "USD") -> str:
    """Display form with thousands separators and a symbol for the common currencies."""
    if c is None:
        return ""
    sym = {"USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "CAD": "CA$", "AUD": "A$", "MXN": "MX$"}.get(currency)
    s = from_cents(abs(c))
    whole, frac = s.split(".")
    whole = f"{int(whole):,}"
    body = f"{sym}{whole}.{frac}" if sym else f"{whole}.{frac} {currency}"
    return ("-" if c < 0 else "") + body


def to_micros(v) -> int | None:
    """An exchange or mileage rate: '0.725' -> 725000."""
    if v is None or v == "":
        return None
    try:
        d = Decimal(str(v).strip())
    except InvalidOperation as exc:
        raise MoneyError(f"'{v}' isn't a rate") from exc
    if d < 0:
        raise MoneyError("Rates can't be negative")
    return int((d * MICRO).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def micros_str(m: int | None) -> str:
    if m is None:
        return ""
    d = (Decimal(int(m)) / MICRO).normalize()
    s = format(d, "f")
    return s


def mul_rate(cents: int, rate_micros: int) -> int:
    """Convert or scale an amount by a rate, rounding half-up once."""
    d = Decimal(int(cents)) * Decimal(int(rate_micros)) / MICRO
    return int(d.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def qty_times_rate(qty_milli: int, rate_micros: int) -> int:
    """Miles (or days) in thousandths times a per-unit rate in micros -> cents.
    120.5 miles x $0.725 = 120500 milli x 725000 micros -> 8736 cents ($87.36)."""
    d = Decimal(int(qty_milli)) / 1000 * Decimal(int(rate_micros)) / MICRO * 100
    return int(d.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def to_milli(v) -> int | None:
    """A quantity like miles or days: '120.5' -> 120500."""
    if v is None or v == "":
        return None
    try:
        d = Decimal(str(v).strip())
    except InvalidOperation as exc:
        raise MoneyError(f"'{v}' isn't a number") from exc
    if d < 0:
        raise MoneyError("Can't be negative")
    return int((d * 1000).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def milli_str(m: int | None) -> str:
    if m is None:
        return ""
    return format((Decimal(int(m)) / 1000).normalize(), "f")


def split_evenly(total: int, parts: int) -> list[int]:
    """$100.00 in 3 -> [3334, 3333, 3333]. Every cent is assigned."""
    if parts <= 0:
        return []
    base, extra = divmod(int(total), parts)
    return [base + (1 if i < extra else 0) for i in range(parts)]


def split_by_weights(total: int, weights: list) -> list[int]:
    """Largest-remainder apportionment: the parts always add up to exactly `total`."""
    ws = [Decimal(str(w)) for w in weights]
    s = sum(ws)
    if s <= 0:
        return split_evenly(total, len(ws))
    raw = [Decimal(int(total)) * w / s for w in ws]
    floors = [int(r) for r in raw]
    short = int(total) - sum(floors)
    order = sorted(range(len(raw)), key=lambda i: (raw[i] - floors[i], -i), reverse=True)
    for i in order[:short]:
        floors[i] += 1
    return floors


def check_math(subtotal, tax, tip, fee, total) -> tuple[str, int | None]:
    """Does subtotal + tax + tip + fees = total? Returns ('ok'|'mismatch'|'incomplete', difference in cents)."""
    if total is None or subtotal is None:
        return "incomplete", None
    diff = int(total) - (int(subtotal) + int(tax or 0) + int(tip or 0) + int(fee or 0))
    return ("ok" if diff == 0 else "mismatch"), diff
