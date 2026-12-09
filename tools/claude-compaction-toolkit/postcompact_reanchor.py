#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""postcompact_reanchor.py -- SessionStart hook (source "compact"): point the model back at the full skill files.

After a compaction the governing skill's text tends to come back only as a truncated stub, and nothing
makes the model re-read it. precompact_snapshot.py records, just before compaction, which skills this
session had invoked. This hook reads that record (the newest line in the compaction log for this
session_id) and emits additionalContext naming the files to re-read. It points at files only; it restates
no rule from them.

Name resolution for a skill recorded without a path: <config>/skills/<name>/SKILL.md, then a plugin skill
("plugin:skill") under <config>/plugins/**/<plugin>/**/skills/<skill>/SKILL.md (newest copy), then
<config>/commands/<name>.md. An unresolvable name is still listed, by name. A recorded path is re-checked
here, because the log is a file anything can append to: it must resolve under the config tree.

Read gate: it also arms readgate.py (beside this file) with the resolved files, which then denies
side-effect tool calls until they have been read in full. A missing or broken readgate.py disables the
gate, never the re-anchor text. Arming is fail-open.

A subagent's compaction is never re-anchored from, or judged against, the parent's snapshot.

Configuration (environment): CLAUDE_CONFIG_DIR, CLAUDE_COMPACTION_LOG -- the same two
precompact_snapshot.py reads, so the pair always agree on where the log is.

Fail-open: any error, a non-compact source, or no record exits 0 with nothing printed.
STDLIB ONLY. Run: python -I postcompact_reanchor.py   (payload on stdin)
"""
import glob
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
CLAUDE = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude")
LOG = os.environ.get("CLAUDE_COMPACTION_LOG") or os.path.join(CLAUDE, "logs", "compactions.jsonl")
TAIL_BYTES = 1024 * 1024

# One definition of "a safe skill path / name", shared with the writer, so the two cannot drift apart.
_spec = importlib.util.spec_from_file_location("precompact_snapshot", os.path.join(HERE, "precompact_snapshot.py"))
_snap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_snap)
safe_skill_path, safe_name = _snap.safe_skill_path, _snap.safe_name
try:   # a missing or broken readgate.py disables arming, never the re-anchor
    _rg = importlib.util.spec_from_file_location("readgate", os.path.join(HERE, "readgate.py"))
    readgate = importlib.util.module_from_spec(_rg)
    _rg.loader.exec_module(readgate)
    if not callable(getattr(readgate, "arm", None)):
        readgate = None
except BaseException:   # includes a SystemExit raised at import time
    readgate = None


def last_record(session_id, log=LOG):
    """Newest snapshot line for this session (reads only the file's tail). None when absent."""
    if not session_id:
        return None
    try:
        with open(log, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - TAIL_BYTES))
            data = f.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(data.splitlines()):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict) and r.get("session_id") == session_id and "event" not in r:
            return r
    return None


def resolve(skill, claude=CLAUDE):
    """Absolute SKILL.md (or command) path for a recorded skill, or None."""
    p = safe_skill_path(skill.get("path"), claude)
    if p and os.path.isfile(p):
        return p
    name = safe_name(skill.get("name"))
    if not name:
        return None
    plugin, _, leaf = name.rpartition(":")
    cands = []
    if not plugin:
        cands.append(os.path.join(claude, "skills", leaf, "SKILL.md"))
    else:
        hits = glob.glob(os.path.join(glob.escape(claude), "plugins", "**", glob.escape(plugin), "**", "skills",
                                      glob.escape(leaf), "SKILL.md"), recursive=True)
        cands += sorted(hits, key=os.path.getmtime, reverse=True)
    cands.append(os.path.join(claude, "commands", leaf + ".md"))
    for c in cands:
        c = safe_skill_path(os.path.abspath(c), claude)
        if c and os.path.isfile(c):
            return c
    return None


def required(rec, claude=CLAUDE):
    """(files, names) a record points at. One definition for render() and the read gate."""
    files, names = [], []
    for s in (rec or {}).get("skills") or []:
        if not isinstance(s, dict):
            continue
        p = resolve(s, claude)
        if p:
            if p not in files:
                files.append(p)
        elif safe_name(s.get("name")):
            names.append(s["name"])
    return files, names


def gate_paths(rec, claude=CLAUDE):
    """Existing files the read gate makes the session read in full before anything else. Unresolved names
    have no path, so they are listed in the text but never gated."""
    if not rec:
        return []
    files, _names = required(rec, claude)
    return [p for p in files if os.path.isfile(p)]


def render(rec, claude=CLAUDE):
    """The additionalContext text for a record, or None when there is nothing to point at. Only names and
    resolved config-tree paths reach the text from the log."""
    if not rec:
        return None
    files, names = required(rec, claude)
    if not files and not names:
        return None
    return "\n".join([
        "[compaction re-anchor] This session was just compacted; any skill text restored above is a "
        "truncated copy. Before your next action:",
        "- Read each governing skill IN FULL: " + "; ".join(files + ["skill '%s' (path not resolved)" % n
                                                                    for n in names])])


def main():
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            return 0
        if _snap.is_subagent_payload(payload):
            return 0
        if payload.get("source") != "compact":
            return 0
        rec = last_record(payload.get("session_id"))
        ctx = render(rec)
        try:
            if readgate is not None:
                readgate.arm(payload.get("session_id"), gate_paths(rec), CLAUDE)   # enforcement; fail-open
        except Exception:
            pass
        if ctx:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": ctx}}))
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
