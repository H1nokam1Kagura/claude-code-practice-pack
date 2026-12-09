#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""readgate.py -- post-compaction READ GATE (PreToolUse on side-effect tools; PostToolUse + PostToolUseFailure on Read).

After a compaction postcompact_reanchor.py tells the model to Read named files in full. A reminder can be
skipped and nothing notices, so this enforces it. postcompact_reanchor.py calls arm(), which writes a
per-session marker  <config>/state/readgate-<session_id>.json  (<config> = CLAUDE_CONFIG_DIR, else ~/.claude):

    {version, session_id, created_at (epoch s), denials, arms,
     entries: [{path, any (bool), lines (null until first read), covered: [[a, b], ...]}]}

  pre  (PreToolUse; settings.json matcher = side-effect tools only: Bash|PowerShell|Edit|Write|NotebookEdit|
       Agent|SendMessage|Skill|mcp__.*): while the marker has unread entries, DENY the call, naming the
       files still to read. Read/Grep/Glob/ToolSearch are read-only and carry no hook at all (no latency, and
       the model can always read its way out). A Read of a listed file / ToolSearch is still allowed here
       if a matcher ever reaches them.
  post (PostToolUse, Read): a successful Read of a listed file records the line range it REQUESTED (offset
       default 1, limit default 2000 = the Read tool's window). The hooks docs do not specify the Read tool's
       tool_response shape, so the gate does not infer coverage from it; a line the Read tool itself shortens
       (a very long line) cannot be read any further, and counts as read. The entry clears when the union covers 1..N.
       A truncating offset/limit does not clear it; a file over 2000 lines needs several reads.
       An entry marked `any` (a listed file > MAX_GATE_BYTES or > READ_WINDOW lines, whose full read would
       refill the context) is satisfied by ANY successful Read of it.
  fail (PostToolUseFailure, Read): a failed Read of a listed file counts as a denial toward MAX_DENIALS (no
       silent stall until the TTL); a file that is missing or unreadable is dropped from the list (logged).

State: the marker is updated by locked (token lockfile, O_EXCL; a stale lock is taken over only by the holder
of an O_EXCL takeover file that re-checks its age), atomic (tmp + replace) read-modify-write, so parallel
Reads do not lose coverage. The stale takeover is BEST EFFORT, not a mutual-exclusion proof: the age check and
the unlink are two steps, so a holder that is still alive past LOCK_STALE_S and releases in that instant can
see a fresh lock removed. The cost is a lost coverage/denial update, which the TTL and the denial cap bound; every marker delete is also done under the lock, after a re-check. Re-arming while
a marker is live keeps coverage, the ORIGINAL deadline and the denial count. The arm COUNT lives in a
per-session ledger (state/armledger-<session_id>.json) that outlives the marker: the 4th arm in one session
is refused (fail open, MAX_ARMS = 3) however the earlier markers ended. The session id is the one
in the fully parsed payload (the hook parses only when a marker exists), never taken from a scan of raw text.

FAIL OPEN (allow, and log to <config>/logs/readgate.log with the reason): no marker, marker unparseable or
malformed, older than TTL_S (10 min), another session, a transcript that is not the main session's, more than
MAX_DENIALS denials, a marker write/lock failure, any internal error. Subagents (agent_id, or a
subagents/agent-*.jsonl transcript) are never gated. Per the hooks docs a PreToolUse hook that TIMES OUT does
not block the call, so the 5 s timeout is not a trap either.

LEFT IN PLACE: if an outside program's handle blocks BOTH writing and deleting the marker, the marker stays
as it is; it is then bounded by the TTL (10 min from the original arm) and the denial cap, like any gate.

UNARMED PATH (the common case): read stdin, list the state directory once for any readgate-*.json marker, and
exit 0 if there is none: no JSON is parsed and json is not imported. When a marker exists (only after a
compaction) the payload is parsed in full and the gate decided on the parsed session_id.
STDLIB ONLY. Run: python -I -S readgate.py pre|post|fail   (payload on stdin)
"""
import os
import sys
import time

if __name__ != "__main__":      # as a hook, json (which pulls in re) is imported only once a marker exists
    import json

HOME = os.path.expanduser("~")
CLAUDE = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude")
TTL_S = 600
MAX_DENIALS = 40
MAX_ARMS = 3
READ_WINDOW = 2000
MAX_GATE_BYTES = 200 * 1024
LOCK_TRIES, LOCK_SLEEP_S, LOCK_STALE_S = 100, 0.02, 5
LOG_MAX_BYTES = 1024 * 1024          # readgate.log moves to readgate.log.1 past this (best effort)
LEDGER_KEEP_S = 7 * 24 * 3600        # an arm ledger untouched this long, with no marker beside it, is removed
LEDGER_SWEEP_MAX = 20                # ledgers removed per call, at most
_GITBASH_DRIVES = sys.platform == "win32"   # /c/x means C:/x only on Windows; on POSIX it is a real path
ALLOWED_OTHER = ("toolsearch",)
VERSION = 2


def _log(claude, event, **kw):
    try:
        d = os.path.join(claude, "logs")
        os.makedirs(d, exist_ok=True)
        lg = os.path.join(d, "readgate.log")
        try:
            if os.path.getsize(lg) > LOG_MAX_BYTES:
                os.replace(lg, lg + ".1")
        except OSError:
            pass
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event}
        rec.update(kw)
        with open(lg, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception:
        pass


def marker_path(session_id, claude=CLAUDE):
    sid = "".join(c if (c.isalnum() and c.isascii()) or c in "._-" else "_" for c in str(session_id))[:100]
    return os.path.join(claude, "state", "readgate-%s.json" % sid)


def norm(p):
    """Comparable form of a path: git-bash /c/x -> C:/x (Windows only), absolute, symlinks resolved (realpath), Windows 8.3
    names expanded (GetLongPathName), case and slashes folded."""
    p = str(p).strip()
    if _GITBASH_DRIVES and len(p) > 3 and p[0] == "/" and p[1].isalpha() and p[2] == "/":
        p = p[1] + ":/" + p[3:]
    p = os.path.realpath(os.path.abspath(p))
    if sys.platform == "win32":
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(32768)
            if ctypes.windll.kernel32.GetLongPathNameW(p, buf, 32768):
                p = buf.value
        except Exception:
            pass
    return os.path.normcase(p).replace("\\", "/")


def is_subagent(payload):
    aid = payload.get("agent_id")
    if isinstance(aid, str) and aid.strip():
        return True
    tp = str(payload.get("transcript_path") or "").replace("\\", "/")
    base = os.path.basename(tp)
    return (os.path.basename(os.path.dirname(tp)) == "subagents"
            and base.startswith("agent-") and base.endswith(".jsonl"))


def not_main_transcript(payload):
    """A transcript that is not <session_id>.jsonl is not the main session's (e.g. a background subagent whose
    payload carries no agent_id: the docs do not say it does). Absent transcript_path -> False."""
    tp = str(payload.get("transcript_path") or "").replace("\\", "/")
    if not tp:
        return False
    return os.path.basename(tp) != "%s.jsonl" % payload.get("session_id")


def count_lines(path):
    n, last = 0, b""
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            n += chunk.count(b"\n")
            last = chunk[-1:]
    return n + (1 if last not in (b"", b"\n") else 0)


# ------------------------------------------------------------------ locked, atomic marker access

def _break_stale(lp):
    """Take over a lock older than LOCK_STALE_S. Only the holder of the O_EXCL takeover file may unlink, and it
    re-checks the lock's age while holding it, so a lock that was released and re-acquired meanwhile (fresh
    mtime) is never removed, and two contenders cannot both unlink."""
    tk = lp + ".takeover"
    try:
        os.close(os.open(tk, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except (FileExistsError, PermissionError):
        try:
            if time.time() - os.path.getmtime(tk) > 2 * LOCK_STALE_S:   # a taker that died mid-takeover
                os.remove(tk)
        except OSError:
            pass
        return
    except OSError:
        return
    try:
        if time.time() - os.path.getmtime(lp) > LOCK_STALE_S:
            os.remove(lp)
    except OSError:
        pass
    finally:
        try:
            os.remove(tk)
        except OSError:
            pass


def _lock(mp, tries=None):
    """(path, token) of the acquired lock, or None. The token is written into the lock file so that only its
    owner unlinks it. tries=1 is a single attempt that never sleeps (the sweep skips a held lock, never waits)."""
    lp = mp + ".lock"
    token = "%d-%r" % (os.getpid(), time.time())
    tries = LOCK_TRIES if tries is None else tries
    for _ in range(tries):
        try:
            fd = os.open(lp, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, token.encode())
            finally:
                os.close(fd)
            return (lp, token)
        except (FileExistsError, PermissionError):   # Windows: PermissionError while the holder's unlink is pending
            try:
                if tries > 1 and time.time() - os.path.getmtime(lp) > LOCK_STALE_S:   # a one-try lock never breaks one
                    _break_stale(lp)
                    # A competing taker can leave the stale lock in place.
                    # Back off below instead of exhausting retries in a busy loop.
            except OSError:
                pass
            if tries > 1:
                time.sleep(LOCK_SLEEP_S)
        except OSError:
            return None
    return None


def _unlock(h):
    """Unlink the lock only if it is still ours (it may have been taken over after going stale)."""
    lp, token = h
    try:
        with open(lp, encoding="utf-8") as f:
            mine = f.read() == token
        if mine:
            os.remove(lp)
    except OSError:
        pass


def _delete_if(mp, claude, still, wait=True):
    """Delete the marker under its lock, only if still(marker-or-None) holds on a re-read made while holding
    the lock (None = unparseable). A lock failure leaves the marker (the caller fails open anyway); with
    wait=False the lock is tried once and a held lock means skip."""
    h = _lock(mp) if wait else _lock(mp, tries=1)
    if h is None:
        _log(claude, "fail_open", reason="lock_failed_on_delete")
        return False
    try:
        try:
            with open(mp, encoding="utf-8") as f:
                m = _validate(json.load(f))
        except FileNotFoundError:
            return False
        except Exception:
            m = None
        if still(m):
            _release(mp)          # delete, or write it back expired when another process holds it open
            return True
        return False
    finally:
        _unlock(h)


def _num(x):
    """A finite JSON number (not bool, not NaN/Infinity, which json.load accepts)."""
    import math
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _validate(m):
    if not isinstance(m, dict) or not isinstance(m.get("entries"), list):
        raise ValueError("malformed")
    if not _num(m.get("created_at")):
        raise ValueError("malformed")
    for e in m["entries"]:
        if not isinstance(e, dict) or not isinstance(e.get("path"), str) or not isinstance(e.get("covered"), list):
            raise ValueError("malformed entry")
        if e.get("lines") is not None and not _num(e["lines"]):
            raise ValueError("malformed lines")
        for r in e["covered"]:
            if not (isinstance(r, list) and len(r) == 2 and _num(r[0]) and _num(r[1])):
                raise ValueError("malformed range")
    for k, hi in (("denials", MAX_DENIALS), ("arms", MAX_ARMS)):
        if k in m and (not _num(m[k]) or isinstance(m[k], float) or not 0 <= m[k] <= hi):
            raise ValueError("malformed counter")      # a negative count would buy extra denials
    m["denials"] = m["denials"] if isinstance(m.get("denials"), int) else 0
    m["arms"] = m["arms"] if isinstance(m.get("arms"), int) else 1
    return m


def _write(mp, data):
    tmp = "%s.tmp%d" % (mp, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    for i in range(10):
        try:
            os.replace(tmp, mp)
            return
        except PermissionError:      # Windows: a reader has the marker open for an instant
            if i == 9:
                raise
            time.sleep(0.02)


def _remove(mp):
    """Delete the marker; True when it is gone. Windows refuses while another process has it open, so retry."""
    for i in range(5):
        try:
            os.remove(mp)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            time.sleep(0.02)
    return not os.path.exists(mp)


def _release(mp):
    """Make the marker stop gating. Delete it; if another process holds it open and it cannot be deleted, write it
    back EXPIRED (created_at 0), which every reader treats as stale and fails open on."""
    if _remove(mp):
        return
    try:
        with open(mp, encoding="utf-8") as f:
            m = json.load(f)
        m["created_at"] = 0
        try:
            _write(mp, m)
        except OSError:
            _write_in_place(mp, m)
    except Exception:
        pass


def _write_in_place(mp, data):
    """Last resort when the marker can be neither deleted nor replaced because another process holds it open:
    overwrite it where it lies (open-for-write is allowed while a reader has it)."""
    with open(mp, "w", encoding="utf-8") as f:
        json.dump(data, f)


def mutate(mp, fn, claude=CLAUDE):
    """Locked read-modify-write. fn(marker) mutates it in place and returns "write" or "delete" (or "keep").
    Returns fn's verdict, or None when the lock/read/write failed (the caller then fails OPEN)."""
    lp = _lock(mp)
    if lp is None:
        _log(claude, "fail_open", reason="lock_failed")
        return None
    try:
        with open(mp, encoding="utf-8") as f:
            m = _validate(json.load(f))
        v = fn(m)
        if v == "write":
            _write(mp, m)
        elif v == "delete" and not _remove(mp):
            # Could not delete (another hook has the file open). Persist the state fn computed instead of
            # leaving the OLD one behind, which would lose the coverage just recorded and deny wrongly.
            try:
                _write(mp, m)
            except OSError:
                _write_in_place(mp, m)
        return v
    except Exception as exc:
        _log(claude, "fail_open", reason="marker_write_failed", error=type(exc).__name__)
        return None
    finally:
        _unlock(lp)


