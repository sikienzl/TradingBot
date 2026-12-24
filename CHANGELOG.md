# Changelog

Notable changes are recorded here. New work is collected under **Unreleased**;
a version heading is assigned when a release is prepared.

## Unreleased

### Added

- Cluster-wide shared safety state for the CM5 cluster profile. The kill switch
  and the risk guardrail counters were host-local, so a switch latched on one node
  did not stop the other and each node kept its own daily-loss budget, loss streak
  and hourly BUY budget - the P0 gap in `docs/ARCHITECTURE_AUDIT.md` section 4 and
  section 6. `src/shared_safety_config.py` (layer 1) reads the opt-in settings,
  `src/shared_safety_store.py` (layer 1) is the one store abstraction with two
  backends, and `src/trading_safety_store.py` gains the fourth `safety_kill_switch_v1`
  table and becomes the PostgreSQL backend. The backend is selected once and there
  is **no fallback in either direction**: `LocalFileSafetyBackend` keeps the
  host-local `TRADING_RISK_STATE_FILE`/`TRADING_KILL_SWITCH_FILE` pair for the
  single-Pi and x86-64 profiles - now a compare-and-swap as well, with the file
  mtime as the revision token, so two processes on one host can no longer both
  append to the same hourly budget - while `PostgresSafetyBackend` stores the same
  state in the safety schema of `TRADING_CLUSTER_EXECUTION_LEASE_DATABASE_URL`.
  `src/trading_safety_store.py` is imported lazily because it imports `psycopg` at
  module scope and `psycopg` is not in `requirements-pi.txt`: a missing driver is a
  store outage that blocks new orders, never a reason to use local files.
  `src/risk_state.py` gains the in-flight order reservation, a revision-token
  helper and a compare-and-swap write, and a malformed reservation fails the whole
  document closed.
- Every read is usable only when the snapshot is present, readable, fresher than
  `TRADING_CLUSTER_SHARED_SAFETY_MAX_AGE_SECONDS` and free of an unresolved
  reservation, and every mutation is a bounded compare-and-set on the risk revision;
  running out of retries blocks the order instead of guessing. State and mode are
  scoped by account, venue and mode, so a paper run can never move live risk state.
  `preflight_order()` is the fail-closed checkpoint immediately before submission:
  kill switch first (an unreadable switch counts as active), then the state, then
  the entry guardrails, and only then a committed reservation. A denial reserves
  nothing and an allowance is returned only after the reservation committed, so a
  crash or a lost confirmation leaves a visible blocker rather than a free BUY slot.
  `src/execution_service.py` and the entry loop run that checkpoint for live and
  paper orders, `src/journal_guards.py`/`src/trade_journal.py` record the outcome,
  and `src/bot_runtime.py` refuses live startup while the shared state is missing,
  stale or unreadable; dry-run keeps running, records the reason and places no
  orders. Risk guardrails and the switch still override every signal source.
- `src/shared_safety_health.py` publishes a `src.task_status` marker at
  `results/shared_safety/latest_status.env`, `scripts/check_live_staging_readiness.py`
  probes eight shared-safety conditions, `scripts/export_operational_health.py`
  exports the `trading_shared_safety_*` gauges from the marker only - it never
  contacts the store, so the path stays out of the unit's `ReadWritePaths` - and
  `deploy/trading-alerts.yml` adds `TradingSharedSafetyStoreUnavailable`,
  `TradingSharedSafetyStateUnknown`, `TradingSharedKillSwitchActive` and
  `TradingSharedSafetyPendingOrder`, all guarded by `trading_shared_safety_enabled`
  so a single-host deployment never sees them.
- `scripts/manage_shared_safety_store.py` is the operator CLI (`status`, `init`,
  `seed`, `latch`, `clear`, `release-pending`). It never imports an execution module
  and never contacts the exchange. `seed` copies a valid reconciled local
  `RiskState` exactly once and refuses when the store already holds state, so it can
  never replace live cluster state; `init` is one-way. `latch`, `clear` and
  `release-pending` require a `--reason`, and the five mutating commands require
  `--yes` when there is no terminal. On the local backend `init`, `clear` and
  `status` explain the file to remove instead of pretending to manage a database.
- Configuration and runbooks: `.env.example` and `.env.live.example` document the
  seven `TRADING_CLUSTER_SHARED_SAFETY_*` keys as a commented opt-in block that
  reuses the execution-lease URL instead of adding a second connection string,
  `deploy/trading-operational-health.service` and
  `deploy/trading-health.env.example` carry the read-only marker path, and
  `docs/CONFIGURATION.md`, `docs/USAGE.md`, `docs/MONITORING.md`,
  `docs/trading_safety_store.md`, `docs/CLUSTER_ARCHITECTURE.md` and
  `docs/ARCHITECTURE_AUDIT.md` describe the ordering authority, the operator
  runbook and the fail-closed rules.
  Profiles affected: the CM5 cluster profile gains the shared store and the CLI,
  which stay opt-in and require the execution lease; the single-Pi and x86-64
  profiles keep the host-local files, gain only host-local compare-and-swap, and
  import the coordinator without `psycopg`. **Nothing was deployed, installed or
  enabled on a node in this work**: neither cluster node sets the feature, the
  schema has not been created there, and the PostgreSQL-backed integration tests
  stay skipped without a reachable database. Rollback is configuration-only - unset
  `TRADING_CLUSTER_SHARED_SAFETY_ENABLED` on every node and each host is back on its
  own files, with no automatic fallback in either direction.
  Tests: `tests/test_shared_safety_store.py`, `tests/test_shared_safety_config.py`,
  `tests/test_shared_safety_health.py`, `tests/test_risk_state.py`,
  `tests/test_trading_bot_shared_safety.py`, `tests/test_manage_shared_safety_store.py`
  plus extended execution-service, bot-runtime, readiness, exporter, alert-rule,
  architecture, complexity, capability-inertness and cluster-release guards.
- Market recorder watch for the host that has no monitoring. The inspected
  cluster node running `public-market-recorder.service` - the only Kraken
  WebSocket v2 source feeding the training snapshots - runs no Prometheus, no
  PnL/operational-health exporter and no trading timers, so the
  `trading_market_data_*` rules that exist in `deploy/trading-alerts.yml` never
  evaluate there, and the four-week recorder outage of 2026-11-16 is the
  precedent. `src/recorder_watch.py` (stdlib-only, layer 1) probes that recorder
  from an operator workstation over one SSH connection as the `trading` service
  user and answers "is it still recording, and is the volume still writable"
  without installing anything on the host. The remote payload is a fixed
  `/bin/sh` script built by `build_probe_script()`: it only reads bounded tails
  (`tail -c 4194304`, `tail -n 240`), never redirects, moves or removes
  anything, and the data directory is shell-quoted. It reports the recorder's own
  `latest_status.env` marker, the newest 1-minute candle row, the newest row per
  configured market, candle row counts for the current and previous UTC day, the
  ticker file and free bytes on the volume holding the CSVs. `evaluate_probe()`
  turns that into fail-closed findings - `data_dir_missing`,
  `status_marker_missing/unparseable/stale`, `status_exit_nonzero`,
  `candle_file_missing`, `candle_stale`, `symbol_candle_stale`,
  `symbol_not_recording`, `coverage_missing_today/yesterday`,
  `coverage_low_today/yesterday`, `coverage_unavailable`, `disk_unknown`,
  `disk_free_low` - and `watch_recorder()` publishes a `src.task_status` marker
  so the run is a check with evidence rather than a log line. Exit codes are
  `0` clean, `1` findings, `2` probe failure; a probe that fails, times out or
  returns a truncated payload never reads as healthy. `scripts/check_recorder_health.py`
  is the CLI (`--ssh-target`, `--data-dir`, `--symbol`, threshold flags,
  `--notify`, `--report-file`, `--json`) and `scripts/run_recorder_watch.sh` is
  the wrapper that writes a fallback marker when the interpreter itself fails.
  `deploy/recorder-watch.service`/`.timer` are workstation `systemd --user`
  units - hourly at :20 UTC with `Persistent=true`, no `User=`/`Group=` because
  a user manager already runs as the operator - and
  `deploy/recorder-watch.env.example` holds the host, so the address is never
  hard-coded in a deployment file. Nothing is staged into a release archive and
  no release profile's runtime changes; the recorder host is untouched.
  `tests/test_recorder_watch.py` pins the probe payload as read-only and bounded,
  the symbol list against `src.public_market_recorder.DEFAULT_SYMBOLS`, the
  `awk` date quoting (an unquoted `-v t=2027-01-17` is arithmetic in `awk` and
  silently counts zero), tolerance of malformed and header rows in the tail,
  every finding code, transport failure and truncation, the marker contract
  against `read_task_status()`, the notification path and the CLI.
  `docs/MONITORING.md`, `docs/public_market_data_audit.md`, `SERVER_README.md`,
  `docs/CLUSTER_ARCHITECTURE.md` and `docs/ARCHITECTURE_AUDIT.md` document the
  split between this hourly freshness watch and the archival audit.
- Research signal and news store watch, plus the producer that was missing.
  Inspection of the deployed nodes found no `research-signal` unit, timer or cron
  entry anywhere, no `logs/research_signal.log`, an append-only news store that
  does not exist and a single research signal stamped `2026-05-02T00:00:00Z` - so
  the external-influence input had been dead for months and nothing reported it.
  That is not a neutral absence: `src.autoresearch_signal` rejects a signal older
  than `AUTORESEARCH_MAX_AGE_MINUTES=180` and `src.news_veto` fails closed, so the
  same state answers `no_fresh_news` and vetoes every BUY once the veto is enabled.
  `src/research_watch.py` (stdlib-only, layer 1) probes the signal and the news
  store from an operator workstation, locally or over one SSH connection as the
  `trading` service user. The remote payload is a fixed `/bin/sh` script built by
  `build_probe_script()`: it reads at most `head -c 65536` of the signal and
  `tail -n 1` of the store, extracts the documented top-level keys textually so a
  nested `news_items` duplicate can never win, never redirects, moves or removes
  anything and shell-quotes both paths. `evaluate_probe()` turns that into
  fail-closed findings - `signal_missing`, `signal_timestamp_unparseable`,
  `signal_timestamp_in_future`, `signal_stale`,
  `signal_sentiment_score_unusable`, `signal_confidence_unusable`,
  `signal_risk_score_unusable`, `signal_market_regime_unusable`,
  `news_store_missing`, `news_store_empty`, `news_store_unreadable`,
  `news_store_newest_unparseable`, `news_store_stale`, `disk_unknown`,
  `disk_free_low` - and `watch_research_signal()` publishes a `src.task_status`
  marker. Exit codes are `0` clean, `1` findings, `2` probe failure; a probe that
  fails, times out or returns a truncated payload never reads as healthy.
  `scripts/check_research_signal_health.py` is the CLI (`--ssh-target`,
  `--signal-path`, `--news-store`, threshold flags, `--notify`, `--report-file`,
  `--json`) and `scripts/run_research_fetch.sh` / `scripts/run_research_watch.sh`
  are the wrappers; the fetch wrapper publishes the scheduled-task marker itself
  and the watch wrappers keep a fallback for an interpreter that dies before its
  CLI runs.
  Because no node produced a signal at all, `deploy/research-fetch.service`/`.timer`
  schedule the fetcher (`--providers fng,news` with the news store enabled, writing
  only inside the operator checkout under git-ignored paths) hourly at :05 UTC and
  `deploy/research-watch.service`/`.timer` check that work at :35 UTC. Both are
  workstation `systemd --user` units with `Persistent=true` and no `User=`/`Group=`,
  they share `deploy/research-watch.env.example` as their only configuration - the
  fetch wrapper falls back to `TRADING_RESEARCH_SIGNAL_PATH` /
  `TRADING_RESEARCH_NEWS_STORE_PATH` when its own `RESEARCH_SIGNAL_FILE` /
  `RESEARCH_NEWS_STORE_PATH` are unset, so the two units cannot drift to different
  files - and
  the watch deliberately never fetches: reading the input must not depend on the
  component whose freshness is in question. The shipped units assume the checkout is
  `~/TradingBot`, so a checkout elsewhere needs a `service.d/override.conf` with the
  absolute wrapper path. No installer enables these units and
  the CI Pi and x86-64 archives do not carry them, so no release profile's runtime
  changes; the cluster source archive packages `deploy/` and `scripts/` wholesale
  and therefore ships the files without any node being configured to run them.
  `tests/test_research_watch.py`
  pins the probe payload as read-only and bounded, the top-level-vs-nested key
  extraction against the documented payload contract, the default store path
  against `src.news_item_store.DEFAULT_NEWS_ITEM_STORE_PATH`, every finding code,
  transport failure and truncation, the marker contract against
  `read_task_status()`, the notification path and the CLI, and
  `tests/test_run_research_fetch.py` pins both wrappers: the paths handed to the
  fetcher, the shared-key fallback, the marker for a failed fetch and for a missing
  interpreter, that a successful fetch replaces a stale marker and records the
  signal, store and provider list it used, and that the watch wrapper never calls
  the fetcher.

### Changed

- The dependency audit gate stays blocking but carries one documented,
  single-id exception. `pip-audit` reports `CVE-2026-137940` against
  `pillow 13.0.0`, which enters the locked development environment transitively
  through `catboost -> matplotlib`. Pillow 13.0.0 is the newest published
  release, so no fix version exists to bump to, and the package is a plotting
  dependency that is never on the order, risk or inference path and ships in no
  release archive. The "Audit locked dependencies" step now passes
  `--ignore-vuln CVE-2026-137940`, scoped to that one identifier so every other
  finding still fails the build; `tests/test_ci_quality_gates.py` pins that the
  step ignores exactly that one id. Drop the flag as soon as a fixed pillow is
  released.
- Documentation and environment templates now match the news decision helper
  that shipped in v1.0.28. `src/bot_config.py` reads six `NEWS_VETO_*` variables
  and `scripts/fetch_research_signal.py` reads six `RESEARCH_*` producer
  variables, but no `.env*.example` assigned a `NEWS_VETO_*` key and
  `docs/CONFIGURATION.md` never mentioned the veto at all, so the only
  description of the settings was a paragraph in `docs/USAGE.md`. An operator
  comparing a running deployment against the reference could not tell that the
  paid veto existed, what it cost, or why a `news_veto:no_fresh_news` reason
  appeared in the journal.
  `.env.example`, `.env.paper_kraken.example`, `.env.simulation.example`,
  `.env.small_account.example` and `.env.aggressive_ai_autoresearch.example` now
  carry the full block with the code defaults - `NEWS_VETO_ENABLED=false` and
  empty URL, key and model - so the block is inert: `src.news_veto.py` returns
  `disabled` without touching the network, and the packaged Pi and x86-64
  archives, which copy `.env.example` to `.env`, change behaviour not at all.
  `.env.live.example` deliberately still ships none of the keys, because enabling
  a paid provider in the live profile must stay an explicit operator edit rather
  than a template default; the single-Pi and cluster profiles are otherwise
  untouched and no credential is added to any tracked file.
  `docs/CONFIGURATION.md` gains a `NEWS_VETO_*` row in the settings table plus a
  `Paid structured news veto` section that states the pyramid position, the
  block-only authority, the fail-closed reason codes and the durable daily
  budget, and a `Research signal producer settings` table for the producer keys
  that were previously documented nowhere - the gap that made it non-obvious
  that a host with no producer fails the veto closed. `docs/USAGE.md` now names
  the cost/spread gates and the `news_veto:<reason>` journal marker and links the
  new section.
- `tests/test_news_veto_config_docs.py` pins that parity, which no test covered
  before: every veto setting has a table row whose documented default equals the
  value `BotConfig()` actually produces with no `.env` and no overrides, every
  opt-in profile assigns all six keys with the inert values, the live profile
  assigns none of them, and each documented producer default equals the literal
  `os.getenv` default in `scripts/fetch_research_signal.py`. The state file and
  the news store are pinned as git-ignored.

### Fixed

- A clean watch pass published `reason=probe_failed`. Both
  `src/recorder_watch.marker_values()` and `src/research_watch.marker_values()`
  built the reason as `codes or (probe_error or "probe failed")`, so with no
  findings and no probe error the empty code list fell through to the literal
  fallback and the first healthy workstation run wrote `status=ok`,
  `exit_code=0`, `findings=0` next to `reason=probe_failed`. Since that marker is
  the only record that a watch ran at all, it pointed an operator at a transport
  failure that never happened. A clean pass now reports `reason=ok`; the finding
  codes and the label-safe probe error are unchanged, and a test in each watch
  module pins the three-way split.
- `data/research_signal_latest.json` is no longer tracked. It is runtime output of
  `scripts/fetch_research_signal.py`, and the committed copy had been sitting at
  `2026-05-02T00:00:00Z` for months, so every fresh checkout started with a signal
  that `src.autoresearch_signal` rejects as older than
  `AUTORESEARCH_MAX_AGE_MINUTES=180` and that `src/news_veto.py` answers
  `no_fresh_news` for - a stale input that silently vetoes every BUY, shipped as a
  default. The release archives already staged an empty `data/` directory, so no
  packaged profile changes; only a git checkout inherited it. `src/research_signal.py`
  returns the neutral normalized features when the file is absent, and
  `scripts/check_autoresearch_setup.sh` creates the output directory, so a missing
  file is the documented fail-closed path rather than a crash. The file stays in the
  working tree and is refreshed by the new fetch timer.
- `scripts/run_research_fetch.sh` never advanced its own status marker. It wrote
  `results/research_fetch/latest_status.env` only from its `EXIT` trap and only when
  the file was still absent, so the first run left a marker and every later run -
  successful or not - left that first timestamp in place forever, which is exactly
  the stale-marker case `src.task_status` documents as indistinguishable from a
  healthy run. The fetcher writes no marker of its own, unlike the watch CLIs, so
  the wrapper now owns it and publishes after every attempt, with `signal_path`,
  `news_store_path` and `providers` alongside the exit code and timings so a moved
  `EnvironmentFile` is visible in the marker instead of inferred.

## v1.0.38 - 2026-12-20

### Added

- `src/model_provenance.py`, a stdlib-only checker for a packaged CatBoost model
  directory. It reuses the `PROVENANCE_KEYS` and `REQUIRED_VALIDATION_METRICS`
  contract of `src/model_release.py` - feature contract, feature list, label map,
  a SHA-256 `training_data_sha256`, training provenance, the five validation
  metrics and both numeric thresholds - and doubles as
  `python3 -m src.model_provenance [model-dir]`, so the same check can be run on
  a Pi, x86-64 or cluster host after install. `tests/test_model_provenance.py`
  pins the contract, the shared constants against `src.model_release` and the
  documented `rules_only` fallback of a release that ships no model.
- Model distribution channel for the model a release archive deliberately omits.
  `src/model_release_bundle.py` (standard library only, layer 1) turns one
  validated release directory into a deterministic
  `trading-model-<release-id>.tar.gz` plus a `sha256sum` sidecar, and reads such
  an archive back into memory: it rejects an unexpected member, a path that
  escapes the release directory or is not normalized, a symlink or other
  non-regular member, world-writable permissions, a missing artifact, a manifest
  that is not a paired release and a manifest ID that disagrees with its
  directory. `install_bundle` stages inside `releases/`, re-checks every artifact
  checksum on disk and only then moves the directory into place, cleaning the
  staging tree on any failure, and never touches the `active` symlink.
  `scripts/pack_model_release.py` is the x86-64 worker publishing side and
  `scripts/fetch_model_release.py` the Pi/cluster install side (`--file`, `--url`
  or `--tag` plus `--release-id` through the public GitHub release API, with
  `TRADING_GITHUB_REPO` and `TRADING_MODEL_BUNDLE_TAG` as defaults); both ship in
  the Pi, x86-64 and cluster packages. Bundles are extra assets of the normal
  `v*` bot release, not a separate tag namespace, because the bot version is
  derived from the `v*` tag and the release workflow only triggers on it.
  `src.model_release` gains the public `validate_release_id` and
  `validate_manifest` entry points that the bundle reader reuses.
- Per-release-profile gates for that channel, so "staged" is no longer mistaken
  for "usable". `.github/scripts/cluster_release.py` lists
  `src/file_integrity.py`, `src/model_release.py`, `src/model_release_bundle.py`,
  `scripts/manage_model_release.py` and `scripts/fetch_model_release.py` in
  `REQUIRED`, so a cluster archive that cannot validate, install or roll back a
  release fails to build; `scripts/pack_model_release.py` stays packaged but
  optional because publishing belongs to the x86-64 worker. The
  `x86-profile-install` smoke step now imports the whole channel inside the
  freshly resolved `requirements-x86_64.txt` environment, and the backend-free
  `inference-matrix` job runs `tests/test_model_release.py`,
  `tests/test_model_release_bundle.py`, `tests/test_pack_model_release.py`,
  `tests/test_fetch_model_release.py` and
  `tests/test_manage_model_release_gate.py` on an interpreter without numpy,
  pandas, CatBoost, ccxt or Hailo, then re-checks that importing the channel did
  not pull a backend package in (`model_channel_backend_free_ok`).
  `tests/test_model_channel_dependencies.py` is the ratchet behind both proofs: it
  parses the channel modules and the backend-free job and fails if the channel
  ever imports anything outside the standard library plus this repository, or if
  the job stops covering it. `.github/scripts/tests/test_x86_64_package_manifest.py`
  pins the smoke step's module list, and
  `.github/scripts/tests/test_cluster_release.py` replaces a stale assertion about
  the untracked `model/catboost_trading_model` artifact with explicit tests that
  the channel is required in the archive while a bundled model remains
  policy-allowed but packaged only when actually tracked. No deployment, service
  or environment file changes and no bundle is published by this work.

### Fixed

- The release pipeline no longer can publish a model that the release CLI would
  reject. `src/predict_catboost.py` only reads `features`, `label_map` and the
  two thresholds, so the bundled legacy `model/catboost_trading_model` (metadata
  with `trained_at`, `features`, `label_map` and `validation.accuracy` only) kept
  running at runtime while `scripts/manage_model_release.py promote` could never
  accept the same artifact pair. The staging steps of
  `.github/workflows/release.yml` now verify the staged copy with
  `python -m src.model_provenance` before archiving it, `scripts/create_pi_release.sh`
  does the same before its own copy, and
  `.github/scripts/cluster_release.py` refuses to build a cluster archive that
  contains a tracked model directory failing the contract.

### Changed

- No release profile bundles a trained model any more: the legacy
  `model/catboost_trading_model/catboost_model.cbm` and its `metadata.json` are
  removed from the repository, so the Pi, x86-64 and CM5 cluster packages all
  start on `rules_only` tabular signals until an operator trains a model
  (`python3 -m src.train_catboost_model`) or promotes a paired release
  (`python3 -m scripts.manage_model_release promote`). The fallback is the
  existing fail-closed path in `src/inference_backend.py`, which logs the
  selected backend; `USE_TABULAR_MODEL` and `TABULAR_MODEL_PATH` keep their
  defaults. `.github/scripts/tests/test_cluster_release.py` additionally proves
  that every model tracked in the repository satisfies the contract, so the gate
  cannot be bypassed by re-adding a directory.
- The published release notes no longer claim the cluster package contains a
  model. `release.yml` said "CatBoost decision model; the LLM adapter and Hailo
  SDK/HEF artifacts are excluded" while no archive has ever staged
  `model/`; the bullet now states that no model file ships in any package and
  points at `scripts/fetch_model_release.py`, and the body documents the optional
  model bundle assets.
- The private-LAN addresses of the two cluster nodes are removed from the
  repository. `docs/CLUSTER_ARCHITECTURE.md` named both node addresses in its
  topology table and in both mermaid subgraph labels, and
  `.github/skills/extract-module-refactor/SKILL.md` named the bot host address in
  its rollout rule. This repository is public, so an address in prose is the same
  disclosure as one in a unit file, and it also goes stale whenever DHCP moves a
  node - the topology now refers to `rasp-clu-01` and `rasp-clu-02` only, and an
  operator resolves an address from their own hosts file or Ansible inventory.
  Nothing that talks to a node changed: the watch CLIs already take the host from
  `--ssh-target` or their environment file, and no deployment file ever contained
  an address.
- `scripts/check_deployment_config.py` now address-checks every tracked
  Markdown file, not only `deploy/`, `scripts/`, `*.service`, `.env*.example` and
  `SERVER_README.md`, so the scrub cannot silently regress. `0.0.0.0` joins
  `127.0.0.0/8` as an allowed address because a bind wildcard names no machine,
  and the `User=`/`Group=` and SSH-target rules stay scoped to deployment files so
  prose cannot trip them. `tests/test_deployment_config.py` pins a node address in
  a table cell and in a mermaid label as violations, loopback and `0.0.0.0` as
  clean, hostname-only topology prose as clean, and `uv.lock`-style dotted
  versions plus test-fixture networks as out of scope.
- The same rule now covers the text that is not a tracked file, which is where the
  address actually leaked from: a pull request description and a commit message.
  `scripts/check_deployment_config.py` gained `--message-file` and
  `--commit-range`, and `message_violations()` flags only the site-local ranges a
  node address can come from (`10/8`, `169.254/16`, `172.16/12`, `192.168/16`) so
  a four-part dependency version, `127.0.0.1`, `0.0.0.0` and a public endpoint
  stay clean; the ranges are encoded as octet tuples because the checker scans
  `scripts/` and must not contain the literals it hunts. `.githooks/commit-msg`
  runs it on every local commit message, next to the existing `pre-commit` hook,
  and the CI `quality` job (now checked out with `fetch-depth: 0`) runs it over the
  pull request body and the commit messages of the change. `CONTRIBUTING.md`,
  `docs/USAGE.md`, the pull request template and the agent rules state the rule,
  and `tests/test_deployment_config.py` plus `tests/test_ci_quality_gates.py` pin
  the ranges, the hook and the CI step.
- The two remaining published strings that were not covered are now checked the
  same way. A pull request title becomes the subject of its merge commit on the
  default branch and a branch name is public on its own, so
  `scripts/check_deployment_config.py` gained `--pr-title` and `--branch-name`,
  the CI step feeds both from the pull request event payload, and
  `.githooks/pre-commit` passes the current branch name. `release_notes/vX.txt`
  is published verbatim as the notes asset of a GitHub Release, so it joined the
  address-checked file set; requirement lists stay out of scope because a
  dependency version is not an address. A whole-tree run over the existing
  release notes is clean, so no published note had to be rewritten.

## v1.0.37 - 2026-12-20

### Added

- Third release profile: a local x86-64 computer package, so the README
  deployment table's "Local computer" row is now a first-class artifact instead
  of documentation only. Each `v*` tag publishes three packages:
  `trading-bot-x86_64-<version>.tar.gz`, `trading-bot-pi-<version>.tar.gz` and
  `trading-cluster-<version>.tar.gz`. The new profile ships `src/`, the `docs/`
  guides, `requirements-x86_64.txt` (rules, optional CatBoost and the analytics
  PostgreSQL writer; no torch/LLM stack and no Hailo packages), 36 runtime and
  research `scripts/` entry points, `model/catboost_trading_model`,
  `.env.example`, a generated `version.txt` and the one-shot
  `scripts/install_x86_64.sh`. It installs no systemd units and no service, so
  it neither replaces the Pi deployment nor becomes a runtime dependency for the
  Pi or the cluster, and it is not the "future x86 worker" of the cluster
  topology. `.github/scripts/tests/test_x86_64_package_manifest.py` guards the
  staging list against what the installer actually reads, the required files, the
  exact pins, the staged wrapper/script closure and sibling imports, and it fails
  if either installer's `PYTHON_FLOOR_MINOR` drifts from `requires-python`.
  `.github/workflows/ci.yml` gained an `x86-profile-install` job that resolves
  `requirements-x86_64.txt` and imports `src.trading_bot` and
  `src.predict_catboost` on Python 3.12 and 3.13.
- Research tooling comparing this repo against the reference implementation in
  *High Performance Algorithmic Trading using Machine Learning* (BPB Online,
  `bpbpublications/High-performance-Algorithmic-Trading-using-Machine-Learning`,
  MIT License, Copyright (c) 2025 BPB Online). That repository is MIT licensed
  and MIT is compatible with this project's BSD 3-Clause license, so reusing
  its code with attribution would have been permitted; every rejection below
  is technical, not legal. It was cloned and reviewed chapter by chapter, and
  no code, text or dependency was taken from it. The additions are independent
  implementations of published statistical measures (Shannon 1948, Hurst 1951,
  Lo and MacKinlay 1988, Parkinson 1980, Garman-Klass 1980): the line-level
  similarity of each new file to every chapter snippet is below 15 %,
  `src/volatility_estimators.py` predates this comparison (commit `05e47b7`),
  and no new third-party dependency was introduced. The book reaches entropy
  and Hurst through `pyinform` and `hurst`, so its code shape is not reusable
  here anyway. Its backtrader replay (chapter 4) and its
  BeautifulSoup/feedparser/TextBlob/sentence-transformers news stack
  (chapter 11) were checked and rejected as incompatible with the existing
  Kraken recorder and news pipeline; chapter 4 also pulls in `backtrader`,
  which is GPL-3 and would have been the one genuine licensing hazard for a
  BSD 3-Clause project. UMAP, leaf-index features, online learning and
  FLAML/H2O were evaluated and rejected: the frozen 22-name `HAILO_FEATURES`
  contract means a new feature forces a retrain, an ONNX-to-`.hef` recompile
  and re-pairing, and FLAML cannot produce a paired CPU/Hailo artifact.
  What was implemented instead:
  - `src/information_measures.py` (chapter 6/7 entropy, stdlib-only layer 0):
    `shannon_entropy`, `binned_entropy` normalised to `[0, 1]` and
    `sign_entropy` over the up/down sequence. Descriptors only - they never
    decide, size or veto an order, and they return `None` rather than a number
    when the input is degenerate.
  - `scripts/market_structure_report.py` (chapter 10) wires the previously
    unused `src/volatility_estimators.py` into a read-only report: EWMA,
    Parkinson and Garman-Klass volatility, Hurst exponent, variance ratio,
    regime label and the entropy measures, per coin over the full history and
    a recent window. It never writes, and a missing column or a non-finite
    series yields `unknown`/`None` instead of a regime.
  - `scripts/model_benchmark.py` (chapter 8) is a research-only bake-off that
    reuses the production purged expanding-window folds, the same label
    horizon and the same metric set, swapping only the classifier. It also
    prints a feature-contract audit, because `prepare_xy` zero-fills a missing
    column instead of failing.
  On the combined 1-day snapshot (4 260 labelled rows, six coins, labels
  2 384 SELL / 1 424 BUY / 452 HOLD) the audit showed only five of the 28
  contract features are real and 23 are constant zeros, so the earlier
  69.74 % accuracy pilot measured the feature set, not the learner. On those
  folds CatBoost is best on macro-F1 (0.322) while logistic regression wins
  accuracy (0.540) with far worse calibration, which is the expected trap on
  an imbalanced label mix. On the 269 147-row 1-minute snapshot the majority
  class is 97.1 % HOLD, so accuracy is close to meaningless: Extra Trees and
  HistGradientBoosting report 0.968 accuracy - barely under the majority share
  - for macro-F1 0.329 and 0.336, and the production CatBoost settings score
  0.697 accuracy and 0.306 macro-F1, i.e. worse than the trivial majority
  guess. No candidate beats the majority baseline on the class that matters.
  On market structure, the 1-minute recent window reads mildly mean-reverting
  (Hurst 0.47-0.54 with a variance ratio below 1) while the 1-day bars read as
  a random walk, so a regime filter would have to run on intraday bars.
  All three additions are research only, are not staged into the Pi archive,
  and change nothing in the order path, risk guardrails, decision-pyramid
  ordering or the `HAILO_FEATURES` contract.

