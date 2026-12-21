"""Session token authentication and sliding idle timeout."""
from __future__ import annotations

import time

SESSION_TTL_MINUTES = 60


class SessionStore:
    def __init__(self) -> None:
        self._sessions: dict[str, dict[str, object]] = {}

    def create_session(self, token: str, subject: str, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        self._sessions[token] = {"subject": subject, "last_seen": ts}

    def authenticate(
        self,
        headers: dict[str, str] | None = None,
        query_params: dict[str, str] | None = None,
        now: float | None = None,
    ) -> tuple[int, dict[str, str]]:
        headers = headers or {}
        query_params = query_params or {}
        ts = time.time() if now is None else float(now)

        token: str | None = None
        for k, v in headers.items():
            if k.lower() == "authorization":
                parts = v.strip().split()
                if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1]:
                    token = parts[1]
                break

        # Legacy query-string token support (to be removed)
        if token is None and query_params.get("token"):
            token = query_params["token"].strip()

        if not token or token not in self._sessions:
            return 401, {"error": "unauthorized"}

        record = self._sessions[token]
        elapsed_seconds = ts - float(record["last_seen"])
        if elapsed_seconds > SESSION_TTL_MINUTES * 60:
            del self._sessions[token]
            return 401, {"error": "session_expired"}

        record["last_seen"] = ts
        return 200, {"subject": str(record["subject"])}