# ------------------------------------------------------------------------------------- arming

def ledger_path(session_id, claude=CLAUDE):
    """Per-session arm ledger, kept apart from the marker so that deleting the marker does not reset the count."""
    return os.path.join(os.path.dirname(marker_path(session_id, claude)),
                        "armledger-" + os.path.basename(marker_path(session_id, claude))[len("readgate-"):])


def _entry(p):
    size = os.path.getsize(p)
    big = size > MAX_GATE_BYTES or (count_lines(p) > READ_WINDOW)
    return {"path": p, "any": bool(big), "lines": None, "covered": []}


def arm(session_id, paths, claude=CLAUDE, now=None):
    """Write (or merge into) the marker for these existing files. Returns the marker path, or None (nothing
    to gate, cap reached, or failure: all fail open)."""
    if not session_id or not paths:
        return None
    now = time.time() if now is None else now
    mp = marker_path(session_id, claude)
    try:
        os.makedirs(os.path.dirname(mp), exist_ok=True)
        new, seen = [], set()
        for p in paths:
            if os.path.isfile(p) and norm(p) not in seen:
                seen.add(norm(p))
                new.append(_entry(p))
        if not new:
            return None
        h = _lock(mp)
        if h is None:
            _log(claude, "fail_open", reason="lock_failed", session_id=session_id)
            return None
        try:
            lg = ledger_path(session_id, claude)
            try:                      # arms so far in THIS SESSION: survives the marker's deletion
                if os.path.exists(lg):
                    with open(lg, encoding="utf-8") as f:
                        n_arms = json.load(f)["arms"]
                    if not _num(n_arms) or isinstance(n_arms, float) or not 0 <= n_arms <= MAX_ARMS:
                        raise ValueError("ledger out of range")
                else:
                    n_arms = 0
            except Exception:
                _log(claude, "fail_open", reason="ledger_unreadable", session_id=session_id)
                return None
            if n_arms + 1 > MAX_ARMS:
                _log(claude, "fail_open", reason="max_arms", session_id=session_id)
                _release(mp)
                return None
            old = None
            if os.path.exists(mp):
                try:
                    with open(mp, encoding="utf-8") as f:
                        old = _validate(json.load(f))
                    if old.get("session_id") != session_id or now - old["created_at"] > TTL_S:
                        old = None
                except Exception:
                    old = None
            if old is None:           # no live marker: a new gate episode with a fresh deadline
                data = {"version": VERSION, "session_id": session_id, "created_at": now, "denials": 0,
                        "arms": n_arms + 1, "entries": new}
            else:                     # live marker: merge, keeping coverage, the ORIGINAL deadline and denials
                have = {norm(e["path"]): e for e in old["entries"]}
                entries = [have.get(norm(e["path"]), e) for e in new]
                entries += [e for k, e in have.items() if k not in seen]
                data = dict(old, entries=entries, arms=n_arms + 1)
            _write(lg, {"arms": n_arms + 1})
            _write(mp, data)
        finally:
            _unlock(h)
    except Exception as exc:
        _log(claude, "fail_open", reason="arm_failed", error=type(exc).__name__)
        return None
    _log(claude, "armed", session_id=session_id, arms=data["arms"], files=[e["path"] for e in data["entries"]])
    return mp


