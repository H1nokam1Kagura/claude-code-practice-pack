#!/usr/bin/env python3
"""ci_lite -- fast, narrow, pre-push checks. NEVER the gate; GitHub Actions is.

Maps the files a branch changed to the tests and linters that cover them, runs those inside a
time budget, and says plainly what it did NOT run. It posts nothing to GitHub, and a green run
here is not evidence that a required check will pass -- it only saves the push that would have
failed anyway.

Configured per repo by `.ci-lite.toml` (see ci-lite.example.toml.txt). Standard library only,
Python 3.11+ (tomllib). Works from Git Bash and PowerShell. Schema 1 and schema 2 configs are
both read; see README.md for the differences.

Exit codes (the contract a pre-push hook maps)
    0  everything it ran passed (it may still have declined to run some things: see NOT RUN)
    1  a check or test really failed -- the only code that should block a push
    2  PARTIAL: everything it ran passed but something was killed at the budget, not reached,
       collected nothing, or was unmapped -- only with --strict (without it, such a run is 0)
    3  tool or config error: unreadable config, git failure, bad flag, command not found,
       pytest internal/usage error (pytest exit 3/4). Allow the push and warn loudly: a broken
       tool never blocks.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import fnmatch
import hashlib
import json
import os
import re
import shlex
import signal
import string
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    tomllib = None

CI_LITE_VERSION = "2.1.0"
CAPABILITIES = (
    "pr-base",
    "strict",
    "partial-exit",
    "error-exit-3",
    "lint-config",
    "telemetry",
    "schema-2",
    "test-batch",
    "cost-queue",
    "sums",
)
CONFIG_NAME = ".ci-lite.toml"
# Files a vendoring repo copies byte-for-byte; SHA256SUMS.txt covers exactly these.
DISTRIBUTED = ("README.md", "ci-lite.example.toml.txt", "ci_lite.py", "test_ci_lite.py")

EXIT_OK, EXIT_FAIL, EXIT_PARTIAL, EXIT_ERROR = 0, 1, 2, 3
CONTRACT_MAX_BUDGET = 120
EMA_ALPHA = 0.3

TOP_KEYS = {"settings", "wide", "exclude", "rule", "check"}
SETTINGS_KEYS = {
    "schema",
    "base",
    "budget_seconds",
    "test_command",
    "test_batch",
    "include_untracked",
    "base_from_pr",
}
RULE_KEYS = {"match", "tests", "exclude"}
CHECK_KEYS = {"glob", "command", "exclude", "cost_s", "local_only"}

# Defaults differ by schema so a schema-1 config behaves exactly as it did under v1.
DEFAULTS = {
    1: {
        "base": "origin/main",
        "budget_seconds": 120,
        "test_command": "pytest -q -x {paths}",
        "test_batch": False,
        "include_untracked": True,
        "base_from_pr": False,
    },
    2: {
        "base": "auto",
        "budget_seconds": 90,
        "test_command": "python -m pytest -q -x -p no:cacheprovider {paths}",
        "test_batch": True,
        "include_untracked": False,
        "base_from_pr": True,
    },
}


class ConfigError(Exception):
    pass


class UsageError(Exception):
    pass


# ----------------------------------------------------------------------------- config


@dataclass
class Rule:
    match: re.Pattern
    tests: list[str]
    exclude: list[re.Pattern] = field(default_factory=list)

    def hit(self, path: str):
        m = self.match.fullmatch(path)
        if m and any(x.fullmatch(path) for x in self.exclude):
            return None
        return m


@dataclass
class Check:
    glob: list[str] | str
    command: str
    exclude: list[str] = field(default_factory=list)
    cost_s: float | None = None
    local_only: bool = False

    @property
    def globs(self) -> list[str]:
        return [self.glob] if isinstance(self.glob, str) else list(self.glob)

    def covers(self, path: str) -> bool:
        return any(glob_match(path, g) for g in self.globs) and not any(
            glob_match(path, x) for x in self.exclude
        )


@dataclass
class Config:
    schema: int = 1
    base: str = "origin/main"
    budget_seconds: int = 120
    test_command: str = "pytest -q -x {paths}"
    test_batch: bool = False
    include_untracked: bool = True
    base_from_pr: bool = False
    wide: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    rules: list[Rule] = field(default_factory=list)
    checks: list[Check] = field(default_factory=list)
    unknown_keys: list[str] = field(default_factory=list)


def _str_list(v, where: str) -> list[str]:
    if isinstance(v, str):
        return [v]
    if isinstance(v, list) and all(isinstance(x, str) for x in v):
        return list(v)
    raise ConfigError(f"{where} must be a string or a list of strings, got {v!r}")


def _template_fields(tmpl: str) -> list[str]:
    try:
        return [f for _, f, _, _ in string.Formatter().parse(tmpl) if f is not None]
    except ValueError as e:
        raise ConfigError(f"bad test template {tmpl!r}: {e}") from e


def load_config(path: Path) -> Config:
    if tomllib is None:
        raise ConfigError("ci_lite needs Python 3.11+ (tomllib); found " + sys.version.split()[0])
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(
            f"no {path.name} at {path.parent} -- copy ci-lite.example.toml.txt and edit it"
        ) from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: not valid TOML: {e}") from e
    s = raw.get("settings", {})
    schema = s.get("schema", 1)
    if schema not in DEFAULTS:
        raise ConfigError(
            f"settings.schema = {schema!r}: this ci_lite {CI_LITE_VERSION} reads schema 1 or 2"
        )
    d = DEFAULTS[schema]
    unknown = [k for k in raw if k not in TOP_KEYS]
    unknown += [f"settings.{k}" for k in s if k not in SETTINGS_KEYS]
    for key in ("test_batch", "include_untracked", "base_from_pr"):
        if key in s and not isinstance(s[key], bool):
            raise ConfigError(f"settings.{key} must be true or false, got {s[key]!r}")
    try:
        budget = int(s.get("budget_seconds", d["budget_seconds"]))
    except (TypeError, ValueError):
        raise ConfigError("settings.budget_seconds must be an integer") from None
    cfg = Config(
        schema=schema,
        base=s.get("base", d["base"]),
        budget_seconds=budget,
        test_command=s.get("test_command", d["test_command"]),
        test_batch=s.get("test_batch", d["test_batch"]),
        include_untracked=s.get("include_untracked", d["include_untracked"]),
        base_from_pr=s.get("base_from_pr", d["base_from_pr"]),
        wide=_str_list(raw.get("wide", {}).get("globs", []), "[wide] globs"),
        exclude=_str_list(raw.get("exclude", {}).get("globs", []), "[exclude] globs"),
    )
    for i, r in enumerate(raw.get("rule", [])):
        where = f"[[rule]] #{i + 1}"
        if "match" not in r or "tests" not in r:
            raise ConfigError(f"{where} needs both `match` (regex) and `tests` (list)")
        unknown += [f"{where}.{k}" for k in r if k not in RULE_KEYS]
        try:
            rx = re.compile(r["match"])
            ex = [re.compile(x) for x in _str_list(r.get("exclude", []), f"{where} exclude")]
        except re.error as e:
            raise ConfigError(f"{where}: bad regex: {e}") from e
        tests = _str_list(r["tests"], f"{where} tests")
        for t in tests:
            for f in _template_fields(t):
                ok = (
                    (f == "" and rx.groups > 0)
                    or (f.isdigit() and int(f) < rx.groups)
                    or f in rx.groupindex
                )
                if not ok:
                    raise ConfigError(
                        f"{where}: test template {t!r} uses {{{f}}} but match "
                        f"{r['match']!r} has no such group"
                    )
        cfg.rules.append(Rule(rx, tests, ex))
    for i, c in enumerate(raw.get("check", [])):
        where = f"[[check]] #{i + 1}"
        if "glob" not in c or "command" not in c:
            raise ConfigError(f"{where} needs both `glob` and `command`")
        unknown += [f"{where}.{k}" for k in c if k not in CHECK_KEYS]
        globs = _str_list(c["glob"], f"{where} glob")
        cost = c.get("cost_s")
        if cost is not None and (isinstance(cost, bool) or not isinstance(cost, (int, float))):
            raise ConfigError(f"{where} cost_s must be a number of seconds, got {cost!r}")
        local_only = c.get("local_only", False)
        if not isinstance(local_only, bool):
            raise ConfigError(f"{where} local_only must be true or false")
        cfg.checks.append(
            Check(
                c["glob"] if isinstance(c["glob"], str) else globs,
                c["command"],
                _str_list(c.get("exclude", []), f"{where} exclude"),
                float(cost) if cost is not None else None,
                local_only,
            )
        )
    cfg.unknown_keys = unknown
    return cfg


# ----------------------------------------------------------------------------- planning


def glob_match(path: str, pattern: str) -> bool:
    """fnmatch where `**/` may span directories and a bare `*.py` matches at any depth."""
    if "/" not in pattern:
        return fnmatch.fnmatch(path.rsplit("/", 1)[-1], pattern)
    rx = (
        re.escape(pattern)
        .replace(r"\*\*/", "(?:.*/)?")
        .replace(r"\*\*", ".*")
        .replace(r"\*", "[^/]*")
    )
    return re.fullmatch(rx, path) is not None


@dataclass
class CheckRun:
    command: str  # the template as configured
    files: list[str]
    argv: list[str]  # expanded; identical argv are run once
    cost_s: float | None = None
    local_only: bool = False

    @property
    def label(self) -> str:
        return self.command.split("{")[0].strip()


@dataclass
class Plan:
    changed: list[str]
    wide: list[str]  # changed files that make lite insufficient
    test_paths: list[str]  # de-duplicated, order-preserving, existing on disk
    missing_tests: list[str]  # mapped but absent: reported, never silently dropped
    unmapped: list[str]  # changed, matched no rule and not wide
    check_runs: list[CheckRun]
    excluded: list[str] = field(default_factory=list)  # [exclude]: need no test mapping
    deduped: list[str] = field(default_factory=list)  # check commands folded into an earlier one

    @property
    def mapped_pct(self) -> float | None:
        n = len(self.changed)
        if not n:
            return None
        return round(100.0 * (n - len(self.unmapped) - len(self.wide)) / n, 1)


def _expand(template: str, files: list[str]) -> list[str]:
    return shlex.split(template.replace("{files}", " ".join(shlex.quote(f) for f in files)))


def build_plan(cfg: Config, changed: list[str], root: Path) -> Plan:
    wide: list[str] = []
    unmapped: list[str] = []
    excluded: list[str] = []
    tests: list[str] = []
    missing: list[str] = []
    for f in changed:
        if any(glob_match(f, g) for g in cfg.wide):
            wide.append(f)
            continue
        if any(glob_match(f, g) for g in cfg.exclude):
            excluded.append(f)
            continue
        hit = False
        for rule in cfg.rules:
            m = rule.hit(f)
            if not m:
                continue
            hit = True
            for tmpl in rule.tests:
                p = tmpl.format(*m.groups(), **m.groupdict())
                if (root / p).exists():
                    if p not in tests:
                        tests.append(p)
                elif p not in missing:
                    missing.append(p)
        # A file a configured [[check]] covers is mapped: the config author declared it.
        if not hit and not any(c.covers(f) for c in cfg.checks):
            unmapped.append(f)
    runs: list[CheckRun] = []
    seen: dict[tuple, CheckRun] = {}
    deduped: list[str] = []
    for c in cfg.checks:
        files = [f for f in changed if c.covers(f) and (root / f).exists()]
        if not files:
            continue
        argv = _expand(c.command, files)
        key = tuple(argv)
        if key in seen:
            prev = seen[key]
            if c.cost_s is not None and prev.cost_s is None:
                prev.cost_s = c.cost_s
            prev.local_only = prev.local_only and c.local_only
            prev.files += [f for f in files if f not in prev.files]
            deduped.append(c.command)
            continue
        run_ = CheckRun(c.command, files, argv, c.cost_s, c.local_only)
        seen[key] = run_
        runs.append(run_)
    return Plan(changed, wide, tests, missing, unmapped, runs, excluded, deduped)


@dataclass
class Job:
    kind: str  # "check" | "tests"
    label: str
    argv: list[str]
    key: str  # timings key
    est: float | None  # seconds; cost_s if configured, else the recorded EMA
    nfiles: int = 0
    order: int = 0
    paths: list[str] = field(default_factory=list)


def build_jobs(cfg: Config, plan: Plan, timings: dict) -> list[Job]:
    """One queue, cheapest first by estimate; unknown estimates after known, in config order."""
    jobs: list[Job] = []

    def ema(key: str) -> float | None:
        v = timings.get(key)
        return float(v["ema"]) if isinstance(v, dict) and "ema" in v else None

    for c in plan.check_runs:
        key = "check " + c.command
        est = c.cost_s if c.cost_s is not None else ema(key)
        jobs.append(Job("check", c.label, c.argv, key, est, len(c.files)))
    if not plan.wide and plan.test_paths:
        if cfg.test_batch:
            paths = plan.test_paths
            argv = shlex.split(
                cfg.test_command.replace("{paths}", " ".join(shlex.quote(p) for p in paths))
            )
            key = "tests " + " ".join(sorted(paths))
            est = ema(key)
            if est is None:
                parts = [ema("tests " + p) for p in paths]
                est = sum(parts) if all(x is not None for x in parts) else None
            jobs.append(Job("tests", " ".join(paths), argv, key, est, len(paths), paths=list(paths)))
        else:
            for p in plan.test_paths:
                argv = shlex.split(cfg.test_command.replace("{paths}", shlex.quote(p)))
                jobs.append(Job("tests", p, argv, "tests " + p, ema("tests " + p), 1, paths=[p]))
    for i, j in enumerate(jobs):
        j.order = i
    jobs.sort(key=lambda j: (j.est is None, j.est or 0.0, j.order))
    return jobs


def is_pytest(argv: list[str]) -> bool:
    for i, tok in enumerate(argv):
        name = re.split(r"[\\/]", tok)[-1].lower()
        if name in ("pytest", "pytest.exe", "py.test"):
            return True
        if tok == "-m" and i + 1 < len(argv) and argv[i + 1] == "pytest":
            return True
    return False


# ----------------------------------------------------------------------------- git


def _git(root: Path, *args: str) -> str:
    try:
        r = subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except FileNotFoundError:
        raise ConfigError("git not found on PATH") from None
    if r.returncode != 0:
        raise ConfigError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


def resolve_base(root: Path, base: str) -> str:
    """`auto` = whatever origin/HEAD points at, so master-vs-main needs no per-repo setting."""
    if base != "auto":
        return base
    try:
        ref = _git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").strip()
        if ref:
            return ref
    except ConfigError:
        pass
    for cand in ("origin/main", "origin/master"):
        try:
            _git(root, "rev-parse", "--verify", "--quiet", cand)
            return cand
        except ConfigError:
            continue
    return "origin/HEAD"


def gh_pr_base(root: Path, head: str | None = None) -> str | None:
    """Base branch NAME of the OPEN PR for `head` (default: HEAD's branch), else None (no gh, not
    signed in, no PR, a merged/closed PR, offline, slow). Never raises: ci-lite must work wherever gh
    is absent."""
    try:
        r = subprocess.run(
            ["gh", "pr", "view", *([head] if head else []), "--json", "baseRefName,state"],
            cwd=root,
            stdin=subprocess.DEVNULL,  # gh can prompt (default repo, login): never wait on one
            env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"},
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    try:
        pr = json.loads(r.stdout)
    except ValueError:
        return None
    if not isinstance(pr, dict) or pr.get("state") != "OPEN":
        return None  # a merged or closed PR's base says nothing about where this branch goes now
    name = str(pr.get("baseRefName") or "").strip()
    return name or None


def _is_commit(root: Path, ref: str) -> bool:
    try:
        _git(root, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
        return True
    except ConfigError:
        return False


def branch_base(root: Path, base: str, from_pr: bool = True) -> tuple[str, str]:
    """What this branch should be diffed against, as (ref, why).

    `base` is the already-resolved settings.base. With from_pr, on a branch other than base's, the
    OPEN PR's base branch (`gh pr view`, as origin/<name> when that ref exists), else `base` exactly
    as before. The PR is looked up by the local branch name and, if the branch pushes under another
    name (douc/x -> origin/gelada/x), by that name too.

    The upstream itself is NEVER used as a base: it is usually the branch's own pushed copy, often
    under a different name, so diffing against it hides every pushed commit and reports a clean
    "0 changed files" (review of 2.1.0-rc, 2026-11-29). Without a PR, over-reporting against
    settings.base is the safe failure. main() also falls back when the PR base yields no commits.
    Without this, a 2-file PR into a long-lived branch (r8/...) diffs against master and reports
    every file that branch carries."""
    if not from_pr:
        return base, "settings.base"
    try:
        branch = _git(root, "symbolic-ref", "--quiet", "--short", "HEAD").strip()
    except ConfigError:
        return base, "settings.base (detached HEAD)"
    if branch == base.split("/", 1)[-1]:
        return base, "settings.base (on the base branch)"
    pr = gh_pr_base(root)
    if not pr:
        try:
            up = _git(root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
        except ConfigError:
            up = ""
        pushed_as = up.strip().split("/", 1)[-1] if "/" in up else ""
        if pushed_as and pushed_as != branch:  # only to FIND the PR, never as a base
            pr = gh_pr_base(root, pushed_as)
    if pr:
        for ref in (f"origin/{pr}", pr):
            if _is_commit(root, ref):
                return ref, "PR base"
    return base, "settings.base"


# --ignore-submodules=all: ci-lite never checks submodule content, and a worktree made before a
# submodule landed on the base branch makes a plain `git diff` abort ("not a git repository").
def changed_files(
    root: Path, base: str, include_untracked: bool = True
) -> tuple[list[str], str]:
    """Files changed on this branch vs the merge-base with `base`. With include_untracked, also
    uncommitted edits and untracked files (a push sends neither, so schema 2 leaves them out)."""
    note = ""
    try:
        mb = _git(root, "merge-base", "HEAD", base).strip()
    except ConfigError:
        mb, note = (
            "HEAD",
            f"base {base!r} not found; comparing against HEAD only (fetch to widen)",
        )
    names = set(
        _git(root, "diff", "--name-only", "--ignore-submodules=all", mb, "HEAD").splitlines()
    )
    if include_untracked:
        names |= set(
            _git(root, "diff", "--name-only", "--ignore-submodules=all", "HEAD").splitlines()
        )
        names |= set(_git(root, "ls-files", "--others", "--exclude-standard").splitlines())
    return sorted(n for n in names if n), note


def state_dir(root: Path) -> Path:
    """`$(git rev-parse --git-common-dir)/ci-lite`: shared by every worktree, never committed."""
    common = _git(root, "rev-parse", "--git-common-dir").strip()
    p = Path(common)
    return (p if p.is_absolute() else root / p) / "ci-lite"


def load_timings(root: Path) -> dict:
    try:
        return json.loads((state_dir(root) / "timings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, ConfigError):
        return {}


def save_timings(root: Path, timings: dict) -> None:
    try:
        d = state_dir(root)
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / "timings.json.tmp"
        tmp.write_text(json.dumps(timings, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, d / "timings.json")
    except (OSError, ConfigError):
        pass


def record_timing(timings: dict, key: str, seconds: float, lower_bound: bool = False) -> None:
    prev = timings.get(key)
    old = float(prev["ema"]) if isinstance(prev, dict) and "ema" in prev else None
    if old is None:
        new = seconds
    elif lower_bound:  # killed: the true cost is at least this
        new = max(old, seconds)
    else:
        new = EMA_ALPHA * seconds + (1 - EMA_ALPHA) * old
    n = (prev.get("n", 0) if isinstance(prev, dict) else 0) + 1
    timings[key] = {"ema": round(new, 2), "n": n}


def append_telemetry(root: Path, rec: dict) -> None:
    if os.environ.get("CI_LITE_NO_TELEMETRY"):
        return
    try:
        d = state_dir(root)
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "runs.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
    except (OSError, ConfigError):
        pass


# ----------------------------------------------------------------------------- running


def _kill_tree(p: subprocess.Popen) -> None:
    """Kill the child AND its descendants. Killing only the parent (what subprocess.run's timeout
    does) leaves a grandchild holding the output pipe, so the wait never returns: that is how a
    `uv run pytest` blew straight through the budget."""
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(p.pid)],
            capture_output=True,
            check=False,
        )
    else:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def run(cmd: list[str], root: Path, timeout: float) -> tuple[int, str, bool]:
    """Returns (returncode, output, killed). `killed` -- not any returncode -- says the budget
    stopped it: a command may legitimately exit 124 on its own, and that is a failure."""
    kw = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    try:
        p = subprocess.Popen(
            cmd,
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            **kw,
        )
    except FileNotFoundError:
        return 127, f"command not found: {cmd[0] if cmd else '(empty command)'}", False
    except OSError as e:
        return 127, f"could not start {cmd[0] if cmd else '(empty command)'}: {e}", False
    try:
        out, _ = p.communicate(timeout=max(timeout, 1))
        return p.returncode, out, False
    except subprocess.TimeoutExpired:
        _kill_tree(p)
        try:
            out, _ = p.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            out = ""
        rc = p.returncode if p.returncode is not None else -9
        return rc, (out or "") + "\n[ci_lite: timed out and was killed; budget exceeded]", True


def _indent(s: str, n: int = 6, tail: int = 40) -> str:
    lines = s.rstrip().splitlines()[-tail:]
    return "\n".join(" " * n + ln for ln in lines)


def _report_not_run(items: list[str]) -> None:
    if items:
        print("  NOT RUN (this does not mean clean):")
        for i in items:
            print(f"    - {i}")


# ----------------------------------------------------------------------------- lint


def _workflow_text(root: Path) -> str | None:
    wf = root / ".github" / "workflows"
    if not wf.is_dir():
        return None
    parts = []
    for p in sorted(wf.iterdir()):
        if p.suffix in (".yml", ".yaml") and p.is_file():
            parts.append(p.read_text(encoding="utf-8", errors="replace"))
    return re.sub(r"\s+", " ", "\n".join(parts))


def _in_workflows(command: str, text: str) -> bool:
    """A check counts as run in Actions if its fixed prefix (up to the first `{`) appears in a
    workflow, or any path-like token of it (a script) does."""
    prefix = re.sub(r"\s+", " ", command.split("{")[0]).strip()
    if prefix and prefix in text:
        return True
    for tok in shlex.split(command.split("{")[0]):
        if ("/" in tok or re.search(r"\.(py|ps1|sh|js)$", tok)) and tok in text:
            return True
    return False


def lint_config(cfg: Config, root: Path) -> list[str]:
    findings: list[str] = [f"unknown key (typo?): {k}" for k in cfg.unknown_keys]
    if cfg.budget_seconds > CONTRACT_MAX_BUDGET:
        findings.append(
            f"settings.budget_seconds = {cfg.budget_seconds} exceeds the contract maximum "
            f"{CONTRACT_MAX_BUDGET}"
        )
    tracked = [f for f in _git(root, "ls-files").splitlines() if f]
    eligible = [
        f
        for f in tracked
        if not any(glob_match(f, g) for g in cfg.wide)
        and not any(glob_match(f, g) for g in cfg.exclude)
    ]
    for i, rule in enumerate(cfg.rules):
        where = f"[[rule]] #{i + 1} ({rule.match.pattern!r})"
        hits = [(f, m) for f in eligible if (m := rule.hit(f))]
        if not hits:
            findings.append(f"{where} can never match: no tracked file outside [wide]/[exclude]")
            continue
        missing: list[str] = []
        for _, m in hits:
            for tmpl in rule.tests:
                p = tmpl.format(*m.groups(), **m.groupdict())
                if not (root / p).exists() and p not in missing:
                    missing.append(p)
        for p in missing[:10]:
            findings.append(f"{where} maps to a test path that does not exist: {p}")
        if len(missing) > 10:
            findings.append(f"{where} ... and {len(missing) - 10} more missing test paths")
    text = _workflow_text(root)
    for i, c in enumerate(cfg.checks):
        where = f"[[check]] #{i + 1} ({c.command!r})"
        if not any(c.covers(f) for f in tracked):
            findings.append(f"{where} can never fire: its glob matches no tracked file")
        if c.local_only:
            continue
        if text is None:
            findings.append(f"{where}: no .github/workflows/ to confirm Actions runs it")
        elif not _in_workflows(c.command, text):
            findings.append(
                f"{where} is not in any .github/workflows/* file: add it there, or mark it "
                "local_only = true"
            )
    return findings


# ----------------------------------------------------------------------------- sums


def compute_sums(directory: Path) -> str:
    """SHA256SUMS.txt content (sha256sum format) for DISTRIBUTED, hashed over LF line endings so a
    CRLF working tree on Windows yields the same digests as the committed blobs."""
    lines = []
    for name in DISTRIBUTED:
        data = (directory / name).read_bytes().replace(b"\r\n", b"\n")
        lines.append(f"{hashlib.sha256(data).hexdigest()}  {name}")
    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------------------- main


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # argparse would exit 2, which the contract reserves for PARTIAL
        self.print_usage(sys.stderr)
        raise UsageError(message)


def _parser() -> argparse.ArgumentParser:
    ap = _Parser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False
    )
    ap.add_argument("--config", default=None, help=f"path to {CONFIG_NAME} (default: repo root)")
    ap.add_argument(
        "--base",
        default=None,
        help="diff against this ref (overrides settings.base and the PR-base lookup)",
    )
    ap.add_argument(
        "--files",
        nargs="*",
        default=None,
        help="skip git; treat these as the changed files",
    )
    ap.add_argument(
        "--list-tests",
        action="store_true",
        help="print mapped test paths, one per line, and exit",
    )
    ap.add_argument("--dry-run", action="store_true", help="print the plan and run nothing")
    ap.add_argument("--strict", action="store_true", help="exit 2 when anything was not run")
    ap.add_argument(
        "--lint-config",
        action="store_true",
        help="audit the config (checks absent from workflows, missing test paths, rules that "
        "never match); exit 1 on findings",
    )
    ap.add_argument(
        "--version", action="store_true", help="print the version and capability list, then exit"
    )
    ap.add_argument(
        "--sums", action="store_true", help="print SHA256SUMS.txt content for the distributed files"
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    try:
        a = _parser().parse_args(argv)
    except UsageError as e:
        print(f"ci_lite: TOOL ERROR (exit 3, never blocks): {e}", file=sys.stderr)
        return EXIT_ERROR

    if a.version:
        print(f"ci_lite {CI_LITE_VERSION} capabilities: {' '.join(CAPABILITIES)}")
        return EXIT_OK
    if a.sums:
        # bytes, not text: a Windows console/redirect would otherwise turn LF into CRLF
        sys.stdout.flush()
        sys.stdout.buffer.write(compute_sums(Path(__file__).resolve().parent).encode("ascii"))
        sys.stdout.buffer.flush()
        return EXIT_OK

    try:
        root = Path(_git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
        cfg = load_config(Path(a.config) if a.config else root / CONFIG_NAME)
        if a.lint_config:
            findings = lint_config(cfg, root)
            for f in findings:
                print(f"  LINT {f}")
            print(f"ci_lite --lint-config: {len(findings)} finding(s)")
            return EXIT_FAIL if findings else EXIT_OK
        if a.base:
            base, why = resolve_base(root, a.base), "--base"
        elif a.files is not None:  # no diff is taken, so no gh round-trip
            base, why = resolve_base(root, cfg.base), "settings.base"
        else:
            base, why = branch_base(root, resolve_base(root, cfg.base), cfg.base_from_pr)
        note = ""
        if a.files is not None:
            changed = sorted(a.files)
        else:
            changed, note = changed_files(root, base, cfg.include_untracked)
            if why == "PR base" and not changed_files(root, base, False)[0]:
                # Fail closed: a narrowed base showing NO committed change while settings.base shows
                # some is far likelier a wrong base than a clean branch. Never report that as a pass.
                wide_base = resolve_base(root, cfg.base)
                if changed_files(root, wide_base, False)[0]:
                    base, why = wide_base, f"settings.base: PR base {base} showed no commits"
                    changed, note = changed_files(root, base, cfg.include_untracked)
        plan = build_plan(cfg, changed, root)
    except ConfigError as e:
        print(f"ci_lite: CONFIG/GIT ERROR (exit 3, never blocks): {e}", file=sys.stderr)
        return EXIT_ERROR

    if a.list_tests:
        # Machine-readable: nothing but paths. A "too wide" change prints nothing, and a caller
        # must treat an empty list as "run the full suite", never as "no tests needed".
        if not plan.wide and not plan.unmapped:
            print("\n".join(plan.test_paths))
        return EXIT_OK

    print(
        f"ci_lite {CI_LITE_VERSION}: {len(changed)} changed file(s) vs {base} ({why})"
        + (f"  [{note}]" if note else "")
    )
    not_run: list[str] = []
    if note:
        not_run.append(note)
    if plan.wide:
        not_run.append(
            "tests: change touches shared files ("
            + ", ".join(plan.wide[:3])
            + (" ..." if len(plan.wide) > 3 else "")
            + ") -- full suite runs on GitHub"
        )
    for p in plan.missing_tests:
        not_run.append(f"tests: mapped path does not exist: {p}")
    if plan.unmapped:
        not_run.append(
            "no rule maps: "
            + ", ".join(plan.unmapped[:5])
            + (" ..." if len(plan.unmapped) > 5 else "")
        )

    timings = load_timings(root)
    jobs = build_jobs(cfg, plan, timings)
    budget = cfg.budget_seconds

    if a.dry_run:
        mode = "one batched invocation" if cfg.test_batch else "one invocation per path"
        for j in jobs:
            est = f"  [est {j.est:.0f}s]" if j.est is not None else ""
            if j.kind == "check":
                print(f"  would check: {j.label}  ({j.nfiles} file(s)){est}")
            else:
                for p in j.paths:
                    print(f"  would test:  {p}")
                if cfg.test_batch:
                    print(f"    ({mode}){est}")
        for d in plan.deduped:
            print(f"  deduped (same command as an earlier check): {d}")
        _report_not_run(not_run)
        return EXIT_OK

    t0 = time.monotonic()
    failed = tool_error = any_killed = tests_failed = False
    for j in jobs:
        if j.kind == "tests" and tests_failed:
            not_run.append(f"tests not reached after a failure: {j.label}")
            continue
        left = budget - (time.monotonic() - t0)
        if left <= 0:
            not_run.append(f"{j.kind} skipped, budget {budget}s spent: {j.label}")
            continue
        if j.est is not None and j.est > left:
            not_run.append(
                f"{j.kind} skipped before start: estimated {j.est:.0f}s > {left:.0f}s left "
                f"of the {budget}s budget: {j.label}"
            )
            continue
        ts = time.monotonic()
        rc, out, killed = run(j.argv, root, left)
        dur = time.monotonic() - ts
        name = j.label if j.kind == "check" else f"tests {j.label}"
        if killed:  # incomplete, not failed
            any_killed = True
            record_timing(timings, j.key, dur, lower_bound=True)
            print(f"  stop {name} (budget)")
            not_run.append(f"{j.kind} killed at the {budget}s budget, result unknown: {j.label}")
            continue
        record_timing(timings, j.key, dur)
        pytest = is_pytest(j.argv)
        if pytest and rc == 5:
            print(f"  none {name} (collected 0)")
            not_run.append(f"{j.kind}: pytest collected 0 tests, nothing ran: {j.label}")
            continue
        if rc == 127 or (pytest and rc in (3, 4)):
            tool_error = True
            why = "command not found" if rc == 127 else f"pytest internal/usage error (exit {rc})"
            print(f"  ERR  {name} -- {why}; tool problem, not a test result")
            print(_indent(out))
            not_run.append(f"{j.kind} could not run ({why}): {j.label}")
            continue
        suffix = f" ({j.nfiles} file(s))" if j.kind == "check" else ""
        print(f"  {'ok  ' if rc == 0 else 'FAIL'} {name}{suffix}")
        if rc != 0:
            failed = True
            print(_indent(out))
            if j.kind == "tests":
                tests_failed = True  # first failing tree is enough feedback; the rest is listed
    save_timings(root, timings)
    _report_not_run(not_run)
    seconds = time.monotonic() - t0

    if failed:
        rc_, outcome, word = EXIT_FAIL, "fail", "FAILED"
    elif tool_error:
        rc_, outcome, word = EXIT_ERROR, "error", "TOOL ERROR (exit 3, never blocks)"
    elif not_run:
        rc_ = EXIT_PARTIAL if a.strict else EXIT_OK
        outcome, word = "partial", "PARTIAL (passed what ran)"
    else:
        rc_, outcome, word = EXIT_OK, "pass", "passed"
    print(f"ci_lite: {word} in {seconds:.0f}s -- local only; GitHub Actions remains the gate")
    try:
        head = _git(root, "rev-parse", "HEAD").strip()
    except ConfigError:
        head = None
    append_telemetry(
        root,
        {
            "ts": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
            "version": CI_LITE_VERSION,
            "head": head,
            "n_changed": len(changed),
            "mapped_pct": plan.mapped_pct,
            "wide": bool(plan.wide),
            "seconds": round(seconds, 1),
            "outcome": outcome,
            "exit": rc_,
            "killed": any_killed,
            "not_run": len(not_run),
        },
    )
    return rc_


if __name__ == "__main__":
    sys.exit(main())
