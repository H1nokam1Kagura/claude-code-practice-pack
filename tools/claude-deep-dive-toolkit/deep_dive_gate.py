#!/usr/bin/env python3
"""deep-dive gate: a wording lint on decisions handed to the user.

The companion of the deep-dive skill (skills/deep-dive/SKILL.md). The skill is a procedure: before a
question goes to the user, run the cheap reachable checks that would settle it, decide whatever
analysis settles, and ask only what is genuinely human-shaped. This hook makes the last step of that
procedure checked rather than remembered. It is a TEXT LINT: it catches the wording of a handed-over
decision. It proves neither that analysis ran nor that an act is authorised.

Modes (the first command-line argument):

  ask     PreToolUse on AskUserQuestion. Judged on CONTENT. The call passes when every question
          carries its own valid classification line, in its text or in an option's description:
              human-shaped: <class> -- <why no analysis settles it>
          where <class> is one of design | trajectory | spend | irreversible | external |
          human-reserved ('spend' means only spend whose worst case exceeds the approved total).
          Case-insensitive; bullets and bold are allowed; the separator may be an em dash, an en
          dash, a hyphen or a colon. Otherwise the call is denied with the deep-dive checklist,
          first ask and re-ask alike.

  stop    Stop. If the final assistant message hands the user a decision, block once with the same
          checklist. A first message that already carries at least as many valid lines as the questions
          it hands over, none invalid (and no git/PR/CI mechanics choice), passes. This mode COUNTS:
          free text gives no reliable way to tie a line to one question, so it does not check which
          question a line sits under; the ask mode does. Lines in a fenced code block or a blockquote
          are examples and never count. The REWRITE after this hook's own block is judged too: if it
          still falls short, or keeps a mechanics choice, or asks about spend with no worst case, it is
          blocked ONE more time. All re-blocks share one bounded budget per session (REBLOCK_STATE_S),
          and a block is emitted only once its ownership record is written, so this hook never blocks
          two continuations in a row and an unwritable state directory means no block at all.
          Subagents (agent_id on the payload) and headless runs take the end-of-run route instead.

  endrun  SubagentStop, and Stop in a headless run: nobody is there to answer a question, so the
          final message must be a SETTLED outcome or carry exactly one line for whoever reads it:
              ESCALATE: <question> | default: <what happens with no answer> | evidence: <checked>
          A message that hands over a decision without that line is blocked once.

A headless run is recognised only when BOTH DEEP_DIVE_HEADLESS=1 is set by whatever launches the run
AND CLAUDE_CODE_ENTRYPOINT starts with "sdk". Either alone can be inherited into an interactive
window, and a false "headless" would switch the interactive gate off; a false "interactive" only
keeps it on, so the test errs that way.

OPTIONAL CLASSIFIER PLUG. The lexical gate cannot always tell a REPORT of a ruling ("I recorded your
go-ahead") from a REQUEST for one. DEEP_DIVE_CLASSIFIER_CMD may name an adapter, as a JSON argv list,
that reads {"tail": "<last lines of the message>"} on stdin and prints {"p_ask": <0..1>} as its last
stdout line. It is consulted only for an AMBIGUOUS lexical positive (no unambiguous request form, no
mechanics choice, no question or imperative to the reader in the final paragraph), and it can only
turn that block into a pass, when p_ask < the pass cut. It is never a reason to block. Unset (the
default), missing, slower than its budget, non-zero exit, or unparseable output -> no opinion, and
the deterministic lint's verdict stands. So the gate is never weaker than the lint alone.

FAILS OPEN. Any error lets the action through: a broken gate must never wedge a session. main()
catches every exception and exits 0 with no output; a crash before main() runs (a syntax error, a
missing interpreter) exits non-zero, which the harness treats as a non-blocking error.

Stdlib only.
"""

import json
import os
import re
import sys
import time
from pathlib import Path

STATE = Path(os.environ.get("DEEP_DIVE_GATE_STATE") or os.path.expanduser("~/.claude/hooks/.deep-dive-gate"))

CHECKLIST = (
    "Deep-dive gate: before asking the user to decide, run the deep-dive discipline yourself. "
    "1) Premise: is this a real decision, or does a measurement, the code, the plan, an owner "
    "ruling, or structured data already settle it? Re-derive it. "
    "2) Classify it: mechanical or decidable by analysis, an act a prior instruction or ruling already "
    "authorised (a push, PR or send the user approved), or spend whose worst case stays inside the approved "
    "total -> decide it, record the evidence, and tell the user the outcome in plain language. A design change "
    "to what the system is versus the agreed plan, a change to the build's trajectory versus the plan or "
    "vision, spend whose worst case exceeds the approved total, external sharing or irreversible acts beyond "
    "what was authorised, or a human-reserved artefact -> ask. "
    "3) If you ask: one plain sentence per question, the consequence of each answer, the "
    "evidence you checked, and no internal identifiers. "
    "Rule: the deep-dive skill, section 'Gate mode'."
)

DECISION = re.compile(
    r"your (call|decision|go-ahead|approval|sign-?off)"
    r"|needs? (you|your)\b"
    r"|decisions? (pending|needed|for you)"
    r"|pending (your|user|owner) decision"
    r"|\bHITL\b"
    r"|up to you"
    r"|(do|would) you (want|like) me to"
    r"|should I (proceed|go ahead|do)"
    r"|want me to (proceed|go ahead|do|run|merge|push)"
    r"|tell me (if|whether|which)"
    # A report ending "**Decisions only you can make:**" plus bare labels hands over decisions as surely as
    # a question does; so do veto phrasings.
    r"|(only|just) you (can|could|need|have)"
    r"|decisions? (only|that only|you|for you)\b"
    r"|(waiting|blocked|depends?) on (you|your)\b"
    r"|for you to (decide|choose|confirm|pick|sign|rule)"
    r"|unless you (redirect|object|say|tell|stop)"
    r"|(^|\n)[#>*\s-]*(open |pending |your )?(decisions?|questions?) ?(\*\*)?:",
    re.IGNORECASE,
)


