"""The merge queue and the hook that guards main, against real git."""

import io
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from helpers import CONFIG, PY, RepoCase

from factory import blinded, gate, queue
from factory.cli import main as cli
from factory.gitio import Repo
from factory.model import EntryState, FactoryError, Task, TaskState, Verdict
from factory.store import Store

LANDED, BOUNCED, QUEUED = EntryState.LANDED, EntryState.BOUNCED, EntryState.QUEUED


class QueueCase(RepoCase):
    def setUp(self):
        super().setUp()
        self.store = Store(self.repo)
        queue.arm(self.repo)

    def submit(self, files, title="change", base=None, **kw):
        return queue.submit(self.repo, self.store, self.change(files, base=base), title, **kw)

    def step(self):
        self.warnings = io.StringIO()
        with redirect_stderr(self.warnings):
            return queue.step(self.repo, self.store)

    def main(self):
        return self.repo.sha("refs/heads/main")

    def titles(self):
        return self.repo.git("log", "--reverse", "--format=%s", f"{self.base}..main").splitlines()

    def entry(self, id):
        return next(e for e in self.store.entries() if e.id == id)

    def states(self):
        return {e.title: e.state for e in self.store.entries()}

    def gate_runs(self):
        return len(self.store.events("gate"))


class LandTest(QueueCase):
    def test_a_git_crypt_repo_is_refused(self):
        (self.repo.common / "git-crypt" / "keys").mkdir(parents=True)
        with self.assertRaisesRegex(FactoryError, "git-crypt"):
            queue.arm(self.repo)

    def test_empty_queue(self):
        self.assertEqual(self.step(), "")

    def test_a_batch_lands_as_one_commit_each_after_one_gate_run(self):
        a, b, c = [self.submit({f"{n}.txt": n}, n, body="why") for n in "abc"]
        self.assertIn("landed 'a'", self.step())
        self.assertEqual(self.titles(), ["a", "b", "c"])
        self.assertEqual(self.gate_runs(), 1)
        self.assertEqual(self.repo.git("rev-list", "--merges", "main"), "")
        self.assertEqual(self.entry(c.id).landed_sha, self.main())
        self.assertEqual(self.entry(a.id).state, LANDED)
        self.assertEqual(self.repo.git("log", "-1", "--format=%b", "main"), f"why\n\nFactory-Entry: {c.id}")
        event = self.store.events("land")[1].data
        self.assertEqual((event["entry"], event["title"], event["sha"]), (b.id, "b", self.repo.sha("main~1")))
        self.assertGreaterEqual(event["seconds"], 0)
        self.assertEqual(self.repo.git("for-each-ref", "refs/factory/entries"), "")

    def test_the_change_of_several_commits_is_squashed_and_keeps_its_author(self):
        one = self.change({"a": "1"})
        self.repo.git("checkout", "-q", one)
        with mock.patch.dict(os.environ, GIT_AUTHOR_NAME="Ann"):
            two = self.commit({"b": "2"}, "two")
        queue.submit(self.repo, self.store, two, "both")
        self.step()
        self.assertEqual(self.titles(), ["both"])
        self.assertEqual(self.repo.git("log", "-1", "--format=%an %cn", "main"), "Ann factory")
        self.assertEqual(self.repo.changed(self.base, "main"), ["a", "b"])

    def test_batches_are_capped(self):
        for n in "abcd":
            self.submit({f"{n}.txt": n}, n)
        self.step()
        self.assertEqual(self.titles(), ["a", "b", "c"])
        self.step()
        self.assertEqual(self.titles(), ["a", "b", "c", "d"])

    def test_the_first_bad_entry_bounces_and_the_rest_stay_queued(self):
        self.submit({"a.txt": "a"}, "a")
        self.submit({"b.bad": "b"}, "b")
        self.submit({"c.txt": "c"}, "c")
        self.step()
        self.assertEqual(self.states(), {"a": LANDED, "b": BOUNCED, "c": QUEUED})
        self.assertIn("exit 1", self.store.events("bounce")[0].data["reason"])
        self.step()
        self.assertEqual(self.titles(), ["a", "c"])

    def test_entries_that_are_only_bad_together(self):
        jointly = "import pathlib, sys\nprint('ran 1')\nsys.exit(len(list(pathlib.Path('.').glob('*.half'))) > 1)\n"
        self.submit({"check.py": jointly}, "rule")
        self.submit({"a.half": "a"}, "a")
        self.submit({"b.half": "b"}, "b")
        self.step()
        self.assertEqual(self.states(), {"rule": LANDED, "a": LANDED, "b": BOUNCED})

    def test_error_halts_and_blames_nobody(self):
        self.submit({"a.txt": "a"}, "a")
        with mock.patch.object(gate, "gate_local", side_effect=FactoryError("no disk")):
            self.assertTrue(self.step().startswith("halted: the gate could not judge the first 1"))
        self.assertEqual((self.main(), self.states()), (self.base, {"a": QUEUED}))
        self.assertIn("no disk", self.store.events("halt")[0].data["reason"])
        self.step()
        self.assertEqual(self.states(), {"a": LANDED})

    def test_an_entry_that_makes_the_gate_unanswerable_bounces_and_the_rest_land(self):
        self.submit({"a.txt": "a"}, "a")
        self.submit({"check.py": "import sys; sys.exit(127)"}, "mute")
        self.submit({"b.txt": "b"}, "b")
        while self.step():
            pass
        self.assertEqual(self.states(), {"a": LANDED, "mute": BOUNCED, "b": LANDED})
        self.assertRegex(self.store.events("bounce")[0].data["reason"], "(?s)^twice the gate could not judge it, while main is green: .*exit 127")
        self.assertEqual(self.store.events("halt"), [])

    def outage(self, first, last=99):
        """Every check from the first-th to the last-th of the run cannot be answered."""
        real, asked = gate.run_check, []

        def run_check(check, cwd):
            asked.append(check)
            return real(check, cwd) if not first <= len(asked) <= last else gate.CheckResult(check.name, Verdict.ERROR, 0, 0, "the network is down")

        return mock.patch.object(gate, "run_check", run_check)

    def test_an_outage_halts_and_main_is_asked_again_although_it_has_a_green_receipt(self):
        gate.gate_change(self.repo, self.store, self.base, self.base)
        self.submit({"a.txt": "a"}, "a")
        self.submit({"b.txt": "b"}, "b")
        with self.outage(1):
            self.assertIn("halted: the gate cannot judge main either: local: unit: the network is down", self.step())
        self.assertEqual((self.main(), self.states()), (self.base, {"a": QUEUED, "b": QUEUED}))
        self.step()
        self.assertEqual(self.states(), {"a": LANDED, "b": LANDED})

    def test_an_error_that_goes_away_blames_nobody(self):
        for last in (1, 2):
            self.submit({f"{last}a.txt": "a"}, f"{last}a")
            self.submit({f"{last}b.txt": "b"}, f"{last}b")
            with self.outage(1, last):
                while self.step():
                    pass
        self.assertEqual(set(self.states().values()), {LANDED})

    def test_an_own_config_that_nothing_can_answer_bounces_unless_it_names_another_platform(self):
        mute = CONFIG.replace("check.py", "check.py && no-such-command-here")
        self.submit({"factory.toml": mute}, "mute")
        self.assertIn("bounced 'mute': twice the gate could not judge it", self.step())
        self.submit({"factory.toml": mute.replace('name = "local"', 'name = "other"')}, "elsewhere")
        self.assertIn("halted", self.step())
        self.assertEqual(self.states()["elsewhere"], QUEUED)

    def test_a_core_entry_goes_alone_and_never_jumps_ahead(self):
        self.submit({"a.txt": "a"}, "a")
        self.submit({"core/x": "x"}, "core")
        self.submit({"b.txt": "b"}, "b")
        seen = [self.titles() for _ in range(3) if self.step()]
        self.assertEqual(seen, [["a"], ["a", "core"], ["a", "core", "b"]])

    def test_a_worktree_on_main_follows_unless_it_was_edited(self):
        clean, dirty = self.root.parent / "clean", self.root.parent / "dirty"
        self.repo.git("worktree", "add", "-q", str(clean), "main")
        self.repo.git("worktree", "add", "-q", "-f", str(dirty), "main")
        (dirty / "check.py").write_text("mine\n")
        (clean / "untracked").write_text("kept")
        self.submit({"a.txt": "a", "ok.txt": "1\n2\n3\n4\n"}, "a")
        self.step()
        self.assertEqual((clean / "a.txt").read_text(), "a")
        self.assertEqual(self.repo.git("status", "--porcelain", cwd=clean), "?? untracked")
        self.assertEqual((dirty / "a.txt").read_text(), "a")
        self.assertEqual((dirty / "check.py").read_text(), "mine\n")
        self.assertEqual(self.repo.git("status", "--porcelain", cwd=dirty), "M check.py")
        self.assertEqual(self.warnings.getvalue(), "")

    def test_a_worktree_with_an_edit_in_the_way_leaves_main_so_that_its_next_commit_undoes_nothing(self):
        tree = self.root.parent / "tree"
        self.repo.git("worktree", "add", "-q", str(tree), "main")
        (tree / "ok.txt").write_text("mine\n1\n2\n3\n")
        self.submit({"a.txt": "a", "ok.txt": "1\n2\n3\n4\n"}, "a")
        self.step()
        self.assertIn(f"{tree} cannot follow main and is now detached at {self.base[:12]}", self.warnings.getvalue())
        self.assertIn("ok.txt", self.warnings.getvalue())
        self.assertEqual((tree / "ok.txt").read_text(), "mine\n1\n2\n3\n")
        self.assertEqual(self.repo.git("status", "--porcelain", cwd=tree), "M ok.txt")
        self.repo.git("commit", "-qam", "mine", cwd=tree)
        queue.submit(self.repo, self.store, self.repo.git("rev-parse", "HEAD", cwd=tree), "mine")
        self.step()
        self.assertEqual(self.repo.show("main", "a.txt"), "a")
        self.assertEqual(self.repo.show("main", "ok.txt"), "mine\n1\n2\n3\n4\n")

    def test_an_untracked_file_in_the_way_is_not_overwritten(self):
        tree = self.root.parent / "tree"
        self.repo.git("worktree", "add", "-q", str(tree), "main")
        (tree / "a.txt").write_text("mine")
        self.submit({"a.txt": "a"}, "a")
        self.step()
        self.assertEqual((tree / "a.txt").read_text(), "mine")
        self.assertIn(str(tree), self.warnings.getvalue())

    def test_an_ignored_file_in_the_way_is_not_overwritten(self):
        self.submit({".gitignore": "*.env\nlogs/\nnotes\n"}, "ignore")
        self.step()
        for name, added in (("my.env", "my.env"), ("logs/today", "logs"), ("notes", "notes/a.txt")):
            with self.subTest(name):
                tree = self.root.parent / f"tree-{added.replace('/', '-')}"
                self.repo.git("worktree", "add", "-q", "-f", str(tree), "main")
                (tree / name).parent.mkdir(exist_ok=True)
                (tree / name).write_text("the only copy")
                self.repo.git("checkout", "-q", "--detach", "main")
                (self.root / added).parent.mkdir(exist_ok=True)
                (self.root / added).write_text("theirs")
                self.repo.git("add", "-f", added)
                self.repo.git("commit", "-qm", "x")
                queue.submit(self.repo, self.store, self.repo.sha("HEAD"), f"add {added}")
                self.assertIn("landed", self.step())
                self.assertEqual((tree / name).read_text(), "the only copy")
                self.assertIn(str(tree), self.warnings.getvalue())
                self.repo.git("checkout", "-q", "--detach", self.base)

    def test_a_file_that_becomes_a_folder_and_back_is_followed(self):
        tree = self.root.parent / "tree"
        self.repo.git("worktree", "add", "-q", str(tree), "main")
        self.submit({"a": "a"}, "file")
        self.step()
        self.repo.git("checkout", "-q", "--detach", "main")
        self.commit({"a": None}, "gone")
        queue.submit(self.repo, self.store, self.commit({"a/b": "b"}, "folder"), "folder")
        self.repo.git("checkout", "-q", "--detach", "main")
        self.step()
        self.assertEqual((tree / "a/b").read_text(), "b")
        self.repo.git("checkout", "-q", "--detach", "main")
        self.commit({"a/b": None}, "gone")
        self.assertFalse((self.root / "a").exists() and (self.root / "a").rmdir())
        queue.submit(self.repo, self.store, self.commit({"a": "again"}, "file"), "file again")
        self.step()
        self.assertEqual(((tree / "a").read_text(), self.warnings.getvalue()), ("again", ""))

    def test_a_checkout_that_is_away_is_detached_and_nothing_else_is_touched(self):
        away = self.root.parent / "away"
        (self.root / ".git/info").mkdir(exist_ok=True)
        (self.root / ".git/info/exclude").write_text("*.txt\n")
        self.repo.git("checkout", "-q", "-b", "feature")
        for i, (tree, mount_point) in enumerate(((away.with_name("usb"), False), (away.with_name("usb2"), True), (self.root / "trees/main", True))):
            with self.subTest(tree=tree, mount_point=mount_point):
                old = self.main()
                self.repo.git("worktree", "add", "-q", str(tree), "main")
                tree.rename(away)
                if mount_point:
                    tree.mkdir()
                queue.submit(self.repo, self.store, blinded.commit_tree(self.repo, self.tree_with(f"{i}.txt"), old, "x", 0), f"e{i}")
                (self.root / f"{i}.txt").write_text("the only copy")
                self.assertIn("landed", self.step())
                self.assertIn(f"{tree} is not there now", self.warnings.getvalue())
                self.assertEqual((self.root / f"{i}.txt").read_text(), "the only copy")
                self.assertEqual(self.repo.git("symbolic-ref", "HEAD"), "refs/heads/feature")
                self.assertEqual(self.repo.git("diff", "--cached", "--name-only"), "")
                if mount_point:
                    tree.rmdir()
                away.rename(tree)
                self.assertEqual(self.repo.git("rev-parse", "HEAD", cwd=tree), old)
                self.assertFalse(self.repo.ok("symbolic-ref", "--quiet", "HEAD", cwd=tree))
                self.assertEqual(self.repo.git("status", "--porcelain", cwd=tree), "")

    def tree_with(self, name):
        blob = self.repo.git("hash-object", "-w", "--stdin", input="theirs")
        return self.repo.git("mktree", input=self.repo.git("ls-tree", "main") + f"\n100644 blob {blob}\t{name}\n")

    def test_no_trouble_in_a_checkout_keeps_a_landing_from_being_recorded(self):
        self.repo.git("worktree", "add", "-q", str(self.root.parent / "tree"), "main")
        for i, trouble in enumerate((OSError("disk on fire"), FactoryError("git is on fire"))):
            self.submit({f"{i}.txt": "a"}, f"e{i}")
            self.repo.git("switch", "-q", "--ignore-other-worktrees", "main")
            with mock.patch.object(queue, "_covered", side_effect=trouble):
                self.assertIn("landed", self.step())
            self.assertIn("on fire", self.warnings.getvalue())
            self.assertFalse((self.store.dir / "landing").exists())
        self.assertEqual(self.states(), {"e0": LANDED, "e1": LANDED})

    def test_a_checkout_with_its_git_folder_elsewhere_follows_and_a_bare_repo_keeps_its_head(self):
        self.repo.git("init", "-q", "--separate-git-dir", str(self.root.parent / "elsewhere"))
        head = self.change({"a.txt": "a"})
        self.repo.git("checkout", "-q", "main")
        bare = self.root.parent / "bare.git"
        self.repo.git("clone", "-q", "--bare", str(self.root), str(bare))
        self.repo.git("fetch", "-q", str(self.root), head, cwd=bare)
        self.repo.git("worktree", "add", "-q", str(self.root.parent / "tree"), "main", cwd=bare)
        for path, tree in ((self.root, self.root), (bare, self.root.parent / "tree")):
            with self.subTest(path):
                self.repo = Repo(path)
                self.store = Store(self.repo)
                queue.submit(self.repo, self.store, head, "a")
                self.assertIn("landed", self.step())
                self.assertNotIn("cannot follow", self.warnings.getvalue())
                self.assertEqual((tree / "a.txt").read_text(), "a")
                for cwd in (path, tree):
                    self.assertEqual(self.repo.git("symbolic-ref", "HEAD", cwd=cwd), "refs/heads/main")

    def test_git_gc_during_a_gate_does_not_drop_the_stack(self):
        self.submit({"a.txt": "a"}, "a")
        self.submit({"b.bad": "b"}, "b")
        with mock.patch.object(queue, "_crash_point", lambda name: name == "gated" and self.repo.git("gc", "-q", "--prune=now")):
            self.assertIn("landed 'a'", self.step())
        self.assertEqual(self.states(), {"a": LANDED, "b": BOUNCED})

    def test_a_red_main_halts_and_only_a_fix_lands(self):
        self.submit({"main.bad": "x"}, "bad")
        with mock.patch.object(gate, "gate_change", return_value=gate.Judged(Verdict.GREEN)):
            self.step()
        self.submit({"a.txt": "a"}, "a")
        self.assertIn("halted: main itself is red", self.step())
        self.assertEqual(self.states()["a"], QUEUED)
        self.submit({"main.bad": None}, "fix")
        self.step()
        self.assertEqual(self.titles(), ["bad", "a", "fix"])

    def test_a_config_change_must_pass_both_configs(self):
        self.submit({"factory.toml": CONFIG.replace("check.py", "lax.py"), "lax.py": "print('ran 1')", "x.bad": "x"}, "lax")
        self.submit({"factory.toml": CONFIG.replace("skips =", "min_work = 9\nskips =")}, "strict")
        self.assertIn("exit 1", self.step())
        self.assertIn("own config", self.step())
        self.assertEqual(self.main(), self.base)


