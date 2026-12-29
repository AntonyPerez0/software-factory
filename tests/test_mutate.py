from helpers import PY, RepoCase

import os
import re
import sys
import unittest
from unittest import mock

from factory.config import Mutation
from factory.model import Verdict
from factory.mutate import carried_waivers, mutation_check

PASS = "exit 0"
CALC = "def grade(n):\n    if n >= 50:\n        return 'pass'\n    return 'fail'\n"
STRONG = "from calc import grade\nassert [grade(n) for n in (49, 50, 51)] == ['fail', 'pass', 'pass']\n"
WEAK = "from calc import grade\nassert grade(90) == 'pass' and grade(0) == 'fail'\n"


class MutateCase(RepoCase):
    def check(self, sha, test=PASS, files=("*.py", "*.js", "*.go", "*.rs"), base=None, **kw):
        with self.repo.checkout(sha) as tree:
            r = mutation_check(self.repo, tree, base or self.base, sha, Mutation(test, tuple(files), **kw))
            self.assertEqual(self.repo.git("status", "--porcelain", "--untracked-files=no", cwd=tree), "")
        return r

    def planted(self, files):
        """Every mutant of a change as (path:line, after), seen through a test that notices nothing."""
        r = self.check(self.change(files), max_mutants=1000)
        found = [re.fullmatch(r"survived (\S+): `.*` -> `(.*)`", s) for s in r.detail.splitlines()]
        return sorted(m.groups() for m in found if m)


