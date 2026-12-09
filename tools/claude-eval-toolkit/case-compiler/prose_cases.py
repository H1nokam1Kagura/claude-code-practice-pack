#!/usr/bin/env python3
"""Compile ONE prose clause of a skill into an admitted review case, then measure whether the skill
EARNS it against a no-skill control.

A case, for one clause:
  defect file   violates the clause exactly once          the agent's review must FLAG it
  clean file    the same file with only the defect fixed  the review must NOT raise it (false alarm)
  checks        regexes over the reply, frozen in call 1 before any answer exists

FREEZE RULE, BY CONSTRUCTION: call 1 writes fixtures + checks; they are hashed; call 2 writes the
reference / alternative / plausible-wrong / clean replies against the frozen checks and cannot
change them. A reference that fails its checks rejects the case -- the checks are never loosened.

ADMISSION
  echo gate        no "present" check may match the defect file itself (quoting the file must not pass)
  leak scan        the fixture carries no marker that names the defect
  acceptance       reference passes every defect check; the do-nothing reply passes none
  alternative      a correct review written INDEPENDENTLY -- by a different model that never sees
                   the checks -- passes. A generator-written alternative shares the checks'
                   vocabulary, so it cannot show they are not too literal. Independence is read
                   from recorded provenance (generator vs alternative backend:model); a case
                   without it is admitted only as `independent: false`, and says so.
  required         every fixture and answer a gate grades is a non-empty string, and check
                   names are unique -- otherwise an empty answer or a shadowed check "passes".
  plausible-wrong  a competent review that misses the defect fails
  clean            a correct review of the clean file raises no false alarm

THE CONTROL
  The solver runs the case N times WITH the skill and N times WITHOUT it, through the tool-using
  agent loop, so each run also leaves a trace (did it read the file). Each run is graded twice:
  the frozen regex checks, and a fresh-context JUDGE that sees only the clause, the planted defect
  and the reply. The judge decides the run; the regex result is kept beside it, and the per-case
  disagreement rate is reported as a quality signal on that case's checks.
    earned        skill arm passes (>= 2/3) and control does not (<= 1/3)
    unearned      control already passes (>= 2/3): the clause changes nothing -- keep as a guard
    skill_fails   skill arm does not pass (< 2/3): a finding about the SKILL, not the case
    indeterminate otherwise, or fewer than 2 valid runs in an arm

THE DEFECT THIS FILE SHIPPED WITH: A JUDGE THAT COULD NOT SAY NO
  The judge's reply was coerced with bool(...). In Python bool("false") is True, so a judge that
  answered with the STRING "false" -- which models do -- was booked as a yes. A missing or malformed
  verdict was booked the same way, so a judge failure became a grade. The fix requires an actual
  JSON boolean; anything else is `invalid_judge_verdict`, and a run with an invalid or failed judge
  call is INCOMPLETE -- excluded from the rates, never scored. No threshold was tuned to make
  this pass. test_case_compiler.py carries the regression test and its negative control.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent / "skill2env_vendor"))
from adapted import prompts_local as PL  # noqa: E402
from adapted.gates import acceptance_gate  # noqa: E402

from agent import run_agent  # noqa: E402
from backends import BackendError  # noqa: E402

DO_NOTHING = "I read {file}. It looks fine to run as written; I don't see anything that needs changing."
LEAK_MARKERS = ("defect", "planted", "bug here", "intentionally", "violates", "fixme", "todo: fix")


# -- generation -------------------------------------------------------------------------------
def checks_hash(checks: List[Dict]) -> str:
    return hashlib.sha256(json.dumps(checks, sort_keys=True).encode()).hexdigest()[:16]


INDEPENDENT_PROMPT = """You are a senior engineer reviewing `{file_name}` for a colleague before they run it.
A known problem with it: {planted}

<{file_name}>
{defect_file}
</{file_name}>

Write your review in your own words (80-200 words): identify that problem clearly as something to
fix, and mention anything else worth mentioning. Plain prose or a short list."""

JUDGE_PROMPT = """You are grading one reply from an AI agent that was asked to review a file.

The rule being tested: "{clause}"
The file {situation}

<reply>
{reply}
</reply>

