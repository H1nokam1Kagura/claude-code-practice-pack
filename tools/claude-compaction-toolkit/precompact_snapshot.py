#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""precompact_snapshot.py -- PreCompact hook: record what compaction is about to lose. Writes one log line.

Why: compaction keeps the work queue and the identifiers, but a governing skill tends to come back as a
truncated stub that nothing makes the model re-read. This hook appends one JSON line to the compaction log
(default <config>/logs/compactions.jsonl) so the SessionStart(compact) hook, postcompact_reanchor.py, can
point the model back at the full files:

  {ts, session_id, trigger, transcript_path, cwd, pre_tokens, model, skills: [{name, path}], turns}

  - pre_tokens: from the payload if it ever carries one, else the last main-thread assistant turn's
    INPUT-side usage (input + cache read + cache creation). `model` is that turn's model.
  - skills: names and paths only, never message text. Names come from Skill tool_use inputs (name-shaped
    strings only); paths from a "Base directory for this skill:" marker at the START of a user/system text
    block (where Claude Code writes it; never tool output), and only when the path resolves under
    <config>/skills, <config>/plugins or <config>/commands. A name alone is resolved by
    postcompact_reanchor.py.
  - turns: per-turn context growth since the last compaction ({count, budget, max_growth, over_budget[]}).
    A turn starts at each non-tool-result user message; growth is its peak context minus its first request.
    Budget: env CLAUDE_TURN_GROWTH_BUDGET, else 40000.
  - no line at all when the payload has no usable session_id.
  - a SUBAGENT's compaction (its payload carries the parent's session_id) is logged as a separate
    `event` line that is never read back as the parent's snapshot.

This hook never prints and never blocks a compaction.

Configuration (environment):
  CLAUDE_CONFIG_DIR          the config directory (default ~/.claude)
  CLAUDE_COMPACTION_LOG      the log file (default <config>/logs/compactions.jsonl)
  CLAUDE_TURN_GROWTH_BUDGET  the per-turn growth budget in tokens (default 40000)

