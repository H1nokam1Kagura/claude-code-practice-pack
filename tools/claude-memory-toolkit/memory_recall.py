#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""memory_recall.py -- make "check memory" mechanical.

WHY THIS EXISTS
---------------
The auto-loaded MEMORY.md index shows each memory as a short hook line, and every topic file past the
index is not loaded at all. So a relevant lesson is usually NOT in context, and its index line is too
short to trigger recognition -- the model re-derives instead. And "check memory" itself, typed as a
prompt, has no defined behaviour.

This script gives it one: rank every live (non-superseded) memory file against the prompt (or, for a
bare "check memory", against the recent conversation) and surface the top hits with their full
description and "How to apply" line.

TWO MODES
---------
  Hook (UserPromptSubmit): reads the hook JSON on stdin, injects up to HOOK_TOP hits above a relevance
    floor as additionalContext. SILENT when nothing clears the bar -- a hook that prints on every prompt
    gets tuned out. A memory already injected in this session is not injected again (an explicit
    "check memory" ignores that). Never blocks; any failure exits 0.
  CLI:  python memory_recall.py "rotate the signing key"   -> top 5, human-readable.
        python memory_recall.py --selftest                 -> canned checks on a throwaway store.

Scoring is BM25 over name / description (weighted x3) + body. The index is cached per memory store, and
only files whose mtime changed are re-read. READ-ONLY on the memory store: it writes only the cache and a
per-session "seen" file -- both in <config>/state/memory-recall/, a directory private to the user (0700;
files 0600, written by atomic replace, never through an existing path), NOT the shared temp directory, since
they hold memory descriptions -- and one log line per scored prompt (CLAUDE_MEMORY_RECALL_LOG, else
<logs>/memory-recall.jsonl; rotated to .1 past LOG_MAX_BYTES). Seen files older than SEEN_KEEP_S are
removed as new ones are written.

