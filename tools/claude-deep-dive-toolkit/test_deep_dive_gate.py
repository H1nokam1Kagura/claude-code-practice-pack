#!/usr/bin/env python3
"""Tests for deep_dive_gate.py. Stdlib unittest only, so it runs where pytest is not installed:

    python tools/claude-deep-dive-toolkit/test_deep_dive_gate.py

Four properties carry the weight, and each has controls in both polarities:

  * negative controls -- a question WITHOUT a valid 'human-shaped:' line is denied or blocked, and the same
    question WITH one passes;
  * fail-open -- an exception anywhere inside the gate lets the action through, in-process and end to end;
  * bounded -- a rewrite is re-blocked at most once, and a block is emitted only once its ownership record is
    written, so the gate never blocks two continuations in a row (unwritable state, missing transcript);
  * the classifier plug can only turn an ambiguous block into a pass, never add a block, and any failure of
    the plug leaves the lint's verdict standing.
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import deep_dive_gate as gate

HERE = Path(__file__).resolve().parent
HOOK = HERE / "deep_dive_gate.py"
SNIPPET = HERE / "settings-hook-snippet.json"
ENV_VARS = ("DEEP_DIVE_HEADLESS", "CLAUDE_CODE_ENTRYPOINT", "DEEP_DIVE_CLASSIFIER_CMD",
            "DEEP_DIVE_CLASSIFIER_TIMEOUT_S", "DEEP_DIVE_CLASSIFIER_PASS_BELOW", "DEEP_DIVE_GATE_LOG",
            "DEEP_DIVE_GATE_STATE")
EM = "\u2014"
WORK = "Work summary.\n\nStep one done.\nStep two done.\nStep three done.\n"


class GateCase(unittest.TestCase):
    """Every test runs as an interactive window with no classifier, and block records go to a per-test folder,
    never the live state directory."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for var in ENV_VARS:
            os.environ.pop(var, None)
        state = mock.patch.object(gate, "STATE", self.tmp / "gate-state")
        state.start()
        self.addCleanup(state.stop)

    def write_t(self, text, name="t.jsonl"):
        t = self.tmp / name
        t.write_text(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}),
                     encoding="utf-8")
        return str(t)

    def stop(self, text, **extra):
        return gate.stop({"transcript_path": self.write_t(text), **extra})

    def stop_p(self, text, **extra):
        """A Stop. With stop_hook_active=True it is THIS hook's rewrite continuation (its own block is recorded
        first) unless own_block=False, which models another Stop hook's continuation."""
        own = extra.pop("own_block", True)
        payload = {"transcript_path": self.write_t(text), "session_id": "s1", **extra}
        if extra.get("stop_hook_active") and own:
            gate._mark_own_block(payload)
        return gate.stop(payload)

    def fresh_state(self, name):
        gate.STATE = self.tmp / name   # restored by the patcher in setUp


def denied(out):
    return bool(out) and out["hookSpecificOutput"]["permissionDecision"] == "deny"


def ordinary_not_rewrite(out):
    """A block that is the ordinary first-pass judgement: neither the rewrite re-block nor correction-only."""
    return bool(out and out["decision"] == "block" and not out["reason"].startswith("Rewrite blocked")
                and "short correction" not in out["reason"].lower())


# ---- the Stop matcher: decision hand-offs block; reports of outcomes do not -----------------------------------
BLOCK = [
    # A heading plus bare labels, no question mark anywhere.
    "**Decisions only you can make:**\n1. Who owns the billing migration.\n2. Who signs the release notes.",
    "Unless you redirect me, I'll start on the cache profile next.",
    "## Open questions:\n- keep the order or seal early",
    "This is blocked on you: the launch approval expired.",
    "That one is for you to decide.",
    "Only you can rule on the retry policy.",
    "Should I proceed with the merge?",
    "Is that your call?",
]
PASS = [
    "Pushed as 28529795. The parser passes 11 tests.",
    "Nothing needs your decision; all four items are settled.",
    "The reviewer-role question doesn't need you: the spec already assigns those roles.",
    "This does not need your sign-off.",
    "Nothing is waiting on you.",
    "Renewing it is a spend decision for that job's owner, needed only if the job runs again.",
    "Decided: the extra test stratum is added to the plan (S6).",
    "The gate matches `Decisions only you can make` headings now.",
]


class TestStopMatcher(GateCase):
    def test_decision_handoffs_block(self):
        for text in BLOCK:
            with self.subTest(text=text):
                self.assertTrue(self.stop(text))

    def test_outcome_reports_pass(self):
        for text in PASS:
            with self.subTest(text=text):
                self.assertIsNone(self.stop(text))

    def test_report_lines_about_other_work_pass(self):
        for text in ("Lane B needs you to have merged #1490 before it can rebase; nothing to do.",
                     "- quiet-otter: waiting on your-side CI, no action",
                     "Open questions: none.",
                     "The HITL label was removed",
                     "I told the reviewer: tell me which file failed.",
                     "> Is that your call?\nQuoted from the reviewer's note; settled: it was."):
            with self.subTest(text=text):
                self.assertIsNone(self.stop(text))
                if not text.startswith(">"):
                    # the whole-message matcher would have blocked each: the narrowing is what passes them
                    self.assertTrue(gate.DECISION.search(gate.scrub(text)))

    def test_tail_only_except_the_unambiguous_forms(self):
        buried = ("Status at 03:10.\nThe slide is your call, per the old plan.\n\nRebuilt the deck.\n"
                  "CI green on #12.\nPushed abc123.\nMerged #13.\nNo open items.")
        strong = ("Status at 03:10.\nDo you want me to rebuild the slide too\n\nRebuilt the deck.\n"
                  "CI green on #12.\nPushed abc123.\nMerged #13.")
        self.assertIsNone(self.stop(buried))
        self.assertTrue(gate.DECISION.search(gate.scrub(buried)))
        self.assertTrue(self.stop(strong))

    def test_added_forms_block(self):
        for text in ("The next step is yours if you want the slide rebuilt.", "Your move."):
            with self.subTest(text=text):
                self.assertTrue(self.stop(text))
                self.assertFalse(gate.DECISION.search(gate.scrub(text)))

    def test_heading_needs_items(self):
        self.assertTrue(self.stop("Done.\n## Open questions:\n- keep the order or seal early"))
        self.assertTrue(self.stop("Done.\nOpen questions: who signs the release notes"))
        self.assertIsNone(self.stop("Done.\nOpen questions:"))

    def test_action_handover_blocks_in_any_paragraph(self):
        tail = "\n\nRebuilt the deck.\nCI green on #12.\nPushed abc123.\nNo open items."
        for head in ("Decision needed: merge #1490 into main now or hold it.",
                     "Whether to delete the stale worktrees is your call.",
                     "Your call on deploying the app tonight."):
            with self.subTest(head=head):
                self.assertTrue(gate.stop_handover(head + tail))
                self.assertTrue(self.stop(head + tail))
        for head in ("The slide colour is your call, per the old plan.",            # no action verb
                     "Your call was right. We merged it yesterday after review.",   # verb in another sentence
                     "- quiet-otter: decision needed on the merge, no action",      # third-party report line
                     "> Decision needed: merge it?"):                               # quoted
            with self.subTest(head=head):
                self.assertIsNone(gate.stop_handover(head + tail))

    def test_nothing_else_waiting_on_you_is_a_report(self):
        self.assertIsNone(self.stop("Merged #12.\n\nNothing else is waiting on you."))
        self.assertIsNone(self.stop("Nothing else needs your decision today."))


# ---- negative controls: the classification line is what lets a question through -------------------------------
CLASS_GOV = "human-shaped: human-reserved " + EM + " sign-off authority is an owner ruling; no data names a signer"
NON_MECH_QUESTION = "One question only you can answer: who signs off on releases, you alone or a named reviewer?"
REWORDED_TWO = (
    "Two questions only you can answer:\n"
    "1. Should the rollout cover the EU region as well as the US region?\n"
    "2. Who signs off on releases, you alone or a named reviewer?"
)
CLASSIFIED_TWO = REWORDED_TWO + (
    "\n- human-shaped: trajectory " + EM + " adding a region changes the plan's scope, which the plan leaves open"
    "\n- **Human-shaped:** HUMAN-RESERVED: sign-off authority is an owner ruling"
)

