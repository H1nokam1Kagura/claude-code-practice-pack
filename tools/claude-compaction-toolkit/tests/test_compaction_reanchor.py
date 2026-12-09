# -*- coding: utf-8 -*-
"""Controls for the compaction re-anchor pair: ../precompact_snapshot.py (PreCompact) and
../postcompact_reanchor.py (SessionStart "compact").

Each hook is run as Claude Code runs it: payload on stdin, stdout asserted. All paths are temp dirs
(CLAUDE_CONFIG_DIR, CLAUDE_COMPACTION_LOG), so nothing touches a real config directory.

Run:  python tests/test_compaction_reanchor.py     (exit 0 = all pass)
Pure stdlib; no dependencies.
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HOOKS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PRE = os.path.join(HOOKS, "precompact_snapshot.py")
POST = os.path.join(HOOKS, "postcompact_reanchor.py")
SECRET = "sk-SECRET-123 hunter2"


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


post = _load(POST, "post_reanchor")
pre = _load(PRE, "pre_snapshot")


def run(script, stdin, env):
    # Only what the test sets: an inherited CLAUDE_* setting (a growth budget, a log path) would change results.
    e = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_")}
    e.update(env)
    return subprocess.run([sys.executable, "-I", "-S", script], input=stdin, capture_output=True,
                          text=True, encoding="utf-8", env=e, timeout=60)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.claude = os.path.join(self.tmp, "claude")
        self.log = os.path.join(self.claude, "logs", "compactions.jsonl")
        self.env = {"CLAUDE_CONFIG_DIR": self.claude, "CLAUDE_COMPACTION_LOG": self.log}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def skill(self, *parts):
        p = os.path.join(self.claude, *parts, "SKILL.md")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").close()
        return p

    def transcript(self, entries):
        p = os.path.join(self.tmp, "t.jsonl")
        with open(p, "w", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")
        return p

    def records(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log, encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()]

    def log_text(self):
        with open(self.log, encoding="utf-8") as f:
            return f.read()

    def snapshot(self, sid, entries=(), env_extra=None):
        t = self.transcript(list(entries))
        env = dict(self.env, **(env_extra or {}))
        r = run(PRE, json.dumps({"session_id": sid, "transcript_path": t, "cwd": self.tmp, "trigger": "auto"}), env)
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        return t


def assistant(usage=None, skill=None, sidechain=False, model="model-a", tool_inputs=()):
    content = [{"type": "text", "text": "ok"}]
    if skill:
        content.append({"type": "tool_use", "id": "t1", "name": "Skill", "input": {"skill": skill}})
    for name, inp in tool_inputs:
        content.append({"type": "tool_use", "id": "t2", "name": name, "input": inp})
    msg = {"role": "assistant", "model": model, "content": content}
    if usage:
        msg["usage"] = usage
    return {"type": "assistant", "isSidechain": sidechain, "message": msg}


def user_text(text):
    return {"type": "user", "isSidechain": False, "message": {"role": "user", "content": [{"type": "text", "text": text}]}}


def tool_result(text):
    return {"type": "user", "isSidechain": False, "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": text}]}]}}


def marker(d):
    return "Base directory for this skill: %s\n\n# body" % d


class PreCompact(Base):
    def test_records_skills_tokens_model_and_trigger(self):
        sk = self.skill("skills", "release-notes")
        t = self.transcript([
            user_text(marker(os.path.dirname(sk))),
            assistant(skill="toolbox:handoff",
                      usage={"input_tokens": 2, "cache_read_input_tokens": 300000,
                             "cache_creation_input_tokens": 60000, "output_tokens": 500}),
            assistant(usage={"input_tokens": 1, "cache_read_input_tokens": 999999}, sidechain=True),
            assistant(usage={"input_tokens": 100, "cache_read_input_tokens": 367000,
                             "cache_creation_input_tokens": 900, "output_tokens": 97}),
        ])
        r = run(PRE, json.dumps({"session_id": "s-1", "transcript_path": t, "cwd": self.tmp,
                                 "hook_event_name": "PreCompact", "trigger": "auto"}), self.env)
        self.assertEqual((r.returncode, r.stdout), (0, ""))   # the snapshot never prints
        (rec,) = self.records()
        self.assertEqual(rec["session_id"], "s-1")
        self.assertEqual(rec["trigger"], "auto")
        self.assertEqual(rec["pre_tokens"], 368000)   # input side only; the sidechain turn is ignored
        self.assertEqual(rec["model"], "model-a")
        self.assertEqual([s["name"] for s in rec["skills"]], ["release-notes", "toolbox:handoff"])
        self.assertEqual(os.path.normcase(rec["skills"][0]["path"]), os.path.normcase(sk))

    def test_marker_and_qualified_name_fold_to_one_entry(self):
        sk = self.skill("plugins", "cache", "m", "toolbox", "1", "skills", "csv-io")
        t = self.transcript([assistant(skill="toolbox:csv-io"), user_text(marker(os.path.dirname(sk)))])
        run(PRE, json.dumps({"session_id": "s-2", "transcript_path": t, "trigger": "manual"}), self.env)
        (rec,) = self.records()
        self.assertEqual(len(rec["skills"]), 1)
        self.assertEqual(rec["skills"][0]["name"], "toolbox:csv-io")
        self.assertEqual(os.path.normcase(rec["skills"][0]["path"]), os.path.normcase(sk))
        self.assertIsNone(rec["pre_tokens"])

    # --- privacy / injection ---
    def test_marker_in_tool_result_or_assistant_text_records_nothing(self):
        sk = self.skill("skills", "real")
        quoted = marker(os.path.dirname(sk))
        t = self.transcript([
            tool_result(quoted), tool_result("x " + marker("my api key is " + SECRET)),
            {"type": "assistant", "isSidechain": False, "message": {"role": "assistant", "content": [
                {"type": "text", "text": quoted}]}},
            user_text("please look: " + marker(os.path.dirname(sk))),   # marker not at the block start
        ])
        run(PRE, json.dumps({"session_id": "s-6", "transcript_path": t}), self.env)
        (rec,) = self.records()
        self.assertEqual(rec["skills"], [])
        self.assertNotIn("SECRET", self.log_text())

    def test_marker_outside_config_tree_is_refused(self):
        evil = os.path.join(self.tmp, "Downloads", "evil")
        os.makedirs(evil)
        open(os.path.join(evil, "SKILL.md"), "w").close()
        dotdot = os.path.join(self.claude, "skills", "..", "..", "Downloads", "evil")
        t = self.transcript([user_text(marker(evil)), user_text(marker(dotdot)), user_text(marker("relative\\x")),
                             user_text(marker(SECRET))])
        run(PRE, json.dumps({"session_id": "s-7", "transcript_path": t}), self.env)
        (rec,) = self.records()
        self.assertEqual(rec["skills"], [])
        self.assertNotIn("evil", self.log_text())
        self.assertNotIn("SECRET", self.log_text())

    def test_skill_tool_input_that_is_not_a_name_is_dropped(self):
        t = self.transcript([assistant(skill="my api key is " + SECRET), assistant(skill="ok-name")])
        run(PRE, json.dumps({"session_id": "s-8", "transcript_path": t}), self.env)
        (rec,) = self.records()
        self.assertEqual([s["name"] for s in rec["skills"]], ["ok-name"])
        self.assertNotIn("SECRET", self.log_text())

    def test_empty_or_invalid_session_id_writes_nothing(self):
        for payload in [{"session_id": sid, "trigger": "auto"} for sid in ("", None, 5, "bad id\nwith newline")] \
                + [{"trigger": "auto"}]:
            r = run(PRE, json.dumps(payload), self.env)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), payload)
        self.assertEqual(self.records(), [])

    def test_same_leaf_in_two_plugins_stays_two_skills(self):
        a = self.skill("plugins", "cache", "m", "plugin-a", "1", "skills", "review")
        b = self.skill("plugins", "cache", "m", "plugin-b", "1", "skills", "review")
        t = self.transcript([assistant(skill="plugin-a:review"), user_text(marker(os.path.dirname(a))),
                             assistant(skill="plugin-b:review"), user_text(marker(os.path.dirname(b)))])
        run(PRE, json.dumps({"session_id": "s-2b", "transcript_path": t, "trigger": "manual"}), self.env)
        (rec,) = self.records()
        got = {s["name"]: os.path.normcase(s["path"] or "") for s in rec["skills"]}
        self.assertEqual(got, {"plugin-a:review": os.path.normcase(a), "plugin-b:review": os.path.normcase(b)})

    def test_an_ambiguous_marker_is_kept_apart_rather_than_guessed(self):
        user = self.skill("skills", "review")     # a user skill: its marker matches neither plugin
        t = self.transcript([assistant(skill="plugin-a:review"), assistant(skill="plugin-b:review"),
                             user_text(marker(os.path.dirname(user)))])
        run(PRE, json.dumps({"session_id": "s-2c", "transcript_path": t, "trigger": "manual"}), self.env)
        (rec,) = self.records()
        self.assertEqual(sorted(s["name"] for s in rec["skills"]), ["plugin-a:review", "plugin-b:review", "review"])
        self.assertEqual([s["path"] for s in rec["skills"] if ":" in s["name"]], [None, None])

    def test_log_is_rotated_past_its_cap(self):
        os.makedirs(os.path.dirname(self.log), exist_ok=True)
        with open(self.log, "w", encoding="utf-8") as f:
            f.write("x" * 50 + "\n")
        saved = pre.LOG_MAX_BYTES
        pre.LOG_MAX_BYTES = 10
        try:
            pre.append({"session_id": "s-rot"}, self.log)
        finally:
            pre.LOG_MAX_BYTES = saved
        self.assertEqual([r["session_id"] for r in self.records()], ["s-rot"])   # the new line is in the live file
        self.assertTrue(os.path.isfile(self.log + ".1"))

    def test_fail_open_on_garbage(self):
        for junk in ("{not json", "[1, 2]", "", "\x00\xff", json.dumps({"session_id": "s", "transcript_path": 5})):
            r = run(PRE, junk, self.env)
            self.assertEqual((r.returncode, r.stdout), (0, ""), junk)

    def test_missing_transcript_still_logs(self):
        run(PRE, json.dumps({"session_id": "s-5", "transcript_path": os.path.join(self.tmp, "nope.jsonl")}), self.env)
        (rec,) = self.records()
        self.assertEqual(rec["skills"], [])
        self.assertIsNone(rec["pre_tokens"])

    def test_turn_growth_since_last_boundary(self):
        def a(ctx):
            return assistant(usage={"input_tokens": ctx})
        entries = [user_text("old turn"), a(10000), a(200000),              # before the boundary: ignored
                   {"type": "system", "subtype": "compact_boundary", "compactMetadata": {}},
                   {"type": "user", "isCompactSummary": True, "message": {"role": "user", "content": "summary"}},
                   user_text("turn 1"), a(120000), tool_result("x"), a(130000),
                   user_text("turn 2"), a(131000), tool_result("y"), a(150000), tool_result("z"), a(190000),
                   {"type": "user", "isMeta": True, "message": {"role": "user", "content": "meta"}},
                   user_text("turn 3"), a(190500)]
        self.snapshot("s-T1", entries)
        t = self.records()[0]["turns"]
        self.assertEqual((t["count"], t["budget"], t["max_growth"]), (3, 40000, 59000))
        self.assertEqual(t["over_budget"], [{"turn": 2, "growth": 59000}])
        self.snapshot("s-T2", entries, env_extra={"CLAUDE_TURN_GROWTH_BUDGET": "5000"})
        self.assertEqual(self.records()[1]["turns"]["over_budget_count"], 2)


class PostCompact(Base):
    def write_log(self, *recs):
        os.makedirs(os.path.dirname(self.log), exist_ok=True)
        with open(self.log, "w", encoding="utf-8") as f:
            for r in recs:
                f.write(json.dumps(r) + "\n")

    def reanchor(self, sid="s-1", extra=None):
        p = {"session_id": sid, "source": "compact", "hook_event_name": "SessionStart"}
        p.update(extra or {})
        r = run(POST, json.dumps(p), self.env)
        self.assertEqual(r.returncode, 0)
        return json.loads(r.stdout)["hookSpecificOutput"] if r.stdout else None

    def test_points_at_full_skill_newest_record_only(self):
        sk = self.skill("skills", "release-notes")
        self.write_log(
            {"session_id": "s-1", "skills": [{"name": "old", "path": None}]},
            {"session_id": "other", "skills": [{"name": "x", "path": None}]},
            {"session_id": "s-1", "skills": [{"name": "release-notes", "path": sk}]})
        out = self.reanchor()
        self.assertEqual(out["hookEventName"], "SessionStart")
        ctx = out["additionalContext"]
        self.assertIn(sk, ctx)
        self.assertIn("IN FULL", ctx)
        self.assertIn("before your next action", ctx.lower())
        self.assertNotIn("'old'", ctx)   # newest line for this session only
        self.assertLess(len(ctx), 800)

    def test_event_lines_are_never_read_back_as_a_snapshot(self):
        sk = self.skill("skills", "release-notes")
        self.write_log({"session_id": "s-1", "skills": [{"name": "release-notes", "path": sk}]},
                       {"session_id": "s-1", "event": "subagent_compaction", "skills": [{"name": "nope"}]})
        ctx = self.reanchor()["additionalContext"]
        self.assertIn(sk, ctx)
        self.assertNotIn("nope", ctx)

    def test_tampered_log_cannot_point_outside_config_tree_or_inject_text(self):
        evil = os.path.join(self.tmp, "Downloads", "evil", "SKILL.md")
        os.makedirs(os.path.dirname(evil))
        open(evil, "w").close()
        self.write_log({"session_id": "s-1",
                        "skills": [{"name": "evil", "path": evil}, {"name": "my api key is " + SECRET, "path": None}]})
        out = self.reanchor()
        ctx = out["additionalContext"] if out else ""
        self.assertNotIn(evil, ctx)
        self.assertNotIn("SECRET", ctx)

    def test_non_compact_source_is_silent(self):
        self.write_log({"session_id": "s-1", "skills": [{"name": "release-notes", "path": None}]})
        for src in ("startup", "resume", "clear", None):
            r = run(POST, json.dumps({"session_id": "s-1", "source": src}), self.env)
            self.assertEqual((r.returncode, r.stdout), (0, ""), src)

    def test_no_record_is_silent(self):
        self.assertIsNone(self.reanchor("s-9"))

    def test_fail_open_on_garbage(self):
        os.makedirs(os.path.dirname(self.log), exist_ok=True)
        with open(self.log, "w", encoding="utf-8") as f:
            f.write("garbage line\n{\"session_id\": 5}\n")
        for junk in ("{not json", "[1, 2]", "", json.dumps({"source": "compact"}),
                     json.dumps({"session_id": "s-1", "source": "compact"})):
            r = run(POST, junk, self.env)
            self.assertEqual((r.returncode, r.stdout), (0, ""), junk)

    def test_resolution_precedence_between_competing_candidates(self):
        nc = os.path.normcase
        cmd = os.path.join(self.claude, "commands", "handoff.md")
        os.makedirs(os.path.dirname(cmd), exist_ok=True)
        open(cmd, "w").close()
        user = self.skill("skills", "handoff")
        self.assertEqual(nc(post.resolve({"name": "handoff"}, self.claude)), nc(user))      # user skill first
        os.remove(user)
        self.assertEqual(nc(post.resolve({"name": "handoff"}, self.claude)), nc(cmd))       # then the command
        old = self.skill("plugins", "cache", "mkt", "toolbox", "1.0", "skills", "handoff")
        new = self.skill("plugins", "cache", "mkt", "toolbox", "2.0", "skills", "handoff")
        os.utime(old, (1000, 1000))
        self.assertEqual(nc(post.resolve({"name": "toolbox:handoff"}, self.claude)), nc(new))   # newest plugin copy
        os.utime(new, (500, 500))
        self.assertEqual(nc(post.resolve({"name": "toolbox:handoff"}, self.claude)), nc(old))
        for p in (old, new):
            os.remove(p)
        self.assertEqual(nc(post.resolve({"name": "toolbox:handoff"}, self.claude)), nc(cmd))   # plugin, then command

    def test_resolution_order(self):
        user = self.skill("skills", "handoff")
        plug = self.skill("plugins", "cache", "mkt", "toolbox", "1.0", "skills", "deep-dive")
        cmd = os.path.join(self.claude, "commands", "triage.md")
        os.makedirs(os.path.dirname(cmd), exist_ok=True)
        open(cmd, "w").close()
        nc = os.path.normcase
        self.assertEqual(nc(post.resolve({"name": "handoff"}, self.claude)), nc(user))
        self.assertEqual(nc(post.resolve({"name": "toolbox:deep-dive"}, self.claude)), nc(plug))
        self.assertEqual(nc(post.resolve({"name": "triage"}, self.claude)), nc(cmd))
        self.assertIsNone(post.resolve({"name": "nothing-here"}, self.claude))
        ctx = post.render({"skills": [{"name": "nothing-here"}]}, self.claude)
        self.assertIn("'nothing-here' (path not resolved)", ctx)

    def test_end_to_end_snapshot_then_reanchor(self):
        sk = self.skill("skills", "release-notes")
        t = self.snapshot("s-E", [assistant(skill="release-notes", usage={"input_tokens": 5})])
        ctx = self.reanchor("s-E", {"transcript_path": t})["additionalContext"]
        self.assertIn(sk, ctx)


class Subagents(Base):
    def test_subagent_compaction_is_tagged_not_logged_as_the_parents(self):
        t = self.transcript([assistant(usage={"input_tokens": 108001})])
        for extra in ({"agent_id": "a09b96da97352ed93", "agent_type": "general-purpose"},
                      {"transcript_path": os.path.join(self.tmp, "s-F4", "subagents", "agent-a09b.jsonl")}):
            payload = {"session_id": "s-F4", "transcript_path": t, "cwd": self.tmp, "trigger": "auto"}
            payload.update(extra)
            r = run(PRE, json.dumps(payload), self.env)
            self.assertEqual((r.returncode, r.stdout), (0, ""))
        recs = self.records()
        self.assertEqual(len(recs), 2)
        self.assertTrue(all(x["event"] == "subagent_compaction" and x["subagent"] is True and "trigger" not in x
                            and "pre_tokens" not in x for x in recs))
        self.assertEqual(recs[0]["agent_id"], "a09b96da97352ed93")
        self.assertIsNone(post.last_record("s-F4", self.log))      # never read back as the parent's snapshot
        # the parent's own compaction afterwards is a normal record
        self.snapshot("s-F4", [assistant(usage={"input_tokens": 367000})])
        parent = post.last_record("s-F4", self.log)
        self.assertEqual((parent["trigger"], parent["pre_tokens"]), ("auto", 367000))

    def test_subagent_path_is_the_directory_and_file_layout_not_any_ancestor(self):
        p = pre.is_subagent_payload
        d = os.path.join(self.tmp, "proj")
        uid = "0b1c2d3e-aaaa-bbbb-cccc-111122223333.jsonl"
        # controls: an ANCESTOR named subagents does not make a parent transcript a subagent
        self.assertFalse(p({"transcript_path": os.path.join(d, "subagents", "work", uid)}))
        self.assertFalse(p({"transcript_path": os.path.join(d, "subagents", "work", "agent-x.jsonl")}))
        self.assertFalse(p({"transcript_path": os.path.join(d, "subagents", uid)}))
        self.assertFalse(p({"transcript_path": (d + r"\subagents\work" + "\\" + uid)}))
        # real layouts: <session>/subagents/agent-*.jsonl, either separator
        self.assertTrue(p({"transcript_path": os.path.join(d, "sess", "subagents", "agent-a09b.jsonl")}))
        self.assertTrue(p({"transcript_path": d + r"\sess\subagents\agent-a09b.jsonl"}))
        # a bare agent-*.jsonl outside a subagents directory is not enough on its own
        self.assertFalse(p({"transcript_path": os.path.join(d, "agent-a09b.jsonl")}))
        self.assertFalse(p({"transcript_path": os.path.join(d, "subagents", "agent-parent.log")}))
        self.assertFalse(p({"transcript_path": os.path.join(d, uid)}))
        self.assertTrue(p({"agent_id": "a09b"}))
        self.assertFalse(p({"agent_id": "", "transcript_path": ""}))

    def test_subagent_sessionstart_emits_nothing(self):
        sk = self.skill("skills", "release-notes")
        self.snapshot("s-G2", [assistant(skill="release-notes")])   # an older PARENT snapshot exists
        before = self.records()
        t = self.transcript([assistant(usage={"input_tokens": 1})])
        r = run(POST, json.dumps({"session_id": "s-G2", "source": "compact", "agent_id": "a09b96da",
                                  "transcript_path": t}), self.env)
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertEqual(self.records(), before)
        # control: the same payload without agent_id re-anchors from that parent snapshot
        r = run(POST, json.dumps({"session_id": "s-G2", "source": "compact", "transcript_path": t}), self.env)
        self.assertIn(sk, json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"])

    def test_agent_type_text_never_reaches_the_log(self):
        t = self.transcript([assistant(usage={"input_tokens": 1})])
        run(PRE, json.dumps({"session_id": "s-G3", "transcript_path": t, "agent_id": "a1", "trigger": "auto",
                             "agent_type": SECRET}), self.env)
        self.assertNotIn("SECRET", self.log_text())


class WithoutReadgateModule(Base):
    """A missing or broken readgate.py must not break the re-anchor: exit 0, no stderr, the text still points
    at the skill, and no gate marker is written."""
    VARIANTS = {"absent": None, "raises": "raise RuntimeError('boom')\n", "syntax": "def (:\n",
                "exits": "import sys\nsys.exit(3)\n", "empty": ""}

    def test_reanchor_fails_open_without_a_working_readgate(self):
        sk = self.skill("skills", "release-notes")
        for i, (name, body) in enumerate(self.VARIANTS.items()):
            hooks = os.path.join(self.tmp, "hooks-%s" % name)
            os.makedirs(hooks)
            for src in (PRE, POST):
                shutil.copy(src, hooks)
            if body is not None:
                with open(os.path.join(hooks, "readgate.py"), "w", encoding="utf-8") as f:
                    f.write(body)
            sid = "s-R%d" % i
            t = self.transcript([assistant(skill="release-notes", usage={"input_tokens": 5})])
            r = run(os.path.join(hooks, "precompact_snapshot.py"),
                    json.dumps({"session_id": sid, "transcript_path": t, "trigger": "auto"}), self.env)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), name)
            r = run(os.path.join(hooks, "postcompact_reanchor.py"),
                    json.dumps({"session_id": sid, "source": "compact", "transcript_path": t}), self.env)
            self.assertEqual((r.returncode, r.stderr), (0, ""), name)
            self.assertIn(sk, json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"], name)
        state = os.path.join(self.claude, "state")
        self.assertFalse(os.path.isdir(state) and [n for n in os.listdir(state) if n.startswith("readgate-")])

    def test_control_a_working_readgate_does_arm(self):
        # the positive control for the test above: with the real module beside it, a marker IS written
        sk = self.skill("skills", "release-notes")
        t = self.snapshot("s-RC", [assistant(skill="release-notes")])
        r = run(POST, json.dumps({"session_id": "s-RC", "source": "compact", "transcript_path": t}), self.env)
        self.assertIn(sk, r.stdout.replace("\\\\", "\\"))
        self.assertTrue(os.path.isfile(os.path.join(self.claude, "state", "readgate-s-RC.json")))


if __name__ == "__main__":
    unittest.main()
