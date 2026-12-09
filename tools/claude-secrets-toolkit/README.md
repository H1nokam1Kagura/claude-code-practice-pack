# `tools/claude-secrets-toolkit/` — credential containment

Stopping a credential that already exists from reaching a place it should not: a command line, a
model's context window, a committed file, a document you send.

**Not secrets management.** Where a credential lives, and how it is issued, scoped, rotated and
revoked, is out of scope and nothing here should be read as guidance on it. That boundary is drawn
deliberately in [`SPEC.md`](SPEC.md) rather than left for a reader to discover.

| File | What it is |
|------|------------|
| [`SPEC.md`](SPEC.md) | The specification. Four surfaces, nine requirements, and a conformance table saying which this pack meets. |
| [`redact_output.py`](redact_output.py) | A `PostToolUse` hook. Rewrites tool output before the model sees it — surface S3, for output that has `stdout`/`stderr` fields only. |
| [`scan_session.py`](scan_session.py) | A gate over transcripts, memory files and deliverables — surface S4. |
| [`secret-class-controls.json`](secret-class-controls.json) | A worked example and a counter-example for every class, asserted on every run. |
| [`settings.snippet.json`](settings.snippet.json) | The wiring to merge into your settings. Nothing installs itself. |
| `_classifier.py` | Internal. Resolves the one shared classifier for the two controls above. |

```bash
python tools/claude-secrets-toolkit/redact_output.py --self-test   # prove the hook fails closed
python tools/claude-secrets-toolkit/scan_session.py --self-test    # prove the gate can fail
python tools/claude-secrets-toolkit/scan_session.py PATH...        # scan something
```

## The one thing to take from this

**Four surfaces, and a control at one says nothing about the other three.**

| | Surface | Intercepted | Control |
|---|---|---|---|
| S1 | The command about to run | before execution | `PreToolUse` guard — `tools/claude-permission-toolkit/` |
| S2 | The file about to be read | before the read | permission floor — `tools/claude-permission-toolkit/` |
| S3 | The output coming back | before it reaches context | `redact_output.py` (shell-style output only) |
| S4 | What outlives the session | on a scan | `scan_session.py` |

Most writing on this subject covers S1 and reads as though it covered all four. S3 is the one
that gets missed, and the reason is structural: S1 and S2 are about what the agent *does*, which is
easy to reason about, and S3 is about what the world *returns*, which is not. A command that was
correctly allowed prints a config dump or a verbose error, and the credential is in the context
window with every guard reporting clean.

## It carries no patterns of its own

Both controls classify with `tools/claude-compliance-toolkit/findings.py` — fifteen classes, already
written and already tested. This toolkit adds none.

That is `SPEC.md` R1 and it is the most load-bearing decision here. A scanner with a private pattern
list is a second source of truth about what a credential looks like, and two lists drift in the
direction that hides the failure: the copy with the older list keeps reporting clean. So if the
classifier is absent — a single-toolkit distribution, say — both controls report **SKIPPED** with
the reason named. Never clean.

The one permitted exception is the `PreToolUse` guard, which exists twice because it must run in
the shell's own language. Those two are held to each other by `check_guard_parity.py`, and the
parity check fails when they diverge.

## The controls are proved before the instrument is used

`secret-class-controls.json` carries, for every class, an example it must match and a
counter-example it must **not**. Both are asserted on every run, not only in `--self-test`.

The example half is obvious once stated: a pattern that has stopped matching finds nothing, reports
nothing, and produces exactly the output a clean tree produces. The counter-example half is the one
that bites in practice — a class widened to catch one more real credential starts matching a
placeholder or a short SHA, the output fills with noise, and somebody turns the control off. A
redactor nobody runs is worth less than no redactor, because it is also believed.

Checked in both directions: a class in the classifier with no control here is *unproved*, and a
control for a class the classifier no longer has is *stale*. Either fails the run before a single
file is read.

**Known and accepted:** `high-entropy-hex` matches a full 40-character git SHA. A git SHA and a hex
API key are the same string shape and nothing in the text distinguishes them. Recorded rather than
fixed by narrowing, because a narrower rule misses real hex credentials and this false positive is
cheap to read past.