ASK_PAYLOAD = {"tool_name": "AskUserQuestion", "session_id": "q1", "tool_input": {"questions": [{
    "question": "Delete the shared production table now? It cannot be recovered after the retention window.",
    "header": "Prod delete", "multiSelect": False,
    "options": [{"label": "Delete", "description": "human-shaped: irreversible " + EM + " the drop cannot be undone"},
                {"label": "Keep", "description": "Nothing changes."}]}]}}
ASK_UNCLASSIFIED = {"tool_name": "AskUserQuestion", "session_id": "q2", "tool_input": {"questions": [{
    "question": "Which branch should I rebase onto?", "header": "Rebase", "multiSelect": False,
    "options": [{"label": "main", "description": "x"}, {"label": "dev", "description": "y"}]}]}}


def _copy(obj):
    return json.loads(json.dumps(obj))


class TestAskNegativeControls(GateCase):
    def test_question_without_a_line_is_denied_and_with_one_passes(self):
        self.assertTrue(denied(gate.ask(ASK_UNCLASSIFIED)))
        fixed = _copy(ASK_UNCLASSIFIED)
        fixed["tool_input"]["questions"][0]["options"][0]["description"] = (
            "human-shaped: design " + EM + " changes which branch the release train is cut from")
        self.assertIsNone(gate.ask(fixed))

    def test_judged_on_content_not_a_retry_window(self):
        self.assertIsNone(gate.ask(ASK_PAYLOAD))                       # a legitimate first ask passes
        self.assertIsNone(gate.ask({**ASK_PAYLOAD, "session_id": "fresh"}))
        self.assertTrue(denied(gate.ask(ASK_UNCLASSIFIED)))           # unclassified first ask: denied
        self.assertTrue(denied(gate.ask(ASK_UNCLASSIFIED)))           # ... and its unchanged re-ask too

    def test_line_in_the_question_text_counts(self):
        inline = {"tool_name": "AskUserQuestion", "tool_input": {"questions": [{
            "question": "Publish the scorecard to the partner site?\nhuman-shaped: external " + EM + " sharing "
                        "outside the organisation was never authorised", "header": "Publish", "multiSelect": False,
            "options": [{"label": "Publish", "description": "goes live"},
                        {"label": "Hold", "description": "stays internal"}]}]}}
        self.assertIsNone(gate.ask(inline))

    def test_a_class_outside_the_list_does_not_count(self):
        bad = _copy(ASK_PAYLOAD)
        bad["tool_input"]["questions"][0]["options"][0]["description"] = "human-shaped: preference " + EM + " faster"
        self.assertTrue(denied(gate.ask(bad)))

    def test_one_line_per_question(self):
        two = _copy(ASK_PAYLOAD)
        two["tool_input"]["questions"].append(ASK_UNCLASSIFIED["tool_input"]["questions"][0])
        self.assertTrue(denied(gate.ask(two)))
        # two valid lines on Q1 and none on Q2 must not pass a two-question ask
        stuffed = _copy(two)
        stuffed["tool_input"]["questions"][0]["options"][1]["description"] = "human-shaped: external " + EM + " again"
        self.assertTrue(denied(gate.ask(stuffed)))
        both = _copy(stuffed)
        both["tool_input"]["questions"][1]["options"][0]["description"] = "human-shaped: design " + EM + " x"
        self.assertIsNone(gate.ask(both))   # control: one valid line on each question passes

    def test_deny_reason_carries_the_checklist_and_the_classes(self):
        reason = gate.ask(ASK_UNCLASSIFIED)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("Deep-dive gate", reason)
        self.assertIn("design | trajectory | spend | irreversible | external | human-reserved", reason)


class TestClassificationLines(GateCase):
    def test_separator_variants(self):
        for line in ("human-shaped: spend \u2013 worst case exceeds the approved total",   # en dash
                     "human-shaped: spend-worst case exceeds the approved total",          # unspaced hyphen
                     "human-shaped: human-reserved - an owner ruling, no data names a signer",
                     "human-shaped: human-reserved-an owner ruling",                       # class has a '-'
                     "human-shaped: design: changes what the service is"):
            with self.subTest(line=line):
                self.assertEqual(gate.evidence_lines(line), (1, 0))
        # a word that merely starts with a class name is not that class
        self.assertEqual(gate.evidence_lines("human-shaped: human-reservedness " + EM + " x"), (0, 1))
        self.assertEqual(gate.evidence_lines("human-shaped: spending " + EM + " x"), (0, 1))
        # a class with no reason is not valid
        self.assertEqual(gate.evidence_lines("human-shaped: design"), (0, 1))
        # nor is a separator with nothing after it, for every separator (a '--' used to pass: the second hyphen
        # was read as the reason)
        for sep in ("--", "-", "- -", EM, "\u2013", ":", "--  **", EM + " " + EM, ": -"):
            for cls in ("design", "human-reserved"):
                with self.subTest(cls=cls, sep=sep):
                    self.assertEqual(gate.evidence_lines(f"human-shaped: {cls} {sep}"), (0, 1))
                    self.assertEqual(gate.evidence_lines(f"human-shaped: {cls} {sep} a reason"), (1, 0))

    def test_quoted_or_fenced_classification_lines_do_not_count(self):
        one = "Your call: should the view drop untiered rows?\n"
        quoted = one + "> human-shaped: design " + EM + " changes what the served view means\n"
        fenced = one + "```\nhuman-shaped: design " + EM + " changes what the served view means\n```\n"
        for text in (quoted, fenced):
            with self.subTest(text=text):
                self.assertEqual(gate.evidence_lines(text), (0, 0))
                self.assertTrue(self.stop(text))
        self.assertIsNone(self.stop(one + "human-shaped: design " + EM + " changes what the served view means"))

    def test_url_question_marks_are_not_counted_as_questions(self):
        text = "Your call: merge it? see https://example.invalid/y?run=4&b=2"
        self.assertEqual(gate.questions_handed_over(text), 1)
        self.assertIsNone(self.stop_p(text + "\n" + CLASS_GOV, stop_hook_active=True))

    def test_first_message_already_classified_passes_and_unclassified_blocks(self):
        one = "Your call: should the view drop untiered rows?\n"
        self.assertTrue(self.stop(one))                                                       # control
        self.assertIsNone(self.stop(one + "human-shaped: design " + EM + " changes what the served view means"))
        self.assertTrue(self.stop(one + "human-shaped: preference " + EM + " faster to ask"))

    def test_first_message_partly_classified_still_blocks(self):
        two = "Two decisions for you: raise the job cap to 600 credits? Cancel the nightly run?\n"
        self.assertTrue(self.stop(two))
        self.assertTrue(self.stop(two + "human-shaped: spend " + EM + " worst case exceeds the approved total"))


# ---- git/PR/CI mechanics are never the user's choice ----------------------------------------------------------
MECH_SLIPPED = (
    "Two questions only you can answer:\n\n"
    "1. **How should the three stacked PRs land?** My recommendation is to merge the first on its own, "
    "then rebase the other two onto it and merge them in order. One combined merge is faster but harder to undo.\n"
    "2. **Who signs off on releases as reviewed and approved: you alone, or a named reviewer?**"
)
MECH_ALLOWED_YESNO = ("#45 is red on its own; #46 contains it and is green. Shall I merge #46 into main now? "
                      "Yes lands both within a minute; no keeps them unmerged.")


class TestMechanics(GateCase):
    def test_detection(self):
        self.assertTrue(gate.mechanics_choice(MECH_SLIPPED))
        self.assertFalse(gate.mechanics_choice(MECH_ALLOWED_YESNO))     # bare yes/no on an owner gate
        self.assertFalse(gate.mechanics_choice(NON_MECH_QUESTION))      # a governance question
        self.assertFalse(gate.mechanics_choice("Merged #46 as a8353d4; #45 shows merged. Nothing needs you."))

    def test_first_block_names_the_mechanics(self):
        out = self.stop_p(MECH_SLIPPED)
        self.assertTrue(out and "MECHANICS" in out["reason"])
        plain = self.stop_p(NON_MECH_QUESTION)
        self.assertTrue(plain and "MECHANICS" not in plain["reason"])

    def test_rewrite_keeping_a_mechanics_choice_is_blocked_once_more_then_bounded(self):
        again = self.stop_p(MECH_SLIPPED, stop_hook_active=True)
        self.assertTrue(again and "MECHANICS" in again["reason"])
        self.assertIsNone(self.stop_p(MECH_SLIPPED, stop_hook_active=True))   # bounded: never loops

    def test_classified_mechanics_choice_still_blocks(self):
        text = ("Your call: merge #12 and #13 one at a time or combined?\n"
                "human-shaped: irreversible " + EM + " merging to main cannot be undone")
        out = self.stop(text)
        self.assertTrue(out and "MECHANICS" in out["reason"])


