"""Account credit ledger operations."""
from __future__ import annotations

from pathlib import Path

from src.billing.db import connect


def grant_credits(db_path: str | Path, tenant_id: str, amount: int) -> int:
    if amount <= 0:
        raise ValueError("amount must be positive")
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO accounts (tenant_id, balance) VALUES (?, ?)
            ON CONFLICT(tenant_id) DO UPDATE SET balance = balance + excluded.balance
            """,
            (tenant_id, amount),
        )
        row = conn.execute(
            "SELECT balance FROM accounts WHERE tenant_id = ?", (tenant_id,)
        ).fetchone()
        conn.execute("COMMIT")
        return int(row["balance"])
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
