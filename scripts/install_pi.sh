#!/usr/bin/env bash
# install_pi.sh
#
# One-shot installer for the Crypto Trading Bot on a Raspberry Pi.
# Downloads the specified release from GitHub, installs system dependencies,
# creates a dedicated user, and registers systemd services.
#
# Usage (as root or via sudo):
#   sudo bash install_pi.sh [VERSION]
#
# Examples:
#   sudo bash install_pi.sh          # installs latest release
#   sudo bash install_pi.sh v0.1.1   # installs specific version
#
# After installation:
#   1. Edit /opt/trading_2/.env with your API keys and settings.
#   2. sudo systemctl start trading-bot
# ---------------------------------------------------------------------------
set -euo pipefail

GITHUB_REPO="sikienzl/TradingBot"
INSTALL_DIR="/opt/trading_2"
SERVICE_USER="trading"
LOG_DIR="${INSTALL_DIR}/logs"

# Release Python floor. Kept in sync with "requires-python" in pyproject.toml
# by .github/scripts/tests/test_pi_package_manifest.py, because the archive
# does not ship pyproject.toml and the installer must not silently build a
# virtual environment the runtime cannot satisfy.
PYTHON_FLOOR_MINOR=12
# Pinned installer for the uv bootstrap (pinned version URL, no floating tag).
UV_VERSION="0.13.15"
UV_BIN=""

die()  { echo "ERROR: $*" >&2; exit 1; }
info() { echo "INFO:  $*"; }
ok()   { echo "OK:    $*"; }

# ── Root check ────────────────────────────────────────────────────────────────
if [[ "$(id -u)" -ne 0 ]]; then
  die "This installer must be run as root or via sudo."
fi

# ── Architecture guard ────────────────────────────────────────────────────────
# The Pi release profile is a 64-bit ARM host (Raspberry Pi 4/5, or a Pi 3B+
# running 64-bit Raspberry Pi OS). Every pinned dependency in
# requirements-pi.txt publishes an aarch64 wheel; none of them publishes an
# armv7l (32-bit) wheel, so a 32-bit root filesystem cannot install this
# profile at all. Fail here with an actionable message instead of letting pip
# fall back to a source build that dies on a 1 GB board.
ARCH="$(uname -m)"
if [[ "$ARCH" != "aarch64" ]]; then
  die "This Pi installer needs a 64-bit ARM host (aarch64), detected '${ARCH}'.
     Flash 64-bit Raspberry Pi OS (Bookworm or newer) instead of the 32-bit
     image; a Pi 3B+ or Pi 4 with 64-bit userland is the supported profile.
     A 32-bit board has no supported package: pandas, numpy, catboost,
     scikit-learn and TA-Lib publish no armv7l wheels."
fi

# ── Version resolution ────────────────────────────────────────────────────────
VERSION="${1:-}"
if [[ -z "$VERSION" ]]; then
  info "Fetching latest release tag from GitHub..."
  # No python3 dependency here: the interpreter that actually runs the bot is
  # provisioned further down, and the system python3 may predate the release
  # Python floor.
  VERSION="$(curl -fsSL "https://api.github.com/repos/${GITHUB_REPO}/releases/latest" \
    | sed -n 's/.*"tag_name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -1)"
  [[ -n "$VERSION" ]] || die "Could not resolve the latest release tag. Pass a version explicitly."
fi
VERSION="${VERSION}"  # keep as-is, e.g. v0.1.1
PACKAGE_NAME="trading-bot-pi-${VERSION}"
ARCHIVE_NAME="${PACKAGE_NAME}.tar.gz"
DOWNLOAD_URL="https://github.com/${GITHUB_REPO}/releases/download/${VERSION}/${ARCHIVE_NAME}"
SHA256_URL="${DOWNLOAD_URL}.sha256"

info "Installing Crypto Trading Bot ${VERSION} to ${INSTALL_DIR}"
info "Download: ${DOWNLOAD_URL}"

# ── System dependencies ───────────────────────────────────────────────────────
info "Installing system packages..."
apt-get update -q
# python3 here is only for system tooling. The interpreter that runs the bot is
# provisioned by uv further down, because the release floor is Python 3.12 and
# the distribution python3 can be older (Debian Bookworm ships 3.11).
apt-get install -y -q \
  python3 python3-venv python3-pip \
  python3-dev build-essential pkg-config \
  libgomp1 \
  curl ca-certificates xz-utils