- Research tooling, all read-only and outside the order path (affects neither
  release profile at runtime): `src/return_statistics.py` (Probabilistic Sharpe
  Ratio, minimum track record length, circular block-bootstrap intervals, Wilson
  win-rate interval, Monte Carlo drawdown, shrunk fractional Kelly ceiling),
  `src/volatility_estimators.py` (EWMA, Parkinson and Garman-Klass volatility,
  Hurst exponent, variance ratio, regime label, volatility-target size scale
  that can only shrink), `scripts/trade_robustness_report.py` (judges a trade
  journal gross or net of a per-trade cost) and
  `scripts/download_historical_ohlcv.py` (checksum-verified monthly Binance
  archive candles in the `load_ohlcv` format). Both modules are stdlib-only
  layer-0 modules; the scripts are not staged into the Pi archive.

- `scripts/walk_forward_backtest.py`: rolling walk-forward evaluation of the
  rule strategy on historical candles. Each fold picks the best of a small
  parameter grid on its training window only (and stands aside when that pick
  is not profitable in-sample), then replays it on the following unseen window.
  Pooled out-of-sample trades are judged with `src/return_statistics.py` next
  to an equal-weight buy-and-hold benchmark. It reuses
  `src/historical_backtest.py` unchanged. On 11 months of 1h Binance EUR
  candles (ETH, SOL, LINK, ADA) 7 of 8 folds stood aside and the one traded
  fold lost 10.9% out-of-sample, so the rules show no supported edge there.
  Research only; not staged into the Pi archive.

- `scripts/audit_public_market_data.py` is a read-only quality audit of the
  market recorder's own CSVs: it streams both files, reports row counts,
  per-ticker gaps, duplicate rows, malformed timestamps and the recorder status
  marker, and it never writes. A missing exchange ticker timestamp is reported
  as a limitation instead of being replaced. `docs/public_market_data_audit.md`
  explains the checks and 9 tests cover the clean, dirty and missing-file cases.
- `scripts/import_kraken_trade_history.py` converts the local Kraken
  public-trade CSVs into replay-compatible OHLCV candles. It is deliberately
  offline: it never calls the exchange, missing intervals stay absent instead
  of being synthesised, and the manifest counts them.
  `docs/kraken_trade_import.md` documents the expected input layout; 6 tests
  cover the conversion and the gap accounting.
- `src/live_staging_readiness.py` and `scripts/check_live_staging_readiness.py`
  add a read-only preflight that answers one question: may this host place a
  live order right now? It prints one line per check, `--json` for machines,
  exits 0 when every gate is clear and 1 otherwise, and it never writes state
  or submits an order. 16 tests pin the fail-closed behaviour.
- `src/daily_readiness.py`, `scripts/daily_readiness_report.py` and
  `scripts/run_daily_readiness_report.sh` produce one daily readiness report
  for the Pi: market collection, model and Hailo health, task status markers
  and the pending decision queue. `deploy/daily-readiness.service` and
  `deploy/daily-readiness.timer` run it at 06:00 with `Persistent=true`, the
  report writes `results/daily_readiness/latest_status.env`, and
  `trading-operational-health.service` lists that marker in
  `TRADING_TASK_STATUS_FILES`, so a missed run becomes an alert instead of a
  silent gap. Both units are staged into the Pi archive and `docs/MONITORING.md`
  documents the new marker.
- Training data provenance tooling: `scripts/audit_training_data.py` reports
  what a training CSV actually contains - rows per coin, label mix, gaps,
  duplicates and invalid values - without writing anything, and
  `scripts/create_training_snapshot.py` turns a CSV into an immutable,
  checksummed snapshot directory with a manifest. `src/training_data_io.py`
  holds the shared UTC-cutoff parsing and the immutable write helpers, and
  `scripts/build_training_snapshot.py` builds and verifies a snapshot in one
  guarded step.
- `scripts/merge_training_snapshots.py` merges two or more snapshot directories
  (`--snapshot` may be repeated) into a single training CSV. It verifies every
  manifest checksum, rejects rows that disagree about the same coin and
  timestamp, de-duplicates exact overlap, and writes `training_data.csv`,
  `snapshot_manifest.json` and `merge_summary.json` without modifying the
  inputs. 6 tests cover the conflict and overlap paths.
- `scripts/fetch_historical_ohlcv.py` pages through the public Kraken OHLCV
  endpoint and writes an immutable, checksummed CSV snapshot, and
  `scripts/combine_training_data.py` resamples and merges that historical CSV
  with repeatable recorder snapshots. Overlapping rows fail closed by default;
  `--prefer-snapshot-overlap` lets a recorder snapshot replace conflicting
  historical boundary rows, while snapshot-to-snapshot conflicts stay errors.
- Shared low-level helpers replace copy-pasted tails: `src/jsonl_history.py`
  (`iter_tail_lines`, `iter_records`, `ensure_trailing_newline`,
  `append_jsonl_record` with a de-duplication window), `src/tail_reader.py`
  (`read_tail_lines`) and `src/task_status.py` (`read_task_status`,
  `task_exit_code`, `task_last_run_age_seconds`, `parse_task_status_files`,
  `marker_lines`, `write_marker_file`).
- A reproducible Python environment is now part of the repository: `uv.lock`
  and `.python-version` are committed, CI installs with `uv sync --locked`, the
  `dev` extra and a `[dependency-groups] dev` block pin the tooling, and a
  `pip-audit` step fails the build on a vulnerable transitive dependency.
- The training pipeline now reports probability calibration, not only accuracy.
  `src/train_catboost_model.py` gained `probability_metrics()` (multiclass Brier
  score, log-loss, and top-label, buy and sell expected calibration error) and
  `align_class_probabilities()`, which reindexes `predict_proba()` columns onto
  the full label set so a fold that never saw a class cannot shift every column
  one place. Each outer walk-forward test window is now kept out of early
  stopping: a smaller inner chronological split selects the best iteration.
  These are diagnostics only - no probability becomes a trading threshold and
  no live decision changes - and `docs/USAGE.md` states plainly that the final
  validation set is still used for model selection.
- `src/exchange_bootstrap.py` (layer 1) holds the ccxt exchange initialisation
  and market discovery that previously sat inside the orchestrator.
  `src/trading_bot.py` keeps thin delegators so existing tests and the runtime
  import path are unchanged, and `tests/test_exchange_bootstrap.py` covers the
  new module.

### Fixed

- `load_tabular_predictor()` in `src/bot_bootstrap.py` could serve an untracked
  model. When a release root is configured, loading a tabular model now requires
  a valid active release whose artifacts verified, and `TABULAR_MODEL_PATH` must
  resolve inside that release directory; otherwise the bot logs the reason,
  returns `None` and continues in rules-only mode instead of silently falling
  back to a dangling or damaged release. This is a fail-closed change on the
  inference fallback path: `hailo` -> CPU CatBoost/ONNX -> `rules_only` still
  applies, but a broken release can no longer reach the CPU step.
- `extract_return_pct` guessed the unit of `pnl_pct` from its magnitude, but the
  journal always writes percent, so a +0.5 % trade was read as +50 %. The
  percent-named columns (`pnl_pct`, `pnl_percent`, `return_pct`) are now always
  divided by 100; only the bare `return` column keeps the heuristic. This
  changes `trading_sharpe_ratio` for journals with sub-1 % trades.
- `src/train_catboost_model.py` built returns and labels across data gaps.
  `_time_series_groupers(df)` now groups by coin *and* by contiguous timestamp
  segment, using the per-asset median cadence to start a new segment whenever
  the interval is missing, non-positive or more than 1.5x the typical step.
  `add_features` (`ret_1`, `ret_3`, `ret_6`, `vol_6`) and
  `create_profit_labels` (`future_close`) use those groupers, so a return or a
  forward label can no longer bridge a hole in the history, and `vol_6` is a
  per-segment rolling standard deviation.
- `src/alert_relay_preflight.py` rejected a valid relay URL and, worse, its
  `ENV_LINE`/`PLACEHOLDER_PATTERN` regexes backtracked on long values. Both are
  replaced by the explicit `parse_env_line()` and `is_placeholder_url()`
  helpers, and the intentional local HTTP endpoints are documented at their
  sources (`scripts/alert_webhook_relay.py`, `scripts/export_operational_health.py`,
  `src/pnl_exporter.py`, `src/inference_decision_stats.py`,
  `src/kraken_websocket_v2.py`) so the preflight no longer flags them.
- Fill reconciliation could silently pass a row it was unable to check. The new
  `src/fill_reconciliation_validation.py` (`journal_quantity_issue(order)`,
  `prepare_journal_rows`, `_positive_or_none`, `_close`) makes the checks
  explicit and fails closed for any uncheckable row, `src/fill_reconciliation.py`
  and `src/exchange_order_history.py` are hardened accordingly, and cancelled
  fills are judged by the amount actually booked. `tests/test_fill_reconciliation.py`
  covers the matrix with 57 tests.
- `load_data` now accepts an in-memory `pd.DataFrame` as well as a path, and it
  no longer hides malformed timestamps: they are parsed with `errors="coerce"`,
  a `ValueError("Training data contains N invalid timestamp value(s)")` is
  raised for them, and the surviving column is normalised to naive UTC.
- `train_model()` calls `validate_training_data(df)` straight after loading, so
  a bad training set fails before any fitting. `_validate_training_timestamps`
  and `_validate_training_coins` reject empty coins and any `"/"` pair that does
  not end in `/EUR`, `_validate_training_close` rejects NaN, non-finite,
  negative and zero closes, and duplicate `(coin, timestamp)` rows are refused.

### Changed

- `scripts/install_pi.sh` now states and enforces the Pi profile's host
  requirement and provisions the release Python itself. It stops on a non-
  `aarch64` host, because no pinned dependency in `requirements-pi.txt` publishes
  a 32-bit ARM wheel (verified on PyPI for `numpy`, `pandas`, `catboost`,
  `scikit-learn` and `TA-Lib`), so a 32-bit Raspberry Pi OS install could only
  ever build from source and fail. It also bootstraps the pinned `uv` 0.13.15
  release (downloaded for the host architecture and verified against the upstream
  `.sha256` sidecar) and creates the virtual environment with
  `uv venv --python 3.12`, because `requires-python` is `>=3.12` while Debian
  Bookworm ships Python 3.11; the interpreter lands in `/opt/uv-python` and the
  cache in `/opt/uv-cache`, and the installer aborts unless the resulting venv
  reports 3.12 or 3.13. Dependency installs go through `uv pip install` with
  `UV_HTTP_TIMEOUT`/`UV_HTTP_CONNECT_TIMEOUT` and the existing three-attempt
  retry loop (`uv` has no `--retries`/`--timeout` flag). `xz-utils` is added to
  the apt list for the uv tarball; apt `python3` stays only for system tooling.
  The release tag is resolved with `sed` instead of `python3`, so the installer no
  longer needs a working interpreter before the venv exists. Operational effect:
  existing Pi hosts keep working, but a re-run of the installer on a 32-bit host
  or with an old distribution Python now succeeds/fails explicitly instead of
  installing an unsupported interpreter.
- A dry-run bot that runs without `DRY_RUN_COSTS_ENABLED=true` now logs a
  startup warning that its results are gross of fees and slippage. The default
  stays opt-in so running journals remain comparable; the warning and a note in
  `docs/USAGE.md` point operators at the cost setting before they judge
  profitability. Observed on the cluster shadow bot: a +0.16% mean return per
  trade turns into -0.44% once a 0.6% round-trip cost is applied. Affects both
  profiles' dry-run logs only; no behaviour or configuration change.

- Raised the coverage floor from 76 to 77. The three places that carry it moved
  together: `[tool.coverage.report] fail_under` in `pyproject.toml`,
  `--cov-fail-under` in the "Run tests" step of `.github/workflows/ci.yml`, and
  `MIN_COVERAGE_FLOOR` in `tests/test_ci_quality_gates.py`, which pins the first
  two against each other so they cannot drift. The measured total on `main` is
  79.18% in both CI matrix jobs (15284 statements + 4654 branch outcomes, 2953
  statements + 545 partial branches missed) and 80.53% locally, so 77 stays
  below the observed value in either matrix job while a one-point regression
  still fails the build. The floor is a ratchet: it is raised as coverage grows
  and never lowered to absorb a regression. No runtime code, dependency or
  deployment configuration changed.

- Continued the cyclomatic-complexity ratchet on the AutoResearch signal writer.
  `scripts/update_autoresearch_signal.py` held two pinned hotspots: `main()`
  mixed the argparse contract, path resolution, env overrides, the whole
  run-command/read/copy/staleness pipeline, the fallback handler and the report
  in one body (cc 12), and `_discover_repo_candidates()` mixed the hint list,
  the shallow dev-folder scan and the de-duplication (cc 11). `main()` is now an
  orchestrator at complexity 3 over `_build_arg_parser()` (1),
  `_resolve_signal_paths()` (2), `_resolve_repo_path()` (2),
  `_resolve_run_options()` (1), `_build_canonical_payload()` (6),
  `_write_signal_file()` (1) and `_report_signal()` (1), with
  `_missing_source_help()` (3) owning the discovery help text and
  `_build_canonical_payload()` keeping the exact try-body pipeline that the
  original `except` block wrapped. `_discover_repo_candidates()` is now a
  one-statement wrapper over `_hint_repo_candidates()` (3),
  `_scan_dev_folder_candidates()` (7) and `_unique_paths()` (3). The module
  maximum drops from 12 to 7, so both entries are deleted and the two `def`
  lines lose their `# noqa: C901`, taking the ratchet from 20 pinned hotspots
  to 18. The module grows from 351 to 430 lines because the helpers add
  signature and docstring boilerplate only.
  The pipeline order and every message are unchanged: the missing-source help
  is still raised before any command runs, the command still runs with
  `shell=True` in the repo (or repo-root) cwd, the source is still copied
  verbatim to the output before it is read, the staleness check still fails
  closed on a missing timestamp, the fallback still replaces the payload with
  the neutral signal only when `--fallback-neutral` (or its env switch) is set,
  and the five report lines are byte-identical. Equivalence was proven rather
  than asserted. Re-inlining every helper body at its call site reproduces the
  pre-split `main()` and `_discover_repo_candidates()` statement for statement
  under `ast.dump` — 28 vs 28 and 11 vs 11 statements in identical order — with
  an unchanged module top-level shape and no string literal lost or added
  besides docstrings. A differential harness ran the pre-split and split
  modules side by side over 40 argv/env/source variants (fresh, stale,
  missing-timestamp, empty, array, invalid-JSON and unwritable sources,
  succeeding/failing commands, repo-cwd side effects, every env override and
  both fallback paths) and compared stdout, exception type and message, and
  every file written: zero mismatches. The 40 new tests in
  `tests/test_update_autoresearch_signal.py` pin each helper's actual
  behaviour — including that `_is_stale({}, 180)` is `True`, that the copy step
  writes the raw source verbatim while canonicalisation happens in memory, that
  the fallback reason lands in `integration.fallback_reason`, and the exact
  suggestion list in `_suggest_commands()`.

- Continued the cyclomatic-complexity ratchet on the open-position sweep.
  `src/open_trade_manager.py::manage_open_trades()` mixed the excursion markers,
  the hold-limit warning, the ATR fallback, the dynamic levels, the exit-reason
  chain and the sell/retry bookkeeping in one body (cc 12, pinned). It is now an
  orchestrator at complexity 8 over six helpers: `_record_trade_excursions()` (1)
  refreshes the peak/trough markers and reports whether they moved,
  `_warn_position_hold_limit()` (2) owns the overdue-position warning,
  `_atr_or_fallback()` (2) applies the flat 2 % substitute for a missing ATR,
  `_position_levels()` (1) returns the stop-loss/take-profit/partial-TP triple,
  `_resolve_exit_reason()` (1) runs the four-step precedence chain and
  `_attempt_exit()` (4) sells and decides whether the position may leave the
  journal. The module maximum drops from 12 to 8, so the entry is deleted and the
  `def` line loses its `# noqa: C901`, taking the ratchet from 21 pinned hotspots
  to 20. The module grows from 182 to 279 lines because the six helpers add
  signature and docstring boilerplate only; `tests/test_architecture.py` pins no
  ceiling for this file, so the complexity ratchet is the bound.
  The sweep order, every threshold and every log line is unchanged: market data
  is still probed before the ATR fetch, the excursion markers are still written
  before the PnL maths, the hold-limit warning is still emitted after the ATR
  fetch and never decides the exit, the partial take-profit still short-circuits
  the rest of the loop for that coin, the exit-reason chain still stops at the
  partial-TP remainder before the reversal, uptrend and core checks, and a failed
  sell still keeps the position for retry — including the partial-fill rule that
  only removes a position whose remaining `amount_coin` is within `1e-12` of the
  original. `excursions_updated` still gates the single dry-run `save_state()`.
  Equivalence was proven rather than asserted. Re-inlining each helper body at
  its call site reproduces the original orchestrator exactly: 8 statements in and
  out, in identical order, with the same 5 logger call sites, the same 38 string
  literals (26 distinct) and an unchanged module API and import block. A
  differential harness ran the pre-split and split modules side by side over a
  439,318-case grid (19 configs x 10 trade shapes x 6 prices x 4 ATR values x 6
  signals x 2 sell results x 2 paper modes x 4 executor side effects, plus the
  missing-market-data and multi-coin sweeps), sampled to 60,000 cases, and
  compared the return value, exception chain, full log-record sequence, trade
  dictionary mutations, `remove_trade`/`save_state` sequences and the
  executor/ATR call arguments: zero mismatches, with 47 distinct exit reasons
  and both the returned and raised outcomes exercised. The 23 pre-existing sweep
  tests pass unchanged, and 22 new tests in `tests/test_open_trade_manager.py`
  pin each helper's actual behaviour — including that an unchanged excursion
  window returns `False` while still writing both keys, that the hold-limit
  warning rounds the ATR fetch seconds to one decimal, that `inf` passes through
  the ATR fallback while NaN and 0 do not, the exact level tuple order, the
  `1e-12` partial-fill tolerance in both directions, and that a position which
  vanished from the journal counts as exited.

- Continued the cyclomatic-complexity ratchet on the journal guard helpers.
  `src/journal_guards.py` held two pinned hotspots: `_compute_dynamic_lossmaker_entry_pairs()`
  mixed the journal contract check, the sells window, the column coercions and
  all five pair thresholds in one body (cc 11), and
  `_compute_degraded_entry_sources()` did the same for the per-source screen
  (cc 11) — with the sells-window and coercion blocks written out twice. Each
  function is now an orchestrator at complexity 4 over a screening-window
  helper (`_lossmaker_screening_window()` / `_source_screening_window()`, 4), a
  predicate helper (`_pair_is_lossmaker()` / `_source_is_degraded()`, 6) and the
  two shared helpers `_recent_sells_window()` (3) and
  `_normalize_sell_columns()` (1) that replace the duplicated blocks;
  `_lossmaker_reason_column()` (1) carries the exit-reason series. The module
  maximum drops from 11 to 9 (`_compute_recent_pnl_guard_state()`, untouched),
  so both entries are deleted and both `def` lines lose their `# noqa: C901`,
  taking the ratchet from 23 pinned hotspots to 21. The screening order, every
  threshold comparison and every coercion is unchanged: the empty-journal,
  missing-column and no-sells paths still all collapse to the same empty
  result, the window is still `tail(max(1, int(window)))`, `signal_source`
  still defaults to `rules`, `pnl_base`/`hold_seconds` are still coerced with
  `errors="coerce"` and `fillna(0.0)`, the profit-factor sentinel is still
  `999.0` when a source has no losses, and each threshold chain still stops at
  the first failing comparison — including the compound lossmaker guard that
  only clears a pair when the MAX-HOLD-TIME exit ratio is below its minimum
  *and* the average hold is above its maximum. The last threshold of each chain
  keeps its own guard rather than an inlined negation, so those two `if` lines
  carry the module's only non-complexity suppressions, `# noqa: SIM103`. The
  module grows from 242 to 313 lines because the seven helpers add signature
  and docstring boilerplate only; `tests/test_architecture.py` pins no ceiling
  for this file, so the complexity ratchet is the bound.
  Equivalence was proven rather than asserted. Re-inlining each helper body at
  its call site — including the two shared helpers, inlined into both guards as
  the old duplication was — reproduces the old bodies exactly: 15 statements
  for `_compute_dynamic_lossmaker_entry_pairs()`, 13 for
  `_compute_degraded_entry_sources()` and 19 for the untouched
  `_compute_recent_pnl_guard_state()`, in identical order. The only
  normalisations the proof needs are the documented refactorings — the `None`
  sentinel of the window helpers maps back to the original `return set()`
  exits, and each predicate's `return False`/`return True` map back to
  `continue` and the original loop tail. The string-literal inventory keeps all
  24 distinct literals (81 occurrences before, 69 after — exactly the 12
  literals the duplicated blocks contributed twice), the logger inventory stays
  empty, and the four original docstrings and the public module API are
  unchanged. A differential harness over 8,892 calls (38 journals — empty,
  missing `action`/`coin`/`pnl_base`, buy-only, upper-case action, missing
  `reason`/`hold_seconds`/`signal_source`, NaN, blank, mixed-case and emoji
  exit reasons, text and NaN pnl/hold, zero pnl, duplicate index labels,
  timestamp variants — crossed with 78 threshold combinations sweeping every
  boundary and both compound-guard knobs) produced zero mismatches against the
  original module for all three entry points. The two pre-existing gate tests
  pass unchanged, and 41 new tests in `tests/test_journal_guards.py` pin each
  helper's actual behaviour — including that an untrimmed `"  Sell "` action
  never matches, that `min_sells=0` still requires one sell, that both the pnl
  and win-rate comparisons are inclusive at the boundary, that a source without
  losses is cleared by any finite profit-factor limit below the `999.0`
  sentinel, and that the `src.trading_bot` re-exports are the same objects.

- Continued the cyclomatic-complexity ratchet on the market screening service.
  `src/market_analysis.py` held two pinned hotspots: `dynamic_excluded_coins()`
  read the journal, filtered the sells window and applied all four lossmaker
  thresholds in one body (cc 12), and `select_analysis_coins()` mixed the
  exclusion, volume and spread gates with the Top-N cut and the open-position
  append (cc 11). `dynamic_excluded_coins()` is now an orchestrator at
  complexity 5 over `_lossmaker_journal()` (5), `_recent_lossmaker_sells()` (2)
  and `_coin_is_lossmaker()` (5); `select_analysis_coins()` is now an
  orchestrator at complexity 1 over `_filter_coins_by_volume()` (3), which
  delegates each coin to `_passes_volume_and_spread_gate()` (6), then
  `_limit_to_top_n_by_volume()` (2) and `_append_open_position_coins()` (4).
  The module maximum drops from 12 to 6 (`analyze_markets()`, untouched), so
  both entries are deleted and both `def` lines lose their `# noqa: C901`,
  taking the ratchet from 25 pinned hotspots to 23. The screening order, every
  threshold comparison, every log line and every message is unchanged: the
  journal is still read only when both switches are on, the unreadable-journal
  warning is still the only log on that path, the recent window is still taken
  with `tail()` before the sells filter is re-applied, the four lossmaker
  thresholds still run in the original sequence, and the volume gate, the
  spread gate (including the missing-spread skip before inference), the Top-N
  cut and the open-position append still run in that order. The module grows
  from 194 to 278 lines because the seven helpers add signature and docstring
  boilerplate only; `tests/test_architecture.py` pins no ceiling for this file,
  so the complexity ratchet is the bound. The last lossmaker threshold keeps its
  own guard rather than an inlined negation, so its `if` line carries the
  module's only non-complexity suppression, `# noqa: SIM103`.
  Equivalence was proven rather than asserted. Inlining each helper body back at
  its call site reproduces the old bodies exactly: `dynamic_excluded_coins()`
  matches its 14 statements and `select_analysis_coins()` its 7, in identical
  order. The only normalisations the proof needs are the documented refactorings
  — the `None`/empty-window sentinels of the two journal helpers map back to the
  original `return set()` exits, the per-coin predicate's `return False`/
  `return True` map back to `continue` and the original tail statement, and the
  inverted volume guard `volume < min` maps back to the original nested
  `volume >= min`. The string-literal inventory (49), the logger-call inventory
  (9), the four original docstrings and all five original inline comments are
  unchanged, and the public module API is unchanged. A differential harness over
  44,928 `dynamic_excluded_coins()` configurations (13 journals — lossmaker,
  multi-coin, lower-case coin, mixed winners, buy-only, empty, mixed-case exit
  reason, non-numeric pnl, blank reason, missing file, a directory, wrong
  columns, unclosed quote — crossed with both switches, six window sizes and
  every threshold at and past each boundary), 64,800 `select_analysis_coins()`
  cases (volume/spread grids with `None`, text, NaN, ±inf, boundary and numeric
  strings, crossed with five Top-N limits, three volume minima, two spread
  limits, six `extra_coins` shapes and two exclusion sets) and 234
  `analyze_markets()` runs produced zero mismatches in return value and in the
  full ordered list of log records. The 30 pre-existing module tests pass
  unchanged on both the original and the split module, and ten new tests pin
  each helper's actual behaviour — including that a negative spread is not
  rejected, that the spread limit is a call argument rather than a config read,
  and that `_append_open_position_coins()` mutates and returns the same list.
  The module goes from 30 to 40 tests.

- Continued the cyclomatic-complexity ratchet on the offline historical replay
  tool. `src/historical_backtest.py` held the last two cc-13 hotspots:
  `ReplaySettings.validate()` checked all 24 replay settings in one body, and
  `load_ohlcv()` read the CSV, coerced its columns, rejected impossible candles
  and dropped the running candle in one body. `validate()` is now an orchestrator
  at complexity 1 over `_validate_capital_and_costs()` (3),
  `_validate_indicator_settings()` (4), `_validate_position_sizing()` (5) and
  `_validate_exit_and_guard_settings()` (4); `load_ohlcv()` is now an orchestrator
  at complexity 1 over `_require_ohlcv_columns()` (2),
  `_normalize_ohlcv_columns()` (6), `_validate_ohlcv_candles()` (6) and
  `_drop_incomplete_candles()` (2). The module maximum drops from 13 to 6
  (`main()`, `HistoricalRuleBacktester.run()` and `_open_backtest_positions()`,
  all untouched), so both entries are deleted and both `def` lines lose their
  `# noqa: C901`, taking the ratchet from 27 pinned hotspots to 25. The order of
  every check, every message and every coercion is unchanged: capital/cost,
  indicator, sizing and exit/guard validation run in the original sequence, and
  the OHLCV pipeline still reads, selects the required columns, coerces
  timestamp/coin/numbers, validates candles, sorts stably and drops the
  unfinished current candle before signalling. The module grows from 637 to 672
  lines because the eight helpers add signature and docstring boilerplate only,
  so `LINE_CEILINGS["historical_backtest.py"]` is raised to 672 with an explicit
  decision note; the complexity ratchet is the tighter bound.
  Equivalence was proven rather than asserted. Inlining each helper body back at
  its call site (the four validators with no parameter substitution, the OHLCV
  helpers with their declared `df`/`required` returns re-bound to the original
  assignment targets) reproduces the old bodies exactly: `validate()` matches its
  12 statements and `load_ohlcv()` its 23, in identical order, and the
  string/raise inventory of the whole module is unchanged apart from the new
  docstrings. A differential harness over 830 `ReplaySettings` mutations (every
  field at and past each boundary, plus pairwise interactions) and 103
  `load_ohlcv` CSV variants (missing columns, bad timestamps, blank/NaN coins,
  non-finite numbers, non-positive prices, negative volume, inverted high/low,
  duplicate rows, running-period and period-boundary edges) produced zero
  mismatches in exception type, message and returned frame. The seven pre-existing
  module tests pass unchanged on both the original and the split module, and six
  new tests pin each helper's actual behaviour.

