"""Parity between the shared-safety settings in code, the templates and the docs.

``src/shared_safety_config.py`` reads seven ``TRADING_CLUSTER_SHARED_SAFETY_*``
variables and fails closed on every one of them, while the store reuses the
connection string of the cluster execution lease instead of adding a second one.
Nothing pinned that the shipped templates and ``docs/CONFIGURATION.md`` describe
the same names with the same defaults, or that the block stays opt-in. These tests
are that ratchet, in the shape of ``tests/test_news_veto_config_docs.py``.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from src.shared_safety_config import (
    DEFAULT_SHARED_SAFETY_CAS_RETRIES,
    DEFAULT_SHARED_SAFETY_CONNECT_TIMEOUT_SECONDS,
    DEFAULT_SHARED_SAFETY_HEALTH_FILE,
    DEFAULT_SHARED_SAFETY_MAX_AGE_SECONDS,
    DEFAULT_SHARED_SAFETY_SCHEMA,
)

ROOT = Path(__file__).resolve().parents[1]
CONFIGURATION_DOC = ROOT / "docs" / "CONFIGURATION.md"
CLUSTER_DOC = ROOT / "docs" / "CLUSTER_ARCHITECTURE.md"
USAGE_DOC = ROOT / "docs" / "USAGE.md"
SAFETY_STORE_DOC = ROOT / "docs" / "trading_safety_store.md"
MONITORING_DOC = ROOT / "docs" / "MONITORING.md"
OPERATOR_CLI = ROOT / "scripts" / "manage_shared_safety_store.py"

SHARED_SAFETY_KEYS = (
    "TRADING_CLUSTER_SHARED_SAFETY_ENABLED",
    "TRADING_CLUSTER_SHARED_SAFETY_MODE",
    "TRADING_CLUSTER_SHARED_SAFETY_SCHEMA",
    "TRADING_CLUSTER_SHARED_SAFETY_MAX_AGE_SECONDS",
    "TRADING_CLUSTER_SHARED_SAFETY_CONNECT_TIMEOUT_SECONDS",
    "TRADING_CLUSTER_SHARED_SAFETY_CAS_RETRIES",
    "TRADING_CLUSTER_SHARED_SAFETY_HEALTH_FILE",
)

# The two profiles that may document the shared store, and only as a commented
# opt-in block. The Pi, paper, simulation and research profiles must not mention
# it at all: a single node has no second node to share state with, and shipping an
# enabled block there would imply a PostgreSQL requirement the Pi does not have.
OPT_IN_TEMPLATES = (".env.example", ".env.live.example")
TEMPLATES_THAT_MUST_STAY_CLEAN = (
    ".env.paper_kraken.example",
    ".env.simulation.example",
    ".env.small_account.example",
    ".env.aggressive_ai_autoresearch.example",
    ".env.autoresearch.example",
    ".env.autoresearch.active.example",
)

# The exporter reads the marker for monitoring; the unit and the health env
# template must agree with the bot default path.
HEALTH_UNIT = ROOT / "deploy" / "trading-operational-health.service"
HEALTH_ENV_TEMPLATE = ROOT / "deploy" / "trading-health.env.example"
HEALTH_MARKER_PATH = "/opt/trading_2/results/shared_safety/latest_status.env"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _active_assignments(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def _commented_keys(text: str) -> set[str]:
    keys: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("#"):
            continue
        candidate = stripped.lstrip("#").strip()
        if "=" in candidate:
            keys.add(candidate.split("=", 1)[0].strip())
    return keys


def _documented_default(text: str, key: str) -> str:
    """Second column of the first table row that documents ``key``."""
    pattern = re.compile(rf"^\|\s*`{key}`\s*\|\s*([^|]*?)\s*\|")
    for line in text.splitlines():
        match = pattern.match(line)
        if match:
            return match.group(1).strip().strip("`")
    raise AssertionError(f"{key} has no table row in docs/CONFIGURATION.md")


def test_every_shared_safety_setting_is_documented():
    doc = _read(CONFIGURATION_DOC)
    for key in SHARED_SAFETY_KEYS:
        assert f"`{key}`" in doc, f"{key} is read by src/shared_safety_config.py but undocumented"


def test_documented_defaults_match_the_code():
    doc = _read(CONFIGURATION_DOC)
    assert _documented_default(doc, "TRADING_CLUSTER_SHARED_SAFETY_ENABLED") == "false"
    assert _documented_default(doc, "TRADING_CLUSTER_SHARED_SAFETY_SCHEMA") == DEFAULT_SHARED_SAFETY_SCHEMA
    assert (
        _documented_default(doc, "TRADING_CLUSTER_SHARED_SAFETY_MAX_AGE_SECONDS")
        == str(DEFAULT_SHARED_SAFETY_MAX_AGE_SECONDS)
    )
    assert (
        _documented_default(doc, "TRADING_CLUSTER_SHARED_SAFETY_CONNECT_TIMEOUT_SECONDS")
        == str(int(DEFAULT_SHARED_SAFETY_CONNECT_TIMEOUT_SECONDS))
    )
    assert _documented_default(doc, "TRADING_CLUSTER_SHARED_SAFETY_CAS_RETRIES") == str(
        DEFAULT_SHARED_SAFETY_CAS_RETRIES
    )
    assert _documented_default(doc, "TRADING_CLUSTER_SHARED_SAFETY_HEALTH_FILE") == (
        DEFAULT_SHARED_SAFETY_HEALTH_FILE
    )


def test_the_store_reuses_the_lease_url_and_adds_no_second_one():
    doc = _read(CONFIGURATION_DOC)
    assert "TRADING_CLUSTER_SHARED_SAFETY_DATABASE_URL" not in _read(
        ROOT / "src" / "shared_safety_config.py"
    )
    for template in OPT_IN_TEMPLATES:
        text = _read(ROOT / template)
        assert "TRADING_CLUSTER_SHARED_SAFETY_DATABASE_URL" not in text
        assert "TRADING_CLUSTER_EXECUTION_LEASE_DATABASE_URL" in text
    assert "TRADING_CLUSTER_EXECUTION_LEASE_DATABASE_URL" in doc


def test_templates_document_the_block_and_keep_it_inert():
    for template in OPT_IN_TEMPLATES:
        text = _read(ROOT / template)
        commented = _commented_keys(text)
        active = _active_assignments(text)
        for key in SHARED_SAFETY_KEYS:
            assert key in commented, f"{template} does not document {key}"
            assert key not in active, f"{template} activates {key}"


@pytest.mark.parametrize("template", TEMPLATES_THAT_MUST_STAY_CLEAN)
def test_single_node_profiles_do_not_mention_the_shared_store(template):
    text = _read(ROOT / template)
    for key in SHARED_SAFETY_KEYS:
        assert key not in text, f"{template} mentions {key}"


def test_the_live_template_states_the_startup_refusal():
    text = _read(ROOT / ".env.live.example")
    assert "refuses to start" in text
    assert "MAX_AGE_SECONDS" in text


def test_the_exporter_marker_path_agrees_everywhere():
    unit = _read(HEALTH_UNIT)
    assert f"Environment=TRADING_CLUSTER_SHARED_SAFETY_HEALTH_FILE={HEALTH_MARKER_PATH}" in unit
    writable = [line for line in unit.splitlines() if line.startswith("ReadWritePaths=")]
    assert writable, "the health unit has no writable path at all"
    for line in writable:
        assert "shared_safety" not in line, "the exporter must not write the bot marker"
    assert f"# TRADING_CLUSTER_SHARED_SAFETY_HEALTH_FILE={HEALTH_MARKER_PATH}" in _read(
        HEALTH_ENV_TEMPLATE
    )
    # The exporter must read the variable the unit sets.
    exporter = _read(ROOT / "scripts" / "export_operational_health.py")
    assert "TRADING_CLUSTER_SHARED_SAFETY_HEALTH_FILE" in exporter


def test_the_operator_cli_is_documented_and_stays_off_the_exchange():
    doc = _read(USAGE_DOC)
    for command in ("status", "init", "seed", "latch", "clear", "release-pending"):
        assert f"manage_shared_safety_store.py {command}" in doc, f"{command} is undocumented"
    assert "manage_shared_safety_store.py" in _read(SAFETY_STORE_DOC)
    assert "never contacts the exchange" in _read(SAFETY_STORE_DOC)
    # The CLI itself must not reach an execution module.
    source = _read(OPERATOR_CLI)
    for forbidden in ("execution_service", "order_submission", "kraken_interface", "trading_bot"):
        assert forbidden not in source, f"the operator CLI references {forbidden}"


def _prose(text: str) -> str:
    """Docs are hard-wrapped, so compare prose with the wrapping removed."""
    return " ".join(text.split())


def test_the_cluster_docs_separate_observed_from_intended():
    cluster = _prose(_read(CLUSTER_DOC))
    assert "not enabled on either inspected node" in cluster
    assert "TRADING_CLUSTER_SHARED_SAFETY_ENABLED" in cluster
    audit = _prose(_read(ROOT / "docs" / "ARCHITECTURE_AUDIT.md"))
    assert "implemented and tested but not enabled on either inspected node" in audit


def test_monitoring_documents_the_four_alerts():
    doc = _read(MONITORING_DOC)
    rules = _read(ROOT / "deploy" / "trading-alerts.yml")
    for alert in (
        "TradingSharedSafetyStoreUnavailable",
        "TradingSharedSafetyStateUnknown",
        "TradingSharedKillSwitchActive",
        "TradingSharedSafetyPendingOrder",
    ):
        assert f"alert: {alert}" in rules, f"{alert} is missing from the rule file"
        assert alert in doc, f"{alert} is undocumented"
    for gauge in (
        "trading_shared_safety_enabled",
        "trading_shared_safety_store_up",
        "trading_shared_safety_state_present",
        "trading_shared_safety_state_fresh",
        "trading_shared_safety_kill_switch_active",
        "trading_shared_safety_pending_order",
        "trading_shared_safety_status_age_seconds",
    ):
        assert gauge in doc, f"{gauge} is undocumented"
        assert gauge in rules, f"{gauge} is not used by any rule"
