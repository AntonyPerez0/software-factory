"""Parse factory.toml into typed config. Anything that could let a gate pass vacuously is refused here."""

from __future__ import annotations

import hashlib
import re
import tomllib
from dataclasses import dataclass, fields
from fnmatch import fnmatchcase

from factory.model import FactoryError

CONFIG_PATH = "factory.toml"
# Always core, whatever the config says: these decide how everything else is judged.
ALWAYS_CORE = (CONFIG_PATH, ".agents/**", ".github/**", "AGENTS.md", "CLAUDE.md")
MODEL_SLOTS = ("builder_a", "builder_b", "reviewer_1", "reviewer_2")


@dataclass(frozen=True)
class Check:
    name: str
    run: str
    work: str  # regex; group 1 is how many units of work ran
    min_work: int = 1
    skips: str | None = None  # regex; group 1 is how many units were skipped
    max_skips: int = 0
    timeout: int = 600


@dataclass(frozen=True)
class Platform:
    name: str
    runner: str  # local | github
    job: str = ""  # github: job name that must succeed


@dataclass(frozen=True)
class Mutation:
    test: str
    files: tuple[str, ...]
    max_mutants: int = 20
    timeout: int = 120


@dataclass(frozen=True)
class Sim:
    run: str  # contains {seed}
    seeds: int = 20
    timeout: int = 60


@dataclass(frozen=True)
class Bench:
    name: str
    run: str
    metric: str = "cpu"  # instructions | cpu | wall | rss
    max_regression: float = 0.05
    rounds: int = 5  # one round is A B B A
    timeout: int = 120


@dataclass(frozen=True)
class Model:
    slot: str
    name: str
    cmd: tuple[str, ...]


@dataclass(frozen=True)
class Queue:
    batch_max: int = 3
    core: tuple[str, ...] = ()
    reviews_required: int = 2


@dataclass(frozen=True)
class Limits:
    review_rounds: int = 2
    agent_timeout: int = 1800


@dataclass(frozen=True)
class Trust:
    """What the loop must have shown before a trigger may land work with nobody watching."""

    window: int = 20
    min_one_shot: float = 0.8
    max_reverts: int = 0


@dataclass(frozen=True)
class Config:
    main: str
    remote: str | None
    queue: Queue
    checks: tuple[Check, ...]
    platforms: tuple[Platform, ...]
    mutation: Mutation | None
    sim: Sim | None
    benches: tuple[Bench, ...]
    models: dict[str, Model]
    limits: Limits
    trust: Trust
    hash: str

    def is_core(self, path: str) -> bool:
        return any(matches(path, g) for g in (*ALWAYS_CORE, *self.queue.core))


def matches(path: str, glob: str) -> bool:
    """`dir/**` matches everything below dir. Otherwise fnmatch, where * also crosses slashes."""
    if glob.endswith("/**"):
        return path.startswith(glob[:-2])
    return fnmatchcase(path, glob)


# What each field annotation above accepts from TOML, and how to say so.
TYPES = {
    "str": (str, "a string"),
    "str | None": (str, "a string"),
    "int": (int, "a whole number"),
    "float": ((int, float), "a number"),
    "tuple[str, ...]": (list, "a list of strings"),
    "table": (dict, "a table"),
    "tables": (list, "written with double brackets"),
}


def _want(value, kind: str, where: str):
    """`value`, if it is of this kind. A string where a list belongs would otherwise be read as a list of letters."""
    types, name = TYPES[kind]
    parts = value if kind.startswith("tuple") and isinstance(value, list) else []
    if not isinstance(value, types) or isinstance(value, bool) or not all(isinstance(p, str) for p in parts):
        raise FactoryError(f"{CONFIG_PATH}: {where} must be {name}, not {value!r}")
    if any(isinstance(p, str) and "\0" in p for p in (value, *parts)) or (isinstance(value, int) and abs(value) >= 2**63):
        raise FactoryError(f"{CONFIG_PATH}: {where}: no command can use {value!r}")
    return value


def _build(cls, raw: dict, where: str):
    _want(raw, "table", where)
    known = {f.name: f.type for f in fields(cls)}
    unknown = set(raw) - set(known)
    if unknown:
        raise FactoryError(f"{CONFIG_PATH}: unknown key in {where}: {', '.join(sorted(unknown))}")
    for key, value in raw.items():
        _want(value, known[key], f"{where}: {key}")
    clean = {k: tuple(v) if isinstance(v, list) else v for k, v in raw.items()}
    try:
        return cls(**clean)
    except TypeError as e:
        raise FactoryError(f"{CONFIG_PATH}: {where}: {e}") from None