ok "System packages installed."

# ── Dedicated service user ────────────────────────────────────────────────────
if ! id "$SERVICE_USER" &>/dev/null; then
  useradd --system --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
  info "System user '${SERVICE_USER}' created."
fi

# ── Backup existing installation ──────────────────────────────────────────────
if [[ -d "$INSTALL_DIR" ]]; then
  BACKUP="/opt/trading_2_backup_$(date +%Y%m%d_%H%M%S)"
  info "Backing up existing installation to ${BACKUP} ..."
  # Preserve user data only; skip .venv to save space
  mkdir -p "$BACKUP"
  for preserve in .env trade_journal.csv results logs data; do
    if [[ -e "${INSTALL_DIR}/${preserve}" ]]; then
      cp -r "${INSTALL_DIR}/${preserve}" "${BACKUP}/"
    fi
  done
  ok "Backup saved to ${BACKUP}"
fi

# ── Download & verify archive ─────────────────────────────────────────────────
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

info "Downloading ${ARCHIVE_NAME}..."
curl -fSL --progress-bar "$DOWNLOAD_URL" -o "${TMP_DIR}/${ARCHIVE_NAME}"

# Verify checksum if available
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
# Copy files but don't overwrite existing .env or journal
rsync -a --ignore-existing \
  "${TMP_DIR}/${PACKAGE_NAME}/.env.example" "${INSTALL_DIR}/" 2>/dev/null || true
rsync -a \
  --exclude='.env' \
  --exclude='trade_journal.csv' \
  --exclude='results/' \
  --exclude='logs/' \
  "${TMP_DIR}/${PACKAGE_NAME}/" "${INSTALL_DIR}/"
ok "Files installed to ${INSTALL_DIR}"

# Restore preserved user data from backup (if any)
if [[ -n "${BACKUP:-}" && -d "${BACKUP}" ]]; then
  for preserve in .env trade_journal.csv results logs data; do
    if [[ -e "${BACKUP}/${preserve}" ]]; then
      cp -r "${BACKUP}/${preserve}" "${INSTALL_DIR}/"
      info "Restored ${preserve} from backup."
    fi
  done
fi

# Ensure first-run default .env exists
if [[ ! -f "${INSTALL_DIR}/.env" ]]; then
  cp "${INSTALL_DIR}/.env.example" "${INSTALL_DIR}/.env"
  echo "WARN: Created default .env from .env.example."
  echo "WARN: Edit ${INSTALL_DIR}/.env before starting the bot!"
fi

mkdir -p "$LOG_DIR"

# ── Python provisioning with uv ───────────────────────────────────────────────
# The release floor is Python 3.12 (requires-python in pyproject.toml), but the
# distribution interpreter on the supported OS is older: Debian Bookworm ships
# python3 3.11. Building the venv from the system interpreter therefore produces
# an install that the package metadata rejects. uv provisions a standalone
# CPython 3.12 for the target architecture instead, so the interpreter does not
# depend on what apt happens to provide.
UV_INSTALL_BIN="/usr/local/bin/uv"

provision_uv() {
  if command -v uv >/dev/null 2>&1; then
    UV_BIN="$(command -v uv)"
    ok "Using existing uv: ${UV_BIN} ($("${UV_BIN}" --version))"
    return 0
  fi
  info "Installing pinned uv ${UV_VERSION} for ${ARCH}..."
  local asset="uv-${ARCH}-unknown-linux-gnu.tar.gz"
  local base="https://github.com/astral-sh/uv/releases/download/${UV_VERSION}"
  local work
  work="$(mktemp -d)"
  # The sidecar names the upstream asset, so download under that exact name.
  curl -fsSL --retry 5 "${base}/${asset}.sha256" -o "${work}/${asset}.sha256"
  curl -fsSL --retry 5 --progress-bar "${base}/${asset}" -o "${work}/${asset}"
  (cd "$work" && sha256sum -c "${asset}.sha256")
  tar -xzf "${work}/${asset}" -C "$work"
  install -m 0755 "${work}/uv-${ARCH}-unknown-linux-gnu/uv" "$UV_INSTALL_BIN"
  rm -rf "$work"
  UV_BIN="$UV_INSTALL_BIN"
  ok "uv installed at ${UV_BIN}"
}

