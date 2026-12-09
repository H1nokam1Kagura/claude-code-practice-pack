---
name: deep-dive
description: >
  Discipline for a question whose answer might get parked as "needs a human" before the cheap,
  reachable checks that would settle it have run. Trigger on '/deep-dive <topic>', 'do a deep
  dive on X', 'give me a considered recommendation on X'; not on a bare 'analyze', 'recommend' or
  'what do you think' (ordinary conversation, or a more specific skill). ALSO SELF-INVOKE (gate
  mode) every time you are about to put a decision to the user, by a question tool or in prose
  ('your call', 'decision pending', 'should I...'): decide what analysis settles, and ask only
  about a design change to what the system is, a change of trajectory versus the agreed plan,
  spend whose stated worst case exceeds the approved total, irreversible or external acts beyond
  what was authorised, or a human-reserved artefact -- each with a 'human-shaped:' reason line.
  Where installed, the companion deep-dive gate hook lints outgoing questions and final messages
  for this. Do NOT use for a single-fact lookup or a subject a more specific skill owns.
metadata:
  # SET THESE BEFORE YOU ADOPT THE SKILL. They ship unassigned on purpose: a shipped skill naming a
  # stranger as its owner manufactures an accountability nobody agreed to.
  owner: unassigned -- set this before you adopt it
  backup_owner: ""
  # CATALOGUE GOVERNANCE ONLY: the owner accepting that this belongs in the catalogue. It is not a
  # security review, not a sign-off on anything the skill reads, and it confers no authority.
  approved_by: unassigned -- set this before you adopt it
  approval_date: "2026-12-09"
  review_date: "2027-03-09"
  sunset_date: ""
  # 1 reads and recommends; 2 authors a step that changes something, or a document a later reader
  # acts on; 3 changes something itself.
  risk_tier: 2
  risk_factors: >
    It drives read-only checks across whatever the question touches and then decides the items
    analysis settles. The failure available to it is the inverse of the one it prevents: a
    confident decision resting on a check that silently returned empty, or an act it treated as
    already authorised when it was not. The bounding mechanisms are that every decision it takes
    must cite the evidence that settled it (Phase 5), that "already authorised" means a prior
    instruction or ruling the reader can point to, and that the optional gate hook denies a
    question carrying no valid reason line. The hook's controls -- a question without the line is
    denied, the same question with it passes, a gate crash allows -- are asserted by
    tools/claude-deep-dive-toolkit/test_deep_dive_gate.py. The hook is a wording lint: it cannot
    prove analysis ran, and passing it confers no authority.
  pii_handling: >
    It inherits whatever the checks it runs return, including mail, chat and document stores. It
    writes in two places: the decision evidence it records where the project keeps decisions, and
    queued-decision entries in a state file (gate mode, steps 2 and 5). Those records carry
    references -- a path, a query, a message or document title and date -- plus a one-line finding,
    never copied source content, and nothing from mail, chat or private documents is pasted into a
    repository or state file. The optional hook keeps per-session block markers and, if enabled, a
    log of a matched phrase and a session id, never message text.
  changelog_url: "https://example.invalid/deep-dive/history"
  eval_pass_rate: TBD
  eval_last_run: TBD
---

# /deep-dive -- exhaust the checkable before calling it a human decision

This exists because of a repeated, named failure: labelling something "needs a human" when the
real cause was that the analysis was unfinished, not that human judgement was structurally
required. Three shapes it takes:

- A duplicate-key data question is called "needs a domain expert", and is resolved in one query the
  moment somebody pushes back. The missing discriminator was sitting in the table's own schema.
- A migration step is called "a scope decision someone needs to make", and is actually a fully
  built, dry-run-validated runbook blocked on one checkable fact -- a stale access request -- found
  by reading the runbook that already existed.
- Several items are called "need named owners" without reading the source script's own documented
  verification method, which makes three of them moot the moment it is read.

The fix is not "try harder" in the abstract. It is a sequencing rule: **enumerate what is unknown,
run the relevant checks reachable right now, and only then say a human is needed -- and when you
do, name the exact thing only a human can supply.** It also fixes a companion habit: a
recommendation gets one vague hedge ("there is some risk here") instead of a real split between
a bounded cost if you are wrong and a genuine, irreducible unknown.

---

## Gate mode -- before ANY decision goes to the user

