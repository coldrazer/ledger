#!/usr/bin/env bash
# Weekly duties.
#   1. refresh exchange rates (ECB)
#   2. corrections report: where people had to fix what Gemini read
#   3. benchmark: the synthetic golden set (and bench/real if you've added receipts), gated against the baseline
#   4. usage and spend for the week
#   5. known vulnerabilities in the locked dependencies (needs pip-audit: pip install pip-audit)
source "$(dirname "${BASH_SOURCE[0]}")/_common.sh"
step "Refresh exchange rates"        rl fx refresh
step "Corrections (last 7 days)"     rl corrections --days 7
GOLD="$ROOT/bench/golden"; BASE="$ROOT/bench/baseline.json"
[ -f "$GOLD/expected.json" ] || step "Make the synthetic golden set" rl bench make --out "$GOLD"
READER="simulated"; [ -n "${GEMINI_API_KEY:-}" ] && READER="gemini"
if [ -f "$BASE" ]; then
  step "Benchmark ($READER) against the baseline" rl bench run --set "$GOLD" --reader "$READER" --gate "$BASE"
else
  step "Benchmark ($READER), saving the first baseline" rl bench run --set "$GOLD" --reader "$READER" --save-baseline "$BASE"
fi
[ -f "$ROOT/bench/real/expected.json" ] && step "Benchmark on your real receipts" rl bench run --set "$ROOT/bench/real" --reader "$READER"
step "Usage this week"               rl usage --days 7
if command -v pip-audit >/dev/null; then
  step "Known vulnerabilities (Python, locked versions)" pip-audit --strict --disable-pip -r "$ROOT/requirements.lock"
  [ -f "$ROOT/requirements-hosted.lock" ] && step "Known vulnerabilities (hosted image)" \
    pip-audit --strict --disable-pip -r "$ROOT/requirements-hosted.lock"
else
  echo "  (skipped the vulnerability check: pip install pip-audit to add it)"
fi
finish
