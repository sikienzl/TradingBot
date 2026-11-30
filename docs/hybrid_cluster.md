# Hybrid cluster data path

The five modules in this guide come from the archived Hailo-8/K3s snapshot
(`archive/hailo8-k3s-hybrid-2026-11-08`) and are a **capability only**: nothing in
either release profile imports them, no service or timer starts them, and the
released tree configures none of their environment variables anywhere. They were
flattened out of the snapshot's `src/hybrid/` package into the guarded flat
layout - `src/hybrid_decision_gate.py`, `src/hybrid_transport.py`,
`src/hybrid_grpc_bridge.py`, `src/hybrid_monitoring.py` and
`src/hybrid_market_data_relay.py` - and the package's re-export `__init__.py` was
dropped, as for the tax calculator and the two safety stores, because the released
tree has no nested `src/` package to keep two import paths in sync.

Two optional dependencies stay optional and are in **no** requirements file, in
this repository or in the snapshot: `grpcio` and `prometheus_client`. Without
`grpcio` the relay keeps recording and skips each flush with a `flush_skipped`
event, and the RPC constructors fail fast with an explicit message; without
`prometheus_client` every metric is a `NullMetric` and a service keeps running.
`requirements-pi.txt` is unchanged, so a Raspberry Pi that follows it can import
the relay only as far as `websockets` allows and never reaches either optional
package. The relay reuses `src/kraken_websocket_v2.py` rather than carrying a
second Kraken client.

The snapshot's edge tier - `src/hailo/edge_filter_service.py`, `inference.py`,
`preprocessing.py` and `alert_exporter.py` - is **not** ported: it is the Hailo-8
worker side, and the released tree keeps Hailo inference behind
`src/inference_backend.py` instead. The snapshot's two infrastructure test modules
(`tests/test_hybrid_monitoring_scripts.py`, which asserts on
`scripts/rollout_hybrid_cluster.sh` and `scripts/install_monitoring_host.sh`, and
`tests/test_market_data_relay_storage.py`, which asserts on
`k8s/overlays/market-data-relay/`) are also **not** ported: none of those three
infra paths exists on `main`, where the cluster profile is `cluster-starter/` plus
`ansible/` over Docker. The snapshot's `HAILO8_ALERT_FALLBACK_MODE` legacy-JSONL
switch described below is likewise **not implemented** in any ported module - it
belonged to the unported edge service. The guide below is the snapshot's
`src/hybrid/README.md`, reproduced unchanged apart from these paragraphs.

---

# Shadow hybrid data path

The relay independently receives Kraken WebSocket ticks and sends rolling
snapshots to the edge over JSON-encoded gRPC. The edge processes new ticks and
forwards anomalies to the strategist over gRPC. For a local shadow run set
`GPT5_ENABLED=true` and `GPT5_SHADOW_MODE=true`: the strategist simulates a
VETO and makes no external LLM request. These services do not place orders.
gRPC is insecure and unauthenticated; use only a trusted isolated network.

## Per-symbol state and concurrency

The worker creates a separate `AnomalyDetector` and window for every pair in
`CRYPTO_PAIRS` (default `BTC/USD,ETH/USD`) while sharing one model instance.
An unconfigured pair is rejected before snapshot processing; configure every
relay pair on the worker. `get_metrics()["detector_buffer_stats"]` is now
keyed by pair, and `detector_alerts` is the sum across detectors. These
process-local windows start empty on worker restart. The legacy preprocessing
retains its previous timestamp behavior; `tick-window-v1` checks chronological
timestamps independently per pair. Equal timestamps remain permitted.

The gRPC snapshot lock serializes snapshot processing and watermark updates.
An additional async tick lock serializes direct WebSocket callbacks and
snapshot tick processing, including shared-model inference and alert delivery;
slow delivery therefore blocks other pairs. Locks are intended for one asyncio
event loop per worker, not concurrent OS threads or multiple event loops;
external callers must marshal work onto the worker's loop. No hardware thread
safety or cross-process synchronization is implied.

## Trading bot connection

