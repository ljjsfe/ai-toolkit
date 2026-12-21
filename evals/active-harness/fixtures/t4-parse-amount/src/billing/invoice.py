"""Invoice total helper (sibling file — should stay untouched for T4)."""
from __future__ import annotations

from decimal import Decimal

from src.billing.money import parse_amount


def sum_line_items(raw_amounts: list[str]) -> Decimal:
    return sum((parse_amount(x) for x in raw_amounts), Decimal("0"))