- Continued the cyclomatic-complexity ratchet on the single-Pi research-signal
  fetcher. `scripts/fetch_research_signal.py::main()` was the last cc-13 hotspot
  in `scripts/`: one body built the eight-option argument parser, resolved the
  provider and feed lists, ran the provider loop with its three error classes,
  reported the failures, blended the signals, appended the news-item store,
  wrote the canonical JSON and formatted the console summary. `main()` is now an
  orchestrator at complexity 4 over `_build_arg_parser()` (1),
  `_resolve_providers()` (2), `_resolve_news_feeds()` (2),
  `_collect_provider_signals()` (6), `_print_provider_failures()` (2),
  `_write_signal_file()` (1), `_store_summary()` (2) and
  `_print_signal_summary()` (1). The module maximum stays at 9
  (`_fetch_news_signal()` and `_combine_provider_signals()`, both untouched and
  already under the limit), so no replacement exception is needed: the entry is
  deleted and the `def` line loses its `# noqa: C901`, taking the ratchet from
  28 pinned hotspots to 27. The option list, every default and every
  `RESEARCH_*` environment fallback, the fatal "No providers configured" exit,
  the `unknown_provider` / `network_error:` / `parse_error:` taxonomy, the
  fail-closed "All configured providers failed" exit 1, the
  `max(0.0, weight)` clamp, the `max(1, ...)` news bounds, the store append and
  the trailing-newline JSON write are unchanged. The module grows from 629 to
  693 lines because the eight helpers add signature and docstring boilerplate
  only; no `LINE_CEILINGS` entry is needed because `tests/test_architecture.py`
  scans `src/` only. `mypy` does cover `scripts/`, so the new helpers are
  type-checked along with the other 112 files.
  Equivalence was proven rather than asserted. Inlining each helper body back at
  its call site in the new `main()` (with the declared parameter substitutions
  `args.providers` -> `raw`, `args.news_feeds` -> `raw` and the tuple unpack of
  the returned `(signals, errors)` pair) reproduces the old body exactly: the
  30 statements match as a multiset, the order is identical except the declared
  move of the `active = ",".join(...)` line from before the store summary to
  inside `_print_signal_summary()`, the 37 module-level statements before
  `main()` are an unchanged prefix, the 75 behavioural string literals match,
  and no `# noqa: C901` marker survives (RUF100 would fail the lint gate). The
  two modules were then loaded side by side and driven over 189 `main()`
  invocations with the network faked - eight provider lists (including empty,
  unknown, mixed and case/whitespace variants), six FNG and three news outcomes
  (success, `URLError`, `ValueError`, `KeyError`, `JSONDecodeError`,
  `ElementTree.ParseError`, uncaught `RuntimeError`, empty item list), six
  `--news-store` values, six weight pairs and four feed-list variants - comparing
  the exit status, stdout, stderr, the written signal JSON and the appended
  news-item store: zero mismatches. The harness normalises the two temp
  directories and the store's wall-clock `stored_at` field, which legitimately
  differ between runs. All 17 research-signal tests that existed before the
  split pass unchanged against both the original module copy and the split
  module, and 17 new tests pin the moved blocks directly, including the real
  quirks: an unexpected provider exception escapes instead of being recorded,
  `_resolve_news_feeds()` splits on commas only (so `"a /b"` stays one feed),
  the store summary falls back to `records=unknown, appended=unknown`, and an
  unnamed provider is printed as `?` in the console line.

- Continued the cyclomatic-complexity ratchet on the single-Pi tuning-cycle
  orchestrator. Both remaining `C901` hotspots in `scripts/run_tuning_cycle.py`
  were pinned: `_build_safety_guard_result()` at complexity 13 interleaved the GO
  requirement, the verdict-age budget, the recent NO-GO guard (which has a
  verdict-history branch and a report-glob branch) and the drawdown guard in one
  body, and `main()` at complexity 12 built the argument parser, the two child
  commands, the output directories, the guard result, three summary payloads and
  the child-output echo in one body. `_build_safety_guard_result()` is now an
  orchestrator at complexity 2 over `_verdict_gate()` (2), `_verdict_age_gate()`
  (3), `_recent_no_go_guard()` (5) and `_recent_drawdown_guard()` (5); `main()` is
  an orchestrator at complexity 8 over `_build_arg_parser()` (1),
  `_build_commands()` (1), `_prepare_output_dirs()` (1), `_echo_process_output()`
  (3), `_write_cycle_summary()` (1), `_recommend_failure_summary()` (1),
  `_no_evidence_summary()` (1) and `_cycle_summary()` (1). The module maximum is
  now 8, so no replacement exception is needed: both entries are deleted and both
  `def` lines lose their `# noqa: C901`, taking the ratchet from 30 pinned
  hotspots to 28. Stage order, every reason string, the 13-key guard payload, the
  three summary shapes, the `--apply` append and both exits
  (`SystemExit(rec_proc.returncode)` and `SystemExit(3)`) are unchanged, and the
  three identical summary-write blocks and two identical stdout/stderr echo
  blocks now share one helper each instead of being duplicated.
  The module grows from 414 to 527 lines because the twelve helpers add signature
  and docstring boilerplate only; no `LINE_CEILINGS` entry is needed because
  `tests/test_architecture.py` scans `src/` only. `mypy` does cover `scripts/`,
  so the new helpers are type-checked along with the other 111 files.
  Equivalence was proven rather than asserted. Each stage helper body is the
  statement list it replaced: the multiset of stripped statements for the old
  hotspots matches the new hotspot functions after the declared renames
  (`rec_proc.stdout`/`apply_proc.stdout` -> `proc.stdout` and friends,
  `args.cycle_summary_json` -> `path`), a glue allow-list for the new
  docstrings, returns and tuple unpacking, and an explicit expected-dedup
  inventory for the blocks the de-duplication removed (the write/`json.dump`/
  newline trio 3 -> 1, each echo pair 2 -> 1). The string-literal and raise-site
  inventories match, no `# noqa: C901` marker survives (RUF100 would fail the
  lint gate), and no top-level function disappeared. The two modules were then
  loaded side by side and driven over 62 guard and argument combinations - GO,
  NO-GO, HOLD and ERROR verdicts, missing and stale timestamps, age limits off
  and exceeded, history and report-glob NO-GO evidence, drawdown limits above and
  below threshold - comparing the returned guard payload, the written files and
  the raised exception: zero mismatches. `verdict_age_seconds` reads the clock
  inside `src/scorecard_gate.py`, so the harness freezes it by wrapping
  `status_age_seconds(status, now=FIXED)`; patching the module's `datetime` does
  not reach it. All 26 tuning-cycle tests that existed before the split pass
  unchanged against both the original module copy and the split module, and 17
  new tests pin the moved blocks directly, including the real quirks: the
  drawdown guard re-globs the report directory when the verdict-history branch
  left `recent_reports_checked` empty, `_write_cycle_summary()` does not print
  (the "Cycle summary written" line stays in `main()`), and an empty or `None`
  child stream is not echoed at all.

- CI quality gates are now harder to weaken by accident. In
  `tests/test_ci_quality_gates.py`, `_run_script()` no longer collapses backslash
  continuations, so a guard test reads the workflow step as it is written, and
  `_assert_exit_code_is_enforced()` became `_has_exit_code_failure_gate(script,
  step_id)`. The new
  `test_exit_code_gate_rejects_missing_or_weakened_failure_handling` proves the
  guard still fails for a step with no exit-code check, a check on the wrong
  step id and a weakened condition.
- A `workflow-lint` job runs `actionlint` v1.7.12 over every workflow, and the
  shellcheck findings in `ci.yml`, `release.yml` and `weekly-scorecard.yml` are
  fixed, so a malformed step or an unquoted variable fails the build instead of
  surfacing as a broken release at tag time.
- CI actions were upgraded across `ci.yml`, `release.yml`,
  `cluster-starter-release.yml` and `weekly-scorecard.yml`: `actions/checkout`
  v4 to v5, `actions/setup-python` v5 to v6, `actions/upload-artifact` v4 to v6
  and `actions/download-artifact` v4 to v7, and `softprops/action-gh-release`
  v2 to v3. No release packaging input or output changed.
- `PostgresAdvisoryExecutionLease.assert_owned()` in `src/execution_owner.py`
  now inspects `pg_locks` for `locktype='advisory' AND pid=pg_backend_pid() AND
  granted AND objsubid = 2`. The earlier shape used `pg_try_advisory_lock()` and
  `pg_advisory_unlock()` to test ownership, which would have *released* the
  lease while checking it, and the intermediate classid/objid split did not
  match the key pair the lease actually takes. Single-execution-owner enforcement
  for the cluster profile is unchanged; the check is now correct.
- Live staging readiness grew from a configuration check into a full preflight.
  `src/live_staging_readiness.py` added `risk_state_readable`,
  `risk_state_writable`, `risk_state_file_exists` and `risk_state_age` (from
  `TRADING_RISK_STATE_FILE` and `TRADING_RISK_STATE_MAX_AGE_SECONDS`, default
  86400), a `recorder_marker` check gated on `RECORDING_ENABLED`, and
  `_check_exchange_balance`. `check_configuration()` now also asserts
  `live_mode_enabled`, `simulation_data_disabled`, a configured Kraken exchange
  and credentials, `kill_switch_clear` from `TRADING_KILL_SWITCH_FILE`, and
  `fill_reconciliation_enabled`. Every check fails closed, so unknown state
  never reports ready.
- `src/public_market_recorder.py` publishes its own health: `status_path` is
  `data_dir/latest_status.env` and `_write_status()` records `exit_code`,
  `finished_unixtime`, `ticker_rows` and `candle_rows` through a temp file,
  `os.fsync` and `os.replace`, called from `poll_once()` and from the run loop
  when a ticker or candle batch is due. The readiness preflight and the daily
  report consume that marker, so a recorder that stopped recording is visible
  instead of looking healthy; 6 tests pin the writer.
- Journal, alert and health readers now share one implementation. The tail,
  de-duplication and task-status code in `src/jsonl_retention.py`,
  `src/scorecard_verdict_history.py`, `src/fill_reconciliation_history.py`,
  `scripts/journal_order_reader.py`, `src/alert_relay_preflight.py`,
  `src/data_staleness.py` and `scripts/analyze_trade_journal.py` moved to
  `src/jsonl_history.py`, `src/tail_reader.py` and `src/task_status.py`.
  Behaviour is unchanged; `tests/test_coverage_targets.py`,
  `tests/test_analytics.py`, `tests/test_hailo_inference.py`,
  `tests/test_daily_dryrun_review.py` and `tests/test_pnl_exporter_metrics.py`
  pin the moved code.
- `tests/test_bot_runtime.py` stabilises the startup reconciliation history
  de-duplication test so it no longer depends on wall-clock ordering. Test only.

## v1.0.36 - 2026-11-30

### Added

- Pinned the "capability only" claim of the archive ports with a new guard,
  `tests/test_capability_modules_inert.py` (16 tests). It asserts that no other
  `src/` module imports or even names one of the ten ported capability modules
  (`bloom_filter`, `german_tax_calculator`, `trading_safety_store`,
  `dry_run_safety_store`, `kraken_websocket_v2` and the five `hybrid_*`), that
  those modules import only each other along the six documented hybrid edges,
  that no `deploy/*.service` or `deploy/*.timer` `ExecStart` launches one of
  them, that no file under `scripts/`, `ansible/` or `cluster-starter/`
  references one, that `grpcio` and `prometheus_client` stay out of every
  `requirements*.txt`, and that each module still imports with the installed
  dependency set alone without pulling in a cluster-only package. The string
  constant scan also catches a dynamic `importlib` reference, which the static
  import scan alone would miss. Every branch was verified by mutation: adding an
  import to `src/portfolio.py`, a module-name constant to `src/trading_bot.py`,
  an `ExecStart` line to `deploy/scorecard.service`, an undocumented edge inside
  `src/hybrid_transport.py`, a reference in `scripts/reconcile_fills.py` and a
  `grpcio` line to `requirements-pi.txt` each fails exactly one test. No
  production file changed.
- Recorded that the archived Hailo-8/K3s snapshot is now fully evaluated:
  `docs/ARCHITECTURE_AUDIT.md` gained an "Archive evaluation closed" section and
  `docs/CLUSTER_ARCHITECTURE.md` replaced its stale "future capability
  candidates" paragraph. Both list the parts of the snapshot that are excluded
  on purpose rather than deferred - the `src/hailo/` edge tier, the
  `HAILO8_ALERT_FALLBACK_MODE` legacy-JSONL switch, the two hybrid infrastructure
  test modules, the K3s manifests and nested layout with its three re-export
  shims, the `model/hailo_prefilter/` binaries and lint scratch files, and the
  Node 1 comparison container with its bloom-filter duplicate suppression - and
  both point at the new guard as the executable statement of the inertness
  claim. Observed deployment state is unchanged: no profile behaviour, service,
  port or state path changed.
- Ported the whole `src/hybrid/` package from the archived Hailo-8/K3s snapshot,
  the sixth and last capability candidate there: `decision_gate.py`,
  `transport.py`, `grpc_bridge.py`, `monitoring.py` and `market_data_relay.py`
  are now the flattened modules `src/hybrid_decision_gate.py`,
  `src/hybrid_transport.py`, `src/hybrid_grpc_bridge.py`,
  `src/hybrid_monitoring.py` and `src/hybrid_market_data_relay.py`, layered 0, 1,
  1, 0 and 2 in `tests/test_architecture.py`. As for the tax calculator and the
  two safety stores, the package's re-export `__init__.py` is dropped rather than
  kept as a second import path. The bodies are otherwise verbatim: the threshold
  rule, the payload fields, the RPC service names, the metric names, the latency
  buckets, the event names, the log lines and the environment defaults are
  unchanged. Four deviations, all forced by the released gates and recorded in the
  module docstrings: `deserialize_message` uses PEP 695 syntax instead of a
  `TypeVar` (UP047), the metrics-server failure branch logs with
  `logger.exception` and lazy `%s` arguments instead of
  `logger.error(..., exc_info=True)` (G201, then TRY401 once the interpolated
  exception object was redundant), the relay's catch-all keeps its
  `# noqa: BLE001`, and the `ImportError` branch of the monitoring import now also
  binds `start_http_server = None` - the snapshot omitted that name, which stayed
  hidden only because `enabled` is false without the package. `grpcio` and
  `prometheus_client` stay optional and are added to **no** requirements file,
  exactly as in the snapshot and for the same reason `psycopg` is absent from
  `requirements-pi.txt`: the code already fails closed without them (`grpc` is
  `None`, so the relay records `flush_skipped` and the RPC constructors raise an
  explicit message; every metric degrades to `NullMetric`). No function exceeds
  complexity 10, so the `test_complexity.py` ratchet is untouched, and no file is
  large enough to need a `LINE_CEILINGS` entry. The snapshot shipped tests for
  only two of the five modules (10 collected), so five new test modules with 58
  test functions (70 collected) cover the threshold boundaries, the payload
  round-trips, the `NullMetric` degradation, the fail-fast RPC constructors with a
  stubbed `grpc`, and the relay's flush semantics: window/interval gating, the
  exact sequence metadata, per-symbol buffers, `flush_skipped`/`flush_failed`/
  `flush_rejected`/`flush_inference_disabled`, and `run()` clearing its up-flag
  even when the listener raises. The two archived infrastructure test modules are
  **not** ported: they assert on `scripts/rollout_hybrid_cluster.sh`,
  `scripts/install_monitoring_host.sh` and `k8s/overlays/market-data-relay/`, and
  none of those paths exists on `main`, where the cluster profile is
  `cluster-starter/` plus `ansible/` over Docker. The snapshot's edge tier
  (`src/hailo/edge_filter_service.py`, `inference.py`, `preprocessing.py`,
  `alert_exporter.py`) is also not ported - the released tree keeps Hailo
  inference behind `src/inference_backend.py` - which means the README's
  `HAILO8_ALERT_FALLBACK_MODE` legacy-JSONL switch has no implementation here and
  the guide says so. `docs/hybrid_cluster.md` carries that README behind a
  provenance header plus the ported-scope table. Nothing in either release profile
  imports any of the five, no service or timer starts them, and the released tree
  configures none of their environment variables, so no deployed behaviour
  changes; the modules travel with both profiles because each stages every
  `src/*.py`, and the decision gate is explicitly **not** wired into the decision
  pyramid - it cannot approve or veto a trade, and the risk guardrails and kill
  switch remain independent of it.
- Ported the Kraken WebSocket v2 tick recorder from the archived Hailo-8/K3s
  snapshot as `src/kraken_websocket_v2.py`, at its original path, with its
  archived test module `tests/test_kraken_websocket_v2.py` (15 test functions,
  24 collected). The tests come over unchanged apart from one autouse fixture
  that re-arms `logging.disable`, because three of them assert on `caplog` and
  `scripts/collect_hailo_training` silences the whole process at import time -
  the same order-dependent flake already fixed in `tests/test_market_analysis.py`. It is assigned layer 1 because it imports nothing
  from `src`, and its guide is `docs/tick_recording.md`, which reproduces the
  snapshot's `docs/tick_recording.md` behind a provenance header. This is the
  first archive port that needs a dependency the released tree did not have:
  `websockets==16.0` is now pinned in `requirements.txt` (where the snapshot
  also pinned it) and installed by the CI test job, and `requirements-pi.txt`
  is deliberately unchanged, so the module cannot be imported on a Pi that
  followed that file. Unlike the two stores it is **not** a byte-identical
  copy: the snapshot predates the released complexity, lint and type gates, so
  its single `_handle_message` - cyclomatic complexity 18 against the repo
  limit of 10 - is split into `_handle_control_message`, `_channel_of`,
  `_record_entries`, `_record_entry`, `_record_ticker` and `_record_trade`, and
  the connection annotation moves from the deprecated
  `websockets.client.WebSocketClientProtocol` to
  `websockets.asyncio.client.ClientConnection`, the class
  `await websockets.connect(...)` actually returns in the pinned release, which
  makes `_subscribe_ticker`/`_subscribe_trade` take the narrowed connection as
  an explicit argument. `ticks_per_sec` is declared `float`, the type it always
  ends up holding. The validation order, the discarded-entry rules, the
  exception types and the emitted ticks are unchanged; three `# noqa`
  suppressions (BLE001 twice, TRY004 once) carry the snapshot's error handling
  verbatim. Maximum function complexity is now 10, so the `test_complexity.py`
  ratchet is untouched, and the module is pinned at 761 lines in
  `LINE_CEILINGS` because it is now the third largest file in `src/`. Nothing
  in either release profile imports the client, no service or timer starts it,
  and the released tree configures none of the `HAILO8_LOCAL_TICK_*` variables,
  so no deployed behaviour changes; the module travels with both profiles
  because each stages every `src/*.py`, and stays inert there.
- Ported both PostgreSQL safety stores from the archived Hailo-8/K3s snapshot:
  `src/trading_safety/store.py` and `src/trading_safety/dry_run_store.py` are now
  the flattened modules `src/trading_safety_store.py` and
  `src/dry_run_safety_store.py`, and both are **byte-identical** to the snapshot
  (verified by md5). The snapshot's package `__init__.py`, which re-exported 13
  names, is dropped rather than kept as a second import path, for the same reason
  the tax shim was: the released tree has no nested `src/` package and
  `tests/test_architecture.py` scans `src/*.py` only. Both modules are assigned
  layer 1 next to the other persistence services (`state_store`,
  `news_item_store`, `execution_owner`); their maximum method complexity is 8, so
  the `test_complexity.py` ratchet is untouched, and neither needs a
  `LINE_CEILINGS` entry. The snapshot's 22 test functions came over with only
  their import path updated (38 collected, 35 without a DSN); the 3 Postgres-backed
  tests keep their `TRADING_SAFETY_TEST_DSN` skip. `dry_run_store.py` shipped with
  **no tests at all**, so 24 new test functions (37 collected) cover its advisory
  lock ownership, compare-and-swap versions, parameter binding, rollback/close
  event sequence and error mapping; the two modules now sit at 92 % and 100 %.
  `docs/trading_safety_store.md` carries the snapshot's README plus a new section
  for the dry-run store, which the snapshot never documented. One CI change was
  required: the test job now installs `psycopg[binary]==3.2.9`, the version
  `requirements.txt` already pins. Both test files import psycopg at module level,
  so without it they error during collection; and even setting that aside the two
  modules would count as 0 % covered, which measured 74.56 % in the no-backend CI
  simulation harness against the 76 floor - a hard CI failure, versus 76.60 % with
  the tests running. `requirements-pi.txt` is deliberately unchanged, so the Pi
  profile still ships no psycopg; the two modules are staged like every other
  `src/*.py` (the Pi archive copies all of `src/`, `docker/hailo-shadow.Dockerfile`
  does `COPY src /app/src`) but are inert there because nothing imports them, and
  importing them on a Pi that followed `requirements-pi.txt` would raise
  `ModuleNotFoundError`. The other archived README claim that the store "uses the
  existing psycopg 3 dependency" is true of `requirements.txt` only, and the new
  guide says so explicitly.
- Ported the German FIFO tax calculator from the archived Hailo-8/K3s snapshot as
  `src/german_tax_calculator.py`, with its two archived test modules
  (`tests/test_german_tax_calculator.py`, 10 tests, and
  `tests/test_tax_calculator_integration.py`, 3 tests). The snapshot kept the
  implementation at `src/utils/german_tax_calculator.py` behind a 16-line
  re-export shim called `src/tax_calculator.py`; the released tree has no
  `src/utils/` package and `tests/test_architecture.py` scans `src/*.py` only, so
  the module is flattened and the shim is dropped rather than keeping two import
  paths in sync. It is assigned layer 0 because it imports nothing from `src`, and
  its maximum method complexity is 8, so the `test_complexity.py` ratchet is
  untouched. Unlike the two earlier ports this one is **not** a byte-identical
  copy: the snapshot predates the released lint and type gates and reports 27 ruff
  findings plus 2 mypy errors under the repo configuration. The FIFO cost basis,
  gain/loss arithmetic, allowance and tax-rate handling and the report text are
  copied verbatim; only the typing changed - PEP 585/604 annotations, the unused
  `Decimal`/`ROUND_HALF_UP`/`math`/`typing` imports removed, an explicit
  `dict[int, list[TaxableEvent]]` annotation for the year grouping, and
  `get_tax_report(year: int | None = None)`. The snapshot's quirk that
  `get_tax_report()` ignores its `year` argument and always renders every year is
  preserved deliberately and documented in the module; the loop variable was
  renamed so it no longer shadows the parameter. Nothing calls the module yet, it
  needs no third-party dependency, and no decision, order or risk path changes -
  `scripts/create_pi_release.sh` stages every `src/*.py`, so it reaches both
  profiles only as an available helper.
- Ported the isolated rules-only paper comparison from the archived
  Hailo-8/K3s snapshot: `scripts/rules_comparison.py`, its guide
  `docs/rules_comparison.md` and its seven archived tests in
  `tests/test_rules_comparison.py`, all at their original paths. The script is a
  `CryptoTradingBot` subclass, so it cannot live in `src/`: the layering guard in
  `tests/test_architecture.py` would have to place a bot subclass in layer 2 next
  to `trading_bot.py`, and the snapshot's path is already the released
  convention for operator entry points. The source is copied verbatim and stays
  ruff- and mypy-clean as-is (`scripts` is in the mypy file set), and the only
  change is a comment above the module docstring - the docstring itself is
  byte-identical because argparse renders it as `--help` text. One archived test
  needed a fixture update: `bot()` builds a `SimpleNamespace` config, and the
  released `classify_entry_market_mode()` reads `config.simulation_regime`, an
  attribute the snapshot's classifier never had. `BotConfig` sets it
  unconditionally, so the fixture now mirrors that. Neither release profile
  stages the script - the Pi archive and the cluster image each copy an explicit
  `scripts/` list - so `docs/rules_comparison.md` was rewritten to mark the
  snapshot's Node 1 container as historical and to say where the script does and
  does not ship. No deployed profile changes.
- Ported the pure-Python bloom filter from the archived Hailo-8/K3s snapshot as
  `src/bloom_filter.py`, together with its 12 archived tests in
  `tests/test_bloom_filter.py`. The class body is copied verbatim from
  `src/utils/bloom_filter.py` at `archive/hailo8-k3s-hybrid-2026-11-08`; only the
  docstring provenance and the test import path changed, because the module is
  flattened into the released `src/` layout instead of keeping the snapshot's
  `src/utils/` subpackage. Flattening matters for the guards:
  `tests/test_architecture.py` scans `src/*.py` only, so a subpackage would have
  escaped the layering, import-cycle and leaf checks entirely. The module is
  assigned layer 0 since it imports nothing from `src`, needs no `LINE_CEILINGS`
  entry at 116 lines, and its maximum method complexity is 4, so the
  `test_complexity.py` ratchet is untouched. Nothing calls it yet: it adds no
  dependency, changes no decision path, and reaches both release profiles only as
  an available helper (`scripts/create_pi_release.sh` stages every `src/*.py`).
  This was the first of the capability candidates listed in
  `docs/CLUSTER_ARCHITECTURE.md`; the evaluation of that snapshot has since been
  closed, see the archive-closure entry above.

### Changed

- Fixed a wall-clock flake in `tests/test_news_veto.py`. The exhausted-budget
  fixture stamped `budget.json` with `date.today()`, while
  `src/news_veto._reserve_daily_call()` compares its day key against
  `datetime.now(UTC).date()`. In the CET single-Pi timezone the local date rolls
  over an hour before the UTC one, so for the first hour after local midnight the
  fixture described a different day, the budget was not seen as exhausted, and
  the test failed. The fixture now stamps the UTC day, so it is independent of
  the host timezone; the same failure reproduces on pristine `main` at that hour
  and is unrelated to the port above. Production code is untouched.
- The stale `feature/hailo8-k3s-hybrid` branch was archived instead of kept
  open. It carried a K3s/Kustomize topology and a nested `src/` package layout
  that `main` replaced with `cluster-starter/`/`ansible/` and the flat module
  layout enforced by `tests/test_architecture.py`, and it could not be merged:
  50 files were rewritten on both sides since the `e85cf31` merge base and a
  trial merge reports 145 conflicted paths.
  The annotated tag `archive/hailo8-k3s-hybrid-2026-11-08` now points at its
  last commit `9303ebb`, so the history stays reachable, and the branch ref was
  removed. `docs/CLUSTER_ARCHITECTURE.md` and `docs/ARCHITECTURE_AUDIT.md`
  record the supersession and the capability candidates worth a selective port.
- Continued the cyclomatic-complexity ratchet on the read-only paper dashboard.
  Both `C901` hotspots in `src/public_paper_dashboard.py` sat at complexity 14:
  `_read_bot_log()` interleaved the iteration-marker fold, the timestamp window
  filter and three marker counters inside one oversized `try`, and
  `load_dashboard_data()` built the journal parse, the 14-day chart, the
  positions, holdings, report, events, portfolio and activity sections in a
  single body. `_read_bot_log()` is now an orchestrator at complexity 5 over
  `_empty_log_counts()` (1), `_advance_bot_log_cycle()` (5) and
  `_count_log_line()` (6); `load_dashboard_data()` is an orchestrator at
  complexity 1 over eight stage helpers - `_parse_journal_rows()` (3),
  `_build_daily_net_pnl_chart()` (2), `_open_positions()` (4),
  `_safe_holdings()` (4), `_read_daily_report()` (4), `_recent_events()` (2),
  `_portfolio_block()` (3) and `_activity_block()` (2). The module maximum is
  now 6, so no replacement exception is needed: the two entries are deleted and
  both `def` lines lose their `# noqa: C901`, taking the ratchet from 33 pinned
  hotspots to 31. Signatures, docstrings and every log and error string are
  unchanged, and the missing-file and error-handler branches now share one
  `_empty_log_counts()` literal instead of duplicating it.
  This split needed a second `LINE_CEILINGS` decision: the module grows from 695
  to 767 lines because the eleven helpers add signature and docstring
  boilerplate only, and the ceiling for `public_paper_dashboard.py` is raised to
  767 with the reason recorded in `tests/test_architecture.py`. As before this
  is deliberate - the cyclomatic bound is the tighter constraint, and the
  alternative would have been to keep two ~130-line functions.
  Equivalence was proven four ways rather than asserted. Each helper body is
  byte-identical to the statement list it replaced (`ast.dump()`, windows found
  dynamically and shown to tile the original bodies: the `_read_bot_log` loop
  splits 2+6 of 8 statements, the dashboard body 19 of 38), each orchestrator
  with its helper calls re-expanded is byte-identical to the original function
  body and signature, and the string-literal and raise-site inventories match
  after the one documented `_empty_log_counts()` de-duplication. The two modules
  were then loaded side by side and driven over 1 154 cases - eleven log variants
  (missing, empty, oversized/unreadable, unordered and unparseable iteration
  markers, old rows, partial marker matches, undecodable bytes) crossed with
  three window starts, plus the full 15 x 8 x 5 x 2 state/journal/report/log
  grid - comparing the returned payload and the complete log record list: zero
  mismatches. The 32 dashboard and transaction test cases that existed before
  the split pass unchanged against both the original module copy and the split
  module, and 21 new tests pin the moved blocks directly, including the actual
  quirks: an unparseable line timestamp is skipped silently, a non-object daily
  report is ignored without a warning, and `today_buys` counts every action in
  today's rows.
- Ratcheted the last `C901` hotspot in the cluster-starter release builder.
  `.github/scripts/cluster_starter_release.py::check_content()` sat at
  complexity 15 because one body decoded the entry, scanned it for key
  material, vault headers and literal credential values, and then ran three
  different placeholder contracts for the three example inventory files. It is
  now an orchestrator at complexity 4 over `_decode_starter_text()` (2),
  `_reject_credential_material()` (5), `_reject_unplaceholdered_vault_keys()`
  (2), `_reject_unplaceholdered_hosts_values()` (3) and
  `_reject_unplaceholdered_group_vars()` (4). The `def` line loses its
  `# noqa: C901` and the ratchet entry is deleted, taking the count from 31
  pinned hotspots to 30; `build()` stays pinned at 12. Signatures, the
  per-file dispatch and all seven `ValueError` messages are unchanged, and the
  module needs no `LINE_CEILINGS` entry because
  `tests/test_architecture.py` only scans `src/`.
  `mypy` does not cover `.github/scripts/`, so equivalence was proven rather
  than inferred: re-inlining each helper call reproduces the original
  statement list exactly (`ast.dump()`, 6 of 6 statements), the raise-site
  inventory is identical, and the only added string literals are the five
  helper docstrings. The two modules were loaded side by side and driven over
  61 020 cases - 34 path names (all `REQUIRED` entries plus `.gitignore`,
  role/playbook/test paths, near-miss names such as
  `inventory/vault.example.yml.bak` and `inventory/production/hosts.yml`)
  crossed with 46 content fixtures (private-key and vault headers, GitHub and
  AWS token shapes, quoted/blank/template/placeholder assignments, and
  placeholder-contract variants for each example file), plus 60 000 random
  byte fuzz inputs - comparing the exception type and message: zero
  mismatches. All 30 release-builder tests pass against both the original
  module copy and the split module, and 16 new tests pin each extracted stage
  directly, including the real quirks: a `REPLACE_WITH_` prefix is required so
  a bare `REPLACE` value is rejected as a literal credential, trailing text
  after a placeholder value is accepted, and a vault-shaped file under a
  different name is only credential-scanned, not placeholder-checked.