Most of the time this skill runs as a short gate, not a report: you are about to hand the user a
decision, and the gate decides whether that decision should reach them at all. A question that
analysis could have settled is a cost the user pays for work you did not finish, and a stream of
engineering-internal questions is unreadable to someone who did not watch the work.

**The rule.** If it is decidable through analysis, triangulation or a structured data call, and
can be reduced to a mechanical decision, do it. If it has design implications, or changes the
trajectory of the build away from the plan and the vision, ask.

Where the companion hook is installed (`tools/claude-deep-dive-toolkit/README.md`), it is a text
lint on outgoing messages: it catches the *wording* of a handed-over decision, and proves neither
that analysis ran nor that an act is authorised. Without it, the description above is the
trigger.

**Gate-mode procedure (proportionate: usually a few minutes, not a full report):**

1. **Premise.** Is it a real decision? Check the thing it rests on: the plan, the owner's rulings
   and decisions files, the code or contract, the structured data. Many "decisions" are already
   settled by a ruling or the plan, or rest on a false premise. Phase 2b applies here.
2. **Classify it.**
   - **Decide yourself:** mechanical or decidable by analysis -- engineering mechanics (check,
     test and harness behaviour, merge conflicts, flaky fixes, re-review), choices the plan, a
     ruling or a frozen rule already implies, acts a prior instruction or ruling already
     authorised (a push, PR or send the user approved), spend whose worst case stays inside the
     approved total, and anything a measurement or query settles. Record the evidence where the
     project keeps decisions -- as references (path, query, title and date) and a one-line finding,
     not copied source text -- then report the OUTCOME.
   - **Git, PR and CI mechanics are yours to DECIDE, not to authorise.** Which strategy, stacking,
     landing and rebase order, draft vs ready, and which PR carries which commits: CI status, branch
     contents and the repository's merge settings settle those, so never hand them over as options.
     Routine reversible steps are yours to carry out too: branching, committing, opening a draft PR,
     re-running CI. Carrying out a merge or landing, marking a PR ready where that triggers review or
     release, a force-push, a deploy, or any other irreversible or external act needs the user's
     explicit authorisation for that act; green CI and permissive merge settings show it is feasible,
     not that it is permitted. Without that authorisation, or where an owner-reserved gate applies
     ("never merge X without the owner"), the only question is a bare yes/no with its consequence --
     never options to choose between.
   - **Ask:** a design change to what the system IS versus the agreed plan or vision (not an
     implementation choice inside an approved plan); a change to the build's trajectory versus
     the plan; spend whose worst case (every run at its cap) exceeds the approved total, asked as
     that one worst-case number; external sharing or publishing beyond what was authorised;
     irreversible acts beyond what was authorised; artefacts the rules reserve to a human (a
     signature on a ratification record, say).
3. **If you ask:** one plain sentence per question, the consequence of each answer, the evidence
   you checked, and your recommendation first. No internal identifiers (check names, assertion ids,
   record keys): the question must make sense to someone who did not watch the work. Give each
   question its own classification line:

   ```text
   human-shaped: <design|trajectory|spend|irreversible|external|human-reserved> -- <why no analysis settles it>
   ```

   The separator may be an em dash, an en dash, a hyphen or a colon. A class outside the list
   does not count, and one line never stands in for another question's.
4. **Reporting what you decided:** lead with the outcome and the recommendation, evidence in a
   line or two. A list of internal ids is a data dump, not a report. When nothing needs the user,
   say so in those words rather than leaving them to infer it.
5. **A queued decision is a decision put to the user.** Whoever writes one to a state file or a
   decisions list applies this classification when writing it -- no hook reads the file. The entry
   records its class, the sources checked and what each said (including a search of the user's
   prior rulings), the one gated act, and a default that does not park the surrounding work.
   Inherited entries are hypotheses: re-run the gate on them before any list reaches the user.
6. **A subagent or an unattended run never asks the user.** Nobody on its loop can answer. It ends
   with a settled outcome, or with exactly one line for whoever launched it:
   `ESCALATE: <question> | default: <what happens if nobody answers> | evidence: <what you checked>`.

**Calibration examples:**

- *Should a frozen test treat a tool's WARN as a pass?* Mechanical, and it should not have been
  asked. The frozen requirements forbid adjusting oracles after results, the oracle never mentioned
  WARN, and the tool gained the check after the freeze. Decision: score as frozen, show a labelled
  counterfactual, carry the fix to the next case-set version.
