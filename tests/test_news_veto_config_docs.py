"""Parity between the news-veto settings in code, the shipped profiles and the docs.

``src/bot_config.py`` reads six ``NEWS_VETO_*`` variables and ``src/news_veto.py``
fails closed on every one of them, while ``scripts/fetch_research_signal.py``
reads the ``RESEARCH_*`` producer variables. Nothing used to pin that the
environment templates and ``docs/CONFIGURATION.md`` describe the same names with
the same defaults, so the feature shipped in v1.0.28 with no template or
configuration reference at all. These tests are that ratchet: they compare the
documented defaults against the code, and they pin which profiles may mention
the paid veto.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from src.bot_config import BotConfig

ROOT = Path(__file__).resolve().parents[1]
CONFIGURATION_DOC = ROOT / "docs" / "CONFIGURATION.md"
FETCHER_SCRIPT = ROOT / "scripts" / "fetch_research_signal.py"

VETO_KEYS = (
    "NEWS_VETO_ENABLED",
    "NEWS_VETO_API_URL",
    "NEWS_VETO_API_KEY",
    "NEWS_VETO_MODEL",
    "NEWS_VETO_MAX_CALLS_PER_DAY",
    "NEWS_VETO_STATE_FILE",
)

# Profiles that document the veto as an inert opt-in. The live profile is
# deliberately absent: enabling a paid provider must stay an explicit operator
# decision there, so the keys are not shipped at all.
OPT_IN_TEMPLATES = (
    ".env.example",
    ".env.paper_kraken.example",
    ".env.simulation.example",
    ".env.small_account.example",
    ".env.aggressive_ai_autoresearch.example",
)

LIVE_TEMPLATE = ".env.live.example"

# Producer defaults asserted against the fetcher's own argparse defaults. The
# feed list is excluded because its default is built from a constant, not a
# literal in the environment lookup.
PRODUCER_KEYS = (
    "RESEARCH_PROVIDERS",
    "RESEARCH_FNG_WEIGHT",
    "RESEARCH_NEWS_WEIGHT",
    "RESEARCH_NEWS_LOOKBACK_HOURS",
    "RESEARCH_NEWS_MAX_ITEMS_PER_FEED",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _active_keys(text: str) -> list[str]:
    """Keys assigned by a template, ignoring comments and blank lines."""
    return [
        line.split("=", 1)[0].strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#") and "=" in line
    ]


def _assignments(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def _documented_default(text: str, key: str) -> str:
    """Second column of the first table row that documents ``key``."""
    pattern = re.compile(rf"^\|\s*`{key}`\s*\|\s*([^|]*?)\s*\|")
    for line in text.splitlines():
        match = pattern.match(line)
        if match:
            return match.group(1).strip().strip("`")
    raise AssertionError(f"{key} has no table row in docs/CONFIGURATION.md")


@pytest.fixture
def clean_config(monkeypatch):
    """A ``BotConfig`` with no ``.env`` and no veto environment overrides."""
    monkeypatch.setattr("src.bot_config.load_dotenv", lambda *args, **kwargs: None)
    for key in VETO_KEYS:
        monkeypatch.delenv(key, raising=False)
    return BotConfig()


def test_every_veto_setting_is_documented():
    doc = _read(CONFIGURATION_DOC)
    for key in VETO_KEYS:
        assert f"`{key}`" in doc, f"{key} is read by src/bot_config.py but undocumented"


def test_documented_veto_defaults_match_the_code(clean_config):
    doc = _read(CONFIGURATION_DOC)
    assert _documented_default(doc, "NEWS_VETO_ENABLED") == "false"
    assert clean_config.news_veto_enabled is False
    for key, attribute in (
        ("NEWS_VETO_API_URL", "news_veto_api_url"),
        ("NEWS_VETO_API_KEY", "news_veto_api_key"),
        ("NEWS_VETO_MODEL", "news_veto_model"),
    ):
        assert _documented_default(doc, key) == "unset"
        assert getattr(clean_config, attribute) == ""
    assert _documented_default(doc, "NEWS_VETO_MAX_CALLS_PER_DAY") == "10"
    assert clean_config.news_veto_max_calls_per_day == 10
    assert _documented_default(doc, "NEWS_VETO_STATE_FILE") == "news_veto_state.json"
    assert clean_config.news_veto_state_file == "news_veto_state.json"


@pytest.mark.parametrize("template", OPT_IN_TEMPLATES)
def test_opt_in_profiles_ship_the_veto_block_inert(template):
    values = _assignments(_read(ROOT / template))
    for key in VETO_KEYS:
        assert key in values, f"{template} does not assign {key}"
    assert values["NEWS_VETO_ENABLED"] == "false"
    assert values["NEWS_VETO_API_URL"] == ""
    assert values["NEWS_VETO_API_KEY"] == ""
    assert values["NEWS_VETO_MODEL"] == ""
    assert values["NEWS_VETO_MAX_CALLS_PER_DAY"] == "10"
    assert values["NEWS_VETO_STATE_FILE"] == "news_veto_state.json"


def test_live_profile_does_not_ship_the_paid_veto():
    assert "NEWS_VETO" not in _read(ROOT / LIVE_TEMPLATE)


def test_documented_producer_defaults_match_the_fetcher():
    doc = _read(CONFIGURATION_DOC)
    source = _read(FETCHER_SCRIPT)
    for key in PRODUCER_KEYS:
        assert f"`{key}`" in doc, f"{key} is read by the fetcher but undocumented"
        literal = re.search(rf'os\.getenv\(\s*"{key}",\s*"([^"]*)"', source)
        assert literal, f"{key} has no literal default in the fetcher"
        assert _documented_default(doc, key) == literal.group(1)


def test_veto_state_and_news_store_are_git_ignored():
    ignore = _read(ROOT / ".gitignore")
    assert "news_veto_state.json" in ignore
    assert "data/research_news_items.jsonl" in ignore
