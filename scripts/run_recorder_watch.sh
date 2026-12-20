#!/usr/bin/env bash
# Read-only market recorder watch for an operator workstation.
#
# This wrapper exists so a systemd user unit needs only one ExecStart path: it
# resolves its own repository root, picks the release Python and keeps the
# recorder host out of the unit file. It installs nothing on the recorder node
# and only ever reads over SSH.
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

OUT_DIR="${RECORDER_WATCH_OUT_DIR:-$ROOT_DIR/results/recorder_watch}"
STATUS_FILE="${RECORDER_WATCH_STATUS_FILE:-$OUT_DIR/latest_status.env}"
mkdir -p "$OUT_DIR"
STARTED_UNIXTIME="$(date -u +%s)"

# The watch writes its own detailed marker. This fallback only fires when the
# watch never got that far - a missing interpreter or a crashed process - so a
# dead watch is still distinguishable from a watch that never ran.
write_fallback_status() {
  local exit_code="$1"
  local finished_unixtime temporary_path
  if [[ -f "$STATUS_FILE" ]]; then
    return 0
  fi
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
trap 'write_fallback_status $?' EXIT

PYTHONPATH="$ROOT_DIR" "$PYTHON_CMD" "$ROOT_DIR/scripts/check_recorder_health.py" \
  --report-file "$STATUS_FILE"
