"""Tests for the ported market data relay.

The relay is the only hybrid module that touches a live feed, so the tests pin
the failure semantics the archived snapshot documented: without ``grpcio`` the
relay keeps recording and skips each flush, a failed flush is counted without an
automatic retry, and a rejected or inference-disabled acknowledgement is
reported through its own metric event. ``websockets`` is imported transitively
through :mod:`src.kraken_websocket_v2` and is pinned in ``requirements.txt``;
the Pi profile never imports this module.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Self
from unittest.mock import AsyncMock, MagicMock

import pytest

from src import hybrid_market_data_relay as relay_module
from src.hybrid_monitoring import NullMetric
from src.hybrid_transport import MarketSnapshotPayload
from src.kraken_websocket_v2 import Tick

RELAY_ENV = (
    "CRYPTO_PAIRS",
    "HAILO8_WINDOW_SIZE",
    "HAILO8_RELAY_FLUSH_TICKS",
    "NODE_NAME",
    "HAILO8_EDGE_GRPC_TARGET",
    "HAILO8_RELAY_METRICS_PORT",
)


@pytest.fixture(autouse=True)
def _logging_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ``caplog`` working no matter when this file runs in the session.

    ``scripts/collect_hailo_training`` calls ``logging.disable(CRITICAL)`` at
    import time, which silences every logger in the process for the rest of the
    pytest session. Re-arming the global switch is the same fix used by
    ``tests/test_kraken_websocket_v2.py``; ``monkeypatch`` restores it
    afterwards.
    """
    monkeypatch.setattr(logging.Logger.manager, "disable", logging.NOTSET)


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in RELAY_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def build_relay(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., relay_module.MarketDataRelayService]:
    """Build a relay with a small window/interval unless overridden."""

    def factory(**overrides: str) -> relay_module.MarketDataRelayService:
        settings = {"HAILO8_WINDOW_SIZE": "3", "HAILO8_RELAY_FLUSH_TICKS": "2"}
        settings.update(overrides)
        for name, value in settings.items():
            monkeypatch.setenv(name, value)
        return relay_module.MarketDataRelayService()

    return factory


def make_tick(symbol: str = "BTC/USD", timestamp: float = 1.0) -> Tick:
    return Tick(
        timestamp=timestamp,
        symbol=symbol,
        bid=100.0,
        ask=101.0,
        mid=100.5,
        bid_size=2.0,
        ask_size=1.5,
        last_trade_price=100.7,
        last_trade_size=0.2,
    )


def make_ack(
    accepted: bool = True,
    message: str = "ok",
    metadata: dict[str, object] | None = None,
) -> MagicMock:
    return MagicMock(accepted=accepted, message=message, metadata=metadata or {})


def with_client(
    service: relay_module.MarketDataRelayService,
    response: object | None = None,
    error: Exception | None = None,
) -> MagicMock:
    client = MagicMock(
        submit_market_snapshot=AsyncMock(
            side_effect=error, return_value=None if error else response
        )
    )
    service.client = client
    return client


def test_defaults_match_snapshot_environment() -> None:
    service = relay_module.MarketDataRelayService()
    assert service.pairs == ["BTC/USD", "ETH/USD"]
    assert service.window_size == 100
    assert service.flush_every_ticks == 10
    assert service.node_name is None
    assert service.target == "trading-hailo-worker:50051"
    assert service.metrics_port == 9203
    assert len(service.stream_id) == 32
    assert service.buffers == {}
    assert service.counters == {}
    # grpcio is not installed, so the relay runs without a transport client.
    assert service.client is None
    assert isinstance(service.service_metrics.up, NullMetric)


def test_environment_overrides_are_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRYPTO_PAIRS", "BTC/EUR,ETH/EUR,XRP/EUR")
    monkeypatch.setenv("HAILO8_WINDOW_SIZE", "7")
    monkeypatch.setenv("HAILO8_RELAY_FLUSH_TICKS", "3")
    monkeypatch.setenv("NODE_NAME", "pi-worker")
    monkeypatch.setenv("HAILO8_EDGE_GRPC_TARGET", "127.0.0.1:50051")
    monkeypatch.setenv("HAILO8_RELAY_METRICS_PORT", "9210")
    service = relay_module.MarketDataRelayService()
    assert service.pairs == ["BTC/EUR", "ETH/EUR", "XRP/EUR"]
    assert (service.window_size, service.flush_every_ticks) == (7, 3)
    assert service.node_name == "pi-worker"
    assert service.target == "127.0.0.1:50051"
    assert service.metrics_port == 9210