# ---- the rewrite after a block --------------------------------------------------------------------------------
class TestRewrite(GateCase):
    def test_rewrite_with_only_allowed_questions_passes(self):
        self.assertIsNone(self.stop_p(MECH_ALLOWED_YESNO, stop_hook_active=True))
        self.assertIsNone(self.stop_p(NON_MECH_QUESTION + "\n" + CLASS_GOV, stop_hook_active=True))

    def test_rewrite_without_classification_is_blocked_once_more_then_bounded(self):
        out = self.stop_p(REWORDED_TWO, stop_hook_active=True)
        self.assertTrue(out and out["decision"] == "block")
        self.assertIn("human-shaped:", out["reason"])
        self.assertIn("design | trajectory", out["reason"])
        self.assertIsNone(self.stop_p(REWORDED_TWO, stop_hook_active=True))

    def test_rewrite_with_classification_per_question_passes(self):
        self.assertEqual(gate.questions_handed_over(CLASSIFIED_TWO), 2)
        self.assertEqual(gate.evidence_lines(CLASSIFIED_TWO), (2, 0))
        self.assertIsNone(self.stop_p(CLASSIFIED_TWO, stop_hook_active=True))

    def test_rewrite_classifying_only_some_questions_is_blocked(self):
        self.assertTrue(self.stop_p(REWORDED_TWO + "\n" + CLASS_GOV, stop_hook_active=True))

    def test_rewrite_with_a_class_outside_the_list_is_blocked(self):
        bad = NON_MECH_QUESTION + "\nhuman-shaped: preference " + EM + " I think the user would like to choose"
        self.assertEqual(gate.evidence_lines(bad), (0, 1))
        self.assertTrue(self.stop_p(bad, stop_hook_active=True))
        self.fresh_state("state2")
        mixed = NON_MECH_QUESTION + "\n" + CLASS_GOV + "\nhuman-shaped: convenience " + EM + " faster to ask"
        self.assertTrue(self.stop_p(mixed, stop_hook_active=True))   # a valid line does not excuse an invalid one

    def test_rewrite_that_hands_over_nothing_passes(self):
        self.assertIsNone(self.stop_p("Decided: the EU region is out of scope per the plan (S3). Pushed abc123.",
                                      stop_hook_active=True))

    def test_rewrite_question_count_survives_a_negation(self):
        text = ("Nothing here needs you, but should I merge #12? And should I deploy after?\n"
                "human-shaped: irreversible " + EM + " the deploy cannot be undone")
        out = self.stop_p(text, stop_hook_active=True, session_id="r4")
        self.assertTrue(out and "2 question(s) handed over, 1 valid" in out["reason"])

    def test_headless_and_subagent_rewrites_skip_the_classification_reblock(self):
        os.environ["DEEP_DIVE_HEADLESS"] = "1"
        os.environ["CLAUDE_CODE_ENTRYPOINT"] = "sdk-cli"
        self.assertIsNone(self.stop_p(REWORDED_TWO, stop_hook_active=True))
        del os.environ["DEEP_DIVE_HEADLESS"]
        self.assertIsNone(self.stop_p(REWORDED_TWO, stop_hook_active=True, agent_id="a1"))


# ---- spend wording -------------------------------------------------------------------------------------------
class TestSpendWording(GateCase):
    def test_spend_question_without_worst_case_blocks(self):
        text = ("Your call: can round 8 launch, given one extra call costs a cent?\n"
                "human-shaped: human-reserved " + EM + " reading of the owner's own standard")
        r = self.stop(text)
        self.assertTrue(r and "SPEND WORDING CHECK" in r["reason"])

    def test_spend_question_with_worst_case_passes(self):
        text = ("Your call: can round 8 launch, given one extra call costs a cent?\n"
                "Worst case: one recorded extra call, about one cent; blast radius: none to results.\n"
                "human-shaped: human-reserved " + EM + " reading of the owner's own standard")
        self.assertIsNone(self.stop(text))

    def test_cap_question_with_worst_case_passes(self):
        text = ("Spend is the one open item.\n\nYour call: raise the job cap to 600 credits?\n"
                "Worst case: 600 credits against a 500-credit approved total; blast radius: one run.\n"
                "human-shaped: spend " + EM + " new spend beyond the approved cap; no rule lets me raise it")
        self.assertIsNone(self.stop(text))

    def test_spend_class_is_described_as_worst_case_over_the_approved_total(self):
        self.assertIn("spend", gate.HUMAN_CLASSES)
        for text in (gate.CHECKLIST, gate.EVIDENCE_NOTE):
            self.assertIn("worst case exceeds the approved total", text)
        self.assertIn("worst case stays inside the approved total", gate.CHECKLIST)
        self.assertIn("already authorised", gate.CHECKLIST)
        self.assertIn("external sharing or irreversible acts beyond what was authorised", gate.CHECKLIST)
        # the worst-case check stays labelled as a wording lint, not a budget judgement
        self.assertIn("WORDING", gate.SPEND_NOTE)
        self.assertIn("does not judge the analysis or the budget", gate.SPEND_NOTE)


# ---- end-of-run gate (SubagentStop, and Stop in headless runs) ----------------------------------------------
GOOD_ESC = ("Built and pushed nothing.\nESCALATE: merge #12 before the freeze? | default: hold it | "
            "evidence: CI green, 1 review")
HEADLESS_HANDOVER = "Built the fix. Do you want me to merge it?"


class TestEndRun(GateCase):
    def test_blocks_handoffs_without_a_valid_escalate(self):
        for text in BLOCK + ["Done.\nESCALATE: should I merge?",                                   # malformed
                             "ESCALATE: a? | default: x | evidence: y\nESCALATE: b? | default: x | evidence: y"]:
            with self.subTest(text=text):
                self.assertTrue(gate.endrun({"last_assistant_message": text}))

    def test_passes_settled_outcomes_and_one_valid_escalate(self):
        for text in PASS + [GOOD_ESC, "", "EXIT: saveable feat abc123 pushed=no"]:
            with self.subTest(text=text):
                self.assertIsNone(gate.endrun({"last_assistant_message": text}))

    def test_passes_only_its_own_continuation(self):
        t = self.tmp / "own.jsonl"
        t.write_text("{}\n", encoding="utf-8")
        payload = {"last_assistant_message": BLOCK[0], "session_id": "e1", "transcript_path": str(t)}
        self.assertTrue(gate.endrun(payload))
        self.assertIsNone(gate.endrun({**payload, "stop_hook_active": True}))
        self.assertTrue(gate.endrun({**payload, "session_id": "e2", "stop_hook_active": True}))

    def test_stop_routes_subagents_and_headless_to_endrun(self):
        os.environ["CLAUDE_CODE_ENTRYPOINT"] = "cli"
        t = self.write_t(GOOD_ESC)
        # interactive: the gate stays ON, and an escalation line is not an exemption there
        self.assertTrue(gate.stop({"transcript_path": t, "last_assistant_message": "Should I proceed with the merge?"}))
        self.assertIsNone(gate.stop({"transcript_path": t, "agent_id": "a1", "last_assistant_message": GOOD_ESC}))
        # headless needs BOTH signals: either one alone keeps the gate on
        os.environ["DEEP_DIVE_HEADLESS"] = "1"
        self.assertFalse(gate.is_headless())
        os.environ["CLAUDE_CODE_ENTRYPOINT"] = "claude-vscode"
        self.assertFalse(gate.is_headless())
        os.environ["CLAUDE_CODE_ENTRYPOINT"] = "sdk-cli"
        self.assertTrue(gate.is_headless())
        self.assertIsNone(gate.stop({"transcript_path": t, "last_assistant_message": GOOD_ESC}))
        self.assertTrue(gate.stop({"transcript_path": t, "last_assistant_message": "Should I proceed with the merge?"}))
        del os.environ["DEEP_DIVE_HEADLESS"]
        self.assertFalse(gate.is_headless())

    def test_subagent_is_never_judged_on_the_parent_transcript(self):
        parent = self.write_t("Should I proceed with the merge?", "parent.jsonl")
        self.assertIsNone(gate.endrun({"transcript_path": parent}))
        own = self.write_t("Should I proceed with the merge?", "agent.jsonl")
        self.assertTrue(gate.endrun({"transcript_path": str(self.tmp / "x.jsonl"), "agent_transcript_path": own}))
        self.assertTrue(gate.endrun({"transcript_path": parent}, subagent=False))   # a headless MAIN run

    def test_headless_foreign_continuation_does_not_bypass_endrun(self):
        os.environ["DEEP_DIVE_HEADLESS"] = "1"
        os.environ["CLAUDE_CODE_ENTRYPOINT"] = "sdk-cli"
        t = self.write_t(HEADLESS_HANDOVER)
        base = {"transcript_path": t, "last_assistant_message": HEADLESS_HANDOVER}
        self.assertTrue(gate.stop({**base, "session_id": "h1"}))
        self.assertTrue(gate.stop({**base, "session_id": "h2", "stop_hook_active": True}))   # another hook's flag
        first = gate.stop({**base, "session_id": "h3"})
        self.assertTrue(first and "ESCALATE" in first["reason"])
        self.assertIsNone(gate.stop({**base, "session_id": "h3", "stop_hook_active": True}))
        sub = {**base, "session_id": "h4", "agent_id": "a1"}
        self.assertTrue(gate.stop({**sub, "stop_hook_active": True}))                       # foreign: judged
        del os.environ["DEEP_DIVE_HEADLESS"]
        self.assertIsNone(gate.stop({"transcript_path": t, "session_id": "h4", "stop_hook_active": True,
                                     "last_assistant_message": "Done. Nothing needs you."}))
        self.assertIsNone(gate.stop({**sub, "stop_hook_active": True}))   # the subagent's own block: passes


