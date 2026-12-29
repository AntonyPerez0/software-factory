"""The gate, against real checkouts and a fake `gh`."""

import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import CHECK, CONFIG, PY, RepoCase

from factory import bench, config, gate, mutate, sim
from factory.cli import main as cli
from factory.config import Check
from factory.gitio import load_config
from factory.model import CheckResult, GateReceipt, Verdict
from factory.store import Store

GREEN, RED, ERROR = Verdict.GREEN, Verdict.RED, Verdict.ERROR
EXTRAS = """
[mutation]
test = "x"
files = ["*.py"]

[sim]
run = "x {seed}"

[[bench]]
name = "b"
run = "x"
"""


def py(code: str) -> str:
    return f'{PY} -c "{code}"'


class RunCheckTest(unittest.TestCase):
    def check(self, code, **kw):
        kw.setdefault("run", py(code))
        return gate.run_check(Check(name="c", work=r"ran (\S+)", skips=r"skipped (\d+)", **kw), Path.cwd())

    def test_green_reports_work(self):
        r = self.check("print('ran 1,200'); print('ran 3')")
        self.assertEqual((r.verdict, r.work), (GREEN, 1203))

    def test_nonzero_exit_is_red_with_output(self):
        r = self.check("print('ran 5'); print('boom'); raise SystemExit(3)")
        self.assertEqual(r.verdict, RED)
        self.assertIn("exit 3", r.detail)
        self.assertIn("boom", r.detail)

    def test_too_little_work_is_red(self):
        for code, least in (("print('ran 0')", 1), ("print('hello')", 1), ("print('ran 4')", 5)):
            self.assertEqual(self.check(code, min_work=least).verdict, RED, code)

    def test_skips_above_the_limit_are_red(self):
        code = "print('ran 5 skipped 1 skipped 1')"
        self.assertEqual(self.check(code, max_skips=1).verdict, RED)
        self.assertEqual(self.check(code, max_skips=2).verdict, GREEN)

    def test_uncountable_work_is_error(self):
        self.assertEqual(self.check("print('ran many')").verdict, ERROR)

    def test_missing_command_is_error(self):
        self.assertEqual(self.check("", run="no-such-command-here").verdict, ERROR)

    def test_timeout_is_red_and_kills_the_whole_tree(self):
        inner = f"import subprocess, time; print('ran 1', flush=True); p = subprocess.Popen([{sys.executable!r}, '-c', 'import time; time.sleep(60)']); print('pid', p.pid, flush=True); time.sleep(60)"
        start = time.monotonic()
        r = self.check(inner, timeout=1)
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(r.verdict, RED)
        self.assertIn("timed out", r.detail)
        self.assert_dead(int(r.detail.split("pid ")[1].split()[0]))

    def test_a_process_left_behind_does_not_outlive_the_check(self):
        inner = f"import subprocess; p = subprocess.Popen([{sys.executable!r}, '-c', 'import time; time.sleep(60)']); print('pid', p.pid)"
        ran = gate.run_command(py(inner), Path.cwd(), 20)
        self.assertLess(ran.seconds, 10)
        self.assert_dead(int(ran.output.split()[1]))

    def assert_dead(self, pid):
        if os.name == "nt":
            return
        for _ in range(100):
            state = Path(f"/proc/{pid}/stat")
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            if state.exists() and state.read_text().rpartition(")")[2].split()[0] == "Z":
                return  # dead, not yet reaped by init
            time.sleep(0.05)
        self.fail(f"{pid} is still alive")


class GateCase(RepoCase):
    def setUp(self):
        super().setUp()
        self.store = Store(self.repo)

    def gate(self, sha, base=None):
        return gate.gate_commit(self.repo, self.store, sha, base, load_config(self.repo, "main"))


