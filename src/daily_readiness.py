"""Read-only daily readiness report for the market collection and cluster profile."""

from __future__ import annotations

import csv
import json
import os
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

from src.data_staleness import latest_market_timestamp

DEFAULT_TARGET_DATE = "2026-12-16"
DEFAULT_MARKET_MAX_AGE_SECONDS = 900.0
DEFAULT_MIN_COLLECTION_DAYS = 3.0


@dataclass(frozen=True)
class ReadinessItem:
    name: str
    passed: bool
    detail: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _parse_iso(value: str) -> datetime | None:
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return stamp.astimezone(UTC)


def _float_env(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)).strip())
    except (AttributeError, ValueError):
        return default
    return value if value >= 0 else default


def market_collection_summary(
    market_dir: Path,
    *,
    now: datetime | None = None,
) -> tuple[list[ReadinessItem], dict[str, Any]]:
    moment = now or datetime.now(UTC)
    items: list[ReadinessItem] = []
    summary: dict[str, Any] = {
        "directory": str(market_dir),
        "present": False,
        "fresh": False,
        "age_seconds": None,
        "symbols": {},
        "gap_minutes": 0,
        "gap_events": 0,
    }
    if not market_dir.is_dir():
        items.append(ReadinessItem("market_directory", False, "market data directory is missing"))
        items.append(ReadinessItem("market_data_fresh", False, "market data freshness cannot be checked"))
        return items, summary

    ticker_path = market_dir / "tickers.csv"
    candle_path = market_dir / "candles_1m.csv"
    present = ticker_path.is_file() and candle_path.is_file()
    summary["present"] = present
    items.append(ReadinessItem(
        "market_files",
        present,
        "ticker and candle files are present" if present else "ticker or candle file is missing",
    ))
    if not present:
        items.append(ReadinessItem("market_data_fresh", False, "market data freshness cannot be checked"))
        return items, summary

    latest = latest_market_timestamp(market_dir)
    if latest is None:
        items.append(ReadinessItem("market_data_fresh", False, "no parseable market timestamp"))
        return items, summary

    age = max(0.0, (moment - latest).total_seconds())
    max_age = _float_env("TRADING_MARKET_DATA_MAX_AGE_SECONDS", DEFAULT_MARKET_MAX_AGE_SECONDS)
    summary["age_seconds"] = round(age, 3)
    summary["fresh"] = age <= max_age
    items.append(ReadinessItem(
        "market_data_fresh",
        summary["fresh"],
        f"latest market data is {age:.0f}s old",
    ))

    stamps: dict[str, list[datetime]] = defaultdict(list)
    try:
        with candle_path.open("r", encoding="utf-8", newline="") as source:
            reader = csv.DictReader(source)
            for row in reader:
                stamp = _parse_iso(str(row.get("timestamp_utc") or ""))
                symbol = str(row.get("symbol") or "").strip()
                if stamp is not None and symbol:
                    stamps[symbol].append(stamp)
    except (OSError, UnicodeError, csv.Error):
        items.append(ReadinessItem("market_candle_history", False, "candles CSV cannot be read"))
        return items, summary

    total_gap_minutes = 0
    total_gap_events = 0
    earliest: datetime | None = None
    latest_candle: datetime | None = None
    for symbol in sorted(stamps):
        values = sorted(stamps[symbol])
        gap_minutes = 0
        gap_events = 0
        for previous, current in pairwise(values):
            missing = int((current - previous).total_seconds() // 60) - 1
            if missing > 0:
                gap_minutes += missing
                gap_events += 1
        symbol_first = values[0]
        symbol_last = values[-1]
        summary["symbols"][symbol] = {
            "first": symbol_first.isoformat(),
            "last": symbol_last.isoformat(),
            "rows": len(values),
            "gap_minutes": gap_minutes,
            "gap_events": gap_events,
        }
        total_gap_minutes += gap_minutes
        total_gap_events += gap_events
        earliest = symbol_first if earliest is None or symbol_first < earliest else earliest
        latest_candle = symbol_last if latest_candle is None or symbol_last > latest_candle else latest_candle

    summary["gap_minutes"] = total_gap_minutes
    summary["gap_events"] = total_gap_events
    summary["earliest"] = earliest.isoformat() if earliest else None
    summary["latest"] = latest_candle.isoformat() if latest_candle else None
    items.append(ReadinessItem(
        "market_candle_gaps",
        total_gap_minutes == 0,
        f"{total_gap_minutes} missing candle minute(s) across {total_gap_events} gap(s)",
    ))

    min_days = _float_env("TRADING_MARKET_MIN_COLLECTION_DAYS", DEFAULT_MIN_COLLECTION_DAYS)
    collection_days = 0.0 if earliest is None else max(0.0, (moment - earliest).total_seconds() / 86400.0)
    summary["collection_days"] = round(collection_days, 3)
    items.append(ReadinessItem(
        "market_collection_duration",
        collection_days >= min_days,
        f"market history spans {collection_days:.2f} days (minimum {min_days:.2f})",
    ))
    return items, summary


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def hailo_health_item(url: str, timeout_seconds: float = 5.0) -> tuple[ReadinessItem, dict[str, Any]]:
    summary: dict[str, Any] = {"configured": bool(url), "reachable": False, "status": None}
    if not url:
        return ReadinessItem("hailo_health", True, "Hailo health check is not configured on this host"), summary
    try:
        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
        status = payload.get("status") if isinstance(payload, dict) else None
        device = payload.get("device") if isinstance(payload, dict) else None
        model = payload.get("model_id") if isinstance(payload, dict) else None
        summary.update({"reachable": True, "status": status, "device": device, "model_id": model})
        passed = status == "ok"
        return ReadinessItem("hailo_health", passed, f"Hailo health status={status or 'unknown'}"), summary
    except (OSError, ValueError, json.JSONDecodeError, urllib.error.URLError) as exc:
        summary["error"] = type(exc).__name__
        return ReadinessItem("hailo_health", False, f"Hailo health check failed: {type(exc).__name__}"), summary


def build_daily_readiness(
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    moment = now or datetime.now(UTC)
    items: list[ReadinessItem] = []

    dry_run = _env_bool("DRY_RUN", True)
    items.append(ReadinessItem(
        "live_trading_disabled",
        dry_run,
        "DRY_RUN=true keeps live trading disabled" if dry_run else "DRY_RUN=false requires live rollout controls",
    ))

    market_raw = os.getenv("TRADING_MARKET_DATA_DIR", "").strip()
    market_dir = Path(market_raw).resolve() if market_raw else Path("/nonexistent/readiness-market-data")
    market_items, market_summary = market_collection_summary(market_dir, now=moment)
    items.extend(market_items)

    hailo_items, hailo_summary = hailo_health_item(os.getenv("HAILO_HEALTH_URL", "").strip())
    items.append(hailo_items)

    target_raw = os.getenv("TRADING_READINESS_TARGET_DATE", DEFAULT_TARGET_DATE).strip()
    try:
        target_date = datetime.strptime(target_raw, "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        target_date = datetime.strptime(DEFAULT_TARGET_DATE, "%Y-%m-%d").replace(tzinfo=UTC)
    target_reached = moment >= target_date
    items.append(ReadinessItem(
        "collection_target_date",
        target_reached,
        f"target date {target_raw} has been reached" if target_reached else f"waiting for target date {target_raw}",
    ))

    ready = all(item.passed for item in items)
    return {
        "schema_version": 1,
        "generated_at_utc": moment.isoformat(),
        "target_date": target_raw,
        "ready": ready,
        "passed": sum(item.passed for item in items),
        "failed": sum(not item.passed for item in items),
        "items": [item.to_dict() for item in items],
        "market": market_summary,
        "hailo": hailo_summary,
    }
