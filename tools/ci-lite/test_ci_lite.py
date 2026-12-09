"""Tests for ci_lite. Standard library only: `python -m unittest discover -s tools/ci-lite`."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import ci_lite as cl

CONFIG = """
[settings]
budget_seconds = 30
test_command = "{py} -c \\"import sys; sys.exit(0)\\" {paths}"

[wide]
globs = ["pyproject.toml", "tools/**"]

[[rule]]
match = 'skills/([^/]+)/(?:scripts|src)/.*\\.py'
tests = ["skills/{0}/tests"]
"""


def _cfg(tmp: Path, extra: str = "", fail: bool = False) -> Path:
    py = Path(sys.executable).as_posix()
    body = CONFIG.replace("{py}", py)
    if fail:
        body = body.replace("sys.exit(0)", "sys.exit(3)")
    p = tmp / ".ci-lite.toml"
    p.write_text(body + extra, encoding="utf-8")
    return p


def _repo(tmp: Path) -> None:
    def g(*a):
        subprocess.run(["git", *a], cwd=tmp, check=True, capture_output=True)

    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@example.org")
    g("config", "user.name", "t")
    (tmp / "skills/alpha/scripts").mkdir(parents=True)
    (tmp / "skills/alpha/tests").mkdir(parents=True)
    (tmp / "skills/beta/scripts").mkdir(parents=True)  # no tests dir: mapped-but-missing
    (tmp / "skills/alpha/scripts/a.py").write_text("x=1\n")
    (tmp / "skills/beta/scripts/b.py").write_text("x=1\n")
    (tmp / "pyproject.toml").write_text("[project]\n")
    g("add", "-A")
    g("commit", "-q", "-m", "init")


class Classification(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        _repo(self.tmp)
        self.cfg = cl.load_config(_cfg(self.tmp))

    def test_script_edit_maps_to_that_skills_tests_only(self):
        p = cl.build_plan(self.cfg, ["skills/alpha/scripts/a.py"], self.tmp)
        self.assertEqual(p.test_paths, ["skills/alpha/tests"])
        self.assertEqual(p.wide, [])

    def test_shared_file_is_too_wide(self):
        p = cl.build_plan(self.cfg, ["pyproject.toml", "skills/alpha/scripts/a.py"], self.tmp)
        self.assertEqual(p.wide, ["pyproject.toml"])

    def test_mapped_but_absent_is_reported_not_dropped(self):
        p = cl.build_plan(self.cfg, ["skills/beta/scripts/b.py"], self.tmp)
        self.assertEqual(p.test_paths, [])
        self.assertEqual(p.missing_tests, ["skills/beta/tests"])

    def test_unmapped_file_is_reported(self):
        p = cl.build_plan(self.cfg, ["README.md"], self.tmp)
        self.assertEqual(p.unmapped, ["README.md"])

    def test_two_files_one_skill_dedupe(self):
        (self.tmp / "skills/alpha/scripts/c.py").write_text("x=2\n")
        p = cl.build_plan(
            self.cfg,
            ["skills/alpha/scripts/a.py", "skills/alpha/scripts/c.py"],
            self.tmp,
        )
        self.assertEqual(p.test_paths, ["skills/alpha/tests"])

    def test_glob_double_star(self):
        self.assertTrue(cl.glob_match("tools/ci/x.py", "tools/**"))
        self.assertTrue(cl.glob_match("a/b/c.py", "*.py"))
        self.assertFalse(cl.glob_match("tools2/x.py", "tools/**"))

    def test_file_covered_only_by_a_check_is_not_unmapped(self):
        extra = '[[check]]\nglob = "*.md"\ncommand = "true"\n'
        cfg = cl.load_config(_cfg(self.tmp, "\n" + extra))
        p = cl.build_plan(cfg, ["README.md", "other.txt"], self.tmp)
        self.assertEqual(p.unmapped, ["other.txt"])


class Config(unittest.TestCase):
    def test_missing_config_is_an_error_not_a_pass(self):
        with self.assertRaises(cl.ConfigError):
            cl.load_config(Path(tempfile.mkdtemp()) / ".ci-lite.toml")

    def test_rule_without_tests_is_an_error(self):
        tmp = Path(tempfile.mkdtemp())
        _cfg(tmp, '\n[[rule]]\nmatch = "x"\n')
        with self.assertRaises(cl.ConfigError):
            cl.load_config(tmp / ".ci-lite.toml")

    def test_bad_regex_is_an_error(self):
        tmp = Path(tempfile.mkdtemp())
        _cfg(tmp, '\n[[rule]]\nmatch = "("\ntests = ["t"]\n')
        with self.assertRaises(cl.ConfigError):
            cl.load_config(tmp / ".ci-lite.toml")


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        _repo(self.tmp)
        self.old = os.getcwd()
        os.chdir(self.tmp)

    def tearDown(self):
        os.chdir(self.old)

    def _run(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cl.main(list(args))
        return rc, out.getvalue()

    def test_pass(self):
        _cfg(self.tmp)
        rc, out = self._run("--files", "skills/alpha/scripts/a.py")
        self.assertEqual(rc, 0, out)
        self.assertIn("ok   tests skills/alpha/tests", out)

    def test_failing_tests_exit_1(self):
        _cfg(self.tmp, fail=True)
        rc, out = self._run("--files", "skills/alpha/scripts/a.py")
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL tests", out)

    def test_too_wide_runs_no_tests_and_says_so(self):
        _cfg(self.tmp, fail=True)  # would fail if tests ran
        rc, out = self._run("--files", "pyproject.toml")
        self.assertEqual(rc, 0, out)
        self.assertIn("NOT RUN", out)
        self.assertIn("full suite runs on GitHub", out)
        self.assertNotIn("tests skills", out)

    def test_strict_turns_not_run_into_exit_2(self):
        _cfg(self.tmp)
        rc, _ = self._run("--strict", "--files", "pyproject.toml")
        self.assertEqual(rc, 2)

    def test_list_tests_prints_only_paths_and_nothing_when_wide(self):
        _cfg(self.tmp)
        rc, out = self._run("--list-tests", "--files", "skills/alpha/scripts/a.py")
        self.assertEqual((rc, out.strip()), (0, "skills/alpha/tests"))
        rc, out = self._run(
            "--list-tests", "--files", "pyproject.toml", "skills/alpha/scripts/a.py"
        )
        self.assertEqual(out.strip(), "")

    def test_git_discovers_uncommitted_and_untracked(self):
        _cfg(self.tmp)
        (self.tmp / "skills/alpha/scripts/a.py").write_text("x=2\n")
        (self.tmp / "skills/alpha/scripts/new.py").write_text("x=3\n")
        files, _ = cl.changed_files(
            self.tmp, "origin/main"
        )  # origin/main absent: falls back, says so
        self.assertIn("skills/alpha/scripts/a.py", files)
        self.assertIn("skills/alpha/scripts/new.py", files)

    def test_git_diff_ignores_submodules(self):
        # A worktree with an uninitialised submodule makes a plain `git diff` abort; ci-lite must
        # never depend on submodule state, so every diff call carries the flag.
        calls = []
        real = cl._git

        def spy(root, *args):
            calls.append(args)
            return real(root, *args)

        cl._git = spy
        try:
            cl.changed_files(self.tmp, "origin/main")
        finally:
            cl._git = real
        diffs = [c for c in calls if c[0] == "diff"]
        self.assertTrue(diffs)
        for c in diffs:
            self.assertIn("--ignore-submodules=all", c)

    def test_budget_exhaustion_is_reported(self):
        _cfg(self.tmp)
        cfg = self.tmp / ".ci-lite.toml"
        cfg.write_text(cfg.read_text().replace("budget_seconds = 30", "budget_seconds = 0"))
        rc, out = self._run("--files", "skills/alpha/scripts/a.py")
        self.assertEqual(rc, 0, out)
        self.assertIn("budget 0s spent", out)

    def test_a_test_run_killed_at_the_budget_is_not_run_not_failed(self):
        _cfg(self.tmp)
        cfg = self.tmp / ".ci-lite.toml"
        cfg.write_text(
            cfg.read_text()
            .replace("budget_seconds = 30", "budget_seconds = 2")
            .replace("sys.exit(0)", "import time; time.sleep(60)")
        )
        rc, out = self._run("--files", "skills/alpha/scripts/a.py")
        self.assertEqual(rc, 0, out)
        self.assertIn("result unknown", out)
        self.assertNotIn("FAIL", out)


class Timeout(unittest.TestCase):
    def test_grandchild_holding_the_pipe_cannot_outlive_the_budget(self):
        # Parent spawns a long-lived grandchild that inherits stdout, then exits: the shape that
        # made `uv run pytest` hang past the budget under subprocess.run(timeout=...).
        code = (
            "import subprocess,sys,time;"
            "subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
            "time.sleep(60)"
        )
        import time as _t

        t0 = _t.monotonic()
        rc, out, killed = cl.run([sys.executable, "-c", code], Path.cwd(), 2)
        self.assertTrue(killed)
        self.assertLess(_t.monotonic() - t0, 20)
        self.assertIn("timed out", out)


def _write(tmp: Path, body: str) -> Path:
    p = tmp / ".ci-lite.toml"
    p.write_text(body.replace("{py}", Path(sys.executable).as_posix()), encoding="utf-8")
    return p


def _state(tmp: Path) -> Path:
    return tmp / ".git" / "ci-lite"


class _E2E(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        _repo(self.tmp)
        self.old = os.getcwd()
        os.chdir(self.tmp)

    def tearDown(self):
        os.chdir(self.old)

    def _run(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cl.main(list(args))
        return rc, out.getvalue() + err.getvalue()


SCHEMA2 = """
[settings]
schema = 2
budget_seconds = 30
test_command = "{py} -c \\"import sys; print(sys.argv[1:])\\" {paths}"

