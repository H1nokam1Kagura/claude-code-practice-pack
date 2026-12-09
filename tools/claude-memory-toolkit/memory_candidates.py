#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""memory_candidates.py -- find memory clean-up candidates for a curation pass. READ-ONLY on memories.

Meant to run unattended (a scheduled job, see the README); a person, or a curation session such as the one
../claude-session-toolkit/MEMORY-TENDING.md describes, reads its output and does the judging and the
writing. This script never edits a memory file.

Candidate kinds:
  stale_project    project_*.md untouched for STALE_DAYS and not linked from any live memory
                   modified within that window
  oversize         live memory over BODY_WARN bytes (recall shows only a short excerpt of any memory)
  long_description description over DESC_WARN chars (recall ranks on it)
  duplicate_pair   two live memories whose name+description overlap (the same test the write-time
                   duplicate nudge, memory_supersede_check.py, uses)
  recall_unopened  recalled >= RECALL_MIN times in the last OPENED_WINDOW_DAYS, and no transcript of that
                   same window shows a Read of it (recalls and opens are counted over one window)

Outputs (in <logs>, i.e. CLAUDE_MEMORY_LOGS, else <config>/logs):
  memory-candidates.json        {generated, live, counts, candidates: [{kind, files, detail, key}]}
Done ledger:
  memory-candidates-done.jsonl  one line per candidate that has been dispositioned. A candidate whose key is
                                in the ledger is not listed again. The key names the store (a hash of its
                                resolved path) and each file's content hash, so a disposition in one store
                                never hides the same file in another, and a file that changes after a
                                "kept" can come back.

One store per run: when CLAUDE_MEMORY_DIR names several, the run is refused (exit 2) rather than reading the
first and silently dropping the rest -- run once per store with --dir.

Usage:
  python memory_candidates.py [--dir <memory dir>]          # write the candidates file, print counts
  python memory_candidates.py --print 10                    # also print the first 10
  python memory_candidates.py --done KEY --outcome archived|folded|split|sharpened|kept