# A rewrite once kept a git/PR/CI mechanics CHOICE as one of "two questions only you can answer" ("how should
# the three stacked PRs land: one at a time or combined?"). CI status, what each branch contains and the repo's
# merge settings settle such a choice. What can be the user's is a bare yes/no on an owner-reserved gate
# ("OK to merge #46 now?"), which this does not match.
MECH_TERM = re.compile(
    r"\b(merg(e|es|ed|ing)|squash\w*|rebas\w*|stack(ed|ing)?|cherry-?pick\w*|force-?push\w*|"
    r"pull requests?|PRs?\b|#\d+|branch(es)?|(as a |a )?draft (PR|pull request)|ready for review|commit order|"
    r"land(s|ed|ing)?\b|CI\b)",
    re.IGNORECASE)
MECH_CHOICE = re.compile(r"\b(how|which|in what order|order|strategy|one at a time|combined|or)\b", re.IGNORECASE)
MECHANICS_NOTE = (
    " This hand-over is a git/PR/CI MECHANICS choice (merge strategy, stacking, rebase order, draft vs ready, "
    "which PR carries which commits). That is never the user's question: CI status, branch contents and the "
    "repo's merge settings settle it. Decide it and report the outcome. Deciding the mechanics is not permission "
    "to carry them out: merging, force-pushing, deploying or any other irreversible or external act still needs "
    "the user's explicit authorisation for that act. Without it, or where an owner-reserved gate applies (e.g. "
    "'never merge X without the owner'), ask only a bare yes/no with its consequence, no options to choose "
    "between."
)
REBLOCK_STATE_S = 300

# A rewrite that merely REWORDS an inherited question (never re-derives it) used to pass. The gate decides
# whether a question should be posed AT ALL (is it human-shaped), not whether it is worded well, so a rewrite
# that still hands over a decision must CLASSIFY each question, with why no analysis settles it.
HUMAN_CLASSES = ("design", "trajectory", "spend", "irreversible", "external", "human-reserved")
SPEND_CLASS_MEANING = "spend = only spend whose worst case exceeds the approved total"
EVIDENCE_MARKER = "human-shaped:"
_DASHES = "\u2014|\u2013|-|:"   # em dash, en dash, hyphen, colon
# Any line that starts with the marker (bullets, quote marks and bold allowed); the class is judged separately.
CLASS_LINE_ANY = re.compile(r"(?im)^[ \t>*\-\d.)]*\**[ \t]*human-shaped[ \t]*:\**[ \t]*(?P<rest>.*)$")
# The reason must hold a word character once the separator run is skipped: "design --", "design - -" or
# "design -- **" is a separator with no reason (a bare '\S' used to accept the second hyphen as one).
CLASS_VALID = re.compile(
    r"^\**[ \t]*(?P<cls>" + "|".join(re.escape(c) for c in HUMAN_CLASSES) + r")\**[ \t]*(?:" + _DASHES + r")"
    r"[\s*\u2014\u2013:-]*(?P<why>\S.*)$",
    re.IGNORECASE)
_REASON_WORD = re.compile(r"\w")
# A fenced code block or a blockquote line is an EXAMPLE of a classification line, not one.
_FENCE = re.compile(r"(?ms)^[ \t]*(```|~~~).*?(^[ \t]*\1[^\n]*$|\Z)")
LIST_ITEM = re.compile(r"^[ \t>]*(\d+[.)]|[-*])[ \t]+\S")
# A real question: a '?' ending a word, not one inside a URL query string.
QUESTION_MARK = re.compile(r"\?(?=\s|$|[\"')\]])")
EVIDENCE_NOTE = (
    " Your rewrite still hands the user a decision without showing it is human-shaped: rewording an inherited "
    "question is not re-deriving it. First decide every mechanical or analysis-settled item yourself and report "
    "the outcome instead of asking. For EACH question you still keep, add a line "
    "'human-shaped: <class> -- <why no analysis settles it>', where <class> is one of "
    + " | ".join(HUMAN_CLASSES) + " (any other class does not count; " + SPEND_CLASS_MEANING + "). "
    "Reply with that short correction only; do not repeat the rest of the message. "
)


def questions_handed_over(text):
    """How many questions the hand-over part of the message puts to the user: question marks from the first
    hand-over phrase onward, or, when there are none (a heading plus bare labels), its list items. At least 1
    once a hand-over phrase is present; 0 otherwise. Classification lines are not counted."""
    text = scrub(text)
    m = DECISION.search(text)
    if not m:
        return 0
    lines = [ln for ln in text[m.start():].splitlines() if not CLASS_LINE_ANY.match(ln)]
    marks = sum(len(QUESTION_MARK.findall(ln)) for ln in lines)
    if marks:
        return marks
    return max(1, sum(1 for ln in lines if LIST_ITEM.match(ln)))


def evidence_lines(text):
    """(valid, invalid) classification lines: valid ones name a class in HUMAN_CLASSES and give a reason. Lines
    inside a fenced code block or a blockquote are quoted examples and are not counted either way. The count is
    what the stop mode compares with the number of questions; it does not tie a line to a particular question
    (the ask mode does, per question)."""
    text = _FENCE.sub("", text or "")
    text = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith(">"))
    valid = invalid = 0
    for m in CLASS_LINE_ANY.finditer(text):
        cv = CLASS_VALID.match(m.group("rest"))
        if cv and _REASON_WORD.search(cv.group("why")):
            valid += 1
        else:
            invalid += 1
    return valid, invalid


