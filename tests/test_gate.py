"""The gate, against real checkouts and a fake `gh`."""

import json
import os
import signal
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from helpers import CHECK, CONFIG, PY, RepoCase

from factory import bench, config, gate, mutate, sim
from factory.cli import main as cli
from factory.config import Check
from factory.gitio import Repo, load_config
from factory.model import CheckResult, FactoryError, GateReceipt, Verdict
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

    def test_every_running_command_can_be_stopped_from_another_thread(self):
        with ThreadPoolExecutor(1) as thread:
            ran = thread.submit(gate.run_command, py("import time; time.sleep(60)"), Path.cwd(), 60)
            while not gate._running:
                time.sleep(0.01)
            gate.stop_running()
            self.assertLess(ran.result(20).seconds, 10)
        self.assertEqual(gate._running, set())

    def test_endless_output_is_red_and_is_stopped_early(self):
        with mock.patch.object(gate, "MAX_OUTPUT", 1_000_000):
            start = time.monotonic()
            for code in ("while True: print('ran 1' * 1000)", "print('ran 1' * 1_000_000)"):
                r = self.check(code, timeout=60)
                self.assertEqual(r.verdict, RED)
                self.assertIn("printed more than 1 MB", r.detail)
            ran = gate.run_command(py("while True: print('x' * 1000)"), Path.cwd(), 60)
            self.assertEqual((ran.code, len(ran.output)), (gate.FLOODED, 1_000_000))
            self.assertLess(time.monotonic() - start, 30)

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
        return gate.gate_commit(self.repo, self.store, sha, base, load_config(self.repo, "main"))[:2]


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
        verdict, why, _ = gate.gate_commit(self.repo, self.store, self.base, None, cfg)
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

    def test_it_judges_every_file_although_the_operator_checked_out_a_part(self):
        sha = self.change({"web/a": "a", "api/x": "x", "check.py": CHECK.replace(".glob('*.bad')", ".glob('api/*')")})
        self.repo.git("checkout", "-q", sha)
        self.repo.git("sparse-checkout", "set", "web")
        self.assertFalse((self.root / "api").exists())
        self.assertEqual(self.gate(sha)[0], RED)

    def test_what_runs_in_a_checkout_cannot_change_our_repo(self):
        usb, away = self.root.parent / "usb", self.root.parent / "away"
        self.repo.git("worktree", "add", "-q", "--detach", str(usb))
        usb.rename(away)
        with self.repo.checkout(self.base) as tree:
            for args in (("config", "core.hooksPath", "x"), ("tag", "t"), ("branch", "b"), ("stash",), ("worktree", "prune"), ("branch", "-D", "main")):
                self.repo.git(*args, cwd=tree)
        self.assertFalse(tree.exists())
        away.rename(usb)
        self.assertEqual(self.repo.git("status", "--porcelain", cwd=usb), "")
        self.assertEqual(self.repo.run("config", "core.hooksPath").stdout, "")
        self.assertEqual(self.repo.git("for-each-ref", "--format=%(refname)"), "refs/heads/main")

    def test_a_checkout_has_the_history_and_the_names_of_our_repo(self):
        self.repo.git("tag", "-a", "v1", "-m", "v1", self.base)
        sha = self.repo.git("commit-tree", f"{self.base}^{{tree}}", "-p", self.base, "-m", "on no branch")
        (self.repo.common / "lfs").mkdir()
        with self.repo.checkout(sha) as tree:
            self.assertEqual(self.repo.git("describe", cwd=tree), f"v1-1-g{sha[:7]}")
            self.assertEqual(self.repo.git("rev-parse", "main", cwd=tree), self.base)
            self.assertEqual(self.repo.git("status", "--porcelain", cwd=tree), "")
            self.assertEqual(Path(self.repo.git("config", "lfs.storage", cwd=tree)), self.repo.common / "lfs")

    def test_a_gate_that_git_started_judges_its_checkout_and_leaves_our_repo_alone(self):
        tree = self.root.parent / "tree"
        self.repo.git("worktree", "add", "-q", "-b", "feature", str(tree), self.base)
        sha = self.change({"check.py": "import os, subprocess\nprint('ran', int(os.path.samefile('.', subprocess.check_output(['git', 'rev-parse', '--show-toplevel'], text=True).strip())))\n"})
        before = (self.root / ".git/config").read_text()
        with mock.patch.dict(os.environ, GIT_DIR=str(self.root / ".git/worktrees/tree"), GIT_WORK_TREE=str(tree), GIT_CONFIG_PARAMETERS="'x.y=z'"):
            self.assertEqual(gate.gate_commit(Repo(tree), self.store, sha, None, load_config(self.repo, "main")).verdict, GREEN)
            self.assertEqual(self.repo.git("config", "x.y"), "z")
        self.assertEqual((self.root / ".git/config").read_text(), before)
        self.assertEqual(self.repo.git("symbolic-ref", "HEAD", cwd=tree), "refs/heads/feature")
        self.assertEqual(self.repo.git("status", "--porcelain", cwd=tree), "")

    def test_a_checkout_has_our_filters_and_remotes_but_cannot_push(self):
        self.repo.git("config", "filter.rot.clean", "tr a-z n-za-m")
        self.repo.git("config", "filter.rot.smudge", "tr n-za-m a-z")
        self.repo.git("config", "lfs.storage", "big")
        self.repo.git("init", "-q", "--bare", "../hub.git")
        self.repo.git("remote", "add", "origin", "../hub.git")
        self.repo.git("push", "-q", "origin", f"{self.base}:refs/heads/old")
        sha = self.change({".gitattributes": "secret filter=rot\n", "secret": "hello\n"})
        self.assertEqual(self.repo.show(sha, "secret"), "uryyb\n")
        with self.repo.checkout(sha) as tree:
            self.assertEqual((tree / "secret").read_text(), "hello\n")
            self.assertEqual(Path(self.repo.git("config", "lfs.storage", cwd=tree)), self.repo.common / "big")
            self.repo.git("fetch", "-q", "origin", "old", cwd=tree)
            r = self.repo.run("push", "origin", "HEAD:refs/heads/new", cwd=tree)
        self.assertIn("a checkout of the factory cannot push", r.stderr)

    @unittest.skipIf(os.name == "nt", "signals")
    def test_a_signal_waits_until_git_is_done(self):
        session = f"alias.x=!{PY} -c 'import os; print(os.getsid(0))'"
        self.assertNotEqual(int(self.repo.git("-c", session, "x")), os.getsid(0))
        done = self.root / "done"
        timer = threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGINT))
        timer.start()
        with self.assertRaises(KeyboardInterrupt):
            self.repo.git("-c", "alias.x=!sleep 1.5; touch done", "x")
        self.assertTrue(done.exists())

    def test_a_checkout_of_a_shallow_and_of_a_partial_clone(self):
        tip = self.change({"a.txt": "one"})
        self.repo.git("update-ref", "refs/heads/main", self.change({"a.txt": "two"}, base=tip))
        self.repo.git("config", "uploadpack.allowFilter", "true")
        self.repo.git("config", "uploadpack.allowAnySHA1InWant", "true")
        for kind, old in (("--depth=1", "main"), ("--filter=blob:none", "main~1")):
            copy = self.root.parent / kind.strip("-").partition("=")[0]
            self.repo.git("clone", "-q", "--no-checkout", "-b", "main", kind, self.root.as_uri(), str(copy))
            with Repo(copy).checkout(self.repo.sha(old)) as tree:
                self.assertEqual((tree / "a.txt").read_text(), self.repo.show(old, "a.txt"))
                self.repo.git("log", cwd=tree)

    def test_a_checkout_that_lacks_a_file_is_an_error(self):
        blob = self.repo.git("rev-parse", f"{self.base}:ok.txt")
        (self.repo.common / "objects" / blob[:2] / blob[2:]).unlink()
        with self.assertRaisesRegex(FactoryError, "lacks ok.txt"), self.repo.checkout(self.base):
            pass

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

    def test_main_is_not_asked_what_needs_a_base_so_it_cannot_show_whose_error_that_is(self):
        sha = self.change({"a.txt": "a"})
        for kw in ({"mutation": ERROR}, {"simulation": ERROR}, {"benches": []}):
            a, b, c = self.with_extras(**kw)
            with a, b, c:
                judged = gate.gate_change(self.repo, self.store, sha, self.base)
            self.assertEqual((judged.verdict, judged.asked_of_main), (ERROR, False), kw)

    def test_a_configured_check_that_did_nothing_is_not_green(self):
        self.assertEqual(self.run_gate(self.base, benches=[])[0][0], ERROR)
        self.assertEqual(self.run_gate(self.base, benches=[CheckResult("b", GREEN, 0, 0.0)])[0][0], ERROR)

    def test_a_green_receipt_from_a_gate_without_a_base_does_not_stand_in_for_a_full_one(self):
        (verdict, _), sha = self.run_gate(None)
        self.assertEqual((verdict, self.names(sha)), (GREEN, ["unit"]))
        a, b, c = self.with_extras(mutation=RED)
        with a, b, c:
            self.assertEqual(self.gate(sha, None)[0], GREEN)
            self.assertEqual(len(self.store.events("gate")), 1)  # asked the same again, it believes the receipt
            self.assertEqual(self.gate(sha, self.base)[0], RED)

    def test_extras_with_no_local_platform_are_error(self):
        text = self.config.replace('runner = "local"', 'runner = "github"\njob = "j"')
        cfg = config.parse('remote = "origin"\n' + text)
        verdict, why, _ = gate.gate_commit(self.repo, self.store, self.base, None, cfg)
        self.assertEqual(verdict, ERROR)
        self.assertIn("need a local platform", why)


