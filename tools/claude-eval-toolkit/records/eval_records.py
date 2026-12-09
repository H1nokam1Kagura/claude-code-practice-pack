#!/usr/bin/env python3
"""eval_records.py -- import native harness output as records, report coverage, compare two runs,
calibrate a judge, and run the bounded robustness pilot.

    python eval_records.py import --suite routing   --input results.json --metadata meta.json --out r.jsonl
    python eval_records.py import --suite compiler  --input case.control.json --metadata meta.json --out r.jsonl
    python eval_records.py import --suite behaviour --input case.json --transcripts runs/case \\
                                  --metadata meta.json --out r.jsonl
    python eval_records.py report  records.jsonl
    python eval_records.py compare baseline.jsonl current.jsonl
    python eval_records.py calibrate --labels human.json --predictions judge.json --policy policy.json
    python eval_records.py admit-pilot
    python eval_records.py pilot --backend anthropic:<model> --reps 2 --out runs/pilot-b1

EXIT CONTRACT
    0  the operation succeeded, or the verdict is pass
    1  a demonstrated failure (a regression, a calibration fail, a pilot failure, a case that
       would not admit)
    2  invalid input, or INCONCLUSIVE, or the backend is unavailable. Never a pass.

An import or a report exiting 0 is NOT an acceptance verdict: it means the conversion worked.
Every command but `pilot` is offline. Nothing is written except the path you name, and `import`
refuses to overwrite one.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import adapters  # noqa: E402
import backends  # noqa: E402
import pilot  # noqa: E402
from calibration import calibrate  # noqa: E402
from contract import compare, report, validate_run  # noqa: E402


def load_rows(path):
    rows = [json.loads(s) for s in Path(path).read_text(encoding="utf-8-sig").splitlines() if s.strip()]
    validate_run(rows)
    return rows


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import")
    imp.add_argument("--suite", choices=["routing", "compiler", "behaviour"], required=True)
    imp.add_argument("--input", required=True)
    imp.add_argument("--metadata", required=True)
    imp.add_argument("--transcripts")
    imp.add_argument("--out", required=True)
    rep = sub.add_parser("report")
    rep.add_argument("records")
    cmp = sub.add_parser("compare")
    cmp.add_argument("baseline")
    cmp.add_argument("current")
    cal = sub.add_parser("calibrate")
    cal.add_argument("--labels", required=True)
    cal.add_argument("--predictions", required=True)
    cal.add_argument("--policy", required=True)
    sub.add_parser("admit-pilot")
    live = sub.add_parser("pilot")
    live.add_argument("--backend", required=True)
    live.add_argument("--out", required=True)
    live.add_argument("--reps", type=int, default=3)
    live.add_argument("--case", action="append")
    live.add_argument("--skill", help="optional SKILL.md: adds a skill arm to every case")
    args = p.parse_args(argv)
    try:
        if args.command == "import":
            meta = adapters.read(args.metadata)
            fn = getattr(adapters, args.suite)
            if args.suite == "behaviour":
                if not args.transcripts:
                    raise ValueError("--suite behaviour needs --transcripts")
                rows = fn(args.input, args.transcripts, meta)
            else:
                rows = fn(args.input, meta)
            with Path(args.out).open("x", encoding="utf-8") as f:
                f.writelines(json.dumps(r, allow_nan=False) + "\n" for r in rows)
            result = {"imported": len(rows), "note": "conversion, not an acceptance verdict"}
        elif args.command == "report":
            result = report(load_rows(args.records))
        elif args.command == "compare":
            result = compare(load_rows(args.baseline), load_rows(args.current))
        elif args.command == "calibrate":
            result = calibrate(adapters.read(args.labels), adapters.read(args.predictions),
                               adapters.read(args.policy))
        elif args.command == "admit-pilot":
            result = {c["case_id"]: pilot.admit(c) for c in pilot.cases()}
            if not all(v["admitted"] for v in result.values()):
                result["verdict"] = "fail"
        else:
            client = backends.Client(backends.from_spec(args.backend))
            rows = pilot.run(args.out, client, args.reps, args.case, args.skill)
            result = report(rows)
            result["verdict"] = ("inconclusive" if any(r["outcome"] == "unmeasured" for r in rows)
                                 else "fail" if any(r["outcome"] == "fail" for r in rows) else "pass")
            result["scope"] = "synthetic pilot task success; not skill contribution or release acceptance"
        print(json.dumps(result, indent=2, allow_nan=False))
        return {"pass": 0, "fail": 1, "inconclusive": 2}.get(result.get("verdict"), 0)
    except backends.BackendUnavailable as exc:
        print(json.dumps({"verdict": "inconclusive", "skipped": str(exc)}))
        return 2
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as exc:
        print(json.dumps({"verdict": "inconclusive", "error": str(exc)}))
        return 2


if __name__ == "__main__":
    sys.exit(main())
