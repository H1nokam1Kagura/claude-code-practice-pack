#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""memory_supersede_check.py -- PostToolUse(Write|Edit) hook: supersede nudge and size lint for auto-memory.

When a NEW memory topic file is written into a memory store, surface existing *live* (indexed) memories
whose name/description overlap, so the writer SUPERSEDES the prior one (update it, or link [[old]] + add a
banner + set index: false) instead of piling a duplicate beside it. On an Edit only the size lint runs.

Non-blocking by design: it prints a short candidate list as additionalContext, never edits anything, and
never fails a write. Any error exits 0.

A file counts as a memory when its directory is a memory store (memory_paths.is_memory_dir: a directory
named by CLAUDE_MEMORY_DIR, or any <config>/projects/<key>/memory). That check is belt-and-braces under the
hook's own `if` glob, in case the glob over-fires.
"""
import glob
import importlib.util
import io
import json
import os
import re
import sys

_mp_spec = importlib.util.spec_from_file_location(
    "memory_paths", os.path.join(os.path.dirname(os.path.abspath(__file__)), "memory_paths.py"))
memory_paths = importlib.util.module_from_spec(_mp_spec)
_mp_spec.loader.exec_module(memory_paths)

# Overlap thresholds, Jaccard-primary: flag if Jaccard >= JAC, OR shared-keyword count >= SHARED (a high
# "near-identical" gate; a low shared count over-fires on generic shared tokens). Calibrated against one
# real store to fire on a small minority of writes; re-calibrate on yours if it nags or never fires.
JAC, SHARED, MAXHITS = 0.28, 9, 3

# Size lint. Recall injects a short excerpt of a memory, so a long body is mostly never seen. Warn only.
BODY_WARN, DESC_WARN = 6000, 200

_STOP = set((
    "the a an of to in for on and or is are be by with from as at this that not no "
    "into over per via vs etc was were has have had via use used using when where "
    "which how what your you our we via than then them they will would should can"
).split())


def _toks(s):
    return {w for w in re.findall(r"[a-z0-9]+", (s or "").lower())
            if len(w) > 3 and w not in _STOP}


def _fm(fp):
    """Return (name, description, indexed_bool) from a memory file's frontmatter."""
    try:
        with io.open(fp, encoding="utf-8") as fh:
            t = fh.read()
    except Exception:
        return "", "", True
    m = re.match(r"^---\s*\n(.*?)\n---", t, re.S)
    fm = m.group(1) if m else ""

    def g(k):
        mm = re.search(r"^\s*%s:\s*(.*)$" % k, fm, re.M)
        return mm.group(1).strip().strip('"') if mm else ""
    indexed = not re.search(r"^\s*index:\s*false", fm, re.M)
    return g("name"), g("description"), indexed


def _size_lint(path, base, desc):
    try:
        size = os.path.getsize(path)
    except OSError:
        return []
    out = []
    if size > BODY_WARN:
        out.append("[memory-size] '%s' is %d bytes (warn > %d). A memory is the rule + why + "
                   "how to apply; move detail (evidence, history, tables) to a repo doc or "
                   "findings file and link it." % (base, size, BODY_WARN))
    if len(desc) > DESC_WARN:
        out.append("[memory-size] '%s' description is %d chars (warn > %d); recall ranks on it, "
                   "so keep it to the one claim." % (base, len(desc), DESC_WARN))
    return out


def _emit(lines):
    # PostToolUse: only hookSpecificOutput.additionalContext (exit 0) reaches the model's context; plain
    # stdout goes to the transcript only. Non-blocking.
    if lines:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PostToolUse", "additionalContext": "\n".join(lines)}}))


def check(payload):
    """The lines to emit for a hook payload (empty list = silent)."""
    ti = payload.get("tool_input") or {}
    path = ti.get("file_path") or ti.get("path") or ""
    if not path:
        return []
    path = os.path.normpath(path)
    mem = os.path.dirname(path)
    if not memory_paths.is_memory_dir(mem):   # only a topic file written directly into a memory store
        return []
    base = os.path.basename(path)
    if base.upper().startswith("MEMORY"):     # the index itself (and any generated sibling)
        return []

    name, desc, _ = _fm(path)
    lint = _size_lint(path, base, desc)
    if (payload.get("tool_name") or "") == "Edit":
        return lint                           # edits re-check size only; the duplicate nudge is for new files
    target = _toks(name + " " + desc + " " + base.replace("_", " ").replace(".md", ""))
    if len(target) < 3:
        return lint

    scored = []
    for fp in glob.glob(os.path.join(mem, "*.md")):
        if os.path.normcase(fp) == os.path.normcase(path):
            continue
        if os.path.basename(fp).upper().startswith("MEMORY"):
            continue
        n2, d2, indexed = _fm(fp)
        if not indexed:
            continue  # already retired -- not a live duplicate
        cand = _toks(n2 + " " + d2 + " " + os.path.basename(fp).replace("_", " ").replace(".md", ""))
        inter = target & cand
        if not inter:
            continue
        jac = len(inter) / float(len(target | cand))
        scored.append((round(jac, 3), len(inter), os.path.basename(fp), n2, sorted(inter)))

    scored.sort(reverse=True)
    hits = [s for s in scored if s[0] >= JAC or s[1] >= SHARED][:MAXHITS]
    if not hits:
        return lint
    out = list(lint)
    out.append("[memory-supersede] New memory '%s' overlaps existing LIVE memories." % base)
    out.append("If it covers the same topic, SUPERSEDE the prior one (update it, or link "
               "[[old]] + add a banner + set index: false) -- do not leave both. Candidates:")
    for jac, ni, fn, nm, sh in hits:
        out.append("  - %s (name: %s) | shared: %s" % (fn, nm or "?", ", ".join(sh[:6])))
    return out


def main():
    try:
        payload = json.load(sys.stdin)
        if isinstance(payload, dict):
            _emit(check(payload))
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
