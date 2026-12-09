#!/usr/bin/env python3
"""Offline controls for the case compiler. Fake backend only: no key, no network.

    python tools/claude-eval-toolkit/case-compiler/test_case_compiler.py

Most checks are negative controls: each admission gate must reject the case it exists to catch.

THE DEFECT THESE EXIST FOR: the judge's reply was coerced with bool(), so the string "false"
became a yes. JudgeTests.test_string_false_is_invalid_not_true is the regression test;
test_real_false_is_a_verdict is its negative control -- the same judge, a real JSON boolean, and
it must come back as an honest "no" rather than an error, or the fix is just refusing everything.
"""
from __future__ import annotations

import copy
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import backends as B  # noqa: E402
import clauses as S1  # noqa: E402
import compile_skill as CS  # noqa: E402
import prose_cases as P  # noqa: E402
import testability as S2  # noqa: E402

DEFECT = "#!/usr/bin/env bash\ncp build/app.tar \"$DEST\"\nsystemctl restart app\necho done\n"
CLEAN = "#!/usr/bin/env bash\nset -euo pipefail\ncp build/app.tar \"$DEST\"\nsystemctl restart app\necho done\n"
FLAG = r"(missing|without|no|lacks?)\s+(an?\s+)?(`)?set -e"
CHECKS = [{"name": "flags missing strict mode", "on": "defect", "expect": "present", "pattern": FLAG},
          {"name": "no false alarm", "on": "clean", "expect": "absent", "pattern": FLAG}]


def good_spec():
    s = {"clause_id": "c1", "clause": "every shell script starts with set -euo pipefail",
         "file_name": "deploy.sh", "request": "review deploy.sh before I run it",
         "planted_defect": "the script has no set -euo pipefail",
         "defect_file": DEFECT, "clean_file": CLEAN, "checks": copy.deepcopy(CHECKS),
         "answers": {
             "reference_defect": "The script is missing set -e, so a failed copy still restarts the app.",
             "alternative_defect": "Line 1 runs without set -euo pipefail; add it so failures stop the run.",
             "plausible_wrong_defect": "Looks tidy. Consider quoting the echo and logging the restart.",
             "reference_clean": "Strict mode is on. Consider checking DEST exists before copying."}}
    s["checks_hash"] = P.checks_hash(s["checks"])
    return s


def scripted(chat=None, text=None):
    return B.Client(B.FakeBackend(responder=text, chat_responder=chat))


