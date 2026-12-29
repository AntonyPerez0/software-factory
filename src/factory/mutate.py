"""Plant small bugs on changed lines. The tests must notice each one."""

from __future__ import annotations

import io
import itertools
import os
import random
import re
import time
import tokenize
import warnings
from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path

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
ANY_LANGUAGE = (SLASHES, BLOCK, HASH, DOUBLE, SINGLE)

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
    start: int
    end: int
    new: str


def _mask(text: str, suffix: str) -> str:
    """The same text with comments and strings blanked out, so offsets still match."""
    if suffix in PY:
        return _mask_python(text)
    parts = next((p for suffixes, p in SCANNERS.items() if suffix in suffixes), ANY_LANGUAGE)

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


def _changed_lines(repo, tree: Path, base: str, sha: str, path: str) -> tuple[str, set[int]]:
    diff = repo.git(
        "--literal-pathspecs", "diff", "-U0", "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv", base, sha, "--", path, cwd=tree
    )
    lines: set[int] = set()
    for m in re.finditer(r"(?m)^@@ -\S+ \+(\d+)(?:,(\d+))? @@", diff):
        lines.update(range(int(m[1]), int(m[1]) + int(m[2] or 1)))
    return diff, lines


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
                found.append(Mutant(path, line, a, b, new(m[0]) if callable(new) else new))
    return sorted(found, key=lambda x: (x.start, x.new))


def _waivers(messages: str) -> dict[tuple[str, int], str]:
    found = re.finditer(r"(?mi)^Mutant-Equivalent:[ \t]*(\S[^\n]*?):(\d+)[ \t]+(\S[^\n]*)$", messages)
    return {(m[1], int(m[2])): m[3].strip() for m in found}


def mutation_check(repo, tree: Path, base: str, sha: str, m: Mutation) -> CheckResult:
    from factory.gate import run_command  # gate imports this module

    began = time.monotonic()

    def result(verdict: Verdict, work: int, detail: str) -> CheckResult:
        return CheckResult("mutation", verdict, work, time.monotonic() - began, detail)

    if not m.files or m.max_mutants < 1:
        return result(Verdict.ERROR, 0, "[mutation] needs files and max_mutants >= 1; without them it would pass everything")

    source: dict[str, str] = {}
    pools: list[list[Mutant]] = []
    seed = ""
    for path in repo.changed(base, sha):
        file = tree / path
        if not any(matches(path, g) for g in m.files) or file.is_symlink() or not file.is_file():
            continue
        raw = file.read_bytes()
        if b"\0" in raw:
            continue
        try:
            source[path] = raw.decode("utf-8")
            if path.endswith(PY) and not _parses(source[path]):
                raise SyntaxError("not valid Python")
            diff, lines = _changed_lines(repo, tree, base, sha, path)
            pools.append(_candidates(path, source[path], lines))
        except (UnicodeDecodeError, SyntaxError, tokenize.TokenError) as e:
            return result(Verdict.RED, 0, f"cannot read {path} as source, so its tests cannot be judged: {e}")
        seed += diff

    def apply(x: Mutant) -> str:
        return source[x.path][: x.start] + x.new + source[x.path][x.end :]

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
        if not x.path.endswith(PY) or _parses(apply(x)):
            picked.append(x)
    if not picked:
        return result(Verdict.GREEN, 1, f"no mutable changed line in {', '.join(m.files)}")

    clean = run_command(m.test, tree, m.timeout)
    if clean.code != 0:
        how = "timed out" if clean.code is None else f"exited {clean.code}"
        return result(Verdict.ERROR, 0, f"the unmutated test {how}, so no mutant can be judged: {m.test}\n{clean.output[-2000:]}")

    waivers = _waivers(repo.git("log", "--format=%B", f"{base}..{sha}"))
    # Same-size edits within one second look unchanged to pyc files and to make, so every write gets its own second.
    clock = itertools.count(int(time.time()) + 1)

    def write(path: str, text: str) -> None:
        (tree / path).write_bytes(text.encode("utf-8"))
        os.utime(tree / path, (t := next(clock), t))

    killed, survived, waived = 0, [], []
    for x in picked:
        try:
            write(x.path, apply(x))
            code = run_command(m.test, tree, m.timeout).code
        finally:
            write(x.path, source[x.path])
        text = source[x.path]
        a, b = text.rfind("\n", 0, x.start) + 1, x.end + len(text[x.end :].split("\n", 1)[0])
        shown = f"{x.path}:{x.line}: `{text[a:b].strip()}` -> `{(text[a : x.start] + x.new + text[x.end : b]).strip()}`"
        if code != 0:
            killed += 1
        elif reason := waivers.get((x.path, x.line)):
            waived.append(f"waived {shown} ({reason})")
        else:
            survived.append(f"survived {shown}")

    summary = f"{killed} of {killed + len(survived)} planted bugs killed"
    if left := len(order) - seen:
        summary += f"; {left} more candidates left out by max_mutants = {m.max_mutants}"
    if survived:
        summary += "\nAdd a test that fails on each, or waive an equivalent one with a commit trailer:\n  Mutant-Equivalent: path:line reason"
    verdict = Verdict.RED if survived else Verdict.GREEN
    return result(verdict, killed if survived else max(killed, 1), "\n".join([summary, *survived, *waived]))


def register(sub):
    """No command of its own: the gate runs it."""