class LocalTest(GateCase):
    def test_green_leaves_a_receipt_that_is_reused(self):
        self.assertEqual(self.gate(self.base), (GREEN, ""))
        cfg = load_config(self.repo, "main")
        self.assertEqual(self.store.gate(self.base, cfg.hash, "local").checks[0].work, 3)
        with mock.patch.object(gate, "gate_local", side_effect=AssertionError("ran again")):
            self.assertEqual(self.gate(self.base), (GREEN, ""))

    def test_red_says_why(self):
        verdict, why = self.gate(self.change({"x.bad": "x"}))
        self.assertEqual(verdict, RED)
        self.assertIn("local: unit: exit 1", why)

    def test_it_judges_the_commit_and_not_the_working_tree(self):
        (self.root / "x.bad").write_text("x")
        self.assertEqual(self.gate(self.base)[0], GREEN)

    def test_error_is_not_kept(self):
        cfg = config.parse(CONFIG.replace(f"{PY} check.py", "no-such-command-here"))
        verdict, why = gate.gate_commit(self.repo, self.store, self.base, None, cfg)
        self.assertEqual(verdict, ERROR)
        self.assertIn("not found", why)
        self.assertIsNone(self.store.gate(self.base, cfg.hash, "local"))

    def test_a_stored_error_is_never_believed(self):
        cfg = load_config(self.repo, "main")
        self.store.put_gate(GateReceipt(self.base, "local", cfg.hash, ERROR))
        self.assertEqual(self.gate(self.base)[0], GREEN)

    def test_a_crashing_gate_is_error(self):
        with mock.patch.object(gate, "gate_local", side_effect=OSError("disk full")):
            self.assertEqual(self.gate(self.base), (ERROR, "local: disk full"))

    def test_a_check_that_edits_tracked_files_is_red(self):
        sha = self.change({"check.py": CHECK.replace("import pathlib, sys", "import pathlib, sys; open('ok.txt', 'a').write('4')")})
        verdict, why = self.gate(sha)
        self.assertEqual(verdict, RED)
        self.assertIn("changed tracked files", why)

    def test_a_check_that_moves_head_is_red(self):
        move = "import subprocess; subprocess.run(['git', 'checkout', '-q', 'HEAD~1'], check=True)\n"
        verdict, why = self.gate(self.change({"check.py": move + CHECK}))
        self.assertEqual(verdict, RED)
        self.assertIn("moved HEAD", why)

    def test_checks_stop_at_the_first_failure(self):
        second = f'[[check]]\nname = "second"\nrun = "{sys.executable} -c pass"\nwork = "(1)"\n[[platform]]'
        cfg = config.parse(CONFIG.replace("[[platform]]", second))
        r = gate.gate_local(self.repo, self.store, self.change({"x.bad": "x"}), None, cfg, "local")
        self.assertEqual([c.name for c in r.checks], ["unit"])


class ExtrasTest(GateCase):
    config = CONFIG + EXTRAS

    def with_extras(self, mutation=GREEN, simulation=GREEN, benches=None):
        benches = [CheckResult("b", GREEN, 1, 0.0)] if benches is None else benches
        return (
            mock.patch.object(mutate, "mutation_check", return_value=CheckResult("mutation", mutation, 1, 0.0), create=True),
            mock.patch.object(sim, "sim_check", return_value=CheckResult("sim", simulation, 1, 0.0), create=True),
            mock.patch.object(bench, "bench_checks", return_value=benches, create=True),
        )

    def run_gate(self, base, **kw):
        sha = self.change({"a.txt": "a"})
        a, b, c = self.with_extras(**kw)
        with a, b, c:
            return self.gate(sha, base), sha

    def names(self, sha):
        r = self.store.gate(sha, load_config(self.repo, "main").hash, "local")
        return r and [c.name for c in r.checks]

    def test_they_run_after_the_checks_when_there_is_a_base(self):
        (verdict, _), sha = self.run_gate(self.base)
        self.assertEqual((verdict, self.names(sha)), (GREEN, ["unit", "mutation", "sim", "b"]))

    def test_each_of_them_can_turn_the_gate_red(self):
        for kw in ({"mutation": RED}, {"simulation": RED}, {"benches": [CheckResult("b", RED, 1, 0.0)]}):
            self.assertEqual(self.run_gate(self.base, **kw)[0][0], RED, kw)

    def test_a_configured_check_that_did_nothing_is_not_green(self):
        self.assertEqual(self.run_gate(self.base, benches=[])[0][0], ERROR)
        self.assertEqual(self.run_gate(self.base, benches=[CheckResult("b", GREEN, 0, 0.0)])[0][0], ERROR)

    def test_a_gate_without_a_base_leaves_no_receipt_that_could_stand_in_for_a_full_one(self):
        (verdict, _), sha = self.run_gate(None)
        self.assertEqual((verdict, self.names(sha)), (GREEN, None))

    def test_extras_with_no_local_platform_are_error(self):
        text = self.config.replace('runner = "local"', 'runner = "github"\njob = "j"')
        cfg = config.parse('remote = "origin"\n' + text)
        verdict, why = gate.gate_commit(self.repo, self.store, self.base, None, cfg)
        self.assertEqual(verdict, ERROR)
        self.assertIn("need a local platform", why)


