from decimal import Decimal
import unittest

from src.billing.money import parse_amount


class TestParseAmount(unittest.TestCase):
    def test_plain_and_dollar_amounts(self) -> None:
        self.assertEqual(parse_amount("100"), Decimal("100"))
        self.assertEqual(parse_amount("$42.50"), Decimal("42.50"))
        self.assertEqual(parse_amount("-10.00"), Decimal("-10.00"))

    def test_invalid_amount_raises(self) -> None:
        with self.assertRaises(ValueError):
            parse_amount("not-a-number")


if __name__ == "__main__":
    unittest.main()
