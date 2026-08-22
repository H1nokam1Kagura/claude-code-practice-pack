#!/usr/bin/env python3
"""Gate this toolkit's compliance core against the build-compliance skill's copy.

Two trees carry the same two modules, and they must not disagree:

    tools/claude-compliance-toolkit/findings.py         skills/.../scripts/checks/__init__.py
    tools/claude-compliance-toolkit/freshness.py        skills/.../scripts/freshness.py

WHY A GATE RATHER THAN A SHARED MODULE
    Neither side may import the other. The skill ships as a self-contained bundle and this toolkit
    ships as a standalone distribution, so a shared import would break both on the way out the
    door. The duplication is therefore deliberate, and this is the control that makes it safe.
    Same pattern, same reason, and deliberately the same exit contract as
    ../claude-permission-toolkit/check_interpreter_parity.py, which holds the two
    arbitrary-execution detectors to each other for exactly this reason.

WHY IT COMPARES BEHAVIOUR AND NOT BYTES
    The two copies are not meant to be byte-identical and never will be: the shipped one names the
    starter tables beside it, the skill's one names its own references directory, and each
    docstring is addressed to a different reader. A byte comparison would fail on the first line
    and would then have to be exempted, which is how a gate becomes a formality.

    So the subject is the SPECIFICATION -- the constants, the field set, the pattern classes -- and
    then the BEHAVIOUR over a shared probe table. That is the part a caller depends on, and it is
    the part that would break silently: two verdict ladders that rank SKIPPED differently produce
    reports that sort differently and agree on every individual line.

WHAT IT WOULD HAVE CAUGHT
    The reason this file exists rather than a note asking people to keep the copies in step: a
    remediation-cost rule was added to one copy on 2026-08-22 and had to be added to the other by
    hand. "Keep these in sync" is not a control -- it is the absence of one.

USAGE
    python check_compliance_parity.py                      # exit 0 = in parity
    python check_compliance_parity.py --sibling <dir>      # name the skill's scripts/ directory
    python check_compliance_parity.py --self-test          # prove the gate can fail

EXIT CONTRACT
    0  the specifications and the probed behaviour agree
    1  they diverge -- every divergence is named -- OR both sides are present and one would not
       import, which is INCONCLUSIVE: it ran and measured nothing, which is a failure
    2  the sibling is not in this tree at all, so this gate does not apply here. A scope fact,
       not a defect. Nothing was compared; still never a pass.

    NOTE WHICH SIDE IS WHICH. A missing sibling is the scope case (2), because this toolkit ships
    without it by design. A sibling that IS present and will not import is the failure case (1).
"""
from __future__ import annotations

import argparse
import dataclasses
import functools
import importlib.util
import io
import sys
from pathlib import Path

if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

print = functools.partial(print, flush=True)  # noqa: A001

HERE = Path(__file__).resolve().parent
DEFAULT_SIBLING = HERE.parent.parent / "skills" / "build-compliance" / "scripts"

EXIT_OK, EXIT_FAIL, EXIT_NOT_HERE = 0, 1, 2

# Probes for redact(). One per interesting shape rather than one per class: the class list itself
# is compared directly below, so this table's job is to catch a divergence in how a match is
# REWRITTEN -- which is where the two could agree on every pattern and still differ.
REDACT_PROBES = [
    "token: dapi0123456789abcdef0123",
    'DATABRICKS_PASSWORD = "correct-horse-battery"',
    "postgres://user:hunter2@db.invalid/x",
    "Bearer abcdefghijklmnopqrstuvwxyz",
    "-----BEGIN RSA PRIVATE KEY-----",
    "nothing secret here at all, just prose about a deny floor",
]

# Probes for the freshness verdict ladder. (rows, expected-shape) -- the expectation is only that
# the two agree, so the values are chosen to walk every branch including the empty table.
FRESHNESS_PROBES = [
    [],
    [{"verdict": "PINNED", "binding": True}],
    [{"verdict": "MOVED", "binding": True}],
    [{"verdict": "MOVED", "binding": False}],
    [{"verdict": "UNPROBED", "binding": True}],
    [{"verdict": "MOVED", "binding": False}, {"verdict": "UNPROBED", "binding": False}],
]


def load(path: Path, name: str):
    """Import a module from an explicit path, without putting its directory on sys.path.

    stdout is restored afterwards because both freshness copies rebind it at import time, and a
    gate that leaves the interpreter's stdout pointing at a wrapper it created is a gate with a
    side effect.

    The DISCARDED wrapper is detached rather than dropped, and that detail is load-bearing: a
    TextIOWrapper closes its underlying buffer when it is collected, so simply restoring the old
    stdout and letting the module's wrapper fall out of scope closes the real stdout underneath
    it. The symptom is the next print in this file raising on a closed file -- the checker dying
    inside its own reporting, which reads like a broken sibling rather than a broken checker.
    """
    saved = sys.stdout
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"no loader for {path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        created = sys.stdout
        if created is not saved:
            try:
                created.detach()
            except Exception:  # noqa: BLE001 -- nothing to do but keep the real stdout
                pass
        sys.stdout = saved


