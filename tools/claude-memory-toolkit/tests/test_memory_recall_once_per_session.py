# -*- coding: utf-8 -*-
"""memory_recall.py: once-per-session injection and the recall log.

Runs the real hook as a subprocess against a throwaway fixture store (CLAUDE_MEMORY_DIR), with the
temp dir, config dir, quiet-roots file and recall log all pointed into a fresh temp folder, so it never
reads or writes a real store. Also asserts the hook never modifies the store it reads.

Run: python tests/test_memory_recall_once_per_session.py     (unittest; stdlib only)
"""
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid

HOOK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "memory_recall.py")
PROMPT = "the nightly backup job to the archive bucket failed; check the backup retention and restore drill"

STORE = {
    "feedback_backup_retention.md": ("backup-retention", "Nightly backup job keeps fourteen days in the archive "
                                     "bucket; never shorten retention without a restore drill",
                                     "**How to apply:** check retention before changing the backup job."),
    "feedback_restore_drill.md": ("restore-drill", "Run a restore drill from the archive bucket after any backup "
                                  "job change; a backup that was never restored is not a backup",
                                  "**How to apply:** restore one archive into a scratch folder."),
    "feedback_backup_alerts.md": ("backup-alerts", "A failed nightly backup job pages only once; check the job "
                                  "log before re-running the backup",
                                  "**How to apply:** read the last job log first."),
    "reference_style_guide.md": ("style-guide", "House style for release notes: short sentences, no jargon",
                                 "Unrelated to backups."),
}
# Unrelated filler: BM25 scores depend on store size, and the default floor is meant for a real-sized store.
_FILLER_TOPICS = ["kettle descaling", "bicycle chain wax", "pressed flowers", "violin rosin", "printer toner",
                  "sourdough starter", "chess openings", "kayak paddles", "watercolour paper", "piano tuning",
                  "aquarium filter", "hiking boots", "espresso grind", "lawn mower blade", "telescope collimation",
                  "knitting gauge", "candle wicks", "guitar strings", "pottery glaze", "camping stove",
                  "bird feeder", "ski wax", "fountain pen ink", "tea steeping", "running shoes",
                  "houseplant repotting", "jigsaw puzzles", "origami folds", "drum heads", "tent pegs"]
for _i, _topic in enumerate(_FILLER_TOPICS):
    STORE["reference_filler_%02d.md" % _i] = ("filler-%02d" % _i, "Notes on %s for the hobby shelf" % _topic,
                                              "Nothing here about %s alternatives." % _topic.split()[0])


def _sha_tree(d):
    return {f: hashlib.sha256(open(os.path.join(d, f), "rb").read()).hexdigest() for f in sorted(os.listdir(d))}


