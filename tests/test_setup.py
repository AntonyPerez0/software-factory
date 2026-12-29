import contextlib
import io
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from helpers import CONFIG, RepoCase

from factory import queue, setup
from factory.cli import main
from factory.config import parse
from factory.gate import run_check
from factory.model import FactoryError, Verdict

SKILL_NAMES = {"code-review", "create-skill", "design-principles", "empirical-research", "perf-analysis", "prioritization", "project-goals"}


class Init(RepoCase):
    def setUp(self):
        super().setUp()
        self.repo.git("checkout", "-q", "main")

    def cli(self, *argv, cwd=None):
        out = io.StringIO()
        with contextlib.chdir(cwd or self.root), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(list(argv))
        return code, out.getvalue()

    def fresh(self):
        self.commit({"factory.toml": None}, "no factory yet")

    def test_a_fresh_repo_gets_the_whole_kit(self):
        self.fresh()
        (self.root / "docs").mkdir()
        code, out = self.cli("init", cwd=self.root / "docs")
        self.assertEqual(code, 0, out)
        for folder in (".agents/skills", ".claude/skills"):
            self.assertEqual({p.name for p in (self.root / folder).iterdir() if p.is_dir()}, SKILL_NAMES)
        for name in (".agents/projects/coordinator.md", ".agents/skills/THIRD_PARTY.md", ".github/workflows/gate.yml", "AGENTS.md"):
            self.assertTrue((self.root / name).is_file(), name)
        self.assertEqual((self.root / "CLAUDE.md").read_text(encoding="utf-8"), "@AGENTS.md\n")
        cfg = parse((self.root / "factory.toml").read_text(encoding="utf-8"))
        self.assertEqual(([p.name for p in cfg.platforms], cfg.remote, len(cfg.models)), (["local"], None, 4))
        self.assertEqual(self.cli("skill", "lint"), (0, "linted 7 skills\n"))
        for junk in ("__pycache__/a.pyc", "web/node_modules/x/index.js"):
            self.assertTrue(self.repo.ok("check-ignore", "-q", junk), junk)

    def test_the_first_check_is_red_until_someone_edits_it(self):
        cfg = parse(setup.config_text("main", None))
        self.assertIs(run_check(cfg.checks[0], self.root).verdict, Verdict.RED)

    def test_a_remote_adds_the_three_ci_platforms_named_in_the_workflow(self):
        self.fresh()
        self.assertEqual(self.cli("init", "--remote", "up")[0], 2)
        self.assertFalse((self.root / "factory.toml").exists())
        self.repo.git("remote", "add", "up", "https://example.com/x.git")
        self.assertEqual(self.cli("init", "--remote", "up")[0], 0)
        cfg = parse((self.root / "factory.toml").read_text(encoding="utf-8"))
        self.assertEqual((cfg.remote, [p.job for p in cfg.platforms]), ("up", ["", "gate-linux", "gate-macos", "gate-windows"]))
        workflow = (self.root / ".github/workflows/gate.yml").read_text(encoding="utf-8")
        for p in cfg.platforms[1:]:
            self.assertIn(f"os: {p.name},", workflow)

    def test_nothing_is_overwritten(self):
        mine = {".gitignore": "*.log\n", "AGENTS.md": "mine\n", "CLAUDE.md": "mine\n", ".agents/skills/code-review/SKILL.md": "mine\n", ".claude/skills/own/SKILL.md": "mine\n"}
        self.commit(mine, "mine")
        code, out = self.cli("init")
        self.assertEqual(code, 0)
        for name, text in {**mine, "factory.toml": CONFIG}.items():
            self.assertEqual((self.root / name).read_text(encoding="utf-8"), text)
            self.assertIn(f"skipped  {'.claude/skills' if name.startswith('.claude') else name} ", out)
        self.assertIn(setup.AGENTS_LINE, out)
        self.assertIn("@AGENTS.md", out)
        self.assertTrue((self.root / ".agents/skills/perf-analysis/SKILL.md").exists())

    def test_running_twice_changes_nothing(self):
        self.fresh()
        self.assertIn("Next:", self.cli("init")[1])
        code, out = self.cli("init")
        self.assertEqual(code, 0)
        self.assertNotRegex(out, "wrote|Add this line|Next:")

    def test_the_main_branch_keeps_its_name(self):
        self.fresh()
        self.repo.git("branch", "-m", "main", "trunk")
        self.cli("init")
        self.assertEqual(parse((self.root / "factory.toml").read_text(encoding="utf-8")).main, "trunk")

    def test_the_workflow_stops_without_a_package_source(self):
        text = (setup.kit() / ".github/workflows/gate.yml").read_text(encoding="utf-8")
        script = "\n".join(line[10:] for line in text.split("run: |\n")[1].split("\n      #")[0].splitlines())
        r = subprocess.run([shutil.which("bash"), "-e", "-c", script], env={**os.environ, "FACTORY_SOURCE": "", "PATH": "nowhere"}, capture_output=True, text=True)
        self.assertEqual((r.returncode, "FACTORY_SOURCE is not set" in r.stdout), (1, True))