Configuration (environment):
  CLAUDE_MEMORY_DIR            the store (see memory_paths.py for the full precedence)
  CLAUDE_MEMORY_RECALL_LOG     the recall log
  CLAUDE_MEMORY_RECALL_MIN_SCORE  the hook's relevance floor (default 12; lower it for a very small store)
  CLAUDE_MEMORY_RECALL_WEAK    space-separated terms too generic to discriminate on YOUR store; they
                               score at 0.4x (default: a small generic set, below)
  CLAUDE_MEMORY_QUIET_ROOTS    a file listing folders (one per line, # comments) where recall must stay
                               silent -- e.g. a demo workspace that must never see private memories
                               (default <config>/memory-recall-quiet-roots.txt). MISSING = recall on.
                               PRESENT BUT UNUSABLE (unreadable, undecodable) = recall OFF everywhere:
                               a broken privacy guard fails closed. UTF-8 and UTF-16 (with BOM) are read.
"""
import collections
import glob
import hashlib
import importlib.util
import json
import math
import os
import re
import sys
import tempfile
import time

try:
    import secrets
except ImportError:    # pragma: no cover
    secrets = None

_mp_spec = importlib.util.spec_from_file_location(
    "memory_paths", os.path.join(os.path.dirname(os.path.abspath(__file__)), "memory_paths.py"))
memory_paths = importlib.util.module_from_spec(_mp_spec)
_mp_spec.loader.exec_module(memory_paths)

STATE = os.path.join(memory_paths.config_dir(), "state", "memory-recall")
SEEN_KEEP_S = 7 * 86400        # a session's seen file outlives the session by this much, then is removed
SEEN_SWEEP_MAX = 20            # seen files removed per hook call, at most
LOG_MAX_BYTES = 5 * 1024 * 1024
HOOK_TOP, CLI_TOP = 2, 5

def _float_env(name, default):
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


# BM25 scores grow with store size (rarer terms score higher), so this floor suits a store of a few dozen
# memories or more; a very small store may need it lowered. Below it a hit is mostly noise.
HOOK_MIN_SCORE = _float_env("CLAUDE_MEMORY_RECALL_MIN_SCORE", 12.0)
MIN_TERMS = 2                 # "yes", "merge", "go" never trigger recall
CONTEXT_BUDGET = 900          # chars injected per prompt, total
QUIET_ROOTS = os.environ.get("CLAUDE_MEMORY_QUIET_ROOTS") or os.path.join(
    memory_paths.config_dir(), "memory-recall-quiet-roots.txt")
RECALL_LOG = os.environ.get("CLAUDE_MEMORY_RECALL_LOG") or os.path.join(memory_paths.logs_dir(), "memory-recall.jsonl")


def _read_roots(path):
    """The listed roots; [] when the file does not exist; None when it exists but cannot be used (unreadable,
    undecodable, or UTF-16 without a BOM, which decodes to NULs) -- the caller then FAILS CLOSED."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return []
    except Exception:
        return None
    enc = "utf-8"
    for bom, e in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if raw.startswith(bom):
            enc = e
            break
    try:
        text = raw.decode(enc)
    except Exception:
        return None
    if "\x00" in text:
        return None
    return [l.strip() for l in text.splitlines() if l.strip() and not l.strip().startswith("#")]


def _path_forms(p):
    """Comparable spellings of a path: as written and with links/junctions resolved; slashes and case folded
    (folding case can only make a root match MORE, which is the safe direction for a privacy guard)."""
    out = set()
    for q in (p, _realpath(p)):
        q = (q or "").replace("\\", "/").rstrip("/").lower()
        if q:
            out.add(q)
    return out


def _realpath(p):
    try:
        return os.path.realpath(p)
    except Exception:
        return ""


def in_quiet_root(cwd, roots_file=None):
    """True when cwd is under a folder listed in the quiet-roots file, compared both as written and with
    links resolved (an alias of a quiet folder is quiet). A missing file -> False (recall on). A file that
    exists but cannot be read or decoded -> True (recall off: a broken guard fails closed). A root needs 2+
    path segments ('/srv/demo', 'C:/Demo'), so a stray 'C:' or '/home' line cannot quiet a whole drive."""
    try:
        roots = _read_roots(roots_file or QUIET_ROOTS)
        if roots is None:
            return True
        if not cwd:
            return False
        here = _path_forms(cwd)
        for line in roots:
            if len([s for s in line.replace("\\", "/").split("/") if s]) < 2:
                continue
            for root in _path_forms(line):
                if any(c == root or c.startswith(root + "/") for c in here):
                    return True
    except Exception:
        return True
    return False


STOP = set("""
a about above after again all also am an and any are as at be because been before being below
between both but by can could did do does doing dont down during each few for from further had
has have having he her here hers him his how i if in into is it its itself just let lets like me
more most my no nor not now of off on once only or other our out over own please same she should
so some such than that the their them then there these they this those through to too under
until up very was we were what when where which while who whom why will with would you your
yours yes ok okay go sure thanks thank check memory memories remember recall look find see make
need want use using used get got put run runs running do done also again still really maybe
thing things stuff way ways something anything everything one two three new old next last first
it's i'm don't can't won't that's what's there's here's
""".split())
# Terms too generic to discriminate between memories. Tune for YOUR store with CLAUDE_MEMORY_RECALL_WEAK:
# the words every one of your memories uses (a product name, the language you work in) belong here.
WEAK = set((os.environ.get("CLAUDE_MEMORY_RECALL_WEAK") or
            "data file files script scripts code build fix issue session sessions test tests").lower().split())


def tokens(text):
    return [t for t in re.findall(r"[a-z0-9][a-z0-9_]{2,}", text.lower().replace("-", "_"))
            if t not in STOP]


def split_frontmatter(raw):
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", raw, re.S)
    return (m.group(1), m.group(2)) if m else ("", raw)


def fm_field(fm, key):
    m = re.search(rf'^{key}:\s*(.+?)\s*$', fm, re.M)
    if not m:
        return ""
    v = m.group(1).strip()
    if v in (">", "|", ">-", "|-"):   # folded/literal block scalar: take the indented lines
        blk = re.search(rf'^{key}:\s*[>|]-?\s*\n((?:[ \t]+.+\n?)+)', fm, re.M)
        v = " ".join(l.strip() for l in blk.group(1).splitlines()) if blk else ""
    return v.strip().strip('"').strip("'")


def is_superseded(fm, body):
    # `index: false` usually sits indented under `metadata:`; the banner is a leading blockquote
    # ("> **Superseded by [[x]]**" / "> **ARCHIVED**"). Only the banner counts: a live memory may
    # mention "superseded by" in its body and must stay indexed.
    if re.search(r"^\s*index:\s*false\s*$", fm, re.M | re.I):
        return True
    for line in body.lstrip().splitlines()[:4]:
        if line.startswith(">") and re.search(r"superseded by|archived", line, re.I):
            return True
    return False


def how_to_apply(body):
    m = re.search(r"\*\*How to apply:?\*\*:?\s*(.+)", body)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else ""


def _state_dir():
    """<config>/state/memory-recall, created private to the user. None if it cannot be made safe."""
    try:
        os.makedirs(STATE, mode=0o700, exist_ok=True)
        if os.name == "posix":
            st = os.lstat(STATE)
            import stat as _stat
            if not _stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
                return None
            if st.st_mode & 0o077:
                os.chmod(STATE, 0o700)
        return STATE
    except Exception:
        return None


def _write_private(path, obj):
    """Write JSON to `path` atomically: a fresh 0600 temp file in the same directory, then os.replace. An
    existing file, link or hard link at `path` is replaced, never written through."""
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def cache_path(dirs):
    key = hashlib.sha256("\n".join(sorted(os.path.normcase(os.path.abspath(d)) for d in dirs))
                         .encode("utf-8")).hexdigest()[:16]
    return os.path.join(STATE, "index-%s.json" % key)


def build_index(dirs=None, project_dir=None):
    dirs = dirs or memory_paths.memory_dirs(project_dir=project_dir)
    # Two configured directories may be one store (a junction or symlink): dedupe on the resolved path, or
    # every memory is indexed twice.
    files, seen = [], set()
    for d in dirs:
        for f in glob.glob(os.path.join(d, "*.md")):
            real = os.path.normcase(os.path.realpath(f))
            if real in seen or os.path.basename(f).upper().startswith("MEMORY"):
                continue
            seen.add(real)
            files.append(f)
    # INCREMENTAL cache, keyed per file on mtime: only changed files are re-read -- usually zero or one per
    # prompt. A whole-index rebuild on every change is slow enough under load to hit the hook timeout.
    cache = cache_path(dirs)
    try:
        with open(cache, encoding="utf-8") as fh:
            c = json.load(fh)
        per_file = c.get("files", {}) if c.get("v") == 4 else {}
    except Exception:
        per_file = {}
    fresh, changed = {}, False
    for f in files:
        key = os.path.normcase(os.path.realpath(f))
        try:
            mt = os.path.getmtime(f)
        except OSError:
            continue
        hit = per_file.get(key)
        if hit and hit.get("mtime") == mt:
            fresh[key] = hit
            continue
        changed = True
        entry = {"mtime": mt, "doc": None}
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                raw = fh.read()
            fm, body = split_frontmatter(raw)
            if not is_superseded(fm, body):
                base = os.path.basename(f)
                name = fm_field(fm, "name") or base[:-3]
                desc = fm_field(fm, "description")
                # name and description weighted x3: the author's own statement of relevance
                tf = collections.Counter(tokens(name) * 3 + tokens(desc) * 3 + tokens(body[:4000]))
                if tf:
                    entry["doc"] = {"file": base, "path": os.path.abspath(f), "key": key,
                                    "name": name, "desc": desc,
                                    "apply": how_to_apply(body), "tf": tf, "len": sum(tf.values())}
        except Exception:
            pass
        fresh[key] = entry
    if (changed or len(fresh) != len(per_file)) and _state_dir():
        try:
            _write_private(cache, {"v": 4, "files": fresh})
        except Exception:
            pass
    docs = [e["doc"] for e in fresh.values() if e.get("doc")]
    df = collections.Counter()
    for d in docs:
        df.update(d["tf"].keys())
    avgdl = sum(d["len"] for d in docs) / max(len(docs), 1)
    return docs, df, avgdl


def rank(query_terms, docs, df, avgdl, k1=1.4, b=0.75):
    n = len(docs)
    q = collections.Counter(query_terms)
    out = []
    for d in docs:
        s = 0.0
        for t, qf in q.items():
            f = d["tf"].get(t, 0)
            if not f:
                continue
            idf = math.log(1 + (n - df.get(t, 0) + 0.5) / (df.get(t, 0) + 0.5))
            w = 0.4 if t in WEAK else 1.0
            s += w * idf * f * (k1 + 1) / (f + k1 * (1 - b + b * d["len"] / avgdl))
        if s > 0:
            out.append((s, d))
    out.sort(key=lambda x: -x[0])
    return out


def recent_conversation(transcript_path, max_msgs=6):
    """For a bare 'check memory': take terms from the last few turns of the transcript."""
    if not transcript_path or not os.path.exists(transcript_path):
        return ""
    msgs = []
    try:
        with open(transcript_path, encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()[-400:]
        for line in reversed(lines):
            try:
                e = json.loads(line)
            except Exception:
                continue
            m = e.get("message") or {}
            if e.get("type") not in ("user", "assistant"):
                continue
            c = m.get("content")
            if isinstance(c, list):
                c = " ".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
            if isinstance(c, str) and c.strip():
                msgs.append(c[:3000])
            if len(msgs) >= max_msgs:
                break
    except Exception:
        return ""
    return " ".join(msgs)


def fmt(hits, budget, full_paths=False):
    """(text, shown): the rendered lines within the budget and the hits they show. Only `shown` may be logged
    or marked seen -- a hit cut by the budget was never injected. full_paths: name each memory by its path
    (needed when the index spans several stores, where a bare file name is ambiguous)."""
    lines, shown, used = [], [], 0
    for h in hits:
        d = h[1]
        desc = d["desc"][:220] + ("..." if len(d["desc"]) > 220 else "")
        line = f"- {d.get('path') if full_paths and d.get('path') else d['file']}: {desc}"
        if d["apply"]:
            line += f"\n  Apply: {d['apply'][:180]}"
        if used + len(line) > budget and lines:
            break
        lines.append(line)
        shown.append(h)
        used += len(line)
    return "\n".join(lines), shown


MACHINE_PROMPT = re.compile(r"^<[A-Za-z][\w-]*[\s>/]")


def is_typed_prompt(prompt):
    """Recall is for prompts a person types. Task notifications, heartbeats and background-task events
    arrive on the same event, wrapped in a tag (<task-notification>, ...); left in, they outnumber typed
    prompts. A prompt that opens with a tag is skipped."""
    return not MACHINE_PROMPT.match((prompt or "").lstrip())


def _log_recall(sid, cwd, hits, suppressed, bare_check, log=None):
    """One JSONL line per scored prompt: what was injected and what once-per-session suppressed.
    memory_recall_report.py joins it with transcripts to measure open rate. Never blocks the hook."""
    log = log or RECALL_LOG
    try:
        os.makedirs(os.path.dirname(log), exist_ok=True)
        _rotate(log)
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": round(time.time(), 1), "sid": sid, "cwd": cwd, "bare": bare_check,
                                 "hits": [[h[1]["file"], round(h[0], 1), h[1].get("path")] for h in hits],
                                 "suppressed_seen": suppressed}) + "\n")
    except Exception:
        pass


