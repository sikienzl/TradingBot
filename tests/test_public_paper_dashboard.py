import csv
import json
import logging
import os
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src import market_observations
from src import public_paper_dashboard as dashboard


def _today_row_times(now: datetime) -> tuple[datetime, datetime]:
    """Two increasing timestamps that are always on the current UTC day.

    The dashboard buckets journal rows by ``stamp.date() == datetime.now(UTC)
    .date()``, so fixed "two hours ago"/"one hour ago" offsets fall out of today
    whenever the suite runs within two hours of UTC midnight. Splitting the
    elapsed part of the day keeps both rows in today's bucket, in order, and in
    the past.
    """
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed = now - day_start
    return day_start + elapsed * 0.25, day_start + elapsed * 0.5


@pytest.fixture
def client(monkeypatch, tmp_path):
    now = datetime.now(UTC)
    buy_time, sell_time = _today_row_times(now)
    data_dir = tmp_path / "data"
    reports_dir = tmp_path / "reports"
    data_dir.mkdir()
    reports_dir.mkdir()
    journal = data_dir / "trade_journal.csv"
    fields = [
        "timestamp",
        "coin",
        "action",
        "amount_base",
        "net_pnl_base",
        "fee_base",
        "slippage_base",
        "execution_cost_mode",
        "entry_cost_mode",
    ]
    with journal.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(
            [
                {
                    "timestamp": buy_time.isoformat(),
                    "coin": "BTC",
                    "action": "buy",
                    "amount_base": "10",
                    "fee_base": "0.1",
                    "slippage_base": "0.02",
                    "execution_cost_mode": "net_costs",
                    "entry_cost_mode": "net_costs",
                },
                {
                    "timestamp": sell_time.isoformat(),
                    "coin": "BTC",
                    "action": "sell",
                    "amount_base": "10",
                    "net_pnl_base": "-0.5",
                    "fee_base": "0.1",
                    "slippage_base": "0.02",
                    "execution_cost_mode": "net_costs",
                    "entry_cost_mode": "net_costs",
                },
            ]
        )
    (data_dir / ".portfolio_state.json").write_text(
        json.dumps(
            {
                "cash": 19.5,
                "holdings": {},
                "open_trades": {},
                "base_currency": "EUR",
                "initial_portfolio_value": 20,
                "simulation_iteration": 8,
                "timestamp": now.isoformat(),
            }
        ),
        encoding="utf-8",
    )
    (reports_dir / "latest.json").write_text('{"primary": {}}', encoding="utf-8")
    (data_dir / "trading_bot.log").write_text(
        f"🕒 Iteration 7 - {(now - timedelta(minutes=2)).strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"🕒 Iteration 8 - {now.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"{now.strftime('%Y-%m-%d %H:%M:%S,%f')[:-3]} - INFO - "
        "⛔ Entry withheld: ATR(14)/price volatility proxy is unavailable\n"
        f"{now.strftime('%Y-%m-%d %H:%M:%S,%f')[:-3]} - INFO - "
        "⛔ Confident tabular SELL vetoed new entry for BTC\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DASHBOARD_ALLOWED_NETWORKS", "10.1.0.0/24,10.2.0.0/24")
    monkeypatch.setenv("DASHBOARD_USERNAME", "viewer")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "long-test-password")
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DASHBOARD_REPORT_FILE", str(reports_dir / "latest.json"))
    monkeypatch.setenv("DASHBOARD_LOG_FILE", str(data_dir / "trading_bot.log"))
    monkeypatch.setenv("DASHBOARD_MARKET_DATA_DIR", str(tmp_path / "market-data"))
    dashboard._snapshot_cache = None
    with TestClient(
        dashboard.app,
        base_url="https://testserver",
        client=("10.1.0.10", 12345),
    ) as test_client:
        yield test_client


