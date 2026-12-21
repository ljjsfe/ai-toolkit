import unittest

from src.app import health
from src.auth.tokens import extract_tenant_id


class TestAppBaseline(unittest.TestCase):
    def test_health(self) -> None:
        code, body = health()
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "ok")

    def test_extract_tenant_id(self) -> None:
        self.assertEqual(extract_tenant_id("Bearer tok-acme"), "acme")
        self.assertIsNone(extract_tenant_id("Basic abc"))
        self.assertIsNone(extract_tenant_id(None))


if __name__ == "__main__":
    unittest.main()
