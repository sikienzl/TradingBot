#!/usr/bin/env bash
set -euo pipefail

INSTALL_DIR="/opt/trading_2"
SYSTEMD_DIR="/etc/systemd/system"
PROMETHEUS_DIR="/etc/prometheus"
PROMETHEUS_RULES_DIR="${PROMETHEUS_DIR}/rules"

_die() { echo "ERROR: $*" >&2; exit 1; }
_info() { echo "INFO:  $*"; }
_ok() { echo "OK:    $*"; }

if [[ "$(id -u)" -ne 0 ]]; then
  _die "Run as root (sudo)."
fi

[[ -d "$INSTALL_DIR" ]] || _die "Install directory not found: $INSTALL_DIR"

_info "Installing monitoring dependencies..."
apt-get update -q
apt-get install -y -q prometheus prometheus-alertmanager prometheus-node-exporter apt-transport-https software-properties-common wget gpg

# Add Grafana APT repo if not already present
if [[ ! -f /etc/apt/sources.list.d/grafana.list ]]; then
  _info "Adding Grafana APT repository..."
  mkdir -p /etc/apt/keyrings
  wget -q -O /tmp/grafana.gpg.asc https://apt.grafana.com/gpg.key
  gpg --batch --yes --dearmor -o /etc/apt/keyrings/grafana.gpg /tmp/grafana.gpg.asc
  rm -f /tmp/grafana.gpg.asc
  echo "deb [signed-by=/etc/apt/keyrings/grafana.gpg] https://apt.grafana.com stable main" \
    > /etc/apt/sources.list.d/grafana.list
  apt-get update -q
fi

apt-get install -y -q grafana
_ok "Packages installed."

mkdir -p /opt/trading_2/results/scorecards/textfile
mkdir -p /opt/trading_2/results/alert_relay
chown -R trading:trading /opt/trading_2/results

for unit in pnl-exporter.service scorecard-status.service scorecard-status.timer node-exporter-textfile.service trading-operational-health.service trading-operational-health.timer trading-alert-relay.service alert-relay-preflight.service alert-relay-preflight.timer; do
  src="${INSTALL_DIR}/deploy/${unit}"
  dst="${SYSTEMD_DIR}/${unit}"
  [[ -f "$src" ]] || _die "Missing unit file: $src"
  cp "$src" "$dst"
  _ok "Installed ${unit}"
done

[[ -f /etc/trading-alert-relay.env ]] || _die \
  "Create /etc/trading-alert-relay.env from deploy/trading-alert-relay.env.example with a private HTTPS webhook URL (root:trading, mode 0640) before enabling alert delivery."
relay_owner="$(stat -c '%U:%G' /etc/trading-alert-relay.env)"
relay_mode="$(stat -c '%a' /etc/trading-alert-relay.env)"
[[ "$relay_owner" == "root:trading" ]] || _die \
  "/etc/trading-alert-relay.env must be owned by root:trading."
[[ "$relay_mode" == "640" ]] || _die \
  "/etc/trading-alert-relay.env must have mode 0640."
grep -Eq '^ALERT_WEBHOOK_URL=https://' /etc/trading-alert-relay.env || _die \
  "ALERT_WEBHOOK_URL must use HTTPS."

mkdir -p "$PROMETHEUS_DIR" "$PROMETHEUS_RULES_DIR"
cp "${INSTALL_DIR}/deploy/prometheus.yml" "${PROMETHEUS_DIR}/prometheus.yml"
cp "${INSTALL_DIR}/deploy/trading-alerts.yml" "${PROMETHEUS_RULES_DIR}/trading-alerts.yml"
install -d -o prometheus -g prometheus /etc/alertmanager
install -o root -g prometheus -m 0640 "${INSTALL_DIR}/deploy/alertmanager.yml" /etc/alertmanager/alertmanager.yml
_ok "Prometheus config installed."

systemctl daemon-reload
systemctl enable --now pnl-exporter.service
systemctl enable --now node-exporter-textfile.service
systemctl enable --now scorecard-status.timer
systemctl enable --now trading-operational-health.timer
systemctl start trading-operational-health.service
systemctl enable --now trading-alert-relay.service prometheus-alertmanager.service
systemctl enable --now alert-relay-preflight.timer
systemctl restart prometheus

# Verify the receiver wiring immediately. Without --probe this only reads the
# configuration, so installing monitoring never sends a test notification; a
# finding here means alerts cannot be delivered and an operator has to fix it.
_info "Checking alert relay configuration..."
relay_preflight_status=0
(cd "$INSTALL_DIR" && PYTHONPATH="$INSTALL_DIR" "$INSTALL_DIR/.venv/bin/python" \
  -m scripts.check_alert_relay_config --no-probe) || relay_preflight_status=$?
chown -R trading:trading /opt/trading_2/results/alert_relay
if [[ "$relay_preflight_status" -eq 0 ]]; then
  _ok "Alert relay configuration is coherent."
else
  _info "The alert relay configuration has findings (above): no Alertmanager"
  _info "notification can reach the private receiver until they are fixed."
  _info "Verify delivery end to end after setting"
  _info "TRADING_ALERT_RELAY_PREFLIGHT_PROBE=1 in a drop-in, then run"
  _info "  sudo systemctl start alert-relay-preflight.service"
fi

# ── Grafana provisioning ───────────────────────────────────────────────────────
_info "Configuring Grafana..."
mkdir -p /etc/grafana/provisioning/datasources
mkdir -p /etc/grafana/provisioning/dashboards
mkdir -p /etc/grafana/dashboards

cp "${INSTALL_DIR}/deploy/grafana-datasource.yml"              /etc/grafana/provisioning/datasources/trading.yml
cp "${INSTALL_DIR}/deploy/grafana-dashboard-provisioning.yml"  /etc/grafana/provisioning/dashboards/trading.yml
cp "${INSTALL_DIR}/deploy/grafana-dashboard.json"              /etc/grafana/dashboards/trading-bot.json

mkdir -p /etc/systemd/system/grafana-server.service.d
cp "${INSTALL_DIR}/deploy/grafana-memory-limit.conf" /etc/systemd/system/grafana-server.service.d/memory-limit.conf
cp "${INSTALL_DIR}/deploy/grafana-low-power.conf" /etc/systemd/system/grafana-server.service.d/low-power.conf

systemctl daemon-reload
systemctl enable --now grafana-server
systemctl restart grafana-server
_ok "Grafana enabled. Dashboard will be available at http://<raspi-ip>:3000"
# Default login: admin / admin  (change on first login)

_ok "Monitoring services enabled."

echo
echo "Browser endpoints (LAN):"
echo "  Grafana:       http://<raspi-ip>:3000   (admin / admin)"
echo "  Prometheus:    http://<raspi-ip>:9090"
echo "  Node Exporter: http://<raspi-ip>:9100/metrics"
