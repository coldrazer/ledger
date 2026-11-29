#!/usr/bin/env bash
# Put the duty scripts on a timer with cron (macOS and Linux):  schedule.sh show | install | remove
#   daily 07:40, weekly Monday 08:10, monthly on the 1st at 08:40 (local time)
set -eu
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TAG="# receipt-ledger duties"
LINES="40 7 * * * $HERE/daily.sh >/dev/null 2>&1 $TAG
10 8 * * 1 $HERE/weekly.sh >/dev/null 2>&1 $TAG
40 8 1 * * $HERE/monthly.sh >/dev/null 2>&1 $TAG"
case "${1:-show}" in
  show)    echo "$LINES" ;;
  install) ( crontab -l 2>/dev/null | grep -v "$TAG" || true; echo "$LINES" ) | crontab - && echo "Installed:" && echo "$LINES" ;;
  remove)  ( crontab -l 2>/dev/null | grep -v "$TAG" || true ) | crontab - && echo "Removed." ;;
  *)       echo "usage: $0 show|install|remove"; exit 2 ;;
esac