## What the hook can and cannot do

Worth being precise, because the difference decides whether the control is worth anything.

- **It can rewrite the output before the model processes it.** `PostToolUse` supports
  `hookSpecificOutput.updatedToolOutput`, which replaces the tool's output before it is sent to the
  model, for built-in tools as well as MCP tools, provided the replacement keeps the tool's own
  output shape. This is redaction in flight, not a warning after the fact. The older
  `updatedMCPToolOutput` is honoured for MCP tools only, and a field the harness does not recognise
  is ignored without an error, so the field name is load-bearing. *(Claude Code hooks reference,
  read 2026-12-09 — registered in `tools/claude-dev-practice/VERIFIED-AGAINST.md`, because that is a
  claim about harness behaviour and those go stale without announcing it.)*
- **It screens only `stdout` and `stderr`.** That is the shell-command output shape. Output with
  neither field — a file the session read, a fetched page, most MCP results — passes through
  **unscreened**, and the hook exits 0 in silence just as it does for clean output. S3 is covered
  for shell output only; for everything else, S4 is the only control that sees the value.
- **It cannot stop the command from having run.** Whatever the credential reached on the way — a
  log, a shell history, a remote service — it reached before the hook was called. Blocking belongs
  at S1.
- **It cannot scrub what is already on disk.** The transcript is written by the harness. **That is
  why S4 exists**: a credential redacted at S3 may still be sitting in a transcript, and treating
  the hook as sufficient is the mistake the specification is arranged to prevent.

It fails closed in a way that suits a hook which cannot block. A redactor that could not run must
not exit 0 in silence, because exit 0 with no rewrite is indistinguishable from *ran, found
nothing*. So every path that could not classify exits 2 with the reason on stderr, which the
harness surfaces to the model. The output still gets through — the hook has no power to stop it —
but nobody is told it was screened when it was not.

## Never the value

Findings are a path, a line number and a **class name**. There is no flag that prints the raw
value, and `--show-redacted` prints the line with every recognised value replaced by its class
marker, which is the most a reader can safely be given.

This is `SPEC.md` R3, and it is not a nicety. The commonest way a leak-detector leaks is by
reporting what it found — into a CI log that is more widely readable than the file it was scanning.

## Exit contract

`scan_session.py`, the same contract every gate in this pack uses:

| Exit | Meaning |
|------|---------|
| `0` | The scan ran, read something, and found nothing. |
| `1` | Credentials found, **or** the scan measured nothing (INCONCLUSIVE), **or** a named path does not exist (INCOMPLETE — reported as NOT SCANNED), **or** the class controls failed. |
| `2` | The scan was not run and could not be — no classifier, no readable path. SKIPPED, never a pass. |

A default artifact root that does not exist on the machine is listed as NOT SCANNED in the report,
so the scope a PASS covers is always visible. Lines of any length are scanned; very long ones (a
transcript entry often is) are classified in overlapping chunks, never skipped.

INCONCLUSIVE shares its code with FAIL deliberately. An empty finding set is what a clean scan
produces and also what a broken extractor produces; they must not share an outcome with success.

`redact_output.py` uses the *harness's* codes instead, because a hook is read differently from a
gate: `0` means it ran (silence means screened-and-clean), and `2` means it could not do its job.
`2` is never used to mean *found something* — a finding is a successful run that rewrites, and
conflating the two would make a broken hook look like a busy one.

## What this does not cover

- **Pipe-to-shell.** `curl … | sh` and `iwr … | iex` pass every control here. The remote content is
  never inspected
- **Encoded or split credentials.** A value that is base64-wrapped, concatenated from parts, or
  assembled at runtime defeats pattern classification. A known limit of the technique, not an
  oversight to be fixed by widening patterns
- **A credential typed into the conversation.** S3 and S4 redact it where it is written out, but it
  is in the context window and nothing here removes it from there
- **Proof that the hook fires.** The tests prove it is installed and that its command parses. That
  the harness invokes it needs a live session, and no gate here can assert it