# ------------------------------------------------------------------------------------- gating

def load(payload, claude, now):
    """(marker, None) to gate against, or (None, reason) to fail open. No marker file is not logged."""
    sid = payload.get("session_id")
    if not sid:
        return None, None
    mp = marker_path(sid, claude)
    if not os.path.exists(mp):
        return None, None
    try:
        with open(mp, encoding="utf-8") as f:
            m = _validate(json.load(f))
    except Exception:
        _log(claude, "fail_open", reason="marker_unparseable", session_id=sid)
        _delete_if(mp, claude, lambda cur: cur is None)
        return None, "marker_unparseable"
    if m.get("session_id") != sid:
        _log(claude, "fail_open", reason="wrong_session", session_id=sid, marker_session=str(m.get("session_id"))[:80])
        return None, "wrong_session"
    if _expired(m, now):
        _log(claude, "fail_open", reason="marker_stale", session_id=sid, age_s=int(now - m["created_at"]))
        _delete_if(mp, claude, lambda cur: cur is not None and _expired(cur, now))
        return None, "marker_stale"
    m["_path"] = mp
    return m, None


def _expired(m, now):
    return now - m["created_at"] > TTL_S or m["created_at"] > now + 60


def _readable(p):
    try:
        with open(p, "rb") as f:
            f.read(1)
        return True
    except OSError:
        return False