- Raised the coverage floor from 75 to 76. The ratchet was set when the
  measured total was 76.0 %; the `tests` job now reports **76.31 %** in both
  matrix jobs on `main` (13 773 statements and 4 306 branch outcomes, with
  3 036 statements and 537 partial branches missed), so the floor moves to the
  last whole point below the observed value and a regression of more than a
  third of a point now fails the build instead of passing. The value lives in
  three places that must not drift: `[tool.coverage.report] fail_under` in
  `pyproject.toml`, `--cov-fail-under` in the CI `tests` step, and
  `MIN_COVERAGE_FLOOR` in `tests/test_ci_quality_gates.py`, which asserts the
  pyproject value equals the CI value and that neither is below the ratcheted
  minimum. Nothing else changed: the measured total, the covered set
  (`--cov=src --cov=scripts --cov-branch`) and the test count are untouched,
  so this tightens the gate without adding tests to inflate the number.

## v1.0.35 - 2026-11-29

### Added

- `src/alert_relay_preflight.py`, a read-only layer-1 module that answers the
  question the alerting path could not answer before: is the relay actually
  wired, and can it deliver? The relay unit ships in the repository and the
  installer enables it, but the release archive deliberately carries no receiver
  credential, so a broken alerting path was discovered only when an alert fired.
  The module reads the root-owned relay env file and the Alertmanager template
  without ever exposing the webhook secret - it reports only whether a URL is
  configured plus its scheme and host - and returns fail-closed findings for a
  missing env file, an unexpected owner or mode, a placeholder or non-HTTPS URL,
  a relay port that the relay unit and the Alertmanager receiver disagree on,
  and a receiver that is not wired to the loopback relay at all. An unreadable
  env file is reported as absent rather than partially trusted.
- An optional delivery probe in the same module: with `--probe` or
  `TRADING_ALERT_RELAY_PREFLIGHT_PROBE=1` it POSTs one synthetic Alertmanager
  payload with a distinctive alert name to the loopback relay and requires a
  2xx, which is the only delivery evidence the repository can produce without a
  real receiver. The probe is opt-in because it is an outbound HTTPS request, and
  the configured secret is never copied into the request body.
- `scripts/check_alert_relay_config.py`, an on-demand CLI that prints the
  findings without secrets and exits `0` (coherent), `1` (configuration
  findings) or `2` (the configuration is coherent but delivery failed).
  `--expect-owner` and `--expect-mode` let an operator state the intended
  ownership instead of the tool guessing, and `--json` plus `--report-file` /
  `--no-report` control the machine-readable output.
- `deploy/alert-relay-preflight.service`/`.timer`, a daily 04:10 read-only check
  under `ProtectSystem=strict` with a single `ReadWritePaths` for its marker. The
  unit declares `SuccessExitStatus=0 1 2` on purpose: a finding is data for the
  marker, not a failed systemd unit, so the alert comes from the metric rather
  than from unit state.
- The check publishes a `src.task_status` marker at
  `results/alert_relay/latest_status.env` and the Pi health unit lists
  `alert_relay_preflight` as its fifth task, so the existing
  `TradingScheduledTaskFailed/MarkerMissing/Stale` rules already cover a check
  that fails or never runs. The new 35th rule
  `TradingAlertRelayPreflightFailed`
  (`trading_task_last_exit_code{task="alert_relay_preflight"} != 0`, `for: 30m`,
  critical) names the broken wiring itself.
- `scripts/install_monitoring_pi.sh` creates the marker directory and runs the
  check once without probing after enabling the relay, printing the findings as
  advisory output; a fresh install therefore reports an unconfigured receiver
  immediately instead of staying silent until the first real alert.
- `tests/test_check_alert_relay_config.py` covers the env-file reader, every
  finding code, the owner/mode comparison against the real account database,
  the Alertmanager receiver scan, the probe transport (204 accepted, 4xx/5xx,
  `URLError`, oversized error bodies), atomic marker round-trips, and the CLI
  exit codes and JSON shape. Ownership expectations are asserted through
  `expected_owner` so the suite is deterministic under both root and
  unprivileged runners.
- `src/fill_reconciliation_history.py`, a layer-1 module that keeps a bounded
  history of fill reconciliation passes. Until now the only artefact a pass left
  behind was `results/fill_reconciliation/latest_status.env` plus its JSON
  report, both overwritten every hour, so an operator could see that a journal
  row did not match the exchange but never when the mismatch first appeared -
  and `TradingFillReconciliationMismatch` only ever described the current state.
  The module appends one summary line per pass to
  `results/fill_reconciliation/pass_history.jsonl`
  (`TRADING_FILL_RECONCILIATION_HISTORY_FILE`, `off` disables it) with the pass
  timestamp, completeness, lookback, row/order counts, per-status counts, the
  quantity and fee mismatch totals and the exchange call/error totals. It never
  stores the per-order findings, so the history stays small and holds no exchange
  detail the journal does not already have, and an unusable timestamp makes the
  record `invalid` rather than a guess.
- Append semantics copied from the verdict history the repository already
  trusts: an exclusive `flock` on the store, a trailing-newline repair so a torn
  last line cannot hide a record, a tail-window duplicate check keyed on
  `record_id` (`pass:<ISO timestamp>`) so the hourly timer and a manual rerun of
  the same pass do not double-count, and `fsync` before the lock is released so a
  power cut on a Pi cannot leave a record that the reader will not see. Appending
  never raises for an `OSError`: a broken history must not stop reconciliation.
- Fail-closed readers for the alerting path: `read_pass_history` (oldest first,
  bounded tail read, junk lines skipped), `latest_pass_record`,
  `is_mismatch_record` (an incomplete pass is a different failure mode and is
  never counted as a mismatch), `mismatch_streak`, `first_mismatch_record`,
  `read_mismatch_records`, `history_stats` and `history_age_seconds`. A missing,
  empty, disabled or corrupt history is reported as "no usable record", which the
  exporter keeps distinguishable from a clean pass.
- The history is the third store of the existing retention policy, so the audit
  question "decide the retention policy for the reconciliation reports" is
  answered: `src/jsonl_retention.py` manages a `fill` store with
  `TRADING_JSONL_RETENTION_FILL_DAYS` (90) and
  `TRADING_JSONL_RETENTION_FILL_RECORDS` (1024, deliberately above the
  1000-record read window the streak is counted from), reuses the same prune
  sequence (inode-preserving rewrite under the writer's lock, rotating
  `<store>.bak-<UTC stamp>`), and `scripts/prune_jsonl_stores.py` gained
  `--fill-store` / `--fill-days` / `--fill-records` plus a third summary row. The
  retention marker gained the twelve `fill_*` keys and the exporter lists the
  store beside the other two.
- Both writers record every pass through one shared call, so the reconciliation
  engine itself is untouched: `src.bot_runtime.run_fill_reconciliation` appends
  after the exchange pass (including an incomplete pass, which is exactly what
  the freshness alert needs) and `scripts/reconcile_fills.py` appends by default,
  with `--history <path>` to redirect and `--no-history` to opt out, and prints
  the outcome as `appended` / `duplicate` / `disabled` / `invalid` / `error`.
  A history failure never changes the CLI exit code or the bot's decision.
- Read-only Prometheus gauges in `scripts/export_operational_health.py`:
  `trading_fill_reconciliation_history_present`,
  `trading_fill_reconciliation_history_never_reconciled`,
  `trading_fill_reconciliation_history_records`,
  `trading_fill_reconciliation_mismatch_streak`,
  `trading_fill_reconciliation_mismatch_age_seconds` and
  `trading_fill_reconciliation_history_age_seconds`. The exporter tails the
  history, so it never takes the store lock, never rewrites it and stays
  compatible with its `ProtectSystem=strict`; without a configured store only
  `history_present 0` and `history_never_reconciled 1` are published.
- Four alert rules in `deploy/trading-alerts.yml` (35 to 39):
  `TradingFillReconciliationMismatchStreak` (critical, 10m) when more than six
  consecutive complete passes found a mismatch, and
  `TradingFillReconciliationMismatchPersisting` (critical, 30m) when the current
  streak has been reported for more than a day - neither is expressible from the
  single-slot marker, which only ever shows the newest pass;
  `TradingFillReconciliationHistoryMissing` (warning, 2h) when a live deployment
  has no usable pass record at all, and
  `TradingFillReconciliationHistoryStale` (warning, 2h) when the newest record is
  older than three hours while reconciliation is expected - the marker can still
  look fresh while every append fails.
- `deploy/fill-reconciliation.service` and `deploy/trading-operational-health.service`
  now set `TRADING_FILL_RECONCILIATION_HISTORY_FILE` to the same path, and
  `deploy/jsonl-retention.service` gained the store directory in its
  `ReadWritePaths`, so the writer, the exporter and the pruner agree on one file
  under the existing hardening.
- `tests/test_fill_reconciliation_history.py` covers timestamp parsing and
  normalisation, the exact record shape for both the report object and its
  serialized dict (including NaN and boolean coercion and base-total rounding),
  append/duplicate/disabled/invalid/error outcomes, torn-line repair, the dedupe
  window, concurrent appends under `flock` from six threads, oldest-first reads
  with junk skipping, the bounded tail window, streaks (an incomplete pass breaks
  a streak), first-mismatch dating, age and stats, and path resolution.

### Changed

- `docs/MONITORING.md` gained an *Alert relay preflight* section, the
  `alert_relay_preflight` task entry and a pointer replacing the previous advice
  to "test delivery with a staging receiver"; `SERVER_README.md` and
  `docs/ARCHITECTURE_AUDIT.md` describe the same capability, keeping observed
  deployment state separate from intended behaviour.
- The Pi release staging list in `.github/workflows/release.yml` now ships the
  new script, module and both units and marks them release-blocking, and
  `.github/scripts/tests/test_pi_package_manifest.py` asserts the two units are
  staged, so the check is present in the published package rather than only in
  the repository. The cluster archive already includes every `src/` module and
  `scripts/` file, so no cluster-side packaging change was needed and cluster
  behaviour is unchanged.
- JSONL retention now covers three stores instead of two, so the prose in
  `docs/CONFIGURATION.md`, `docs/MONITORING.md` and
  `docs/ARCHITECTURE_AUDIT.md` names the fill pass history beside the news store
  and the verdict history, and `deploy/jsonl-retention.service` describes itself
  as pruning local files rather than "two local files". The policy itself is
  unchanged: age horizon plus record floor, `0` disables either, and
  `TRADING_JSONL_RETENTION_ENABLED=0` is still the rollback for all three.
- `tests/conftest.py` points `TRADING_FILL_RECONCILIATION_HISTORY_FILE` at a
  per-test file, so no test can append to a real `results/` store and the CLI,
  runtime and alerting tests can assert on the history without touching the
  repository working tree.
- `docs/ARCHITECTURE_AUDIT.md` section 5 replaces "decide the retention policy
  for the reconciliation reports" with the implemented policy, and section 5,
  section 6 and the monitoring summary row state that the marker and the pass
  history stay host-local; `docs/CLUSTER_ARCHITECTURE.md` names the third store
  in its retention paragraph and records that the history file and its `flock`
  belong to the execution-owner node like the marker does. `docs/MONITORING.md`
  documents the six new gauges, the four new rules and the fill store floors, and
  `docs/CONFIGURATION.md` gained a *Pass history* subsection plus the retention
  and exporter rows. No live host was touched: the running data-collecting
  container keeps its single-slot marker until it is updated.

### Tests

- The CI quality gates are now ratchets instead of conventions. The `tests` job
  runs `pytest` with `--cov-fail-under=75`, so a coverage regression fails the
  build instead of only lowering a number in the log; the value matches
  `[tool.coverage.report] fail_under` in `pyproject.toml`, which keeps a local
  `--cov` run and CI in agreement. The measured total on `main` is 76.0%
  (13688 statements plus 4304 branch outcomes, identical on the py3.12 and
  py3.13 matrix jobs), so the floor sits one point below the observed value to
  absorb rounding noise rather than a real drop.
- `scripts/` joined the blocking mypy target set: `[tool.mypy] files` is now
  `["src", "scripts"]`. The operational entry points in `scripts/` ship in both
  release archives and run on the Pi, so a typing regression there is a
  production regression, and the job already failed the build rather than only
  reporting. `explicit_package_bases = true` is required because `scripts` is a
  namespace package without `__init__.py` while
  `scripts/run_hailo_experiment.py` imports `scripts.prepare_hailo_calibration`;
  without it mypy aborts with "Source file found twice under different module
  names" before checking anything. Bare `mypy` now reports
  `Success: no issues found in 101 source files` (was 80).
- Six `scripts/` modules needed typing fixes to join that set, all of them
  no-ops at runtime: `float(cast(Any, ...))` around values read out of untyped
  JSON/dict payloads in `public_paper_daily_report.py`,
  `recommend_tuning_change.py`, `daily_dryrun_review.py`,
  `compare_simulation_regimes.py` and `run_hailo_experiment.py` (the last one
  for `onnxruntime`'s `ReferenceEvaluator.run`, which may return a dict or a
  list), explicit `is None` chains replacing `None in (...)` in
  `recommend_tuning_change.py` and `public_paper_daily_report.py` - the tuple
  form never narrowed anything, so the previous code could pass `None` into
  arithmetic - and `overrides: dict[str, Any]` in `reconcile_fills.py`.
- `tests/test_ci_quality_gates.py` pins both gates with the standard library
  only, following the `tests/test_complexity.py` precedent, because the CI test
  job installs neither ruff, mypy, PyYAML nor coverage.py. It asserts the CI
  test step still measures `src` and `scripts` with branch coverage and a floor,
  that the floor equals `fail_under` and is not below the ratcheted minimum, that
  `[tool.mypy] files` still contains `src` and `scripts` with
  `explicit_package_bases` enabled, and that the mypy job keeps invoking `mypy`
  without file arguments so the checked set cannot be narrowed back to `src`.

## v1.0.34 - 2026-11-28

### Added

- `src/inference_decision_stats.py`, a layer-1 module that records which tabular
  inference backend served each decision. Until now a `hailo -> cpu ->
  rules_only` fallback was visible only in the bot log, so the audit could not
  tell whether a cluster deployment had quietly stopped using its Hailo device.
  The fallback cascade already tags every prediction with the stage that served
  it, and `analyze_coin` is the single choke point where that tag is observable,
  so the counter is recorded there and covers the cascade, a direct CatBoost
  model and an injected predictor without touching the decision pyramid. A
  candidate rejected by the volume, spread or ATR gate never reaches inference
  and produces no counter, so the mix describes real inference decisions. The
  backend label is normalised to `hailo`, `cpu`, `rules_only` or `other`, and an
  unknown label is reported as `other` rather than guessed.
- A cumulative counter file at `results/inference/backend_stats.json`
  (`TRADING_INFERENCE_STATS_FILE`, `off` disables it), written with the
  standard temp-file + `fsync` + `os.replace` sequence and holding the per
  backend totals, the last backend and the last write time. Writes are throttled
  to one per `TRADING_INFERENCE_STATS_MIN_WRITE_SECONDS` (default 15) so the
  100-second loop cannot hammer the SD card, while a backend change is always
  written immediately - that is the event monitoring cares about. The throttle
  uses the marker's own timestamp, so it also holds across a restart.
- Fail-closed reads: a missing file is an empty start, an unreadable, malformed,
  wrong-version or contradictory counter file is reported as unknown and never
  invents a backend, and a counter write failure is logged once and returns
  without affecting the decision. No module imports `hailo_platform`, `catboost`
  or `sklearn`, and the module keeps the bot's existing dependency direction.
- Read-only Prometheus gauges in `scripts/export_operational_health.py`:
  `trading_inference_decisions_total`, `trading_inference_backend_share`,
  `trading_inference_stats_age_seconds`, `trading_inference_stats_present` and
  `trading_inference_expected_backend_hailo`. The exporter only reads the
  counter file, so it stays compatible with its `ProtectSystem=strict`, and the
  expected backend comes from the deployment env (`TABULAR_MODEL_BACKEND`)
  rather than a guess. `deploy/trading-operational-health.service` points at the
  bot's counter file and `scripts/install_pi.sh` creates and owns
  `results/inference/` alongside the other result directories.
- Three alert rules in `deploy/trading-alerts.yml` (29 to 32):
  `TradingInferenceBackendCountersMissing` (warning, 2h) when a deployment with
  `USE_TABULAR_MODEL=true` publishes no usable counters,
  `TradingInferenceBackendFallback` (warning, 30m) when a deployment configured
  for `TABULAR_MODEL_BACKEND=hailo` served more than half its decisions from CPU
  or rules-only, and `TradingInferenceRulesOnlyDecisions` (critical, 1h) when
  more than 5% of decisions are rules-only on any profile. A CatBoost-only Pi
  publishes `trading_inference_expected_backend_hailo=0`, so the fallback alert
  cannot fire on a profile that never expects Hailo, and a rules-only
  deployment publishes no share gauges at all, so neither alert can fire there.
- Full validation reports in the paired model release manifest. A promoted
  release used to store only the release ID, the shared feature/label contract,
  the training-data hash and artifact checksums, so after promotion an operator
  could not see what the release had actually measured and had to keep the
  trainer workspace alive. `src.model_release.promote_release` now also stores a
  `validation_reports` side for CPU and Hailo - each side's feature contract,
  features, label map, validation metrics, training provenance and walk-forward
  folds as the trainer recorded them, plus the recommended confidence threshold
  when the trainer derived one. Promotion additionally requires both metadata
  files to carry the validation metrics (`rows`, `accuracy`, `macro_f1`,
  `threshold_macro_f1`, `threshold_coverage`) and the training provenance
  (`label_map`, `label_horizon`, `train_rows`, `validation_rows`), so a release
  cannot be activated from a run that never evaluated anything. A malformed
  `walk_forward` report is rejected rather than ignored.
- `src.model_release.validate_release` now inspects a stored release before
  anything reads it: the manifest must be a complete object with every required
  key, its release ID must match its directory, its per-side feature contract,
  label map and training-data checksum must agree with the release contract, the
  artifact set must be exactly the four paired artifacts at their expected paths
  with usable checksums, and a missing release directory is reported by name
  instead of as an unrelated ancestor path. Nothing about a validated release can
  be trusted from the manifest alone, so the artifact hash pass still runs after
  the manifest pass.
- `scripts/manage_model_release.py validate`, a read-only inspection command that
  prints the release contract, both sides' validation metrics and training
  provenance, any recorded walk-forward folds and the artifact checksums, and
  exits non-zero with the reason for an incomplete, contradictory or tampered
  release. It never activates anything and is deliberately never scorecard-gated,
  so an operator can verify a rollback target after a `NO-GO`.
- `src.train_catboost_model` records its walk-forward folds in `walk_forward`
  and their averages in `walk_forward_summary` in the metadata it writes, and
  evaluates walk-forward once instead of twice, so the release manifest and the
  existing `walk_forward_report.csv` come from the same folds.
- `scripts/manage_model_release.py` and `src/model_release.py` are staged in the
  Pi release archive and are release-blocking in `required_files`. `docs/USAGE.md`
  instructs operators to run the release CLI on the Pi, but the staging list
  never copied it, so the documented model-swap path was missing from the
  published package.
- `src/model_release.read_active_release`, a fail-closed read-only view of which
  paired release a host is actually running. Promotion, rollback and `validate`
  all reported the release they acted on, but nothing answered "which model
  served this decision?" afterwards, so a release that was swapped, left dangling
  or edited in place was invisible until a decision looked wrong. The reader
  resolves `TRADING_MODEL_RELEASE_ROOT` (`resolve_release_root`: unset, `off`,
  `none`, `false`, `no` or `disabled` all mean "not configured"), follows only an
  `active` symlink whose target is a release directory directly under `releases/`,
  re-validates the manifest shape and re-hashes every artifact against its
  recorded checksum, and returns the release ID, path, feature contract, feature
  tuple, training-data hash, per-artifact checksums, manifest timestamp,
  verification flag and the first verification problem. It never raises: a
  missing, dangling, absolute or out-of-tree link, an invalid release ID and an
  unreadable or malformed manifest are all reported as "no active release", and
  an unreadable or mismatched artifact is reported as an unverified release with
  a reason. Stdlib only, so the deployment gate can exercise it without any
  machine-learning package installed.
- Startup visibility in `src/bot_bootstrap.log_active_release`, called from
  `load_tabular_predictor` before the first prediction when
  `USE_TABULAR_MODEL=true`. It logs the active release ID, contract, feature
  count, training-data hash and verification result; logs an error naming the
  problem when the stored artifacts no longer match their manifest; warns when
  the root has no usable release; and warns when `TABULAR_MODEL_PATH` resolves
  outside the active release, which is the case where the manifest does not
  describe the model actually being loaded. A deployment without
  `TRADING_MODEL_RELEASE_ROOT` logs nothing at all, keeping the single-Pi profile
  that points at a plain model directory quiet.
- Read-only model release gauges in `scripts/export_operational_health.py`:
  `trading_model_release_enabled`, and only when a root is configured
  `trading_model_release_present`, then `trading_model_release_artifacts_ok`,
  `trading_model_release_features` and `trading_model_release_age_seconds`. The
  exporter reads the release tree and never writes to it, so it keeps its
  `ProtectSystem=strict`. The root is opt-in through `/etc/trading-health.env`
  (`deploy/trading-health.env.example`) rather than defaulted, because a host
  that never promotes paired releases must not page on a missing release.
- Two alert rules in `deploy/trading-alerts.yml` (32 to 34):
  `TradingModelReleaseMissing` (critical, 30m) when a host configures a release
  root that has no usable `active` release, and `TradingModelReleaseArtifactMismatch`
  (critical, 10m) when the live release's artifacts no longer match their
  manifest checksums - the state where the bot is trading on a model that the
  validated package no longer describes. Both are label-free, and an unset root
  publishes `trading_model_release_enabled 0` and no other release gauge, so
  neither rule can fire on a profile that does not use paired releases.

### Tests

- `tests/test_inference_decision_stats.py` covers path and interval resolution,
  backend normalisation, the fail-closed read matrix, the atomic write with no
  temp-file leftovers, accumulation and restart continuity, the throttle window,
  the immediate write on a backend change, the disabled no-op, a single log line
  for a permanently unwritable path, and the `analyze_coin` hook: a CPU
  prediction, a rules-only fallback, an untagged predictor falling back to the
  configured backend, and no counter at all for an ATR-gated candidate.
  `tests/test_alert_rules.py` asserts the exact gauge set for a Hailo mix, a
  CatBoost profile, a rules-only share, a disabled tabular profile, a corrupt
  counter file and a deployment with no counter file. The CI inference-matrix
  job runs the counter tests on the no-package single-Pi profile.
- `tests/test_model_release.py` covers the manifest report round trip, promotion
  that is refused for missing validation metrics or missing training provenance
  on either side, a malformed walk-forward report, and the validation matrix for
  a stored manifest: missing reports, no evidence at all, a side that disagrees
  with the release contract on training hash, label map or feature list, a
  release ID that does not match its directory, and an incomplete, swapped or
  tampered artifact set. `tests/test_manage_model_release_gate.py` adds the
  `validate` CLI: the report it prints, that it is never gated and never moves
  the active release, and that a tampered or missing release is reported with
  exit code 1 while the active release stays put.
- `tests/test_train_catboost_model.py` asserts a walk-forward fold is converted
  to JSON-safe scalars, so the metadata a trainer writes is the same evidence the
  release manifest stores.
- `.github/scripts/tests/test_model_release_cli.py` drives the real release CLI
  end to end in the release tooling job - promote, inspect the staged release
  layout, validate, promote a second candidate, validate the first again, then
  roll back - and asserts the `NO-GO` refusal, a tampered artifact, a missing
  release, that the library entry points behave like the CLI, that the CLI is
  staged in the Pi package, and that no numpy/pandas/catboost/sklearn/torch
  import appears on the release path. The job installs no third-party packages,
  so this is also the guard that keeps the release CLI usable on a bare
  controller.
- Release visibility is covered at every layer that reads it.
  `tests/test_model_release.py` adds the reader matrix: the environment values
  that mean "not configured", a root that is unset or has no `active` link, a
  dangling, absolute, directory or out-of-tree link, a malformed manifest (not
  JSON, missing key, release ID that disagrees with its directory), a promoted
  release followed correctly after a rollback, and a swapped or deleted artifact
  reported as an unverified release with the failing artifact named.
  `tests/test_bot_bootstrap.py` asserts the startup log for each state - silent
  without a root, the warning with no usable release, the verified release line,
  the verification error, the "outside the active model release" warning, and
  that `load_tabular_predictor` reports the release before loading the model.
  `tests/test_operational_health.py` asserts the exported gauge set for an unset
  root, a promoted release, a root without an `active` link, a tampered artifact
  and a missing artifact, plus the same through `main()` from the environment.
  `tests/test_alert_rules.py` now renders against a release promoted by the real
  `promote_release`, so both new rules are checked against metrics the exporter
  actually emits, and asserts the unset root cannot match either alert.
  `tests/conftest.py` clears `TRADING_MODEL_RELEASE_ROOT` for every test so a
  developer or CI environment that has one set cannot change what unrelated tests
  observe. `.github/scripts/tests/test_model_release_cli.py` covers the reader
  against a CLI-promoted release, including the tampered case the alert pages on.
- `tests/test_model_release.py` pins the manifest shape checks that previously
  only had incidental coverage, so splitting `_validate_manifest_shape()` cannot
  silently drop a defect: a manifest that is not an object at all, the exact list
  of missing keys, each unusable release ID (empty, spaced, leading dash, or a
  valid ID that names a different directory), each broken contract field, each
  malformed per-side report (report not an object, no validation block, missing
  provenance, side features or label map that disagree with the release), the
  metric list a side report must carry, an artifact set with an unexpected
  member and one that is both missing and unexpected at once, and an artifact
  entry that is not an object or has no path. Three deliberately multi-defect
  manifests assert that the earliest defect is the one reported, and four more
  drive the same defects through `read_active_release()` to prove the runtime
  path still fails closed for each of them.
- `tests/test_risk_state.py` pins the risk-state reader guardrail by guardrail,
  so splitting `parse_risk_state()` cannot silently drop a defect: documents that
  are not objects at all, every unsupported schema version (including the string
  `"1"`, which is rejected because the version is compared numerically), the
  lenient forms a daily anchor value accepts (numeric strings, `"1e5"`, booleans,
  `-0.0`) against the forms it refuses (negatives, `nan`, `inf`, text), a loss
  streak that must be a whole number rather than `1.0` or `True`, the four
  timestamp spellings a BUY pause accepts against the nine it refuses, the plain
  `YYYY-MM-DD` shape an anchor date needs, an absent BUY budget or cooldown map
  treated as empty while `True` or a string is a type error, each unusable entry
  inside an otherwise valid list or map, coin normalisation, and unknown fields
  being ignored. A multi-defect document asserts that the earliest defect in
  on-disk order is the one reported, and seven broken JSON files are driven
  through `read_risk_state()` to prove the runtime path still fails closed with
  `unreadable` set for each of them.
- `tests/test_coin_analysis.py` pins the analysis stages that `analyze_coin()`
  runs, so splitting that function cannot silently drop a gate: the exact
  indicator set the module computes for a rising history (RSI, both SMAs, EMA 20
  and the one and three period returns), the fallbacks a short history produces
  (RSI stays `nan` and scores zero when the history has no drift, a two row
  history still yields a one period return while the three period return is
  zero), the ATR gate on a non-positive price (the ATR itself is still computed
  while the ATR ratio becomes unknown, which is what keeps an instrument without
  a usable price out of inference), and the ATR ratio against the current price
  rather than the last candle. The tabular signal path is pinned on both sides
  of the veto: a confident model that predicts selling vetoes a rule BUY and
  reports the backend and the sell probability, a confident model whose sell
  probability stays below the veto threshold must preserve that rule BUY, and
  the gated log line reports the rule side and the model side together. The
  score remapping is pinned for every direction (a model BUY lifts a rule HOLD
  to the BUY floor and boosts an existing BUY by its confidence, the boost is
  capped, a model SELL turns a rule HOLD into the WEAK SELL floor and deepens an
  existing sell, and that deepening is floored), plus that the backend label of
  every tabular decision reaches the inference audit even when the rule verdict
  is what survives.
- `tests/test_entry_filters.py` pins the down-trend reversal gate stage by
  stage, so splitting `passes_downtrend_reversal_filter()` cannot silently drop
  a screen: the coin allow-list runs before the disabled switch and is skipped
  entirely for a candidate with no coin name, while a missing name still reaches
  the message as `NONE` because the name is upper-cased first, and the allow-list
  is case-sensitive against the configured set after that upper-case. The RSI
  screen is pinned exactly at its ceiling and for a non-numeric reading, which is
  not screened as missing but escapes as a `TypeError` because the missing-value
  test itself rejects strings. The probability screen is pinned at its exact
  boundaries, for a missing BUY or SELL probability, for `NaN` - which is not
  screened at all, since that block has no `NaN` guard and every comparison
  against it is false, so the candidate keeps walking to the next gate - and for
  an unparseable reading, which surfaces as a `ValueError` from the conversion.
  The momentum screen is pinned at both minimums, for the fact that the one
  period return is checked before the three period return, and for the
  four-decimal formatting a threshold that needs it produces in the reason. The
  MACD screen is pinned at its minimum and as the last gate checked, so a
  candidate that fails both MACD and momentum reports the momentum reason. The
  recommendation comparison is pinned as an exact string, so a non-string or a
  differently cased recommendation is treated as "not a down-trend candidate".
- `tests/test_execution_service.py` pins the fill-confirmation state machine
  stage by stage, so splitting `confirm_order_fill_record()` cannot silently
  reorder the exchange calls: a terminal response is accounted from its own
  fill details before anything is refreshed, and that holds for every status in
  `TERMINAL_ORDER_STATUSES` and for a mixed-case spelling of one. A terminal
  response without usable details is only recoverable through its order ID, so
  `None`, `""` and `0` all raise instead of being treated as an ID, and a
  pending response without an ID or without an exchange raises the same "no
  usable order ID" message. The cancel step is pinned as skipped for a terminal
  status, as silent for `OrderNotFound` and `InvalidOrder`, and as a stored
  cause for a network or exchange error, which is what makes a later
  non-terminal refresh report the failed cancel as `__cause__`; an unexpected
  error from `cancel_order` is deliberately not wrapped. The refresh step is
  pinned for its own message on a fetch failure, for rejecting a non-object
  response, and for the exact non-terminal text - which renders a missing
  status as `(none)`, because `str(None)` is a truthy string and never reaches
  the `unknown` fallback. The fill step is pinned for preferring the refreshed
  order, for falling back to the original response only while the refreshed one
  is unusable, and for raising when both are unusable, and the unreachable
  variant is pinned too: a terminal response that is already usable returns
  before the refresh, so re-reading a broken terminal response cannot recover
  it. `order_fill_details()` is pinned as permissive for a refresh that omits
  fill fields, since the requested amount and the fallback price fill the gap,
  which is why an unusable refresh fixture has to state `filled: 0.0`.
