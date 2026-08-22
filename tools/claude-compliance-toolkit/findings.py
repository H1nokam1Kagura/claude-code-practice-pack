"""Shared types for a build-compliance static scan: the two pieces every check depends on.

Two things live here because everything else depends on them being exactly one implementation:

  Finding   the only shape a check may return
  redact()  the single chokepoint every finding passes through before serialisation

REDACTION IS A CONTROL, NOT A COURTESY.
    This tool reads files looking for credentials. If it then prints what it found, it has
    manufactured the exact exposure it was hired to detect -- and written it to a report that
    gets committed, mailed, or pasted into a ticket.

    A PreToolUse guard such as ../claude-permission-toolkit/secret-guard.ps1 cannot help here.
    It inspects the tool *command* before execution; it never sees this process's *output*. So the guarantee has to be built in, and
    it has to be one function rather than a discipline applied at each print site.

    Everything a check knows about a secret is reduced to: where it is, and what class it is.
    Never the value, never a prefix of it, never a length that would narrow a search.

THIS FILE IS ONE OF TWO COPIES, AND THE DUPLICATION IS DELIBERATE.
    The same core is carried by the build-compliance skill in the repository this toolkit is
    built from. Neither may import the other: that skill ships self-contained and this toolkit
    ships as a standalone bundle, so a shared import would break both on the way out the door.
    So the copies are kept and GATED -- check_compliance_parity.py holds them to one
    specification, and exits 2 rather than 0 when the sibling is not in this tree, because a
    comparison that did not happen is not a parity result. Same pattern, and the same reason, as
    ../claude-permission-toolkit/check_interpreter_parity.py.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict

# Verdicts. Ordered worst-first for report sorting.
MUST = "MUST"   # violates a clause the policy makes binding
SHOULD = "SHOULD"           # misses a standard or stated best practice
INCONCLUSIVE = "INCONCLUSIVE"  # the check RAN and measured nothing -- a failure, not a skip
SKIPPED = "SKIPPED"   # the check could not run -- NEVER a pass
NA = "N/A"            # out of scope, with a stated reason
PASS = "PASS"

# INCONCLUSIVE OUTRANKS SKIPPED, and that is the whole point of adding it.
#
#   SKIPPED       "I chose not to run this."     -> partial cover, exit 2
#   INCONCLUSIVE  "It ran and measured nothing." -> a failure, exit 1
#   N/A           "It ran, and there was genuinely nothing in scope, and here is why."
#
# The third one is the trap. N/A and INCONCLUSIVE both come out of a zero denominator, and only
# the check itself can tell them apart: N/A is a DIAGNOSED zero ("no mutating scripts exist, so
# there is nothing to gate"), INCONCLUSIVE is an undiagnosed one ("the manifest would not parse,
# so the inventory is empty for a reason that has nothing to do with the answer"). A check that
# reports the second as the first -- or worse, as PASS -- has manufactured coverage it does not
# have, which is the single failure mode this scanner exists to avoid.
VERDICT_ORDER = {MUST: 0, SHOULD: 1, INCONCLUSIVE: 2, SKIPPED: 3, NA: 4, PASS: 5}


# What the remediation costs the person who has to live with it.
#
# This is a required field because the tool exists to help someone comply, not to hand them a
# list of things that would make their work worse. A remediation with a real cost that is not
# stated reads as free, gets adopted, degrades the workflow, and teaches the owner to distrust
# the next suggestion. Naming the cost is what makes a suggestion honest enough to accept -- or
# to knowingly decline, which is an equally valid outcome.
UX_FREE = "none"       # costs nothing to adopt: a config line, a pin, an ignore rule
UX_LOW = "low"         # a one-time change, no ongoing friction
UX_REAL = "real"       # ongoing friction. State it plainly and offer the cheaper partial option.


@dataclass
class Finding:
    control: str                      # an id in YOUR control catalog -- see control-catalog.example.md
    verdict: str
    summary: str                      # one line, the claim
    source: str                       # the document the control is drawn from
    detail: str = ""                  # why, and what was observed
    remediation: str = ""             # the smallest correct fix
    ux_cost: str = UX_FREE            # what adopting the remediation costs the owner
    ux_note: str = ""                 # required when ux_cost is UX_REAL: what the friction IS
    evidence: list[str] = field(default_factory=list)   # "path:line" or "path"
    binding: bool = False             # False caps this finding at SHOULD

    @property
    def family(self) -> str:
        return self.control[0] if self.control else "?"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["family"] = self.family
        return d


# ── redaction ─────────────────────────────────────────────────────────────────────────────
#
# Ordered most-specific first: a Databricks PAT would also match the generic long-hex rule, and
# the specific label is more useful in a report than "high-entropy string".
_SECRET_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("databricks-pat",   re.compile(r"dapi[0-9a-fA-F]{16,}")),
    ("github-pat",       re.compile(r"gh[pousr]_[A-Za-z0-9]{16,}")),
    ("github-fine-pat",  re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("anthropic-key",    re.compile(r"sk-ant-[A-Za-z0-9\-_]{16,}")),
    ("openai-key",       re.compile(r"sk-[A-Za-z0-9]{32,}")),
    ("aws-access-key",   re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("google-api-key",   re.compile(r"AIza[0-9A-Za-z\-_]{35}")),
    ("slack-token",      re.compile(r"xox[abprs]-[0-9A-Za-z\-]{10,}")),
    ("private-key-block", re.compile(r"-----BEGIN[ A-Z]*PRIVATE KEY-----")),
    ("jwt",              re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")),
    ("bearer-token",     re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{20,}")),
    # assignment of a secret-named variable to a literal
    ("assigned-secret",  re.compile(
        r"(?i)\b([A-Za-z0-9_]*(?:password|passwd|pwd|token|secret|apikey|api_key|credential)[A-Za-z0-9_]*)"
        r"\s*[:=]\s*[\"']?([^\s\"',;)]{6,})")),
    # connection strings carrying inline credentials
    ("connection-string", re.compile(r"(?i)\b[a-z0-9+.\-]+://[^\s/@:]+:[^\s/@]+@\S+")),
    # long high-entropy hex/base64 runs, last resort
    ("high-entropy-hex", re.compile(r"\b[0-9a-fA-F]{40,}\b")),
    ("high-entropy-b64", re.compile(r"\b[A-Za-z0-9+/]{48,}={0,2}\b")),
]


def classify(text: str) -> list[str]:
    """Return the secret classes present in `text`. Never returns the values."""
    return [name for name, pat in _SECRET_PATTERNS if pat.search(text)]


def redact(text: str) -> str:
    """Replace every recognised secret with an opaque class marker.

    `assigned-secret` keeps the variable NAME (which is the useful part of the finding) and
    destroys only the value. Everything else is replaced whole.
    """
    if not text:
        return text
    out = text
    for name, pat in _SECRET_PATTERNS:
        if name == "assigned-secret":
            out = pat.sub(lambda m: f"{m.group(1)}=<redacted:{name}>", out)
        else:
            out = pat.sub(f"<redacted:{name}>", out)
    return out


def redact_finding(f: Finding) -> Finding:
    """The chokepoint. Every finding passes through this before it is serialised or printed."""
    return Finding(
        control=f.control,
        verdict=f.verdict,
        summary=redact(f.summary),
        source=redact(f.source),
        detail=redact(f.detail),
        remediation=redact(f.remediation),
        ux_cost=f.ux_cost,
        ux_note=redact(f.ux_note),
        evidence=[redact(e) for e in f.evidence],
        binding=f.binding,
    )


def cap_verdict(f: Finding) -> Finding:
    """A non-binding source cannot produce a MUST.

    Enforced here rather than trusted to each check, because 'this is guidance, not policy' is
    exactly the distinction that erodes when a tool is written in a hurry -- and overstating a
    guidance note as a binding violation is how a compliance tool loses its reader.
    """
    if f.verdict == MUST and not f.binding:
        f.verdict = SHOULD
        f.detail = (f.detail + " ").strip() + " [capped to SHOULD: source is not binding policy]"
    return f


def annotate_missing_cost_note(f: Finding) -> Finding:
    """A `real` cost with no note is the one field the method requires and the type did not.

    ux_note has been documented as required when ux_cost is UX_REAL since this file was written,
    and it was required by PROSE ALONE -- which is the shape this whole tool argues against. The
    omission is expensive rather than untidy: an unstated real cost reads as free, gets adopted,
    degrades the workflow, and teaches the owner to discount the next suggestion, which costs more
    than the gap that prompted it.

    It ANNOTATES rather than raises, matching how an unknown control id is already handled at the
    same chokepoint. A report that names its own gap is worth more than a scan that died producing
    nothing, and the warning lands IN the finding, so the reader meets it rather than only whoever
    ran the scan.
    """
    if f.ux_cost == UX_REAL and not f.ux_note.strip():
        f.detail = (f.detail + " ").strip() + (
            " [WARNING: ux_cost is 'real' and ux_note is empty -- the ongoing friction was never "
            "stated, so this remediation reads as free]")
    return f


# ── THE CHOKEPOINT ────────────────────────────────────────────────────────────────────────
#
# Three transforms have to happen to every finding before it is serialised, and until this
# existed a caller had to remember all three and call them in the right order. That is the shape
# this whole tool argues against: a guarantee that depends on somebody remembering to apply it is
# not a guarantee. The cost-note rule was added on 2026-08-22 with exactly that defect -- it
# shipped as a function nobody was obliged to call, tested in isolation, and reachable only by a
# caller who had read the note asking them to call it.
#
# OMISSION IS THE FAILURE MODE, NOT ORDER. Getting the order wrong is visible in the output; a
# missing stage looks exactly like a finding that did not need it. So the stages are DATA and
# finalize() folds over them: a new stage is added in one place, every caller gets it, and
# check_compliance_parity.py compares the tuple by name across both copies, so a stage added on
# one side and not the other is a divergence rather than a difference of opinion.
PIPELINE = (cap_verdict, annotate_missing_cost_note, redact_finding)


def finalize(f: Finding) -> Finding:
    """Apply every pre-serialisation transform, in order. The ONLY call a caller needs.

    Use this rather than the stages individually. They stay public because the tests target them
    one at a time -- a stage proved only through the composition is a stage whose own failure is
    hard to localise -- but a production caller reaching for one of them by hand is reaching past
    the guarantee.
    """
    for stage in PIPELINE:
        f = stage(f)
    return f