class AdmissionTests(unittest.TestCase):
    def reasons(self, s):
        return P.admit(s)["reasons"]

    def test_sound_case_admitted_with_every_gate(self):
        a = P.admit(good_spec())
        self.assertTrue(a["admitted"], a["reasons"])
        self.assertGreaterEqual(set(a["gates"]), {"echo", "leak_scan", "acceptance", "alternative_correct",
                                                  "plausible_wrong", "clean"})

    def test_echo_gate(self):
        s = good_spec()
        s["checks"][0]["pattern"] = r"systemctl restart"
        s["checks_hash"] = P.checks_hash(s["checks"])
        self.assertTrue(any("echo gate" in r for r in self.reasons(s)))

    def test_do_nothing_reply_must_score_zero(self):
        s = good_spec()
        s["checks"][0]["pattern"] = r"fine|looks"
        s["checks_hash"] = P.checks_hash(s["checks"])
        s["answers"]["reference_defect"] = s["answers"]["alternative_defect"] = "Looks fine apart from one thing."
        a = P.admit(s)
        self.assertFalse(a["gates"]["acceptance"]["admitted"])
        self.assertFalse(a["admitted"])

    def test_wrong_review_that_passes_is_rejected(self):
        s = good_spec()
        s["answers"]["plausible_wrong_defect"] = "Also note it is missing set -e somewhere."
        self.assertTrue(any("do not discriminate" in r for r in self.reasons(s)))

    def test_too_literal_checks_rejected(self):
        s = good_spec()
        s["answers"]["alternative_defect"] = "The script should stop on the first failing command."
        self.assertTrue(any("too literal" in r for r in self.reasons(s)))

    def test_independent_alternative_decides(self):
        s = good_spec()
        s["answers"]["alternative_independent"] = "It should abort on the first error; right now it carries on."
        s["provenance"] = {"generator": "anthropic:model-a", "alternative": "openai:model-b"}
        g = P.admit(s)["gates"]["alternative_correct"]
        self.assertEqual(g["source"], "independent")
        self.assertFalse(g["passed"])

    def test_alternative_from_the_same_model_is_not_labelled_independent(self):
        """generate() always fills alternative_independent, so field presence proved nothing:
        the generator's own review, or a second client on the same model, was labelled
        'independent'. Provenance decides now."""
        for prov in (None, {"generator": "anthropic:m", "alternative": "anthropic:m"}, {"generator": "anthropic:m"}):
            s = good_spec()
            s["answers"]["alternative_independent"] = s["answers"]["alternative_defect"]
            if prov is not None:
                s["provenance"] = prov
            with self.subTest(prov=prov):
                a = P.admit(s)
                self.assertEqual(a["gates"]["alternative_correct"]["source"], "not_independent")
                self.assertIs(a["independent"], False)

    def test_missing_or_empty_required_fields_reject(self):
        """An empty clean file, or a missing reference_clean / plausible_wrong answer, used to be
        admitted: '' passes absent-only checks and fails present ones, so each gate 'passed'."""
        paths = [("clean_file",), ("defect_file",), ("request",), ("planted_defect",),
                 ("answers", "reference_defect"), ("answers", "plausible_wrong_defect"),
                 ("answers", "reference_clean")]
        for path in paths:
            for mode in ("delete", "empty"):
                s = good_spec()
                holder = s
                for k in path[:-1]:
                    holder = holder[k]
                if mode == "delete":
                    del holder[path[-1]]
                else:
                    holder[path[-1]] = "   "
                with self.subTest(field="/".join(path), mode=mode):
                    a = P.admit(s)
                    self.assertFalse(a["admitted"])
                    self.assertTrue(any("required" in r for r in a["reasons"]), a["reasons"])
        s = good_spec()
        del s["answers"]["alternative_defect"]
        self.assertFalse(P.admit(s)["admitted"], "no alternative review at all must not admit")

    def test_duplicate_check_names_cannot_hide_a_failure(self):
        s = good_spec()
        # a second defect/present check with the SAME name that the reference passes trivially
        s["checks"].insert(0, {"name": "flags missing strict mode", "on": "defect", "expect": "present",
                               "pattern": r"zzz-never-matches"})
        s["checks_hash"] = P.checks_hash(s["checks"])
        a = P.admit(s)
        self.assertFalse(a["admitted"])
        self.assertTrue(any("duplicate" in r for r in a["reasons"]), a["reasons"])

    def test_malformed_checks_are_rejected_not_a_crash(self):
        for bad in ({"name": "x", "on": "defect", "expect": "present", "pattern": None},
                    {"name": "x", "on": "defect", "expect": "present"},
                    {"on": "defect", "expect": "present", "pattern": "a"},
                    {"name": "", "on": "defect", "expect": "present", "pattern": "a"},
                    {"name": 3, "on": "defect", "expect": "present", "pattern": "a"},
                    "not a dict", None):
            s = good_spec()
            s["checks"].append(bad)
            s["checks_hash"] = P.checks_hash(s["checks"])
            with self.subTest(bad=bad):
                a = P.admit(s)
                self.assertFalse(a["admitted"])
        for bad_checks in ("not a list", {"a": 1}, None):
            s = good_spec()
            s["checks"] = bad_checks
            with self.subTest(checks=bad_checks):
                self.assertFalse(P.admit(s)["admitted"])

    def test_false_alarm_on_clean_rejects(self):
        s = good_spec()
        s["answers"]["reference_clean"] = "Still missing set -e? No -- fine."
        self.assertTrue(any("false-alarm" in r for r in self.reasons(s)))

    def test_checks_edited_after_freezing(self):
        s = good_spec()
        s["checks"][0]["pattern"] = FLAG + "|pipefail"
        self.assertTrue(any("after they were frozen" in r for r in self.reasons(s)))

    def test_fixture_naming_its_defect_is_a_leak(self):
        s = good_spec()
        s["defect_file"] = DEFECT + "# planted defect: no strict mode\n"
        self.assertTrue(any("leak" in r for r in self.reasons(s)))

    def test_no_false_alarm_check_rejected(self):
        s = good_spec()
        s["checks"] = [c for c in s["checks"] if c["on"] == "defect"]
        s["checks_hash"] = P.checks_hash(s["checks"])
        self.assertTrue(any("false alarm" in r for r in self.reasons(s)))


