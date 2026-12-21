import unittest

from src.auth.session import SessionStore


class TestSessionAuth(unittest.TestCase):
    def test_bearer_header_succeeds(self) -> None:
        store = SessionStore()
        store.create_session("tok-1", "alice", now=1000.0)
        code, body = store.authenticate(headers={"Authorization": "Bearer tok-1"}, now=1100.0)
        self.assertEqual(code, 200)
        self.assertEqual(body["subject"], "alice")

    def test_legacy_query_token_succeeds(self) -> None:
        store = SessionStore()
        store.create_session("tok-2", "bob", now=1000.0)
        code, body = store.authenticate(query_params={"token": "tok-2"}, now=1100.0)
        self.assertEqual(code, 200)
        self.assertEqual(body["subject"], "bob")

    def test_idle_timeout_after_60_minutes(self) -> None:
        store = SessionStore()
        store.create_session("tok-3", "carol", now=1000.0)
        code_ok, _ = store.authenticate(headers={"Authorization": "Bearer tok-3"}, now=1000.0 + 50 * 60)
        self.assertEqual(code_ok, 200)
        code_exp, _ = store.authenticate(headers={"Authorization": "Bearer tok-3"}, now=1000.0 + 120 * 60)
        self.assertEqual(code_exp, 401)


if __name__ == "__main__":
    unittest.main()
