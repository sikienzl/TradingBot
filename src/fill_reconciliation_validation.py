"""Pure validation helpers for fill reconciliation journal rows."""

from __future__ import annotations

import math

from src.journal_order_reader import JournalOrder

REL_TOLERANCE = 1e-6


def _positive_or_none(value: float | None) -> bool:
    return value is None or (math.isfinite(value) and value >= 0.0)


def journal_quantity_issue(order: JournalOrder) -> str:
    """Return a human-readable reason when a journal quantity is unusable."""
    values = (
        order.price,
        order.amount_coin,
        order.amount_base,
        order.fee_base,
        order.requested_amount_coin,
    )
    if not all(_positive_or_none(value) for value in values):
        return "journal quantity or fee is negative or not finite"

    if order.amount_coin is not None and order.amount_base is not None and order.price:
        implied_base = order.amount_coin * order.price
        if not _close(implied_base, order.amount_base):
            return "journal coin/base quantity and price conflict"

    return ""


def _close(left: float, right: float) -> bool:
    return abs(left - right) <= max(1e-8, abs(left) * REL_TOLERANCE)
