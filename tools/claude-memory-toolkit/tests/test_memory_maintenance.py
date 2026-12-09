# -*- coding: utf-8 -*-
"""../Invoke-MemoryMaintenance.ps1 -- the scheduled maintenance runner -- reports failure accurately.

The runner rebuilds the index, reads it back for a budget check, runs the clean-up candidates pass, and writes
ONE status line to the log and to stdout. What these cases pin is the failure-reporting contract:

  * the exit code is the rebuild's own exit code, and a rebuild that cannot be shown to have exited 0 (it
    failed, it could not start, or it inherited a stale success) is never reported as healthy;
  * a rebuild that exited 0 but left no readable index file is a failure too (exit 1), and says so;
  * an over-budget index is REPORTED but is not a failure: shrinking it needs judgment, not a scheduler;
  * a log that cannot be written is a failure, and the status line still reaches stdout;
  * the candidates pass is report-only: its failure is logged and never changes the exit code.

Each case runs the real script under pwsh against a throwaway toolkit directory whose rebuild and candidates
scripts are fixtures, so the outcome of each child is chosen by the test. Nothing reads or writes a real store,
and nothing is registered with any scheduler.

Run: python -I tests/test_memory_maintenance.py     (unittest; stdlib only; needs pwsh on PATH)
"""
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPT = HERE.parent / "Invoke-MemoryMaintenance.ps1"
PWSH = shutil.which("pwsh")
PRIOR = "prior-log-entry\n"


def producer(code, label):
    return ("import sys\nprint('fixture %s', ' '.join(sys.argv[1:]))\nsys.exit(%d)\n" % (label, code))