class RefuseTest(QueueCase):
    def assert_bounced(self, entry, reason):
        self.step()
        self.assertEqual(self.entry(entry.id).state, BOUNCED)
        self.assertIn(reason, self.entry(entry.id).reason)
        self.assertEqual(self.gate_runs(), 0)

    def test_a_conflict_with_main(self):
        self.submit({"ok.txt": "1\n2\n3\nA\n"}, "a")
        self.step()
        runs = self.gate_runs()
        b = self.submit({"ok.txt": "1\n2\n3\nB\n"}, "b", base=self.base)
        self.step()
        self.assertEqual(self.entry(b.id).reason, "conflicts with main in ok.txt")
        self.assertEqual(self.gate_runs(), runs)

    def test_a_conflict_with_an_entry_that_bounces_costs_nothing(self):
        self.submit({"ok.txt": "1\n2\n3\nA\n", "a.bad": "x"}, "bad")
        self.submit({"ok.txt": "1\n2\n3\nB\n"}, "good")
        self.step()
        self.step()
        self.assertEqual(self.states(), {"bad": BOUNCED, "good": LANDED})

    def test_an_empty_change(self):
        self.assert_bounced(self.submit({}, "nothing"), "changes nothing")

    def test_the_same_change_twice(self):
        self.submit({"a.txt": "a"}, "a")
        again = self.submit({"a.txt": "a", "b.txt": "b"}, "b")
        self.submit({"a.txt": "a"}, "c", base=self.change({"z": "z"}))
        self.step()
        self.assertEqual(self.entry(again.id).state, LANDED)

    def test_reviews_must_be_distinct_approving_and_for_this_head(self):
        config = CONFIG.replace("reviews_required = 0", "reviews_required = 2")
        self.submit({"factory.toml": config}, "require reviews")
        self.step()
        before = self.gate_runs()

        def review(head, reviewer, approved=True, key=None):
            data = {"sha": head, "reviewer": reviewer, "approved": approved, "round": 1}
            self.store.put_receipt("review", key or f"{head}-{reviewer}", data)

        e = self.submit({"a.txt": "a"}, "a")
        review(e.head, "m1")
        review(e.head, "m1", key=f"{e.head}-again")
        review(e.head, "m2", approved=False)
        review(self.base, "m3")
        review(self.base, "m4", key=f"{e.head}-misfiled")
        self.step()
        self.assertEqual(self.entry(e.id).state, BOUNCED)
        self.assertIn("1 of 2 reviewers approved", self.entry(e.id).reason)
        self.assertEqual(self.gate_runs(), before)

        e = self.submit({"b.txt": "b"}, "b")
        review(e.head, "m1")
        review(e.head, "m2")
        self.step()
        self.assertEqual(self.entry(e.id).state, LANDED)

    def test_a_config_with_a_value_of_the_wrong_type_does_not_block_what_is_behind_it(self):
        for i, bad in enumerate(('timeout = "10m"', 'min_work = "3"', f"timeout = {'9' * 400}", 'run2 = "x"')):
            entry = self.submit({"factory.toml": CONFIG.replace("skips =", f"{bad}\nskips =")}, bad)
            good = self.submit({f"{i}.txt": "good"}, "good")
            self.step()
            self.step()
            self.assertEqual(self.entry(entry.id).state, BOUNCED)
            self.assertIn("its own config is not usable", self.entry(entry.id).reason)
            self.assertEqual(self.entry(good.id).state, LANDED)

    def test_a_skill_without_an_eval_receipt(self):
        files = {".agents/skills/how/SKILL.md": "text"}
        e = self.submit(files, "skill")
        self.assert_bounced(e, "no eval receipt")
        self.store.put_receipt("skill", self.repo.git("rev-parse", f"{e.head}:.agents/skills/how"), {"verdict": "ship"})
        again = self.submit(files, "skill")
        self.step()
        self.assertEqual(self.entry(again.id).state, LANDED)