pip_install_with_retry() {
  local req_file="$1"
  local attempt
  for attempt in 1 2 3; do
    # uv has no --retries/--timeout flags; the equivalent knobs are the
    # UV_HTTP_TIMEOUT/UV_HTTP_CONNECT_TIMEOUT environment variables, and the
    # bounded loop below keeps the same three-attempt behaviour the installer
    # had with pip.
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

# ── Python virtual environment ────────────────────────────────────────────────
VENV="${INSTALL_DIR}/.venv"
provision_uv
info "Creating Python ${PYTHON_FLOOR_MINOR}-floor virtual environment with uv..."
export UV_PYTHON_INSTALL_DIR="/opt/uv-python"
export UV_CACHE_DIR="/opt/uv-cache"
mkdir -p "$UV_PYTHON_INSTALL_DIR" "$UV_CACHE_DIR"
"${UV_BIN}" venv --python "3.12" "$VENV"
VENV_PYTHON_VERSION="$("${VENV}/bin/python" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')"
case "$VENV_PYTHON_VERSION" in
  3.12.*|3.13.*) ok "Virtual environment interpreter: Python ${VENV_PYTHON_VERSION}" ;;
  *) die "Virtual environment interpreter is Python ${VENV_PYTHON_VERSION}, but this release requires >= 3.${PYTHON_FLOOR_MINOR}." ;;
esac

REQ_PI="${INSTALL_DIR}/requirements-pi.txt"
REQ_FULL="${INSTALL_DIR}/requirements.txt"
if [[ -f "$REQ_PI" ]]; then
  info "Installing Pi requirements (${REQ_PI})..."
  pip_install_with_retry "$REQ_PI" || die "Failed to install Pi requirements after multiple attempts."
else
  info "Installing full requirements (${REQ_FULL})..."
  pip_install_with_retry "$REQ_FULL" || die "Failed to install requirements after multiple attempts."
fi
ok "Python environment ready at ${VENV}"

# ── File ownership ────────────────────────────────────────────────────────────
chown -R "${SERVICE_USER}:${SERVICE_USER}" "$INSTALL_DIR"
ok "Ownership set to ${SERVICE_USER}."

install_or_update_monitoring() {
  local monitoring_files=()
  local missing=0

  monitoring_files=(
    "${INSTALL_DIR}/deploy/prometheus.yml"
    "${INSTALL_DIR}/deploy/trading-alerts.yml"
    "${INSTALL_DIR}/deploy/grafana-datasource.yml"
    "${INSTALL_DIR}/deploy/grafana-dashboard-provisioning.yml"
    "${INSTALL_DIR}/deploy/grafana-dashboard.json"
  )

  for monitoring_file in "${monitoring_files[@]}"; do
    if [[ ! -f "$monitoring_file" ]]; then
      echo "WARN: Monitoring config missing: ${monitoring_file}"
      missing=1
    fi
  done

  if [[ "$missing" -ne 0 ]]; then
    echo "WARN: Skipping monitoring config sync because one or more files are missing."
    return 0
  fi

  mkdir -p /etc/prometheus /etc/prometheus/rules
  mkdir -p /etc/grafana/provisioning/datasources
  mkdir -p /etc/grafana/provisioning/dashboards
  mkdir -p /etc/grafana/dashboards
  mkdir -p "${INSTALL_DIR}/results/scorecards/textfile"

  cp "${INSTALL_DIR}/deploy/prometheus.yml" /etc/prometheus/prometheus.yml
  cp "${INSTALL_DIR}/deploy/trading-alerts.yml" /etc/prometheus/rules/trading-alerts.yml
  cp "${INSTALL_DIR}/deploy/grafana-datasource.yml" /etc/grafana/provisioning/datasources/trading.yml
  cp "${INSTALL_DIR}/deploy/grafana-dashboard-provisioning.yml" /etc/grafana/provisioning/dashboards/trading.yml
  cp "${INSTALL_DIR}/deploy/grafana-dashboard.json" /etc/grafana/dashboards/trading-bot.json

  chown -R "${SERVICE_USER}:${SERVICE_USER}" "${INSTALL_DIR}/results"
  ok "Monitoring configs refreshed."

  if systemctl list-unit-files | grep -q '^prometheus\.service'; then
    systemctl restart prometheus
    ok "Prometheus restarted."
  fi

  if systemctl list-unit-files | grep -q '^grafana-server\.service'; then
    systemctl enable --now grafana-server
    ok "Grafana ensured and dashboard refreshed."
  fi

  for monitor_unit in scorecard-status.service scorecard-status.timer node-exporter-textfile.service; do
    local monitor_src="${INSTALL_DIR}/deploy/${monitor_unit}"
    local monitor_dest="${SYSTEMD_DIR}/${monitor_unit}"
    if [[ -f "$monitor_src" ]]; then
      cp "$monitor_src" "$monitor_dest"
      ok "Installed ${monitor_unit}"
    fi
  done

  systemctl daemon-reload

  if systemctl list-unit-files | grep -q '^node-exporter-textfile\.service'; then
    systemctl enable --now node-exporter-textfile.service
    ok "node-exporter textfile collector ensured."
  fi

  if systemctl list-unit-files | grep -q '^scorecard-status\.timer'; then
    systemctl enable --now scorecard-status.timer
    ok "Scorecard status timer ensured."
  fi
}