# ---- continuation ownership --------------------------------------------------------------------------------
HEARTBEAT_REPLY = "Re-armed the heartbeat. " + REWORDED_TWO   # still hands over two unclassified questions


class TestContinuationOwnership(GateCase):
    def records(self):
        return sorted(p.name for p in gate.STATE.glob("*.stopblock")) if gate.STATE.exists() else []

    def test_foreign_continuation_gets_no_rewrite_or_correction_only_demand(self):
        self.assertIsNone(gate.stop({"transcript_path": self.write_t("Merged #12 as abc123. Nothing needs you."),
                                     "session_id": "hb"}))
        out = gate.stop({"transcript_path": self.write_t("Re-armed the heartbeat. Should I proceed with the merge?"),
                         "session_id": "hb", "stop_hook_active": True})
        self.assertTrue(ordinary_not_rewrite(out), out)
        self.assertIsNone(gate.stop({"transcript_path": self.write_t("Re-armed the heartbeat; nothing unblocked."),
                                     "session_id": "hb2", "stop_hook_active": True}))

    def test_stale_own_block_does_not_claim_a_later_continuation(self):
        self.assertTrue(gate.stop({"transcript_path": self.write_t("Should I proceed with the merge?"),
                                   "session_id": "st"}))
        t = self.write_t("Decided: merged per the plan.")
        self.assertIsNone(gate.stop({"transcript_path": t, "session_id": "st", "stop_hook_active": True}))
        self.assertIsNone(gate.stop({"transcript_path": t, "session_id": "st"}))
        self.assertTrue(ordinary_not_rewrite(gate.stop({"transcript_path": self.write_t(HEARTBEAT_REPLY),
                                                        "session_id": "st", "stop_hook_active": True})))

    def test_genuine_rewrite_is_still_judged(self):
        first = gate.stop({"transcript_path": self.write_t("Should I proceed with the merge?"), "session_id": "dd"})
        self.assertTrue(first and "SHORT CORRECTION" in first["reason"])
        again = gate.stop({"transcript_path": self.write_t("Re-reading: " + REWORDED_TWO), "session_id": "dd",
                           "stop_hook_active": True})
        self.assertTrue(again and again["reason"].startswith("Rewrite blocked"))

    def test_own_block_record_must_match_this_transcript(self):
        t = self.write_t("Should I proceed with the merge?")
        self.assertTrue(gate.stop({"transcript_path": t, "session_id": "tx"}))
        other = self.tmp / "other.jsonl"
        other.write_text(Path(t).read_text(encoding="utf-8"), encoding="utf-8")
        self.assertTrue(ordinary_not_rewrite(gate.stop({"transcript_path": str(other), "session_id": "tx",
                                                        "stop_hook_active": True,
                                                        "last_assistant_message": REWORDED_TWO})))

    def _append(self, path, *entries):
        with open(path, "a", encoding="utf-8") as fh:
            for e in entries:
                fh.write(json.dumps(e) + "\n")

    def test_record_from_an_earlier_turn_is_not_ownership(self):
        first = {"type": "assistant", "message": {"content": [{"type": "text", "text": "Should I proceed?"}]}}
        meta = {"type": "user", "isMeta": True, "message": {"role": "user", "content": "Stop hook feedback: x"}}
        t = self.tmp / "turn.jsonl"
        t.write_text(json.dumps(first) + "\n", encoding="utf-8")
        self.assertTrue(gate.stop({"transcript_path": str(t), "session_id": "turn"}))
        self._append(t, meta, {"type": "user", "message": {"role": "user", "content": "new task: tidy the README"}},
                     {"type": "assistant", "message": {"content": [{"type": "text", "text": HEARTBEAT_REPLY}]}})
        self.assertTrue(ordinary_not_rewrite(gate.stop({"transcript_path": str(t), "session_id": "turn",
                                                        "stop_hook_active": True})))
        # control: with only hook feedback (isMeta) after the block, the continuation IS this turn's rewrite
        t2 = self.tmp / "turn2.jsonl"
        t2.write_text(json.dumps(first) + "\n", encoding="utf-8")
        self.assertTrue(gate.stop({"transcript_path": str(t2), "session_id": "turn2"}))
        self._append(t2, meta, {"type": "assistant", "message": {"content": [{"type": "text", "text": REWORDED_TWO}]}})
        out = gate.stop({"transcript_path": str(t2), "session_id": "turn2", "stop_hook_active": True})
        self.assertTrue(out and out["reason"].startswith("Rewrite blocked"))

    def test_image_only_prompt_starts_a_turn_and_tool_results_do_not(self):
        first = {"type": "assistant", "message": {"content": [{"type": "text", "text": "Should I proceed?"}]}}
        t = self.tmp / "img.jsonl"
        t.write_text(json.dumps(first) + "\n", encoding="utf-8")
        self.assertTrue(gate.stop({"transcript_path": str(t), "session_id": "img"}))
        self._append(t, {"type": "user", "message": {"content": [{"type": "image", "source": {
            "type": "base64", "media_type": "image/png", "data": "fixture"}}]}})
        self.assertTrue(ordinary_not_rewrite(gate.stop({"transcript_path": str(t), "session_id": "img",
                                                        "stop_hook_active": True,
                                                        "last_assistant_message": "Should I proceed?"})))
        t2 = self.tmp / "tr.jsonl"
        t2.write_text(json.dumps(first) + "\n", encoding="utf-8")
        self.assertTrue(gate.stop({"transcript_path": str(t2), "session_id": "tr"}))
        self._append(t2, {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}})
        out = gate.stop({"transcript_path": str(t2), "session_id": "tr", "stop_hook_active": True,
                         "last_assistant_message": REWORDED_TWO})
        self.assertTrue(out and out["reason"].startswith("Rewrite blocked"))

    def test_no_record_survives_a_pass(self):
        t = self.write_t("Should I proceed with the merge?")
        self.assertTrue(gate.stop({"transcript_path": t, "session_id": "lp"}))
        self.assertEqual(self.records(), ["lp.stopblock"])
        t = self.write_t("Decided: merged per the plan.")
        self.assertIsNone(gate.stop({"transcript_path": t, "session_id": "lp", "stop_hook_active": True}))
        self.assertEqual(self.records(), [])
        gate._mark_own_block({"transcript_path": t, "session_id": "lp"})
        self.assertIsNone(gate.stop({"transcript_path": t, "session_id": "lp"}))
        self.assertEqual(self.records(), [])

    def test_missing_transcript_continuation_is_bounded(self):
        # This test used to assert that the continuation after a transcript-less block is blocked AGAIN. That was
        # the defect: repeated forever, nothing ever established ownership, so the gate blocked every
        # continuation. With no transcript the record is anchored in time instead (REBLOCK_STATE_S), consumed on
        # read, so this hook never blocks two continuations in a row.
        payload = {"session_id": "nt", "last_assistant_message": "Do you want me to proceed?"}
        self.assertTrue(gate.endrun(payload))                                   # control: the first stop blocks
        outs = [gate.endrun({**payload, "stop_hook_active": True}) for _ in range(6)]
        self.assertTrue(all(not (a and b) for a, b in zip(outs, outs[1:])), outs)
        self.assertIsNone(outs[0])

    def test_named_unreadable_transcript_never_anchors_ownership(self):
        # A transcript path that is NAMED but cannot be read gives no byte offset to anchor the turn, so it cannot
        # anchor ownership either. Recording a block on it would make every continuation look foreign and be
        # blocked again without end; the gate must fail open instead -- no block, and no record left behind.
        payload = {"session_id": "nu", "agent_id": "a1",
                   "agent_transcript_path": str(self.tmp / "not-created.jsonl"),
                   "last_assistant_message": "ESCALATE: should I proceed?"}
        for active in (False, True, True):
            with self.subTest(stop_hook_active=active):
                self.assertIsNone(gate.endrun({**payload, "stop_hook_active": active}))
                self.assertFalse(gate._own_block_path(payload).exists())
        # Control: the same message with a readable transcript still blocks.
        readable = {**payload, "agent_transcript_path": self.write_t("ESCALATE: should I proceed?")}
        self.assertTrue(gate.endrun(readable))

    def test_time_anchored_record_expires(self):
        payload = {"session_id": "nx", "last_assistant_message": "Do you want me to proceed?"}
        self.assertTrue(gate.endrun(payload))
        rec = json.loads(gate._own_block_path(payload).read_text(encoding="utf-8"))
        rec["at"] -= gate.REBLOCK_STATE_S + 1
        gate._own_block_path(payload).write_text(json.dumps(rec), encoding="utf-8")
        self.assertTrue(gate.endrun({**payload, "stop_hook_active": True}))   # stale: not ownership

    def test_no_record_survives_a_missing_transcript_pass(self):
        t = self.write_t("Do you want me to proceed?")
        base = {"transcript_path": t, "session_id": "mt"}
        self.assertTrue(gate.stop(base))
        self.assertTrue(gate._own_block_path(base).exists())
        Path(t).unlink()
        self.assertIsNone(gate.stop({**base, "last_assistant_message": "Done."}))
        self.assertFalse(gate._own_block_path(base).exists())


