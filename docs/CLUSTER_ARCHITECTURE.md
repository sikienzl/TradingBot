# CM5 Cluster Architecture

The cluster is an optional deployment profile, not a dependency of the bot.
The bot remains usable on a single Raspberry Pi without Hailo hardware or any
cluster services. The currently documented cluster trading workload is a
simulation/shadow deployment; it is not approved or validated for live trading.

Each `v*` tag publishes three release packages, one per deployment profile: the
CM5 cluster archive (`trading-cluster-<version>.tar.gz`), the single-Pi archive
(`trading-bot-pi-<version>.tar.gz`) and the local x86-64 archive
(`trading-bot-x86_64-<version>.tar.gz`). The last one is a workstation/server
runtime and research profile; it is not the "future x86 worker" in the topology
below, is not part of the deployed cluster, and must not become a runtime
dependency for the Pi or the cluster.

## Hardware and observed topology

The Sipeed NanoCluster carrier hosts two Raspberry Pi Compute Module 5 (CM5)
modules. During a read-only inspection on 2026-11-25, the nodes reported the
following hostnames:

| Node | Observed role and hardware |
|---|---|
| `rasp-clu-01` | Bot/paper host. Runs the restricted Hailo SSH tunnel, paper dashboard, public-market recorder, PostgreSQL and paper/shadow containers. |
| `rasp-clu-02` | Hailo inference host. Runs `trading-hailo-dryrun.service` on localhost. `hailortcli scan` detected Hailo device `0001:01:00.0`; PCI enumeration identified a Hailo-8 (`1e60:2864`). |
| Future x86 worker | Not provisioned. Intended for CatBoost/ONNX training, AutoResearch, and the x86-64 Hailo Dataflow Compiler (DFC). It is not currently part of the deployed topology. |

The repository deliberately records hostnames, not the private-LAN addresses
behind them. This project is published, so a node address in prose is the same
disclosure as one in a unit file, and `scripts/check_deployment_config.py`
rejects both. Resolve an address from the operator's own hosts file or Ansible
inventory instead, and keep it out of Git. Do not put credentials, SSH keys,
bearer tokens, or production inventories in Git either. The generic
`cluster-starter/` Ansible project has example master/worker placeholders; it
does not establish that the live nodes are configured as K3s master and worker.

```mermaid
flowchart LR
    Kraken[Kraken public market API]
    X86[Future x86 worker<br/>Training / AutoResearch / Hailo DFC]
    subgraph NanoCluster[Sipeed NanoCluster carrier]
        subgraph BotNode[CM5 rasp-clu-01]
            Bot[Trading bot<br/>paper / shadow]
            Tunnel[Restricted SSH tunnel<br/>localhost:18001]
            Ops[Dashboard · recorder<br/>PostgreSQL / analytics]
        end
        subgraph HailoNode[CM5 rasp-clu-02]
            API[Hailo inference service<br/>127.0.0.1:18001]
            NPU[Hailo-8 over PCIe]
            API --> NPU
        end
    end
    Kraken -->|HTTPS 443| Bot
    Bot -->|HTTP via localhost tunnel| Tunnel
    Tunnel -->|SSH port forward| API
    X86 -. validated HEF + metadata .-> HailoNode
    X86 -. CBM / ONNX + metadata .-> BotNode
```

## Responsibilities

| Component | Responsibility | Important boundary |
|---|---|---|
| `.74` bot/paper host | Runs isolated paper/shadow workloads and operational services. The observed `trading-hailo-shadow-dryrun` container uses `DRY_RUN=true` and simulated data according to the runbook. | Exchange credentials and order execution stay on the bot side; the inference host does not need Kraken trading credentials. Enable the shared PostgreSQL execution lease before allowing another node to own the same account, and enable the shared safety store so both nodes share one guardrail state and one kill switch. |
| `.75` Hailo host | Serves local Hailo-8 inference using `trading-hailo-dryrun.service`, bound to `127.0.0.1:18001`. | Hailo is an optional accelerator backend. The running service and shadow workload are not evidence of live-trading readiness. |
| Future x86 worker | Produces candidate models, runs chronological/Walk-Forward evaluation and AutoResearch, and compiles Hailo-compatible ONNX to `.hef` with DFC. | No x86 worker or automated promotion path was observed. It must not place orders or become a runtime dependency for a Pi. |

