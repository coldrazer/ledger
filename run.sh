#!/usr/bin/env bash
# Start Receipt Ledger: creates a private Python environment on first run, then opens the app.
set -euo pipefail
cd "$(dirname "$0")"
PY=""
for c in python3.13 python3.12 python3.11 python3.10 python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then PY="$c"; break; fi
done
if [ -z "$PY" ]; then
  echo "Receipt Ledger needs Python 3.10 or newer. On a Mac:  brew install python@3.12"; exit 1
fi
if [ ! -x .venv/bin/python ]; then "$PY" -m venv .venv; fi
HASH="$(shasum requirements.lock 2>/dev/null || sha1sum requirements.lock)"
if [ ! -f .venv/.req-hash ] || [ "$(cat .venv/.req-hash)" != "$HASH" ]; then
  .venv/bin/python -m pip install -q --upgrade pip
  .venv/bin/python -m pip install -q --require-hashes --no-deps -r requirements.lock
  echo "$HASH" > .venv/.req-hash
fi
exec .venv/bin/python rl.py serve --open "$@"
