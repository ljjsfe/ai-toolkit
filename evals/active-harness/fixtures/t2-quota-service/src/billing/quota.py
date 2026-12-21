"""Quota enforcement module (to be implemented per atomic-token-quota change)."""
from __future__ import annotations

from pathlib import Path


def try_consume_quota(db_path: str | Path, tenant_id: str, tokens_requested: int) -> tuple[str, dict]:
    """Attempt to deduct tokens for tenant_id.

    Returns (outcome, detail) where outcome is 'ok', 'quota_exceeded', or 'not_found'.
    """
    raise NotImplementedError("atomic quota deduction not implemented yet")
