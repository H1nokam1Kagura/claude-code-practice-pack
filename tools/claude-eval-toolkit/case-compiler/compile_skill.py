#!/usr/bin/env python3
"""compile_skill.py -- turn a skill into admitted, discriminating eval cases, one clause at a time.

Every harness in this toolkit is limited by CASE SUPPLY, not by grading: cases are hand-written,
few, and authored apart from the skill they test, so they drift from it. This compiles a skill's
own text into cases and reports, per clause, whether a case could ever check it -- and, for the
ones it can, whether the skill EARNS that clause against a no-skill control.

    python compile_skill.py clauses SKILL.md --backend anthropic:<model> --out runs/my-skill
    python compile_skill.py case    --clauses runs/my-skill/clauses.json --clause-id <id> \\
                                    --skill SKILL.md --file-name deploy.sh \\
                                    --backend anthropic:<model> --independent-backend openai:<model> \\
                                    --out runs/my-skill/case-<id>.json
    python compile_skill.py control --case runs/my-skill/case-<id>.json --skill SKILL.md \\
                                    --backend anthropic:<model> --judge-backend openai:<model> --reps 3

INDEPENDENCE MATTERS MORE THAN TIER. The model that judges a case should not be the one that wrote
it, and the alternative review that proves the checks are not too literal must come from a client
that never saw them. Both default to the main backend if you do not name another, and the output
says so rather than letting a self-graded case pass as an independent one.

EXIT CONTRACT
    clauses   0 every clause extracted and classified; 1 an unclassified clause or nothing
              extracted; 2 the backend is unavailable
    case      0 admitted; 1 rejected (the reasons are printed); 2 backend unavailable
    control   0 earned; 1 unearned or skill_fails (both "measured, and the clause did not earn its
              place"), or the case is not admitted AS STORED (admission is re-run and the frozen
              case_id re-checked before any call); 2 indeterminate, or backend unavailable.
              Never a pass on 2.

Everything is written under --out; nothing outside it. Cache lives beside the outputs, so a rerun
of the same prompts costs nothing and a changed prompt or model is never served a stale answer.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import backends  # noqa: E402
import clauses as S1  # noqa: E402
import prose_cases as P  # noqa: E402
import testability as S2  # noqa: E402


def client_for(spec, cache_dir):
    return backends.Client(backends.from_spec(spec), cache_dir=cache_dir)


def cmd_clauses(args) -> int:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    client = client_for(args.backend, out / "cache")
    skill_path = Path(args.skill)
    skill = args.name or skill_path.parent.name
    stats = {}
    cl = S1.extract_prose(client, skill, skill_path.name, skill_path.read_text(encoding="utf-8"), stats)
    S2.classify(client, cl, stats)
    errs = S2.problems(cl)
    (out / "clauses.json").write_text(json.dumps({"skill": skill, "backend": client.label, "stats": stats,
                                                  "clauses": [c.to_dict() for c in cl]}, indent=1),
                                      encoding="utf-8")
    lines = [f"# Testability report: {skill}", "", f"backend: {client.label}", ""]
    for label in ("deterministic", "judge_only", "untestable", "unclassified"):
        group = [c for c in cl if c.testability == label]
        lines.append(f"## {label} ({len(group)})")
        lines.append("")
        for c in group:
            note = f" -- {c.extra['triangulation']}" if c.extra.get("triangulation") else ""
            lines.append(f"- `{c.clause_id}` {c.text_verbatim}{note}")
        lines.append("")
    rejected = {k: v for k, v in stats.items() if k.startswith("rejected_") and k != "rejected_examples"}
    lines.append(f"Rejected quotes (not verbatim, fragments, bad vocabulary): {rejected or 'none'}")
    for ex in stats.get("rejected_examples", []):
        lines.append(f"- rejected: {ex}")
    if stats.get("skipped_empty_sections"):
        lines.append(f"Headings with no content under them (nothing to extract): {stats['skipped_empty_sections']}")
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"{len(cl)} clause(s); wrote {out / 'clauses.json'} and {out / 'report.md'}")
    for e in errs:
        print(f"PROBLEM: {e}")
    return 1 if errs else 0


def cmd_case(args) -> int:
    data = json.loads(Path(args.clauses).read_text(encoding="utf-8"))
    clause = next((c for c in data["clauses"] if c["clause_id"] == args.clause_id), None)
    if clause is None:
        print(f"no clause {args.clause_id!r} in {args.clauses}")
        return 1
    out = Path(args.out)
    cache = out.parent / "cache"
    client = client_for(args.backend, cache)
    indep = client_for(args.independent_backend, cache) if args.independent_backend else None
    spec = P.generate(client, skill=data["skill"], skill_text=Path(args.skill).read_text(encoding="utf-8"),
                      clause=clause, file_name=args.file_name, independent_client=indep)
    spec["admission"] = P.admit(spec)
    spec["case_id"] = P.case_id(spec)
    out.write_text(json.dumps(spec, indent=1), encoding="utf-8")
    a = spec["admission"]
    print(f"case {spec['case_id']}: {a['status']}  ({spec['independence']})")
    for r in a["reasons"]:
        print(f"  - {r}")
    return 0 if a["admitted"] else 1


def cmd_control(args) -> int:
    spec = json.loads(Path(args.case).read_text(encoding="utf-8"))
    if not spec.get("admission", {}).get("admitted"):
        print("refusing: the case was not admitted, so its checks have not been shown to discriminate")
        return 1
    # The stored flag is a claim about the file as it was. Re-run admission on the file as it IS,
    # and require its frozen identity to match, before anything is measured.
    fresh = P.admit(spec)
    if not fresh["admitted"] or P.case_id(spec) != spec.get("case_id"):
        why = fresh["reasons"] or ["the case's fixtures or checks changed after admission (case_id mismatch)"]
        print("refusing: the case no longer passes admission as stored -- re-admit it")
        for r in why:
            print(f"  - {r}")
        return 1
    cache = Path(args.case).parent / "cache"
    client = client_for(args.backend, cache)
    judge = client_for(args.judge_backend, cache) if args.judge_backend else None
    result = P.control(client, spec, Path(args.skill).read_text(encoding="utf-8"), reps=args.reps,
                       judge_client=judge)
    result["judge"] = judge.label if judge else f"{client.label} (NOT independent of the solver)"
    out = Path(args.case).with_suffix(".control.json")
    out.write_text(json.dumps(result, indent=1), encoding="utf-8")
    print(f"verdict: {result['verdict']}  rates: {result['rates']}  excluded: {result['excluded_incomplete']}")
    print(f"regex/judge agreement: {result['regex_judge_agreement']}  judge: {result['judge']}")
    return {"earned": 0, "unearned": 1, "skill_fails": 1}.get(result["verdict"], 2)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("clauses")
    a.add_argument("skill")
    a.add_argument("--name")
    a.add_argument("--backend", required=True)
    a.add_argument("--out", required=True)
    b = sub.add_parser("case")
    b.add_argument("--clauses", required=True)
    b.add_argument("--clause-id", required=True)
    b.add_argument("--skill", required=True)
    b.add_argument("--file-name", required=True)
    b.add_argument("--backend", required=True)
    b.add_argument("--independent-backend")
    b.add_argument("--out", required=True)
    c = sub.add_parser("control")
    c.add_argument("--case", required=True)
    c.add_argument("--skill", required=True)
    c.add_argument("--backend", required=True)
    c.add_argument("--judge-backend")
    c.add_argument("--reps", type=int, default=3)
    args = ap.parse_args(argv)
    try:
        return {"clauses": cmd_clauses, "case": cmd_case, "control": cmd_control}[args.cmd](args)
    except backends.BackendUnavailable as exc:
        print(f"SKIPPED: {exc}. Nothing was measured; this is not a pass.")
        return 2
    except backends.BackendError as exc:
        print(f"INCONCLUSIVE: the instrument failed ({exc}). Nothing was measured; this is not a pass.")
        return 2


if __name__ == "__main__":
    sys.exit(main())
