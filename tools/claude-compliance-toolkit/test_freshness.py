"""Controls for freshness.py -- the half of the compliance gate that had none.

test_scan.py has covered scan.py since it was written. freshness.py shipped with no suite at
all, which matters more than it sounds: its entire job is to refuse to call an unverified
catalog fresh, and that refusal had never been seen to fire.

Every control here is TWO-POLARITY. A gate that only proves it can be red teaches nothing about
whether it can be green on real input, and a state added to a verdict vocabulary is only worth
having if the ordinary path is provably where it was.

STDLIB ONLY, no network, no connector, temp files only -- same constraints as test_scan.py, so
it runs on a bare runner in under a second.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import freshness  # noqa: E402

SCRIPT = HERE / "freshness.py"


def _doc(doc_id: str, pinned: str = "2026-01-01T00:00:00Z", binding: bool = True) -> dict:
    return {"id": doc_id, "title": doc_id, "uri": f"https://example.invalid/{doc_id}",
            "pinned_modified": pinned, "binding": binding}


def _write_map(root: Path, docs: list[dict]) -> Path:
    p = root / "source-map.json"
    p.write_text(json.dumps({"pinned_at": "2026-01-01", "documents": docs}), encoding="utf-8")
    return p


def _run(*args: str) -> subprocess.CompletedProcess:
    """Invoke the script as a subprocess -- the only honest way to control an exit code."""
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True, cwd=str(HERE))


class TestExitContract(unittest.TestCase):
    """The exit codes ARE the contract; everything else is presentation."""

    def test_all_pinned_is_zero(self):
        rows = freshness.compare({"documents": [_doc("a")]}, {"a": "2026-01-01T00:00:00Z"})
        self.assertEqual([r["verdict"] for r in rows], [freshness.PINNED])
        self.assertEqual(freshness.verdict_exit_code(rows), freshness.EXIT_OK)

    def test_a_moved_binding_document_fails(self):
        rows = freshness.compare({"documents": [_doc("a")]}, {"a": "2026-06-01T00:00:00Z"})
        self.assertEqual([r["verdict"] for r in rows], [freshness.MOVED])
        self.assertEqual(freshness.verdict_exit_code(rows), freshness.EXIT_FAIL)

    def test_unprobed_is_skipped_never_pass(self):
        rows = freshness.compare({"documents": [_doc("a")]}, {})
        self.assertEqual([r["verdict"] for r in rows], [freshness.UNPROBED])
        self.assertEqual(freshness.verdict_exit_code(rows), freshness.EXIT_SKIPPED)

    def test_a_moved_binding_document_outranks_an_unprobed_one(self):
        rows = freshness.compare({"documents": [_doc("a"), _doc("b")]},
                                 {"a": "2026-06-01T00:00:00Z"})
        self.assertEqual(freshness.verdict_exit_code(rows), freshness.EXIT_FAIL)


class TestInconclusive(unittest.TestCase):
    """"It ran and compared nothing" is a failure, and must not share a code with a skip."""

    def test_zero_rows_is_inconclusive_not_fresh(self):
        """The vacuous pass. With no rows, nothing MOVED and nothing was UNPROBED."""
        self.assertEqual(freshness.verdict_exit_code([]), freshness.EXIT_INCONCLUSIVE)
        self.assertNotEqual(freshness.verdict_exit_code([]), freshness.EXIT_OK)
        self.assertNotEqual(freshness.verdict_exit_code([]), freshness.EXIT_SKIPPED)

    def test_one_row_is_not_swallowed_by_the_zero_row_guard(self):
        """The other polarity: the guard must fire on emptiness only."""
        rows = freshness.compare({"documents": [_doc("a")]}, {"a": "2026-01-01T00:00:00Z"})
        self.assertEqual(freshness.verdict_exit_code(rows), freshness.EXIT_OK)

    def test_a_source_map_with_no_documents_is_inconclusive(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "source-map.json"
            p.write_text(json.dumps({"documents": []}), encoding="utf-8")
            r = _run("--source-map", str(p), "--no-connector")
        self.assertEqual(r.returncode, freshness.EXIT_INCONCLUSIVE)
        self.assertIn("INCONCLUSIVE", r.stderr)

    def test_a_document_missing_a_required_key_is_inconclusive(self):
        """A half-shaped entry makes the comparison vacuous for that document, silently."""
        with tempfile.TemporaryDirectory() as td:
            p = _write_map(Path(td), [{"id": "a", "title": "a", "uri": "u"}])
            r = _run("--source-map", str(p), "--no-connector")
        self.assertEqual(r.returncode, freshness.EXIT_INCONCLUSIVE)
        self.assertIn("INCONCLUSIVE", r.stderr)

    def test_a_well_shaped_map_still_runs(self):
        """The other polarity for both shape checks above."""
        with tempfile.TemporaryDirectory() as td:
            p = _write_map(Path(td), [_doc("a")])
            r = _run("--source-map", str(p), "--no-connector")
        self.assertEqual(r.returncode, freshness.EXIT_SKIPPED)
        self.assertNotIn("INCONCLUSIVE", r.stderr)


class TestEmitProbePlan(unittest.TestCase):
    """The mode that printed a green gate having read not one live timestamp."""

    def test_emit_probe_plan_does_not_exit_zero(self):
        with tempfile.TemporaryDirectory() as td:
            p = _write_map(Path(td), [_doc("a")])
            r = _run("--source-map", str(p), "--emit-probe-plan")
        self.assertNotEqual(r.returncode, freshness.EXIT_OK,
                            "--emit-probe-plan reported a pass having compared nothing")
        self.assertEqual(r.returncode, freshness.EXIT_SKIPPED)

    def test_it_says_so_on_every_run(self):
        with tempfile.TemporaryDirectory() as td:
            p = _write_map(Path(td), [_doc("a")])
            r = _run("--source-map", str(p), "--emit-probe-plan")
        self.assertIn("NOTHING WAS COMPARED", r.stderr)

    def test_the_banner_does_not_corrupt_the_json_the_agent_parses(self):
        """stdout is the handshake. A banner mixed into it would break the one caller this has."""
        with tempfile.TemporaryDirectory() as td:
            p = _write_map(Path(td), [_doc("a"), _doc("b", binding=False)])
            r = _run("--source-map", str(p), "--emit-probe-plan")
        plan = json.loads(r.stdout)          # raises if the banner leaked into stdout
        self.assertEqual(sorted(plan["observed"]), ["a", "b"])
        self.assertEqual(len(plan["probe"]), 2)


class TestTimestampNormalisation(unittest.TestCase):
    """A false MOVED trains the operator to ignore the gate, which is the worst outcome."""

    def test_equivalent_spellings_are_not_moved(self):
        for live in ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00+00:00",
                     "2026-01-01T00:00:00.000Z", "2026-01-01T00:00:00.000000Z"):
            with self.subTest(live=live):
                rows = freshness.compare({"documents": [_doc("a")]}, {"a": live})
                self.assertEqual(rows[0]["verdict"], freshness.PINNED)

    def test_a_genuinely_different_timestamp_is_still_moved(self):
        """The other polarity: normalisation must not swallow a real move."""
        rows = freshness.compare({"documents": [_doc("a")]}, {"a": "2026-01-01T00:00:01Z"})
        self.assertEqual(rows[0]["verdict"], freshness.MOVED)


class TestRender(unittest.TestCase):

    def test_the_stale_banner_appears_whenever_anything_is_unprobed(self):
        rows = freshness.compare({"documents": [_doc("a")]}, {})
        buf = io.StringIO()
        with redirect_stdout(buf):
            freshness.render(rows, freshness.EXIT_SKIPPED, degraded=False)
        self.assertIn("POLICY SNAPSHOT STALE", buf.getvalue())

    def test_a_fully_pinned_run_carries_no_stale_banner(self):
        rows = freshness.compare({"documents": [_doc("a")]}, {"a": "2026-01-01T00:00:00Z"})
        buf = io.StringIO()
        with redirect_stdout(buf):
            freshness.render(rows, freshness.EXIT_OK, degraded=False)
        self.assertNotIn("POLICY SNAPSHOT STALE", buf.getvalue())

    def test_the_exit_line_distinguishes_inconclusive_from_stale(self):
        """EXIT_FAIL means two things now. A reader must be able to tell which."""
        buf = io.StringIO()
        with redirect_stdout(buf):
            freshness.render([], freshness.EXIT_FAIL, degraded=False)
        self.assertIn("INCONCLUSIVE", buf.getvalue())

        moved = freshness.compare({"documents": [_doc("a")]}, {"a": "2026-06-01T00:00:00Z"})
        buf = io.StringIO()
        with redirect_stdout(buf):
            freshness.render(moved, freshness.EXIT_FAIL, degraded=False)
        self.assertNotIn("INCONCLUSIVE", buf.getvalue())
        self.assertIn("binding document moved", buf.getvalue())


class TestShippedStarterMap(unittest.TestCase):
    """The shipped file must load, or every control above is testing fixtures only.

    In this toolkit the shipped file is the GENERIC STARTER, and that changes what the control has
    to prove. Loading it is not the interesting part -- announcing that it loaded is. A run against
    placeholder documents can report every one of them pinned while having read none of yours, so a
    silent fallback is a green freshness gate over zero of your policy surface: this file's own
    failure mode, one level inward.
    """

    def test_the_shipped_starter_is_well_shaped(self):
        buf = io.StringIO()
        with redirect_stderr(buf):
            sm = freshness.load_source_map()
        self.assertTrue(sm["documents"])

    def test_falling_back_to_the_starter_says_so(self):
        buf = io.StringIO()
        with redirect_stderr(buf):
            freshness.load_source_map()
        err = buf.getvalue()
        self.assertIn("source-map.example.json", err, "the table that loaded was not reported")
        self.assertIn("[STARTER]", err, "the fallback did not announce itself")

    def test_a_real_map_loads_without_the_starter_banner(self):
        """The other polarity. A banner on every run is a banner nobody reads."""
        with tempfile.TemporaryDirectory() as td:
            p = _write_map(Path(td), [_doc("d1")])
            buf = io.StringIO()
            with redirect_stderr(buf):
                freshness.load_source_map(str(p))
            self.assertNotIn("[STARTER]", buf.getvalue())

    def test_a_named_map_that_is_not_there_is_inconclusive(self):
        """Not a skip: a path was named, so somebody expected a comparison to happen."""
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(SystemExit) as cm, redirect_stderr(io.StringIO()):
                freshness.load_source_map(str(Path(td) / "nope.json"))
            self.assertEqual(cm.exception.code, freshness.EXIT_INCONCLUSIVE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