def test_dashboard_requires_https_and_authentication(client):
    response = client.get("/", headers={"host": "dashboard"})
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Basic"
    assert response.headers["cache-control"] == "no-store"
    page = client.get("/", auth=("viewer", "long-test-password"))
    assert '<time id="local-clock"' in page.text
    assert "setInterval(updateClock,1000)" in page.text
    assert "hour:'2-digit',minute:'2-digit',second:'2-digit'" in page.text
    assert 'id="clock-hour"' not in page.text
    assert 'id="language-de"' in page.text
    assert 'id="language-en"' in page.text
    assert "Next update in" in page.text
    assert "Aktualisierung in" in page.text
    assert "paper-dashboard-language" in page.text
    assert "timeLocal:'Zeit (lokal)'" in page.text
    assert "timeLocal:'Time (local)'" in page.text
    assert "new Intl.DateTimeFormat" in page.text
    assert "localDateTime(x.timestamp)" in page.text
    assert "timeUtc:" not in page.text
    assert "lastCycle:'Letzter Bot-Zyklus'" in page.text
    assert "lastCycle:'Last bot cycle'" in page.text
    assert "d.last_bot_cycle.iteration" in page.text
    assert 'id="market-chart"' in page.text
    assert "api/market-observations" in page.text
    assert "marketNotice" in page.text
    assert "setInterval(updateCountdown,1000)" in page.text
    assert "setTimeout(refresh,REFRESH_INTERVAL_MS)" in page.text

    response = client.get("/", auth=("viewer", "wrong-password"))
    assert response.status_code == 401

    with TestClient(
        dashboard.app,
        base_url="http://testserver",
        client=("10.1.0.10", 12345),
    ) as insecure_client:
        response = insecure_client.get("/")
        assert response.status_code == 426


def test_dashboard_rejects_clients_outside_configured_networks(client):
    with TestClient(
        dashboard.app,
        base_url="https://testserver",
        client=("10.3.0.10", 12345),
    ) as outside_client:
        response = outside_client.get(
            "/api/dashboard",
            auth=("viewer", "long-test-password"),
        )
        assert response.status_code == 403


def test_dashboard_data_is_read_only_and_reports_paper_metrics(client):
    response = client.get("/api/dashboard", auth=("viewer", "long-test-password"))

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["portfolio"]["cash"] == 19.5
    assert body["portfolio"]["initial_value"] == 20
    assert body["activity"]["today_buys"] == 1
    assert body["activity"]["today_sell_events"] == 1
    assert body["activity"]["today_net_pnl"] == -0.5
    assert body["activity"]["today_fees"] == 0.2
    assert body["activity"]["today_slippage"] == 0.04
    assert body["filters"]["atr_guard"] == 1
    assert body["filters"]["tabular_sell_veto"] == 1
    assert body["daily_report"] == {"primary": {}}
    assert len(body["daily_net_pnl"]) == 14
    assert body["recent_events"][0]["action"] == "sell"
    assert body["recent_events"][0]["timestamp"].endswith("+00:00")
    assert body["last_bot_cycle"]["iteration"] == 8
    assert body["last_bot_cycle"]["timestamp"].endswith("+00:00")


def test_market_observations_api_is_authenticated_and_reports_missing_files(client):
    response = client.get("/api/market-observations")
    assert response.status_code == 401

    response = client.get(
        "/api/market-observations",
        auth=("viewer", "long-test-password"),
    )
    assert response.status_code == 200
    assert response.json()["available"] is False
    assert "not mounted" in response.json()["reason"]


