"""Tests for the ported hybrid service metrics.

``prometheus_client`` is not a dependency of either release profile, so the
fallback path is the one that actually runs in CI. The enabled path is exercised
against fakes injected into the module globals, which keeps the metric names,
buckets and event names pinned without pulling a monitoring dependency into the
test environment.
"""

from __future__ import annotations

import logging

import pytest

from src import hybrid_monitoring as monitoring
from src.hybrid_monitoring import NullMetric, ServiceMetrics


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


class FakeMetric:
    def __init__(self, name: str, calls: list[tuple[str, object]]) -> None:
        self.name = name
        self.calls = calls

    def labels(self, **labels: str) -> FakeMetric:
        self.calls.append((f"{self.name}.labels", tuple(sorted(labels.items()))))
        return self

    def inc(self, amount: float = 1.0) -> None:
        self.calls.append((f"{self.name}.inc", amount))

    def set(self, value: float) -> None:
        self.calls.append((f"{self.name}.set", value))

    def observe(self, value: float) -> None:
        self.calls.append((f"{self.name}.observe", value))


class FakeRegistry:
    pass


@pytest.fixture
def fake_prometheus(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    calls: list[tuple[str, object]] = []
    created: list[tuple[str, str]] = []

    def make(kind: str):
        def factory(name: str, *_args: object, **_kwargs: object) -> FakeMetric:
            created.append((kind, name))
            return FakeMetric(name, calls)

        return factory

    started: list[tuple[object, ...]] = []

    def start_http_server(port: int, addr: str = "", registry: object = None) -> None:
        started.append((port, addr, registry))

    monkeypatch.setattr(monitoring, "PROMETHEUS_AVAILABLE", True)
    monkeypatch.setattr(monitoring, "CollectorRegistry", FakeRegistry)
    monkeypatch.setattr(monitoring, "Gauge", make("gauge"))
    monkeypatch.setattr(monitoring, "Counter", make("counter"))
    monkeypatch.setattr(monitoring, "Histogram", make("histogram"))
    monkeypatch.setattr(monitoring, "start_http_server", start_http_server)
    return {"calls": calls, "created": created, "started": started}


def test_null_metric_is_inert() -> None:
    metric = NullMetric()
    assert metric.inc(5.0) is None
    assert metric.set(1.0) is None
    assert metric.observe(0.5) is None
    assert metric.labels(event_type="tick") is metric


@pytest.mark.parametrize("port", [None, 0, -1])
def test_metrics_without_prometheus_fall_back_to_null_metrics(port: int | None) -> None:
    service = ServiceMetrics("market_relay", port)
    assert service.enabled is False
    assert service.registry is None
    for metric in (
        service.up,
        service.events_total,
        service.event_latency,
        service.last_value,
        service.build_info,
    ):
        assert isinstance(metric, NullMetric)
    # Every call still has to be safe when the dependency is missing.
    service.set_up(True)
    service.observe_event("tick_ingress", 0.01)
    service.set_value("buffer_size", 3)
    service.publish_mapping({"up": True, "count": 2, "ratio": 0.5, "label": "skip"})
    service.start_http_server()
    assert service._server_started is False


def test_metric_names_and_buckets_when_prometheus_present(
    fake_prometheus: dict[str, object],
) -> None:
    service = ServiceMetrics("market_relay", 9203)
    assert service.enabled is True
    assert isinstance(service.registry, FakeRegistry)
    created = fake_prometheus["created"]
    assert created == [
        ("gauge", "trading_hybrid_market_relay_up"),
        ("counter", "trading_hybrid_market_relay_events_total"),
        ("histogram", "trading_hybrid_market_relay_event_latency_seconds"),
        ("gauge", "trading_hybrid_market_relay_last_value"),
        ("gauge", "trading_hybrid_market_relay_build_info"),
    ]
    assert ("trading_hybrid_market_relay_build_info.labels", (("service", "market_relay"),)) in (
        fake_prometheus["calls"]  # type: ignore[index]
    )
    assert ("trading_hybrid_market_relay_build_info.set", 1) in fake_prometheus["calls"]  # type: ignore[index]


def test_recorded_events_and_values(
    fake_prometheus: dict[str, object],
) -> None:
    service = ServiceMetrics("market_relay", 9203)
    calls = fake_prometheus["calls"]
    assert isinstance(calls, list)
    # The constructor already recorded the build_info labels for this service.
    baseline = len(calls)
    service.set_up(True)
    service.observe_event("tick_ingress")
    service.observe_event("flush_snapshot", 0.25)
    service.set_value("buffer_size", 100)
    service.publish_mapping({"inference_enabled": False, "latency": 7, "note": "ignored"})

    assert calls[baseline:] == [
        ("trading_hybrid_market_relay_up.set", 1),
        ("trading_hybrid_market_relay_events_total.labels", (("event_type", "tick_ingress"),)),
        ("trading_hybrid_market_relay_events_total.inc", 1.0),
        ("trading_hybrid_market_relay_events_total.labels", (("event_type", "flush_snapshot"),)),
        ("trading_hybrid_market_relay_events_total.inc", 1.0),
        (
            "trading_hybrid_market_relay_event_latency_seconds.labels",
            (("event_type", "flush_snapshot"),),
        ),
        ("trading_hybrid_market_relay_event_latency_seconds.observe", 0.25),
        ("trading_hybrid_market_relay_last_value.labels", (("name", "buffer_size"),)),
        ("trading_hybrid_market_relay_last_value.set", 100),
        ("trading_hybrid_market_relay_last_value.labels", (("name", "inference_enabled"),)),
        ("trading_hybrid_market_relay_last_value.set", 0.0),
        ("trading_hybrid_market_relay_last_value.labels", (("name", "latency"),)),
        ("trading_hybrid_market_relay_last_value.set", 7.0),
    ]


def test_set_up_reports_zero_when_loop_stops(
    fake_prometheus: dict[str, object],
) -> None:
    service = ServiceMetrics("market_relay", 9203)
    service.set_up(False)
    assert ("trading_hybrid_market_relay_up.set", 0) in fake_prometheus["calls"]  # type: ignore[index]


def test_start_http_server_is_idempotent_and_logs(
    fake_prometheus: dict[str, object], caplog: pytest.LogCaptureFixture
) -> None:
    service = ServiceMetrics("market_relay", 9203)
    with caplog.at_level(logging.INFO, logger="src.hybrid_monitoring"):
        service.start_http_server()
        service.start_http_server()
    assert fake_prometheus["started"] == [(9203, "0.0.0.0", service.registry)]
    assert service._server_started is True
    assert "Started Prometheus metrics server for market_relay on :9203" in caplog.text


def test_start_http_server_failure_is_logged(
    fake_prometheus: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("address already in use")

    monkeypatch.setattr(monitoring, "start_http_server", boom)
    service = ServiceMetrics("market_relay", 9203)
    with caplog.at_level(logging.ERROR, logger="src.hybrid_monitoring"):
        service.start_http_server()
    assert service._server_started is False
    assert "Failed to start Prometheus metrics server for market_relay on port 9203" in caplog.text
    assert "address already in use" in caplog.text