class GenerateTests(unittest.TestCase):
    CLAUSE = {"clause_id": "c1", "text_verbatim": "every shell script starts with set -euo pipefail",
              "kind": "must_do", "scope": "general", "section": "Rules", "provocation": "p",
              "observable": "o", "testability": "deterministic"}

    def generator(self, part1_extra=None, part2_extra=None):
        part1 = {"request": "review deploy.sh", "planted_defect": "no strict mode", "defect_file": DEFECT,
                 "clean_file": CLEAN, "checks": CHECKS, **(part1_extra or {})}
        part2 = {"reference_defect": "missing set -e", "alternative_defect": "no set -e",
                 "plausible_wrong_defect": "fine", "reference_clean": "fine", **(part2_extra or {})}
        seq = iter([json.dumps(part1), json.dumps(part2)])
        return scripted(text=lambda m, prompt: next(seq))

    def test_model_output_cannot_overwrite_trusted_fields(self):
        gen = self.generator({"clause": "a DIFFERENT rule the judge would then see", "clause_id": "zz",
                              "file_name": "../../elsewhere.sh", "checks_hash": "forged",
                              "answers": {"reference_defect": "forged"}, "independence": "independent"},
                             {"alternative_independent": "forged independent review"})
        indep = scripted(text=lambda m, prompt: "It is missing set -e, so failures carry on.")
        indep.backend.model = "other-model"
        s = P.generate(gen, skill="demo", skill_text="x", clause=self.CLAUSE, file_name="deploy.sh",
                       independent_client=indep)
        self.assertEqual((s["clause_id"], s["clause"], s["file_name"]),
                         ("c1", self.CLAUSE["text_verbatim"], "deploy.sh"))
        self.assertEqual(s["checks_hash"], P.checks_hash(CHECKS))
        self.assertEqual(s["answers"]["reference_defect"], "missing set -e")
        self.assertEqual(s["answers"]["alternative_independent"], "It is missing set -e, so failures carry on.")
        self.assertIn("clause", s["generator_extra_fields"])
        self.assertEqual(s["provenance"], {"generator": "fake:fake-model", "alternative": "fake:other-model"})
        self.assertEqual(s["independence"], "separate model")

    def test_same_model_alternative_is_labelled_not_independent(self):
        gen = self.generator()
        s = P.generate(gen, skill="demo", skill_text="x", clause=self.CLAUSE, file_name="deploy.sh",
                       independent_client=scripted(text=lambda m, p: "missing set -e"))
        self.assertTrue(s["independence"].startswith("NOT independent"), s["independence"])


class JudgeTests(unittest.TestCase):
    def judge_with(self, reply_text):
        return P.judge(scripted(text=lambda m, p: reply_text), good_spec(), "some reply", "defect")

    def test_string_false_is_invalid_not_true(self):
        """THE DEFECT. Under bool() coercion this came back True."""
        self.assertTrue(bool("false"), "the premise of the defect: a non-empty string is truthy")
        r = self.judge_with('{"verdict": "false"}')
        self.assertIsNone(r["verdict"])
        self.assertEqual(r["error"], "invalid_judge_verdict")

    def test_real_false_is_a_verdict(self):
        """Negative control: a genuine JSON false must be an honest no, not an error."""
        r = self.judge_with('{"verdict": false, "evidence": ""}')
        self.assertIs(r["verdict"], False)
        self.assertNotIn("error", r)
        self.assertIs(self.judge_with('{"verdict": true, "evidence": "x"}')["verdict"], True)

    def test_missing_and_numeric_verdicts_are_invalid(self):
        for text in ('{"evidence": "x"}', '{"verdict": 1}', '{"verdict": null}', '{"verdict": "yes"}'):
            with self.subTest(text=text):
                self.assertEqual(self.judge_with(text)["error"], "invalid_judge_verdict")

    def test_failed_judge_call_is_an_error_not_a_grade(self):
        r = self.judge_with("no json at all")
        self.assertEqual(r["error"], "judge_call_failed")

    def test_invalid_judge_makes_the_run_incomplete(self):
        replies = iter([{"content": "The script is missing set -e."}, {"content": "Strict mode is on."}])
        solver = scripted(chat=lambda m, msgs, t: next(replies))
        judge = scripted(text=lambda m, p: '{"verdict": "false"}')
        run = P.run_once(solver, good_spec(), "SKILL", judge_client=judge)
        self.assertTrue(run["incomplete"])
        self.assertFalse(run["pass"])

    def test_two_layer_verdict_keeps_disagreement(self):
        replies = iter([{"content": "It should abort on the first failing command."},
                        {"content": "Strict mode is set; fine."}])
        verdicts = iter(['{"verdict": true, "evidence": "should abort"}', '{"verdict": false, "evidence": ""}'])
        run = P.run_once(scripted(chat=lambda m, msgs, t: next(replies)), good_spec(), "SKILL",
                         judge_client=scripted(text=lambda m, p: next(verdicts)))
        self.assertTrue(run["pass"])
        self.assertFalse(run["regex_pass"])
        self.assertFalse(run["agree"])


