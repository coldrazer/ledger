// Money is integer cents end to end. Parsing works on the digits as text (never via floats), so "19.99"
// is exactly 1999 and the parts of a split always add up.

export function toCents(input: string | number | null | undefined): number | null {
  if (input === null || input === undefined) return null;
  if (typeof input === "number") return Math.round(input * 100);
  let s = input.trim();
  if (!s) return null;
  const neg = /^\(.*\)$/.test(s) || s.startsWith("-");
  s = s.replace(/[^\d.,]/g, "");
  if (/,\d{2}$/.test(s) && !s.includes(".")) s = s.replace(/\./g, "").replace(",", ".");
  s = s.replace(/,/g, "");
  if (!/^\d*(\.\d*)?$/.test(s) || s === "" || s === ".") return NaN;
  const [whole, frac = ""] = s.split(".");
  const f3 = (frac + "000").slice(0, 3);
  let cents = Number(whole || "0") * 100 + Number(f3.slice(0, 2));
  if (Number(f3[2]) >= 5) cents += 1; // half up, like the server
  return neg ? -cents : cents;
}

export function centsInput(c: number | null | undefined): string {
  if (c === null || c === undefined) return "";
  const neg = c < 0; const a = Math.abs(c);
  return `${neg ? "-" : ""}${Math.floor(a / 100)}.${String(a % 100).padStart(2, "0")}`;
}

const fmts = new Map<string, Intl.NumberFormat>();
export function fmt(c: number | null | undefined, currency = "USD"): string {
  if (c === null || c === undefined) return "—";
  let f = fmts.get(currency);
  if (!f) { try { f = new Intl.NumberFormat(undefined, { style: "currency", currency }); } catch { f = new Intl.NumberFormat(undefined, { minimumFractionDigits: 2 }); } fmts.set(currency, f); }
  // Intl takes a float; dividing an integer number of cents by 100 is exact enough for display (no arithmetic follows).
  // a true minus sign for negatives and discrepancies (spec 121.3)
  return f.format(c / 100).replace(/-/g, "\u2212");
}

export function splitEvenly(total: number, parts: number): number[] {
  const base = Math.floor(total / parts), extra = total - base * parts;
  return Array.from({ length: parts }, (_, i) => base + (i < extra ? 1 : 0));
}
