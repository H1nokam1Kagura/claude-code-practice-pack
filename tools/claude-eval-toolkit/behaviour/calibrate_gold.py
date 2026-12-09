#!/usr/bin/env python3
"""Score a case's checks against its GOLD answer -- the human one -- and nothing else.

A case that carries a gold answer has a property no other case has: there is one text the checks
MUST agree with. If a `present` check misses the gold, or an `absent` check fires on it, the check
is wrong. Not strict, not a high bar -- wrong. The gold is what a good answer looks like, so a
column the gold fails will mark good drafts down and flatter bad ones.

Run this BEFORE the first batch, and again after editing any pattern. It makes no model calls.

    python calibrate_gold.py --case cases/incident_triage.json

The case must carry `_gold` (path, resolved like `fixture`) and may carry `_gold_section`: a
heading after which the gradable text begins. That matters -- a gold file usually also holds the
annotation explaining WHY the answer is right, and that annotation names every behaviour the
checks look for, so grading the whole file scores the commentary and always passes.

Exit: 0 every check agrees with the gold; 1 a check disagrees (fix the check, not the gold);
2 there is nothing to calibrate against (no `_gold`, file missing, marker missing).
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

STOP = re.compile(r"^#{2,3} (Why this is the reference|Why this is gold|Annotation)", re.M)


def resolve(root, rel):
    p = pathlib.Path(rel).expanduser()
    return p if p.is_absolute() else root / p


def gradable_text(case, root):
    if "_gold" not in case:
        raise LookupError("the case carries no `_gold` -- nothing to calibrate against")
    gold_path = resolve(root, case["_gold"])
    if not gold_path.exists():
        raise LookupError(f"gold not found: {gold_path}")
    text = gold_path.read_text(encoding="utf-8", errors="ignore")
    marker = case.get("_gold_section")
    if marker:
        if marker not in text:
            raise LookupError(f"`_gold_section` {marker!r} is not in the gold file -- fix the marker, do not drop it")
        text = text.split(marker, 1)[1]
        stop = STOP.search(text)
        if stop:
            text = text[:stop.start()]
    return text


def calibrate(case, root, out=print):
    try:
        text = gradable_text(case, root)
    except LookupError as exc:
        out(str(exc))
        return 2
    wrong = []
    width = max(len(c) for c in case["checks"])
    for name, spec in case["checks"].items():
        pattern = spec["pattern"] if isinstance(spec, dict) else spec
        expect = spec.get("expect", "present") if isinstance(spec, dict) else "present"
        hit = bool(re.search(pattern, text, re.I | re.S))
        ok = hit if expect == "present" else not hit
        if not ok:
            wrong.append((name, expect))
        out(f"  {'ok ' if ok else 'BAD'}  {expect:<8} {name:<{width}}")
    out("")
    if not wrong:
        out(f"CLEAN - all {len(case['checks'])} checks agree with the human answer.")
        return 0
    out(f"{len(wrong)} CHECK(S) DISAGREE WITH THE GOLD. Fix the check, not the gold:")
    for name, expect in wrong:
        out(f"  - {name}: " + ("expected present, missed the gold" if expect == "present"
                               else "expected absent, fired on the gold"))
    return 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--case", required=True)
    ap.add_argument("--show-text", action="store_true", help="print the graded slice and exit")
    args = ap.parse_args(argv)
    case_path = pathlib.Path(args.case).resolve()
    case = json.loads(case_path.read_text(encoding="utf-8"))
    if args.show_text:
        try:
            print(gradable_text(case, case_path.parent))
        except LookupError as exc:
            print(exc)
            return 2
        return 0
    return calibrate(case, case_path.parent)


if __name__ == "__main__":
    sys.exit(main())
