"""SQLite WAL storage for tenant accounts and quota usage."""
from __future__ import annotations

import sqlite3
from pathlib import Path


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def init_db(db_path: str | Path) -> None:
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                tenant_id TEXT PRIMARY KEY,
                quota_limit INTEGER NOT NULL,
                used_tokens INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute("COMMIT")
    finally:
        conn.close()


def seed_account(db_path: str | Path, tenant_id: str, quota_limit: int, used_tokens: int = 0) -> None:
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO accounts (tenant_id, quota_limit, used_tokens)
            VALUES (?, ?, ?)
            ON CONFLICT(tenant_id) DO UPDATE
            SET quota_limit = excluded.quota_limit, used_tokens = excluded.used_tokens
            """,
            (tenant_id, quota_limit, used_tokens),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()


def get_account(db_path: str | Path, tenant_id: str) -> dict | None:
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT tenant_id, quota_limit, used_tokens FROM accounts WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()
