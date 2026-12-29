"""Plant small bugs on changed lines. The tests must notice each one."""

from __future__ import annotations

import functools
import io
import itertools
import os
import random
import re
import time
import tokenize
import warnings
from bisect import bisect_right
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from factory.config import Mutation, matches
from factory.model import CheckResult, Verdict

COMMENT, STRING = " ", "\0"  # masks: comments become spaces, string contents become NULs

SLASHES, BLOCK = r"//[^\n]*", r"/\*.*?(?:\*/|\Z)"
HASH, DIRECTIVE = r"(?<![^\s;])#[^\n]*", r"(?m:^[ \t]*#[^\n]*)"
DOUBLE, SINGLE = r'"(?:\\.|[^"\\\n])*"', r"'(?:\\.|[^'\\\n])*'"
TRIPLE, BACKTICK, GO_RAW = r'""".*?"""', r"`(?:\\.|[^`\\])*`", r"`[^`]*`"
CPP_RAW = r'R"(?P<d>[^()\s]*)\(.*?\)(?P=d)"'
RUST_RAW, RUST_CHAR = r'\br(?P<h>#*)".*?"(?P=h)', r"'(?:\\.[^'\n]*|[^'\\\n])'"
JS_REGEX = r"(?P<keep>(?:[(,=:\[!&|?{};]|\breturn\b)\s*)/(?![/*])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/"

