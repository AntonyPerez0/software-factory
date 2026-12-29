"""Thin git wrapper. The only place that runs git."""

from __future__ import annotations

import os
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from functools import cache
from pathlib import Path

from factory import config
from factory.model import FactoryError


class GitError(FactoryError):
    pass


@cache
def _repo_variables() -> frozenset[str]:
    names = subprocess.run(["git", "rev-parse", "--local-env-vars"], check=True, capture_output=True, text=True).stdout.split()
    return frozenset(n for n in names if not n.startswith("GIT_CONFIG"))  # those hold settings, such as credentials, and name no repo


def clean_env() -> dict[str, str]:
    """Our environment without what ties git to one repo. In a hook, an alias or `rebase -x` git exports GIT_DIR, and it beats `cwd`."""
    return {k: v for k, v in os.environ.items() if k not in _repo_variables()}


class Repo:
    def __init__(self, path: str | Path = "."):
        self.root = Path(path).resolve()
        common = Path(self.git("rev-parse", "--git-common-dir"))
        self.common = common if common.is_absolute() else (self.root / common).resolve()

    @property
    def state(self) -> Path:
        """Factory state. Shared by all worktrees and never committed."""
        return self.common / "factory"

    def run(self, *args: str, input: str | None = None, env: dict | None = None, cwd: Path | None = None):
        """Run git to its end, also when Ctrl-C or a signal arrives: a git that is killed leaves its lock and half its work behind.

        A signal interrupts only the main thread, and leaving the `with` waits for the other one."""
        with ThreadPoolExecutor(1) as thread:
            return thread.submit(
                subprocess.run,
                ["git", *args],
                cwd=cwd or self.root,
                input=input,
                env={**clean_env(), "LC_ALL": "C", **(env or {})},
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            ).result()

    def git(self, *args: str, **kw) -> str:
        r = self.run(*args, **kw)
        if r.returncode:
            raise GitError(f"git {' '.join(args[:3])} failed: {(r.stderr or r.stdout).strip()}")
        return r.stdout.strip()

    def ok(self, *args: str, **kw) -> bool:
        return self.run(*args, **kw).returncode == 0

    def sha(self, rev: str) -> str:
        return self.git("rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")

    def show(self, rev: str, path: str) -> str | None:
        r = self.run("show", f"{rev}:{path}")
        return r.stdout if r.returncode == 0 else None

    def changed(self, base: str, head: str) -> list[str]:
        out = self.git("diff", "--name-only", "--no-renames", "-z", base, head)
        return [p for p in out.split("\0") if p]

    def is_ancestor(self, a: str, b: str) -> bool:
        return self.ok("merge-base", "--is-ancestor", a, b)

    @contextmanager
    def checkout(self, sha: str):
        """A clean detached checkout of exactly `sha`, removed on exit.

        It is a repo of its own that borrows our objects. A linked worktree would share our config, hooks, refs and
        sparse-checkout: what runs in it could change ours, and ours could hide files from it. `git clone --shared`
        would copy nothing from a shallow repo, and leaves out commits that no branch holds."""
        if self.ok("config", "--get-regexp", r"^(remote\..*\.promisor|extensions\.partialclone)$"):  # a partial clone
            self.git("rev-list", "--objects", "--no-walk", sha)  # fetches missing files, which the checkout could not
        with tempfile.TemporaryDirectory(prefix="work-", ignore_cleanup_errors=True) as tmp:
            tree = Path(tmp) / "src"
            form = self.git("rev-parse", "--show-object-format")
            self.git("init", "--quiet", "--template=", "-b", "unborn", f"--object-format={form}", str(tree), env={"GIT_DEFAULT_REF_FORMAT": "files"})
            own = tree / ".git"
            (own / "objects/info").mkdir(parents=True, exist_ok=True)
            (own / "objects/info/alternates").write_text(f"{(self.common / 'objects').as_posix()}\n", encoding="utf-8", newline="\n")
            (own / "packed-refs").write_text(self.run("show-ref").stdout, encoding="utf-8", newline="\n")
            if (self.common / "shallow").exists():
                (own / "shallow").write_bytes((self.common / "shallow").read_bytes())
            self._lend_config(tree)
            self.git("checkout", "--quiet", "--detach", sha, cwd=tree)
            if self.git("rev-parse", "HEAD", cwd=tree) != sha:
                raise GitError(f"checkout is not at {sha}")
            if gone := self.git("ls-files", "--deleted", cwd=tree):  # git leaves out a file whose object it lacks, and exits 0
                raise GitError(f"the checkout of {sha} lacks {gone.splitlines()[0]}")
            yield tree

    def _lend_config(self, tree: Path) -> None:
        """Give a checkout those of our settings that decide what its files hold: content filters, LFS, and where relative submodule URLs lead."""
        ours = self.run("config", "--null", "--get-regexp", r"^(filter|lfs)\.|^remote\..*\.url$").stdout
        for item in ("lfs.storage\nlfs", *filter(None, ours.split("\0"))):
            key, given, value = item.partition("\n")
            if key == "lfs.storage":
                value = (self.common / value).as_posix()
            elif key.startswith("remote."):
                if os.path.exists(self.root / value):
                    value = (self.root / value).resolve().as_posix()
                self.git("config", key.removesuffix("url") + "pushurl", "a checkout of the factory cannot push", cwd=tree)
            self.git("config", "--add", key, value if given else "true", cwd=tree)


def load_config(repo: Repo, rev: str) -> config.Config:
    """Read the config from a commit, never from the working tree."""
    text = repo.show(rev, config.CONFIG_PATH)
    if text is None:
        raise FactoryError(f"no {config.CONFIG_PATH} at {rev[:12]}; run `factory init`")
    return config.parse(text)


def main_branch(repo: Repo) -> str:
    """The branch the queue owns, as named by HEAD's config. If HEAD has none, the branch whose own config names it, or `main`."""
    if text := repo.show("HEAD", config.CONFIG_PATH):
        return config.parse(text).main
    found = []
    for branch in repo.git("for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads").splitlines():
        with suppress(FactoryError):
            if load_config(repo, f"refs/heads/{branch}").main == branch:
                found.append(branch)
    if len(found) > 1:
        raise FactoryError(f"{' and '.join(found)} each name themselves as main in {config.CONFIG_PATH}; check out the right one")
    return found[0] if found else "main"