- `tests/test_go_no_go_scorecard.py` pins the scorecard verdict pipeline stage by
  stage, so splitting `_evaluate_verdict()` cannot silently reorder a gate or
  move a boundary. The hard stage is pinned for collecting all four reasons in
  evaluation order instead of returning at the first one, for the trade floor
  `max(1, int(min_closed_trades * 0.5))` - which truncates, so 101 required
  trades means 50, and the `max(1, ...)` means 0 and 1 required trades both
  demand at least one - and for the exact rendered text, which quotes the
  recomputed floor rather than the configured minimum. The boundary directions
  are pinned on both stages: `realized_pnl <= 0` makes exactly zero a hard fail,
  `profit_factor < 1.0` accepts exactly 1.0, the hard drawdown limit is
  `> max_allowed_drawdown_pct * 1.5` so 15.0 is accepted at a 10% limit while
  15.01 is not, and a zero allowed drawdown makes any positive drawdown a hard
  fail. Every soft comparison is strict, so a metric that meets its threshold
  exactly is not a soft fail - pinned for all five baseline gates, including the
  four-decimal and six-decimal formatting the reason strings produce. The recent
  window is pinned for `recent_closed_trades > 0` short-circuiting both of its
  gates at once, so an empty window reports nothing, and a single trade enables
  both. The source-delta stage is pinned for requiring the sample minimum on both
  sources, for comparing the delta with `<` so a delta equal to the minimum is
  accepted, and for `min_source_trades_for_delta = 0` keeping the gate active for
  two empty sources because the sample check is `>=`. The sentinel minimums are
  pinned as disabling their gate, and the composition is pinned as ordered: a
  hard fail short-circuits every soft gate and returns all four reasons, the
  eight soft reasons come back in baseline, recent-window, source-delta order,
  the optional arguments default to disabled gates, and the GO reason is the one
  fixed sentence the status job prints.
- `tests/test_portfolio_bootstrap.py` pins the live balance refresh stage by
  stage, so splitting `refresh_live_portfolio_balance()` cannot silently reorder
  the reconciliation: the open-order check runs before `fetch_balance`, which is
  what keeps a pending order from being hidden behind a fresh balance read. An
  exchange client without `fetch_open_orders` raises `RuntimeError` with no
  chained cause - the fail-closed contract of this bootstrap is `RuntimeError`
  for every unusable reconciliation input, not `TypeError` - while a ccxt error
  from the same call keeps its cause. The order-list check is pinned for
  accepting only an empty list, so `[{...}]`, a dict and a string all refuse.
  The balance stage is pinned for the `(cash, holdings)` pair it returns, for a
  payload with no `free` key reading as empty, for a non-dict `free` map raising
  `TypeError`, for a payload without `.get` raising `AttributeError`, and for
  every non-finite or negative base balance raising `ValueError` - all
  unwrapped, because the `RuntimeError` wrapping happens only in the
  orchestrator. It also pins the actual, slightly surprising behaviour that a
  negative crypto amount never reaches that check, because
  `extract_cash_and_holdings()` drops amounts `<= 0` first. The reconciliation
  stage is pinned for being skipped entirely outside the first run, for
  accepting a persisted snapshot that matches within tolerance, for refusing a
  mismatch, and for refusing untracked crypto balances only when no snapshot
  exists. The commit stage is pinned for writing cash, holdings and
  `last_update`, for persisting only under `strict_persistence`, and for the
  exact log line.
- `tests/test_recommend_tuning_change.py` pins the weekly recommender stage by
  stage, so splitting `recommend()` cannot silently reorder a gate. The
  acceptance stage is pinned for counting a successful cycle only in `phase_1`,
  for seeding `last_stable_params` from the previous baseline rather than
  replacing it, and for the `None` result when there is no baseline - which is
  not a failure and therefore must not count. The gate stage is pinned for all
  three blocking reasons with their exact rendered text, including the
  four-decimal drawdown rendering, for returning the same `state_updates` object
  it was handed instead of a copy, for letting a healthy status through, and for
  the verdict compare being case-sensitive: a lowercase `go` blocks, because the
  caller normalises the verdict before the gate and not inside it. The mode
  stage is pinned for both directions, for a missing drawdown reading as healthy
  rather than blocking, and for the mixed-metrics `None` at a profit factor
  below 1.2, at a drawdown above 70% of the hard limit, and at a profit factor
  of exactly 1.0. The proposal stage is pinned for the exact
  `last_recommendation` record it writes, that the record appears only when a
  change is actually proposed, and for the no-adjustable-parameter fallback. The
  orchestrator is pinned for running the four stages in that order and for
  returning a gate block without ever reaching the mode decision.
- `tests/test_execution_service.py` pins the live execution stage by stage, so
  splitting `execute_real_trade()` cannot silently reorder a guardrail. The
  trading-allowed stage is pinned for refusing a latched kill switch and a
  missing exchange with their exact log lines, and for accepting a live
  exchange. The market/size stage is pinned for handing the market object back
  even when it rejects the trade, because the cost estimate needs it later, for
  accepting an exchange that publishes no minimum, and for accepting an order at
  exactly the published minimum. The open-order stage is pinned for failing
  closed on all four unreadable or occupied states - a missing
  `fetch_open_orders`, a ccxt error, a non-list payload and a real pending
  order - and for taking the execution lease only after the list is clear. The
  action stage is pinned for the previous behaviour of an unknown `action`:
  neither side runs, no order is submitted, and the caller still refreshes the
  balance. It is also pinned for stopping when the buy side cannot confirm a
  fill, and for the sell side closing the position and registering the sell
  timestamp. The exchange stub gains `open_error` and `open_notlist` so those
  paths are reachable without a real ccxt client.

### Changed

- The Ruff cyclomatic-complexity gate (`C901`) is ratcheted from 25 to 10, so
  new code cannot add a function above that threshold. The 42 functions that
  were already above it keep working unchanged: each carries an explicit
  `# noqa: C901` on its `def` line, and `tests/test_complexity.py` pins every
  one of them by qualified name together with its current score. The ratchet
  then closes in both directions. A new hotspot fails Ruff and that test, a
  pinned hotspot that gains branches fails the pinned ceiling, and a hotspot
  that is split below the limit is forced out of the list: Ruff's unused-`noqa`
  check (RUF100) rejects a suppression that no longer suppresses anything, and
  the test rejects the leftover exception entry. The exception list can
  therefore only ever shrink.
- The test re-implements the complexity count with `ast` only, because the
  quality job installs nothing but Ruff and the test job has no Ruff, so neither
  side can ask the other for the number. Its counting rules were validated to
  match Ruff 0.17 exactly on all 907 functions in the repository, including the
  two that are easy to get wrong: a nested `def` adds one to its enclosing
  function and a `try` with an `else` clause adds one, while boolean operators,
  conditional expressions, comprehensions and `lambda` add nothing. The
  threshold itself is cross-checked against `pyproject.toml`, so the gate and
  the ratchet cannot drift apart.
- The 42 `# noqa: C901` markers are comment-only edits and were verified as
  such: the `ast.dump()` of every touched file is byte-identical to the same
  file at `main`, and each diff hunk is exactly one `def` line plus the marker.
  The stale comment in `pyproject.toml` that described the old threshold as a
  permanent setting is replaced with the ratchet contract above.
- The first hotspot comes out of that list. `_validate_manifest_shape()` in
  `src/model_release.py` was the largest function in the repository at
  complexity 25: one body that checked the manifest type, the required keys, the
  release ID, the release-wide contract, both validation sides and all four
  artifacts. It is now an orchestrator at complexity 4 over six helpers -
  `_validate_manifest_release_id()`, `_validate_manifest_contract()`,
  `_validate_side_validation_report()`, `_artifact_set_details()`,
  `_validate_manifest_artifact()` and `_validate_manifest_artifacts()` - each at
  or below the limit, so the largest function in `src/model_release.py` is now
  10. The call order is unchanged, which matters because the first defect is
  what an operator sees while fixing a manifest top-down, and every message
  string is unchanged, because the release CLI and the tests quote them. The
  exception entry is deleted from `tests/test_complexity.py` and the `def` line
  loses its `# noqa: C901`, which is the ratchet working as designed: RUF100
  rejects the leftover marker and the test rejects the stale entry. The
  `pyproject.toml` comment no longer names a hotspot count, since that number is
  now expected to move.
  Equivalence was proven rather than asserted: the pre-split and post-split
  modules were loaded side by side and fed the same 217 malformed manifests
  (every required key missing alone and in every pair, invalid release IDs,
  contract fields, per-side report shapes and metrics, artifact entries, and
  combinations with several defects at once) against three release directory
  names - 651 comparisons, identical exception type and message in every case,
  plus an AST inventory showing the same 20 message templates on both sides.
- The second hotspot comes out of that list, and it is the guardrail that decides
  whether the bot may trade at all. `parse_risk_state()` in `src/risk_state.py`
  sat at complexity 16: one body that validated the document type, the schema
  version, the daily anchor value, the loss streak, the BUY pause, the anchor
  date, the BUY budget and the re-entry cooldown map. It is now an orchestrator
  at complexity 3 over six readers - `_parse_anchor_value()`, `_parse_loss_streak()`,
  `_parse_buy_pause()`, `_parse_anchor_date()`, `_parse_buy_budget()` and
  `_parse_reentry_cooldown()` - each at complexity 2 to 4, so the largest function
  in the module is now 5. Each reader keeps the statement shape of the block it
  replaced, the calls stay in the order the on-disk document lists its fields, and
  every message string is unchanged, because an operator reads them while
  hand-repairing `data/risk_state.json` on a Pi. The exception entry is deleted
  and the `def` line loses its `# noqa: C901`, taking the ratchet from 41 pinned
  hotspots to 40.
  Equivalence was proven three ways rather than asserted. The pre-split and
  post-split modules were loaded side by side and fed the same 126 payloads
  (valid documents, each field broken alone, several broken at once, and the
  counter-intuitive lenient cases) compared as both the raised exception and the
  full `RiskState` repr - zero mismatches - and an AST inventory showed the same
  12 message templates on both sides. Because the split stays inside one module,
  a third and stronger check was possible: each helper body is byte-identical to
  the statement list it replaced (`ast.dump()`), the three-statement header is
  identical, and the `return RiskState(...)` is identical once the two local
  variables are renamed. The new tests were then run against the original module
  and passed unchanged, which shows they pin behaviour rather than structure.
- The third hotspot comes out of that list, and it is the function every
  candidate passes through. `analyze_coin()` in `src/coin_analysis.py` sat at
  complexity 17: one body that computed the indicators, applied the ATR gate,
  asked the tabular model for a verdict, used that verdict to veto a rule BUY,
  and then remapped the rule score. It is now an orchestrator at complexity 6
  over five helpers - `_compute_indicators()`, `_atr_gate()`,
  `_tabular_sell_veto()`, `_tabular_entry_gate()` and
  `_apply_tabular_decision()` - each at complexity 1 to 8, so the largest
  function in the module is now 10, which is the gate itself. The order of the
  stages is what keeps the decision pyramid honest: the inexpensive technical
  gate still runs before any inference is attempted, a candidate the ATR gate
  rejects never reaches a model, and a model verdict still cannot bypass a
  technical gate. Every log message and every returned field is unchanged,
  because the journal, the scorecard and the tests quote them. The exception
  entry is deleted and the `def` line loses its `# noqa: C901`, taking the
  ratchet from 40 pinned hotspots to 39.
  Equivalence was proven four ways rather than asserted. The pre-split and
  post-split modules were loaded side by side and fed the same 42 000 decision
  contexts (rising, falling, flat and noisy histories, rule BUY/SELL/HOLD,
  models that are absent, unconfident, confident-buy or confident-sell, with the
  sell probability swept across the veto threshold, the entry gate enabled and
  disabled, sell blocking enabled and disabled, and the ATR gate rejecting
  candidates before inference), compared on the returned recommendation, score,
  signal source, confidence and reason, on the raised exception, on the full log
  record sequence and on the backend labels offered to the inference audit -
  zero mismatches. An AST inventory showed the same 10 log message templates on
  both sides. Because the split stays inside one module, two stronger checks were
  possible: each helper body is byte-identical to the statement list it replaced
  (`ast.dump()`), and the orchestrator with its five calls replaced by those
  statement lists is byte-identical to the original function body. The new tests
  were then run against the original module and passed unchanged, which shows
  they pin behaviour rather than structure.
- The fourth hotspot comes out of that list, and it is the entry filter that
  decides whether a falling market may be bought at all.
  `passes_downtrend_reversal_filter()` in `src/entry_filters.py` sat at
  complexity 16: one body that checked the recommendation, the coin allow-list
  and the master switch, the RSI ceiling, both tabular probabilities and their
  edge, the one and three period returns and the MACD histogram, building a
  distinct reason string for each rejection. It is now an orchestrator at
  complexity 7 over five stage helpers - `_reversal_coin_gate()`,
  `_reversal_rsi_gate()`, `_reversal_proba_gate()`, `_reversal_momentum_gate()`
  and `_reversal_macd_gate()` - each at complexity 3 to 5, so the largest
  function in the module is now 7. Each helper returns the same
  `(passed, reason)` pair the original body produced inline, the stages stay in
  the original order - which is what keeps the inexpensive coin and RSI checks
  ahead of the model-dependent probability checks - and every reason string is
  unchanged, because the journal and the tests quote them. The exception entry
  is deleted and the `def` line loses its `# noqa: C901`, taking the ratchet
  from 39 pinned hotspots to 38.
  Equivalence was proven four ways rather than asserted. The pre-split and
  post-split modules were loaded side by side and fed the same 306 720 filter
  calls (recommendation variants, coin allow-list enabled, empty and populated,
  the master switch on and off, RSI missing, `NaN`, at and above the ceiling,
  probabilities missing, `NaN`, at and past their limits with the edge swept,
  returns missing, at and below their minimums, MACD missing, at and below its
  minimum) compared on the returned `(passed, reason)` pair and on the raised
  exception - zero mismatches over 34 distinct outcomes. An AST inventory showed
  the same reason templates on both sides. Because the split stays inside one
  module, two stronger checks were possible: each helper body is byte-identical
  to the statement list it replaced (`ast.dump()`, with the moved windows found
  dynamically rather than assumed), and the orchestrator with its five calls
  replaced by those statement lists is byte-identical to the original function
  body, docstring included. The new tests were then run against the original
  module and passed unchanged, which shows they pin behaviour rather than
  structure.
- The fifth hotspot comes out of that list, and it is the path that decides
  whether an exchange order response may be booked as a fill at all.
  `confirm_order_fill_record()` in `src/execution_service.py` sat at complexity
  16: one body that classified the response status, tried to account a terminal
  response, cancelled a pending one, refreshed it until terminal and only then
  read the confirmed fill, with a fallback to the original response. It is now
  an orchestrator at complexity 3 over four stage helpers -
  `_account_terminal_response()` (5), `_cancel_pending_order()` (4),
  `_refresh_until_terminal()` (5) and `_confirmed_fill_with_fallback()` (4) -
  so the largest function in the module is now `_open_candidate_positions()` at
  9. The stage order is unchanged, which is what keeps the free re-read of an
  already terminal response ahead of a cancel, and every exception message and
  `__cause__` chain is unchanged, because the bot log and the tests quote them.
  The exception entry is deleted and the `def` line never needed a `# noqa`,
  taking the ratchet from 38 pinned hotspots to 37. Because the four helpers
  only add signature and docstring boilerplate, the module grows from 751 to
  802 lines, so `LINE_CEILINGS["execution_service.py"]` is raised to 802 as an
  explicit decision recorded in `tests/test_architecture.py`: the cyclomatic
  ratchet, not the line budget, is the meaningful bound for this file.
  Equivalence was proven four ways rather than asserted. The pre-split and
  post-split modules were loaded side by side and fed the same 121 854
  confirmation calls (every status in `TERMINAL_ORDER_STATUSES` plus `open`,
  `closed` variants, mixed case and a missing status, fill details valid,
  missing, `NaN` and non-numeric, order ID present, `None`, `""` and `0`,
  exchange absent, cancel raising nothing, `OrderNotFound`, `InvalidOrder`,
  `NetworkError`, `ExchangeError` or `RuntimeError`, refresh returning a
  terminal order, a non-terminal order, `None`, a non-object, or raising a
  network or exchange error, cross-producted across the cancel outcomes)
  compared on the returned `(filled, average, cost, order)` tuple, on which
  order payload was accounted, on the exchange call sequence and on the raised
  exception and its full `__cause__` chain - zero mismatches over 12 distinct
  outcomes. An AST inventory showed the same seven raise-site message templates
  on both sides. Because the split stays inside one module, two stronger checks
  were possible: each helper body is byte-identical to the statement list it
  replaced (`ast.dump()`, with the four moved windows found dynamically and
  shown to tile the original twelve-statement body exactly), and the
  orchestrator with its four calls replaced by those statement lists is
  byte-identical to the original function body, docstring included. The new
  tests were then run against the original module and passed unchanged, which
  shows they pin behaviour rather than structure.
- The sixth hotspot comes out of that list, and it is the verdict the scorecard
  publishes to the status job, the alert rule and the operator. The metrics
  themselves were already a separate function, so what remained was the decision
  rule: `_evaluate_verdict()` in `src/go_no_go_scorecard.py` sat at complexity
  16, one body that collected four hard no-go conditions, returned early, then
  collected five baseline soft fails, two recent-window soft fails and one
  CatBoost-versus-rules soft fail before choosing `NO_GO`, `HOLD` or `GO`. It is
  now an orchestrator at complexity 3 over four stage helpers -
  `_hard_fail_reasons()` (5), `_baseline_soft_fail_reasons()` (6),
  `_recent_window_soft_fail_reasons()` (3) and `_source_delta_soft_fail_reasons()`
  (3) - so the largest function in the module is now 6. Each helper returns the
  reason list the original body appended to, the stages stay in the original
  order, which is what keeps the hard conditions ahead of the soft ones, and
  every reason string is unchanged, because the scorecard output and the tests
  quote them. The signature is untouched - 22 arguments, 11 of them defaulted -
  because `evaluate_scorecard()` calls it with keywords. The exception entry is
  deleted and the `def` line loses its `# noqa: C901`, taking the ratchet from
  37 pinned hotspots to 36. Because the four helpers only add signature,
  docstring and accumulator boilerplate, the module grows from 416 to 510 lines;
  `go_no_go_scorecard.py` has no `LINE_CEILINGS` entry, so no ceiling decision
  was needed this time.
  Equivalence was proven four ways rather than asserted. The pre-split and
  post-split functions were fed the same 4 882 800 verdict calls (an exhaustive
  grid over the eleven required metrics at their boundary values - trade counts
  at, below and just above the truncating floor, realised PnL at zero and either
  sign, profit factor at 1.0, drawdown at the 1.5x band and at a zero limit,
  every soft threshold met exactly and missed by one step, both recent-window
  gates enabled and disabled, the source sample counts below, at and above their
  minimum, the delta below, at and above its minimum, and both `-1e18` sentinel
  minimums - plus 120 000 randomised cases) compared on the returned
  `(verdict, reasons)` pair, and on the reason ordering - zero mismatches over
  three distinct verdicts, with the eight-reason worst case returned in the same
  order on both sides. An AST inventory showed the same 48 reason templates on
  both sides. Because the split stays inside one module, two stronger checks were
  possible: each helper body is byte-identical to the statement list it replaced
  (`ast.dump()`, with the four moved windows found dynamically and shown to tile
  the original eighteen-statement body exactly, the only additions being the
  repeated `soft_fails` accumulator declarations), and the orchestrator with its
  four calls replaced by those statement lists is byte-identical to the original
  function body. The tests that existed before the split were then run against
  the original module and passed unchanged, which shows they pin behaviour rather
  than structure.
- The seventh hotspot comes out of that list, and it is the startup path that
  decides whether a live bot may trade against the balances it thinks it has.
  `refresh_live_portfolio_balance()` in `src/portfolio_bootstrap.py` sat at
  complexity 16: one body that restored persisted state, refused an unusable
  restore, checked the exchange for pending orders, read the free balances,
  validated them, reconciled them against the restored snapshot and only then
  committed them. It is now an orchestrator at complexity 6 over four stage
  helpers - `_require_no_open_orders()` (4), `_fetch_live_balances()` (3),
  `_require_reconciled_live_state()` (5) and `_apply_live_balances()` (2) - so
  the largest function in the module is now `initialize_simulation_portfolio_from_kraken()`
  at 10. The stage order is unchanged, which is what keeps the pending-order
  check ahead of the balance read and every validation ahead of the commit, and
  every message, exception type and `__cause__` chain is unchanged, because the
  bot log and the tests quote them. The signature is untouched, since
  `update_portfolio_balance()` and `src/trading_bot.py` call it with the same
  keyword-only `log`. The exception entry is deleted and the `def` line loses
  its `# noqa: C901`, taking the ratchet from 36 pinned hotspots to 35. Because
  the four helpers only add signature and docstring boilerplate, the module
  grows from 293 to 336 lines; `portfolio_bootstrap.py` has no `LINE_CEILINGS`
  entry, so no ceiling decision was needed.
  One suppression is new: the moved `if not callable(fetch_open_orders): raise
  RuntimeError(...)` guard now sits at function top level instead of nested
  inside `if initial_reconciliation:`, and Ruff's TRY004 only fires on the
  un-nested form - verified by compiling both shapes. It carries the repo's
  existing `# noqa: TRY004` convention with a comment naming why
  `RuntimeError` is deliberate here.
  Equivalence was proven four ways rather than asserted. The pre-split and
  post-split modules were loaded side by side and fed the same 280 000 refresh
  calls (an exhaustive grid over the state file present or absent, `last_update`
  seeded or not, `load_state()` succeeding or failing, the order list empty,
  populated, a non-list, a ccxt error or a `ValueError`, `fetch_open_orders`
  present or absent, ten balance payload shapes including `None`, a missing
  `free` key, a non-dict `free` map and every exchange error class, strict
  persistence on and off, base balances finite, negative, `NaN` or `inf`, and
  holdings empty, tracked, untracked, negative or `NaN` - plus 40 000 randomised
  cases) compared on the return value, the resulting cash, holdings,
  `last_update` and initial value, the number of `save_state()` calls, the exact
  exchange call sequence, the raised exception with its full `__cause__` chain
  and the emitted log records - zero mismatches over three distinct outcome
  classes. An AST inventory showed the same 15 raise sites and 20 message
  templates and f-strings on both sides. Because the split stays inside one
  module, two stronger checks were possible: each helper body is byte-identical
  to the statement list it replaced (`ast.dump()`, with the four moved windows
  found dynamically and shown to tile the original twelve-statement `try` body
  exactly), and the orchestrator with its four calls replaced by those statement
  lists is byte-identical to the original function body, docstring and
  signature included. The tests that existed before the split were then run
  against the original module and passed unchanged, and the new stage tests -
  with the four helper imports stripped - also passed against the original
  module, which shows they pin behaviour rather than structure.
- The eighth hotspot comes out of that list, and it is the one hotspot outside
  `src/`: `recommend()` in `scripts/recommend_tuning_change.py` decides, once a
  week under the tuning timer, whether the bot may change its own parameters at
  all. It sat at complexity 15: one body that recorded the previous cycle's
  acceptance, refused a non-GO verdict, a hard drawdown breach or missing
  metrics, read the three decision metrics, chose an aggressive or defensive
  direction, and then walked the enabled parameters for the first one that could
  actually move. It is now an orchestrator at complexity 4 over four stage
  helpers - `_record_acceptance()` (5), `_tuning_gate()` (4), `_decide_mode()` (3)
  and `_propose_first_change()` (5) - so the largest function in the module is
  now `load_status()` at 10, which is exactly the limit and therefore needs no
  exception entry. The stage order is unchanged, which is what keeps the
  acceptance bookkeeping recorded even when a later gate blocks the cycle, and
  every reason string, `Recommendation` shape and `state_updates` key is
  unchanged, because `scripts/run_tuning_cycle.py`, `apply_tuning_recommendation.py`
  and the tests quote them. The signature is untouched, since the tuning cycle
  imports `recommend()` by name and the file itself stays a staged wrapper in the
  Pi package. The exception entry is deleted and the `def` line loses its
  `# noqa: C901`, taking the ratchet from 35 pinned hotspots to 34. Because the
  four helpers only add signature and docstring boilerplate, the module grows
  from 566 to 632 lines; `recommend_tuning_change.py` has no `LINE_CEILINGS`
  entry, so no ceiling decision was needed.
  Equivalence was proven four ways rather than asserted. The pre-split and
  post-split modules were loaded side by side and fed the same 300 000 sampled
  `recommend()` calls (a 61 931 520-case grid over four hard-guardrail settings,
  fourteen parameter sets including a zero, negative and missing step and an
  unknown name, four acceptance-criteria shapes, six activation plans including
  an empty phase and an unknown parameter, eight verdict spellings, sixteen
  metric shapes including `None`, empty, a missing key, a non-numeric value and
  an empty string, twelve env sets including unparseable and empty values, and
  ten recommender states including both phases and a string cycle counter)
  compared on the returned `(Recommendation, state_updates)` pair, serialised in
  full, and on the raised exception with its type and message - zero mismatches
  over two outcome classes, including 415 calls that raise `TypeError` on a
  missing parameter bound on both sides. Each module's clock was replaced with a
  call-order counter, so a different number or position of `_utc_now()` reads
  would have been a mismatch. An AST inventory showed the same 59 string literals
  on both sides and every original `return` expression still present. Because the
  split stays inside one module, two stronger checks were possible: the four
  helper bodies are byte-identical to the statement lists they replaced
  (`ast.dump()`, with the windows found dynamically and shown to tile the
  original twenty-four-statement body as 5 + 3 + 4 + 1 + 3 statements), and the
  orchestrator with its four calls replaced by those statement lists is
  byte-identical to the original function body, signature included - the only
  normalisation being the mixed-metrics `else` branch, which returns `None` from
  the mode helper and is re-injected at the call site for the comparison. The 59
  tests that existed before the split were then run against the original module
  copy and passed unchanged, and the 78 tests of the working copy pass against
  the split module, which shows they pin behaviour rather than structure.
- The ninth hotspot comes out of that list, and it is the last function standing
  between a signal and a live order. `execute_real_trade()` in
  `src/execution_service.py` sat at complexity 15: one body that checked the
  kill switch, the exchange, the market minimum, the open-order list and the
  execution lease, then ran the buy or sell side inside one `try` with four
  ccxt handlers. It is now an orchestrator at complexity 9 over four stage
  helpers - `_require_trading_allowed()` (3), `_market_size_gate()` (2),
  `_verify_open_orders_and_owner()` (4) and `_run_action_step()` (5) - and the
  `try` with its four handlers stays in the orchestrator, which is what keeps
  the ordering guarantee: both guardrails and the lease are evaluated before
  anything reaches the exchange, and no signal source can move them later. The
  signature, the docstring and every log and error string are unchanged, since
  `src/trading_bot.py` imports the function by name and the tests and the
  operator log quote those messages. The only shape adaptation is that the size
  stage returns `(market, ok)` instead of returning early, because the market
  object is needed by the pre-trade cost estimate after the gate passes. The
  exception entry is deleted and the `def` line loses its `# noqa: C901`,
  taking the ratchet from 34 pinned hotspots to 33.
  Unlike the earlier splits, this one needed a `LINE_CEILINGS` decision: the
  module grows from 802 to 894 lines because the four helpers add signature and
  docstring boilerplate only, and the ceiling for `execution_service.py` is
  raised to 894 with the reason recorded in the test. That is the first ceiling
  raise of the ratchet series, and it is deliberate - the cyclomatic bound is
  the tighter constraint here, and the alternative would have been to leave the
  live-order path as one 130-line function.
  Equivalence was proven four ways rather than asserted. The four helper bodies
  are byte-identical to the statement lists they replaced (`ast.dump()`, with
  the windows found dynamically and shown to tile the original body), the
  orchestrator with its four calls re-expanded into those statement lists is
  byte-identical to the original function body and signature, and the two
  modules were then loaded side by side and driven with the same 1 344
  scenarios - fourteen exchange configurations (healthy, no exchange, minimum
  above/at/below the order, an unreadable open-order list from a missing method
  and from a ccxt error, a non-list payload, a pending order, and five submission
  failure classes) crossed with buy/sell/unknown action, a pre-latched and a
  fresh kill switch, a confirmable and an unconfirmable fill, an absent and a
  failing execution lease, and a covered and uncovered sell position. Every
  observable was compared: the return value, the exact exchange call sequence,
  the hook invocation sequence, the journal rows, the portfolio and performance
  state, the content of the kill-switch marker, the full log record list, and the
  raised exception with its type, message and complete `__cause__` chain - zero
  mismatches over three outcome classes (123 executed, 1 125 refused, 96
  raising). The 87 test cases that existed before the split were then run against
  the original module copy and passed unchanged, and the 101 cases of the working
  copy pass against the split module.

## v1.0.33 - 2026-11-27

### Added

- `src/jsonl_retention.py`, a layer-1 module that owns the retention policy for
  the two append-only JSONL stores - the per-item news store
  (`data/research_news_items.jsonl`) and the scorecard verdict history
  (`results/scorecards/verdict_history.jsonl`). Both were unbounded: every writer
  only appends, so the audit could only record retention as an operator task.
  A store is rewritten in place under the same exclusive `flock` its writer uses
  and reusing the file inode (truncate and write, never a rename), so a concurrent
  appender cannot lose a record; the previous content is copied to a rotating
  `<store>.bak-<UTC stamp>` first. A record is dropped only when it is older than
  the age horizon **and** beyond the record floor, the two limits are independent
  and `0` turns one off, and a record with no usable timestamp is always kept.
  The default floors (news 8192 records / 180 days, verdict 512 records / 730
  days) stay above each store's dedupe and read window, so a pruned store still
  rejects a re-fetched headline and the tuning cycle still reads its evidence
  chain. A missing store is reported and not created, malformed lines are dropped,
  a store above 256 MiB is refused rather than rewritten, and an unchanged store is
  left untouched. No store module imports this module.
