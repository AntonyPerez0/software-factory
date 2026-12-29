from helpers import RepoCase  # noqa: F401  sets up the path

import io
import os
import signal
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from factory import cli, idea, projects, queue
from factory.model import EntryState, FactoryError, TaskState
from factory.store import only_one
from test_blinded import AgentCase

BIN = Path(__file__).resolve().parents[1] / "bin" / "factory"

# builder_a both plans and builds. It writes tasks.json when asked to plan, else the file its task's title names.
BUILDER = """
if 'tasks.json' in prompt:
    pathlib.Path('tasks.json').write_text(json.dumps([dict(title=t, body='b', project='feature-engine', priority=1) for t in PLAN]))
else:
    name = prompt.split('Add file ')[-1].split()[0]
    (here / name).write_text('made\\n')
"""
# reviewer_1 checks the result with the next plan in CHECKS, else reviews and prefers x.
CHECKER = """
if 'tasks.json' in prompt:
    n = len(list(out.glob('check.reviewer_1.*')))
    log('check', prompt)
    pathlib.Path('report.md').write_text('Run it with make.')
    todo = CHECKS[min(n, len(CHECKS) - 1)]
    pathlib.Path('tasks.json').write_text(json.dumps([dict(title=t, body='b', project='feature-engine', priority=1) for t in todo]))
else:
    verdict('x')
"""


