# Credential containment — a specification

The claim this specification exists to make checkable: **an agentic coding tool has four distinct
surfaces at which a credential escapes, and a control at one of them says nothing about the other
three.**

Most practice writing on this subject covers one surface — usually the first — and reads as if it
covered all four. This document names them, states what is REQUIRED at each, and points at the
shipped artifact that implements it. Where nothing implements it, that is stated rather than
implied.

It is a specification, not advice: every requirement below is testable, and the conformance table
at the end says which of them this pack currently meets.

- [Scope](#scope)
- [The four surfaces](#the-four-surfaces)
- [Requirements](#requirements)
- [Conformance](#conformance)
- [What this specification does not cover](#what-this-specification-does-not-cover)

## Scope

**In scope.** A credential that exists legitimately — in a store, in the environment, in a CLI's
token cache — and reaches somewhere it should not: a command line, a log, a model's context window,
a file that gets committed, a document that gets sent.

**Out of scope, and deliberately.** Where a credential should *live*, how it is issued, rotated or
revoked, and what it is scoped to. Those are decisions for whoever owns the credential, and a
practice pack has no authority over them. This specification starts the moment a credential is in
reach of the tool and ends the moment it lands somewhere durable.

A note on vocabulary, because conflating these is the commonest way a gap survives review:

| Term | Means |
|------|-------|
| Secrets **management** | Where a credential lives and how it is issued, scoped, rotated and revoked. **Out of scope.** |
| Credential **containment** | Stopping a credential that already exists from reaching a place it should not. **This document.** |

## The four surfaces

Each is a separate place a value can escape, with its own moment of interception. They are ordered
by when they occur, and a control at one does not reach the next.

### S1 — Command construction

The agent assembles a command line and the harness is about to execute it. The credential is in
`argv`, and from there in shell history, in process listings, and in any log the command writes.

*Moment of interception:* before execution. In Claude Code this is a `PreToolUse` hook, which can
deny the call.

### S2 — File read

The agent reads a file that holds a credential — `.env`, a key file, a token cache. Nothing has
leaked yet, but the value is now in the context window and every later surface is downstream of it.

*Moment of interception:* before the read. In Claude Code this is a permission `deny` rule, and it
must cover **both** the file-reading tools and the shell commands that read the same path, because
they are different surfaces and a rule for one is not a rule for the other.

### S3 — Tool output returning to context

A command the guard correctly allowed returns output that happens to contain a credential — a
config dump, a verbose error, an API response, a CI log. Nothing was done wrong at S1 or S2. The
value is now in the context window, and the model may quote it into a reply.

*Moment of interception:* after execution, before the output is added to context. In Claude Code
this is a `PostToolUse` hook.

**This is the surface most often missed**, and the reason is structural: S1 and S2 are about
what the agent *does*, which is easy to reason about, and S3 is about what the world *returns*,
which is not.

### S4 — Durable artifacts

The credential reaches something that outlives the session: a transcript, a memory or notes file, a
handoff document, a committed file, a deliverable sent to somebody else.

*Moment of interception:* a scan, run on a schedule or as a gate. There is no hook here, because
the writes are ordinary file writes and commits.

## Requirements

Keywords are RFC 2119. Each requirement is stated so that a reader can tell by inspection whether an
implementation meets it.

### R1 — One classifier (S1–S4)

There MUST be exactly one secret-classification implementation reachable by every control, and
controls MUST NOT carry private pattern lists.

*Rationale.* Two pattern lists drift, and they drift silently in the direction that matters: the
control with the older list keeps reporting clean. Where two implementations are genuinely
unavoidable — a hook that must run in the shell's own language, say — they MUST be held to one
another by a parity check that fails on divergence.

### R2 — Every pattern carries a worked example and a counter-example (S1–S4)

Every class in the classifier MUST carry an example it matches and a counter-example it must not,
and both MUST be asserted on every run, not only in a self-test.

*Rationale.* A pattern that has stopped matching finds nothing, reports nothing, and is
indistinguishable from a clean scan. The counter-example is the half that bites in practice: a class
widened to catch one more case starts redacting a placeholder, a version string or a git SHA, and
the output becomes unreadable rather than unsafe — so people turn it off.

### R3 — Classification MUST NOT return the value (S1–S4)

A function that reports which classes are present MUST return class names only. A finding, a log
line or an error message about a credential MUST NOT contain it.

*Rationale.* The commonest way a leak-detector leaks is by reporting what it found.

### R4 — Output redaction is a chokepoint, not a call site (S3, S4)

Everything printed, serialised or returned to context MUST pass through one redaction function.
Redaction MUST NOT be applied by each call site remembering to apply it.

*Rationale.* A rule that depends on remembering to apply it is not a rule. One forgotten call site
is a leak with a clean audit trail.

### R5 — Redaction preserves the finding and destroys the value (S3, S4)

Redaction MUST replace the value with an opaque class marker and SHOULD preserve the surrounding
structure — for a named assignment, the variable name is the useful half and MUST survive.

*Rationale.* Redaction that destroys the context makes the output useless, and useless output gets
switched off. `DB_PASSWORD=<redacted:assigned-secret>` is actionable; `<redacted>` is not.

### R6 — A control that could not run MUST NOT report clean (S1–S4)

Every control MUST distinguish *passed*, *failed*, *ran and measured nothing*, and *did not run*.
A missing dependency, an unreadable path or an unparseable input MUST NOT produce a clean result.

*Rationale.* An empty finding set is what a clean scan produces, and also what a broken extractor
produces.

### R7 — The environment is declared, never literal (S1, S2)

Credentials MUST reach the tool by reference — an environment variable populated from a store, or a
CLI's own token cache. A literal credential MUST NOT appear in a settings file, a hook definition,
a committed script, or a command line.

*Rationale.* A settings file is committed, synced and copied between machines far more readily than
anyone expects, and a literal in one is a credential with no expiry and no audit.

### R8 — Denials MUST cover the shell equivalent (S2)

A rule denying a path to the file-reading tools MUST be accompanied by rules denying the shell
commands that read the same path, unless the harness is *verified* to map one to the other.

*Rationale.* This mapping is harness behaviour, it is not documented as a contract, and it has
changed at least once. A claim about it MUST carry the version and date it was checked.

### R9 — The scan of durable artifacts is a gate, not a report (S4)

The artifact scan MUST have an exit contract, and a non-zero exit MUST be capable of failing a
pipeline. A scan whose only output is a report will be read once.

## Conformance

What this pack implements, measured 2026-09-25. **A row marked *not implemented* is a gap, stated
so a reader can close it rather than assume it is covered.**

| Req | Surface | Implemented by | Status |
|-----|---------|----------------|--------|
| R1 | S1–S4 | `tools/claude-compliance-toolkit/findings.py` — the single classifier. The two `PreToolUse` guards are the permitted exception and are held together by `tools/claude-permission-toolkit/check_guard_parity.py` | **Met** |
| R2 | S1–S4 | `secret-class-controls.json`, asserted by `scan_session.py --self-test` on every run | **Met** |
| R3 | S1–S4 | `classify()` returns class names only | **Met** |
| R4 | S3, S4 | `redact_output.py` for shell-style tool output (`stdout`/`stderr`); `redact_finding()` for compliance findings. Output of other shapes (file reads, fetched pages, most MCP results) is not redacted at S3 | **Partly met** |
| R5 | S3, S4 | `redact()` — `assigned-secret` preserves the variable name | **Met** |
| R6 | S1–S4 | Exit contract 0/1/2 across every gate in this pack; `redact_output.py` fails closed on unparseable input | **Met** |
| R7 | S1, S2 | `settings.snippet.json` declares the environment by reference and carries no literal | **Met** |
| R8 | S2 | `tools/claude-permission-toolkit/settings.template.json` pairs each `Read`/`Edit` deny with its shell equivalents | **Met** |
| R9 | S4 | `scan_session.py` | **Met** |

Surface coverage, which is the question this specification was written to make answerable:

| Surface | Control | Shipped |
|---------|---------|---------|
| S1 command construction | `PreToolUse` guard, two implementations in parity | Yes — `tools/claude-permission-toolkit/` |
| S2 file read | permission floor, tool rules paired with shell rules | Yes — `tools/claude-permission-toolkit/settings.template.json` |
| S3 tool output → context | `PostToolUse` redaction hook | Partly — `redact_output.py`, shell-style output only |
| S4 durable artifacts | artifact scan with an exit contract | Yes — `scan_session.py` |

## What this specification does not cover

Stated rather than left to be discovered:

- **Secrets management.** See *Scope*. Where a credential lives, how it is issued, scoped, rotated
  and revoked is out of scope and nothing here should be read as guidance on it
- **Pipe-to-shell.** `curl … | sh` and `iwr … | iex` pass every control here. The `PreToolUse`
  guards say so in their own headers. The remote content is never inspected
- **Encoded and split credentials.** A value that is base64-encoded, concatenated from parts, or
  assembled at runtime defeats pattern classification. This is a known and accepted limit of the
  technique, not an oversight to be fixed by widening patterns
- **A credential the model was told in prose.** If a user types a token into the conversation, S3
  and S4 controls will redact it where it is written out, but it is in the context window and no
  control here removes it from there
- **The model's own reasoning.** Nothing intercepts what the model has read; the controls act on
  what crosses a boundary
- **Verifying that an installed hook fires.** The tests prove a hook is installed and that its
  command parses. That it is invoked needs a live session, and no gate here can assert it