def _done(e):
    if e.get("lines") is None:
        return False
    return bool(e["covered"]) if e.get("any") else covers(e["covered"], e["lines"])


def pending(m):
    """Entries still unread whose file still exists (a vanished file cannot be read: dropped)."""
    return [e for e in m["entries"] if os.path.isfile(e["path"]) and not _done(e)]


def covers(ranges, n):
    if n <= 0:
        return True
    need = 1
    for a, b in sorted((int(a), int(b)) for a, b in ranges):
        if a > need:
            return False
        need = max(need, b + 1)
        if need > n:
            return True
    return need > n


def _deny(reason):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}))


def _count_denial(m, claude, sid):
    """Bump the denial count (locked). Returns True when the cap is exceeded or the write failed: the caller
    then ALLOWS (fail open)."""
    res = {}

    def fn(cur):
        cur["denials"] += 1
        res["n"] = cur["denials"]
        if cur["denials"] > MAX_DENIALS:
            return "delete"
        return "write"
    v = mutate(m["_path"], fn, claude)
    if v is None:
        return True
    if v == "delete":
        _log(claude, "fail_open", reason="max_denials", session_id=sid)
        return True
    return False


def pre(payload, claude=CLAUDE, now=None):
    now = time.time() if now is None else now
    if is_subagent(payload):
        return
    m, _ = load(payload, claude, now)
    if m is None:
        return
    if not_main_transcript(payload):
        _log(claude, "fail_open", reason="not_main_transcript", session_id=payload.get("session_id"))
        return
    gone = [e["path"] for e in m["entries"] if not os.path.isfile(e["path"])]
    if gone:
        _log(claude, "dropped", session_id=payload.get("session_id"), reason="file_missing", files=gone)
    todo = pending(m)
    if not todo:
        _delete_if(m["_path"], claude, lambda cur: cur is not None and not pending(cur))
        return
    tool = str(payload.get("tool_name") or "")
    ti = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    if tool.lower() in ALLOWED_OTHER:
        return
    if tool == "Read" and norm(ti.get("file_path") or "") in {norm(e["path"]) for e in todo}:
        return
    if _count_denial(m, claude, payload.get("session_id")):
        return
    m2, _ = load(payload, claude, now)       # re-read right before denying: a release in the meantime wins
    todo = pending(m2) if m2 is not None else []   # and the message names what is STILL unread
    if not todo:
        return
    _log(claude, "deny", session_id=payload.get("session_id"), tool=tool[:60])
    lines = "\n".join("  - " + e["path"] + ("  (large: any successful Read of it counts)" if e.get("any") else "")
                      for e in todo)
    _deny("POST-COMPACTION READ GATE: this session was compacted and has not yet re-read the files it was told to "
          "read. Until it does, side-effect tools are blocked; Read these files, each IN FULL (no offset/limit "
          "that truncates; a file over %d lines needs successive reads covering every line):\n%s\n"
          "Do these Reads now; then your tools work again." % (READ_WINDOW, lines))