def test_market_csv_tail_is_bounded_and_validates_original_header(
    tmp_path, monkeypatch
):
    path = tmp_path / "tickers.csv"
    fields = dashboard.MARKET_TICKER_FIELDS
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        for index in range(10):
            writer.writerow(
                {
                    "observed_at_utc": f"2026-01-01T00:00:{index:02}+00:00",
                    "symbol": "ADA/EUR",
                    "bid": 1,
                    "ask": 2,
                    "last": 1,
                }
            )
    monkeypatch.setattr(market_observations, "MARKET_DATA_READ_LIMIT", 150)
    row_iterator, truncated = market_observations._read_csv_tail(path, fields)
    rows = list(row_iterator)
    assert truncated
    assert rows[-1]["observed_at_utc"] == "2026-01-01T00:00:09+00:00"
    assert len(rows) < 10
    original = path.read_text(encoding="utf-8")
    path.write_text("invalid,header\n" + original.split("\n", 1)[1], encoding="utf-8")
    with pytest.raises(ValueError, match="unexpected CSV header"):
        market_observations._read_csv_tail(path, fields)


def test_market_observations_api_summarizes_public_ticker_and_candles(client):
    market_dir = Path(os.environ["DASHBOARD_MARKET_DATA_DIR"])
    market_dir.mkdir()
    (market_dir / "metadata.json").write_text(
        json.dumps(
            {
                "exchange": "kraken",
                "symbols": ["ADA/EUR", "ETH/EUR"],
                "ticker_interval_seconds": 10,
                "candle_timeframe": "1m",
                "candle_backfill_limit": 720,
                "created_at_utc": datetime.now(UTC).isoformat(),
            }
        ),
        encoding="utf-8",
    )
    now = datetime.now(UTC)
    ticker_rows = [
        {
            "observed_at_utc": (now - timedelta(minutes=10)).isoformat(),
            "exchange_timestamp_utc": "",
            "symbol": "ADA/EUR",
            "bid": "99.9",
            "ask": "100.1",
            "last": "100",
            "base_volume": "",
            "quote_volume": "",
        },
        {
            "observed_at_utc": now.isoformat(),
            "exchange_timestamp_utc": "",
            "symbol": "ADA/EUR",
            "bid": "100.9",
            "ask": "101.1",
            "last": "101",
            "base_volume": "",
            "quote_volume": "",
        },
    ]
    with (market_dir / "tickers.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=dashboard.MARKET_TICKER_FIELDS)
        writer.writeheader()
        writer.writerows(ticker_rows)
    candle_end = now.replace(second=0, microsecond=0)
    candle_rows = [
        {
            "timestamp_utc": (candle_end - timedelta(minutes=1)).isoformat(),
            "symbol": "ADA/EUR",
            "open": "100",
            "high": "101",
            "low": "99",
            "close": "100",
            "volume": "5",
        },
        {
            "timestamp_utc": candle_end.isoformat(),
            "symbol": "ADA/EUR",
            "open": "100",
            "high": "102",
            "low": "100",
            "close": "101",
            "volume": "6",
        },
    ]
    with (market_dir / "candles_1m.csv").open(
        "w", newline="", encoding="utf-8"
    ) as file:
        writer = csv.DictWriter(file, fieldnames=dashboard.MARKET_CANDLE_FIELDS)
        writer.writeheader()
        writer.writerows(candle_rows)

    response = client.get(
        "/api/market-observations?symbol=ADA%2FEUR",
        auth=("viewer", "long-test-password"),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["available"] is True
    assert body["selected_symbol"] == "ADA/EUR"
    assert body["freshness_status"] == "fresh"
    market = body["markets"][0]
    assert market["latest_last"] == 101
    assert market["latest_spread_bps"] == pytest.approx(19.8, abs=0.1)
    assert market["price_change_pct_observed"] == 1
    assert market["ticker_samples_24h"] == 2
    assert market["candle_count_24h"] == 2
    assert market["candle_coverage_pct"] == 100
    assert market["candle_gap_minutes"] == 0
    assert len(body["ticker_series"]) == 2
    assert len(body["candle_series"]) == 2
    assert (
        client.get(
            "/api/market-observations?symbol=../../etc/passwd",
            auth=("viewer", "long-test-password"),
        ).status_code
        == 404
    )


def test_dashboard_reports_no_last_bot_cycle_when_log_has_no_iteration(client):
    log_path = Path(os.environ["DASHBOARD_LOG_FILE"])
    log_path.write_text("No iteration has been logged yet\n", encoding="utf-8")
    dashboard._snapshot_cache = None

    response = client.get("/api/dashboard", auth=("viewer", "long-test-password"))

    assert response.status_code == 200
    assert response.json()["last_bot_cycle"] is None


def test_dashboard_does_not_claim_net_pnl_for_legacy_cost_data(client, monkeypatch):
    data_dir = Path(os.environ["DASHBOARD_DATA_DIR"])
    journal = data_dir / "trade_journal.csv"
    with journal.open("a", encoding="utf-8") as file:
        file.write(
            f"{datetime.now(UTC).isoformat()},ETH,sell,5,1,0.1,0.1,gross_legacy,net_costs\n"
        )

    response = client.get("/api/dashboard", auth=("viewer", "long-test-password"))
    assert response.status_code == 200
    assert response.json()["activity"]["today_net_pnl"] is None


@pytest.mark.parametrize("network", ["", "not-a-cidr", "8.8.8.0/24", "0.0.0.0/0"])
def test_private_networks_are_required_for_dashboard(client, monkeypatch, network):
    monkeypatch.setenv("DASHBOARD_ALLOWED_NETWORKS", network)
    with pytest.raises(dashboard.DashboardConfigurationError):
        dashboard._allowed_networks()


# ---------------------------------------------------------------------------
# Stage helpers introduced by the _read_bot_log / load_dashboard_data split.
# These pin the behaviour of the moved blocks, not their structure.
# ---------------------------------------------------------------------------
STAMP = "2026-01-05 12:00:00,000"
WINDOW_START = datetime(2026, 1, 5, tzinfo=UTC)


def test_empty_log_counts_reports_unknown_filters():
    assert dashboard._empty_log_counts() == {
        "atr_guard": None,
        "tabular_sell_veto": None,
        "hailo_failures": None,
    }


def test_read_bot_log_returns_unknown_counts_for_missing_file(tmp_path):
    counts, cycle = dashboard._read_bot_log(tmp_path / "absent.log", WINDOW_START)
    assert counts == dashboard._empty_log_counts()
    assert cycle is None


def test_read_bot_log_logs_and_fails_soft_on_unreadable_file(tmp_path, caplog):
    path = tmp_path / "unreadable.log"
    path.write_text("x\n", encoding="utf-8")
    path.chmod(0o000)
    try:
        with caplog.at_level(logging.ERROR, logger="public_paper_dashboard"):
            counts, cycle = dashboard._read_bot_log(path, WINDOW_START)
    finally:
        path.chmod(0o644)
    assert counts == dashboard._empty_log_counts()
    assert cycle is None
    assert "Unable to read paper bot log" in caplog.text


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("no marker at all", None),
        ("🕒 Iteration 9 - not-a-date", None),
        ("🕒 Iteration 9 - 2026-01-05 11:00:00", (datetime(2026, 1, 5, 11, tzinfo=UTC), 9)),
    ],
)
def test_advance_bot_log_cycle_from_empty(line, expected):
    result = dashboard._advance_bot_log_cycle(line, None)
    assert result == expected


