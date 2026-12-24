# Architecture Audit

Static repository review plus read-only inspection of both CM5 nodes on
2026-11-25. Status describes current evidence, not the desired architecture.
The live cluster workload inspected is paper/shadow only. Rows marked
**[✅ Implemented]** describe repository code that is covered by tests; where the
inspected cluster does not itself exercise that code path, the cluster column
stays **[⚠️ Partial]**.

## Status by profile

| # | Core area | Single Raspberry Pi | CM5 cluster |
|---|---|---|---|
| 1 | Data basis and model lifecycle | **[⚠️ Partial]** Paired contract/checksum manifest, full per-side validation reports and training provenance stored in the manifest, a read-only `validate` inspection command, atomic activation/rollback, a fail-closed read of which release is live and a checksummed bundle channel to install a promoted release on another host are implemented, and the release CLI plus a pack/install round trip are exercised end to end by deployment CI. Candidate training and DFC compilation remain separate operator steps. | **[⚠️ Partial]** Same paired release tooling, manifest reports, validation command, active-release reader and bundle install path; DFC and target-device validation remain external, and no x86 worker is deployed. |
| 2 | Decision pyramid and hardware fallback | **[✅ Implemented]** Volume, spread, and ATR gates run before any model or paid call, and the paid news veto runs after the pre-trade cost budget; the order is asserted end to end. Backend selection sits behind `src.inference_backend` with injected backends, and a dedicated CI job runs the Hailo→CPU→rules-only matrix with no Hailo package, device or model files installed. The backend that served each decision is counted on disk and exported as Prometheus gauges. | **[⚠️ Partial]** Same cascade, gates and per-decision backend counters; target-cluster service/device availability is not continuously exercised by CI, so a cluster fallback is detected from the exported backend mix rather than a readiness probe. |
| 3 | News integration | **[✅ Implemented]** RSS items retain `published_at`/`fetched_at`, are deduplicated, and are additionally appended to an immutable per-item JSONL store (`src/news_item_store.py`) with a point-in-time replay helper; the opt-in structured final veto reads that store and fails closed when it has no fresh item. The store is bounded by the shared retention policy (`src/jsonl_retention.py`, `deploy/jsonl-retention.timer`). | **[⚠️ Partial]** Same code is available, but the inspected cluster has no configured paid provider/credentials, no retention unit installed and no `research-signal` unit, timer or cron entry at all, so its signal was months stale and its news store absent; Hailo features do not consume news. |
| 4 | Hard risk and kill switch | **[✅ Implemented]** The daily anchor, loss-streak pause, hourly BUY budget and re-entry cooldowns are persisted in `TRADING_RISK_STATE_FILE` and restored at startup; unreadable or unwritable risk state blocks new entries and latches the persistent kill switch in live mode. | **[⚠️ Partial]** A cluster-wide shared switch and shared risk store are implemented and opt-in (`TRADING_CLUSTER_SHARED_SAFETY_ENABLED`, `src/shared_safety_store.py`): one daily-loss budget, loss streak, hourly BUY budget, kill switch and in-flight order reservation per account and mode, checked immediately before every order with no host-local fallback. Neither inspected node enables it and its schema has not been created there, so the observed cluster still runs the host-local pair. |
| 5 | Execution and costs | **[✅ Implemented]** Exchange fill/fee records, a pre-trade taker-fee + spread + slippage cost budget (`MAX_ENTRY_COST_BPS`), and a Kraken `cl_ord_id` per submission are in place; a submission timeout is reconciled instead of resubmitted and an unknown outcome latches the stop marker. Partial fills keep their requested amount in the journal, and `src.fill_reconciliation` now compares every journalled live order against the Kraken order history automatically (bot startup plus an hourly timer) and reports unmatched orders and quantity/fee differences, recording every pass in a bounded retained history so a mismatch can be dated. | **[⚠️ Partial]** Same controls and the same reconciliation code, but live exchange use remains unvalidated on the cluster. |
| 6 | Single-Pi vs cluster operations | **[⚠️ Partial]** Local process lock, persisted live snapshot, startup balance comparison, open-order refusal, uncertain-order latch, and automatic journal-to-exchange fill reconciliation with alerting exist; deriving a trusted position snapshot from Kraken fills still needs operator review. | **[⚠️ Partial]** Optional account-scoped PostgreSQL advisory lease supplements local locks, and the same database can carry the shared guardrail state and kill switch; shared PostgreSQL config and cluster deployment are operator prerequisites and neither node has either enabled, the reconciliation marker and pass history are host-local, and fill-to-position reconstruction remains manual. |
| 7 | Evaluation and scorecard | **[✅ Implemented]** GO/HOLD/NO-GO and HOLD for insufficient data are implemented, with Pi systemd automation. A fresh `GO` verdict is a prerequisite for `DRY_RUN=false` and for `scripts/manage_model_release.py promote`, and every run is additionally appended to an immutable per-run verdict history (`src.scorecard_verdict_history.py`) that the weekly tuning cycle reads as its evidence chain. | **[⚠️ Partial]** Same gate code and monitoring rules; the inspected cluster deployment still does not show scorecard automation as part of its active bot topology, so the gate reads the marker produced by the Pi/cluster `scorecard-status` timer. |
| 8 | Monitoring and alerting | **[⚠️ Partial]** Pi installer configures Alertmanager, a private HTTPS webhook relay, and kill-switch/Hailo/research health alerts plus bounded journal/bot-log/market-data staleness probes, scheduled-task exit-status markers for the daily review, weekly scorecard and weekly tuning units, disk-capacity gauges, fill-reconciliation presence/completeness/mismatch/staleness gauges plus pass-history streak, first-mismatch-age and history-freshness gauges, per-decision tabular inference backend mix gauges with fallback and rules-only alerts, opt-in active-model-release presence/verification gauges with missing-release and artifact-mismatch alerts, and an optional analytics-database probe; operator webhook configuration and staging delivery validation remain required. | **[⚠️ Partial]** Alert rules and relay are available in the repository, and the operational exporter publishes the shared-safety store/state/kill-switch/pending-order gauges behind the same enable flag, but cluster-specific installation/configuration, enabling the store and live receiver validation remain outstanding. |

### Third release profile: local x86-64 computer

As of 2026-12-17 the release workflow publishes a third package per `v*` tag,
`trading-bot-x86_64-<version>.tar.gz`, which corresponds to the README
"Local computer" row. It is a workstation/server runtime and research profile:
`src/`, the `docs/` guides, `requirements-x86_64.txt` (rules, optional CatBoost
and the analytics PostgreSQL writer; no torch/LLM and no Hailo packages), the
runtime and research `scripts/` entry points and
the one-shot `scripts/install_x86_64.sh`. No trained model is bundled in any of
the three packages: `model/catboost_trading_model/` is not tracked, so each
profile runs on `rules_only` tabular signals until an operator trains a model or
promotes a paired release. It installs no systemd units, so the
monitoring, alerting and scorecard-automation rows above do not apply to it, and
it is not the "future x86 worker" of the cluster topology: no such worker is
deployed, and the package must not become a runtime dependency for the Pi or the
cluster. Observed state: the profile has no host running it; the evidence is the
artifact, the staging/required-file guard
(`.github/scripts/tests/test_x86_64_package_manifest.py`) and the CI
`x86-profile-install` job, which resolves `requirements-x86_64.txt` and imports
the packaged entry points on Python 3.12 and 3.13. The two audit columns above
describe the code paths each area implements for the Pi and the cluster; the
x86-64 profile runs the same `src/` tree as the Pi plus the research scripts, so
its status equals the Pi column for areas 1-5 and 7, and it has no monitoring
installation (area 8) or systemd automation (area 6).