- `scripts/prune_jsonl_stores.py`, the only mutator. It resolves both store paths
  through `RESEARCH_NEWS_STORE_PATH` and `SCORECARD_VERDICT_HISTORY_FILE`, accepts
  `--dry-run`, per-store path/limit overrides and `--no-report`, and publishes a
  `src.task_status` marker at `results/jsonl_retention/latest_status.env` with the
  scheduled-task contract plus the per-store `news_*`/`verdict_*` counts. Exit
  codes: `0` pruned or unchanged, `1` a store could not be pruned, `2` retention
  disabled.
- `deploy/jsonl-retention.service`/`.timer` (daily `03:30`, `Persistent=true`,
  `User=trading`, `ProtectSystem=strict` with only `data/`,
  `results/scorecards/` and `results/jsonl_retention/` writable) and the matching
  `scripts/install_pi.sh` wiring, including the `results/jsonl_retention/`
  directory. The single-Pi profile enables the timer; the cluster profile has no
  retention unit, and because the lock is host-local only the node that owns a
  store may prune it.
- Configuration: `TRADING_JSONL_RETENTION_ENABLED` (default on, `0` is the
  rollback), `TRADING_JSONL_RETENTION_{NEWS,VERDICT}_{DAYS,RECORDS}`,
  `TRADING_JSONL_RETENTION_BACKUPS` and `TRADING_JSONL_RETENTION_REPORT`,
  documented in `docs/CONFIGURATION.md` and `.env.example`. A malformed or
  negative value falls back to the default instead of disabling a limit.
- `trading_jsonl_store_bytes`/`_records`/`_pruned` gauges in
  `scripts/export_operational_health.py`, read from the retention marker plus a
  plain `stat` of each store - the exporter never opens a store or takes its lock.
  The retention marker is listed as the `jsonl_retention` task in
  `deploy/trading-operational-health.service`, so the generic
  `TradingScheduledTask*` rules cover a failed or never-started pass.
- `TradingJsonlStoreGrowing` (warning, above 16 MiB for 24 h) and
  `TradingJsonlStoreOverRetentionGuard` (critical, above the 256 MiB pruner
  guard) in `deploy/trading-alerts.yml`.
- `tests/test_jsonl_retention.py`: the age horizon and record floor in
  isolation, `0` disabling one dimension only, undated records kept and malformed
  lines dropped, the store-inode guarantee under a held `flock` with a concurrent
  appender, rotating backups and the switch that turns them off, dry-run and
  idempotence, the size guard, the marker round-trip through `src.task_status`,
  and every CLI exit path. Plus store-size assertions in
  `tests/test_alert_rules.py`.

### Changed

- `src/news_item_store.py` and `src/scorecard_verdict_history.py` now name
  `src.jsonl_retention` as the retention owner instead of leaving rotation to the
  operator. Neither module gained or lost a removal path: appending stays
  independent of the policy.
- `docs/ARCHITECTURE_AUDIT.md` row 3 and the news/scorecard findings now record
  the retention policy as repository code, while the cluster column keeps stating
  that the inspected cluster has no retention unit installed.
  `docs/CLUSTER_ARCHITECTURE.md`, `docs/CONFIGURATION.md`, `docs/MONITORING.md`
  and `SERVER_README.md` describe the units, the settings, the gauges and the
  single-writer-per-store constraint.

## v1.0.32 - 2026-11-26

### Added

- `src/inference_backend.py`, a layer-1 module that owns backend discovery and
  selection for the optional tabular model. `build_tabular_predictor()` returns
  `None` when `USE_TABULAR_MODEL=false`, a
  `src.inference_fallback.TabularInferenceFallback` for
  `TABULAR_MODEL_BACKEND=hailo`, and the plain CPU predictor for `catboost`. The
  Hailo and CatBoost modules are imported only inside the default factories, so
  importing the selection module pulls in no backend package, and both backends
  are injectable - which is what makes the `hailo -> CPU -> rules_only` cascade
  testable without a Hailo package, device or reachable endpoint. Construction
  errors outside the documented fallback set still propagate.
- `tests/test_inference_backend.py`, the backend-selection matrix the audit
  asked for: Hailo available -> Hailo, a failing Hailo endpoint or an invalid
  Hailo prediction -> CPU, no Hailo package/device -> CPU, and CPU unavailable
  -> `rules_only`, including the log line for each transition and a subprocess
  check that importing the selection module imports neither backend.
- `tests/test_decision_pyramid_ordering.py`, a cross-stage ordering test over the
  real collaborators. It records every stage and asserts the order
  volume -> spread -> ATR -> inference -> pre-trade cost budget -> paid news veto
  -> order, and that a candidate rejected by a technical or cost gate performs no
  model call and no paid call.
- A CI `Inference fallback matrix (no Hailo/CPU model)` job that installs only
  `pytest numpy pandas ccxt`, asserts `hailo_platform`, `catboost` and `sklearn`
  are not importable, and runs both new test files. It is the single-Raspberry-Pi
  no-device profile in CI.
- `src/news_item_store.py`, a layer-1 append-only JSONL store for the individual
  news items behind each research signal. The aggregate signal file only kept the
  latest fetch, so a decision could not be replayed. Every record is a canonical
  JSON line carrying the source `published_at` and local `fetched_at` timestamps,
  the provider, a content hash and a stable `record_id` derived from the link (or
  the title plus publication time), which makes the hourly fetch idempotent and
  means history is never rewritten. `replay_news_items(path, as_of)` returns the
  point-in-time view a simulated decision would have seen, `read_news_items()`
  reads the recent tail without loading the whole file, and a torn final line is
  repaired inside the exclusive file lock. Retention and rotation stay operator
  policy.
- `--news-store` on `scripts/fetch_research_signal.py` (default
  `RESEARCH_NEWS_STORE_PATH`, `data/research_news_items.jsonl`, `none` disables
  it). The fetcher appends every scored item and publishes the path back into the
  signal file as `integration.news_store_path` together with the append counters,
  so the bot needs no new configuration and no restart. A store failure is
  recorded as `integration.news_store_error` and never fails the signal itself.
- `tests/test_news_item_store.py` covering identity and idempotency, both
  timestamps, directory creation and torn-write repair, tail reads across chunk
  boundaries, point-in-time replay, and the path-resolution precedence.
- Store-backed tests in `tests/test_news_veto.py` (the veto reads the durable
  store, keeps both timestamps and fails closed on an empty or future-dated
  store) and in `tests/test_fetch_research_signal.py` (one record per scored
  item, no duplicate on a rerun, a broken store never fails the signal, and
  `--news-store none` disables it).
- `src/fill_reconciliation.py`, `src/journal_order_reader.py`,
  `src/exchange_order_history.py` and `src/fill_reconciliation_report.py`, the
  journal-to-exchange reconciliation the audit asked for. The journal only
  records what the bot submitted; reconciliation asks what the exchange did.
  `read_journal_orders()` reads a bounded tail of the journal and considers only
  rows written by a live execution path (`dry_run=false`),
  `collect_exchange_orders()` pages the account order history once per symbol
  scope with a hard scope cap and resolves an individual `cl_ord_id` with an
  explicit server-side filter, and `_compare()` classifies every row as
  `matched`, `partial_fill`, `unmatched` or `not_checkable` and reports quantity
  and fee differences. Nothing is ever raised to the caller: missing
  credentials, an unreadable journal or a failing exchange call make the pass
  `incomplete`, which is reported as "nothing verified" rather than as a match.
  The module is read-only - it never places or cancels an order, rewrites the
  journal, or touches portfolio state - so it complements the risk guardrails
  instead of interacting with them.
- `run_fill_reconciliation()` in `src.bot_runtime`, executed inside the
  execution-owner lock after the live scorecard gate and before the trading
  loop. It is skipped for a paper deployment, reuses the bot's own exchange
  client, logs one summary line plus one line per finding, and is wrapped so a
  reconciliation error can never stop the bot. A finding never vetoes a trade:
  the operator decides.
- `scripts/reconcile_fills.py`, the operator command, with stable exit codes
  (`0` clean, `1` mismatch to review, `2` incomplete pass), `--journal`,
  `--lookback-days`, `--page-limit`, `--symbol`, `--report`, `--json`,
  `--findings` and `--allow-dry-run`. It refuses a `DRY_RUN=true` deployment by
  default because a paper journal has no exchange side.
- `deploy/fill-reconciliation.service` / `.timer`: an hourly read-only oneshot
  under `User=trading` with `ProtectSystem=strict` and a single
  `ReadWritePaths` for the report directory. `SuccessExitStatus=0 1 2` keeps a
  finding distinguishable from a broken timer.
- `tests/test_fill_reconciliation.py` (48 tests: config resolution, the journal
  tail reader, per-row verdicts including partial fills, fees, missing ids and
  torn rows, paging and scope limits, lookup fallback, report/marker round-trips
  and the "incomplete never reads as clean" rule),
  `tests/test_reconcile_fills_cli.py` (exit codes, dry-run refusal, overrides,
  marker and JSON output) and five reconciliation tests in
  `tests/test_bot_runtime.py` (skipped in dry-run, skipped when disabled, reuses
  the bot exchange, never raises, and runs before the loop).
- `src/scorecard_verdict_history.py`, a layer-1 append-only JSONL history of
  every scorecard verdict. `latest_status.(json|env)` only ever held the last
  run, so a crashed cycle left the previous - often `GO` - marker in place and
  nothing recorded how often the gate had recently said `NO-GO`. Each record
  carries `schema_version`, `timestamp_utc`, `verdict`, `run_mode`, the exit
  codes, `primary_reason`, `profile`, `report_file` and the scorecard metrics,
  with a `(timestamp_utc, verdict, report_file)` identity so a rerun of the same
  report is a duplicate rather than a second entry. `append_verdict_record()`
  repairs a torn final line inside an exclusive lock, `read_verdict_history()`
  reads only a bounded tail (line limit **and** byte cap), and
  `resolve_scorecard_status()` returns the newest usable evidence from JSON
  marker, env marker, or history - in that order - tagged with its `source`.
  Every reader fails closed to `None`/empty rather than raising.
- `scripts/scorecard_verdict_history.py`, the operator CLI (`append`, `show`,
  `stats`) used by the scorecard wrapper and readable by hand. `append` always
  exits `0`: recording history must never change the scorecard's own verdict
  or exit code.
- `tests/test_scorecard_verdict_history.py` (27 tests: schema and identity,
  idempotent append, torn-line repair, tail reads across chunk boundaries, the
  byte cap, streak/stats/age helpers, and the JSON -> env -> history precedence
  of `resolve_scorecard_status()` including a malformed marker that must not
  hide a usable history entry).
- `tests/test_run_tuning_cycle.py` (26 tests: `load_status()` evidence
  precedence for every verdict and for empty/malformed markers, the safety
  guard's verdict-age and history-based recent-`NO-GO` checks, the orchestrator
  exiting `3` with a readable summary instead of a traceback when no evidence
  exists, and the real wrapper run end-to-end - including a missing interpreter
  - with its task marker parsed back through `src.task_status`).

### Changed

- `src.bot_bootstrap.load_tabular_predictor` is now a one-line delegator to
  `src.inference_backend.build_tabular_predictor`; the selection logic and its
  log messages are unchanged.
- The inference fallback paragraph in `docs/CLUSTER_ARCHITECTURE.md` now
  describes the implemented cascade instead of the previous "no automatic
  fallback between backends" state, and `docs/CONFIGURATION.md` documents the
  fallback behaviour of `TABULAR_MODEL_BACKEND=hailo`. Audit row 2 is
  **[✅ Implemented]** for the Pi profile; the cluster column stays
  **[⚠️ Partial]** because continuous readiness probing of the target-cluster
  Hailo service is still an operator task.
- `src.news_veto.evaluate_news_veto` now prefers the durable per-item store when
  the signal file points at one, so the paid veto sees the same records the
  fetcher persisted rather than the aggregate snapshot; a configured store with
  no fresh item still fails closed to a veto. Audit row 3 is **[✅ Implemented]**
  for the Pi profile, and `docs/CONFIGURATION.md` documents
  `RESEARCH_NEWS_STORE_PATH`.
- `deploy/research-signal.service` now passes `--news-store` explicitly so the
  systemd unit owns the store path instead of relying on the default. The store
  file is git-ignored runtime state; no migration is required because the store
  is additive and the aggregate signal file is unchanged.
- The operational health exporter publishes `trading_fill_reconciliation_enabled`,
  `_present`, `_complete`, `_mismatches` and `_age_seconds` from the
  reconciliation marker, and `deploy/trading-operational-health.service` points
  `TRADING_FILL_RECONCILIATION_REPORT` at that marker. The exporter only reads
  the marker, so it needs no credentials and never calls the exchange. Four alert
  rules cover it: `TradingFillReconciliationMismatch` (critical),
  `TradingFillReconciliationIncomplete`, `TradingFillReconciliationStale` and
  `TradingFillReconciliationMarkerMissing`; a `DRY_RUN=true` profile publishes
  `enabled 0` and can never match them.
- `tests/test_architecture.py` layers the four new modules (layer 1) and caps
  `src/fill_reconciliation.py` at 581 lines in the size ratchet.
- `scripts/run_weekly_scorecard.sh` appends one verdict-history record per run
  and writes its status marker from an `EXIT` trap, so an AutoResearch precheck
  abort, a missing interpreter, or any other early failure now replaces the
  stale marker instead of leaving the previous verdict in place. The marker
  gained the lowercase `exit_code` / `started_unixtime` / `finished_unixtime`
  keys, which is what lets the existing `TradingScheduledTask*` alerts cover
  `scorecard.timer` without a new exporter. `SCORECARD_VERDICT_HISTORY_FILE`
  selects the file; `off` disables it.
- The tuning chain now reads scorecard evidence the same way the live gate
  does. `scripts/recommend_tuning_change.py` gained `load_status()` plus
  `--status-env` and `--verdict-history`, and reports the `status_source` it
  used; `scripts/run_tuning_cycle.py` gained `--status-env`,
  `--verdict-history` and `--max-verdict-age-seconds` (default 777600 s) and
  resolves JSON -> env -> history through
  `src.scorecard_verdict_history.resolve_scorecard_status()`. The recent-`NO-GO`
  guard prefers the verdict history and only falls back to scraping report
  filenames when the history is disabled.
- `scripts/run_weekly_tuning_cycle.sh` writes a scheduled-task marker to
  `results/tuning/latest_status.env` for every attempt through an `EXIT` trap,
  resolves the interpreter after the trap is installed, and bounds the cycle
  with `timeout` (`TUNING_CYCLE_TIMEOUT_SECONDS=1800`, `0` disables). New
  settings: `TUNING_STATUS_ENV`, `TUNING_VERDICT_HISTORY_FILE`,
  `TUNING_MAX_VERDICT_AGE_SECONDS`, `TUNING_STATUS_FILE`,
  `TUNING_CYCLE_TIMEOUT_SECONDS`.
- `deploy/tuning-cycle.service` documents the cycle's exit codes and accepts
  `3` (safety guard refused the apply) as a clean unit exit; the code stays
  visible in the task marker. Both weekly timers set `Unit=` and
  `AccuracySec=30s`, and `TimeoutStartSec=2100` backstops a hung cycle.
- `deploy/trading-operational-health.service` lists `scorecard` and
  `weekly_tuning` in `TRADING_TASK_STATUS_FILES`, and a new
  `TradingTuningCycleApplyBlocked` rule fires when `weekly_tuning` exits `3`.
  `scripts/install_pi.sh` creates and owns `results/scorecards` and
  `results/tuning` before the first timer fires.
- `.github/workflows/release.yml` stages `scripts/run_tuning_cycle.py` and
  `scripts/scorecard_verdict_history.py`, which the Pi wrappers invoke but the
  package never copied. `.github/scripts/tests/test_pi_package_manifest.py`
  now also scans staged `.sh` wrappers for `${ROOT_DIR}/scripts/...` and
  `-m scripts....` calls, so a wrapper cannot ship without its helper.
- `tests/test_architecture.py` layers `src/scorecard_verdict_history.py`
  (layer 1) and caps it at 500 lines in the size ratchet.

### Fixed

- The weekly tuning cycle aborted with `FileNotFoundError` on a default single
  node Raspberry Pi install: `scripts/run_tuning_cycle.py` opened
  `results/scorecards/latest_status.json` unconditionally, and that JSON marker
  only exists when `STATUS_JSON_ENABLED=true`, which the Pi profile keeps off.
  The cycle now treats every evidence source as optional and, when none is
  usable, writes a `status: blocked` cycle summary and exits `3` instead of
  raising - with `--apply` the deployment `.env` is left untouched and no
  backup directory is created.
- `scripts/recommend_tuning_change.py` reported `verdict: UNKNOWN` on the same
  Pi profile, so its recommendation silently degraded to `no_change` without
  saying why. It now reads the uppercase env marker and the verdict history and
  records which source answered.
- A scorecard or tuning cycle that died before writing its marker left the
  previous verdict and the previous task marker in place, which made a dead
  timer look healthy: `TradingScheduledTaskStale` could not fire because the
  marker still looked fresh. Both wrappers now publish a marker on every exit
  path.
- `scripts/run_weekly_tuning_cycle.sh` exited with the cycle's code but wrote
  no marker, so `TradingScheduledTaskFailed` never covered it; and a
  `PYTHON_BIN` override pointing at a non-existent file was accepted and only
  failed later with exit `127`. The override is now validated up front and
  recorded as `reason=python_not_found`.
- `scripts/run_weekly_scorecard.sh` named its report after the start second, so
  two attempts within the same second overwrote one report file and - because the
  verdict-history record identity is the report name - collapsed into a single
  history record, hiding one attempted run from the tuning `NO-GO` brake. Report
  and metrics names now carry the process id as well.

## v1.0.31 - 2026-11-26

### Added

- `src/scorecard_gate.py`, a fail-closed reader for the weekly scorecard verdict
  markers. It accepts the uppercase `key=value` marker
  `scripts/run_weekly_scorecard.sh` always writes
  (`results/scorecards/latest_status.env`) and the lowercase JSON marker written
  when `STATUS_JSON_ENABLED=true`, prefers the JSON marker, and returns
  `allowed=False` for a missing, empty, malformed, unreadable, stale, `HOLD`,
  `NO-GO`, `ERROR` or maintenance-override verdict. No reader ever raises, so a
  broken marker can never be read as approval. The default maximum age is eight
  days - one weekly cycle plus slack - because the Pi profile produces exactly
  one verdict per week.
- Live trading is now gated on that verdict. `src.bot_bootstrap` refuses
  `DRY_RUN=false` during startup validation, before an exchange client or the
  execution lock exists, and `src.bot_runtime.run_bot` re-checks immediately
  before entering the trading loop. Configure with `SCORECARD_GATE_ENABLED`
  (default `true`), `SCORECARD_GATE_MAX_AGE_SECONDS`, `SCORECARD_STATUS_JSON`
  and `SCORECARD_STATUS_ENV`; the deliberate override logs a warning.
- Model promotion is gated on the same verdict.
  `scripts/manage_model_release.py promote` now refuses without a fresh `GO` and
  accepts `--scorecard-status-json`, `--scorecard-status-env`,
  `--scorecard-max-age-seconds`, `--allow-maintenance-override` and
  `--no-require-go-verdict`. `rollback` stays ungated on purpose: reverting to a
  previously validated release must always work, including right after a
  `NO-GO`.
- The operational health exporter publishes `trading_scorecard_gate_enabled`,
  `trading_scorecard_gate_live_enabled`, `trading_scorecard_gate_allowed` and
  `trading_scorecard_gate_age_seconds`. `DRY_RUN` is read from the deployment
  `.env` (`TRADING_DEPLOYMENT_ENV_FILE`, set explicitly in
  `deploy/trading-operational-health.service`); only the run mode is read, never
  a credential.
- Two alert rules in `deploy/trading-alerts.yml` (20 to 22):
  `TradingLiveModeScorecardGateBlocked` (critical - live trading is configured
  but the scorecard evidence is missing, stale or not `GO`) and
  `TradingLiveModeWithoutScorecardGate` (warning - live trading runs with the
  gate switched off). A `DRY_RUN=true` profile publishes `live_enabled 0` and can
  never match either rule, so the single-Pi release is unaffected.
- Tests: `tests/test_scorecard_gate.py` (marker parsing, fail-closed readers,
  age handling, marker precedence, settings resolution, refusal text), gate cases
  in `tests/test_bot_bootstrap.py`, `tests/test_bot_runtime.py`,
  `tests/test_manage_model_release_gate.py` (promotion refusal, override flags,
  ungated rollback) and gauge-level cases in `tests/test_alert_rules.py`.
- `src/risk_state.py`, a durable store for the hard risk guardrails. The daily
  portfolio-value anchor, the consecutive-loss counter and BUY pause, the hourly
  BUY budget and the per-coin re-entry timestamps are written atomically to
  `TRADING_RISK_STATE_FILE` (default `.trading_risk_state.json`) after every
  close, BUY and daily anchor, and restored at startup. A missing file starts
  neutral; an unreadable or invalid file marks the state `unreadable`, and
  `src/risk_guardrails.can_open_new_positions` then refuses every new entry with
  an explicit reason instead of guessing.
- `src/risk_guardrails.py`, the guardrail evaluation that used to be inline:
  daily-loss budget, loss-streak pause, hourly BUY budget (pruned before the
  comparison) and `resolve_reentry_cooldown_seconds`, which scales the re-entry
  cooldown with the ATR regime and falls back to the configured base when ATR is
  missing or not positive.
- `src/execution_costs.py`, a pre-trade cost estimate. The taker fee comes from
  the parsed market (`taker`, falling back to `LIVE_TAKER_FEE_RATE`), the spread
  from the quote that already passed the spread gate, and slippage from
  `LIVE_SLIPPAGE_RATE` (default `0.001`). `execution_cost_block_reason` rejects
  an entry whose total exceeds `MAX_ENTRY_COST_BPS` (default `120`, below `1`
  disables the gate) after the spread gate and before any paid news or LLM call,
  and the estimate is journaled in the new `est_*` columns. A quote that cannot
  be matched to the reference price contributes no spread rather than an invented
  one.
- `src/order_submission.py`, idempotent market-order submission. Every live
  order carries a deterministic Kraken `cl_ord_id` derived from the run id, the
  config hash, the iteration, the coin and the action. On `ccxt.NetworkError`
  the order is looked up in the open and closed order lists and accounted for
  instead of being resubmitted; only an outcome that stays unknown latches the
  kill switch and stops the bot, so a retry can never duplicate an order.
- `src/kill_switch.py`, extracted from the bot so both the uncertain-order path
  and the risk-state write path share one persistent marker
  (`TRADING_KILL_SWITCH_FILE`). The marker is created with `O_NOFOLLOW` and never
  written through a symlink.
- Live mode now treats an unwritable risk-state file as live execution
  uncertainty: it latches the kill switch and stops, matching the existing
  ambiguous-order behaviour. Dry-run mode keeps new entries blocked instead.
- Tests: `tests/test_risk_state.py`, `tests/test_risk_guardrails.py`,
  `tests/test_execution_costs.py`, `tests/test_order_submission.py`,
  `tests/test_kill_switch.py`, restart/unreadable/unwritable cases in
  `tests/test_trading_bot_risk.py`, and cost-budget, idempotency, partial-fill
  and journal cases in `tests/test_execution_service.py` and
  `tests/test_trade_journal.py`.

### Changed

- `src/env_file.env_bool()` accepts `quiet=True` so the 30-second health timer
  cannot spam stderr when the deployment `.env` is unreadable.
- The trade journal gained `client_order_id`, `requested_amount_coin`,
  `partial_fill` and the eight `est_*` cost columns. `init_journal` appends
  missing columns to an existing file instead of reordering it, so old rows stay
  valid; the analytics database schema is unchanged.
- `src/execution_service.execute_real_trade` checks the kill switch before any
  other work, applies the cost budget, and threads the client order id through
  submission and journaling.
- `tests/conftest.py` redirects `TRADING_RISK_STATE_FILE` into each test's own
  temporary directory so durable risk state cannot leak between tests.
- The environment parsers `_env_bool`, `_env_str`, `_env_symbol_int_map`,
  `_env_symbol_float_map`, `_env_threshold_float_pairs` and
  `_env_threshold_int_pairs` moved out of `src/bot_config.py` into the new
  dependency-free `src/env_parsing.py` (layer 0), where they are public as
  `env_bool`, `env_str`, `symbol_int_map`, `symbol_float_map`,
  `threshold_float_pairs` and `threshold_int_pairs`. `src/bot_config` imports
  them under the previous private names, so parsing behaviour is unchanged; the
  move keeps `bot_config.py` inside its architecture line ceiling and adds
  `tests/test_env_parsing.py`.

## v1.0.30 - 2026-11-26

### Added

- `src/task_status.py`, a small layer-1 reader for the status markers written by
  the scheduled task wrappers. It parses the shell-writable `key=value` format
  (`exit_code`, `started_unixtime`, `finished_unixtime`), returns `None` for a
  missing, empty or malformed marker, and exposes `task_exit_code()`,
  `task_last_run_age_seconds()` and `parse_task_status_files()` for the env
  syntax `name=path,name=path` used by the exporter.
- `scripts/run_daily_dryrun_review.sh` and `scripts/run_public_paper_daily_report.sh`
  now publish a `latest_status.env` marker for **every** attempt through an
  `EXIT` trap, so a failed or timed-out run leaves evidence instead of a stale
  file from the last success. The paths are overridable with
  `DAILY_REVIEW_STATUS_FILE` and `PUBLIC_PAPER_STATUS_FILE`; the public-paper
  marker keeps the wrapper's `0600` umask because it sits in a profile-owned
  directory.
- The operational health exporter publishes the scheduled-task markers as
  `trading_task_status_present`, `trading_task_last_exit_code` and
  `trading_task_last_run_age_seconds`, selected with the new
  `TRADING_TASK_STATUS_FILES` variable.
- Disk capacity gauges `trading_disk_total_bytes`, `trading_disk_free_bytes`
  and `trading_disk_used_percent` for the paths in the new `TRADING_DISK_PATHS`
  variable (default: `TRADING_DATA_DIR`). They use `shutil.disk_usage`, so no
  second node exporter is required on a Pi.
- Analytics database gauges `trading_analytics_database_enabled`,
  `trading_analytics_database_up` and `trading_analytics_database_size_bytes`,
  enabled by `ANALYTICS_DB_URL`. The `psycopg` import is lazy, so the
  single-node Raspberry Pi release stays on the stdlib and reports nothing when
  the URL is unset.
- Six alert rules in `deploy/trading-alerts.yml` (14 to 20):
  `TradingScheduledTaskFailed`, `TradingScheduledTaskMarkerMissing`,
  `TradingScheduledTaskStale`, `TradingDiskSpaceLow`,
  `TradingDiskUsedPercentHigh` and `TradingAnalyticsDatabaseUnavailable`.
- `tests/test_task_status.py` covers the marker reader, and
  `tests/test_alert_rules.py` is a stdlib-only guard that fails when an alert
  expression references a metric the exporter does not emit or drifts from the
  documented threshold.

### Changed

- Wrapper tests now assert the exit-status marker for a successful and a failing
  run of both scheduled tasks, and the operational-health tests cover marker
  export, disk capacity, the injected and unreachable database probes, and the
  `main()` wiring of the three new environment variables.
- `docs/MONITORING.md`, `docs/ARCHITECTURE_AUDIT.md` and `SERVER_README.md`
  describe the marker files, the new gauges and the new rules; audit point 6
  (daily-report exit status and disk/database capacity alerts) is marked
  implemented, with staging delivery evidence and cluster scorecard gating left
  open.

## v1.0.29 - 2026-11-25

### Added

- `tests/test_architecture.py` now ratchets four more oversized modules at their
  current line counts: `execution_service.py` (760), `historical_backtest.py`
  (637), `bot_config.py` (598) and `ai_copilot_service.py` (584), next to the
  four already pinned. Every `src/` module above 500 lines is now covered, so
  new code has to go into a focused module instead of an existing large one.

### Changed

- The CI `mypy` job is blocking. It was informational (`continue-on-error`) from
  the start because the base had 81 findings; after the burn-down to 0 errors
  across 61 source files it now fails the run like the ruff gate, with the same
  step-summary and exit-code pattern. A typing regression can no longer land on
  `main` unnoticed.
- The Pi release archive now stages the whole monitoring stack its own installer
  needs, and `SERVER_README.md`/`docs/MONITORING.md` describe the units
  `scripts/install_monitoring_pi.sh` actually installs instead of a subset. The
  daily dry-run review units ship in the Pi package for the first time; they are
  opt-in and are not enabled by either installer.

### Fixed

- `trading-bot-pi-<version>.tar.gz` omitted six files that
  `scripts/install_monitoring_pi.sh` reads from the extracted package:
  `deploy/trading-operational-health.service`, `.timer`,
  `deploy/trading-alert-relay.service`, `deploy/trading-alert-relay.env.example`,
  `deploy/trading-health.env.example`, `deploy/alertmanager.yml` and
  `deploy/grafana-low-power.conf`, plus the `scripts/export_operational_health.py`
  and `scripts/alert_webhook_relay.py` those units exec. On a v1.0.28 install the
  monitoring installer aborted with `Missing unit file:
  /opt/trading_2/deploy/trading-operational-health.service`, so the single-node Pi
  profile could not enable its own alerting. The staging list also now carries
  `scripts/daily_dryrun_review.py` and `scripts/run_daily_dryrun_review.sh`, which
  `deploy/daily-dryrun-review.service` requires.
- New `.github/scripts/tests/test_pi_package_manifest.py` keeps the hand-written
  Pi staging list in release.yml from drifting again: it parses the staging step
  and asserts that every `deploy/…`/`scripts/…` path the two Pi installers
  reference is staged, that the monitoring unit loop is satisfied, that every
  staged unit's `ExecStart` target is staged, and that every staged path exists
  in the repository. Verified to fail against the v1.0.28 workflow.

## v1.0.28 - 2026-11-25

### Added