# ── systemd services ──────────────────────────────────────────────────────────
SYSTEMD_DIR="/etc/systemd/system"
info "Installing systemd services..."

for svc_file in trading-bot.service pnl-exporter.service scorecard.service scorecard.timer research-signal.service research-signal.timer tuning-cycle.service tuning-cycle.timer fill-reconciliation.service fill-reconciliation.timer jsonl-retention.service jsonl-retention.timer; do
  SRC="${INSTALL_DIR}/deploy/${svc_file}"
  DEST="${SYSTEMD_DIR}/${svc_file}"
  if [[ -f "$SRC" ]]; then
    cp "$SRC" "$DEST"
    ok "Installed ${svc_file}"
  else
    echo "WARN: ${SRC} not found – ${svc_file} not installed."
  fi
done

install_or_update_monitoring

# ── Grafana memory limit (prevents OOM-kills on 1 GB RAM devices) ─────────────
GRAFANA_OVERRIDE_DIR="/etc/systemd/system/grafana-server.service.d"
GRAFANA_OVERRIDE_SRC="${INSTALL_DIR}/deploy/grafana-memory-limit.conf"
if [[ -f "$GRAFANA_OVERRIDE_SRC" ]]; then
  mkdir -p "$GRAFANA_OVERRIDE_DIR"
  cp "$GRAFANA_OVERRIDE_SRC" "${GRAFANA_OVERRIDE_DIR}/memory-limit.conf"
  ok "Grafana memory limit installed (400 MB max)."
fi

systemctl daemon-reload

# Restart Grafana if running, to apply memory limit
if systemctl is-active --quiet grafana-server 2>/dev/null; then
  systemctl restart grafana-server
  ok "Grafana restarted with memory limit."
fi

# Enable & start scorecard timer (runs weekly, low risk)
if [[ -f "${SYSTEMD_DIR}/scorecard.timer" ]]; then
  systemctl enable --now scorecard.timer
  ok "Scorecard timer enabled (runs every Sunday 09:00)."
fi

# Enable & start tuning-cycle timer (runs weekly after scorecard)
if [[ -f "${SYSTEMD_DIR}/tuning-cycle.timer" ]]; then
  systemctl enable --now tuning-cycle.timer
  ok "Tuning-cycle timer enabled (runs every Sunday 09:20)."
fi

# Enable & start research-signal timer (runs hourly, fetches Fear & Greed Index)
if [[ -f "${SYSTEMD_DIR}/research-signal.timer" ]]; then
  systemctl enable --now research-signal.timer
  ok "Research signal timer enabled (runs every hour)."
fi

# Hourly read-only journal/exchange reconciliation. It places no order and needs
# no extra configuration, but it only means something once the deployment is
# live, so enabling the timer is safe either way: a paper run reports that the
# journal has no exchange side instead of failing.
mkdir -p "${INSTALL_DIR}/results/fill_reconciliation"
chown "${SERVICE_USER}:${SERVICE_USER}" "${INSTALL_DIR}/results/fill_reconciliation"
if [[ -f "${SYSTEMD_DIR}/fill-reconciliation.timer" ]]; then
  systemctl enable --now fill-reconciliation.timer
  ok "Fill reconciliation timer enabled (runs every hour)."
