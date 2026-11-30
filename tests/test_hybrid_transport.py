"""Tests for the ported hybrid transport contracts.

The first two tests are the archived snapshot's tests
(``tests/test_hybrid_transport.py``) with only the import paths rewritten for
the flattened layout; the rest pin the defaults and timestamp handling that the
snapshot's payloads rely on but never exercised.
"""

from __future__ import annotations

from datetime import UTC, datetime

from src.hybrid_decision_gate import AnomalyAlert
from src.hybrid_transport import (
    EdgeAlertPayload,
    MarketSnapshotPayload,
    MarketTickPayload,
    StrategistDecisionPayload,
    TransportAck,
    _parse_timestamp,
    utc_now_iso,
)

TICK = {
    "timestamp": 1.0,
    "symbol": "BTC/USD",
    "bid": 100.0,
    "ask": 101.0,
    "mid": 100.5,
    "bid_size": 2.0,
    "ask_size": 1.5,
    "last_trade_price": 100.7,
    "last_trade_size": 0.2,
}


def test_market_snapshot_roundtrip_preserves_tick_payloads() -> None:
    snapshot = MarketSnapshotPayload.from_tick_dicts(
        pair="BTC/USD",
        ticks=[TICK],
        source="test-feed",
        node_name="pi-master",
        metadata={"window": 1},
    )

    restored = MarketSnapshotPayload.from_dict(snapshot.to_dict())

    assert restored.pair == "BTC/USD"
    assert restored.source == "test-feed"
    assert restored.node_name == "pi-master"
    assert restored.metadata["window"] == 1
    assert restored.tick_dicts()[0]["mid"] == 100.5


def test_edge_alert_roundtrip_restores_domain_alert() -> None:
    domain_alert = AnomalyAlert(
        timestamp=datetime(2026, 7, 10, tzinfo=UTC),
        hailo_score=91.2,
        window_size=100,
        signal_type="breakout",
        confidence=0.83,
        market_context={"volatility": 0.03},
        coin="ETH/USD",
    )

    payload = EdgeAlertPayload.from_anomaly_alert(
        domain_alert,
        source_node="pi-worker",
        metadata={"transport": "grpc"},
    )
    restored = EdgeAlertPayload.from_dict(payload.to_dict()).to_anomaly_alert()

    assert restored.coin == "ETH/USD"
    assert restored.signal_type == "breakout"
    assert restored.market_context["volatility"] == 0.03
    assert restored.hailo_score == 91.2


def test_market_tick_payload_defaults_and_roundtrip() -> None:
    tick = MarketTickPayload.from_dict({})
    assert tick == MarketTickPayload(
        timestamp=0.0,
        symbol="",
        bid=0.0,
        ask=0.0,
        mid=0.0,
        bid_size=0.0,
        ask_size=0.0,
        last_trade_price=0.0,
        last_trade_size=0.0,
    )
    assert MarketTickPayload.from_dict(MarketTickPayload.from_dict(TICK).to_dict()) == (
        MarketTickPayload.from_dict(TICK)
    )


def test_snapshot_from_empty_dict_uses_defaults() -> None:
    snapshot = MarketSnapshotPayload.from_dict({})
    assert snapshot.pair == ""
    assert snapshot.ticks == []
    assert snapshot.source == "kraken-websocket"
    assert snapshot.node_name is None
    assert snapshot.metadata == {}
    assert _parse_timestamp(snapshot.emitted_at).tzinfo == UTC


def test_snapshot_from_dict_coerces_string_numbers() -> None:
    snapshot = MarketSnapshotPayload.from_dict(
        {"pair": "ETH/USD", "ticks": [TICK], "emitted_at": "2026-07-10T12:00:00Z"}
    )
    assert snapshot.emitted_at == "2026-07-10T12:00:00Z"
    assert snapshot.tick_dicts()[0]["last_trade_size"] == 0.2


def test_edge_alert_from_dict_defaults() -> None:
    alert = EdgeAlertPayload.from_dict({})
    assert alert.signal_type == "unknown"
    assert alert.coin == ""
    assert alert.hailo_score == 0.0
    assert alert.window_size == 0
    assert alert.metadata == {}
    assert _parse_timestamp(alert.timestamp_utc).tzinfo == UTC


def test_edge_alert_to_anomaly_alert_normalises_naive_timestamp() -> None:
    payload = EdgeAlertPayload.from_dict(
        {"timestamp_utc": "2026-07-10T12:00:00", "coin": "BTC/USD"}
    )
    assert payload.to_anomaly_alert().timestamp == datetime(2026, 7, 10, 12, tzinfo=UTC)


def test_strategist_decision_payload_roundtrip() -> None:
    decision = StrategistDecisionPayload.from_dict(
        {
            "decision": "GO",
            "reason": "macro stable",
            "risk_level": 0.2,
            "confidence": 0.77,
            "position_size_pct": 1.5,
            "metadata": {"model": "gpt5"},
        }
    )
    assert StrategistDecisionPayload.from_dict(decision.to_dict()) == decision

    empty = StrategistDecisionPayload.from_dict({})
    assert (empty.decision, empty.reason) == ("VETO", "Unknown")
    assert empty.position_size_pct == 0.0


def test_transport_ack_roundtrip_and_defaults() -> None:
    ack = TransportAck(accepted=True, message="ok", metadata={"inference_enabled": True})
    assert TransportAck.from_dict(ack.to_dict()) == ack

    empty = TransportAck.from_dict({})
    assert empty.accepted is False
    assert empty.message == ""
    assert _parse_timestamp(empty.processed_at).tzinfo == UTC


def test_parse_timestamp_passthrough_and_now_fallback() -> None:
    aware = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert _parse_timestamp(aware.isoformat()) == aware
    assert _parse_timestamp(None).tzinfo == UTC
    shifted = _parse_timestamp("2026-07-10T14:00:00+02:00")
    assert shifted == datetime(2026, 7, 10, 12, tzinfo=UTC)
    assert utc_now_iso().endswith("+00:00")
