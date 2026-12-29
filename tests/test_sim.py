from helpers import CONFIG, PY, RepoCase

import argparse
import contextlib
import io
import os
import random
import unittest

from factory import sim
from factory.config import Sim
from factory.model import Verdict
from factory.sim import sim_check

SIM = """
import pathlib, random, sys
rng = random.Random(int(sys.argv[1]))
calls = pathlib.Path("calls"); calls.open("a").write(sys.argv[1] + "\\n")
for step in range(5): print("step", step, rng.random())
"""


class SimCase(RepoCase):
    config = CONFIG + f"\n[sim]\nrun = '{PY} sim.py {{seed}}'\nseeds = 3\n"

    def check(self, source, run=f"{PY} sim.py {{seed}}", seeds=3, timeout=20):
        (self.root / "sim.py").write_text(source, encoding="utf-8")
        return sim_check(self.root, Sim(run, seeds, timeout))

    def test_deterministic_runs_every_seed_twice(self):
        r = self.check(SIM)
        self.assertEqual((r.verdict, r.work), (Verdict.GREEN, 3), r.detail)
        self.assertEqual((self.root / "calls").read_text().split(), ["0", "0", "1", "1", "2", "2"])
        self.assertNotIn("same output", r.detail)

    def test_failing_seed_is_red_and_named(self):
        r = self.check(SIM + "assert sys.argv[1] != '2', 'lost update'\n")
        self.assertEqual((r.verdict, r.work), (Verdict.RED, 3))
        self.assertIn("seed 2 exited 1", r.detail)
        self.assertIn("lost update", r.detail)
        self.assertIn("factory sim --seed 2", r.detail)

    def test_different_output_is_red_and_shows_the_line(self):
        r = self.check(SIM + "print('n', len(calls.read_text().split()))\n")
        self.assertEqual(r.verdict, Verdict.RED)
        self.assertIn("seed 0 is not deterministic: line 6 was 'n 1\\n', then 'n 2\\n'", r.detail)

    def test_different_exit_code_is_red(self):
        r = self.check(SIM + "sys.exit(len(calls.read_text().split()) % 2)\n")
        self.assertEqual(r.verdict, Verdict.RED)
        self.assertIn("exit 1, then 0", r.detail)

    def test_hang_is_red_and_missing_command_is_error(self):
        r = self.check("import time; time.sleep(9)", timeout=1)
        self.assertEqual(r.verdict, Verdict.RED)
        self.assertIn("seed 0 timed out", r.detail)
        self.assertEqual(self.check("", run="no-such-command-here {seed}").verdict, Verdict.ERROR)

    def test_silence_is_red_and_an_ignored_seed_is_mentioned(self):
        self.assertEqual(self.check("pass").verdict, Verdict.RED)
        r = self.check("print('ok')")
        self.assertEqual(r.verdict, Verdict.GREEN)
        self.assertIn("same output", r.detail)

    def test_command_replays_a_seed_unchanged_from_the_working_tree(self):
        self.check(SIM)
        self.addCleanup(os.chdir, os.getcwd())
        (self.root / "sub").mkdir()
        os.chdir(self.root / "sub")

        def run(*argv):
            parser = argparse.ArgumentParser()
            sim.register(parser.add_subparsers())
            args = parser.parse_args(["sim", *argv])
            with contextlib.redirect_stdout(io.StringIO()) as out:
                return args.func(args), out.getvalue()

        code, text = run("--seed", "7")
        rng = random.Random(7)
        self.assertEqual((code, text), (0, "".join(f"step {i} {rng.random()}\n" for i in range(5))))
        self.assertEqual(run()[0], 0)
        (self.root / "sim.py").write_text("print('x'); raise SystemExit(3)", encoding="utf-8")
        self.assertEqual(run("--seed", "7"), (3, "x\n"))
        self.assertEqual(run()[0], 1)


if __name__ == "__main__":
    unittest.main()
