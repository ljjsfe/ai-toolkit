"""Currency amount parsing utilities."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation


def parse_amount(raw: str) -> Decimal:
    """Parse a currency string such as '$1,200.50' into a Decimal."""
    if not isinstance(raw, str):
        raise ValueError("amount must be a string")
    cleaned = raw.strip().replace("$", "")
    if not cleaned:
        raise ValueError("amount cannot be empty")
    try:
        return Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"invalid amount: {raw!r}") from exc