[exclude]
globs = ["**/*.md", "docs/**"]

[[rule]]
match = 'skills/([^/]+)/(?:scripts|src)/.*\\.py'
tests = ["skills/{0}/tests"]
exclude = 'skills/[^/]+/scripts/fixtures/.*'
"""


class SchemaTwo(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        _repo(self.tmp)
        (self.tmp / "skills/beta/tests").mkdir(parents=True)

    def test_schema_2_defaults(self):
        cfg = cl.load_config(_write(self.tmp, "[settings]\nschema = 2\n"))
        self.assertEqual(
            (cfg.base, cfg.budget_seconds, cfg.test_batch, cfg.include_untracked),
            ("auto", 90, True, False),
        )
        self.assertIn("pytest", cfg.test_command)

    def test_schema_1_keeps_v1_defaults(self):
        cfg = cl.load_config(_write(self.tmp, "[settings]\nbase = 'origin/main'\n"))
        self.assertEqual(
            (cfg.schema, cfg.budget_seconds, cfg.test_batch, cfg.include_untracked),
            (1, 120, False, True),
        )

    def test_unknown_schema_is_a_config_error(self):
        with self.assertRaises(cl.ConfigError):
            cl.load_config(_write(self.tmp, "[settings]\nschema = 3\n"))

    def test_exclude_globs_are_neither_unmapped_nor_tested(self):
        cfg = cl.load_config(_write(self.tmp, SCHEMA2))
        p = cl.build_plan(cfg, ["README.md", "docs/x.txt", "other.txt"], self.tmp)
        self.assertEqual(p.unmapped, ["other.txt"])
        self.assertEqual(p.excluded, ["README.md", "docs/x.txt"])

    def test_rule_exclude_narrows_a_rule(self):
        cfg = cl.load_config(_write(self.tmp, SCHEMA2))
        p = cl.build_plan(cfg, ["skills/alpha/scripts/fixtures/f.py"], self.tmp)
        self.assertEqual(p.test_paths, [])
        self.assertEqual(p.unmapped, ["skills/alpha/scripts/fixtures/f.py"])

    def test_check_glob_list_and_exclude(self):
        body = SCHEMA2 + (
            '\n[[check]]\nglob = ["*.py", "*.toml"]\nexclude = "skills/beta/**"\n'
            'command = "lint {files}"\n'
        )
        cfg = cl.load_config(_write(self.tmp, body))
        changed = ["skills/alpha/scripts/a.py", "skills/beta/scripts/b.py", "pyproject.toml"]
        p = cl.build_plan(cfg, changed, self.tmp)
        self.assertEqual(p.check_runs[0].files, ["skills/alpha/scripts/a.py", "pyproject.toml"])

    def test_bad_glob_type_and_bad_cost_are_config_errors(self):
        for extra in ('glob = 3\ncommand = "x"', 'glob = "*"\ncommand = "x"\ncost_s = "slow"'):
            with self.assertRaises(cl.ConfigError):
                cl.load_config(_write(self.tmp, SCHEMA2 + "\n[[check]]\n" + extra + "\n"))

    def test_template_group_out_of_range_is_a_config_error(self):
        with self.assertRaises(cl.ConfigError):
            cl.load_config(_write(self.tmp, "[[rule]]\nmatch = 'a/(.*)'\ntests = ['{1}']\n"))

    def test_identical_expanded_commands_run_once(self):
        body = SCHEMA2 + (
            '\n[[check]]\nglob = "skills/**"\ncommand = "guard"\n'
            '\n[[check]]\nglob = "*.toml"\ncommand = "guard"\n'
            '\n[[check]]\nglob = "*.toml"\ncommand = "other {files}"\n'
        )
        cfg = cl.load_config(_write(self.tmp, body))
        p = cl.build_plan(cfg, ["skills/alpha/scripts/a.py", "pyproject.toml"], self.tmp)
        self.assertEqual([c.argv for c in p.check_runs], [["guard"], ["other", "pyproject.toml"]])
        self.assertEqual(p.deduped, ["guard"])
        self.assertEqual(p.check_runs[0].files, ["skills/alpha/scripts/a.py", "pyproject.toml"])

    def test_resolve_base_auto(self):
        self.assertEqual(cl.resolve_base(self.tmp, "origin/x"), "origin/x")
        self.assertEqual(cl.resolve_base(self.tmp, "auto"), "origin/HEAD")
        subprocess.run(
            ["git", "update-ref", "refs/remotes/origin/master", "HEAD"], cwd=self.tmp, check=True
        )
        self.assertEqual(cl.resolve_base(self.tmp, "auto"), "origin/master")
        subprocess.run(
            ["git", "update-ref", "refs/remotes/origin/trunk", "HEAD"], cwd=self.tmp, check=True
        )
        subprocess.run(
            ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk"],
            cwd=self.tmp,
            check=True,
        )
        self.assertEqual(cl.resolve_base(self.tmp, "auto"), "origin/trunk")

    def test_base_from_pr_defaults_by_schema_and_must_be_bool(self):
        self.assertFalse(cl.load_config(_write(self.tmp, "[settings]\n")).base_from_pr)
        self.assertTrue(cl.load_config(_write(self.tmp, "[settings]\nschema = 2\n")).base_from_pr)
        cfg = cl.load_config(_write(self.tmp, "[settings]\nbase_from_pr = true\n"))
        self.assertTrue(cfg.base_from_pr)
        self.assertEqual(cfg.unknown_keys, [])
        with self.assertRaises(cl.ConfigError):
            cl.load_config(_write(self.tmp, "[settings]\nbase_from_pr = 'yes'\n"))

    def test_untracked_and_dirty_excluded_when_asked(self):
        (self.tmp / "skills/alpha/scripts/a.py").write_text("x=2\n")
        (self.tmp / "skills/alpha/scripts/new.py").write_text("x=3\n")
        files, _ = cl.changed_files(self.tmp, "HEAD", include_untracked=False)
        self.assertEqual(files, [])
        files, _ = cl.changed_files(self.tmp, "HEAD", include_untracked=True)
        self.assertEqual(files, ["skills/alpha/scripts/a.py", "skills/alpha/scripts/new.py"])


class Batching(_E2E):
    def test_one_invocation_for_all_paths(self):
        (self.tmp / "skills/beta/tests").mkdir(parents=True)
        _write(self.tmp, SCHEMA2)
        rc, out = self._run("--files", "skills/alpha/scripts/a.py", "skills/beta/scripts/b.py")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("ok   tests"), 1, out)
        self.assertIn("ok   tests skills/alpha/tests skills/beta/tests", out)

    def test_schema_1_still_runs_one_invocation_per_path(self):
        (self.tmp / "skills/beta/tests").mkdir(parents=True)
        _cfg(self.tmp)
        rc, out = self._run("--files", "skills/alpha/scripts/a.py", "skills/beta/scripts/b.py")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("ok   tests"), 2, out)


class Queue(_E2E):
    def test_cheapest_first_unknown_last(self):
        _write(
            self.tmp,
            SCHEMA2
            + '\n[[check]]\nglob = "*.py"\ncommand = "{py} -c \\"print(1)\\""\ncost_s = 9\n'
            + '\n[[check]]\nglob = "*.py"\ncommand = "{py} -c \\"print(2)\\""\ncost_s = 1\n',
        )
        cfg = cl.load_config(self.tmp / ".ci-lite.toml")
        plan = cl.build_plan(cfg, ["skills/alpha/scripts/a.py"], self.tmp)
        jobs = cl.build_jobs(cfg, plan, {})
        self.assertEqual([j.est for j in jobs], [1.0, 9.0, None])  # tests: no estimate yet
        jobs = cl.build_jobs(cfg, plan, {"tests skills/alpha/tests": {"ema": 0.5, "n": 1}})
        self.assertEqual([j.kind for j in jobs], ["tests", "check", "check"])

    def test_ema_is_recorded_per_run(self):
        _write(self.tmp, SCHEMA2)
        rc, out = self._run("--files", "skills/alpha/scripts/a.py")
        self.assertEqual(rc, 0, out)
        t = json.loads((_state(self.tmp) / "timings.json").read_text())
        self.assertIn("tests skills/alpha/tests", t)
        cl.record_timing(t, "k", 10.0)
        cl.record_timing(t, "k", 20.0)
        self.assertAlmostEqual(t["k"]["ema"], 13.0)
        cl.record_timing(t, "k", 50.0, lower_bound=True)
        self.assertEqual(t["k"]["ema"], 50.0)

    def test_estimate_over_remaining_budget_is_skipped_before_start(self):
        _write(
            self.tmp,
            SCHEMA2
            + '\n[[check]]\nglob = "*.py"\ncommand = "{py} -c \\"import sys; sys.exit(1)\\""\n'
            + "cost_s = 1000\n",
        )
        rc, out = self._run("--files", "skills/alpha/scripts/a.py")
        self.assertEqual(rc, 0, out)  # it would have failed: it must not have started
        self.assertIn("skipped before start: estimated 1000s", out)
        self.assertNotIn("FAIL", out)
        rc, _ = self._run("--strict", "--files", "skills/alpha/scripts/a.py")
        self.assertEqual(rc, 2)


class ExitContract(_E2E):
    def test_rc_124_from_the_command_itself_is_a_failure_not_a_kill(self):
        _cfg(self.tmp)
        cfg = self.tmp / ".ci-lite.toml"
        cfg.write_text(cfg.read_text().replace("sys.exit(0)", "sys.exit(124)"))
        rc, out = self._run("--files", "skills/alpha/scripts/a.py")
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL tests", out)
        self.assertNotIn("result unknown", out)

    def test_kill_is_partial_under_strict_and_logged(self):
        _cfg(self.tmp)
        cfg = self.tmp / ".ci-lite.toml"
        cfg.write_text(
            cfg.read_text()
            .replace("budget_seconds = 30", "budget_seconds = 2")
            .replace("sys.exit(0)", "import time; time.sleep(60)")
        )
        rc, out = self._run("--strict", "--files", "skills/alpha/scripts/a.py")
        self.assertEqual(rc, 2, out)
        rec = json.loads((_state(self.tmp) / "runs.jsonl").read_text().splitlines()[-1])
        self.assertTrue(rec["killed"])
        self.assertEqual(rec["outcome"], "partial")

    def _fake_pytest(self, code: int) -> None:
        # `python bin/pytest`: is_pytest keys on the program name, so this IS pytest to it.
        d = self.tmp / "bin"
        d.mkdir(exist_ok=True)
        (d / "pytest").write_text(f"import sys; sys.exit({code})\n")
        _write(
            self.tmp,
            '[settings]\nschema = 2\ntest_command = "{py} bin/pytest {paths}"\n'
            "[[rule]]\nmatch = 'skills/([^/]+)/scripts/.*'\ntests = ['skills/{0}/tests']\n",
        )

    def test_is_pytest(self):
        self.assertTrue(cl.is_pytest(["python", "-m", "pytest", "-q"]))
        self.assertTrue(cl.is_pytest(["uv", "run", "pytest"]))
        self.assertTrue(cl.is_pytest(["C:\\venv\\Scripts\\pytest.exe"]))
        self.assertTrue(cl.is_pytest(["python", "bin/pytest", "x"]))
        self.assertFalse(cl.is_pytest(["python", "-m", "unittest"]))

    def test_pytest_exit_5_is_not_run_collected_0(self):
        self._fake_pytest(5)
        rc, out = self._run("--files", "skills/alpha/scripts/a.py")
        self.assertEqual(rc, 0, out)
        self.assertIn("collected 0", out)
        self.assertNotIn("FAIL", out)
        rc, out = self._run("--strict", "--files", "skills/alpha/scripts/a.py")
        self.assertEqual(rc, 2, out)

    def test_pytest_exit_3_and_4_are_tool_errors(self):
        for code in (3, 4):
            self._fake_pytest(code)
            rc, out = self._run("--files", "skills/alpha/scripts/a.py")
            self.assertEqual(rc, 3, out)
            self.assertIn("pytest internal/usage error", out)

    def test_exit_3_from_a_non_pytest_command_is_a_failure(self):
        _cfg(self.tmp, fail=True)  # sys.exit(3) via python -c: not pytest
        rc, out = self._run("--files", "skills/alpha/scripts/a.py")
        self.assertEqual(rc, 1, out)

    def test_command_not_found_is_exit_3(self):
        _write(
            self.tmp,
            '[settings]\nschema = 2\n[[check]]\nglob = "*.py"\n'
            'command = "definitely-not-a-real-binary-ci-lite {files}"\n',
        )
        rc, out = self._run("--files", "skills/alpha/scripts/a.py")
        self.assertEqual(rc, 3, out)
        self.assertIn("command not found", out)

    def test_real_failure_outranks_tool_error(self):
        _write(
            self.tmp,
            '[settings]\nschema = 2\n'
            '[[check]]\nglob = "*.py"\ncommand = "definitely-not-a-real-binary-ci-lite"\n'
            '[[check]]\nglob = "*.py"\ncommand = "{py} -c \\"import sys; sys.exit(1)\\""\n',
        )
        rc, out = self._run("--files", "skills/alpha/scripts/a.py")
        self.assertEqual(rc, 1, out)

    def test_config_error_is_exit_3(self):
        _write(self.tmp, "[settings\n")
        rc, out = self._run("--files", "x")
        self.assertEqual(rc, 3, out)
        self.assertIn("CONFIG/GIT ERROR", out)

    def test_missing_config_is_exit_3(self):
        rc, out = self._run("--files", "x")
        self.assertEqual(rc, 3, out)

    def test_git_error_is_exit_3(self):
        _cfg(self.tmp)
        os.chdir(tempfile.mkdtemp())  # not a repository
        rc, out = self._run("--config", str(self.tmp / ".ci-lite.toml"), "--files", "x")
        self.assertEqual(rc, 3, out)

    def test_bad_flag_is_exit_3_not_argparse_2(self):
        rc, _ = self._run("--no-such-flag")
        self.assertEqual(rc, 3)

    def test_no_abbreviated_flags(self):
        _cfg(self.tmp)
        rc, _ = self._run("--dry", "--files", "skills/alpha/scripts/a.py")
        self.assertEqual(rc, 3)
        self.assertIn("allow_abbrev=False", Path(cl.__file__).read_text(encoding="utf-8"))

    def test_version_lists_capabilities(self):
        rc, out = self._run("--version")
        self.assertEqual(rc, 0)
        self.assertEqual(cl.CI_LITE_VERSION, "2.1.0")
        self.assertIn("2.1.0", out)
        for cap in ("strict", "partial-exit", "lint-config", "telemetry", "pr-base"):
            self.assertIn(cap, out.split())


class Telemetry(_E2E):
    def test_one_jsonl_line_per_run(self):
        _cfg(self.tmp)
        self._run("--files", "skills/alpha/scripts/a.py")
        self._run("--files", "skills/alpha/scripts/a.py", "README.md")
        lines = (_state(self.tmp) / "runs.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 2)
        rec = json.loads(lines[1])
        for k in (
            "ts", "head", "n_changed", "mapped_pct", "wide", "seconds", "outcome", "killed",
            "not_run",
        ):
            self.assertIn(k, rec)
        self.assertEqual(
            (rec["n_changed"], rec["mapped_pct"], rec["outcome"]), (2, 50.0, "partial")
        )
        self.assertEqual(json.loads(lines[0])["outcome"], "pass")

    def test_dry_run_writes_nothing(self):
        _cfg(self.tmp)
        self._run("--dry-run", "--files", "skills/alpha/scripts/a.py")
        self.assertFalse((_state(self.tmp) / "runs.jsonl").exists())


class LintConfig(_E2E):
    def test_findings(self):
        wf = self.tmp / ".github/workflows"
        wf.mkdir(parents=True)
        (wf / "ci.yml").write_text("steps:\n  - run: python tools/guard.py\n")
        _write(
            self.tmp,
            "[settings]\nschema = 2\nbudget_seconds = 300\ntypo_key = 1\n"
            "[[rule]]\nmatch = 'skills/([^/]+)/scripts/.*'\ntests = ['skills/{0}/tests']\n"
            "[[rule]]\nmatch = 'nowhere/.*'\ntests = ['t']\n"
            '[[check]]\nglob = "*.py"\ncommand = "python tools/guard.py {files}"\n'
            '[[check]]\nglob = "*.py"\ncommand = "ruff check {files}"\n'
            '[[check]]\nglob = "*.py"\ncommand = "local-thing"\nlocal_only = true\n'
            '[[check]]\nglob = "*.rs"\ncommand = "python tools/guard.py"\n',
        )
        rc, out = self._run("--lint-config")
        self.assertEqual(rc, 1, out)
        self.assertIn("unknown key (typo?): settings.typo_key", out)
        self.assertIn("exceeds the contract maximum", out)
        self.assertIn("test path that does not exist: skills/beta/tests", out)
        self.assertNotIn("does not exist: skills/alpha/tests", out)
        self.assertIn("'nowhere/.*') can never match", out)
        self.assertIn("'ruff check {files}') is not in any .github/workflows", out)
        self.assertNotIn("'python tools/guard.py {files}') is not in", out)
        self.assertNotIn("local-thing", out)
        self.assertIn("can never fire", out)

    def test_clean_config_exit_0(self):
        _cfg(self.tmp)
        rc, out = self._run("--lint-config")
        self.assertEqual(rc, 1, out)  # skills/beta has no tests dir: a real finding
        (self.tmp / "skills/beta/tests").mkdir()
        rc, out = self._run("--lint-config")
        self.assertEqual(rc, 0, out)


class BackwardCompat(_E2E):
    # Shape of a live schema-1 config: no schema key, check-only, the same command twice.
    SCHEMA1 = """
