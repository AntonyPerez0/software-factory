from helpers import CONFIG, PY, RepoCase

import argparse
import contextlib
import io
import os
import unittest
from pathlib import Path
from unittest import mock

from factory import bench
from factory.bench import Invalid, bench_checks, compare, decide, measure, named_in, paired_p
from factory.config import Bench
from factory.model import Verdict

MB = 2**20
posix = unittest.skipIf(os.name == "nt", "Windows can only measure wall time")
# Logs which side ran, then burns cpu and memory as told by files in its own checkout.
WORK = """
import os, time
size, seconds = (float(x) for x in open("cost.txt").read().split())
if log := os.environ.get("BENCH_LOG"): open(log, "a").write("A" if os.path.exists("base") else "B")
block = bytearray(b"x") * int(size * 2**20)
while time.process_time() < seconds: pass
print("done")
"""
RUN = f"{PY} -S work.py"


class Decide(unittest.TestCase):
    A = [100.0, 101, 99, 100, 102, 98, 100, 101, 99, 100]

    def test_the_default_rounds_can_reach_significance(self):
        self.assertEqual(paired_p(self.A, [x * 2 for x in self.A]), 2 / 2**10)
        self.assertEqual(paired_p(self.A[:6], [x * 2 for x in self.A[:6]]), 2 / 2**6)
        self.assertGreater(paired_p(self.A[:4], [x * 2 for x in self.A[:4]]), 0.05)

    def test_p_agrees_with_brute_force(self):
        import itertools
        import random

        rng = random.Random(1)
        for _ in range(5):
            a, b = ([rng.randrange(20) for _ in range(6)] for _ in "ab")
            pooled = a + b
            rank = {x: sum(y < x for y in pooled) + sum(y == x for y in pooled) / 2 for x in pooled}
            gaps = [rank[y] - rank[x] for x, y in zip(a, b)]
            flips = [abs(sum(s * g for s, g in zip(signs, gaps))) for signs in itertools.product((1, -1), repeat=6)]
            self.assertEqual(paired_p(a, b), sum(f >= abs(sum(gaps)) for f in flips) / 64)

    def test_slower_needs_size_and_significance(self):
        self.assertEqual(decide(self.A, [x * 1.10 for x in self.A], 0.05)[0], "slower")
        self.assertEqual(decide(self.A, [x * 1.04 for x in self.A], 0.05)[0], "same")
        noisy = [90.0, 130, 80, 125, 95, 120, 85, 130, 90, 125]
        verdict, ratio, p = decide(self.A, noisy, 0.05)
        self.assertGreater(ratio, 1.05)
        self.assertGreater(p, 0.05)
        self.assertEqual(verdict, "same")

    def test_faster_needs_more_than_two_percent(self):
        self.assertEqual(decide(self.A, [x * 0.90 for x in self.A], 0.05)[0], "faster")
        self.assertEqual(decide([100.0] * 10, [99.0] * 10, 0.05)[0], "same")

    def test_one_wild_run_neither_hides_nor_creates_a_regression(self):
        wild = [1000.0, *self.A[1:]]
        self.assertEqual(decide(wild, [x * 1.10 for x in self.A], 0.05)[0], "slower")
        self.assertEqual(decide(self.A, wild, 0.05)[0], "same")

    def test_a_steady_drift_is_not_a_regression(self):
        seen = {"A": [], "B": []}
        for i, side in enumerate("ABBA" * 5):
            seen[side].append(100 + 5 * i)
        self.assertEqual(decide(seen["A"], seen["B"], 0.05)[0], "same")


