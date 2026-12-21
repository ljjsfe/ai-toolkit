"""Bearer token extraction for tenant authentication."""
from __future__ import annotations


def extract_tenant_id(auth_header: str | None) -> str | None:
    """Return tenant_id from 'Bearer tok-<tenant_id>', or None if invalid."""
    if not auth_header or not isinstance(auth_header, str):
        return None
    parts = auth_header.strip().split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1]
    if not token.startswith("tok-") or len(token) <= 4:
        return None
    return token[4:]