def test_advance_bot_log_cycle_keeps_the_newest_marker():
    newest = (datetime(2026, 1, 5, 12, tzinfo=UTC), 40)
    older = "🕒 Iteration 9 - 2026-01-05 11:59:59"
    assert dashboard._advance_bot_log_cycle(older, newest) == newest
    higher_number_earlier = "🕒 Iteration 99 - 2026-01-05 11:00:00"
    assert dashboard._advance_bot_log_cycle(higher_number_earlier, newest) == newest
    later = "🕒 Iteration 8 - 2026-01-05 12:00:01"
    assert dashboard._advance_bot_log_cycle(later, newest) == (
        datetime(2026, 1, 5, 12, 0, 1, tzinfo=UTC),
        8,
    )


def test_count_log_line_counts_only_the_documented_markers():
    cases = {
        f"{STAMP} - INFO - ⛔ Entry withheld: ATR(14)/price volatility proxy": "atr_guard",
        f"{STAMP} - INFO - ⛔ Confident tabular SELL vetoed new entry": "tabular_sell_veto",
        f"{STAMP} - INFO - Hailo prediction for BTC failed; suppressing": "hailo_failures",
    }
    for line, key in cases.items():
        counts: Counter[str] = Counter()
        assert dashboard._count_log_line(line, WINDOW_START, counts) is None
        assert dict(counts) == {key: 1}


