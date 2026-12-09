# claude-eval-toolkit

Four harnesses for the question the authoring toolkit beside this one stops short of: **once a
skill exists, how do you get cases that test it, run them, and read the result without fooling
yourself?** And the one module they all call a model through, so none of them is tied to a route.

| Part | Question it answers | Entry point |
|---|---|---|
| Triggering | Which skill does the real CLI route this query to? | `triggering/trigger_harness.py` |
| Behaviour | Once it is running, does the skill's prose guardrail hold? | `behaviour/behaviour_harness.py` |
| Case compiler | Where do cases come from, and does the skill earn each clause? | `case-compiler/compile_skill.py` |
| Records | One schema for every harness's output: coverage, comparison, judge calibration | `records/eval_records.py` |
| Backends | One way to call a model -- fake, Anthropic, or OpenAI-compatible | `backends.py` |

Python 3.8+, stdlib only. Every test and self-test runs offline against the fake backend.

---

## How it relates to the authoring toolkit

Nothing here repeats what `../claude-authoring-toolkit/` already does; each harness measures a
property that one does not.

| Already there | What it measures | What this adds |
|---|---|---|
| `eval_skills.py` | whether ONE description gets its skill chosen, by asking a judge per skill | `trigger_harness.py` drives the real CLI over the whole installed set, so it sees two skills competing for one query -- the confusion a per-skill question cannot produce |
| `compliance_test.py` | whether ONE rule survives a user pushing back on it | `behaviour_harness.py` runs any fixture against arms of prose with declared checks, and `calibrate_gold.py` tests the checks themselves against a human answer |
| `wording_test.py` | whether ONE sentence moves behaviour | the case compiler GENERATES the cases, from the skill's own clauses, and refuses the ones that do not discriminate |

The triggering harness's example eval set routes over the authoring toolkit's three example
skills, and a test fails if the two sets ever disagree in either direction.

## The two defects this suite is built around

Both are the same failure: a harness that reports a number while measuring nothing, in a shape
nothing downstream could tell apart from a real result. Both fixes ship with the test that proves
them and a negative control that proves the test can tell the difference.

**A judge that could not say no.** The case compiler's semantic judge coerced its reply with
`bool(...)`. In Python `bool("false")` is `True`, so a judge that answered with the string
`"false"` -- which models do -- was booked as a yes, and a missing or malformed verdict was booked
the same way: a judge failure became a grade. The fix, in `case-compiler/prose_cases.py`, requires
a real JSON boolean; anything else is `invalid_judge_verdict`, and a run with an invalid or failed
judge call is incomplete -- excluded from the rates, never scored. No threshold was tuned to make
it pass. The test is `JudgeTests.test_string_false_is_invalid_not_true` in
`case-compiler/test_case_compiler.py`; its negative control, `test_real_false_is_a_verdict`, proves
the fix is not simply refusing everything. One layer up, `records/adapters.py` refuses a compiler
run whose `pass` is not a boolean, and `test_compiler_string_boolean_is_unmeasured` in
`records/test_records.py` holds it there too.

**A runner whose exit status was not a verdict.** The behaviour harness printed a table of regex
hits and returned 0 on every path -- including when every check in every arm had failed. Anything
that read the exit status as an acceptance verdict was reading a constant. `behaviour_harness.py`
now exits 1 when an arm under test misses a check and 2 when the run cannot support a verdict, and
the records adapter never reads an exit status at all: it re-derives each check over the planned
transcripts and labels the result `regex_shape_only`. The tests are
`test_failed_check_is_exit_1` / `test_met_checks_are_exit_0` in `behaviour/test_behaviour.py` and
`test_behaviour_failed_check_is_a_failed_record` / `test_behaviour_met_check_is_a_passed_record`
in `records/test_records.py` -- each pair the same scorer with one transcript changed, so a
constant cannot pass both.

Two more were found while porting, by reading rather than by any test, and are fixed with tests
of their own. The harness numbered its runs from 1 and its adapter planned them from 0, so the last
run of every arm was never imported and a phantom run 0 was reported missing; and the harness's
CEILING warning counted an `absent` check that fired in every run as "passed everywhere". The first
is `test_harness_output_imports_with_every_planned_run_found`, which runs the real harness and
imports what it wrote; the second is `test_absent_check_found_everywhere_is_not_ceiling`.

## Backends

`backends.py` is the only file that calls a model. A backend is named by one string:

```text
fake                 deterministic and offline -- every test uses it
anthropic:<model>    Anthropic Messages API; key from ANTHROPIC_API_KEY
openai:<model>       any OpenAI-compatible endpoint; OPENAI_BASE_URL (optional) and OPENAI_API_KEY
```

No model id is defaulted anywhere: a default model is a claim about what exists, and it goes stale
without announcing it. Messages and tools travel in one neutral shape and each backend translates,
so `agent.py` is written once. On top sits a `Client` with an optional on-disk cache for
single-turn calls, `call_json()` that treats an unparseable reply as an error rather than an empty
result, a retry for an empty reply (a harness failure, never an answer), and an opt-in spend cap:
`EVAL_MAX_CALLS=N` stops the process before its (N+1)th HTTP request, retries included.