class Judging(MutateCase):
    def test_strong_test_kills_every_mutant(self):
        r = self.check(self.change({"calc.py": CALC, "t.py": STRONG}), f"{PY} t.py", ["calc.py"])
        self.assertEqual((r.verdict, r.work), (Verdict.GREEN, 4), r.detail)

    def test_weak_test_is_red_and_names_the_survivor(self):
        r = self.check(self.change({"calc.py": CALC, "t.py": WEAK}), f"{PY} t.py", ["calc.py"])
        self.assertEqual((r.verdict, r.work), (Verdict.RED, 2))
        self.assertIn("calc.py:2: `if n >= 50:` -> `if n > 50:`", r.detail)
        self.assertIn("calc.py:2: `if n >= 50:` -> `if n >= 51:`", r.detail)

    def test_a_mutant_that_hangs_is_killed(self):
        loop = "i = 0\nwhile i < 3:\n    i += 1\n"
        base = self.change({"loop.py": loop.replace("+=", "= i +")})
        sha = self.change({"loop.py": loop}, base=base)
        r = self.check(sha, f"{PY} loop.py", ["loop.py"], base=base, timeout=1)
        # `i -= 1` never ends; `i += 2` ends too and nothing asserts on it.
        self.assertEqual((r.verdict, r.work), (Verdict.RED, 1), r.detail)

    def test_each_mutant_is_judged_on_its_own_code(self):
        # All six have the same size and land within a second, which is what makes Python reuse a stale .pyc.
        sha = self.change({"m.py": "a = 1 == 2\nb = 1 == 2\n", "t.py": "import m\nassert m.a is False\n"})
        r = self.check(sha, f"{PY} t.py", ["m.py"])
        self.assertEqual((r.verdict, r.work), (Verdict.RED, 2), r.detail)
        self.assertIn("2 of 6 planted bugs killed", r.detail)

    def test_unmutated_failure_is_error_with_the_reason(self):
        sha = self.change({"calc.py": CALC})
        for test, why in (
            (f"{PY} -c \"raise SystemExit('boom')\"", "exited 1"),
            ("no-such-command-here", "exited 127"),
            (f'{PY} -c "import time; time.sleep(9)"', "timed out"),
        ):
            with self.subTest(why):
                r = self.check(sha, test, timeout=1)
                self.assertEqual((r.verdict, r.work), (Verdict.ERROR, 0))
                self.assertIn(why, r.detail)

    def test_nothing_to_mutate_is_green_and_says_so(self):
        (self.root / "logo.js").write_bytes(b"\x00\xff 1 == 1")
        broken_only = "def f():\n    return \"\"\"a\nb\"\"\"\n"  # nulling line 1 alone is a syntax error
        for files in ({}, {"calc.py": broken_only}, {"notes.md": "1 == 1\n"}, {"calc.py": "# 1 == 1\nname = 'a + b'\n"}, {"ok.txt": "1\n"}):
            r = self.check(self.change(files), "exit 1")
            self.assertEqual((r.verdict, r.work), (Verdict.GREEN, 1))
            self.assertIn("no mutable changed line", r.detail)

    def test_config_that_would_pass_everything_is_error(self):
        sha = self.change({"calc.py": CALC})
        self.assertEqual(self.check(sha, files=()).verdict, Verdict.ERROR)
        self.assertEqual(self.check(sha, max_mutants=0).verdict, Verdict.ERROR)

    def test_source_that_cannot_be_read_is_red(self):
        for bad in ("def f(:\n", "return = 1 == 2\n"):
            self.assertEqual(self.check(self.change({"calc.py": bad})).verdict, Verdict.RED)
        (self.root / "calc.js").write_bytes(b"let a = '\xe9' == 1\n")
        self.assertEqual(self.check(self.change({})).verdict, Verdict.RED)

    def test_source_is_restored_byte_for_byte_when_the_runner_crashes(self):
        raw = b"\xef\xbb\xbfx = 1 == 2\r\ny = '\xc3\xa9'\r\n"
        (self.root / "calc.py").write_bytes(raw)
        sha = self.change({})
        from factory import gate

        seen = []

        def crash(cmd, cwd, timeout, env=None):
            seen.append((cwd / "calc.py").read_bytes())
            if len(seen) > 1:
                raise KeyboardInterrupt
            return gate.Ran(0, "", 0.0)

        with self.repo.checkout(sha) as tree, mock.patch.object(gate, "run_command", crash):
            with self.assertRaises(KeyboardInterrupt):
                mutation_check(self.repo, tree, self.base, sha, Mutation("x", ("*.py",)))
            self.assertNotEqual(seen[1], raw)
            self.assertEqual((tree / "calc.py").read_bytes(), raw)

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_link_out_of_the_checkout_is_not_followed(self):
        outside = self.root.parent / "outside.py"
        outside.write_text("x = 1 == 2\n", encoding="utf-8")
        (self.root / "link.py").symlink_to(outside)
        self.assertIn("no mutable", self.check(self.change({})).detail)


    def test_a_planted_bug_that_leaves_something_behind_is_error(self):
        # A failing run never removes the lock, so every later run fails, and nothing asserts on fee().
        app = "import pathlib\nLOCK = pathlib.Path('app.lock')\ndef rate():\n    if LOCK.exists():\n        raise SystemExit('locked')\n    LOCK.touch()\n    return 3\ndef fee(n):\n    return n * 2 + 1\n"
        test = "import app\nassert app.rate() == 3\napp.LOCK.unlink()\napp.fee(1)\n"
        base = self.change({".gitignore": "*.lock\n"})
        r = self.check(self.change({"app.py": app, "t.py": test}, base=base), f"{PY} t.py", ["app.py"], base=base)
        self.assertEqual((r.verdict, r.work), (Verdict.ERROR, 0), r.detail)
        self.assertIn("left something behind", r.detail)

    def test_other_languages_are_left_alone_and_named(self):
        prose = {"README.md": "Run this and that.\n", "a.css": ".a { z-index: 10 }\n", "lock.json": '{"v": 3}\n', "Makefile": "x = 1\n"}
        r = self.check(self.change(prose), "exit 1", ["*"])
        self.assertEqual((r.verdict, r.work), (Verdict.GREEN, 1), r.detail)
        self.assertIn("No bug was planted in Makefile, README.md, a.css, lock.json:", r.detail)
        r = self.check(self.change({**prose, "calc.py": CALC, "t.py": STRONG}), f"{PY} t.py", ["*[!t].py", "*.md"])
        self.assertEqual((r.verdict, r.work), (Verdict.GREEN, 4), r.detail)
        self.assertIn("No bug was planted in README.md:", r.detail)

    def test_an_attribute_cannot_hide_a_change(self):
        sha = self.change({"calc.py": CALC})
        (self.repo.common / "info").mkdir(exist_ok=True)
        (self.repo.common / "info/attributes").write_text("*.py -diff\n", encoding="utf-8")
        self.assertEqual(self.check(sha).detail.count("survived calc.py"), 4)


