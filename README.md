# claude-code-practice-pack

Practice, tooling and gates for coding with Claude Code — the verification layer, not the workflow
layer, and every claim in it dated against the version it was checked on.

- [How it works](#how-it-works)
- [Installation](#installation)
- [The basic workflow](#the-basic-workflow)
- [What's inside](#whats-inside)
- [Build state](#build-state)
- [CI status](#ci-status)
- [Security posture](#security-posture)
- [Philosophy](#philosophy)
- [Prior art](#prior-art)
- [What this does not do](#what-this-does-not-do)
- [Contributing](#contributing)
- [Updating](#updating)
- [Trademarks](#trademarks)
- [License](#license)

## How it works

An agentic coding tool fails differently from a compiler. It does not usually stop; it produces
something fluent and plausible, and the cost lands later, in a number somebody quotes for a quarter
or a backup that archived a single symlink and exited 0.

So this pack is not advice about prompting. It is the layer underneath: a permission floor and a
hook that act whether or not anyone remembers them, gates that refuse to report PASS for a check
that could not run, validators that replay a real corpus rather than reading a ruleset, and a set of
essays that exist because each of those was learned the expensive way first.

Two properties are worth knowing before you read anything else.

**Every claim about the tool's own behaviour carries a version and a date.** Those mechanics are
observed behaviour, not a documented API contract, and none of them announces itself when it
changes. `tools/claude-dev-practice/VERIFIED-AGAINST.md` is the register, and it exists because a
claim in these documents had already gone false. One went false again during the last pass — the
correction is on that page, along with the note that nothing except re-reading the source could have
caught it.

**The gates are run against this pack, not just shipped with it.** Three of them hold these
documents to their own standard: that a cited path resolves, that a measurement-shaped figure is
dated, that a forbidding pattern still matches its own worked example. If a document here says a
thing is enforced, you can go and read the enforcement.

## Installation

Nothing needs installing to *read* the practice documents — they are prose, and that is most of the
pack. The parts that install are the ones that have to bind.

Requirements are stated per component rather than up front, because they differ: the Python is
standard library with a single exception — **PyYAML**, which three scripts need to parse YAML — and
the PowerShell needs **pwsh 7** and was developed and measured on Windows. See
[Build state](#build-state) for the dependency surface.

### The firing layer

The always-on fragment, the practice skills, and a permission floor plus hook, installed into a
configuration directory with a backup and a precise uninstall.

```powershell
# See exactly what it would do. Writes nothing.
pwsh -NoProfile -File tools/claude-practice-layer/Install-PracticeLayer.ps1 -DryRun

pwsh -NoProfile -File tools/claude-practice-layer/Install-PracticeLayer.ps1
```

Try it against a throwaway directory first with `-ClaudeHome`; that is how every claim about it was
measured. Read `tools/claude-practice-layer/README.md` before running it actively — it explains what
it writes, why it refuses to repair a configuration file that does not already parse, and what it
cannot cover.

### The permission floor, validated by replay

```bash
python tools/claude-permission-toolkit/replay_permissions.py \
    --candidate settings.json --corpus your-approved-commands.json
```

A ruleset cannot be reviewed by looking at it. This replays invocations that were previously
approved against a candidate floor and treats any DENY as a regression. It found four rules that all
read as obviously correct and each broke a real workflow.

### The memory index

```bash
python tools/claude-memory-toolkit/install.py
```

Copies the toolkit into place and prints the hook snippet for you to merge. It never edits your
settings for you.

### Compaction survival

```bash
python tools/claude-compaction-toolkit/install.py
```

Copies the three hooks into place and prints the wiring to merge. Same rule: it never edits your
settings.

### Parallel worktrees

```powershell
pwsh -NoProfile -File tools/claude-worktree-toolkit/Install.ps1 -RepoPath 'C:\path\to\your\clone'
```

### Offline CI

`tools/ci/Invoke-LocalCI.ps1` runs the gates your pipeline would run, locally, so a decision to
merge is an informed one rather than an optimistic one.

## The basic workflow

1. **Read the front door** — `tools/claude-dev-practice/CODING-WITH-CLAUDE-CODE.md`. It is the only
   document that assumes you have read nothing else.
2. **Put a floor in place** before widening anything. Judge a permission config by its floor, never
   by the length of its allow list.
3. **Validate that floor by replay**, against commands you have actually run.
4. **Install the firing layer** so the rules that must bind are not things you have to remember.
5. **Make the work checkable** — decide what would prove it right before writing the thing that has
   to be proved.
6. **Gate anything destructive** on dry-run → execute → verify → rollback, and verify by contents
   rather than by exit code.
7. **Hand off deliberately** at a boundary you chose, rather than compacting at a cliff.

## What's inside

### Practice documents — `tools/claude-dev-practice/`

- **CODING-WITH-CLAUDE-CODE.md** — the front door. What the model writes versus what checks it;
  configuring the harness instead of the conversation; context as a resource; where knowledge lives
- **TESTING-DISCIPLINE.md** — what makes a test worth having. Assert properties, not implementations
- **REVERSIBILITY.md** — making a destructive operation safe to run, and the ways a tool reports
  success having done nothing
- **GIT-AND-REVIEW.md** — which comparison answers which question; merges that report success and
  land nothing; why "independent reviewer" means uncorrelated errors rather than a fresh window
- **ORCHESTRATION.md** — splitting work across agents. Why a second agent earns its keep for what it
  is *not allowed to see*; the auditor contract; one file, one writer
- **PRIOR-ART.md** — the work this sits beside, read and dated
- **VERIFIED-AGAINST.md** — every harness claim, its source, and when it was last checked

### Toolkits

- **`claude-practice-layer/`** — the always-on fragment, five practice skills, and the installer
- **`claude-permission-toolkit/`** — replay validator, a floor to start from, two secret guards held
  to one shared specification, and the parity checks that keep the duplicated pieces honest
- **`claude-memory-toolkit/`** — index rebuilder with a data-safety suite, and an installer; plus
  optional hooks that recall topic files past the index at prompt time, nudge a new memory to
  supersede the one it duplicates, warn when the index drifts over budget, and a scheduled,
  read-only pass that lists clean-up candidates
- **`claude-worktree-toolkit/`** — parallel-session workflow, with a merged-ness test that returns
  *unknown* rather than *no* for a reference it cannot resolve
- **`claude-session-toolkit/`** — handoff and memory-tending discipline
- **`claude-compaction-toolkit/`** — compaction survival: a snapshot of the skills a session was
  using, taken just before compaction, a re-anchor afterwards that points the model back at the
  full files, and a read gate that holds side-effect tools until those files have been read
- **`claude-authoring-toolkit/`** — a frontmatter contract for skills, a linter, and a triggering
  eval that probes what should *not* fire as well as what should
- **`claude-secrets-toolkit/`** — credential **containment**, specified rather than described: the
  four surfaces at which a credential escapes an agentic session, nine testable requirements, and a
  conformance table. Ships the two surfaces nothing else here covered — a `PostToolUse` hook that
  rewrites tool output before the model sees it, and a gate over the transcripts and deliverables
  that outlive the session. It is explicit on its own face that this is not secrets *management*
- **`claude-compliance-toolkit/`** — reviewing a build against written rules without inventing
  authority: the redaction chokepoint every finding passes through before it is printed, the
  verdict ladder that separates *I did not run this* from *it ran and measured nothing*, and a
  staleness gate over the documents a control catalog mirrors. Its README says plainly which half
  is missing and why
- **`claude-eval-toolkit/`** -- what happens after a skill fires: routing measured through the real
  CLI with every probe confined, a behaviour harness whose checks are calibrated against a human
  answer, a case compiler that turns a skill's own clauses into admitted cases, and one record
  schema over all of them. Pluggable model backends, with an offline fake that every test runs on
- **`claude-deep-dive-toolkit/`** — the deep-dive skill, which runs the cheap checks that would
  settle a question before handing it to the user, and an optional fail-open hook that lets a
  question through only when it carries a `human-shaped:` reason line naming one of six kinds a
  person must decide

### Gates — `tools/practice-gate/` and `tools/Test-*.ps1`

Run them against the pack. They check that citations resolve, that figures are dated, that
forbidding patterns still match their own examples, that attribution is still cited, and that
nothing in a built distribution carries an identifier that should not leave.

## Build state

This distribution is a **built artifact**. It is assembled by `tools/Build-SharePack.ps1` from a
source repository that is not published, and every fact below is read off the build rather than
remembered. `share-pack-manifest.json` at the pack root is the authoritative record: it carries the
file list, the counts, the source commit, whether the source tree was clean at build time, and the
UTC build time. A rebuild that disagrees with it is a build failure, not a warning.

*Measured 2026-09-25, on the build recorded in the current `share-pack-manifest.json`.*

| Fact | Value |
|------|-------|
| Pack contents | 118 files — 3 at the pack root, 115 under `tools/`. The manifest beside this file is the authority; if the two disagree, the manifest is right and this row is stale |
| Excluded as non-content | 0 |
| Withheld by decision | 2, named in the manifest's `held_back_paths` |
| Hold classes applied | 13, each proved against its own worked example before anything was withheld |
| Third-party runtime dependency | PyYAML, and nothing else |
| Outbound network calls in shipped code | none |
| Provenance | source commit and clean/dirty state, in the manifest |

**What is structurally absent, and why that is not a redaction.** The copy root is `tools/`, so
`.git`, `.github`, `skills/` and the source repository's own root files were never underneath it.
There is deliberately no exclusion pattern for them — an inert guard reads as protection and
provides none. Only two filters actually run: a non-content pattern read out of the content gate so
the pack and the scanner cannot disagree, and the hold list, which is the one filter that records a
*decision* rather than mechanics. Both counts are reported separately on every build, because
"nothing was withheld today" and "the pattern stopped matching" are different facts and must not
share an output.

**The dependency surface is small on purpose.** PyYAML is needed by `lint_skills.py`,
`eval_skills.py` and `ci/check_workflow_parity.py`; the shipped workflow installs it in a step named
*"Install the one third-party dependency"*. Nothing else in the pack imports a third-party module,
and nothing in it opens a network connection — the only URLs in the shipped code are in prose, in
error messages pointing at install pages, and in `example.invalid` test fixtures. There is no
lockfile because there is nothing to pin.

## CI status

*Measured 2026-09-25.*

**The authority is upstream.** The pack is verified in its source repository before it is built, by
two of the three jobs in that repository's build workflow — the practice-claim job and a
portable-runner job that proves `tools/ci/verify.yml` still drives — on `windows-latest`, because
the builder and every gate here are PowerShell. Those runs were green on the source repository's
default branch on 2026-09-25. The steps that apply to this pack are the practice-claim gate, the
share-pack gate, the script-quality gate, and the prose linter.

**This repository runs no workflows of its own.** That is a real gap and it is stated rather than
implied: there is no `.github/` here, because the build root is `tools/`, so nothing in this
repository re-checks what upstream checked. A green artifact is evidence that the gates passed
*there*, on the tree they were run against — not that they pass on the tree you cloned.

**What ships for you to run.** `tools/ci/verify.yml` declares 32 steps and
`tools/ci/Invoke-LocalCI.ps1` runs them by *parsing* that file rather than keeping its own copy of
the list. The hosted workflow it is a portable copy of declares 63. The parity gate's own run on
2026-09-25 reports 27 mirrored commands and 35 registered exceptions — every difference between the
two files written down with a reason, and a registration whose difference has since disappeared
fails as stale.

### Known: the shipped workflow does not pass on this distribution

Running `tools/ci/Invoke-LocalCI.ps1` against a fresh clone of this repository exits **1**, with
five gates failing and five more honestly SKIPPED. Four of the five failures are one defect class,
and it is the same class this pack has already been bitten by once: **a gate whose subject is a file
that deliberately does not ship reports FAIL where it should report SKIPPED.**

| Gate | Why it fails here |
|------|-------------------|
| `Test-SharePackClean.ps1`, and its `-SelfTest` | It invokes the builder, which requires `PACK-README.md` at the source root. The pack carries that file under its recipient-facing name, `README.md`, so the build preflight fails and the gate aborts with no verdict |
| `Test-ScriptQuality.ps1` | Its scope includes `install.ps1`, a source-repository file that is not part of the pack. The Coverage check correctly refuses to report a clean run over a scope root that is missing — and then fails rather than skipping |
| markdownlint step | It lints `PACK-README.md` by its source name, which is not present here for the same reason as above |
| `compliance_test.py --self-test` | 2 of 142 controls read `skills/handoff/SKILL.md` to compare an experiment arm against the live skill body. `skills/` does not ship |

`Test-PracticeClaims.ps1` is the counter-example, and shows what the other four should do: on this
tree it reports its Assertions and FrontDoor checks as **SKIPPED**, each naming the reason on its
own line, and exits 2 — *a skip is never a pass*. The remaining SKIPPEDs are by design: three gates
compare two independent implementations of one contract and only one side ships, and the
workflow-parity gate has no hosted workflow here to compare against.

None of this is a finding about the pack's *contents*. It is a finding about the pack's own CI
being written against the repository rather than against the distribution, and it is recorded here
rather than quietly left for a recipient to hit on day one.

## Security posture

*Measured 2026-09-25.*

**What can leave, and what cannot.** The hold list is the only build filter that encodes a decision:
assets that must never leave at all — an accumulated permission corpus, a host-specific teardown
script, a populated identifier table. It is loaded fail-closed, and a build with no hold table
**throws** rather than shipping everything while looking like a pack with nothing to withhold. Every
class is proved against its own worked example, and against a counter-example it must *not* match,
on every build and not only in the self-test — because a pattern that has stopped matching withholds
nothing, reports nothing, and looks exactly like a clean pack. The gate reads the same table and
cross-checks both directions.

**Identifier and secret scanning.**

- **Redaction.** A content scan over the staged tree forbids organisation and personal identifiers.
  On a distribution it runs the generic starter table and says so in its own output: a clean result
  there is weaker than the real table gives, and the gate refuses to pretend otherwise.
- **gitleaks, pinned at 8.28.0.** Run upstream as a *required* step against the staged pack, on a
  runner we control, installed fail-closed — if the install yields nothing, the gate FAILS rather
  than skipping, because a requested scan that did not happen is not a pass. In the portable
  workflow it is opt-in (`-Gitleaks`), degraded on the report's own face rather than silently.
- **Two secret guards, one specification.** A PowerShell hook and a Python implementation, held to
  the same behaviour by 20 controls and a parity checker that fails when they diverge. Both are
  explicit that pipe-to-shell (`curl … | sh`, `iwr … | iex`) is **not** covered.

**Static analysis.** PSScriptAnalyzer, pinned at 1.25.0 and compared on *exact* finding counts, so a
new rule in a newer analyzer is something somebody looks at deliberately rather than a red build on
an unrelated morning. It is opt-in here (`-Analyzer`); without it the script-quality gate says in
its own result line that the checks it ran are conventions, not static analysis.

**Least privilege at the harness.** The permission toolkit ships a floor rather than an allow list,
and a replay validator that judges a candidate floor against invocations you have actually approved
— because a ruleset cannot be reviewed by reading it. That validator found four rules that each read
as obviously correct and each broke a real workflow.

**Repository controls on this GitHub repository**, read from its settings on 2026-09-25: secret
scanning **on**, push protection **on**, non-provider patterns **on**, validity checks **on**,
Dependabot security updates **on**, code scanning **off**. The repository is internal-visibility and
Apache-2.0 licensed.

### Credential containment, and where it stops

The controls above are the *build's* posture — what may leave this repository. A running session is
a different subject, and it is specified rather than described:
`tools/claude-secrets-toolkit/SPEC.md` names the four surfaces at which a credential escapes, states
nine testable requirements, and carries a conformance table. The point it exists to make is that
**a control at one surface says nothing about the other three**.

| | Surface | Intercepted | Control |
|---|---------|-------------|---------|
| S1 | The command about to run | before execution | `PreToolUse` guard, two implementations held in parity |
| S2 | The file about to be read | before the read | the permission floor, tool rules paired with their shell equivalents |
| S3 | The output coming back | before it reaches context | `PostToolUse` hook, rewriting in flight |
| S4 | What outlives the session | on a scan with an exit contract | transcripts, memory files, deliverables |

S3 is the one that gets missed, and the reason is structural: S1 and S2 are about what the agent
*does*, and S3 is about what the world *returns*. A command that was correctly allowed prints a
config dump or a verbose error, the credential lands in the context window, and every guard reports
clean. S4 exists because a value redacted at S3 may still be sitting in a transcript the harness
wrote — so the hook is necessary and is not sufficient, and the specification says so rather than
leaving it to be discovered.

Both new controls classify with the pack's single classifier and carry **no patterns of their own**;
with it absent they report SKIPPED, never clean. Every class is proved against a worked example
*and* a counter-example before a single file is read — the counter-example being the half that
matters in practice, since a widened class fills real output with noise and a noisy control gets
switched off.

**Where this stops, and it is a boundary rather than an omission.** Containment is not *management*.
Where a credential lives, how it is issued, scoped, rotated and revoked, and what happens when one
outlives its own refresh — none of that is here, and the specification puts it out of scope on its
first page rather than implying coverage. Also uncovered, and stated in both the spec and the
toolkit README: pipe-to-shell (`curl … | sh`) passes every control; a base64-wrapped or
runtime-assembled credential defeats pattern classification, which is a limit of the technique
rather than a bug to fix by widening; a credential typed into the conversation is in the context
window and nothing here removes it from there; and no gate can prove an installed hook actually
fires — that needs a live session.

**What this posture does not include.** There is no SBOM, no signed commits or signed releases, and
no provenance attestation on the artifact beyond the commit recorded in the manifest — which tells
you what the pack was built *from*, and is not a reproducibility claim. Nothing here sandboxes
anything: the scripts you run from this pack run as you, with your credentials, against whatever
they are pointed at. Every one of them is read-only or `-DryRun`-first by design, and that is a
property of how they were written, not a control that would stop a modified copy.

## Philosophy

- **A check that could not run must never report PASS.** An honest SKIPPED is worth more than a
  green tick
- **A guarantee that depends on remembering to apply it is not a guarantee.** Configure the harness,
  not the conversation
- **A warning is not a gate.** Narration is not enforcement
- **Never credit theatre — and never fault an enforced control.** Both are scoring the artifact
  instead of the behaviour
- **Independence means uncorrelated errors**, not a second window
- **Measure it; never quote a count from memory**

## Prior art

This is the verification layer. There is good work on the *workflow* layer — what to do, in what
order — and the two compose rather than compete. `tools/claude-dev-practice/PRIOR-ART.md` sets out
what was read, when it was read, where separately-authored projects reached the same rule, and what
that agreement is worth.

## What this does not do

- **It is not general software-engineering advice.** There is plenty of that and it is mostly
  better. This covers what is specific to working with an agentic coding tool
- **It does not test that an installed hook fires in a live session.** The tests prove it is
  installed and that its command parses — not that the tool invokes it. That needs a real session
  and no gate here can assert it
- **The PowerShell is not portable by claim.** It requires pwsh 7 and was measured on Windows. The
  Python has no such constraint, and needs nothing beyond the standard library except PyYAML
- **It is not finished.** Every document here was written from a failure that had already happened.
  More will arrive

Several examples in these documents are unflattering — a gate that printed a false parity claim for
weeks, an allow list of thousands of rules that bounded nothing, a backup that archived one symlink
and exited 0. They are kept deliberately. A practice document with only successes in it teaches
nothing, because the reader cannot tell which advice is load-bearing.

## Contributing

1. Read the front door first — much of what looks like a missing feature is a stated decision.
2. Run the gates before and after your change: `pwsh -NoProfile -File tools/Test-PracticeClaims.ps1`
   and the two beside it. Candidate counts should rise, never fall — a falling count means something
   stopped being scanned.
3. Run the self-tests. Every gate has a `-SelfTest` that proves it fails when it should.
4. If you add a claim about the tool's own behaviour, add it to `VERIFIED-AGAINST.md` with the source
   you read and the date you read it. Do not reword a claim to avoid the check that dates it.
5. If you add prose that asserts something is enforced, add the enforcement in the same change.

## Updating

Pull, then re-run the gates and the self-tests. If a harness pin is older than you are comfortable
with, re-read its source — and update the date only for what you actually re-read.

## Trademarks

Not affiliated with, endorsed by, or sponsored by Anthropic.

"Claude" and "Claude Code" are trademarks of Anthropic, PBC. They are used here only
to identify the tool this material is about — every claim on this page is about
working *with* that tool, and none of it is an official distribution, a fork, or a
statement on Anthropic's behalf. Where a document here describes the tool's own
behaviour, it says which version it was checked against and on what date, precisely
so a reader can go and verify it against the source rather than take it from us.

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).

`tools/claude-eval-toolkit/skill2env_vendor/` contains third-party files from NVlabs/Skill2Env,
also under Apache-2.0, with their licence kept verbatim beside them; the toolkit's README carries
the attribution and the provenance.
