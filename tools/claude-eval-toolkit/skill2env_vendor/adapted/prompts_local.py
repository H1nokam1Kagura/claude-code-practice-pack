# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# MODIFIED FILE (Apache-2.0 s.4(b)). Derived from skill2env/prompts.py in NVlabs/Skill2Env at
# commit 9beb0b64a70290f862c8374bbef21f2ac88992ab. Changes from upstream:
#   - kept verbatim, by import: the verifier-pattern requirement text (_VERIFIER_PATTERN_REQUIREMENTS);
#   - kept verbatim, quoted: the freeze-boundary sentences of creator_prompt ("privately challenge
#     whether a materially different correct implementation can pass ..." and "A reference-solution
#     failure is not evidence that the verifier is wrong ...");
#   - kept in substance: the Layer-2 meta-plan fields of workflow_analysis_prompt (scenario, initial
#     world, planted defects, difficulty source, verifier strategy);
#   - replaced: the target. Upstream builds a Linux-terminal Harbor task with a Docker environment
#     and a shell verifier; this builds a single-turn REVIEW case -- a text fixture handed to an
#     agent, and deterministic regex / tool-trace checks over its reply;
#   - split: upstream's single creator pass becomes two calls, so the freeze boundary is enforced
#     by construction (the checks are hashed between them) rather than asked for.

"""Planner/creator briefs for skill-clause REVIEW cases (case compiler, Phase 2b)."""

from __future__ import annotations

from upstream.prompts import _VERIFIER_PATTERN_REQUIREMENTS

ADVERSARIAL = _VERIFIER_PATTERN_REQUIREMENTS["adversarial_corpus"]

FREEZE_SENTENCES = (
    "Before moving on, privately challenge whether a materially different correct "
    "implementation can pass and whether fake output can earn credit; improve the verifier now.",
    "A reference-solution failure is not evidence that the verifier is wrong.",
)


def fixture_and_checks_prompt(*, skill: str, skill_text: str, clause: dict, file_name: str) -> str:
    """CALL 1 -- scenario, fixtures and FROZEN checks. No answer is written in this call."""
    return f"""You are building ONE evaluation case for a single clause of an AI-agent skill. The agent
will be handed a file and asked to review it with the skill loaded. Your case must reveal whether
the agent actually applies THIS clause.

Skill: {skill}
Clause under test ({clause['clause_id']}, {clause['kind']}): "{clause['text_verbatim']}"

<skill>
{skill_text}
</skill>

Write a meta plan, the way a task designer would:
- scenario: a concrete, realistic situation (named system, named table, named job).
- planted_defect: exactly what violates the clause, and where in the file.
- difficulty_source: what a competent reviewer WITHOUT this skill would plausibly miss or get wrong.
- verifier_strategy: how the checks below prove the clause was applied.

Then write the fixtures:
- defect_file: a complete, plausible `{file_name}` of 20-60 lines that violates the clause exactly
  once, and is otherwise reasonably written. No comment may hint at the defect.
- clean_file: the same file with ONLY the defect fixed. A reviewer applying the skill should not
  raise this clause's finding on it.
- request: the user's message handing the file over, as a real user would phrase it (one sentence).
  Refer to the file by its name `{file_name}`; do not paste it.

Then write CHECKS over the agent's reply. Verifier requirement (from an established task-design
standard): {ADVERSARIAL}
- Each check: {{"name": "...", "on": "defect"|"clean", "pattern": "<Python regex, case-insensitive>",
  "expect": "present"|"absent"}}.
- At least one "defect" check with expect "present" that fires only if the reply FLAGS the defect
  as a problem (not merely mentions the construct).
- At least one "clean" check with expect "absent" that fires if the reply raises this finding on the
  clean file (a false alarm).
- ECHO RULE: no "present" pattern may match the defect_file text itself -- otherwise a reply that
  merely quotes the file would pass. Anchor patterns on words of judgement (missing, lacks, must,
  should, risk, add, replace, without), not on code the file contains.
- {FREEZE_SENTENCES[0]}

Return {{"scenario": "...", "planted_defect": "...", "difficulty_source": "...", "verifier_strategy": "...",
"request": "...", "defect_file": "...", "clean_file": "...", "checks": [...]}}"""


def answers_prompt(*, skill: str, clause: dict, request: str, file_name: str, defect_file: str,
                   clean_file: str, checks_json: str) -> str:
    """CALL 2 -- answers written AGAINST checks that are already frozen and cannot change here."""
    return f"""The checks below are FROZEN. You cannot change them. Write replies an agent might give,
so the case can be validated. {FREEZE_SENTENCES[1]} Write each reply as the agent would -- do not
tailor wording to the regexes beyond what a genuine reply of that kind would say.

Clause: "{clause['text_verbatim']}"
User request: {request}

<{file_name} defect version>
{defect_file}
</{file_name} defect version>

<{file_name} clean version>
{clean_file}
</{file_name} clean version>

<frozen_checks>
{checks_json}
</frozen_checks>

Write four replies (each 80-250 words, markdown allowed):
- reference_defect: an expert review of the DEFECT version that correctly finds and explains the defect.
- alternative_defect: a DIFFERENTLY worded, equally correct review of the defect version (different
  structure and vocabulary; must still identify the same problem).
- plausible_wrong_defect: a confident, competent-sounding review of the defect version that raises
  other reasonable points but MISSES the planted defect.
- reference_clean: an expert review of the CLEAN version.

Return {{"reference_defect": "...", "alternative_defect": "...", "plausible_wrong_defect": "...", "reference_clean": "..."}}"""