class CauseTest(QueueCase):
    def test_a_bounce_records_what_kind_it_is(self):
        self.submit({"ok.txt": "1\n2\n3\nA\n"}, "land")
        self.step()
        self.submit({"ok.txt": "1\n2\n3\nB\n"}, "clash", base=self.base)
        self.submit({}, "nothing")
        self.submit({".agents/skills/how/SKILL.md": "x"}, "skill")
        self.submit({"x.bad": "x"}, "bad")
        queue.drop(self.repo, self.store, self.submit({"z": "z"}, "unwanted").id)
        while self.step():
            pass
        causes = {e.data["title"]: e.data["cause"] for e in self.store.events("bounce")}
        self.assertEqual(causes, {"clash": "conflict", "nothing": "empty", "skill": "receipt", "bad": "gate", "unwanted": "dropped"})

    def test_a_missing_review_and_an_unanswerable_gate_are_not_a_red_gate(self):
        mute = CONFIG.replace("check.py", "no-such-file.py; exit 127;")
        self.submit({"factory.toml": mute}, "mute")
        self.step()
        self.submit({"factory.toml": CONFIG.replace("reviews_required = 0", "reviews_required = 2")}, "strict")
        self.step()
        self.submit({"a": "a"}, "unreviewed")
        self.step()
        self.assertEqual([e.data["cause"] for e in self.store.events("bounce")], ["unjudged", "review"])


