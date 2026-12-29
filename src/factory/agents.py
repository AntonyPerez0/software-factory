"""Run one agent CLI: prompt on stdin, text back, one `agent` event per run."""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from factory.config import Model
from factory.gate import _kill_tree
from factory.model import FactoryError

# Variables that would point an agent back at the repo the factory runs in.
_HIDDEN_ENV = ("OLDPWD", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
_live: set[subprocess.Popen] = set()


def stop_all() -> None:
    """Kill every agent this process started. They run in their own sessions, so Ctrl-C does not reach them."""
    for proc in list(_live):
        _kill_tree(proc)


def _parse(out: str) -> tuple[str, float | None, bool]:
    """Text, cost and error flag from `claude -p --output-format json`; plain text passes through."""
    try:
        data = json.loads(out)
    except ValueError:
        return out, None, False
    if not isinstance(data, dict) or "total_cost_usd" not in data:
        return out, None, False
    cost = data["total_cost_usd"]
    known = type(cost) in (int, float) and math.isfinite(cost) and cost >= 0
    return str(data.get("result", "")), cost if known else None, bool(data.get("is_error"))


def run_agent(store, model: Model, prompt: str, cwd: Path, timeout: int, role: str) -> str:
    env = {k: v for k, v in os.environ.items() if k not in _HIDDEN_ENV} | {"PWD": str(cwd), "FACTORY_AGENT": "1"}
    start = time.monotonic()
    # Files, not pipes: a grandchild that keeps a pipe open would block the read past the timeout.
    with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        stdin.write(prompt.encode("utf-8"))
        stdin.seek(0)
        problem, interrupted = "", None
        try:
            argv = [shutil.which(model.cmd[0]) or model.cmd[0], *model.cmd[1:]]
            proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=stdin, stdout=stdout, stderr=stderr, start_new_session=True)
        except OSError as e:
            problem = f"could not start: {e}"
        else:
            _live.add(proc)
            try:
                if code := proc.wait(timeout):
                    problem = f"exit {code}"
            except subprocess.TimeoutExpired:
                problem = f"timed out after {timeout}s"
            except KeyboardInterrupt as e:  # it did cost something, so it is recorded like any other run
                problem, interrupted = "was stopped", e
            finally:
                _kill_tree(proc)
                proc.wait()
                _live.discard(proc)
        stdout.seek(0)
        stderr.seek(0)
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
    text, cost, is_error = _parse(out)
    if problem.startswith("could not start"):
        cost = 0.0
    if is_error and not problem:
        problem = "reported an error"
    data = {"role": role, "model": model.name, "seconds": round(time.monotonic() - start, 1), "ok": not problem}
    store.emit("agent", **data, **({} if cost is None else {"cost_usd": cost}))
    if interrupted:
        raise interrupted
    if problem:
        raise FactoryError(f"{role} agent {problem}: {(err.strip() or text.strip())[-1000:]}")
    return text
