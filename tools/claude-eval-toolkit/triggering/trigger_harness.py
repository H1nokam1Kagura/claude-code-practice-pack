#!/usr/bin/env python3
"""Real-environment skill-triggering / routing harness.

Unlike ../../claude-authoring-toolkit/eval_skills.py (which asks a judge model a per-skill yes/no
question about one description), this drives the ACTUAL skills under test through `claude -p` on
subscription auth and records WHICH skill each query routes to. It is the only one of the two that
measures INTER-SKILL COMPETITION -- mis-routes between neighbours that each look fine in
isolation.

Detection: parse the stream-json for the `Skill` tool_use and read input.skill. The probe is
killed the instant a skill is detected, so the launched skill never runs its full body.

WHY THIS IS NOT A HOSTED CI JOB, and what runs there instead
    It cannot be. It strips ANTHROPIC_API_KEY and ANTHROPIC_BASE_URL from the child environment
    by design and runs on subscription auth; it needs the `claude` CLI on PATH and a populated
    skills directory to copy into each probe. A hosted runner has none of that. So the live
    routing run is a local / self-hosted gate, and what CI runs is --self-test: offline, free, no
    CLI, no key, and it gates the scoring and the exit contract -- which is where the first two
    defects below actually were -- plus the confinement suite, which is where the third was.

TWO DEFECTS THE SOURCE OF THIS FILE SHIPPED WITH, both worth stating
    1. NO EXIT CONTRACT AT ALL. main() returned None and there was no sys.exit, so the harness
       exited 0 at 0% routing accuracy. It reported; it did not gate. A number nothing acts on
       is a number nobody reads.
    2. AN UNRUN PROBE SCORED AS A CORRECT ONE. detect_route returned the string "none" for
       three completely different outcomes: the model deliberately answered without a skill,
       the probe timed out, and the `claude` binary was not there at all. Every query whose
       expected_skill is "none" therefore counted as CORRECT when nothing had run -- so an
       environment with no CLI installed did not fail, it reported partial accuracy. Routed-to-
       nothing and could-not-ask are now different states, and only the first is scoreable.

THE THIRD DEFECT: PROBES COULD WRITE
    Probes ran `claude -p` in the REAL home and config dir with the normal tool set and
    permissions, and were only killed once a Skill fired. A probe that picked NO skill therefore
    ran its full budget as an ordinary agent session -- and in the source environment, three such
    probes edited live memory files and re-ran an index generator before anyone noticed. They
    also wrote their transcripts into a corpus other evals measured. Every probe is now:
      * Skill-ONLY. `--tools Skill` removes every other built-in from the tool set; the
        `--allowedTools Skill` and `--disallowedTools` lists back it up; `--strict-mcp-config`
        with an empty `--mcp-config` drops every MCP server (MCP tools write too);
        `--permission-mode dontAsk` + `--permission-prompts none` deny anything not pre-approved
        without asking. Never a bypass mode. `--no-session-persistence` keeps the transcript out
        of any corpus. These flags are what the source used against the CLI it ran on; re-read
        your CLI's own `--help` before trusting them on another version.
      * VERIFIED, not assumed: the stream's system/init event must arrive BEFORE any model event
        and must report tools == [Skill], an empty MCP server list, and memory paths and cwd
        inside the sandbox. A missing init, or an init that omits any of those fields, is a
        violation -- it fails closed. Anything else kills the probe at once and records it
        `unsafe` -- unmeasured, so the run fails rather than scoring it. This is the guard that
        still holds if a flag above stops meaning what it meant.
      * ISOLATED: a throwaway root per probe holds a fresh CLAUDE_CONFIG_DIR (HOME and
        USERPROFILE point at the root too) containing only the skill directories under test
        (`--copy`: `commands` and/or `skills`, nothing else is accepted) plus the minimum for
        auth, and an EMPTY cwd. No plugins, settings or hooks are copied (hooks run shell), and a
        skill that declares its OWN hooks (frontmatter `hooks:` or a hooks.json) is refused before
        any probe runs. The root is deleted after the probe.
      * BOUNDED: a probe that has not fired a Skill by --deadline (default 45 s) is killed -- the
        whole process tree, including descendants that outlive the launcher (a POSIX process
        group; a Windows Job Object) -- and recorded as "no skill", provided the model had started
        answering. A probe that never produced a model event by the deadline is still `timeout`
        (unmeasured), so defect 2's fix is preserved. A run that ends in an ERROR result is
        `error` (unmeasured), never a no-skill answer.

    WHAT THIS IS NOT. Redirecting HOME and the config dir is not an operating-system sandbox: a
    process that escaped the tool restriction could still reach any file the user can. The
    confinement here is the CLI's own tool restriction, verified per probe from its init event,
    plus refusing hook-bearing skills. The offline tests (test_trigger_harness.py) are command-
    construction and fake-CLI regressions: they prove the flags are sent, the init check fails
    closed and the kill reaches descendants, NOT that a given real CLI version honours the flags.
    Re-check with a canary against your real CLI, inside an OS-level sandbox, before relying on it.

EVAL-SET SCHEMA (JSON list)
  [{"query": "...", "expected_skill": "incident-triage" | "none"}, ...]
  'expected_skill' is the command/skill name that SHOULD fire ("none" = the model should answer
  directly). See routing-eval.example.json.

USAGE
  python trigger_harness.py --eval-set routing-eval.example.json --out results.json \\
      --config-from ../../claude-authoring-toolkit/examples --copy skills
  python trigger_harness.py --eval-set my-set.json --out r.json --threshold 0.90 --deadline 30
  python trigger_harness.py --self-test          # offline; no CLI, no key, no network

AUTH IN THE SANDBOX
  If CLAUDE_CODE_OAUTH_TOKEN is exported (a long-lived token from `claude setup-token`), it is
  passed through and NO credential file is copied -- the preferred form. Otherwise the source
  config's .credentials.json is copied into the sandbox (and deleted with it), plus the
  `oauthAccount`/`userID` keys of the global .claude.json and nothing else from it. A copied
  OAuth login that refreshes inside a probe does not write the rotated token back, so a long run
  on a copied login can leave the real login needing `claude auth login`; prefer the token.

EXIT CONTRACT
  0  every planned probe (queries x --runs) ran to a measurement and routing accuracy (the
     unrounded ratio) >= --threshold
  1  routing accuracy below threshold (a real failure), OR probes ran but some could not be
     measured -- including ONE failed run of a query whose other runs agree --, OR the eval set
     is empty. The last two are INCONCLUSIVE: the run measured less
     than it claims, and a partial measurement scored against a whole-set threshold is not a
     pass. Never silently downgraded.
  2  the harness cannot run in this environment at all -- no `claude` on PATH, or nothing to
     route to. A scope fact, not a defect, and what a hosted runner looks like. Nothing was
     measured; still never a pass.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

SKILL_NAME_RE = re.compile(r'"skill"\s*:\s*"([^"]+)"')

EXIT_OK, EXIT_FAIL, EXIT_SKIPPED = 0, 1, 2
EXIT_INCONCLUSIVE = 1  # ran and measured less than it claims -- a failure, same code as fail

DEFAULT_THRESHOLD = 0.80  # the same figure the two eval_skills.py use, deliberately

# The three outcomes that "none" used to collapse into. Only OK is scoreable.
STATUS_OK = "ok"                  # the probe ran to a verdict, skill or no skill
STATUS_TIMEOUT = "timeout"        # no model event by --deadline, or exited without a verdict
STATUS_UNAVAILABLE = "unavailable"  # the probe could not be launched at all
STATUS_DEADLINE = "deadline"      # model was answering, no Skill by --deadline: "no skill"
STATUS_UNSAFE = "unsafe"          # init missing, incomplete, or reporting a tool set / MCP / path we did not grant
STATUS_ERROR = "error"            # the run ended in an error result: not a no-skill verdict

# Scoreable statuses. DEADLINE is scoreable because the model was demonstrably live and had not
# routed: with Skill as its only tool there is nothing else it can be doing but answering.
SCOREABLE = (STATUS_OK, STATUS_DEADLINE)

NO_SKILL = "none"

DEFAULT_DEADLINE = 45  # seconds; well under the 200 s a free-running probe used to get

# -- probe restriction ------------------------------------------------------------------------
# The ONLY tool a probe gets. Routing is read off the Skill tool_use, so nothing else is needed.
PROBE_TOOLS = ("Skill",)
# Belt and braces behind --tools: denied by name even if a CLI version ignores --tools.
DISALLOWED_TOOLS = ("Bash", "PowerShell", "Edit", "MultiEdit", "Write", "NotebookEdit", "Read",
                    "Glob", "Grep", "WebFetch", "WebSearch", "Agent", "Task", "TodoWrite",
                    "Monitor", "SendMessage", "ToolSearch")
PERMISSION_MODE = "dontAsk"  # deny anything not pre-approved; never prompt, never bypass
EMPTY_MCP_CONFIG = '{"mcpServers":{}}'
# What gets copied into a probe's config dir by default: the skills under test, nothing else.
DEFAULT_COPY = ("commands", "skills")
# The ONLY selections --copy accepts. Plugins, settings, hooks and memory are never copied.
ALLOWED_COPY = frozenset(DEFAULT_COPY)
_FRONTMATTER_HOOKS = re.compile(r"^hooks\s*:", re.M)
# The only keys of the global .claude.json a probe needs (account identity for OAuth).
CLAUDE_JSON_KEYS = ("oauthAccount", "userID")


def probe_command(claude_cmd, query, model=None):
    """The full argv for one probe. Pure, so the restriction is assertable without a CLI."""
    cmd = list(claude_cmd) + [
        "-p", query, "--output-format", "stream-json", "--verbose", "--include-partial-messages",
        "--tools", ",".join(PROBE_TOOLS),
        "--allowedTools", ",".join(PROBE_TOOLS),
        "--disallowedTools", ",".join(DISALLOWED_TOOLS),
        "--permission-mode", PERMISSION_MODE,
        "--permission-prompts", "none",
        "--strict-mcp-config", "--mcp-config", EMPTY_MCP_CONFIG,
        "--no-session-persistence",
    ]
    if model:
        cmd += ["--model", model]
    return cmd


def real_config_dir(environ=None):
    environ = os.environ if environ is None else environ
    return Path(environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))


def _global_claude_json(source_config, environ):
    # With CLAUDE_CONFIG_DIR set the global config lives inside it; otherwise at ~/.claude.json.
    if environ.get("CLAUDE_CONFIG_DIR"):
        return Path(source_config) / ".claude.json"
    return Path(source_config).parent / ".claude.json"


def check_copy(copy):
    """--copy names whole top-level skill directories, nothing else: no separators, no '..', and
    only the selections in ALLOWED_COPY, so a selection can neither leave the sandbox nor bring
    plugins or settings (whose hooks run shell) into it."""
    copy = tuple(copy)
    bad = [c for c in copy if c not in ALLOWED_COPY]
    if bad or not copy:
        raise ValueError(f"--copy accepts only {sorted(ALLOWED_COPY)}; refused {bad or copy!r}")
    return copy


def hook_bearing(source_config, copy):
    """Relative paths of copied files that declare hooks. A skill's own frontmatter `hooks:` (or a
    hooks.json beside it) would RUN SHELL when the skill fires, whatever --tools says, so such a
    skill is refused rather than probed."""
    found = []
    for name in check_copy(copy):
        base = Path(source_config) / name
        if not base.is_dir():
            continue
        for f in sorted(base.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(source_config).as_posix()
            if f.name.lower() == "hooks.json":
                found.append(rel)
            elif f.suffix.lower() == ".md":
                text = f.read_text(encoding="utf-8", errors="replace")
                if text.startswith("---"):
                    end = text.find("\n---", 3)
                    if end != -1 and _FRONTMATTER_HOOKS.search(text[3:end]):
                        found.append(rel)
    return found


def make_sandbox(source_config, copy=DEFAULT_COPY, environ=None, parent=None):
    """Create one throwaway probe root. Returns (root, config_dir, cwd, env).

    root/config  the probe's CLAUDE_CONFIG_DIR: only `copy` subdirs + minimal auth
    root/cwd     the probe's working directory: empty

    Raises ValueError for a --copy selection outside ALLOWED_COPY or a hook-bearing skill.
    """
    environ = os.environ if environ is None else environ
    source_config = Path(source_config)
    copy = check_copy(copy)
    hooks = hook_bearing(source_config, copy)
    if hooks:
        raise ValueError(f"refusing to probe skills that declare hooks (they run shell when the "
                         f"skill fires): {hooks}")
    root = Path(tempfile.mkdtemp(prefix="trigger-probe-", dir=parent))
    config, cwd = root / "config", root / "cwd"
    config.mkdir()
    cwd.mkdir()
    for name in copy:
        src = source_config / name
        if src.is_dir():
            # symlinks=False: copy the target, so a probe never holds a link back into a repo
            shutil.copytree(src, config / name, symlinks=False, ignore_dangling_symlinks=True)

    env = child_env(environ)
    if not env.get("CLAUDE_CODE_OAUTH_TOKEN"):
        cred = source_config / ".credentials.json"
        if cred.is_file():
            shutil.copy2(cred, config / ".credentials.json")
    minimal = {"hasCompletedOnboarding": True}
    gj = _global_claude_json(source_config, environ)
    if gj.is_file():
        try:
            full = json.loads(gj.read_text(encoding="utf-8"))
            minimal.update({k: full[k] for k in CLAUDE_JSON_KEYS if k in full})
        except (OSError, ValueError):
            pass
    (config / ".claude.json").write_text(json.dumps(minimal), encoding="utf-8")

    env.update({"CLAUDE_CONFIG_DIR": str(config), "HOME": str(root), "USERPROFILE": str(root)})
    return root, config, cwd, env


def init_violations(event, sandbox_root):
    """Why a system/init event does NOT show the probe confined. Empty list = confined.

    Fails CLOSED: each field must be present and well-formed. A field the event omits is not
    evidence of confinement, so its absence is itself a violation."""
    bad = []
    tools = event.get("tools")
    if not isinstance(tools, list) or set(tools) != set(PROBE_TOOLS):
        bad.append(f"tools must be exactly {list(PROBE_TOOLS)}, init reported {tools!r}")
    if not isinstance(event.get("mcp_servers"), list):
        bad.append(f"init did not report its MCP servers: {event.get('mcp_servers')!r}")
    elif event["mcp_servers"]:
        bad.append(f"MCP servers present: {event['mcp_servers']}")
    root = os.path.normcase(os.path.abspath(str(sandbox_root)))

    def outside(p):
        p = os.path.normcase(os.path.abspath(str(p)))
        return not (p == root or p.startswith(root + os.sep))

    mp = event.get("memory_paths")
    if not isinstance(mp, dict) or not mp:
        bad.append(f"init did not report its memory paths: {mp!r}")
    else:
        for k, v in mp.items():
            for p in (v if isinstance(v, list) else [v]):
                if not isinstance(p, str) or not p or outside(p):
                    bad.append(f"memory path {k} outside sandbox or unreadable: {p!r}")
    cwd = event.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        bad.append(f"init did not report its cwd: {cwd!r}")
    elif outside(cwd):
        bad.append(f"cwd outside sandbox: {cwd}")
    return bad


class _WindowsJob:
    """A Job Object holding the probe and every process it starts. Killing the job kills the
    whole tree even after the launcher has exited -- taskkill /T cannot, because it walks the
    tree from a parent that may already be gone. Inert off Windows or if the API is unavailable."""

    def __init__(self, proc):
        self.handle = None
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p)
            k32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
            k32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
            k32.CloseHandle.argtypes = (wintypes.HANDLE,)
            job = k32.CreateJobObjectW(None, None)
            if job and k32.AssignProcessToJobObject(job, wintypes.HANDLE(int(proc._handle))):
                self.handle, self._k32 = job, k32
            elif job:
                k32.CloseHandle(job)
        except Exception:
            self.handle = None

    def kill(self):
        if self.handle:
            try:
                self._k32.TerminateJobObject(self.handle, 1)
                self._k32.CloseHandle(self.handle)
            except Exception:
                pass
            self.handle = None


def kill_tree(proc, job=None):
    """Kill the probe AND its descendants -- including when the launcher itself has already
    exited, since a surviving child can keep running and hold the stdout pipe open.
    POSIX: the probe leads its own session (start_new_session), so its pgid is its pid and the
    group is signalled whether or not the leader is still alive. Windows: the Job Object above;
    taskkill /T as a fallback while the launcher is still alive (a `claude` shim over node)."""
    if os.name == "nt":
        if job is not None:
            job.kill()
        if proc.poll() is None:
            try:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            except Exception:
                pass
    else:
        try:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=10)
    except Exception:
        pass


# Stripped from the `claude -p` child so it runs on subscription auth, which is the route real
# users have. ANTHROPIC_BASE_URL joins the key: a child inheriting a gateway base URL would send its
# subscription login to that gateway -- failing, or measuring a different route than the one being
# claimed. CLAUDECODE marks a nested session.
CHILD_ENV_STRIP = ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "CLAUDECODE")


def child_env(environ):
    return {k: v for k, v in environ.items() if k not in CHILD_ENV_STRIP}


def detect_route(query, model, deadline=DEFAULT_DEADLINE, claude_cmd=None,
                 source_config=None, copy=DEFAULT_COPY):
    """Run one confined `claude -p` probe. Returns (routed_skill, status).

    The status is the half that was missing. A returned ("none", STATUS_OK) means the model
    genuinely chose no skill; ("none", STATUS_TIMEOUT) means we never found out. Scoring the
    second as the first is what made an empty environment look partly correct.
    ("none", STATUS_DEADLINE) means the model was answering and had not routed by `deadline`.
    """
    if claude_cmd is None:
        exe = shutil.which("claude")
        if exe is None:
            return NO_SKILL, STATUS_UNAVAILABLE
        claude_cmd = [exe]
    if source_config is None:
        source_config = real_config_dir()
    root, _config, cwd, env = make_sandbox(source_config, copy=copy)
    try:
        return _run_probe(probe_command(claude_cmd, query, model), env, cwd, root, deadline)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _run_probe(cmd, env, cwd, root, deadline):
    popen_kw = {"start_new_session": True} if os.name != "nt" else {}
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL, cwd=str(cwd), env=env, **popen_kw)
    except (FileNotFoundError, OSError):
        return NO_SKILL, STATUS_UNAVAILABLE
    job = _WindowsJob(proc)

    state = {"skill": None, "buf": "", "pending": False, "sawresult": False,
             "live": False, "unsafe": None, "init": False, "error": None}
    done = threading.Event()

    def reader():
        try:
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                t = e.get("type")
                if t == "system" and e.get("subtype") == "init":
                    bad = init_violations(e, root)
                    if bad:
                        state["unsafe"] = "; ".join(bad)
                        done.set(); return
                    state["init"] = True
                    continue
                if t in ("assistant", "stream_event", "result") and not state["init"]:
                    # Nothing is measured before confinement has been SHOWN, not assumed.
                    state["unsafe"] = f"a {t} event arrived before any validated system/init event"
                    done.set(); return
                if t in ("assistant", "stream_event"):
                    state["live"] = True  # the model is answering: a deadline now means no-skill
                if t == "assistant":
                    for b in e.get("message", {}).get("content", []):
                        if b.get("type") == "tool_use" and b.get("name") == "Skill":
                            state["skill"] = (b.get("input") or {}).get("skill") or "?"
                            done.set(); return
                elif t == "stream_event":
                    ev = e.get("event", {})
                    et = ev.get("type")
                    if et == "content_block_start":
                        cb = ev.get("content_block", {})
                        if cb.get("type") == "tool_use" and cb.get("name") == "Skill":
                            inp = cb.get("input") or {}
                            if inp.get("skill"):
                                state["skill"] = inp["skill"]; done.set(); return
                            state["pending"] = True
                    elif et == "content_block_delta" and state["pending"]:
                        state["buf"] += ev.get("delta", {}).get("partial_json", "")
                        m = SKILL_NAME_RE.search(state["buf"])
                        if m:
                            state["skill"] = m.group(1); done.set(); return
                elif t == "result":
                    # A SUCCESSFUL result is a verdict: the run finished and chose no skill -- the
                    # ONLY path on which a "none" is a measurement. An error result is not.
                    if e.get("is_error") or e.get("subtype") != "success":
                        state["error"] = e.get("subtype") or "is_error"
                    else:
                        state["sawresult"] = True
                    done.set(); return
        except Exception:
            done.set()

        finally:
            done.set()  # stdout closed (process exited) also ends the wait

    th = threading.Thread(target=reader, daemon=True)
    th.start()
    hit_deadline = not done.wait(deadline)
    kill_tree(proc, job)
    th.join(timeout=5)
    try:
        proc.stdout.close()
    except Exception:
        pass

    if state["unsafe"]:
        print(f"UNSAFE probe killed: {state['unsafe']}", file=sys.stderr, flush=True)
        return NO_SKILL, STATUS_UNSAFE
    if state["skill"]:
        return state["skill"], STATUS_OK
    if state["error"]:
        return NO_SKILL, STATUS_ERROR
    if state["sawresult"]:
        return NO_SKILL, STATUS_OK
    if state["live"] and hit_deadline:
        return NO_SKILL, STATUS_DEADLINE
    # exited early without a verdict, or never produced a model event: unmeasured
    return NO_SKILL, STATUS_TIMEOUT


def score(evalset, results, runs_per_query):
    """Pure scoring. `results` maps index -> list of (routed, status).

    Accuracy is over the SCOREABLE queries only, and the count of unscoreable ones is carried
    beside it rather than folded in -- an accuracy computed over a shrinking denominator that
    does not say it shrank is the same lie in a different shape.
    """
    per_query, confusion = [], defaultdict(Counter)
    correct = scoreable = 0
    unmeasured, partial = [], []

    for i, item in enumerate(evalset):
        exp = item.get("expected_skill", NO_SKILL)
        pairs = results.get(i, [])
        ok_routes = [r for r, s in pairs if s in SCOREABLE]
        bad = [s for _, s in pairs if s not in SCOREABLE]
        bad += ["not run"] * max(0, runs_per_query - len(pairs))   # a planned run that never reported

        if not ok_routes:
            unmeasured.append({"query": item["query"], "expected_skill": exp,
                               "statuses": sorted(set(bad)) or ["no runs"]})
            per_query.append({"query": item["query"], "expected_skill": exp,
                              "routed_runs": [], "routed_majority": None,
                              "stable": False, "pass": None,
                              "unmeasured": sorted(set(bad)) or ["no runs"]})
            continue

        scoreable += 1
        majority = Counter(ok_routes).most_common(1)[0][0]
        hit = majority == exp
        correct += hit
        confusion[exp][majority] += 1
        per_query.append({
            "query": item["query"], "expected_skill": exp,
            "routed_runs": ok_routes, "routed_majority": majority,
            "stable": len(set(ok_routes)) == 1, "pass": bool(hit),
            "partial_runs": len(bad) or None,
        })
        if bad:
            partial.append({"query": item["query"], "expected_skill": exp, "statuses": sorted(set(bad))})

    return {
        "n_queries": len(evalset),
        "runs_per_query": runs_per_query,
        "scoreable": scoreable,
        "unmeasured": len(unmeasured),
        "unmeasured_detail": unmeasured,
        "partial": len(partial),
        "partial_detail": partial,
        "correct": correct,
        # presentation only: the gate compares correct/scoreable, never this rounded figure
        "routing_accuracy": round(correct / scoreable, 3) if scoreable else 0.0,
        "confusion": {k: dict(v) for k, v in confusion.items()},
        "per_query": per_query,
    }


def verdict(summary, threshold):
    """(exit_code, one-line reason). The whole contract lives here so the self-test can drive
    it without a subprocess."""
    if summary["n_queries"] == 0:
        return EXIT_INCONCLUSIVE, ("INCONCLUSIVE: the eval set is empty -- nothing was asked, "
                                   "so there is nothing to pass")
    if summary["scoreable"] == 0:
        return EXIT_INCONCLUSIVE, (
            f"INCONCLUSIVE: not one of {summary['n_queries']} queries could be measured. "
            f"This is what a missing or broken `claude` CLI looks like; it is NOT 0% accuracy "
            f"and it is NOT a pass")
    if summary["unmeasured"]:
        return EXIT_INCONCLUSIVE, (
            f"INCONCLUSIVE: {summary['unmeasured']} of {summary['n_queries']} queries could not "
            f"be measured. Accuracy {summary['routing_accuracy']:.3f} is over the "
            f"{summary['scoreable']} that ran, so it cannot be read against a whole-set "
            f"threshold")
    if summary.get("partial"):
        return EXIT_INCONCLUSIVE, (
            f"INCONCLUSIVE: {summary['partial']} of {summary['n_queries']} queries had runs that did "
            f"not run or could not be measured. A majority over the runs that survived is not the "
            f"majority of {summary['runs_per_query']} the harness was asked for")
    if summary["correct"] / summary["scoreable"] < threshold:
        return EXIT_FAIL, (
            f"FAIL: routing accuracy {summary['routing_accuracy']:.3f} is below the "
            f"{threshold:.2f} threshold ({summary['correct']}/{summary['scoreable']})")
    return EXIT_OK, (f"PASS: routing accuracy {summary['routing_accuracy']:.3f} "
                     f"({summary['correct']}/{summary['scoreable']}) at threshold "
                     f"{threshold:.2f}")


def run_live(args):
    if shutil.which("claude") is None:
        print("SKIPPED: no `claude` on PATH, so real routing cannot be measured here. This "
              "harness drives the INSTALLED command set on subscription auth and is a local / "
              "self-hosted gate by construction -- a hosted runner is the expected case for "
              "this message. Nothing was measured; this is not a pass.")
        return EXIT_SKIPPED

    evalset = json.loads(Path(args.eval_set).read_text(encoding="utf-8"))
    tasks = [(i, r) for i in range(len(evalset)) for r in range(args.runs)]
    results = defaultdict(list)

    source = Path(args.config_from) if args.config_from else real_config_dir()
    try:
        copy = check_copy(c for c in args.copy.split(",") if c)
        hooks = hook_bearing(source, copy)
    except ValueError as exc:
        print(f"SKIPPED: {exc}. Nothing was measured; this is not a pass.")
        return EXIT_SKIPPED
    if hooks:
        print(f"SKIPPED: refusing to probe skills that declare hooks, which run shell when the "
              f"skill fires whatever --tools says: {hooks}. Nothing was measured; this is not a pass.")
        return EXIT_SKIPPED
    if not any((source / c).is_dir() for c in copy):
        print(f"SKIPPED: none of {list(copy)} exists under {source}, so there are no skills to "
              f"route to. Nothing was measured; this is not a pass.")
        return EXIT_SKIPPED

    def work(t):
        i, _ = t
        return (i,) + detect_route(evalset[i]["query"], args.model, args.deadline,
                                   source_config=source, copy=copy)

    done_n = 0
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = [ex.submit(work, t) for t in tasks]
        for f in as_completed(futs):
            i, routed, status = f.result()
            results[i].append((routed, status))
            done_n += 1
            tag = (routed if status == STATUS_OK else
                   f"{routed} (deadline)" if status == STATUS_DEADLINE else status.upper())
            print(f"[{done_n}/{len(tasks)}] q{i} -> {tag}", flush=True)

    summary = score(evalset, results, args.runs)
    code, reason = verdict(summary, args.threshold)
    per_query = summary.pop("per_query")
    Path(args.out).write_text(json.dumps(
        {"summary": summary, "threshold": args.threshold, "verdict": reason,
         "per_query": per_query}, indent=2), encoding="utf-8")

    print("\n=== SUMMARY ===")
    print(json.dumps(summary, indent=2))
    print(f"\nwrote {args.out}")
    print(reason)
    return code


# -- negative controls ------------------------------------------------------------------------
def self_test():
    """Offline. Drives score() and verdict() directly -- no CLI, no key, no network.

    These are the controls the two shipped defects would have failed: the exit contract (there
    was none) and the unrun-probe-scored-as-correct case (there was no status).
    """
    controls, failed = [], []

    def control(label, expect_code, evalset, results, threshold=DEFAULT_THRESHOLD):
        summary = score(evalset, results, runs_per_query=1)
        got, reason = verdict(summary, threshold)
        ok = got == expect_code
        controls.append((label, ok, expect_code, got, reason))
        if not ok:
            failed.append((label, expect_code, got, reason))

    q = [{"query": "a", "expected_skill": "alpha"},
         {"query": "b", "expected_skill": "beta"},
         {"query": "c", "expected_skill": NO_SKILL}]

    control("all correct passes", EXIT_OK, q,
            {0: [("alpha", STATUS_OK)], 1: [("beta", STATUS_OK)], 2: [(NO_SKILL, STATUS_OK)]})

    control("a mis-route below threshold fails", EXIT_FAIL, q,
            {0: [("beta", STATUS_OK)], 1: [("alpha", STATUS_OK)], 2: [(NO_SKILL, STATUS_OK)]})

    # THE defect. Every probe unavailable, one query expecting "none": the old code scored that
    # query correct and reported 33% accuracy with exit 0.
    control("nothing measurable is INCONCLUSIVE, not partial accuracy", EXIT_INCONCLUSIVE, q,
            {0: [(NO_SKILL, STATUS_UNAVAILABLE)], 1: [(NO_SKILL, STATUS_UNAVAILABLE)],
             2: [(NO_SKILL, STATUS_UNAVAILABLE)]})

    control("a single unmeasured query is INCONCLUSIVE even when the rest are perfect",
            EXIT_INCONCLUSIVE, q,
            {0: [("alpha", STATUS_OK)], 1: [("beta", STATUS_OK)], 2: [(NO_SKILL, STATUS_TIMEOUT)]})

    control("a live probe killed at the deadline scores as no-skill", EXIT_OK, q,
            {0: [("alpha", STATUS_OK)], 1: [("beta", STATUS_OK)], 2: [(NO_SKILL, STATUS_DEADLINE)]})

    control("an UNSAFE probe is unmeasured, never scored", EXIT_INCONCLUSIVE, q,
            {0: [("alpha", STATUS_OK)], 1: [("beta", STATUS_OK)], 2: [(NO_SKILL, STATUS_UNSAFE)]})

    control("an empty eval set is INCONCLUSIVE, not a vacuous pass", EXIT_INCONCLUSIVE, [], {})

    # a real "none" is still a real measurement
    control("a deliberate no-skill answer scores as correct", EXIT_OK,
            [{"query": "c", "expected_skill": NO_SKILL}], {0: [(NO_SKILL, STATUS_OK)]})

    control("a skill firing where none was expected fails", EXIT_FAIL,
            [{"query": "c", "expected_skill": NO_SKILL}], {0: [("alpha", STATUS_OK)]})

    control("threshold is honoured: 0.67 passes at 0.60", EXIT_OK, q,
            {0: [("alpha", STATUS_OK)], 1: [("beta", STATUS_OK)], 2: [("alpha", STATUS_OK)]},
            threshold=0.60)
    control("threshold is honoured: 0.67 fails at 0.90", EXIT_FAIL, q,
            {0: [("alpha", STATUS_OK)], 1: [("beta", STATUS_OK)], 2: [("alpha", STATUS_OK)]},
            threshold=0.90)

    # majority voting across runs, and accuracy over the scoreable denominator
    control("majority across runs decides", EXIT_OK,
            [{"query": "a", "expected_skill": "alpha"}],
            {0: [("alpha", STATUS_OK), ("beta", STATUS_OK), ("alpha", STATUS_OK)]})
    control("an error result is unmeasured, never a no-skill answer", EXIT_INCONCLUSIVE,
            [{"query": "c", "expected_skill": NO_SKILL}], {0: [(NO_SKILL, STATUS_ERROR)]})

    # The child must run on subscription auth: no API key, no gateway base URL, no auth token.
    stripped = child_env({"ANTHROPIC_API_KEY": "FAKE-TOKEN-0000",
                          "ANTHROPIC_BASE_URL": "https://gateway.example.invalid",
                          "ANTHROPIC_AUTH_TOKEN": "FAKE-TOKEN-0000", "CLAUDECODE": "1", "PATH": "p"})
    ok = stripped == {"PATH": "p"}
    label = "child env strips key, base URL, auth token, CLAUDECODE"
    controls.append((label, ok, EXIT_OK, EXIT_OK if ok else EXIT_FAIL, f"got {sorted(stripped)}"))
    if not ok:
        failed.append((label, EXIT_OK, EXIT_FAIL, f"got {sorted(stripped)}"))

    # The confinement regression suite (fake claude binary, canary file). Run here so the CI
    # step that already runs --self-test gates it too.
    import unittest
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    suite = unittest.defaultTestLoader.loadTestsFromName("test_trigger_harness")
    res = unittest.TextTestRunner(stream=sys.stderr, verbosity=1).run(suite)
    label = f"confinement regression suite ({res.testsRun} tests)"
    ok = res.wasSuccessful() and res.testsRun > 0
    controls.append((label, ok, EXIT_OK, EXIT_OK if ok else EXIT_FAIL, "see unittest output"))
    if not ok:
        failed.append((label, EXIT_OK, EXIT_FAIL, "see unittest output"))

    width = max(len(c[0]) for c in controls)
    for label, ok, expect, got, reason in controls:
        print(f"  {'ok  ' if ok else 'FAIL'}  {label:<{width}}  expected {expect}, got {got}")
    print("=" * 78)
    if failed:
        print(f"SELF-TEST: FAIL ({len(failed)} of {len(controls)} controls)")
        for label, expect, got, reason in failed:
            print(f"  - {label}: expected {expect}, got {got} -- {reason}")
        return EXIT_FAIL
    print(f"SELF-TEST: PASS ({len(controls)} controls)")
    return EXIT_OK


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--eval-set")
    ap.add_argument("--model", default=None)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--deadline", "--timeout", dest="deadline", type=float,
                    default=DEFAULT_DEADLINE,
                    help=f"seconds a probe may run without firing a Skill before it is killed "
                         f"and recorded as no-skill (default {DEFAULT_DEADLINE}); --timeout is "
                         f"the old name")
    ap.add_argument("--config-from", default=None,
                    help="config dir to copy the skills under test from (default "
                         "$CLAUDE_CONFIG_DIR or ~/.claude). Only --copy subdirs and auth are "
                         "copied; the probe never runs in it")
    ap.add_argument("--copy", default=",".join(DEFAULT_COPY),
                    help=f"comma-separated subdirs copied into each probe's config dir "
                         f"(default {','.join(DEFAULT_COPY)})")
    ap.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD,
                    help=f"routing accuracy at or above which the run passes "
                         f"(default {DEFAULT_THRESHOLD})")
    ap.add_argument("--out")
    ap.add_argument("--self-test", action="store_true",
                    help="offline controls over scoring and the exit contract; no CLI, no key")
    args = ap.parse_args()

    if args.self_test:
        return self_test()
    if not args.eval_set or not args.out:
        ap.error("--eval-set and --out are required for a live run "
                 "(or pass --self-test to run the offline controls)")
    return run_live(args)


if __name__ == "__main__":
    sys.exit(main())