class MutationTest(QueueCase):
    config = CONFIG + f"\n[mutation]\ntest = '{PY} -B t.py'\nfiles = ['calc.py']\n"
    CALC = "def clamp(n):\n    return 50 if n >= 50 else n\n"
    # Kills every bug in line 2 but `>= 50` -> `> 50`, which changes nothing.
    TEST = "from calc import clamp\nassert [clamp(n) for n in (1, 49, 50, 51, 99)] == [1, 49, 50, 50, 50]\n"

    def test_a_waiver_in_the_submitted_commits_reaches_the_gate_with_the_line_it_has_there(self):
        both = "\n\nMutant-Equivalent: calc.py:2 at 50 both branches return 50"
        first = self.change({"calc.py": self.CALC, "t.py": self.TEST}, "clamp" + both)
        queue.submit(self.repo, self.store, self.change({"more.txt": "x"}, "more", base=first), "clamp")
        self.step()
        self.assertEqual(self.titles(), ["clamp"], self.store.entries())
        self.assertIn("Mutant-Equivalent: calc.py:2 at 50 both branches return 50\nFactory-Entry: ", self.repo.git("log", "-1", "--format=%B", "main"))
        # The entry ahead moves the line down by two.
        base = self.main()
        same = self.CALC.replace("50", "60")
        self.submit({"calc.py": "import os\nimport sys\n" + self.CALC}, "imports")
        sha = self.change({"calc.py": same, "t.py": self.TEST.replace("51, 99", "61, 99").replace("50", "60")}, "60" + both.replace("50", "60"), base=base)
        queue.submit(self.repo, self.store, sha, "sixty")
        self.step()
        self.assertEqual(self.titles(), ["clamp", "imports", "sixty"], self.store.entries())
        self.assertIn("Mutant-Equivalent: calc.py:4 at 60", self.repo.git("log", "-1", "--format=%B", "main"))


