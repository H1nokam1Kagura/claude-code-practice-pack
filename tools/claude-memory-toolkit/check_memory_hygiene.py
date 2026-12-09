#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_memory_hygiene.py -- SessionStart hook: warn (never block) when MEMORY.md drifts past the load budget.

It guards the half of the loader's cut that rebuild_memory_index.py does not: that script orders and warns
on LINES only, so an index of long hook lines can cross the byte half while every line check stays green.
This one measures both, plus over-long single lines, and prints ONE line when any is over -- and nothing at
all otherwise, so a healthy store costs no context.

Sessions rooted under a folder listed in CLAUDE_MEMORY_HYGIENE_SKIP_ROOTS (os.pathsep-separated) stay
silent: parallel worktree sessions, for example, should not be nudged into memory maintenance, which
belongs to one primary session. The session's root is taken from CLAUDE_PROJECT_DIR, the payload's cwd, or
the current directory -- any one of them under a skip root is enough, since not every launch path sets all
three.

Configuration (environment):
  CLAUDE_MEMORY_DIR                 the store (see memory_paths.py for the full precedence)
  CLAUDE_MEMORY_LINE_BUDGET         warn above this many lines            (default 200)
  CLAUDE_MEMORY_BYTE_BUDGET         warn above this many bytes            (default 24000 -- deliberately
                                    under the loader's 25 KB, so the warning arrives before the cut does)
  CLAUDE_MEMORY_HYGIENE_SKIP_ROOTS  folders whose sessions stay silent

Fail-open: any error exits 0 with nothing printed. Pure stdlib.
"""
import importlib.util
import json
import os
import sys

_mp_spec = importlib.util.spec_from_file_location(
    "memory_paths", os.path.join(os.path.dirname(os.path.abspath(__file__)), "memory_paths.py"))
memory_paths = importlib.util.module_from_spec(_mp_spec)
_mp_spec.loader.exec_module(memory_paths)

LINE_CHARS = 200


def _env_int(name, default):
    try:
        v = int(os.environ.get(name, ""))
        return v if v > 0 else default
    except ValueError:
        return default


def under_skip_root(signals, roots=None):
    raw = os.environ.get("CLAUDE_MEMORY_HYGIENE_SKIP_ROOTS", "") if roots is None else roots
    norm = [os.path.normcase(os.path.abspath(r)).rstrip("\\/") for r in raw.split(os.pathsep) if r.strip()]
    for s in signals:
        if not s:
            continue
        p = os.path.normcase(os.path.abspath(s))
        for r in norm:
            if p == r or p.startswith(r + os.sep):
                return True
    return False


def findings(index_path, line_budget=None, byte_budget=None):
    """The over-budget findings for one MEMORY.md, as short strings ([] = healthy, or no index)."""
    line_budget = line_budget or _env_int("CLAUDE_MEMORY_LINE_BUDGET", 200)
    byte_budget = byte_budget or _env_int("CLAUDE_MEMORY_BYTE_BUDGET", 24000)
    try:
        with open(index_path, "rb") as fh:
            data = fh.read()
    except OSError:
        return []
    lines = data.decode("utf-8", errors="replace").splitlines()
    long_lines = sum(1 for ln in lines if len(ln) > LINE_CHARS)
    out = []
    if len(data) > byte_budget:
        out.append("{:,} B > {:,} B budget".format(len(data), byte_budget))
    if len(lines) > line_budget:
        out.append("%d lines > %d (the loader truncates)" % (len(lines), line_budget))
    if long_lines:
        out.append("%d index line(s) > %d chars" % (long_lines, LINE_CHARS))
    return out


def main():
    try:
        payload = {}
        if not sys.stdin.isatty():
            raw = sys.stdin.read()
            if raw.strip():
                p = json.loads(raw)
                payload = p if isinstance(p, dict) else {}
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ""
        if under_skip_root([os.environ.get("CLAUDE_PROJECT_DIR"), cwd, os.getcwd()]):
            return 0
        for d in memory_paths.memory_dirs(project_dir=cwd or None):
            index = os.path.join(d, "MEMORY.md")
            w = findings(index)
            if w:
                print("[memory-hygiene] %s near/over the load budget: %s. Rebuild the index with "
                      "rebuild_memory_index.py; if it is still over, supersede or archive stale project "
                      "memories (index: false) rather than shortening rules." % (index, "; ".join(w)))
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