class CandidateConfigTest(GateCase):
    def judge(self, files):
        return gate.gate_change(self.repo, self.store, self.change(files), self.base)

    def test_a_candidate_cannot_weaken_the_gate_that_judges_it(self):
        lax = CONFIG.replace("check.py", "lax.py")
        self.assertEqual(self.judge({"factory.toml": lax, "lax.py": "print('ran 1')", "x.bad": "x"})[0], RED)

    def test_a_candidate_must_pass_its_own_config(self):
        strict = CONFIG.replace("skips =", "min_work = 4\nskips =")
        verdict, why = self.judge({"factory.toml": strict})
        self.assertEqual(verdict, RED)
        self.assertIn("own config", why)
        self.assertEqual(self.judge({"factory.toml": strict, "ok.txt": "1\n2\n3\n4\n"})[0], GREEN)

    def test_a_broken_deleted_or_renaming_config_is_red(self):
        for text in ("nonsense", None, 'main = "trunk"\n' + CONFIG):
            self.assertEqual(self.judge({"factory.toml": text})[0], RED, text)


class SkillTest(GateCase):
    def problem(self, sha, base=None):
        return gate.skill_problem(self.repo, self.store, base or self.base, sha)

    def test_only_a_ship_receipt_for_the_exact_tree_will_do(self):
        path = ".agents/skills/how/SKILL.md"
        one = self.change({path: "one"})
        self.assertIn("how", self.problem(one))
        tree = self.repo.git("rev-parse", f"{one}:.agents/skills/how")
        self.store.put_receipt("skill", tree, {"verdict": "hold"})
        self.assertIsNotNone(self.problem(one))
        self.store.put_receipt("skill", tree, {"verdict": "ship"})
        self.assertIsNone(self.problem(one))
        two = self.change({path: "two"}, base=one)
        self.assertIsNotNone(self.problem(two, one))
        self.assertIsNone(self.problem(self.change({path: None}, base=one), one))

    def test_other_files_need_none(self):
        self.assertIsNone(self.problem(self.change({"a.txt": "a", ".agents/skills/README.md": "x"})))


FAKE_GH = f"""#!{sys.executable}
import json, os, pathlib, sys
runs = json.loads(pathlib.Path(os.environ["FAKE_GH"]).read_text())
if sys.argv[1:3] == ["run", "list"]:
    print(json.dumps([{{k: r[k] for k in ("databaseId", "headSha", "status")}} for r in runs]))
elif sys.argv[1:3] == ["run", "view"]:
    print(json.dumps({{"jobs": next(r["jobs"] for r in runs if str(r["databaseId"]) == sys.argv[3])}}))
else:
    sys.exit(9)
"""