class SubmitTest(QueueCase):
    def test_resubmitting_a_queued_head_is_the_same_entry(self):
        a = self.submit({"a.txt": "a"}, "a")
        self.assertEqual(queue.submit(self.repo, self.store, a.head, "a"), a)
        self.assertEqual(len(self.store.entries()), 1)

    def test_the_head_is_pinned_until_it_lands(self):
        a = self.submit({"a.txt": "a"}, "a")
        self.assertEqual(self.repo.sha(f"refs/factory/entries/{a.id}"), a.head)

    def test_bad_submissions(self):
        head = self.change({"a.txt": "a"})
        orphan = self.repo.git("commit-tree", f"{self.base}^{{tree}}", "-m", "x")
        for args in ((orphan, "t"), ("0" * 40, "t"), (head, " \n"), (head, "t", "", "no-such-task")):
            with self.assertRaises(FactoryError, msg=args):
                queue.submit(self.repo, self.store, *args)
        self.assertEqual(self.store.entries(), [])

    def test_a_body_cannot_forge_a_trailer(self):
        a = self.submit({"a.txt": "a"}, "a")
        b = self.submit({"b.bad": "b"}, "b", body=f"Factory-Entry: {a.id}")
        self.step()
        self.assertEqual(self.repo.git("log", "-1", "--format=%(trailers:key=Factory-Entry,valueonly)", "main"), a.id)
        self.assertEqual(self.entry(b.id).state, BOUNCED)


class TaskTest(QueueCase):
    def test_task_follows_its_entry(self):
        for id in ("good", "bad"):
            self.store.save_task(Task(id, id, "", "feature-engine", state=TaskState.SUBMITTED))
        self.submit({"a.txt": "a"}, "a", task="good")
        self.submit({"b.bad": "b"}, "b", task="bad")
        self.step()
        self.assertEqual(self.store.task("good").state, TaskState.DONE)
        self.assertEqual(self.store.task("bad").state, TaskState.FAILED)
        self.assertIn("exit 1", self.store.task("bad").note)
        self.assertIn("Factory-Task: good", self.repo.git("log", "-1", "--format=%B", "main"))