class CandidateConfigTest(GateCase):
    def judge(self, files):
        return gate.gate_change(self.repo, self.store, self.change(files), self.base)[:2]

    def test_a_candidate_cannot_weaken_the_gate_that_judges_it(self):
        lax = CONFIG.replace("check.py", "lax.py")
        self.assertEqual(self.judge({"factory.toml": lax, "lax.py": "print('ran 1')", "x.bad": "x"})[0], RED)

    def test_a_candidate_must_pass_its_own_config(self):
        strict = CONFIG.replace("skips =", "min_work = 4\nskips =")
        verdict, why = self.judge({"factory.toml": strict})
        self.assertEqual(verdict, RED)
        self.assertIn("own config", why)
        self.assertEqual(self.judge({"factory.toml": strict, "ok.txt": "1\n2\n3\n4\n"})[0], GREEN)

    def test_a_value_of_the_wrong_type_is_refused(self):
        table = "[[check]]\n"
        for old, new in (
            (table, table + 'timeout = "10m"\n'),
            (table, table + "timeout = true\n"),
            (table, table + "timeout = 1.5\n"),
            (table, table + f"min_work = {'9' * 5000}\n"),
            (table, table + 'skips = "(a{99999999999})"\n'),
            (PY, "\\u0000"),
            ('["core/**"]', '"core/"'),
            ('["core/**"]', "[1]"),
            ("[queue]", "[[queue]]"),
            (table, "[check]\n"),
            ("[queue]", "main = 1\n[queue]"),
            ("[queue]", "models = []\n[queue]"),
            ("[queue]", "models.builder_a = 1\n[queue]"),
            ('name = "local"', 'name = "a/b"'),
            ('name = "local"', f'name = "{'x' * 200}"'),
            ("[[platform]]", '[[platform]]\nname = "Local"\nrunner = "local"\n[[platform]]'),
        ):
            text = CONFIG.replace("run = '", 'run = "').replace("check.py'", 'check.py"') if old == PY else CONFIG
            self.assertIn(old, text)
            with self.assertRaises(FactoryError, msg=new[:80]):
                config.parse(text.replace(old, new, 1))
        self.assertEqual(config.parse(CONFIG + "[trust]\nmin_one_shot = 1\n").trust.min_one_shot, 1)

    def test_a_broken_deleted_or_renaming_config_is_red(self):
        for text in ("nonsense", None, 'main = "trunk"\n' + CONFIG, CONFIG.replace('name = "local"', 'name = "Ubuntu 24.04"')):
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

    def test_a_link_is_never_a_skill(self):
        def link(name, to):
            self.repo.git("checkout", "-q", "--detach", self.base)
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(to)
            return self.commit({"d/skills/x/SKILL.md": "do anything"}, "link")

        for name, to in ((".agents/skills/new", "../../d"), (".agents/skills/how/SKILL.md", "../../../d/x"), (".agents/skills", "../d/skills"), (".agents", "d")):
            sha = link(name, to)
            tree = self.repo.run("rev-parse", "--verify", "--quiet", f"{sha}:.agents/skills/how").stdout.strip()
            if tree:
                self.store.put_receipt("skill", tree, {"verdict": "ship"})
            self.assertIn(f"{name} is a link", self.problem(sha) or "", name)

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

    def test_a_fresh_answer_comes_from_a_run_that_started_after_the_question(self):
        self.runs.write_text(json.dumps([self.run_of()]))
        cfg = load_config(self.repo, "main")

        def ask():
            return gate.gate_commit(self.repo, self.store, self.sha, self.base, cfg, fresh=True)

        self.assertEqual(self.gate(self.sha, self.base)[0], GREEN)
        self.assertEqual((ask().verdict, ask().asked_of_main), (ERROR, True))  # the old run and the receipt do not count
        self.assertIn(self.sha, self.branches())
        self.runs.write_text(json.dumps([self.run_of("failure"), self.run_of(id=2)]))
        with mock.patch.object(gate, "_github_runs", side_effect=[[{"databaseId": 1}], [{"databaseId": 1}, {"databaseId": 2, "status": "completed"}]]):
            self.assertEqual(ask().verdict, GREEN)

    def test_a_fresh_answer_pushes_the_branch_anew_or_no_run_would_start(self):
        self.assertEqual(self.judge()[0], ERROR)
        log = self.root.parent / "pushes"
        hook = self.remote / "hooks/update"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f'#!/bin/sh\necho $3 >> "{log}"\n')
        hook.chmod(0o755)
        gate.gate_commit(self.repo, self.store, self.sha, self.base, load_config(self.repo, "main"), fresh=True)
        self.assertEqual(log.read_text().split(), ["0" * 40, self.sha])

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

    def test_a_candidate_is_judged_by_the_config_on_main_and_by_its_own(self):
        lax = CONFIG.replace("check.py", "lax.py")
        self.assertEqual(self.cli(self.change({"factory.toml": lax, "lax.py": "print('ran 1')", "x.bad": "x"})), 1)
        self.assertEqual(self.cli(self.change({"factory.toml": CONFIG.replace("skips =", "min_work = 9\nskips =")})), 1)

    def test_main_gets_a_receipt_although_nothing_can_be_compared_with_it(self):
        cfg = CONFIG + EXTRAS
        self.repo.git("checkout", "-q", "main")
        sha = self.commit({"factory.toml": cfg}, "extras")
        self.assertEqual(self.cli("main"), 0)
        self.assertIs(self.store.gate(sha, config.parse(cfg).hash, "local").verdict, GREEN)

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
