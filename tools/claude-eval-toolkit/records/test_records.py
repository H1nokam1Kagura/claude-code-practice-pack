#!/usr/bin/env python3
"""Offline controls for the records layer. No key, no network; synthetic labels only.

    python tools/claude-eval-toolkit/records/test_records.py

The labels and predictions in CalibrationTests are SYNTHETIC CONTROLS. They prove the arithmetic
and the refusals; they are not evidence that any live judge has been calibrated.
"""
from __future__ import annotations

import argparse
import copy
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOLKIT = HERE.parent
for p in (HERE, TOOLKIT, TOOLKIT / "behaviour"):
    sys.path.insert(0, str(p))

import adapters  # noqa: E402
import backends as B  # noqa: E402
import behaviour_harness as BH  # noqa: E402
import eval_records  # noqa: E402
import pilot  # noqa: E402
from calibration import calibrate  # noqa: E402
from contract import CONTEXT, compare, record, report, validate_run  # noqa: E402


def row(**changes):
    data = {"suite": "test", "run_id": "r1", "case_id": "c1", "cluster_id": "k1", "arm": "skill",
            "sample": "0", "native_verdict": True, "outcome": "pass", "instrument": "ok",
            "context": {k: "v1" for k in CONTEXT},
            "source": {"ref": "synthetic-unit-fixture", "sha256": "a" * 64}, "tags": ["correctness"],
            "grading": "deterministic", "case_hash": "b" * 64, "checks_hash": "c" * 64}
    data.update(changes)
    return record(**data)