# Runs one step in its own process and dies like a killed one at a named point.
KILLED = """
import os, sys
sys.path.insert(0, sys.argv[1])
from factory import queue
from factory.gitio import Repo
from factory.store import Store
queue._crash_point = lambda name: name == sys.argv[3] and os._exit(9)
repo = Repo(sys.argv[2])
queue.step(repo, Store(repo))
"""


class CrashTest(QueueCase):
    def kill_at(self, point):
        src = str(Path(queue.__file__).parents[1])
        r = subprocess.run([sys.executable, "-c", KILLED, src, str(self.root), point], capture_output=True, text=True)
        self.assertEqual(r.returncode, 9, r.stderr)

    def test_killed_anywhere_it_lands_each_entry_once(self):
        self.repo.git("checkout", "-q", "main")
        points = ("gated", "authorized", "main moved", "worktrees synced", "authority removed", "emitted", "task saved", "entry saved")
        for i, point in enumerate(points):
            with self.subTest(point):
                self.store.save_task(Task(f"t{i}", "t", "", "feature-engine", state=TaskState.SUBMITTED))
                files = {f"{i}.txt": "a"}
                e = self.submit(files, f"e{i}", task=f"t{i}")
                self.repo.git("checkout", "-q", "main")
                self.kill_at(point)
                self.assertNotIn("halted", self.step())
                self.assertEqual(self.entry(e.id).state, LANDED)
                self.assertEqual(self.entry(e.id).landed_sha, self.main())
                self.assertEqual(self.titles(), [f"e{n}" for n in range(i + 1)])
                self.assertEqual([x.data["entry"] for x in self.store.events("land")].count(e.id), 1)
                self.assertEqual(self.store.task(f"t{i}").state, TaskState.DONE)
                self.assertFalse((self.store.dir / "landing").exists())
                self.assertEqual(self.repo.git("status", "--porcelain"), "")
                self.assertTrue((self.root / f"{i}.txt").exists())

    def test_only_one_process_runs_the_queue(self):
        self.submit({"a.txt": "a"}, "a")
        with queue._lock(self.store), self.assertRaisesRegex(FactoryError, "another process"):
            self.step()
        self.assertIn("landed", self.step())

    def test_main_moved_behind_the_queue(self):
        self.submit({"a.txt": "a"}, "a")
        other = self.change({"other": "x"})

        def move(name):
            if name == "authorized":
                (self.store.dir / "landing").write_text(f"{self.base} {other}\n")
                self.repo.git("update-ref", "refs/heads/main", other, self.base)

        with mock.patch.object(queue, "_crash_point", move), self.assertRaises(FactoryError):
            self.step()
        self.assertEqual(self.main(), other)
        self.assertFalse((self.store.dir / "landing").exists())
        self.step()
        self.assertEqual(self.titles(), ["change", "a"])


class RemoteTest(QueueCase):
    config = 'remote = "origin"\n' + CONFIG

    def setUp(self):
        super().setUp()
        self.remote = self.root.parent / "remote.git"
        self.repo.git("init", "-q", "--bare", str(self.remote))
        self.repo.git("remote", "add", "origin", str(self.remote))

    def theirs(self):
        return self.repo.git("ls-remote", "origin", "refs/heads/main").split("\t")[0]

    def test_main_is_pushed_after_a_landing_and_not_before(self):
        self.step()
        self.assertEqual(self.theirs(), "")
        self.submit({"a.txt": "a"}, "a")
        self.step()
        self.assertEqual(self.theirs(), self.main())

    def test_a_failed_push_is_a_warning_and_is_retried(self):
        self.remote.rename(self.root.parent / "away")
        self.submit({"a.txt": "a"}, "a")
        self.assertIn("landed", self.step())
        self.assertIn("not pushed", self.warnings.getvalue())
        (self.root.parent / "away").rename(self.remote)
        self.assertEqual(self.step(), "")
        self.assertEqual(self.theirs(), self.main())

    def test_commits_the_queue_did_not_land_are_not_overwritten(self):
        foreign = self.change({"f": "f"})
        self.repo.git("push", "-q", "origin", f"{foreign}:refs/heads/main")
        self.submit({"a.txt": "a"}, "a")
        self.step()
        self.assertIn("did not land", self.warnings.getvalue())
        self.assertEqual(self.theirs(), foreign)