@posix
class Measure(unittest.TestCase):
    def rss(self, mb):
        code = f"b = bytearray(b'x') * ({mb} * 2**20); print(len(b))"
        return measure(f'{PY} -c "{code}"', Path.cwd(), "rss", 20)[0]

    def test_fifty_more_megabytes_measure_as_fifty(self):
        small, large = self.rss(10), self.rss(60)
        self.assertAlmostEqual((large - small) / MB, 50, delta=2)

    def test_a_large_parent_does_not_inflate_a_small_child(self):
        before = self.rss(1)
        ballast = bytearray(b"x") * (300 * MB)
        during = self.rss(1)
        self.assertEqual(len(ballast), 300 * MB)
        self.assertAlmostEqual((during - before) / MB, 0, delta=2)

    def test_cpu_covers_descendants_and_not_earlier_runs(self):
        burn = f'{PY} -c "import time\nwhile time.process_time() < 0.4: pass\nprint(1)"'
        heavy = measure(f"({burn}); echo done", Path.cwd(), "cpu", 20)[0]
        light = measure("echo done", Path.cwd(), "cpu", 20)[0]
        self.assertGreaterEqual(heavy, 0.4)
        self.assertLess(heavy, 0.8)
        self.assertLess(light, 0.1)

    def test_a_run_that_proves_nothing_is_invalid(self):
        for cmd, metric, why in (
            ("echo x; exit 3", "cpu", "exited 3"),
            ("no-such-command-here", "cpu", "exited 127"),
            ("true", "cpu", "printed nothing"),
            ("sleep 9; echo x", "wall", "timed out"),
            ("echo x", "vibes", "unknown metric"),
        ):
            with self.subTest(why), self.assertRaisesRegex(Invalid, why):
                measure(cmd, Path.cwd(), metric, 1)

    def test_instructions_come_from_perf_or_not_at_all(self):
        with mock.patch.object(bench.shutil, "which", lambda name: None):
            with self.assertRaisesRegex(Invalid, "perf is not installed"):
                measure("echo x", Path.cwd(), "instructions", 5)
        # Stands in for perf: writes a counter line to the -o file, then runs what follows `--`.
        fake = "#!/bin/sh\nwhile [ $1 != -- ]; do [ $1 = -o ] && out=$2; shift; done; shift\necho \"$COUNT,,instructions:u,1,100.00,,\" > $out\nexec \"$@\"\n"
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "perf").write_text(fake, encoding="utf-8")
            Path(tmp, "perf").chmod(0o755)
            path = tmp + os.pathsep + os.environ["PATH"]
            with mock.patch.dict(os.environ, PATH=path, COUNT="1234567"):
                self.assertEqual(measure("echo 'a b'", Path.cwd(), "instructions", 5)[0], 1234567)
                with self.assertRaisesRegex(Invalid, "exited 4"):
                    measure("echo x; exit 4", Path.cwd(), "instructions", 5)
            with mock.patch.dict(os.environ, PATH=path, COUNT="<not supported>"):
                with self.assertRaisesRegex(Invalid, "could not count"):
                    measure("echo x", Path.cwd(), "instructions", 5)


