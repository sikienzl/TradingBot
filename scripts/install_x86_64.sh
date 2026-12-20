#!/usr/bin/env bash
# install_x86_64.sh
#
# One-shot installer for the Crypto Trading Bot on a normal 64-bit PC
# (README deployment option "Local computer"). Unlike scripts/install_pi.sh it
# installs no systemd units and touches no system service: it provisions a
# self-contained tree with a Python 3.12 virtual environment so the bot, the
# backtesting tooling and the optional analytics writer run from one directory.
#
# Usage:
#   bash install_x86_64.sh [VERSION] [INSTALL_DIR]
#
# Examples:
#   bash install_x86_64.sh                 # latest release into ./trading-bot
#   bash install_x86_64.sh v1.0.36 ~/bot   # specific version into ~/bot
#
# After installation:
#   1. Edit <INSTALL_DIR>/.env with your API keys and settings.
#   2. cd <INSTALL_DIR> && .venv/bin/python -m src.trading_bot
# ---------------------------------------------------------------------------
set -euo pipefail

GITHUB_REPO="sikienzl/TradingBot"

# Release Python floor. Kept in sync with "requires-python" in pyproject.toml
# by .github/scripts/tests/test_x86_64_package_manifest.py.
PYTHON_FLOOR_MINOR=12
# Pinned installer for the uv bootstrap (pinned version URL, no floating tag).
UV_VERSION="0.13.15"
UV_BIN=""

die()  { echo "ERROR: $*" >&2; exit 1; }
info() { echo "INFO:  $*"; }
ok()   { echo "OK:    $*"; }

# ── Architecture guard ────────────────────────────────────────────────────────
# This profile is the x86-64 workstation/server deployment. Every pinned
# dependency in requirements-x86_64.txt publishes a manylinux x86_64 wheel for
# CPython 3.12 and 3.13. Other architectures are supported by the repository,
# but they are separate release profiles with their own installer and their own
# requirement pins, so refuse rather than guess.
ARCH="$(uname -m)"
if [[ "$ARCH" != "x86_64" ]]; then
  die "This installer is the x86-64 profile, detected '${ARCH}'.
     On a 64-bit ARM board use scripts/install_pi.sh; on the two-node CM5
     cluster use the trading-cluster source archive and docker/ Dockerfiles."
fi

# ── Version and target directory ──────────────────────────────────────────────
VERSION="${1:-}"
INSTALL_DIR="${2:-./trading-bot}"
if [[ -z "$VERSION" ]]; then
  info "Fetching latest release tag from GitHub..."
  VERSION="$(curl -fsSL "https://api.github.com/repos/${GITHUB_REPO}/releases/latest" \
    | sed -n 's/.*"tag_name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -1)"
  [[ -n "$VERSION" ]] || die "Could not resolve the latest release tag. Pass a version explicitly."
fi
PACKAGE_NAME="trading-bot-x86_64-${VERSION}"
ARCHIVE_NAME="${PACKAGE_NAME}.tar.gz"
DOWNLOAD_URL="https://github.com/${GITHUB_REPO}/releases/download/${VERSION}/${ARCHIVE_NAME}"
SHA256_URL="${DOWNLOAD_URL}.sha256"

info "Installing Crypto Trading Bot ${VERSION} for ${ARCH} to ${INSTALL_DIR}"
info "Download: ${DOWNLOAD_URL}"

# ── Python provisioning with uv ───────────────────────────────────────────────
# The release floor is Python 3.12, while the interpreter that ships with the
# distribution can be older. uv provisions a standalone CPython for this
# architecture, so the profile does not depend on the system package set.
provision_uv() {
  if command -v uv >/dev/null 2>&1; then
    UV_BIN="$(command -v uv)"
    ok "Using existing uv: ${UV_BIN} ($("${UV_BIN}" --version))"
    return 0
  fi
  info "Installing pinned uv ${UV_VERSION} for ${ARCH} into ${INSTALL_DIR}/.tools..."
  local asset="uv-${ARCH}-unknown-linux-gnu.tar.gz"
  local base="https://github.com/astral-sh/uv/releases/download/${UV_VERSION}"
  local work
  work="$(mktemp -d)"
  # The sidecar names the upstream asset, so download under that exact name.
  curl -fsSL --retry 5 "${base}/${asset}.sha256" -o "${work}/${asset}.sha256"
  curl -fsSL --retry 5 --progress-bar "${base}/${asset}" -o "${work}/${asset}"
  (cd "$work" && sha256sum -c "${asset}.sha256")
  tar -xzf "${work}/${asset}" -C "$work"
  mkdir -p "${INSTALL_DIR}/.tools"
  install -m 0755 "${work}/uv-${ARCH}-unknown-linux-gnu/uv" "${INSTALL_DIR}/.tools/uv"
  rm -rf "$work"
  UV_BIN="${INSTALL_DIR}/.tools/uv"
  ok "uv installed at ${UV_BIN}"
}

# ── Download & verify archive ─────────────────────────────────────────────────
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

info "Downloading ${ARCHIVE_NAME}..."
curl -fSL --progress-bar "$DOWNLOAD_URL" -o "${TMP_DIR}/${ARCHIVE_NAME}"