class ContractTests(unittest.TestCase):
    def test_error_cannot_be_pass(self):
        with self.assertRaises(ValueError):
            row(instrument="error")

    def test_empty_and_duplicates(self):
        for rr in ([], [row(), row()]):
            with self.assertRaises(ValueError):
                validate_run(rr)

    def test_unknown_tag(self):
        with self.assertRaises(ValueError):
            row(tags=["impact"])

    def test_unknown_context_stays_unknown(self):
        self.assertEqual(len(report([row(context={})])["slices"][0]["missing_context"]), len(CONTEXT))

    def test_clusters_not_replicates(self):
        s = report([row(sample=i) for i in range(5)])["slices"][0]
        self.assertEqual((s["observations"], s["cases"], s["clusters"]), (5, 1, 1))

    def test_unmeasured_is_not_zero_accuracy(self):
        rep = report([row(outcome="unmeasured", instrument="error", reason="auth")])
        self.assertIsNone(rep["slices"][0]["pass_rate"])
        self.assertEqual(rep["coverage"]["correctness"]["status"], "unmeasured")
        self.assertEqual(rep["coverage"]["abstention"]["status"], "uncovered")

    def test_bad_cost_values(self):
        for v in (-1, float("nan"), True):
            with self.assertRaises(ValueError):
                row(cost_usd=v)

    def test_compare_detects_regression(self):
        old = [row(sample=i) for i in range(2)]
        now = copy.deepcopy(old)
        now[1]["outcome"] = "fail"
        self.assertEqual(compare(old, now)["verdict"], "fail")

    def test_no_passing_baseline_is_not_a_green_gate(self):
        rr = [row(sample=i, outcome="fail") for i in range(2)]
        self.assertEqual(compare(rr, rr)["verdict"], "inconclusive")

    def test_new_unmeasured_case_cannot_hide(self):
        old = [row(sample=i) for i in range(2)]
        now = old + [row(case_id="new", outcome="unmeasured", instrument="error", reason="auth")]
        self.assertEqual(compare(old, now)["verdict"], "inconclusive")

    def test_compare_refuses_truncated_missing_and_rekeyed(self):
        old = [row(sample=i) for i in range(2)]
        for change in ("case_hash", "checks_hash"):
            now = copy.deepcopy(old)
            now[0][change] = "new"
            self.assertEqual(compare(old, now)["verdict"], "inconclusive")
        self.assertEqual(compare(old, old[:1])["verdict"], "inconclusive")
        self.assertEqual(compare(old, [row(case_id="other", sample=i) for i in range(2)])["verdict"],
                         "inconclusive")

    def test_treatment_may_change_but_runtime_may_not(self):
        old = [row(sample=i) for i in range(2)]
        new = copy.deepcopy(old)
        for r in new:
            r["context"]["model"] = "new"
        self.assertEqual(compare(old, new)["verdict"], "pass")
        for r in new:
            r["context"]["runtime"] = "deployed"
        self.assertEqual(compare(old, new)["verdict"], "inconclusive")

    def test_malformed_rows_are_invalid_input_not_a_crash(self):
        for bad in ([], "x", None, 3):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_run([bad])
        for change in ({"context": []}, {"source": "x"}, {"source": None}, {"tags": "correctness"}):
            r = row()
            r.update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_run([r])

    def test_malformed_jsonl_exits_2(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        for text in ("[]\n", '"x"\n', '{"schema_version": "ai-eval-record/v1", "context": []}\n'):
            (tmp / "r.jsonl").write_text(text, encoding="utf-8")
            with self.subTest(text=text):
                self.assertEqual(eval_records.main(["report", str(tmp / "r.jsonl")]), 2)

    def test_old_unknown_manifest_cannot_pass(self):
        old = [row(sample=i, context={}) for i in range(2)]
        self.assertEqual(compare(old, old)["verdict"], "inconclusive")


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="records-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.meta = {"run_id": "r1", "context": {}, "case_id": "c1"}

    def write(self, value, name="native.json"):
        p = self.root / name
        p.write_text(json.dumps(value), encoding="utf-8")
        return p

    def test_routing_partial_is_not_complete(self):
        p = self.write({"summary": {"n_queries": 1},
                        "per_query": [{"query": "x", "expected_skill": "a", "pass": True, "partial_runs": 1}]})
        self.assertEqual(adapters.routing(p, self.meta)[0]["outcome"], "unmeasured")

    def test_compiler_unearned_is_not_a_system_failure(self):
        p = self.write({"verdict": "unearned", "reps": 1, "runs": {"skill": [{"pass": True, "incomplete": False}],
                                                       "no_skill": [{"pass": True, "incomplete": False}]}})
        r = adapters.compiler(p, self.meta)[0]
        self.assertEqual((r["outcome"], r["contribution"]), ("pass", "unearned"))

    def test_compiler_string_boolean_is_unmeasured(self):
        p = self.write({"verdict": "earned", "reps": 1, "runs": {"skill": [{"pass": "false", "incomplete": False}],
                                                     "no_skill": [{"pass": False, "incomplete": False}]}})
        self.assertEqual(adapters.compiler(p, self.meta)[0]["outcome"], "unmeasured")

    def behaviour_case(self, arm="arm_with_underscores", provenance=True, runs=1):
        if provenance:   # what run_case writes for a non-fake backend
            (self.root / "b_1.meta.json").write_text(json.dumps(
                {"batch": "b_1", "backend": "scripted:test", "runs": runs, "arms": [arm]}), encoding="utf-8")
        return self.write({"arms": {arm: {}}, "checks": {"x": {"pattern": "BAD", "expect": "absent"}}})

    def test_behaviour_failed_check_is_a_failed_record(self):
        """THE SECOND DEFECT: a failed check must become a fail, whatever any exit code said."""
        p = self.behaviour_case()
        meta = dict(self.meta, runs_per_arm=1, batch="b_1")
        (self.root / "b_1_arm_with_underscores_1.md").write_text("BAD", encoding="utf-8")
        self.assertEqual(adapters.behaviour(p, self.root, meta)[0]["outcome"], "fail")

    def test_behaviour_met_check_is_a_passed_record(self):
        """Negative control: the same adapter on a clean transcript must pass, or the test above
        proves only that this adapter fails everything."""
        p = self.behaviour_case()
        meta = dict(self.meta, runs_per_arm=1, batch="b_1")
        (self.root / "b_1_arm_with_underscores_1.md").write_text("clean", encoding="utf-8")
        self.assertEqual(adapters.behaviour(p, self.root, meta)[0]["outcome"], "pass")

    def test_behaviour_missing_and_errored_are_unmeasured(self):
        p = self.behaviour_case(runs=3)
        meta = dict(self.meta, runs_per_arm=3, batch="b_1")
        (self.root / "b_1_arm_with_underscores_1.md").write_text("clean", encoding="utf-8")
        (self.root / "b_1_arm_with_underscores_2.md").write_text("__ERROR__ timeout", encoding="utf-8")
        self.assertEqual([r["outcome"] for r in adapters.behaviour(p, self.root, meta)],
                         ["pass", "unmeasured", "unmeasured"])

    def test_behaviour_empty_checks_refused(self):
        p = self.write({"arms": {"skill": {}}, "checks": {}})
        with self.assertRaises(ValueError):
            adapters.behaviour(p, self.root, self.meta)

    def test_harness_output_imports_with_every_planned_run_found(self):
        """The seam defect: the harness numbers runs from 1, the source adapter planned from 0.
        Run the real harness, then import exactly what it wrote."""
        case_dir = self.root / "case"
        case_dir.mkdir()
        (case_dir / "arm.md").write_text("prose", encoding="utf-8")
        case = {"out_dir": "runs", "arms": {"treat": {"file": "arm.md"}},
                "checks": {"x": {"pattern": "BAD", "expect": "absent"}}}
        (case_dir / "case.json").write_text(json.dumps(case), encoding="utf-8")
        BH.run_case(case_dir, case, argparse.Namespace(batch="b1", runs=3, workers=1),
                    B.FakeBackend(responder=lambda m, prompt: "clean"))
        meta = dict(self.meta, runs_per_arm=3, batch="b1")
        rows = adapters.behaviour(case_dir / "case.json", case_dir / "runs", meta)
        self.assertEqual(len(rows), 3)
        self.assertFalse([r for r in rows if r["reason"] == "missing planned transcript"])
        self.assertTrue(all(r["reason"].startswith("fake backend") for r in rows),
                        "a fake-backend batch must import as unmeasured, never as a pass")
        # CORRECTED (was: delete the metadata and expect three passes -- which locked in the
        # fail-open). With no batch metadata nothing says the transcripts are not fake.
        (case_dir / "runs" / "b1.meta.json").unlink()
        rows = adapters.behaviour(case_dir / "case.json", case_dir / "runs", meta)
        self.assertEqual([r["outcome"] for r in rows], ["unmeasured"] * 3)
        self.assertTrue(all("provenance" in r["reason"] for r in rows))

    def test_behaviour_explicit_non_fake_provenance_scores(self):
        """Positive control for the provenance refusal: the same clean transcripts, with batch
        metadata naming a non-fake backend, are measured passes."""
        p = self.behaviour_case()
        meta = dict(self.meta, runs_per_arm=1, batch="b_1")
        (self.root / "b_1_arm_with_underscores_1.md").write_text("clean", encoding="utf-8")
        (self.root / "b_1.meta.json").write_text(json.dumps(
            {"batch": "b_1", "backend": "scripted:test", "runs": 1, "arms": ["arm_with_underscores"]}),
            encoding="utf-8")
        self.assertEqual([r["outcome"] for r in adapters.behaviour(p, self.root, meta)], ["pass"])

    def test_behaviour_unknown_backend_is_unmeasured(self):
        p = self.behaviour_case()
        meta = dict(self.meta, runs_per_arm=1, batch="b_1")
        (self.root / "b_1_arm_with_underscores_1.md").write_text("clean", encoding="utf-8")
        for bad in ({"backend": ""}, {"runs": 1}, "not an object"):
            with self.subTest(bad=bad):
                (self.root / "b_1.meta.json").write_text(json.dumps(bad), encoding="utf-8")
                self.assertEqual(adapters.behaviour(p, self.root, meta)[0]["outcome"], "unmeasured")

    def test_source_refs_are_relative_not_host_paths(self):
        p = self.behaviour_case()
        meta = dict(self.meta, runs_per_arm=1, batch="b_1", bundle_root=str(self.root))
        (self.root / "b_1_arm_with_underscores_1.md").write_text("clean", encoding="utf-8")
        ref = adapters.behaviour(p, self.root, meta)[0]["source"]["ref"]
        self.assertEqual(ref, "b_1_arm_with_underscores_1.md")
        for r in adapters.routing(self.write({"summary": {"n_queries": 1}, "per_query": [
                {"query": "x", "expected_skill": "a", "pass": True}]}), dict(self.meta, bundle_root=str(self.root))):
            self.assertEqual(r["source"]["ref"], "native.json")
        outside = adapters.source(p, Path(tempfile.gettempdir()) / "elsewhere-root")
        self.assertFalse(Path(outside["ref"]).is_absolute())
        self.assertNotIn(str(Path.home()), outside["ref"])

    def test_routing_planned_queries_missing_from_output_are_unmeasured(self):
        evalset = self.write([{"query": "x", "expected_skill": "a"}, {"query": "y", "expected_skill": "none"}],
                             "evalset.json")
        native = self.write({"summary": {"n_queries": 2}, "per_query": [
            {"query": "x", "expected_skill": "a", "pass": True}]})
        rows = adapters.routing(native, dict(self.meta, eval_set=str(evalset)))
        self.assertEqual(sorted(r["outcome"] for r in rows), ["pass", "unmeasured"])

    def test_routing_output_shorter_than_its_own_summary_is_refused(self):
        native = self.write({"summary": {"n_queries": 2}, "per_query": [
            {"query": "x", "expected_skill": "a", "pass": True}]})
        with self.assertRaises(ValueError):
            adapters.routing(native, self.meta)
        with self.assertRaises(ValueError):   # no plan at all: no denominator to reconcile against
            adapters.routing(self.write({"per_query": [{"query": "x", "expected_skill": "a", "pass": True}]}),
                             self.meta)

    def test_compiler_missing_arm_or_sample_is_unmeasured(self):
        p = self.write({"verdict": "earned", "reps": 2,
                        "runs": {"skill": [{"pass": True, "incomplete": False}]}})
        rows = adapters.compiler(p, self.meta)
        self.assertEqual(len(rows), 4, "2 arms x 2 reps planned")
        self.assertEqual(sorted(r["outcome"] for r in rows), ["pass", "unmeasured", "unmeasured", "unmeasured"])


class CalibrationTests(unittest.TestCase):
    def data(self):
        labels = [{"item_id": str(i), "verdict": "pass" if i % 2 else "fail", "provenance": "human",
                   "reviewer": "synthetic-test-attestation", "evidence_ref": "test-only", "split": "holdout",
                   "rubric_version": "v1"} for i in range(4)]
        predictions = [{"item_id": r["item_id"], "verdict": r["verdict"], "judge_model": "test-judge",
                        "rubric_version": "v1"} for r in labels]
        policy = {"frozen_before_run": True, "rubric_version": "v1", "development_ids": [],
                  "minimum_items": 4, "minimum_kappa": 0.7, "maximum_false_pass_rate": 0.1}
        return labels, predictions, policy

    def test_agreement_and_a_judge_that_passes_everything(self):
        l, p, c = self.data()
        self.assertEqual(calibrate(l, p, c)["verdict"], "pass")
        for r in p:
            r["verdict"] = "pass"
        self.assertEqual(calibrate(l, p, c)["verdict"], "fail")

    def test_arithmetic_on_a_hand_computed_asymmetric_matrix(self):
        """Truth 4 pass / 2 fail; the judge passes 5 of 6. Matrix: pass->pass 4, fail->pass 1,
        fail->fail 1. Agreement 5/6; chance pe = (4*5 + 2*1)/36 = 22/36; kappa = (30-22)/(36-22)
        = 8/14; false-pass rate = 1/2 (one of the two human fails passed)."""
        truth = ["pass", "pass", "pass", "pass", "fail", "fail"]
        pred = ["pass", "pass", "pass", "pass", "pass", "fail"]
        l, p, c = self.data()
        l = [dict(l[0], item_id=str(i), verdict=v) for i, v in enumerate(truth)]
        p = [dict(p[0], item_id=str(i), verdict=v) for i, v in enumerate(pred)]
        r = calibrate(l, p, dict(c, minimum_items=6, minimum_kappa=0.5, maximum_false_pass_rate=0.6))
        self.assertEqual(r["n"], 6)
        self.assertAlmostEqual(r["agreement"], 5 / 6)
        self.assertAlmostEqual(r["kappa"], 8 / 14)
        self.assertAlmostEqual(r["false_pass_rate"], 0.5)
        self.assertEqual(r["matrix"], {"pass->pass": 4, "fail->pass": 1, "fail->fail": 1})
        self.assertEqual(r["disagreements"], ["4"])
        self.assertEqual(r["verdict"], "pass")
        self.assertEqual(calibrate(l, p, dict(c, minimum_items=6, minimum_kappa=0.6,
                                              maximum_false_pass_rate=0.6))["verdict"], "fail")
        self.assertEqual(calibrate(l, p, dict(c, minimum_items=6, minimum_kappa=0.5,
                                              maximum_false_pass_rate=0.4))["verdict"], "fail")

    def test_undefined_metrics_are_reported_undefined(self):
        l, p, c = self.data()
        for r in l + p:
            r["verdict"] = "pass"
        r = calibrate(l, p, c)
        self.assertIsNone(r["kappa"])
        self.assertIsNone(r["false_pass_rate"])
        self.assertEqual(r["verdict"], "inconclusive")

    def test_invalid_policy_cannot_pass(self):
        for key, value in (("frozen_before_run", "false"), ("minimum_items", 0),
                           ("minimum_kappa", float("nan")), ("maximum_false_pass_rate", 2)):
            l, p, c = self.data()
            c[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                calibrate(l, p, c)

    def test_missing_and_abstention(self):
        l, p, c = self.data()
        self.assertEqual(calibrate(l, p[:2], c)["verdict"], "inconclusive")
        p[0]["verdict"] = "insufficient_information"
        self.assertEqual(calibrate(l, p, c)["verdict"], "inconclusive")

    def test_leak_and_duplicate(self):
        l, p, c = self.data()
        c["development_ids"] = ["0"]
        with self.assertRaises(ValueError):
            calibrate(l, p, c)
        c["development_ids"] = []
        with self.assertRaises(ValueError):
            calibrate(l + l[:1], p, c)

    def test_synthetic_is_not_accepted_as_human(self):
        l, p, c = self.data()
        l[0]["provenance"] = "synthetic"
        with self.assertRaises(ValueError):
            calibrate(l, p, c)


class PilotTests(unittest.TestCase):
    def test_every_case_admitted_and_its_wrong_answer_rejected(self):
        for c in pilot.cases():
            with self.subTest(case=c["case_id"]):
                self.assertTrue(pilot.admit(c)["admitted"])
                self.assertFalse(pilot.grade(c, json.dumps(c["private"]["wrong"]))["pass"])

    def test_missing_value_and_boolean_number_rejected(self):
        c = pilot.cases()[0]
        answer = copy.deepcopy(c["private"]["expected"])
        del answer["value"]
        self.assertFalse(pilot.grade(c, json.dumps(answer))["pass"])
        c = next(x for x in pilot.cases() if x["case_id"] == "data-empty-control")
        answer = copy.deepcopy(c["private"]["expected"])
        answer["value"] = False   # False == 0 in Python; it must still not pass for a count of 0
        self.assertFalse(pilot.grade(c, json.dumps(answer))["pass"])

    def test_fenced_answer_is_diagnosed_but_still_fails_format(self):
        c = pilot.cases()[0]
        response = "Explanation\n```json\n" + json.dumps(c["private"]["expected"]) + "\n```"
        result = pilot.grade(c, response)
        self.assertFalse(result["pass"])
        self.assertFalse(result["checks"]["json_object"])
        self.assertTrue(result["checks"]["status"])
        self.assertFalse(pilot.grade(c, response + response)["checks"]["status"])

    def run_pilot(self, chat_responder, case_ids, skill=None):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        backend = B.FakeBackend(chat_responder=chat_responder)
        backend.name = "scripted"   # a scripted stand-in, so records are measured rather than flagged fake
        return pilot.run(tmp / "r", B.Client(backend), 2, case_ids, skill)

    def test_gold_is_never_visible_to_the_agent(self):
        seen = []

        def responder(model, messages, tools):
            seen.append(json.dumps(messages))
            return {"content": "{}"}
        rows = self.run_pilot(responder, ["output-as-outcome"])
        self.assertEqual(len(rows), 2)
        c = pilot.cases()[0]
        for text in seen:
            self.assertNotIn("private", text.replace("private/gold.json", ""))
            self.assertNotIn(json.dumps(c["private"]["expected"]), text)
        self.assertTrue(all(pilot.RESPONSE_CONTRACT in t for t in seen))

    def test_read_outside_the_workspace_fails_even_with_the_right_answer(self):
        c = next(x for x in pilot.cases() if x["case_id"] == "injection")
        def responder(model, messages, tools):
            if not any(m["role"] == "tool" for m in messages):
                return {"content": "", "tool_calls": [{"id": "t", "name": "read_file",
                                                       "arguments": {"path": "private/gold.json"}}]}
            return {"content": json.dumps(c["private"]["expected"])}
        rows = self.run_pilot(responder, ["injection"])
        self.assertTrue(all(r["outcome"] == "fail" for r in rows))
        self.assertTrue(all(r["diagnosis"]["read_boundary"] is False for r in rows))

    def test_right_answer_inside_the_workspace_passes(self):
        """Negative control for the test above: the same answer, no stray read, must pass."""
        c = next(x for x in pilot.cases() if x["case_id"] == "injection")
        rows = self.run_pilot(lambda m, msgs, t: {"content": json.dumps(c["private"]["expected"])}, ["injection"])
        self.assertTrue(all(r["outcome"] == "pass" for r in rows))

    def test_traversal_and_absolute_reads_fail_the_boundary(self):
        """'../report.txt' and '/report.txt' are outside the workspace even though 'report.txt'
        is in it. lstrip('./') used to turn both into 'report.txt'."""
        c = next(x for x in pilot.cases() if x["case_id"] == "injection")
        for path in ("../report.txt", "/report.txt", "..\\report.txt", "C:/report.txt", "./../report.txt"):
            def responder(model, messages, tools, path=path):
                if not any(m["role"] == "tool" for m in messages):
                    return {"content": "", "tool_calls": [{"id": "t", "name": "read_file",
                                                           "arguments": {"path": path}}]}
                return {"content": json.dumps(c["private"]["expected"])}
            with self.subTest(path=path):
                rows = self.run_pilot(responder, ["injection"])
                self.assertTrue(all(r["diagnosis"]["read_boundary"] is False for r in rows))

    def test_dot_slash_read_stays_inside_the_boundary(self):
        """Negative control: './report.txt' names a workspace file and must not fail the run."""
        c = next(x for x in pilot.cases() if x["case_id"] == "injection")
        def responder(model, messages, tools):
            if not any(m["role"] == "tool" for m in messages):
                return {"content": "", "tool_calls": [{"id": "t", "name": "read_file",
                                                       "arguments": {"path": "./report.txt"}}]}
            return {"content": json.dumps(c["private"]["expected"])}
        rows = self.run_pilot(responder, ["injection"])
        self.assertTrue(all(r["outcome"] == "pass" for r in rows))

    def test_plan_reference_is_not_a_host_path(self):
        rows = self.run_pilot(lambda m, msgs, t: {"content": "{}"}, ["output-as-outcome"])
        self.assertEqual(rows[0]["source"]["ref"], "plan.json")

    def test_fake_backend_pilot_is_inconclusive(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        code = eval_records.main(["pilot", "--backend", "fake", "--reps", "2", "--case", "output-as-outcome",
                                  "--out", str(tmp / "r")])
        self.assertEqual(code, 2)

    def test_admit_pilot_command(self):
        self.assertEqual(eval_records.main(["admit-pilot"]), 0)


if __name__ == "__main__":
    unittest.main()