class Landings(MutateCase):
    """What the queue judges: several entries, each one commit, stacked on main."""

    def land(self, name, files, base, body=""):
        return self.change(files, f"{name}\n\n{body}\n\nFactory-Entry: {name}", base=base)

    def survivors(self, sha, prefix, **kw):
        return [s for s in self.check(sha, **kw).detail.splitlines() if s.startswith(f"survived {prefix}")]

    def test_what_lands_after_an_entry_does_not_change_the_bugs_planted_for_it(self):
        one = self.land("one", {"a.py": "".join(f"a{i} = {i}\n" for i in range(40))}, self.base)
        alone = self.survivors(one, "a.py", max_mutants=5)
        self.assertEqual(len(alone), 5)
        for k in range(4):
            two = self.land("two", {"b.py": f"b = {k}\nc = 9\n"}, one)
            three = self.land("three", {"c.py": "c = 1\n"}, two)
            self.assertEqual(self.survivors(three, "a.py", max_mutants=5), alone)
            self.assertEqual(len(self.survivors(three, "b.py", max_mutants=5)), 2)  # each entry has its own max_mutants

    def test_the_same_change_gets_the_same_bugs_wherever_it_is_stacked(self):
        body = "".join(f"a{i} = {i}\n" for i in range(40))
        got = []
        for before in ("", "# one\n" * 9):
            base = self.land("zero", {"a.py": before + "z = 0\n"}, self.base)
            sha = self.land("one", {"a.py": before + "z = 0\n" + body}, base)
            got.append([s.split(": ", 1)[1] for s in self.survivors(sha, "a.py", base=base, max_mutants=5)])
        self.assertEqual(got[0], got[1])

    def test_a_bug_and_its_waiver_follow_the_line_that_a_later_entry_moved(self):
        body = "Mutant-Equivalent: calc.py:2 marks are whole tens"
        one = self.land("one", {"calc.py": CALC, "t.py": WEAK}, self.base, body)
        two = self.land("two", {"calc.py": "import os\nimport sys\n" + CALC}, one)
        r = self.check(two, f"{PY} t.py", ["calc.py"])
        self.assertEqual((r.verdict, r.work), (Verdict.GREEN, 2), r.detail)
        self.assertIn("waived calc.py:2: `if n >= 50:` -> `if n > 50:`", r.detail)
        # The waiver of one entry says nothing about the same line number in another.
        two = self.land("two", {"calc.py": "x = 1\ny = 2\n" + CALC}, one)
        self.assertIn("survived calc.py:2: `y = 2` -> `y = 3`", self.check(two, f"{PY} t.py", ["calc.py"]).detail)

    def test_a_line_belongs_to_the_last_entry_that_changed_it(self):
        one = self.land("one", {"a.py": "x = 1\ny = 2\nz = 3\n"}, self.base)
        two = self.land("two", {"a.py": 'x = 7\nN = """\ny = 2\n"""\nz = 3\n'}, one)
        self.assertEqual(
            sorted(self.survivors(two, "a.py")),
            ["survived a.py:1: `x = 7` -> `x = 8`", "survived a.py:3: `z = 3` -> `z = 4`"],
        )

    def test_a_carried_waiver_names_the_line_it_has_after_the_move(self):
        base = self.change({"calc.py": "\n" + CALC})
        head = self.change({"calc.py": "\n" + CALC.replace("50", "60")}, "x\n\nMutant-Equivalent: calc.py:3 whole tens\nMutant-Equivalent: ../gone.py:4 why", base=base)
        new = self.change({"calc.py": "import os\n\n\n" + CALC.replace("50", "60")}, base=base)
        self.assertEqual(carried_waivers(self.repo, base, head, new), "Mutant-Equivalent: calc.py:5 whole tens\nMutant-Equivalent: ../gone.py:4 why")
        self.assertEqual(carried_waivers(self.repo, head, head, new), "")


class Waivers(MutateCase):
    FILES = {"calc.py": CALC, "t.py": WEAK}

    def judge(self, message):
        return self.check(self.change(self.FILES, message), f"{PY} t.py", ["calc.py"])

    def test_trailer_waives_survivors_and_lists_them(self):
        # The queue appends its own trailers after the entry's body, so ours is not in the last paragraph.
        r = self.judge("Add grade\n\nMutant-Equivalent: calc.py:2 marks are whole tens\n\nFactory-Entry: 1")
        self.assertEqual((r.verdict, r.work), (Verdict.GREEN, 2), r.detail)
        self.assertEqual(r.detail.count("waived calc.py:2"), 2)
        self.assertIn("marks are whole tens", r.detail)
        self.assertIn("2 of 2 planted bugs killed", r.detail)

    def test_trailer_in_an_earlier_commit_of_the_range_counts(self):
        first = self.change(self.FILES, "one\n\nMutant-Equivalent: calc.py:2 marks are whole tens")
        r = self.check(self.change({"other.txt": "x"}, "two", base=first), f"{PY} t.py", ["calc.py"])
        self.assertEqual(r.verdict, Verdict.GREEN, r.detail)

    def test_green_with_every_bug_waived_still_counts_as_work(self):
        r = self.check(self.change({"a.py": "x = 1\n"}, "x\n\nMutant-Equivalent: a.py:1 unused"))
        self.assertEqual((r.verdict, r.work), (Verdict.GREEN, 1), r.detail)

    def test_other_line_or_no_reason_waives_nothing(self):
        for trailer in ("calc.py:3 wrong line", "calc.py:2", "calc.py:2 ", "other.py:2 wrong file"):
            with self.subTest(trailer):
                self.assertEqual(self.judge(f"x\n\nMutant-Equivalent: {trailer}\nother text").verdict, Verdict.RED)