if curl -fsSL "$SHA256_URL" -o "${TMP_DIR}/${ARCHIVE_NAME}.sha256" 2>/dev/null; then
  info "Verifying SHA-256 checksum..."
  (cd "$TMP_DIR" && sha256sum -c "${ARCHIVE_NAME}.sha256")
  ok "Checksum verified."
else
  echo "WARN: No checksum file available – proceeding without verification."
fi

# ── Extract & install ─────────────────────────────────────────────────────────
info "Extracting to ${INSTALL_DIR}..."
mkdir -p "$INSTALL_DIR"
tar -xzf "${TMP_DIR}/${ARCHIVE_NAME}" -C "$TMP_DIR"
# Keep an existing .env, journal and result tree from a previous install.
rsync -a \
  --exclude='.env' \
  --exclude='trade_journal.csv' \
  --exclude='results/' \
  --exclude='logs/' \
  --exclude='data/' \
  "${TMP_DIR}/${PACKAGE_NAME}/" "${INSTALL_DIR}/"
ok "Files installed to ${INSTALL_DIR}"

if [[ ! -f "${INSTALL_DIR}/.env" ]]; then
  cp "${INSTALL_DIR}/.env.example" "${INSTALL_DIR}/.env"
  echo "WARN: Created default .env from .env.example."
  echo "WARN: Edit ${INSTALL_DIR}/.env before starting the bot!"
fi

mkdir -p "${INSTALL_DIR}/logs" "${INSTALL_DIR}/results" "${INSTALL_DIR}/data"

# ── Python virtual environment ────────────────────────────────────────────────
VENV="${INSTALL_DIR}/.venv"
provision_uv
info "Creating Python ${PYTHON_FLOOR_MINOR}-floor virtual environment with uv..."
export UV_PYTHON_INSTALL_DIR="${INSTALL_DIR}/.uv-python"
export UV_CACHE_DIR="${INSTALL_DIR}/.uv-cache"
"${UV_BIN}" venv --python "3.12" "$VENV"
VENV_PYTHON_VERSION="$("${VENV}/bin/python" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')"
case "$VENV_PYTHON_VERSION" in
  3.12.*|3.13.*) ok "Virtual environment interpreter: Python ${VENV_PYTHON_VERSION}" ;;
  *) die "Virtual environment interpreter is Python ${VENV_PYTHON_VERSION}, but this release requires >= 3.${PYTHON_FLOOR_MINOR}." ;;
esac

pip_install_with_retry() {
  local req_file="$1"
  local attempt
  for attempt in 1 2 3; do
    # uv has no --retries/--timeout flags; the equivalent knobs are the
    # UV_HTTP_TIMEOUT/UV_HTTP_CONNECT_TIMEOUT environment variables.
    if UV_HTTP_TIMEOUT=120 UV_HTTP_CONNECT_TIMEOUT=30 \
        "${UV_BIN}" pip install --python "${VENV}/bin/python" \
        --no-editable -r "$req_file"; then
      return 0
    fi
    echo "WARN: dependency install failed (attempt ${attempt}/3). Retrying in $((attempt * 5))s ..."
    sleep $((attempt * 5))
  done
  return 1
}

REQ_X86="${INSTALL_DIR}/requirements-x86_64.txt"
[[ -f "$REQ_X86" ]] || die "Packaged requirement profile missing: ${REQ_X86}"
info "Installing x86-64 requirements (${REQ_X86})..."
pip_install_with_retry "$REQ_X86" || die "Failed to install requirements after multiple attempts."
ok "Python environment ready at ${VENV}"

# ── Smoke test the installed profile ─────────────────────────────────────────
# Proves the archive plus the requirement profile is a runnable bot, not just a
# directory tree: every pinned dependency must import on this host and the bot
# entry point must be importable. Nothing here places an order.
info "Smoke testing the installed profile..."
PYTHONPATH="$INSTALL_DIR" "${VENV}/bin/python" - <<'PY' || die "Smoke test failed."
import importlib

for module in ("ccxt", "pandas", "numpy", "talib", "dotenv", "catboost",
               "sklearn", "pydantic", "psycopg"):
    importlib.import_module(module)
import src.trading_bot  # noqa: F401
import src.predict_catboost  # noqa: F401

print("imports_ok")
PY
ok "Smoke test passed."

# ── Summary ───────────────────────────────────────────────────────────────────
echo
echo "══════════════════════════════════════════════════════"
echo " Crypto Trading Bot ${VERSION} (x86-64 profile) installed!"
echo "══════════════════════════════════════════════════════"
echo
echo " Installation directory : ${INSTALL_DIR}"
echo " Python environment     : ${VENV} (Python ${VENV_PYTHON_VERSION}, uv)"
echo " Requirement profile    : $(basename "$REQ_X86")"
echo " Log directory          : ${INSTALL_DIR}/logs"
echo
echo " Notes:"
echo "  - No systemd unit is installed by this profile; run the bot in a"
echo "    foreground session, a screen/tmux window or your own service unit."
echo "  - Optional extras are installed on demand:"
echo "      ${VENV}/bin/python -m pip install -e \"${INSTALL_DIR}[llm]\""
echo "  - Backtesting and research tooling live in scripts/ and src/."
echo
echo " ⚠️  Next steps:"
echo "  1. Edit ${INSTALL_DIR}/.env – set API keys, DRY_RUN, etc."
echo "  2. cd ${INSTALL_DIR} && .venv/bin/python -m src.trading_bot"
echo "══════════════════════════════════════════════════════"
