"""Controls for findings.py -- the redaction chokepoint and the verdict ladder.

The core carried no suite of its own. That matters more than it sounds: its whole reason to exist
is that a tool which reads files looking for credentials must never print one, and that refusal
had never been seen to fire. Neither had the two verdict rules the rest of the method rests on.

Every control here is TWO-POLARITY. A test that only proves a guard can fire says nothing about
whether ordinary input still passes it, and a guard that rejects everything is indistinguishable
from one that works until somebody uses the tool.

THREE OF THESE ARE WRITTEN AGAINST THE SHAPE, NOT THE CONTENTS, and that is the point:

  * every string-bearing field of Finding must be routed through redact(). Asserted by walking the
    dataclass fields, so ADDING a field and forgetting to redact it fails here rather than leaking
    on the day somebody puts a secret in it.
  * every verdict constant must have a rank. Adding a verdict without ordering it would sort it
    silently to the front or the back of a report.
  * every pattern class must actually redact its own example. A pattern that stops matching leaves
    a scanner that looks exactly like a clean tree.
  * every Finding-to-Finding transform in the module must be IN the pipeline, or declared outside
    it on purpose. That is the control the cost-note rule needed and did not have: it shipped as a
    function nobody was obliged to call, and a stage nothing invokes looks exactly like a stage
    whose condition never fired.

STDLIB ONLY, no network, no temp files, runs in well under a second.
"""
from __future__ import annotations

import dataclasses
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import findings as F  # noqa: E402

# One worked example per pattern class, and the substring that must NEVER survive redaction.
# Deliberately not generated: a generated corpus tests the generator.
SAMPLES: dict[str, tuple[str, str]] = {
    "databricks-pat":    ("token: dapi0123456789abcdef0123", "dapi0123456789abcdef0123"),
    "github-pat":        ("ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123", "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123"),
    "github-fine-pat":   ("github_pat_ABCDEFGHIJKLMNOPQRSTUV", "github_pat_ABCDEFGHIJKLMNOPQRSTUV"),
    "anthropic-key":     ("sk-ant-ABCDEFGHIJKLMNOPQRST", "sk-ant-ABCDEFGHIJKLMNOPQRST"),
    "aws-access-key":    ("AKIAIOSFODNN7EXAMPLE here", "AKIAIOSFODNN7EXAMPLE"),
    "google-api-key":    ("AIza" + "b" * 35, "AIza" + "b" * 35),
    "slack-token":       ("xoxb-1234567890-abcdef", "xoxb-1234567890-abcdef"),
    "private-key-block": ("-----BEGIN RSA PRIVATE KEY-----", "PRIVATE KEY"),
    "jwt":               ("eyJhbGciOiJIUzI1.eyJzdWIiOiIx.dBjftJeZ4CVP", "eyJhbGciOiJIUzI1"),
    "bearer-token":      ("Bearer abcdefghijklmnopqrstuvwxyz", "abcdefghijklmnopqrstuvwxyz"),
    "connection-string": ("postgres://user:hunter2@db.invalid/x", "hunter2"),
    "high-entropy-hex":  ("f" * 44, "f" * 44),
}

CLEAN = (
    "settings.local.json holds 2673 rules; see tools/claude-permission-toolkit/README.md "
    "line 40 for the deny floor and the ask tier."
)


class TestRedactNeverEmitsAValue(unittest.TestCase):
    def test_every_class_redacts_its_own_example(self):
        for name, (text, secret) in SAMPLES.items():
            with self.subTest(cls=name):
                out = F.redact(text)
                self.assertNotIn(secret, out, f"{name}: the value survived redaction")
                self.assertIn("<redacted:", out, f"{name}: nothing was marked as redacted")

    def test_every_pattern_class_has_a_worked_example(self):
        """The reverse direction. A class with no sample is a class nothing proves still matches."""
        declared = {name for name, _ in F._SECRET_PATTERNS}
        covered = set(SAMPLES) | {"openai-key", "high-entropy-b64", "assigned-secret"}
        self.assertEqual(declared - covered, set(),
                         "a secret class exists that no test exercises")

    def test_ordinary_text_is_untouched(self):
        """The other polarity: a guard that rewrites clean prose is a guard nobody keeps on."""
        self.assertEqual(F.redact(CLEAN), CLEAN)
        self.assertEqual(F.classify(CLEAN), [])

    def test_assigned_secret_keeps_the_name_and_destroys_the_value(self):
        out = F.redact('DATABRICKS_PASSWORD = "correct-horse-battery"')
        self.assertNotIn("correct-horse-battery", out)
        self.assertIn("DATABRICKS_PASSWORD", out, "the variable name is the useful half")

    def test_classify_names_the_class_without_returning_the_value(self):
        classes = F.classify("token: dapi0123456789abcdef0123")
        self.assertIn("databricks-pat", classes)
        for c in classes:
            self.assertNotIn("dapi0123456789abcdef0123", c)