class Planting(MutateCase):
    def test_only_changed_lines_of_matching_files(self):
        base = self.change({"a.py": "x = 1\ny = 2\nz = 3\n", "gone.py": "a = 1\n"})
        sha = self.change({"a.py": "x = 1\ny = 5\nz = 3\n", "gone.py": None, "skip.txt": "7 == 7\n", "lib/b.py": "b = 8\n"}, base=base)
        r = self.check(sha, base=base)
        self.assertEqual(r.work, 0)
        survived = [s for s in r.detail.splitlines() if s.startswith("survived")]
        self.assertEqual(sorted(survived), ["survived a.py:2: `y = 5` -> `y = 6`", "survived lib/b.py:1: `b = 8` -> `b = 9`"])

    def assert_planted(self, suffix, cases):
        got = self.planted({f"m{i}{suffix}": before + "\n" for i, before in enumerate(cases)})
        for i, (before, after) in enumerate(cases.items()):
            with self.subTest(before):
                self.assertEqual([text for where, text in got if where == f"m{i}{suffix}:1"], after)

    def test_python_operators(self):
        cases = {
            "a == b": ["a != b"],
            "a != b": ["a == b"],
            "a<b": ["a<=b"],
            "a <= b": ["a < b"],
            "a > b": ["a >= b"],
            "a >= b": ["a > b"],
            "a and b": ["a or b"],
            "a or b": ["a and b"],
            "a = True": ["a = False"],
            "a = b + c": ["a = b - c"],
            "a -= b": ["a += b"],
            "a = not b": ["a = b"],
            "a not in b": ["a in b"],
            "a = 41": ["a = 42"],
            "def f(a) -> b: return a": ["def f(a) -> b: return None"],
            "def f(): return None": [],
            "a << b, a >> b, 0x10, 1.5, c1": [],
            "a = f'{b} == 1 {c == d}'": ["a = f'{b} == 1 {c != d}'"] if sys.version_info >= (3, 12) else [],
            "a = 'x == 1'  # x == 1": [],
            '"""x == 1 and True"""': [],
        }
        self.assert_planted(".py", cases)

    def test_javascript_operators(self):
        cases = {
            "a === b;": ["a !== b;"],
            "a !== b;": ["a === b;"],
            "a == b;": ["a != b;"],
            "a && b;": ["a || b;"],
            "a || b;": ["a && b;"],
            "if (!a) b();": ["if (a) b();"],
            "a < b;": ["a <= b;"],
            "const f = (a) => a;": [],
            "const m = new Map<string>();": [],
            "function f() { return g(a); }": ["function f() { return null; }"],
            "function f() { return 'x'; }": ["function f() { return null; }"],
            "return g(() => { h();": [],
            "a = true;": ["a = false;"],
            "i++;": [],
            "a = 'x' + \"1 == 1\" + `1 && 2`;": ["a = 'x' + \"1 == 1\" - `1 && 2`;", "a = 'x' - \"1 == 1\" + `1 && 2`;"],
            "a = /[/\"]1+/; b = 1; // 2": ["a = /[/\"]1+/; b = 2; // 2"],
            "a = '\\' 1 == 1';": [],
        }
        self.assert_planted(".js", cases)

    def test_comments_and_strings_across_lines(self):
        js = "/* 1 == 1\n 2 && 3 */\nlet a = `4\n 5 == 5`;\n// 6\nlet b = 7;\n"
        self.assertEqual(self.planted({"m.js": js}), [("m.js:6", "let b = 8;")])
        py = 'a = """1\n2 == 2\n"""\nb = 3  # 4\n'
        self.assertEqual(self.planted({"m.py": py}), [("m.py:4", "b = 4  # 4")])

    def test_go_and_rust_quotes(self):
        self.assertEqual(self.planted({"m.go": "p := `C:\\`\nn := 1 // 2\n"}), [("m.go:2", "n := 2 // 2")])
        rust = "#[cfg(x = 1)]\nfn f<'a>(x: &'a str) -> Vec<u8> { let q = '\"'; g(1); }\n"
        got = self.planted({"m.rs": rust})
        self.assertEqual([text.split("g(")[1] for _, text in got], ["2); }"])

    def test_the_cap_is_deterministic_spread_and_reported(self):
        sha = self.change({f"{n}.py": "".join(f"x{i} = {i}\n" for i in range(10)) for n in "abc"})
        first, second = (self.check(sha, max_mutants=6).detail for _ in range(2))
        self.assertEqual(first, second)
        for n in "abc":
            self.assertEqual(first.count(f"survived {n}.py"), 2)
        self.assertIn("24 more candidates left out", first)


if __name__ == "__main__":
    unittest.main()
