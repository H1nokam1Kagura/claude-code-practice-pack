# -*- coding: utf-8 -*-
"""Controls for ../readgate.py (post-compaction read gate) and its arming from ../postcompact_reanchor.py.

Each hook runs as Claude Code runs it (payload on stdin). All state lives in a temp CLAUDE_CONFIG_DIR.
The mutant proof (each guard has a mutant that its targeted test must catch) is in test_readgate_mutants.py,
a separate file because it is slow.

Run:  python tests/test_readgate.py     (exit 0 = all pass)
Pure stdlib; no dependencies.
"""
import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HOOKS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATE = os.path.join(HOOKS, "readgate.py")
POST = os.path.join(HOOKS, "postcompact_reanchor.py")
SNIPPET = os.path.join(HOOKS, "examples", "settings-hook-snippet.json")
SID = "sess-1"


def run(script, args, payload, claude):
    e = dict(os.environ, CLAUDE_CONFIG_DIR=claude, CLAUDE_COMPACTION_LOG=os.path.join(claude, "logs", "c.jsonl"))
    return subprocess.run([sys.executable, "-I", "-S", script] + args, input=json.dumps(payload),
                          capture_output=True, text=True, encoding="utf-8", env=e, timeout=60)


class Base(unittest.TestCase):
    gate = GATE   # the mutant tests swap this

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.claude = os.path.join(self.tmp, "claude")
        os.makedirs(os.path.join(self.claude, "state"))
        self.f1 = self.file("a.md", 10)
        self.f2 = self.file("b.md", 3)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def file(self, name, n):
        p = os.path.join(self.tmp, name)
        with open(p, "w", newline="\n") as f:
            f.write("".join("line %d\n" % i for i in range(1, n + 1)))
        return p

    def marker(self):
        return os.path.join(self.claude, "state", "readgate-%s.json" % re.sub(r"[^A-Za-z0-9._-]", "_", SID))

    def arm(self, paths=None, created=None, sid=SID, any_=False, denials=0, arms=1):
        m = {"version": 2, "session_id": sid, "created_at": time.time() if created is None else created,
             "denials": denials, "arms": arms,
             "entries": [{"path": p, "any": any_, "lines": None, "covered": []} for p in (paths or [self.f1, self.f2])]}
        with open(self.marker(), "w") as f:
            json.dump(m, f)

    def mod(self):
        spec = importlib.util.spec_from_file_location("rg_%d" % abs(hash(self.gate)), self.gate)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def call(self, hook, tool, inp=None, mod=None, **extra):
        p = {"session_id": SID, "tool_name": tool, "tool_input": inp or {}, "hook_event_name": hook}
        p.update(extra)
        # In-process (fast): the same functions main() calls. Subprocess behaviour is covered by the
        # contract, garbage-stdin, other-session, concurrency and arming tests below.
        mod = mod or self.mod()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            if hook == "PreToolUse":
                mod.pre(p, self.claude)
            else:
                mod.post(p, self.claude, failed=(hook == "PostToolUseFailure"))
        return buf.getvalue()

    def marker_data(self):
        return json.load(open(self.marker())) if os.path.exists(self.marker()) else None

    def pre(self, tool, inp=None, **extra):
        out = self.call("PreToolUse", tool, inp, **extra)
        return json.loads(out)["hookSpecificOutput"] if out.strip() else None

    def read(self, path, **kw):   # a successful Read: pre then post
        inp = dict(file_path=path, **kw)
        d = self.pre("Read", inp)
        if d is None:
            self.call("PostToolUse", "Read", inp, tool_response={"type": "text"})
        return d

    def log(self):
        p = os.path.join(self.claude, "logs", "readgate.log")
        return open(p).read() if os.path.exists(p) else ""

    def denied(self):
        d = self.pre("Bash", {"command": "x"})
        return bool(d and d["permissionDecision"] == "deny")


class Gate(Base):
    def test_denies_bash_while_entry_unread_and_names_files(self):
        self.arm()
        d = self.pre("Bash", {"command": "echo hi"})
        self.assertEqual(d["permissionDecision"], "deny")
        self.assertIn(self.f1, d["permissionDecisionReason"])
        self.assertIn(self.f2, d["permissionDecisionReason"])

    def test_denies_every_other_tool(self):
        self.arm()
        for t in ("Write", "Edit", "Glob", "Grep", "PowerShell", "Agent", "mcp__x__y"):
            self.assertEqual(self.pre(t, {"file_path": self.f1})["permissionDecision"], "deny", t)

    def test_allows_read_of_listed_file_and_toolsearch(self):
        self.arm()
        self.assertIsNone(self.pre("Read", {"file_path": self.f1}))
        self.assertIsNone(self.pre("ToolSearch", {"query": "select:Read"}))

    def test_denies_read_of_unlisted_file(self):
        self.arm()
        self.assertEqual(self.pre("Read", {"file_path": self.file("c.md", 2)})["permissionDecision"], "deny")

    def credited(self, listed, form):
        """True when a successful Read of `form` (post event) credits coverage to the listed file."""
        self.arm([listed, self.f2])
        self.assertIsNone(self.pre("Read", {"file_path": form}))
        self.call("PostToolUse", "Read", {"file_path": form}, tool_response={"type": "text"})
        return self.marker_data()["entries"][0]["covered"] == [[1, 2000]]

    def test_path_forms_match_slashes(self):
        self.assertTrue(self.credited(self.f1, self.f1.replace("\\", "/")))

    @unittest.skipUnless(sys.platform == "win32", "case folding and drive forms are Windows-only")
    def test_path_forms_match_windows_case(self):
        self.assertTrue(self.credited(self.f1, self.f1.upper()))
        self.assertTrue(self.credited(self.f1, self.f1.lower()))

    @unittest.skipUnless(sys.platform == "win32", "git-bash /c/ drive form is Windows-only")
    def test_path_forms_match_git_bash_drive(self):
        d = self.f1
        form = "/" + d[0].lower() + "/" + d[3:].replace("\\", "/")
        self.assertTrue(self.credited(self.f1, form))

    @unittest.skipUnless(sys.platform == "win32", "8.3 short names are Windows-only")
    def test_path_forms_match_windows_short_name(self):
        import ctypes
        long_dir = os.path.join(self.tmp, "A Long Directory Name")
        os.makedirs(long_dir)
        p = os.path.join(long_dir, "long file name.md")
        open(p, "w").write("x\n")
        buf = ctypes.create_unicode_buffer(32768)
        if not ctypes.windll.kernel32.GetShortPathNameW(p, buf, 32768) or buf.value.lower() == p.lower():
            self.skipTest("8.3 names disabled on this volume")      # a genuinely unavailable capability
        self.assertTrue(self.credited(p, buf.value))

    def test_path_forms_match_symlink_realpath(self):
        link = os.path.join(self.tmp, "link.md")
        try:
            os.symlink(self.f1, link)
        except (OSError, NotImplementedError, AttributeError):
            self.skipTest("symlinks not permitted here")
        self.arm([self.f1, self.f2])
        self.assertIsNone(self.pre("Read", {"file_path": link}))
        self.read(link)
        self.assertEqual(self.marker_data()["entries"][0]["covered"], [[1, 2000]])

    def test_truncated_read_does_not_clear(self):
        self.arm([self.f1])
        self.read(self.f1, limit=5)            # 1..5
        self.assertTrue(self.denied())
        self.read(self.f1, offset=7)           # 7..2006 leaves 6 unread
        self.assertTrue(self.denied())
        self.read(self.f1, offset=6, limit=1)
        self.assertFalse(self.denied())

    def test_ranges_across_calls_clear(self):
        self.arm([self.f1])
        self.read(self.f1, limit=5)
        self.read(self.f1, offset=4, limit=7)  # 4..10
        self.assertFalse(self.denied())

    def test_full_read_clears_and_removes_marker(self):
        self.arm()
        self.read(self.f1)
        self.assertTrue(self.denied())         # f2 left
        self.read(self.f2)
        self.assertFalse(self.denied())
        self.assertFalse(os.path.exists(self.marker()))

    def test_big_file_needs_all_lines(self):
        big = self.file("big.md", 4500)
        self.arm([big])
        self.read(big)                          # 1..2000
        self.assertTrue(self.denied())
        self.read(big, offset=2001)             # 2001..4000
        self.assertTrue(self.denied())
        self.read(big, offset=4001)
        self.assertFalse(self.denied())

    def test_failed_read_does_not_clear(self):
        self.arm([self.f1])
        self.call("PostToolUse", "Read", {"file_path": self.f1}, tool_response={"is_error": True})
        self.assertTrue(self.denied())

    def test_empty_file_cleared_by_any_read(self):
        e = self.file("e.md", 0)
        self.arm([e])
        self.read(e)
        self.assertFalse(self.denied())