def _regex(pattern: str, where: str) -> None:
    try:
        groups = re.compile(pattern).groups
    except (re.error, OverflowError, RecursionError) as e:
        raise FactoryError(f"{CONFIG_PATH}: {where}: bad regex: {e}") from None
    if groups < 1:
        raise FactoryError(f"{CONFIG_PATH}: {where}: the regex needs a group that captures a count")


def parse(text: str) -> Config:
    try:
        raw = tomllib.loads(text)
    except (ValueError, RecursionError) as e:  # a TOMLDecodeError is a ValueError, and so is a number with too many digits
        raise FactoryError(f"{CONFIG_PATH}: {e}") from None
    known = {"main", "remote", "queue", "check", "platform", "mutation", "sim", "bench", "models", "limits", "trust"}
    if unknown := set(raw) - known:
        raise FactoryError(f"{CONFIG_PATH}: unknown section: {', '.join(sorted(unknown))}")

    for key in ("main", "remote"):
        if key in raw:
            _want(raw[key], "str", key)

    checks = tuple(_build(Check, c, "[[check]]") for c in _want(raw.get("check", []), "tables", "[[check]]"))
    if not checks:
        raise FactoryError(f"{CONFIG_PATH}: at least one [[check]] is required; an empty gate passes everything")
    for c in checks:
        _regex(c.work, f"check {c.name!r} work")
        if c.skips is not None:
            _regex(c.skips, f"check {c.name!r} skips")
        if c.min_work < 1:
            raise FactoryError(f"{CONFIG_PATH}: check {c.name!r}: min_work must be at least 1")

    platforms = tuple(_build(Platform, p, "[[platform]]") for p in _want(raw.get("platform", []), "tables", "[[platform]]"))
    if not platforms:
        raise FactoryError(f"{CONFIG_PATH}: at least one [[platform]] is required")
    for p in platforms:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", p.name):  # it is part of the file name of every receipt
            raise FactoryError(f"{CONFIG_PATH}: platform {p.name!r}: a name has 1 to 100 letters, digits, dots, dashes and underscores, and no spaces")
        if p.runner not in ("local", "github"):
            raise FactoryError(f"{CONFIG_PATH}: platform {p.name!r}: runner must be local or github")
        if p.runner == "github" and not p.job:
            raise FactoryError(f"{CONFIG_PATH}: platform {p.name!r}: a github platform needs a job name")
    if any(p.runner == "github" for p in platforms) and not raw.get("remote"):
        raise FactoryError(f"{CONFIG_PATH}: github platforms need `remote`")

    benches = tuple(_build(Bench, b, "[[bench]]") for b in _want(raw.get("bench", []), "tables", "[[bench]]"))
    for b in benches:
        if b.metric not in ("instructions", "cpu", "wall", "rss"):
            raise FactoryError(f"{CONFIG_PATH}: bench {b.name!r}: unknown metric {b.metric!r}")
    for kind, items in (("check", checks), ("platform", platforms), ("bench", benches)):
        names = [i.name.lower() for i in items]  # some file systems see no difference, and a receipt answers for one platform
        if len(set(names)) != len(names):
            raise FactoryError(f"{CONFIG_PATH}: duplicate {kind} name")

    models = {
        slot: _build(Model, {"slot": slot, **_want(m, "table", f"[models.{slot}]")}, f"[models.{slot}]")
        for slot, m in _want(raw.get("models", {}), "table", "[models]").items()
    }
    if models:
        if set(models) != set(MODEL_SLOTS):
            raise FactoryError(f"{CONFIG_PATH}: [models] needs exactly {', '.join(MODEL_SLOTS)}")
        names = [m.name for m in models.values()]
        if len(set(names)) != len(names):
            raise FactoryError(f"{CONFIG_PATH}: the four models must be different; a repeated model is self-review")

    queue = _build(Queue, raw.get("queue", {}), "[queue]")
    if queue.batch_max < 1:
        raise FactoryError(f"{CONFIG_PATH}: queue.batch_max must be at least 1")
    sim = _build(Sim, raw["sim"], "[sim]") if "sim" in raw else None
    if sim and ("{seed}" not in sim.run or sim.seeds < 1):
        raise FactoryError(f"{CONFIG_PATH}: [sim] run needs {{seed}} and seeds >= 1")
    limits = _build(Limits, raw.get("limits", {}), "[limits]")
    if not 1 <= limits.review_rounds <= 2:
        raise FactoryError(f"{CONFIG_PATH}: limits.review_rounds must be 1 or 2")

    return Config(
        main=raw.get("main", "main"),
        remote=raw.get("remote"),
        queue=queue,
        checks=checks,
        platforms=platforms,
        mutation=_build(Mutation, raw["mutation"], "[mutation]") if "mutation" in raw else None,
        sim=sim,
        benches=benches,
        models=models,
        limits=limits,
        trust=_build(Trust, raw.get("trust", {}), "[trust]"),
        hash=hashlib.sha256(text.encode()).hexdigest()[:16],
    )