"""
import argparse
import collections
import datetime as dt
import glob
import hashlib
import importlib.util
import io
import json
import os
import re
import sys
import time

_mp_spec = importlib.util.spec_from_file_location(
    "memory_paths", os.path.join(os.path.dirname(os.path.abspath(__file__)), "memory_paths.py"))
memory_paths = importlib.util.module_from_spec(_mp_spec)
_mp_spec.loader.exec_module(memory_paths)

MEM = memory_paths.memory_dirs()[0]
LOGS = memory_paths.logs_dir()
OUT = os.path.join(LOGS, "memory-candidates.json")
DONE = os.path.join(LOGS, "memory-candidates-done.jsonl")
RECALL_LOG = os.environ.get("CLAUDE_MEMORY_RECALL_LOG") or os.path.join(LOGS, "memory-recall.jsonl")
PROJECTS = os.path.join(memory_paths.config_dir(), "projects")

STALE_DAYS, BODY_WARN, DESC_WARN, RECALL_MIN = 60, 6000, 200, 5
JAC, SHARED = 0.28, 9          # the same thresholds as memory_supersede_check.py
PAIR_MIN_JAC = 0.15            # the shared-count arm also needs this much overlap: without it, any two long
                               # descriptions pair up on generic words and the list is mostly noise
OPENED_WINDOW_DAYS = 120       # transcripts older than this are not scanned for opens
OUTCOMES = ("archived", "folded", "split", "sharpened", "kept")
_STOP = set((
    "the a an of to in for on and or is are be by with from as at this that not no "
    "into over per via vs etc was were has have had use used using when where "
    "which how what your you our we than then them they will would should can"
).split())


def _toks(s):
    return {w for w in re.findall(r"[a-z0-9]+", (s or "").lower()) if len(w) > 3 and w not in _STOP}


def _read(fp):
    try:
        with io.open(fp, encoding="utf-8") as fh:
            return fh.read()
    except Exception:
        return ""


def _live(t):
    m = re.match(r"^---\s*\n(.*?)\n---", t, re.S)
    fm = m.group(1) if m else ""
    if re.search(r"^\s*index:\s*false", fm, re.M):
        return False
    body = t[m.end():] if m else t
    return not re.match(r"\s*>\s*\*\*(ARCHIVED|SUPERSEDED|Superseded)", body)


def _field(t, k):
    m = re.search(r"^\s*%s:\s*(.*)$" % k, t.split("\n---", 2)[0] if t.startswith("---") else "", re.M)
    return m.group(1).strip().strip('"') if m else ""


def load_memories(mem=None):
    mem = mem or MEM
    store = hashlib.sha256(os.path.normcase(os.path.realpath(mem)).encode("utf-8")).hexdigest()[:8]
    out = {}
    for fp in glob.glob(os.path.join(mem, "*.md")):
        base = os.path.basename(fp)
        if base.upper().startswith("MEMORY"):
            continue
        t = _read(fp)
        if not t or not _live(t):
            continue
        out[base] = {
            "text": t, "name": _field(t, "name"), "desc": _field(t, "description"),
            "size": len(t.encode("utf-8")), "mtime": os.path.getmtime(fp),
            "sha": hashlib.sha256(t.encode("utf-8")).hexdigest()[:12], "store": store,
        }
    return out


def _key(kind, files, mems):
    store = mems[sorted(files)[0]].get("store") or "-"
    return kind + ":" + store + ":" + "+".join("%s@%s" % (f, mems[f]["sha"]) for f in sorted(files))


def _recall_counts(path=None, now=None):
    """Recalls per memory file within the last OPENED_WINDOW_DAYS -- the window _opened_ever() scans, so the
    two numbers describe the same period. Rows without a timestamp are not counted."""
    path = path or RECALL_LOG
    since = (now or time.time()) - OPENED_WINDOW_DAYS * 86400
    c = collections.Counter()
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if not isinstance(r, dict) or not isinstance(r.get("ts"), (int, float)) or r["ts"] < since:
                    continue
                for h in r.get("hits") or []:
                    n = h if isinstance(h, str) else (h[0] if isinstance(h, (list, tuple)) and h else
                                                      (h.get("file") if isinstance(h, dict) else ""))
                    if n:
                        c[n] += 1
    except OSError:
        pass
    return c


def _read_basenames(entry):
    """Base names of the files a transcript entry's Read tool calls opened."""
    msg = entry.get("message") if isinstance(entry, dict) else None
    content = msg.get("content") if isinstance(msg, dict) else None
    for b in content if isinstance(content, list) else []:
        if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "Read":
            fp = (b.get("input") or {}).get("file_path") if isinstance(b.get("input"), dict) else None
            if isinstance(fp, str) and fp:
                yield os.path.basename(fp.replace("\\", "/"))