The Pi installer now also states its host requirement explicitly: it stops on a
non-`aarch64` host because no pinned dependency in `requirements-pi.txt`
publishes a 32-bit ARM wheel, and it provisions CPython 3.12 with `uv` when the
distribution Python is older (Debian Bookworm ships 3.11). The release floor is
`requires-python >=3.12`; `tests/test_x86_64_package_manifest.py` fails if either
installer's `PYTHON_FLOOR_MINOR` drifts away from it.

## Findings and evidence

### 1. Data basis and model lifecycle

`src.train_catboost_model.train_val_split_time`,
`_purge_training_boundary`, `generate_walk_forward_splits`, and
`run_walk_forward_evaluation` provide chronological validation and a forward
label purge. `train_model` saves a CatBoost model and metadata, including a
training-data hash and optional fixed Hailo feature contract. The separate
`src.train_hailo_model.prepare_hailo_data` repeats a chronological purged split;
`train_and_export` emits ONNX plus metadata for a later DFC compilation step.
`src.model_release.promote_release` verifies paired CPU/Hailo feature and label
contracts plus the training-data hash, copies immutable artifacts, records
checksums, and atomically activates the release. The manifest also carries a
`validation_reports` side for CPU and Hailo - each side's feature contract,
features, label map, validation metrics, training provenance and walk-forward
folds as recorded by the trainer - so an operator can review what a release
actually measured after promotion instead of only before it. Promotion requires
the validation metrics and provenance to be present on both sides, and
`validate_release` re-checks the stored manifest against the release contract and
the artifact checksums without touching the active release.
`rollback_release` verifies checksums before switching back.
`scripts/manage_model_release.py` exposes `promote`, `validate` and `rollback`,
ships inside the Pi package, and `.github/scripts/tests/test_model_release_cli.py`
drives a full promote/validate/rollback cycle in the release tooling job, which
also proves the CLI stays importable without numpy, pandas or CatBoost.
A promoted release can now be moved between machines as one unit. Because no
archive ships a model, `src.model_release_bundle` packs a validated release
directory into a deterministic `trading-model-<release-id>.tar.gz` plus a
`sha256sum` sidecar (`scripts/pack_model_release.py`, x86-64 worker side) and
installs such an archive on another host (`scripts/fetch_model_release.py`,
shipped in the Pi, x86-64 and cluster packages). Both ends are standard library
only and fail closed: packing re-validates the release first, and reading an
archive rejects an unexpected member, a traversal or non-normalized path, a
symlink or non-regular member, world-writable permissions, a missing artifact, a
manifest that is not a paired release or a manifest ID that disagrees with its
directory - all before a byte is written. Install stages inside `releases/`,
re-checks every checksum on disk and only then moves the directory into place, so
a tampered bundle never becomes a rollback target, and it never touches `active`:
activation stays the explicit `rollback`/`--activate` step. Bundles are published
as extra assets of the normal `v*` bot release, not a separate tag namespace,
because the bot version is derived from the `v*` tag and the release workflow
only triggers on it; `release.yml` says so in its body and stages both scripts
and the module in both package manifests.
Which release is live is now readable without a shell command.
`src.model_release.read_active_release` resolves `TRADING_MODEL_RELEASE_ROOT`,
follows only an `active` symlink that points at a directory directly under
`releases/`, re-checks the manifest shape and re-hashes every artifact, and never
raises: a missing, dangling, absolute or out-of-tree link, a malformed manifest,
or a tampered artifact is reported rather than treated as a valid release.
`src.bot_bootstrap.log_active_release` uses it at startup to log the release ID,
contract, feature count, training-data hash and verification result, to log an
error when the live artifacts no longer match their manifest, and to warn when
`TABULAR_MODEL_PATH` points outside the active release.
`scripts/export_operational_health.py` publishes the same state as gauges and
`deploy/trading-alerts.yml` pages a missing release or an artifact mismatch. The
root is opt-in per host, so a profile that never promotes paired releases
publishes no release gauge and cannot match either alert. Observed on the
inspected deployments: `TRADING_MODEL_RELEASE_ROOT` is not set there yet, so this
visibility is implemented and tested but not yet active on the live cluster.
`scripts/update_autoresearch_signal.py` and the tuning cycle support research/parameter updates, but do not establish a
separate x86 training worker or automatic DFC/promotion workflow.

Packaging is now checked against the same contract. `src.model_provenance` is a
stdlib-only checker for a model directory (`catboost_model.cbm` plus
`metadata.json`) that reuses `src.model_release`'s `PROVENANCE_KEYS` and
`REQUIRED_VALIDATION_METRICS`: feature contract, feature list, label map, a
SHA-256 `training_data_sha256`, training provenance, the five validation metrics
and the two numeric thresholds. It runs on the staged copy in both the Pi and the
x86-64 staging steps of `release.yml`, `scripts/create_pi_release.sh` calls it
before its own copy, and `.github/scripts/cluster_release.py` refuses to build a
cluster archive containing a tracked model directory whose metadata fails the
contract. The previously bundled legacy model (metadata with only
`trained_at`/`features`/`label_map`/`validation.accuracy`, which
`scripts/manage_model_release.py promote` could never accept while
`src/predict_catboost.py` still executed it) is removed from the repository, so
no profile ships a model at all and each falls back to `rules_only`. Observed
state: no deployment has a model directory yet; the gate is proven by
`tests/test_model_provenance.py` and the packaging tests in
`.github/scripts/tests/`, not by a live host.

Every release profile now also proves the channel itself, not only that its files
were copied. `.github/scripts/cluster_release.py` lists `src/file_integrity.py`,
`src/model_release.py`, `src/model_release_bundle.py`,
`scripts/manage_model_release.py` and `scripts/fetch_model_release.py` as required
cluster archive members, so a node can always validate, install and roll back a
release without a repository checkout; `scripts/pack_model_release.py` is packaged
but deliberately not required, because publishing stays on the x86-64 worker that
builds a candidate. The `x86-profile-install` job imports the whole channel inside
the freshly resolved `requirements-x86_64.txt` environment, and the backend-free
`inference-matrix` job runs the channel tests on an interpreter that has neither
numpy, pandas, CatBoost, ccxt nor Hailo - the same fallback a rules-only node
runs on. `tests/test_model_channel_dependencies.py` keeps that property honest by
asserting the channel modules import nothing outside the standard library plus this
repository, and that the tests the backend-free job runs need nothing beyond pytest.
Observed state unchanged: these are build-time proofs, and no published bundle or
live installation exists yet.