def mechanics_choice(text):
    """True when the part of the message that hands over a decision asks the user to CHOOSE among git/PR/CI
    mechanics. Judged per sentence from the first hand-over phrase onward; a sentence needs both a mechanics
    term and a choice word, so a bare yes/no ("OK to merge #46 now?") is not a choice."""
    text = scrub(text)
    m = DECISION.search(text)
    if not m:
        return False
    for sentence in re.split(r"(?<=[.?!])\s+|\n+", text[m.start():]):
        if MECH_TERM.search(sentence) and MECH_CHOICE.search(sentence):
            return True
    return False


# State files older than this are pruned whenever the gate writes state, so per-session markers and abandoned
# block records cannot accumulate. Far longer than any record is live (REBLOCK_STATE_S; a block record lives
# one continuation).
STATE_RETENTION_S = 24 * 3600
_STATE_SUFFIXES = (".reblock", ".stopblock")


def _prune_state():
    """Best effort: delete this gate's own expired state files. Never raises, never touches other files."""
    try:
        cutoff = time.time() - STATE_RETENTION_S
        for p in STATE.iterdir():
            try:
                if p.name.endswith(_STATE_SUFFIXES) and p.is_file() and p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                continue
    except OSError:
        pass


def _reblock_once(payload):
    """One extra Stop block per session per REBLOCK_STATE_S seconds, shared by every rewrite re-block, so a
    rewrite is caught once more without risking a block loop."""
    STATE.mkdir(parents=True, exist_ok=True)
    _prune_state()
    marker = STATE / f"{_safe_id(payload.get('session_id', 'unknown'))}.reblock"
    now = time.time()
    if marker.exists() and now - marker.stat().st_mtime < REBLOCK_STATE_S:
        return False
    marker.write_text(str(now), encoding="utf-8")
    return True


def _strings(value):
    """Every string inside an AskUserQuestion tool_input, one per line, so a classification line in a
    question's text or an option's description starts a line as evidence_lines() expects."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def ask(payload):
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict) or not tool_input:
        return None   # nothing to judge: an unreadable payload is let through, never denied
    text = "\n".join(_strings(tool_input))
    questions = tool_input.get("questions")
    if isinstance(questions, list) and questions:
        # Per question: each needs its OWN valid line; extra lines on one never stand in for another's.
        per = [evidence_lines("\n".join(_strings(q))) for q in questions]
        asked, valid, invalid = len(per), sum(1 for v, _ in per if v), sum(i for _, i in per)
        ok = all(v >= 1 and not i for v, i in per)
    else:
        asked = max(1, questions_handed_over(text))
        valid, invalid = evidence_lines(text)
        ok = valid >= asked and not invalid
    if ok:
        log_decision("ask", "pass", f"classified asked={asked} valid={valid}", payload)
        return None
    log_decision("ask", "deny", f"unclassified asked={asked} valid={valid} invalid={invalid}", payload)
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": CHECKLIST
            + f" If after that a question still belongs to the user, ask it again with a '{EVIDENCE_MARKER} "
            "<class> -- <why no analysis settles it>' line for EACH question (in its text or an option's "
            "description), <class> one of " + " | ".join(HUMAN_CLASSES) + f" ({SPEND_CLASS_MEANING}). A re-ask "
            "without one is denied again.",
        }
    }


def last_assistant_text(transcript_path):
    text = ""
    with open(transcript_path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict) or entry.get("type") != "assistant":
                continue
            content = (entry.get("message") or {}).get("content")
            if isinstance(content, list):
                parts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
                if any(p.strip() for p in parts):
                    text = "\n".join(parts)
    return text


ESCALATE_ANY = re.compile(r"(?im)^[ \t]*ESCALATE\b.*$")
ESCALATE_OK = re.compile(
    r"^[ \t]*ESCALATE:\s*(?P<q>\S.*?)\s*\|\s*default:\s*(?P<d>\S.*?)\s*\|\s*evidence:\s*(?P<e>\S.*?)\s*$",
    re.IGNORECASE)
ENDRUN_RULE = (
    "End-of-run gate: this is a subagent or a headless run, so only the session that launched it reads your "
    "final message, and nobody is there to answer a question. Either SETTLE it (decide under the standing "
    "rules, record the evidence, report the outcome), or end with exactly ONE line for that reader: "
    "ESCALATE: <question> | default: <what happens if nobody answers> | evidence: <what you checked>. "
    "Carry on with everything the question does not block."
)


def is_headless(env=None):
    """A headless run: BOTH DEEP_DIVE_HEADLESS=1 and CLAUDE_CODE_ENTRYPOINT starting with "sdk" (see the module
    docstring for why one signal is not enough)."""
    env = os.environ if env is None else env
    return (env.get("DEEP_DIVE_HEADLESS") == "1"
            and (env.get("CLAUDE_CODE_ENTRYPOINT") or "").lower().startswith("sdk"))


def _path(payload, key):
    """A transcript path from the payload, or None. Only a string counts: os.path functions accept an int as a
    file descriptor, and a malformed payload must not make the gate read or close one."""
    value = payload.get(key)
    return value if isinstance(value, str) and value else None


def final_text(payload, own_transcript=True):
    """The message being judged. A SUBAGENT is judged only on its own last_assistant_message or
    agent_transcript_path, never on transcript_path, which is the PARENT session's."""
    text = payload.get("last_assistant_message")
    if text:
        return text
    keys = ("agent_transcript_path", "transcript_path") if own_transcript else ("agent_transcript_path",)
    for key in keys:
        path = _path(payload, key)
        if path and os.path.exists(path):
            return last_assistant_text(path)
    return ""