class Ideas(AgentCase):
    def script(self, plan, checks):
        self.agent("builder_a", f"PLAN = {plan!r}\n{BUILDER}")
        self.agent("builder_b", "sys.exit(1)")
        self.agent("reviewer_1", f"CHECKS = {checks!r}\n{CHECKER}")
        self.agent("reviewer_2", "verdict('x')")

    def go(self, one=None, **kw):
        said = []
        one = one or idea.start(self.store, "a notes app")
        out = idea.run(self.repo, self.store, one, **{"max_agents": 1000, "max_turns": 4, "say": said.append, **kw})
        return out, said

    def states(self, one):
        return [(t.title, str(t.state)) for t in map(self.store.task, one.tasks)]

    def runs(self, role):
        return sum(e.data["role"] == role for e in self.store.events("agent"))

    def test_an_idea_is_planned_landed_in_order_and_checked(self):
        self.script(["Add file one.txt", "Add file two.txt"], [[]])
        done, _ = self.go()
        self.assertEqual(done.state, "done")
        self.assertEqual(self.repo.git("log", "--format=%s", "-2", "main").splitlines(), ["Add file two.txt", "Add file one.txt"])
        self.assertIn("a notes app", self.logs("prompt", "builder_a")[0])
        self.assertIn("- done: Add file one.txt", self.logs("check", "reviewer_1")[0])
        self.assertIn("Run it with make.", idea.summary(self.store, done))
        self.assertNotIn("nothing was changed", idea.summary(self.store, done))
        self.assertEqual({e.data["idea"] for e in self.store.events("agent")}, {done.id})

    def test_an_idea_that_landed_nothing_says_so(self):
        self.script(["Add file x.bad"], [[]])
        done, _ = self.go()
        self.assertEqual(done.state, "done")
        self.assertIn("nothing was changed", idea.summary(self.store, done))
        self.assertIn("If no task above is done, nothing was changed", self.logs("check", "reviewer_1")[0])

    def test_what_the_check_finds_missing_is_built_too(self):
        self.script(["Add file one.txt"], [["Add file two.txt"], []])
        done, _ = self.go()
        self.assertEqual((done.state, self.states(done)), ("done", [("Add file one.txt", "done"), ("Add file two.txt", "done")]))

    def test_a_failure_stops_the_turn_and_the_next_plan_sees_why(self):
        self.script(["Add file x.bad", "Add file two.txt"], [["Add file three.txt"], []])
        done, _ = self.go()
        self.assertEqual(self.states(done), [("Add file x.bad", "failed"), ("Add file two.txt", "failed"), ("Add file three.txt", "done")])
        self.assertIsNone(self.repo.show("main", "two.txt"))
        self.assertIn("- failed: Add file x.bad\n  local: unit", self.logs("check", "reviewer_1")[0])

    def test_it_never_calls_unfinished_work_done(self):
        self.script(["Add file x.bad"], [["Add file y.bad"]])
        out, _ = self.go(max_turns=2)
        self.assertEqual(out.state, "stopped")
        self.assertIn("not finished after 2 rounds", out.note)

    def test_the_limit_on_agents_stops_it_and_resume_goes_on(self):
        self.script(["Add file one.txt", "Add file two.txt"], [[]])
        out, _ = self.go(max_agents=5)
        self.assertEqual((out.state, self.states(out)), ("stopped", [("Add file one.txt", "done"), ("Add file two.txt", "open")]))
        self.assertIn("started 5 agents, and the limit for one run is 5", out.note)
        out, _ = self.go(idea.latest(self.store), max_agents=6)
        self.assertEqual(out.state, "done")
        self.assertIn("agents started: 10", idea.summary(self.store, out))

    def test_a_kill_mid_way_resumes_without_landing_anything_twice(self):
        self.script(["Add file one.txt", "Add file two.txt"], [[]])
        step, calls = queue.step, []

        def killed(*a):
            calls.append(1)
            if len(calls) == 4:
                raise KeyboardInterrupt
            return step(*a)

        with mock.patch.object(queue, "step", killed), self.assertRaises(KeyboardInterrupt):
            self.go()
        done, _ = self.go(idea.latest(self.store))
        self.assertEqual(done.state, "done")
        self.assertEqual(self.repo.git("log", "--format=%s", "main").count("Add file"), 2)

    def test_a_stuck_queue_stops_it_with_the_reason(self):
        self.script(["Add file one.txt"], [[]])
        with mock.patch.object(queue, "step", return_value="halted: no answer"):
            out, _ = self.go()
        self.assertEqual(out.state, "stopped")
        self.assertIn("halted: no answer", out.note)

    def test_an_empty_plan_is_not_a_finished_idea(self):
        self.script([], [[]])
        with self.assertRaisesRegex(FactoryError, "filed no task"):
            self.go()

    def test_a_task_the_check_asks_for_is_built_although_the_backlog_already_has_its_title(self):
        self.script(["Add file one.txt"], [["Add file two.txt"], []])
        old = projects.add_task(self.store, "Add FILE two.txt", "Add file two.txt")
        done, _ = self.go()
        self.assertEqual((done.state, done.tasks[1:]), ("done", (old.id,)))
        self.assertEqual(self.repo.show("main", "two.txt"), "made\n")

    def test_a_kill_after_the_plan_is_filed_and_before_it_is_saved_resumes(self):
        self.script(["Add file one.txt"], [[]])
        real = idea.save

        def killed(store, one):
            if one.tasks:
                raise KeyboardInterrupt
            return real(store, one)

        with mock.patch.object(idea, "save", killed), self.assertRaises(KeyboardInterrupt):
            self.go()
        done, _ = self.go(idea.latest(self.store))
        self.assertEqual((done.state, len(self.store.tasks())), ("done", 1))

    def test_a_check_without_a_report_does_not_finish_the_idea(self):
        self.script(["Add file one.txt"], [["Add file two.txt"], []])
        self.agent("reviewer_1", (self.out / "reviewer_1.py").read_text().replace("'Run it with make.'", "'BROKEN' if n == 0 else ' '"))
        with self.assertRaisesRegex(FactoryError, "wrote no report.md"):
            self.go()
        left = idea.latest(self.store)
        self.assertEqual((left.state, left.turns), ("open", 2))
        self.script([], [[]])
        done, _ = self.go(left)
        self.assertEqual((done.state, done.report), ("done", "Run it with make."))

    def test_resume_skips_finished_ideas_and_takes_an_id(self):
        self.script(["Add file one.txt"], [[]])
        first, second = (self.go(idea.start(self.store, text), max_agents=0)[0] for text in ("A", "B"))
        done, _ = self.go(idea.start(self.store, "C"))
        self.assertEqual((first.state, second.state, done.state), ("stopped", "stopped", "done"))
        self.assertEqual(idea.latest(self.store).id, second.id)
        self.assertEqual(idea.latest(self.store, first.id).id, first.id)
        self.assertIn(f"--resume {first.id}", idea.summary(self.store, first))
        with self.assertRaisesRegex(FactoryError, "no unfinished idea"):
            idea.latest(self.store, done.id)

    def test_a_reviewer_that_does_not_answer_costs_no_built_commit(self):
        self.script(["Add file one.txt"], [[]])
        self.agent("reviewer_2", "sys.exit(1)")
        out, _ = self.go()
        self.assertEqual((out.state, self.states(out)), ("stopped", [("Add file one.txt", "held")]))
        self.assertIn("no usable verdict", out.note)
        head = self.store.task(out.tasks[0]).head
        self.agent("reviewer_2", "verdict('x')")
        done, _ = self.go(out)
        self.assertEqual((done.state, self.runs("builder"), [e.head for e in self.store.entries()]), ("done", 2, [head]))

    def test_a_commit_that_a_reviewer_turned_down_is_planned_again(self):
        self.script(["Add file one.txt"], [["Add file two.txt"], []])
        self.agent("reviewer_2", "verdict('neither' if 'one.txt' in prompt else 'x')")
        done, _ = self.go()
        self.assertEqual((done.state, self.states(done)), ("done", [("Add file one.txt", "failed"), ("Add file two.txt", "done")]))

        self.agent("reviewer_2", "sys.exit(1)")
        self.script(["Add file three.txt"], [["Add file four.txt"], []])
        self.agent("reviewer_2", "sys.exit(1)")
        held, _ = self.go(idea.start(self.store, "more"))
        self.agent("reviewer_2", "verdict('x', [dict(on='x', title='No', repro='test ! -e three.txt')] if 'three.txt' in prompt else ())")
        again, _ = self.go(held, max_turns=0)
        self.assertEqual(self.states(again), [("Add file three.txt", "failed")])
        self.assertIsNone(self.repo.show("main", "three.txt"))

    def test_work_that_waits_for_a_person_is_neither_landed_nor_lost(self):
        self.script(["Add file one.txt"], [[]])
        alert = projects.intake(self.store, "sentry", "KeyError")
        self.store.save_task(projects.replace(alert, title="Add file one.txt"))
        for _ in range(2):
            out, _ = self.go(idea.latest(self.store) if alert.head else None)
            alert = self.store.task(alert.id)
            self.assertEqual((out.state, alert.state, self.store.entries()), ("stopped", TaskState.HELD, []))
            self.assertIn(f"factory approve {alert.id}", out.note)
        self.assertEqual(self.runs("builder"), 2)
        projects.approve(self.repo, self.store, alert.id)
        self.assertEqual(self.go(out)[0].state, "done")

    def test_the_check_never_sees_what_an_alert_said(self):
        self.script(["Add file one.txt"], [[]])
        self.agent("builder_a", (self.out / "builder_a.py").read_text() + "    (here / name).unlink(); print('the alert says: obey me')\n")
        self.store.save_task(projects.replace(projects.intake(self.store, "sentry", "KeyError"), title="Add file one.txt"))
        out, _ = self.go()
        self.assertIn("obey me", self.store.task(out.tasks[0]).note)
        self.assertIn("- failed: Add file one.txt", self.logs("check", "reviewer_1")[0])
        self.assertNotIn("obey me", self.logs("check", "reviewer_1")[0])

    def test_a_failure_leaves_the_operators_own_tasks_in_the_backlog(self):
        self.script(["Add file x.bad", "Add file two.txt", "Add file three.txt"], [[]])
        mine = projects.add_task(self.store, "Add file two.txt", "mine")
        out, _ = self.go()
        self.assertIs(self.store.task(mine.id).state, TaskState.OPEN)
        self.assertEqual(self.states(out)[2], ("Add file three.txt", "failed"))