[settings]
base = "origin/main"
budget_seconds = 120

[[check]]
glob = "skills/**"
command = "{py} -c \\"print('a')\\""

[[check]]
glob = "*.toml"
command = "{py} -c \\"print('a')\\""
"""

    def test_schema_1_check_only_config_parses_dry_runs_and_runs(self):
        _write(self.tmp, self.SCHEMA1)
        rc, out = self._run("--dry-run", "--files", "skills/alpha/scripts/a.py", "pyproject.toml")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("would check"), 1, out)
        rc, out = self._run("--files", "skills/alpha/scripts/a.py", "pyproject.toml")
        self.assertEqual(rc, 0, out)
        self.assertIn("ok   ", out)


class PrBase(unittest.TestCase):
    """A branch is diffed against its PR's base, else a differently-named upstream, else
    settings.base. Layout: main (1 file) -> r8/dev (+3 files) -> feature (+1 file)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        _repo(self.tmp)
        self.g("remote", "add", "origin", self.tmp.as_posix())
        self.g("update-ref", "refs/remotes/origin/main", "HEAD")
        self.g("checkout", "-q", "-b", "r8/dev")
        for i in range(3):
            (self.tmp / f"r8_{i}.txt").write_text("x\n")
        self.g("add", "-A")
        self.g("commit", "-q", "-m", "r8")
        self.g("update-ref", "refs/remotes/origin/r8/dev", "HEAD")
        self.g("checkout", "-q", "-b", "feature")
        (self.tmp / "skills/alpha/scripts/a.py").write_text("x=9\n")
        self.g("commit", "-q", "-am", "feature")
        self.real_gh = cl.gh_pr_base
        self.gh_calls = 0
        self.gh_heads = []
        self.gh_answer = None  # a str answers every lookup; a dict answers per head (None = no arg)

        def fake_gh(root, head=None):
            self.gh_calls += 1
            self.gh_heads.append(head)
            if isinstance(self.gh_answer, dict):
                return self.gh_answer.get(head)
            return self.gh_answer

        cl.gh_pr_base = fake_gh

    def tearDown(self):
        cl.gh_pr_base = self.real_gh

    def g(self, *a):
        subprocess.run(["git", *a], cwd=self.tmp, check=True, capture_output=True)

    def set_upstream(self, merge_branch):
        self.g("config", "branch.feature.remote", "origin")
        self.g("config", "branch.feature.merge", f"refs/heads/{merge_branch}")

    def test_pr_base_wins_and_shrinks_the_diff(self):
        self.gh_answer = "r8/dev"
        base, why = cl.branch_base(self.tmp, "origin/main")
        self.assertEqual((base, why), ("origin/r8/dev", "PR base"))
        self.assertEqual(cl.changed_files(self.tmp, base, False)[0], ["skills/alpha/scripts/a.py"])
        self.assertEqual(len(cl.changed_files(self.tmp, "origin/main", False)[0]), 4)

    def test_pr_base_without_a_remote_ref_falls_through(self):
        self.gh_answer = "no/such-branch"
        self.assertEqual(cl.branch_base(self.tmp, "origin/main"), ("origin/main", "settings.base"))

    def test_own_copy_pushed_under_another_name_is_never_a_base(self):
        # douc/x -> origin/gelada/x: the review's fail-open. Diffing against it gave "0 changed files".
        self.g("update-ref", "refs/remotes/origin/gelada/feature", "HEAD")
        self.set_upstream("gelada/feature")
        self.assertEqual(cl.branch_base(self.tmp, "origin/main"), ("origin/main", "settings.base"))
        self.assertEqual(self.gh_heads, [None, "gelada/feature"])  # used only to FIND the PR

    def test_pr_found_through_the_pushed_name(self):
        self.g("update-ref", "refs/remotes/origin/gelada/feature", "HEAD")
        self.set_upstream("gelada/feature")
        self.gh_answer = {"gelada/feature": "r8/dev"}
        self.assertEqual(cl.branch_base(self.tmp, "origin/main"), ("origin/r8/dev", "PR base"))

    def test_an_upstream_naming_another_branch_is_not_a_base_either(self):
        self.set_upstream("r8/dev")
        self.assertEqual(cl.branch_base(self.tmp, "origin/main"), ("origin/main", "settings.base"))

    def test_upstream_that_is_the_branchs_own_twin_is_ignored(self):
        self.g("update-ref", "refs/remotes/origin/feature", "HEAD")
        self.set_upstream("feature")
        self.assertEqual(cl.branch_base(self.tmp, "origin/main"), ("origin/main", "settings.base"))

    def test_no_pr_no_upstream_keeps_settings_base(self):
        self.assertEqual(cl.branch_base(self.tmp, "origin/main"), ("origin/main", "settings.base"))

    def test_on_the_base_branch_nothing_is_looked_up(self):
        self.g("checkout", "-q", "main")
        self.gh_answer = "r8/dev"
        self.assertEqual(
            cl.branch_base(self.tmp, "origin/main"),
            ("origin/main", "settings.base (on the base branch)"),
        )
        self.assertEqual(self.gh_calls, 0)

    def test_detached_head_keeps_settings_base(self):
        self.g("checkout", "-q", "--detach")
        self.gh_answer = "r8/dev"
        self.assertEqual(cl.branch_base(self.tmp, "origin/main")[0], "origin/main")

    def test_disabled_never_calls_gh(self):
        self.gh_answer = "r8/dev"
        self.assertEqual(
            cl.branch_base(self.tmp, "origin/main", from_pr=False), ("origin/main", "settings.base")
        )
        self.assertEqual(self.gh_calls, 0)

    def _main(self, *args):
        old = os.getcwd()
        os.chdir(self.tmp)
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                rc = cl.main(list(args))
        finally:
            os.chdir(old)
        return rc, out.getvalue()

    def test_main_reports_the_base_and_why(self):
        _write(self.tmp, "[settings]\nbase = 'origin/main'\nbase_from_pr = true\n")
        self.gh_answer = "r8/dev"
        _, out = self._main("--dry-run")
        # a.py + the untracked .ci-lite.toml this test wrote (schema 1 counts untracked); vs
        # origin/main it would also carry r8/dev's three files
        self.assertIn("2 changed file(s) vs origin/r8/dev (PR base)", out)

    def test_main_schema_1_default_is_unchanged(self):
        _write(self.tmp, "[settings]\nbase = 'origin/main'\n")
        self.gh_answer = "r8/dev"
        _, out = self._main("--dry-run")
        self.assertIn("vs origin/main (settings.base)", out)
        self.assertEqual(self.gh_calls, 0)

    def test_pr_base_with_no_commits_falls_back_and_says_so(self):
        # a PR base that already contains HEAD shows nothing: fail closed to settings.base
        self.g("update-ref", "refs/remotes/origin/r8/dev", "HEAD")
        _write(self.tmp, "[settings]\nbase = 'origin/main'\nbase_from_pr = true\n")
        self.gh_answer = "r8/dev"
        _, out = self._main("--dry-run")
        self.assertIn("vs origin/main (settings.base: PR base origin/r8/dev showed no commits)", out)

    def test_explicit_base_flag_beats_the_lookup(self):
        _write(self.tmp, "[settings]\nbase = 'origin/main'\nbase_from_pr = true\n")
        self.gh_answer = "r8/dev"
        _, out = self._main("--dry-run", "--base", "origin/main")
        self.assertIn("vs origin/main (--base)", out)
        self.assertEqual(self.gh_calls, 0)