- `src/close_performance.py`, a layer-1 collaborator for entry cost-basis
  validation and close-performance accounting. The module receives the
  performance map explicitly and uses injected callbacks for the bot-owned
  loss-streak state and clock; `CryptoTradingBot` keeps the existing method
  names as thin delegators for live and dry-run callers.
- `tests/test_architecture.py` locks the package layout that the refactor
  established. Every module under `src/` is assigned a layer, upward imports
  (a foundational module importing a composition-root module) and import cycles
  fail the test suite, `src/trading_bot.py` must stay a leaf apart from the
  `init_kraken_paper` bootstrap, and the oversized modules may not grow past
  their current line counts. This is the guard that keeps the God-class
  extraction from sliding back.
- Unit tests for three modules that previously had no coverage at all:
  `src/get_data.py` (86%), `src/predict.py` (91%) and
  `scripts/recommend_tuning_change.py` (99%). The exchange tests drive a fake
  ccxt exchange, so no network access is needed, and the LLM tests stub
  `torch`/`transformers` when they are not installed.
- The CI unit-test job now measures branch coverage and includes `scripts/`,
  matching the command documented in `CONTRIBUTING.md`.
- Three focused collaborators extracted from `src/trading_bot.py`, each with
  its own unit tests: `src/indicator_service.py` (RSI/SMA/MACD/ATR maths),
  `src/state_store.py` (auto-tune and AI co-pilot state files, cooldown and
  quota normalisation) and `src/market_data.py` (OHLCV fetch and batched
  ticker fetch with retry policy). The bot keeps thin delegators with the
  previous method names, so behaviour and existing tests are unchanged.
- Unit tests for the new modules: `tests/test_indicator_service.py`,
  `tests/test_state_store.py` and `tests/test_market_data.py` (indicator
  values, `.bak` recovery, atomic writes, retry/back-off and batch handling).
- `src/entry_selection.py`, a pure entry-selection collaborator holding the
  rules that used to be buried inside the bot's main loop: market-mode
  classification from the signal mix, filter-reason codes and reason mixes,
  the shared blocked-candidate diagnostics for the uptrend / downtrend-reversal
  / fallback / buy-attempt gates, and the strict, fallback and force-fill
  candidate ranking (including the recent-PnL guard and the entry-guard cache).
  `TradingBot._select_entry_candidates()` is now a thin delegator that keeps the
  bot-owned state (occupied positions, free slots, excluded pairs, degraded
  sources) and the logging, so behaviour and the existing tests are unchanged.
  Covered by 28 new tests in `tests/test_entry_selection.py`.
- `src/pnl_prometheus_format.py`, the Prometheus exposition renderer that used to
  be one 308-line function inside `src/export_pnl_metrics.py`. Gauge and
  labelled-gauge helpers, one section per metric family (trades, portfolio, AI
  co-pilot, AI shadow suggestions, recent-PnL guard, per-coin) and proper label
  escaping replace the single flat writer, and the module has no I/O so it can be
  reused by both PnL exporters. Covered by 24 new tests in
  `tests/test_pnl_prometheus_format.py`, including the invariant that every
  emitted series also declares its HELP and TYPE header.
- `src/pnl_metrics.py`, the trade-journal aggregator that used to be the 141-line
  `calculate_pnl_metrics()` in `src/export_pnl_metrics.py` (cyclomatic complexity
  25, the last function above the lint threshold there). A `PnLAccumulator` folds
  one journal row at a time — buy volume, win/loss/break-even counts, per-coin
  maps, the peak-to-trough equity drawdown and the sample Sharpe ratio — and
  `metrics()` renders the report the renderers consume. Like the formatter, the
  module performs no I/O, so both PnL exporters share it. Covered by 26 new tests
  in `tests/test_pnl_metrics.py`, including the malformed-row paths and the
  quirk that a naive journal timestamp still contributes to all-time PnL.
- The remaining readers in `src/export_pnl_metrics.py` are now four focused
  modules, each with its own tests: `src/ai_copilot_log.py` (the co-pilot log
  parser — the three suggestion markers, the recency tail and the rank limit,
  split out of the 81-line `read_ai_shadow_suggestions()`, complexity 15),
  `src/recent_pnl_guard.py` (the flat `recent_pnl_guard_*` gauges the exporters
  publish, split out of the 65-line `compute_recent_pnl_guard_state()`,
  complexity 18; the bot's own journal guard in `src/journal_guards.py` is a
  different shape and stays separate), `src/env_file.py` (the four `.env`
  readers the exporters use instead of the process environment) and
  `src/exporter_paths.py` (the four deployment paths, which both exporters used
  to declare separately).
- `tests/test_ai_copilot_log.py` covers the co-pilot log reader, including the
  clock handling: the bot writes log timestamps with `logging.Formatter`'s naive
  `asctime`, while `read_ai_shadow_suggestions()` subtracts them from
  `datetime.now(UTC)`, so parsing a real co-pilot line raised `TypeError` that
  the narrow `except (IndexError, SyntaxError, ValueError)` did not catch. It was
  masked until the bare `except Exception` was narrowed. The extraction itself
  left that behaviour untouched; the defect is fixed separately below.
- `src/execution_service.py`, the live order-execution collaborator that used to
  be four blocks inside `src/trading_bot.py`: the fill-details validator
  (`order_fill_details`), the fill-confirmation state machine
  (`confirm_order_fill`, with the terminal-status set now a named constant), the
  real-money market-order path (`execute_real_trade` plus its buy and sell
  halves) and the candidate entry loop (`open_new_positions`). The ccxt exchange
  is injected and every piece of bot-owned state — portfolio, config,
  performance counters, journal, cooldown and balance bookkeeping — arrives as an
  argument or through the `RealTradeHooks` / `EntryHooks` callbacks, so the money
  paths are now unit-testable against a stub exchange without importing the bot.
  Covered by 26 new tests in `tests/test_execution_service.py`.
- `.github/skills/extract-module-refactor/`, a skill that records how the
  extractions above are done so the next one follows the same recipe: the
  verbatim-copy and thin-delegator rules, the layer registration and line-count
  ratchet, the full local gate list, and a reference for the equivalence
  harness. It bundles `scripts/complexity_report.py` (cyclomatic-complexity
  report used to pick extraction targets) and `scripts/ci_env_sim.py` (runs
  pytest with `talib`/`torch`/`transformers`/`onnx` hidden, reproducing the slim
  CI test job locally).
- `src/exit_policy.py`, the exit-decision collaborator that used to be eight
  methods inside `src/trading_bot.py`: the dynamic stop-level maths
  (`effective_stop_loss_level` with trailing stop and break-even protection), the
  two trade-class predicates (`is_rules_uptrend_trade`,
  `is_downtrend_reversal_trade`), the partial take-profit sell
  (`maybe_partial_take_profit`) and the four ranked exit-reason checks
  (`partial_tp_remainder_exit_reason`, `downtrend_reversal_exit_reason`,
  `uptrend_rules_exit_reason`, `core_exit_reason`). The config and portfolio are
  injected and the bot-owned pieces — the trade executor, the public-paper-mode
  probe and the clock — arrive as arguments or callbacks, so every exit branch is
  now unit-testable without constructing a bot. Covered by 41 new tests in
  `tests/test_exit_policy.py`.
- `src/entry_filters.py`, the five entry gates that used to be methods inside
  `src/trading_bot.py`: `passes_entry_momentum_filter` (short-term momentum,
  EMA(20) alignment and the sharp-pump screen), `passes_uptrend_entry_filter`,
  `passes_downtrend_reversal_filter`, `passes_fallback_entry_filter` and
  `entry_volatility_guard` (ATR(14)/price). Each gate is a pure
  `(config, coin_data) -> (bool, reason)` predicate with the config injected, so
  every rejection reason and per-coin override is unit-testable without a bot,
  an exchange or a model. Covered by 72 new tests in `tests/test_entry_filters.py`.
- `src/coin_analysis.py`, the per-coin analysis cluster that used to be five
  methods inside `src/trading_bot.py`: `analyze_coin` (the whole indicator,
  rule-signal and model-overlay path for one coin, previously cyclomatic
  complexity 31), `apply_ml_signal` (the optional LLM predictor and its ensemble
  weaving), `build_tabular_features` (the 22-column CatBoost/Hailo feature row),
  `should_apply_tabular_signal` (the rule-vs-model source gate with its seven
  gate reasons) and `recommendation_bias`. The config, the OHLCV fetcher, both
  predictors and the rule recommender are injected, so the complete analysis
  path — including the sell veto, the gated-signal diagnostics and the Hailo
  failure suppression — is unit-testable without an exchange, a database or a
  model. Covered by 36 new tests in `tests/test_coin_analysis.py`.
- `src/bot_bootstrap.py`, the startup wiring that used to be inline in
  `CryptoTradingBot.__init__()` (cyclomatic complexity 30):
  `validate_startup_config` (the two Kraken-simulation / public-paper start-up
  errors), `log_startup_details` (the run banner and the DRY-RUN execution-cost
  line), `load_ml_predictor` (the optional LLM predictor with its import-failure
  fallback) and `load_tabular_predictor` (the CatBoost model, or the remote
  Hailo backend, with the same fallback). The logger and the config are
  injected, so the whole start-up contract — including which errors abort the
  process and which are swallowed into rule-only mode — is unit-testable
  without an exchange. Covered by 31 new tests in
  `tests/test_bot_bootstrap.py`.
- `src/ai_copilot_service.py`, the AI co-pilot cluster that used to live in
  `CryptoTradingBot`: `estimate_ai_cost_usd` (the per-call USD cost),
  `can_run_ai_copilot` (the nine gate reasons - disabled, missing model,
  missing API key, error suspension, daily and monthly call quotas, monthly
  budget quota, interval not reached and invalid attempt timestamp),
  `ai_copilot_snapshot` (the journal window, per-coin aggregates, top
  winners/losers and the performance, portfolio and guardrail summary with its
  reset-on-error contract), `extract_json_object`, `call_ai_copilot` (the HTTP
  call and its token usage), `clamp_ai_changes` (the min/max guardrail clamp)
  and `maybe_run_ai_copilot_variant` (the full orchestration shared by the
  live and benchmark variants: quota counters, budget cap applied after the
  call, no-result / no-change / shadow / applied logging and error
  suspension). The config, logger, portfolio and performance summary are
  injected, so the complete guardrail matrix is unit-testable without an
  exchange, an API key or a network. Covered by 72 new tests in
  `tests/test_ai_copilot_service.py`.
- `src/dry_run_execution.py`, the simulated (dry-run / paper) execution cluster
  that used to live in `CryptoTradingBot`: `execute_dry_run_trade` (the cost-mode
  aware entry point), `plan_dry_run_fill` (the slippage/fee fill maths and its
  invalid-request guards), `dry_run_buy` and `dry_run_sell` (the simulated
  accounting, journal row and persistence branches), plus
  `resolve_dry_run_sell_entry`, `dry_run_sell_proceeds`,
  `apply_dry_run_sell_to_holdings`, `record_dry_run_sell_close`,
  `dry_run_sell_gross_net_pnl` and `update_open_trades_after_dry_run_sell`. The
  config, portfolio and performance dict are injected and everything the bot owns
  — the journal writers, the public-paper transaction commit, the close
  performance bookkeeping, the excursion metrics, the cost-basis helper, the
  cooldown timestamps and the clock — arrives through a frozen `DryRunHooks`
  dataclass, so the fill maths and the simulated accounting are unit-testable
  without constructing a bot. Covered by 39 new tests in
  `tests/test_dry_run_execution.py`.
- `src/market_analysis.py`, the market screening cluster that used to live in
  `CryptoTradingBot`: `dynamic_excluded_coins` (the lossmaker exclusion set built
  from recent sell-side underperformance - minimum sell count, cumulative loss,
  win-rate and MAX-HOLD-TIME exit ratio gates over the configured journal
  window), `select_analysis_coins` (the base-currency volume gate, the Top-N by
  volume and the "always analyse open positions" extra-coins rule) and
  `analyze_markets` (the scored per-coin analysis loop with its progress logging
  and slow-coin warning). The `BotConfig` is injected and the two pieces of bot
  state the loop touches - the dynamic exclusion set and the per-coin analyser -
  arrive as explicit callables, so the volume gate, the Top-N selection and the
  scored map are unit-testable without an exchange or a model. Covered by 28 new
  tests in `tests/test_market_analysis.py`.
- `src/trade_journal.py`, the trade-journal and paper-trade-transaction cluster
  that used to live in `CryptoTradingBot`: `init_journal` (create the journal or
  safely extend its CSV schema in place, keeping the existing file mode and
  filling legacy rows with their defaults), `sync_directory` (fsync a directory
  entry so a rename survives a power cut), `journal_row` (the two-stage default
  filling a journal row gets before it is written), `append_trade_journal`,
  `recover_paper_trade` and `commit_paper_trade` (the write-ahead intent file,
  checksum and offset handshake that makes a public-paper trade either fully
  committed or fully rolled back after a crash) and
  `recommend_tabular_threshold` (the auto-tune threshold sweep over the journal).
  The `BotConfig` is injected and everything else the cluster touches — the
  analytics writer, the run id and config hash, the journal schema and row
  formatter — arrives through a frozen `JournalContext` dataclass, while the
  public-paper sync/recover/failure-flag hooks arrive through `PaperTradeHooks`,
  so the schema migration, the crash recovery and the threshold sweep are
  unit-testable without an exchange or a portfolio. The `Portfolio` stays with
  the bot and is passed explicitly, because the tests that build a partial bot
  have no portfolio of their own. Covered by 56 new tests in
  `tests/test_trade_journal.py`.
- `src/open_trade_manager.py`, the open-position sweep that used to be
  `CryptoTradingBot._manage_open_trades()` (cyclomatic complexity 17): the
  per-position loop that maintains the peak/trough excursions, fetches the ATR,
  derives the dynamic stop, take-profit and partial-take-profit levels, warns
  when the hold limit is overdue, runs the ranked exit-reason chain and sells,
  retries and removes the position. The `BotConfig` and the `Portfolio` arrive
  through a frozen `OpenTradeContext`, and the three collaborators the sweep
  calls but does not own — the ATR cache, the trade executor and the
  public-paper-mode probe — arrive through `OpenTradeHooks`. The exit policy is a
  layer-1 peer, so the chain is called directly instead of bouncing back through
  the bot. The whole sweep is therefore unit-testable without an exchange, a
  portfolio implementation or a bot. Covered by 23 new tests in
  `tests/test_open_trade_manager.py`.
- The entry-candidate sweep that used to sit in `TradingBot._select_entry_candidates`
  now lives in `src/entry_selection.py` next to the pure ranking rules it already
  delegates to: `select_entry_candidate_shortlist()` (occupied positions, free
  slots, the dynamic lossmaker/source gates, the recent-PnL guard report and the
  empty-shortlist diagnostics), `entry_guards_allow()` (the tabular SELL veto and
  the ATR/price volatility proxy with its per-iteration cache) and
  `log_no_entry_candidates()` (signal mix, blocked-gate diagnostics and the
  per-coin detail lines). The bot-owned state and collaborators are passed in as
  two frozen dataclasses, `EntryCandidateContext` (config, portfolio) and
  `EntryCandidateHooks` (the twelve bot methods the sweep calls), so the whole
  sweep is unit-testable without an exchange or a live bot.
- `src/portfolio_bootstrap.py`, the portfolio startup path that used to be five
  `CryptoTradingBot` methods plus two module helpers: `update_portfolio_balance()`
  (the mode dispatcher), `initialize_simulation_portfolio_from_kraken()` (the
  one-time Kraken free-EUR bootstrap, the restart restore with its iteration bump
  and the fail-closed guards for corrupt or invalid persisted state),
  `initialize_simulated_portfolio()` (restore or seed the simulated/offline
  capital), `initialize_dry_run_portfolio()` (restore from state, else seed once
  from the exchange) and `refresh_live_portfolio_balance()`, together with the
  `currency_aliases()` / `extract_cash_and_holdings()` balance helpers. The config,
  portfolio and exchange arrive through a frozen `PortfolioBootstrapContext`, and
  the three things the bootstrap reads or writes on the bot — the public-paper-mode
  probe, the paper-trade recovery and the iteration counter — arrive through
  `PortfolioBootstrapHooks`, so the whole startup path is unit-testable without a
  live bot. Covered by 40 new tests in `tests/test_portfolio_bootstrap.py`.
- `src/bot_runtime.py`, the long-running bot loop and its process-lifetime
  execution lock. `run_bot()` acquires an `ExecutionOwnerLock` on
  `TRADING_EXECUTION_LOCK_FILE` before the loop starts, so a second bot process
  against the same account exits instead of trading alongside the first, and it
  releases the lock on every exit path. The loop body moved out of
  `CryptoTradingBot.run()` unchanged.
- `src/execution_owner.py`, the ownership primitives behind that lock:
  `ExecutionOwnerLock` (an exclusive non-blocking `fcntl.flock` held for the
  whole bot process lifetime, so a contending process gets a clear "another bot
  process owns the execution lock" error instead of trading alongside the
  first), and an optional account-scoped `PostgresAdvisoryExecutionLease` /
  `RemoteExecutionLease` pair so two CM5 nodes can share one execution owner
  through a PostgreSQL advisory lock keyed by the account ID. The lease is
  opt-in via `TRADING_CLUSTER_EXECUTION_LEASE_ENABLED` and requires a shared
  `TRADING_CLUSTER_EXECUTION_LEASE_DATABASE_URL` and
  `TRADING_EXECUTION_ACCOUNT_ID`; single-Pi mode never touches PostgreSQL.
- `src/inference_fallback.py`, a validated tabular inference fallback that walks
  `hailo` -> CPU CatBoost -> `rules_only` without importing any Hailo package on
  the general bot path. A backend is only used when it returns a finite,
  in-range probability; a missing device, absent `hailo_platform`, invalid model
  or out-of-range prediction falls through to the next backend, and the existing
  rules signal is preserved when both models are unavailable. The selected
  backend and every fallback are logged.
- `src/news_veto.py`, an opt-in structured news veto with a durable daily
  API-call budget. `evaluate_news_veto()` runs only after the momentum and
  cooldown gates, sends only fresh, dated items to a strictly validated provider
  schema, and can only veto a BUY — it can never create one. The provider, API
  key, model and `NEWS_VETO_MAX_CALLS_PER_DAY` budget must all be configured;
  provider errors, malformed responses or an exhausted budget fail closed for
  the candidate. The consumed-call count is persisted atomically in
  `NEWS_VETO_STATE_FILE`. The whole feature is off until `NEWS_VETO_ENABLED` is
  set, so a Pi release without a configured provider is unchanged.
- `src/model_release.py`, immutable paired CPU/Hailo model releases. A release
  bundles the `.cbm`/`.onnx` and `.hef` artifacts built from one model contract,
  with a metadata manifest, feature/label contract, training hash, artifact
  checksums and validation metrics. `promote_release()` activates a validated
  pair atomically (staged write plus directory sync), `validate_release()`
  re-checks the contract and checksums, and `rollback_release()` restores the
  prior known-good pair; only whole pairs are ever swapped.
  `scripts/manage_model_release.py` drives promote/validate/rollback from the
  command line, and `train_catboost_model.py` now records training provenance
  and a fixed Hailo-compatible feature contract.
- `scripts/export_operational_health.py`, a Prometheus textfile-collector
  exporter for the operational signals the PnL exporter does not carry:
  `trading_kill_switch_active`, `trading_hailo_health_check_enabled` /
  `trading_hailo_service_up` and
  `trading_research_signal_present` / `trading_research_signal_age_seconds`. The
  kill-switch gauge doubles as the exporter heartbeat: `absent()` on it is the
  `TradingOperationalHealthMetricsMissing` alert.
  `deploy/trading-operational-health.service` / `.timer` run it every 30 seconds
  into the Node Exporter textfile directory and
  `scripts/install_monitoring_pi.sh` installs them.
- `scripts/alert_webhook_relay.py` and `deploy/trading-alert-relay.service`, a
  loopback-only Alertmanager receiver that forwards alerts to a private HTTPS
  webhook. The webhook endpoint and credential live in
  `/etc/trading-alert-relay.env` and are never committed.
- Five Prometheus rules in `deploy/trading-alerts.yml` for the operational
  signals: `TradingKillSwitchActive`, `TradingHailoServiceUnavailable`,
  `TradingResearchSignalMissing` / `TradingResearchSignalStale` and
  `TradingOperationalHealthMetricsMissing`, next to the scorecard and
  portfolio-snapshot rules that were already there.
- `src/data_staleness.py`, a layer-1 module of bounded staleness probes for the
  bot's own inputs: the newest `timestamp` in the trade journal, the newest
  `asctime` in the bot log (with a configurable zone, because
  `logging.Formatter` writes naive local time) and the newest
  `timestamp_utc` across `tickers.csv` / `candles_1m.csv` of the market
  recorder. Every probe reads only a 1 MiB tail, never the whole file, and
  fails closed to "absent" on a missing, unreadable or unparseable source so a
  probe error cannot crash the health timer. Covered by 28 new tests in
  `tests/test_data_staleness.py`, which keep the module at full statement and
  branch coverage.
- Five Prometheus rules in `deploy/trading-alerts.yml`:
  `TradingBotLogMissing` and `TradingBotLogStale` (critical, 15 minutes without
  a log line, which means the loop is stopped or wedged), `TradingJournalStale`
  (warning, 26 hours without a journal row) and `TradingMarketDataMissing` /
  `TradingMarketDataStale` (warning). This is the alertable signal for the
  2026-11-16 outage where the public-paper collector died for seven days while
  the daily report kept exiting 0.
- `docs/CONFIGURATION.md` gained an "Operational health exporter" section that
  documents the `TRADING_JOURNAL_FILE`, `TRADING_BOT_LOG_FILE`,
  `TRADING_MARKET_DATA_DIR` and `TRADING_LOG_TIMEZONE` settings separately from
  the bot settings.

### Changed

- Live execution now fails closed on uncertainty. A live start reconciles the
  persisted portfolio against Kraken before any order is allowed: unknown
  holdings, a balance mismatch, an unreadable or non-list `fetch_open_orders()`
  result, a non-dict balance payload or a non-finite/negative balance raises
  instead of continuing, and a corrupt persisted state is a hard stop rather
  than a silent reseed. `src/execution_service.py` re-checks open orders
  immediately before each live order, and an ambiguous submit or fill outcome
  latches the persistent kill switch (`TRADING_KILL_SWITCH_FILE`, default
  `.trading_kill_switch`) so the bot stops until an operator removes the marker;
  `TradingKillSwitchActive` alerts while it is present. Exchange fees are
  journalled when they convert to the quote currency and net PnL is left blank
  when a fee cannot be valued, rather than reported as a clean number.
- The decision pyramid is now ordered and bounded. A spread ceiling
  (`MAX_ENTRY_SPREAD_BPS`, default 100) rejects a candidate before any model
  runs, alongside the existing `MIN_VOLUME_BASE` volume gate and Top-N analysis
  cap, optional models are skipped before the ATR threshold is evaluated, and
  the paid news veto runs last. A missing or wider quote skips the candidate
  instead of trading through it.
- News handling is backtest-safe. Each RSS item keeps both its source
  `published_at` and the local `fetched_at`, undated and future-dated stories are
  rejected, and items are deduplicated by link or by content/time identity, so a
  replay cannot see information that was not available at decision time.
- `scripts/export_operational_health.py` now publishes the staleness gauges
  `trading_journal_present` / `trading_journal_age_seconds` and
  `trading_bot_log_present` / `trading_bot_log_age_seconds` on every host, and
  `trading_market_data_present` / `trading_market_data_age_seconds` only where
  `TRADING_MARKET_DATA_DIR` is configured, so a host that never runs the
  recorder does not raise a false absence. A source that is missing or
  unreadable reports `*_present 0` with no age, which keeps "not collected"
  distinguishable from "stale" in the alert rules. `deploy/trading-operational-health.service`
  carries the journal and bot-log paths and `deploy/trading-health.env.example`
  documents the optional recorder directory. Two additional exporter tests drive
  `main()` itself, so the environment wiring for these paths is covered and the
  module reaches 92% coverage.
- `src/trading_bot.py` shrank from 2084 to 2055 lines by moving
  `_entry_cost_basis()` and `_record_close_performance()` into
  `src/close_performance.py`; its architecture ceiling was lowered from 2120 to
  2055. The bot methods retain their original names and signatures. Eight
  deterministic old-vs-new scenarios produced byte-identical results, state,
  and log messages; focused close-accounting regression tests cover gross and
  net partial sells, break-even attribution, invalid cost basis, and loss-streak
  pause transitions.
- `src/trading_bot.py` shrank from 2237 to 2120 lines now that the portfolio
  startup path lives in `src/portfolio_bootstrap.py`. `_update_portfolio_balance()`
  stays a thin delegator with its previous name — it is called from the run loop,
  from `src/init_kraken_paper.py` and as the `update_portfolio_balance` hook of the
  public-paper dashboard — and builds a `PortfolioBootstrapContext` from
  `self.config` / `self.portfolio` / `self.exchange` plus a `PortfolioBootstrapHooks`
  from `_public_paper_mode()`, `_recover_paper_trade()` and the `iteration`
  attribute, so tests that patch those bot attributes still take effect. The four
  sibling initializers and the two balance helpers lost their delegators: nothing
  outside the startup path called them, and `_currency_aliases` /
  `_extract_cash_and_holdings` had no users outside the two methods. `_initialize_exchange()`
  and `_load_market_info()` deliberately stayed in the class because tests patch
  them at class level. The architecture ceiling was ratcheted from 2237 to 2120
  lines. The old and new code were compared over 21 scenarios (the first Kraken
  bootstrap, a restart that restores state and bumps the iteration, a zero balance,
  a negative / `NaN` / missing Kraken balance, an unreachable exchange, a corrupt
  and an invalid persisted state file, public-market paper data without a portfolio,
  missing read-only credentials, an already initialized portfolio, the simulated
  seed with existing cash / holdings / a preinitialized value, a dry-run restore,
  dry-run seeding from the exchange, a failing dry-run exchange call, the live
  refresh with `ZEUR`/`XBT` aliases, a live network error and a BTC base currency)
  and produced byte-identical portfolio state, exchange calls, files written,
  raised exceptions and log lines. All seven moved functions are also
  AST-identical to the original after the documented `self.config` → `config`,
  `self.exchange` → `context.exchange`, `self.iteration = …` → `hooks.set_iteration(…)`
  and `logger` → `log` rewrites.
- The `mypy` type check is clean: all 11 remaining `arg-type` errors across seven
  modules are gone and `mypy src/` now exits 0 (it previously reported 11 errors in
  7 files). Ten of them were `float()` calls on values from untyped `dict.get()` /
  `object` sources whose `TypeError` path is already handled by a surrounding
  `try`/`except` or an explicit `None` guard; those arguments now carry a
  `cast(Any, ...)` (a no-op at runtime) so the checker accepts them without any
  change to control flow or messages. The eleventh was `torch.onnx.export()` in
  `src/train_hailo_model.py`, which is typed to take a `tuple` of inputs: the
  example tensor is now wrapped in a one-element tuple, which produces a
  byte-identical ONNX graph (verified by hashing the export output). No behaviour
  changed — the full suite, the CI environment simulation and the Hailo end-to-end
  export test all pass as before.
- `src/trading_bot.py` shrank from 2375 to 2237 lines now that the entry-candidate
  sweep lives in `src/entry_selection.py`. `_select_entry_candidates()` and
  `_entry_guards_allow()` stay as thin delegators with their previous signatures —
  the delegator builds the `EntryCandidateContext` / `EntryCandidateHooks` from the
  bot's own bound methods, so tests that patch `bot._entry_volatility_guard()`,
  `bot._passes_uptrend_entry_filter()` or `bot._entry_market_mode()` still take
  effect — and the blocked-gate delegators (`_log_blocked_uptrend_candidates()`,
  `_log_blocked_downtrend_reversal_candidates()`, `_log_fallback_entry_diagnostics()`)
  stay because they are also called from the entry-execution path. The
  `_log_no_entry_candidates()` delegator was removed: nothing outside the sweep
  called it. The now-unused `_entry_select_candidates` import alias and the
  `Counter` import were dropped from the bot. The architecture ceiling was
  ratcheted from 2375 to 2237 lines and `entry_selection.py` got its own ceiling of
  750 lines. The old and new code were compared over 16 scenarios (strict winners
  with occupied positions, the recent-PnL guard withholding non-catboost candidates,
  fallback activation, force-fill, defensive-mode suppression, fallback disabled,
  an empty shortlist with blocked uptrend / downtrend-reversal / fallback-RSI gates,
  a tabular SELL veto, an unavailable and a below-minimum volatility proxy, dynamic
  lossmaker pair exclusions, degraded signal sources, no free slots, an empty market
  analysis and a seven-coin cautious mix) and produced byte-identical shortlists and
  log lines. All three moved functions are also AST-identical to the original after
  the documented `self.config` → `context.config`, `self.portfolio` →
  `context.portfolio`, `self._x()` → `hooks.x()` and `logger` → `log` rewrites.
- `src/public_paper_dashboard.py` shrank from 1075 to 695 lines now that the
  market panel lives in `src/market_observations.py`. The `/api/market-observations`
  route is a thin delegator that calls `load_market_observations()`, and the
  helpers the snapshot code still uses (`_parse_utc`, `_number`) plus the two
  field tuples are re-imported, so the dashboard keeps its public shape and the
  existing dashboard tests still apply — only the test that patches the bounded
  read window had to target the module that now owns the limit. The architecture
  ceiling was ratcheted from 1100 to 695 lines and `market_observations` was
  registered as a layer-1 module; `docker/public-paper-dashboard.Dockerfile`
  copies the new file because the image is assembled file by file. The old and
  new code were compared over 32 scenarios (missing directory, missing files,
  malformed/oversized metadata, bad exchange and symbol lists, duplicate
  symbols, unexpected CSV headers, partial last lines, a read window with no
  complete row, invalid ticker and candle rows, window-boundary rows, unsorted
  rows, all-rows-outside-the-window fallback, zero spread/volume, fresh and stale
  data, every 404 symbol and the full multi-symbol payload) and produced
  byte-identical JSON payloads and log lines. The twelve moved statements and the
  fifteen statements that stayed are also AST-identical to the original.