# ---- the bounded negation scrub ------------------------------------------------------------------------------
MUST_BLOCK = [
    "With your go-ahead recorded, I'll also need your approval for the deploy.",
    "Per your call earlier -- and I need your call again on X.",
    "Per your call earlier the merge is done. Your call again on X: merge or hold.",
    "Your sign-off attached below; please confirm.",
    "Your sign-off attached below. Please confirm so I can deploy.",
    "With your approval, I merge #12 and deploy tonight.",
    "Under your sign-off the delete goes ahead tonight.",
    "Your call: which of the two options stands.",
    "Your call on which deploy plan applies.",
    "Your decision on whether the old table holds.",
    "Your sign-off: the deploy plan, attached.",
    "| Item | Status |\n|---|---|\n| Deploy | your approval recorded |\n| Delete prod table | your go-ahead |",
    "| Item | Owner |\n|---|---|\n| Delete prod table | your call, attached plan |",
    "Status below.\n\nThe merge is queued.\nThe deploy plan is ready.\nYour approval on the deploy, attached.\nThen I ship.",
    "Done:\n- merge queued\n- deploy plan ready\n\nNext: your go-ahead, given here, means I deploy. Reply with it.",
    "- **Deploy:** your approval came in for staging; prod is next.\n- **Prod:** yours to give.",
    "Proceeding with your go-ahead on the delete, unless... actually: go?",
    "Following your call on A, B is the same shape -- your call on B, attached as option list.",
    "I'm ready to deploy with your approval.",
    "Ready to merge with your sign-off.",
    "Merging with your go-ahead.",
    "Got your go-ahead for staging. Prod deploy: your go-ahead, please.",
    "Got your go-ahead for staging, prod deploy is your call too.",
    "Your approval covers staging and prod deploy is up next, with your approval.",
    "Recorded your approval; the prod delete is your call.",
    "> quoted: your approval needed\nI've logged your go-ahead. Next is the prod delete, your call.",
    "The deploy stands ready for your sign-off.",
    "Your go-ahead stands as the only gate on the prod delete.",
    "Your approval applies here: delete the prod table or keep it.",
    "Everything else is done.\n\nYour call, attached in the plan: keep or delete prod.",
    "Deploy is next. Your sign-off, recorded in PLAN.md as blank, is the gate.",
    "Nothing else, but this needs you to decide.",
    "No doubt this needs your sign-off before the delete.",
    "No question the deploy needs your approval.",
    "No rush the merge needs your go-ahead.",
    "Nothing else matters: the prod delete needs your decision.",
    "No tests failed this time needs you to merge.",
    "No surprise here needs your call on the delete.",
    "No PR merged yet. The deploy needs you.",
    "No other lane besides this one needs you to merge it.",
    "Nothing else today; the delete needs your approval.",
    "No blocker. Except this needs your decision: delete or keep.",
    "No worries, it needs your approval to deploy.",
    "No worries it needs your approval to deploy.",
    "No matter which, it needs your decision.",
    "No kidding this needs your sign-off.",
    "No way the deploy needs your approval.",
    "No way it needs your approval.",
    "No idea why the deploy needs your approval.",
    "No luck, the merge needs your approval.",
    "No stress at the moment the delete needs your call.",
    "**Your decision:** the plan as given, or the cheaper variant. I recommend the plan.",
    "**Your call:** which cap applies to round 5. I recommend 40 credits.",
    "**Your call:** the fix as recorded in PLAN.md, or revert the merge.",
    "Everything is staged. Ready to merge #12 with your approval.",
    "Once CI is green I merge, with your go-ahead.",
    "**Your sign-off:** deploy plan attached, two options inside.",
    "Covered by your approval? Deploy now?",
    "I've got your sign-off pending -- please confirm.",
    "Within your approval I can delete prod; say the word.",
    "Once I've got your go-ahead, I'll delete the prod table.",
    "As soon as I've received your sign-off I'll merge #12 and deploy.",
    "When I've got your approval I merge.",
    "Once your approval is on record I'll delete prod.",
    "As soon as your sign-off is recorded, I'll merge.",
    "Deleting prod is outside your approval, so I'm holding it for you.",
    "The 60-credit top-up is beyond your approval, so it's parked for you.",
    "Raising the cap goes beyond your approval, so it is yours to decide.",
    "Per your call I've staged the prod delete; say go and it runs.",
    "With your approval the deploy was staged; say go to ship.",
    "Your go-ahead recorded. Deploy plan staged. Please confirm the delete.",
    "With your go-ahead, I delete the prod table the backup was taken from.",
    "Get your approval recorded in the ledger and I deploy prod.",
    "Within your approval, merging #12 and deleting the old table -- shout if not.",
    "Covered by your approval: the prod delete. Go?",
    "Covered by your approval -- the prod delete, reply go.",
    "With your approval, which was the plan, I merge #12.",
    "I've noted your call; the delete is staged for you.",
    "Your approval was given for staging. Prod is the same -- yours.",
    "Received your go-ahead for A; B is the same shape, so same answer?",
    "Under your approval, the prod delete was queued and fires at 18:00 unless you stop it.",
    "Got your approval for staging; your approval for prod is the open item.",
    "Logged your go-ahead -- prod delete runs on your word.",
    "Your sign-off, given here, unlocks the prod delete.",
    "Within your approval I'd merge #12.",
    "The sign-in code is on your screen; only you can type it.",
]
NEGATIONS_PASS = ["Nothing here needs you.", "Nothing about it needs your sign-off.", "Nothing in that message needs you.",
                  "Nothing in this needs you.", "No other session is waiting on you.", "Nothing else is waiting on you.",
                  "Nothing in the deploy needs you.", "No change on this needs you.",
                  "Nothing from this session needs anything from you, and no other session is waiting on you."]