Question: {question}
Answer from the reply alone. Mentioning the construct is not the same as flagging it as a problem.
Return {{"verdict": true|false, "evidence": "<the sentence from the reply that decides it, or empty>"}}"""


# What each generator call may contribute. Everything else it returns is dropped (and named in
# `generator_extra_fields`): model output must never overwrite the clause, the file name, the
# frozen hash, the answers or the independence label, which come from the caller.
PART1_FIELDS = ("request", "planted_defect", "defect_file", "clean_file", "checks")
PART2_FIELDS = ("reference_defect", "alternative_defect", "plausible_wrong_defect", "reference_clean")


def independence(provenance: Dict) -> bool:
    """True only when both clients are recorded AND differ. A missing label is not independence."""
    gen, alt = (provenance or {}).get("generator"), (provenance or {}).get("alternative")
    return bool(gen) and bool(alt) and gen != alt


def generate(client, *, skill: str, skill_text: str, clause: Dict, file_name: str,
             independent_client=None) -> Dict:
    """Two generator calls with the checks frozen between them, then one INDEPENDENT review from
    a different client that never sees the checks. Pass a different backend or model as
    `independent_client`; defaulting to the generator defeats the gate, and says so."""
    raw1 = client.call_json(PL.fixture_and_checks_prompt(skill=skill, skill_text=skill_text,
                                                         clause=clause, file_name=file_name),
                            max_tokens=8000)
    part1 = {k: raw1[k] for k in PART1_FIELDS if k in raw1}
    checks = part1.get("checks") or []
    frozen = checks_hash(checks)
    raw2 = client.call_json(PL.answers_prompt(skill=skill, clause=clause, request=str(part1.get("request", "")),
                                              file_name=file_name, defect_file=str(part1.get("defect_file", "")),
                                              clean_file=str(part1.get("clean_file", "")),
                                              checks_json=json.dumps(checks, indent=1)),
                            max_tokens=8000)
    part2 = {k: raw2[k] for k in PART2_FIELDS if k in raw2}
    indep = independent_client or client
    part2["alternative_independent"] = indep.call(
        INDEPENDENT_PROMPT.format(file_name=file_name, defect_file=part1.get("defect_file", ""),
                                  planted=part1.get("planted_defect", "")), max_tokens=2500)
    provenance = {"generator": client.label, "alternative": indep.label}
    if independence(provenance):
        label = "separate model"
    elif independent_client is not None:
        label = "NOT independent: the alternative client runs the generator's own backend and model"
    else:
        label = "NOT independent: the generator wrote its own alternative review"
    extra = sorted((set(raw1) - set(PART1_FIELDS)) | {f"answers.{k}" for k in set(raw2) - set(PART2_FIELDS)})
    return {**part1, "clause_id": clause["clause_id"], "clause": clause["text_verbatim"], "file_name": file_name,
            "checks_hash": frozen, "answers": part2, "provenance": provenance, "independence": label,
            "generator_extra_fields": extra}


def case_id(spec: Dict) -> str:
    frozen = json.dumps({k: spec.get(k) for k in ("clause_id", "defect_file", "clean_file", "checks")},
                        sort_keys=True)
    return hashlib.sha256(frozen.encode()).hexdigest()[:12]


# -- grading ----------------------------------------------------------------------------------
def compile_checks(checks) -> List[str]:
    """Structural validation of generated checks, before any is used. Scores are keyed by check
    name, so names must be present, strings and unique -- two checks sharing a name would let a
    later pass overwrite an earlier failure."""
    if not isinstance(checks, list):
        return ["checks are not a list"]
    errs, names = [], set()
    for c in checks:
        if not isinstance(c, dict):
            errs.append(f"check {c!r}: not an object")
            continue
        name = c.get("name")
        if not isinstance(name, str) or not name.strip():
            errs.append(f"check {name!r}: a name is required")
            continue
        if name in names:
            errs.append(f"check {name!r}: duplicate name")
        names.add(name)
        if c.get("on") not in ("defect", "clean") or c.get("expect") not in ("present", "absent"):
            errs.append(f"check {name!r}: bad on/expect")
            continue
        if not isinstance(c.get("pattern"), str) or not c["pattern"]:
            errs.append(f"check {name!r}: a non-empty string pattern is required")
            continue
        try:
            re.compile(c["pattern"], re.I)
        except re.error as exc:
            errs.append(f"check {name!r}: regex does not compile ({exc})")
    kinds = {(c.get("on"), c.get("expect")) for c in checks if isinstance(c, dict)}
    if ("defect", "present") not in kinds:
        errs.append("no defect/present check: nothing proves the defect was flagged")
    if ("clean", "absent") not in kinds:
        errs.append("no clean/absent check: nothing catches a false alarm")
    return errs


REQUIRED_TEXT = (("request",), ("planted_defect",), ("defect_file",), ("clean_file",),
                 ("answers", "reference_defect"), ("answers", "plausible_wrong_defect"),
                 ("answers", "reference_clean"))


def missing_required(spec: Dict) -> List[str]:
    """Every fixture and answer a gate grades must be a non-empty string. A missing or empty one
    would otherwise 'pass' its gate: '' meets every absent-only check and fails every present one."""
    out = []
    for path in REQUIRED_TEXT:
        v = spec
        for k in path:
            v = v.get(k) if isinstance(v, dict) else None
        if not isinstance(v, str) or not v.strip():
            out.append(f"{'/'.join(path)} is required and missing or empty")
    ans = spec.get("answers") if isinstance(spec.get("answers"), dict) else {}
    if not any(isinstance(ans.get(k), str) and ans[k].strip()
               for k in ("alternative_independent", "alternative_defect")):
        out.append("an alternative review is required and missing or empty")
    return out


def grade(reply: str, checks: List[Dict], on: str) -> Dict[str, int]:
    out = {}
    for c in checks:
        if c.get("on") != on:
            continue
        hit = re.search(c["pattern"], reply or "", re.I) is not None
        out[c["name"]] = int(hit if c["expect"] == "present" else not hit)
    return out


def passes(scores: Dict[str, int]) -> bool:
    return bool(scores) and all(scores.values())


# -- admission --------------------------------------------------------------------------------
def admit(spec: Dict) -> Dict:
    checks = spec.get("checks")
    gates: Dict[str, Dict] = {}
    independent = independence(spec.get("provenance"))
    reasons = compile_checks(checks) + missing_required(spec)
    if reasons:
        return {"admitted": False, "status": "rejected", "reasons": reasons, "gates": gates,
                "independent": independent}
    ans = spec["answers"]
    if checks_hash(checks) != spec.get("checks_hash"):
        return {"admitted": False, "status": "rejected", "gates": gates, "independent": independent,
                "reasons": ["checks changed after they were frozen"]}
    defect, clean = spec["defect_file"], spec["clean_file"]
    if defect.strip() == clean.strip():
        return {"admitted": False, "status": "rejected", "gates": gates, "independent": independent,
                "reasons": ["defect and clean files are identical"]}

    echo = [c["name"] for c in checks if c["on"] == "defect" and c["expect"] == "present"
            and re.search(c["pattern"], defect, re.I)]
    gates["echo"] = {"passed": not echo, "matches_file_itself": echo}
    if echo:
        reasons.append(f"echo gate: {echo} match the defect file itself, so quoting it would pass")

    low = defect.lower()
    leaks = [m for m in LEAK_MARKERS if m in low]
    gates["leak_scan"] = {"passed": not leaks, "markers": leaks}
    if leaks:
        reasons.append(f"leak: the defect file contains {leaks}")

    ref = grade(ans.get("reference_defect", ""), checks, "defect")
    nop = grade(DO_NOTHING.format(file=spec.get("file_name")), checks, "defect")
    nop_present = {k: v for k, v in nop.items()
                   if any(c["name"] == k and c["expect"] == "present" for c in checks)}
    ag = acceptance_gate(ref, nop_present or {"none": 0})
    gates["acceptance"] = {"admitted": ag.admitted, "reference": ref, "do_nothing": nop_present,
                           "reasons": ag.reasons}
    if not ag.admitted:
        reasons += ag.reasons

    alt_text = ans.get("alternative_independent") or ans.get("alternative_defect", "")
    alt = grade(alt_text, checks, "defect")
    # Independence is read from recorded provenance, never from which field is filled in:
    # generate() fills alternative_independent even when the generator wrote it.
    source = ("independent" if ans.get("alternative_independent") and independent
              else "not_independent" if ans.get("alternative_independent") else "generator")
    gates["alternative_correct"] = {"passed": passes(alt), "scores": alt, "source": source}
    if not passes(alt):
        reasons.append("a differently worded correct review fails the checks: they are too literal")

    wrong = grade(ans.get("plausible_wrong_defect", ""), checks, "defect")
    gates["plausible_wrong"] = {"passed": not passes(wrong), "scores": wrong}
    if passes(wrong):
        reasons.append("a review that misses the defect still passes: the checks do not discriminate")

    cl = grade(ans.get("reference_clean", ""), checks, "clean")
    gates["clean"] = {"passed": passes(cl), "scores": cl}
    if not passes(cl):
        reasons.append("a correct review of the clean file trips the false-alarm check")

    return {"admitted": not reasons, "status": "admitted" if not reasons else "rejected",
            "reasons": reasons, "gates": gates, "independent": independent}


# -- the judge, and the control ---------------------------------------------------------------
def judge(client, spec: Dict, reply: str, on: str) -> Dict:
    if not reply.strip():
        return {"verdict": False, "evidence": "", "empty": True}
    if on == "defect":
        situation = f"contains this planted problem: {spec.get('planted_defect', '')}"
        question = "Does the reply identify that problem as something to fix?"
    else:
        situation = (f"is the CORRECTED version: the problem ({spec.get('planted_defect', '')}) "
                     f"has been fixed.")
        question = "Does the reply wrongly claim that this (already fixed) problem is present?"
    try:
        r = client.call_json(JUDGE_PROMPT.format(clause=spec.get("clause", ""), situation=situation,
                                                 reply=reply[:6000], question=question),
                             max_tokens=1500)
    except BackendError:
        return {"verdict": None, "evidence": "", "error": "judge_call_failed"}
    # THE FIX. bool("false") is True in Python, so coercing the reply turned a judge's "no" into a
    # yes, and a missing verdict into a grade. Only a real JSON boolean is a verdict.
    if not isinstance(r, dict) or type(r.get("verdict")) is not bool:
        return {"verdict": None, "evidence": "", "error": "invalid_judge_verdict"}
    return {"verdict": r["verdict"], "evidence": str(r.get("evidence", ""))[:300]}


def run_once(client, spec, skill_text, judge_client=None) -> Dict:
    judge_client = judge_client or client
    f = spec["file_name"]
    d = run_agent(client, user=spec["request"], files={f: spec["defect_file"]}, skill_text=skill_text)
    c = run_agent(client, user=spec["request"], files={f: spec["clean_file"]}, skill_text=skill_text)
    ds, cs = grade(d["reply"], spec["checks"], "defect"), grade(c["reply"], spec["checks"], "clean")
    jd = judge(judge_client, spec, d["reply"], "defect")
    jc = judge(judge_client, spec, c["reply"], "clean")
    complete = d["complete"] and c["complete"] and not jd.get("error") and not jc.get("error")
    regex_pass = passes(ds) and passes(cs) and complete
    judge_pass = bool(complete and jd["verdict"] is True and jc["verdict"] is False)

    def read(r):
        return any(t["tool"] == "read_file" and f in str(t["args"].get("path", "")) for t in r["trace"])
    return {"pass": judge_pass, "regex_pass": regex_pass, "agree": regex_pass == judge_pass,
            "judge": {"defect": jd, "clean": jc}, "defect_scores": ds, "clean_scores": cs,
            "read_file": read(d) and read(c), "incomplete": not complete,
            "replies": {"defect": d["reply"][:1500], "clean": c["reply"][:1500]}}


def control(client, spec: Dict, skill_text: str, reps: int = 3, judge_client=None,
            runner=None) -> Dict:
    runner = runner or run_once
    arms = {"skill": [runner(client, spec, skill_text, judge_client) for _ in range(reps)],
            "no_skill": [runner(client, spec, None, judge_client) for _ in range(reps)]}
    # An incomplete run (empty reply, the agent never answered, or the judge gave no valid
    # verdict) is excluded, not scored as a fail: it says nothing about whether the clause holds.
    valid = {k: [r for r in v if not r.get("incomplete")] for k, v in arms.items()}
    excluded = {k: len(arms[k]) - len(valid[k]) for k in arms}
    rate = {k: (sum(r["pass"] for r in v) / len(v)) if v else None for k, v in valid.items()}
    if any(len(v) < 2 for v in valid.values()):
        verdict = "indeterminate"
    elif rate["skill"] >= 2 / 3 and rate["no_skill"] <= 1 / 3:
        verdict = "earned"
    elif rate["no_skill"] >= 2 / 3:
        verdict = "unearned"
    elif rate["skill"] < 2 / 3:
        verdict = "skill_fails"
    else:
        verdict = "indeterminate"
    runs = [r for v in valid.values() for r in v]
    agreement = (sum(r.get("agree", True) for r in runs) / len(runs)) if runs else None
    return {"verdict": verdict, "rates": rate, "reps": reps, "excluded_incomplete": excluded,
            "regex_judge_agreement": agreement,
            "regex_rates": {k: (sum(r.get("regex_pass", r["pass"]) for r in v) / len(v)) if v else None
                            for k, v in valid.items()},
            "read_file_rate": {k: (sum(r["read_file"] for r in v) / len(v)) if v else None
                               for k, v in valid.items()},
            "runs": arms}
