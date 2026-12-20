#!/usr/bin/env bash
# Fetch the research/news signal on an operator workstation.
#
# The cluster and Pi units for this fetcher (deploy/research-signal.service) are
# not installed on the inspected nodes, so nothing was producing a research
# signal at all: the only payload on disk was a Fear & Greed snapshot from
# 2026-05-02 and the append-only news store did not exist. This wrapper runs the
# same fetcher here, with both providers and the news store enabled, so the
# immutable news history starts accumulating now and can be joined point-in-time
# into the next dated training snapshot.
#
# It writes only inside this checkout (git-ignored paths) and installs nothing
# on any other host.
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

# Defaults match the bot and the watch: the canonical signal the bot loads and
# the append-only store src.news_item_store replays. Override in the unit's
# EnvironmentFile to point at another checkout. The TRADING_RESEARCH_* names are
# the ones deploy/research-watch.env.example documents and the watch unit reads,
# so both units in a pair always agree on the same files; the fetch-specific
# names win when both are set.
SIGNAL_FILE="${RESEARCH_SIGNAL_FILE:-${TRADING_RESEARCH_SIGNAL_PATH:-$ROOT_DIR/data/research_signal_latest.json}}"
NEWS_STORE="${RESEARCH_NEWS_STORE_PATH:-${TRADING_RESEARCH_NEWS_STORE_PATH:-$ROOT_DIR/data/research_news_items.jsonl}}"
PROVIDERS="${RESEARCH_PROVIDERS:-fng,news}"
OUT_DIR="${RESEARCH_FETCH_OUT_DIR:-$ROOT_DIR/results/research_fetch}"
STATUS_FILE="${RESEARCH_FETCH_STATUS_FILE:-$OUT_DIR/latest_status.env}"
mkdir -p "$OUT_DIR" "$(dirname "$SIGNAL_FILE")" "$(dirname "$NEWS_STORE")"
STARTED_UNIXTIME="$(date -u +%s)"

# ``src.task_status`` documents the contract: every scheduled wrapper publishes
# its marker after **every** attempt, success or failure, because a stale marker
# is indistinguishable from a healthy one. ``fetch_research_signal.py`` writes no
# marker of its own, so this wrapper owns it - unlike the watch wrappers, whose
# CLI already publishes the richer watch marker and which therefore only keep a
# fallback for a wrapper that dies before the CLI runs. The context keys record
# which files this attempt used, so a moved EnvironmentFile cannot silently
# redirect the feed.
write_status() {
  local exit_code="$1"
  local finished_unixtime temporary_path
  finished_unixtime="$(date -u +%s)"
  temporary_path="${STATUS_FILE}.tmp.$$"
  {
    printf 'exit_code=%s\n' "$exit_code"
    printf 'started_unixtime=%s\n' "$STARTED_UNIXTIME"
    printf 'finished_unixtime=%s\n' "$finished_unixtime"
    printf 'signal_path=%s\n' "$SIGNAL_FILE"
    printf 'news_store_path=%s\n' "$NEWS_STORE"
    printf 'providers=%s\n' "$PROVIDERS"
  } > "$temporary_path"
  chmod 0644 "$temporary_path" 2>/dev/null || true
  mv -f "$temporary_path" "$STATUS_FILE"
}
trap 'write_status $?' EXIT

PYTHONPATH="$ROOT_DIR" "$PYTHON_CMD" "$ROOT_DIR/scripts/fetch_research_signal.py" \
  --output "$SIGNAL_FILE" \
  --news-store "$NEWS_STORE" \
  --providers "$PROVIDERS"