def endrun(payload, subagent=True):
    """End-of-run gate: a settled outcome, or exactly one valid ESCALATE line. A continuation is let through
    only when THIS hook blocked the previous stop (its own record, consumed here); another hook's
    continuation is judged like any final message, so the flag alone cannot bypass the rule."""
    if payload.get("stop_hook_active") and _take_own_block(payload):
        return None
    _clear_own_block(payload)
    raw = final_text(payload, own_transcript=not subagent) or ""
    lines = [m.group(0) for m in ESCALATE_ANY.finditer(raw)]
    if lines:
        problem = None
        if len(lines) > 1:
            problem = f"it carries {len(lines)} ESCALATE lines; send ONE (batch the questions, or settle the rest)"
        elif not ESCALATE_OK.match(lines[0]):
            problem = "its ESCALATE line is not in the form 'ESCALATE: <question> | default: ... | evidence: ...'"
        if not problem:
            return None
        log_decision("endrun", "block", "bad-escalate", payload)
        return _blocked(payload, {"decision": "block",
                                  "reason": "Your final message cannot be handed back: " + problem + ". "
                                  + ENDRUN_RULE})
    match = DECISION.search(scrub(raw))
    if not match:
        return None
    log_decision("endrun", "block", match.group(0), payload)
    return _blocked(payload, {"decision": "block",
                              "reason": f'Your final message hands over a decision ("{match.group(0)}") with no '
                              "ESCALATE line. " + ENDRUN_RULE})


# A WORDING LINT, nothing more: a question handed to the user whose text mentions spend, cost, caps or budget
# must also carry a 'worst case' (or 'blast radius') phrase. It matches words. It cannot tell whether a worst
# case was actually analysed, whether the figure is right, or whether the spend sits inside the approved total,
# and passing it confers no budget authority.
SPEND_WORDS = re.compile(r"(?i)\b(spend|spent|cost|costs|cents?|budget|caps?|dollars?|paid|charge[sd]?)\b|\$\s?\d")
WORST_CASE = re.compile(r"(?i)\bworst[- ]case\b|\bblast radius\b")
SPEND_NOTE = (
    " SPEND WORDING CHECK: this question mentions spend, cost or a cap but carries no worst-case line. (This "
    "check only reads the wording; it does not judge the analysis or the budget.) Spend inside the approved total "
    "is yours to manage: decide it and do not ask. If the worst case would exceed the approved total, ask, and "
    "state that worst case as an amount on a 'worst case:' line plus the blast radius (what breaks, for whom).")


def spend_ask_without_worst_case(text):
    """True when the message hands the user a question whose wording mentions spend/cost/caps but no worst
    case. A wording lint: it says nothing about whether the worst case was analysed or the spend authorised."""
    t = scrub(text)
    return bool(questions_handed_over(text)) and bool(SPEND_WORDS.search(t)) and not WORST_CASE.search(t)


# stop_hook_active=true says SOME Stop hook blocked the previous stop, not that THIS one did. Other Stop hooks
# cause continuations too, and judging their continuation as a deep-dive rewrite re-blocks a message that was
# never told to rewrite. So this hook records its own block (session id, transcript path and transcript length
# at the time) and treats a continuation as its rewrite only when that record is present and belongs to THIS
# turn (no user prompt written to the transcript since). The record is consumed when read and cleared at every
# ordinary stop, so a stale one cannot claim a later continuation.
def _safe_id(value):
    """A payload id reduced to a safe file-name fragment, so no id can name a path outside STATE."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(value))[:128] or "unknown"


def _own_block_path(payload):
    agent = payload.get("agent_id")
    return STATE / (_safe_id(payload.get("session_id", "unknown")) + (f".{_safe_id(agent)}" if agent else "")
                    + ".stopblock")


def _own_transcript(payload):
    return _path(payload, "agent_transcript_path") or _path(payload, "transcript_path")


def _transcript_size(payload):
    try:
        return os.path.getsize(_own_transcript(payload) or "")
    except OSError:
        return -1


def _mark_own_block(payload):
    """Write this hook's block record and read it back. True only when the record is on disk as written, so the
    next continuation can be recognised as this hook's own; False on any failure."""
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        _prune_state()
        transcript, size = _own_transcript(payload), _transcript_size(payload)
        if transcript is not None and size < 0:
            return False   # a named but unreadable transcript cannot anchor a continuation: fail open
        rec = {"transcript": transcript, "size": size, "at": time.time()}
        path = _own_block_path(payload)
        path.write_text(json.dumps(rec), encoding="utf-8")
        return json.loads(path.read_text(encoding="utf-8")) == rec
    except (OSError, ValueError):
        return False


def _clear_own_block(payload):
    try:
        _own_block_path(payload).unlink()
    except OSError:
        pass