class OncePerSession(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="cmt_recall_test_")
        self.store = os.path.join(self.root, "memory")
        self.tmp = os.path.join(self.root, "tmp")
        os.makedirs(self.store)
        os.makedirs(self.tmp)
        for fname, (name, desc, body) in STORE.items():
            with open(os.path.join(self.store, fname), "w", encoding="utf-8", newline="\n") as fh:
                fh.write("---\nname: %s\ndescription: %s\nmetadata:\n  type: feedback\n---\n%s\n" % (name, desc, body))
        self.before = _sha_tree(self.store)
        self.log = os.path.join(self.root, "logs", "recall.jsonl")
        self.sid = "test-" + uuid.uuid4().hex

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def run_hook(self, sid, prompt, log=None, transcript=None, quiet_roots=None):
        # Inherited toolkit settings (a floor, a weak-term list) would change what the fixture recalls.
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_")}
        env.update(CLAUDE_MEMORY_DIR=self.store, CLAUDE_CONFIG_DIR=os.path.join(self.root, "config"),
                   CLAUDE_MEMORY_RECALL_LOG=log or self.log,
                   CLAUDE_MEMORY_QUIET_ROOTS=quiet_roots or os.path.join(self.root, "no-quiet-roots.txt"),
                   TMP=self.tmp, TEMP=self.tmp, TMPDIR=self.tmp)
        payload = {"session_id": sid, "prompt": prompt, "cwd": self.root}
        if transcript:
            payload["transcript_path"] = transcript
        p = subprocess.run([sys.executable, HOOK], input=json.dumps(payload),
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(p.stderr, "")
        ctx = json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"] if p.stdout.strip() else ""
        return p.returncode, ctx

    def rows(self):
        with open(self.log, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh]

    def test_same_file_not_reinjected_and_logged(self):
        rc, first = self.run_hook(self.sid, PROMPT)
        self.assertEqual(rc, 0)
        self.assertTrue(first, "fixture prompt should recall something; pick a prompt that clears the floor")
        first_files = [h[0] for h in self.rows()[0]["hits"]]
        self.assertTrue(first_files)
        self.run_hook(self.sid, PROMPT)
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        self.assertTrue(set(first_files) <= set(rows[1]["suppressed_seen"]))
        self.assertFalse(set(first_files) & {h[0] for h in rows[1]["hits"]})

    def test_new_session_sees_it_again(self):
        self.run_hook(self.sid, PROMPT)
        self.run_hook("test-" + uuid.uuid4().hex, PROMPT)
        rows = self.rows()
        self.assertTrue(rows[0]["hits"])
        self.assertEqual(rows[0]["hits"], rows[1]["hits"])

    def transcript(self, text):
        t = os.path.join(self.root, "t.jsonl")
        with open(t, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n")
        return t

    def test_bare_check_ignores_seen(self):
        rc, first = self.run_hook(self.sid, PROMPT)
        seen = [h[0] for h in self.rows()[0]["hits"]]
        self.assertTrue(seen)
        rc, ctx = self.run_hook(self.sid, "check memory", transcript=self.transcript(PROMPT))
        rows = self.rows()
        self.assertEqual(len(rows), 2, "the bare check must be scored and logged")
        self.assertTrue(rows[1]["bare"])
        self.assertEqual(rows[1]["suppressed_seen"], [])
        for f in seen:                                   # already-seen files come back on an explicit check
            self.assertIn(f, ctx)

    def test_only_what_was_shown_is_logged_and_marked_seen(self):
        # Five long memories on one topic: an explicit check selects up to five, the context budget shows fewer.
        for i in range(5):
            with open(os.path.join(self.store, "feedback_backup_long_%d.md" % i), "w", encoding="utf-8") as fh:
                fh.write("---\nname: backup-long-%d\ndescription: nightly backup job archive bucket retention "
                         "restore drill %s\n---\n**How to apply:** %s\n" % (i, "detail " * 40, "step " * 40))
        rc, ctx = self.run_hook(self.sid, "check memory", transcript=self.transcript(PROMPT))
        shown = [h[0] for h in self.rows()[-1]["hits"]]
        self.assertTrue(shown)
        for f in shown:
            self.assertIn(f, ctx, "logged as injected but never shown: " + f)
        self.run_hook(self.sid, PROMPT)
        # only what the bare check actually showed is suppressed on the next ordinary prompt
        self.assertTrue(set(self.rows()[-1]["suppressed_seen"]) <= set(shown))

    def _state_files(self):
        found = []
        for d, _, files in os.walk(self.root):
            found += [os.path.join(d, f) for f in files
                      if f.startswith("claude-memory-recall") or os.path.basename(d) == "memory-recall"]
        return found

    def test_state_is_not_written_to_the_shared_temp_dir(self):
        self.run_hook(self.sid, PROMPT)
        self.assertEqual([f for f in os.listdir(self.tmp) if f.startswith("claude-memory-recall")], [])
        self.assertTrue(os.path.isdir(os.path.join(self.root, "config", "state", "memory-recall")))

    def test_state_writes_replace_and_never_write_through_a_planted_link(self):
        self.run_hook(self.sid, PROMPT)
        state = [p for p in self._state_files() if os.path.basename(p).endswith(".json")]
        self.assertTrue(state)
        victim = os.path.join(self.root, "victim.txt")
        with open(victim, "w", encoding="utf-8") as fh:
            fh.write("untouched")
        for p in state:                                  # a hard link needs no privilege on any platform
            os.remove(p)
            os.link(victim, p)
        os.utime(os.path.join(self.store, "feedback_backup_retention.md"), (1, 1))   # force a cache rewrite
        self.run_hook(self.sid, PROMPT)
        self.run_hook("test-" + uuid.uuid4().hex, PROMPT)
        with open(victim, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "untouched")

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits")
    def test_state_is_private_to_the_user(self):
        self.run_hook(self.sid, PROMPT)
        d = os.path.join(self.root, "config", "state", "memory-recall")
        self.assertEqual(os.stat(d).st_mode & 0o077, 0)
        for f in os.listdir(d):
            self.assertEqual(os.stat(os.path.join(d, f)).st_mode & 0o077, 0, f)

    def test_old_session_state_is_expired(self):
        self.run_hook(self.sid, PROMPT)
        d = os.path.join(self.root, "config", "state", "memory-recall")
        old = os.path.join(d, "seen-test-old.json")
        with open(old, "w", encoding="utf-8") as fh:
            fh.write("[]")
        os.utime(old, (1, 1))
        self.run_hook("test-" + uuid.uuid4().hex, PROMPT)
        self.assertFalse(os.path.exists(old))

    def test_quiet_root_file_that_cannot_be_decoded_keeps_recall_silent(self):
        roots = os.path.join(self.root, "roots.txt")
        for label, data in (("utf-16 with BOM", (self.root + "\n").encode("utf-16")),
                            ("undecodable", b"\x80\x81\x82 not text\n"),
                            ("utf-16 without BOM", (self.root + "\n").encode("utf-16-le"))):
            with open(roots, "wb") as fh:
                fh.write(data)
            rc, ctx = self.run_hook("test-" + uuid.uuid4().hex, PROMPT, quiet_roots=roots)
            self.assertEqual((rc, ctx), (0, ""), label)
        # control: the same prompt with a readable file that lists another folder does recall
        with open(roots, "w", encoding="utf-8") as fh:
            fh.write(os.path.join(self.root, "elsewhere", "demo") + "\n")
        rc, ctx = self.run_hook("test-" + uuid.uuid4().hex, PROMPT, quiet_roots=roots)
        self.assertTrue(ctx)

    def test_quiet_root_matches_shallow_roots_and_link_aliases(self):
        spec = importlib.util.spec_from_file_location("mr_quiet", HOOK)
        mr = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mr)
        roots = os.path.join(self.root, "roots.txt")
        with open(roots, "w", encoding="utf-8") as fh:
            fh.write("/srv/demo\nC:/Demo\n")
        self.assertTrue(mr.in_quiet_root("/srv/demo/sub", roots))
        self.assertTrue(mr.in_quiet_root("C:\\Demo\\x", roots))
        self.assertFalse(mr.in_quiet_root("/srv/demox", roots))
        real = os.path.join(self.root, "demo-real")
        os.makedirs(os.path.join(real, "sub"))
        alias = os.path.join(self.root, "alias")
        try:
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(real, alias)
            else:
                os.symlink(real, alias)
        except (OSError, ImportError, AttributeError) as exc:
            self.skipTest("cannot create a link here: %s" % exc)
        with open(roots, "w", encoding="utf-8") as fh:
            fh.write(real + "\n")
        self.assertTrue(mr.in_quiet_root(os.path.join(alias, "sub"), roots))   # the alias reaches the quiet root
        with open(roots, "w", encoding="utf-8") as fh:
            fh.write(alias + "\n")
        self.assertTrue(mr.in_quiet_root(os.path.join(real, "sub"), roots))    # and the reverse

    def test_unrelated_prompt_is_silent(self):
        rc, ctx = self.run_hook(self.sid, "yes")
        self.assertEqual((rc, ctx), (0, ""))

    def test_log_failure_never_breaks_hook(self):
        blocker = os.path.join(self.root, "a_file")
        open(blocker, "w").close()  # a FILE where the log's parent dir should be
        rc, ctx = self.run_hook(self.sid, PROMPT, log=os.path.join(blocker, "x.jsonl"))
        self.assertEqual(rc, 0)
        self.assertTrue(ctx)

    def test_store_never_modified(self):
        self.run_hook(self.sid, PROMPT)
        self.run_hook(self.sid, "check memory")
        self.assertEqual(_sha_tree(self.store), self.before)


if __name__ == "__main__":
    unittest.main()