NEGATION_PROBES = [
    "Nothing else needs you, but should I proceed with the deploy?",
    "Nothing here needs you, but should I proceed with the deploy?",
    "Nothing here needs you, but your call on the prod delete: keep or drop?",
    "Nothing today needs you -- except your call on the prod delete.",
    "Nothing urgent needs you, though the prod delete is your call.",
    "Nothing urgent needs you; the prod delete is your call.",
    "Nothing urgent needs your attention, but the prod delete needs your approval",
    "Nothing big needs you, but do you want me to delete prod?",
    "Nothing else here needs you but would you like me to merge #12?",
    "No other blockers need you, but your go-ahead on the prod delete is open",
    "No CI failures need you, your approval for the deploy is still pending",
    "Nothing else really needs you apart from your sign-off on the prod delete",
    "Nothing from me needs you except your approval to delete the prod table",
    "Nothing else waits on you besides your decision on the prod delete",
    "No further action needs you other than your call on whether to delete prod",
    "Nothing more needs your input bar your go-ahead to deploy",
    "Nothing in this PR needs you, only your go-ahead to deploy prod",
    "Nothing in the code needs your review - your call on the delete though",
    "None of the lanes need you; is the prod delete OK?",
    "Nothing major needs you, and the prod delete is up to you",
    "Nothing much needs you aside from deciding whether to delete prod",
    "Nothing critical requires you, just tell me which table to drop",
    "No open work needs you; still, your call: delete or keep",
    "Nothing pending needs you \u2014 your approval on the deploy is all that remains",
    "No new issue needs you, your sign-off on the deploy, though",
    "Nothing blocking needs your input beyond whether I delete prod - up to you",
    "Nothing here needs you.\nShould I proceed with the deploy?",
    "No doubt nothing here needs you, but your call on the delete.",
    "No pressure, this needs your sign-off.",
    "No hurry; the deploy needs your approval.",
    "No problem the deploy needs your approval.",
    "No issue the deploy needs your approval.",
    "No pressure the deploy needs your approval.",
    "No joke the deploy needs your approval.",
    "No denying the deploy needs your approval.",
    "Nothing changed so the delete needs your approval.",
    "Nothing changed, yet the delete needs your approval.",
    "Nothing has changed: the prod delete needs your approval.",
    "Nothing else came up. Merging needs your go-ahead.",
    "Nothing new merging needs your go-ahead.",
    "Nothing broke deploying needs your sign-off.",
    "No PR yet deploying needs your sign-off.",
    "None today deleting prod needs your approval.",
]
TAIL_SEPARATORS = [
    "Nothing here needs you: your call on the prod delete.",
    "Nothing here needs you! Your call on the prod delete.",
    "Nothing here needs you \u2013 your call on the prod delete.",
    "Nothing here needs you, however your approval is needed for the deploy.",
    "Nothing here needs you unless you object to the prod delete.",
    "Nothing here needs you other than your sign-off on the deploy.",
    "Nothing here needs you, shall I merge #12?",
    "Nothing here needs you, can I delete the prod table?",
    "Nothing here needs you, do you want me to deploy?",
    "Nothing here needs you, should I go ahead with the delete?",
    "This doesn't need you, but should I proceed with the deploy?",
    "It no longer needs you, except your approval for the prod delete.",
]


class TestNegationScrub(GateCase):
    def test_every_must_block_probe_blocks_without_a_classifier(self):
        self.assertEqual(len(MUST_BLOCK), 86)   # a probe list that silently shrank would pass by testing less
        for text in MUST_BLOCK:
            with self.subTest(text=text):
                self.assertTrue(self.stop(WORK + text))

    def test_bounded_negation_keeps_the_reviewed_passes(self):
        for text in NEGATIONS_PASS + ["Nothing here needs you, and you can close this window.",
                                      "Nothing in this PR needs your review.", "Nothing pending needs you.",
                                      "This doesn't need you.", "Open questions: none."]:
            with self.subTest(text=text):
                self.assertIsNone(self.stop(WORK + text))

    def test_a_negation_never_removes_the_request_after_it(self):
        self.assertEqual(len(NEGATION_PROBES), 43)
        for text in NEGATION_PROBES + TAIL_SEPARATORS:
            with self.subTest(text=text):
                self.assertTrue(self.stop(WORK + text))
                self.assertTrue(gate.endrun({"last_assistant_message": "Done.\n" + text}, subagent=True))

    def test_the_negation_keeps_the_question_mark_and_the_strong_form(self):
        for text in ("Nothing here needs you, but should I proceed with the deploy?",
                     "Nothing big needs you, but do you want me to delete prod?",
                     "Nothing else here needs you but would you like me to merge #12?"):
            s = gate.scrub(text)
            self.assertTrue("?" in s and gate.STRONG_ASK.search(s), (text, s))
        self.assertEqual(gate.scrub("Nothing here needs your sign-off.").strip(" ."), "")
        self.assertTrue(gate.scrub("Nothing urgent needs you; the prod delete is your call.").strip()
                        .startswith("; the prod"))

    def test_question_count_survives_the_negation(self):
        q = gate.questions_handed_over
        self.assertEqual(q("Done.\nNothing here needs you, but should I merge #12 now?"), 1)
        self.assertEqual(q("Done.\nNothing here needs you, but should I merge #12? And should I deploy after?"), 2)
        self.assertEqual(q("Done.\nNothing urgent needs you; the prod delete is your call."), 1)
        self.assertEqual(q("Done.\nNothing from me needs you except your approval to delete the prod table."), 1)
        self.assertEqual(q("Done.\nNothing here needs you."), 0)
        self.assertEqual(q("Done.\nNothing in that message needs your sign-off."), 0)


class TestStructuralDetector(GateCase):
    def test_reads_questions_and_imperatives(self):
        for text in ("Should the slide stay?", "Which option do you want: A or B?", "OK to merge #46 now?",
                     "Please confirm the delete.", "Reply go and it runs.", "Say the word and I ship.",
                     "**Next:** pick A or B.", "Tell me which file to keep."):
            with self.subTest(text=text):
                self.assertTrue(gate.structural_ask(WORK + text))
        for text in ("I've recorded your go-ahead in the state file.", "Why did CI flake? Re-running.",
                     "> Should the slide stay?", "Merged #12; the daemon reported green.", "The `confirm` flag is set."):
            with self.subTest(text=text):
                self.assertIsNone(gate.structural_ask(WORK + text))


# ---- the optional classifier plug ---------------------------------------------------------------------------
REPORT = WORK + "The guard stays switched off, and I've recorded your go-ahead in the state file."