The intended inference fallback is Hailo, then local CPU CatBoost/ONNX, then
rules-only. `src.inference_backend.build_tabular_predictor` implements that
order: with `TABULAR_MODEL_BACKEND=hailo` it wraps the remote Hailo predictor in
`src.inference_fallback.TabularInferenceFallback`, which retries on the local CPU
CatBoost predictor when the Hailo service is unreachable, returns an invalid
prediction, or the Hailo package/device is missing, and finally returns a HOLD
prediction with `backend=rules_only` when the CPU model is also unavailable. The
selected backend and every fallback are logged. With
`TABULAR_MODEL_BACKEND=catboost` only the CPU predictor is loaded and a missing
model simply means rules-only. A rules-only result never turns into a BUY, and
the hard risk guardrails are evaluated independently afterwards. The CI
`Inference fallback matrix` job runs that matrix with no Hailo package, device or
model files installed; continuous readiness probing of the target-cluster Hailo
service is still an operator task.

## Network, services, and ports

| Port / protocol | Use | Exposure |
|---|---|---|
| TCP 22 / SSH | Restricted tunnel from `.74` to `.75`. | Limit the tunnel key to port forwarding to `127.0.0.1:18001`; verify and pin the host key. |
| TCP 18001 / HTTP | Hailo inference API. | The service binds to loopback on `.75`; the bot reaches its own loopback through the SSH forward. Do not expose it directly to the LAN or Internet. |
| TCP 443 / HTTPS | Public Kraken market endpoints and any explicitly configured external API. | Outbound only as required; paid APIs are optional. |
| TCP 6443 / K3s API | Optional generic cluster-starter K3s control plane. | Only if K3s is enabled; allow only controller/worker traffic. Required CNI traffic depends on the selected K3s/CNI configuration. |
| TCP 9100 | Optional Prometheus node-exporter scrape target. | Restrict to the monitoring host. |
| TCP 9090, 9200 | Prometheus and the PnL exporter in the repository's monitoring configuration. | Bind/firewall according to the chosen host deployment; not required by the bot. |
| TCP 5432 | Optional PostgreSQL analytics. | The cluster starter defaults PostgreSQL to loopback. Remote access is opt-in and must use a narrow client CIDR and separately secured transport. |
| TCP 8443 / HTTPS | Optional authenticated paper dashboard. | Restrict to approved private/VPN client networks as described by `ansible/README.md`. |

Observed user services on `.74` included `trading-hailo-tunnel.service`,
`public-market-recorder.service`, and `public-paper-dashboard.service`. Running
containers included the paper dashboard, market recorder, PostgreSQL, a paper
analytics bot, and `trading-hailo-shadow-dryrun`. On `.75`,
`trading-hailo-dryrun.service` was active. These are inspection-time facts;
service state can change. Service definitions are in `deploy/`, and the generic
infrastructure starter is in `cluster-starter/`.

