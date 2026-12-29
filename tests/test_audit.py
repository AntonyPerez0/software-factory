import contextlib
import io
import unittest
from unittest import mock

from helpers import CONFIG, PY, RepoCase

from factory import agents, audit
from factory.cli import main
from factory.config import parse
from factory.model import CheckResult, GateReceipt, TaskState, Verdict
from factory.store import Store

MODELS = "".join(
    f'\n[models.{slot}]\nname = "m-{slot}"\ncmd = ["none"]\n' for slot in ("builder_a", "builder_b", "reviewer_1", "reviewer_2")
)
MUTATION = f"""
[mutation]
test = '{PY} -B test_calc.py'
files = ["calc.py"]
"""
CALC = {"calc.py": "def add(a, b):\n    return a + b\n", "test_calc.py": "from calc import add\nassert add(2, 3) == 5\n"}
SKILL = '---\nname: greet\ndescription: "Use when you greet."\n---\n'
SUITE = {
    "evals/greet/hello/case.toml": 'prompt = "Say hello."\ntimeout = 5\n',
    "evals/greet/hello/project/names.txt": "Ana\n",
    "evals/greet/hello/grade.py": "import pathlib\npathlib.Path('out.txt').read_text()\n",
}


class Audit(RepoCase):
    config = CONFIG + MODELS + MUTATION

    def setUp(self):
        super().setUp()
        self.store = Store(self.repo)
        self.land(CALC)

    def land(self, files, msg="land"):
        self.repo.git("checkout", "-q", "main")
        return self.commit(files, msg)

    def find(self, name, **kw):
        return [f"{f.title}\n{f.body}" for f in audit.run_audit(self.repo, self.store, [name], **kw)[name]]

    def test_canary_is_quiet_when_the_tests_catch_the_bug(self):
        self.assertEqual(self.find("canary"), [])

    def test_canary_reports_tests_that_cannot_fail(self):
        self.land({"test_calc.py": "import calc\n"})
        self.assertIn("was not caught", self.find("canary")[0])

    def test_canary_reports_tests_that_are_already_broken(self):
        self.land({"test_calc.py": "raise SystemExit(1)\n"})
        self.assertIn("cannot judge", self.find("canary")[0])

    def test_canary_reports_when_nothing_was_planted(self):
        self.land({"factory.toml": self.config.replace('files = ["calc.py"]', 'files = ["gone.py"]')})
        self.assertIn("no bug could be planted", self.find("canary")[0])
        self.land({"factory.toml": CONFIG})
        self.assertIn("nothing proves", self.find("canary")[0])

    def test_canary_reports_a_check_that_is_green_without_work(self):
        real = audit.gate.run_check

        def gullible(check, cwd):
            return CheckResult(check.name, Verdict.GREEN, 1, 0.0) if "-c pass" in check.run else real(check, cwd)

        with mock.patch.object(audit.gate, "run_check", gullible):
            self.assertIn("green when it does nothing", self.find("canary")[0])

    def test_a_skill_with_cases_needs_a_receipt_from_a_configured_model(self):
        sha = self.land({**SUITE, ".agents/skills/greet/SKILL.md": SKILL})
        self.assertIn("no receipt", self.find("evals")[0])
        tree = self.repo.git("rev-parse", f"{sha}:.agents/skills/greet")
        receipt = {"skill": "greet", "verdict": "ship", "models": ["m-builder_a"], "a": [0, 6], "b": [6, 6]}
        self.store.put_receipt("skill", tree, receipt)
        self.assertEqual(self.find("evals"), [])
        self.store.put_receipt("skill", tree, {**receipt, "models": ["retired"]})
        self.assertIn("retired", self.find("evals")[0])
        self.store.put_receipt("skill", tree, {**receipt, "verdict": "inconclusive"})
        self.assertIn("inconclusive", self.find("evals")[0])

    def test_evals_run_only_when_asked(self):
        self.land({**SUITE, ".agents/skills/greet/SKILL.md": SKILL})

        def agent(store, model, prompt, cwd, timeout, role):
            if (cwd / ".agents/skills/greet").exists():
                (cwd / "out.txt").write_text("hello", encoding="utf-8")

        with mock.patch.object(agents, "run_agent", side_effect=agent) as run:
            self.assertEqual(len(self.find("evals")), 1)
            run.assert_not_called()
            self.assertEqual(self.find("evals", run_evals=True), [])
            self.assertEqual(run.call_count, 12)

    def test_a_skill_without_cases_is_reported(self):
        self.land({".agents/skills/greet/SKILL.md": SKILL})
        self.assertIn("greet", self.find("coverage")[0])
        self.land(SUITE)
        self.assertEqual(self.find("coverage"), [])

    def test_main_needs_a_green_receipt_for_its_exact_sha(self):
        cfg = parse(self.config)
        old = self.repo.sha("main")
        self.store.put_gate(GateReceipt(old, "local", cfg.hash, Verdict.GREEN))
        self.assertEqual(self.find("receipt"), [])
        new = self.land({"ok.txt": "1\n"})
        self.assertIn(new, self.find("receipt")[0])
        self.store.put_gate(GateReceipt(new, "local", cfg.hash, Verdict.RED))
        self.assertEqual(len(self.find("receipt")), 1)

    def test_one_problem_is_one_task_and_closes_when_it_is_gone(self):
        for _ in range(2):
            self.store.emit("friction", key="quotes", text="use straight quotes")
        self.find("friction")
        self.find("friction")
        [task] = self.store.tasks()
        self.assertEqual((task.source, task.project, task.state), ("coordinator", "coordinator", TaskState.OPEN))
        self.run_cli("friction", "--fixed", "quotes")
        self.assertEqual(self.find("friction"), [])
        self.assertEqual(self.store.tasks()[0].state, TaskState.DONE)
        self.run_cli("friction", "again", "--key", "Quotes")
        self.run_cli("friction", "and again", "--key", "quotes")
        self.assertEqual(len(self.find("friction")), 1)
        self.assertEqual([t.state for t in self.store.tasks()], [TaskState.OPEN])

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.chdir(self.root), contextlib.redirect_stdout(out):
            code = main(list(argv))
        return code, out.getvalue()

    def test_friction_is_listed_by_count(self):
        self.run_cli("friction", "too long", "--key", "size")
        self.run_cli("friction", "wrong tone")
        self.run_cli("friction", "still too long", "--key", "size")
        self.assertEqual(self.run_cli("friction", "--list"), (0, "2  size: still too long\n1  wrong-tone: wrong tone\n"))

    def test_the_command_fails_on_a_finding(self):
        self.assertEqual(self.run_cli("audit", "--only", "coverage")[0], 0)
        code, out = self.run_cli("audit", "--only", "coverage", "--only", "receipt")
        self.assertEqual(code, 1)
        self.assertIn("coverage: no findings\nreceipt: 1 findings\n", out)

    def test_sample_shows_landed_commits_only_and_repeats_with_a_seed(self):
        landed = [self.land({"ok.txt": f"{i}\n"}, f"work {i}\n\nFactory-Entry: e{i}")[:12] for i in range(6)]
        first = self.run_cli("sample", "3", "--seed", "4")[1]
        self.assertEqual(first, self.run_cli("sample", "3", "--seed", "4")[1])
        shown = [line.split()[-1] for line in first.splitlines() if "git show" in line]
        self.assertEqual(len(set(shown)), 3)
        self.assertLessEqual(set(shown), set(landed))
        self.assertEqual(self.run_cli("sample", "99")[1].count("git show"), 6)


if __name__ == "__main__":
    unittest.main()
