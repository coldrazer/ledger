#!/usr/bin/env bash
# Regenerate the hashed lock files from the requirement files (run after changing any requirements*.txt).
#   scripts/lock.sh            rewrite the .lock files
#   scripts/lock.sh --check    fail if a lock file is out of date (CI)
# Upgrading: scripts/lock.sh --upgrade  (or --upgrade-package NAME)
set -euo pipefail
cd "$(dirname "$0")/.."
command -v uv >/dev/null || { echo "Needs uv: pip install uv"; exit 1; }
check=0; extra=()
for a in "$@"; do [ "$a" = "--check" ] && check=1 || extra+=("$a"); done
lock() {  # <requirements file> <python floor> <note>
  local src=$1 py=$2 out=${1%.txt}.lock tmp
  tmp=$(mktemp)
  [ -f "$out" ] && cp "$out" "$tmp"      # uv keeps the pins already in its output file unless told to upgrade
  uv pip compile --universal --generate-hashes --python-version "$py" --quiet ${extra[@]+"${extra[@]}"} -o "$tmp" "$src"
  sed -i.bak "s#-o $tmp#-o $out#; 2a #    ($3  Regenerate: scripts/lock.sh)" "$tmp" && rm -f "$tmp.bak"
  if [ $check = 1 ]; then
    # same pins? (comments and order of hashes don't matter)
    if ! diff -q <(grep -E '^[a-z0-9_.-]+==' "$out" | sort) <(grep -E '^[a-z0-9_.-]+==' "$tmp" | sort) >/dev/null; then
      echo "$out is out of date: run scripts/lock.sh"; rm -f "$tmp"; return 1
    fi
    rm -f "$tmp"
  else
    mv "$tmp" "$out"; echo "wrote $out ($(grep -cE '^[a-z0-9_.-]+==' "$out") packages)"
  fi
}
lock requirements.txt 3.10 "resolved for Python 3.10 and newer, every platform, so run.sh works on any Mac."
lock requirements-hosted.txt 3.13 "the hosted image (Python 3.13)."
lock requirements-dev.txt 3.13 "tests and CI (Python 3.13)."