@pytest.mark.parametrize(
    "line",
    [
        "plain text without a timestamp",
        f"{STAMP} - INFO - ATR(14)/price volatility proxy available",
        f"{STAMP} - INFO - Entry withheld without the ATR phrase",
        f"{STAMP} - INFO - Hailo prediction for BTC ok",
    ],
)
def test_count_log_line_skips_unmatched_lines(line):
    counts: Counter[str] = Counter()
    dashboard._count_log_line(line, WINDOW_START, counts)
    assert not counts


def test_count_log_line_ignores_lines_before_the_window():
    counts: Counter[str] = Counter()
    dashboard._count_log_line(
        "2026-01-04 23:59:59,999 - INFO - ⛔ Confident tabular SELL vetoed new entry",
        WINDOW_START,
        counts,
    )
    assert not counts


def test_parse_journal_rows_orders_and_drops_unparseable():
    rows = [
        {"timestamp": "2026-01-05T12:00:00+00:00", "action": "sell"},
        {"timestamp": "not-a-time", "action": "sell"},
        {"timestamp": "2026-01-05T09:00:00+00:00", "action": "buy"},
    ]
    parsed = dashboard._parse_journal_rows(rows)
    assert [pair[0] for pair in parsed] == [
        datetime(2026, 1, 5, 9, tzinfo=UTC),
        datetime(2026, 1, 5, 12, tzinfo=UTC),
    ]
    assert [pair[1]["action"] for pair in parsed] == ["buy", "sell"]


def test_build_daily_net_pnl_chart_fills_gaps_and_covers_fourteen_days():
    now = datetime(2026, 1, 15, 12, tzinfo=UTC)
    today = now.date()
    parsed = [
        (
            datetime(2026, 1, 14, 10, tzinfo=UTC),
            {
                "action": "sell",
                "net_pnl_base": "-0.5",
                "execution_cost_mode": "net_costs",
                "entry_cost_mode": "net_costs",
            },
        ),
        (
            datetime(2026, 1, 1, 10, tzinfo=UTC),
            {"action": "sell", "net_pnl_base": "1", "execution_cost_mode": "gross"},
        ),
    ]
    chart = dashboard._build_daily_net_pnl_chart(parsed, now, today)
    assert [entry["date"] for entry in chart] == [
        (today - timedelta(days=13 - offset)).isoformat() for offset in range(14)
    ]
    by_date = {entry["date"]: entry["net_pnl"] for entry in chart}
    assert by_date["2026-01-14"] == -0.5
    # A day without any sell row is reported as 0.0, not None.
    assert by_date["2026-01-13"] == 0.0
    # Rows older than the trailing window never reach the chart at all.
    assert "2026-01-01" not in by_date


def test_open_positions_skips_malformed_trade_entries():
    state = {
        "open_trades": {
            "ETH": {"amount_coin": 1.0, "amount_base": 10.0, "buy_price": 10.0},
            "XRP": "not-a-dict",
            "ADA": {},
        }
    }
    positions = dashboard._open_positions(state)
    assert [position["coin"] for position in positions] == ["ETH", "ADA"]
    assert positions[0]["amount_coin"] == 1.0
    assert positions[0]["timestamp"] == ""
    assert positions[1]["amount_base"] is None
    assert dashboard._open_positions({"open_trades": "not-a-dict"}) == []


