"""The merge queue and the hook that guards main, against real git."""

import io
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from helpers import CONFIG, RepoCase

from factory import blinded, gate, queue
from factory.cli import main as cli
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

    def test_a_gate_that_cannot_run_a_command_halts(self):
        self.submit({"check.py": "import sys; sys.exit(127)"}, "a")
        self.assertIn("halted", self.step())
        self.assertEqual(self.states(), {"a": QUEUED})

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
        self.assertEqual((dirty / "check.py").read_text(), "mine\n")
        self.assertFalse((dirty / "a.txt").exists())
        self.assertIn(str(dirty), self.warnings.getvalue())
        self.assertNotIn(str(clean), self.warnings.getvalue())

    def test_an_untracked_file_in_the_way_is_not_overwritten(self):
        tree = self.root.parent / "tree"
        self.repo.git("worktree", "add", "-q", str(tree), "main")
        (tree / "a.txt").write_text("mine")
        self.submit({"a.txt": "a"}, "a")
        self.step()
        self.assertEqual((tree / "a.txt").read_text(), "mine")
        self.assertIn(str(tree), self.warnings.getvalue())

    def test_a_red_main_halts_and_only_a_fix_lands(self):
        self.submit({"main.bad": "x"}, "bad")
        with mock.patch.object(gate, "gate_change", return_value=(Verdict.GREEN, "")):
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

    def test_a_skill_without_an_eval_receipt(self):
        files = {".agents/skills/how/SKILL.md": "text"}
        e = self.submit(files, "skill")
        self.assert_bounced(e, "no eval receipt")
        self.store.put_receipt("skill", self.repo.git("rev-parse", f"{e.head}:.agents/skills/how"), {"verdict": "ship"})
        again = self.submit(files, "skill")
        self.step()
        self.assertEqual(self.entry(again.id).state, LANDED)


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
        self.cli("submit", self.change({"check.py": "import sys; sys.exit(127)"}))
        code, out = self.cli("queue", "run", "--watch", "1")
        self.assertEqual(code, 1)
        self.assertIn("halted", out)


if __name__ == "__main__":
    unittest.main()
