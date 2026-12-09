# -*- coding: utf-8 -*-
"""memory_candidates.py: finds each candidate kind on a fixture store, skips archived memories,
never edits a memory, and drops a candidate once it is in the done ledger (until it changes).

Run: python tests/test_memory_candidates.py     (unittest; stdlib only; fixture store in a temp dir)
"""
import importlib.util
import json
import os
import shutil
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("mc", os.path.join(HERE, "..", "memory_candidates.py"))
mc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mc)

OLD = time.time() - 200 * 86400


def _mem(d, fname, name, desc, body="rule.", age=None, banner=False, index_false=False):
    fm = "---\nname: %s\ndescription: %s\n%smetadata:\n  type: x\n---\n" % (
        name, desc, "index: false\n" if index_false else "")
    p = os.path.join(d, fname)
    with open(p, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(fm + ("> **ARCHIVED 2026-01-01** -- done.\n\n" if banner else "") + body)
    if age:
        os.utime(p, (age, age))
    return p


def _store(root):
    d = os.path.join(root, "memory")
    os.makedirs(d)
    _mem(d, "MEMORY.md", "idx", "index")
    _mem(d, "project_old_thing.md", "old-thing", "a finished pilot", age=OLD)
    _mem(d, "project_old_linked.md", "old-linked", "still referenced", age=OLD)
    _mem(d, "feedback_links_it.md", "links-it", "points at it", body="see [[old-linked]]")
    _mem(d, "feedback_big.md", "big", "large", body="x" * (mc.BODY_WARN + 10))
    _mem(d, "feedback_wordy.md", "wordy", "w" * (mc.DESC_WARN + 1))
    _mem(d, "feedback_cache_ttl_rule_a.md", "cache-ttl-rule-a", "connector result cache ttl versioned caller")
    _mem(d, "feedback_cache_ttl_rule_b.md", "cache-ttl-rule-b", "connector result cache ttl versioned caller scope")
    _mem(d, "project_archived.md", "archived", "x" * 300, age=OLD, banner=True)
    _mem(d, "project_hidden.md", "hidden", "x" * 300, age=OLD, index_false=True)
    return d


def _kinds(cands):
    return {(c["kind"], tuple(c["files"])) for c in cands}


def _snapshot(d):
    out = {}
    for f in sorted(os.listdir(d)):
        with open(os.path.join(d, f), "rb") as fh:
            out[f] = fh.read()
    return out


class Candidates(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="cmt_candidates_test_")
        self.saved = {k: getattr(mc, k) for k in ("MEM", "DONE", "RECALL_LOG", "PROJECTS")}

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(mc, k, v)
        shutil.rmtree(self.root, ignore_errors=True)

    def test_each_kind_found_and_archived_skipped(self):
        d = _store(self.root)
        mems = mc.load_memories(d)
        for skipped in ("project_archived.md", "project_hidden.md", "MEMORY.md"):
            self.assertNotIn(skipped, mems)
        k = _kinds(mc.find_candidates(mems, recall={"feedback_big.md": 9, "feedback_wordy.md": 9},
                                      opened={"feedback_wordy.md"}))
        self.assertIn(("stale_project", ("project_old_thing.md",)), k)
        self.assertNotIn(("stale_project", ("project_old_linked.md",)), k)  # linked from a recent memory
        self.assertIn(("oversize", ("feedback_big.md",)), k)
        self.assertIn(("long_description", ("feedback_wordy.md",)), k)
        self.assertIn(("duplicate_pair", ("feedback_cache_ttl_rule_a.md", "feedback_cache_ttl_rule_b.md")), k)
        self.assertIn(("recall_unopened", ("feedback_big.md",)), k)
        self.assertNotIn(("recall_unopened", ("feedback_wordy.md",)), k)  # it was opened

    def test_read_only_and_done_ledger(self):
        d = _store(self.root)
        before = _snapshot(d)
        logs = os.path.join(self.root, "logs")
        mc.MEM = d
        mc.DONE = os.path.join(logs, "done.jsonl")
        mc.RECALL_LOG = os.path.join(logs, "none.jsonl")
        mc.PROJECTS = os.path.join(self.root, "no-projects")
        out = os.path.join(logs, "c.json")

        def cands():
            self.assertEqual(mc.main(["--out", out]), 0)
            with open(out, encoding="utf-8") as fh:
                return json.load(fh)["candidates"]

        first = cands()
        self.assertEqual(_snapshot(d), before)  # nothing edited
        key = next(c["key"] for c in first if c["kind"] == "oversize")
        mc.mark_done(key, "kept", path=mc.DONE)
        self.assertNotIn(key, {c["key"] for c in cands()})
        # the file changes after a "keep": it can come back under a new key
        with open(os.path.join(d, "feedback_big.md"), "a", encoding="utf-8") as fh:
            fh.write("more")
        self.assertTrue(any(c["kind"] == "oversize" and c["key"] != key for c in cands()))

    def _point_at(self, logs):
        mc.DONE = os.path.join(logs, "done.jsonl")
        mc.RECALL_LOG = os.path.join(logs, "none.jsonl")
        mc.PROJECTS = os.path.join(self.root, "no-projects")

    def test_several_configured_stores_are_refused_not_silently_dropped(self):
        a, b = os.path.join(self.root, "a"), os.path.join(self.root, "b")
        os.makedirs(a), os.makedirs(b)
        self._point_at(os.path.join(self.root, "logs"))
        saved = os.environ.get("CLAUDE_MEMORY_DIR")
        os.environ["CLAUDE_MEMORY_DIR"] = a + os.pathsep + b
        try:
            self.assertEqual(mc.main(["--out", os.path.join(self.root, "c.json")]), 2)
            self.assertEqual(mc.main(["--dir", a, "--out", os.path.join(self.root, "c.json")]), 0)   # control
        finally:
            if saved is None:
                os.environ.pop("CLAUDE_MEMORY_DIR", None)
            else:
                os.environ["CLAUDE_MEMORY_DIR"] = saved

    def test_a_disposition_in_one_store_does_not_hide_the_same_file_in_another(self):
        a, b = os.path.join(self.root, "a"), os.path.join(self.root, "b")
        for d in (a, b):
            os.makedirs(d)
            _mem(d, "feedback_big.md", "big", "large", body="x" * (mc.BODY_WARN + 10))
        self._point_at(os.path.join(self.root, "logs"))
        out = os.path.join(self.root, "c.json")

        def cands(d):
            self.assertEqual(mc.main(["--dir", d, "--out", out]), 0)
            with open(out, encoding="utf-8") as fh:
                return [c for c in json.load(fh)["candidates"] if c["kind"] == "oversize"]

        (ca,) = cands(a)
        mc.mark_done(ca["key"], "kept", path=mc.DONE)
        self.assertEqual(cands(a), [])
        self.assertEqual(len(cands(b)), 1)

    def test_recall_counts_and_open_scan_cover_the_same_window(self):
        logs = os.path.join(self.root, "logs")
        os.makedirs(logs)
        log = os.path.join(logs, "recall.jsonl")
        with open(log, "w", encoding="utf-8") as fh:
            for _ in range(9):   # all recalls are older than the window the open scan covers
                fh.write(json.dumps({"ts": OLD, "hits": [["feedback_big.md", 20.0]]}) + "\n")
        self.assertEqual(mc._recall_counts(log)["feedback_big.md"], 0)
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.time(), "hits": [["feedback_big.md", 20.0]]}) + "\n")
        self.assertEqual(mc._recall_counts(log)["feedback_big.md"], 1)   # control

    def test_only_a_read_of_the_memory_counts_as_opened(self):
        proj = os.path.join(self.root, "projects", "p")
        os.makedirs(proj)
        with open(os.path.join(proj, "s.jsonl"), "w", encoding="utf-8") as fh:
            # names the memory in text, and Reads a DIFFERENT .md: not an open of feedback_big.md
            fh.write(json.dumps({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "see feedback_big.md later"},
                {"type": "tool_use", "name": "Read", "input": {"file_path": "/x/notes.md"}}]}}) + "\n")
        self.assertEqual(mc._opened_ever(["feedback_big.md"], os.path.join(self.root, "projects")), set())
        with open(os.path.join(proj, "s.jsonl"), "a", encoding="utf-8") as fh:   # control: a real Read
            fh.write(json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Read", "input": {"file_path": "C:\\m\\feedback_big.md"}}]}}) + "\n")
        self.assertEqual(mc._opened_ever(["feedback_big.md"], os.path.join(self.root, "projects")),
                         {"feedback_big.md"})

    def test_bad_outcome_refused(self):
        with self.assertRaises(SystemExit):
            mc.mark_done("k", "deleted", path=os.path.join(self.root, "d.jsonl"))


if __name__ == "__main__":
    unittest.main()
