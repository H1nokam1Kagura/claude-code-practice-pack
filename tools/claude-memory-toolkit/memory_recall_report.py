#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""memory_recall_report.py -- measure whether memory recall is earning its place.

Reads the recall log (CLAUDE_MEMORY_RECALL_LOG, else <logs>/memory-recall.jsonl; one row per prompt the
recall hook scored) and the session transcripts under <config>/projects, and reports:

  - hit rate      : share of prompts that got at least one recalled memory
  - open rate     : share of recalled memories that the session then Read (same turn / ever)
  - repeat rate   : same memory recalled twice in one session (should be ~0 with the once-per-session
                    suppression in memory_recall.py)
  - concentration : share of all hits taken by the top 10 memories
  - a relevance sample (--sample N): prompt excerpt + recalled memory's description, written to a local
    CSV for a hand read. Prompts are verbatim and may be sensitive: the CSV stays local.

Measure a baseline on your own store before changing anything; the numbers mean nothing in the abstract.

Decision rule, printed with the numbers:
  relevant < 50% of the sample            -> tighten recall (a higher floor, fewer hits)
  relevant >= 50% but open rate stays low -> the injected snippet is doing the job; no change
  repeat rate > 2%                        -> the once-per-session suppression is broken

Exit codes: 0 report printed; 2 nothing to report (no log, or no rows in range) -- which is a finding about
the hook, not a pass.

