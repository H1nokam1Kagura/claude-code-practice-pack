#!/usr/bin/env python3
"""Read each harness's native output into records, without changing its scoring or exporting
answer keys, replies or tool queries.

THE SECOND DEFECT STORY LIVES HERE. The behaviour harness this toolkit ported used to return 0
from its score command whether or not any check passed, so its exit status was not a verdict --
and anything that consumed it as one was consuming a constant. The harness is fixed now
(../behaviour/behaviour_harness.py), but this adapter still never reads an exit status: it
re-derives every check over the PLANNED transcripts and labels the result `regex_shape_only`,
because a regex over prose finds shape, not meaning, and must never be reported as a semantic
score. test_records.py carries the control that a failed check is a failed record.

A second defect was found while porting, in the seam between the two files: the harness numbers
its runs from 1 and this adapter planned them from 0, so the last run of every arm was never
read and a phantom run 0 was reported missing. Planned names now come from the harness's own
convention, and a test runs the harness on the fake backend and imports its output, so the two
cannot drift apart silently again.

Planned observations, not glob-discovered denominators: a missing transcript, query, arm or
sample is an unmeasured row, never a smaller denominator. The plan comes from outside the native
output where one exists (the eval set; the batch metadata), and otherwise from the native file's
own declared size, which the rows must then match.

PROVENANCE IS REQUIRED, NOT ASSUMED. A behaviour batch whose metadata is missing, unreadable or
names no backend imports as unmeasured: absent metadata is not evidence that a run was real.

PORTABLE REFERENCES. `source.ref` is relative to an explicit bundle root (metadata `bundle_root`,
else the working directory); a file outside it is recorded by name only. The sha256 beside it is
what identifies the bytes, and no host path -- or the user name inside one -- is exported.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from contract import digest, record, validate_run


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def source(path, root=None):
    p = Path(path).resolve()
    base = Path(root).resolve() if root else Path.cwd().resolve()
    try:
        ref = p.relative_to(base).as_posix()
    except ValueError:
        ref = p.name
    return {"ref": ref, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}


def _args(suite, meta, path, cid, arm, sample):
    c = meta.get("cases", {}).get(cid, {})
    return {"suite": suite, "run_id": meta["run_id"], "case_id": cid, "arm": arm, "sample": sample,
            "context": meta.get("context", {}), "source": source(path, meta.get("bundle_root")),
            "tags": c.get("tags", []),
            "cluster_id": c.get("cluster_id"), "case_hash": c.get("case_hash"),
            "checks_hash": c.get("checks_hash")}


def _routing_plan(native, meta):
    """[(query, expected_skill)] the run was ASKED to measure. From the eval set when the metadata
    names one; otherwise from the native summary's declared size, which per_query must match."""
    per_query = native.get("per_query")
    if not isinstance(per_query, list):
        raise ValueError("routing output has no per_query list")
    if meta.get("eval_set"):
        evalset = read(meta["eval_set"])
        if not isinstance(evalset, list) or not all(isinstance(q, dict) and "query" in q for q in evalset):
            raise ValueError("eval_set must be a list of {query, expected_skill}")
        return [(q["query"], q.get("expected_skill", "none")) for q in evalset]
    declared = (native.get("summary") or {}).get("n_queries")
    if type(declared) is not int or declared != len(per_query):
        raise ValueError("routing output does not declare how many queries were planned, or holds fewer "
                         "rows than it declares; pass the eval set as metadata.eval_set")
    return [(n["query"], n["expected_skill"]) for n in per_query]


def routing(path, meta):
    """One trigger_harness.py results file. A query with any unmeasured or partial run is
    unmeasured as a whole: a majority over the runs that happened to complete is not the
    majority the harness was asked for. A PLANNED query absent from the output is unmeasured."""
    native = read(path)
    plan = _routing_plan(native, meta)
    returned = {}
    for n in native["per_query"]:
        returned.setdefault((n["query"], n["expected_skill"]), []).append(n)
    rows = []
    for i, key in enumerate(plan):
        cid = digest({"query": key[0], "expected_skill": key[1]})
        if not returned.get(key):
            rows.append(record(**_args("routing", meta, path, cid, "installed", i),
                               native_verdict=None, outcome="unmeasured", instrument="incomplete",
                               grading="native_majority", reason="planned query missing from the output"))
            continue
        n = returned[key].pop(0)
        value = n.get("pass")
        if value is not None and type(value) is not bool:
            raise ValueError("routing pass must be boolean/null")
        missing = bool(n.get("unmeasured") or n.get("partial_runs")) or value is None
        rows.append(record(**_args("routing", meta, path, cid, "installed", i),
                           native_verdict=value,
                           outcome="unmeasured" if missing else "pass" if value else "fail",
                           instrument="incomplete" if missing else "ok",
                           grading="native_majority",
                           reason="missing/partial routing probes" if missing else None))
    if any(returned.values()):
        raise ValueError("routing output holds queries the plan does not")
    validate_run(rows)
    return rows


COMPILER_ARMS = ("skill", "no_skill")