PY = (".py", ".pyi")
JS = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")
SCANNERS = {
    JS: (SLASHES, BLOCK, BACKTICK, DOUBLE, SINGLE, JS_REGEX),
    (".go",): (SLASHES, BLOCK, GO_RAW, DOUBLE, SINGLE),
    (".rs",): (SLASHES, BLOCK, DIRECTIVE, RUST_RAW, DOUBLE, RUST_CHAR),
    (".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".m", ".cs"): (SLASHES, BLOCK, DIRECTIVE, CPP_RAW, TRIPLE, DOUBLE, SINGLE),
    (".java", ".kt", ".scala", ".swift", ".dart"): (SLASHES, BLOCK, TRIPLE, DOUBLE, SINGLE),
    (".rb", ".ex", ".exs", ".jl", ".r", ".pl", ".sh"): (HASH, TRIPLE, DOUBLE, SINGLE),
}
# Nothing is planted in any other file: a bug in prose, JSON or CSS is one that no test can be asked to notice.
KNOWN = {*PY, *(suffix for suffixes in SCANNERS for suffix in suffixes)}

# (pattern, replacement). Group 1 is the text to replace when the pattern has a group.
COMMON = (
    (r"(?<![=!<>])==(?!=)", "!="),
    (r"!=(?!=)", "=="),
    (r"===", "!=="),
    (r"!==", "==="),
    (r"(?<!<)<=(?!>)", "<"),
    (r"(?<!>)>=", ">"),
    (r"(?<=[\s)])and(?=[\s(])", "or"),
    (r"(?<=[\s)])or(?=[\s(])", "and"),
    (r"&&", "||"),
    (r"\|\|", "&&"),
    (r"\btrue\b", "false"),
    (r"\bfalse\b", "true"),
    (r"\bTrue\b", "False"),
    (r"\bFalse\b", "True"),
    (r"(?<!\+)\+(?!\+)", "-"),
    (r"(?<!-)-(?![->])", "+"),
    (r"(?<![\w.])\d+(?![\w.])", lambda n: str(int(n) + 1)),
    (r"\bnot[ \t]+", ""),
)
PYTHON = (
    (r"(?<!<)<(?![<=>])", "<="),
    (r"(?<![->])>(?![>=])", ">="),
    (r"\breturn[ \t]+(?!(?:None|True|False)\b)(\S[^\n]*?)[ \t\r]*$", "None"),
)
# Spaces on both sides tell a comparison from a generic such as Vec<u8>.
OTHER = (
    (r"(?<=\s)<(?=\s)", "<="),
    (r"(?<=\s)>(?=\s)", ">="),
    (r"(?<![\w)\]!])!(?=[\w(!])", ""),
)
JS_ONLY = ((r"\breturn[ \t]+(?!(?:null|undefined|true|false)\b)([^;\n]+);", "null"),)


@dataclass(frozen=True)
class Mutant:
    path: str
    line: int
    column: int
    old: str
    new: str

    def plant(self, text: str) -> str:
        at = _line_starts(text)[self.line - 1] + self.column
        return text[:at] + self.new + text[at + len(self.old) :]


def _mask(text: str, suffix: str) -> str:
    """The same text with comments and strings blanked out, so offsets still match."""
    if suffix in PY:
        return _mask_python(text)
    parts = next(p for suffixes, p in SCANNERS.items() if suffix in suffixes)

    def blank(m: re.Match) -> str:
        kept = m.groupdict().get("keep") or ""
        token = m[0][len(kept) :]
        fill = COMMENT if token.lstrip().startswith(("//", "/*", "#")) else STRING
        return kept + re.sub(r"\S", fill, token)

    return re.sub("|".join(parts), blank, text, flags=re.S)


def _mask_python(text: str) -> str:
    starts = _line_starts(text)
    out = list(re.sub(r"\S", STRING, text))
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        a, b = (starts[row - 1] + col for row, col in (tok.start, tok.end)) if tok.string.strip() else (0, 0)
        if tok.type == tokenize.COMMENT:
            out[a:b] = COMMENT * (b - a)
        elif tok.type in (tokenize.NAME, tokenize.OP, tokenize.NUMBER):
            out[a:b] = text[a:b]
    return "".join(out)


def _line_starts(text: str) -> list[int]:
    return [0, *(m.end() for m in re.finditer("\n", text))]


def _parses(source: str) -> bool:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            compile(source.encode(), "mutant", "exec", dont_inherit=True)
    except (SyntaxError, ValueError):
        return False
    return True


def _diff(repo, old: str, new: str, path: str) -> str:
    # --text: a path marked binary or -diff in .gitattributes would show no lines at all.
    options = ("-U0", "--text", "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv")
    return repo.git("diff", *options, old, new, "--", f":(top,literal){path}")


def _hunks(diff: str) -> list[tuple[int, int, int, int]]:
    """Old start, old count, new start, new count."""
    found = re.finditer(r"(?m)^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", diff)
    return [tuple(int(n or 1) for n in m.groups()) for m in found]


def _moved(diff: str, line: int) -> int | None:
    """Where `line` of the old text is in the new one, or None if the diff changes it."""
    shift = 0
    for old, removed, _, added in _hunks(diff):
        if old <= line < old + removed:
            return None
        if line >= old + max(removed, 1):  # a pure insertion comes after line `old`
            shift += added - removed
    return line + shift


def _candidates(path: str, text: str, lines: set[int]) -> list[Mutant]:
    suffix = Path(path).suffix.lower()
    python = suffix in PY
    masked, starts = _mask(text, suffix), _line_starts(text)
    found = []
    for pattern, new in COMMON + (PYTHON if python else OTHER) + (JS_ONLY if suffix in JS else ()):
        for m in re.finditer(pattern, masked, re.M):
            a, b = m.span(m.re.groups)
            line = bisect_right(starts, a)
            # `return f(` continues on the next line; replacing half of it is only a syntax error.
            whole = all(m[0].count(x) == m[0].count(y) for x, y in ("()", "[]", "{}"))
            if line in lines and (not m.re.groups or whole):
                found.append(Mutant(path, line, a - starts[line - 1], text[a:b], new(m[0]) if callable(new) else new))
    return sorted(found, key=lambda x: (x.line, x.column, x.new))


def waivers(messages: str) -> dict[tuple[str, int], str]:
    found = re.finditer(r"(?mi)^Mutant-Equivalent:[ \t]*(\S[^\n]*?):(\d+)[ \t]+(\S[^\n]*)$", messages)
    return {(m[1], int(m[2])): m[3].strip() for m in found}


def trailers(waived: dict[tuple[str, int], str]) -> str:
    return "\n".join(f"Mutant-Equivalent: {path}:{line} {reason}" for (path, line), reason in waived.items())


def carried_waivers(repo, base: str, head: str, new: str) -> str:
    """The waivers in the messages of base..head, one a line, with the line numbers that hold in `new`, a commit or a tree."""
    found = waivers(repo.git("log", "--reverse", "--format=%B", f"{base}..{head}"))
    return trailers({(path, _moved(_diff(repo, head, new, path), line) or line): reason for (path, line), reason in found.items()})


def _landings(repo, base: str, sha: str) -> list[tuple[str, str]]:
    """base..sha as (before, after) pairs, one for each commit that the queue made and one for what follows the last of them."""
    log = repo.git("log", "--reverse", "--first-parent", "--format=%H %(trailers:key=Factory-Entry,valueonly,separator=%x2C)", f"{base}..{sha}")
    ends = [commit for commit, _, entry in (line.partition(" ") for line in log.splitlines()) if entry]
    if ends[-1:] != [sha]:
        ends.append(sha)
    return list(zip([base, *ends], ends))


class _Unreadable(Exception):
    pass


def _sample(repo, tree: Path, old: str, new: str, m: Mutation) -> tuple[list[Mutant], int, list[str]]:
    """Up to max_mutants bugs on the lines that old..new changed, how many more there were, and the files left out.

    `tree` is a checkout of `new`. The draw depends on this change alone, so it is the same whatever lands after it.
    """
    source: dict[str, str] = {}
    pools: list[list[Mutant]] = []
    foreign: list[str] = []
    seed = ""
    for path in repo.changed(old, new):
        file = tree / path
        if not any(matches(path, g) for g in m.files) or file.is_symlink() or not file.is_file():
            continue
        if file.suffix.lower() not in KNOWN:
            foreign.append(path)
            continue
        raw = file.read_bytes()
        if b"\0" in raw:
            foreign.append(path)
            continue
        try:
            source[path] = raw.decode("utf-8")
            if path.endswith(PY) and not _parses(source[path]):
                raise SyntaxError("not valid Python")
            diff = _diff(repo, old, new, path)
            lines = {n for _, _, start, count in _hunks(diff) for n in range(start, start + count)}
            pools.append(_candidates(path, source[path], lines))
        except (UnicodeDecodeError, SyntaxError, tokenize.TokenError) as e:
            raise _Unreadable(f"cannot read {path} as source, so its tests cannot be judged: {e}") from None
        # Without the parts that also depend on the rest of the file, which another change may have moved.
        seed += re.sub(r"(?m)^(?:@@ |index ).*\n?", "", diff)

    rng = random.Random(seed)
    rng.shuffle(pools)
    for pool in pools:
        rng.shuffle(pool)
    order = [x for row in itertools.zip_longest(*pools) for x in row if x]
    picked: list[Mutant] = []
    seen = 0
    for x in order:
        if len(picked) == m.max_mutants:
            break
        seen += 1
        if not x.path.endswith(PY) or _parses(x.plant(source[x.path])):
            picked.append(x)
    return picked, len(order) - seen, foreign


def _line(text: str, n: int) -> str:
    return text.split("\n")[n - 1].strip()


def _some(names: list[str]) -> str:
    return ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")


def mutation_check(repo, tree: Path, base: str, sha: str, m: Mutation, on_kill: Callable[[], None] | None = None) -> CheckResult:
    """Every landed change in base..sha must have tests that notice bugs in it. `on_kill` runs while a bug that was noticed is still planted."""
    from factory.gate import run_command  # gate imports this module

    began = time.monotonic()

    def result(verdict: Verdict, work: int, detail: str) -> CheckResult:
        return CheckResult("mutation", verdict, work, time.monotonic() - began, detail)

    if not m.files or m.max_mutants < 1:
        return result(Verdict.ERROR, 0, "[mutation] needs files and max_mutants >= 1; without them it would pass everything")

    diff = functools.cache(functools.partial(_diff, repo))
    read = functools.cache(lambda path: (tree / path).read_bytes().decode("utf-8"))
    planted: list[tuple[Mutant, Mutant, str | None]] = []  # as drawn, as planted in `tree`, the reason it is waived
    more, foreign = 0, []
    pairs = _landings(repo, base, sha)
    for i, (old, new) in enumerate(pairs):
        try:
            with nullcontext(tree) if new == sha else repo.checkout(new) as at:
                picked, left, others = _sample(repo, at, old, new, m)
        except _Unreadable as e:
            return result(Verdict.RED, 0, str(e))
        more, foreign = more + left, foreign + [path for path in others if path not in foreign]
        waived_here = waivers(repo.git("log", "--format=%B", f"{old}..{new}"))
        for x in picked:
            line: int | None = x.line
            for step in pairs[i + 1 :]:
                line = line and _moved(diff(*step, x.path), line)
            # A later change that touched the line owns it now. One that commented it out left nothing to break.
            if line and (new == sha or replace(x, line=line) in _candidates(x.path, read(x.path), {line})):
                planted.append((x, replace(x, line=line), waived_here.get((x.path, x.line))))
    left_out = f"\nNo bug was planted in {_some(foreign)}: not a language this knows" if foreign else ""
    if not planted:
        return result(Verdict.GREEN, 1, f"no mutable changed line in {', '.join(m.files)}{left_out}")

    def unmutated(when: str) -> str | None:
        """Why the test proves nothing, or None if it passes."""
        ran = run_command(m.test, tree, m.timeout)
        if ran.code == 0:
            return None
        how = "timed out" if ran.code is None else f"exited {ran.code}"
        return f"the unmutated test {how} {when}: {m.test}\n{ran.output[-2000:]}"

    if why := unmutated("before any bug was planted, so none can be judged"):
        return result(Verdict.ERROR, 0, why)

    # Same-size edits within one second look unchanged to pyc files and to make, so every write gets its own second.
    clock = itertools.count(int(time.time()) + 1)

    def write(path: str, text: str) -> None:
        (tree / path).write_bytes(text.encode("utf-8"))
        os.utime(tree / path, (t := next(clock), t))

    killed, survived, waived = 0, [], []
    for x, here, reason in planted:
        text = read(x.path)
        try:
            write(x.path, here.plant(text))
            noticed = run_command(m.test, tree, m.timeout).code != 0
            if noticed and on_kill:
                on_kill()
        finally:
            write(x.path, text)
        shown = f"{x.path}:{x.line}: `{_line(text, here.line)}` -> `{_line(here.plant(text), here.line)}`"
        if noticed:
            killed += 1
        elif reason:
            waived.append(f"waived {shown} ({reason})")
        else:
            survived.append(f"survived {shown}")

    # A bug may leave a lock file or a broken cache behind, and then every later run fails whatever is planted.
    if killed and (why := unmutated("after the planted bugs, so a kill proves nothing. One of them left something behind, or the test is flaky")):
        return result(Verdict.ERROR, 0, "\n".join([why, *survived]))

    summary = f"{killed} of {killed + len(survived)} planted bugs killed"
    if more:
        summary += f"; {more} more candidates left out by max_mutants = {m.max_mutants}"
    summary += left_out
    if survived:
        summary += "\nAdd a test that fails on each, or waive an equivalent one with a commit trailer:\n  Mutant-Equivalent: path:line reason"
    verdict = Verdict.RED if survived else Verdict.GREEN
    return result(verdict, killed if survived else max(killed, 1), "\n".join([summary, *survived, *waived]))


def register(sub):
    """No command of its own: the gate runs it."""