Usage: python memory_recall_report.py [--dir <memory dir>] [--since YYYY-MM-DD] [--sample 30] [--out file.csv]
"""
import argparse
import collections
import csv
import datetime as dt
import glob
import importlib.util
import json
import os
import random
import re
import sys

_mp_spec = importlib.util.spec_from_file_location(
    "memory_paths", os.path.join(os.path.dirname(os.path.abspath(__file__)), "memory_paths.py"))
memory_paths = importlib.util.module_from_spec(_mp_spec)
_mp_spec.loader.exec_module(memory_paths)

LOG = os.environ.get("CLAUDE_MEMORY_RECALL_LOG") or os.path.join(memory_paths.logs_dir(), "memory-recall.jsonl")
PROJECTS = os.path.join(memory_paths.config_dir(), "projects")
ANCHOR_S = 5


def _hit_name(h):
    if isinstance(h, str):
        return h
    if isinstance(h, (list, tuple)) and h:
        return str(h[0])
    if isinstance(h, dict):
        return h.get("file") or h.get("name") or ""
    return ""


def _ts(s):
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _transcript(sid, cache={}):
    if sid in cache:
        return cache[sid]
    paths = glob.glob(os.path.join(PROJECTS, "*", sid + ".jsonl"))
    events = []  # (ts, kind, payload) kind: user | read
    for p in paths[:1]:
        with open(p, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                t = _ts(e.get("timestamp") or "")
                if t is None:
                    continue
                msg = e.get("message") or {}
                content = msg.get("content")
                if e.get("type") == "user":
                    if isinstance(content, str):
                        events.append((t, "user", content))
                    elif isinstance(content, list):
                        txt = " ".join(c.get("text", "") for c in content
                                       if isinstance(c, dict) and c.get("type") == "text")
                        if txt.strip():
                            events.append((t, "user", txt))
                elif e.get("type") == "assistant" and isinstance(content, list):
                    for c in content:
                        if isinstance(c, dict) and c.get("type") == "tool_use" and c.get("name") == "Read":
                            fp = str((c.get("input") or {}).get("file_path") or "")
                            if fp:
                                events.append((t, "read", os.path.basename(fp.replace("\\", "/"))))
    events.sort()
    cache[sid] = events
    return events


def _desc(mem_dirs, fname):
    for d in mem_dirs:
        try:
            with open(os.path.join(d, fname), encoding="utf-8") as fh:
                t = fh.read()
        except OSError:
            continue
        m = re.search(r"^description:\s*(.*)$", t, re.M)
        return m.group(1).strip().strip('"') if m else ""
    return "(file gone)"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", help="the memory directory (default: see memory_paths.py)")
    ap.add_argument("--since", help="YYYY-MM-DD (local); default: whole log")
    ap.add_argument("--sample", type=int, default=0)
    ap.add_argument("--out", default=os.path.join(memory_paths.logs_dir(), "memory-recall-sample.csv"))
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args(argv)
    mem_dirs = memory_paths.memory_dirs(explicit=a.dir)

    if not os.path.exists(LOG):
        print("no recall log at %s -- the hook is not logging; that is the finding" % LOG)
        return 2
    since = dt.datetime.strptime(a.since, "%Y-%m-%d").timestamp() if a.since else 0
    rows = []
    with open(LOG, encoding="utf-8") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except Exception:
                continue
            if isinstance(r, dict) and r.get("ts", 0) >= since:
                rows.append(r)
    if not rows:
        print("no log rows in range")
        return 2

    hits = []  # (ts, sid, cwd, fname)
    for r in rows:
        for h in r.get("hits") or []:
            n = _hit_name(h)
            if n:
                hits.append((r["ts"], r.get("sid", ""), r.get("cwd", ""), n))
    prompts = len(rows)
    with_hit = sum(1 for r in rows if r.get("hits"))
    # An explicit "check memory" (bare) bypasses suppression on purpose: only the other rows can show it broken.
    per_session = collections.Counter((r.get("sid", ""), _hit_name(h)) for r in rows if not r.get("bare")
                                      for h in r.get("hits") or [] if _hit_name(h))
    repeats = sum(c - 1 for c in per_session.values() if c > 1)
    n_suppressible = sum(per_session.values()) or 1

    opened_turn = opened_ever = 0
    sample_rows = []
    for ts, sid, cwd, f in hits:
        ev = _transcript(sid) if sid else []
        # The recalled prompt is the user event nearest the hook's timestamp (within ANCHOR_S: the two clocks
        # are the same machine's, written moments apart). Only reads AFTER it count -- a read just before it
        # belongs to the previous turn -- and "same turn" ends at the next user event, however soon it came.
        users = [i for i, e in enumerate(ev) if e[1] == "user" and abs(e[0] - ts) <= ANCHOR_S]
        anc = min(users, key=lambda i: abs(ev[i][0] - ts)) if users else None
        if anc is not None:
            later = ev[anc + 1:]
            after = [e for e in later if e[0] >= ev[anc][0]]
            prompt = ev[anc][2]
        else:
            after = [e for e in ev if e[0] > ts]
            prompt = ""
        nxt_user = next((i for i, e in enumerate(after) if e[1] == "user"), None)
        turn = after[:nxt_user] if nxt_user is not None else after
        if any(e[1] == "read" and e[2] == f for e in turn):
            opened_turn += 1
        if any(e[1] == "read" and e[2] == f for e in after):
            opened_ever += 1
        sample_rows.append((f, _desc(mem_dirs, f), re.sub(r"\s+", " ", prompt)[:400], cwd))

    n = len(hits) or 1
    top = collections.Counter(f for *_, f in hits).most_common(10)
    print("recall report: %d prompts, %d with a hit (%.0f%%), %d hits" % (prompts, with_hit, 100.0 * with_hit / prompts, len(hits)))
    print("  open rate  : %.1f%% same turn, %.1f%% ever" % (100.0 * opened_turn / n, 100.0 * opened_ever / n))
    print("  repeats    : %d (%.1f%%)  -- > 2%% means the once-per-session suppression is broken"
          " (explicit 'check memory' rows excluded)" % (repeats, 100.0 * repeats / n_suppressible))
    print("  top 10     : %.0f%% of hits" % (100.0 * sum(c for _, c in top) / n))
    for f, c in top:
        print("     %4d  %s" % (c, f))
    if len(hits) < 100:
        print("  NOTE: fewer than 100 hits -- too few to tune on; collect more before acting.")

    if a.sample:
        random.Random(a.seed).shuffle(sample_rows)
        os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
        with open(a.out, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["relevant (y/n)", "memory", "memory description", "prompt excerpt", "cwd"])
            for r in sample_rows[: a.sample]:
                w.writerow([""] + list(r))
        print("  relevance sample (%d rows, SENSITIVE: verbatim prompts, keep local): %s" % (min(a.sample, len(sample_rows)), a.out))
        print("  then: relevant < 50% -> tighten recall; >= 50% with low opens -> no change.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