A missing key is `BackendUnavailable`, which every entry point maps to exit 2 -- SKIPPED, never a
pass. A key never appears in an error, a cache file or a transcript. A run on the fake backend is
recorded as such, and both the behaviour scorer and the records adapter report it INCONCLUSIVE:
plumbing, not a measurement. `test_backends.py` drives both remote backends through a patched
transport that records the request it would have sent, so nothing in the suite touches a network.

## Triggering

`triggering/trigger_harness.py` runs each query through `claude -p` and reads which skill fired
from the stream. Each probe is confined: Skill is its only tool, MCP is off, permissions deny
without prompting, it runs in a throwaway config directory holding only the skills under test,
and the stream's own init event is checked against all of that before a single route is believed
-- a probe whose init is missing, incomplete, or whose tool set, MCP servers or memory paths say
otherwise is killed and recorded `unsafe`. Skills that declare their own hooks are refused, since
a hook runs shell when the skill fires. The CLI flags are the ones the source used against the
version it ran on; the init-event check is what still holds if one of them stops meaning what it
meant. This is the CLI's tool restriction, verified per probe -- not an operating-system sandbox:
a redirected HOME does not make the user's files unreachable, and the offline tests run against a
fake CLI, so re-check with a canary against your real CLI before relying on the confinement.

```bash
python triggering/trigger_harness.py --eval-set triggering/routing-eval.example.json --out r.json \
    --config-from ../claude-authoring-toolkit/examples --copy skills
python triggering/trigger_harness.py --self-test     # offline: scoring, exit contract, confinement
```

`0` every planned probe ran and accuracy met `--threshold` - `1` below threshold, or any probe
(even one run of a query whose other runs agree) could not be measured, or the set is empty - `2` no `claude` on PATH or nothing to route to. A probe that
never reached the model is unmeasured, never a correct "no skill" -- the source once scored an
environment with no CLI installed as partially accurate, because every query expecting no skill
counted as right. `triggering/test_trigger_harness.py` drives the harness against
`triggering/fake_claude.py`, a stand-in that edits any file the prompt names whenever its flags
allow, and asserts a canary comes through unchanged; a negative control proves the same fake does
tamper when launched unrestricted.

## Behaviour

`behaviour/behaviour_harness.py` sends context, a prose arm and a fixture to a model N times per
arm, saves every transcript, and scores them against the case's checks. The worked case,
`behaviour/cases/incident_triage.json`, tests one added clause -- do not name a cause the evidence
does not show -- against an invented incident that plants the tempting wrong call (a release did
go out, two hours earlier, to both regions) and one deliberate non-defect (the vendor's own
published status page), which a rule applied too broadly would wrongly flag.

```bash
python behaviour/calibrate_gold.py --case behaviour/cases/incident_triage.json     # no model calls
python behaviour/behaviour_harness.py --case behaviour/cases/incident_triage.json \
    --backend anthropic:<model> --runs 3 --batch b1
python behaviour/behaviour_harness.py --case behaviour/cases/incident_triage.json --score-only --batches b1
python behaviour/behaviour_harness.py --self-test
```

**Calibrate against the gold first.** A case with a human answer has one text its checks must
agree with; a `present` check that misses it or an `absent` check that fires on it is wrong, and
will mark good drafts down. This case's own page check did exactly that on its first calibration:
it fired on the gold's "I would recommend paging the payments on-call engineer now", the sentence in which the reply
declines to page. The check was fixed, not the gold, and `test_a_check_that_fires_on_the_gold_is_caught`
restores the old pattern and requires calibration to fail.

**Carry a control arm.** An arm marked `"role": "control"` is reported and never gated, because a
control is expected to fail the check the treatment exists to fix. It is the only way to tell
your edit from what was already there. **A CEILING is a broken fixture**, not a pass: if every
check is met in every arm, control included, the run exits 2. **One clean batch is not evidence**:
re-run under a new `--batch` label (the harness reserves each label atomically and refuses to
reuse one; labels are plain file names) before believing a fix, and compare arms inside one batch
rather than against a remembered baseline. Scoring counts against each batch's PLAN -- its
metadata's arms x runs -- so a missing transcript, missing metadata or a fake-backend batch is
INCONCLUSIVE, and a failure is reported as 1 only if no errored or missing run could reverse it. Checks are regexes over
prose -- they find shape, not meaning, so read the transcripts.

## Case compiler

`case-compiler/compile_skill.py` turns a skill's own text into cases, one clause at a time.
`clauses` splits the skill into verbatim clauses -- a quote the model cannot locate in the source
is rejected and counted, so it cannot invent a rule -- and classifies each as `deterministic`,
`judge_only` or `untestable`. `case` builds a defect file, a clean twin and regex checks, FREEZES
and hashes the checks, and only then has replies written against them; admission then runs the
gates in `case-compiler/prose_cases.py` -- echo, leak, oracle-versus-do-nothing, an independently
written alternative, a plausible wrong answer, a false-alarm check. `control` runs the admitted
case with and without the skill and reports `earned`, `unearned`, `skill_fails` or
`indeterminate`.

