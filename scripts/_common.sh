# Shared by the duty scripts: find Python and the app, log to $RL_HOME/logs, run steps and remember failures.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
PY="${RL_PYTHON:-$( [ -x "$ROOT/.venv/bin/python" ] && echo "$ROOT/.venv/bin/python" || command -v python3 )}"
RL_HOME="${RL_HOME:-$HOME/ReceiptLedger}"
export RL_HOME
LOGDIR="$RL_HOME/logs"
mkdir -p "$LOGDIR"
LOG="$LOGDIR/$(basename "$0" .sh)-$(date +%Y%m%d-%H%M%S).log"
FAILED=0

rl() { (cd "$ROOT" && "$PY" -m receipt_ledger "$@"); }

step() {   # step "what it is" command args...
  local what="$1"; shift
  printf '\n== %s  (%s)\n' "$what" "$(date '+%Y-%m-%d %H:%M:%S')" | tee -a "$LOG"
  if "$@" >>"$LOG" 2>&1; then
    echo "   ok" | tee -a "$LOG"
  else
    echo "   FAILED (exit $?) — see $LOG" | tee -a "$LOG"
    FAILED=1
  fi
}

finish() {
  find "$LOGDIR" -name '*.log' -mtime +90 -delete 2>/dev/null || true
  if [ "$FAILED" = 1 ]; then echo "Some steps failed. Log: $LOG"; exit 1; fi
  echo "All done. Log: $LOG"
}