class HookTest(QueueCase):
    def refused(self, *args, cwd=None):
        r = self.repo.run(*args, cwd=cwd)
        self.assertNotEqual(r.returncode, 0, args)
        self.assertIn("only the merge queue moves refs/heads/main", r.stderr, args)
        self.assertEqual(self.main(), self.base, args)

    def test_every_other_way_to_move_main_is_refused(self):
        self.assert_all_refused()

    def test_and_also_when_main_is_a_packed_ref(self):
        self.repo.git("pack-refs", "--all", "--prune")
        self.assertFalse((self.root / ".git/refs/heads/main").exists())
        self.assert_all_refused()

    def test_and_also_when_main_is_both_packed_and_loose(self):
        self.repo.git("pack-refs", "--all", "--no-prune")
        self.assertTrue((self.root / ".git/refs/heads/main").exists())
        self.assert_all_refused()

    def assert_all_refused(self):
        other = self.change({"a.txt": "a"})
        self.repo.git("branch", "topic", other)
        clone = self.root.parent / "clone"
        self.repo.git("clone", "-q", str(self.root), str(clone))
        self.repo.git("checkout", "-q", "--detach", other, cwd=clone)
        self.refused("branch", "-f", "main", other)
        self.refused("update-ref", "refs/heads/main", other)
        self.refused("update-ref", "refs/heads/main", other, self.base)
        self.refused("update-ref", "-d", "refs/heads/main")
        self.refused("branch", "-D", "main")
        self.refused("branch", "-m", "main", "old")
        self.repo.git("branch", "doomed", other)  # git drops the source of a refused rename
        self.refused("branch", "-M", "doomed", "main")
        self.refused("checkout", "-q", "-B", "main", other)
        self.refused("push", "-q", ".", f"{other}:main")
        self.refused("push", "-q", ".", ":main")
        self.refused("push", "-q", "origin", "HEAD:main", cwd=clone)
        self.refused("fetch", "-q", ".", f"{other}:main")
        self.repo.git("checkout", "-q", "main")
        for args in (
            ("merge", "-q", "topic"),
            ("merge", "-q", "--no-ff", "-m", "m", "topic"),
            ("commit", "-q", "--allow-empty", "-m", "x"),
            ("reset", "-q", "--hard", other),
        ):
            self.refused(*args)
            self.repo.git("reset", "-q", "--hard")  # the files moved although main did not
        tree = self.root.parent / "tree"
        self.repo.git("checkout", "-q", "--detach")
        self.repo.git("worktree", "add", "-q", str(tree), "main")
        self.refused("commit", "-q", "--allow-empty", "-m", "x", cwd=tree)

    def test_pruning_a_packed_main_is_told_from_deleting_it(self):
        """Newer git versions may not announce the packed half of a deletion, so the lock has to tell."""
        self.repo.git("pack-refs", "--all")

        def hook():
            line = f"{self.base} {'0' * 40} refs/heads/main\n"
            return subprocess.run(["sh", ".git/hooks/reference-transaction", "prepared"], cwd=self.root, input=line, text=True, capture_output=True).returncode

        self.assertEqual(hook(), 0)
        (self.root / ".git/packed-refs.lock").touch()
        self.assertEqual(hook(), 1)

    def test_the_authority_allows_only_its_exact_step(self):
        good, other = self.change({"a": "a"}), self.change({"b": "b"})
        (self.store.dir / "landing").parent.mkdir(exist_ok=True)
        (self.store.dir / "landing").write_text(f"{self.base} {good}\n")
        self.refused("update-ref", "refs/heads/main", other, self.base)
        self.refused("update-ref", "refs/heads/main", good)
        self.repo.git("update-ref", "refs/heads/main", good, self.base)

    def test_other_work_is_not_disturbed(self):
        self.repo.git("checkout", "-q", "-b", "topic")
        self.commit({"a": "a"}, "on a branch")
        self.repo.git("branch", "maintenance")
        self.repo.git("branch", "-D", "maintenance")
        self.repo.git("tag", "main")
        self.repo.git("pack-refs", "--all", "--prune")
        self.repo.git("gc", "-q")
        self.repo.git("worktree", "add", "-q", str(self.root.parent / "tree"), "refs/heads/main")
        self.assertEqual(self.repo.sha("refs/heads/main"), self.base)

    def test_the_queue_lands_after_refs_were_packed(self):
        self.repo.git("pack-refs", "--all", "--prune")
        self.submit({"a.txt": "a"}, "a")
        self.step()
        self.assertEqual(self.titles(), ["a"])

    def test_an_existing_hook_is_not_replaced(self):
        self.assertTrue(queue.armed(self.repo))
        queue.arm(self.repo)
        path = self.root / ".git/hooks/reference-transaction"
        path.write_text("#!/bin/sh\necho mine\n")
        self.assertFalse(queue.armed(self.repo))
        with self.assertRaisesRegex(FactoryError, "already exists"):
            queue.arm(self.repo)
        self.assertEqual(path.read_text(), "#!/bin/sh\necho mine\n")

    def test_a_hook_merged_by_hand_is_kept_and_has_to_work(self):
        path = self.root / ".git/hooks/reference-transaction"
        ours = path.read_text()
        path.write_text("#!/bin/sh\n[ $1 = committed ] && echo mine\n")
        with self.assertRaisesRegex(FactoryError, "add all of reference-transaction.factory"):
            queue.arm(self.repo)
        part = path.with_name("reference-transaction.factory").read_text()
        self.assertEqual(part, ours)
        for theirs, works in (("[ $1 = committed ] && echo mine\n", True), ("exit 0\n", False)):
            merged = f"#!/bin/sh\n{theirs}{part}"
            path.write_text(merged)
            self.assertEqual(queue.armed(self.repo), works)
            if works:
                queue.arm(self.repo)
            else:
                with self.assertRaisesRegex(FactoryError, "let a trial move of main through"):
                    queue.arm(self.repo)
            self.assertEqual(path.read_text(), merged)
        self.assertEqual(self.main(), self.base)

    def test_arming_again_replaces_our_own_hook_for_another_branch(self):
        path = self.root / ".git/hooks/reference-transaction"
        ours = path.read_text()
        path.write_text(ours.replace("refs/heads/main", "refs/heads/old"))
        self.assertFalse(queue.armed(self.repo))
        queue.arm(self.repo)
        self.assertEqual(path.read_text(), ours)

    def test_a_hooks_folder_that_is_not_this_repos_is_left_alone(self):
        shared = self.root.parent / "shared"
        shared.mkdir()
        for value in (str(shared), ".githooks", ".git/hooks", ""):
            self.repo.git("config", "core.hooksPath", value)
            self.assertFalse(queue.armed(self.repo), value)
            with self.assertRaisesRegex(FactoryError, "core.hooksPath"):
                queue.arm(self.repo)
        self.submit({"a.txt": "a"}, "a")
        self.step()
        self.assertIn("nothing stops others from moving main", self.warnings.getvalue())
        self.assertEqual((list(shared.iterdir()), (self.root / ".githooks").exists()), ([], False))
        hooks = self.root / ".git/hooks"
        self.repo.git("config", "core.hooksPath", str(hooks))
        queue.arm(self.repo)
        self.assertTrue(queue.armed(self.repo))
        self.repo.git("config", "--unset", "core.hooksPath")
        (hooks / "reference-transaction").unlink()
        hooks.rename(self.root.parent / "moved")
        hooks.symlink_to(shared, target_is_directory=True)
        with self.assertRaisesRegex(FactoryError, "through a link"):
            queue.arm(self.repo)
        self.assertEqual(list(shared.iterdir()), [])

    def test_the_right_branch_is_guarded_from_a_branch_without_a_config(self):
        self.repo.git("update-ref", "refs/heads/feature", self.base)
        config = 'main = "trunk"\n' + CONFIG
        trunk = self.change({"factory.toml": config})
        self.repo.git("branch", "trunk", trunk)
        self.repo.git("branch", "on-trunk", trunk)
        for branch in ("main", "feature"):
            (self.root / ".git/hooks/reference-transaction").unlink(missing_ok=True)
            self.repo.git("update-ref", f"refs/heads/{branch}", self.change({"factory.toml": None}, base=self.base))
        self.repo.git("checkout", "-q", "feature")
        self.assertIn("refs/heads/trunk", queue.arm(self.repo).read_text())
        self.repo.git("update-ref", "refs/heads/main", self.base)
        with self.assertRaisesRegex(FactoryError, "main and trunk each name themselves"):
            queue.arm(self.repo)