class Doctor(RepoCase):
    config = CONFIG

    def setUp(self):
        super().setUp()
        self.repo.git("checkout", "-q", "main")

    def report(self):
        return {what: (status, detail) for status, what, detail in setup.doctor(self.repo)}

    def status(self, what):
        return self.report()[what][0]

    def test_a_bare_config_enforces_little(self):
        report = self.report()
        self.assertEqual(report.pop("config on main")[0], "ok")
        self.assertEqual(report.pop("remote protection")[0], "not checked")
        self.assertEqual({status for status, _ in report.values()}, {"MISSING"})

    def test_the_hook_must_actually_refuse(self):
        before = self.repo.sha("main")
        self.assertEqual(self.status("hook"), "MISSING")
        path = queue.arm(self.repo)
        self.assertEqual(self.status("hook"), "ok")
        path.write_text("#!/bin/sh\n# factory: only the merge queue moves main\nexit 0\n", encoding="utf-8")
        self.assertEqual(self.status("hook"), "MISSING")
        path.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        self.assertEqual(self.status("hook"), "MISSING")
        path.unlink()
        self.assertEqual(self.repo.sha("main"), before)

    def test_a_config_that_is_not_on_main_is_said_first(self):
        self.commit({"factory.toml": None}, "x")
        with self.assertRaisesRegex(FactoryError, "factory init"):
            self.report()
        (self.root / "factory.toml").write_text(CONFIG, encoding="utf-8")
        self.assertEqual(next(setup.doctor(self.repo))[:2], ("MISSING", "config on main"))

    def test_optional_sections_are_seen(self):
        extra = '\n[mutation]\ntest = "x"\nfiles = ["a"]\n[sim]\nrun = "x {seed}"\n[[bench]]\nname = "b"\nrun = "x"\n[[check]]\nname = "plan-proof"\nrun = "x"\nwork = "(1)"\n'
        self.commit({"factory.toml": CONFIG + extra}, "x")
        report = self.report()
        self.assertEqual([report[w][0] for w in ("mutation", "simulation", "benchmarks", "proof")], ["ok"] * 4)

    def test_platforms(self):
        with mock.patch.object(setup.platform, "system", return_value="Linux"):
            self.assertIn("not gated: macos, windows", self.report()["platforms"][1])
            jobs = "".join(f'\n[[platform]]\nname = "{n}"\nrunner = "github"\njob = "gate-{n}"\n' for n in ("macos", "windows"))
            self.commit({"factory.toml": 'remote = "origin"\n' + CONFIG + jobs}, "x")
            self.assertEqual(self.status("platforms"), "ok")

    def test_remote_protection_is_ok_only_when_github_says_so(self):
        self.commit({"factory.toml": 'remote = "origin"\n' + CONFIG}, "x")
        self.repo.git("remote", "add", "origin", "https://example.com/a/b.git")
        self.assertEqual(self.status("remote protection"), "not checked")
        self.repo.git("remote", "set-url", "origin", "git@github.com:a/b.git")
        for answers, expected in (
            ({".protected": "true", "length": "0"}, "ok"),
            ({".protected": "false", "length": "2"}, "ok"),
            ({".protected": "false", "length": "0"}, "MISSING"),
            ({".protected": "false", "length": None}, "not checked"),
            ({".protected": None, "length": None}, "not checked"),
        ):
            asked = []
            with mock.patch.object(setup, "_gh", lambda repo, path, query: asked.append(path) or answers[query]):
                self.assertEqual(self.status("remote protection"), expected, answers)
            self.assertEqual(asked, ["repos/a/b/branches/main", "repos/a/b/rules/branches/main"])

    def test_models(self):
        def models(*names):
            slots = zip(("builder_a", "builder_b", "reviewer_1", "reviewer_2"), names)
            return CONFIG + "".join(f"\n[models.{s}]\nname = '{n}'\ncmd = ['{sys.executable}']\n" for s, n in slots)

        self.commit({"factory.toml": models("claude-a", "claude-b", "gpt-1", "house-model")}, "x")
        report = self.report()
        self.assertEqual((report["models"][0], report["vendors"][0]), ("ok", "MISSING"))
        self.assertTrue(report["vendors"][1].startswith("3 of 4: Anthropic, OpenAI, unknown (house-model)"))
        self.commit({"factory.toml": models("claude-a", "gemini-b", "gpt-1", "grok").replace(f"cmd = ['{sys.executable}']", "cmd = ['no-such-agent']", 1)}, "x")
        report = self.report()
        self.assertEqual((report["models"][0], report["vendors"][0]), ("MISSING", "ok"))

    def test_a_copied_skill_folder_that_drifts_is_reported(self):
        with mock.patch.object(Path, "symlink_to", side_effect=OSError):
            self.assertIn(".claude/skills (copied)", setup.init(self.repo)[0])
        self.assertFalse((self.root / ".claude/skills").is_symlink())
        report = self.report()
        self.assertEqual((report["skill link"][0], report["skill budget"][0]), ("ok", "ok"))
        with open(self.root / ".agents/skills/code-review/SKILL.md", "a", encoding="utf-8") as f:
            f.write("more\n" * 70)
        report = self.report()
        self.assertEqual((report["skill link"][0], report["skill budget"][0]), ("MISSING", "MISSING"))

    def test_the_linked_skill_folder(self):
        setup.init(self.repo)
        self.assertEqual(self.status("skill link"), "ok")


if __name__ == "__main__":
    unittest.main()