fi

# Daily retention pass over the append-only JSONL stores. Without it the news
# store and the verdict history only ever grow, and the unit refuses to load a
# store past its size guard rather than exhausting Pi RAM. Rewriting the two
# files in place needs the directories to exist and to belong to the service
# user, including the data directory the news fetcher appends to.
mkdir -p "${INSTALL_DIR}/data" "${INSTALL_DIR}/results/jsonl_retention"
chown "${SERVICE_USER}:${SERVICE_USER}" \
  "${INSTALL_DIR}/data" "${INSTALL_DIR}/results/jsonl_retention"
if [[ -f "${SYSTEMD_DIR}/jsonl-retention.timer" ]]; then
  systemctl enable --now jsonl-retention.timer
  ok "JSONL retention timer enabled (runs every day at 03:30)."
fi

# The weekly scorecard appends its verdict history here and the weekly tuning
# cycle writes its scheduled-task marker here. Both wrappers create the files
# themselves, but the directories must belong to the service user before the
# first timer fires, and the tuning cycle reads the verdict history the
# scorecard wrote 20 minutes earlier.
mkdir -p "${INSTALL_DIR}/results/scorecards" "${INSTALL_DIR}/results/tuning"
chown "${SERVICE_USER}:${SERVICE_USER}" \
  "${INSTALL_DIR}/results/scorecards" "${INSTALL_DIR}/results/tuning"

# Per-decision tabular inference backend counters (src.inference_decision_stats).
# The bot creates the file itself, but the directory must belong to the service
# user before the first analysis cycle, and scripts/export_operational_health.py
# reads it to publish the backend mix.
mkdir -p "${INSTALL_DIR}/results/inference"
chown "${SERVICE_USER}:${SERVICE_USER}" "${INSTALL_DIR}/results/inference"

# Enable trading-bot service but do NOT start automatically
# (user must configure .env first)
if [[ -f "${SYSTEMD_DIR}/trading-bot.service" ]]; then
  systemctl enable trading-bot.service
  info "Trading bot service registered (NOT started yet)."
fi

if [[ -f "${SYSTEMD_DIR}/pnl-exporter.service" ]]; then
  systemctl enable --now pnl-exporter.service
  ok "PnL exporter service enabled and restarted."
fi

# ── Summary ───────────────────────────────────────────────────────────────────
echo
echo "══════════════════════════════════════════════════════"
echo " Crypto Trading Bot ${VERSION} installed successfully!"
echo "══════════════════════════════════════════════════════"
echo
echo " Installation directory : ${INSTALL_DIR}"
echo " Python environment     : ${VENV} (Python ${VENV_PYTHON_VERSION}, uv)"
echo " Log directory          : ${LOG_DIR}"
echo " Release profile        : Raspberry Pi 4 (64-bit OS, aarch64)"
echo " Validated low-RAM host : Raspberry Pi 3B+ (1 GB RAM, 64-bit OS)"
echo " Higher-headroom target : Raspberry Pi 5"
echo
echo " Notes:"
echo "  - The bundled low-RAM defaults are validated on Raspberry Pi 3B+."
echo "  - The README deployment table targets Raspberry Pi 4; both need 64-bit"
echo "    Raspberry Pi OS, because no pinned dependency publishes an armv7l wheel."
echo "  - On a Raspberry Pi 5, monitoring and model settings can be relaxed."
echo
echo " ⚠️  Next steps:"
echo "  1. Edit /opt/trading_2/.env – set API keys, DRY_RUN, etc."
echo "  2. sudo systemctl start trading-bot"
echo "  3. sudo journalctl -u trading-bot -f   # watch logs"
echo
echo " Useful commands:"
echo "  sudo systemctl status  trading-bot"
echo "  sudo systemctl restart trading-bot"
echo "  sudo systemctl stop    trading-bot"
echo "  sudo systemctl list-timers             # see scorecard schedule"
echo "══════════════════════════════════════════════════════"