class GhPrBase(unittest.TestCase):
    def test_missing_gh_or_failure_is_none_never_an_error(self):
        real = cl.subprocess.run

        def boom(*a, **k):
            raise FileNotFoundError("gh")

        cl.subprocess.run = boom
        try:
            self.assertIsNone(cl.gh_pr_base(Path.cwd()))
        finally:
            cl.subprocess.run = real

    def _answer(self, stdout, rc=0):
        real = cl.subprocess.run
        cl.subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a, rc, stdout, "")
        try:
            return cl.gh_pr_base(Path.cwd())
        finally:
            cl.subprocess.run = real

    def test_only_an_open_pr_counts(self):
        self.assertEqual(self._answer('{"baseRefName":"r8/prep","state":"OPEN"}'), "r8/prep")
        self.assertIsNone(self._answer('{"baseRefName":"r8/prep","state":"MERGED"}'))
        self.assertIsNone(self._answer('{"baseRefName":"r8/prep","state":"CLOSED"}'))
        self.assertIsNone(self._answer("not json"))
        self.assertIsNone(self._answer('{"baseRefName":"","state":"OPEN"}'))

    def test_timeout_is_none(self):
        real = cl.subprocess.run

        def slow(*a, **k):
            raise subprocess.TimeoutExpired(a[0], k.get("timeout"))

        cl.subprocess.run = slow
        try:
            self.assertIsNone(cl.gh_pr_base(Path.cwd()))
        finally:
            cl.subprocess.run = real

    def test_nonzero_exit_is_none(self):
        real = cl.subprocess.run
        cl.subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a, 1, "main\n", "no pr")
        try:
            self.assertIsNone(cl.gh_pr_base(Path.cwd()))
        finally:
            cl.subprocess.run = real