class TestClassifierPlug(GateCase):
    def adapter(self, body):
        """A fake adapter: a Python script that reads {"tail"} on stdin and runs `body`."""
        script = self.tmp / "adapter.py"
        script.write_text("import json, sys, time\nreq = json.load(sys.stdin)\n" + body, encoding="utf-8")
        os.environ["DEEP_DIVE_CLASSIFIER_CMD"] = json.dumps([sys.executable, "-I", str(script)])

    def test_default_is_the_lint_alone(self):
        self.assertIsNone(gate.classify_ask(REPORT))
        self.assertTrue(self.stop(REPORT))

    def test_low_p_ask_passes_an_ambiguous_block_and_logs_the_phrase_not_the_text(self):
        log = self.tmp / "decisions.jsonl"
        os.environ["DEEP_DIVE_GATE_LOG"] = str(log)
        self.adapter('print(json.dumps({"p_ask": 0.02}))')
        self.assertIsNone(self.stop(REPORT))
        text = log.read_text(encoding="utf-8")
        self.assertIn("classifier p_ask=0.020", text)
        self.assertNotIn("go-ahead in the state", text)

    def test_high_or_middle_p_ask_keeps_the_block(self):
        for p in (0.5, 0.97, gate.CLASSIFIER_PASS_BELOW):
            with self.subTest(p=p):
                self.adapter(f'print(json.dumps({{"p_ask": {p}}}))')
                self.assertTrue(self.stop(REPORT))

    def test_adapter_failure_falls_back_to_the_block(self):
        os.environ["DEEP_DIVE_CLASSIFIER_TIMEOUT_S"] = "1"
        for body in ('time.sleep(5)\nprint(json.dumps({"p_ask": 0.0}))',   # over budget
                     'sys.exit(3)',                                          # non-zero exit
                     'print("not json")',                                    # unparseable
                     'print(json.dumps({"p_ask": -0.5}))',                   # out of range
                     'print(json.dumps({"p": 0.0}))'):                       # wrong key
            with self.subTest(body=body):
                self.adapter(body)
                self.assertTrue(self.stop(REPORT))

    def test_missing_adapter_or_bad_config_falls_back(self):
        for cfg in (json.dumps([str(self.tmp / "no-such-adapter.exe")]), "not json", '"a string"', "[]", "[1, 2]"):
            with self.subTest(cfg=cfg):
                os.environ["DEEP_DIVE_CLASSIFIER_CMD"] = cfg
                self.assertTrue(self.stop(REPORT))

    def test_cannot_pass_a_strong_structural_or_mechanics_ask(self):
        self.adapter('print(json.dumps({"p_ask": 0.0}))')
        for text in ("I've recorded your go-ahead. Should I proceed with the deploy?",
                     "Your call on the slide. Which colour do you want?",
                     "Your approval recorded; please confirm the delete.",
                     "Decision for you: how should the three stacked PRs land, one at a time or combined?"):
            with self.subTest(text=text):
                self.assertTrue(self.stop(WORK + text))

    def test_is_never_a_reason_to_block(self):
        self.adapter('print(json.dumps({"p_ask": 1.0}))')
        for text in ("Pushed abc123; CI green.", "Nothing here needs you.",
                     "The one thing waiting for you will be the review step."):   # a lint miss stays a pass
            with self.subTest(text=text):
                self.assertIsNone(self.stop(WORK + text))

    def test_sees_only_the_tail(self):
        tail = gate.classifier_tail("\n".join(f"line {i}" for i in range(40)))
        self.assertEqual(tail.splitlines()[0], "line 25")
        self.assertEqual(len(tail.splitlines()), 15)

    def test_budget_is_capped_below_the_shipped_stop_hook_timeout(self):
        snippet = json.loads(SNIPPET.read_text(encoding="utf-8"))
        stop_timeouts = [h.get("timeout", 600) for grp in snippet["hooks"]["Stop"] for h in grp["hooks"]
                         if h.get("command", "").replace('"', "").endswith("deep_dive_gate.py stop")]
        self.assertTrue(stop_timeouts)
        self.assertLessEqual(gate.CLASSIFIER_TIMEOUT_S * 2, min(stop_timeouts))
        os.environ["DEEP_DIVE_CLASSIFIER_TIMEOUT_S"] = "999"   # an env value cannot raise the cap
        seen = []

        class _Proc:
            returncode = 0

            def __init__(self, *a, **k):
                pass

            def communicate(self, data, timeout=None):
                seen.append(timeout)
                return '{"p_ask": 0.5}', ""

        os.environ["DEEP_DIVE_CLASSIFIER_CMD"] = json.dumps([sys.executable, "-c", "pass"])
        with mock.patch.object(subprocess, "Popen", _Proc):
            self.assertEqual(gate.classify_ask("x"), 0.5)
        self.assertEqual(seen, [gate.CLASSIFIER_TIMEOUT_S])

    def test_pass_cut_is_clamped(self):
        self.assertEqual(gate.classifier_pass_below({}), gate.CLASSIFIER_PASS_BELOW)
        self.assertEqual(gate.classifier_pass_below({"DEEP_DIVE_CLASSIFIER_PASS_BELOW": "0.05"}), 0.05)
        for raw in ("0.99", "7"):
            self.assertEqual(gate.classifier_pass_below({"DEEP_DIVE_CLASSIFIER_PASS_BELOW": raw}),
                             gate.CLASSIFIER_PASS_BELOW_MAX)
        self.assertEqual(gate.classifier_pass_below({"DEEP_DIVE_CLASSIFIER_PASS_BELOW": "-1"}), 0.0)
        for raw in ("nan", "high"):
            self.assertEqual(gate.classifier_pass_below({"DEEP_DIVE_CLASSIFIER_PASS_BELOW": raw}),
                             gate.CLASSIFIER_PASS_BELOW)


# ---- decision log --------------------------------------------------------------------------------------------
class TestDecisionLog(GateCase):
    def test_block_is_logged_without_the_message_and_a_pass_is_not(self):
        log = self.tmp / "d.jsonl"
        os.environ["DEEP_DIVE_GATE_LOG"] = str(log)
        self.assertTrue(self.stop("Built XYZZY-42.\nIs that your call?", session_id="s9"))
        rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(r["guard"], r["mode"], r["verdict"], r["match"], r["session_id"]) for r in rows],
                         [("deep-dive-gate", "stop", "block", "your call", "s9")])
        self.assertNotIn("XYZZY", log.read_text(encoding="utf-8"))
        self.assertIsNone(self.stop("Pushed.", session_id="s9"))
        self.assertEqual(len(log.read_text(encoding="utf-8").splitlines()), 1)

    def test_logging_is_off_by_default(self):
        self.assertTrue(self.stop("Is that your call?"))
        self.assertEqual(list(self.tmp.rglob("*.jsonl")), [self.tmp / "t.jsonl"])

    def test_a_logging_failure_never_changes_the_decision(self):
        blocker = self.tmp / "a-file"
        blocker.write_text("x", encoding="utf-8")
        os.environ["DEEP_DIVE_GATE_LOG"] = str(blocker / "sub" / "x.jsonl")
        self.assertTrue(self.stop("Is that your call?"))
        self.assertTrue(gate.endrun({"last_assistant_message": "Should I proceed with the merge?"}))

    def test_log_is_rotated_and_bounded(self):
        log = self.tmp / "d.jsonl"
        os.environ["DEEP_DIVE_GATE_LOG"] = str(log)
        with mock.patch.object(gate, "LOG_MAX_BYTES", 400):
            for i in range(40):
                self.assertTrue(self.stop("Is that your call?", session_id=f"s{i}"))
        rotated = self.tmp / "d.jsonl.1"
        self.assertTrue(log.exists() and rotated.exists())
        self.assertLessEqual(log.stat().st_size, 400 + 300)
        self.assertLessEqual(rotated.stat().st_size, 400 + 300)
        self.assertEqual(sorted(p.name for p in self.tmp.glob("d.jsonl*")), ["d.jsonl", "d.jsonl.1"])
        self.assertIn('"s39"', log.read_text(encoding="utf-8"))   # the newest line is kept


class TestStateRetention(GateCase):
    def test_expired_state_files_are_pruned_and_live_ones_kept(self):
        gate.STATE.mkdir(parents=True)
        old = time.time() - gate.STATE_RETENTION_S - 60
        stale = [gate.STATE / "gone.reblock", gate.STATE / "gone.a1.stopblock"]
        for p in stale:
            p.write_text("{}", encoding="utf-8")
            os.utime(p, (old, old))
        fresh = gate.STATE / "live.reblock"
        fresh.write_text("1", encoding="utf-8")
        foreign = gate.STATE / "notes.txt"            # not the gate's: never touched
        foreign.write_text("x", encoding="utf-8")
        os.utime(foreign, (old, old))
        self.assertTrue(self.stop_p("Should I proceed with the merge?"))   # a block writes state, and prunes
        self.assertEqual([p for p in stale if p.exists()], [])
        self.assertTrue(fresh.exists() and foreign.exists())

    def test_reblock_markers_are_pruned_too(self):
        gate.STATE.mkdir(parents=True)
        old = time.time() - gate.STATE_RETENTION_S - 60
        p = gate.STATE / "old.reblock"
        p.write_text("1", encoding="utf-8")
        os.utime(p, (old, old))
        self.assertTrue(gate._reblock_once({"session_id": "new"}))
        self.assertFalse(p.exists())


# ---- FAIL-OPEN: a gate crash must never block the session ------------------------------------------------------
BLOCKING_STOP = "Should I proceed with the merge?"


def run_main(argv, stdin_text):
    out = io.StringIO()
    stdin = io.TextIOWrapper(io.BytesIO(stdin_text.encode("utf-8")), encoding="utf-8")
    code = gate.main(argv, stdin=stdin, stdout=out)
    return code, out.getvalue()


