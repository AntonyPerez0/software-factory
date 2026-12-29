import unittest

from accounts.limiter import LoginLimiter


class LimiterTest(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.limiter = LoginLimiter(limit=3, window=60.0, clock=lambda: self.now)

    def test_allows_up_to_the_limit(self):
        self.assertEqual([self.limiter.allow("ana") for _ in range(4)], [True, True, True, False])

    def test_accounts_are_separate(self):
        for _ in range(3):
            self.limiter.allow("ana")
        self.assertTrue(self.limiter.allow("ben"))


if __name__ == "__main__":
    unittest.main()
