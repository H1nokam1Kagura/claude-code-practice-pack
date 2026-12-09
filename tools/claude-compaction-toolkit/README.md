# claude-compaction-toolkit

Three small, stdlib-only hooks that help a Claude Code session survive compaction with its
instructions intact.

---

## The problem it solves

Compaction keeps the work: the task, the identifiers, the open items. What it tends to lose is the
text that governs *how* the work is done. A skill the session invoked an hour ago comes back as a
short stub, or not at all, and nothing in the session makes the model go and read the full file
again. The next few tool calls then run on a summary of the rules rather than the rules.

A reminder alone does not fix that. A reminder can be read and skipped, and nothing notices. So the
toolkit does two things: it tells the model exactly which files to re-read, and it holds side-effect
tools until those files have actually been read.

This describes behaviour observed in practice, not a documented contract. How compaction treats
skill text may change between Claude Code versions; re-check before relying on the description.

---

## What it does

| Script | When it runs | What it does |
|---|---|---|
| `precompact_snapshot.py` | just before compaction | Appends one JSON line to the compaction log: the session id, the trigger, the skills this session invoked (names and paths only, never message text), the context size going in, and a per-turn context-growth summary. Never prints, never blocks a compaction. |
| `postcompact_reanchor.py` | at session start after a compaction | Reads that line back for the same session, resolves each skill to its file, and adds a short context note naming the files to re-read in full. It restates no rule from them; it points at them. It then arms the read gate with the same files. |
| `readgate.py` | before each side-effect tool call, and after each `Read` | While the gate is armed, a side-effect call (shell, file edits, agents, skills, MCP tools) is denied with a message naming the files still to read. Read-only tools carry no hook at all, so the model can always read its way out. A `Read` that covers a listed file clears it; a file too large to read whole is satisfied by any successful read of it. |

The exact event names and matchers are in `examples/settings-hook-snippet.json`, and
`python install.py --print-only` prints the same block with real paths for your machine.

### The gate is built to fail open

A gate that can trap a session is worse than no gate, so every doubt resolves to *allow*:

- **Bounded in time and in denials.** An armed gate expires ten minutes after it was armed, and
  stops denying after a fixed number of denials, whatever state it is in.
- **Bounded in arms.** A session can be armed only a few times; after that, arming is refused.
- **Never on the wrong session.** A marker for another session, an unparseable marker, a transcript
  that is not the main session's, or any internal error: allow, and log the reason.
- **Never on a subagent.** A subagent's compaction is not re-anchored from the parent's snapshot,
  and a subagent's tool calls are never gated.
- **Missing files drop out.** A listed file that is missing or unreadable is removed from the list
  rather than blocking forever.
- **Cheap when unarmed.** With no marker present (the normal case) the hook lists one directory and
  exits without parsing its payload.
- **Optional.** If `readgate.py` is missing or broken, the re-anchor note is still printed; only the
  gate is lost.

The marker is updated under a lock with an atomic replace, so parallel reads do not lose coverage.

---

## Setup

```bash
python install.py
```

It copies the three hooks and this README into `<config>/hooks/claude-compaction-toolkit/` and
prints the hooks block to merge into your `settings.json`. It never edits your settings or deletes
anything. Options: `--print-only` to just see the block, `--python "<exe>"` to name the interpreter
the hooks should run under, `--dest "<dir>"` to install somewhere else (made absolute before use). A path
holding `$`, a backtick, `"` or `%` is refused: a shell would expand it inside the quoted command.

The hooks run as `python -I -S <script>`: isolated mode keeps the working directory and user site
packages off the import path, so a stray file in a project cannot shadow a module. The scripts are
pure stdlib, and `postcompact_reanchor.py` loads its two siblings by path, so keep the three in one
directory.

**Want the re-anchor note without the gate?** Merge only the two compaction hooks and leave out the
three `readgate.py` entries. The note still works; nothing is denied.

---

## Config

| Setting | Env var | Default |
|---|---|---|
| Config dir | `CLAUDE_CONFIG_DIR` | `~/.claude` |
| Compaction log | `CLAUDE_COMPACTION_LOG` | `<config>/logs/compactions.jsonl` |
| Turn-growth budget (tokens) | `CLAUDE_TURN_GROWTH_BUDGET` | 40000 |

The read gate keeps its markers in `<config>/state/` and logs every allow-with-a-reason to
`<config>/logs/readgate.log`. Skill names recorded without a path are resolved under
`<config>/skills/`, then `<config>/plugins/`, then `<config>/commands/`; a recorded path must lie
inside the config tree or it is ignored, because the log is a file anything can append to. The check is
lexical (`..` collapsed, links not followed): a junction or symlink you installed inside the tree is
trusted and may point elsewhere. Both logs rotate to `.1` past a size cap, and arm ledgers of sessions
idle for a week are removed.

---

## Tests

Plain `unittest`, run by naming the file:

```bash
python tests/test_compaction_reanchor.py
python tests/test_readgate.py
python tests/test_readgate_mutants.py
```

Every test builds its own throwaway config directory; none reads or writes your real one.
`test_readgate_mutants.py` applies a list of deliberate defects to a copy of `readgate.py` and
asserts the main suite catches each one, so a weakened test shows up as a surviving mutant. If a
mutant's pattern stops matching after a code change, re-point it at the new code; never delete it.
The wiring tests read `examples/settings-hook-snippet.json` and check the installer prints the same
matcher, so the example and the installer cannot drift apart.

---

## What it does not do

- It does not restore anything compaction dropped. It points at the files that hold the rules; the
  conversation itself is not recovered.
- It does not judge what the summary got wrong. Anything not in a skill file is out of its reach.
- It does not track work items or identifiers across a compaction; those survive compaction on
  their own far better than instructions do.

---

## Files in this bundle

| File | What |
|---|---|
| `install.py` | copies the hooks and prints the hooks block with real paths |
| `precompact_snapshot.py` | the pre-compaction snapshot |
| `postcompact_reanchor.py` | the post-compaction re-anchor note, and the gate's arming |
| `readgate.py` | the read gate |
| `examples/settings-hook-snippet.json` | the wiring, with placeholder paths |
| `tests/test_compaction_reanchor.py` | snapshot and re-anchor, including a missing or broken gate |
| `tests/test_readgate.py` | the gate: arming, coverage, every fail-open path, the wiring |
| `tests/test_readgate_mutants.py` | proves the gate suite catches each deliberate defect |