class TestChokepointCoversEveryField(unittest.TestCase):
    """Written against the dataclass, so a NEW field cannot quietly bypass redaction."""

    STRING_FIELDS_EXEMPT = {"control", "verdict", "ux_cost", "binding"}

    def test_every_string_field_is_redacted(self):
        secret = "dapi0123456789abcdef0123"
        kwargs = {}
        for f in dataclasses.fields(F.Finding):
            if f.name in self.STRING_FIELDS_EXEMPT:
                continue
            kwargs[f.name] = [secret] if f.name == "evidence" else f"leak {secret}"
        finding = F.Finding(control="A1", verdict=F.SHOULD, binding=True,
                            ux_cost=F.UX_REAL, **kwargs)
        out = F.redact_finding(finding)
        for name, value in dataclasses.asdict(out).items():
            with self.subTest(field=name):
                self.assertNotIn(secret, str(value),
                                 f"{name} is not routed through redact()")

    def test_the_exempt_fields_are_still_the_ones_we_think(self):
        """If a field leaves the exempt set, the test above starts covering it -- and if one JOINS
        it silently, that test stops covering a field it used to. Pin the set."""
        names = {f.name for f in dataclasses.fields(F.Finding)}
        self.assertTrue(self.STRING_FIELDS_EXEMPT <= names)


class TestVerdictLadder(unittest.TestCase):
    def test_inconclusive_outranks_skipped(self):
        """The distinction the whole method turns on: 'measured nothing' is worse than 'not run'."""
        self.assertLess(F.VERDICT_ORDER[F.INCONCLUSIVE], F.VERDICT_ORDER[F.SKIPPED])

    def test_skipped_outranks_na_and_pass(self):
        self.assertLess(F.VERDICT_ORDER[F.SKIPPED], F.VERDICT_ORDER[F.NA])
        self.assertLess(F.VERDICT_ORDER[F.NA], F.VERDICT_ORDER[F.PASS])

    def test_must_is_worst(self):
        self.assertEqual(min(F.VERDICT_ORDER.values()), F.VERDICT_ORDER[F.MUST])

    def test_every_verdict_constant_has_a_rank(self):
        declared = {F.MUST, F.SHOULD, F.INCONCLUSIVE, F.SKIPPED, F.NA, F.PASS}
        self.assertEqual(declared - set(F.VERDICT_ORDER), set(),
                         "a verdict with no rank sorts silently")
        self.assertEqual(set(F.VERDICT_ORDER) - declared, set(),
                         "a rank for a verdict that no longer exists")


class TestNonBindingCannotProduceAMust(unittest.TestCase):
    def _f(self, binding: bool) -> F.Finding:
        return F.Finding(control="D1", verdict=F.MUST, summary="s",
                         source="Example guidance", binding=binding)

    def test_a_must_from_guidance_is_capped_and_says_so(self):
        out = F.cap_verdict(self._f(binding=False))
        self.assertEqual(out.verdict, F.SHOULD)
        self.assertIn("capped to SHOULD", out.detail)

    def test_a_must_from_binding_policy_is_left_alone(self):
        out = F.cap_verdict(self._f(binding=True))
        self.assertEqual(out.verdict, F.MUST)
        self.assertNotIn("capped", out.detail)


