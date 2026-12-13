#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [[ -n "${PYTHON_BIN:-}" ]]; then
  PYTHON_CMD="$PYTHON_BIN"
elif [[ -x "$ROOT_DIR/.venv/bin/python" ]]; then
  PYTHON_CMD="$ROOT_DIR/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PYTHON_CMD="$(command -v python3)"
else
  echo "ERROR: No Python found. Set PYTHON_BIN or install python3." >&2
  exit 127
fi

OUT_DIR="${DAILY_READINESS_OUT_DIR:-$ROOT_DIR/results/daily_readiness}"
STATUS_FILE="${DAILY_READINESS_STATUS_FILE:-$OUT_DIR/latest_status.env}"
mkdir -p "$OUT_DIR"
STARTED_UNIXTIME="$(date -u +%s)"

write_status() {
  local exit_code="$1"
  local finished_unixtime temporary_path
  finished_unixtime="$(date -u +%s)"
  temporary_path="${STATUS_FILE}.tmp.$$"
  {
    printf 'exit_code=%s\n' "$exit_code"
    printf 'started_unixtime=%s\n' "$STARTED_UNIXTIME"
    printf 'finished_unixtime=%s\n' "$finished_unixtime"
  } > "$temporary_path"
  chmod 0644 "$temporary_path" 2>/dev/null || true
  mv -f "$temporary_path" "$STATUS_FILE"
}

trap 'write_status $? ' EXIT

TS="$(date -u +%Y%m%d_%H%M%S)"
OUT_JSON="$OUT_DIR/readiness_${TS}.json"
OUT_TXT="$OUT_DIR/readiness_${TS}.txt"
LATEST_JSON="$OUT_DIR/latest_readiness.json"
LATEST_TXT="$OUT_DIR/latest_readiness.txt"

PYTHONPATH="$ROOT_DIR" "$PYTHON_CMD" "$ROOT_DIR/scripts/daily_readiness_report.py" \
  --output-json "$OUT_JSON" \
  --output-txt "$OUT_TXT"

cp "$OUT_JSON" "$LATEST_JSON"
cp "$OUT_TXT" "$LATEST_TXT"
echo "Daily readiness ready: $LATEST_TXT"