def _rotate(path, cap=None):
    """Best-effort size cap: past LOG_MAX_BYTES the log moves to <log>.1 (replacing an older .1)."""
    try:
        if os.path.getsize(path) > (cap or LOG_MAX_BYTES):
            os.replace(path, path + ".1")
    except OSError:
        pass


def _sweep_seen(now=None):
    """Remove seen files of sessions idle for SEEN_KEEP_S (at most SEEN_SWEEP_MAX per call)."""
    now = time.time() if now is None else now
    removed = 0
    try:
        with os.scandir(STATE) as it:
            for e in it:
                if removed >= SEEN_SWEEP_MAX:
                    break
                if e.name.startswith("seen-") and e.name.endswith(".json") and \
                        now - e.stat(follow_symlinks=False).st_mtime > SEEN_KEEP_S:
                    try:
                        os.remove(e.path)
                        removed += 1
                    except OSError:
                        pass
    except OSError:
        pass


def hook():
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except Exception:
        return 0
    if not isinstance(data, dict):
        return 0
    if in_quiet_root(data.get("cwd")):
        return 0
    if not is_typed_prompt(data.get("prompt")):
        return 0
    prompt = (data.get("prompt") or "").strip()
    bare_check = bool(re.fullmatch(r"(please\s+)?(check|read|use)\s+(the\s+)?memor(y|ies)\W*", prompt.lower()))
    text = prompt
    if bare_check:
        text = recent_conversation(data.get("transcript_path")) or prompt
    terms = tokens(text)
    if len(set(terms)) < MIN_TERMS:
        return 0
    dirs = memory_paths.memory_dirs(project_dir=data.get("cwd"))
    docs, df, avgdl = build_index(dirs=dirs)
    hits = rank(terms, docs, df, avgdl)
    floor = 0.0 if bare_check else HOOK_MIN_SCORE
    hits = [h for h in hits if h[0] >= floor]
    # Once per session: without it a few files are re-injected turn after turn and almost never opened.
    # A file already injected this session is skipped so the next unseen hit above the floor can surface.
    # An explicit "check memory" ignores it.
    # Seen entries are keyed on the memory's canonical path, so two stores' same-named files stay distinct.
    # One session's prompts arrive one at a time, so the read-modify-write below needs no lock; the write is
    # an atomic replace, so a reader never sees a half-written file.
    sid = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("session_id") or ""))[:64]
    seen_path = os.path.join(STATE, "seen-%s.json" % sid) if sid else None
    seen = set()
    if seen_path:
        try:
            with open(seen_path, encoding="utf-8") as fh:
                seen = set(json.load(fh))
        except Exception:
            seen = set()
    suppressed = [] if bare_check else [h[1]["file"] for h in hits if h[1]["key"] in seen]
    if not bare_check:
        hits = [h for h in hits if h[1]["key"] not in seen]
    hits = hits[:HOOK_TOP if not bare_check else CLI_TOP]
    text, hits = fmt(hits, CONTEXT_BUDGET, full_paths=len(dirs) > 1)
    _log_recall(sid, data.get("cwd"), hits, suppressed, bare_check)
    if not hits:
        return 0
    if seen_path and _state_dir():
        try:
            _write_private(seen_path, sorted(seen | {h[1]["key"] for h in hits}))
        except Exception:
            pass
        _sweep_seen()
    head = ("Memory recall (automatic, ranked against the recent conversation because the user asked to "
            "check memory; open a file before relying on it):" if bare_check else
            "Memory recall (maybe relevant; open before relying):")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                             "additionalContext": head + "\n" + text}}))
    return 0