def _new_user_turn_since(path, offset):
    """True when a real user prompt was written to the transcript after byte `offset`: the record then belongs
    to an earlier turn. Any non-isMeta user entry counts, whatever its content, except one made only of tool
    results; hook feedback is written as an isMeta user entry. Unreadable -> False (same turn), the direction
    that keeps the rewrite bound."""
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            for line in fh:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict) or entry.get("type") != "user" or entry.get("isMeta"):
                    continue
                content = (entry.get("message") or {}).get("content")
                if isinstance(content, list) and content and all(
                        isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
                    continue
                return True
    except (OSError, TypeError, ValueError):
        return False
    return False


def _take_own_block(payload):
    """True when this hook blocked this session's previous stop IN THIS TURN (consumes the record either way)."""
    try:
        rec = json.loads(_own_block_path(payload).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    _clear_own_block(payload)
    if not isinstance(rec, dict):
        return False
    size = rec.get("size")
    if rec.get("transcript") is None and _own_transcript(payload) is None and size == -1:
        # No transcript on either side to anchor the turn: the record is anchored in time instead. Without this,
        # nothing could ever establish ownership and every continuation would be blocked again, without end.
        at = rec.get("at")
        return isinstance(at, (int, float)) and 0 <= time.time() - at < REBLOCK_STATE_S
    if not (rec.get("transcript") == _own_transcript(payload)
            and isinstance(size, int) and size <= _transcript_size(payload)):
        return False
    if size < 0:
        return False   # a transcript named but unreadable when the block was recorded: not ownership
    return not _new_user_turn_since(_own_transcript(payload), size)


def _blocked(payload, result):
    """Emit `result` only when the block record is durably written. A block this hook cannot later recognise as
    its own would make the next continuation look foreign and be judged -- and blocked -- again, without bound.
    So an unwritable state directory means no block at all: the gate fails open."""
    if not _mark_own_block(payload):
        log_decision("block-unrecorded", "pass", "state not writable", payload)
        return None
    return result


def stop(payload):
    if payload.get("agent_id"):
        return endrun(payload, subagent=True)    # endrun owns its continuation check
    if is_headless():
        return endrun(payload, subagent=False)
    path = _path(payload, "transcript_path")
    if not path or not os.path.exists(path):
        _clear_own_block(payload)   # a pass never leaves a record behind
        return None
    text = payload.get("last_assistant_message") or last_assistant_text(path)
    mech = mechanics_choice(text)
    # Another Stop hook's continuation (stop_hook_active without this hook's own record) is NOT a rewrite: it
    # is judged as an ordinary final message below, minus the correction-only instruction, which would cut
    # short the work the other hook asked for.
    foreign = bool(payload.get("stop_hook_active")) and not _take_own_block(payload)
    if payload.get("stop_hook_active") and not foreign:
        # The rewrite after this hook's block. It passes if it hands over nothing, or carries a valid
        # classification line per question and none with a class outside the list. Otherwise it is blocked
        # ONCE more (shared bound, _reblock_once).
        if mech and _reblock_once(payload):
            log_decision("stop-rewrite", "block", "mechanics-choice", payload)
            return _blocked(payload, {"decision": "block",
                                      "reason": "Your rewrite still asks the user to choose among git/PR/CI "
                                      "mechanics." + MECHANICS_NOTE})
        if spend_ask_without_worst_case(text) and _reblock_once(payload):
            log_decision("stop-rewrite", "block", "spend-without-worst-case", payload)
            return _blocked(payload, {"decision": "block",
                                      "reason": "Your rewrite still asks the user about spend." + SPEND_NOTE})
        asked = questions_handed_over(text)
        valid, invalid = evidence_lines(text)
        if asked and (valid < asked or invalid) and _reblock_once(payload):
            log_decision("stop-rewrite", "block", f"unclassified asked={asked} valid={valid} invalid={invalid}",
                         payload)
            return _blocked(payload, {"decision": "block",
                                      "reason": f"Rewrite blocked: {asked} question(s) handed over, {valid} valid "
                                      f"'{EVIDENCE_MARKER}' line(s), {invalid} with a class outside the list."
                                      + EVIDENCE_NOTE + CHECKLIST})
        return None
    _clear_own_block(payload)  # an ordinary stop: any earlier record is stale
    match = stop_handover(text)
    if not match:
        return None
    # A FIRST message that already meets the rewrite standard -- a valid line for every question it hands
    # over, none invalid, and no git/PR/CI mechanics choice -- passes. Blocking it only to have it re-sent
    # costs a turn per genuine ask.
    if not mech:
        asked = questions_handed_over(text)
        valid, invalid = evidence_lines(text)
        if asked and valid >= asked and not invalid:
            if spend_ask_without_worst_case(text):
                log_decision("stop", "block", "spend-without-worst-case", payload)
                return _blocked(payload, {"decision": "block",
                                          "reason": "Your message asks the user about spend." + SPEND_NOTE})
            log_decision("stop", "pass", f"pre-classified asked={asked} valid={valid}", payload)
            return None
    # Only an AMBIGUOUS lexical positive -- no unambiguous request form, no mechanics choice and no structural
    # ask in the final paragraph -- is offered to the optional classifier, which can only turn it into a pass.
    # Unconfigured, unavailable, slow or failing -> the block stands.
    if not mech and not STRONG_ASK.search(scrub(text)) and not structural_ask(text):
        p = classify_ask(text)
        if p is not None and p < classifier_pass_below():
            log_decision("stop", "pass", f"classifier p_ask={p:.3f} over {match.group(0)}", payload)
            return None
    log_decision("stop", "block", match.group(0), payload)
    return _blocked(payload, {
        "decision": "block",
        "reason": f'Your last message hands the user a decision ("{match.group(0)}"). ' + CHECKLIST
        + (MECHANICS_NOTE if mech else "")
        + (" Then finish what you were doing, and keep each question that stays with its 'human-shaped:' line."
           if foreign else
           " Then send a SHORT CORRECTION, not the whole message again (the user already has the rest on"
           " screen; repeating it costs tokens and makes the thread hard to read): one line per item you"
           " now settle, stated as its outcome, and each question you keep, with its 'human-shaped:' line."
           " Nothing else."),
    })


# A negation removes ITSELF plus at most a three-word object phrase ("needs your sign-off", "needs you to
# decide"). An unbounded removal deleted a request in the same sentence -- "Nothing here needs you, but should I
# proceed?". The object stops at any punctuation (it never removes a '?', a dash or a semicolon) and at a
# contrast, continuation or question word, so "should I ...", "do you want me to ..." and "can I ..." always
# survive. And a negation is not removed at all when what follows it in the sentence is an exception ("but",
# "except", "only", "apart from", "other than", ...) or a question: "Nothing needs you except your approval"
# says something DOES need you.
_NEG_OBJECT_STOP = (r"(?:but|except|only|still|and|though|although|however|unless|other|apart|besides|aside|bar|"
                    r"beyond|save|just|yet|so|or|nor|while|until|should|shall|can|could|would|will|do|does|did|want|"
                    r"may|might|must|you|your|yours|is|are|was|were|please)")
_NEG_OBJECT = r"(?:[ \t]+(?!" + _NEG_OBJECT_STOP + r"\b)\w[\w'-]*){0,3}"
_NEG_EXCEPTION = re.compile(
    r"[ \t]*(?:[,;:]|-{1,2}|\u2014|\u2013)?[ \t]*(?:but|except|only|apart|besides|aside|other\s+than|bar|beyond|"
    r"save|though|although|however|unless|just)\b", re.IGNORECASE)
# The negated subject: up to two plain words may sit between it and the verb ("Nothing here needs you",
# "Nothing in that message needs you"). The SECOND of those words may not be a gerund: "Nothing new merging
# needs your go-ahead" has a new clause subject ("merging"), not a negated one.
_NEG_GAP_WORD = (r"(?:(?:about|in|of|on|from|for|with|at|to|by|under)\s+(?:this|that|it|the|these|those)\b"
                 r"|(?!(?:needs?|requires?|waits?|waiting|blocked|but|and|so|yet|or|though|although|while|except|"
                 r"until|this|that|it|the|these|those)\b){ing}[\w'-]+)")
_NEGATION = re.compile(
    # Punctuation and conjunctions end the subject ("No tests ran but this needs you" still blocks); this /
    # that / it / the / these / those are skipped only after a preposition, so they cannot open a NEW clause
    # subject ("No doubt this needs your sign-off"); idioms such as no doubt / no question / no rush never negate.
    r"\b(?:nothing|no\s+(?!(?:doubt|question|rush|worry|worries|hurry|matter|problem|wonder|surprise|kidding|way|"
    r"idea|luck|stress)\b)\w+|none)"
    r"(?:\s+" + _NEG_GAP_WORD.format(ing="") + r"(?:\s+" + _NEG_GAP_WORD.format(ing=r"(?!\w+ing\b)") + r")?)?\s+"
    r"(?:is\s+|still\s+|is\s+still\s+)?(?:needs?|requires?|waits?\s+on|waiting\s+on|blocked\s+on)"
    r"\s+(?:you|your)\b" + _NEG_OBJECT,
    re.IGNORECASE,
)
# "doesn't need you" / "does not need your decision" / "no longer needs you"; bounded the same way.
_NEGATION_VERB = re.compile(
    r"\b(?:doesn'?t|does\s+not|don'?t|do\s+not|no\s+longer|never)\s+(?:needs?|requires?)\s+(?:you|your)\b"
    + _NEG_OBJECT,
    re.IGNORECASE,
)


def _drop_negation(m):
    rest = m.string[m.end():]
    if _NEG_EXCEPTION.match(rest) or re.match(r"[^.!\n]*\?", rest):
        return m.group(0)  # "... needs you except/but ...", or a question in the same sentence: not an absence
    return " "


def scrub(text):
    """What the message DOES: mentions (quoted or code spans) and negated statements removed."""
    # Quoted or code spans are mentions of a phrase, not uses of it (e.g. describing this gate).
    text = re.sub(r'`[^`]*`|"[^"\n]*"|\u201c[^\u201d\n]*\u201d', " ", text or "")
    # Negated statements ("nothing needs your decision") report the absence of a decision; only the negation
    # itself is removed (see the note above).
    text = _NEGATION.sub(_drop_negation, text)
    text = _NEGATION_VERB.sub(_drop_negation, text)
    return text


# The FIRST Stop block is narrowed. Firing on any hand-over phrase ANYWHERE in the message blocked reports ABOUT
# other work ("Lane B needs you to have merged #1490", "Open questions: none.", "The HITL label was removed").
# So:
#   1. the two unambiguous request forms (should I ..., do/would you want/like me to ...) scan the whole message;
#   2. every other phrase counts only in the TAIL (the last paragraph, at least the last 4 and at most the last
#      12 non-empty lines), where a hand-over sits;
#   3. a tail line whose subject is a third party (a lane or session id, a PR number, "they") or that reports no
#      action ("none", "no action", "nothing to do") does not count; blockquoted lines are quoted material;
#   4. a "Questions:/Decisions:" heading counts only when items follow it;
#   5. bare HITL and reported "tell me which/if/whether" are dropped; "your" must be followed by whitespace
#      (not "your-side"); the forms "... is yours if ..." / "your move" are added.
# The rewrite re-block and the end-of-run gate still use DECISION.
STRONG_ASK = re.compile(r"should I (proceed|go ahead|do)|(do|would) you (want|like) me to", re.IGNORECASE)
STOP_DECISION = re.compile(
    r"your (call|decision|go-ahead|approval|sign-?off)"
    r"|needs? (you\b|your\s)"
    r"|requires? (you\b|your\s)"
    r"|decisions? (pending|needed|for you)"
    r"|pending (your|user|owner) decision"
    r"|up to you"
    r"|want me to (proceed|go ahead|do|run|merge|push)"
    r"|(only|just) you (can|could|need|have)"
    r"|decisions? (only|that only|you|for you)\b"
    r"|(waiting|blocked|depends?) on (you\b|your\s)"
    r"|for you to (decide|choose|confirm|pick|sign|rule)"
    r"|unless you (redirect|object|say|tell|stop)"
    r"|\b(is|are) yours(\s+if\b|\s*[.!]?\s*$)"
    r"|\byour move\b"
    r"|(?P<heading>^[#>*\s-]*(open |pending |your )?(decisions?|questions?) ?(\*\*)?:)",
    re.IGNORECASE | re.MULTILINE,
)
TAIL_MIN, TAIL_MAX = 4, 12
THIRD_PARTY = re.compile(
    r"^[ \t>*\-\d.)]*(\*\*)?[ \t]*(#\d+|PR\s*#?\d+\b|they\b|lanes?\b|session\b|"
    r"[A-Za-z0-9]+(?:[-.][A-Za-z0-9]+)+(\*\*)?\s*:)", re.IGNORECASE)
REPORT_FORM = re.compile(r"\b(none|no action|nothing to do|n/a)\b", re.IGNORECASE)
# A "none" anywhere in a line must not exempt the WHOLE line ("None of the lanes need you; is the delete OK?").
# A "none" that is not a bare answer ("Open questions: none.", "none so far") exempts only its own sentence, and
# never a needs / requires / waiting-on match: whether a negated "needs you" reports an absence is the negation
# scrub's call, and a match it left in place is not one.
_REPORT_NOT_NONE = re.compile(r"\b(no action|nothing to do|n/a)\b", re.IGNORECASE)
_BARE_NONE = re.compile(r"\bnone\b\s*(?:(?:so\s+far|yet|left|remaining|outstanding|open|pending|needed|for\s+now|"
                        r"at\s+the\s+moment)\b\s*)?(?:[.,;:)!*/|]|$)", re.IGNORECASE)
_VERB_MATCH = re.compile(r"(needs?|requires?|waiting|blocked|depends?)\b", re.IGNORECASE)


def _reports_nothing(ln, start, matched):
    """True when line ln reports no action, judged for the match `matched` at offset `start` (see above)."""
    if not REPORT_FORM.search(ln):
        return False
    if _REPORT_NOT_NONE.search(ln) or _BARE_NONE.search(ln):
        return True
    if _VERB_MATCH.match(matched):
        return False
    b = max(ln.rfind(c, 0, start) for c in ".!?")
    e = [i for i in (ln.find(c, start) for c in ".!?") if i != -1]
    return bool(re.search(r"\bnone\b", ln[b + 1:min(e) if e else len(ln)], re.IGNORECASE))


def _tail_lines(text):
    lines = text.splitlines()
    nonempty = [i for i, ln in enumerate(lines) if ln.strip()]
    if not nonempty:
        return []
    last = nonempty[-1]
    start = last
    while start > 0 and lines[start - 1].strip():
        start -= 1  # back to the start of the last paragraph
    tail = lines[start:last + 1][-TAIL_MAX:]
    if len(tail) < TAIL_MIN:
        tail = [lines[i] for i in nonempty[-TAIL_MIN:]]
    return tail


# "Decision needed:" / "your call" outside the tail still hands over an irreversible act when the SAME sentence
# names a write, merge, delete or deploy. Third-party and no-action report lines still do not count.
ANY_PARA_ASK = re.compile(r"decisions?\s+needed\b|\byour\s+call\b", re.IGNORECASE)
ACTION_VERB = re.compile(r"\b(writ(e|es|ing|ten)|merg(e|es|ed|ing)|delet(e|es|ed|ing)|deploy(s|ed|ing)?)\b",
                         re.IGNORECASE)


def action_handover(t):
    for ln in t.splitlines():
        if THIRD_PARTY.match(ln):
            continue
        for sent in re.split(r"(?<=[.!?])\s+", ln):
            m = ANY_PARA_ASK.search(sent)
            if m and ACTION_VERB.search(sent) and not _reports_nothing(sent, m.start(), m.group(0)) \
                    and not (_BARE_NONE.search(ln) or _REPORT_NOT_NONE.search(ln)):
                return m
    return None


def stop_handover(text):
    """The match that makes the final message a hand-over of a decision to the user, or None."""
    t = scrub(text)
    t = "\n".join(ln for ln in t.splitlines() if not ln.lstrip().startswith(">"))
    m = STRONG_ASK.search(t)
    if m:
        return m
    m = action_handover(t)
    if m:
        return m
    tail = _tail_lines(t)
    for i, ln in enumerate(tail):
        if THIRD_PARTY.match(ln):
            continue
        for m in STOP_DECISION.finditer(ln):
            if m.group("heading"):
                rest = ln[m.end():].strip(" *\t")
                follows = [x for x in tail[i + 1:] if LIST_ITEM.match(x)]
                if (rest and not REPORT_FORM.search(rest)) or (not rest and follows):
                    return m
                continue
            if _reports_nothing(ln, m.start(), m.group(0)):
                continue
            return m
    return None


# Structural detector. The lexical gate cannot tell a REPORT of a ruling from a REQUEST for one. What does
# separate them is structure: a request almost always puts a question to the reader, or an imperative to the
# user, in the final paragraph. This detector never blocks on its own. It decides only whether an ambiguous
# lexical positive may be offered to the classifier (it may not, when the detector fires), so it can only keep a
# block, never remove one.
_ASK_OPENER = re.compile(r"^\W*(which|whether|what|how|do|does|did|is|are|would|could|can|shall|may|should|will|"
                         r"want|ok|okay|go|proceed|merge|deploy|delete|push|run|keep|drop|ship)\b", re.IGNORECASE)
_READER_IMPERATIVE = re.compile(
    r"(^|[.!;:]\s+|\*\*\s*|^[ \t>*\-\d.)]*)(please\s+)?(confirm|approve|say\s+(the\s+word|go|yes|no|so)|reply|"
    r"pick|choose|decide|tell\s+me|let\s+me\s+know|give\s+me|sign\s+off|rule\s+on|answer)\b"
    r"|\b(say|reply|type)\s+[\"'\u201c]?(go|yes|no|approved|hold)\b"
    r"|\bplease\s+(confirm|approve|reply|pick|choose|decide|answer|say|sign)\b",
    re.IGNORECASE | re.MULTILINE)
# A question the sender asks and answers itself in a status line ("Merged #12. Why did CI flake? Re-running."):
# a diagnostic why/what-happened question with no cue addressing the reader. Deliberately narrow.
RHETORICAL = re.compile(r"^\W*(why (did|was|were|has|had)|what (happened|broke|went wrong|changed|failed))\b"
                        r"(?! not\b)", re.IGNORECASE)
ASK_CUE = re.compile(r"\b(you|your|yours|should|shall|ok|okay|I|we)\b", re.IGNORECASE)


def structural_ask(text):
    """A question addressed to the reader, or an imperative to the user, in the final paragraph (the Stop tail).
    Quoted or code spans and blockquotes are mentions, not asks; self-answered diagnostic questions do not
    count."""
    t = scrub(text)
    t = "\n".join(ln for ln in t.splitlines() if not ln.lstrip().startswith(">"))
    for ln in _tail_lines(t):
        if THIRD_PARTY.match(ln):
            continue
        for sentence in re.split(r"(?<=[.?!])\s+", ln):
            if QUESTION_MARK.search(sentence) and not (RHETORICAL.match(sentence) and not ASK_CUE.search(sentence)):
                body = re.sub(r"^[ \t>*\-\d.)]*(\*\*[^*]*\*\*:?)?\s*", "", sentence)
                if ASK_CUE.search(sentence) or _ASK_OPENER.match(body):
                    return sentence
        m = _READER_IMPERATIVE.search(ln)
        if m:
            return m.group(0)
    return None


# ---- the optional classifier plug ---------------------------------------------------------------------------
# DEEP_DIVE_CLASSIFIER_CMD         JSON argv list of an adapter: reads {"tail": "..."} on stdin, prints
#                                  {"p_ask": <0..1>} as its last stdout line. Unset -> lint only (the default).
# DEEP_DIVE_CLASSIFIER_TIMEOUT_S   the adapter's budget; may only LOWER the cap below. The cap stays well under a
#                                  Stop hook timeout, and a hook killed on its timeout fails open anyway.
# DEEP_DIVE_CLASSIFIER_PASS_BELOW  the cut: p_ask strictly below it turns an ambiguous block into a pass.
#                                  Clamped to [0, CLASSIFIER_PASS_BELOW_MAX]. The default is a conservative
#                                  starting point, not a calibrated value: freeze your own cut on a labelled set of
#                                  your own messages before you rely on an adapter.
CLASSIFIER_TIMEOUT_S = 8.0
CLASSIFIER_PASS_BELOW = 0.15
CLASSIFIER_PASS_BELOW_MAX = 0.5
CLASSIFIER_TAIL_LINES = 15


def classifier_tail(text, n=CLASSIFIER_TAIL_LINES):
    lines = (text or "").splitlines()
    ne = [i for i, ln in enumerate(lines) if ln.strip()]
    return "\n".join(lines[ne[-n]:] if len(ne) >= n else lines).strip("\n")


def classifier_pass_below(env=None):
    env = os.environ if env is None else env
    try:
        v = float(env.get("DEEP_DIVE_CLASSIFIER_PASS_BELOW") or CLASSIFIER_PASS_BELOW)
    except ValueError:
        return CLASSIFIER_PASS_BELOW
    if v != v:  # NaN
        return CLASSIFIER_PASS_BELOW
    return min(max(v, 0.0), CLASSIFIER_PASS_BELOW_MAX)


def classify_ask(text, env=None):
    """P(ask) from the configured adapter, or None (no adapter, or any failure)."""
    env = os.environ if env is None else env
    try:
        argv = json.loads(env.get("DEEP_DIVE_CLASSIFIER_CMD") or "null")
        if not (isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv)):
            return None
        timeout = min(float(env.get("DEEP_DIVE_CLASSIFIER_TIMEOUT_S") or CLASSIFIER_TIMEOUT_S), CLASSIFIER_TIMEOUT_S)
        import subprocess
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, encoding="utf-8")
        try:
            out, _ = proc.communicate(json.dumps({"tail": classifier_tail(text)}), timeout=timeout)
        except subprocess.TimeoutExpired:
            # Kill and return at once: waiting for the pipes could outlast the budget when a grandchild still
            # holds them open.
            proc.kill()
            return None
        if proc.returncode != 0:
            return None
        p = float(json.loads(out.strip().splitlines()[-1])["p_ask"])
        return p if 0.0 <= p <= 1.0 else None
    except Exception:  # noqa: BLE001 - any failure falls back to the lint's verdict
        return None