**Next:** Automate candidate training, DFC compilation, target-Hailo validation,
and explicit promotion on the planned x86 worker. Set
`TRADING_MODEL_RELEASE_ROOT` on a deployment that has promoted a paired release
and confirm the release gauges and both new alerts on the live receiver. Publish
a bundle for a real promoted release and install it on a live node with
`scripts/fetch_model_release.py`; the channel is implemented, gated per profile in
CI and covered by tests, but no published bundle exists yet, so no deployment has
installed one.

### 2. Decision pyramid and hardware agnosticism

`src.coin_analysis.analyze_coin` calculates rules, optional general ML, and an
optional tabular prediction. `src.market_analysis.select_analysis_coins`
applies minimum volume and configured spread gates before OHLCV/model work;
`analyze_coin` suppresses optional inference when ATR is unavailable or below
the configured threshold. The Mammouth integration
in `src.ai_copilot_service.py` remains a bounded parameter copilot, separate
from the opt-in structured news veto.

`src.inference_backend.build_tabular_predictor` is the single selection point
for the optional tabular model. It receives the logger and config and, for the
Hailo backend, builds `src.inference_fallback.TabularInferenceFallback`, which
tries the remote Hailo predictor, falls back to a lazily constructed CPU
CatBoost predictor, and finally emits a HOLD result with `backend=rules_only`
that preserves the existing rules signal. Invalid predictions are rejected at
every stage. The Hailo and CatBoost modules are imported only inside the default
factories, so importing the selection module pulls in no backend package, and
both backends are injectable, which is what makes the cascade testable without a
Hailo package, device or reachable endpoint.

`tests/test_inference_backend.py` covers the matrix: Hailo available -> Hailo, a
failing Hailo endpoint or invalid Hailo prediction -> CPU, no Hailo
package/device -> CPU, and CPU unavailable -> rules-only, including the log line
for each transition and that a construction error outside the documented
fallback set still propagates. `tests/test_decision_pyramid_ordering.py` walks
the real collaborators and asserts the recorded stage order
volume -> spread -> ATR -> inference -> cost budget -> paid news veto -> order,
so a candidate rejected by a technical gate performs no model call and no paid
call. The CI `Inference fallback matrix` job runs both files with only
pytest/numpy/pandas/ccxt installed and asserts that `hailo_platform`, `catboost`
and `sklearn` are not importable, i.e. it is the single-Pi no-device profile.
`tests/test_hailo_inference.py` still covers the inference/service contracts and
the CI Hailo export job is separate.

The selected backend is additionally recorded per decision. Every tabular
prediction returned by `analyze_coin` is counted by
`src.inference_decision_stats.py`, which reuses the `backend` tag the fallback
cascade already emits and keeps a cumulative counter file
(`results/inference/backend_stats.json` by default, written atomically and
throttled so a fast loop cannot hammer the SD card). A candidate that never
reaches inference - rejected by the volume, spread or ATR gate - produces no
counter, so the mix describes real inference decisions. A missing, unreadable or
wrong-version counter file is treated as unknown and never invents a backend,
and a counter write failure is logged once and never changes a decision.
`scripts/export_operational_health.py` publishes the mix as
`trading_inference_decisions_total`, `trading_inference_backend_share` and
`trading_inference_stats_age_seconds`, reading only, so it stays compatible with
the exporter's `ProtectSystem=strict`. `deploy/trading-alerts.yml` then alerts
when a deployment with tabular inference enabled has no counters at all
(`TradingInferenceBackendCountersMissing`), when a Hailo-profile deployment
served most decisions from CPU or rules-only
(`TradingInferenceBackendFallback`), and when any deployment drifts into
rules-only (`TradingInferenceRulesOnlyDecisions`). A CatBoost-only Pi publishes
`trading_inference_expected_backend_hailo=0`, so the fallback alert cannot fire
on a profile that never expects Hailo. `tests/test_alert_rules.py` asserts the
gauge set per profile, and the CI inference-matrix job runs the counter tests on
the no-package profile.

**Next:** Exercise the target-cluster Hailo service and device availability
continuously (readiness probe plus alert on the cluster profile), so a fallback
is detected before the exported backend mix has drifted rather than after.

### 3. News feed and veto schema

`scripts/fetch_research_signal.py` supports RSS/Atom and Fear & Greed. RSS
records now require a valid, non-future publication timestamp, retain per-item
`published_at` and `fetched_at`, and deduplicate by link or content/time hash.
Every scored item is additionally appended to an immutable per-item store
(`src/news_item_store.py`, default `data/research_news_items.jsonl`). Each line
is a canonical JSON record with both timestamps, the provider, a content hash
and a stable `record_id`, so re-running the hourly fetch never duplicates an
item and never rewrites history; `replay_news_items()` returns the point-in-time
view a simulated decision would have seen.
`src.api_models.NewsVetoPayload` validates `sentiment_score`, `event_risk`,
`veto_buy`, and `reason`. `src.news_veto.evaluate_news_veto` can run only after
momentum and cooldown checks, is disabled by default, uses a persisted daily
call budget, and fails closed on stale/missing data or malformed/provider
errors. When the signal file points at a store (`integration.news_store_path`,
or `RESEARCH_NEWS_STORE_PATH`), the veto reads the durable per-item records
instead of the aggregate file and fails closed if that store has no fresh item.
A store failure never fails the research signal itself.

**Next:** Validate the selected provider's structured-output support and pricing
in staging before enabling the paid veto. The per-item store is no longer an
operator growth risk: `src/jsonl_retention.py` rewrites it under the store's own
exclusive lock to an age horizon plus a record floor that keeps the dedupe window
intact, keeps a rotating backup, and publishes a `src.task_status` marker; the Pi
profile installs it as `jsonl-retention.timer`. The inspected cluster has no such
unit, and only one writer per store may prune it.