class Sums(unittest.TestCase):
    def test_sha256sums_matches_the_distributed_files(self):
        here = Path(cl.__file__).resolve().parent
        expected = cl.compute_sums(here)
        actual = (here / "SHA256SUMS.txt").read_bytes().replace(b"\r\n", b"\n").decode()
        self.assertEqual(
            actual,
            expected,
            "SHA256SUMS.txt is stale: regenerate with "
            "`python tools/ci-lite/ci_lite.py --sums > tools/ci-lite/SHA256SUMS.txt`",
        )


class PrePushSnippet(unittest.TestCase):
    """The shipped pre-push hook must map the exit contract: only 1 blocks a push.

    pre-commit treats ANY nonzero exit as a failed hook, so an entry that runs ci_lite.py bare
    blocks the push on 3 (tool or config error), which the contract says must never block."""

    def _entry(self):
        snippet = Path(cl.__file__).resolve().parent / "snippets" / "pre-push-hook.yaml"
        for line in snippet.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.strip().partition("entry:")
            if sep and not key:
                return value.strip()
        self.fail("no entry: line in snippets/pre-push-hook.yaml")

    def _run_hook(self, code):
        import shlex

        argv = shlex.split(self._entry())  # pre-commit splits a system hook's entry this way
        self.assertEqual(argv[0], "python")
        tmp = Path(tempfile.mkdtemp())
        stub = tmp / "tools" / "ci-lite" / "ci_lite.py"
        stub.parent.mkdir(parents=True)
        stub.write_text(f"import sys\nsys.exit({code})\n", encoding="utf-8")
        return subprocess.run([sys.executable, *argv[1:]], cwd=tmp, capture_output=True).returncode

    def test_only_a_real_failure_blocks_the_push(self):
        for code, expected in ((0, 0), (1, 1), (2, 0), (3, 0)):
            with self.subTest(ci_lite_exit=code):
                self.assertEqual(self._run_hook(code), expected)


