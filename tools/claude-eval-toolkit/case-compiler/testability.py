#!/usr/bin/env python3
"""S2 -- classify each clause: could a case ever check it?

  deterministic  a regex, number, file/state or structural check on the agent's output grades it
  judge_only     observable in the output, but only a judgement (human or model) can grade it
  untestable     no input provokes it, or nothing in the output would show it

`untestable` is a HYPOTHESIS, and this port reports it as one. The source re-checked every
`untestable` against further sources (git history, existing eval cases, prior human rulings, and
an interactive search tier) before reporting it, on the rule that "this cannot be done" is never
relayed unverified. That step searched systems that exist only in the source environment and was
left out; nothing replaces it here, so an `untestable` in the report is the model's claim and is
labelled `not triangulated`.

Anything the model skips or mislabels gets one retry in a batch of its own. Still missing after
that is booked `unclassified` and fails the run -- never silently dropped.
"""
from __future__ import annotations

import json
from typing import Dict, List

TESTABILITY = {"deterministic", "judge_only", "untestable"}
BATCH = 15

PROMPT = """You are deciding, for each clause of an AI-agent skill, whether an evaluation case could
ever check that the agent obeyed it. Imagine building a test: an input (a document, a log, a
script, a request) and a check on the agent's output.

For each clause give:
- testability:
    deterministic = a program could grade it from the output (a required section, a number, a
                    refusal, a flagged item, a format, a threshold applied)
    judge_only    = visible in the output, but grading needs judgement (quality, tone, whether a
                    critique is apt)
    untestable    = no input could provoke it, or nothing in the output would reveal whether it
                    was followed (e.g. purely internal reasoning with no trace)
- provocation: the input that would make the clause matter (one sentence). Empty if untestable.
- observable: what in the output shows compliance or violation (one sentence). Empty if untestable.
- reason: one sentence.
- directive: true if the clause tells the agent to do or not do something; false if it is
  background (a fact, definition, rationale or pointer that instructs nothing by itself).

Be strict about "deterministic": only when a program, not a reader, could decide it.

Skill: {skill}

<clauses>
{clauses}
</clauses>

Return {{"results": [{{"clause_id": "...", "testability": "...", "provocation": "...", "observable": "...", "reason": "...", "directive": true}}]}}"""


def classify(client, clauses, stats: Dict) -> None:
    todo = [c for c in clauses if c.testability is None]
    for attempt in (1, 2):
        missed = []
        size = BATCH if attempt == 1 else 1
        for i in range(0, len(todo), size):
            missed += _classify_batch(client, todo[i:i + size])
        todo = missed
        if not todo:
            break
    for c in todo:
        stats["unclassified"] = stats.get("unclassified", 0) + 1
        c.testability = c.testability_initial = "unclassified"
        c.testability_reason = "model returned no valid classification after retry"
    for c in clauses:
        if c.testability == "untestable":
            c.extra["triangulation"] = "not triangulated: this is the model's hypothesis, unverified"


def _classify_batch(client, batch: List) -> List:
    payload = json.dumps([{"clause_id": c.clause_id, "kind": c.kind, "section": c.section,
                           "text": c.text_verbatim} for c in batch], ensure_ascii=False, indent=1)
    reply = client.call_json(PROMPT.format(skill=batch[0].skill, clauses=payload), max_tokens=6000)
    by_id = {r.get("clause_id"): r for r in reply.get("results", []) if isinstance(r, dict)}
    missed = []
    for c in batch:
        r = by_id.get(c.clause_id)
        if not r or r.get("testability") not in TESTABILITY:
            missed.append(c)
            continue
        c.testability = c.testability_initial = r["testability"]
        c.provocation = str(r.get("provocation", ""))
        c.observable = str(r.get("observable", ""))
        c.testability_reason = str(r.get("reason", ""))
        if isinstance(r.get("directive"), bool):
            c.directive = r["directive"]
    return missed


def problems(clauses) -> List[str]:
    """Anything that must stop a run from reporting clean."""
    out = [f"{c.clause_id}: unclassified" for c in clauses if c.testability == "unclassified"]
    if not clauses:
        out.append("no clauses extracted -- an empty skill report is not a clean one")
    return out
