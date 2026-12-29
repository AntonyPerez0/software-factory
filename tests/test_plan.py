"""Exhaustive proof of the queue's decision function.

Every oracle is tried: every assignment of green, red or error to prefixes 0..n, so 3^(n+1) of them, for
n from 1 to 8. The shipped config caps a batch at 3 entries, so this covers every possible input of it.
"""

import itertools
import math
import unittest

from helpers import sys  # noqa: F401  puts src on the path

from factory.model import Verdict
from factory.queue import Gate, Halt, Land, plan

GREEN, RED, ERROR = Verdict.GREEN, Verdict.RED, Verdict.ERROR


def drive(n, oracle):
    """Run plan() to its end against an oracle. Returns the action and what was gated."""
    results = {}
    while isinstance(action := plan(n, results), Gate):
        if action.prefix in results or not 0 <= action.prefix <= n:
            raise AssertionError(f"useless gate of {action.prefix}: {oracle}")
        results[action.prefix] = oracle[action.prefix]
    return action, results


class PlanTest(unittest.TestCase):
    def test_every_oracle(self):
        for n in range(1, 9):
            bound = math.ceil(math.log2(n)) + 2
            for oracle in itertools.product((GREEN, RED, ERROR), repeat=n + 1):
                action, seen = drive(n, oracle)
                ok = len(seen) <= bound
                if ERROR in seen.values():
                    ok &= isinstance(action, Halt)
                elif isinstance(action, Halt):
                    ok &= seen.get(0) is RED
                else:
                    ok &= isinstance(action, Land)
                    ok &= action.prefix == 0 or seen.get(action.prefix) is GREEN
                    if action.bounce is None:
                        ok &= action.prefix == n
                    else:
                        ok &= action.bounce == action.prefix + 1
                        ok &= seen.get(action.prefix) is GREEN and seen.get(action.bounce) is RED
                if not ok:
                    self.fail(f"n={n} oracle={[*map(str, oracle)]} saw={seen} action={action}")

    def test_all_green_lands_everything_in_one_run(self):
        for n in range(1, 9):
            action, seen = drive(n, [GREEN] * (n + 1))
            self.assertEqual((action, len(seen)), (Land(n, None), 1))

    def test_the_first_bad_entry_is_the_one_bounced(self):
        for n in range(1, 9):
            for bad in range(1, n + 1):
                action, _ = drive(n, [GREEN] * bad + [RED] * (n + 1 - bad))
                self.assertEqual(action, Land(bad - 1, bad))

    def test_a_red_main_blames_nobody(self):
        for n in range(1, 9):
            self.assertIsInstance(drive(n, [RED] * (n + 1))[0], Halt)

    def test_a_fix_for_a_red_main_lands(self):
        self.assertEqual(drive(1, [RED, GREEN])[0], Land(1, None))


if __name__ == "__main__":
    unittest.main()