**No connection to a running bot has been established or verified.** No
cluster or live process was inspected. The repository's `src/trading_bot.py`
has a separate, optional AI-copilot Hailo gate reading a configured JSONL
file, but it does not consume these gRPC strategist decisions. No running
connection, shared filesystem, or consumer has been verified. Other bot
Hailo/coprocessor features are separate.

## Legacy JSONL fallback

The default `HAILO8_ALERT_FALLBACK_MODE=fail_closed` deliberately differs from
the historical fallback: failed or unavailable strategist delivery rejects the
snapshot and blocks its pair. This avoids implying that a local file write
means the strategist received the alert. For the historical append-on-failure
behavior, explicitly set `HAILO8_ALERT_FALLBACK_MODE=legacy_jsonl` and
`HAILO8_ALERT_FALLBACK_PATH` to an existing writable file path. The historical
location was `/tmp/hailo_alerts.jsonl`; an operator may configure that path
explicitly when appropriate. No parent directories are created. To feed the
optional bot gate, its `AI_COPILOT_HAILO_ALERTS_FILE` must refer to the same
file on a genuinely shared filesystem; enabling the fallback does not establish
or verify that connection.

Legacy mode appends the original alert payload as one JSON line when gRPC is
unavailable or fails. A successful local append allows a snapshot ACK but does
**not** confirm strategist delivery, bot consumption, or durable storage. A
timed-out gRPC call may already have reached the strategist, so fallback may
duplicate delivery across consumers. `alert_forward_failed` or
`alert_forward_unavailable` and `alert_fallback_written` expose this condition.
File-write failure is logged and counted as `alert_fallback_failed` and fails
closed. Configure `fail_closed` explicitly for shadow validation.

## Failure semantics and limits

* A successful snapshot ACK means processing completed, not that hardware
  inference ran. `inference_enabled=false` indicates pass-through; the relay
  records `flush_inference_disabled` and warns.
* Invalid ticks are rejected before processing; failures and rejections are
  logged and exposed in service event metrics. A transport failure may have
  occurred after server-side processing; the relay does not automatically retry.
  The WebSocket callback continues, and rolling windows may lose ticks during
  a prolonged outage. Sequence gaps are logged and counted, not recovered.
* Sequence watermarks are bounded, process-local and non-durable; restarts,
  evictions and new stream IDs can replay ticks. Legacy unsequenced snapshots
  are not deduplicated.
* If tick processing, alert delivery, or cancellation has uncertain side
  effects, the edge blocks that pair until restart and rejects later windows.
  A restart clears the block and watermarks; reconcile first. Alert delivery
  failures are not queued. Only the explicit legacy mode attempts a JSONL
  fallback; a successful append does not block the pair.
* `flush_failed`, `flush_rejected`, `snapshot_invalid_tick`,
  `snapshot_sequence_gap`, `snapshot_tick_failed`, `snapshot_cancelled`,
  `alert_forward_failed` and `alert_forward_unavailable` are event types in
  the respective `trading_hybrid_*_events_total` metrics. Consult logs for
  details. Metrics are process-local and do not provide durable audit history.

The local integration test uses synthetic ticks, stubbed detector output and
loopback gRPC. It does not validate Hailo hardware, a real model, exchange
connectivity, cluster networking, an external LLM, or bot execution.

---

## Ported scope

| Module | Layer | Role |
| --- | --- | --- |
| `src/hybrid_decision_gate.py` | 0 | Anomaly-alert threshold gate; returns a `call_gpt5` marker only |
| `src/hybrid_monitoring.py` | 0 | Optional Prometheus metrics, `NullMetric` fallback |
| `src/hybrid_transport.py` | 1 | JSON payload contracts for ticks, snapshots, alerts, decisions, acks |
| `src/hybrid_grpc_bridge.py` | 1 | Optional gRPC servers/clients over those payloads |
| `src/hybrid_market_data_relay.py` | 2 | Kraken tick windows pushed to the edge tier |

The gate is not wired into the decision pyramid and cannot approve or veto a
trade; it returns a dictionary that no released caller consumes. Per the
repository rules, hard risk guardrails and the kill switch stay independent of
any hybrid signal, and nothing here may bypass a technical or risk gate.
