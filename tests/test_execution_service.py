"""Unit tests for the layer-1 execution service.

The service receives the exchange, the config, the portfolio and the bot-owned
callbacks explicitly, so these tests drive the real code paths with stubs and
never import :mod:`src.trading_bot`.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field, replace
from typing import Any

import ccxt
import pytest

from src.execution_service import (
    TERMINAL_ORDER_STATUSES,
    EntryHooks,
    RealTradeHooks,
    _account_terminal_response,
    _cancel_pending_order,
    _confirmed_fill_with_fallback,
    _market_size_gate,
    _refresh_until_terminal,
    _require_trading_allowed,
    _run_action_step,
    _verify_open_orders_and_owner,
    confirm_order_fill,
    confirm_order_fill_record,
    execute_real_trade,
    open_new_positions,
    order_fill_details,
)
from src.portfolio import Portfolio


@dataclass
class _Config:
    base_currency: str = "EUR"
    min_trade_amount: float = 10.0
    allow_partial_trades: bool = True
    reentry_cooldown_seconds: int = 3600
    max_entry_spread_bps: float = 0.0
    max_entry_cost_bps: float = 0.0
    live_taker_fee_rate: float | None = None
    live_slippage_rate: float | None = None
    kill_switch_file: str = ".trading_kill_switch"


class _ExchangeStub:
    """Minimal ccxt stand-in recording every call the service makes."""

    def __init__(
        self,
        *,
        min_amount: float | None = None,
        buy_order: dict[str, Any] | None = None,
        sell_order: dict[str, Any] | None = None,
        open_orders: list[dict[str, Any]] | None = None,
        closed_orders: list[dict[str, Any]] | None = None,
        order_error: Exception | None = None,
        open_error: Exception | None = None,
        open_notlist: bool = False,
    ) -> None:
        self.min_amount = min_amount
        self.buy_order = {"id": "buy-1", "status": "closed"} if buy_order is None else buy_order
        self.sell_order = {"id": "sell-1", "status": "closed"} if sell_order is None else sell_order
        self.open_orders = open_orders or []
        self.closed_orders = closed_orders
        self.order_error = order_error
        self.open_error = open_error
        self.open_notlist = open_notlist
        self.calls: list[tuple[Any, ...]] = []

    def market(self, symbol: str) -> dict[str, Any]:
        self.calls.append(("market", symbol))
        return {"limits": {"amount": {"min": self.min_amount}}}

    def fetch_open_orders(self, symbol: str) -> list[dict[str, Any]]:
        self.calls.append(("open_orders", symbol))
        if self.open_error is not None:
            raise self.open_error
        if self.open_notlist:
            return "not-a-list"  # type: ignore[return-value]
        return self.open_orders

    def fetch_closed_orders(self, symbol: str) -> list[dict[str, Any]]:
        self.calls.append(("closed_orders", symbol))
        if self.closed_orders is None:
            raise ccxt.NotSupported("closed orders unavailable")
        return self.closed_orders

    def create_market_buy_order(
        self, symbol: str, amount: float, params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.calls.append(("buy", symbol, amount)
                          if not params else ("buy", symbol, amount, params))
        if self.order_error:
            raise self.order_error
        return self.buy_order

    def create_market_sell_order(
        self, symbol: str, amount: float, params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.calls.append(("sell", symbol, amount)
                          if not params else ("sell", symbol, amount, params))
        if self.order_error:
            raise self.order_error
        return self.sell_order


class _FillExchangeStub:
    """Exchange stand-in for the fill-confirmation state machine.

    Records the exact ``cancel_order`` / ``fetch_order`` call sequence and can be
    configured to raise on either side, so the cancel-error chaining stays pinned.
    """

    def __init__(
        self,
        *,
        cancel_error: Exception | None = None,
        fetch_result: Any = None,
        fetch_error: Exception | None = None,
    ) -> None:
        self.cancel_error = cancel_error
        self.fetch_result = fetch_result
        self.fetch_error = fetch_error
        self.calls: list[tuple[Any, ...]] = []

    def cancel_order(self, order_id: Any, symbol: str) -> dict[str, Any]:
        self.calls.append(("cancel_order", order_id, symbol))
        if self.cancel_error is not None:
            raise self.cancel_error
        return {"id": order_id, "status": "canceled"}

    def fetch_order(self, order_id: Any, symbol: str) -> Any:
        self.calls.append(("fetch_order", order_id, symbol))
        if self.fetch_error is not None:
            raise self.fetch_error
        return self.fetch_result


class _Recorder:
    """Records every hook invocation the service performs."""

    def __init__(self, *, fill: tuple[float, float, float] | None = None,
                 fill_error: Exception | None = None) -> None:
        self.fill = fill
        self.fill_error = fill_error
        self.events: list[Any] = []
        self.journal_rows: list[dict[str, Any]] = []

    def confirm_fill(self, order, symbol, requested_amount, fallback_price):
        self.events.append(("confirm_fill", order.get("id")))
        if self.fill_error:
            raise self.fill_error
        assert self.fill is not None
        return self.fill

    def record_close_performance(self, entry_trade, average, sold_amount, **kwargs):
        self.events.append(("close_performance", average, sold_amount, kwargs))
        return 5.0, 10.0, 60.0

    def trade_excursion_metrics(self, entry_trade):
        self.events.append(("excursion",))
        return 1.5, -0.5

    def append_trade_journal(self, row):
        self.journal_rows.append(row)
        self.events.append(("journal", row["action"], row["price"]))
        return row

    def register_buy_timestamp(self):
        self.events.append(("buy_ts",))

    def register_sell_timestamp(self, coin):
        self.events.append(("sell_ts", coin))

    def update_portfolio_balance(self):
        self.events.append(("balance",))

    def real_hooks(self) -> RealTradeHooks:
        return RealTradeHooks(
            confirm_fill=self.confirm_fill,
            record_close_performance=self.record_close_performance,
            trade_excursion_metrics=self.trade_excursion_metrics,
            append_trade_journal=self.append_trade_journal,
            register_buy_timestamp=self.register_buy_timestamp,
            register_sell_timestamp=self.register_sell_timestamp,
            update_portfolio_balance=self.update_portfolio_balance,
        )


def _performance() -> dict[str, Any]:
    return {
        "buys": 0,
        "sells": 0,
        "by_source": defaultdict(
            lambda: {"buys": 0, "sells": 0, "pnl": 0.0}),
    }


def _portfolio(cash: float = 1000.0) -> Portfolio:
    portfolio = Portfolio("EUR")
    portfolio.cash = cash
    portfolio.save_state = lambda *args, **kwargs: True  # type: ignore[method-assign]
    return portfolio


# ---------------------------------------------------------------------------
# Fill details / confirmation
# ---------------------------------------------------------------------------
def test_terminal_order_statuses_are_shared_with_the_confirmation_state_machine():
    assert "closed" in TERMINAL_ORDER_STATUSES
    assert "rejected" in TERMINAL_ORDER_STATUSES


def test_order_fill_details_prefers_reported_partial_fill():
    filled, average, cost = order_fill_details(
        {"status": "closed", "amount": 1.0, "filled": 0.4,
         "average": 102.0, "cost": 40.8},
        requested_amount=1.0,
        fallback_price=100.0,
    )
    assert (filled, average, cost) == (0.4, 102.0, 40.8)


def test_confirm_order_fill_refreshes_a_non_terminal_order():
    exchange = _ExchangeStub()
    exchange.fetch_order = lambda order_id, symbol: {  # type: ignore[method-assign]
        "id": order_id,
        "status": "closed",
        "filled": 0.75,
        "average": 101.0,
        "cost": 75.75,
    }
    exchange.cancel_order = lambda order_id, symbol: {}  # type: ignore[method-assign]

    details = confirm_order_fill(
        exchange,
        {"id": "order-1", "status": "open", "amount": 1.0},
        "BTC/EUR",
        requested_amount=1.0,
        fallback_price=100.0,
    )
    assert details == (0.75, 101.0, 75.75)


def test_confirm_order_fill_rejects_an_order_that_stays_non_terminal():
    exchange = _ExchangeStub()
    exchange.cancel_order = lambda order_id, symbol: {}  # type: ignore[method-assign]
    exchange.fetch_order = lambda order_id, symbol: {  # type: ignore[method-assign]
        "id": order_id, "status": "open", "filled": 0.5, "amount": 1.0,
    }

    with pytest.raises(ValueError, match="non-terminal"):
        confirm_order_fill(
            exchange,
            {"id": "order-2", "status": "open", "amount": 1.0},
            "BTC/EUR",
            requested_amount=1.0,
            fallback_price=100.0,
        )


def test_confirm_order_fill_needs_an_order_id_for_an_unconfirmed_response():
    with pytest.raises(ValueError, match="no usable order ID"):
        confirm_order_fill(
            _ExchangeStub(),
            {"status": "open", "amount": 1.0},
            "BTC/EUR",
            requested_amount=1.0,
            fallback_price=100.0,
        )


# ---------------------------------------------------------------------------
# Fill confirmation state machine - pinned behaviour of the extracted stages
# ---------------------------------------------------------------------------
def _terminal_order(**overrides) -> dict[str, Any]:
    order: dict[str, Any] = {
        "id": "order-1",
        "status": "closed",
        "filled": 1.0,
        "average": 100.0,
        "cost": 100.0,
    }
    order.update(overrides)
    return order


def _refreshed_order(**overrides) -> dict[str, Any]:
    order: dict[str, Any] = {
        "id": "order-1",
        "status": "closed",
        "filled": 0.75,
        "average": 101.0,
        "cost": 75.75,
    }
    order.update(overrides)
    return order


def test_record_returns_the_original_order_for_a_terminal_response():
    exchange = _FillExchangeStub(fetch_result=_refreshed_order())
    order = _terminal_order()

    filled, average, cost, used = confirm_order_fill_record(
        exchange, order, "BTC/EUR", requested_amount=1.0, fallback_price=99.0)

    assert (filled, average, cost) == (1.0, 100.0, 100.0)
    assert used is order
    assert exchange.calls == []


@pytest.mark.parametrize("status", sorted(TERMINAL_ORDER_STATUSES))
def test_record_accounts_every_terminal_status_without_refreshing(status):
    exchange = _FillExchangeStub()
    filled, average, cost, used = confirm_order_fill_record(
        exchange, _terminal_order(status=status), "BTC/EUR",
        requested_amount=1.0, fallback_price=99.0)

    assert (filled, average, cost, used["status"]) == (1.0, 100.0, 100.0, status)
    assert exchange.calls == []


def test_record_treats_a_mixed_case_terminal_status_as_terminal():
    exchange = _FillExchangeStub()
    filled, average, cost, used = confirm_order_fill_record(
        exchange, _terminal_order(status="CLOSED"), "BTC/EUR",
        requested_amount=1.0, fallback_price=99.0)

    assert (filled, average, cost) == (1.0, 100.0, 100.0)
    assert used["status"] == "CLOSED"
    assert exchange.calls == []


def test_record_needs_an_order_id_when_a_terminal_response_has_no_fill_details():
    exchange = _FillExchangeStub()
    with pytest.raises(ValueError) as excinfo:
        confirm_order_fill_record(
            exchange, {"status": "closed", "filled": 0.0}, "BTC/EUR",
            requested_amount=1.0, fallback_price=100.0)

    assert str(excinfo.value) == (
        "Terminal order response has no usable fill details or order ID."
    )
    assert isinstance(excinfo.value.__cause__, ValueError)
    assert str(excinfo.value.__cause__) == (
        "Exchange order response contains invalid fill details."
    )
    assert exchange.calls == []


@pytest.mark.parametrize("order_id", [None, "", 0])
def test_record_rejects_a_terminal_response_without_usable_id_or_fill(order_id):
    order = {"status": "closed", "filled": 0.0}
    if order_id is not None:
        order["id"] = order_id
    with pytest.raises(ValueError, match="no usable fill details or order ID"):
        confirm_order_fill_record(
            _FillExchangeStub(), order, "BTC/EUR",
            requested_amount=1.0, fallback_price=100.0)


def test_record_refreshes_a_broken_terminal_response_without_cancelling():
    exchange = _FillExchangeStub(fetch_result=_refreshed_order())
    filled, average, cost, used = confirm_order_fill_record(
        exchange, _terminal_order(filled=0.0), "BTC/EUR",
        requested_amount=1.0, fallback_price=99.0)

    assert (filled, average, cost) == (0.75, 101.0, 75.75)
    assert used is exchange.fetch_result
    assert exchange.calls == [("fetch_order", "order-1", "BTC/EUR")]


def test_record_needs_an_order_id_for_an_unconfirmed_response():
    with pytest.raises(ValueError) as excinfo:
        confirm_order_fill_record(
            _FillExchangeStub(), {"status": "open", "amount": 1.0}, "BTC/EUR",
            requested_amount=1.0, fallback_price=100.0)

    assert str(excinfo.value) == "Unconfirmed order response has no usable order ID."
    assert excinfo.value.__cause__ is None


def test_record_needs_an_exchange_for_an_unconfirmed_response():
    with pytest.raises(ValueError, match="no usable order ID"):
        confirm_order_fill_record(
            None, {"id": "order-1", "status": "open"}, "BTC/EUR",
            requested_amount=1.0, fallback_price=100.0)


@pytest.mark.parametrize("order", [None, "not a dict", 7, ["list"]])
def test_record_rejects_a_non_object_order_response(order):
    with pytest.raises(TypeError, match="not an object"):
        confirm_order_fill_record(
            _FillExchangeStub(), order, "BTC/EUR",
            requested_amount=1.0, fallback_price=100.0)


def test_record_cancel_is_skipped_for_a_terminal_response():
    exchange = _FillExchangeStub(
        cancel_error=ccxt.ExchangeError("must not be called"),
        fetch_result=_refreshed_order(),
    )
    confirm_order_fill_record(
        exchange, _terminal_order(filled=0.0), "BTC/EUR",
        requested_amount=1.0, fallback_price=99.0)

    assert exchange.calls == [("fetch_order", "order-1", "BTC/EUR")]


@pytest.mark.parametrize("error", [ccxt.OrderNotFound("gone"), ccxt.InvalidOrder("bad")])
def test_record_ignores_order_level_cancel_errors(error):
    exchange = _FillExchangeStub(cancel_error=error, fetch_result=_refreshed_order())
    filled, average, cost, _ = confirm_order_fill_record(
        exchange, {"id": "order-1", "status": "open"}, "BTC/EUR",
        requested_amount=1.0, fallback_price=99.0)

    assert (filled, average, cost) == (0.75, 101.0, 75.75)
    assert exchange.calls == [
        ("cancel_order", "order-1", "BTC/EUR"),
        ("fetch_order", "order-1", "BTC/EUR"),
    ]


@pytest.mark.parametrize("error", [ccxt.NetworkError("net"), ccxt.ExchangeError("no")])
def test_record_keeps_a_cancel_error_as_the_cause_of_a_non_terminal_refresh(error):
    exchange = _FillExchangeStub(
        cancel_error=error,
        fetch_result={"id": "order-1", "status": "open", "filled": 0.5},
    )
    with pytest.raises(ValueError, match="remains non-terminal") as excinfo:
        confirm_order_fill_record(
            exchange, {"id": "order-1", "status": "open"}, "BTC/EUR",
            requested_amount=1.0, fallback_price=99.0)

    assert excinfo.value.__cause__ is error
    assert str(excinfo.value) == (
        "Order order-1 remains non-terminal (open); "
        "fill state is not safe to account."
    )


def test_record_reports_an_unknown_status_when_refresh_reports_none():
    exchange = _FillExchangeStub(
        fetch_result={"id": "order-1", "status": None, "filled": 0.5},
    )
    with pytest.raises(ValueError) as excinfo:
        confirm_order_fill_record(
            exchange, {"id": "order-1", "status": "open"}, "BTC/EUR",
            requested_amount=1.0, fallback_price=99.0)

    assert str(excinfo.value) == (
        "Order order-1 remains non-terminal (none); "
        "fill state is not safe to account."
    )
    assert excinfo.value.__cause__ is None


@pytest.mark.parametrize("error", [ccxt.NetworkError("net"), ccxt.ExchangeError("no")])
def test_record_wraps_a_refresh_failure_with_the_refresh_message(error):
    exchange = _FillExchangeStub(fetch_error=error)
    with pytest.raises(ValueError) as excinfo:
        confirm_order_fill_record(
            exchange, {"id": "order-1", "status": "open"}, "BTC/EUR",
            requested_amount=1.0, fallback_price=99.0)

    assert str(excinfo.value) == (
        "Could not refresh order order-1 to confirm its final state."
    )
    assert excinfo.value.__cause__ is error


def test_record_propagates_an_unexpected_cancel_error_unwrapped():
    exchange = _FillExchangeStub(
        cancel_error=RuntimeError("boom"), fetch_result=_refreshed_order())
    with pytest.raises(RuntimeError, match="boom") as excinfo:
        confirm_order_fill_record(
            exchange, {"id": "order-1", "status": "open"}, "BTC/EUR",
            requested_amount=1.0, fallback_price=99.0)

    assert excinfo.value.__cause__ is None
    assert exchange.calls == [("cancel_order", "order-1", "BTC/EUR")]


@pytest.mark.parametrize("refreshed", [None, "nope", 5, ["not", "a", "dict"]])
def test_record_rejects_a_non_object_refresh(refreshed):
    exchange = _FillExchangeStub(fetch_result=refreshed)
    with pytest.raises(TypeError) as excinfo:
        confirm_order_fill_record(
            exchange, {"id": "order-1", "status": "open"}, "BTC/EUR",
            requested_amount=1.0, fallback_price=99.0)

    assert str(excinfo.value) == "Order order-1 refresh returned an invalid response."


def test_record_cannot_recover_a_broken_terminal_response_by_re_reading_it():
    # A terminal response with usable details is accounted before any refresh, so
    # the fallback re-read of the original order can only see the same broken
    # payload it already rejected - the branch can never succeed.
    exchange = _FillExchangeStub(
        fetch_result={"id": "order-1", "status": "closed", "filled": 0.0})
    with pytest.raises(ValueError, match="no usable confirmed fill details"):
        confirm_order_fill_record(
            exchange, _terminal_order(filled="not a number"), "BTC/EUR",
            requested_amount=1.0, fallback_price=99.0)

    assert exchange.calls == [("fetch_order", "order-1", "BTC/EUR")]


def test_record_raises_when_both_terminal_and_refresh_are_unusable():
    exchange = _FillExchangeStub(
        fetch_result={"id": "order-1", "status": "closed", "filled": 0.0})
    with pytest.raises(ValueError) as excinfo:
        confirm_order_fill_record(
            exchange, _terminal_order(filled=0.0), "BTC/EUR",
            requested_amount=1.0, fallback_price=99.0)

    assert str(excinfo.value) == (
        "Order order-1 has no usable confirmed fill details."
    )
    assert isinstance(excinfo.value.__cause__, ValueError)
    assert str(excinfo.value.__cause__) == (
        "Exchange order response contains invalid fill details."
    )


def test_record_does_not_fall_back_for_a_non_terminal_response():
    exchange = _FillExchangeStub(
        fetch_result={"id": "order-1", "status": "closed", "filled": 0.0})
    with pytest.raises(ValueError, match="no usable confirmed fill details") as excinfo:
        confirm_order_fill_record(
            exchange, {"id": "order-1", "status": "open", "filled": 1.0,
                       "average": 100.0, "cost": 100.0},
            "BTC/EUR", requested_amount=1.0, fallback_price=99.0)

    assert excinfo.value.__cause__ is not None
    assert str(excinfo.value.__cause__) == (
        "Exchange order response contains invalid fill details."
    )
    # The pending response is cancelled before it is refreshed, and the usable
    # details of the original response are deliberately not reused.
    assert exchange.calls == [
        ("cancel_order", "order-1", "BTC/EUR"),
        ("fetch_order", "order-1", "BTC/EUR"),
    ]


def test_confirm_order_fill_delegates_to_the_record_variant():
    exchange = _FillExchangeStub(fetch_result=_refreshed_order())
    details = confirm_order_fill(
        exchange, {"id": "order-1", "status": "open"}, "BTC/EUR",
        requested_amount=1.0, fallback_price=99.0)

    assert details == (0.75, 101.0, 75.75)


def test_account_terminal_response_reports_status_id_and_fill():
    order = _terminal_order()
    status, order_id, fill = _account_terminal_response(order, None, 1.0, 99.0)

    assert (status, order_id) == ("closed", None)
    assert fill == (1.0, 100.0, 100.0, order)

    broken = {"id": "order-2", "status": "open", "amount": 1.0}
    status, order_id, fill = _account_terminal_response(
        broken, _FillExchangeStub(), 1.0, 99.0)
    assert (status, order_id, fill) == ("open", "order-2", None)


def test_account_terminal_response_raises_for_a_broken_terminal_without_id():
    with pytest.raises(ValueError, match="no usable fill details or order ID"):
        _account_terminal_response(
            {"status": "rejected", "filled": 0.0}, None, 1.0, 99.0)


def test_cancel_pending_order_is_a_no_op_for_a_terminal_status():
    exchange = _FillExchangeStub(cancel_error=ccxt.ExchangeError("must not run"))

    assert _cancel_pending_order(exchange, "order-1", "BTC/EUR", "closed") is None
    assert exchange.calls == []

    error = ccxt.NetworkError("net")
    pending = _FillExchangeStub(cancel_error=error)
    assert _cancel_pending_order(pending, "order-1", "BTC/EUR", "open") is error
    assert pending.calls == [("cancel_order", "order-1", "BTC/EUR")]


def test_refresh_until_terminal_returns_a_terminal_refresh():
    refreshed = _refreshed_order()
    exchange = _FillExchangeStub(fetch_result=refreshed)

    assert _refresh_until_terminal(exchange, "order-1", "BTC/EUR", None) is refreshed
    assert exchange.calls == [("fetch_order", "order-1", "BTC/EUR")]


def test_confirmed_fill_with_fallback_prefers_the_refresh():
    refreshed = _refreshed_order()
    original = _terminal_order()
    result = _confirmed_fill_with_fallback(
        refreshed, original, "open", "order-1", 1.0, 99.0)

    assert result == (0.75, 101.0, 75.75, refreshed)


# ---------------------------------------------------------------------------
# Real trade execution
# ---------------------------------------------------------------------------
def test_real_buy_accounts_the_confirmed_fill():
    config = _Config()
    portfolio = _portfolio()
    performance = _performance()
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))
    exchange = _ExchangeStub()

    executed = execute_real_trade(
        exchange, config, portfolio, performance, recorder.real_hooks(),
        "BTC", "buy", 100.0, 50.0,
        signal_source="ai_copilot", signal_confidence=0.8,
        recommendation="BUY", reason="ENTRY",
    )

    assert executed is True
    assert exchange.calls == [
        ("market", "BTC/EUR"), ("open_orders", "BTC/EUR"),
        ("buy", "BTC/EUR", 0.5),
    ]
    trade = portfolio.open_trades["BTC"]
    assert trade["amount_coin"] == 0.5
    assert trade["amount_base"] == 50.0
    assert trade["signal_source"] == "ai_copilot"
    assert performance["buys"] == 1
    assert performance["by_source"]["ai_copilot"]["buys"] == 1
    assert recorder.events == [
        ("confirm_fill", "buy-1"),
        ("buy_ts",),
        ("journal", "buy", 100.0),
        ("balance",),
    ]


def test_real_buy_includes_reported_quote_fee_in_entry_basis():
    config = _Config()
    portfolio = _portfolio()
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))
    exchange = _ExchangeStub(buy_order={
        "id": "buy-fee", "status": "closed",
        "fees": [{"cost": 0.2, "currency": "EUR"}],
    })

    executed = execute_real_trade(
        exchange, config, portfolio, _performance(), recorder.real_hooks(),
        "BTC", "buy", 100.0, 50.0,
    )

    assert executed is True
    assert portfolio.open_trades["BTC"]["amount_base"] == pytest.approx(50.2)
    assert portfolio.open_trades["BTC"]["entry_fee_known"] is True
    assert recorder.journal_rows[0]["fee_base"] == pytest.approx(0.2)
    assert recorder.journal_rows[0]["amount_base"] == pytest.approx(50.2)
    assert recorder.journal_rows[0]["execution_cost_mode"] == "live_exchange"


def test_real_buy_without_confirmable_fill_latches_kill_switch(tmp_path):
    config = _Config()
    config.kill_switch_file = str(tmp_path / "STOP")
    portfolio = _portfolio()
    performance = _performance()
    recorder = _Recorder(fill_error=ValueError("remains non-terminal"))
    exchange = _ExchangeStub()

    executed = execute_real_trade(
        exchange, config, portfolio, performance, recorder.real_hooks(),
        "BTC", "buy", 100.0, 50.0,
    )

    assert executed is False
    assert portfolio.open_trades == {}
    assert performance["buys"] == 0
    assert ("balance",) not in recorder.events
    assert "uncertain_order_outcome" in (tmp_path / "STOP").read_text()


def test_real_buy_submission_timeout_latches_kill_switch(tmp_path):
    config = _Config()
    config.kill_switch_file = str(tmp_path / "STOP")
    exchange = _ExchangeStub(order_error=ccxt.NetworkError("submission timeout"))
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))

    executed = execute_real_trade(
        exchange, config, _portfolio(), _performance(), recorder.real_hooks(),
        "BTC", "buy", 100.0, 50.0,
    )

    assert executed is False
    assert "uncertain_order_outcome" in (tmp_path / "STOP").read_text()
    assert recorder.events == []


def test_real_sell_updates_the_remaining_position_on_a_partial_fill():
    config = _Config()
    portfolio = _portfolio()
    portfolio.holdings["BTC"] = 1.0
    portfolio.open_trades["BTC"] = {
        "buy_price": 90.0, "amount_coin": 1.0, "amount_base": 90.0,
        "signal_source": "rules", "signal_confidence": None,
        "recommendation": "HOLD",
    }
    performance = _performance()
    recorder = _Recorder(fill=(0.4, 110.0, 44.0))
    exchange = _ExchangeStub()

    executed = execute_real_trade(
        exchange, config, portfolio, performance, recorder.real_hooks(),
        "BTC", "sell", 110.0, 44.0, reason="TAKE_PROFIT",
    )

    assert executed is True
    assert portfolio.open_trades["BTC"]["amount_coin"] == pytest.approx(0.6)
    assert portfolio.open_trades["BTC"]["amount_base"] == pytest.approx(54.0)
    assert ("sell_ts", "BTC") in recorder.events
    assert ("balance",) in recorder.events


def test_real_sell_closes_the_position_completely():
    config = _Config()
    portfolio = _portfolio()
    portfolio.holdings["BTC"] = 1.0
    portfolio.open_trades["BTC"] = {
        "buy_price": 90.0, "amount_coin": 1.0, "amount_base": 90.0,
    }
    recorder = _Recorder(fill=(1.0, 110.0, 110.0))
    exchange = _ExchangeStub()

    executed = execute_real_trade(
        exchange, config, portfolio, performance=_performance(),
        hooks=recorder.real_hooks(), coin="BTC", action="sell",
        price=110.0, amount_in_base_currency=110.0,
    )

    assert executed is True
    assert "BTC" not in portfolio.open_trades


def test_real_sell_uses_reported_quote_fee_for_net_proceeds():
    portfolio = _portfolio()
    portfolio.holdings["BTC"] = 1.0
    portfolio.open_trades["BTC"] = {
        "buy_price": 90.0, "amount_coin": 1.0, "amount_base": 90.2,
        "entry_fee_known": True,
    }
    recorder = _Recorder(fill=(1.0, 110.0, 110.0))
    exchange = _ExchangeStub(sell_order={
        "id": "sell-fee", "status": "closed",
        "fees": [{"cost": 0.22, "currency": "EUR"}],
    })

    executed = execute_real_trade(
        exchange, _Config(), portfolio, _performance(), recorder.real_hooks(),
        "BTC", "sell", 110.0, 110.0,
    )

    assert executed is True
    close_call = next(event for event in recorder.events if event[0] == "close_performance")
    assert close_call[3]["net_proceeds"] == pytest.approx(109.78)
    assert recorder.journal_rows[0]["net_pnl_base"] == pytest.approx(5.0)
    assert recorder.journal_rows[0]["fee_base"] == pytest.approx(0.22)


def test_real_sell_does_not_label_unknown_fee_pnl_as_net():
    portfolio = _portfolio()
    portfolio.holdings["BTC"] = 1.0
    portfolio.open_trades["BTC"] = {
        "buy_price": 90.0, "amount_coin": 1.0, "amount_base": 90.0,
    }
    recorder = _Recorder(fill=(1.0, 110.0, 110.0))
    exchange = _ExchangeStub(sell_order={
        "id": "sell-fee-unknown", "status": "closed",
        "fees": [{"cost": 0.01, "currency": "KCS"}],
    })

    executed = execute_real_trade(
        exchange, _Config(), portfolio, _performance(), recorder.real_hooks(),
        "BTC", "sell", 110.0, 110.0,
    )

    assert executed is True
    row = recorder.journal_rows[0]
    assert row["pnl_base"] == ""
    assert row["net_pnl_base"] == ""
    assert row["execution_cost_mode"] == "live_fee_unknown"
    assert '"currency": "KCS"' in row["exchange_fees"]


def test_real_sell_without_holdings_is_refused_before_the_order():
    recorder = _Recorder(fill=(1.0, 110.0, 110.0))
    exchange = _ExchangeStub()

    executed = execute_real_trade(
        exchange, _Config(), _portfolio(), _performance(), recorder.real_hooks(),
        "BTC", "sell", 110.0, 110.0,
    )

    assert executed is False
    assert exchange.calls == [
        ("market", "BTC/EUR"), ("open_orders", "BTC/EUR")]
    assert recorder.events == []


def test_real_trade_refuses_to_order_when_exchange_has_open_orders():
    exchange = _ExchangeStub(open_orders=[{"id": "pending"}])
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))

    executed = execute_real_trade(
        exchange, _Config(), _portfolio(), _performance(), recorder.real_hooks(),
        "BTC", "buy", 100.0, 50.0,
    )

    assert executed is False
    assert exchange.calls == [("market", "BTC/EUR"), ("open_orders", "BTC/EUR")]
    assert recorder.events == []


def test_real_trade_checks_execution_lease_before_order():
    exchange = _ExchangeStub()
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))
    hooks = replace(
        recorder.real_hooks(),
        assert_execution_owner=lambda: (_ for _ in ()).throw(
            RuntimeError("cluster lease lost")),
    )

    with pytest.raises(RuntimeError, match="cluster lease lost"):
        execute_real_trade(
            exchange, _Config(), _portfolio(), _performance(), hooks,
            "BTC", "buy", 100.0, 50.0,
        )

    assert exchange.calls == [("market", "BTC/EUR"), ("open_orders", "BTC/EUR")]
    assert recorder.events == []


def test_trade_below_the_exchange_minimum_is_not_sent():
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))
    exchange = _ExchangeStub(min_amount=1.0)

    executed = execute_real_trade(
        exchange, _Config(), _portfolio(), _performance(), recorder.real_hooks(),
        "BTC", "buy", 100.0, 50.0,
    )

    assert executed is False
    assert exchange.calls == [("market", "BTC/EUR")]
    assert recorder.events == []


@pytest.mark.parametrize(
    "error",
    [
        ccxt.InsufficientFunds("no funds"),
        ccxt.InvalidOrder("bad order"),
        ccxt.NetworkError("timeout"),
        ccxt.ExchangeError("rejected"),
        ccxt.BaseError("exchange problem"),
    ],
)
def test_exchange_errors_are_reported_as_a_failed_trade(error, caplog, tmp_path):
    exchange = _ExchangeStub(order_error=error)
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))
    config = _Config()
    config.kill_switch_file = str(tmp_path / "STOP")

    with caplog.at_level(logging.ERROR, logger="src.execution_service"):
        executed = execute_real_trade(
            exchange, config, _portfolio(), _performance(),
            recorder.real_hooks(), "BTC", "buy", 100.0, 50.0,
        )

    assert executed is False
    assert recorder.events == []
    assert "buy BTC" in caplog.text or "Insufficient funds" in caplog.text


def test_real_trade_requires_an_exchange(caplog):
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))

    with caplog.at_level(logging.ERROR, logger="src.execution_service"):
        executed = execute_real_trade(
            None, _Config(), _portfolio(), _performance(),
            recorder.real_hooks(), "BTC", "buy", 100.0, 50.0,
        )

    assert executed is False
    assert "without an exchange" in caplog.text


@pytest.mark.parametrize("action", ["buy", "sell"])
def test_kill_switch_blocks_live_orders_before_exchange_call(tmp_path, action):
    kill_switch = tmp_path / "STOP_TRADING"
    kill_switch.touch()
    config = _Config()
    config.kill_switch_file = str(kill_switch)
    portfolio = _portfolio()
    portfolio.holdings["BTC"] = 1.0
    exchange = _ExchangeStub()
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))

    executed = execute_real_trade(
        exchange, config, portfolio, _performance(), recorder.real_hooks(),
        "BTC", action, 100.0, 50.0,
    )

    assert executed is False
    assert exchange.calls == []
    assert recorder.events == []


# ---------------------------------------------------------------------------
# Real trade stages - pinned behaviour of the extracted stages
# ---------------------------------------------------------------------------
def test_require_trading_allowed_rejects_a_latched_kill_switch(tmp_path, caplog):
    kill_switch = tmp_path / "STOP_TRADING"
    kill_switch.touch()
    config = _Config()
    config.kill_switch_file = str(kill_switch)

    with caplog.at_level(logging.CRITICAL, logger="src.execution_service"):
        allowed = _require_trading_allowed(
            _ExchangeStub(), config, "buy", "BTC",
            logging.getLogger("src.execution_service"))

    assert allowed is False
    assert "kill switch is active" in caplog.text


def test_require_trading_allowed_rejects_a_missing_exchange(caplog):
    with caplog.at_level(logging.ERROR, logger="src.execution_service"):
        allowed = _require_trading_allowed(
            None, _Config(), "sell", "BTC",
            logging.getLogger("src.execution_service"))

    assert allowed is False
    assert "without an exchange" in caplog.text


def test_require_trading_allowed_accepts_a_live_exchange():
    assert _require_trading_allowed(
        _ExchangeStub(), _Config(), "buy", "BTC",
        logging.getLogger("src.execution_service")) is True


def test_market_size_gate_hands_the_market_back_on_rejection():
    exchange = _ExchangeStub(min_amount=1.0)

    market, ok = _market_size_gate(
        exchange, _Config(), "BTC", 100.0, 50.0, "BTC/EUR",
        logging.getLogger("src.execution_service"))

    assert ok is False
    assert market == {"limits": {"amount": {"min": 1.0}}}
    assert exchange.calls == [("market", "BTC/EUR")]


def test_market_size_gate_accepts_when_the_exchange_publishes_no_minimum():
    exchange = _ExchangeStub(min_amount=None)

    market, ok = _market_size_gate(
        exchange, _Config(), "BTC", 100.0, 50.0, "BTC/EUR",
        logging.getLogger("src.execution_service"))

    assert ok is True
    assert market == {"limits": {"amount": {"min": None}}}


def test_market_size_gate_accepts_at_the_published_minimum():
    exchange = _ExchangeStub(min_amount=0.5)

    assert _market_size_gate(
        exchange, _Config(), "BTC", 100.0, 50.0, "BTC/EUR",
        logging.getLogger("src.execution_service"))[1] is True


@pytest.mark.parametrize(
    "stub_kwargs",
    [{"open_error": AttributeError("no fetch_open_orders")},
     {"open_error": ccxt.NetworkError("unreachable")},
     {"open_notlist": True},
     {"open_orders": [{"id": "pending"}]}],
)
def test_verify_open_orders_fails_closed_on_unreadable_or_occupied_state(stub_kwargs, caplog):
    exchange = _ExchangeStub(**stub_kwargs)
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))

    with caplog.at_level(logging.ERROR, logger="src.execution_service"):
        ok = _verify_open_orders_and_owner(
            exchange, recorder.real_hooks(), "BTC/EUR",
            logging.getLogger("src.execution_service"))

    assert ok is False
    assert exchange.calls == [("open_orders", "BTC/EUR")]
    assert recorder.events == []


def test_verify_open_orders_takes_the_execution_lease_once_clear():
    exchange = _ExchangeStub()
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))
    hooks = replace(recorder.real_hooks(),
                    assert_execution_owner=lambda: recorder.events.append(("owner",)))

    assert _verify_open_orders_and_owner(
        exchange, hooks, "BTC/EUR",
        logging.getLogger("src.execution_service")) is True
    assert recorder.events == [("owner",)]


def test_run_action_step_lets_an_unknown_action_reach_the_balance_refresh():
    exchange = _ExchangeStub()
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))

    ok = _run_action_step(
        exchange, _Config(), _portfolio(), _performance(), recorder.real_hooks(),
        "BTC", "hold", 100.0, 50.0, "BTC/EUR", None,
        signal_source="rules", signal_confidence=None,
        recommendation="HOLD", reason="", client_order_id=None,
        logger=logging.getLogger("src.execution_service"))

    assert ok is True
    assert exchange.calls == []
    assert recorder.events == []


def test_run_action_step_stops_when_the_buy_side_fails(tmp_path):
    config = _Config()
    config.kill_switch_file = str(tmp_path / "STOP")
    exchange = _ExchangeStub()
    recorder = _Recorder(fill_error=ValueError("remains non-terminal"))

    ok = _run_action_step(
        exchange, config, _portfolio(), _performance(), recorder.real_hooks(),
        "BTC", "buy", 100.0, 50.0, "BTC/EUR", None,
        signal_source="rules", signal_confidence=None,
        recommendation="BUY", reason="ENTRY", client_order_id=None,
        logger=logging.getLogger("src.execution_service"))

    assert ok is False
    assert exchange.calls == [("buy", "BTC/EUR", 0.5)]
    assert recorder.events == [("confirm_fill", "buy-1")]


def test_run_action_step_runs_the_sell_side():
    exchange = _ExchangeStub()
    portfolio = _portfolio()
    portfolio.holdings["BTC"] = 1.0
    portfolio.open_trades["BTC"] = {
        "buy_price": 90.0, "amount_coin": 1.0, "amount_base": 90.0,
        "signal_source": "rules", "signal_confidence": None,
        "recommendation": "HOLD",
    }
    performance = _performance()
    recorder = _Recorder(fill=(1.0, 110.0, 110.0))

    ok = _run_action_step(
        exchange, _Config(), portfolio, performance, recorder.real_hooks(),
        "BTC", "sell", 110.0, 110.0, "BTC/EUR", None,
        signal_source="rules", signal_confidence=None,
        recommendation="SELL", reason="EXIT", client_order_id=None,
        logger=logging.getLogger("src.execution_service"))

    assert ok is True
    assert exchange.calls == [("sell", "BTC/EUR", 1.0)]
    assert portfolio.open_trades == {}
    assert portfolio.holdings["BTC"] == 1.0
    assert recorder.journal_rows[0]["action"] == "sell"
    assert recorder.events[-1] == ("sell_ts", "BTC")


# ---------------------------------------------------------------------------
# Idempotent submission (audit point 5)
# ---------------------------------------------------------------------------
def test_client_order_id_is_sent_with_the_live_order(tmp_path):
    config = _Config()
    config.kill_switch_file = str(tmp_path / "STOP")
    exchange = _ExchangeStub()
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))

    executed = execute_real_trade(
        exchange, config, _portfolio(), _performance(), recorder.real_hooks(),
        "BTC", "buy", 100.0, 50.0, client_order_id="tb-abcd1234-run0001-7-BTC-buy",
    )

    assert executed is True
    assert exchange.calls == [
        ("market", "BTC/EUR"), ("open_orders", "BTC/EUR"),
        ("buy", "BTC/EUR", 0.5, {"clientOrderId": "tb-abcd1234-run0001-7-BTC-buy"}),
    ]
    row = recorder.journal_rows[0]
    assert row["client_order_id"] == "tb-abcd1234-run0001-7-BTC-buy"


def test_submission_timeout_recovers_the_original_order_without_resubmitting(tmp_path, caplog):
    """A visible order after a network error is accounted, never sent twice."""
    config = _Config()
    config.kill_switch_file = str(tmp_path / "STOP")
    exchange = _ExchangeStub(
        order_error=ccxt.NetworkError("submission timeout"),
        closed_orders=[{
            "id": "filled-1", "clientOrderId": "tb-1-buy", "status": "closed",
            "amount": 0.5, "filled": 0.5, "average": 100.0, "cost": 50.0,
        }],
    )
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))
    portfolio = _portfolio()

    with caplog.at_level(logging.WARNING, logger="src.order_submission"):
        executed = execute_real_trade(
            exchange, config, portfolio, _performance(), recorder.real_hooks(),
            "BTC", "buy", 100.0, 50.0, client_order_id="tb-1-buy",
        )

    assert executed is True
    assert not (tmp_path / "STOP").exists()
    assert [call for call in exchange.calls if call[0] == "buy"] == [
        ("buy", "BTC/EUR", 0.5, {"clientOrderId": "tb-1-buy"})]
    assert portfolio.open_trades["BTC"]["amount_coin"] == 0.5
    assert "accounting for the original order instead of resubmitting" in caplog.text


def test_unrecoverable_submission_timeout_latches_kill_switch_and_stops(tmp_path, caplog):
    config = _Config()
    config.kill_switch_file = str(tmp_path / "STOP")
    exchange = _ExchangeStub(
        order_error=ccxt.NetworkError("submission timeout"), closed_orders=[])
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))

    with caplog.at_level(logging.ERROR, logger="src.execution_service"):
        executed = execute_real_trade(
            exchange, config, _portfolio(), _performance(), recorder.real_hooks(),
            "BTC", "buy", 100.0, 50.0, client_order_id="tb-1-buy",
        )

    assert executed is False
    assert "it is not resubmitted" in caplog.text
    assert "uncertain_order_outcome: BUY BTC" in (tmp_path / "STOP").read_text()
    assert [call for call in exchange.calls if call[0] == "buy"] == [
        ("buy", "BTC/EUR", 0.5, {"clientOrderId": "tb-1-buy"})]
    assert recorder.events == []


def test_live_journal_keeps_requested_amount_and_partial_fill(tmp_path):
    config = _Config()
    config.kill_switch_file = str(tmp_path / "STOP")
    recorder = _Recorder(fill=(0.4, 101.0, 40.4))
    exchange = _ExchangeStub()

    executed = execute_real_trade(
        exchange, config, _portfolio(), _performance(), recorder.real_hooks(),
        "BTC", "buy", 100.0, 50.0, client_order_id="tb-1-buy",
    )

    assert executed is True
    row = recorder.journal_rows[0]
    assert row["requested_amount_coin"] == pytest.approx(0.5)
    assert row["partial_fill"] == 1


def test_live_journal_records_the_pre_trade_cost_estimate():
    config = _Config(live_taker_fee_rate=0.004, live_slippage_rate=0.001)
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))

    executed = execute_real_trade(
        _ExchangeStub(), config, _portfolio(), _performance(),
        recorder.real_hooks(), "BTC", "buy", 100.0, 50.0,
    )

    assert executed is True
    row = recorder.journal_rows[0]
    assert row["est_taker_fee_rate"] == pytest.approx(0.004)
    assert row["est_slippage_rate"] == pytest.approx(0.001)
    assert row["est_fee_base"] == pytest.approx(0.2)
    assert row["est_slippage_base"] == pytest.approx(0.05)
    assert row["est_total_cost_base"] == pytest.approx(0.25)
    assert row["est_cost_pct"] == pytest.approx(0.5)
    # No order book is available for a live order, so the spread stays blank.
    assert row["est_spread_base"] == ""
    assert row["est_spread_bps"] == ""


# ---------------------------------------------------------------------------
# Pre-trade cost budget (audit point 4)
# ---------------------------------------------------------------------------
def _cost_gate_hooks(recorder: _EntryRecorder) -> tuple[EntryHooks, list[str]]:
    base = recorder.hooks()
    news_calls: list[str] = []
    return EntryHooks(
        get_atr=base.get_atr,
        compute_position_size=base.compute_position_size,
        passes_momentum_filter=base.passes_momentum_filter,
        resolve_cooldown_seconds=base.resolve_cooldown_seconds,
        in_reentry_cooldown=base.in_reentry_cooldown,
        execute_trade=base.execute_trade,
        log_blocked_attempts=base.log_blocked_attempts,
        news_veto=lambda coin, candidate: news_calls.append(coin) or (False, "clear"),
    ), news_calls


def test_cost_budget_blocks_before_the_news_veto(caplog):
    recorder = _EntryRecorder()
    hooks, news_calls = _cost_gate_hooks(recorder)
    config = _Config(max_entry_cost_bps=40.0, live_taker_fee_rate=0.0026,
                     live_slippage_rate=0.001)

    with caplog.at_level(logging.INFO, logger="src.entry_candidate_loop"):
        open_new_positions(
            config, _portfolio(), hooks,
            {"BTC": {"price": 100.0}},
            {"BTC": {"score": 80, "recommendation": "BUY",
                     "bid": 99.5, "ask": 100.5}},
            ["BTC"], 1000.0,
            effective_trade_amount=100.0, effective_max_open_trades=3,
            can_open_positions=True, block_reason="",
        )

    assert news_calls == []
    assert recorder.executed == []
    assert recorder.blocked[0]["reason"].startswith("estimated_cost_above_limit")
    assert "Estimated execution cost blocked entry" in caplog.text


def test_cost_budget_allows_an_order_inside_the_budget():
    recorder = _EntryRecorder()
    hooks, news_calls = _cost_gate_hooks(recorder)
    config = _Config(max_entry_cost_bps=500.0, live_taker_fee_rate=0.0026,
                     live_slippage_rate=0.001)

    open_new_positions(
        config, _portfolio(), hooks,
        {"BTC": {"price": 100.0}},
        {"BTC": {"score": 80, "recommendation": "BUY",
                 "bid": 99.9, "ask": 100.1}},
        ["BTC"], 1000.0,
        effective_trade_amount=100.0, effective_max_open_trades=3,
        can_open_positions=True, block_reason="",
    )

    assert news_calls == ["BTC"]
    assert recorder.executed == ["BTC"]


def test_cost_budget_is_disabled_below_one_basis_point():
    recorder = _EntryRecorder()
    hooks, _news_calls = _cost_gate_hooks(recorder)
    config = _Config(max_entry_cost_bps=0.5, live_taker_fee_rate=0.5,
                     live_slippage_rate=0.5)

    open_new_positions(
        config, _portfolio(), hooks,
        {"BTC": {"price": 100.0}},
        {"BTC": {"score": 80, "recommendation": "BUY"}},
        ["BTC"], 1000.0,
        effective_trade_amount=100.0, effective_max_open_trades=3,
        can_open_positions=True, block_reason="",
    )

    assert recorder.executed == ["BTC"]


def test_unmatchable_quote_does_not_add_a_spread_cost():
    recorder = _EntryRecorder()
    hooks, _news_calls = _cost_gate_hooks(recorder)
    config = _Config(max_entry_cost_bps=40.0, live_taker_fee_rate=0.0026,
                     live_slippage_rate=0.001)

    open_new_positions(
        config, _portfolio(), hooks,
        {"BTC": {"price": 100.0}},
        {"BTC": {"score": 80, "recommendation": "BUY",
                 "bid": 80.0, "ask": 82.0, "spread_bps": 250.0}},
        ["BTC"], 1000.0,
        effective_trade_amount=100.0, effective_max_open_trades=3,
        can_open_positions=True, block_reason="",
    )

    assert recorder.executed == ["BTC"]
    assert recorder.blocked == []


# ---------------------------------------------------------------------------
# Entry loop
# ---------------------------------------------------------------------------
@dataclass
class _EntryRecorder:
    atr: float = 5.0
    position_size: float = 100.0
    momentum: tuple[bool, str] = (True, "")
    cooldown_seconds: tuple[int, str] = (3600, "static")
    in_cooldown: tuple[bool, int] = (False, 0)
    succeed: bool = True
    events: list[Any] = field(default_factory=list)
    blocked: list[dict[str, Any]] = field(default_factory=list)
    executed: list[str] = field(default_factory=list)

    def hooks(self) -> EntryHooks:
        return EntryHooks(
            get_atr=lambda coin, period=14: self.atr,
            compute_position_size=self._position_size,
            passes_momentum_filter=lambda coin_data: self.momentum,
            resolve_cooldown_seconds=lambda price, atr: self.cooldown_seconds,
            in_reentry_cooldown=lambda coin, cooldown_seconds=None: self.in_cooldown,
            execute_trade=self._execute_trade,
            log_blocked_attempts=self._log_blocked,
        )

    def _position_size(self, coin, price, atr, portfolio_value, trade_amount, attempt_meta):
        self.events.append(("size", coin, price, atr))
        attempt_meta["position_size_text"] = f"{self.position_size:.2f}"
        return self.position_size

    def _execute_trade(self, coin, action, price, amount, **kwargs):
        self.executed.append(coin)
        if self.succeed:
            self.events.append(("trade", coin, action, price, amount))
            return True
        return False

    def _log_blocked(self, blocked_attempts):
        self.blocked = list(blocked_attempts)


def _entry_args(recorder: _EntryRecorder, coins: list[str], market_data: dict[str, Any]):
    return (
        _Config(),
        _portfolio(),
        recorder.hooks(),
        market_data,
        {coin: {"score": 1, "recommendation": "BUY"} for coin in coins},
        coins,
        1000.0,
    )


def test_risk_guardrail_blocks_every_new_position(caplog):
    recorder = _EntryRecorder()

    with caplog.at_level(logging.WARNING, logger="src.execution_service"):
        open_new_positions(
            *_entry_args(recorder, ["BTC"], {"BTC": {"price": 100.0}}),
            effective_trade_amount=100.0,
            effective_max_open_trades=3,
            can_open_positions=False,
            block_reason="Daily-Loss-Limit reached",
        )

    assert "Daily-Loss-Limit reached" in caplog.text
    assert recorder.executed == []
    assert recorder.blocked == []


def test_candidate_blocked_reasons_are_reported_in_order():
    recorder = _EntryRecorder(position_size=100.0, succeed=False)
    market_data = {
        "BTC": {"price": 100.0},
        "ETH": {"price": 50.0},
    }

    open_new_positions(
        *_entry_args(recorder, ["BTC", "ETH", "ADA"], market_data),
        effective_trade_amount=100.0,
        effective_max_open_trades=3,
        can_open_positions=True,
        block_reason="",
    )

    assert recorder.executed == ["BTC", "ETH"]
    reasons = [row["reason"] for row in recorder.blocked]
    assert reasons == [
        "execute_trade_failed",
        "execute_trade_failed",
        "missing_price_data",
    ]
    assert recorder.blocked[2]["coin"] == "ADA"


def test_momentum_filter_and_cooldown_block_before_the_order():
    recorder = _EntryRecorder(momentum=(False, "rsi_too_high"))
    open_new_positions(
        *_entry_args(recorder, ["BTC"], {"BTC": {"price": 100.0}}),
        effective_trade_amount=100.0,
        effective_max_open_trades=3,
        can_open_positions=True,
        block_reason="",
    )
    assert recorder.executed == []
    assert recorder.blocked[0]["reason"] == "rsi_too_high"

    recorder = _EntryRecorder(in_cooldown=(True, 120),
                              cooldown_seconds=(900, "volatility-scaled"))
    open_new_positions(
        *_entry_args(recorder, ["BTC"], {"BTC": {"price": 100.0}}),
        effective_trade_amount=100.0,
        effective_max_open_trades=3,
        can_open_positions=True,
        block_reason="",
    )
    assert recorder.executed == []
    assert recorder.blocked[0]["reason"] == "reentry_cooldown_active"
    assert recorder.blocked[0]["cooldown_text"] == (
        "120s remaining (effective=900s, volatility-scaled)")


def test_local_entry_gates_skip_news_veto_call():
    news_calls = []
    recorder = _EntryRecorder(momentum=(False, "local_gate"))
    hooks = recorder.hooks()
    hooks = EntryHooks(
        get_atr=hooks.get_atr,
        compute_position_size=hooks.compute_position_size,
        passes_momentum_filter=hooks.passes_momentum_filter,
        resolve_cooldown_seconds=hooks.resolve_cooldown_seconds,
        in_reentry_cooldown=hooks.in_reentry_cooldown,
        execute_trade=hooks.execute_trade,
        log_blocked_attempts=hooks.log_blocked_attempts,
        news_veto=lambda coin, candidate: news_calls.append(coin) or (False, "clear"),
    )

    open_new_positions(
        _Config(), _portfolio(), hooks, {"BTC": {"price": 100.0}},
        {"BTC": {"score": 80, "recommendation": "BUY"}}, ["BTC"], 1000.0,
        effective_trade_amount=100.0, effective_max_open_trades=3,
        can_open_positions=True, block_reason="",
    )

    assert news_calls == []
    assert recorder.executed == []


def test_news_veto_blocks_candidate_before_order():
    recorder = _EntryRecorder()
    hooks = recorder.hooks()
    hooks = EntryHooks(
        get_atr=hooks.get_atr,
        compute_position_size=hooks.compute_position_size,
        passes_momentum_filter=hooks.passes_momentum_filter,
        resolve_cooldown_seconds=hooks.resolve_cooldown_seconds,
        in_reentry_cooldown=hooks.in_reentry_cooldown,
        execute_trade=hooks.execute_trade,
        log_blocked_attempts=hooks.log_blocked_attempts,
        news_veto=lambda _coin, _candidate: (True, "exchange announcement risk"),
    )

    open_new_positions(
        _Config(), _portfolio(), hooks, {"BTC": {"price": 100.0}},
        {"BTC": {"score": 80, "recommendation": "BUY"}}, ["BTC"], 1000.0,
        effective_trade_amount=100.0, effective_max_open_trades=3,
        can_open_positions=True, block_reason="",
    )

    assert recorder.executed == []
    assert recorder.blocked[0]["reason"] == "news_veto:exchange announcement risk"


def test_excessive_spread_blocks_before_news_and_order():
    recorder = _EntryRecorder()
    news_calls = []
    base_hooks = recorder.hooks()
    hooks = EntryHooks(
        get_atr=base_hooks.get_atr,
        compute_position_size=base_hooks.compute_position_size,
        passes_momentum_filter=base_hooks.passes_momentum_filter,
        resolve_cooldown_seconds=base_hooks.resolve_cooldown_seconds,
        in_reentry_cooldown=base_hooks.in_reentry_cooldown,
        execute_trade=base_hooks.execute_trade,
        log_blocked_attempts=base_hooks.log_blocked_attempts,
        news_veto=lambda coin, candidate: news_calls.append(coin) or (False, "clear"),
    )
    config = _Config(max_entry_spread_bps=75.0)

    open_new_positions(
        config, _portfolio(), hooks,
        {"BTC": {"price": 100.0}},
        {"BTC": {"score": 80, "recommendation": "BUY", "spread_bps": 100.0}},
        ["BTC"], 1000.0,
        effective_trade_amount=100.0, effective_max_open_trades=3,
        can_open_positions=True, block_reason="",
    )

    assert news_calls == []
    assert recorder.executed == []
    assert recorder.blocked[0]["reason"] == "spread_unavailable_or_above_limit"


def test_position_below_the_minimum_trade_amount_is_skipped():
    recorder = _EntryRecorder(position_size=5.0)

    open_new_positions(
        *_entry_args(recorder, ["BTC"], {"BTC": {"price": 100.0}}),
        effective_trade_amount=100.0,
        effective_max_open_trades=3,
        can_open_positions=True,
        block_reason="",
    )

    assert recorder.executed == []
    assert recorder.blocked[0]["reason"].startswith("below_min_trade_amount")


def test_candidate_loop_stops_once_the_max_open_trades_is_reached():
    recorder = _EntryRecorder()
    portfolio = _portfolio()
    portfolio.open_trades["XMR"] = {"amount_coin": 1.0}

    def _add_position(coin, action, price, amount, **kwargs):
        recorder.executed.append(coin)
        portfolio.open_trades[coin] = {"amount_coin": 1.0}
        return True

    recorder.succeed = True
    hooks = recorder.hooks()

    open_new_positions(
        _Config(),
        portfolio,
        EntryHooks(
            get_atr=hooks.get_atr,
            compute_position_size=hooks.compute_position_size,
            passes_momentum_filter=hooks.passes_momentum_filter,
            resolve_cooldown_seconds=hooks.resolve_cooldown_seconds,
            in_reentry_cooldown=hooks.in_reentry_cooldown,
            execute_trade=_add_position,
            log_blocked_attempts=hooks.log_blocked_attempts,
        ),
        {"BTC": {"price": 100.0}, "ETH": {"price": 50.0}},
        {"BTC": {"score": 2}, "ETH": {"score": 1}},
        ["BTC", "ETH"],
        1000.0,
        effective_trade_amount=100.0,
        effective_max_open_trades=2,
        can_open_positions=True,
        block_reason="",
    )

    assert recorder.executed == ["BTC"]
    assert set(portfolio.open_trades) == {"XMR", "BTC"}


def test_existing_positions_are_not_bought_again(caplog):
    recorder = _EntryRecorder()
    portfolio = _portfolio()
    portfolio.open_trades["BTC"] = {"amount_coin": 1.0}
    portfolio.holdings["ETH"] = 1.0

    with caplog.at_level(logging.DEBUG, logger="src.entry_candidate_loop"):
        open_new_positions(
            _Config(), portfolio, recorder.hooks(),
            {"BTC": {"price": 100.0}, "ETH": {"price": 50.0}},
            {"BTC": {"score": 2}, "ETH": {"score": 1}},
            ["BTC", "ETH"],
            1000.0,
            effective_trade_amount=100.0,
            effective_max_open_trades=3,
            can_open_positions=True,
            block_reason="",
        )

    assert recorder.executed == []
    assert "already in portfolio or open position" in caplog.text


def test_max_open_trades_reached_logs_instead_of_scanning(caplog):
    recorder = _EntryRecorder()
    portfolio = _portfolio()
    portfolio.open_trades["XMR"] = {"amount_coin": 1.0}

    with caplog.at_level(logging.INFO, logger="src.entry_candidate_loop"):
        open_new_positions(
            _Config(), portfolio, recorder.hooks(),
            {"BTC": {"price": 100.0}}, {"BTC": {"score": 1}}, ["BTC"], 1000.0,
            effective_trade_amount=100.0,
            effective_max_open_trades=1,
            can_open_positions=True,
            block_reason="",
        )

    assert "Maximum number of open trades (1) reached" in caplog.text
    assert recorder.events == []


def test_not_enough_cash_for_the_minimum_trade_logs_a_note(caplog):
    recorder = _EntryRecorder()
    config = _Config(allow_partial_trades=False, min_trade_amount=10.0)
    portfolio = _portfolio(cash=20.0)

    with caplog.at_level(logging.INFO, logger="src.entry_candidate_loop"):
        open_new_positions(
            config, portfolio, recorder.hooks(),
            {"BTC": {"price": 100.0}}, {"BTC": {"score": 1}}, ["BTC"], 1000.0,
            effective_trade_amount=50.0,
            effective_max_open_trades=3,
            can_open_positions=True,
            block_reason="",
        )

    assert "Insufficient available funds (20.00 EUR) for minimum trade (50.00 EUR)" in caplog.text
    assert recorder.events == []


def test_candidate_without_cash_records_the_blocked_reason(caplog):
    recorder = _EntryRecorder(position_size=5000.0)

    with caplog.at_level(logging.WARNING, logger="src.execution_service"):
        open_new_positions(
            *_entry_args(recorder, ["BTC"], {"BTC": {"price": 100.0}}),
            effective_trade_amount=100.0,
            effective_max_open_trades=3,
            can_open_positions=True,
            block_reason="",
        )

    assert "Insufficient available funds (1000.00 EUR) for a trade of 5000.00 EUR" in caplog.text
    assert recorder.executed == []
    assert recorder.blocked[0]["reason"].startswith("insufficient_available_funds")


# ---------------------------------------------------------------------------
# Shared safety store authorisation around the real order
# ---------------------------------------------------------------------------
class _SafetyStub:
    """Records the shared safety store callbacks made by the execution path.

    ``events`` defaults to a private list but the tests pass the recorder's list
    so the relative order of store calls and bot bookkeeping stays visible.
    """

    def __init__(
        self,
        *,
        allowed: bool = True,
        reason: str = "reserved",
        events: list[Any] | None = None,
        complete_error: Exception | None = None,
        abort_error: Exception | None = None,
    ) -> None:
        self.allowed = allowed
        self.reason = reason
        self.events: list[Any] = [] if events is None else events
        self._complete_error = complete_error
        self._abort_error = abort_error

    def hooks(self) -> dict[str, Any]:
        return {
            "pre_submit_order": self.pre_submit_order,
            "complete_order": self.complete_order,
            "abort_known_rejection": self.abort_known_rejection,
            "activate_effective_kill_switch": self.activate_kill_switch,
        }

    def pre_submit_order(
        self, *, action, coin, client_order_id, portfolio_value,
    ) -> dict[str, Any]:
        self.events.append(
            ("preflight", action, coin, client_order_id, portfolio_value))
        return {"allowed": self.allowed, "reason": self.reason}

    def complete_order(self, client_order_id: str) -> None:
        self.events.append(("complete", client_order_id))
        if self._complete_error is not None:
            raise self._complete_error

    def abort_known_rejection(self, client_order_id: str) -> None:
        self.events.append(("abort", client_order_id))
        if self._abort_error is not None:
            raise self._abort_error

    def activate_kill_switch(self, reason: str) -> None:
        self.events.append(("latch", reason))


def _shared(config: _Config, recorder: _Recorder, safety: _SafetyStub,
            **overrides: Any) -> RealTradeHooks:
    """Real hooks plus the four shared safety callbacks of a cluster bot."""
    return replace(recorder.real_hooks(), **safety.hooks(), **overrides)


SAFETY_EVENTS = ("preflight", "complete", "abort", "latch")


def safety_trace(events: list[Any]) -> list[Any]:
    """The shared-store calls in the order they happened, from a shared trace."""
    return [event for event in events if event[0] in SAFETY_EVENTS]


def test_shared_authorisation_runs_after_the_local_checks_and_before_the_order():
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))
    safety = _SafetyStub(events=recorder.events)
    exchange = _ExchangeStub()

    executed = execute_real_trade(
        exchange, _Config(), _portfolio(), _performance(),
        _shared(_Config(), recorder, safety),
        "BTC", "buy", 100.0, 50.0,
        client_order_id="cid-1", portfolio_value=1000.0,
    )

    assert executed is True
    assert exchange.calls == [
        ("market", "BTC/EUR"), ("open_orders", "BTC/EUR"),
        ("buy", "BTC/EUR", 0.5, {"clientOrderId": "cid-1"}),
    ]
    assert safety_trace(recorder.events) == [
        ("preflight", "buy", "BTC", "cid-1", 1000.0),
        ("complete", "cid-1"),
    ]
    # The reservation is authorised before the fill is booked, and completed
    # before the journal row exists.
    assert recorder.events[:2] == [("preflight", "buy", "BTC", "cid-1", 1000.0),
                                   ("confirm_fill", "buy-1")]
    assert recorder.events.index(("buy_ts",)) < recorder.events.index(
        ("complete", "cid-1"))
    assert recorder.events.index(("complete", "cid-1")) < next(
        index for index, event in enumerate(recorder.events)
        if event[0] == "journal")


@pytest.mark.parametrize(
    "reason",
    [
        "Kill switch active (uncertain_order_outcome)",
        "Shared risk state is older than 300s",
        "Shared risk state is unreadable",
        "Unresolved order reservation cid-0",
        "Hourly BUY budget of 4 entries already reached",
        "Daily loss limit reached",
    ],
)
def test_shared_denial_keeps_the_order_off_the_exchange(reason, caplog):
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))
    safety = _SafetyStub(allowed=False, reason=reason, events=recorder.events)
    exchange = _ExchangeStub()

    executed = execute_real_trade(
        exchange, _Config(), _portfolio(), _performance(),
        _shared(_Config(), recorder, safety),
        "BTC", "buy", 100.0, 50.0,
        client_order_id="cid-1", portfolio_value=1000.0,
    )

    assert executed is False
    assert not [call for call in exchange.calls if call[0] in ("buy", "sell")]
    assert recorder.events == [
        ("preflight", "buy", "BTC", "cid-1", 1000.0)]
    assert "Shared safety store blocked the buy order for BTC" in caplog.text
    assert reason in caplog.text


def test_shared_kill_switch_blocks_although_the_local_marker_is_clear(tmp_path):
    config = _Config()
    config.kill_switch_file = str(tmp_path / "STOP")
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))
    safety = _SafetyStub(
        allowed=False, reason="Kill switch active (peer latched it)",
        events=recorder.events)

    executed = execute_real_trade(
        exchange=_ExchangeStub(), config=config, portfolio=_portfolio(),
        performance=_performance(),
        hooks=_shared(config, recorder, safety),
        coin="BTC", action="buy", price=100.0, amount_in_base_currency=50.0,
        client_order_id="cid-1", portfolio_value=1000.0,
    )

    assert executed is False
    assert not (tmp_path / "STOP").exists()
    assert ("latch", "Kill switch active (peer latched it)") not in recorder.events


def test_shared_authorisation_also_gates_the_sell_side():
    portfolio = _portfolio()
    portfolio.holdings["BTC"] = 1.0
    portfolio.open_trades["BTC"] = {
        "buy_price": 90.0, "amount_coin": 1.0, "amount_base": 90.0,
    }
    recorder = _Recorder(fill=(1.0, 110.0, 110.0))
    safety = _SafetyStub(allowed=False, reason="Shared risk state is unreadable",
                         events=recorder.events)
    exchange = _ExchangeStub()

    executed = execute_real_trade(
        exchange, _Config(), portfolio, _performance(),
        _shared(_Config(), recorder, safety),
        "BTC", "sell", 110.0, 110.0,
        client_order_id="cid-2", portfolio_value=1000.0,
    )

    assert executed is False
    assert exchange.calls == [("market", "BTC/EUR"), ("open_orders", "BTC/EUR")]
    assert "BTC" in portfolio.open_trades
    assert safety_trace(recorder.events) == [
        ("preflight", "sell", "BTC", "cid-2", 1000.0)]


def test_execution_lease_loss_blocks_before_the_shared_store_is_asked():
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))
    safety = _SafetyStub(events=recorder.events)
    exchange = _ExchangeStub()
    hooks = _shared(_Config(), recorder, safety, assert_execution_owner=lambda: (
        (_ for _ in ()).throw(RuntimeError("cluster lease lost"))))

    with pytest.raises(RuntimeError, match="cluster lease lost"):
        execute_real_trade(
            exchange, _Config(), _portfolio(), _performance(), hooks,
            "BTC", "buy", 100.0, 50.0,
            client_order_id="cid-1", portfolio_value=1000.0,
        )

    assert safety.events == []
    assert exchange.calls == [("market", "BTC/EUR"), ("open_orders", "BTC/EUR")]


def test_ambiguous_submission_keeps_the_reservation_pending(tmp_path):
    config = _Config()
    config.kill_switch_file = str(tmp_path / "STOP")
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))
    safety = _SafetyStub(events=recorder.events)
    exchange = _ExchangeStub(order_error=ccxt.NetworkError("submission timeout"))

    executed = execute_real_trade(
        exchange, config, _portfolio(), _performance(),
        _shared(config, recorder, safety),
        "BTC", "buy", 100.0, 50.0,
        client_order_id="cid-1", portfolio_value=1000.0,
    )

    # The switch is latched through the shared store, never through a file only
    # this host can see, and the reservation stays pending for reconciliation.
    assert executed is False
    assert recorder.events == [
        ("preflight", "buy", "BTC", "cid-1", 1000.0),
        ("latch", "BUY BTC: submission timeout"),
    ]
    assert not (tmp_path / "STOP").exists()
    # The idempotency key means the timeout is never turned into a second order.
    assert sum(1 for call in exchange.calls if call[0] == "buy") == 1


def test_confirmed_fill_completes_the_shared_reservation():
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))
    safety = _SafetyStub(events=recorder.events)

    executed = execute_real_trade(
        _ExchangeStub(), _Config(), _portfolio(), _performance(),
        _shared(_Config(), recorder, safety),
        "BTC", "buy", 100.0, 50.0, client_order_id="cid-1",
    )

    assert executed is True
    assert ("complete", "cid-1") in safety_trace(recorder.events)
    assert not [event for event in recorder.events if event[0] == "latch"]


def test_fill_confirmation_failure_latches_the_effective_kill_switch(tmp_path):
    config = _Config()
    config.kill_switch_file = str(tmp_path / "STOP")
    recorder = _Recorder(fill_error=ValueError("remains non-terminal"))
    safety = _SafetyStub(events=recorder.events)

    executed = execute_real_trade(
        _ExchangeStub(), config, _portfolio(), _performance(),
        _shared(config, recorder, safety),
        "BTC", "buy", 100.0, 50.0, client_order_id="cid-1",
    )

    assert executed is False
    assert not (tmp_path / "STOP").exists()
    assert [event for event in recorder.events if event[0] == "latch"] == [
        ("latch", "BUY BTC: remains non-terminal")]


def test_explicit_exchange_rejection_releases_the_reservation():
    recorder = _Recorder(fill_error=ValueError("remains non-terminal"))
    safety = _SafetyStub(events=recorder.events)
    exchange = _ExchangeStub(buy_order={"id": "buy-no", "status": "rejected"})

    executed = execute_real_trade(
        exchange, _Config(), _portfolio(), _performance(),
        _shared(_Config(), recorder, safety),
        "BTC", "buy", 100.0, 50.0, client_order_id="cid-1",
    )

    assert executed is False
    assert safety_trace(recorder.events)[-1] == ("abort", "cid-1")


@pytest.mark.parametrize("status", ["open", "closed", None])
def test_ambiguous_order_status_keeps_the_reservation_pending(status):
    recorder = _Recorder(fill_error=ValueError("remains non-terminal"))
    safety = _SafetyStub(events=recorder.events)
    order = {"id": "buy-1"}
    if status is not None:
        order["status"] = status
    exchange = _ExchangeStub(buy_order=order)

    executed = execute_real_trade(
        exchange, _Config(), _portfolio(), _performance(),
        _shared(_Config(), recorder, safety),
        "BTC", "buy", 100.0, 50.0, client_order_id="cid-1",
    )

    assert executed is False
    assert not [event for event in recorder.events if event[0] == "abort"]


def test_store_error_after_a_confirmed_fill_keeps_the_fill(tmp_path, caplog):
    config = _Config()
    config.kill_switch_file = str(tmp_path / "STOP")
    recorder = _Recorder(fill=(0.5, 100.0, 50.0))
    safety = _SafetyStub(events=recorder.events,
                         complete_error=RuntimeError("store unreachable"))
    portfolio = _portfolio()

    with caplog.at_level(logging.ERROR, logger="src.execution_service"):
        executed = execute_real_trade(
            _ExchangeStub(), config, portfolio, _performance(),
            _shared(config, recorder, safety),
            "BTC", "buy", 100.0, 50.0, client_order_id="cid-1",
        )

    # The fill really happened, so it is accounted and never undone here; the
    # reservation stays pending and the caller latches the effective switch.
    assert executed is True
    assert portfolio.open_trades["BTC"]["amount_coin"] == 0.5
    assert ("complete", "cid-1") in recorder.events
    assert not [event for event in recorder.events if event[0] == "latch"]
    assert not (tmp_path / "STOP").exists()
    assert "could not complete order cid-1" in caplog.text
