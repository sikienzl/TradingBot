# Trading safety stores (PostgreSQL)

Both modules come from the archived Hailo-8/K3s snapshot
(`archive/hailo8-k3s-hybrid-2026-11-08`, `src/trading_safety/`) and are byte-identical
to it. The snapshot kept them in a package with an `__init__.py` that re-exported 13
names; the released tree has no `src/trading_safety/` package and
`tests/test_architecture.py` scans `src/*.py` only, so the two modules are flattened
to `src/trading_safety_store.py` and `src/dry_run_safety_store.py` and the re-export
`__init__.py` is dropped. Import from those two modules. The snapshot's `README.md`
covered `store.py` only; the **Dry-run snapshot store** section below is new, because
the snapshot never documented `dry_run_store.py`.

Both are persistence building blocks, **not order execution systems**. Neither
submits an order. `src/dry_run_safety_store.py` is still called by nothing in the
released tree; `src/trading_safety_store.py` became the PostgreSQL backend of
`src/shared_safety_store.py` on 2026-12-24 - see
[Cluster shared safety store](#cluster-shared-safety-store-wired-since-2026-12-24)
below. They use the psycopg 3 dependency that `requirements.txt` already pins
(`psycopg[binary]==3.2.9`); psycopg is **not** in `requirements-pi.txt`, so a Pi
installation that follows that file cannot import either module directly. The
coordinator imports it lazily for exactly that reason.

## TradingSafetyStore

This is a persistence building block, **not an order execution system**. It
submits nothing; since 2026-12-24 the bot reaches it only through
`src/shared_safety_store.py`. It uses the existing psycopg 3
dependency. Provide a factory that creates a **new, idle, non-autocommit**
connection to a dedicated trusted schema, and call `initialize()` explicitly
before use. The factory must not set up a transaction; configure the schema in
connection options, for example `options="-c search_path=trading_safety"`.
Create that schema and grant permissions separately. Restrict its `search_path`
and write privileges to trusted principals. Initialization creates the four v1
tables transactionally; it is not a migration or schema compatibility check.

### Public API

Import from `src.trading_safety_store`:

* `Scope(account: str, mode: Mode, venue: str)`; `Mode` is `LIVE`, `PAPER`
  or `SIMULATION`. Every key is scoped to all three fields.
* `OrderIntent(client_id, symbol, side: Side, quantity: Decimal,
  limit_price: Decimal | None = None)`; `Side` is `BUY` or `SELL`. A missing
  limit price means market. Quantities/prices are strictly positive finite
  Decimals. Persist a unique client ID before any network call.
* `Fill(execution_id, quantity: Decimal, price: Decimal)` identifies an
  execution uniquely within the scope; duplicate identical data is idempotent.
* `TradingSafetyStore(connect)` exposes:
  * `initialize() -> None`
  * `missing_tables() -> list[str]`
  * `create_intent(scope, intent) -> Order`
  * `get_order(scope, client_id) -> Order`
  * `transition(scope, client_id, expected_version, status,
    exchange_id=None) -> Order`
  * `record_fill(scope, client_id, fill) -> Order`
  * `recovery_orders(scope) -> list[Order]`
  * `save_risk(scope, state: dict, expected_version: int) -> RiskSnapshot`
  * `load_risk(scope) -> RiskSnapshot`
  * `activate_kill_switch(scope, reason: str, now: str) -> KillSwitchRecord`
  * `clear_kill_switch(scope, reason: str, now: str) -> KillSwitchRecord | None`
  * `load_kill_switch(scope) -> KillSwitchRecord | None`
* `Order` contains scope, intent, status, exchange ID, cumulative filled
  quantity and version. `RiskSnapshot` has version and JSON-object state.
  Risk version 0 creates; later updates require the current version. This is
  optimistic concurrency control, not a historical snapshot log.

Each method owns one transaction and closes its connection. Errors are explicit:
`DatabaseError` wraps psycopg errors, `Conflict` signals duplicate identifiers,
conflicting fill replay or stale versions, `NotFound` signals missing data, and
`InvalidTransition` signals a forbidden order state. Validation also raises
`ValueError`/`TypeError`. Failed commits or connection closes may have an
**ambiguous commit outcome**: read back by stable ID and reconcile; never
assume rollback or generate a new ID. Do not retry sends blindly.

### State and recovery contract

States are `INTENT -> SUBMITTING -> OPEN`, with `UNKNOWN` for uncertain
submission/order status, plus `PARTIALLY_FILLED`, `FILLED`, `CANCELED`,
`REJECTED`. Record `SUBMITTING` and wait for its commit **before sending**;
after any crash, a `SUBMITTING` order may already have reached the exchange.
The store does not submit anything or prevent a caller from bypassing this
protocol. `OPEN` requires an immutable exchange ID. Explicit transitions use
row locks and version checks. `FILLED` and `PARTIALLY_FILLED` result from
recorded executions, never a status assertion; an unknown partially filled
order reopens as partially filled. A late fill on a canceled order remains
canceled unless its quantity completes the order. Rejected orders with fills,
overfills, ID changes and invalid transitions fail.

`recovery_orders` returns all nonterminal intents, submissions, unknown and
open/partially filled orders. This is a work list, **not** proof that terminal
orders have no late fills. The application must also reconcile terminal orders
and exchange history, handle missing/truncated exchange history and halt when
it cannot establish a consistent state. An exchange may not guarantee that its
client IDs or execution IDs have the scope or lifetime assumed by this model;
verify those semantics and adapt externally before use. Unique constraints
apply per account/mode/venue, not across scopes.

## Dry-run snapshot store

`src/dry_run_safety_store.py` is a separate, smaller primitive: one JSONB snapshot
per scope with an integer version, for cooperating **dry-run** writers only. It is
experimental, it is not an execution log or a complete recovery protocol, and the
caller must validate the domain state and stop on every persistence error.

* `DryRunStore(connect, scope)` takes ownership of **one** session for its whole
  lifetime: the constructor opens a `pg_try_advisory_lock` on a key derived from the
  scope and holds it until the store is closed. The factory must return a fresh,
  direct, idle non-autocommit connection with a trusted `search_path`; no
  transaction-pooling proxies, automatic reconnect, or shared connections.
* `initialize()` creates `dry_run_snapshots_v1` in a pre-existing, trusted schema;
  it is not a migration.
* `load() -> Snapshot | None` returns the version and JSON state, and rejects rows
  that are not a positive integer version plus a JSON object.
* `save(state, expected_version) -> int` replaces the whole snapshot with a
  compare-and-swap; version 0 creates a new scope. The state is serialised with
  `json.dumps(..., allow_nan=False)` before the transaction opens.
* Errors: `RecoveryConflict` when the scope is already owned or the version moved,
  `RecoveryStoreError` when the commit outcome may be unknown. Any psycopg failure
  discards the session, because the advisory lock belongs to it - a store that
  failed is closed and refuses further work rather than reusing a poisoned session.

## Cluster shared safety store (wired since 2026-12-24)

`src/shared_safety_store.py` is the layer-1 collaborator that the bot actually
uses, and `TradingSafetyStore` above is its PostgreSQL backend. The backend is
chosen once from `src/shared_safety_config.py` and never falls back in either
direction: `LocalFileSafetyBackend` keeps the host-local `TRADING_RISK_STATE_FILE`
and `TRADING_KILL_SWITCH_FILE` pair for the single-Pi and x86-64 profiles, and
`PostgresSafetyBackend` stores the same state in the safety schema of
`TRADING_CLUSTER_EXECUTION_LEASE_DATABASE_URL` for the CM5 cluster profile.
`src/trading_safety_store.py` is imported lazily because it imports `psycopg` at
module scope and `psycopg` is not in `requirements-pi.txt`; a missing driver is a
store outage that blocks new orders, never a reason to use local files.

The store adds a fourth table to the three above, `safety_kill_switch_v1`, which
`initialize()` creates transactionally. Reads are only usable when the snapshot is
present, readable, fresher than `TRADING_CLUSTER_SHARED_SAFETY_MAX_AGE_SECONDS`
and free of an unresolved order reservation. Every mutation is a bounded
compare-and-set on the risk revision; running out of
`TRADING_CLUSTER_SHARED_SAFETY_CAS_RETRIES` blocks the order instead of guessing.
`preflight_order()` is the fail-closed contract immediately before submission:
kill switch first (an unreadable switch counts as active), then the state itself,
then the entry guardrails. A denial reserves nothing, and an allowance is returned
only after the reservation committed, so a crash leaves a visible blocker rather
than a free BUY slot.

### Operator CLI

`scripts/manage_shared_safety_store.py` is the operator entry point. It never
imports an execution module and never contacts the exchange. It reads the same
settings as the bot, so it must run on a node whose environment declares the
shared store enabled.

| Command | Effect |
|---|---|
| `status` | Reachability, schema, risk row age, kill switch, pending reservation. Exit `0` only when the verdict is `ok` |
| `init` | Create the safety schema tables. One-way: disabling the feature leaves them in place |
| `seed` | Copy the reconciled local `RiskState` into the store exactly once. Refuses when the store already holds state, so it can never replace live cluster state |
| `latch` | Activate the shared kill switch with a required `--reason` |
| `clear` | Clear the shared kill switch with a required `--reason` |
| `release-pending` | Release a reservation left by a crashed process, after reconciliation, with a required `--reason` |

`init`, `seed`, `latch`, `clear` and `release-pending` require `--yes` when there
is no terminal, and `--yes` is accepted on either side of the subcommand. The
local backend has no schema and no table-backed switch, so `init`, `clear` and
`status` on a single-host profile explain the file to remove instead of pretending
to manage a database.

## Remaining production safety work

For the two archived stores on their own: there is no exchange reconciliation,
send coordination/lease, trading halt, risk enforcement, risk/order atomic
transaction, encryption, audit log,
schema migration, retention policy or automated backup. The model omits fees,
time-in-force and exchange-specific order semantics; it is not sufficient to
reconstruct arbitrary orders or positions. Durable commits depend on PostgreSQL
configuration, storage and failover guarantees. Risk JSON has no domain schema.
Restrict direct table writes, since state-machine checks are application-level;
the database does not defend against an untrusted writer. Treat every failed
or ambiguous persistence operation as a reason to stop trading until reconciled.

## Tests

Run `.venv/bin/python -m pytest -q -p no:cacheprovider
tests/test_trading_safety_store.py tests/test_dry_run_safety_store.py`. Unit tests
use isolated mocks and never connect. Optional integration tests run only when
`TRADING_SAFETY_TEST_DSN` explicitly points to a dedicated disposable test
database: they create a uniquely named schema and drop only that schema
afterwards. Never point it at a production database. No exchange access is
performed.

The 22 archived test functions in `tests/test_trading_safety_store.py` (38
collected, 35 of them without a DSN) are the snapshot's; only their import path
changed. The 24 test functions in `tests/test_dry_run_safety_store.py` (37
collected) are new - the snapshot shipped `dry_run_store.py` with no tests at all.
Both files import psycopg at module level, so the CI test job installs
`psycopg[binary]` (the version `requirements.txt` pins) to keep them running
there; the Pi profile stays unchanged.