The remaining gap was scheduling, not schema: the inspected nodes have no
`research-signal` unit, timer or cron entry and no fetch log, so the only signal
on disk was a Fear & Greed snapshot dated 2026-05-02 and the per-item store did
not exist. That state is not neutral - the bot rejects a signal older than
`AUTORESEARCH_MAX_AGE_MINUTES=180` and the veto fails closed, so a stale signal
is an active veto. `src/research_watch.py` / `scripts/check_research_signal_health.py`
now watch the signal and the store from an operator workstation over read-only
SSH (never fetching, never installing anything remotely), and
`deploy/research-fetch.service`/`.timer` run the same fetcher there with
`--providers fng,news` and the store enabled, so the immutable news history
accumulates before the next dated snapshot. See
[Monitoring](MONITORING.md#research-signal-watch).

### 4. Hard risk and kill switch

`src.risk_guardrails.can_open_new_positions` enforces the daily-loss budget,
loss-streak pause, and hourly BUY budget, and
`resolve_reentry_cooldown_seconds`/`is_coin_in_reentry_cooldown` scale the
per-coin re-entry cooldown with the ATR regime. The state behind those gates is
now durable: `src.risk_state.read_risk_state`/`write_risk_state` store the daily
anchor, loss streak, BUY pause, hourly BUY timestamps, and last-sell timestamps
in `TRADING_RISK_STATE_FILE` through an atomic replace, and
`CryptoTradingBot._restore_risk_state` reloads them at startup while every close,
BUY, and anchor refresh persists them again. A missing file stays neutral; an
unreadable or invalid file sets `risk_state_unreadable`, which blocks every new
entry with an explicit reason. If the file cannot be written, dry-run mode keeps
entries blocked, and live mode additionally latches the persistent kill switch
(`src.kill_switch.activate_kill_switch`, `TRADING_KILL_SWITCH_FILE`) and stops.
`src.execution_service.execute_real_trade` checks that marker before all live
orders, so the guardrails and the switch always veto any signal source.

The CM5 profile can now share that state instead of keeping it per host. With
`TRADING_CLUSTER_SHARED_SAFETY_ENABLED=true` the same guardrail state, the
persistent kill switch and a new in-flight order reservation live in the safety
schema of the lease database (`src/shared_safety_store.py` on top of
`src/trading_safety_store.py`), scoped by account, venue and mode, so a switch
latched on one node stops the other and a paper run cannot move live state. The
Pi and x86-64 profiles keep the host-local files above through
`LocalFileSafetyBackend` and never open a database connection. There is no
fallback in either direction: a cluster node in live mode refuses startup while
the shared state is missing, stale or unreadable, and stops placing orders if the
store is lost later. `scripts/manage_shared_safety_store.py` is the
operator-controlled latch (`latch`/`clear`/`release-pending`) and never contacts
the exchange.

**Next:** The shared store is implemented and tested but not enabled on either
inspected node, and its schema has not been created there. Create it, seed from
the reconciled local state, and exercise `latch` against the actual shared
database before running more than one bot process against one account.

### 5. Execution and fee logic

`src.dry_run_execution` models configurable fees and slippage. `src.market_data`
retries transient market-data errors, and `src.execution_service` catches
Kraken/CCXT exchange errors. Live fill confirmation preserves the final order
record and includes quote/traded-asset fees in entry basis and net sell proceeds
when they can be converted. Unknown fee assets are preserved and leave journal
net-PnL fields blank. The configured spread ceiling is checked before detailed
analysis and again before entry. `src.execution_costs` then estimates the taker
fee (from the parsed market, or `LIVE_TAKER_FEE_RATE`), the bid/ask spread, and
`LIVE_SLIPPAGE_RATE`, and `execution_cost_block_reason` rejects an entry whose
total exceeds `MAX_ENTRY_COST_BPS`; the estimate is journaled in the `est_*`
columns. A quote that cannot be matched to the reference price contributes no
spread instead of an invented one. `src.order_submission.submit_market_order`
sends a deterministic `cl_ord_id` and, after a `ccxt.NetworkError`, looks the
order up in the open/closed lists instead of resubmitting; an outcome that stays
unknown latches the kill switch rather than risking a duplicate. Partial fills
keep `requested_amount_coin` and `partial_fill` in the journal.

Journal rows are now checked against the exchange automatically.
`src.fill_reconciliation` reads the recent live rows of the journal
(`src.journal_order_reader`, bounded tail, `dry_run=false` only), fetches the
account order history (`src/exchange_order_history`, one page per symbol scope
with a scope cap, plus an explicit `clientOrderId` lookup for an order outside
the window), and classifies each row as `matched`, `partial_fill`, `unmatched`
or `not_checkable` while comparing filled quantity and fee in the base currency
(`src/fill_reconciliation_report` writes the summary marker and JSON report).
`src.bot_runtime.run_fill_reconciliation` runs one pass inside the execution-
owner lock after the live scorecard gate and before the trading loop, and
`deploy/fill-reconciliation.timer` repeats it hourly; `scripts/reconcile_fills.py`
is the manual command with stable exit codes. The pass is read-only and never
places, cancels, or rewrites anything, so it cannot interact with the risk
guardrails; a missing credential, unreadable journal, or failing exchange call
makes the pass `incomplete` ("nothing verified") rather than clean, and a
finding is logged and alerted instead of vetoing a trade.

Every pass is also recorded in a bounded history. `src.fill_reconciliation_history`
appends one line per pass to `results/fill_reconciliation/pass_history.jsonl`
(`TRADING_FILL_RECONCILIATION_HISTORY_FILE`) from both writers - bot startup and
the timer command - keyed by the pass timestamp so a retried pass is a duplicate,
under the same exclusive `flock` the JSONL stores use and fsynced before the lock
is released. The single-slot marker still answers "is it broken now"; the history
answers "since when", which the marker cannot: the health exporter publishes
`trading_fill_reconciliation_mismatch_streak` and
`trading_fill_reconciliation_mismatch_age_seconds` from it, so a mismatch that
survives repeated passes and one that has persisted for a day escalate instead of
re-firing the same warning, and `history_never_reconciled`/`history_age_seconds`
show that no pass was recorded at all. Retention is decided: the history is the
third store of `src.jsonl_retention` (`jsonl-retention.timer`, 90 days and a
1024-record floor, which stays above the 1000-record read window the streak is
counted from), so the file cannot grow without bound on a Pi.

**Next:** Validate the cost budget, idempotency path, and reconciliation against
the live exchange on a staging account before enabling live trading on either
profile. Reconstructing a trusted position snapshot from the reconciled fills is
still an operator step.

### 6. Runtime modes, locking, and reconciliation

The Pi deployment packages the bot as a standalone service. Live mode holds a
local `fcntl` process lock, persists a strict portfolio snapshot, compares it
with Kraken free balances at startup, and refuses startup on open orders or
untracked holdings. Every order checks for an existing open order. This does
not reconstruct positions from Kraken fills; operators must reconcile
mismatches and establish a trusted snapshot. The market recorder has a
separate file lock.

The inspected cluster separates `.74` bot/paper workloads from `.75` Hailo
inference through a restricted localhost SSH tunnel. The current shadow run is
isolated and simulated. An optional PostgreSQL session advisory lease is now
available for candidate execution nodes and must be explicitly pointed at a
shared database before cluster use. Since 2026-12-24 the same database can also
carry the shared guardrail state, kill switch and order reservation
(`TRADING_CLUSTER_SHARED_SAFETY_ENABLED`), which additionally requires the lease
and reuses its connection string rather than introducing a second one. The
single-Pi profile does not require
PostgreSQL. `cluster-starter/` is
generic infrastructure and its sample inventory does not map the production
addresses.

**Next:** Configure and exercise the shared PostgreSQL lease, and the shared
safety store on top of it, on the actual
cluster before enabling multiple execution candidates. Startup balance/open-
order checks are implemented and journal fills are reconciled against the
exchange automatically, but the reconciliation marker and the pass history are
written and read on one host only: they are not shared between nodes, and exact
fill-to-position reconstruction remains an operator step.

### 7. Evaluation and scorecard

`src.go_no_go_scorecard.evaluate_verdict` implements GO/HOLD/NO-GO; hard
failures produce NO-GO and soft/insufficient evidence produces HOLD. The
scorecard service/timer and status exporter are included in `deploy/`, with
Prometheus alerts in `deploy/trading-alerts.yml`. Pi release documentation
includes the scorecard timer. The active `.74`/`.75` service inspection did
not show a cluster scorecard status unit; the Hailo shadow runbook does not
make scorecard status a promotion gate.

Since `src.scorecard_gate` the verdict is also an execution prerequisite
rather than only a report. The gate reads the marker that
`scripts/run_weekly_scorecard.sh` already writes - `results/scorecards/latest_status.env`
with uppercase keys on every run, plus `results/scorecards/latest_status.json`
when `STATUS_JSON_ENABLED=true` - and allows an action only when the verdict is
`GO`, the timestamp parses, the age is within `SCORECARD_GATE_MAX_AGE_SECONDS`
(default eight days, one weekly cycle plus slack), and the run was not a
`maintenance_override`. A missing, empty, malformed, stale or non-`GO` marker
fails closed, and every reader returns `None` instead of raising so a broken
marker can never be read as approval. `src.bot_bootstrap.validate_startup_config`
refuses `DRY_RUN=false` before the exchange client or the execution lock is
created, `src.bot_runtime.run_bot` re-checks the same gate immediately before the
trading loop, and `scripts/manage_model_release.py promote` refuses to swap the
active model pair. `rollback` is deliberately not gated: reverting to a
previously validated release must stay possible, especially after a `NO-GO`.
The explicit operator overrides (`SCORECARD_GATE_ENABLED=false` for the bot,
`--no-require-go-verdict` for promotion) are logged loudly because they remove
the last pre-trade gate. The operational-health exporter publishes
`trading_scorecard_gate_enabled`/`_live_enabled`/`_allowed`/`_age_seconds`, and
`TradingLiveModeScorecardGateBlocked` (critical) plus
`TradingLiveModeWithoutScorecardGate` (warning) alert when a deployment is
configured for real orders without the evidence; a `DRY_RUN=true` profile
publishes `live_enabled 0` and can never match either rule.
`tests/test_scorecard_gate.py`, the gate cases in `tests/test_bot_bootstrap.py`,
`tests/test_bot_runtime.py`, `tests/test_manage_model_release_gate.py` and
`tests/test_alert_rules.py` cover missing, stale, `HOLD`/`NO-GO`/`ERROR`,
maintenance-override and marker-precedence paths.

Since `src.scorecard_verdict_history` the verdict is also durable history rather
than only the last snapshot. `scripts/run_weekly_scorecard.sh` appends one JSONL
record per run (verdict, run mode, exit codes, reason, profile, report file and
the scorecard metrics) to `results/scorecards/verdict_history.jsonl`, and the
same wrapper installs an `EXIT` trap so an early abort publishes an
`ERROR`/`HOLD` marker for the current run instead of leaving the previous
verdict standing. The `(timestamp_utc, verdict, report_file)` triple is the
record identity, a torn final line is repaired inside an exclusive lock, and
every reader only reads a bounded tail (line limit plus byte cap) and fails
closed to "no evidence" instead of raising. `resolve_scorecard_status()` prefers
the JSON marker, then the env marker, then the newest history record and tags
the result with the `source` used; the weekly tuning chain reads through it, so
the default Pi profile - where `STATUS_JSON_ENABLED=false` and only the env
marker exists - is no longer treated as having no evidence. The live-trading
gate deliberately keeps reading only the two markers: after an aborted cycle the
stale `GO` marker is not evidence about the current record, so it fails closed
rather than falling back to history. `tests/test_scorecard_verdict_history.py`
and `tests/test_run_tuning_cycle.py` cover append/dedupe, torn-tail recovery,
the three-source precedence, the age limit, the recent `NO-GO` guard and the
wrapper marker.

**Next:** Run the weekly scorecard on the cluster profile itself (the inspected
`.74`/`.75` topology has no scorecard unit) so the gate has local evidence there,
and keep the Hailo shadow runbook aligned with the promotion gate. Verdict
history retention is now repository code rather than an operator step:
`src/jsonl_retention.py` prunes the append-only history to an age horizon and a
record floor above the reader window, and the Pi profile runs it from
`jsonl-retention.timer`; the inspected cluster has no retention unit installed.

### 8. Monitoring and alerting

`src.public_paper_dashboard` exposes a read-only dashboard and has access
control/read-only tests. The dashboard container was active on `.74` during
inspection. Prometheus rules alert on scorecard NO-GO/HOLD/missing and stale
portfolio snapshots. The Pi monitoring installer deploys a 30-second
operational-health textfile exporter, Alertmanager, and a loopback-only relay
to a private HTTPS webhook. Rules cover kill-switch activation, configured
Hailo health, missing/stale research, and missing health metrics in addition to
scorecard/snapshot status. Since `src.data_staleness` the exporter also probes
the bot's own inputs - the trade journal, the bot log, and, when configured,
the market recorder directory - so a silently stopped collector or bot process
is observable instead of reading as zero everywhere; the matching
`TradingBotLogMissing/Stale`, `TradingJournalStale`, and
`TradingMarketDataMissing/Stale` rules close the 2026-11-16 class of outage
where the collector died for days while the daily report still exited 0. Each
probe reads a bounded tail and fails closed to "absent". Since the
`src.task_status` reader, the scheduled wrappers
(`scripts/run_daily_dryrun_review.sh`, `scripts/run_public_paper_daily_report.sh`)
rewrite a `exit_code`/`started_unixtime`/`finished_unixtime` marker after every
attempt, and the same exporter publishes `trading_task_status_present`,
`trading_task_last_exit_code`, and `trading_task_last_run_age_seconds` per
configured task, plus `trading_disk_total_bytes`/`trading_disk_free_bytes`/
`trading_disk_used_percent` capacity gauges from `shutil.disk_usage` and - only
when `ANALYTICS_DB_URL` is set - `trading_analytics_database_enabled`/`_up`/
`_size_bytes` through a lazily imported `psycopg` probe. The matching
`TradingScheduledTaskFailed/MarkerMissing/Stale`, `TradingDiskSpaceLow`,
`TradingDiskUsedPercentHigh`, and `TradingAnalyticsDatabaseUnavailable` rules
make a failed or never-started timer and a full volume alertable;
`tests/test_alert_rules.py` rejects a rule that references a metric no exporter
emits. Disk capacity needs no extra exporter, so the Pi profile is covered by
the same 30 s timer, and the analytics probe stays optional there. No
organization-specific webhook credential or staging delivery evidence is
included in Git.

The inspected cluster is the gap this closes: the `.74` node runs the public
market recorder, which is the only Kraken WebSocket v2 data source feeding the
training snapshots, and it also holds the `trading_market_data_*` rules, but it
runs no Prometheus, no PnL/operational-health exporter and no trading timers, so
those rules never evaluate there. `src.recorder_watch` plus
`scripts/check_recorder_health.py` now watch that recorder from an operator
workstation instead: a read-only probe (bounded `tail` reads only) over one SSH
connection as the `trading` service user, checking the recorder's own status
marker, the newest 1-minute candle row and every configured market, per-UTC-day
candle row counts against the 90 % coverage floor, and free bytes on the volume
holding the CSVs. It publishes a `src.task_status` marker and exits `0`/`1`/`2`
for clean/findings/probe-failure, so it is a check rather than a dashboard.
`deploy/recorder-watch.service`/`.timer` are workstation `systemd --user` units
and deliberately carry no `User=`; nothing is installed on the recorder host,
which is why the host is never hard-coded in the unit files.
`tests/test_recorder_watch.py` pins the probe payload as read-only, the symbol
list against `src.public_market_recorder.DEFAULT_SYMBOLS`, malformed-line
tolerance, every finding code, transport failure, the marker contract and the
CLI. This is workstation/operator tooling: no installer enables these units and
the Pi and x86-64 archives do not carry them, so no release profile's runtime
changes; the cluster source archive packages `deploy/` and `scripts/` wholesale
and therefore ships the files without any node being configured to run them.

The same gap existed for the external-influence input, and it was silent in a way
that changes decisions: `deploy/research-signal.service`/`.timer` are in the
repository but are not installed on the inspected nodes - no unit, no timer, no
cron entry, no fetch log - so the only research signal on disk was a Fear & Greed
snapshot dated 2026-05-02 and the append-only news store did not exist. A stale
signal is not a neutral absence: the bot refuses a signal older than
`AUTORESEARCH_MAX_AGE_MINUTES=180`, and `src.news_veto` fails closed, so the same
state answers `no_fresh_news` and vetoes every BUY once the veto is enabled.
`src.research_watch` plus `scripts/check_research_signal_health.py` now probe the
signal and the news store from an operator workstation with one bounded read-only
`/bin/sh` payload over SSH, reporting `signal_missing`,
`signal_timestamp_unparseable/in_future/stale`, an unusable
`sentiment_score`/`confidence`/`risk_score`/`market_regime`,
`news_store_missing/empty/unreadable/stale` and disk headroom, and publishing a
`src.task_status` marker with the same `0`/`1`/`2` exit contract. Because nothing
produced a signal anywhere, `deploy/research-fetch.service`/`.timer` schedule the
fetcher itself on the workstation (`--providers fng,news` with the news store
enabled, writing only inside the operator checkout under git-ignored paths), and
`deploy/research-watch.service`/`.timer` check that work half an hour later. The
watch never fetches: reading the input must not depend on the component whose
freshness is in question. `tests/test_research_watch.py` pins the probe payload as
read-only and bounded, the top-level-key extraction against the documented payload
contract, the store path against `src.news_item_store.DEFAULT_NEWS_ITEM_STORE_PATH`,
every finding code, transport failure, the marker contract and the CLI.

**Next:** The recorder host still has no monitoring of its own. Either install
the operational-health exporter and Prometheus on the cluster profile (which the
inspection shows is not done) or keep the workstation timer as the only alarm;
either way the hourly watch is a detector, not a replacement for the archival
audit in `docs/public_market_data_audit.md` before a snapshot is built. The
research fetch stays on the workstation as well: the cluster and Pi profiles
still ship no `research-signal` unit, so a bot that enables `NEWS_VETO_ENABLED`
without a local producer keeps failing closed, and the watch reports that as
`signal_missing` rather than letting it pass as healthy.

The scheduled-task probe covered only the two daily report wrappers, so the
weekly scorecard and weekly tuning units could fail - or never start - without
any signal, and `scorecard.timer`/`tuning-cycle.timer` did not name their
`Unit=`. Both weekly wrappers now write the same lowercase `exit_code` marker
through an `EXIT` trap, the Pi health unit lists `daily_review`, `scorecard` and
`weekly_tuning` in `TRADING_TASK_STATUS_FILES`, both timers declare `Unit=` with
`AccuracySec=30s`, and `deploy/tuning-cycle.service` accepts exit `3` (the safety
guard refused to change parameters) as a clean unit exit under a
`TimeoutStartSec=2100` backstop above the wrapper's own cycle timeout. The
matching `TradingTuningCycleApplyBlocked` rule names the refusal explicitly;
`TradingScheduledTaskFailed` still fires for exit `3` as well, which is
deliberate - the task marker and the tuning cycle summary distinguish the cause.
`tests/test_run_tuning_cycle.py` drives the wrapper itself and asserts the marker
contents, including the missing-interpreter case that previously exited `127`
with no marker at all.

The append-only JSONL stores (`data/research_news_items.jsonl`,
`results/scorecards/verdict_history.jsonl` and, since the fill reconciliation
pass history, `results/fill_reconciliation/pass_history.jsonl`) grow on every run
and had no bound, so `src/jsonl_retention.py` now owns the policy and
`scripts/prune_jsonl_stores.py`
applies it: each store is rewritten in place under its own exclusive `flock`,
reusing the file inode so a concurrent appender cannot lose a record, keeping a
rotating `<store>.bak-<UTC stamp>` first, and keeping every record that has no
usable timestamp. The age horizon and the record floor are independent, `0` turns
either off, and the default floors stay above each store's dedupe/read window so a
pruned store still rejects a re-fetched headline, the tuning cycle still reads
its evidence chain, and the alerts still see the whole mismatch streak. The command publishes a `src.task_status` marker at
`results/jsonl_retention/latest_status.env`, which the Pi health unit lists as the
`jsonl_retention` task, and the exporter publishes
`trading_jsonl_store_bytes`/`_records`/`_pruned` from that marker; the matching
`TradingJsonlStoreGrowing` and `TradingJsonlStoreOverRetentionGuard` rules make an
unbounded store alertable instead of a slow disk exhaustion. Retention is enabled
by default and `TRADING_JSONL_RETENTION_ENABLED=0` is the rollback; the inspected
cluster has no retention unit installed, and because the lock is host-local only
one node per store may run the pruner.

Observed packaging defect (v1.0.28, fixed in v1.0.29): the Pi release archive did
not stage `deploy/trading-operational-health.service`/`.timer`,
`deploy/trading-alert-relay.service`, the two `deploy/*.env.example` templates,
`deploy/alertmanager.yml`, `deploy/grafana-low-power.conf`, or the two scripts
those units exec, so `scripts/install_monitoring_pi.sh` aborted on a fresh
v1.0.28 install and the standalone Pi monitoring path was not installable from
the published package. The staging list now carries them, and
`.github/scripts/tests/test_pi_package_manifest.py` compares the release.yml
staging list against the paths both Pi installers read, so the two profiles stay
independently installable.

Observed packaging defect (found while wiring the verdict history): the release
staging list carried `scripts/run_weekly_tuning_cycle.sh` but not the
`scripts/run_tuning_cycle.py` it execs, so a packaged Pi install would have
failed the tuning timer with a missing file. The list now carries that script and
the verdict-history helper, and the manifest test additionally scans every
staged wrapper for `${ROOT_DIR}/scripts/...` calls and `-m scripts.<name>`
modules, so a wrapper whose helper is unstaged now fails the packaging test.

Observed packaging gap (found while exercising the release CLI in deployment CI):
`docs/USAGE.md` tells an operator to run
`python3 -m scripts.manage_model_release promote|rollback` on the Pi, but the
release staging list never copied `scripts/manage_model_release.py`, so the
documented model-swap path was not available in the published Pi package. The
script and `src/model_release.py` are now staged and release-blocking, and
`.github/scripts/tests/test_model_release_cli.py` runs a real
promote/validate/rollback cycle in the release tooling job - the only CI job
without third-party dependencies, which is also what keeps the release CLI free
of numpy, pandas and CatBoost imports.

The relay ships as a repository unit and the installer enables it, but the
release archive deliberately carries no receiver credential, so a deployment had
no evidence that the alerting path is configured or able to deliver; a missing
receiver was discovered only when an alert fired. The repository side of that
gap is now observable. `src.alert_relay_preflight` (read-only, layer 1) reads the
root-owned relay env file and the Alertmanager template without ever exposing the
webhook secret, reporting only whether a URL is set plus its scheme and host, and
returns fail-closed findings for a missing file, an unexpected owner/mode, a
placeholder or non-HTTPS URL, a relay port the relay unit and the Alertmanager
receiver do not agree on, and a receiver that is not wired to the local relay at
all. With `TRADING_ALERT_RELAY_PREFLIGHT_PROBE=1` (or `--probe`) it additionally
POSTs one synthetic alert with a distinctive name to the loopback relay and
requires a 2xx, which is the only delivery evidence the repository can produce
without a real receiver; the secret is never copied into the request.
`scripts/check_alert_relay_config.py` runs the check on demand and
`deploy/alert-relay-preflight.timer` runs it daily at 04:10, publishing the
result as the fifth operational-health task, so `TradingAlertRelayPreflightFailed`
fires when the wiring is broken while `TradingScheduledTask*` fires when the check
itself never runs; the unit declares `SuccessExitStatus=0 1 2` because a finding
is data, not a failed unit. The installer runs the check once without probing and
prints the findings. Observed state is unchanged: the receiver on the inspected
host stays operator-managed and no delivery evidence exists in Git, and enabling
the probe stays an operator decision because a probe is an outbound HTTPS
request. The cluster profile is unaffected - the check only reads files that the
Pi monitoring installer owns.

**Next:** Configure the private receiver on each deployment, then let
`alert-relay-preflight.timer` (or `scripts/check_alert_relay_config.py --probe`)
verify the env file, the Alertmanager wiring and relay delivery on the node
itself. Keep the dashboard read-only and the Pi monitoring path independent from
cluster services.

## Prioritized implementation order

1. **P0: Prevent duplicate or unsafe orders.** A persistent independent kill
   switch, startup exchange reconciliation, one-process/local plus cluster-wide
   execution ownership, per-submission `cl_ord_id` idempotency and a cluster-wide
   shared switch and risk state are
   implemented; validating the shared store against the actual cluster database
   and enabling it remains.
2. **P0: Fix live accounting and gates.** Exchange fees and spread are included
   in live approval and journaling, retries are idempotent, partial-fill state is
   preserved, and journal rows are reconciled against Kraken fill history
   automatically with alerting; validating that reconciliation against the live
   exchange on a staging account remains.
3. **P1: Finish inference fallback.** Implement and test Hailo -> CPU -> rules
   selection without importing Hailo dependencies on the Pi path; keep missing
   inputs at HOLD.
4. **P1: Make news backtest-safe.** Persist per-item published/fetched times,
   deduplicate items, validate structured veto output, and enforce final-stage
   invocation; immutable per-item storage, point-in-time replay and a bounded
   store retention policy are implemented, provider staging validation remains.
5. **P1: Establish paired model releases.** Build a single versioned artifact
   manifest and atomic deployment/rollback for CPU and Hailo artifacts; assign
   training/compilation to the future x86 worker only after it exists.
6. **P2: Close operational visibility gaps.** Alert receivers, kill-switch,
   Hailo, research-feed, scorecard, portfolio-snapshot, data-staleness,
   scheduled-task exit-status (daily review, weekly scorecard, weekly tuning and
   JSONL store retention), disk-capacity, analytics-database, live-mode
   scorecard-gate, fill-reconciliation, tuning-apply-refusal, JSONL
   store-size and cluster shared-safety store alerts are implemented; running
   the weekly scorecard on the cluster profile and staging delivery evidence for
   the private webhook remain. Retain a tested standalone Pi
   dashboard/scorecard path.

## Repository history outside the released profiles

Observed in git, not in either deployment: the K3s/Kustomize cluster topology
and a nested `src/` package layout existed only on the branch
`feature/hailo8-k3s-hybrid`, which diverged at `e85cf31` (2026-07-06) and last
committed on 2026-11-08. That topology is not the intended architecture; the
released cluster profile is `cluster-starter/` plus `ansible/` over Docker, and
the released module layout is the flat `src/` tree guarded by
`tests/test_architecture.py`. On 2026-11-29 the branch ref was deleted and
replaced by the annotated tag `archive/hailo8-k3s-hybrid-2026-11-08` so the
work stays retrievable without presenting it as a live branch. No file from that
snapshot is packaged by the Pi or cluster profile, and the tag does not match the
`v*` release trigger. (`scripts/rules_comparison.py` is staged by the x86-64
profile added on 2026-12-17; it is a research script there, not a deployed
service.) The tag push did execute the archived commit's own `ci.yml`
(which then ran on every push) and its wheel-build step failed to parse the
non-version tag name; that run produced no release and no artifact, and because
the tag is not reachable from `main` it cannot affect version resolution for
either profile. Porting any capability from it is a separate, tested change. As
of this writing six such ports exist. `src/bloom_filter.py` is the snapshot's
`src/utils/bloom_filter.py` flattened into the guarded layout and layered 0 in
`tests/test_architecture.py`, with its archived tests. `src/german_tax_calculator.py`
is the snapshot's `src/utils/german_tax_calculator.py` flattened the same way and
also layered 0, with both archived test modules; its 16-line re-export shim
`src/tax_calculator.py` was dropped because the released tree has no `src/utils/`
package. This is the only port that is not a byte-identical copy: the FIFO cost
basis, gain/loss arithmetic and report text are unchanged, while the typing was
modernised (PEP 585/604 annotations, unused imports removed, an explicit
annotation for the year grouping, an explicitly optional `year` parameter) so the
module passes the released ruff and mypy configuration. The snapshot's quirk that
`get_tax_report()` ignores its `year` argument is preserved deliberately and is
documented in the module. `scripts/rules_comparison.py`
and `docs/rules_comparison.md` were ported at their original path with their
archived tests; the script subclasses `CryptoTradingBot`, so keeping it out of
`src/` also keeps it away from the layering guard, which would otherwise have to
place a bot subclass beside layer 2. `src/trading_safety_store.py` and
`src/dry_run_safety_store.py` are the snapshot's `src/trading_safety/store.py` and
`dry_run_store.py`, byte-identical and flattened out of that package with its
re-export `__init__.py` dropped, layered 1 beside the other persistence services,
with the guide `docs/trading_safety_store.md`. `src/kraken_websocket_v2.py`, the
snapshot's Kraken WebSocket v2 tick recorder, was ported at its original path with
its archived test module and layered 1; its guide is `docs/tick_recording.md`. It
is the second port that is not a byte-identical copy and the first that needs a new
dependency. The snapshot's single `_handle_message` reached cyclomatic complexity
18 against the repo limit of 10, so its dispatch is split into six helpers, and the
connection annotation moves from the deprecated
`websockets.client.WebSocketClientProtocol` to
`websockets.asyncio.client.ClientConnection`; the validation order, the
discarded-entry rules, the exception types and the emitted ticks are unchanged. It
imports `websockets`, which `requirements.txt` now pins at 16.0. The sixth port is
the snapshot's whole `src/hybrid/` package, flattened into
`src/hybrid_decision_gate.py`, `src/hybrid_transport.py`,
`src/hybrid_grpc_bridge.py`, `src/hybrid_monitoring.py` and
`src/hybrid_market_data_relay.py` and layered 0, 1, 1, 0 and 2, again with the
package's re-export `__init__.py` dropped. Those bodies are verbatim except for
four deviations forced by the released gates: PEP 695 generics, `logger.exception`
with lazy arguments in place of `exc_info=True`, one `# noqa: BLE001`, and an
`ImportError` fallback that also binds `start_http_server = None` - the snapshot
left that name unbound, which stayed hidden only because the metrics flag is false
without the package. Its two optional dependencies, `grpcio` and
`prometheus_client`, are in no requirements file here or in the snapshot and are
not installed by CI either, so the tests assert the degraded paths: the relay
records `flush_skipped` with no transport and the RPC constructors fail fast, and
every metric is a `NullMetric`. The snapshot's edge tier
(`src/hailo/edge_filter_service.py`, `inference.py`, `preprocessing.py`,
`alert_exporter.py`) is deliberately not ported - the released tree keeps Hailo
inference behind `src/inference_backend.py` - so the README's
`HAILO8_ALERT_FALLBACK_MODE` legacy-JSONL switch has no implementation in the
released tree, and the package's two infrastructure test modules are dropped
because `scripts/rollout_hybrid_cluster.sh`,
`scripts/install_monitoring_host.sh` and `k8s/overlays/market-data-relay/` do not
exist on `main`. The guide is `docs/hybrid_cluster.md`, and the decision gate is
not wired into the decision pyramid: it cannot approve or veto a trade, and the
risk guardrails and kill switch stay independent of it. Five of the six are
unreachable from any profile's runtime: the Pi archive and the cluster image each
copy an explicit `scripts/` list that does not include the comparison script, and
nothing calls the bloom filter, the tax calculator, the dry-run store, the tick
recorder or any hybrid module. The one wired port is
`src/trading_safety_store.py`, which since 2026-12-24 is the PostgreSQL backend
of `src/shared_safety_store.py`, the cluster shared safety store. That import is
lazy on purpose: `psycopg` is not a Raspberry Pi dependency, so a Pi still
imports the coordinator and treats a missing driver as a store outage that blocks
new orders rather than a reason to fall back to the host-local files.
`tests/test_capability_modules_inert.py` records the wiring in
`WIRED_CAPABILITY_IMPORTERS` and fails for any further importer. The x86-64 archive does stage the comparison script
and its three sibling report scripts, which is a manual research path on a
workstation and not a deployed service. The stores, the tick recorder and the
hybrid modules
do sit in the `src/` tree every profile
stage, but psycopg and websockets are absent from `requirements-pi.txt`, so on a Pi
they are unreachable imports rather than running services; the CI test job installs
`psycopg[binary]` and `websockets` solely so their tests execute and their coverage
counts. The archived test
that needed a change is the comparison fixture, which now supplies
`config.simulation_regime` because the released `classify_entry_market_mode()`
reads it and the snapshot's classifier did not; the tick recorder's test module
gained an autouse fixture that re-arms `logging.disable`, because three of its
tests assert on `caplog` and `scripts/collect_hailo_training` silences every
logger in the process at import time; the two tax test modules and the
trading-safety test module needed only their import path updated, and the dry-run
store, which shipped with no tests at all, now has 24 test functions of its own. No deployed profile's behaviour
or observed deployment state changes because of any port; the snapshot's
comparison container on cluster Node 1 is recorded in the guide as historical
and was not inspected.

### Archive evaluation closed

Observed in git and in the released tree, not in either deployment: as of
2026-11-30 the archived snapshot has been fully evaluated and no capability
candidate that fits the released layout remains. The six ports above are the
complete result of that evaluation, and the remaining parts of the snapshot are
excluded on purpose rather than left as open work:

- `src/hailo/edge_filter_service.py`, `inference.py`, `preprocessing.py` and
  `alert_exporter.py` (the snapshot's edge inference tier). The released tree
  keeps Hailo inference behind `src/inference_backend.py` and
  `src/hailo_service.py`, with the documented `hailo` -> CPU -> `rules_only`
  fallback order; a second Hailo path would fork that contract.
- The `HAILO8_ALERT_FALLBACK_MODE` legacy-JSONL switch from that tier's README.
  It has no implementation in the released tree and is not a supported option.
- The hybrid package's two infrastructure test modules. They drive
  `scripts/rollout_hybrid_cluster.sh`, `scripts/install_monitoring_host.sh` and
  `k8s/overlays/market-data-relay/`, none of which exist on `main`; the released
  cluster profile is `cluster-starter/` plus `ansible/` over Docker.
- The K3s/Kustomize manifests and the nested package layout (`src/data/`,
  `src/models/`, `src/utils/`, `src/hybrid/`, `src/hailo/`, `src/cloud/`,
  `src/dashboard/`, `src/autoresearch/`), together with the three re-export
  shims that only those packages need (`src/tax_calculator.py`,
  `src/trading_safety/__init__.py`, `src/hybrid/__init__.py`).
- The ~9 MB of `model/hailo_prefilter/` artifacts and the lint-output scratch
  files. Model artifacts in the released tree follow the paired, versioned
  `.cbm`/`.onnx` plus `.hef` contract in section 1, not snapshot binaries.
- The snapshot's rules-comparison container on cluster Node 1 and the Hailo ->
  Strategist duplicate suppression the bloom filter served there. Both were
  deployment state on the superseded topology and are not restored.

The inertness claim in the paragraph above is no longer prose only:
`tests/test_capability_modules_inert.py` pins it. It asserts that no other
`src/` module imports or names any of the ten ported capability modules, that
those modules only import each other along the documented hybrid edges, that no
`deploy/*.service` or `deploy/*.timer` `ExecStart` launches one of them, that no
file under `scripts/`, `ansible/` or `cluster-starter/` references one, that
`grpcio` and `prometheus_client` stay out of every requirements file, and that
each capability module still imports with the installed dependency set alone.
Wiring one of these modules into a release profile therefore has to be a
deliberate change to the guard, the layer table and both architecture documents
at once. Intended, still open: none of these modules is scheduled for wiring;
automating candidate training, DFC compilation and promotion (section 1) stays
the only model-lifecycle work in the queue.

Note on the 2026-12-17 x86-64 profile: it stages `scripts/rules_comparison.py`
and the three sibling report scripts, so the comparison script is now shipped in
a release package. That does not weaken this section. The inertness guard scans
`src/`, `deploy/`, `ansible/` and `cluster-starter/`, none of which reference the
comparison script, and the x86-64 package installs no service or timer that could
start it; the script still only runs when an operator invokes it manually. The
ten capability modules remain unreachable from every profile's runtime.