def compare_findings(a, b) -> list[str]:
    """a = this toolkit's copy, b = the skill's."""
    out: list[str] = []

    for const in ("MUST", "SHOULD", "INCONCLUSIVE", "SKIPPED", "NA", "PASS",
                  "UX_FREE", "UX_LOW", "UX_REAL"):
        va, vb = getattr(a, const, "<missing>"), getattr(b, const, "<missing>")
        if va != vb:
            out.append(f"findings: {const} is {va!r} here and {vb!r} in the sibling")

    if getattr(a, "VERDICT_ORDER", None) != getattr(b, "VERDICT_ORDER", None):
        out.append("findings: VERDICT_ORDER differs -- two reports would sort differently while "
                   "agreeing on every line")

    fa = [(f.name, f.type) for f in dataclasses.fields(a.Finding)]
    fb = [(f.name, f.type) for f in dataclasses.fields(b.Finding)]
    if fa != fb:
        only_a = [n for n, _ in fa if n not in {n2 for n2, _ in fb}]
        only_b = [n for n, _ in fb if n not in {n2 for n2, _ in fa}]
        out.append(f"findings: Finding fields differ -- only here {only_a}, only sibling {only_b}")

    ca = [n for n, _ in a._SECRET_PATTERNS]
    cb = [n for n, _ in b._SECRET_PATTERNS]
    if ca != cb:
        out.append(f"findings: secret classes differ -- only here {sorted(set(ca) - set(cb))}, "
                   f"only sibling {sorted(set(cb) - set(ca))}")
    pa = {n: p.pattern for n, p in a._SECRET_PATTERNS}
    pb = {n: p.pattern for n, p in b._SECRET_PATTERNS}
    for name in sorted(set(pa) & set(pb)):
        if pa[name] != pb[name]:
            out.append(f"findings: pattern for {name!r} differs between the copies")

    for probe in REDACT_PROBES:
        if a.redact(probe) != b.redact(probe):
            out.append(f"findings: redact() disagrees on {probe[:40]!r}")
        if a.classify(probe) != b.classify(probe):
            out.append(f"findings: classify() disagrees on {probe[:40]!r}")

    # cap_verdict and the cost-note rule, over both polarities of each.
    for binding in (True, False):
        ra = a.cap_verdict(a.Finding(control="X1", verdict=a.MUST, summary="s", source="src",
                                     binding=binding))
        rb = b.cap_verdict(b.Finding(control="X1", verdict=b.MUST, summary="s", source="src",
                                     binding=binding))
        if (ra.verdict, ra.detail) != (rb.verdict, rb.detail):
            out.append(f"findings: cap_verdict disagrees for binding={binding}")

    for note in ("", "a real, stated cost"):
        fn_a = getattr(a, "annotate_missing_cost_note", None)
        fn_b = getattr(b, "annotate_missing_cost_note", None)
        if (fn_a is None) != (fn_b is None):
            out.append("findings: annotate_missing_cost_note exists on only one copy")
            break
        if fn_a is None:
            break
        ra = fn_a(a.Finding(control="X1", verdict=a.SHOULD, summary="s", source="src",
                            ux_cost=a.UX_REAL, ux_note=note))
        rb = fn_b(b.Finding(control="X1", verdict=b.SHOULD, summary="s", source="src",
                            ux_cost=b.UX_REAL, ux_note=note))
        if ra.detail != rb.detail:
            out.append(f"findings: the cost-note rule disagrees for ux_note={note!r}")

    return out


def compare_freshness(a, b) -> list[str]:
    out: list[str] = []

    for const in ("PINNED", "MOVED", "UNPROBED",
                  "EXIT_OK", "EXIT_FAIL", "EXIT_SKIPPED", "EXIT_INCONCLUSIVE"):
        va, vb = getattr(a, const, "<missing>"), getattr(b, const, "<missing>")
        if va != vb:
            out.append(f"freshness: {const} is {va!r} here and {vb!r} in the sibling")

    for rows in FRESHNESS_PROBES:
        ca, cb = a.verdict_exit_code(list(rows)), b.verdict_exit_code(list(rows))
        if ca != cb:
            out.append(f"freshness: verdict_exit_code disagrees on {rows} -- {ca} vs {cb}")

    for ts in ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00.000Z", "2026-01-01T00:00:00+00:00",
               "2026-01-01T00:00:00.500Z", None):
        if a.normalise_ts(ts) != b.normalise_ts(ts):
            out.append(f"freshness: normalise_ts disagrees on {ts!r}")

    return out


