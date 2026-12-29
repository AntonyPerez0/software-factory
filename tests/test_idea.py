from helpers import RepoCase  # noqa: F401  sets up the path

import io
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from factory import cli, idea, queue
from factory.model import EntryState, FactoryError
from test_blinded import AgentCase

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
        out = idea.run(self.repo, self.store, one, **{"max_usd": 5, "max_turns": 4, "say": said.append, **kw})
        return out, said

    def states(self, one):
        return [(t.title, str(t.state)) for t in map(self.store.task, one.tasks)]

    def test_an_idea_is_planned_landed_in_order_and_checked(self):
        self.script(["Add file one.txt", "Add file two.txt"], [[]])
        done, _ = self.go()
        self.assertEqual(done.state, "done")
        self.assertEqual(self.repo.git("log", "--format=%s", "-2", "main").splitlines(), ["Add file two.txt", "Add file one.txt"])
        self.assertIn("a notes app", self.logs("prompt", "builder_a")[0])
        self.assertIn("- done: Add file one.txt", self.logs("check", "reviewer_1")[0])
        self.assertIn("Run it with make.", idea.summary(self.store, done))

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

    def test_the_spending_limit_stops_it_and_resume_goes_on(self):
        self.script(["Add file one.txt", "Add file two.txt"], [[]])
        one = idea.start(self.store, "a notes app")
        self.store.emit("agent", role="builder", model="m", seconds=1, ok=True, cost_usd=6.0)
        out, _ = self.go(one)
        self.assertEqual((out.state, out.tasks), ("stopped", ()))
        self.assertIn("spent $6.00 of the $5.00 limit", out.note)
        out, _ = self.go(idea.latest(self.store), max_usd=10)
        self.assertEqual(out.state, "done")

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

    def test_an_agent_the_factory_started_cannot_start_agents_or_land_work(self):
        self.agent("builder_a", "log('env', os.environ.get('FACTORY_AGENT', '')); (here / 'a.txt').write_text('a')")
        self.build()
        self.assertEqual(self.logs("env", "builder_a"), ["1"])
        for argv in (["idea", "x"], ["work", "feature-engine"], ["build", "t1"], ["review", "main"], ["submit", "main"], ["queue", "run"], ["coordinate"], ["skill", "eval", "code-review"]):
            with self.subTest(argv):
                code, err = self.cli(*argv, env={"FACTORY_AGENT": "1"})
                self.assertEqual(code, 2)
                self.assertIn("not for agents the factory started", err)
        self.assertEqual(self.cli("task", "list", env={"FACTORY_AGENT": "1"})[0], 0)

    def test_dropping_a_stuck_entry_frees_the_queue(self):
        entry = queue.submit(self.repo, self.store, self.change({"a.txt": "a"}), "stuck")
        queue.drop(self.repo, self.store, entry.id)
        self.assertEqual([e.state for e in self.store.entries()], [EntryState.BOUNCED])
        self.assertEqual(queue.step(self.repo, self.store), "")
        with self.assertRaisesRegex(FactoryError, "no entry"):
            queue.drop(self.repo, self.store, entry.id)


if __name__ == "__main__":
    unittest.main()