@pytest.mark.parametrize(
    "env",
    [
        {"HAILO8_WINDOW_SIZE": "0"},
        {"HAILO8_WINDOW_SIZE": "-5"},
        {"HAILO8_RELAY_FLUSH_TICKS": "0"},
        {"HAILO8_RELAY_FLUSH_TICKS": "-1"},
    ],
)
def test_non_positive_window_or_interval_is_rejected(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(
        ValueError, match="Relay window size and flush interval must be positive"
    ):
        relay_module.MarketDataRelayService()


def test_stream_id_changes_between_restarts(build_relay) -> None:
    first = build_relay().stream_id
    second = build_relay().stream_id
    assert first != second


def test_ticks_below_window_never_flush(build_relay) -> None:
    service = build_relay()
    client = with_client(service, response=make_ack())
    for index in range(2):
        asyncio.run(service.handle_tick(make_tick(timestamp=float(index))))
    assert service.counters["BTC/USD"] == 2
    assert len(service.buffers["BTC/USD"]) == 2
    client.submit_market_snapshot.assert_not_awaited()


def test_flush_is_gated_by_interval(build_relay) -> None:
    service = build_relay()
    client = with_client(service, response=make_ack())
    for index in range(3):
        asyncio.run(service.handle_tick(make_tick(timestamp=float(index))))
    # The window of 3 is reached at the third tick, but 3 is not a multiple of 2.
    client.submit_market_snapshot.assert_not_awaited()
    asyncio.run(service.handle_tick(make_tick(timestamp=3.0)))
    assert client.submit_market_snapshot.await_count == 1


def test_snapshot_metadata_and_rolling_window(build_relay) -> None:
    service = build_relay(HAILO8_WINDOW_SIZE="2", HAILO8_RELAY_FLUSH_TICKS="2")
    client = with_client(service, response=make_ack())
    for index in range(5):
        asyncio.run(service.handle_tick(make_tick(timestamp=float(index))))

    assert len(service.buffers["BTC/USD"]) == 2
    snapshot = client.submit_market_snapshot.await_args_list[-1].args[0]
    assert isinstance(snapshot, MarketSnapshotPayload)
    assert snapshot.pair == "BTC/USD"
    assert snapshot.source == "kraken-websocket-relay"
    assert snapshot.node_name is None
    assert len(snapshot.ticks) == 2
    assert snapshot.metadata == {
        "flush_every_ticks": 2,
        "relay_stream_id": service.stream_id,
        # The window of 2 is flushed at the 2nd and 4th tick; the 5th tick is
        # inside the window but not a multiple of the flush interval.
        "relay_first_sequence": 3,
        "relay_last_sequence": 4,
    }


def test_node_name_is_forwarded(build_relay) -> None:
    service = build_relay(HAILO8_WINDOW_SIZE="1", HAILO8_RELAY_FLUSH_TICKS="1")
    service.node_name = "pi-worker"
    client = with_client(service, response=make_ack())
    asyncio.run(service.handle_tick(make_tick()))
    snapshot = client.submit_market_snapshot.await_args.args[0]
    assert snapshot.node_name == "pi-worker"


def test_flush_skipped_without_grpc_transport(
    build_relay, caplog: pytest.LogCaptureFixture
) -> None:
    service = build_relay(HAILO8_WINDOW_SIZE="1", HAILO8_RELAY_FLUSH_TICKS="1")
    assert service.client is None
    with caplog.at_level(logging.WARNING, logger="src.hybrid_market_data_relay"):
        asyncio.run(service.handle_tick(make_tick()))
    assert "grpc transport unavailable; skipping relay flush" in caplog.text
    assert service.counters["BTC/USD"] == 1
    assert len(service.buffers["BTC/USD"]) == 1


def test_failed_flush_is_counted_without_retry(
    build_relay, caplog: pytest.LogCaptureFixture
) -> None:
    service = build_relay(HAILO8_WINDOW_SIZE="1", HAILO8_RELAY_FLUSH_TICKS="1")
    client = with_client(service, error=RuntimeError("channel closed"))
    with caplog.at_level(logging.ERROR, logger="src.hybrid_market_data_relay"):
        asyncio.run(service.handle_tick(make_tick()))
    assert "Snapshot transport failed for BTC/USD; no automatic retry" in caplog.text
    assert client.submit_market_snapshot.await_count == 1


def test_rejected_acknowledgement_is_reported(build_relay, caplog) -> None:
    service = build_relay(HAILO8_WINDOW_SIZE="1", HAILO8_RELAY_FLUSH_TICKS="1")
    with_client(service, response=make_ack(accepted=False, message="stale window"))
    with caplog.at_level(logging.WARNING, logger="src.hybrid_market_data_relay"):
        asyncio.run(service.handle_tick(make_tick()))
    assert "Edge filter rejected snapshot for BTC/USD: stale window" in caplog.text


def test_accepted_with_inference_disabled_is_reported(build_relay, caplog) -> None:
    service = build_relay(HAILO8_WINDOW_SIZE="1", HAILO8_RELAY_FLUSH_TICKS="1")
    with_client(service, response=make_ack(metadata={"inference_enabled": False}))
    with caplog.at_level(logging.WARNING, logger="src.hybrid_market_data_relay"):
        asyncio.run(service.handle_tick(make_tick()))
    assert "Edge accepted snapshot for BTC/USD with inference disabled" in caplog.text


def test_accepted_without_metadata_key_is_silent(build_relay, caplog) -> None:
    service = build_relay(HAILO8_WINDOW_SIZE="1", HAILO8_RELAY_FLUSH_TICKS="1")
    with_client(service, response=make_ack())
    with caplog.at_level(logging.WARNING, logger="src.hybrid_market_data_relay"):
        asyncio.run(service.handle_tick(make_tick()))
    assert [record.message for record in caplog.records] == []


def test_buffers_are_per_symbol(build_relay) -> None:
    service = build_relay(HAILO8_WINDOW_SIZE="1", HAILO8_RELAY_FLUSH_TICKS="1")
    with_client(service, response=make_ack())
    asyncio.run(service.handle_tick(make_tick(symbol="BTC/USD")))
    asyncio.run(service.handle_tick(make_tick(symbol="ETH/USD")))
    assert service.counters == {"BTC/USD": 1, "ETH/USD": 1}
    assert sorted(service.buffers) == ["BTC/USD", "ETH/USD"]


class FakeSession:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.entered = False
        self.exited = False
        self.listened = False

    async def __aenter__(self) -> Self:
        self.entered = True
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        self.exited = True
        return False

    async def listen_forever(self) -> None:
        self.listened = True
        if self.error is not None:
            raise self.error


def stub_metrics(
    service: relay_module.MarketDataRelayService, events: list[object]
) -> MagicMock:
    metrics = MagicMock()
    metrics.set_up.side_effect = lambda value: events.append(("up", value))
    metrics.start_http_server.side_effect = lambda: events.append("metrics_started")
    service.service_metrics = metrics
    return metrics


def test_run_starts_metrics_and_clears_up_flag(build_relay, monkeypatch) -> None:
    service = build_relay()
    events: list[object] = []
    stub_metrics(service, events)
    session = FakeSession()
    monkeypatch.setattr(relay_module, "kraken_websocket_session", lambda **kwargs: session)
    asyncio.run(service.run())
    assert session.entered and session.listened and session.exited
    assert events == ["metrics_started", ("up", True), ("up", False)]


def test_run_passes_pairs_and_tick_callback(build_relay, monkeypatch) -> None:
    service = build_relay()
    events: list[object] = []
    stub_metrics(service, events)
    captured: dict[str, object] = {}

    def session_factory(**kwargs):
        captured.update(kwargs)
        return FakeSession()

    monkeypatch.setattr(relay_module, "kraken_websocket_session", session_factory)
    asyncio.run(service.run())
    assert captured["pairs"] == service.pairs
    assert captured["tick_callback"] == service.handle_tick


def test_run_clears_up_flag_when_listener_raises(build_relay, monkeypatch) -> None:
    service = build_relay()
    events: list[object] = []
    stub_metrics(service, events)
    session = FakeSession(error=RuntimeError("listener died"))
    monkeypatch.setattr(relay_module, "kraken_websocket_session", lambda **kwargs: session)
    with pytest.raises(RuntimeError, match="listener died"):
        asyncio.run(service.run())
    assert events[-1] == ("up", False)


def test_run_survives_a_failing_metrics_server(build_relay, monkeypatch, caplog) -> None:
    service = build_relay()
    events: list[object] = []
    metrics = stub_metrics(service, events)
    metrics.start_http_server.side_effect = OSError("address in use")
    session = FakeSession()
    monkeypatch.setattr(relay_module, "kraken_websocket_session", lambda **kwargs: session)
    with caplog.at_level(logging.ERROR, logger="src.hybrid_market_data_relay"):
        asyncio.run(service.run())
    assert "Failed to start metrics server: address in use" in caplog.text
    assert session.listened is True
    assert ("up", True) in events


def test_main_builds_service_and_runs(monkeypatch) -> None:
    service = MagicMock()
    service.run = AsyncMock()
    monkeypatch.setattr(relay_module, "MarketDataRelayService", lambda: service)
    asyncio.run(relay_module.main())
    service.run.assert_awaited_once()
