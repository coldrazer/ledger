#!/usr/bin/env bash
# Monthly duties.
#   1. a full restore drill
#   2. retention: preview, and remove only with --apply (what your retention settings say may go)
#   3. promote the month's hardest corrections into bench/real (real receipts: keep that folder private)
#   4. usage for the month
#   monthly.sh [--apply-retention]
source "$(dirname "${BASH_SOURCE[0]}")/_common.sh"
step "Full restore drill"            rl restore-drill --full
if [ "${1:-}" = "--apply-retention" ]; then
  step "Retention (removing)"        rl retention --apply
else
  step "Retention preview (pass --apply-retention to remove)" rl retention
fi
step "Promote hard corrections into bench/real" rl corrections --days 31 --promote "$ROOT/bench/real" --top 25
step "Usage this month"              rl usage --days 31
finish