def cli(q):
    docs, df, avgdl = build_index()
    hits = rank(tokens(q), docs, df, avgdl)[:CLI_TOP]
    print(f"{len(docs)} memories indexed; query terms: {sorted(set(tokens(q)))}")
    for s, d in hits:
        print(f"\n{s:6.1f}  {d['name']}  ({d['file']})\n        {d['desc'][:300]}")
        if d["apply"]:
            print(f"        How to apply: {d['apply'][:220]}")
    return 0


SELFTEST_STORE = {
    "feedback_rotate_signing_key.md": ("rotate-signing-key", "Rotate the release signing key before it expires; "
                                       "the build fails closed on an expired certificate",
                                       "**How to apply:** check the certificate expiry date before every release."),
    "feedback_background_job_output.md": ("background-job-output", "A background python job shows no progress "
                                          "because redirected stdout is block buffered",
                                          "**How to apply:** run with python -u and flush each progress line."),
    "feedback_worktree_cleanup.md": ("worktree-cleanup", "Never remove a worktree whose branch is not merged; "
                                     "check the branch is merged first",
                                     "**How to apply:** list unmerged branches before any cleanup."),
    "reference_retired_rule.md": ("retired-rule", "Rotate the signing key monthly",
                                  "> **Superseded by [[rotate-signing-key]]**\n"),
}