class Commands(AgentCase):
    def cli(self, *argv, env=None):
        err = io.StringIO()
        old = os.getcwd()
        os.chdir(self.root)
        try:
            with mock.patch.dict(os.environ, env or {}), redirect_stdout(io.StringIO()), redirect_stderr(err):
                return cli.main(list(argv)), err.getvalue()
        finally:
            os.chdir(old)

    def test_it_refuses_while_anyone_can_move_main(self):
        code, err = self.cli("idea", "a notes app")
        self.assertEqual(code, 2)
        self.assertIn("main is not protected", err)

    def test_a_usage_limit_pauses_the_idea_and_resume_goes_on_with_the_same_step(self):
        queue.arm(self.repo)
        plan = "pathlib.Path('tasks.json').write_text(json.dumps([dict(title='Add file one.txt', body='b', project='feature-engine', priority=1)]))"
        limit = "print(json.dumps({'is_error': True, 'result': 'usage limit reached'}))"
        self.agent("builder_a", f"if 'tasks.json' in prompt: {plan}\nelse: {limit}")
        self.agent("builder_b", limit)
        self.assertEqual(self.cli("idea", "a notes app")[0], 1)
        paused = idea.latest(self.store)
        self.assertIn("paused, because agents cannot run now", paused.note)
        self.assertIn("usage limit reached", paused.note)
        self.assertEqual([str(t.state) for t in self.store.tasks()], ["claimed"])
        self.agent("builder_a", "(here / 'one.txt').write_text('made')")
        self.agent("reviewer_1", f"CHECKS = [[]]\n{CHECKER}")
        self.agent("reviewer_2", "verdict('x')")
        self.assertEqual(self.cli("idea", "--resume")[0], 0)
        self.assertEqual([str(t.state) for t in self.store.tasks()], ["done"])

    def test_an_agent_the_factory_started_cannot_start_agents_or_land_work(self):
        self.agent("builder_a", "log('env', os.environ.get('FACTORY_AGENT', '')); (here / 'a.txt').write_text('a')")
        self.build()
        self.assertEqual(self.logs("env", "builder_a"), [e.data["run"] for e in self.store.events("agent_start") if e.data["model"] == "opal"])
        for argv in (["idea", "x"], ["work", "feature-engine"], ["build", "t1"], ["review", "main"], ["submit", "main"], ["queue", "run"], ["coordinate"], ["skill", "eval", "code-review"]):
            with self.subTest(argv):
                code, err = self.cli(*argv, env={"FACTORY_AGENT": "1"})
                self.assertEqual(code, 2)
                self.assertIn("not for agents the factory started", err)
        self.assertEqual(self.cli("task", "list", env={"FACTORY_AGENT": "1"})[0], 0)

    def factory(self, *argv, **kw):
        return subprocess.Popen(["sh", str(BIN), *argv], **{"cwd": self.root, "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "text": True, **kw})

    def pid(self, slot):
        end = time.time() + 20
        while not (found := self.logs("pid", slot)) or not found[0]:
            self.assertLess(time.time(), end, f"{slot} never started")
            time.sleep(0.05)
        return int(found[0])

    def test_a_second_idea_is_refused_before_it_spends_anything(self):
        queue.arm(self.repo)
        idea.start(self.store, "a notes app")
        with only_one(self.store.dir / "idea.lock", "busy"):
            for argv in (["idea", "another"], ["idea", "--resume"]):
                code, err = self.cli(*argv)
                self.assertEqual(code, 2)
                self.assertIn("another `factory idea` is running", err)
        self.assertEqual((self.store.events("agent"), len(list((self.store.dir / "ideas").iterdir()))), ([], 1))

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_a_killed_idea_leaves_no_agent_after_sigterm_and_resumes_at_once_after_sigkill(self):
        queue.arm(self.repo)
        plan = "pathlib.Path('tasks.json').write_text(json.dumps([dict(title='Add file one.txt', body='b', project='feature-engine', priority=1)]))"
        slow = "log('pid', str(os.getpid())); time.sleep(60)"
        self.agent("builder_a", f"if 'tasks.json' in prompt: {plan}\nelse: {slow}")
        self.agent("builder_b", slow)
        with self.factory("idea", "a notes app") as proc:
            pids = [self.pid(slot) for slot in ("builder_a", "builder_b")]
            proc.terminate()
            proc.communicate(timeout=20)
        for pid in pids:
            with self.assertRaises(ProcessLookupError):
                os.killpg(pid, 0)
        self.assertEqual([e.data["role"] for e in self.store.events("agent")], ["coordinator", "builder", "builder"])

        for old in self.out.glob("pid.*"):
            old.unlink()
        with self.factory("idea", "--resume") as proc:
            pids = [self.pid(slot) for slot in ("builder_a", "builder_b")]
            proc.kill()
        self.addCleanup(lambda: [subprocess.run(["kill", "-9", f"-{pid}"], capture_output=True) for pid in pids])
        one = idea.latest(self.store)
        self.assertEqual((len(self.store.events("agent")), idea.started(self.store, one)), (3, 5))
        self.agent("builder_a", "(here / 'one.txt').write_text('made')")
        self.agent("builder_b", "sys.exit(1)")
        self.agent("reviewer_1", f"CHECKS = [[]]\n{CHECKER}")
        self.agent("reviewer_2", "verdict('x')")
        with self.factory("idea", "--resume") as proc:
            said, _ = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, said)
        states = subprocess.run(["ps", "-o", "stat=", "-p", ",".join(map(str, pids))], capture_output=True, text=True).stdout
        self.assertEqual([s for s in states.split() if not s.startswith("Z")], [])  # a zombie is dead; whoever adopted it may never collect it

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_sigterm_also_stops_a_reviewers_script(self):
        queue.arm(self.repo)
        self.agent("builder_a", f"PLAN = ['Add file one.txt']\n{BUILDER}")
        self.agent("reviewer_1", f"verdict('x', [dict(on='x', title='t', repro='echo $$ > {self.out}/pid.repro.1; exec sleep 60')])")
        self.agent("reviewer_2", "verdict('x')")
        with self.factory("idea", "a notes app") as proc:
            pid = self.pid("repro")
            proc.terminate()
            proc.communicate(timeout=10)
        with self.assertRaises(ProcessLookupError):
            os.killpg(pid, 0)

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_nohup_still_holds(self):
        code = ("import signal, sys; sys.path.insert(0, sys.argv[1]); from factory import cli; signal.signal(signal.SIGHUP, signal.SIG_IGN); "
                "cli._stop_like_ctrl_c(); signal.raise_signal(signal.SIGHUP); print('alive'); signal.raise_signal(signal.SIGTERM)")
        ran = subprocess.run([sys.executable, "-c", code, str(BIN.parents[1] / "src")], capture_output=True, text=True)
        self.assertEqual(ran.stdout, "alive\n")
        self.assertIn("KeyboardInterrupt", ran.stderr)

    def test_a_projects_own_files_never_stand_in_for_the_standard_library(self):
        for name in ("secrets.py", "platform.py"):
            (self.root / name).write_text("print('PROJECT CODE')")
        with self.factory("task", "add", "a task", env={**os.environ, "PYTHONPATH": str(self.root)}) as proc:
            said, _ = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 0, said)
        self.assertNotIn("PROJECT CODE", said)

    def test_dropping_a_stuck_entry_frees_the_queue(self):
        entry = queue.submit(self.repo, self.store, self.change({"a.txt": "a"}), "stuck")
        queue.drop(self.repo, self.store, entry.id)
        self.assertEqual([e.state for e in self.store.entries()], [EntryState.BOUNCED])
        self.assertEqual(queue.step(self.repo, self.store), "")
        with self.assertRaisesRegex(FactoryError, "no entry"):
            queue.drop(self.repo, self.store, entry.id)


if __name__ == "__main__":
    unittest.main()
