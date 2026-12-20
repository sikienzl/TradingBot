# Deployment

Run commands from the repository root unless stated otherwise. The following
setups are alternatives; none is required to use the others. Each `v*` tag
publishes one GitHub Release with three packages, one per setup below:
`trading-bot-x86_64-<version>.tar.gz`, `trading-bot-pi-<version>.tar.gz` and
`trading-cluster-<version>.tar.gz`.

## Local computer

Use a regular computer for development, data collection, backtesting, and
simulation. Rules run without dedicated acceleration; CatBoost and the local
LLM are optional. LLM fine-tuning has substantially higher hardware
requirements. Start with the [local quickstart](../README.md#quickstart) and
the [usage guide](USAGE.md).

For a runtime-only install on an x86-64 host, the release package
`trading-bot-x86_64-<version>.tar.gz` and its one-shot installer
`scripts/install_x86_64.sh` are the packaged path. The installer refuses a
non-`x86_64` host, provisions CPython 3.12 with `uv` when the system Python is
older, creates a virtual environment in the install directory, and installs only
`requirements-x86_64.txt` (rules plus optional CatBoost and the analytics
PostgreSQL writer). It installs no systemd units and no LLM or Hailo
dependencies; those stay on the development path (`pip install -e ".[llm]"`) or
the cluster profile.

```sh
VERSION=v1.0.35
curl -LO "https://github.com/sikienzl/TradingBot/releases/download/${VERSION}/trading-bot-x86_64-${VERSION}.tar.gz"
curl -LO "https://github.com/sikienzl/TradingBot/releases/download/${VERSION}/trading-bot-x86_64-${VERSION}.tar.gz.sha256"
sha256sum -c "trading-bot-x86_64-${VERSION}.tar.gz.sha256"
tar -xzf "trading-bot-x86_64-${VERSION}.tar.gz"
bash "trading-bot-x86_64-${VERSION}/scripts/install_x86_64.sh" "${VERSION}" ./trading-bot
```

## Raspberry Pi 4 without Hailo

Run the rule-based bot on a single Raspberry Pi without a Hailo accelerator.
The release package `trading-bot-pi-<version>.tar.gz` and
`scripts/install_pi.sh` require a 64-bit Raspberry Pi OS (`aarch64`), which is
what current Pi 3B+/Pi 4/CM5 images provide; the installer stops on a 32-bit
host because none of the pinned dependencies publishes a 32-bit ARM wheel. The
installer provisions CPython 3.12 with `uv` when the system Python is older and
installs only `requirements-pi.txt`.
The optional Mammouth.ai API copilot is a separate external service; it is not
the local LLM or the Hailo backend and needs network access and a private API
key. Without it, rules can still run. The copilot proposes bounded parameter
changes; it does not place exchange orders independently. In the example
profile it is disabled (`AI_COPILOT_ENABLED=false`), and shadow mode
(`AI_COPILOT_SHADOW_MODE=true`) logs suggestions without applying them.
Outside shadow mode, the bot can apply a bounded parameter change.
Configure credentials only in the private environment, never in the repository. See the
[Raspberry Pi installation guide](../SERVER_README.md#raspberry-pi-deployment-via-github-releases)
and [configuration](CONFIGURATION.md). The low-RAM Pi profile described in
the usage guide was tested on a Pi 3B+ running a 64-bit image; that is a
validated low-RAM host, not a separate Pi 4 performance or live-trading
validation.

## Sipeed Nano cluster with two CM5 modules

The two-node CM5 setup can separate the bot host from an optional Hailo
inference host. The documented current Hailo setup is an isolated
simulation/shadow deployment, not a claim that the hardware or model is ready
for live trading. A compatible accelerator, compiled and validated trading
model, private service token, and protected network connection are required
for remote Hailo inference; the cluster alone does not provide them.
Compiling the trading model requires a compatible Hailo Dataflow Compiler
environment; the documented compiler package requires an x86-64 host.

For the Hailo service, SSH tunnel, model preparation and operational
constraints, see the [cluster shadow runbook](../SERVER_README.md#current-cluster-shadow-deployment)
and [Hailo inference guide](../SERVER_README.md#hailo-8-remote-inference-optional).
The separate [cluster starter](../cluster-starter/README.md) provides a
generic two-node K3s bootstrap and does not by itself deploy the trading bot.

## General server quick runbook

This example uses the live profile (`DRY_RUN=false`). Review the configuration
and credentials before starting the bot; use `.env.example` instead for a
dry-run profile.

```sh
# on server
git clone <your-repo-url> /opt/trading_2
cd /opt/trading_2
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp .env.live.example .env
```

Then run bot/scorecard from that server only. With `DRY_RUN=false` the bot also
requires a fresh `GO` scorecard verdict before it starts, so run
`scripts/run_weekly_scorecard.sh` (or enable `scorecard.timer`) first; see
[scorecard gating](MONITORING.md#scorecard-gating-of-live-trading-and-model-promotion).

For the complete server, dashboard, and Hailo runbook, see [SERVER_README.md](../SERVER_README.md).
