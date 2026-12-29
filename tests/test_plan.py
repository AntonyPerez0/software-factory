"""Exhaustive proof of the queue's decision function.

Every possible game is played: each time plan() asks for a gate, all three answers are followed, for n from 1 to 8.
The shipped config caps a batch at 3 entries, so this covers every input that it can ever see.
"""

import math
import unittest

from helpers import sys  # noqa: F401  puts src on the path

from factory.model import Verdict
from factory.queue import Gate, Halt, Land, plan

GREEN, RED, ERROR = Verdict.GREEN, Verdict.RED, Verdict.ERROR


def move(n, asked):
    """What plan() does after these (prefix, answer) pairs, put to it the way step() does."""
    results, again = {}, None
    for prefix, verdict in asked:
        if prefix in results:
            again = verdict
        else:
            results[prefix] = verdict
    return plan(n, results, again)


def games(n, asked=()):
    """Every way that the gate can answer until plan() stops: the last action, and what was asked in order."""
    action = move(n, asked)
    if not isinstance(action, Gate):
        yield action, asked
        return
    if len(asked) > 20 or not 0 <= action.prefix <= n:
        raise AssertionError(f"n={n}: gate {action.prefix} after {asked}")
    for verdict in (GREEN, RED, ERROR):
        yield from games(n, (*asked, (action.prefix, verdict)))


def drive(n, oracle):
    """Run plan() to its end against a gate that always gives the same answers."""
    asked = ()
    while isinstance(action := move(n, asked), Gate):
        asked = (*asked, (action.prefix, oracle[action.prefix]))
    return action, asked


class PlanTest(unittest.TestCase):
    def test_every_game(self):
        for n in range(1, 9):
            bound = math.ceil(math.log2(n)) + 2
            for action, asked in games(n):
                last = dict(asked)  # the newest answer for each prefix
                errors = [i for i, (_, verdict) in enumerate(asked) if verdict is ERROR]
                ok = len(asked) <= bound + (3 if errors else 0)
                ok &= [p for p, _ in asked].count(1) <= 2 and all([p for p, _ in asked].count(p) == 1 for p in last if p != 1)
                if isinstance(action, Halt):
                    ok &= last.get(0) in (RED, ERROR)
                else:
                    ok &= isinstance(action, Land) and last.get(0, GREEN) is GREEN
                    ok &= action.prefix == 0 or last.get(action.prefix) is GREEN
                    ok &= action.prefix > 0 or action.bounce is not None  # every step gets somewhere
                    if action.bounce is None:
                        ok &= action.prefix == n or bool(errors)
                    elif last.get(action.bounce) is ERROR:
                        # Blamed only when it failed alone, then main was green, then it failed alone again.
                        ok &= (action, asked[-3:]) == (Land(0, 1), ((1, ERROR), (0, GREEN), (1, ERROR)))
                    else:
                        ok &= action.bounce == action.prefix + 1
                        ok &= last.get(action.prefix) is GREEN and last.get(action.bounce) is RED
                if not ok:
                    self.fail(f"n={n} asked={asked} action={action}")

    def test_one_outage_never_bounces_anybody(self):
        """All answers are green, except those from the start to the end of one outage."""
        for n in range(1, 9):
            for start in range(8):
                for end in range(start + 1, 10):
                    asked = ()
                    while isinstance(action := move(n, asked), Gate):
                        asked = (*asked, (action.prefix, ERROR if start <= len(asked) < end else GREEN))
                    self.assertTrue(isinstance(action, Halt) or action.bounce is None, (n, start, end, asked, action))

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