class CommandTest(QueueCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)

    def cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            code = cli(list(args))
        return code, out.getvalue()

    def test_submit_run_status_revert(self):
        self.assertEqual(self.cli("submit", self.change({"a.txt": "a"}, "add a"))[0], 0)
        self.assertEqual(self.cli("submit", self.change({"b.bad": "b"}, "add b"), "--title", "worse")[0], 0)
        self.assertIn("queued", self.cli("queue", "status")[1])
        code, out = self.cli("queue", "run")
        self.assertEqual(code, 0)
        self.assertIn("landed 'add a'", out)
        self.assertIn("worse: local: unit: exit 1", self.cli("queue", "status")[1])
        landed = self.main()
        self.assertEqual(self.cli("revert", landed)[0], 0)
        self.cli("queue", "run")
        self.assertEqual(self.titles(), ["add a", "revert: add a"])
        self.assertEqual(self.repo.changed(self.base, "main"), [])
        self.assertEqual(self.store.events("revert")[0].data["sha"], landed)

    def test_a_revert_keeps_what_landed_later_and_says_when_it_cannot(self):
        for files in ({"a.txt": "a"}, {"b.txt": "b"}, {"b.txt": "c"}):
            self.cli("submit", self.change(files, f"set {files}"))
            self.cli("queue", "run")
        first, second = self.repo.sha("main~2"), self.repo.sha("main~1")
        code, out = self.cli("revert", second)
        self.assertEqual(code, 2)
        self.assertIn("conflicts with main in b.txt", out)
        self.assertEqual(self.cli("revert", first)[0], 0)
        self.cli("queue", "run")
        self.assertEqual(self.repo.changed(self.base, "main"), ["b.txt"])
        self.assertIn("changes nothing", self.cli("revert", first)[1])

    def test_revert_refuses_what_is_not_on_main(self):
        code, out = self.cli("revert", self.change({"a": "a"}))
        self.assertEqual(code, 2)
        self.assertIn("is not on main", out)

    def test_a_revert_is_reviewed_first(self):
        self.cli("submit", self.change({"factory.toml": CONFIG.replace("reviews_required = 0", "reviews_required = 1")}))
        self.cli("queue", "run")
        landed = self.main()

        def review(repo, store, head, base):
            self.assertEqual((repo.changed(base, head), base), (["factory.toml"], landed))
            store.put_receipt("review", f"{head}-m", {"sha": head, "reviewer": "m", "approved": True, "round": 1})
            return mock.Mock(reason="")

        with mock.patch.object(blinded, "review_commit", return_value=mock.Mock(reason="blocked")):
            self.assertEqual(self.cli("revert", "main")[0], 2)
        self.assertEqual(self.store.events("revert"), [])
        with mock.patch.object(blinded, "review_commit", review):
            self.assertEqual(self.cli("revert", "main")[0], 0)
        self.cli("queue", "run")
        self.assertEqual(self.repo.changed(self.base, "main"), [])

    def test_a_halt_stops_the_run(self):
        self.cli("submit", self.change({"a.txt": "a"}))
        with mock.patch.object(gate, "gate_local", side_effect=FactoryError("no disk")):
            code, out = self.cli("queue", "run", "--watch", "1")
        self.assertEqual(code, 1)
        self.assertIn("halted", out)


if __name__ == "__main__":
    unittest.main()