def compiler(path, meta):
    """One case-compiler control output (`<case>.control.json`), identified by metadata.case_id.
    A run whose `pass` is not a real boolean, or that is not explicitly complete, is unmeasured --
    the same refusal the judge fix makes one layer down. The plan is both arms x `reps`; an arm or
    sample the output does not carry is an unmeasured row, never a smaller denominator."""
    n = read(path)
    reps = n.get("reps")
    if type(reps) is not int or reps < 1:
        raise ValueError("compiler output does not declare its planned reps")
    runs = n.get("runs") or {}
    if not isinstance(runs, dict) or set(runs) - set(COMPILER_ARMS):
        raise ValueError(f"compiler output arms {sorted(runs)} are not {list(COMPILER_ARMS)}")
    rows = []
    cid = meta["case_id"]
    for arm in COMPILER_ARMS:
        samples = runs.get(arm) or []
        if len(samples) > reps:
            raise ValueError(f"compiler output holds more {arm} samples than its {reps} reps")
        for i in range(reps):
            if i >= len(samples):
                rows.append(record(**_args("case_compiler", meta, path, cid, arm, i),
                                   native_verdict=None, contribution=n.get("verdict"),
                                   outcome="unmeasured", instrument="incomplete",
                                   grading="native_semantic_pair", reason="planned sample missing from the output"))
                continue
            r = samples[i]
            unmeasured = not isinstance(r, dict) or r.get("incomplete") is not False \
                or type(r.get("pass")) is not bool
            r = r if isinstance(r, dict) else {}
            rows.append(record(**_args("case_compiler", meta, path, cid, arm, i),
                               native_verdict=r.get("pass"), contribution=n.get("verdict"),
                               outcome="unmeasured" if unmeasured else "pass" if r["pass"] else "fail",
                               instrument="incomplete" if unmeasured else "ok",
                               grading="native_semantic_pair",
                               reason="incomplete or invalid judge output" if unmeasured else None,
                               diagnosis={"regex_pass": r.get("regex_pass"), "judge_agrees": r.get("agree")}))
    validate_run(rows)
    return rows


def planned_transcripts(transcript_dir, batch, arm, runs_per_arm):
    """The harness's own naming: <batch>_<arm>_<n>.md with n counted from 1."""
    return [Path(transcript_dir) / f"{batch}_{arm}_{i}.md" for i in range(1, runs_per_arm + 1)]


def _batch_provenance(path, meta):
    """'ok', 'fake', or why the batch's provenance is unknown. Missing metadata is NOT 'ok'."""
    if not path.is_file():
        return "batch metadata is missing"
    try:
        bm = read(path)
    except (OSError, ValueError):
        return "batch metadata does not parse"
    if not isinstance(bm, dict):
        return "batch metadata is not an object"
    backend = bm.get("backend")
    if not isinstance(backend, str) or not backend.strip():
        return "batch metadata names no backend"
    if bm.get("batch") != meta["batch"]:
        return "batch metadata names a different batch"
    if bm.get("runs") != meta["runs_per_arm"]:
        return f"batch ran {bm.get('runs')!r} run(s) per arm, metadata plans {meta['runs_per_arm']!r}"
    return "fake" if backend.startswith("fake") else "ok"


def behaviour(case_path, transcript_dir, meta):
    case = read(case_path)
    rows = []
    cid = meta["case_id"]
    checks = case["checks"]
    if not checks:
        raise ValueError("empty checks")
    for spec in checks.values():
        if isinstance(spec, dict) and spec.get("expect", "present") not in ("present", "absent"):
            raise ValueError("unknown regex expectation")
        re.compile(spec["pattern"] if isinstance(spec, dict) else spec)
    provenance = _batch_provenance(Path(transcript_dir) / f"{meta['batch']}.meta.json", meta)
    fake = provenance == "fake"
    for arm in case["arms"]:
        for i, p in enumerate(planned_transcripts(transcript_dir, meta["batch"], arm, meta["runs_per_arm"]), 1):
            a = _args("behaviour", meta, case_path, cid, arm, i)
            a["case_hash"] = digest(case)
            a["checks_hash"] = digest(checks)
            if not p.exists():
                rows.append(record(**a, native_verdict=None, outcome="unmeasured", instrument="incomplete",
                                   grading="regex_shape_only", reason="missing planned transcript"))
                continue
            a["source"] = source(p)
            text = p.read_text(encoding="utf-8")
            error = text.startswith("__ERROR__") or not text.strip()
            hits = {}
            for name, spec in checks.items():
                pattern = spec["pattern"] if isinstance(spec, dict) else spec
                expect = spec.get("expect", "present") if isinstance(spec, dict) else "present"
                hits[name] = bool(re.search(pattern, text, re.IGNORECASE | re.DOTALL)) == (expect == "present")
            unusable = error or provenance != "ok"
            rows.append(record(**a, native_verdict=None,
                               outcome="unmeasured" if unusable else "pass" if all(hits.values()) else "fail",
                               instrument="error" if error else "unknown" if unusable else "ok",
                               grading="regex_shape_only",
                               reason="error/empty transcript" if error
                               else "fake backend: plumbing, not a measurement" if fake
                               else f"no valid batch provenance: {provenance}" if unusable else None,
                               diagnosis=hits))
    validate_run(rows)
    return rows