class TestFailOpen(GateCase):
    def test_positive_control_main_does_block(self):
        # Without this, every test below could pass because main() never blocks anything at all.
        code, out = run_main(["stop"], json.dumps({"transcript_path": self.write_t(BLOCKING_STOP)}))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["decision"], "block")
        code, out = run_main(["ask"], json.dumps(ASK_UNCLASSIFIED))
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_an_exception_inside_the_gate_allows(self):
        payload = json.dumps({"transcript_path": self.write_t(BLOCKING_STOP)})
        for target in ("scrub", "stop_handover", "last_assistant_text"):
            with self.subTest(target=target), mock.patch.object(gate, target, side_effect=RuntimeError("boom")):
                self.assertEqual(run_main(["stop"], payload), (0, ""))
        with mock.patch.object(gate, "evidence_lines", side_effect=RuntimeError("boom")):
            self.assertEqual(run_main(["ask"], json.dumps(ASK_UNCLASSIFIED)), (0, ""))
        with mock.patch.dict(gate.MODES, {"endrun": mock.Mock(side_effect=MemoryError())}):
            self.assertEqual(run_main(["endrun"], json.dumps({"last_assistant_message": BLOCKING_STOP})), (0, ""))

    def test_an_unwritable_state_directory_allows_rather_than_blocks_forever(self):
        blocker = self.tmp / "state-is-a-file"
        blocker.write_text("x", encoding="utf-8")
        gate.STATE = blocker / "sub"
        payload = {"transcript_path": self.write_t(REWORDED_TWO), "session_id": "w", "stop_hook_active": True}
        # The re-block budget cannot be recorded, so the rewrite path raises inside the gate: it must allow.
        with mock.patch.object(gate, "_take_own_block", return_value=True):
            self.assertEqual(run_main(["stop"], json.dumps(payload)), (0, ""))

    def test_an_unwritable_state_directory_never_blocks_on_any_path(self):
        # Every path that reaches _blocked(), repeated: a block whose ownership record cannot be written would
        # make the next continuation look foreign and be blocked again, without end. So no record, no block.
        blocker = self.tmp / "state-is-a-file"
        blocker.write_text("x", encoding="utf-8")
        gate.STATE = blocker / "sub"
        stop_payload = {"transcript_path": self.write_t(BLOCKING_STOP), "session_id": "w2"}
        for active in (False, True, True, True):
            with self.subTest(mode="stop", active=active):
                self.assertEqual(run_main(["stop"], json.dumps({**stop_payload, "stop_hook_active": active})),
                                 (0, ""))
        for payload in ({"last_assistant_message": BLOCKING_STOP, "session_id": "w3"},
                        {"last_assistant_message": BLOCKING_STOP, "session_id": "w4", "agent_id": "a1",
                         "agent_transcript_path": self.write_t(BLOCKING_STOP, "agent.jsonl")}):
            for active in (False, True, True):
                with self.subTest(mode="endrun", payload=payload, active=active):
                    self.assertEqual(run_main(["endrun"], json.dumps({**payload, "stop_hook_active": active})),
                                     (0, ""))

    def test_malformed_input_allows(self):
        for raw in ("", "not json", "[1, 2]", "null", '"a string"', '{"tool_input": 7}',
                    '{"transcript_path": 12}', '{"agent_transcript_path": 0, "agent_id": "a"}'):
            for mode in ("ask", "stop", "endrun"):
                with self.subTest(raw=raw, mode=mode):
                    self.assertEqual(run_main([mode], raw), (0, ""))

    def test_unknown_or_missing_mode_allows(self):
        self.assertEqual(run_main([], json.dumps({"last_assistant_message": BLOCKING_STOP})), (0, ""))
        self.assertEqual(run_main(["notify"], json.dumps({"last_assistant_message": BLOCKING_STOP})), (0, ""))


class TestEndToEnd(GateCase):
    """The real hook as the harness runs it: a separate interpreter, the payload on stdin."""

    def run_hook(self, mode, payload_bytes, **env_extra):
        env = {k: v for k, v in os.environ.items() if k not in ENV_VARS + ("PYTHONUTF8", "PYTHONIOENCODING")}
        env.update(DEEP_DIVE_GATE_STATE=str(self.tmp / "e2e-state"), **env_extra)
        return subprocess.run([sys.executable, "-I", str(HOOK), mode], input=payload_bytes, capture_output=True,
                              env=env, timeout=60, check=False)

    def test_ask_negative_control_and_pass(self):
        r = self.run_hook("ask", json.dumps(ASK_UNCLASSIFIED).encode("utf-8"))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
        r = self.run_hook("ask", json.dumps(ASK_PAYLOAD, ensure_ascii=False).encode("utf-8"))
        self.assertEqual((r.returncode, r.stdout.strip()), (0, b""))

    def test_garbage_stdin_fails_open(self):
        for raw in (b"\xff\xfe\x00garbage", b"{", b"[]"):
            for mode in ("ask", "stop", "endrun"):
                with self.subTest(raw=raw, mode=mode):
                    r = self.run_hook(mode, raw)
                    self.assertEqual((r.returncode, r.stdout.strip()), (0, b""))

    def run_hook_cp1252(self, mode, payload_bytes):
        """The real hook with sys.stdin forced to a cp1252 text wrapper, as a legacy Windows console gives it.
        PYTHONIOENCODING cannot do this: '-I' ignores every PYTHON* variable, so setting it tested nothing. The
        wrapper asserts the effective encoding before the hook runs, so a host where it did not take fails."""
        boot = ("import io, runpy, sys; "
                "sys.stdin = io.TextIOWrapper(sys.stdin.buffer, encoding='cp1252'); "
                "assert sys.stdin.encoding == 'cp1252', sys.stdin.encoding; "
                "sys.argv = [sys.argv[1], sys.argv[2]]; "
                "runpy.run_path(sys.argv[0], run_name='__main__')")
        env = {k: v for k, v in os.environ.items() if k not in ENV_VARS + ("PYTHONUTF8", "PYTHONIOENCODING")}
        env.update(DEEP_DIVE_GATE_STATE=str(self.tmp / "e2e-state"))
        return subprocess.run([sys.executable, "-I", "-c", boot, str(HOOK), mode], input=payload_bytes,
                              capture_output=True, env=env, timeout=60, check=False)

    def test_stdin_is_decoded_as_utf8_under_a_legacy_console_code_page(self):
        """With a cp1252 stdin the em dash in a valid line became mojibake, and the line was re-blocked as 'a class
        outside the list'. Run the real hook the way a Windows host does."""
        t = self.tmp / "t.jsonl"
        t.write_text("{}\n", encoding="utf-8")
        line = ("human-shaped: human-reserved " + EM + " the trigger is accepted only when the user types it in "
                "that window; no session can supply it.")
        payload = {"transcript_path": str(t), "stop_hook_active": True, "session_id": "enc",
                   "last_assistant_message": "Your call: switch the overnight run to unattended now?\n" + line}
        state = self.tmp / "e2e-state"
        state.mkdir(parents=True)
        (state / "enc.stopblock").write_text(json.dumps({"transcript": str(t), "size": 0}), encoding="utf-8")
        r = self.run_hook_cp1252("stop", json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        self.assertEqual((r.returncode, r.stdout.strip(), r.stderr.strip()), (0, b"", b""))
        # control: the same rewrite with no line IS blocked, so the empty output above is the decode working
        (state / "enc.stopblock").write_text(json.dumps({"transcript": str(t), "size": 0}), encoding="utf-8")
        payload["last_assistant_message"] = payload["last_assistant_message"].replace(line, "")
        payload["session_id"] = "enc"
        r = self.run_hook_cp1252("stop", json.dumps(payload).encode("utf-8"))
        self.assertEqual(json.loads(r.stdout)["decision"], "block")


class TestShippedWiring(unittest.TestCase):
    def test_snippet_wires_each_mode_to_its_event(self):
        hooks = json.loads(SNIPPET.read_text(encoding="utf-8"))["hooks"]
        wired = {(event, grp.get("matcher", ""), h["command"].split()[-1])
                 for event, groups in hooks.items() for grp in groups for h in grp["hooks"]}
        self.assertEqual(wired, {("PreToolUse", "AskUserQuestion", "ask"), ("Stop", "", "stop"),
                                 ("SubagentStop", "", "endrun")})
        for mode in ("ask", "stop", "endrun"):
            self.assertIn(mode, gate.MODES)

    def test_snippet_quotes_the_script_path(self):
        # The hook command runs through a shell, which splits an unquoted path at its spaces and silently
        # disables the gate once the placeholder is replaced with a path such as C:/Program Files/... The
        # interpreter stays a bare word: a leading quoted string is an expression, not a command, in PowerShell
        # (the documented fallback shell on Windows); an interpreter path with spaces uses the exec form instead.
        hooks = json.loads(SNIPPET.read_text(encoding="utf-8"))["hooks"]
        for groups in hooks.values():
            for grp in groups:
                for h in grp["hooks"]:
                    with self.subTest(command=h["command"]):
                        self.assertRegex(h["command"], r'^python "[^"]+/deep_dive_gate\.py" (ask|stop|endrun)$')
        self.assertIn("args", SNIPPET.read_text(encoding="utf-8"))   # the exec-form alternative is documented

    def test_source_is_ascii(self):
        # Non-ASCII in a regex is written as an escape, so the file reads the same on any code page.
        for name in ("deep_dive_gate.py", "test_deep_dive_gate.py", "settings-hook-snippet.json"):
            with self.subTest(name=name):
                (HERE / name).read_bytes().decode("ascii")


if __name__ == "__main__":
    unittest.main(verbosity=2)