class FailOpen(Base):
    def test_stale_marker_fails_open_and_logs(self):
        self.arm(created=time.time() - 601)
        self.assertFalse(self.denied())
        self.assertIn("marker_stale", self.log())

    def test_fresh_marker_just_inside_ttl_gates(self):
        self.arm(created=time.time() - 540)
        self.assertTrue(self.denied())

    def test_corrupt_marker_fails_open_and_logs(self):
        for body in ("{not json", "[]", json.dumps({"entries": "x", "created_at": 1})):
            with open(self.marker(), "w") as f:
                f.write(body)
            self.assertFalse(self.denied(), body)
        self.assertIn("marker_unparseable", self.log())

    def test_wrong_session_fails_open(self):
        self.arm(sid="someone-else")
        self.assertFalse(self.denied())
        self.assertIn("wrong_session", self.log())

    def test_subprocess_contract_deny_json_exit_zero(self):
        self.arm()
        r = run(self.gate, ["pre"], {"session_id": SID, "tool_name": "Bash", "tool_input": {"command": "x"}}, self.claude)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PreToolUse")      # the hooks docs require it in hookSpecificOutput
        self.assertEqual(out["permissionDecision"], "deny")
        reason = out["permissionDecisionReason"]
        self.assertIsInstance(reason, str)
        self.assertIn("READ GATE", reason)
        for f in (self.f1, self.f2):
            self.assertIn(f, reason)

    def test_other_session_payload_not_gated(self):
        self.arm()
        out = run(self.gate, ["pre"], {"session_id": "other", "tool_name": "Bash", "tool_input": {}}, self.claude)
        self.assertEqual((out.returncode, out.stdout), (0, ""), out.stderr)

    def test_subagent_never_gated(self):
        self.arm()
        self.assertIsNone(self.pre("Bash", {"command": "x"}, agent_id="agent-9"))
        self.assertIsNone(self.pre("Bash", {"command": "x"}, transcript_path="C:/p/subagents/agent-abc.jsonl"))
        self.assertTrue(os.path.exists(self.marker()))

    def test_vanished_file_is_dropped(self):
        self.arm()
        os.remove(self.f1)
        self.read(self.f2)
        self.assertFalse(self.denied())

    def test_max_denials_fails_open(self):
        self.arm()
        for _ in range(40):
            self.assertTrue(self.denied())
        self.assertFalse(self.denied())
        self.assertIn("max_denials", self.log())

    def test_garbage_stdin_allows(self):
        r = subprocess.run([sys.executable, "-I", "-S", self.gate, "pre"], input="}{", capture_output=True, text=True,
                           env=dict(os.environ, CLAUDE_CONFIG_DIR=self.claude), timeout=60)
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_no_marker_is_free(self):
        self.assertFalse(self.denied())


