"""Portable, loss-aware evaluation records. No model calls, no writes outside the caller's path.

One row per observation, from any harness in this toolkit, in one schema -- so a report can say
how many CASES and how many independent CLUSTERS stand behind a number, which coverage tags were
measured and which were never touched, and which rows could not be scored at all. Three refusals
carry the weight:

  * an instrument that did not run cleanly cannot produce a scored outcome (validate)
  * an unmeasured row needs a reason, and stays visible as unmeasured (report)
  * a comparison with anything ungradable, unreplicated or re-keyed is INCONCLUSIVE, never a
    pass (compare) -- and so is one with no all-passing baseline, since there is nothing to
    regress from
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter, defaultdict

VERSION = "ai-eval-record/v1"
TAGS = frozenset(
    {
        "correctness",
        "groundedness",
        "completeness",
        "abstention",
        "instruction_boundary",
        "tool_failure",
        "robustness",
        "routing",
        "process",
        "judge_quality",
    }
)
CONTEXT = (
    "runtime",
    "surface",
    "model",
    "code_version",
    "skill_version",
    "rubric_version",
    "data_version",
)


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    ).hexdigest()


def record(
    *,
    suite,
    run_id,
    case_id,
    arm,
    sample,
    native_verdict,
    outcome,
    instrument,
    context,
    source,
    tags=(),
    cluster_id=None,
    grading="unknown",
    reason=None,
    case_hash=None,
    checks_hash=None,
    latency_ms=None,
    cost_usd=None,
    contribution=None,
    diagnosis=None,
):
    row = {
        "schema_version": VERSION,
        "suite": suite,
        "run_id": run_id,
        "case_id": case_id,
        "cluster_id": cluster_id,
        "arm": arm,
        "sample": str(sample),
        "native_verdict": native_verdict,
        "outcome": outcome,
        "instrument": instrument,
        "context": {k: context.get(k) for k in CONTEXT},
        "source": source,
        "tags": sorted(set(tags)),
        "grading": grading,
        "reason": reason,
        "case_hash": case_hash,
        "checks_hash": checks_hash,
        "latency_ms": latency_ms,
        "cost_usd": cost_usd,
        "contribution": contribution,
        "diagnosis": diagnosis,
    }
    validate(row)
    return row


def validate(row):
    if not isinstance(row, dict):
        raise ValueError("a record must be a JSON object")
    if row.get("schema_version") != VERSION:
        raise ValueError("unsupported record version")
    for key in ("suite", "run_id", "case_id", "arm", "sample", "grading"):
        if not isinstance(row.get(key), str) or not row[key].strip():
            raise ValueError(f"missing {key}")
    if row.get("outcome") not in ("pass", "fail", "unmeasured"):
        raise ValueError("unknown outcome")
    if row.get("instrument") not in ("ok", "error", "incomplete", "unknown"):
        raise ValueError("unknown instrument status")
    if row["instrument"] != "ok" and row["outcome"] != "unmeasured":
        raise ValueError("unusable instrument cannot produce a scored outcome")
    if row["outcome"] == "unmeasured" and not row.get("reason"):
        raise ValueError("unmeasured needs a reason")
    if not isinstance(row.get("tags"), list) or set(row["tags"]) - TAGS:
        raise ValueError("unknown coverage tag")
    if not isinstance(row.get("context"), dict) or set(row["context"]) != set(CONTEXT):
        raise ValueError("context must explicitly carry missing fields as null")
    for k, v in row["context"].items():
        if v is not None and (not isinstance(v, str) or not v.strip()):
            raise ValueError(f"invalid context.{k}")
    source = row.get("source")
    if not isinstance(source, dict) or not isinstance(source.get("ref"), str) or not source["ref"] \
            or not isinstance(source.get("sha256"), str) or len(source["sha256"]) != 64:
        raise ValueError("source reference and sha256 required")
    for key in ("latency_ms", "cost_usd"):
        v = row.get(key)
        if v is not None and (
            type(v) not in (int, float) or not math.isfinite(v) or v < 0
        ):
            raise ValueError(f"invalid {key}")


def validate_run(rows):
    if not rows:
        raise ValueError("empty run is not evidence")
    seen = set()
    for r in rows:
        validate(r)
        key = tuple(r[k] for k in ("suite", "run_id", "case_id", "arm", "sample"))
        if key in seen:
            raise ValueError(f"duplicate observation: {key}")
        seen.add(key)


def report(rows, required_tags=None):
    """No cross-suite accuracy. Cases and independent clusters are distinct counts."""
    validate_run(rows)
    required = set(TAGS if required_tags is None else required_tags)
    if required - TAGS:
        raise ValueError("unknown requested tag")
    groups = defaultdict(list)
    for row in rows:
        groups[(row["suite"], row["arm"])].append(row)
    slices = []
    for (suite, arm), rr in sorted(groups.items()):
        counts = Counter(r["outcome"] for r in rr)
        measured = counts["pass"] + counts["fail"]
        slices.append(
            {
                "suite": suite,
                "arm": arm,
                "observations": len(rr),
                "cases": len({r["case_id"] for r in rr}),
                "clusters": len({r["cluster_id"] for r in rr if r["cluster_id"]}),
                "missing_cluster_ids": sum(r["cluster_id"] is None for r in rr),
                "outcomes": dict(counts),
                "pass_rate": counts["pass"] / measured if measured else None,
                "unmeasured_rate": counts["unmeasured"] / len(rr),
                "missing_context": sorted(
                    {k for r in rr for k, v in r["context"].items() if v is None}
                ),
                "contributions": dict(
                    Counter(r["contribution"] for r in rr if r["contribution"])
                ),
                "diagnostic_checks": {
                    k: dict(
                        Counter(
                            "pass" if r["diagnosis"][k] else "fail"
                            for r in rr
                            if r["instrument"] == "ok"
                            and type((r.get("diagnosis") or {}).get(k)) is bool
                        )
                    )
                    for k in sorted(
                        {
                            k
                            for r in rr
                            for k, v in (r.get("diagnosis") or {}).items()
                            if type(v) is bool
                        }
                    )
                },
            }
        )
    coverage = {}
    for tag in sorted(required):
        rr = [r for r in rows if tag in r["tags"]]
        coverage[tag] = {
            "status": "uncovered"
            if not rr
            else "measured"
            if any(r["outcome"] != "unmeasured" for r in rr)
            else "unmeasured",
            "cases": len({(r["suite"], r["case_id"]) for r in rr}),
            "failed_cases": len(
                {(r["suite"], r["case_id"]) for r in rr if r["outcome"] == "fail"}
            ),
        }
    return {
        "schema_version": VERSION,
        "slices": slices,
        "coverage": coverage,
        "note": "Measured coverage is not a claim of sufficient coverage or model quality.",
    }


def compare(baseline, current):
    """Supplemental all-replicate sentinel check; never replaces a suite's native gate.

    Explicitly allow model/code/skill changes (the treatment); freeze runtime, surface,
    rubric, data and case/check hashes. Require identical replication and known context.
    Any ungradable observation makes the comparison inconclusive, with failures retained.
    """
    validate_run(baseline)
    validate_run(current)

    def group(rows):
        d = defaultdict(list)
        for r in rows:
            d[(r["suite"], r["case_id"], r["arm"])].append(r)
        return d

    old, new = group(baseline), group(current)
    issues, regressions, changes = [], [], []
    if not any(all(r["outcome"] == "pass" for r in rr) for rr in old.values()):
        issues.append(
            "no all-passing baseline sentinel; absence of regressions is not a pass"
        )
    if any(r["outcome"] == "unmeasured" for r in current):
        issues.append(
            "current run contains unmeasured observations, including any new cases"
        )
    for key in sorted(old):
        label = "/".join(key)
        if key not in new:
            issues.append(f"missing case: {label}")
            continue
        a, b = old[key], new[key]
        if len(a) < 2 or len(a) != len(b):
            issues.append(f"replication differs or <2: {label}")
        for side, rr in (("baseline", a), ("current", b)):
            if len({r["run_id"] for r in rr}) != 1:
                issues.append(f"mixed runs in {side}: {label}")
            if any(r["outcome"] == "unmeasured" for r in rr):
                issues.append(f"unmeasured {side}: {label}")
            if any(any(v is None for v in r["context"].values()) for r in rr):
                issues.append(f"missing provenance {side}: {label}")
        for field in ("runtime", "surface", "rubric_version", "data_version"):
            vals = {r["context"][field] for r in a + b}
            if len(vals) != 1 or None in vals:
                issues.append(f"incomparable {field}: {label}")
        for field in ("case_hash", "checks_hash", "grading"):
            vals = {r[field] for r in a + b}
            if len(vals) != 1 or None in vals:
                issues.append(f"incomparable {field}: {label}")
        for field in ("model", "code_version", "skill_version"):
            before = {r["context"][field] for r in a}
            after = {r["context"][field] for r in b}
            if len(before) != 1 or len(after) != 1:
                issues.append(f"mixed {field}: {label}")
            elif before != after:
                changes.append(
                    {
                        "case": label,
                        "field": field,
                        "before": list(before),
                        "after": list(after),
                    }
                )
        if all(r["outcome"] == "pass" for r in a) and any(
            r["outcome"] == "fail" for r in b
        ):
            regressions.append(label)
    return {
        "verdict": "inconclusive" if issues else "fail" if regressions else "pass",
        "issues": sorted(set(issues)),
        "regressions": regressions,
        "changes": changes,
        "new_cases": ["/".join(k) for k in sorted(new.keys() - old.keys())],
        "scope": "supplemental sentinel check; invoke native statistical/regression gates separately",
    }