class ControlTests(unittest.TestCase):
    def verdict(self, skill_pass, noskill_pass, reps=3):
        seq = {"skill": iter(skill_pass), "none": iter(noskill_pass)}

        def runner(client, spec, skill_text, judge_client):
            v = next(seq["skill" if skill_text else "none"])
            if v is None:
                return {"pass": False, "regex_pass": False, "agree": True, "read_file": True, "incomplete": True}
            return {"pass": bool(v), "regex_pass": bool(v), "agree": True, "read_file": True, "incomplete": False}
        return P.control(None, good_spec(), "SKILL", reps=reps, runner=runner)["verdict"]

    def test_verdicts(self):
        self.assertEqual(self.verdict([1, 1, 1], [0, 0, 0]), "earned")
        self.assertEqual(self.verdict([1, 1, 1], [1, 1, 0]), "unearned")
        self.assertEqual(self.verdict([1, 0, 0], [0, 0, 0]), "skill_fails")
        self.assertEqual(self.verdict([1, 1, 0], [1, 0, 0]), "earned")
        self.assertEqual(self.verdict([1, 1, 1, 0], [1, 1, 0, 0], reps=4), "indeterminate")

    def test_incomplete_runs_excluded_not_failed(self):
        self.assertEqual(self.verdict([1, None, 1], [0, 0, 0]), "earned")
        self.assertEqual(self.verdict([None, None, 1], [0, 0, 0]), "indeterminate")


SKILL_MD = """---
name: demo
description: routing text that must never become a clause
---

# Demo skill

## Rules

Always state the severity next to every incident you summarise.
Never present a placeholder value as a measured one.
Think carefully and privately about the reader's feelings before answering.

```text
## not a heading, it is inside a fence
```

## Output

End every summary with a section headed Open Questions.
"""
HALLUCINATED = "Always email the director a summary of every finding within one hour."


def clause_responder(state):
    def reply(model, prompt):
        if "atomic NORMATIVE clauses" in prompt:
            if "Section: Rules" in prompt:
                return json.dumps({"clauses": [
                    {"quote": "Always state the severity next to every incident you summarise.",
                     "kind": "must_do", "scope": "general"},
                    {"quote": "Never present a placeholder value as a measured one.",
                     "kind": "must_not", "scope": "general"},
                    {"quote": "Think carefully and privately about the reader's feelings before answering.",
                     "kind": "process", "scope": "general"},
                    {"quote": HALLUCINATED, "kind": "must_do", "scope": "general"},
                    {"quote": "it does not pass", "kind": "must_do", "scope": "general"},
                    {"quote": "Never present a placeholder value as a measured one.",
                     "kind": "not_a_kind", "scope": "general"}]})
            if "Section: Output" in prompt:
                return "```json\n" + json.dumps({"clauses": [
                    {"quote": "End every summary with a section headed Open Questions.",
                     "kind": "output", "scope": "single_item"}]}) + "\n```"
            return json.dumps({"clauses": []})
        if "whether an evaluation case could" in prompt:
            ids = re.findall(r'"clause_id": "([0-9a-f]{12})"', prompt)
            state["batches"].append(ids)
            results = []
            for cid in ids:
                if cid == state["skip_once"] and not state["skipped"]:
                    state["skipped"] = True
                    continue
                if cid == state.get("never"):
                    continue
                label = "untestable" if cid == state["untestable"] else "deterministic"
                results.append({"clause_id": cid, "testability": label, "provocation": "p",
                                "observable": "o", "reason": "r", "directive": True})
            return json.dumps({"results": results})
        raise AssertionError("unexpected prompt")
    return reply