@unittest.skipUnless(PWSH, "pwsh is not on PATH")
class Maintenance(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="cmt_maint_test_"))
        self.toolkit = self.tmp / "toolkit"
        self.mem = self.tmp / "memory"
        self.toolkit.mkdir()
        self.mem.mkdir()
        self.log = self.tmp / "maintenance.log"
        self.index = self.mem / "MEMORY.md"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_fixture(self, code=0, index=True, large=False, log_directory=False, index_directory=False,
                    locked=False, python=None, candidates=None, extra=(), memory_dir=True):
        (self.toolkit / "rebuild_memory_index.py").write_text(producer(code, "producer"), encoding="utf-8")
        if candidates is not None:
            (self.toolkit / "memory_candidates.py").write_text(producer(candidates, "candidates"), encoding="utf-8")
        if index_directory:
            self.index.mkdir()
        elif index:
            self.index.write_text("entry\n" * (220 if large else 1), encoding="utf-8")
        if log_directory:
            self.log.mkdir()
        else:
            self.log.write_text(PRIOR, encoding="utf-8")
        before = self.index.read_bytes() if self.index.is_file() else None

        def q(s):
            return "'" + str(s).replace("'", "''") + "'"

        args = ["-PythonExe", q(python or sys.executable), "-ToolkitDir", q(self.toolkit), "-LogPath", q(self.log)]
        if memory_dir:
            args += ["-MemoryDir", q(self.mem)]
        args += list(extra)
        # A wrapper, so a case can set up the caller's session first: a held lock on the index, or a
        # successful native command whose exit code the runner must not inherit.
        pre = []
        if locked:
            pre.append("$lock = [IO.File]::Open(%s, [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite, "
                       "[IO.FileShare]::None)" % q(self.index))
        if python is not None:
            pre.append("cmd.exe /c exit 0" if os.name == "nt" else "/bin/sh -c 'exit 0'")
        wrapper = self.tmp / "run.ps1"
        wrapper.write_text("\n".join(pre + ["& %s %s" % (q(SCRIPT), " ".join(args)), "exit $LASTEXITCODE", ""]),
                           encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_MEMORY")}
        env["CLAUDE_MEMORY_LOGS"] = str(self.tmp / "logs")
        env["CLAUDE_CONFIG_DIR"] = str(self.tmp / "config")
        result = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", str(wrapper)],
                                capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=120, env=env)
        self.stdout, self.stderr = result.stdout, result.stderr
        if self.log.is_file():
            self.assertTrue(self.log.read_text(encoding="utf-8-sig").startswith(PRIOR), "log was not appended to")
        if before is not None:
            self.assertEqual(self.index.read_bytes(), before, "the runner modified the index it only reads")
        logged = self.log.read_text(encoding="utf-8-sig") if self.log.is_file() else ""
        return result.returncode, logged

    # ---- the failure-reporting contract ----------------------------------------------------------
    def test_healthy_index(self):
        rc, log = self.run_fixture()
        self.assertEqual(rc, 0, self.stdout + self.stderr)
        self.assertIn("healthy", log)
        self.assertEqual(len(log[len(PRIOR):].strip().splitlines()), 1)   # one status line per run

    def test_status_line_reaches_stdout_too(self):
        rc, log = self.run_fixture()
        self.assertEqual(rc, 0, self.stderr)
        line = log[len(PRIOR):].strip()
        self.assertIn("rebuild: fixture producer", line)
        self.assertIn(line, self.stdout)

    def test_producer_failure_with_prior_index_not_success(self):
        rc, log = self.run_fixture(code=7)
        self.assertEqual(rc, 7)
        self.assertIn("REBUILD FAILED: exit 7", log)
        self.assertNotIn("healthy", log)

    def test_zero_exit_missing_index_not_success(self):
        rc, log = self.run_fixture(index=False)
        self.assertNotEqual(rc, 0)
        self.assertIn("INDEX MISSING", log)

    def test_directory_is_not_index(self):
        rc, log = self.run_fixture(index_directory=True)
        self.assertNotEqual(rc, 0)
        self.assertIn("INDEX MISSING", log)
        self.assertNotIn("healthy", log)

    def test_budget_warning_stays_report_only(self):
        rc, log = self.run_fixture(large=True)
        self.assertEqual(rc, 0)
        self.assertIn("OVER BUDGET", log)

    def test_child_failure_and_budget_warning(self):
        rc, log = self.run_fixture(code=7, large=True)
        self.assertEqual(rc, 7)
        self.assertIn("REBUILD FAILED", log)
        self.assertIn("OVER BUDGET", log)

    def test_unwritable_log_not_success(self):
        rc, _ = self.run_fixture(log_directory=True)
        self.assertNotEqual(rc, 0)
        self.assertIn("MAINTENANCE LOG FAILED", self.stderr)
        self.assertIn("fixture producer", self.stdout)

    def test_unwritable_log_preserves_child_failure(self):
        rc, _ = self.run_fixture(code=7, large=True, log_directory=True)
        self.assertEqual(rc, 7)
        self.assertIn("MAINTENANCE LOG FAILED", self.stderr)
        self.assertIn("REBUILD FAILED: exit 7", self.stdout)
        self.assertIn("OVER BUDGET", self.stdout)
        self.assertIn("fixture producer", self.stdout)

    @unittest.skipUnless(os.name == "nt", "an exclusive share lock is a Windows file-system behaviour")
    def test_locked_index_failure_logged(self):
        rc, log = self.run_fixture(locked=True)
        self.assertNotEqual(rc, 0)
        self.assertIn("INDEX READ FAILED", log)
        self.assertIn("fixture producer", log)
        self.assertNotIn("healthy", log)

    @unittest.skipUnless(os.name == "nt", "an exclusive share lock is a Windows file-system behaviour")
    def test_locked_index_preserves_child_failure(self):
        rc, log = self.run_fixture(code=7, locked=True)
        self.assertEqual(rc, 7)
        self.assertIn("INDEX READ FAILED", log)

    def test_missing_interpreter_not_inherited_success(self):
        rc, log = self.run_fixture(python=self.tmp / "absent-python.exe")
        self.assertNotEqual(rc, 0)
        self.assertIn("REBUILD FAILED", log)
        self.assertNotIn("healthy", log)

    def test_missing_memory_dir_is_a_failure_not_a_guess(self):
        rc, log = self.run_fixture(memory_dir=False)
        self.assertNotEqual(rc, 0)
        self.assertIn("MEMORY DIR", self.stdout + self.stderr + log)
        self.assertNotIn("fixture producer", self.stdout + log)     # nothing ran against a guessed store

    # ---- the candidates pass is report-only ------------------------------------------------------
    def test_candidates_output_is_logged(self):
        rc, log = self.run_fixture(candidates=0)
        self.assertEqual(rc, 0, self.stderr)
        self.assertIn("fixture candidates", log)
        self.assertIn("--dir", log.split("fixture candidates", 1)[1])

    def test_candidates_failure_is_logged_and_does_not_change_the_exit_code(self):
        rc, log = self.run_fixture(candidates=3)
        self.assertEqual(rc, 0, self.stderr)
        self.assertIn("candidates: FAILED exit 3", log)
        self.assertIn("healthy", log)

    def test_candidates_failure_does_not_mask_a_rebuild_failure(self):
        rc, log = self.run_fixture(code=7, candidates=3)
        self.assertEqual(rc, 7)
        self.assertIn("REBUILD FAILED: exit 7", log)
        self.assertIn("candidates: FAILED exit 3", log)

    def test_no_candidates_script_skips_the_pass(self):
        rc, log = self.run_fixture()
        self.assertEqual(rc, 0)
        self.assertIn("healthy", log)
        self.assertNotIn("candidates", log)

    def test_skip_candidates_switch(self):
        rc, log = self.run_fixture(candidates=0, extra=["-SkipCandidates"])
        self.assertEqual(rc, 0)
        self.assertIn("healthy", log)
        self.assertNotIn("fixture candidates", log)

    # ---- pass-through to the rebuild -------------------------------------------------------------
    def test_rebuild_gets_the_memory_dir_and_the_pinned_switches(self):
        tokens = self.tmp / "tokens.txt"
        tokens.write_text("alpha\n", encoding="utf-8")
        rc, log = self.run_fixture(extra=["-PinnedOnly", "-DomainTokens", "'%s'" % tokens])
        self.assertEqual(rc, 0, self.stderr)
        produced = log.split("fixture producer", 1)[1].split("|", 1)[0]
        self.assertIn("--dir", produced)
        self.assertIn(str(self.mem), produced)
        self.assertIn("--pinned-only", produced)
        self.assertIn("--domain-tokens", produced)

    def test_rebuild_refusal_on_stderr_is_reported_with_its_exit_code(self):
        # The pinned-only rebuild refuses with a message on stderr and exit 2. Stderr must reach the log and
        # must not stop the runner before it has logged and exited with the child's code.
        (self.toolkit / "rebuild_memory_index.py").write_text(
            "import sys\nsys.stderr.write('  REFUSED: fixture refusal\\n')\nsys.exit(2)\n", encoding="utf-8")
        self.log.write_text(PRIOR, encoding="utf-8")
        self.index.write_text("entry\n", encoding="utf-8")
        wrapper = self.tmp / "run.ps1"
        wrapper.write_text("& '%s' -PythonExe '%s' -ToolkitDir '%s' -MemoryDir '%s' -LogPath '%s'\nexit $LASTEXITCODE\n"
                           % (SCRIPT, sys.executable, self.toolkit, self.mem, self.log), encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_MEMORY")}
        env["CLAUDE_MEMORY_LOGS"] = str(self.tmp / "logs")
        r = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", str(wrapper)], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=120, env=env)
        log = self.log.read_text(encoding="utf-8-sig")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("REFUSED: fixture refusal", log)
        self.assertIn("REBUILD FAILED: exit 2", log)

    def test_end_to_end_with_the_real_toolkit_scripts(self):
        store = self.tmp / "store"
        store.mkdir()
        (store / "feedback_one.md").write_text(
            "---\nname: one\ndescription: a rule\nmetadata:\n  type: feedback\n---\nbody\n", encoding="utf-8")
        before = (store / "feedback_one.md").read_bytes()
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_MEMORY")}
        env["CLAUDE_MEMORY_LOGS"] = str(self.tmp / "logs")
        env["CLAUDE_CONFIG_DIR"] = str(self.tmp / "config")
        r = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", str(SCRIPT), "-PythonExe", sys.executable,
                            "-MemoryDir", str(store), "-LogPath", str(self.log), "-PinnedOnly"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        log = self.log.read_text(encoding="utf-8-sig")
        self.assertIn("mode=pinned-only", log)
        self.assertIn("healthy", log)
        self.assertIn("| candidates: ", log)
        self.assertNotIn("candidates: FAILED", log)
        self.assertTrue((store / "MEMORY.md").is_file())
        self.assertTrue((store / "MEMORY-spokes.md").is_file())
        self.assertEqual((store / "feedback_one.md").read_bytes(), before)
        self.assertTrue((self.tmp / "logs" / "memory-candidates.json").is_file())

    def test_default_run_passes_no_pinned_switches(self):
        rc, log = self.run_fixture()
        self.assertEqual(rc, 0, self.stderr)
        self.assertIn("fixture producer", log)
        self.assertNotIn("--pinned-only", log)


if __name__ == "__main__":
    unittest.main(verbosity=2)