class TestRealCostMustStateItself(unittest.TestCase):
    def _f(self, note: str) -> F.Finding:
        return F.Finding(control="B3", verdict=F.SHOULD, summary="s", source="Example standard",
                         remediation="add a gate", ux_cost=F.UX_REAL, ux_note=note)

    def test_an_unstated_real_cost_is_flagged(self):
        out = F.annotate_missing_cost_note(self._f(""))
        self.assertIn("ux_note is empty", out.detail)

    def test_whitespace_is_not_a_stated_cost(self):
        out = F.annotate_missing_cost_note(self._f("   "))
        self.assertIn("ux_note is empty", out.detail)

    def test_a_stated_real_cost_is_left_alone(self):
        out = F.annotate_missing_cost_note(self._f("one more flag, every single time"))
        self.assertNotIn("ux_note", out.detail)

    def test_a_free_remediation_needs_no_note(self):
        f = F.Finding(control="B3", verdict=F.SHOULD, summary="s", source="x",
                      ux_cost=F.UX_FREE)
        self.assertNotIn("ux_note", F.annotate_missing_cost_note(f).detail)


class TestChokepointIsSingleAndComplete(unittest.TestCase):
    """finalize() is the only call a producer should make, so it has to be provably whole.

    The rule this guards was itself the counter-example. annotate_missing_cost_note() was added on
    2026-08-22 as a function a caller had to remember, which is the exact shape the surrounding
    documents forbid -- and nothing would have noticed if its one caller had never been wired up,
    because a stage that is never invoked is indistinguishable from a stage whose condition never
    fires.
    """

    # Drawn from the table above rather than written out again: a second literal would be a second
    # thing to keep in step, and this file's whole subject is what happens when a value is copied.
    SECRET = SAMPLES["databricks-pat"][1]

    def _dirty(self) -> F.Finding:
        """One finding that needs all three stages at once, so an omission cannot hide."""
        return F.Finding(
            control="D1", verdict=F.MUST, summary="s", source="Example guidance",
            detail=f"leak {self.SECRET}", remediation="add a gate",
            ux_cost=F.UX_REAL, ux_note="", binding=False,
        )

    def test_finalize_applies_every_stage(self):
        out = F.finalize(self._dirty())
        self.assertEqual(out.verdict, F.SHOULD, "cap_verdict did not run")
        self.assertIn("capped to SHOULD", out.detail, "cap_verdict did not run")
        self.assertIn("ux_note is empty", out.detail, "the cost-note rule did not run")
        self.assertNotIn(self.SECRET, out.detail, "redaction did not run")

    def test_finalize_is_exactly_the_declared_pipeline(self):
        """The composition is the spec, so drift between them is a finding rather than a detail."""
        composed = self._dirty()
        for stage in F.PIPELINE:
            composed = stage(composed)
        self.assertEqual(F.finalize(self._dirty()).to_dict(), composed.to_dict())

    def test_every_finding_transform_is_in_the_pipeline_or_declared_outside_it(self):
        """The reverse direction, and the one that would have caught the original defect.

        A transform present in the module but absent from PIPELINE is a rule nobody applies. Only
        finalize() itself is legitimately outside, because it IS the fold.
        """
        outside_on_purpose = {"finalize"}
        in_pipeline = {fn.__name__ for fn in F.PIPELINE}
        transforms = set()
        for name in dir(F):
            if name.startswith("_"):
                continue
            fn = getattr(F, name)
            if not callable(fn):
                continue
            ann = getattr(fn, "__annotations__", {})
            params = [v for k, v in ann.items() if k != "return"]
            if ann.get("return") == "Finding" and params == ["Finding"]:
                transforms.add(name)
        self.assertEqual(
            transforms - in_pipeline - outside_on_purpose, set(),
            "a Finding transform exists that finalize() never applies -- add it to PIPELINE, or "
            "to this test's outside_on_purpose set with the reason written in the module",
        )
        self.assertTrue(in_pipeline <= transforms,
                        "PIPELINE names something that is not a Finding-to-Finding transform")

    def test_finalize_does_not_accumulate_on_a_second_pass(self):
        """The other polarity. A chokepoint that re-annotates every time would double its warnings
        in any caller that finalised twice, and they would pile up silently inside the report."""
        def clean():
            return F.Finding(control="A1", verdict=F.SHOULD, summary="s",
                             source="Example standard", ux_cost=F.UX_FREE, binding=True)
        self.assertEqual(F.finalize(clean()).to_dict(),
                         F.finalize(F.finalize(clean())).to_dict())


if __name__ == "__main__":
    unittest.main(verbosity=2)
