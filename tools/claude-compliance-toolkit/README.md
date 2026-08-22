# `claude-compliance-toolkit` — reviewing a build against written rules, honestly

A compliance tool is the easiest kind of tool to fake. It reads some files, prints a table of
green ticks, and everybody feels better. Nothing about that output distinguishes *a control that
was checked and holds* from *a control nobody could measure* — and the second one is the common
case, because most interesting controls are not visible from the file system.

So this toolkit is not a compliance scanner. It is the **half of one that can be shipped**: the
verdict vocabulary, the redaction chokepoint, the staleness gate over the documents you are citing,
and the rules that stop a fluent tool from inventing authority. What it deliberately does not carry
is anybody's control catalog — see [What is not here](#what-is-not-here), which is the section to
read before deciding whether this is useful to you.

- [The five rules](#the-five-rules)
- [What is here](#what-is-here)
- [Running it](#running-it)
- [Wiring in your own catalog](#wiring-in-your-own-catalog)
- [What is not here](#what-is-not-here)
- [Parity](#parity)

## The five rules

Everything in `findings.py` is one of these made mechanical.

**1. A check that could not run must never report PASS — and "measured nothing" is worse than
"not run".** Those are two different states and they call for opposite actions, so they do not
share an exit code:

| | Means | Exit |
|---|---|---|
| `SKIPPED` | I chose not to run this. Partial cover. | 2 |
| `INCONCLUSIVE` | It ran and measured nothing. | 1 |
| **N/A** | It ran, there was genuinely nothing in scope, **and here is why**. | 0 |

The third is the trap. **N/A** and `INCONCLUSIVE` both come out of a zero denominator, and only the
check itself can tell them apart: **N/A** is a *diagnosed* zero — "no mutating scripts exist, so
there is nothing to gate" — and `INCONCLUSIVE` is an undiagnosed one — "the manifest would not
parse, so the inventory is empty for a reason that has nothing to do with the answer". A check
reporting the second as the first has manufactured coverage it does not have.

**2. Redaction is a control, not a courtesy.** A tool that reads files looking for credentials and
then prints what it found has manufactured the exact exposure it was hired to detect, into a report
that gets committed, mailed, or pasted into a ticket. A command guard such as
[`../claude-permission-toolkit/secret-guard.ps1`](../claude-permission-toolkit/secret-guard.ps1)
cannot help, and reading it shows why: its whole subject is the *invocation* — the command string
about to be run — and a report's contents are not in it. Nothing that inspects commands can see
what a process it permitted then prints.

So the guarantee is built in, and it is **one function** rather than a discipline applied at each
print site: every finding passes through `redact_finding()` before serialisation, and what survives
is where the secret is and what class it is. Never the value, never a prefix, never a length that
would narrow a search.

`test_findings.py` asserts that by walking the dataclass fields rather than by listing them, so
**adding a field and forgetting to redact it fails the test** rather than leaking on the day
somebody puts a secret in it.

**3. A finding may cite only a control that exists, and only against the document that control is
drawn from.** Anything you notice with no control behind it goes in an *unsourced observations*
block, never in the verdict table. A confident sentence with no source is the failure mode this
whole structure exists to prevent, and it is the one a language model produces most fluently.

**4. A non-binding source cannot produce a MUST.** `cap_verdict()` enforces it in code and appends
the reason to the finding, rather than trusting each check to remember that this document is
guidance. Overstating a guidance note as a binding violation is how a compliance tool loses its
reader — after which every later finding, including the correct ones, is discounted.

**5. Every suggestion carries its cost.** `none` / `low` / `real`, and a `real` cost must say what
the friction actually *is*. An unstated real cost reads as free, gets adopted, degrades the
workflow, and teaches the owner to discount the next suggestion. `annotate_missing_cost_note()`
enforces it, and it annotates rather than raises — for the same reason an unknown control id
already annotates: a report that names its own gap is worth more than a scan that died producing
nothing.

> **That rule is also this file's worked example of getting rule 1 wrong.** It was added on
> 2026-08-22 as a function a caller had to *remember to call* — the exact shape the sentence at the
> top of this README forbids — and it was called from one place, so nothing would have noticed if
> that one call had never been wired up. A stage nothing invokes is indistinguishable from a stage
> whose condition never fires. The fix was to stop having stages a caller assembles by hand: see
> below.

**So there is one call, and the stages are data.** `finalize()` folds over `PIPELINE`, and a
producer calls that and nothing else. `test_findings.py` asserts both directions — that `finalize`
is exactly the composition of `PIPELINE`, and that every `Finding`-to-`Finding` transform in the
module is *in* `PIPELINE` or declared outside it on purpose, so adding a stage and forgetting to
register it fails the suite instead of quietly never running.

> **Declining a remediation on cost grounds is a legitimate, closed outcome.** Record it and move
> on. A tool that re-raises a knowingly-accepted cost on every run is one people stop running.

## What is here

| File | What it is |
|---|---|
| [`findings.py`](findings.py) | The core. `Finding` — the only shape a check may return — the verdict ladder, the cost vocabulary, `redact()`, and `finalize()`: the single pre-serialisation call, folding over a `PIPELINE` of stages rather than leaving a caller to compose them |
| [`test_findings.py`](test_findings.py) | Controls for it. Three are written against the *shape* rather than the contents: every string field must be redacted, every verdict must have a rank, every pattern class must redact its own worked example |
| [`freshness.py`](freshness.py) | The staleness gate. Proves the documents your catalog mirrors have not moved under it, or declares that it could not |
| [`test_freshness.py`](test_freshness.py) | Controls for the gate, every one of them two-polarity |
| [`check_compliance_parity.py`](check_compliance_parity.py) | Holds this copy and its sibling to one specification — see [Parity](#parity) |
| [`source-map.example.json`](source-map.example.json) | Generic starter. The documents your catalog mirrors, and the pin for each |
| [`control-catalog.example.md`](control-catalog.example.md) | Generic starter. The *shape* a catalog must have, and the three rules that make it worth having |

Python, standard library only, no network. Nothing to install.

## Running it

```bash
python test_findings.py                    # controls for the core
python test_freshness.py                   # controls for the staleness gate
python check_compliance_parity.py          # 0 in parity, 1 diverged, 2 no sibling here
```

The freshness gate is a **handshake**, because the half that reads your document store cannot live
in a script: a connector to it is typically reachable only from inside an agent session. So the
script owns the deterministic half and the agent is the transport.

```bash
# 1. What must be read. Prints the plan; reads nothing. EXITS 2 -- and that is correct.
python freshness.py --emit-probe-plan

# 2. The agent walks the emitted `probe` list, reads each `uri`, and records the observed
#    last-modified timestamp under observed[<id>]. null for anything it could not read --
#    never omitted, never guessed.

# 3. The gate itself.
python freshness.py --probe-results probe.json

# No connector at all. Honest degraded run: everything UNPROBED, exit 2, never a pass.
python freshness.py --no-connector
```

Step 1 exiting 2 is the point rather than an inconvenience. It is the first line of this file's own
usage block, so it is the easiest possible thing to wire into CI — and it compares nothing
whatsoever. A zero there would be a green freshness gate that had never read a single live
timestamp.

**Exit 1 has two meanings and the last line says which.** A binding document *moved* — re-read it,
update the affected family, then re-pin. Or the run was `INCONCLUSIVE`: the comparison executed and
had nothing to compare, because the map lost its `documents` array or an entry lost a required key.
Those call for opposite actions, which is why they are distinguished in the output rather than only
in the exit code.

> **Never re-pin `pinned_modified` on its own.** It silences the alarm without refreshing the
> control text, which is precisely the drift the gate exists to catch. Re-pinning is the last step
> of re-reading, not an alternative to it.

## Wiring in your own catalog

Two files, both shipped as `.example` starters, and which one loaded is **reported on every run**:

1. Copy `source-map.example.json` to `source-map.json` and replace every entry with the documents
   your rules actually live in. Until you do, `freshness.py` falls back to the starter and prints
   a `[STARTER]` banner — because a run against placeholder documents can report every one of them
   pinned while having read none of yours, which is this file's own failure mode one level inward.
2. Copy `control-catalog.example.md` and write your controls into it, keeping the *Max verdict*
   column and the `Unresolved` section. The second is the one people drop, and it is the one that
   keeps the tool honest: those are the questions your documents do not settle, and answering them
   would be inventing policy.

Then write your checks. Each returns `Finding` objects, and the only hard requirement is that
`control` names a row in your catalog and `source` names the document that row came from.

## What is not here

**The check modules, and this is the whole reason the unit is shaped this way.** A working scan
needs modules that look for MCP registration drift, permission-floor blast radius, secret-scanning
CI gates, dry-run gates on mutating scripts, governance frontmatter, and dependency pinning. Those
exist in the repository this toolkit is built from, and they do not ship, because every finding
they raise names a control id and a policy document belonging to one organisation. Shipping them
would hand you a scanner citing authority you cannot resolve — a tool whose every output is a
dangling citation, which is worse than no tool.

What that leaves is the part that generalises: the vocabulary, the chokepoint, the staleness gate,
and the rules above. Writing the checks against a catalog you actually hold is the part only you
can do.

**No approval, ever.** Nothing here is a compliance determination. It is an input to a human
judgement, and it notifies nobody: no network calls, no telemetry, nothing written outside the
report directory you name. It exists to help the person running it, and the moment it becomes a
thing used against them it stops being run at all — which is a worse outcome than the gaps it
would have found.

**It does not credit theatre.** A long allow-list, a floor written in one tool's spelling, a hook
that never fires, a `SECURITY.md` — each is a `SHOULD`, not a `PASS`. If a control could be
satisfied by creating a document nobody reads, the wrong thing is being checked.

## Parity

This copy and the skill's are not meant to be byte-identical: each names the tables beside it and
each docstring is addressed to a different reader. Neither may import the other, because the two
ship separately, so the duplication is deliberate and
[`check_compliance_parity.py`](check_compliance_parity.py) is the control that makes it safe. It
compares the **specification** — constants, the `Finding` field set, the pattern classes, and the
`PIPELINE` stage list by name — and then the **behaviour** over a shared probe table, which is the
half that would break silently: two verdict ladders that rank `SKIPPED` differently produce reports
that sort differently while agreeing on every individual line, and a stage added to one copy only
is invisible to every other comparison here.

It exits **2, never 0, when the sibling is not in this tree**, because a comparison that did not
happen is not a parity result. Distributed on its own, that is the expected outcome and it says so.

`--self-test` proves the comparison can fail — a renamed constant, a swapped ranking, a changed
exit code — and also that two identical copies still come back clean, since a comparator that
reported "differs" for everything would otherwise pass. Two of its controls are about the gate
itself rather than the copies: that an absent sibling really returns 2 and not a pass, which is the
branch every recipient hits and was verified only by hand until 2026-08-22; and that repeatedly
loading a module leaves this process's own `stdout` usable, which is the fix that made the gate
legible at all. That control runs **first** and stops the run when it fails, because every control
after it loads a module too, and they would each fail inside the file they loaded — burying one
cause under tracebacks that name the wrong file.

The reason it exists rather than a note asking people to keep the copies in step: the cost-note
rule above was added to one copy on 2026-08-22 and had to be added to the other by hand.
*Keep these in sync* is not a control — it is the absence of one.