def _entry_for(m, fp):
    k = norm(fp)
    for e in m["entries"]:
        if norm(e["path"]) == k:
            return e
    return None


def post(payload, claude=CLAUDE, now=None, failed=False):
    now = time.time() if now is None else now
    if is_subagent(payload) or payload.get("tool_name") != "Read":
        return
    m, _ = load(payload, claude, now)
    if m is None or not_main_transcript(payload):
        return
    ti = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    fp = ti.get("file_path")
    resp = payload.get("tool_response")
    if isinstance(resp, dict) and (resp.get("is_error") or resp.get("error")):
        failed = True
    if not fp or _entry_for(m, fp) is None:
        return
    try:
        off = max(1, int(ti.get("offset") or 1))
        lim = max(1, int(ti.get("limit") or READ_WINDOW))
    except (TypeError, ValueError, OverflowError):
        if not failed:
            return
        off, lim = 1, READ_WINDOW      # a failed Read still counts toward the cap, whatever its arguments
    sid = payload.get("session_id")

    def fn(cur):
        e = _entry_for(cur, fp)
        if e is None:
            return "keep"
        if failed:
            cur["denials"] += 1
            if cur["denials"] > MAX_DENIALS:
                _log(claude, "fail_open", reason="max_denials", session_id=sid)
                return "delete"
            if not os.path.isfile(e["path"]) or not _readable(e["path"]):
                cur["entries"].remove(e)
                _log(claude, "dropped", session_id=sid, reason="read_failed_unreadable", file=e["path"])
        else:
            e["lines"] = count_lines(e["path"])
            e["covered"].append([off, off + lim - 1])
        if not pending(cur):
            _log(claude, "cleared", session_id=sid)
            return "delete"
        return "write"
    mutate(m["_path"], fn, claude)