- *Which check reports a worker process killed for memory? How should a bare plan list be wrapped?*
  These change what the system does, so asking was right.
- *Run a relay smoke test before the live cases? Wire production credentials into a workflow?*
  False premises. The smoke test had already passed and the scope ruling covered live cases; no
  plan item needed the credentials, and the design is network-free. Neither was a decision.
- *"How should the three stacked PRs land: one at a time, or combined?"* Mechanical, and it was
  asked even after the hook had fired once: the rewrite only reworded it as one of "two questions
  only you can answer". CI settled it -- the first PR's head was red, the second contained all of
  it and was green, and one merge commit landed both. The only owner-reserved part was a standing
  "never merge it without the owner", which needed a yes/no. **A rewrite forced by the hook must
  re-classify every question, not reword it.** The hook blocks a rewrite that keeps a mechanics
  choice.

---

## When to use

Invoke `/deep-dive <topic>` when you are about to write a recommendation and notice you are
reaching for "needs a human", "should ask someone" or "depends on context I don't have" --
especially under time pressure, in a long session, or when the topic sprawls across several
sub-questions of uneven confidence.

**Do NOT use it** for a subject a more specific skill already owns -- a budget workbook, a graph
design review, an eval harness, a running-service health check. This skill must lose that contest
on purpose. If the topic only partly overlaps, run the procedure below on the parts the specific
skill does not own and defer to it for the parts it does. Skip it for single-shot lookups ("what is
the value of X"): there is nothing to exhaust when there is one fact to check.

---

## Phase 0 -- Frame it: topic X -> outcome Y, given context A

Most invocations arrive as a bare topic, and the redirects that follow are nearly all "you haven't
considered A". So before digging, **infer** the frame and **print it as one line** -- infer and
state, do not ask. A wrong frame printed up front costs the user one correction; a wrong frame
discovered after the report costs the whole pass.

```text
Deep dive: <X, in ten words> -> <Y> . source of truth = <...> . scope = <...> . rollback = <...> . <broken | by design | unknown> . form = <...>
```

**X -- topic.** The argument, or the previous turn if the argument is empty.

**Y -- outcome.** Pick one; it decides the report's shape:

| Y | Delivers |
|---|---|
| **VERDICT** | yes/no/which, with the evidence that settles it |
| **OPTIONS** | ranked alternatives, each with Phase 4's risk and uncertainty lines |
| **BLAST RADIUS** | what else changes or breaks if X changes -- callers, readers, downstream data |
| **DECIDE -> ACT** | a decision plus the work to execute it, tiered by risk (read / local edit / shared / governed) |
| **PLAN** | staged steps with a verification per stage |
| **FIND** | where something lives, or whether it exists at all |

**A -- context.** Six kinds, each settled by a *check*, not a question:

1. **Source of truth** -- which store is authoritative for X. Read the project's own record of
   that, if it keeps one, rather than recalling it.
2. **Scope and ownership** -- whose system this is, and whether it is in this build. Notes from
   earlier sessions plus `git log` on the relevant path.
3. **Timing and rollback** -- is anything live, scheduled or mid-run; can a change be undone.
4. **Broken vs by design** -- a gap that looks like a defect is often a documented choice. Look for
   the comment, rule or decision that explains it before treating it as a bug.
5. **Form** -- what the answer should come out as (script, table, memo, PR); usually implied by Y.
6. **Memory** -- what earlier sessions recorded about X, as a dated observation, reused once its
   source, inputs and freshness check out.

**Standing rules.** If the project keeps a file of the corrections the user has had to repeat most,
read it and add the ids of every rule X touches to the frame line (`. rules = A1, C2`). The frame
is where they get applied before the work, not after.

**Unreachable sources.** If a source the question needs is unavailable this session, say so on the
next line -- *"Unreachable this session: the document index"* -- so Phase 2b's connector test is
honest about what it could not run.

## Phase 1 -- Enumerate the opens

Write down every sub-question the recommendation actually depends on. Be concrete and granular
rather than one big "is this safe": the failure this skill prevents is a broad question hiding
several small, checkable ones inside it.

## Phase 2 -- Check what settles it, for real

For each sub-question, before writing anything about who should answer it, ask: **is there evidence
that settles it?** Verified evidence from this pass, an earlier turn or a hand-off is reused once its
source identity, inputs and freshness check out; **run an instrument** only where that evidence is
missing, stale, changed or contradictory. Noting that a check exists without running it does not
count -- that is exactly the shortcut this skill is against. Stop checking once the uncertainty that
matters to the decision is settled.

Run down the authoritative sources relevant to the question, not just the one that comes to mind
first. A question that looks like a data question is often a document, design or communication
question wearing a data question's clothes:

- **The repository itself** -- find the actual file, script or doc that would settle it (a runbook,
  a hand-off, a script's own documented probe method) rather than reasoning from memory of what it
  probably says.
- **Structured stores** -- the database, warehouse or API that holds the record. Query it live
  rather than recalling a figure.
- **Document stores** -- design docs, decision records, meeting notes, an indexed document corpus
  with keyword and semantic search. **This is the surface most often skipped and most often
  decisive**, because the commonest false hand-over is a question whose answer was *written down in
  prose* and never reached a structured field. Search for names, codes and acronyms by keyword,
  for concepts semantically, then read the hit in full rather than answering off the snippet.
- **Mail, chat and shared drives** -- through a connector that can read them. A plain-text search
  over binary office documents or PDFs returns nothing and reads as "we have no such document" when
  the document exists and the search was the wrong tool.
- **Model and code registries** -- when the question is "what does this component assume or
  compute", read its implementation, not the data feeding it.
- **Live configuration and deployment state** -- an app's deployed settings, a store's actual
  access rules, a service's current flag values. Read the live state, not the checked-in default.

A question spanning several of these often needs two or three together -- a runbook plus a live
access check, or a data query plus the decision record that says what was actually approved.

Three habits cause the most misses:

- **Citing a fact from memory or a prior turn without checking its source, inputs and freshness.**
  A memory is a point-in-time observation: reuse it once those check out; re-run it only if it is
  missing, stale, changed or contradicted.
- **Assuming a named artefact ("the blind-spots CSV") is real without a find or grep to confirm
  it.** Confirm the actual source rather than recalling its shape.
- **Stopping at the structured stores.** "It isn't in the table" is a fact about the table, never
  about the question.

**A search hit can be a confident false positive, so check its domain before you use it.** Names
collide: a search for a product code can return a well-scored record with the same name owned by
an entirely different group. Read the owner field, the folder or the surrounding text, and confirm
the hit belongs to the population you are asking about before it settles anything.

## Phase 2b -- Test the PREMISE, not just the question

**Do this before Phase 3, every time.** Phase 2 asks *can an instrument answer this question?* It
never asks *is the thing I am asking about real?* A question resting on a false premise is
unanswerable for a reason that has nothing to do with human judgement, and it presents exactly
like a genuine ruling.

So for each remaining open, **check the measurement the blockage rests on** -- not the question,
the premise underneath it. Evidence whose source, inputs and freshness check out is reused; only
missing, stale, changed or contradictory evidence is re-measured. Two shapes that die instantly
under this step:

- *"Two canonical status views disagree on a large share of records; measurement establishes the
  disagreement and cannot establish which is right."* Re-derived with a correct de-duplication:
  full agreement. The disagreement was an artefact of collapsing a history-grain view with an
  arbitrary aggregate. There was never a ruling to make.
- *"Whether these six components are services is a modelling ruling, not a measurable fact."* The
  system of record has a service catalogue table. All six are in it, active, with ids. One lookup.

**Four tests that kill most false hand-overs:**

1. **Premise test.** Check the disagreement, gap or conflict the blockage is built on. Grain
   artefacts are the commonest cause -- an un-de-duplicated history view manufactures conflict out
   of nothing.
2. **System-of-record test.** If the question is *"is X a Y?"*, check whether the system of record
   has a table of Ys before calling it a judgement.
3. **Third-arbiter test.** "Two authorities disagree and measurement cannot choose" is never
   terminal when a third independent surface exists. Name it and ask it.
4. **Connector test.** Before writing that a fact is unavailable, **name each relevant document
   source you queried and what it returned.** An unqueried relevant source is an unchecked box, not
   an absent one. The shape: a handful of backlog items declared "only the owning group can assign
   these" because the field was null and an extraction had already read the documents. One keyword
   search found most of them named in a single numbered section of a design doc, under the heading
   that IS the answer. **"An extraction already read this" is not evidence the document does not
   say it.** Structured-null and unknowable are different claims, and only one is about the world.

**Treat these phrasings as smells, not conclusions** -- they are the most comfortable way to be
wrong, because they read as intellectual honesty: "two canonical surfaces, measurement can't pick";
"a modelling intent, not a measurable fact"; "a data-ownership decision"; "only the owner can say".

**Never relay someone else's hand-over classification unverified** -- including a subagent's. An
agent's "genuinely needs a human" is a *hypothesis* with the standing of a stale comment: true when
written, about the state its author could see.

## Phase 3 -- Classify what's left

After Phase 2 **and 2b**, sort the remaining opens into exactly three buckets -- resist a fourth,
unlabelled "unclear" pile:

- **Decided (mechanical).** Settled by analysis, a ruling, the plan or a rule: decide it, record
  the evidence, report the outcome (see Gate mode). Most items belong here, and an item that fits
  here must never be handed to the user as a question.
- **Genuinely human.** Two kinds, and they are asked differently:
  - *A decision* in one of the six classes in Gate mode, step 2 -- a business-priority or scope call,
    an attestation about future intent ("I confirm this script won't be re-run"). It carries its
    `human-shaped:` line.
  - *A missing fact* whose probe is structurally unavailable (permission denied, no instrument
    exists). That is not a decision and has no class: request the fact in plain words in the
    message, phrased as a request for that fact rather than a decision put to the reader -- what you need, why every reachable source failed, what it unblocks -- rather than
    through the question tool, whose gate admits only the six decision classes. Every step that
    depends on the fact stays blocked until it arrives; carry on with the rest.

  "Needs sign-off" is not a reason; name the reason. **And state the premise you checked (re-measured or reused, and from where) and what
  it showed, plus the sources you queried and what each gave back.** A hand-over with no checked
  premise beside it is unfinished work, not a boundary; "I could not find it" is only a finding
  once you say where you looked.
- **Still open, merely unchecked.** Say so honestly. This is not the same claim as "unknowable",
  and conflating the two is the original failure wearing a new hat.

## Phase 4 -- Risk vs. uncertainty, per recommendation

For every recommendation, write two separate sentences, not one blended hedge:

1. **Bounded cost if this specific call is wrong.** Concrete and scoped -- what breaks, for whom,
   and how it would surface.
2. **What is genuinely still unknown that more checking would not resolve.** If nothing is left,
   say so plainly -- "verified, no residual uncertainty" is a valid and useful output.

Never collapse these into "there's some risk here" -- that sentence is the symptom this skill
treats.

## Phase 5 -- Report

```markdown
## [Topic]
Deep dive: [X] -> [Y] . [context A] . rules = [ids]   <- the Phase 0 frame, corrected if the pass changed it

### Checked (with evidence; re-run this pass or reused, with its source)
- [claim] -- [file:line / live query result / config read that proves it, or the verified source it was reused from]

### Resolved
- [thing that looked open but is now settled, and how]

### Decided (mechanical)
- [decision taken] -- [evidence; where it is recorded]

### Genuinely human
- [plain-language question, recommendation first]
  human-shaped: [class] -- [why no instrument settles it]

### Still open (unchecked, not unknowable)
- [thing nobody has looked at yet]

### Recommendation(s)
- [rec] -- Risk if wrong: [bounded cost]. Uncertainty: [what remains unknown / "none remaining"].
```

Mark anything carried from earlier context whose source, inputs and freshness were not checked, so
an unchecked claim never reads the same as verified evidence.

---

## Anti-patterns

- **Writing "needs a human" as a stopping point instead of a conclusion.** If you have not run an
  available check, you do not get to write it yet.
- **Concluding "the data isn't available" having queried only the structured stores.** Those hold
  what someone chose to model; the document stores hold what people actually wrote.
- **A vague "needs sign-off" or "needs the right owner"** with no named fact.
- **One hedge instead of two claims** in Phase 4.
- **Treating "still open" and "genuinely human" as the same bucket.** One is a to-do, the other is a
  boundary of what analysis can do at all; mixing them makes unfinished work look like a limit.
- **Re-quoting a memory or an old turn's finding as current fact** without checking its source,
  inputs and freshness. Check them, or label it as carried forward and unverified.
- **Rewording a blocked question instead of re-classifying it.** The point of the gate is whether
  the question should be posed at all.