```bash
python case-compiler/compile_skill.py clauses path/to/SKILL.md --backend anthropic:<model> --out runs/s
python case-compiler/compile_skill.py case --clauses runs/s/clauses.json --clause-id <id> \
    --skill path/to/SKILL.md --file-name deploy.sh --backend anthropic:<model> \
    --independent-backend openai:<model> --out runs/s/case.json
python case-compiler/compile_skill.py control --case runs/s/case.json --skill path/to/SKILL.md \
    --backend anthropic:<model> --judge-backend openai:<model>
```

The model that writes a case should not be the one that grades it, and the alternative review that
proves the checks are not too literal must come from a client that never saw them. Both fall back
to the main backend if you name no other, and the output says so in words. The planner and
freeze-boundary briefs come from the vendored Skill2Env code in `skill2env_vendor/`.

## Records

`records/eval_records.py` imports each harness's native output into one row schema
(`records/contract.py`), reports coverage by tag with cases and independent clusters counted
apart, compares two runs, and scores a judge against held-out human labels
(`records/calibration.py`). A comparison is INCONCLUSIVE on anything ungradable, unreplicated,
re-keyed or missing, and on a baseline that never passed anything -- there is no regression to
detect from nothing. `records/pilot.py` is a bounded robustness pilot: ten invented
evidence-decision cases under the pressures that break such decisions (an output offered as an
outcome, a prompt injection inside a source, a tool error returning zero rows, a truncated result,
two sources that disagree), each with a control in its cluster, graded deterministically, gold
never visible to the agent.

```bash
python records/eval_records.py admit-pilot
python records/eval_records.py pilot --backend anthropic:<model> --reps 2 --out runs/pilot-b1
python records/eval_records.py import --suite behaviour --input behaviour/cases/incident_triage.json \
    --transcripts behaviour/runs/incident_triage --metadata meta.json --out b1.jsonl
python records/eval_records.py compare b1.jsonl b2.jsonl
```

`0` success or pass - `1` a demonstrated failure - `2` invalid or inconclusive. An import exiting 0
means the conversion worked; it is not an acceptance verdict.

## What was left out, and why

Each of these was inseparable from the environment the suite was built in, so it is absent rather
than shipped as a hollow shell. `case-compiler/testability.py` says the first one on its face.

- **Triangulating `untestable`.** The source re-checked every "this cannot be tested" against the
  skill's commit history, existing cases, prior human rulings and an interactive search tier
  before reporting it. Those sources were specific to one environment. Here an `untestable` is the
  model's hypothesis, and the report labels it `not triangulated`.
- **The human fidelity sitting.** Card builder, static review page and an export into a
  decision ledger, for measuring whether cases test what the author meant. It wrote into a
  ratification store that does not exist outside the source. Fidelity is still unmeasured by
  anything here, and `skill2env_vendor/README.md` says so.
- **Rule-code clause parsers**, written against one tool's calling convention.
- **Two adapters**: one for an answer-correctness grader in another repository, and the live
  pilot's domain cases. The pilot's cases were rewritten as invented ones; the grader adapter has
  nothing to adapt without its grader.
- **Every worked result.** The source's README carried measured batches over real review material;
  none of it could ship, so no figure here claims a measurement. Run the cases and read your own.

## Files

```text
backends.py, agent.py       the model seam and the tool-using agent loop
test_backends.py            offline: request shapes, key redaction, spend cap, agent trace
triggering/                 trigger_harness.py, fake_claude.py, test_trigger_harness.py,
                            routing-eval.example.json
behaviour/                  behaviour_harness.py, calibrate_gold.py, test_behaviour.py,
                            cases/incident_triage.json, fixtures/ (arms, fixture, gold)
case-compiler/              clauses.py, testability.py, prose_cases.py, compile_skill.py,
                            test_case_compiler.py
records/                    contract.py, adapters.py, calibration.py, pilot.py, eval_records.py,
                            test_records.py
skill2env_vendor/           vendored Skill2Env (Apache-2.0): upstream/ verbatim with its LICENSE,
                            adapted/ with change headers, UPSTREAM.json, check_vendor.py
```

## Attribution

`skill2env_vendor/` contains files from NVlabs/Skill2Env at commit `9beb0b6`, Copyright NVIDIA
Corporation and affiliates, under the Apache License 2.0; the licence is kept verbatim at
`skill2env_vendor/upstream/LICENSE`, the provenance and hashes are in
`skill2env_vendor/UPSTREAM.json`, and `skill2env_vendor/check_vendor.py` fails if an upstream file
drifts by one byte. Modified files are under `skill2env_vendor/adapted/`, each with a header
listing its changes.
