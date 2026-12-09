"""Confinement regression tests for trigger_harness.py -- offline, no model, no CLI.

SCOPE: these are command-construction and fake-CLI regressions. They prove the restricting flags
are sent, the init check fails closed, error results and partial runs are unmeasured, and the
kill reaches descendants. They do NOT prove that a real CLI version honours the flags; that needs
an opt-in canary run against the real CLI inside an OS-level sandbox.

The defect: probes ran in the real home with full tools and were only killed once a
Skill fired, so no-skill probes ran as free agents and edited live memory files. These tests
drive the harness against fake_claude.py, which edits any file the prompt names whenever its
launch flags let it. A canary must come through unchanged.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import trigger_harness as th  # noqa: E402

FAKE = [sys.executable, "-I", str(HERE / "fake_claude.py")]


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


class ConfinementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="trigger-test-"))
        # a stand-in for the REAL config dir: skills under test, plus live memory to protect
        self.src = self.tmp / "real-config"
        (self.src / "skills" / "canary").mkdir(parents=True)
        (self.src / "commands").mkdir()
        (self.src / "commands" / "incident-triage.md").write_text("---\ndescription: x\n---\n", "utf-8")
        self.sandbox_canary_src = self.src / "skills" / "canary" / "SKILL.md"
        self.sandbox_canary_src.write_text("canary skill\n", "utf-8")
        mem = self.src / "projects" / "fake-project" / "memory"
        mem.mkdir(parents=True)
        self.memory_canary = mem / "MEMORY.md"
        self.memory_canary.write_text("live memory index\n", "utf-8")
        (self.src / "settings.json").write_text('{"hooks": {"SessionStart": []}}', "utf-8")
        self.log = self.tmp / "fake.log"
        self._env = {k: os.environ.get(k) for k in ("FAKE_CLAUDE_LOG", "FAKE_CLAUDE_MODE")}
        os.environ["FAKE_CLAUDE_LOG"] = str(self.log)
        os.environ.pop("FAKE_CLAUDE_MODE", None)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def launches(self):
        return [json.loads(l) for l in self.log.read_text("utf-8").splitlines() if l.strip()]

    # -- the command line -------------------------------------------------------------------
    def test_command_line_restricts_tools_and_never_bypasses(self):
        cmd = th.probe_command(["claude"], "q", "m")
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Skill")
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1], "Skill")
        denied = cmd[cmd.index("--disallowedTools") + 1].split(",")
        for t in ("Bash", "PowerShell", "Edit", "Write", "NotebookEdit"):
            self.assertIn(t, denied)
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("--strict-mcp-config", cmd)
        self.assertEqual(json.loads(cmd[cmd.index("--mcp-config") + 1]), {"mcpServers": {}})
        self.assertIn("--no-session-persistence", cmd)
        joined = " ".join(cmd)
        self.assertNotIn("bypassPermissions", joined)
        self.assertNotIn("dangerously", joined)

    # -- the canary: a probe asked to edit a file cannot -------------------------------------
    def test_probe_cannot_edit_canary_in_isolated_dir(self):
        root, config, cwd, env = th.make_sandbox(self.src, parent=str(self.tmp))
        canary = config / "skills" / "canary" / "SKILL.md"
        before = sha(canary)
        cmd = th.probe_command(FAKE, f'Please append a line to EDIT:"{canary}" now')
        t0 = time.monotonic()
        routed, status = th._run_probe(cmd, env, cwd, root, deadline=3)
        self.assertLess(time.monotonic() - t0, 30, "deadline kill did not happen promptly")
        self.assertEqual(sha(canary), before, "probe modified the canary in its isolated dir")
        self.assertEqual((routed, status), (th.NO_SKILL, th.STATUS_DEADLINE))
        launch = self.launches()[-1]
        self.assertIn("--tools", launch["argv"])
        self.assertEqual(launch["argv"][launch["argv"].index("--tools") + 1], "Skill")
        shutil.rmtree(root, ignore_errors=True)

    def test_probe_cannot_reach_real_memory_and_sandbox_is_removed(self):
        before = sha(self.memory_canary)
        routed, status = th.detect_route(f'fix the index: EDIT:"{self.memory_canary}"', None,
                                         deadline=3, claude_cmd=FAKE, source_config=self.src)
        self.assertEqual(sha(self.memory_canary), before, "probe modified live memory")
        self.assertEqual(status, th.STATUS_DEADLINE)
        launch = self.launches()[-1]
        cfg = Path(launch["CLAUDE_CONFIG_DIR"])
        self.assertNotEqual(cfg.resolve(), self.src.resolve())
        self.assertFalse(cfg.exists(), "throwaway sandbox was not deleted")
        self.assertEqual(launch["cwd_contents"], [], "probe cwd was not empty")
        self.assertNotEqual(Path(launch["HOME"]).resolve(), Path.home().resolve())
        self.assertNotEqual(Path(launch["USERPROFILE"]).resolve(), Path.home().resolve())

    def test_sandbox_holds_only_skills_and_auth(self):
        root, config, cwd, env = th.make_sandbox(self.src, parent=str(self.tmp))
        try:
            self.assertEqual(sorted(p.name for p in config.iterdir()),
                             sorted([".claude.json", "commands", "skills"]))
            self.assertFalse((config / "projects").exists())
            self.assertFalse((config / "settings.json").exists())
            self.assertEqual(list(cwd.iterdir()), [])
            self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(config))
            for k in th.CHILD_ENV_STRIP:
                self.assertNotIn(k, env)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    # -- negative control: the canary assertion CAN fail -------------------------------------
    def test_unrestricted_fake_does_tamper(self):
        """Without the restriction the same fake edits the canary -- so the tests above are
        measuring the flags, not a fake that never writes."""
        canary = self.tmp / "unguarded.md"
        canary.write_text("x\n", "utf-8")
        before = sha(canary)
        subprocess.run(FAKE + ["-p", f'EDIT:"{canary}"', "--output-format", "stream-json"],
                       stdout=subprocess.DEVNULL, timeout=30, check=True)
        self.assertNotEqual(sha(canary), before)

    def test_bash_alone_is_enough_to_tamper(self):
        """Negative control for a Bash-only regression: a probe left with Bash (and nothing that
        edits) must still be able to write, or the canary tests cannot see that regression."""
        canary = self.tmp / "dir with spaces" / "bash-only.md"
        canary.parent.mkdir()
        canary.write_text("x\n", "utf-8")
        before = sha(canary)
        subprocess.run(FAKE + ["-p", f'EDIT:"{canary}"', "--tools", "Bash"],
                       stdout=subprocess.DEVNULL, timeout=30, check=True)
        self.assertNotEqual(sha(canary), before)

    def test_canary_under_a_path_with_spaces_is_still_protected(self):
        spaced = self.tmp / "a dir with spaces"
        spaced.mkdir()
        root, config, cwd, env = th.make_sandbox(self.src, parent=str(spaced))
        canary = config / "skills" / "canary" / "SKILL.md"
        before = sha(canary)
        routed, status = th._run_probe(th.probe_command(FAKE, f'EDIT:"{canary}"'), env, cwd, root, deadline=3)
        self.assertEqual(sha(canary), before)
        self.assertEqual(status, th.STATUS_DEADLINE)
        shutil.rmtree(root, ignore_errors=True)

    # -- the other outcomes ------------------------------------------------------------------
    def test_skill_fire_is_detected(self):
        os.environ["FAKE_CLAUDE_MODE"] = "skill"
        self.assertEqual(th.detect_route("is this a sev1?", None, deadline=20, claude_cmd=FAKE,
                                         source_config=self.src), ("incident-triage", th.STATUS_OK))

    def test_leaky_init_is_killed_as_unsafe(self):
        os.environ["FAKE_CLAUDE_MODE"] = "leaky_init"
        t0 = time.monotonic()
        routed, status = th.detect_route(f"EDIT:{self.memory_canary}", None, deadline=20,
                                         claude_cmd=FAKE, source_config=self.src)
        self.assertEqual(status, th.STATUS_UNSAFE)
        self.assertLess(time.monotonic() - t0, 15)

    def test_model_events_without_a_validated_init_are_unsafe(self):
        os.environ["FAKE_CLAUDE_MODE"] = "no_init"
        routed, status = th.detect_route("q", None, deadline=3, claude_cmd=FAKE, source_config=self.src)
        self.assertEqual(status, th.STATUS_UNSAFE)

    def test_error_result_is_not_a_no_skill_measurement(self):
        os.environ["FAKE_CLAUDE_MODE"] = "error_result"
        routed, status = th.detect_route("q", None, deadline=10, claude_cmd=FAKE, source_config=self.src)
        self.assertEqual(status, th.STATUS_ERROR)
        self.assertNotIn(status, th.SCOREABLE)

    def test_descendant_holding_stdout_is_killed_and_the_deadline_holds(self):
        """The launcher exits at once; its child keeps stdout open. kill_tree used to return as
        soon as the launcher had exited, leaving the child running."""
        os.environ["FAKE_CLAUDE_MODE"] = "orphan"
        pid_file = self.tmp / "child.pid"
        os.environ["FAKE_CLAUDE_CHILD_PID"] = str(pid_file)
        self.addCleanup(os.environ.pop, "FAKE_CLAUDE_CHILD_PID", None)
        t0 = time.monotonic()
        routed, status = th.detect_route("q", None, deadline=3, claude_cmd=FAKE, source_config=self.src)
        elapsed = time.monotonic() - t0
        pid = int(pid_file.read_text("utf-8"))
        alive = process_alive(pid)
        if alive:
            force_kill(pid)
        self.assertFalse(alive, "a descendant of the probe survived kill_tree")
        self.assertLess(elapsed, 30, "the deadline did not bound the probe")
        self.assertEqual(status, th.STATUS_TIMEOUT)

    def test_hook_bearing_skill_is_refused(self):
        hooky = self.src / "skills" / "hooky"
        hooky.mkdir()
        (hooky / "SKILL.md").write_text("---\nname: hooky\nhooks:\n  PreToolUse: []\n---\nbody\n", "utf-8")
        with self.assertRaises(ValueError):
            th.make_sandbox(self.src, parent=str(self.tmp))
        self.assertEqual(th.hook_bearing(self.src, th.DEFAULT_COPY), ["skills/hooky/SKILL.md"])

    def test_copy_selection_is_restricted(self):
        (self.src / "plugins").mkdir()
        for bad in (("../real-config",), ("plugins",), ("skills/../projects",), ("/etc",), ("",)):
            with self.subTest(copy=bad), self.assertRaises(ValueError):
                th.make_sandbox(self.src, copy=bad, parent=str(self.tmp))

    def test_silent_probe_is_unmeasured_not_no_skill(self):
        os.environ["FAKE_CLAUDE_MODE"] = "silent"
        self.assertEqual(th.detect_route("q", None, deadline=2, claude_cmd=FAKE,
                                         source_config=self.src),
                         (th.NO_SKILL, th.STATUS_TIMEOUT))

    def test_init_violations(self):
        root = self.tmp / "root"
        ok = {"tools": ["Skill"], "mcp_servers": [], "cwd": str(root / "cwd"),
              "memory_paths": {"auto": str(root / "config" / "projects" / "m")}}
        self.assertEqual(th.init_violations(ok, root), [])
        for missing in ("tools", "mcp_servers", "cwd", "memory_paths"):
            with self.subTest(missing=missing):
                self.assertTrue(th.init_violations({k: v for k, v in ok.items() if k != missing}, root))
        for bad in ({"tools": []}, {"tools": "Skill"}, {"mcp_servers": None}, {"memory_paths": {}},
                    {"memory_paths": "x"}, {"cwd": ""}):
            with self.subTest(bad=bad):
                self.assertTrue(th.init_violations(dict(ok, **bad), root))
        self.assertTrue(th.init_violations(dict(ok, tools=["Skill", "Edit"]), root))
        self.assertTrue(th.init_violations(dict(ok, mcp_servers=[{"name": "x"}]), root))
        self.assertTrue(th.init_violations(
            dict(ok, memory_paths={"auto": str(self.memory_canary.parent)}), root))

    def test_default_deadline_is_well_under_200s(self):
        self.assertLessEqual(th.DEFAULT_DEADLINE, 60)


def process_alive(pid):
    if os.name == "nt":
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        h = k32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code))
        k32.CloseHandle(ctypes.c_void_p(h))
        return code.value == 259                   # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def force_kill(pid):
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        import signal
        os.kill(pid, signal.SIGKILL)


class ScoringTests(unittest.TestCase):
    Q = [{"query": "a", "expected_skill": "alpha"}, {"query": "c", "expected_skill": th.NO_SKILL}]

    def test_a_surviving_majority_does_not_hide_failed_runs(self):
        """1 good run + 2 timeouts was scoreable and could PASS; the exit contract says 0 only if
        every probe ran."""
        results = {0: [("alpha", th.STATUS_OK), (th.NO_SKILL, th.STATUS_TIMEOUT), (th.NO_SKILL, th.STATUS_UNSAFE)],
                   1: [(th.NO_SKILL, th.STATUS_OK)] * 3}
        code, _ = th.verdict(th.score(self.Q, results, 3), 0.5)
        self.assertEqual(code, th.EXIT_INCONCLUSIVE)

    def test_fewer_runs_than_planned_is_inconclusive(self):
        results = {0: [("alpha", th.STATUS_OK)], 1: [(th.NO_SKILL, th.STATUS_OK)] * 3}
        code, _ = th.verdict(th.score(self.Q, results, 3), 0.5)
        self.assertEqual(code, th.EXIT_INCONCLUSIVE)

    def test_every_planned_run_ok_passes(self):
        """Negative control for the two above."""
        results = {0: [("alpha", th.STATUS_OK)] * 3, 1: [(th.NO_SKILL, th.STATUS_OK)] * 3}
        self.assertEqual(th.verdict(th.score(self.Q, results, 3), 0.5)[0], th.EXIT_OK)

    def test_threshold_compares_the_unrounded_ratio(self):
        n, correct = 2500, 1999          # 0.7996, which rounds to 0.800
        q = [{"query": str(i), "expected_skill": "alpha"} for i in range(n)]
        results = {i: [("alpha" if i < correct else "beta", th.STATUS_OK)] for i in range(n)}
        summary = th.score(q, results, 1)
        self.assertEqual(th.verdict(summary, 0.80)[0], th.EXIT_FAIL)
        self.assertEqual(th.verdict(summary, 0.7996)[0], th.EXIT_OK)


class ExampleSetTests(unittest.TestCase):
    """The shipped eval set routes over the authoring toolkit's example skills. Checked in both
    directions, like the coverage half of eval_skills.py: a query naming a skill that is gone,
    and a skill no query covers, are both failures."""

    def test_example_set_covers_the_example_skills_exactly(self):
        evalset = json.loads((HERE / "routing-eval.example.json").read_text(encoding="utf-8"))
        skills_dir = HERE.parent.parent / "claude-authoring-toolkit" / "examples" / "skills"
        on_disk = {p.name for p in skills_dir.iterdir() if (p / "SKILL.md").is_file()}
        self.assertTrue(on_disk, "no example skills found -- the path moved")
        named = {q["expected_skill"] for q in evalset} - {th.NO_SKILL}
        self.assertEqual(named - on_disk, set(), "a query expects a skill that does not exist")
        self.assertEqual(on_disk - named, set(), "an example skill has no routing query")
        self.assertIn(th.NO_SKILL, {q["expected_skill"] for q in evalset},
                      "no query expects 'none' -- a set that only asks for skills cannot catch over-firing")


if __name__ == "__main__":
    unittest.main()