@unittest.skipIf(os.name == "nt", "the fake gh is a script with a shebang")
class GithubTest(GateCase):
    config = 'remote = "origin"\n' + CONFIG.replace('runner = "local"', 'runner = "github"\njob = "gate"')

    def setUp(self):
        super().setUp()
        tmp = self.root.parent
        self.remote = tmp / "remote.git"
        self.repo.git("init", "-q", "--bare", str(self.remote))
        self.repo.git("remote", "add", "origin", str(self.remote))
        (tmp / "bin").mkdir()
        (tmp / "bin" / "gh").write_text(FAKE_GH)
        (tmp / "bin" / "gh").chmod(0o755)
        self.runs = tmp / "runs.json"
        self.sha = self.change({"a.txt": "a"})
        env = {"PATH": f"{tmp / 'bin'}{os.pathsep}{os.environ['PATH']}", "FAKE_GH": str(self.runs)}
        for patch in (
            mock.patch.dict(os.environ, env),
            mock.patch.object(gate, "POLL_SECONDS", 0.01),
            mock.patch.object(gate, "DEADLINE_SECONDS", 0.4),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def judge(self, *runs):
        self.runs.write_text(json.dumps(runs))
        return self.gate(self.sha, self.base)

    def run_of(self, conclusion="success", sha=None, id=1, name="gate", status="completed"):
        jobs = [{"name": "lint", "status": "completed", "conclusion": "success"}]
        jobs.append({"name": name, "status": status, "conclusion": conclusion})
        return {"databaseId": id, "headSha": sha or self.sha, "status": status, "jobs": jobs}

    def branches(self):
        return self.repo.git("ls-remote", "origin")

    def test_success_is_green_and_the_branch_is_removed(self):
        self.assertEqual(self.judge(self.run_of()), (GREEN, ""))
        self.assertEqual(self.branches(), "")

    def test_failure_is_red(self):
        self.assertEqual(self.judge(self.run_of("failure"))[0], RED)

    def test_skipped_and_cancelled_are_error(self):
        for conclusion in ("skipped", "cancelled", "neutral", "timed_out"):
            verdict, why = self.judge(self.run_of(conclusion))
            self.assertEqual(verdict, ERROR)
            self.assertIn(conclusion, why)

    def test_a_missing_job_is_error(self):
        verdict, why = self.judge(self.run_of(name="other"))
        self.assertEqual(verdict, ERROR)
        self.assertIn("no job named 'gate'", why)

    def test_a_run_of_another_sha_does_not_count(self):
        verdict, why = self.judge(self.run_of(sha=self.base))
        self.assertEqual(verdict, ERROR)
        self.assertIn("no finished run", why)

    def test_a_run_that_never_appears_or_never_ends_is_error(self):
        self.assertEqual(self.judge()[0], ERROR)
        self.assertEqual(self.judge(self.run_of("", status="in_progress"))[0], ERROR)
        self.assertIn(self.sha, self.branches())

    def test_every_run_of_the_job_must_succeed(self):
        self.assertEqual(self.judge(self.run_of(), self.run_of("cancelled", id=2))[0], ERROR)
        self.assertEqual(self.judge(self.run_of(), self.run_of("failure", id=2))[0], RED)

    def test_a_failing_gh_is_error(self):
        self.runs.write_text("not json")
        verdict, why = self.gate(self.sha, self.base)
        self.assertEqual(verdict, ERROR)
        self.assertIn("gh run list failed", why)

    def test_a_push_that_fails_is_error(self):
        self.repo.git("remote", "set-url", "origin", str(self.remote) + "-gone")
        self.assertEqual(self.judge(self.run_of())[0], ERROR)

    def test_the_sha_is_pushed_for_ci_to_find(self):
        self.judge(self.run_of("cancelled"))
        self.assertEqual(self.branches(), f"{self.sha}\trefs/heads/factory/gate/{self.sha}")


class CommandTest(GateCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)

    def cli(self, *args):
        with mock.patch("builtins.print"):
            return cli(["gate", *args])

    def test_exit_codes(self):
        self.assertEqual(self.cli(), 0)
        self.assertEqual(self.cli(self.change({"x.bad": "x"})), 1)
        self.assertEqual(self.cli("--platform", "nope"), 2)

    def test_it_judges_again_and_replaces_the_receipt(self):
        cfg = load_config(self.repo, "main")
        self.store.put_gate(GateReceipt(self.base, "local", cfg.hash, RED))
        self.assertEqual(self.cli("main"), 0)
        self.assertEqual(self.store.gate(self.base, cfg.hash, "local").verdict, GREEN)

    def test_checks_only_judges_this_checkout_and_leaves_no_receipt(self):
        self.repo.git("checkout", "-q", "--detach", self.change({"x.bad": "x", "sub/a": "a"}))
        os.chdir(self.root / "sub")
        self.assertEqual(self.cli("--checks-only"), 1)
        self.assertEqual(self.store.receipts("gate"), [])

    def test_checks_only_refuses_a_checkout_that_is_not_the_commit(self):
        self.assertEqual(self.cli("--checks-only", self.change({"a": "a"})), 2)
        (self.root / "ok.txt").write_text("1\n")
        self.assertEqual(self.cli("--checks-only"), 2)


if __name__ == "__main__":
    unittest.main()
