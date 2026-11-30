"""Tests for the ported hybrid decision gate.

The gate is capability-only: it is not wired into the decision pyramid, so the
tests pin the behaviour the archived snapshot had - the threshold rule, the
returned dictionaries and the environment defaults.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import pytest

from src.hybrid_decision_gate import (
    AnomalyAlert,
    HybridDecisionGate,
    example_workflow,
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


def make_alert(
    hailo_score: float = 92.5,
    confidence: float = 0.85,
    coin: str = "BTC/EUR",
    signal_type: str = "breakout",
) -> AnomalyAlert:
    return AnomalyAlert(
        timestamp=datetime(2026, 7, 10, 12, 0, tzinfo=UTC),
        hailo_score=hailo_score,
        window_size=100,
        signal_type=signal_type,
        confidence=confidence,
        market_context={"current_price": 45230.50, "rsi": 78, "volume": 1250},
        coin=coin,
    )


@pytest.mark.parametrize(
    ("hailo_score", "confidence", "expected"),
    [
        (85.0, 0.9, False),   # the threshold comparison is strict
        (85.01, 0.9, True),
        (99.0, 0.6, False),   # confidence must be above 0.6 as well
        (99.0, 0.61, True),
        (10.0, 0.99, False),
    ],
)
def test_is_critical_requires_score_and_confidence(
    hailo_score: float, confidence: float, expected: bool
) -> None:
    assert make_alert(hailo_score, confidence).is_critical() is expected


def test_is_critical_threshold_comes_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HAILO8_ANOMALY_THRESHOLD", "50")
    assert make_alert(hailo_score=51.0).is_critical()
    monkeypatch.setenv("HAILO8_ANOMALY_THRESHOLD", "95")
    assert not make_alert(hailo_score=94.0).is_critical()


def test_gate_reads_environment_at_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HYBRID_GATE_ENABLED", "false")
    monkeypatch.setenv("HYBRID_GATE_USE_HISTORICAL_DATA", "false")
    monkeypatch.setenv("HYBRID_GATE_EMIT_METRICS", "false")
    gate = HybridDecisionGate()
    assert (gate.enabled, gate.use_historical, gate.emit_metrics) == (
        False,
        False,
        False,
    )


def test_gate_defaults_are_all_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "HYBRID_GATE_ENABLED",
        "HYBRID_GATE_USE_HISTORICAL_DATA",
        "HYBRID_GATE_EMIT_METRICS",
    ):
        monkeypatch.delenv(name, raising=False)
    gate = HybridDecisionGate()
    assert (gate.enabled, gate.use_historical, gate.emit_metrics) == (
        True,
        True,
        True,
    )


def test_process_alert_short_circuits_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HYBRID_GATE_ENABLED", "false")
    gate = HybridDecisionGate()
    assert gate.process_alert(make_alert()) == {
        "action": "continue",
        "reason": "Hybrid gate disabled",
    }


def test_process_alert_returns_gpt5_call_with_alert() -> None:
    alert = make_alert(hailo_score=91.25)
    decision = HybridDecisionGate().process_alert(alert)
    assert decision is not None
    assert decision["action"] == "call_gpt5"
    assert decision["reason"] == "High anomaly score (91.25)"
    assert decision["alert"] is alert


def test_process_alert_below_threshold_continues() -> None:
    assert HybridDecisionGate().process_alert(make_alert(hailo_score=12.0)) == {
        "action": "continue",
        "reason": "Below threshold",
    }


def test_evaluate_returns_none_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HYBRID_GATE_ENABLED", "false")
    gate = HybridDecisionGate()
    assert asyncio.run(gate.evaluate(make_alert())) is None


def test_evaluate_logs_and_skips_below_threshold(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="src.hybrid_decision_gate"):
        assert asyncio.run(HybridDecisionGate().evaluate(make_alert(hailo_score=5.0))) is None
    assert "Alert below threshold: score=5.0" in caplog.text


def test_evaluate_flags_critical_alert_without_embedding_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger="src.hybrid_decision_gate"):
        result = asyncio.run(
            HybridDecisionGate().evaluate(
                make_alert(hailo_score=88.0, coin="ETH/USD", signal_type="reversal")
            )
        )
    assert result == {
        "action": "call_gpt5",
        "reason": "High anomaly score (88.00)",
    }
    assert "score=88.0" in caplog.text
    assert "coin=ETH/USD" in caplog.text
    assert "type=reversal" in caplog.text


def test_example_workflow_prints_gate_decision(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HYBRID_GATE_ENABLED", raising=False)
    asyncio.run(example_workflow())
    printed = capsys.readouterr().out
    assert "Hybrid decision:" in printed
    assert "'action': 'call_gpt5'" in printed
