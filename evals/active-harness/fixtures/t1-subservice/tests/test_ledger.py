import tempfile
import unittest
from pathlib import Path

from src.billing.db import init_db
from src.billing.ledger import grant_credits


class TestLedger(unittest.TestCase):
    def test_grant_credits_accumulates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "billing.db"
            init_db(db)
            self.assertEqual(grant_credits(db, "tenant-a", 1000), 1000)
            self.assertEqual(grant_credits(db, "tenant-a", 500), 1500)


if __name__ == "__main__":
    unittest.main()