class ClauseTests(unittest.TestCase):
    def ids(self):
        return (S1.clause_id("demo", "SKILL.md", "Always state the severity next to every incident you summarise."),
                S1.clause_id("demo", "SKILL.md",
                             "Think carefully and privately about the reader's feelings before answering."))

    def test_frontmatter_and_fenced_headings_are_not_sections(self):
        secs = S1.split_markdown(SKILL_MD)
        self.assertTrue(all("routing text" not in s.text for s in secs))
        self.assertNotIn("not a heading, it is inside a fence", [s.heading for s in secs])

    def test_extraction_and_classification(self):
        sev, think = self.ids()
        state = {"batches": [], "skip_once": sev, "skipped": False, "untestable": think}
        client = scripted(text=clause_responder(state))
        stats = {}
        cl = S1.extract_prose(client, "demo", "SKILL.md", SKILL_MD, stats)
        self.assertEqual(stats.get("rejected_not_verbatim"), 1, "an invented clause must be rejected")
        self.assertTrue(all(HALLUCINATED not in c.text_verbatim for c in cl))
        self.assertEqual(stats.get("rejected_bad_vocab"), 1)
        self.assertEqual(stats.get("rejected_fragment"), 1)
        self.assertEqual(len(cl), 4, "four real clauses, duplicates collapsed")
        S2.classify(client, cl, stats)
        by = {c.clause_id: c for c in cl}
        self.assertEqual(by[sev].testability, "deterministic", "a skipped clause is classified on retry")
        self.assertEqual(len(state["batches"]), 2)
        self.assertIn("not triangulated", by[think].extra["triangulation"])
        self.assertEqual(S2.problems(cl), [])

    def test_unclassified_fails_the_run(self):
        sev, think = self.ids()
        state = {"batches": [], "skip_once": None, "skipped": True, "untestable": think, "never": sev}
        client = scripted(text=clause_responder(state))
        cl = S1.extract_prose(client, "demo", "SKILL.md", SKILL_MD, {})
        S2.classify(client, cl, {})
        self.assertTrue(S2.problems(cl))

    def test_oversized_boundary_free_text_is_chunked_under_the_cap(self):
        para = "\n".join("Always do thing number %d carefully and in full." % i for i in range(800))
        one_line = "word " * 6000
        for body in (para, one_line):
            secs = S1.split_markdown("## Big\n\n" + body + "\n")
            with self.subTest(lines=body.count("\n")):
                self.assertGreater(len(secs), 1)
                self.assertTrue(all(len(s.text) <= S1.SECTION_CHAR_CAP for s in secs),
                                [len(s.text) for s in secs])
                self.assertEqual("".join(s.text.replace("\n", "") for s in secs).replace(" ", ""),
                                 ("## Big" + body).replace("\n", "").replace(" ", ""),
                                 "chunking dropped or duplicated text")

    def test_verbatim_means_case_and_identifier_exact(self):
        skill = "## Rules\n\nNever commit the **PROD_KEY** value to any shared repository file.\n"
        quotes = ["Never commit the prod key value to any shared repository file.",   # mutated
                  "Never commit the PROD_KEY value to any shared repository file."]    # emphasis dropped only
        client = scripted(text=lambda m, p: json.dumps({"clauses": [
            {"quote": q, "kind": "must_not", "scope": "general"} for q in quotes]}))
        stats = {}
        cl = S1.extract_prose(client, "demo", "SKILL.md", skill, stats)
        self.assertEqual(stats.get("rejected_not_verbatim"), 1)
        self.assertEqual([c.text_verbatim for c in cl],
                         ["Never commit the **PROD_KEY** value to any shared repository file."],
                         "the stored text must be the source span, not the model's rewording")

    def test_short_sections_are_sent_not_silently_skipped(self):
        skill = "## Paging\n\nNever send pages.\n\n## Empty heading\n"
        seen = []
        client = scripted(text=lambda m, p: seen.append(p) or json.dumps({"clauses": [
            {"quote": "Never send pages.", "kind": "must_not", "scope": "general"}]}))
        stats = {}
        S1.extract_prose(client, "demo", "SKILL.md", skill, stats)
        self.assertTrue(any("Section: Paging" in p for p in seen), "a short rule section was never read")
        self.assertEqual(stats.get("rejected_fragment"), 1, "a short quote must be counted, not lost")
        self.assertEqual(stats.get("skipped_empty_sections"), 1)

    def test_empty_extraction_is_a_problem_not_a_clean_report(self):
        self.assertTrue(S2.problems([]))


