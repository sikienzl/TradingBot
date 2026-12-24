# Setup and usage

## Setup

**Requirements:** Python 3.12+ and a virtual environment.

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

> On Debian Bookworm (Raspberry Pi), `libta-lib-dev` is usually unavailable.
> Install dependencies with `pip install -r requirements-pi.txt` first; if TA-Lib fails to build,
> compile the TA-Lib C library from source and retry.

The current low-RAM Raspberry Pi runtime profile in this repository has been tested on a Raspberry Pi 3B+ with 1 GB RAM running a 64-bit (aarch64) image. The released Pi package requires a 64-bit operating system because none of its pinned dependencies publishes a 32-bit ARM wheel.

On an x86-64 workstation or server, `requirements.txt` above is the development
set (it also installs the LLM/torch and training extras). For the runtime-only
release profile, install `requirements-x86_64.txt` or use the packaged installer
described in [deployment](DEPLOYMENT.md#local-computer).

Copy and edit the example config:
```sh
cp .env.example .env        # default / dry-run profile
# or
cp .env.live.example .env   # conservative live profile
# or
cp .env.small_account.example .env   # conservative small-account profile
```

Optional market-signal bridge overlay for servers:
```sh
cp .env.live.example .env
cat .env.autoresearch.example >> .env
```

Optional market-signal producer overlay for external command execution (strict mode):
```sh
cp .env.live.example .env
cat .env.autoresearch.active.example >> .env
```

The weekly scorecard script does not read `.env` automatically; see the
[AutoResearch guide](AUTORESEARCH.md#weekly-automation-with-autoresearch) for
environment-based examples.

## CI / Quality Gates

GitHub Actions pipeline in `.github/workflows/ci.yml` runs on push and pull requests with Python 3.12 and 3.13.

- Syntax gate: `py_compile` on tracked Python files
- Lint gate: `ruff check` with annotations in GitHub Checks
- Test gate: `pytest` with JUnit XML (`pytest-report.xml`) and artifact upload
- Explicit gate steps fail the job when lint/tests are not green
- Deployment check: rejects personal service accounts and hard-coded host IPs,
  in deployment files, any tracked Markdown document and the published
  `release_notes/*.txt` - refer to nodes by hostname and keep their addresses in
  the operator's own inventory
- Commit message and pull request text check: the same rule over the PR body,
  title and head branch name and the commit messages of the change, so a node
  address cannot enter public text that is not a tracked file

Enable the matching local hooks once per clone (staged files and commit
messages):

```sh
git config core.hooksPath .githooks
```

Weekly decision automation is separated in `.github/workflows/weekly-scorecard.yml`.

An optional read-only paper dashboard is documented in
[SERVER_README.md](../SERVER_README.md). It requires HTTPS, HTTP Basic
authentication, and an operator-configured private CIDR allowlist; network
ranges and credentials belong only in the private deployment environment.
An optional generic Ansible starter for deploying that dashboard to a
pre-provisioned Debian/Ubuntu host is included under [ansible/](../ansible/);
it intentionally contains no site-specific inventory or secrets.
A separate generic CM5/K3s cluster starter is available under
[cluster-starter/](../cluster-starter/). Its manually triggered GitHub Actions
workflow validates and publishes versioned ZIP pre-releases; it does not
provision hardware or deploy to hosts.

## Project structure

| File | Purpose |
|---|---|
| `src/trading_bot.py` | Main bot loop, backtester, risk guardrails |
| `src/get_data.py` | Fetch OHLCV data from Kraken |
| `src/data_preparation.py` | Feature engineering, training data export |
| `src/predict.py` | LLM ensemble inference (optional) |
| `src/predict_catboost.py` | CatBoost tabular inference |
| `src/train_trading_model.py` | Fine-tune the LLM (GPU required) |
| `src/train_catboost_model.py` | Train/walk-forward the CatBoost model |
| `src/go_no_go_scorecard.py` | Weekly Go/No-Go decision gate |
| `src/analyze_trade_journal.py` | Trade journal statistics |
| `src/get_account_balance.py` | Fetch live Kraken balance |

## Usage

### Typed API with FastAPI

The repository now includes a typed API layer based on FastAPI and Pydantic.

Start it locally:

```sh
uvicorn src.fastapi_app:app --reload
```

Available endpoints:

- `GET /health` for a simple readiness check
- `GET /research-signal` to read and validate the current research JSON
- `POST /research-signal/normalize` to normalize arbitrary research payloads into the fixed feature schema
- `POST /predict/catboost` to run a typed single-row CatBoost inference via a strict, validated feature schema
- `GET /scorecard` to calculate the weekly Go/No-Go scorecard as a typed JSON response

Swagger UI is available at `http://127.0.0.1:8000/docs`.

### 1. Data collection
```sh
python3 -m src.get_data
python3 -m src.data_preparation
```
Outputs `full_crypto_data.csv` and `training_data.csv`.

For historical Kraken candles beyond the limit of the live recorder, use the
paginated public OHLCV downloader. It requires no trading credentials and writes
UTC-normalized, exact-deduplicated candles plus a checksummed manifest:

```sh
python3 -m scripts.fetch_historical_ohlcv \
  --symbol ETH/EUR \
  --symbol SOL/EUR \
  --timeframe 1h \
  --start 2025-01-01T00:00:00Z \
  --end 2026-12-17T23:59:59Z \
  --limit 720 \
  --output-dir /data/trading-snapshot/historical-kraken-1h
```

Keep this output separate from the public market recorder snapshots. Merge or
combine historical and live data only after validating timestamps, symbol names,
timeframes, duplicates, and missing intervals.

Before freezing an immutable training dataset, run the read-only audits and
then build one checksummed snapshot:

```sh
python3 -m scripts.audit_training_data \
  --data-path training_data.csv
python3 -m scripts.audit_public_market_data \
  --data-dir "$PUBLIC_MARKET_RECORDER_DIR"
python3 -m scripts.build_training_snapshot \
  --data-path training_data.csv \
  --output-dir results/training-snapshots/2026-12-16 \
  --cutoff 2026-12-16T23:59:59Z \
  --market-data-dir "$PUBLIC_MARKET_RECORDER_DIR"
```

The snapshot workflow creates `training_data.csv` and
`snapshot_manifest.json`, then audits the newly written snapshot. The cutoff is
inclusive and UTC-normalized. Existing snapshot outputs are protected unless
`--allow-overwrite` is explicit. Public recorder audit errors block snapshot
creation by default; use `--allow-market-audit-error` only for a deliberate
and documented exception.

For a later collection period, keep the first snapshot and create a separate
second snapshot. Both remain immutable. Merge them only after the second snapshot
is complete and verified:

```sh
python3 -m scripts.merge_training_snapshots \
  --snapshot results/training-snapshots/2026-12-17 \
  --snapshot results/training-snapshots/2027-01-17 \
  --output-dir results/training-snapshots/2026-12-17_to_2027-01-17
```

The merge verifies every snapshot checksum, rejects conflicting values for the
same coin/timestamp pair, exact-deduplicates overlapping rows, and writes
`training_data.csv`, `snapshot_manifest.json`, and `merge_summary.json`. Repeat
`--snapshot` once per input; at least two snapshot directories are required.
Neither input snapshot is modified. Existing merge output is protected unless
`--allow-overwrite` is explicit.

To resample historical candles and one or more immutable recorder snapshots to
one common timeframe and merge them into training data:

```sh
python3 -m scripts.combine_training_data \
  --historical-csv /data/trading-snapshot/historical-kraken-1d/candles.csv \
  --snapshot /data/trading-snapshot/2026-12-17 \
  --snapshot /data/trading-snapshot/2027-01-17 \
  --timeframe 1d \
  --prefer-snapshot-overlap \
  --output-dir /data/trading-snapshot/combined-2026-12-17_to-2027-01-17
```

The command verifies snapshot checksums, resamples OHLCV to `1h` or `1d`, and
writes `training_data.csv`, `combined_manifest.json`, and `combined_summary.json`.
By default, conflicting overlap between any sources fails closed. Use
`--prefer-snapshot-overlap` only when recorder snapshots are explicitly intended
to replace the historical source at their boundary. Snapshot-to-snapshot conflicts
remain an error even when this option is enabled.

### 2. Model training (optional)

Release archives contain no trained model: `model/catboost_trading_model/` is not
tracked in the repository, so a fresh install runs on rules-only signals until you
train a model yourself or promote a paired release (see
[Paired CPU and Hailo release](#paired-cpu-and-hailo-release)). `src.inference_backend`
logs the selected backend and falls back to `rules_only` when no model is present.

Train the CatBoost model:
```sh
python3 -m src.train_catboost_model
```
Outputs a ready-to-use model in `model/catboost_trading_model/`. That metadata
also has to satisfy the release provenance contract, which
`python3 -m src.model_provenance [model-dir]` checks; a release that stages a
model whose metadata is incomplete fails instead of publishing it.

The training pipeline sorts timestamped data chronologically, purges training
rows whose forward label window overlaps the validation boundary, and runs an
expanding-window walk-forward evaluation when there is enough data. Each outer
walk-forward test window is now kept out of early stopping: a smaller inner
chronological split selects the best iteration. Fold reports include raw
multiclass Brier score and log-loss plus top-label, buy and sell expected
calibration error (ECE). These are probability diagnostics, not calibrated
probabilities and not new trading thresholds; no live decision behavior changes.

When timestamps are present, generated return/volatility features and forward
labels are segmented at per-market timestamp gaps larger than 1.5 times the
median positive bar interval. This prevents a future archive/live-data join from
treating a long missing period as adjacent bars. Invalid timestamps fail closed.

The final validation set is still used for model selection and confidence-
threshold tuning, so those final-validation metrics are not an untouched test.
Use the outer walk-forward results and, before promoting a model, assess it on
a separate fresh period with causally computed, time-aligned input features.
These safeguards do not eliminate every source of lookahead bias.

Fine-tune the LLM (requires a GPU with ≥ 16 GB VRAM):
```sh
python3 -m src.train_trading_model
```
Outputs a LoRA adapter in `model/fine_tuned_trading_model/`.

Train CatBoost using historical, timestamp-aligned AutoResearch features (optional):
```sh
python3 -m src.train_catboost_model
```
If the training CSV contains all six `research_*` feature columns, they are used as supplied. The latest research JSON is for inference and is deliberately not copied across historical rows, which would leak future information into training.

#### Paired CPU and Hailo release

For a candidate that must run on both the Pi CPU and Hailo-8, train the CatBoost
fallback with the fixed Hailo feature contract using the same immutable input
CSV as the Hailo trainer:

```sh
python3 -m src.train_catboost_model \
  --data-path training_data.csv \
  --output-dir model/cpu-candidate \
  --feature-contract hailo
python3 -m src.train_hailo_model \
  --data-path training_data.csv \
  --output-dir model/hailo-candidate \
  --model-id trading-candidate-2026-01
```

Compile the Hailo ONNX with the compatible x86-64 DFC environment and a
reviewed calibration set, as described in the [Hailo runbook](../SERVER_README.md#hailo-8-remote-inference-optional).
Then validate and atomically promote both artifacts together:

```sh
python3 -m scripts.manage_model_release promote \
  --release-root /opt/trading-models \
  --release-id trading-2026-01 \
  --cpu-model model/cpu-candidate/catboost_model.cbm \
  --cpu-metadata model/cpu-candidate/metadata.json \
  --hailo-hef model/hailo-candidate/trading_model.hef \
  --hailo-metadata model/hailo-candidate/metadata.json
```

The promoter requires matching feature and label contracts and a matching
training-data SHA-256, requires both metadata files to carry validation results
and training provenance, copies artifacts into an immutable release directory,
records checksums and the full per-side validation reports, and atomically
switches `/opt/trading-models/active`.
Configure the CPU predictor to use
`/opt/trading-models/active/cpu`; configure the Hailo service's HEF and
metadata paths under `/opt/trading-models/active/hailo`. Keep the prior release
directory in place. Inspect a stored release at any time without changing the
active release:

```sh
python3 -m scripts.manage_model_release validate \
  --release-root /opt/trading-models --release-id trading-2026-01
```

`validate` prints the release contract, the validation metrics and training
provenance of both sides, any recorded walk-forward folds, and the artifact
checksums, and exits non-zero with the reason when a manifest is incomplete,
disagrees with its own release contract, or an artifact no longer matches its
recorded checksum. Roll back by reactivating a checksummed earlier release:

```sh
python3 -m scripts.manage_model_release rollback \
  --release-root /opt/trading-models --release-id trading-previous
```

Which release is live is visible without a shell command. Set
`TRADING_MODEL_RELEASE_ROOT=/opt/trading-models` for the bot and in
`/etc/trading-health.env` for the monitoring exporter. At startup the bot logs
the active release ID, feature contract, feature count, training-data hash and
artifact verification result, logs an error when the stored artifacts no longer
match their checksums, and warns when `TABULAR_MODEL_PATH` points outside the
active release. The variable is deliberately unset by default: a profile that
never promotes paired releases keeps its plain model directory and publishes no
release gauges, so the release alerts cannot fire there. With the root set,
`scripts/export_operational_health.py` additionally publishes
`trading_model_release_present`, `trading_model_release_artifacts_ok`,
`trading_model_release_features` and `trading_model_release_age_seconds`, and
`deploy/trading-alerts.yml` pages `TradingModelReleaseMissing` when the root has
no usable `active` release and `TradingModelReleaseArtifactMismatch` when a live
artifact no longer matches its manifest. The exporter only reads the release
tree, so it keeps its `ProtectSystem=strict`.

#### Publishing and installing a model bundle

No release archive carries a model, so a machine that should run a paired release
has to receive it separately. `scripts/pack_model_release.py` (x86-64 worker side)
turns one already-promoted release into a single downloadable bundle plus a
SHA-256 sidecar:

```sh
python3 scripts/pack_model_release.py \
  --release-root /opt/trading-models \
  --release-id trading-2026-01 \
  --output-dir dist
```

That writes `dist/trading-model-trading-2026-01.tar.gz` and
`dist/trading-model-trading-2026-01.tar.gz.sha256`. The bundle contains exactly
the release directory - `manifest.json` plus the four paired artifacts - and is
built deterministically, so rebuilding the same release produces the same
checksum. Packing re-validates the release first: a directory whose artifacts no
longer match their manifest is refused and nothing is written.

Upload both files as extra assets of the normal `v*` bot release (the model
bundle is not a separate tag namespace, because the bot version is derived from
the `v*` tag):

```sh
gh release upload v1.0.38 \
  dist/trading-model-trading-2026-01.tar.gz \
  dist/trading-model-trading-2026-01.tar.gz.sha256
```

On the Pi or cluster node, `scripts/fetch_model_release.py` is the other end. It
ships in the Pi, x86-64 and cluster archives:

```sh
# Resolve the asset of a published bot release (public API, no token needed).
export TRADING_GITHUB_REPO=sikienzl/TradingBot
python3 scripts/fetch_model_release.py \
  --release-root /opt/trading-models \
  --tag v1.0.38 --release-id trading-2026-01

# Or install a bundle that was copied to the node by hand.
python3 scripts/fetch_model_release.py \
  --release-root /opt/trading-models \
  --file /tmp/trading-model-trading-2026-01.tar.gz
```

`--url <https url>` installs from any other HTTPS location, and
`--expected-sha256 <digest>` replaces the sidecar when only the checksum is
known. `TRADING_MODEL_BUNDLE_TAG` may hold the tag instead of `--tag`.

The install is deliberately not an activation: the archive is verified against
its checksum, the member set, paths and permissions are checked, the manifest is
validated against the paired contract, and the artifacts are written to a staging
directory that is only moved into `releases/<release-id>` after every checksum
has been re-checked on disk. A corrupt download, a swapped artifact, an unexpected
member or a path traversal aborts before the release root changes, and the
`active` symlink is never touched. Activate explicitly afterwards with
`--activate`, or with the scorecard-gated CLI:

```sh
python3 -m scripts.manage_model_release rollback \
  --release-root /opt/trading-models --release-id trading-2026-01
```

`src.model_release_bundle` is standard library only, like `src.model_release`, so
both ends work on a stock Pi without numpy or CatBoost installed.

This verifies the package contract and checksums, not profitability or hardware
compatibility. Run the selected HEF on the target Hailo device and complete the
paper/shadow evaluation before operator promotion to any live workload.

`src.train_catboost_model` also records its walk-forward folds in
`walk_forward` and their averages in `walk_forward_summary`, which the release
manifest stores per side so the operator can compare the CPU and Hailo
evaluation of the same release after promotion. `src.train_hailo_model` does not
run walk-forward evaluation yet, so its side reports no folds.

### 3. Dry-run / live trading
```sh
python3 -m src.trading_bot
```
- Docker's `SIGTERM` is handled through the bot's normal shutdown path so its
  analytics writer can close. Allow a sufficient grace period for
  `docker stop --time 30`; forced `SIGKILL` cannot run shutdown cleanup.
- Set `DRY_RUN=true` (default) to simulate trades without spending real funds.
- Set `SIMULATE_DATA=true` to use synthetic market data. For an offline run,
  also disable network-dependent features, including
  `SIMULATION_INITIAL_BALANCE_FROM_KRAKEN` and the external AI copilot.
  When Kraken balance initialization is enabled and no saved portfolio exists,
  startup can fetch the account balance.
- Set `SIMULATION_REGIME=uptrend|downtrend|sideways|crash|recovery|neutral|mixed` to shape the offline market regime.
- Trades are recorded to `trade_journal.csv`.

#### Public Kraken paper-trade recovery

For isolated public Kraken paper mode (`DRY_RUN=true`, `SIMULATE_DATA=false`,
`SIMULATION_INITIAL_BALANCE_FROM_KRAKEN=true`), a previously initialized
portfolio, no Kraken credentials, and `PERFORMANCE_LOG_ENABLED=true` are
required. `.env.paper_kraken.example` does not enable this mode by itself:
set `SIMULATION_INITIAL_BALANCE_FROM_KRAKEN=true` in a private configuration
and leave the Kraken credentials empty. Initialize a separate portfolio first
and use its matching state and journal paths. See the
[public paper runbook](../SERVER_README.md#separate-paper-run-with-public-kraken-market-data)
for initialization and isolation.

Run **only one writer** for a portfolio and journal, including during recovery.
The bot holds a non-blocking local process lock (`TRADING_EXECUTION_LOCK_FILE`,
default `.trading_execution.lock`) for its full runtime; another local process
will refuse to start. This is not distributed cluster coordination. Before a
paper trade is committed, the bot durably writes an intent next
to the portfolio as `.portfolio_state.json.trade-transaction.json`. The intent
contains the resulting portfolio, the exact journal row, and a hash of the
preceding journal. The bot then writes and syncs the journal, atomically saves
and syncs the portfolio, and removes the intent. On restart, a pending intent
is replayed before trading; a complete or partial row is handled without
duplicating the trade.

If persistence or replay fails, stop trading and restart with the **same**
portfolio and journal paths. A missing, altered, or incompatible journal, or a
damaged intent, causes recovery to fail closed. Keep all files intact for
investigation; do not delete the intent or edit the journal to force a restart.
If recovery cannot complete, reconcile the portfolio and journal from trusted
backups before resuming.

#### Live execution safety

Live mode uses a persistent portfolio snapshot at
`LIVE_PORTFOLIO_STATE_FILE` (default `.live_portfolio_state.json`). On startup,
the bot requires a successful Kraken open-order query and compares the saved
cash and holdings against Kraken free balances before proceeding. It refuses to
start if orders are open, the saved state is corrupt or mismatched, or crypto
balances exist without a reconciled snapshot. For an existing account, review
positions and fills manually and establish a trusted snapshot before enabling
live orders; never copy a paper snapshot into this path. Snapshot write
failures stop live execution.

Before each live order, the bot queries open orders for that market again and
refuses to submit while any order is open or the query fails. It does not
blindly retry a market-order timeout because the first request may have been
accepted; reconcile the order and account state before restarting. An
ambiguous submit timeout or unconfirmable fill also creates the persistent
kill-switch marker, blocking the next iteration and subsequent restarts.

For cluster mode only, enable the optional PostgreSQL advisory lease with
`TRADING_CLUSTER_EXECUTION_LEASE_ENABLED=true`,
`TRADING_CLUSTER_EXECUTION_LEASE_DATABASE_URL`, and a stable
`TRADING_EXECUTION_ACCOUNT_ID` shared by all candidate execution nodes. The Pi
profile does not need this database; the lease is required before more than one
cluster node can own the same Kraken account.

Create the file named by `TRADING_KILL_SWITCH_FILE` (default
`.trading_kill_switch`) to block all live buys and sells. Remove it only after
reviewing exchange orders, balances, and local state. The file is independent
of model and signal decisions. Keep it and
`TRADING_EXECUTION_LOCK_FILE` on persistent local storage with restrictive
ownership; do not remove the lock file while the bot is running.

### Cluster-wide shared safety state (CM5 profile, opt-in)

The lease above decides which node may execute; it does not share the guardrail
state. On the cluster profile you can additionally put the daily-loss budget, the
loss streak, the hourly BUY budget, the re-entry cooldowns, the kill switch and the
in-flight order record into the same PostgreSQL database, so latching the switch on
one node stops the other and a paper run cannot move live state:

```sh
# Same environment as the bot service - the CLI reads the same settings.
export TRADING_CLUSTER_SHARED_SAFETY_ENABLED=true
export TRADING_CLUSTER_EXECUTION_LEASE_ENABLED=true
export TRADING_CLUSTER_EXECUTION_LEASE_DATABASE_URL='postgresql://user@db.example:5432/trading'
export TRADING_EXECUTION_ACCOUNT_ID=main

.venv/bin/python -m scripts.manage_shared_safety_store.py status   # exit 0 only when healthy
.venv/bin/python -m scripts.manage_shared_safety_store.py init     # create the schema once
.venv/bin/python -m scripts.manage_shared_safety_store.py seed     # once, from local state
.venv/bin/python -m scripts.manage_shared_safety_store.py latch --reason "operator halt"
.venv/bin/python -m scripts/manage_shared_safety_store.py clear --reason "incident understood"
.venv/bin/python -m scripts/manage_shared_safety_store.py release-pending --reason "reconciled, no fill"
```

Order of operations and the rules that matter:

1. `init` creates the four `safety_*_v1` tables in
   `TRADING_CLUSTER_SHARED_SAFETY_SCHEMA` (default `trading_safety`). It is
   one-way: turning the feature off leaves the tables in place.
2. `seed` copies the reconciled local `TRADING_RISK_STATE_FILE` into the store and
   refuses if the store already holds state, so it can never replace live cluster
   state. Seed before the first node starts with the feature enabled.
3. `latch` is the cluster-wide equivalent of creating the kill-switch file, and it
   overrides every signal source on every node. `clear` and `release-pending`
   require a `--reason`; the three of them plus `init` and `seed` require `--yes`
   when there is no terminal.
4. `release-pending` only belongs to a reservation whose exchange outcome you have
   reconciled. The reservation is never expired automatically, because a timeout
   must not hand out a duplicate BUY slot.
5. The CLI never contacts the exchange and never places an order. It is the
   operator's hand on the shared state, nothing else.

Fail-closed behaviour to expect: with `DRY_RUN=false` a node whose shared state is
missing, stale or unreadable, or whose store is unreachable, refuses to start; a
dry-run node keeps running and records the reason. If the store is lost while the
bot runs, new orders are blocked instead of falling back to the local files, and
the local kill switch stays an independent second switch. Roll back by unsetting
`TRADING_CLUSTER_SHARED_SAFETY_ENABLED` on every node - each host is then back on
its own files. See [Configuration](CONFIGURATION.md) and
[Trading safety store](trading_safety_store.md).

Live trade rows include exchange-reported fees when CCXT reports them in the
quote currency or traded asset. A fee in another asset is preserved in
`exchange_fees`, while net-PnL fields remain blank rather than being presented
as net. Resolve those fees before using the affected rows for performance
decisions.

New entries exclude `EURC` by default through `EXCLUDED_COINS`; overriding
that list is configurable and does not liquidate existing holdings.
`MAX_ENTRY_SPREAD_BPS=100` blocks new entries when bid/ask is missing or the
spread exceeds 1%. It is checked before detailed OHLCV/model analysis and again
before the final news/order gate. Set it to `0` only when intentionally
disabling the spread guard. `MIN_ENTRY_ATR_PCT=0.012` requires ATR(14)/price to
be at least 1.2% for a new-entry candidate. This is a volatility proxy for
screening, not an expected
or guaranteed return; set it to `0` to disable the guard. If ATR data is
unavailable, the candidate is withheld.

With `TABULAR_BLOCK_ON_SELL=true`, a tabular prediction vetoes a new entry only
when its decision is SELL and both its sell probability and confidence meet
`TABULAR_SELL_BLOCK_MIN_PROBA` (0.50 in the paper example). A HOLD/HALTEN
decision or a low-confidence prediction does not trigger the veto. To use
Hailo for this filter, set `TABULAR_MODEL_BACKEND` to `hailo` and configure
the Hailo service settings; otherwise the configured CatBoost backend remains
in use.

Tabular inference uses Hailo first when selected, falls back to local CatBoost
on Hailo errors or invalid output, and preserves the rules signal if CPU
inference is unavailable. CPU loading is lazy on the Hailo path; Hailo-only
packages are not required on a standalone Pi.

The optional paid structured news veto is disabled by default and is absent from
the live profile. To enable it, configure `NEWS_VETO_ENABLED=true`,
`NEWS_VETO_API_URL`, `NEWS_VETO_API_KEY`, `NEWS_VETO_MODEL`, and optionally
`NEWS_VETO_MAX_CALLS_PER_DAY` (default 10, counted in `NEWS_VETO_STATE_FILE`).
The API key belongs only in the private environment file. The veto runs after
momentum, re-entry cooldown, spread and pre-trade cost checks, requires fresh
timestamped RSS items from the research signal or its per-item news store, and
can only block a candidate. Missing news, provider errors, invalid output, or an
exhausted budget block the candidate, and the blocked reason is recorded as
`news_veto:<reason>`. Because it fails closed, it needs a producer that is
actually running on the same host. Confirm that the provider supports the
requested JSON response mode and review its pricing before enabling it. See
[paid structured news veto](CONFIGURATION.md#paid-structured-news-veto).

This protocol assumes filesystem support for durable file and directory
`fsync` and atomic replacement. It cannot repair inconsistencies predating the
protocol, and it does not transactionally persist analytics-database writes or
in-memory risk and performance counters. It hashes the entire journal for
each paper trade, so cost grows with journal size. Other trading modes do not
use this transaction protocol.

Simulation helper scripts:
```sh
bash scripts/start_sim_bot.sh
bash scripts/stop_sim_bot.sh
```
Defaults:
- Uses `.env.simulation.example`
- Writes logs to `logs/sim_bot.log`
- Stores PID, process start time and Python path in `logs/sim_bot.pid`

These helpers are for Linux with `/proc`. Safe stopping also requires Linux
5.3+ with pidfd support and Python 3.9+ with `os.pidfd_open` and
`signal.pidfd_send_signal`; otherwise the stop helper refuses to signal the
process. Legacy PID files are rejected: inspect the recorded process and file
before removing or migrating one. The start helper checks that the process
survives its first second, not that the bot is fully ready; inspect the log.
Use only one start/stop operator for a given PID file.

Simulation regime comparison helper:
```sh
python3 -m scripts.compare_simulation_regimes --coins BTC,ETH,SOL,CHZ,VVV
```
This runs the bot's own market analysis against multiple synthetic regimes and prints the top recommendations side by side.

Pi wrappers for the comparison helper:
```sh
PI_HOST=local bash scripts/run_compare_simulation_regimes_on_pi.sh --coins BTC,ETH,SOL --regimes uptrend,crash,mixed --top 3
PI_HOST=local bash scripts/run_compare_simulation_standard_profiles_on_pi.sh
```
The first wrapper runs the comparison on the Raspberry Pi with the bot's service
user and virtualenv. The second wrapper executes the common default profile set
(`uptrend,crash,mixed`) for the standard coin basket. The examples run on the Pi;
from another host, set `PI_HOST` or `TRADING_HOST` to the SSH destination instead.

### 4. Backtesting

**Important:** `--backtest` reads `training_data.csv` and then continues into
the normal bot startup; it does not exit after the report. With live mode
configured, this can place real orders. Use a separate dry-run/simulation
configuration and stop the process after the report if you do not want the bot
to continue.

```sh
DRY_RUN=true SIMULATE_DATA=true python3 -m src.trading_bot --backtest
```
The example backtester evaluates each signal on the next bar, processes bars in
timestamp order, marks holdings using the latest price for each coin, and
estimates exchange fees and slippage (defaults: 0.2% and 0.1% per side).
Override the assumptions with `--backtest-fee-rate` and
`--backtest-slippage`. These results are only as representative as the input
data and strategy; they are not a live-performance forecast.

For an offline replay of the bot's shared rule-based recommendations against
historical OHLCV candles, collect data and run the chronological training /
holdout report:

```sh
python3 -m src.get_data
python3 -m src.historical_backtest --file full_crypto_data.csv \
  --initial-cash 19.50 --base-currency EUR
```

The collector currently retrieves up to 720 hourly candles per active EUR
market. The replay uses the same rule recommendation helper as live analysis,
executes on the next candle's open, and models fees, slippage, strict BUY
entries, the recent-PnL guard, fixed-percentage stop-loss/take-profit, and
maximum hold time. It resets the portfolio at the chronological holdout
boundary while retaining earlier candles for indicator warm-up; the holdout
PnL guard is seeded from training closes, not training positions. The report
shows candle freshness and warns for data older than 24 hours. Time exits are
resolved only at candle boundaries, so hourly bars cannot model the bot's
120-second code-default hold time precisely (`.env.example` sets 300 seconds).
It does not
model journal-driven coin exclusions, fallback/force-fill entries, optional
ML models, other runtime guards, ATR/trailing/partial exits, portfolio scaling
tiers, or exchange-specific fills. Small samples are
descriptive only; this replay is not a profitability forecast or a live-trading
recommendation.

For finer, continuing public-market observations, start the read-only recorder
in a dedicated data directory:

```sh
python3 -m src.public_market_recorder \
  --data-dir data/market_observations \
  --symbols ADA/EUR,ETH/EUR,LINK/EUR,NEAR/EUR,SOL/EUR,SUI/EUR
```

The recorder uses Kraken's public ticker and OHLCV endpoints only; it does not
load `.env`, use API credentials, read portfolio state, or submit orders. It
backfills up to 720 one-minute candles per market, then appends newly completed
candles and bid/ask/last ticker snapshots every 10 seconds. The output
directory holds `tickers.csv`, `candles_1m.csv`, and a `metadata.json` file
that records the schema and sampling settings. Existing data is never
overwritten; a configuration/schema mismatch or a second writer fails
explicitly. Run the recorder continuously for at least 30 days before using
the data for a forward evaluation. Ticker snapshots and OHLCV remain
observations of public quotes/candles, not proof of executable fills. The
recorder's host deployment and isolated replay procedure are in the
[server runbook](../SERVER_README.md).

Two read-only research reports describe a snapshot without touching the order
path. Neither is staged into the Pi archive and neither writes to the input:

```sh
python3 -m scripts.market_structure_report \
  /data/trading-snapshot/combined-2026-12-17/training_data.csv --window 120
python3 -m scripts.model_benchmark \
  /data/trading-snapshot/combined-2026-12-17/training_data.csv --splits 3
```

`market_structure_report.py` reports EWMA, Parkinson and Garman-Klass
volatility, the Hurst exponent, the variance ratio, a regime label and the
entropy of the return and up/down sequences per coin, over the full history
and over the most recent window. The rescaled-range Hurst estimate is biased
upward on short samples, so compare it against a random walk of the same
length and not against 0.5. A regime label is a descriptor: it never enables,
sizes or vetoes a trade, and a missing column or non-finite series is reported
as `unknown` rather than as a value.

`model_benchmark.py` runs a research-only comparison of classifiers on the
same purged expanding-window folds, label horizon and metric set the
production walk-forward evaluation uses, so the candidates stay comparable.
It also prints which of the model contract columns are real and which are
constant zeros, because a snapshot without indicator columns is silently
zero-filled during feature preparation; on such a snapshot the result measures
the feature set, not the learner. It prints the label mix and the majority-class
share, because accuracy is only meaningful above that share: on the 1-minute
recorder snapshot 97.1 % of the labels are `halten`, so a high accuracy there is
not evidence of skill. Judge a candidate on macro-F1, BUY support and calibration
rather than accuracy. No candidate from this script can be promoted: a release
requires a paired CPU and Hailo artifact produced by the training path with
`--feature-contract hailo`.

Trade-journal confidence-threshold analysis selects a candidate on the first
70% of chronological trades and reports its result on the final 30% holdout.
The report also warns when journal events are older than 24 hours, since stale
trade metrics should not be mistaken for current bot activity.

Dry-run execution costs are opt-in. Without them a dry run is gross of fees
and slippage and logs a startup warning; do not judge profitability from such
a journal (`scripts/trade_robustness_report.py --round-trip-cost-pct` can
apply a per-trade cost afterwards). Set `DRY_RUN_COSTS_ENABLED=true` to apply
`DRY_RUN_FEE_RATE=0.002` and `DRY_RUN_SLIPPAGE_RATE=0.001` per side; both rates
are fractions, not percentages. Slippage is a combined execution-cost
allowance, not a separately measured bid-ask spread. Buy fees are included in
the requested budget; sell proceeds are reduced by the sell fee. Simulated
cash, position basis and realized PnL include these assumptions, including
partial exits. Live order execution is unaffected. Existing positions retain
their recorded entry basis: enabling costs cannot reconstruct historical
entry fees, so only later execution costs are applied. Use a separate new
simulation and journal when comparing gross legacy and cost-aware results.

The CSV journal labels the execution mode and records reference prices,
fees and slippage for new trades. It also records gross reference-price PnL
and net PnL separately when both entry and exit references are available.
Legacy records are not retroactively made
net of costs; the existing PostgreSQL trade schema does not record these
additional cost fields. Cost assumptions are estimates, not actual exchange
fills or fees.

Win rate counts strictly positive sell-event PnL divided by all sell events.
Zero-PnL events are reported separately as break-even; partial sells each count
as an event rather than a fully closed position. These metrics describe the
journal's recorded PnL, which can contain historical gross results. A win
rate by itself does not establish profitability.

The recent PnL guard reports its state, latest close and journal freshness
even when inactive. Staleness is diagnostic and does not disable the guard.
`MAX_HOLD_SECONDS` is checked during the trading loop, not at a precise
deadline: market data, sequential analysis, ATR retrieval, retries and the
configured sleep all affect the delay. The bot logs iteration work before
position monitoring and, when a limit is reached, the effective per-coin
limit, overdue time and ATR-fetch duration. Missing market data or a failed
sell can delay an exit further. These diagnostics do not change exit priority
or relax any guard.

Each process gets a generated `run_id` (override with `TRADING_RUN_ID`) and a
SHA-256 fingerprint of non-secret bot settings. These are stored on CSV and
Postgres trade events to keep runs/configurations separate; credentials and
URLs are excluded from the fingerprint. Existing CSV journals are extended
atomically and historical rows are marked `legacy`. Closed trades also record
observed `mfe_pct` (maximum favorable excursion) and `mae_pct` (maximum adverse
excursion) from prices seen by the bot; these are sampled observations, not
intrabar extremes.

### 5. Prediction (standalone)
```sh
python3 -m src.predict # LLM + rule-based ensemble
```
CatBoost inference is available through `CatBoostTradingPredictor` in
`src.predict_catboost` and is integrated into the bot when
`USE_TABULAR_MODEL=true`; the module does not currently provide a standalone
command-line entry point.

### Optional Hailo-8 inference

The bot can use a separate Hailo-8 inference service without moving trading or
exchange credentials off the bot host. Configure the bot and Hailo service host
addresses for your own network.
CatBoost remains the default backend; no Hailo model is enabled by default.

The exporter trains a small tabular MLP and creates ONNX plus a strict
feature/normalization metadata contract:

```sh
pip install '.[hailo-export]'
python3 -m src.train_hailo_model --data-path training_data.csv
```

This only creates an ONNX model, not a Hailo HEF. Hailo Dataflow Compiler (DFC)
is not included on the Hailo runtime host; compile and validate the ONNX model
in a compatible DFC environment before configuring the inference service. The
existing image-classification HEFs on the cluster are not trading models.
Hailo must be explicitly enabled on the bot with
`USE_TABULAR_MODEL=true`, `TABULAR_MODEL_BACKEND=hailo`, `HAILO_SERVICE_URL`,
and a strong `HAILO_API_TOKEN`. A service
failure blocks entries for the affected coin; it does not fall back to
rules-only buying. Keep the token and service on a trusted, firewalled network:
the example HTTP endpoint does not encrypt traffic. The Hailo option is
preparation only and is not a profitability claim or live-trading
recommendation.

### Offline Hailo research experiments

`scripts/run_hailo_experiment.py` provides a first, agent-independent
experiment interface inspired by autoresearch. It does not run an AI agent:
the caller supplies a JSON proposal with exactly these bounded parameters:

```json
{"epochs": 100, "patience": 15, "learning_rate": 0.001}
```

`epochs` must be an integer from 1 to 300, `patience` from 1 to 50 and no
larger than `epochs`, and `learning_rate` from 0.00001 to 0.01. The model
architecture, features, labeling and evaluation are fixed. On a development
host with the `hailo-export` dependencies installed, use a chronological CSV
from `scripts/collect_hailo_training.py` and a new output directory:

```sh
python3 -m scripts.run_hailo_experiment \
  --data data/kraken_hailo_training.csv \
  --proposal proposal.json \
  --output-dir results/hailo-experiment-001
```

The output directory's parent must already exist; an existing output directory
is never overwritten. The runner trains both the fixed default baseline and
the proposed candidate on the same development data. It evaluates each ONNX
model's raw class predictions with three-class macro-F1 on a later holdout
which is excluded from training, early stopping, normalization and
calibration. `result.json` records metrics, parameters and data hashes; each
model directory contains its ONNX, metadata and calibration files. Protect
these potentially sensitive datasets and artifacts outside Git. All raw Hailo
input features must be present and finite; the return and volatility features
are derived from close prices by the training pipeline.

This is **offline research only**: no agent loop, HEF compilation, hardware
comparison, automatic shadow deployment or live promotion is implemented.
Repeating experiments on the same holdout can overfit it; use a fresh,
untouched time period for final assessment. Input features must be computed
causally. Macro-F1 does not measure trading profitability or risk. Before any
separate shadow test, compile and validate the model as described in the
server guide; never replace the existing shadow service or its state.

## Tests

```sh
.venv/bin/python -m pytest tests/ -v
```

## Troubleshooting

- TA-Lib import/build issues:
  - Debian Bookworm (Raspberry Pi): `libta-lib-dev` is typically unavailable. Build TA-Lib C from source if `pip install TA-Lib` fails.
- CatBoost runtime issues on Linux CI:
  - Ensure `libgomp1` is installed on the runner
- CI import errors like `ModuleNotFoundError` for project modules:
  - Run tests with `PYTHONPATH` set to the repository root
- Reproduce CI test command locally:
  - `.venv/bin/python -m pytest tests/ -v --maxfail=1 --junitxml=pytest-report.xml`

## Public Release Safety

Before changing repository visibility from private to public:

- Rotate all exchange API keys used during development.
- Confirm `.env` remains untracked and ignored.
- Run a secret scan over tracked files.
- Verify local test env files are not staged.
- Use least-privilege API permissions (no withdrawals).

See `SECURITY.md` for the full policy and reporting guidance.

## Community and Collaboration

- Code of Conduct: `CODE_OF_CONDUCT.md`
- Contributing Guide: `CONTRIBUTING.md`
- Issue templates: `.github/ISSUE_TEMPLATE/`
- Pull request template: `.github/pull_request_template.md`

## Disclaimer & Risk Warning

⚠️ USE THIS TRADING BOT AT YOUR OWN RISK!

This trading bot is provided "as is" without any warranties, express or implied. The author(s) and contributors are not liable for any financial losses, damages, or other negative consequences resulting from the use of this software.
Key Risks to Consider:

- Market Volatility: Cryptocurrency and financial markets are highly unpredictable. Past performance does not guarantee future results.
- Technical Failures: Bugs, connectivity issues, or exchange API changes may lead to unexpected behavior.
- Financial Loss: Trading involves risk, and you may lose part or all of your invested capital.
- No Guarantees: The bot’s strategies may not always be profitable. Always test thoroughly in a simulated environment before using real funds.

Important Notes:

- Backtest & Paper Trade First: Never deploy the bot with real money without extensive testing.
- Monitor Performance: Regularly check the bot’s activity to ensure it behaves as expected.
- Legal & Tax Compliance: Ensure compliance with local regulations regarding automated trading and taxation.

By using this bot, you acknowledge and accept full responsibility for all outcomes, including potential losses. The author(s) disclaim all liability for any damages arising from its use.

Trade responsibly!