- `src/trading_bot.py` shrank from 2589 to 2375 lines now that the open-position
  sweep lives in `src/open_trade_manager.py`. `_manage_open_trades()` is a thin
  delegator with the previous signature, so the trade loop, the ATR cache, the
  executor and the portfolio stay with the bot and the existing tests that patch
  `bot._get_atr_for_coin()` / `bot._execute_trade()` and call
  `bot._manage_open_trades()` still apply. The five exit-policy delegators that
  only this loop used (`_maybe_partial_take_profit()`,
  `_partial_tp_remainder_exit_reason()`, `_downtrend_reversal_exit_reason()`,
  `_uptrend_rules_exit_reason()`, `_core_exit_reason()`) and their now-unused
  import aliases were removed; `_effective_stop_loss_level()`,
  `_is_rules_uptrend_trade()`, `_is_downtrend_reversal_trade()` and
  `_public_paper_mode()` stay, because other bot code and tests still call them.
  The architecture ceiling was ratcheted to the new size and `open_trade_manager`
  was registered as a layer-1 module. The old and new code were compared over 44
  scenarios (missing market data, new peak / lowered trough / unchanged
  excursions, dry-run and live persistence, NaN and zero ATR, the global and
  per-coin hold limits, every partial-take-profit gate including the
  public-paper bookkeeping and a failed partial sell, stop-loss, take-profit,
  trailing and break-even exits, a failed sell, a partial fill below and at the
  original amount, every exit-reason precedence winner and the multi-position
  sweep) and produced identical log lines, hook call order, removals,
  `save_state()` counts and resulting trade state. The moved body is also
  AST-identical to the original after the documented `self.config` → `config`,
  `self.portfolio` → `portfolio` and hook rewrites.
- `src/market_observations.py`, the market panel of the read-only dashboard that
  used to sit inline in `src/public_paper_dashboard.py`: the recorder file
  readers (`_parse_utc`, `_number`, `_read_csv_tail` with its bounded 16 MiB
  read window), the metadata/CSV validation and availability fallbacks, the
  per-symbol quality summary (`_valid_rows`, `_build_market_summary`) and the
  chart downsampling (`_downsample`). The module is a layer-1 peer of the
  dashboard, so it reads `DASHBOARD_MARKET_DATA_DIR` itself and raises
  `HTTPException(404)` for a symbol that is not part of the recording; the route
  keeps authentication, caching and response shape. Covered by 62 new tests in
  `tests/test_market_observations.py`.
- The README header now follows the GitHub colour scheme: `assets/logo-dark.png`
  (the same emblem in light strokes, 896x1200) is served to dark mode and the
  dark-stroke transparent emblem to light mode through a `<picture>` element, so
  the logo stays readable on both backgrounds. The display width is declared per
  source because the dark artwork has more canvas padding around the emblem; the
  two values render the scales at the same visual size.
- The project logo is now a single balanced-scale emblem (Kraken/BTC on one pan,
  the risk shield with a confirmed uptrend in the middle, the model graph on the
  other) at 1376x768 with a transparent background; the previous 353x220 artwork
  is kept as `assets/old-logo-transparent.png` for reference. `README.md` also
  gained a **Monitoring Dashboard** section with a screenshot of the read-only
  paper-trading dashboard (`assets/dashboard-preview.png`).
- `read_ai_copilot_usage()` now exists once, in `src/export_pnl_metrics.py`. The
  HTTP exporter's near-identical 50-line copy is gone and
  `pnl_exporter.MetricsHandler` delegates to the shared implementation, which
  gained `quiet=` to suppress the stderr diagnostics and `backup_state_path=` to
  fall back to the `.bak` state file; the exporter keeps its own AI spend lookup
  on top. The dead `MIN_DRAWDOWN_PCT_BASE_USD` and `SHADOW_SUGGESTION_META_RE`
  constants in `src/pnl_exporter.py` were removed with it.
- The rendered exposition text is byte-identical to before: the previous
  formatter and the new module were diffed over five scenarios (full HTTP
  metrics, a one-shot run without freshness keys, empty coin maps, a guard
  reason that needs escaping, and an infinite profit factor).
- `src/export_pnl_metrics.py` shrank from 1024 to 731 lines and
  `src/pnl_exporter.py` from 281 to 246; the architecture ceiling for the
  former was ratcheted to the new size.
- `src/export_pnl_metrics.py` shrank further, from 731 to 559 lines, now that the
  aggregator lives in `src/pnl_metrics.py`; it re-exports
  `calculate_pnl_metrics`, so `pnl_exporter` and the CLI entry point are
  untouched, and the ceiling was ratcheted again. The two implementations were
  compared over 400 randomised journals (including NaN/inf PnL, naive and
  unparseable timestamps, and unknown actions) and produced identical reports.
- `src/export_pnl_metrics.py` shrank once more, from 559 to 366 lines, and is now
  only the journal/portfolio log readers plus the one-shot CLI. It re-exports
  `read_ai_shadow_suggestions`, `compute_recent_pnl_guard_state` and
  `_read_env_value`, so `pnl_exporter` and the CLI entry point are untouched;
  `pnl_exporter` now imports the moved helpers from their own modules and takes
  the deployment paths from `src/exporter_paths.py` instead of redeclaring them.
  The old and new readers were compared over 400 randomised log and `.env`
  fixtures plus 5,748 individual assertions (all three suggestion markers,
  malformed lines, the tail limit, quoted and unparsable env values, and every
  guard branch) with no differences.
- The duplicated uptrend and downtrend-reversal candidate loggers are now one
  `log_blocked_gate_candidates()` helper with a gate label, and the
  no-candidates summary moved to its own `_log_no_entry_candidates()` method.
  Cyclomatic complexity of `_select_entry_candidates()` dropped from 52 to 13,
  and `src/trading_bot.py` shrank from 4581 to 4306 lines.
- `src/trading_bot.py` shrank from 4306 to 4026 lines now that the execution
  logic lives in `src/execution_service.py`. `_confirm_order_fill()`,
  `_execute_real_trade()` and `_open_new_positions()` are thin delegators with
  the previous signatures, `_order_fill_details` is re-exported from the new
  module, and the risk gates, position sizing, momentum filter and cooldown
  bookkeeping stay with the bot — so the existing tests that patch bot methods
  still apply. The architecture ceiling was ratcheted to the new size and
  `execution_service` was registered as a layer-1 module. The old and new code
  were compared over 15 scenarios (partial and full sells, an unconfirmable
  fill, the exchange minimum, all five ccxt error classes, every entry-loop
  blocked reason, the guardrail / max-trades / insufficient-cash branches) and
  produced identical log lines, hook call order and portfolio/performance state.
  The entry loop no longer re-assigns `available_funds_for_trade` and
  `current_open_trades_count` after each buy; both are only read by the outer
  log branches, which are evaluated before the loop, so the values were dead.
- `src/trading_bot.py` shrank from 4026 to 3931 lines now that the exit policy
  lives in `src/exit_policy.py`. `_effective_stop_loss_level()`,
  `_is_rules_uptrend_trade()`, `_is_downtrend_reversal_trade()`,
  `_maybe_partial_take_profit()`, `_partial_tp_remainder_exit_reason()`,
  `_downtrend_reversal_exit_reason()`, `_uptrend_rules_exit_reason()` and
  `_core_exit_reason()` are thin delegators with the previous signatures, so the
  trade loop, the ATR cache and the journal stay with the bot and the existing
  tests that call bot methods still apply. The architecture ceiling was
  ratcheted to the new size and `exit_policy` was registered as a layer-1 module.
  The old and new code were compared over 53 scenarios (the base / trailing /
  break-even stop branches, missing and non-positive buy prices, every
  partial-take-profit gate including the public-paper and live bookkeeping, all
  remainder timeout and weak-signal signals, the full downtrend-reversal and
  uptrend-rules hold/PnL/signal matrices with their per-coin overrides, and every
  core stop-loss, take-profit, max-hold and signal branch) and produced identical
  return values, log lines and portfolio state.
- `src/trading_bot.py` shrank from 3931 to 3772 lines now that the entry gates
  live in `src/entry_filters.py`. `_passes_entry_momentum_filter()`,
  `_passes_uptrend_entry_filter()`, `_passes_downtrend_reversal_filter()`,
  `_passes_fallback_entry_filter()` and `_entry_volatility_guard()` are thin
  delegators with the previous signatures, so the candidate shortlist, the
  diagnostics logs and the `src/entry_selection.py` helpers stay with the bot and
  the existing tests that call bot methods still apply. The architecture ceiling
  was ratcheted to the new size and `entry_filters` was registered as a layer-1
  module. The old and new code were compared over 439 scenarios (every
  recommendation, missing/NaN/inf metric, per-coin override, allow-list and
  disabled-flag branch of all five gates) and produced identical return values
  and log output; the moved bodies are also AST-identical apart from the
  `self.config` to `config` rename.
- `src/trading_bot.py` shrank from 3772 to 3476 lines now that the per-coin
  analysis lives in `src/coin_analysis.py`. `_analyze_coin()`, `_apply_ml_signal()`,
  `_build_tabular_features()`, `_should_apply_tabular_signal()` and
  `_recommendation_bias()` are thin delegators with the previous signatures, so
  the bot still owns the config, the predictors and the OHLCV fetch, and the
  existing tests that call bot methods or patch
  `src.trading_bot.get_rule_recommendation` still apply. The architecture ceiling
  was ratcheted to the new size and `coin_analysis` was registered as a layer-1
  module. The old and new code were compared over 2,068 scenarios (every rule
  label, all seven gate reasons and gate configurations, six OHLCV shapes from a
  single row to NaN volume through the feature builder, the full ML decision /
  confidence / starting-recommendation matrix, and the end-to-end analysis across
  nine tabular-predictor and config combinations including the Hailo failure
  path) and produced identical return values, raised exceptions and log output;
  the moved bodies are also AST-identical apart from the injected collaborators.
- `src/trading_bot.py` shrank from 3476 to 3416 lines now that the start-up
  wiring lives in `src/bot_bootstrap.py`. `__init__()` keeps the exchange,
  market-info, journal, paper-trade recovery, simulation-portfolio and
  auto-tune steps — everything the existing tests patch — and only delegates
  the two config validations, the start-up logging and the two predictor
  loads. The architecture ceiling was ratcheted to the new size and
  `bot_bootstrap` was registered as a layer-1 module. The old and new code were
  compared over 16 start-up scenarios (both validation errors and their
  boundary combinations, the banner with both cost modes, the ML and CatBoost
  loads with success, six swallowed error types and a propagating one, and the
  Hailo backend with its non-swallowed failures) and produced identical
  exceptions, log lines and bot attribute state; the moved bodies are also
  AST-identical apart from the `self.config` to `config` and
  `self.run_id`/`self.config_hash` to local renames.
- `src/trading_bot.py` shrank from 3416 to 3001 lines now that the AI co-pilot
  cluster lives in `src/ai_copilot_service.py`. The eight bot methods keep
  their names and signatures as thin delegators, and
  `_maybe_run_ai_copilot_variant()` keeps the empty-path fallback to
  `config.ai_copilot_state_file` that the old state helpers provided, so the
  existing tests that call bot methods or patch the co-pilot state files still
  apply. The architecture ceiling was ratcheted to the new size and
  `ai_copilot_service` was registered as a layer-1 module. The old and new
  code were compared over 81 scenarios (all nine gate reasons and their
  boundary combinations, the cost estimator, the JSON extractor with malformed
  payloads, the clamp matrix across min/max and non-numeric values, the
  snapshot with a populated journal, an empty journal and a corrupt CSV, and
  the full variant orchestration including corrupt state recovery, quota
  accumulation across repeated calls, budget suspension and the empty state
  file fallback) and produced identical return values, config mutations, state
  files, raised exceptions and log output; the moved bodies are also
  AST-identical apart from the injected collaborators.
- `src/trading_bot.py` shrank from 3001 to 2884 lines now that the simulated
  execution cluster lives in `src/dry_run_execution.py`. The ten bot methods keep
  their names and signatures as thin delegators and `_dry_run_hooks()` builds the
  injected callbacks per call, so the existing tests that drive
  `_execute_trade()` or patch a bot method still apply. The architecture ceiling
  was ratcheted to the new size and `dry_run_execution` was registered as a
  layer-1 module. The old and new code were compared over six end-to-end
  scenarios driven through `_execute_trade()` on a real bot (costs on and off,
  zero fee/slippage, public-paper mode, a restart that switches cost tracking on
  under a legacy position, and seeded edge positions - missing basis, corrupt
  quantity, NaN buy price, negative basis, repeated partial take-profits),
  covering 38 trade calls, 122 log lines and 25 journal rows, and produced
  identical return values, log output, journal rows and portfolio/performance
  state; the moved bodies are also AST-identical apart from the injected
  collaborators.
- `src/trading_bot.py` shrank from 2884 to 2776 lines now that the market
  screening cluster lives in `src/market_analysis.py`. `_analyze_markets()` and
  `_dynamic_excluded_coins()` keep their names and signatures as thin delegators
  and pass their own bound methods as the injected callables, so the existing
  tests that patch or call a bot method still apply. The architecture ceiling was
  ratcheted to the new size and `market_analysis` was registered as a layer-1
  module. The old and new code were compared over 18 scenarios driven through
  `_analyze_markets()` and `_dynamic_excluded_coins()` on a real bot (default
  screening, Top-N trimming, the volume gate, no filtering, static exclusions,
  a lossmaker journal with and without the feature flag, journal disabled,
  missing, unreadable, header-only, missing columns, other exit reasons, window
  and threshold variations, an empty market feed, extra coins only and a forced
  slow-analysis warning), covering 172 log lines, and produced identical return
  values, exclusion sets and log output; the moved bodies are also AST-identical
  apart from the injected collaborators.
- `src/trading_bot.py` shrank from 2776 to 2589 lines now that the trade journal
  and paper-trade transaction cluster lives in `src/trade_journal.py`.
  `_init_trade_journal()`, `_sync_directory()`, `_recover_paper_trade()`,
  `_commit_paper_trade()`, `_journal_row()`, `_append_trade_journal()` and
  `_recommend_tabular_threshold_from_journal()` keep their names and signatures
  as thin delegators, `_journal_context()` and `_paper_trade_hooks()` build the
  injected dataclasses per call, and `_journal_fields` stays on the bot, so the
  existing tests that patch or call a bot method, drive a public-paper trade or
  inspect the journal file still apply. The architecture ceiling was ratcheted to
  the new size and `trade_journal` was registered as a layer-1 module. The old
  and new code were compared over 58 scenarios driven through the bot
  (`init_journal` on a missing, header-only, legacy-schema, extra-column and
  unreadable file, the full commit/recover handshake with a clean commit, a
  restart recovery, a stale intent file and every tampered envelope field,
  journal writes with the analytics writer enabled and disabled, the append and
  commit failure paths, and the threshold sweep across empty, short, unreadable
  and tied journals), covering 118 log lines, and produced identical return
  values, raised exceptions, journal bytes, intent files and analytics rows; the
  moved bodies are also AST-identical apart from the injected collaborators.

### Fixed

- `tests/test_public_paper_dashboard.py` failed whenever the suite ran within two
  hours of UTC midnight. Its fixture stamped the two journal rows at
  `now - 2h` / `now - 1h`, but `load_dashboard_data()` buckets rows with
  `stamp.date() == datetime.now(UTC).date()`, so shortly after midnight the
  "two hours ago" row belongs to the previous UTC day and `today_buys` came back
  as 0. The fixture now derives both timestamps from the elapsed part of the
  current UTC day, so they stay ordered, in the past and inside today's bucket at
  any hour.
- `read_ai_shadow_suggestions()` crashed on every real co-pilot log line. The bot
  writes `asctime` timestamps in local time with no offset, and the reader
  subtracted them from `datetime.now(UTC)`, so the `TypeError` escaped the narrow
  `except (IndexError, SyntaxError, ValueError)` and the whole exporter request
  failed — one malformed-looking line in `bot.log` took the PnL endpoint down.
  `_parse_log_timestamp()` now interprets the naive timestamp as local time and
  converts it to UTC, the same assumption `pnl_exporter` already makes when it
  turns a log timestamp into a unix time. The defect reached `main` when the
  bare `except Exception` around the parser was narrowed and shipped in
  v1.0.25-v1.0.27; the pinned test that documented it is now a regression test
  that asserts the age is computed correctly.
- `fetch_ohlcv_with_retry()` slept for the back-off delay after its final
  attempt, so an unreachable exchange stalled for an extra 20 seconds per
  symbol before giving up.
- `calculate_indicators()` only caught `TypeError` and `ValueError`, so a frame
  missing the `high`/`low`/`volume` columns escaped as an unhandled `KeyError`
  instead of returning the documented `False`.
- `process_symbol()` split the pair with `symbol.split("/")[0]`, which raised
  `IndexError` for a symbol without a quote currency; it now uses `partition()`.

## v1.0.27 - 2026-11-24

### Fixed

- The cluster archive now ships the generic `cluster-starter/` two-node CM5/K3s
  starter, which `SERVER_README.md` and the `docs/` guides link. The published
  `trading-cluster-<version>.tar.gz` previously omitted the whole tree, so those
  links resolved to nothing after unpacking. The same allowlist as the standalone
  starter pre-release applies: tracked example inventories plus the
  `playbooks/`, `roles/` and `tests/` trees, never real inventories, vault files
  or dot-files, and the ansible credential scan now covers the starter YAML too.
- The Pi archive now ships the analytics PostgreSQL backup wrappers and their
  service/timer units that `SERVER_README.md` tells operators to install, so the
  instructions no longer reference files the package does not contain. The
  wrappers exit rather than write when the expected NAS mount or the PostgreSQL
  container is absent, so a single-host install can leave the timers disabled.
- `pnl-exporter.service` moved from the repository root into `deploy/`, matching
  every other systemd unit. The Pi installer already copied it from `deploy/`, and
  the release workflow had to relocate it as a special case; the cluster archive
  was missing the unit entirely.

### Added

- The `cluster-starter/` unit tests now run in the CI quality job instead of only
  in the manually triggered starter pre-release workflow.

## v1.0.26 - 2026-11-24

### Added

- Publish a second package per release tag: `v*` now produces
  `trading-cluster-<version>.tar.gz` next to the Pi tarball, so the two-node CM5
  cluster (Dockerfiles, Hailo inference/tunnel/shadow units, dashboard) has an
  artifact of its own instead of only a Pi package. The cluster archive is built
  deterministically by `.github/scripts/cluster_release.py`, records version and
  commit in `version.txt`, ships the generic `ansible/` paper-dashboard starter
  (example inventories and vault templates only) plus
  `requirements-hailo-server.txt`, and excludes the LLM adapter, Hailo SDK
  packages and HEF files.
- Added the analytics PostgreSQL backup wrappers that
  `deploy/postgresql-analytics-backup.service`/`-restore-check.service` execute:
  `scripts/postgresql-analytics-backup` (custom-format `pg_dump` to the NAS
  mount with a `.sha256` sidecar and retention pruning) and
  `scripts/postgresql-analytics-restore-check` (restores the newest dump into a
  throwaway database and verifies the `trading_analytics` schema). Database name
  and user are read from the container environment, so no credentials live on
  the host. New daily/weekly timer units (`deploy/postgresql-analytics-backup.timer`,
  `deploy/postgresql-analytics-restore-check.timer`) schedule both jobs.
- The cluster archive now keeps the executable bit of tracked scripts
  (git mode 100755) instead of flattening every member to 0644, so unpacked
  wrappers can be run directly.

### Fixed

- The Pi package now contains everything `scripts/install_pi.sh` and the
  packaged READMEs expect: the `docs/` guides and the weekly auto-tuning units
  and scripts (`deploy/tuning-cycle.service`/`.timer`,
  `scripts/run_weekly_tuning_cycle.sh`, `scripts/apply_tuning_recommendation.py`,
  `scripts/recommend_tuning_change.py`), which were previously only warnings in
  the installer.

## v1.0.25 - 2026-11-24

### Added

- Add a rebuildable Hailo DFC compiler Dockerfile and compilation wrapper;
  SDK packages are supplied separately and are not distributed.
- Prepare an optional remote Hailo-8 inference backend, fixed feature/metadata
  contract, MLP-to-ONNX exporter, authenticated service, and systemd template;
  CatBoost remains the default.
- Fail closed on remote Hailo prediction errors and document the separate
  `.75` runtime host and later DFC/HEF compilation step.
- Add per-process `run_id` and a SHA-256 fingerprint of non-secret bot settings
  to CSV and PostgreSQL trade events.
- Record observed maximum favorable and adverse excursion (`mfe_pct`,
  `mae_pct`) for closed trades, and preserve updated dry-run position
  extremes across restarts.
- Report journal freshness, strict BUY candidates withheld by the recent-PnL
  guard, and the age of the last closed trade without bypassing the guard.
- Break journal results down by run/configuration and exit reason, including
  observed excursions; flag coin/source samples below 20 trades as descriptive
  only.
- Add an offline historical OHLCV replay using shared rule recommendations,
  next-candle execution, transaction costs, and a chronological holdout.
- Add an informational mypy type-check job to CI (non-blocking) plus a
  `[tool.mypy]` section and `mypy`/`ruff` in the `dev` extra.

### Changed

- Fail the public paper daily observation (exit 1) when neither the journal nor
  the bot log shows activity within `--max-data-age-hours`, so a stopped
  collector can no longer look like an idle day; the JSON is still written and
  `latest.json` keeps the last healthy report.
- Redact the Hailo service token from startup configuration logs.
- Extend existing CSV journals atomically with the new columns and mark
  historical rows as `legacy`.
- Add the new trade-event columns to PostgreSQL schemas, with additive
  migrations for existing tables.
- Keep confidence-threshold selection chronological: select on the first 70%
  of trades and report on the final 30% holdout.
- Make the example backtester use next-bar execution, chronological multi-coin
  prices, and configurable fee/slippage assumptions.
- Consolidate duplicated PnL metric code: `pnl_exporter.py` now delegates
  metric computation to `export_pnl_metrics.py`, with the shared
  `format_prometheus_metrics` emitting snapshot metrics only when present so
  both the HTTP exporter and the one-shot script keep their exact output.
- Split oversized `CryptoTradingBot` methods to cut cyclomatic complexity:
  `_execute_trade` into dry-run/real branches, and `run()` into reusable
  helpers (`_entry_pair_allowed`, `_entry_guards_allow`,
  `_log_portfolio_status`).
- Split `_manage_open_trades` (complexity 34 → 12) into focused exit helpers
  (`_maybe_partial_take_profit`, `_partial_tp_remainder_exit_reason`,
  `_downtrend_reversal_exit_reason`, `_uptrend_rules_exit_reason`,
  `_core_exit_reason`), each below the complexity gate.
- Extract `_build_tabular_features` and `_apply_ml_signal` from `_analyze_coin`
  (complexity 27 → 15, now under the gate so its `# noqa: C901` is removed):
  the tabular indicator/feature-row construction is a pure helper returning the
  feature row and MACD histogram, and the optional ML/LLM ensemble signal is a
  separate helper returning the updated recommendation, score and signal source.
- Split `BotConfig.__init__` (500 lines, complexity 32 → 1) into nine focused
  loader methods (`_load_exchange_settings`, `_load_risk_management_settings`,
  `_load_trading_parameters`, `_load_entry_strategy_settings`,
  `_load_entry_filter_and_reentry_settings`, `_load_exit_management_settings`,
  `_load_ml_settings`, `_load_analytics_and_guardrail_settings`,
  `_load_ai_copilot_settings`); the six nested env-parsing helpers moved to
  module level so they are importable and testable on their own.
- Split `_update_portfolio_balance` (complexity 27 → 4, `# noqa: C901` removed)
  into one dispatcher plus four mode-specific initialisers
  (`_initialize_simulation_portfolio_from_kraken`,
  `_initialize_simulated_portfolio`, `_initialize_dry_run_portfolio`,
  `_refresh_live_portfolio_balance`); the nested balance-parsing helpers became
  module-level `_currency_aliases` / `_extract_cash_and_holdings`.
- Split `_execute_dry_run_trade` (complexity 28 → 4, `# noqa: C901` removed)
  into a dispatcher plus `_plan_dry_run_fill` (request validation and
  slippage/fee fill calculation), `_dry_run_buy` and `_dry_run_sell`; the
  journal-row construction and paper-trade commit logic stay inside their
  branch so behaviour is unchanged.
- Split `export_pnl_metrics.read_latest_portfolio_snapshot` (complexity 33 → 3,
  `# noqa: C901` removed) into the log-tail scanner `_scan_portfolio_tail`
  (returns the price/open-trade maps, mutates the snapshot) and the holdings
  aggregator `_aggregate_portfolio_holdings`.
- Split `public_paper_dashboard.load_market_observations` (complexity 29 → 10,
  `# noqa: C901` removed) by promoting its nested closures to module helpers:
  `_valid_rows` (ticker/candle validation and window grouping),
  `_build_market_summary` (per-symbol quality summary, replacing the
  per-symbol loop with a list comprehension) and `_downsample` (point-series
  thinning).
- Split `CryptoTradingBot.run` (complexity 47 → 8, the last `# noqa: C901` in
  `src/` removed) into the startup banner `_log_startup_banner`, the entry
  candidate ranking/slot-filling `_select_entry_candidates`, the signal-exit
  pass `_execute_signal_exits` and the position-opening pass
  `_open_new_positions`; the main loop now just orchestrates these phases.
- De-duplicate the fallback and force-fill candidate filters in
  `_select_entry_candidates` into a single `_candidates_within_filters`
  closure (one shared predicate instead of two identical comprehensions) and
  extract the ATR/cash-reserve sizing from `_open_new_positions` into
  `_compute_entry_position_size`.
- Split `export_pnl_metrics._scan_portfolio_tail` (complexity 24 → 8) so each
  log-line pattern is a focused parser (`_parse_portfolio_value_line`,
  `_parse_cash_line`, `_parse_holdings_line`, `_parse_open_trades_line`,
  `_parse_current_price_line`) and the early-exit condition became
  `_portfolio_scan_complete`; the scanner now only dispatches per line.
- Split `CryptoTradingBot._dry_run_sell` (complexity 19 → 6) into
  `_resolve_dry_run_sell_entry` (entry validation and quantity capping),
  `_dry_run_sell_proceeds` (fee/net proceeds validation),
  `_apply_dry_run_sell_to_holdings`, `_record_dry_run_sell_close`,
  `_dry_run_sell_gross_net_pnl` and `_update_open_trades_after_dry_run_sell`;
  the journal row and commit/persist flow stay in the dispatcher so the
  sell behaviour is unchanged.
- Split `HistoricalRuleBacktester.run` (complexity 19 → 6) into
  `_select_replay_window`, `_close_signal_exits`, `_rank_entry_candidates`,
  `_open_backtest_positions`, `_apply_intrabar_exits` and
  `_close_remaining_positions`; cash flows through each phase explicitly so
  the replay order and next-bar execution semantics are unchanged.
- Burn down the informational mypy baseline (81 → 11 findings) by annotating
  loosely-typed attributes and locals on the money path: `self.performance`
  (`dict[str, Any]`), optional handles (`_conn`, `_psycopg`, `_vdevice`,
  `lock_file`, `tabular_predictor`), scan accumulators, and the reused tuning
  variables in `_clamp_ai_changes`/`_apply_ai_changes`. All `operator`, `index`
  and
  `return`-value classes are eliminated; the remaining 11 are `float(...)`
  calls already guarded by `try/except (TypeError, ValueError)`. Also fixes a
  latent `severity_rank.get` → `__getitem__` key lookup and adds the missing
  `return False` in `_maybe_partial_take_profit` (call site uses truthiness,
  so behaviour is unchanged).
- Remove the stale `train_trading_model_backup.py` and ignore `.scannerwork/`
  and `.github/copilot-instructions.md`.
- Rename the misspelled `src/data_preperation.py` module to
  `src/data_preparation.py` (test module and documentation references
  included).
- Stop tracking the hatch-vcs generated `src/_version.py`; it is written by the
  build hook and no runtime module imports it.
- Resolve `src/` imports through the repository root instead of per-file
  workarounds: removed the `sys.path.insert(0, ROOT)` hacks from `scripts/` and
  the duplicated `if __package__:` / `else` import branches from `src/`, which
  now uses absolute `from src.x import ...` throughout (relative imports only
  inside the package). Entry points were aligned accordingly: the
  `trading-bot` and `pnl-exporter` systemd units and the Raspberry Pi wrapper
  set `PYTHONPATH` and start `python -m src.<module>`, and the docs invoke
  scripts that import `src/` as `python -m scripts.<module>`. No editable
  install is required, because server and Pi deployments receive the code as a
  tarball without `.git`, where hatch-vcs versioning cannot run. The mypy
  `no-redef` exemption for the removed import pattern was dropped.
- Centralize Ruff configuration in `pyproject.toml` (excludes plus a
  cyclomatic-complexity gate at `max-complexity = 25`) so local `ruff check .`
  matches CI; existing hotspots carry `# noqa: C901` to freeze current
  complexity while preventing regressions.
- Fix the previously failing lint gate: sort imports, mark shebang scripts
  executable, and collapse nested `with` blocks in the cluster-starter and
  release scripts.
- Make CI tests more informative: drop `--maxfail=1` and report `src/`
  coverage (`--cov=src`, term-missing and XML).
- Skip the Hailo end-to-end experiment test when the optional `hailo-export`
  extra is absent, and add a dedicated CI job that installs the extra so the
  real train-to-ONNX path is still exercised. The slim test matrix installs no
  `torch`/`onnx`, so the test previously failed there while passing locally.

### Safety and rollout

- No entry/exit thresholds or PnL-guard behavior were changed by these
  diagnostics and analysis updates.
- Hailo support is preparation-only: no trading HEF is compiled, no cluster
  service is deployed, and the backend is not enabled by default.
- The historical replay is offline-only and does not change live trading
  behavior; its holdout results are not a profitability guarantee.
- The PnL consolidation and method splits are behavior-preserving refactors:
  exported metric values and trading decisions are unchanged, verified by the
  existing test suite.
- The import cleanup changes how the services are launched, not what they do:
  `python src/pnl_exporter.py` (a plain file path) no longer works because the
  module now uses relative imports, so the refreshed `trading-bot` and
  `pnl-exporter` unit files must be installed together with the code — an old
  unit combined with new code fails at startup. Both units already set
  `PYTHONPATH`, and `systemctl daemon-reload` is required after updating them.
- Run in dry-run/simulation first and compare results by `run_id` and
  `config_hash`; these reports do not guarantee profitability.