def test_safe_holdings_drops_non_numeric_amounts():
    state = {"holdings": {"BTC": "0.5", "DOGE": "abc", "USDT": None}}
    assert dashboard._safe_holdings(state) == [{"coin": "BTC", "amount": 0.5}]
    assert dashboard._safe_holdings({"holdings": "not-a-dict"}) == []


def test_read_daily_report_is_optional_and_fails_soft(tmp_path, caplog):
    missing = tmp_path / "absent.json"
    assert dashboard._read_daily_report(missing) is None

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="public_paper_dashboard"):
        assert dashboard._read_daily_report(broken) is None
    assert "Unable to read optional daily report" in caplog.text

    # A valid JSON file that is not an object is ignored without a warning.
    caplog.clear()
    array = tmp_path / "array.json"
    array.write_text("[1, 2]", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="public_paper_dashboard"):
        assert dashboard._read_daily_report(array) is None
    assert not caplog.text

    ok = tmp_path / "ok.json"
    ok.write_text('{"primary": {}}', encoding="utf-8")
    assert dashboard._read_daily_report(ok) == {"primary": {}}


def test_recent_events_are_newest_first_and_hide_legacy_net_pnl():
    parsed = [
        (
            datetime(2026, 1, 5, 9, tzinfo=UTC),
            {
                "coin": "BTC",
                "action": "BUY",
                "amount_base": "10",
                "net_pnl_base": "1",
                "execution_cost_mode": "gross_legacy",
                "entry_cost_mode": "net_costs",
            },
        ),
        (
            datetime(2026, 1, 5, 12, tzinfo=UTC),
            {
                "coin": "ETH",
                "action": "sell",
                "amount_base": "5",
                "net_pnl_base": "-0.5",
                "execution_cost_mode": "net_costs",
                "entry_cost_mode": "net_costs",
            },
        ),
    ]
    recent = dashboard._recent_events(parsed)
    assert [event["coin"] for event in recent] == ["ETH", "BTC"]
    assert recent[0]["net_pnl_base"] == -0.5
    assert recent[1]["net_pnl_base"] is None
    assert recent[1]["action"] == "buy"
    assert len(dashboard._recent_events(parsed * 15)) == 20


def test_portfolio_block_requires_a_usable_base_currency():
    state = {
        "base_currency": "   ",
        "cash": "abc",
        "initial_portfolio_value": 20,
        "simulation_iteration": 8,
    }
    block = dashboard._portfolio_block(state, [], [])
    assert block["base_currency"] == "—"
    assert block["cash"] is None
    assert block["initial_value"] == 20
    assert block["iteration"] == 8
    assert block["holdings"] == []
    assert block["positions"] == []


def test_activity_block_counts_buys_over_all_today_rows():
    today_rows = [
        {"action": "buy", "amount_base": "10", "fee_base": "0.1", "slippage_base": "0.02"},
        {
            "action": "sell",
            "amount_base": "10",
            "net_pnl_base": "-0.5",
            "fee_base": "0.1",
            "slippage_base": "0.02",
            "execution_cost_mode": "net_costs",
            "entry_cost_mode": "net_costs",
        },
    ]
    sells = [row for row in today_rows if row["action"] == "sell"]
    block = dashboard._activity_block(today_rows, sells, today_rows, sells, sells)
    assert block["today_buys"] == 1
    assert block["today_sell_events"] == 1
    assert block["today_net_pnl"] == -0.5
    assert block["today_fees"] == 0.2
    assert block["today_slippage"] == 0.04
    assert block["week_sell_events"] == 1
    assert block["week_net_pnl"] == -0.5
    assert block["all_sell_events"] == 1