LOG_MAX_BYTES = 1024 * 1024


def log_decision(mode, verdict, match, payload):
    """Opt-in: when DEEP_DIVE_GATE_LOG names a file, append one JSON line per non-silent decision -- the mode,
    the verdict and the matched phrase (at most 120 chars), never the message. Never changes a decision."""
    try:
        target = os.environ.get("DEEP_DIVE_GATE_LOG")
        if not target:
            return
        path = Path(target)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Bounded: past LOG_MAX_BYTES the log moves to '<name>.1' (replacing the previous one) and a new file
        # starts, so the log never holds more than about twice the cap.
        try:
            if path.stat().st_size >= LOG_MAX_BYTES:
                os.replace(path, path.with_name(path.name + ".1"))
        except OSError:
            pass
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "guard": "deep-dive-gate", "mode": mode,
               "verdict": verdict, "match": (match or "")[:120],
               "session_id": (payload or {}).get("session_id"), "agent_id": (payload or {}).get("agent_id")}
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 - logging never changes a decision
        pass


def read_stdin(stream=None):
    """The hook payload, decoded as UTF-8 whatever the console code page. On Windows sys.stdin decodes a pipe
    with the locale code page, so an em dash in a valid 'human-shaped: human-reserved -- ...' line arrived as
    mojibake and was judged 'a class outside the list'."""
    stream = stream or sys.stdin
    buf = getattr(stream, "buffer", None)
    if buf is None:
        return stream.read()
    return buf.read().decode("utf-8-sig", errors="replace")


MODES = {"ask": ask, "stop": stop, "endrun": lambda p: endrun(p, subagent=True)}


def main(argv=None, stdin=None, stdout=None):
    argv = sys.argv[1:] if argv is None else argv
    stdout = stdout or sys.stdout
    try:
        handler = MODES.get(argv[0] if argv else "")
        payload = json.loads(read_stdin(stdin) or "{}")
        out = handler(payload) if (handler and isinstance(payload, dict)) else None
        if out:
            stdout.write(json.dumps(out) + "\n")   # ensure_ascii: safe on any console code page
    except Exception:  # noqa: BLE001 - fail open: a broken gate must never wedge a session
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