class Arming(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.claude = os.path.join(self.tmp, "claude")
        self.sk = os.path.join(self.claude, "skills", "release-notes", "SKILL.md")
        os.makedirs(os.path.dirname(self.sk))
        open(self.sk, "w").write("x\n")
        self.log = os.path.join(self.claude, "logs", "c.jsonl")
        os.makedirs(os.path.dirname(self.log))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_record(self, skills):
        rec = {"ts": "2026-12-04T00:00:00+00:00", "session_id": SID, "trigger": "auto", "skills": skills}
        open(self.log, "w").write(json.dumps(rec) + "\n")

    def test_reanchor_arms_marker_with_skill_files(self):
        self.write_record([{"name": "release-notes", "path": self.sk}])
        r = run(POST, [], {"session_id": SID, "source": "compact", "hook_event_name": "SessionStart"}, self.claude)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("additionalContext", r.stdout)
        mk = [f for f in os.listdir(os.path.join(self.claude, "state")) if f.startswith("readgate-")]
        self.assertEqual(len(mk), 1)
        m = json.load(open(os.path.join(self.claude, "state", mk[0])))
        self.assertEqual(m["session_id"], SID)
        self.assertEqual([os.path.normcase(e["path"]) for e in m["entries"]], [os.path.normcase(self.sk)])
        self.assertAlmostEqual(m["created_at"], time.time(), delta=60)

    def test_unresolved_names_are_listed_but_not_gated(self):
        self.write_record([{"name": "release-notes", "path": self.sk}, {"name": "nowhere-on-disk", "path": None}])
        r = run(POST, [], {"session_id": SID, "source": "compact"}, self.claude)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertIn("nowhere-on-disk", r.stdout)                 # still named in the re-anchor text
        m = json.load(open(os.path.join(self.claude, "state", "readgate-%s.json" % SID)))
        self.assertEqual([os.path.basename(e["path"]) for e in m["entries"]], ["SKILL.md"])

    def test_nothing_resolvable_arms_nothing(self):
        self.write_record([{"name": "nowhere-on-disk", "path": None}])
        r = run(POST, [], {"session_id": SID, "source": "compact"}, self.claude)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        st = os.path.join(self.claude, "state")
        self.assertFalse(os.path.isdir(st) and [f for f in os.listdir(st) if f.startswith("readgate-")])


class Traps(Base):
    """The ways a gate can trap a session: each ends in an allow."""

    def test_listed_file_missing_is_dropped_and_logged(self):
        self.arm()
        os.remove(self.f1)
        os.remove(self.f2)
        self.assertFalse(self.denied())
        self.assertIn("file_missing", self.log())
        self.assertFalse(os.path.exists(self.marker()))

    def test_too_large_file_is_satisfied_by_any_read(self):
        big = self.file("big.md", 3000)
        m = self.mod()
        m.arm(SID, [big], self.claude)
        self.assertTrue(self.marker_data()["entries"][0]["any"])
        self.assertTrue(self.denied())
        self.read(big, limit=5)
        self.assertFalse(self.denied())

    def test_big_bytes_file_is_any(self):
        fat = os.path.join(self.tmp, "fat.md")
        open(fat, "w").write(("x" * 1000 + "\n") * 300)           # 300 KB, 300 lines
        self.mod().arm(SID, [fat], self.claude)
        self.assertTrue(self.marker_data()["entries"][0]["any"])

    def test_small_file_is_not_any(self):
        self.mod().arm(SID, [self.f1], self.claude)
        self.assertFalse(self.marker_data()["entries"][0]["any"])

    def test_failed_read_counts_toward_cap_and_does_not_clear(self):
        self.arm([self.f1])
        self.call("PostToolUseFailure", "Read", {"file_path": self.f1}, tool_response=None)
        self.assertEqual(self.marker_data()["denials"], 1)
        self.assertTrue(self.denied())
        for _ in range(40):
            self.call("PostToolUseFailure", "Read", {"file_path": self.f1})
        self.assertFalse(self.denied())
        self.assertIn("max_denials", self.log())

    def test_failed_read_of_missing_file_drops_entry(self):
        self.arm()
        os.remove(self.f1)
        self.call("PostToolUseFailure", "Read", {"file_path": self.f1})
        self.assertEqual([os.path.basename(e["path"]) for e in self.marker_data()["entries"]], ["b.md"])

    def test_marker_write_failure_fails_open(self):
        self.arm()
        m = self.mod()

        def boom(*a, **k):
            raise OSError("disk full")
        m._write = boom
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.pre({"session_id": SID, "tool_name": "Bash", "tool_input": {}}, self.claude)
        self.assertEqual(buf.getvalue(), "")
        self.assertIn("marker_write_failed", self.log())

    def test_lock_failure_fails_open(self):
        self.arm()
        lock = self.marker() + ".lock"
        open(lock, "w").close()                                  # a fresh lock that never frees
        m = self.mod()
        m.LOCK_TRIES = 2
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.pre({"session_id": SID, "tool_name": "Bash", "tool_input": {}}, self.claude)
        self.assertEqual(buf.getvalue(), "")
        self.assertIn("lock_failed", self.log())

    def test_stale_lock_is_broken(self):
        self.arm([self.f1])
        lock = self.marker() + ".lock"
        open(lock, "w").close()
        old = time.time() - 60
        os.utime(lock, (old, old))
        self.read(self.f1)
        self.assertFalse(self.denied())

    def test_non_main_transcript_fails_open(self):
        self.arm()
        self.assertIsNone(self.pre("Bash", {"command": "x"}, transcript_path="C:/p/projects/other-sid.jsonl"))
        d = self.pre("Bash", {"command": "x"}, transcript_path="C:/p/projects/%s.jsonl" % SID)
        self.assertEqual(d["permissionDecision"], "deny")         # the main session's own transcript: gated

    def test_rearm_keeps_coverage_deadline_and_denials(self):
        m = self.mod()
        big = self.file("big2.md", 30)
        m.arm(SID, [self.f1, big], self.claude, now=time.time() - 300)
        self.read(self.f1, limit=4)                              # f1 partly covered
        self.assertTrue(self.denied())
        before = self.marker_data()
        m.arm(SID, [self.f1, self.f2], self.claude)              # a second compaction
        after = self.marker_data()
        self.assertEqual(after["created_at"], before["created_at"])
        self.assertEqual(after["denials"], before["denials"])
        self.assertEqual(after["arms"], 2)
        f1 = [e for e in after["entries"] if e["path"] == self.f1][0]
        self.assertEqual(f1["covered"], [[1, 4]])
        self.assertEqual(len(after["entries"]), 3)               # f1, f2 and the still-listed big2

    def test_arm_cap_fails_open_with_log(self):
        m = self.mod()
        for _ in range(3):
            self.assertIsNotNone(m.arm(SID, [self.f1], self.claude))
        self.assertTrue(self.denied())
        self.assertIsNone(m.arm(SID, [self.f1], self.claude))    # 4th
        self.assertFalse(self.denied())
        self.assertIn("max_arms", self.log())

    def test_arm_cap_is_per_session_across_marker_deletion(self):
        """A1: clear the gate (marker deleted) between arms; the 4th and 5th arm are still refused."""
        m = self.mod()
        for i in range(3):
            self.assertIsNotNone(m.arm(SID, [self.f1], self.claude), i)
            self.read(self.f1)                                   # full read: marker deleted
            self.assertFalse(os.path.exists(self.marker()), i)
        self.assertIsNone(m.arm(SID, [self.f1], self.claude))
        self.assertIsNone(m.arm(SID, [self.f1], self.claude))
        self.assertFalse(os.path.exists(self.marker()))
        self.assertFalse(self.denied())
        self.assertIn("max_arms", self.log())

    def test_arm_cap_survives_expiry_and_is_per_session(self):
        m = self.mod()
        m.arm(SID, [self.f1], self.claude, now=time.time() - 3600)
        m.arm(SID, [self.f1], self.claude)                       # expired marker: fresh episode, counted
        d = self.marker_data()
        self.assertEqual(d["arms"], 2)
        self.assertAlmostEqual(d["created_at"], time.time(), delta=60)
        m.arm(SID, [self.f1], self.claude)
        self.assertIsNone(m.arm(SID, [self.f1], self.claude))    # 4th, whatever the age
        self.assertIsNotNone(m.arm("another-session", [self.f1], self.claude))   # separate counter

    def test_corrupt_ledger_refuses_arming(self):
        m = self.mod()
        open(m.ledger_path(SID, self.claude), "w").write("{bad")
        self.assertIsNone(m.arm(SID, [self.f1], self.claude))
        self.assertIn("ledger_unreadable", self.log())

    def test_stale_lock_takeover_needs_the_takeover_file(self):
        """A2: another contender holds the takeover file, so this one must not unlink the stale lock."""
        self.arm()
        lock = self.marker() + ".lock"
        open(lock, "w").write("someone")
        old = time.time() - 60
        os.utime(lock, (old, old))
        open(lock + ".takeover", "w").close()                    # fresh: a live taker
        m = self.mod()
        m.LOCK_TRIES = 3
        self.assertIsNone(m._lock(self.marker()))
        self.assertTrue(os.path.exists(lock))

    def test_stale_lock_takeover_rechecks_age(self):
        """A2: a lock that is fresh when the takeover holder looks is not removed, even if it was seen stale."""
        self.arm()
        lock = self.marker() + ".lock"
        open(lock, "w").write("fresh-holder")
        m = self.mod()
        m._break_stale(lock)                                     # caller thought it stale; it is not
        self.assertTrue(os.path.exists(lock))
        old = time.time() - 60
        os.utime(lock, (old, old))
        m._break_stale(lock)
        self.assertFalse(os.path.exists(lock))
        self.assertFalse(os.path.exists(lock + ".takeover"))

    def test_unlock_does_not_remove_a_lock_it_does_not_own(self):
        self.arm()
        m = self.mod()
        h = m._lock(self.marker())
        open(h[0], "w").write("a-new-owner")                     # our lock was taken over
        m._unlock(h)
        self.assertTrue(os.path.exists(h[0]))
        self.assertEqual(open(h[0]).read(), "a-new-owner")

    def test_stale_marker_not_deleted_without_the_lock(self):
        """A3: expiry deletion happens under the lock; with the lock held elsewhere the marker stays."""
        self.arm(created=time.time() - 601)
        open(self.marker() + ".lock", "w").write("holder")
        m = self.mod()
        m.LOCK_TRIES = 2
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.pre({"session_id": SID, "tool_name": "Bash", "tool_input": {}}, self.claude)
        self.assertEqual(buf.getvalue(), "")
        self.assertTrue(os.path.exists(self.marker()))

    def test_corrupt_marker_not_deleted_without_the_lock(self):
        open(self.marker(), "w").write("{bad")
        open(self.marker() + ".lock", "w").write("holder")
        m = self.mod()
        m.LOCK_TRIES = 2
        m.pre({"session_id": SID, "tool_name": "Bash", "tool_input": {}}, self.claude)
        self.assertTrue(os.path.exists(self.marker()))

    def test_nothing_pending_delete_not_done_without_the_lock(self):
        self.arm()
        os.remove(self.f1)
        os.remove(self.f2)
        open(self.marker() + ".lock", "w").write("holder")
        m = self.mod()
        m.LOCK_TRIES = 2
        m.pre({"session_id": SID, "tool_name": "Bash", "tool_input": {}}, self.claude)
        self.assertTrue(os.path.exists(self.marker()))

    def test_delete_rechecks_under_the_lock(self):
        """A3: a marker re-armed (now live, files pending) between the snapshot and the delete survives."""
        self.arm(created=time.time() - 601)
        m = self.mod()
        self.arm()                                               # a concurrent arm wrote a fresh marker
        self.assertFalse(m._delete_if(self.marker(), self.claude, lambda cur: cur is not None and m._expired(cur, time.time())))
        self.assertTrue(os.path.exists(self.marker()))

    def test_fail_subprocess_counts_denial_keeps_coverage_and_opens_at_cap(self):
        """B2: the executable `fail` entry point, end to end."""
        self.arm([self.f1, self.f2], denials=38)
        p = {"session_id": SID, "tool_name": "Read", "tool_input": {"file_path": self.f1},
             "hook_event_name": "PostToolUseFailure"}
        r = run(self.gate, ["fail"], p, self.claude)
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        d = self.marker_data()
        self.assertEqual(d["denials"], 39)
        self.assertEqual([e["covered"] for e in d["entries"]], [[], []])
        self.assertTrue(self.denied())                           # 40th denial, still gated
        r = run(self.gate, ["fail"], p, self.claude)             # 41 > 40: fail open, marker gone
        self.assertEqual(r.returncode, 0)
        self.assertFalse(os.path.exists(self.marker()))
        self.assertIn("max_denials", self.log())

    def test_failed_read_with_bad_offset_still_counts(self):
        self.arm([self.f1])
        self.call("PostToolUseFailure", "Read", {"file_path": self.f1, "offset": "abc"})
        self.assertEqual(self.marker_data()["denials"], 1)

    def test_unreadable_existing_file_is_dropped(self):
        """B5: the file exists but cannot be opened: dropped, the other entry stays."""
        self.arm()
        m = self.mod()
        m._readable = lambda p: os.path.normcase(p) != os.path.normcase(self.f1)
        self.call("PostToolUseFailure", "Read", {"file_path": self.f1}, mod=m)
        self.assertTrue(os.path.exists(self.f1))
        self.assertEqual([os.path.basename(e["path"]) for e in self.marker_data()["entries"]], ["b.md"])

    def test_readable_existing_file_is_kept_on_failed_read(self):
        self.arm()
        self.call("PostToolUseFailure", "Read", {"file_path": self.f1})
        self.assertEqual(len(self.marker_data()["entries"]), 2)

    def test_concurrent_clears_lose_no_coverage(self):
        import threading
        big = self.file("conc.md", 8)
        self.arm([big, self.f2])
        m = self.mod()
        real = m.count_lines

        def slow(p):                                              # widen the read-modify-write window
            time.sleep(0.05)
            return real(p)
        m.count_lines = slow
        bar = threading.Barrier(8)

        def worker(i):
            bar.wait()
            m.post({"session_id": SID, "tool_name": "Read",
                    "tool_input": {"file_path": big, "offset": i + 1, "limit": 1}}, self.claude)
        ts = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        e = [x for x in self.marker_data()["entries"] if x["path"] == big][0]
        self.assertEqual(len(e["covered"]), 8)                    # none lost

    def test_post_waits_for_contended_stale_takeover(self):
        """A delayed takeover holder must not consume the whole retry budget without backoff."""
        from types import SimpleNamespace
        big = self.file("takeover.md", 6)
        self.arm([big, self.f2])
        data = self.marker_data()
        data["entries"][0].update(lines=6, covered=[[i, i] for i in range(1, 6)])
        with open(self.marker(), "w") as f:
            json.dump(data, f)
        lock = self.marker() + ".lock"
        takeover = lock + ".takeover"
        with open(lock, "w") as f:
            f.write("dead-holder")
        with open(takeover, "w") as f:
            f.write("another contender")
        now = time.time()
        os.utime(lock, (now - 60, now - 60))
        os.utime(takeover, (now, now))
        elapsed = [0.0]

        def backoff(seconds):
            elapsed[0] += seconds
            # Deterministic scheduling: the other contender releases after 40ms.
            # The real lock/takeover operations and marker update still run.
            if elapsed[0] >= 0.04 and os.path.exists(takeover):
                os.remove(takeover)

        m = self.mod()
        m.time = SimpleNamespace(time=lambda: now + elapsed[0], sleep=backoff, strftime=time.strftime)
        self.call("PostToolUse", "Read", {"file_path": big, "offset": 6, "limit": 1}, mod=m)
        self.assertEqual(self.marker_data()["entries"][0]["covered"], [[i, i] for i in range(1, 7)])
        self.assertGreaterEqual(elapsed[0], 0.04)
        self.assertNotIn("lock_failed", self.log())
        self.assertFalse(os.path.exists(lock))
        self.assertFalse(os.path.exists(takeover))

    def test_concurrent_processes_post(self):
        """Six processes released together (rendezvous on a start time), each held inside the read-modify-write
        for 50 ms, contending for a pre-existing STALE lock (so the takeover path runs too). Another entry stays
        unread so the marker survives: the exact coverage is then asserted, not just 'cleared'."""
        big = self.file("procs.md", 6)
        self.arm([big, self.f2])
        lock = self.marker() + ".lock"
        open(lock, "w").write("dead-holder")
        old = time.time() - 60
        os.utime(lock, (old, old))
        worker = os.path.join(self.tmp, "worker.py")
        open(worker, "w").write(
            "import importlib.util, sys, time\n"
            "gate, claude, big, i, t0 = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), float(sys.argv[5])\n"
            "spec = importlib.util.spec_from_file_location('g', gate)\n"
            "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
            "real = m.count_lines\n"
            "m.count_lines = lambda p: (time.sleep(0.05), real(p))[1]\n"
            "while time.time() < t0: time.sleep(0.001)\n"
            "m.post({'session_id': %r, 'tool_name': 'Read',\n"
            "        'tool_input': {'file_path': big, 'offset': i + 1, 'limit': 1}}, claude)\n" % SID)
        t0 = time.time() + 1.5
        ps = [subprocess.Popen([sys.executable, "-I", worker, self.gate, self.claude, big, str(i), repr(t0)])
              for i in range(6)]
        self.assertEqual([q.wait(timeout=120) for q in ps], [0] * 6)
        e = [x for x in self.marker_data()["entries"] if x["path"] == big][0]
        self.assertEqual(sorted(tuple(r) for r in e["covered"]), [(i, i) for i in range(1, 7)])
        for bad in ("lock_failed", "marker_write_failed", "internal_error"):
            self.assertNotIn(bad, self.log())


class Round3(Base):
    """Round-3 review items."""

    def full_read_post(self, m, path):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.post({"session_id": SID, "tool_name": "Read", "tool_input": {"file_path": path}}, self.claude)

    def test_undeletable_marker_keeps_the_cleared_state(self):
        """(1) The clearing Read cannot delete the marker: the cleared state is written, coverage is not lost."""
        self.arm([self.f1])
        m = self.mod()
        m._remove = lambda mp: False
        self.full_read_post(m, self.f1)
        d = self.marker_data()
        self.assertIsNotNone(d)                                   # not deleted
        self.assertEqual(d["entries"][0]["covered"], [[1, 2000]])  # but the coverage is on disk
        self.assertFalse(self.denied())

    @unittest.skipUnless(sys.platform == "win32", "an open handle blocks unlink/replace on Windows only")
    def test_marker_held_open_by_another_process_is_still_cleared(self):
        self.arm([self.f1, self.f2])
        self.read(self.f1)                                        # f2 left, so the marker stays
        h = open(self.marker(), "rb")                             # another hook has it open
        try:
            self.read(self.f2)                                    # clears the last entry; delete+replace blocked
            self.assertFalse(self.denied())
            d = json.load(open(self.marker()))
            self.assertTrue(all(e["covered"] for e in d["entries"]), d)
        finally:
            h.close()
        self.assertFalse(self.denied())

    def test_non_finite_values_are_corrupt_and_fail_open(self):
        nan, inf = float("nan"), float("inf")
        good = {"path": self.f1, "any": False, "lines": None, "covered": []}
        cases = {"created_at nan": {"created_at": nan}, "created_at inf": {"created_at": inf},
                 "created_at -inf": {"created_at": -inf}, "denials nan": {"denials": nan},
                 "arms inf": {"arms": inf}, "lines inf": {"entries": [dict(good, lines=inf)]},
                 "range nan": {"entries": [dict(good, covered=[[nan, 1]])]},
                 "range inf": {"entries": [dict(good, covered=[[1, inf]])]},
                 "range shape": {"entries": [dict(good, covered=[[1]])]}}
        for name, bad in cases.items():
            data = {"version": 2, "session_id": SID, "created_at": time.time(), "denials": 0, "arms": 1,
                    "entries": [good]}
            data.update(bad)
            with open(self.marker(), "w") as f:
                json.dump(data, f)                                 # json.dump writes NaN / Infinity
            self.assertFalse(self.denied(), name)
            self.assertFalse(os.path.exists(self.marker()), name)
        self.assertIn("marker_unparseable", self.log())

    def test_non_finite_offset_does_not_crash_or_credit(self):
        self.arm([self.f1, self.f2])
        self.call("PostToolUse", "Read", {"file_path": self.f1, "offset": float("inf")},
                  tool_response={"type": "text"})
        self.assertEqual(self.marker_data()["entries"][0]["covered"], [])
        self.assertNotIn("internal_error", self.log())
        self.call("PostToolUseFailure", "Read", {"file_path": self.f1, "limit": float("inf")})
        self.assertEqual(self.marker_data()["denials"], 1)

    def test_ledger_count_is_range_checked(self):
        m = self.mod()
        lg = m.ledger_path(SID, self.claude)
        for bad in ("-5", str(10 ** 30), "1.5", "true", '"3"', "null", "[]", "NaN"):
            open(lg, "w").write('{"arms": %s}' % bad)
            self.assertIsNone(m.arm(SID, [self.f1], self.claude), bad)
            self.assertIn("ledger_unreadable", self.log())
        open(lg, "w").write('{"arms": 3}')                         # in range, at the cap: a normal refusal
        self.assertIsNone(m.arm(SID, [self.f1], self.claude))
        open(lg, "w").write('{"arms": 0}')
        self.assertIsNotNone(m.arm(SID, [self.f1], self.claude))

    def test_fail_keeps_existing_coverage(self):
        """(5) the `fail` entry point leaves recorded coverage alone."""
        data = {"version": 2, "session_id": SID, "created_at": time.time(), "denials": 0, "arms": 1,
                "entries": [{"path": self.f1, "any": False, "lines": 10, "covered": [[1, 5]]},
                            {"path": self.f2, "any": False, "lines": 3, "covered": [[1, 3]]}]}
        with open(self.marker(), "w") as f:
            json.dump(data, f)
        p = {"session_id": SID, "tool_name": "Read", "tool_input": {"file_path": self.f1},
             "hook_event_name": "PostToolUseFailure"}
        r = run(self.gate, ["fail"], p, self.claude)
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        d = self.marker_data()
        self.assertEqual(d["denials"], 1)
        self.assertEqual([(e["lines"], e["covered"]) for e in d["entries"]], [(10, [[1, 5]]), (3, [[1, 3]])])

    def test_readable_probe(self):
        """(6) _readable itself: True for a readable file, False for a directory or a missing path."""
        m = self.mod()
        self.assertTrue(m._readable(self.f1))
        self.assertFalse(m._readable(self.tmp))
        self.assertFalse(m._readable(os.path.join(self.tmp, "nope.md")))

    def test_failed_read_of_unreadable_existing_file_uses_the_real_probe(self):
        """(6) no patching: the entry's path is an existing file that the probe rejects (a directory swapped in
        after arming, so os.path.isfile is False too; the probe is reached for a file that is a file but
        unopenable). Here the file is exclusively locked on Windows; elsewhere chmod 000 (skipped as root)."""
        victim = self.file("victim.md", 4)
        self.arm([victim, self.f2])
        fh = None
        if sys.platform == "win32":
            import msvcrt
            fh = open(victim, "r+b")
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            if os.geteuid() == 0:
                self.skipTest("root reads anything")
            os.chmod(victim, 0)
        try:
            with self.assertRaises(OSError):       # independent precondition: a direct open() really is refused
                open(victim, "rb").read(1)
            self.call("PostToolUseFailure", "Read", {"file_path": victim})
        finally:
            if fh:
                fh.close()
            else:
                os.chmod(victim, 0o600)
        self.assertEqual([os.path.basename(e["path"]) for e in self.marker_data()["entries"]], ["b.md"])


class Round4(Base):
    """Round-4 review items."""

    def test_refused_arm_releases_an_undeletable_marker(self):
        """A1: the 4th arm is refused while the marker cannot be deleted: it is written back expired, not left gating."""
        m = self.mod()
        for _ in range(3):
            self.assertIsNotNone(m.arm(SID, [self.f1], self.claude))
        m._remove = lambda mp: False
        self.assertIsNone(m.arm(SID, [self.f1], self.claude))
        self.assertTrue(os.path.exists(self.marker()))
        self.assertEqual(self.marker_data()["created_at"], 0)
        self.assertFalse(self.denied())

    @unittest.skipUnless(sys.platform == "win32", "an open handle blocks unlink/replace on Windows only")
    def test_refused_arm_with_marker_held_open(self):
        m = self.mod()
        for _ in range(3):
            m.arm(SID, [self.f1], self.claude)
        h = open(self.marker(), "rb")
        try:
            self.assertIsNone(m.arm(SID, [self.f1], self.claude))
            self.assertFalse(self.denied())
        finally:
            h.close()

    def test_out_of_range_counters_are_corrupt_and_fail_open(self):
        """A2: a negative denial count must not buy extra denials; a count past the cap is not a live state."""
        good = {"path": self.f1, "any": False, "lines": None, "covered": []}
        for k, v in (("denials", -5), ("denials", -1), ("denials", 41), ("denials", 10 ** 6), ("arms", -1),
                     ("arms", 4), ("denials", 1.5), ("denials", True)):
            data = {"version": 2, "session_id": SID, "created_at": time.time(), "denials": 0, "arms": 1,
                    "entries": [good]}
            data[k] = v
            with open(self.marker(), "w") as f:
                json.dump(data, f)
            self.assertFalse(self.denied(), (k, v))
            self.assertFalse(os.path.exists(self.marker()), (k, v))

    def test_in_range_counters_still_gate(self):
        self.arm(denials=40, arms=3)
        self.assertTrue(self.denied() is False)      # 41st denial: over the cap, fail open
        self.arm(denials=0, arms=3)
        self.assertTrue(self.denied())


class Round5(Base):
    """Round-5 review items."""

    def test_nothing_pending_with_undeletable_marker_cannot_revive_when_file_returns(self):
        """A3: the marker can't be deleted (held open); a listed file recreated within the TTL must not re-gate."""
        self.arm()
        os.remove(self.f1)
        os.remove(self.f2)
        m = self.mod()
        m._remove = lambda mp: False
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.pre({"session_id": SID, "tool_name": "Bash", "tool_input": {}}, self.claude)
        self.assertEqual(buf.getvalue(), "")
        self.assertTrue(os.path.exists(self.marker()))
        self.assertEqual(self.marker_data()["created_at"], 0)       # written back expired
        self.file("a.md", 10)                                       # the listed files come back
        self.file("b.md", 3)
        self.assertFalse(self.denied())

    def test_release_between_load_and_deny_wins(self):
        """A4: a call in flight when the gate is released is allowed, not denied once more."""
        self.arm()
        m = self.mod()
        real = m._count_denial

        def release_then_count(mk, claude, sid):
            res = real(mk, claude, sid)                             # counted: pre() is about to deny...
            os.remove(self.marker())                                # ...but the release lands first
            return res
        m._count_denial = release_then_count
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.pre({"session_id": SID, "tool_name": "Bash", "tool_input": {}}, self.claude)
        self.assertEqual(buf.getvalue(), "")

    def test_expired_marker_cannot_rearm_by_activity(self):
        """B2: an expired marker (naturally, or written back expired) stays expired through reads and calls."""
        self.arm(created=time.time() - 601)
        self.assertFalse(self.denied())                             # fails open, deletes it
        self.read(self.f1)                                          # a Read does not resurrect anything
        self.assertFalse(os.path.exists(self.marker()))
        self.assertFalse(self.denied())
        self.arm(created=0)                                         # the undeletable-marker form
        self.read(self.f1)
        self.assertFalse(self.denied())
        self.assertEqual(self.marker_data()["created_at"] if self.marker_data() else 0, 0)

    def test_deny_message_names_what_is_still_unread(self):
        """A2: a file read while pre() was deciding is not listed in the denial."""
        self.arm()
        m = self.mod()
        real = m._count_denial

        def count_then_clear_f1(mk, claude, sid):
            res = real(mk, claude, sid)
            d = self.marker_data()
            d["entries"][0].update(lines=10, covered=[[1, 10]])      # f1 gets read in the meantime
            with open(self.marker(), "w") as f:
                json.dump(d, f)
            return res
        m._count_denial = count_then_clear_f1
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.pre({"session_id": SID, "tool_name": "Bash", "tool_input": {}}, self.claude)
        reason = json.loads(buf.getvalue())["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertNotIn(self.f1, reason)
        self.assertIn(self.f2, reason)


class FlushSpy(io.StringIO):
    """A stdout that remembers whether it was flushed, and WHAT had been written at each flush."""
    flushed = False

    def flush(self):
        self.flushed = True
        self.__dict__.setdefault("flushes", []).append(self.getvalue())
        super().flush()


class Round7(Base):
    """Marker-first contract: no marker anywhere -> no JSON work; a marker -> full parse, gate on the parsed id."""

    def run_main(self, raw, argv=("readgate.py", "pre"), loads=None, patch_mod=None):
        """main() in-process, fresh module, state in the temp config dir. Returns (stdout, loads_calls)."""
        import unittest.mock as um
        old_env = os.environ.get("CLAUDE_CONFIG_DIR")
        os.environ["CLAUDE_CONFIG_DIR"] = self.claude
        calls = []
        real = json.loads

        def counting(*a, **k):
            calls.append(1)
            if loads == "raise":
                raise AssertionError("json.loads was called")
            return real(*a, **k)
        try:
            mod = self.mod()
            if patch_mod:
                patch_mod(mod)
            buf = FlushSpy()
            with um.patch("json.loads", counting), um.patch.object(sys, "stdin", io.StringIO(raw)), \
                    contextlib.redirect_stdout(buf):
                mod.main(list(argv))
        finally:
            if old_env is None:
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
            else:
                os.environ["CLAUDE_CONFIG_DIR"] = old_env
        return buf.getvalue(), len(calls)

    def decision(self, raw):
        out, _ = self.run_main(raw)
        return json.loads(out)["hookSpecificOutput"]["permissionDecision"] if out.strip() else None

    def test_no_marker_means_zero_parse_calls(self):
        for raw in (json.dumps({"session_id": SID, "tool_name": "Bash", "tool_input": {"command": "x"}}), "}{", ""):
            out, calls = self.run_main(raw, loads="raise")
            self.assertEqual((out, calls), ("", 0), raw)
        self.assertNotIn("internal_error", self.log())

    def test_files_that_are_not_markers_do_not_count(self):
        st = os.path.join(self.claude, "state")
        for n in ("armledger-%s.json" % SID, "readgate-%s.json.lock" % SID, "readgate-%s.json.tmp123" % SID,
                  "readgate-%s.json.lock.takeover" % SID, "other.json"):
            open(os.path.join(st, n), "w").write("{}")
        out, calls = self.run_main(json.dumps({"session_id": SID, "tool_name": "Bash"}), loads="raise")
        self.assertEqual((out, calls), ("", 0))

    def test_with_a_marker_every_key_spelling_gates_as_the_full_parse_decides(self):
        self.arm()
        sp = " " * 150
        cases = [
            ("plain", '{"session_id": "%s", "tool_name": "Bash"}' % SID, "deny"),
            ("escaped key", '{"session\\u005fid": "%s", "tool_name": "Bash"}' % SID, "deny"),
            ("escaped key, padded", '{"session\\u005fid"%s:%s"%s", "tool_name": "Bash"}' % (sp, sp, SID), "deny"),
            ("escaped first letter", '{"\\u0073ession_id": "%s", "tool_name": "Bash"}' % SID, "deny"),
            ("whitespace padded", '{"session_id"%s:%s"%s"%s, "tool_name": "Bash"}' % (sp, sp, SID, sp), "deny"),
            ("escaped value", '{"session_id": "%s", "tool_name": "Bash"}' % SID.replace("-", "\\u002d"), "deny"),
            ("duplicate, real last", '{"session_id": "decoy", "tool_name": "Bash", "session_id": "%s"}' % SID, "deny"),
            ("duplicate, decoy last", '{"session_id": "%s", "tool_name": "Bash", "session_id": "decoy"}' % SID, None),
            ("escaped duplicate, real last", '{"session_id": "decoy", "session\\u005fid": "%s", "tool_name": "Bash"}' % SID, "deny"),
            ("nested decoy before", '{"tool_input": {"session_id": "decoy"}, "session_id": "%s", "tool_name": "Bash"}' % SID, "deny"),
            ("nested real, top-level decoy", '{"tool_input": {"session_id": "%s"}, "session_id": "decoy", "tool_name": "Bash"}' % SID, None),
            ("nested only", '{"tool_input": {"session_id": "%s"}, "tool_name": "Bash"}' % SID, None),
            ("null", '{"session_id": null, "tool_name": "Bash"}', None),
            ("number", '{"session_id": 5, "tool_name": "Bash"}', None),
            ("missing", '{"tool_name": "Bash"}', None),
            ("last in 300 KB", json.dumps({"tool_name": "Bash", "tool_input": {"pad": "x" * 300000}, "session_id": SID}), "deny"),
            ("not an object", '["session_id"]', None),
            ("garbage", "}{", None),
        ]
        for name, raw, want in cases:
            self.assertEqual(self.decision(raw), want, name)

    def test_no_marker_path_is_fast_with_a_big_payload(self):
        raw = json.dumps({"tool_name": "Write", "tool_input": {"content": "x" * 5000000}, "session_id": SID})
        t = time.perf_counter()
        out, calls = self.run_main(raw)
        ms = (time.perf_counter() - t) * 1000
        self.assertEqual((out, calls), ("", 0))
        self.assertLess(ms, 100, "%.0f ms" % ms)           # includes loading the module; no parse of 5 MB


class Round8(Round7):
    """Cross-session sweep of orphaned markers (a session that ended while armed)."""

    def other(self, sid, created, entries=None):
        mp = os.path.join(self.claude, "state", "readgate-%s.json" % sid)
        data = {"version": 2, "session_id": sid, "created_at": created, "denials": 0, "arms": 1,
                "entries": [{"path": self.f1, "any": False, "lines": None, "covered": []}]}
        with open(mp, "w") as f:
            json.dump(data, f)
        return mp

    def call_other_session(self, loads=None):
        return self.run_main(json.dumps({"session_id": "this-one", "tool_name": "Bash", "tool_input": {}}), loads=loads)

    def test_expired_orphan_is_removed_and_the_next_call_takes_the_fast_path(self):
        orphan = self.other("dead-session", time.time() - 601)
        out, calls = self.call_other_session()
        self.assertEqual(out, "")                                   # not gated by someone else's marker
        self.assertFalse(os.path.exists(orphan))
        self.assertIn("swept", self.log())
        out, calls = self.call_other_session(loads="raise")         # now: no marker, no parse
        self.assertEqual((out, calls), ("", 0))

    def test_orphan_expiry_is_the_recorded_one_not_the_file_time(self):
        orphan = self.other("dead-session", time.time() - 601)
        fresh = time.time() + 3600                                  # file time far in the future: irrelevant
        os.utime(orphan, (fresh, fresh))
        self.call_other_session()
        self.assertFalse(os.path.exists(orphan))
        live = self.other("live-session", time.time() - 100)
        old = time.time() - 7200                                    # file time far in the past: irrelevant
        os.utime(live, (old, old))
        self.call_other_session()
        self.assertTrue(os.path.exists(live))

    def test_live_unparseable_and_future_markers_of_other_sessions_are_never_removed(self):
        live = self.other("live-session", time.time() - 599)
        future = self.other("future-session", time.time() + 3600)
        bad = os.path.join(self.claude, "state", "readgate-bad-session.json")
        open(bad, "w").write("{not json")
        nan = os.path.join(self.claude, "state", "readgate-nan-session.json")
        open(nan, "w").write('{"entries": [], "created_at": NaN}')
        for _ in range(3):
            self.call_other_session()
        for p in (live, future, bad, nan):
            self.assertTrue(os.path.exists(p), p)

    def test_a_held_lock_means_skip_not_wait(self):
        orphan = self.other("dead-session", time.time() - 601)
        open(orphan + ".lock", "w").write("another process")
        import unittest.mock as um
        sleeps = []
        t = time.perf_counter()
        with um.patch("time.sleep", lambda s: sleeps.append(s)):
            out, _ = self.call_other_session()
        self.assertLess(time.perf_counter() - t, 1.0)
        self.assertEqual(sleeps, [])                                # a single attempt: no waiting at all
        self.assertEqual(out, "")
        self.assertTrue(os.path.exists(orphan))
        os.remove(orphan + ".lock")
        self.call_other_session()
        self.assertFalse(os.path.exists(orphan))                    # next time, free: removed

    def test_the_sweep_does_not_remove_a_marker_re_armed_meanwhile(self):
        """The recheck happens under the lock: a marker that became live is kept."""
        orphan = self.other("dead-session", time.time() - 601)
        m = self.mod()
        self.other("dead-session", time.time())                     # re-armed after the sweep read it
        self.assertFalse(m._delete_if(orphan, self.claude,
                                      lambda cur: cur is not None and time.time() - cur["created_at"] > m.TTL_S,
                                      wait=False))
        self.assertTrue(os.path.exists(orphan))

    # ---- round 10 ----
    def test_sweep_runs_after_the_decision_is_emitted_and_flushed(self):
        """A1: the deny is on stdout, and flushed, before any housekeeping starts."""
        self.arm()
        self.other("dead-session", time.time() - 601)
        seen = {}

        def spy(mod):
            real = mod._sweep_expired

            def sweep(claude, now):
                if "out" not in seen:                              # the FIRST sweep call is what counts
                    seen["out"] = sys.stdout.getvalue()
                    seen["flushed"] = sys.stdout.flushed
                    seen["flushes"] = list(getattr(sys.stdout, "flushes", []))
                return real(claude, now)
            mod._sweep_expired = sweep
        out, _ = self.run_main(json.dumps({"session_id": SID, "tool_name": "Bash", "tool_input": {}}), patch_mod=spy)
        self.assertIn("deny", seen["out"])
        self.assertTrue(seen["flushed"])
        self.assertIn("deny", out)
        self.assertTrue(seen["flushes"])
        self.assertIn("deny", seen["flushes"][-1])                   # the decision bytes themselves were flushed
        self.assertEqual(seen["flushes"][-1], seen["out"])           # and nothing was written after that flush

    def sweep_reads(self, patch=None):
        """Run one other-session call; return the marker paths opened by builtins.open DURING the sweep."""
        import builtins
        import unittest.mock as um
        reads = []

        def spy(mod):
            if patch:
                patch(mod)
            real_sweep = mod._sweep_expired
            real_open = builtins.open

            def counting_open(f, *a, **k):
                if isinstance(f, str) and os.path.basename(f).startswith("readgate-") and f.endswith(".json"):
                    reads.append(f)
                return real_open(f, *a, **k)

            def sweep(claude, now):
                with um.patch("builtins.open", counting_open):
                    return real_sweep(claude, now)
            mod._sweep_expired = sweep
        self.run_main(json.dumps({"session_id": "this-one", "tool_name": "Bash", "tool_input": {}}), patch_mod=spy)
        return reads

    def aged(self, path, age):
        t = time.time() - age
        os.utime(path, (t, t))
        return path

    def test_sweep_examines_at_most_three_markers_per_call_oldest_first(self):
        orphans = [self.other("dead-%d" % i, time.time() - 700 - i) for i in range(5)]
        live = self.other("live-session", time.time() - 10)
        base = time.time() - 5000
        for i, o in enumerate(orphans):                              # distinct file times, oldest = dead-4
            os.utime(o, (base + (4 - i), base + (4 - i)))
        reads = self.sweep_reads()
        left = [o for o in orphans if os.path.exists(o)]
        self.assertEqual(len(left), 2)
        self.assertEqual(sorted(left), sorted(orphans[:2]))          # the three oldest went
        self.assertEqual(set(reads), set(orphans[2:]))               # and only those three were ever opened:
        self.assertEqual(len(reads), 6)                              # one read each + one locked re-check each
        self.assertTrue(os.path.exists(live))
        self.call_other_session()
        self.assertFalse(any(os.path.exists(o) for o in orphans))    # the rest on the next call

    def test_live_markers_older_than_an_orphan_do_not_use_up_its_slot(self):
        """Kept markers cost a read, not a removal slot: with no rewrite of any live marker, the orphan behind
        five older live ones is swept on the FIRST call."""
        lives = [self.aged(self.other("live-%d" % i, time.time() - 5), 9000 - i) for i in range(5)]
        orphan = self.aged(self.other("dead-session", time.time() - 700), 8000)
        self.call_other_session()
        self.assertFalse(os.path.exists(orphan))
        for l in lives:
            self.assertTrue(os.path.exists(l), l)

    def test_sweep_reads_at_most_ten_markers_per_call(self):
        lives = [self.aged(self.other("live-%02d" % i, time.time() - 5), 9000 - i) for i in range(12)]
        orphan = self.aged(self.other("dead-session", time.time() - 700), 8000)
        reads = self.sweep_reads()
        self.assertEqual(len(reads), 10)                             # the read budget, all spent on live markers
        self.assertEqual(set(reads), set(lives[:10]))                # the ten oldest, oldest first
        self.assertTrue(os.path.exists(orphan))
        for l in lives:
            self.assertTrue(os.path.exists(l), l)

    def stale_lock(self, mp):
        open(mp + ".lock", "w").write("a holder that died")
        return self.aged(mp + ".lock", 7200)

    def test_three_stale_locked_orphans_do_not_starve_a_fourth(self):
        """The reproduced starvation: the three OLDEST expired markers have stale locks (holder dead), and a
        fourth expired marker has none. The fourth goes on the first call; the stale locks are never broken,
        so their markers stay."""
        stuck = [self.aged(self.other("stuck-%d" % i, time.time() - 900), 9000 - i) for i in range(3)]
        locks = [self.stale_lock(s) for s in stuck]
        plain = self.aged(self.other("plain", time.time() - 700), 100)
        reads = self.sweep_reads()
        self.assertFalse(os.path.exists(plain))
        self.assertFalse(set(reads) & set(stuck))                    # a locked marker is not even read
        for s, l in zip(stuck, locks):
            self.assertTrue(os.path.exists(s), s)
            self.assertEqual(open(l).read(), "a holder that died")   # never broken
            self.assertFalse(os.path.exists(l + ".takeover"))

    def test_many_stale_locks_cannot_use_up_the_read_budget(self):
        stuck = [self.aged(self.other("stuck-%02d" % i, time.time() - 900), 9000 - i) for i in range(12)]
        for s in stuck:
            self.stale_lock(s)
        plain = self.aged(self.other("plain", time.time() - 700), 100)
        self.call_other_session()
        self.assertFalse(os.path.exists(plain))
        for s in stuck:
            self.assertTrue(os.path.exists(s), s)

    def test_a_lock_taken_after_the_listing_means_skip_not_wait(self):
        """The lock is not in the listing, but another process takes it before the sweep's own try: one try,
        no sleep, marker kept; the next call removes it."""
        import unittest.mock as um
        orphan = self.other("dead-session", time.time() - 601)

        def take_lock_on_first_read(mod):
            real = mod._validate
            state = {}

            def validate(m):
                if not state and isinstance(m, dict) and m.get("session_id") == "dead-session":
                    state["done"] = True
                    open(orphan + ".lock", "w").write("another process")
                return real(m)
            mod._validate = validate
        sleeps = []
        with um.patch("time.sleep", lambda s: sleeps.append(s)):
            self.sweep_reads(patch=take_lock_on_first_read)
        self.assertEqual(sleeps, [])
        self.assertTrue(os.path.exists(orphan))
        self.assertEqual(open(orphan + ".lock").read(), "another process")
        os.remove(orphan + ".lock")
        self.call_other_session()
        self.assertFalse(os.path.exists(orphan))

    def test_a_one_try_lock_never_breaks_a_lock(self):
        """A2: whatever its age, and no takeover file is ever created."""
        self.arm()
        lock = self.marker() + ".lock"
        open(lock, "w").write("someone else")
        old = time.time() - 3600
        os.utime(lock, (old, old))
        m = self.mod()
        self.assertIsNone(m._lock(self.marker(), tries=1))
        self.assertTrue(os.path.exists(lock))
        self.assertFalse(os.path.exists(lock + ".takeover"))
        self.assertEqual(open(lock).read(), "someone else")
        self.assertIsNotNone(m._lock(self.marker()))               # the waiting form still breaks a stale one

    def test_recheck_uses_the_current_time_not_the_time_sampled_at_the_start(self):
        """A3: the first look says expired (start time), the marker is live by the real clock: kept."""
        mp = self.other("dead-session", time.time() - 100)
        m = self.mod()
        m._sweep_expired(self.claude, time.time() + 1000)           # a start time that is now long stale
        self.assertTrue(os.path.exists(mp))

    def test_race_the_sweep_does_not_remove_a_marker_re_armed_between_read_and_delete(self):
        """B1: runs the sweep itself; the marker is re-armed right before its delete."""
        mp = self.other("dead-session", time.time() - 601)
        m = self.mod()
        real = m._delete_if

        def rearm_then_delete(path, claude, still, wait=True):
            self.other("dead-session", time.time())                  # the owner re-armed after the sweep read it
            return real(path, claude, still, wait=wait)
        m._delete_if = rearm_then_delete
        m._sweep_expired(self.claude, time.time())
        self.assertTrue(os.path.exists(mp))
        self.assertEqual(self.marker_data_of(mp)["session_id"], "dead-session")

    def marker_data_of(self, mp):
        return json.load(open(mp))

    def test_old_corrupt_or_nan_orphans_are_swept_young_ones_are_not(self):
        st = os.path.join(self.claude, "state")
        bodies = {"bad": "{not json", "nan": '{"entries": [], "created_at": NaN}', "empty": ""}
        old, young = [], []
        for name, body in bodies.items():
            for kind, age, bucket in (("old", 25 * 3600, old), ("young", 23 * 3600, young)):
                p = os.path.join(st, "readgate-%s-%s.json" % (name, kind))
                open(p, "w").write(body)
                t = time.time() - age
                os.utime(p, (t, t))
                bucket.append(p)
        for _ in range(3):
            self.call_other_session()
        self.assertEqual([p for p in old if os.path.exists(p)], [])
        self.assertEqual([p for p in young if not os.path.exists(p)], [])

    def test_a_corrupt_marker_of_this_very_session_is_not_a_gate_either_way(self):
        p = self.marker()
        open(p, "w").write("{not json")
        t = time.time() - 25 * 3600
        os.utime(p, (t, t))
        self.assertFalse(self.denied())


class Wiring(unittest.TestCase):
    """The shipped wiring example gates side-effect tools only, and wires the Read hooks."""

    def test_example_wires_side_effect_tools_only_and_read_hooks(self):
        s = json.load(open(SNIPPET, encoding="utf-8"))["hooks"]
        pre = [e for e in s["PreToolUse"] if any("readgate.py pre" in h["command"] for h in e["hooks"])]
        post = [e for e in s["PostToolUse"] if any("readgate.py post" in h["command"] for h in e["hooks"])]
        fail = [e for e in s["PostToolUseFailure"] if any("readgate.py fail" in h["command"] for h in e["hooks"])]
        self.assertEqual(len(pre), 1)
        matcher = pre[0]["matcher"]
        self.assertTrue(matcher.startswith("^(") and matcher.endswith(")$"), "anchor the matcher: CC matches unanchored")
        self.assertEqual(sorted(matcher[2:-2].split("|")),
                         sorted(["Bash", "PowerShell", "Edit", "MultiEdit", "Write", "NotebookEdit", "Agent",
                                 "SendMessage", "Skill", "mcp__.*"]))   # exactly these, no `|.*`
        rx = re.compile(matcher)                                  # Claude Code matches UNANCHORED: re.search
        for t in ("Read", "Grep", "Glob", "ToolSearch", "WebFetch", "AskUserQuestion", "TodoWrite", "TaskCreate",
                  "WriteLog"):                                    # reading / bookkeeping tools: no hook
            self.assertIsNone(rx.search(t), t)
        for t in ("Bash", "PowerShell", "Edit", "MultiEdit", "Write", "NotebookEdit", "Agent", "SendMessage", "Skill",
                  "mcp__example__lookup"):
            self.assertIsNotNone(rx.search(t), t)
        self.assertEqual([e.get("matcher") for e in post], ["Read"])
        self.assertEqual([e.get("matcher") for e in fail], ["Read"])

    def _installer(self):
        spec = importlib.util.spec_from_file_location("cct_install2", os.path.join(HOOKS, "install.py"))
        inst = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(inst)
        return inst

    def test_installer_refuses_paths_a_shell_would_expand(self):
        inst = self._installer()
        for bad in ("/home/a$b", "/home/a`id`", '/home/a"b', "C:/x%PATH%"):
            with self.assertRaises(SystemExit, msg=bad):
                inst.hooks_block("python", bad)
            with self.assertRaises(SystemExit, msg=bad):
                inst.hooks_block(bad + "/python", "/opt/x")
        self.assertIn("it's", inst.hooks_block("python", "/opt/it's")["hooks"]["PreCompact"][0]["hooks"][0]["command"])

    def test_installer_writes_absolute_paths_for_a_relative_dest(self):
        tmp = tempfile.mkdtemp()
        try:
            r = subprocess.run([sys.executable, "-I", os.path.join(HOOKS, "install.py"), "--print-only",
                                "--dest", "rel/hooks"], capture_output=True, text=True, cwd=tmp, timeout=60,
                               env=dict(os.environ, CLAUDE_CONFIG_DIR=os.path.join(tmp, "claude")))
            self.assertEqual(r.returncode, 0, r.stderr)
            block = json.loads(r.stdout[r.stdout.index("{"):r.stdout.rindex("}") + 1])
            for ev, entries in block["hooks"].items():
                cmd = entries[0]["hooks"][0]["command"]
                script = cmd.split('"')[3]
                self.assertTrue(os.path.isabs(script), (ev, cmd))
                self.assertEqual(os.path.normcase(os.path.dirname(script)),
                                 os.path.normcase(os.path.join(tmp, "rel", "hooks").replace("\\", "/")))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_installer_prints_the_same_matcher_as_the_example(self):
        spec = importlib.util.spec_from_file_location("cct_install", os.path.join(HOOKS, "install.py"))
        inst = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(inst)
        ex = json.load(open(SNIPPET, encoding="utf-8"))["hooks"]
        got = inst.hooks_block("python", "/x")["hooks"]
        self.assertEqual(sorted(got), sorted(ex))                    # the same five events
        for ev in ex:
            self.assertEqual([e.get("matcher") for e in got[ev]], [e.get("matcher") for e in ex[ev]], ev)


class UnarmedPath(Base):
    def test_unarmed_path_imports_nothing_heavy_and_exits_zero(self):
        r = subprocess.run([sys.executable, "-I", "-S", "-X", "importtime", self.gate, "pre"],
                           input=json.dumps({"session_id": SID, "tool_name": "Bash"}), capture_output=True,
                           text=True, env=dict(os.environ, CLAUDE_CONFIG_DIR=self.claude), timeout=60)
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        mods = [l.split("|")[-1].strip() for l in r.stderr.splitlines() if "|" in l]
        for heavy in ("json", "re", "ctypes", "subprocess", "importlib.util", "contextlib", "threading"):
            self.assertNotIn(heavy, mods)


class Housekeeping(Base):
    run_main = Round7.run_main          # borrowed, not inherited: Round7's tests must not run twice
    def test_git_bash_drive_paths_are_converted_only_on_windows(self):
        m = self.mod()
        m._GITBASH_DRIVES = False                  # as on POSIX: /a/... is a real absolute path
        got = m.norm("/a/skills/example/SKILL.md")
        self.assertNotIn("a:/", got)
        self.assertTrue(got.endswith("/a/skills/example/skill.md") or got.endswith("/a/skills/example/SKILL.md"), got)
        m._GITBASH_DRIVES = True                   # as on Windows: /c/x is C:/x
        self.assertTrue(m.norm("/c/x/y").startswith("c:/") or m.norm("/c/x/y").startswith("C:/"))

    def test_old_arm_ledgers_are_expired_live_ones_kept(self):
        st = os.path.join(self.claude, "state")
        old = os.path.join(st, "armledger-gone.json")
        young = os.path.join(st, "armledger-recent.json")
        armed = os.path.join(st, "armledger-%s.json" % SID)
        for p in (old, young, armed):
            with open(p, "w") as f:
                json.dump({"arms": 1}, f)
        long_ago = time.time() - 30 * 86400
        os.utime(old, (long_ago, long_ago))
        os.utime(armed, (long_ago, long_ago))
        self.arm()                                  # a live marker for SID: its old ledger must stay
        self.run_main(json.dumps({"session_id": "other", "tool_name": "Bash", "tool_input": {}}))
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(young))
        self.assertTrue(os.path.exists(armed))

    def test_activity_log_is_rotated_past_its_cap(self):
        m = self.mod()
        m.LOG_MAX_BYTES = 10
        m._log(self.claude, "first")
        m._log(self.claude, "second")
        lg = os.path.join(self.claude, "logs", "readgate.log")
        self.assertTrue(os.path.isfile(lg + ".1"))
        with open(lg, encoding="utf-8") as f:
            self.assertEqual([json.loads(x)["event"] for x in f], ["second"])


if __name__ == "__main__":
    unittest.main()