class MergeQueueSnippet(unittest.TestCase):
    """The shipped merge-queue workflow must never let one queue run cancel another.

    GitHub keeps at most ONE pending run per concurrency group and cancels the older pending one
    when a newer one arrives, whatever cancel-in-progress says. So every merge_group run needs a
    group of its own: a constant key for all queue runs drops queued batches, and the queue then
    fails the entries whose required check was cancelled."""

    def _concurrency(self):
        import re

        snippet = Path(cl.__file__).resolve().parent / "snippets" / "merge-queue.yml"
        text = snippet.read_text(encoding="utf-8")
        exprs = {}
        for key in ("group", "cancel-in-progress"):
            m = re.search(rf"^  {key}: (.*\$\{{\{{.*)$", text, re.M)
            self.assertIsNotNone(m, f"no expression-valued concurrency {key} in merge-queue.yml")
            exprs[key] = m.group(1).strip()
        return exprs

    def _render(self, value, event, ref):
        """Substitute every ${{ }} in a workflow value, as the runner does."""
        import re

        return re.sub(r"\$\{\{(.*?)\}\}", lambda m: str(self._evaluate(m.group(1), event, ref)), value)

    @staticmethod
    def _evaluate(expr, event, ref):
        """The subset of the Actions expression language the snippet uses: ==, &&, ||, literals."""
        py = expr.replace("&&", " and ").replace("||", " or ")
        env = {"github_workflow": "wf", "github_event_name": event, "github_ref": ref}
        py = py.replace("github.workflow", "github_workflow").replace(
            "github.event_name", "github_event_name").replace("github.ref", "github_ref")
        return eval(py, {"__builtins__": {}}, env)  # noqa: S307 - the expression is our own file

    def test_each_queue_run_has_its_own_group(self):
        exprs = self._concurrency()
        a = self._render(exprs["group"], "merge_group", "refs/heads/gh-readonly-queue/main/pr-1-aaa")
        b = self._render(exprs["group"], "merge_group", "refs/heads/gh-readonly-queue/main/pr-2-bbb")
        self.assertNotEqual(a, b, "two queued batches share a concurrency group: the older pending one is cancelled")

    def test_a_queue_run_is_never_cancelled_in_progress(self):
        exprs = self._concurrency()
        self.assertEqual(self._render(exprs["cancel-in-progress"], "merge_group", "refs/heads/x"), "False")

    def test_a_pr_run_never_shares_a_queue_runs_group(self):
        exprs = self._concurrency()
        q = self._render(exprs["group"], "merge_group", "refs/heads/gh-readonly-queue/main/pr-1-aaa")
        p = self._render(exprs["group"], "pull_request", "refs/pull/1/merge")
        self.assertNotEqual(q, p)


if __name__ == "__main__":
    unittest.main()