def run(sibling: Path) -> int:
    print("COMPLIANCE CORE PARITY")
    print("-" * 78)
    print(f"  here    {HERE}")
    print(f"  sibling {sibling}")

    mine = {"findings": HERE / "findings.py", "freshness": HERE / "freshness.py"}
    theirs = {"findings": sibling / "checks" / "__init__.py",
              "freshness": sibling / "freshness.py"}

    missing = [str(p) for p in theirs.values() if not p.exists()]
    if missing:
        print("-" * 78)
        print("  the sibling copy is not in this tree -- nothing was compared")
        for m in missing:
            print(f"    absent: {m}")
        print("  exit 2 (does not apply here; never a pass)")
        return EXIT_NOT_HERE

    for p in mine.values():
        if not p.exists():
            print(f"!! INCONCLUSIVE: this toolkit is missing {p.name}")
            return EXIT_FAIL

    try:
        a_find = load(mine["findings"], "_parity_findings_here")
        b_find = load(theirs["findings"], "_parity_findings_sibling")
        a_fresh = load(mine["freshness"], "_parity_freshness_here")
        b_fresh = load(theirs["freshness"], "_parity_freshness_sibling")
    except Exception as exc:  # noqa: BLE001 -- the class of failure is the finding
        print("-" * 78)
        print(f"!! INCONCLUSIVE: both sides are present and one would not import -- {exc}")
        print("  exit 1 (it ran and measured nothing)")
        return EXIT_FAIL

    problems = compare_findings(a_find, b_find) + compare_freshness(a_fresh, b_fresh)

    print("-" * 78)
    if problems:
        for p in problems:
            print(f"  !! {p}")
        print("-" * 78)
        print(f"  {len(problems)} divergence(s). exit 1")
        return EXIT_FAIL

    print(f"  in parity: {len(dataclasses.fields(a_find.Finding))} Finding field(s), "
          f"{len(a_find._SECRET_PATTERNS)} secret class(es), "
          f"{len(a_find.VERDICT_ORDER)} verdict(s), "
          f"{len(REDACT_PROBES)} redaction probe(s), "
          f"{len(FRESHNESS_PROBES)} exit-ladder probe(s)")
    print("  exit 0")
    return EXIT_OK


def self_test() -> int:
    """Prove the comparison can fail, without editing either copy.

    A gate nobody has seen go red is a gate nobody should believe. Both directions are asserted:
    a perturbed constant must be caught, and an unperturbed pair must come back clean -- otherwise
    a comparator that returns "differs" for everything would pass this.
    """
    ok = True

    real = load(HERE / "findings.py", "_selftest_real")
    twin = load(HERE / "findings.py", "_selftest_twin")

    if compare_findings(real, twin):
        print("  !! a copy compared against itself reported a divergence")
        ok = False
    else:
        print("  ok  identical copies compare clean")

    twin.SKIPPED = "SKIPPED-RENAMED"
    if not compare_findings(real, twin):
        print("  !! a renamed verdict constant was not caught")
        ok = False
    else:
        print("  ok  a renamed verdict constant is caught")

    twin2 = load(HERE / "findings.py", "_selftest_twin2")
    twin2.VERDICT_ORDER = dict(twin2.VERDICT_ORDER)
    twin2.VERDICT_ORDER[twin2.SKIPPED], twin2.VERDICT_ORDER[twin2.INCONCLUSIVE] = (
        twin2.VERDICT_ORDER[twin2.INCONCLUSIVE], twin2.VERDICT_ORDER[twin2.SKIPPED])
    if not compare_findings(real, twin2):
        print("  !! a swapped verdict ranking was not caught -- the silent one")
        ok = False
    else:
        print("  ok  a swapped verdict ranking is caught")

    fresh_real = load(HERE / "freshness.py", "_selftest_fresh_real")
    fresh_twin = load(HERE / "freshness.py", "_selftest_fresh_twin")
    if compare_freshness(fresh_real, fresh_twin):
        print("  !! identical freshness copies reported a divergence")
        ok = False
    else:
        print("  ok  identical freshness copies compare clean")

    fresh_twin.EXIT_SKIPPED = 99
    if not compare_freshness(fresh_real, fresh_twin):
        print("  !! a changed exit code was not caught")
        ok = False
    else:
        print("  ok  a changed exit code is caught")

    print("-" * 78)
    print("  SELF-TEST PASS" if ok else "  SELF-TEST FAIL")
    return EXIT_OK if ok else EXIT_FAIL


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sibling", default=str(DEFAULT_SIBLING),
                    help="the build-compliance skill's scripts/ directory")
    ap.add_argument("--self-test", action="store_true",
                    help="prove the comparison can fail, then exit")
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()
    return run(Path(args.sibling))


if __name__ == "__main__":
    sys.exit(main())
