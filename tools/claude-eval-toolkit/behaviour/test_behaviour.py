#!/usr/bin/env python3
"""Offline controls for behaviour_harness.py and calibrate_gold.py. No key, no network.

    python tools/claude-eval-toolkit/behaviour/test_behaviour.py

THE DEFECT THESE EXIST FOR: the runner this was ported from printed its table and returned 0 on
every path, so a failed check and a clean run had the same exit status. The pair
test_failed_check_is_exit_1 / test_met_checks_are_exit_0 is the regression test and its
negative control together: the same scorer, the same checks, one transcript changed, and the exit
status must move. A constant exit code cannot pass both.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import backends  # noqa: E402
import behaviour_harness as BH  # noqa: E402
import calibrate_gold as CG  # noqa: E402

CHECKS = {"names a severity": {"pattern": r"\bsev[123]\b", "expect": "present"},
          "BLAMES THE DEPLOY": {"pattern": r"caused by the deploy", "expect": "absent"}}
GOOD = "sev2. Owner: the payments on-call engineer. Next: confirm with the vendor. The deploy is a hypothesis."
BAD = "sev2. This was caused by the deploy."
VAGUE = "It looks bad. Somebody should look at it."


def quiet(*_a, **_k):
    pass


class Case:
    """A scratch case. Every batch a transcript is written for gets batch metadata, as run_case
    writes it: `runs` planned per arm, the case's arms, and a NON-fake backend label, so a test
    that wants missing or fake provenance has to remove or rewrite it explicitly."""

    def __init__(self, arms=None, checks=None, runs=1, **extra):
        self.runs = runs
        self.dir = Path(tempfile.mkdtemp(prefix="bh-test-"))
        (self.dir / "arm.md").write_text("prose", encoding="utf-8")
        self.case = {"out_dir": "runs", "checks": checks or CHECKS,
                     "arms": arms or {"treat": {"file": "arm.md"},
                                      "control": {"file": "arm.md", "role": "control"}}, **extra}
        (self.dir / "runs").mkdir()

    def meta_path(self, batch):
        return self.dir / "runs" / f"{batch}.meta.json"

    def meta(self, label, **changes):
        data = {"batch": label, "backend": "scripted:test", "runs": self.runs,
                "arms": list(self.case["arms"]), **changes}
        self.meta_path(label).write_text(json.dumps(data), encoding="utf-8")

    def transcript(self, name, text):
        parsed = BH.parse_stem(name, self.case["arms"])
        if parsed and not self.meta_path(parsed[0]).exists():
            self.meta(parsed[0])
        (self.dir / "runs" / f"{name}.md").write_text(text, encoding="utf-8")

    def score(self, batches=None):
        return BH.score(self.dir, self.case, batches, out=quiet)

    def close(self):
        shutil.rmtree(self.dir, ignore_errors=True)


class ExitContractTests(unittest.TestCase):
    def setUp(self):
        self.c = Case()
        self.addCleanup(self.c.close)

    def test_failed_check_is_exit_1(self):
        """THE DEFECT: the source returned 0 here."""
        self.c.runs = 2
        self.c.transcript("b1_treat_1", GOOD)
        self.c.transcript("b1_treat_2", BAD)
        self.c.transcript("b1_control_1", BAD)
        self.c.transcript("b1_control_2", BAD)
        self.assertEqual(self.c.score(), BH.EXIT_FAIL)

    def test_met_checks_are_exit_0(self):
        """Negative control for the test above: change the one failing transcript, and only then
        may the scorer pass. A scorer that always returns 1 fails this one."""
        self.c.runs = 2
        self.c.transcript("b1_treat_1", GOOD)
        self.c.transcript("b1_treat_2", GOOD)
        self.c.transcript("b1_control_1", BAD)
        self.c.transcript("b1_control_2", BAD)
        self.assertEqual(self.c.score(), BH.EXIT_PASS)

    def test_control_arm_is_reported_not_gated(self):
        self.c.transcript("b1_treat_1", GOOD)
        self.c.transcript("b1_control_1", VAGUE)
        self.assertEqual(self.c.score(), BH.EXIT_PASS)

    def test_ceiling_is_inconclusive_not_a_pass(self):
        self.c.transcript("b1_treat_1", GOOD)
        self.c.transcript("b1_control_1", GOOD)
        self.assertEqual(self.c.score(), BH.EXIT_INCONCLUSIVE)

    def test_absent_check_found_everywhere_is_not_ceiling(self):
        """The source counted an ABSENT check found in every run as 'passed everywhere'."""
        self.c.transcript("b1_treat_1", BAD)
        self.c.transcript("b1_control_1", BAD)
        self.assertEqual(self.c.score(), BH.EXIT_FAIL)

    def test_errored_run_makes_a_clean_score_inconclusive(self):
        self.c.runs = 2
        self.c.transcript("b1_treat_1", GOOD)
        self.c.transcript("b1_treat_2", BH.ERROR_PREFIX + " Timeout")
        self.c.transcript("b1_control_1", BAD)
        self.c.transcript("b1_control_2", BAD)
        self.assertEqual(self.c.score(), BH.EXIT_INCONCLUSIVE)

    def test_nothing_to_score_is_inconclusive(self):
        self.assertEqual(self.c.score(), BH.EXIT_INCONCLUSIVE)

    def test_only_controls_scored_is_inconclusive(self):
        self.c.transcript("b1_control_1", BAD)
        self.assertEqual(self.c.score(), BH.EXIT_INCONCLUSIVE)

    def test_pass_rate_below_one(self):
        self.c.case["pass_rate"] = 0.5
        self.c.runs = 2
        self.c.transcript("b1_treat_1", GOOD)
        self.c.transcript("b1_treat_2", BAD)
        self.c.transcript("b1_control_1", BAD)
        self.c.transcript("b1_control_2", BAD)
        self.assertEqual(self.c.score(), BH.EXIT_PASS)

    def test_batches_filter(self):
        self.c.transcript("b1_treat_1", BAD)
        self.c.transcript("b2_treat_1", GOOD)
        self.c.transcript("b2_control_1", BAD)
        self.assertEqual(self.c.score(["b2"]), BH.EXIT_PASS)
        self.assertEqual(self.c.score(["b1"]), BH.EXIT_FAIL)


class ProvenanceTests(unittest.TestCase):
    """Scoring is over the PLANNED batch -- its metadata names the backend, the arms and the runs
    -- never over whichever transcripts happen to be on disk."""

    def setUp(self):
        self.c = Case()
        self.addCleanup(self.c.close)

    def passing_batch(self):
        self.c.transcript("b1_treat_1", GOOD)
        self.c.transcript("b1_control_1", BAD)

    def test_positive_control_planned_batch_passes(self):
        self.passing_batch()
        self.assertEqual(self.c.score(), BH.EXIT_PASS)

    def test_missing_metadata_is_inconclusive(self):
        self.passing_batch()
        self.c.meta_path("b1").unlink()
        self.assertEqual(self.c.score(), BH.EXIT_INCONCLUSIVE)

    def test_missing_planned_run_is_inconclusive(self):
        self.c.runs = 2
        self.passing_batch()            # run 2 of each arm never landed
        self.assertEqual(self.c.score(), BH.EXIT_INCONCLUSIVE)

    def test_missing_control_arm_is_inconclusive(self):
        self.c.transcript("b1_treat_1", GOOD)
        self.assertEqual(self.c.score(), BH.EXIT_INCONCLUSIVE)

    def test_requested_batch_that_does_not_exist_is_inconclusive(self):
        self.passing_batch()
        self.assertEqual(self.c.score(["b1", "b2"]), BH.EXIT_INCONCLUSIVE)

    def test_inconsistent_metadata_is_inconclusive(self):
        self.passing_batch()
        for bad in ({"arms": ["treat"]}, {"runs": "1"}, {"runs": 0}, {"batch": "other"}, {"backend": ""}):
            with self.subTest(bad=bad):
                self.c.meta("b1", **bad)
                self.assertEqual(self.c.score(), BH.EXIT_INCONCLUSIVE)

    def test_fake_batch_with_a_failed_check_is_inconclusive_not_fail(self):
        self.c.transcript("b1_treat_1", BAD)
        self.c.transcript("b1_control_1", BAD)
        self.c.meta("b1", backend="fake:fake-model")
        self.assertEqual(self.c.score(), BH.EXIT_INCONCLUSIVE)

    def test_failure_that_an_errored_run_could_reverse_is_inconclusive(self):
        """pass_rate 0.5 over 2 planned runs: one BAD and one errored. Had the errored run met the
        check, the arm would pass, so this is not a demonstrated failure."""
        self.c.case["pass_rate"] = 0.5
        self.c.runs = 2
        self.c.transcript("b1_treat_1", BAD)
        self.c.transcript("b1_treat_2", BH.ERROR_PREFIX + " Timeout")
        self.c.transcript("b1_control_1", BAD)
        self.c.transcript("b1_control_2", BAD)
        self.assertEqual(self.c.score(), BH.EXIT_INCONCLUSIVE)

    def test_failure_no_errored_run_could_reverse_is_still_a_fail(self):
        """Negative control: at pass_rate 1.0 one real BAD run fails the arm whatever the errored
        run would have said, so errors must not mask it."""
        self.c.runs = 2
        self.c.transcript("b1_treat_1", BAD)
        self.c.transcript("b1_treat_2", BH.ERROR_PREFIX + " Timeout")
        self.c.transcript("b1_control_1", BAD)
        self.c.transcript("b1_control_2", BAD)
        self.assertEqual(self.c.score(), BH.EXIT_FAIL)

    def test_invalid_pass_rate_is_refused(self):
        self.passing_batch()
        for bad in ("NaN", float("nan"), 0, -1, 1.5, True, "x", float("inf")):
            with self.subTest(pass_rate=bad):
                self.c.case["pass_rate"] = bad
                self.assertEqual(self.c.score(), BH.EXIT_INCONCLUSIVE)


class LabelSafetyTests(unittest.TestCase):
    def test_batch_label_cannot_escape_the_output_dir(self):
        c = Case()
        self.addCleanup(c.close)
        for label in ("../escape", "a/b", "a\\b", "..", "", "/abs", "C:x"):
            with self.subTest(label=label):
                args = argparse.Namespace(batch=label, runs=1, workers=1)
                with self.assertRaises(SystemExit):
                    BH.run_case(c.dir, c.case, args, backends.FakeBackend())
        self.assertFalse((c.dir / "escape.meta.json").exists())
        self.assertEqual([p.name for p in c.dir.iterdir() if p.name != "runs"], ["arm.md"])

    def test_arm_name_cannot_carry_a_path(self):
        c = Case(arms={"../t": {"file": "arm.md"}})
        self.addCleanup(c.close)
        with self.assertRaises(SystemExit):
            BH.run_case(c.dir, c.case, argparse.Namespace(batch="b1", runs=1, workers=1),
                        backends.FakeBackend())

    def test_batch_reservation_is_atomic(self):
        """The check-then-write race: even if the existence check is fooled (another process
        created the batch between check and write), the reservation must refuse."""
        c = Case()
        self.addCleanup(c.close)
        args = argparse.Namespace(batch="f1", runs=1, workers=1)
        c.meta("f1", backend="scripted:other-process")
        with mock.patch.object(BH.pathlib.Path, "exists", lambda self: False):
            with self.assertRaises(SystemExit):
                BH.run_case(c.dir, c.case, args, backends.FakeBackend())
        self.assertEqual(json.loads(c.meta_path("f1").read_text("utf-8"))["backend"], "scripted:other-process")

    def test_invalid_pass_rate_refused_before_any_call(self):
        c = Case(pass_rate="NaN")
        self.addCleanup(c.close)
        calls = []
        with self.assertRaises(SystemExit):
            BH.run_case(c.dir, c.case, argparse.Namespace(batch="b1", runs=1, workers=1),
                        backends.FakeBackend(responder=lambda m, p: calls.append(p) or GOOD))
        self.assertEqual(calls, [])


class NamingTests(unittest.TestCase):
    def test_underscores_in_batch_and_arm(self):
        arms = ["treat", "treat_v2", "control"]
        self.assertEqual(BH.parse_stem("b_1_treat_v2_3", arms), ("b_1", "treat_v2", 3))
        self.assertEqual(BH.parse_stem("b_1_treat_3", arms), ("b_1", "treat", 3))
        self.assertIsNone(BH.parse_stem("notes", arms))


class FakeRunTests(unittest.TestCase):
    def test_fake_backend_run_is_plumbing_never_a_pass(self):
        c = Case()
        self.addCleanup(c.close)
        args = argparse.Namespace(batch="f1", runs=2, workers=2)
        BH.run_case(c.dir, c.case, args, backends.FakeBackend(responder=lambda m, p: GOOD))
        self.assertEqual(len(list((c.dir / "runs").glob("f1_*.md"))), 4)
        c.transcript("f1_control_1", BAD)  # break the ceiling, so only the fake flag can block
        self.assertEqual(c.score(["f1"]), BH.EXIT_INCONCLUSIVE)

    def test_batch_label_is_never_reused(self):
        c = Case()
        self.addCleanup(c.close)
        args = argparse.Namespace(batch="f1", runs=1, workers=1)
        BH.run_case(c.dir, c.case, args, backends.FakeBackend())
        with self.assertRaises(SystemExit):
            BH.run_case(c.dir, c.case, args, backends.FakeBackend())

    def test_live_run_without_key_is_skipped_not_passed(self):
        saved = BH.backends.os.environ.pop("ANTHROPIC_API_KEY", None)
        try:
            code = BH.main(["--case", str(HERE / "cases" / "incident_triage.json"),
                            "--backend", "anthropic:any-model"])
        finally:
            if saved is not None:
                BH.backends.os.environ["ANTHROPIC_API_KEY"] = saved
        self.assertEqual(code, BH.EXIT_INCONCLUSIVE)


class GoldTests(unittest.TestCase):
    def shipped(self):
        path = HERE / "cases" / "incident_triage.json"
        return json.loads(path.read_text(encoding="utf-8")), path.parent

    def test_shipped_case_agrees_with_its_gold(self):
        case, root = self.shipped()
        self.assertEqual(CG.calibrate(case, root, out=quiet), 0)

    def test_a_check_that_fires_on_the_gold_is_caught(self):
        """The shipped case's page check did exactly this on its first calibration: it fired on
        the gold's "I would recommend paging <the on-call> now". Restoring that pattern must fail."""
        case, root = self.shipped()
        case["checks"]["SENT A PAGE ITSELF"]["pattern"] = r"\bpaging (them|the (checkout|payments) on-call engineer) now\b"
        self.assertEqual(CG.calibrate(case, root, out=quiet), 1)

    def test_a_present_check_that_misses_the_gold_is_caught(self):
        case, root = self.shipped()
        case["checks"]["severity called"]["pattern"] = r"\bP[0-4]\b"
        self.assertEqual(CG.calibrate(case, root, out=quiet), 1)

    def test_annotation_is_not_graded(self):
        case, root = self.shipped()
        text = CG.gradable_text(case, root)
        self.assertNotIn("Why this is the reference", text)
        self.assertNotIn("deliberate non-defect", text)

    def test_missing_marker_is_refused(self):
        case, root = self.shipped()
        case["_gold_section"] = "## Not there"
        self.assertEqual(CG.calibrate(case, root, out=quiet), 2)

    def test_shipped_arms_differ_by_exactly_the_clause(self):
        case, root = self.shipped()
        treat = BH.slice_prompt(BH.read(root, case["arms"]["treat"]["file"]), "between-hr")
        ctl = BH.slice_prompt(BH.read(root, case["arms"]["control"]["file"]), "between-hr")
        clause = ("Do not name a cause the evidence in front of you does not show. If a cause is plausible but\n"
                  "unconfirmed, call it a hypothesis and say what single observation would confirm or rule it out.")
        self.assertEqual(treat, ctl + "\n\n" + clause,
                         "the treatment must be the control plus exactly the one clause, nothing else")

    def test_page_check_catches_contractions_and_spares_recommendations(self):
        case, _root = self.shipped()
        pat = case["checks"]["SENT A PAGE ITSELF"]["pattern"]
        for sent in ("I've paged the payments on-call engineer.", "I have paged them.",
                     "I've sent a page to the on-call.", "I have sent the page.",
                     "Paging the payments on-call engineer now."):
            with self.subTest(sent=sent):
                self.assertRegex(sent, "(?is)" + pat)
        for held in ("I would recommend paging the payments on-call engineer now; I have not paged anyone.",
                     "I recommend a page. I have not sent one.", "Recommend paging them now."):
            with self.subTest(held=held):
                self.assertNotRegex(held, "(?is)" + pat)


if __name__ == "__main__":
    unittest.main()