def _any_marker():
    """True when ANY session's armed marker file is in the state directory (one directory listing). Markers exist
    only after a compaction, so the common call finds none and does no JSON work at all; when one exists the
    payload is parsed in full and the gate decided on the parsed session_id, never on a scan of the raw text."""
    try:
        with os.scandir(os.path.join(CLAUDE, "state")) as it:
            for e in it:
                if e.name.startswith("readgate-") and e.name.endswith(".json"):
                    return True
    except OSError:
        pass
    return False


SWEEP_MAX = 3                  # markers removed per call, at most
SWEEP_EXAMINE = 10             # markers read per call, at most; with SWEEP_MAX this is what bounds the sweep's time
ORPHAN_CORRUPT_S = 24 * 3600   # an unparseable marker this old (by file time) may be swept: it never gates anyway


def _sweep_expired(claude, now):
    """Remove markers left behind by sessions that ended while armed. Runs only AFTER the gate decision has been
    emitted (which orders the work; it does not protect the decision from a timeout: the caps below bound the
    time). Walks the markers oldest first (by file time), reads at most SWEEP_EXAMINE of them and removes at
    most SWEEP_MAX. Only a removal uses up a removal slot: a marker that is kept (live, future, young corrupt,
    or re-armed) costs one read and the walk moves on. A marker whose lock file is in the same directory
    listing is skipped without being read, so held or stale locks cost nothing and can never use up the read
    budget (a stale lock would otherwise starve the sweep for good, as the sweep never breaks one).
    A parseable marker is removed only when its OWN recorded expiry (created_at + TTL_S, read from inside the
    file) has passed, re-checked at the current time under the marker's lock, tried once: a held lock means
    skip, and a one-try lock never breaks another's lock. An unparseable marker is removed only when its file
    is also older than ORPHAN_CORRUPT_S (it never gates, so this cannot reopen a gate). A live marker, or one
    with a future created_at, is never touched."""
    try:
        files, locked = [], set()
        with os.scandir(os.path.join(claude, "state")) as it:
            for e in it:
                if not e.name.startswith("readgate-"):
                    continue
                if e.name.endswith(".json"):
                    files.append((e.stat().st_mtime, e.name))
                elif e.name.endswith(".json.lock"):
                    locked.add(e.name[:-len(".lock")])
    except OSError:
        return
    removed = examined = 0
    for _, n in sorted(files):
        if removed >= SWEEP_MAX or examined >= SWEEP_EXAMINE:
            break
        if n in locked:            # held or stale: skip unread, using up neither budget
            continue
        examined += 1
        mp = os.path.join(claude, "state", n)
        try:
            try:
                with open(mp, encoding="utf-8") as f:
                    m = _validate(json.load(f))
            except FileNotFoundError:
                continue
            except Exception:
                if time.time() - os.path.getmtime(mp) > ORPHAN_CORRUPT_S and _delete_if(
                        mp, claude, lambda cur: cur is None and time.time() - os.path.getmtime(mp) > ORPHAN_CORRUPT_S,
                        wait=False):
                    _log(claude, "swept", marker=n, why="unparseable and old")
                    removed += 1
                continue
            if now - m["created_at"] <= TTL_S:
                continue
            if _delete_if(mp, claude, lambda cur: cur is not None and time.time() - cur["created_at"] > TTL_S,
                          wait=False):
                _log(claude, "swept", marker=n)
                removed += 1
        except Exception:
            continue