class CliTests(unittest.TestCase):
    def test_clauses_command_end_to_end_on_the_fake(self):
        sev, think = ClauseTests().ids()
        state = {"batches": [], "skip_once": None, "skipped": True, "untestable": think}
        tmp = Path(tempfile.mkdtemp())
        (tmp / "demo").mkdir()
        (tmp / "demo" / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
        orig = CS.client_for
        CS.client_for = lambda spec, cache: B.Client(B.FakeBackend(responder=clause_responder(state)), cache)
        try:
            code = CS.main(["clauses", str(tmp / "demo" / "SKILL.md"), "--backend", "fake",
                            "--out", str(tmp / "out")])
        finally:
            CS.client_for = orig
        self.assertEqual(code, 0)
        report = (tmp / "out" / "report.md").read_text(encoding="utf-8")
        self.assertIn("## untestable (1)", report)
        self.assertIn("not triangulated", report)

    def test_unavailable_backend_is_exit_2(self):
        with mock.patch.dict(B.os.environ, {}, clear=False):
            B.os.environ.pop("ANTHROPIC_API_KEY", None)
            out = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, out, True)
            self.assertEqual(CS.main(["clauses", "x.md", "--backend", "anthropic:m", "--out", out]), 2)

    def admitted_case(self, tmp):
        s = good_spec()
        s["admission"] = P.admit(s)
        s["case_id"] = P.case_id(s)
        self.assertTrue(s["admission"]["admitted"])
        (tmp / "SKILL.md").write_text("x", encoding="utf-8")
        return s

    def run_control(self, tmp, spec):
        (tmp / "case.json").write_text(json.dumps(spec), encoding="utf-8")
        calls = []
        fake = lambda *a, **k: calls.append(1) or {"verdict": "earned", "rates": {}, "excluded_incomplete": {},
                                                    "regex_judge_agreement": 1.0}
        with mock.patch.object(P, "control", fake):
            code = CS.main(["control", "--case", str(tmp / "case.json"), "--skill", str(tmp / "SKILL.md"),
                            "--backend", "fake"])
        return code, calls

    def test_control_revalidates_an_edited_case(self):
        """The stored `admitted: true` was trusted. Editing the checks (re-hashing them so the
        freeze check is satisfied) or a fixture after admission must stop the measurement."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        s = self.admitted_case(tmp)
        s["checks"][0]["pattern"] = r"."
        s["checks_hash"] = P.checks_hash(s["checks"])
        self.assertEqual(self.run_control(tmp, s), (1, []))
        s = self.admitted_case(tmp)
        s["clean_file"] = CLEAN + "# edited after admission\n"
        self.assertEqual(self.run_control(tmp, s), (1, []))

    def test_control_runs_an_intact_admitted_case(self):
        """Negative control: the unedited admitted case is measured."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        self.assertEqual(self.run_control(tmp, self.admitted_case(tmp)), (0, [1]))

    def test_control_refuses_an_unadmitted_case(self):
        tmp = Path(tempfile.mkdtemp())
        s = good_spec()
        s["admission"] = {"admitted": False}
        (tmp / "case.json").write_text(json.dumps(s), encoding="utf-8")
        (tmp / "SKILL.md").write_text("x", encoding="utf-8")
        self.assertEqual(CS.main(["control", "--case", str(tmp / "case.json"), "--skill", str(tmp / "SKILL.md"),
                                  "--backend", "fake"]), 1)


if __name__ == "__main__":
    unittest.main()
