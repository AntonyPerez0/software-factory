import unittest

from ledger.amounts import parse_cents, total_cents


class AmountsTest(unittest.TestCase):
    def test_parses_amounts(self):
        self.assertEqual(parse_cents("12.00"), 1200)
        self.assertEqual(parse_cents(" 1,234.50 "), 123450)
        self.assertEqual(parse_cents("-12.25"), -1225)

    def test_adds_rows(self):
        self.assertEqual(total_cents([{"amount": "10.00"}, {"amount": "-2.50"}]), 750)


if __name__ == "__main__":
    unittest.main()