def _opened_ever(names, projects=None):
    """Memory files, among `names`, that a Read tool call in a transcript of the last OPENED_WINDOW_DAYS
    opened (matched on the Read's own file_path, not on the name appearing anywhere in the line)."""
    seen = set()
    want = set(names)
    if not want:
        return seen
    for p in glob.glob(os.path.join(projects or PROJECTS, "*", "*.jsonl")):
        try:
            if time.time() - os.path.getmtime(p) > OPENED_WINDOW_DAYS * 86400:
                continue
            with open(p, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if '"Read"' not in line or ".md" not in line:
                        continue
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue
                    seen.update(set(_read_basenames(e)) & want)
        except OSError:
            continue
    return seen


def find_candidates(mems, now=None, recall=None, opened=None):
    now = now or time.time()
    cands = []
    recent = [m for m in mems.values() if now - m["mtime"] < STALE_DAYS * 86400]
    for f, m in mems.items():
        if f.startswith("project_") and now - m["mtime"] >= STALE_DAYS * 86400:
            slug = m["name"] or f[:-3]
            if not any("[[%s]]" % slug in r["text"] for r in recent if r is not m):
                cands.append(("stale_project", [f], "untouched %d days, no recent memory links it"
                              % ((now - m["mtime"]) // 86400)))
        if m["size"] > BODY_WARN:
            cands.append(("oversize", [f], "%d bytes" % m["size"]))
        if len(m["desc"]) > DESC_WARN:
            cands.append(("long_description", [f], "%d chars" % len(m["desc"])))
    toks = {f: _toks(m["name"] + " " + m["desc"] + " " + f.replace("_", " ")[:-3]) for f, m in mems.items()}
    names = sorted(toks)
    for i, a in enumerate(names):
        ta = toks[a]
        if len(ta) < 3:
            continue
        for b in names[i + 1:]:
            tb = toks[b]
            inter = ta & tb
            if not inter:
                continue
            jac = len(inter) / float(len(ta | tb))
            # Shared-word count alone fires on any two long descriptions; require real overlap too.
            if jac >= JAC or (len(inter) >= SHARED and jac >= PAIR_MIN_JAC):
                cands.append(("duplicate_pair", [a, b], "overlap %.2f, shared: %s" % (jac, ", ".join(sorted(inter)[:6]))))
    recall = recall if recall is not None else _recall_counts()
    heavy = [f for f, c in recall.items() if c >= RECALL_MIN and f in mems]
    opened = opened if opened is not None else _opened_ever(heavy)
    for f in heavy:
        if f not in opened:
            cands.append(("recall_unopened", [f], "recalled %d times in the last %d days, not opened in that window"
                          % (recall[f], OPENED_WINDOW_DAYS)))
    order = {"duplicate_pair": 0, "stale_project": 1, "recall_unopened": 2, "oversize": 3, "long_description": 4}
    out = [{"kind": k, "files": fs, "detail": d, "key": _key(k, fs, mems)} for k, fs, d in cands]
    out.sort(key=lambda c: (order[c["kind"]], c["files"]))
    return out


def load_done(path=None):
    path = path or DONE
    keys = set()
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    keys.add(json.loads(line)["key"])
                except Exception:
                    continue
    except OSError:
        pass
    return keys


def mark_done(key, outcome, path=None):
    path = path or DONE
    if outcome not in OUTCOMES:
        raise SystemExit("outcome must be one of: " + ", ".join(OUTCOMES))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"key": key, "outcome": outcome,
                             "at": dt.datetime.now().isoformat(timespec="seconds")}) + "\n")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", help="the memory directory (default: see memory_paths.py)")
    ap.add_argument("--print", type=int, default=0, dest="show")
    ap.add_argument("--done")
    ap.add_argument("--outcome")
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    if a.done:
        mark_done(a.done, a.outcome or "")
        print("recorded: %s -> %s" % (a.done, a.outcome))
        return 0
    if not a.dir and len(memory_paths.memory_dirs()) > 1:
        sys.stderr.write("memory-candidates: CLAUDE_MEMORY_DIR names %d stores; run once per store with --dir "
                         "(refusing rather than reading only the first)\n" % len(memory_paths.memory_dirs()))
        return 2
    out_path = a.out or OUT
    mems = load_memories(a.dir or MEM)
    done = load_done()
    cands = [c for c in find_candidates(mems) if c["key"] not in done]
    counts = collections.Counter(c["kind"] for c in cands)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump({"generated": dt.datetime.now().isoformat(timespec="seconds"), "live": len(mems),
                   "counts": dict(counts), "candidates": cands}, fh, indent=1)
    print("memory-candidates: live=%d total=%d %s -> %s" % (
        len(mems), len(cands), " ".join("%s=%d" % kv for kv in sorted(counts.items())), out_path))
    for c in cands[: a.show]:
        print("  [%s] %s -- %s" % (c["kind"], " + ".join(c["files"]), c["detail"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
