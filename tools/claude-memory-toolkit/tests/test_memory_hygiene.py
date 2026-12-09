# -*- coding: utf-8 -*-
"""memory_paths.py precedence, check_memory_hygiene.py budgets and skip roots, and the duplicate nudge in
memory_supersede_check.py. Fixture stores in a temp dir; environment restored after each test.

Run: python tests/test_memory_hygiene.py     (unittest; stdlib only)
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLKIT = os.path.normpath(os.path.join(HERE, ".."))


def _load(name, fname):
    spec = importlib.util.spec_from_file_location(name, os.path.join(TOOLKIT, fname))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mp = _load("memory_paths", "memory_paths.py")
hyg = _load("check_memory_hygiene", "check_memory_hygiene.py")
msc = _load("msc", "memory_supersede_check.py")

ENV_KEYS = ("CLAUDE_MEMORY_DIR", "CLAUDE_CONFIG_DIR", "CLAUDE_PROJECT_DIR", "CLAUDE_MEMORY_LOGS",
            "CLAUDE_MEMORY_HYGIENE_SKIP_ROOTS", "CLAUDE_MEMORY_LINE_BUDGET", "CLAUDE_MEMORY_BYTE_BUDGET")


def _mem(d, fname, name, desc, extra=""):
    with open(os.path.join(d, fname), "w", encoding="utf-8", newline="\n") as fh:
        fh.write("---\nname: %s\ndescription: %s\n%smetadata:\n  type: feedback\n---\nbody\n" % (name, desc, extra))
    return os.path.join(d, fname)


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="cmt_hygiene_test_")
        self.saved = {k: os.environ.get(k) for k in ENV_KEYS}
        for k in ENV_KEYS:
            os.environ.pop(k, None)
        os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(self.root, "config")

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.root, ignore_errors=True)


class MemoryPaths(Base):
    def test_explicit_beats_env_beats_derived(self):
        os.environ["CLAUDE_MEMORY_DIR"] = os.pathsep.join(["/a/one", "/a/two"])
        self.assertEqual(mp.memory_dirs(explicit="/x"), ["/x"])
        self.assertEqual(mp.memory_dirs(), ["/a/one", "/a/two"])

    def test_derived_uses_git_root_and_project_key(self):
        repo = os.path.join(self.root, "my repo")
        os.makedirs(os.path.join(repo, ".git"))
        os.makedirs(os.path.join(repo, "sub", "deeper"))
        got = mp.memory_dirs(project_dir=os.path.join(repo, "sub", "deeper"))
        key = mp.project_key(repo)
        self.assertEqual(got, [os.path.join(self.root, "config", "projects", key, "memory")])
        self.assertNotRegex(key, r"[^A-Za-z0-9-]")

    def test_is_memory_dir(self):
        derived = os.path.join(self.root, "config", "projects", "some-key", "memory")
        self.assertTrue(mp.is_memory_dir(derived))
        self.assertFalse(mp.is_memory_dir(os.path.join(self.root, "config", "projects", "some-key", "notes")))
        self.assertFalse(mp.is_memory_dir(os.path.join(self.root, "elsewhere", "memory")))
        os.environ["CLAUDE_MEMORY_DIR"] = os.path.join(self.root, "elsewhere", "memory")
        self.assertTrue(mp.is_memory_dir(os.path.join(self.root, "elsewhere", "memory")))


class Hygiene(Base):
    def _index(self, text):
        d = os.path.join(self.root, "store")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, "MEMORY.md")
        with open(p, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        return d, p

    def test_healthy_index_is_silent(self):
        _, p = self._index("# Memory Index\n- [a](a.md) -- short\n")
        self.assertEqual(hyg.findings(p), [])

    def test_each_budget_fires(self):
        _, p = self._index("x\n" * 50)
        self.assertTrue(any("lines" in f for f in hyg.findings(p, line_budget=10)))
        self.assertTrue(any("budget" in f for f in hyg.findings(p, byte_budget=20)))
        _, p = self._index("- " + "y" * (hyg.LINE_CHARS + 1) + "\n")
        self.assertTrue(any("chars" in f for f in hyg.findings(p)))

    def test_missing_index_is_silent(self):
        self.assertEqual(hyg.findings(os.path.join(self.root, "nope", "MEMORY.md")), [])

    def test_skip_root(self):
        roots = os.pathsep.join([os.path.join(self.root, "worktrees")])
        self.assertTrue(hyg.under_skip_root([os.path.join(self.root, "worktrees", "a")], roots))
        self.assertFalse(hyg.under_skip_root([os.path.join(self.root, "worktreesX")], roots))
        self.assertFalse(hyg.under_skip_root([None, ""], roots))

    def _run_hook(self, store, cwd, skip=""):
        env = dict(os.environ, CLAUDE_MEMORY_DIR=store, CLAUDE_MEMORY_LINE_BUDGET="5",
                   CLAUDE_MEMORY_HYGIENE_SKIP_ROOTS=skip)
        env.pop("CLAUDE_PROJECT_DIR", None)
        p = subprocess.run([sys.executable, os.path.join(TOOLKIT, "check_memory_hygiene.py")],
                           input=json.dumps({"cwd": cwd}), capture_output=True, text=True, env=env, cwd=self.root)
        return p.returncode, p.stdout

    def test_hook_prints_one_line_when_over_and_stays_silent_under_skip_root(self):
        d, _ = self._index("x\n" * 20)
        rc, out = self._run_hook(d, self.root)
        self.assertEqual(rc, 0)
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertIn("[memory-hygiene]", out)
        rc, out = self._run_hook(d, self.root, skip=self.root)
        self.assertEqual((rc, out), (0, ""))


class SupersedeNudge(Base):
    def setUp(self):
        super().setUp()
        self.store = os.path.join(self.root, "store")
        os.makedirs(self.store)
        os.environ["CLAUDE_MEMORY_DIR"] = self.store
        _mem(self.store, "feedback_cache_ttl.md", "cache-ttl", "connector result cache ttl versioned per caller")
        _mem(self.store, "feedback_retired_cache.md", "retired-cache", "connector result cache ttl versioned",
             extra="index: false\n")

    def test_new_overlapping_memory_names_the_live_one_only(self):
        new = _mem(self.store, "feedback_cache_ttl_scope.md", "cache-ttl-scope",
                   "connector result cache ttl versioned per caller scope")
        out = "\n".join(msc.check({"tool_name": "Write", "tool_input": {"file_path": new}}))
        self.assertIn("[memory-supersede]", out)
        self.assertIn("feedback_cache_ttl.md", out)
        self.assertNotIn("feedback_retired_cache.md", out)

    def test_edit_runs_size_lint_only(self):
        new = _mem(self.store, "feedback_cache_ttl_scope.md", "cache-ttl-scope",
                   "connector result cache ttl versioned per caller scope")
        self.assertEqual(msc.check({"tool_name": "Edit", "tool_input": {"file_path": new}}), [])

    def test_file_outside_a_memory_store_is_ignored(self):
        other = os.path.join(self.root, "docs")
        os.makedirs(other)
        new = _mem(other, "feedback_cache_ttl_scope.md", "cache-ttl-scope",
                   "connector result cache ttl versioned per caller scope")
        self.assertEqual(msc.check({"tool_name": "Write", "tool_input": {"file_path": new}}), [])


class Installer(Base):
    def setUp(self):
        super().setUp()
        self.inst = _load("cmt_install", "install.py")

    def test_supersede_hooks_carry_no_path_filter_the_script_filters_itself(self):
        # Write(path) rules never match, and a bare `*memory*.md` names the FILE, which a memory topic file's
        # name does not contain: the documented filter would keep the hook from ever running. The script
        # already ignores anything outside a memory store (test_file_outside_a_memory_store_is_ignored).
        for block in (json.loads(self.inst.hooks_block("python", "/opt/cmt", win=False)),
                      json.load(open(os.path.join(TOOLKIT, "examples", "settings-recall-hooks.json"),
                                     encoding="utf-8"))):
            for entry in block["hooks"]["PostToolUse"]:
                for h in entry["hooks"]:
                    self.assertNotIn("if", h)

    def test_paths_a_shell_would_expand_are_refused(self):
        for bad in ("/home/a$b/py", "/home/a`id`/py", '/home/a"b/py', "C:/x%PATH%/py"):
            with self.assertRaises(SystemExit, msg=bad):
                self.inst.hooks_block(bad, "/opt/cmt", win=False)
            with self.assertRaises(SystemExit, msg=bad):
                self.inst.hooks_block("python", bad, win=True)
        out = json.loads(self.inst.hooks_block("C:/Program Files/Py/python.exe", "/opt/it's here", win=True))
        self.assertIn("'", out["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"])   # control


class RecallReport(Base):
    def _run(self, log, *args):
        env = dict(os.environ, CLAUDE_MEMORY_RECALL_LOG=log, CLAUDE_MEMORY_LOGS=os.path.join(self.root, "logs"))
        p = subprocess.run([sys.executable, os.path.join(TOOLKIT, "memory_recall_report.py"),
                            "--dir", os.path.join(self.root, "store")] + list(args),
                           capture_output=True, text=True, env=env)
        return p.returncode, p.stdout

    def test_missing_log_is_a_finding_not_a_pass(self):
        rc, out = self._run(os.path.join(self.root, "no-log.jsonl"))
        self.assertEqual(rc, 2)
        self.assertIn("not logging", out)

    def test_counts_hits_and_repeats(self):
        log = os.path.join(self.root, "recall.jsonl")
        with open(log, "w", encoding="utf-8") as fh:
            for row in ({"ts": 1, "sid": "s1", "hits": [["a.md", 20.0]]},
                        {"ts": 2, "sid": "s1", "hits": [["a.md", 20.0]]},  # a repeat in one session
                        {"ts": 3, "sid": "s2", "hits": []}):
                fh.write(json.dumps(row) + "\n")
        rc, out = self._run(log)
        self.assertEqual(rc, 0)
        self.assertIn("3 prompts, 2 with a hit", out)
        self.assertIn("repeats    : 1", out)

    def test_explicit_checks_are_not_counted_as_repeats(self):
        log = os.path.join(self.root, "recall.jsonl")
        with open(log, "w", encoding="utf-8") as fh:
            for ts in (1, 2, 3):   # "check memory" three times: suppression is bypassed on purpose
                fh.write(json.dumps({"ts": ts, "sid": "s1", "bare": True, "hits": [["a.md", 20.0]]}) + "\n")
        rc, out = self._run(log)
        self.assertEqual(rc, 0)
        self.assertIn("repeats    : 0", out)

    def _transcript(self, sid, events):
        d = os.path.join(self.root, "config", "projects", "p")
        os.makedirs(d, exist_ok=True)
        import datetime as dt
        with open(os.path.join(d, sid + ".jsonl"), "w", encoding="utf-8") as fh:
            for t, kind, val in events:
                iso = dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat()
                if kind == "user":
                    e = {"type": "user", "timestamp": iso, "message": {"role": "user", "content": val}}
                else:
                    e = {"type": "assistant", "timestamp": iso, "message": {"role": "assistant", "content": [
                        {"type": "tool_use", "name": "Read", "input": {"file_path": "/m/" + val}}]}}
                fh.write(json.dumps(e) + "\n")

    def test_open_rate_counts_only_reads_after_the_recalled_prompt(self):
        t0 = 1_800_000_000
        log = os.path.join(self.root, "recall.jsonl")
        with open(log, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": t0 + 0.5, "sid": "s1", "hits": [["a.md", 20.0]]}) + "\n")
            fh.write(json.dumps({"ts": t0 + 100.5, "sid": "s2", "hits": [["b.md", 20.0]]}) + "\n")
        # s1: a.md was read in the PREVIOUS turn, two seconds before the prompt that recalled it
        self._transcript("s1", [(t0 - 10, "user", "earlier"), (t0 - 2, "read", "a.md"), (t0, "user", "the prompt")])
        # s2: b.md read 3 s later, but by the NEXT prompt's turn (a fast follow-up), not the recalled one
        self._transcript("s2", [(t0 + 100, "user", "the prompt"), (t0 + 102, "user", "next prompt"),
                                (t0 + 103, "read", "b.md")])
        rc, out = self._run(log)
        self.assertEqual(rc, 0)
        self.assertIn("open rate  : 0.0% same turn, 50.0% ever", out)


if __name__ == "__main__":
    unittest.main()