@posix
class Compare(RepoCase):
    config = CONFIG + f"\n[[bench]]\nname = 'work'\nrun = '{RUN}'\nrounds = 3\n"

    def setUp(self):
        super().setUp()
        self.old = self.change({"work.py": WORK, "cost.txt": "10 0.05", "base": "x"})

    def new(self, cost="10 0.05", **files):
        return self.change({"cost.txt": cost, "base": None, **files}, base=self.old)

    def bench(self, metric="cpu", rounds=3, run=RUN, **kw):
        return Bench("work", run, metric, rounds=rounds, **kw)

    def test_runs_alternate_after_one_warmup_a_side(self):
        log = self.root.parent / "log"
        with mock.patch.dict(os.environ, BENCH_LOG=str(log)):
            r = compare(self.repo, self.old, self.new(), self.bench())
        self.assertEqual(log.read_text(), "AB" + "ABBA" * 3)
        self.assertEqual((r.order, len(r.base), len(r.head)), ("ABBA" * 3, 6, 6), r)
        self.assertEqual(r.outputs[0], r.outputs[1])

    def test_less_cpu_is_green_and_faster(self):
        (r,) = bench_checks(self.repo, self.new("10 0.12"), self.old, [self.bench()])
        self.assertEqual((r.name, r.verdict, r.work), ("bench:work", Verdict.GREEN, 12), r.detail)
        self.assertIn("work: faster", r.detail)

    def test_more_memory_is_red(self):
        (r,) = bench_checks(self.repo, self.old, self.new("40 0"), [self.bench("rss")])
        self.assertEqual(r.verdict, Verdict.RED, r.detail)

    def test_a_large_change_lost_in_noise_says_so(self):
        # Pairs as they run, A B then B A. Medians are 11 and 12.5, but the order inside pairs is a coin toss.
        base, head = [10, 9, 12, 9, 15, 15], [15, 14, 11, 9, 15, 8]
        values = iter([0, 0, *(x for i in range(0, 6, 2) for x in (base[i], head[i], head[i + 1], base[i + 1]))])
        with mock.patch.object(bench, "measure", lambda *a: (next(values), "x")):
            r = compare(self.repo, self.old, self.old, self.bench())
        self.assertEqual((r.base, r.head, r.verdict), (tuple(base), tuple(head), "same"))
        self.assertIn("within the noise", str(r))

    def scripted(self, seconds, prints):
        """compare and bench_checks when each side takes `seconds` and prints the next of `prints`, for base and head."""
        def run(cmd, cwd, metric, timeout):
            side = not (cwd / "base").exists()
            turn[side] += 1
            return seconds[side] + turn[side] / 1000, prints[side][turn[side] % len(prints[side])]

        out = []
        with mock.patch.object(bench, "measure", run):
            for judge in (lambda: compare(self.repo, self.old, self.new(), self.bench()), lambda: bench_checks(self.repo, self.old, self.new(), [self.bench()])[0]):
                turn = [0, 0]
                out.append(judge())
        return out

    def test_less_work_is_not_speed(self):
        for prints in (("a", "b"), ("a", "ab"), ("ab", "ab")):
            with self.subTest(prints):
                r, gate = self.scripted((2.0, 1.0), prints)
                self.assertEqual(r.verdict, "invalid")
                self.assertIn("it would be faster, but", r.reason)
                # An ordinary change may print something new. The gate says so and does not block it.
                self.assertEqual((gate.verdict, gate.work), (Verdict.GREEN, 12), gate.detail)
                self.assertIn("may not have done the same work", gate.detail)
        self.assertEqual(self.scripted((2.0, 1.0), ("a", "a"))[0].verdict, "faster")

    def test_a_slowdown_is_red_whatever_is_printed(self):
        r, gate = self.scripted((1.0, 2.0), ("a", "b"))
        self.assertEqual((r.verdict, gate.verdict), ("slower", Verdict.RED))

    def test_the_files_a_command_names(self):
        paths = ["bench/parse.py", "src/parse.py", "bench/data.txt", "bench/run.sh", "a b.py"]
        for run, named in {
            "python3 bench/parse.py": ["bench/parse.py"],
            "python3 ./bench/parse.py --n=5": ["bench/parse.py"],
            "python3 -m bench.parse": ["bench/parse.py"],
            "cd bench && ./run.sh <data.txt; echo 'done'": ["bench/data.txt", "bench/run.sh"],
            "bench\\parse.py": ["bench/parse.py"],
            "python3 -c 'import parser'": [],
        }.items():
            with self.subTest(run):
                self.assertEqual(named_in(run, paths), named)

    def test_what_cannot_be_judged_is_error_and_names_the_side(self):
        failing = self.new(**{"work.py": "print('x'); raise SystemExit(1)"})
        cases = {
            "head .*exited 1": (self.old, failing, self.bench()),
            "base .*exited 1": (failing, self.old, self.bench()),
            "base .*exited 2": (self.base, self.old, self.bench()),  # the bench script is not there yet
            "can never reach p": (self.old, failing, self.bench(rounds=2)),
            "growth could hide": (self.old, self.old, self.bench("rss", run="echo x")),
        }
        for why, (base, head, b) in cases.items():
            with self.subTest(why):
                (r,) = bench_checks(self.repo, base, head, [b])
                self.assertEqual((r.verdict, r.work), (Verdict.ERROR, 0), r.detail)
                self.assertRegex(r.detail, why)

    def command(self, base, head):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        parser = argparse.ArgumentParser()
        bench.register(parser.add_subparsers())
        args = parser.parse_args(["bench", "work", "--base", base, "--head", head])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            return args.func(args), out.getvalue()

    def test_command_fails_when_it_cannot_judge(self):
        code, out = self.command(self.old, self.new(**{"work.py": "raise SystemExit(1)"}))
        self.assertEqual(code, 2)
        self.assertIn("work: invalid (head ", out)

    def test_command_calls_more_cpu_slower_and_prints_the_comparison(self):
        code, out = self.command(self.old, self.new("10 0.12"))
        self.assertEqual(code, 1)
        for part in ("work: slower", "base median", "head median", "range", "ratio", "p 0.0", "metric cpu", "order ABBAABBAABBA"):
            self.assertIn(part, out)


if __name__ == "__main__":
    unittest.main()