Monitoring on the inspected cluster is partial: no Prometheus or PnL/
operational-health exporter was listening on `.74`, so the `trading_market_data_*`
rules that cover the recorder directory never evaluate there. The recorder is the
only Kraken WebSocket v2 source feeding the training snapshots, so
`scripts/check_recorder_health.py` (`src.recorder_watch`) watches it from an
operator workstation over one read-only SSH connection as the `trading` service
user, with `deploy/recorder-watch.service`/`.timer` as workstation `systemd --user`
units. Nothing is installed on the cluster nodes for this, and the host is an
operator setting rather than a repository default. Installing a monitoring host
on the cluster remains an operator decision; see
[Monitoring](MONITORING.md#market-recorder-watch).

K3s is not a requirement for the observed Hailo tunnel path. The starter
explicitly does not provide a Hailo Kubernetes device plugin, device scheduling,
HA, or a trading-bot deployment. Docker and K3s containerd are separate runtimes.

## Model artifacts and synchronization

- `.75` needs a compatible compiled `.hef` and its matching `metadata.json`.
  The current shadow runbook stores these under
  `~/trading-hailo-dryrun/model/`; paired releases can instead use
  `/opt/trading-models/active/hailo/`.
- The `.74` CPU path uses CatBoost and its matching metadata under
  `/opt/trading-models/active/cpu/` when following a paired release. Rules-only
  operation must remain possible without either artifact.
- The cluster source archive bundles no trained model: `model/` is not tracked in
  the repository, so a node starts on rules-only signals until an operator places
  artifacts. If a model directory is ever tracked again,
  `.github/scripts/cluster_release.py` builds it only after
  `src.model_provenance` accepts its `metadata.json`, so a model that
  `scripts.manage_model_release` could never promote cannot reach a node.
  The channel that installs such artifacts is a required archive member:
  `src/file_integrity.py`, `src/model_release.py`, `src/model_release_bundle.py`,
  `scripts/manage_model_release.py` and `scripts/fetch_model_release.py` are
  checked into every cluster archive, so a node can validate, install and roll
  back a release without a repository checkout. `scripts/pack_model_release.py`
  ships but is not required, because publishing belongs to the x86-64 worker that
  builds a candidate, not to a node.
- The Hailo trainer exports ONNX and metadata; compatible x86-64 DFC compilation
  to `.hef` remains a separate operator step. Train CatBoost with
  `--feature-contract hailo` from the exact same input data to produce the CPU
  fallback.
- `scripts.manage_model_release` verifies paired feature/label contracts and
  training-data hashes, requires validation results and training provenance on
  both sides, publishes immutable versioned directories with
  checksums and the full per-side validation reports in `manifest.json`, and
  atomically switches the `active` symlink. Rollback validates
  the old checksums before activation. `validate` re-checks a stored release's
  manifest, contract agreement and artifact checksums and prints both sides'
  validation reports without touching `active`, so each node can confirm what it
  is about to run. The supported transfer is a model bundle: on the x86-64 worker
  `scripts.pack_model_release` publishes one validated release as a deterministic
  `trading-model-<release-id>.tar.gz` plus a SHA-256 sidecar (published as extra
  assets of the normal `v*` bot release), and on each node
  `scripts.fetch_model_release` verifies the archive against its sidecar, rejects
  unexpected members, traversal paths, non-regular members and a manifest that is
  not a paired release before writing anything, then stages the artifacts and
  moves them into `releases/<release-id>` only after every checksum has been
  re-checked on disk. Installing never moves the `active` symlink - activation is
  the separate `rollback` step, or `--activate` on the fetch command. The promoter
  itself does not transfer files across the network.
- Which release a node is running is readable per host: set
  `TRADING_MODEL_RELEASE_ROOT` to that node's release root and
  `src.model_release.read_active_release` reports the active release ID, feature
  contract, feature tuple, training-data hash and per-artifact checksum
  verification without changing anything. The bot logs that state at startup and
  `scripts.export_operational_health` publishes it as gauges, so the monitoring
  node reads its own host's release tree read-only and never follows a network
  path. The variable is unset by default; a node that does not use paired
  releases publishes no release gauge and cannot match the release alerts.
- Promotion is gated on a fresh `GO` scorecard verdict
  (`src.scorecard_gate`): the CLI reads
  `results/scorecards/latest_status.json`/`latest_status.env` relative to its
  working directory and refuses without a recent `GO`. On the cluster that
  marker comes from the `scorecard.timer`/`scorecard-status.timer` units, which
  the inspected `.74`/`.75` topology does not currently run - install them on the
  host that promotes, or promote with `--no-require-go-verdict` deliberately.
  `rollback` is never gated, so reverting to a known-good release stays possible
  after a `NO-GO`.
- Keep the previous known-good release directory. Target-device HEF loading,
  simulation/shadow evaluation, and explicit operator approval are still
  required before live use.

## Cluster execution ownership

The bot always holds a process-local non-blocking lock. That lock does not
coordinate the two CM5 hosts. Before enabling more than one candidate execution
node for a Kraken account, configure all candidates with
`TRADING_CLUSTER_EXECUTION_LEASE_ENABLED=true`, the same
`TRADING_CLUSTER_EXECUTION_LEASE_DATABASE_URL`, and a stable
`TRADING_EXECUTION_ACCOUNT_ID`. They then contend for a PostgreSQL session
advisory lock scoped to that account; the holder verifies the session lock
before each live order. The lease is optional and is not needed by the
single-Pi release. If PostgreSQL is unavailable or ownership cannot be
verified, cluster live execution must stop rather than fall back to local-only
locks. Validate this behavior against the actual shared database before
enabling a second execution process.

The lease decides *who* may execute; it does not share the guardrail state, so a
loss streak that stopped one node left the other node's budget untouched and a
kill switch latched on one host did not stop the other. Setting
`TRADING_CLUSTER_SHARED_SAFETY_ENABLED=true` closes that gap.
`src/shared_safety_store.py` selects its backend once from
`src/shared_safety_config.py`: a cluster node with the lease enabled uses
`PostgresSafetyBackend` on the same `TRADING_CLUSTER_EXECUTION_LEASE_DATABASE_URL`
and the `trading_safety` schema of `src/trading_safety_store.py`, while a single
node keeps the host-local `TRADING_RISK_STATE_FILE`/`TRADING_KILL_SWITCH_FILE`
pair through `LocalFileSafetyBackend`. The daily anchor, loss streak, hourly BUY
budget, re-entry cooldowns, the persistent kill switch and the in-flight order
reservation then live in `safety_risk_v1`, `safety_kill_switch_v1` and
`safety_orders_v1`, scoped by account, venue and mode - so a paper run on either
node can never move live state.

Every read must be present, readable, fresher than
`TRADING_CLUSTER_SHARED_SAFETY_MAX_AGE_SECONDS` and free of an unresolved
reservation before it is used, and every write is a bounded compare-and-set on the
risk revision. Immediately before an order the bot runs `preflight_order()`: kill
switch first (an unreadable switch counts as active), then the state, then the
entry guardrails, and only then a committed reservation. There is no fallback in
either direction. A cluster node with the feature enabled refuses to start in live
mode when the store is unreachable or its state is missing, stale or unreadable,
and it stops placing orders if the store is lost later; `psycopg` is not a
Raspberry Pi dependency, so a missing driver is reported as a store outage rather
than silently selecting the local files. `src/shared_safety_health.py` writes
`results/shared_safety/latest_status.env` for monitoring and
`scripts/check_live_staging_readiness.py` probes the same eight conditions.

Bring the store up once per cluster before the first node starts with the feature
enabled, then seed it from the reconciled local state of the node that already
trades. `scripts/manage_shared_safety_store.py` is the operator entry point and
never contacts the exchange:

```sh
.venv/bin/python -m scripts.manage_shared_safety_store.py init
.venv/bin/python -m scripts.manage_shared_safety_store.py seed
.venv/bin/python -m scripts.manage_shared_safety_store.py status
.venv/bin/python -m scripts.manage_shared_safety_store.py latch --reason "operator halt"
```

`seed` refuses when the store already holds state, so it cannot replace live
cluster state, and `init` is one-way: turning the feature off returns a node to
its local files and leaves the tables in place. Rollback is therefore
configuration-only - unset `TRADING_CLUSTER_SHARED_SAFETY_ENABLED` on every node
and each host is back to its own files, with the shared switch no longer
authoritative. This is implemented and covered by tests, and it is **not enabled
on either inspected node**: neither node has the feature set, the schema has not
been created there, and the PostgreSQL-backed integration tests stay skipped
without a reachable database. Treat the cluster behaviour as implemented but not
yet exercised in production until it is validated against the actual shared
database.

The append-only research news store (`data/research_news_items.jsonl`) is also a
host-local file: it is written only by the node that runs
`scripts/fetch_research_signal.py` and is read through the
`integration.news_store_path` entry of the signal file. Sharing the signal
directory read-only is enough for another node to replay the same per-item
history; there is no cross-node write coordination for the store.

Inspection found no `research-signal` unit, timer or cron entry on either node, so
neither file was being produced there and the only signal on disk was months old -
which the bot treats as no signal at all, and which an enabled news veto reports as
`no_fresh_news`. Until a node takes ownership, the fetch runs on the operator
workstation as the `systemd --user` pair `deploy/research-fetch.service`/`.timer`,
and `deploy/research-watch.service`/`.timer` (`scripts/check_research_signal_health.py`,
`src.research_watch`) probe the resulting signal and news store an hour later over
one read-only SSH connection when `TRADING_RESEARCH_SSH_TARGET` names a host. These
are workstation units: nothing is installed on the cluster nodes for them, and
whichever node eventually runs its own fetch must be the single writer for its
store. See [Research signal watch](MONITORING.md#research-signal-watch).

Retention for that store, for the verdict history
(`results/scorecards/verdict_history.jsonl`) and for the fill reconciliation pass
history (`results/fill_reconciliation/pass_history.jsonl`) is repository code
(`src/jsonl_retention.py`, applied by `scripts/prune_jsonl_stores.py`) and is
installed as `jsonl-retention.timer` on the single-Pi profile. The inspected
cluster has no such unit, so all three files still grow there until an operator
installs it. The pruner rewrites a store in place under the same host-local
`flock` its writer uses and keeps the file inode, which protects a concurrent
appender on that host but coordinates nothing across nodes. Therefore exactly one
node per store may run the timer - the node that owns the file - and a second node
pruning the same store can only duplicate work or race the lock. Nothing in the
cluster path requires retention: `TRADING_JSONL_RETENTION_ENABLED=0` keeps the
previous append-only behaviour, and each pass keeps a rotating
`<store>.bak-<UTC stamp>` copy for rollback.

The durable risk-state file (`TRADING_RISK_STATE_FILE`) and the kill-switch
marker are host-local files, not cluster services. With the shared safety store
disabled - the current state on both inspected nodes - each node therefore keeps
its own daily-loss budget, loss-streak pause, hourly BUY budget and re-entry
cooldowns, and an uncertain order outcome or an unwritable risk-state file only
latches that node's marker, so run exactly one candidate execution node per
account. `TRADING_CLUSTER_SHARED_SAFETY_ENABLED=true` moves that state and the
switch into the safety schema of the lease database, which is the implemented
answer described in **Cluster execution ownership** above; it is not enabled on
either node yet, so treat it as available rather than in use.

Fill reconciliation (`src.fill_reconciliation`) is likewise host-local and belongs
to the node that owns the account: the bot pass reads that host's journal and the
`fill-reconciliation.timer` unit writes its marker under the deployment root
(`results/fill_reconciliation/`), which the operational-health exporter on the same
host publishes. The pass history that dates a mismatch
(`results/fill_reconciliation/pass_history.jsonl`, `src.fill_reconciliation_history`)
is written and read in the same host-local way and its `flock` is a host lock.
There is no cross-node coordination and no shared report store, so
only the execution owner should run the timer - a second node reconciling the same
account duplicates private Kraken calls without adding coverage. A `DRY_RUN=true`
workload such as the observed `.74` shadow container is skipped by design because a
paper journal has no exchange side, so the inspected cluster currently exercises
none of this path; validating it against a live account remains an operator step.

Per-decision inference backend counters (`src.inference_decision_stats`) are also
host-local: the bot that runs the analysis path writes
`results/inference/backend_stats.json` under its own deployment root and the
operational-health exporter on the same host publishes the backend mix. That is
the cluster signal for a quiet `hailo -> cpu -> rules_only` fallback, because the
observed cluster has no Hailo readiness probe; the counters describe the node
that wrote them and are never shared or merged across nodes. A node that runs no
analysis path publishes no counters, and the exporter reports
`trading_inference_stats_present=0` for it rather than an empty mix.

The active model release is likewise read per host. `TRADING_MODEL_RELEASE_ROOT`
points at that node's own release tree, `src.model_release.read_active_release`
re-verifies the `active` release's manifest and artifact checksums, and the
operational-health exporter on the same host publishes
`trading_model_release_present`, `trading_model_release_artifacts_ok`,
`trading_model_release_features` and `trading_model_release_age_seconds`. Because
each node reads only its own filesystem, a release that was synchronized to one
node but not the other shows up as a different release ID or a failed
verification on the node that is behind; there is no shared release store and no
cross-node release comparison. The variable is unset by default, so a host that
never promotes paired releases publishes `trading_model_release_enabled=0` and
cannot match either release alert.

## Single-Pi boundary

The CM5 cluster is optional. The Raspberry Pi release can run the rules-based
bot, local state, and scorecard as a standalone service without a Hailo-8,
`hailo_platform`, SSH tunnel, K3s, PostgreSQL, or second worker. CatBoost is an
optional local backend. Missing hardware or model dependencies must not prevent
rules-only startup. See [Pi deployment](DEPLOYMENT.md#raspberry-pi-4-without-hailo)
and the [architecture audit](ARCHITECTURE_AUDIT.md).

## Superseded cluster topology in git history

An earlier cluster design is preserved but no longer developed. The branch
`feature/hailo8-k3s-hybrid` carried a K3s/Kustomize topology (`k8s/base/` plus
per-service overlays for the Hailo worker, market-data relay, cloud strategist,
analytics writer, Postgres and a trading dashboard) and a nested `src/` package
layout (`src/data/`, `src/models/`, `src/utils/`, `src/hybrid/`, `src/hailo/`,
`src/cloud/`, `src/dashboard/`, `src/autoresearch/`). It diverged from `main` at
`e85cf31` (2026-07-06) and stopped at `9303ebb` (2026-11-08, CI green) with 151
commits that `main` never contained.

`main` deliberately keeps the flat `src/` module layout enforced by
`tests/test_architecture.py` (layer table plus line ceilings), and replaces the
K3s manifests with `cluster-starter/` and `ansible/`. The two layouts cannot be
merged: 50 files were rewritten on both sides since the merge base, and a trial
merge (`git merge-tree`) reports 145 conflicted paths. The branch ref was
therefore removed on 2026-11-29 and replaced by the annotated tag
`archive/hailo8-k3s-hybrid-2026-11-08`, which points at the same commit. Nothing
in that tree is installed by either release profile, and the tag triggers no
release: `release.yml` only matches `v*`.

Pushing that tag did run the archived commit's own `ci.yml`, which at the time
triggered on every push. Its lint and unit-test jobs passed; the wheel-build job
failed because `hatch-vcs` cannot derive a version from a tag named
`archive/hailo8-k3s-hybrid-2026-11-08`. That is expected and inert: no release,
no artifact, and the tag is not reachable from `main`, so `git describe` on the
released profiles never sees it and version resolution stays at the `v*` tags.
The slash also keeps the name out of the version namespace on purpose.

The snapshot's capability candidates have now all been evaluated. Six were
ported, listed below; the rest are excluded on purpose and are not open work.
The snapshot also carries ~9 MB of `model/hailo_prefilter/` artifacts and
lint-output scratch files that must not be ported.

Six candidates have since been ported. The bloom filter now lives in the
released tree as `src/bloom_filter.py`, flattened into the guarded `src/` layout
and assigned layer 0 in `tests/test_architecture.py` because it imports nothing
from `src`. The German FIFO tax calculator was flattened the same way, from the
snapshot's `src/utils/german_tax_calculator.py` to `src/german_tax_calculator.py`,
also layer 0; its 16-line re-export shim `src/tax_calculator.py` was dropped
because the released tree has no `src/utils/` package to keep two paths in sync.
That port is the only one that is not a byte-identical copy: the arithmetic, FIFO
cost basis and report text are unchanged, but the typing was modernised to pass
the released ruff and mypy configuration, and `get_tax_report()` still ignores its
`year` argument exactly as the snapshot did. `scripts/rules_comparison.py` and its
guide `docs/rules_comparison.md` were ported at their original path, because the
`src/` layering guard scans `src/*.py` only and this script is a subclass of
`CryptoTradingBot`, which is layer 2. The two PostgreSQL safety stores were
flattened out of the snapshot's `src/trading_safety/` package into
`src/trading_safety_store.py` and `src/dry_run_safety_store.py`, byte-identical,
with the package's re-export `__init__.py` dropped and both assigned layer 1 next
to the other persistence services; their guide is `docs/trading_safety_store.md`.
The Kraken WebSocket v2 tick recorder was ported at its original path as
`src/kraken_websocket_v2.py` with its archived test module, assigned layer 1, and
its guide is `docs/tick_recording.md`. It is the first port that needs a new
dependency: `websockets==16.0` is pinned in `requirements.txt` and installed by
the CI test job, and is deliberately absent from `requirements-pi.txt`. Its
snapshot `_handle_message` reached cyclomatic complexity 18 against the repo limit
of 10, so its dispatch is split into six helpers; the validation order, the
discarded-entry rules, the exception types and the emitted ticks are unchanged.
The last candidate is the whole `src/hybrid/` package, flattened into
`src/hybrid_decision_gate.py`, `src/hybrid_transport.py`,
`src/hybrid_grpc_bridge.py`, `src/hybrid_monitoring.py` and
`src/hybrid_market_data_relay.py` (layers 0, 1, 1, 0 and 2) with its `__init__.py`
re-export shim dropped. The bodies are verbatim apart from four gate-forced
deviations: PEP 695 generics, `logger.exception` with lazy arguments instead of
`exc_info=True`, one `# noqa: BLE001`, and a completed `ImportError` fallback list
that also binds `start_http_server = None`. Its guide is
`docs/hybrid_cluster.md`. `grpcio` and `prometheus_client` stay optional and are
in no requirements file, here or in the snapshot, so the relay records
`flush_skipped` without a transport and every metric degrades to `NullMetric`.
The snapshot's edge tier (`src/hailo/edge_filter_service.py`, `inference.py`,
`preprocessing.py`, `alert_exporter.py`) is not ported - the released tree keeps
Hailo inference behind `src/inference_backend.py` - and the package's two
infrastructure test modules are dropped because
`scripts/rollout_hybrid_cluster.sh`, `scripts/install_monitoring_host.sh` and
`k8s/overlays/market-data-relay/` do not exist on `main`.
All six ports were capability only when they landed. Since 2026-12-24 one of
them is wired on purpose: `src/trading_safety_store.py` is the PostgreSQL
backend of `src/shared_safety_store.py`, the cluster shared safety store, and it
is imported lazily so a node without `psycopg` still imports the coordinator and
blocks new orders instead of falling back to host-local files. Nothing calls
`src/bloom_filter.py`,
`src/german_tax_calculator.py`, the dry-run store, `src/kraken_websocket_v2.py` or any
hybrid module, and the Pi archive and the cluster image do not stage
`scripts/rules_comparison.py` (each copies an explicit `scripts/` list), so no
other released runtime behaviour changes. The x86-64 archive does stage that script and
its sibling report scripts, which is a research-only workstation path and still
not a deployed service. The stores, the tick recorder and the five hybrid modules
do travel with all three profiles
because each stages every `src/*.py`, but psycopg and websockets are not
Raspberry Pi dependencies (`requirements-pi.txt` omits both), so importing them on
a Pi is a `ModuleNotFoundError` and they stay unused there; the relay is one more
such case, because it imports the tick recorder and therefore `websockets`. The
two remaining hybrid dependencies are guarded in code rather than in a
requirements file: `src/hybrid_grpc_bridge.py` sets `grpc = None` when `grpcio` is
missing and its constructors then raise, and `src/hybrid_monitoring.py` swaps every
metric for `NullMetric`. The CI test job
installs `psycopg[binary]` and `websockets` only so their tests run; it installs
neither `grpcio` nor `prometheus_client`, so the hybrid tests exercise exactly the
degraded paths a Pi would see. In particular
the snapshot's comparison container on cluster Node 1 is not restored, and the
Hailo→Strategist duplicate suppression the bloom filter served there is not
restored either.

Nothing from the snapshot is left unexamined. The parts that were not ported are
excluded deliberately, not deferred:

- `src/hailo/edge_filter_service.py`, `inference.py`, `preprocessing.py` and
  `alert_exporter.py`. The cluster profile keeps Hailo inference behind
  `src/hailo_service.py` and `src/inference_backend.py` with the
  `hailo` -> CPU CatBoost/ONNX -> `rules_only` fallback order; the snapshot's
  edge tier would be a second, uncoordinated Hailo path.
- `HAILO8_ALERT_FALLBACK_MODE`, the legacy-JSONL alert switch in that tier's
  README. It has no implementation on `main` and is not a supported option.
- The hybrid package's two infrastructure test modules, which drive
  `scripts/rollout_hybrid_cluster.sh`, `scripts/install_monitoring_host.sh` and
  `k8s/overlays/market-data-relay/`. None of those exist on `main`; cluster
  delivery here is `cluster-starter/` plus `ansible/` over Docker.
- The K3s/Kustomize manifests and the nested package layout, including the three
  re-export shims (`src/tax_calculator.py`, `src/trading_safety/__init__.py`,
  `src/hybrid/__init__.py`) that only that layout needs.
- The `model/hailo_prefilter/` binaries and lint scratch files. Cluster model
  artifacts follow the paired, versioned `.cbm`/`.onnx` plus `.hef` contract in
  the model-artifacts section above.

`tests/test_capability_modules_inert.py` now pins the capability-only claim: no
other `src/` module imports or names any of the ten ported modules, the hybrid
modules import only each other along the documented edges, no `deploy/` unit
`ExecStart` launches one, no file under `scripts/`, `ansible/` or
`cluster-starter/` references one, and `grpcio` plus `prometheus_client` stay out
of every requirements file. Enabling any of these capabilities on the cluster is
therefore an explicit change to that guard, the layer table in
`tests/test_architecture.py` and both architecture documents.

## Related runbooks

- [Server and current shadow deployment](../SERVER_README.md#current-cluster-shadow-deployment)
- [Generic CM5/K3s infrastructure starter](../cluster-starter/README.md)
- [Deployment profiles](DEPLOYMENT.md)