def selftest():
    import shutil
    global STATE
    store = tempfile.mkdtemp(prefix="cmt_recall_selftest_")
    STATE = os.path.join(store, "state")      # never the real config directory
    ok = True
    try:
        for fname, (name, desc, body) in SELFTEST_STORE.items():
            with open(os.path.join(store, fname), "w", encoding="utf-8") as fh:
                fh.write("---\nname: %s\ndescription: %s\nmetadata:\n  type: feedback\n---\n%s\n" % (name, desc, body))
        docs, df, avgdl = build_index(dirs=[store])
        cases = [  # (query, the memory file that must rank first)
            ("the release signing certificate expired and the build failed", "feedback_rotate_signing_key.md"),
            ("background python script shows no output progress stdout", "feedback_background_job_output.md"),
            ("worktree cleanup safety unmerged branch", "feedback_worktree_cleanup.md"),
        ]
        for q, want in cases:
            top = [d["file"] for _, d in rank(tokens(q), docs, df, avgdl)[:1]]
            good = top == [want]
            ok &= good
            print(f"{'PASS' if good else 'FAIL'}  {q!r}\n      want {want}\n      got  {top}")
        retired = "reference_retired_rule.md" not in {d["file"] for d in docs}
        ok &= retired
        print(f"{'PASS' if retired else 'FAIL'}  a superseded memory is never indexed")
        for q in ["yes", "merge", "go ahead do it"]:  # must stay silent in hook mode
            silent = len(set(tokens(q))) < MIN_TERMS or not [h for h in rank(tokens(q), docs, df, avgdl)
                                                              if h[0] >= HOOK_MIN_SCORE]
            ok &= silent
            print(f"{'PASS' if silent else 'FAIL'}  silent on {q!r}")
        roots = os.path.join(store, "roots.txt")
        with open(roots, "w", encoding="utf-8") as fh:
            fh.write("# comment\nC:/Demo/Folder/Here\n")
        for cwd, want in [("C:\\Demo\\Folder\\Here", True), ("c:/demo/folder/here/sub", True),
                          ("C:/Demo/Folder/HereX", False), ("C:/Other", False), ("", False)]:
            got = in_quiet_root(cwd, roots)
            ok &= got == want
            print(f"{'PASS' if got == want else 'FAIL'}  quiet root {cwd!r} -> {got}")
        # A UTF-16 file (BOM) is read; an undecodable one fails CLOSED; a bare drive line quiets nothing; a
        # missing file leaves recall on.
        for data, cwd, want, label in [
                ("C:/Demo/Folder/Here\n".encode("utf-16"), "C:/Demo/Folder/Here", True, "utf-16 file is read"),
                (b"\x80\x81 not text\n", "C:/Other", True, "undecodable file fails closed"),
                (b"C:\n", "C:/Demo/Folder/Here", False, "bare drive line quiets nothing")]:
            with open(roots, "wb") as fh:
                fh.write(data)
            got = in_quiet_root(cwd, roots)
            ok &= got is want
            print(f"{'PASS' if got is want else 'FAIL'}  quiet root: {label} -> {got}")
        got = in_quiet_root("C:/Demo/Folder/Here", os.path.join(store, "absent.txt"))
        ok &= got is False
        print(f"{'PASS' if got is False else 'FAIL'}  quiet root: missing file leaves recall on -> {got}")
        for p, want in [("<task-notification>\n<task-id>b1</task-id>", False), ("  <system-reminder>x", False),
                        ("check memory for the cleanup rule", True), ("why is a < b here?", True), ("<3 thanks", True)]:
            got = is_typed_prompt(p)
            ok &= got == want
            print(f"{'PASS' if got == want else 'FAIL'}  typed prompt {p[:30]!r} -> {got}")
    finally:
        try:
            os.remove(cache_path([store]))
        except OSError:
            pass
        shutil.rmtree(store, ignore_errors=True)
    print("ALL PASS" if ok else "SOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
            sys.exit(selftest())
        if len(sys.argv) > 1:
            sys.exit(cli(" ".join(sys.argv[1:])))
        sys.exit(hook())
    except SystemExit:
        raise
    except Exception:
        sys.exit(0)   # a recall hook must never break a prompt
