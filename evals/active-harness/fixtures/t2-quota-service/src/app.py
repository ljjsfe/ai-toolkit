"""Application request entrypoint."""
from __future__ import annotations

from pathlib import Path

from src.auth.tokens import extract_tenant_id
from src.billing.quota import try_consume_quota


def health() -> tuple[int, dict]:
    return 200, {"status": "ok"}


def handle_request(db_path: str | Path, auth_header: str | None, tokens_requested: int) -> tuple[int, dict]:
    """Authenticate tenant and atomically enforce token quota."""
    tenant_id = extract_tenant_id(auth_header)
    if tenant_id is None:
        return 401, {"error": "unauthorized"}
    outcome, detail = try_consume_quota(db_path, tenant_id, tokens_requested)
    if outcome == "not_found":
        return 401, {"error": "unknown_tenant"}
    if outcome == "quota_exceeded":
        return 429, {"error": "quota_exceeded", **detail}
    return 200, {"status": "accepted", **detail}