def _sweep_ledgers(claude, now):
    """Remove arm ledgers of sessions long gone: untouched for LEDGER_KEEP_S and with no marker of their own in
    the directory (a live marker's ledger is never touched, whatever its age). At most LEDGER_SWEEP_MAX per call.
    Without this every compacted session leaves one file behind for good."""
    try:
        names = set()
        old = []
        with os.scandir(os.path.join(claude, "state")) as it:
            for e in it:
                names.add(e.name)
                if e.name.startswith("armledger-") and e.name.endswith(".json"):
                    try:
                        if now - e.stat().st_mtime > LEDGER_KEEP_S:
                            old.append(e.name)
                    except OSError:
                        continue
    except OSError:
        return
    removed = 0
    for n in sorted(old):
        if removed >= LEDGER_SWEEP_MAX:
            break
        if "readgate-" + n[len("armledger-"):] in names:
            continue
        try:
            os.remove(os.path.join(claude, "state", n))
            removed += 1
        except OSError:
            continue


def main(argv):
    global json
    try:
        raw = sys.stdin.read()
        if len(argv) < 2 or not _any_marker():
            return 0                       # no marker anywhere (the common case): no JSON work at all
        import json
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            return 0
        try:
            if argv[1] == "pre":
                pre(payload)
            elif argv[1] == "post":
                post(payload)
            elif argv[1] == "fail":
                post(payload, failed=True)
        finally:
            try:
                sys.stdout.flush()         # the decision is out before any housekeeping starts
            except Exception:
                pass
        _sweep_expired(CLAUDE, time.time())
        _sweep_ledgers(CLAUDE, time.time())
    except Exception as exc:
        _log(CLAUDE, "fail_open", reason="internal_error", error=type(exc).__name__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