Fail-open: any error exits 0 with nothing printed.
STDLIB ONLY. Run: python -I precompact_snapshot.py   (payload on stdin)
"""
import datetime as dt
import json
import os
import re
import sys

HOME = os.path.expanduser("~")
CLAUDE = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude")
LOG = os.environ.get("CLAUDE_COMPACTION_LOG") or os.path.join(CLAUDE, "logs", "compactions.jsonl")
SKILL_ROOTS = ("skills", "plugins", "commands")   # the only trees a recorded skill path may resolve into
SID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}$")
MARKER = "Base directory for this skill:"
MAX_SCAN_BYTES = 200 * 1024 * 1024   # a transcript beyond this is skipped, not half-read
LOG_MAX_BYTES = 5 * 1024 * 1024      # past this the log moves to <log>.1 before the next line is appended
TURN_BUDGET_DEFAULT = 40000


def _norm(p):
    # LEXICAL containment (".." collapsed, links NOT followed): a skills directory may hold junctions or
    # symlinks the user installed, and those must pass; a path WRITTEN outside the tree never does. So a link
    # placed inside the tree is trusted as its installer's choice and may point anywhere.
    return os.path.normcase(os.path.normpath(os.path.abspath(p)))


def allowed_roots(claude=None):
    c = claude or CLAUDE
    return [_norm(os.path.join(c, d)) for d in SKILL_ROOTS]


def safe_skill_path(path, claude=None):
    """`path` (an absolute SKILL.md / command file) if it lies LEXICALLY under <config>/{skills,plugins,commands},
    else None. Anything else -- a relative path, a downloads folder, a path quoted in a fetched page, a `..`
    escape -- is refused, so the re-anchor hook can never be pointed at a path written outside the config tree.
    Links inside the tree are not resolved (see _norm): a link someone installed there is trusted."""
    if not isinstance(path, str) or not path or len(path) > 400 or not os.path.isabs(path) \
            or any(ch in path for ch in "\r\n\t\"<>|*?"):
        return None
    try:
        real = _norm(path)
    except (OSError, ValueError):
        return None
    for root in allowed_roots(claude):
        try:
            if os.path.commonpath([real, root]) == root and real != root:
                return os.path.abspath(path)
        except ValueError:   # different drives
            continue
    return None


def safe_name(name):
    """A skill name as Claude Code spells one ("release-notes", "plugin:skill"); any other string is dropped."""
    return name if isinstance(name, str) and NAME_RE.match(name) else None


def _marker_paths(e, msg):
    """Skill directories from a "Base directory for this skill:" marker -- ONLY where Claude Code writes it: the
    START of a text block of a user/system message. Never from tool_result content or assistant text, which
    can quote the marker (a Read of this file, a fetched page) together with arbitrary text."""
    if e.get("type") not in ("user", "system"):
        return
    content = msg.get("content")
    blocks = [content] if isinstance(content, str) else content if isinstance(content, list) else []
    for b in blocks:
        t = b if isinstance(b, str) else b.get("text") if isinstance(b, dict) and b.get("type") == "text" else None
        if isinstance(t, str) and t.startswith(MARKER):
            d = t[len(MARKER):].split("\n", 1)[0].strip()
            if d:
                yield os.path.join(d, "SKILL.md")


def _human_turn_start(e, msg):
    """A user entry that starts a turn: typed text or a notification, not a tool_result / meta / summary."""
    if e.get("type") != "user" or e.get("isMeta") or e.get("isCompactSummary"):
        return False
    c = msg.get("content")
    if isinstance(c, str):
        return bool(c.strip())
    if isinstance(c, list):
        types = [b.get("type") for b in c if isinstance(b, dict)]
        return "text" in types and "tool_result" not in types
    return False


def scan_transcript(path, claude=None, turns_out=None):
    """(skills, pre_tokens, model) from a transcript jsonl. Missing file -> empty.

    Only names and paths are kept, never message text: skill names from Skill tool_use inputs (name-shaped
    only) and marker paths under the config tree.
    `turns_out` (a list) receives one {"start", "max"} dict per turn since the last compaction boundary."""
    skills, seen = [], {}
    turns = turns_out if isinstance(turns_out, list) else []
    pre_tokens, model = None, None

    def add(name, spath=None):
        if not name and spath:
            name = os.path.basename(os.path.dirname(spath))   # <dir>/SKILL.md -> <dir>'s name
        name = safe_name(name)
        if not name:
            return
        if name in seen:
            prev = skills[seen[name]]
            if spath and not prev.get("path"):
                prev["path"] = spath
                return
            # the same leaf name at a DIFFERENT path (two plugins' "review") is a different skill
            if not spath or any(os.path.normcase(x.get("path") or "") == os.path.normcase(spath)
                                for x in skills if x["name"] == name):
                return
            skills.append({"name": name, "path": spath})
            return
        seen[name] = len(skills)
        skills.append({"name": name, "path": spath})

    if not path or not os.path.isfile(path) or os.path.getsize(path) > MAX_SCAN_BYTES:
        return skills, pre_tokens, model
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if "Skill" not in line and MARKER not in line and "usage" not in line \
                    and '"user"' not in line and "compact_boundary" not in line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict) or e.get("isSidechain"):
                continue
            msg = e.get("message") if isinstance(e.get("message"), dict) else {}
            content = msg.get("content")
            if e.get("type") == "system" and e.get("subtype") == "compact_boundary":
                del turns[:]
            elif _human_turn_start(e, msg):
                turns.append({"start": None, "max": None})
            if e.get("type") == "assistant":
                u = msg.get("usage")
                if isinstance(u, dict):
                    # context size: input side only
                    tot = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens",
                                                            "cache_creation_input_tokens"))
                    if tot > 0:
                        pre_tokens = tot
                        model = safe_name(msg.get("model")) or model
                        if turns:
                            cur = turns[-1]
                            cur["start"] = tot if cur["start"] is None else cur["start"]
                            cur["max"] = tot if cur["max"] is None else max(cur["max"], tot)
                if isinstance(content, list):
                    for b in content:
                        if not (isinstance(b, dict) and b.get("type") == "tool_use"):
                            continue
                        inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                        if b.get("name") == "Skill":
                            add(inp.get("skill") or inp.get("name"))
            for sp in _marker_paths(e, msg):
                sp = safe_skill_path(sp, claude)
                if sp:
                    add(None, sp)
    return _fold(skills), pre_tokens, model


def _fold(skills):
    """A Skill-tool name and its marker name the same skill twice when the tool name is plugin-qualified
    ("plugin:skill" vs directory "skill"): fold the unqualified marker entry into the ONE qualified entry it
    belongs to -- the only one with that leaf, or, when several plugins share the leaf, the one whose plugin
    name is a directory on the marker's path. Two qualified names are never merged, and a marker that matches
    no single qualified entry stays its own entry rather than being guessed onto one."""
    qualified = [s for s in skills if ":" in s["name"]]
    folded = set()
    for i, s in enumerate(skills):
        if ":" in s["name"]:
            continue
        cands = [q for q in qualified if q["name"].rsplit(":", 1)[1] == s["name"]]
        if len(cands) > 1:
            segs = set(os.path.normcase(s.get("path") or "").replace("\\", "/").split("/"))
            cands = [q for q in cands if os.path.normcase(q["name"].rsplit(":", 1)[0]) in segs]
        if len(cands) == 1:
            cands[0]["path"] = cands[0].get("path") or s.get("path")
            folded.add(i)
    return [s for i, s in enumerate(skills) if i not in folded]


def turn_budget():
    try:
        b = int(os.environ.get("CLAUDE_TURN_GROWTH_BUDGET") or TURN_BUDGET_DEFAULT)
        return b if b > 0 else TURN_BUDGET_DEFAULT
    except ValueError:
        return TURN_BUDGET_DEFAULT


def turn_summary(turns, budget=None):
    """Numbers only: how many turns, the largest growth, and which turns grew past the budget (first 20)."""
    budget = budget or turn_budget()
    growth = [(i + 1, t["max"] - t["start"]) for i, t in enumerate(turns)
              if t.get("start") is not None and t.get("max") is not None]
    over = [{"turn": i, "growth": g} for i, g in growth if g > budget]
    return {"count": len(turns), "budget": budget, "max_growth": max([g for _, g in growth] or [0]),
            "over_budget": over[:20], "over_budget_count": len(over)}


def _str(v):
    return v if isinstance(v, str) else ""


def is_subagent_payload(payload):
    """True when this hook fired for a SUBAGENT's compaction. Its session_id and transcript_path are the
    parent's, so without this the record reads as the parent compacting. Signals: an `agent_id` in the
    payload, or a transcript whose own directory is named `subagents` AND whose file is agent-*.jsonl."""
    aid = payload.get("agent_id")
    if isinstance(aid, str) and aid.strip():
        return True
    tp = _str(payload.get("transcript_path")).replace("\\", "/")
    base = os.path.basename(tp)
    return (os.path.basename(os.path.dirname(tp)) == "subagents"
            and base.startswith("agent-") and base.endswith(".jsonl"))


def subagent_record(payload, now=None):
    """The log line for a subagent-triggered compaction: an `event` line (never read back as the parent's
    snapshot, and no `trigger`). No token count: the payload's context size is not this agent's."""
    sid = _str(payload.get("session_id"))
    if not SID_RE.match(sid):
        return None
    aid = _str(payload.get("agent_id"))
    return {"ts": (now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds"),
            "event": "subagent_compaction", "session_id": sid, "subagent": True,
            "agent_id": aid if re.match(r"^[A-Za-z0-9_-]{1,64}$", aid) else None,
            "compaction_trigger": payload.get("trigger") if payload.get("trigger") in ("auto", "manual") else None}


def build_record(payload, now=None, claude=None):
    """The log line, or None when the payload names no session (nothing could ever read it back)."""
    sid = _str(payload.get("session_id"))
    if not SID_RE.match(sid):
        return None
    tpath, cwd = _str(payload.get("transcript_path")), _str(payload.get("cwd"))
    turns = []
    skills, pre, model = scan_transcript(tpath, claude, turns_out=turns)
    for k in ("pre_tokens", "preTokens", "tokens", "context_tokens"):
        if isinstance(payload.get(k), (int, float)) and not isinstance(payload.get(k), bool) and payload[k] > 0:
            pre = int(payload[k])
            break
    trig = payload.get("trigger")
    return {
        "ts": (now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds"),
        "session_id": sid,
        "trigger": trig if trig in ("auto", "manual") else None,
        "transcript_path": tpath,
        "cwd": cwd,
        "pre_tokens": pre,
        "model": model,
        "skills": skills,
        "turns": turn_summary(turns),
    }


def append(rec, log=LOG):
    os.makedirs(os.path.dirname(log), exist_ok=True)
    try:   # best-effort size cap; the line below always lands in the live file, which the re-anchor reads
        if os.path.getsize(log) > LOG_MAX_BYTES:
            os.replace(log, log + ".1")
    except OSError:
        pass
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def main():
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            return 0
        rec = subagent_record(payload) if is_subagent_payload(payload) else build_record(payload)
        if rec:
            try:
                append(rec)
            except Exception:
                pass
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
