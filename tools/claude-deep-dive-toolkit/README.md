# claude-deep-dive-toolkit

**Run the cheap checks that would settle a question before handing it to the user.** A skill that
carries the procedure, and an optional hook that lints the moment a decision is about to be handed
over.

The failure this exists for is quiet and expensive: an agent writes "this needs a human" when the
real cause is that the analysis was unfinished. The question reaches the user, the user cannot
answer it any better than a query could, and the work waits on a decision nobody had to make. A
stream of engineering-internal questions also reads, to someone who did not watch the work, as
noise.

| Part | What it is | Fires when |
|---|---|---|
| [`skills/deep-dive/SKILL.md`](skills/deep-dive/SKILL.md) | The procedure: frame, enumerate the opens, check what settles them, test the premise, classify what is left, report | `/deep-dive <topic>`, or self-invoked before any decision goes to the user (gate mode) |
| [`deep_dive_gate.py`](deep_dive_gate.py) | A stdlib-only hook that lints outgoing questions and final messages | Each wired hook event, before the question or the stop takes effect |
| [`settings-hook-snippet.json`](settings-hook-snippet.json) | The wiring, to merge by hand | -- |
| [`test_deep_dive_gate.py`](test_deep_dive_gate.py) | The hook's suite, stdlib `unittest` | You run it, and CI does |
| [`probes.json`](probes.json) | Triggering probes for the skill, for `../claude-authoring-toolkit/eval_skills.py` | You run it |

---

## The rule the hook enforces

A question may reach the user only when it is one of six kinds, and each question carries its own
line saying which and why:

```text
human-shaped: <design|trajectory|spend|irreversible|external|human-reserved> -- <why no analysis settles it>
```

- **design** -- a change to what the system *is* versus the agreed plan, not an implementation
  choice inside it
- **trajectory** -- a change to the direction of the build versus the plan or vision
- **spend** -- only spend whose stated worst case exceeds the approved total; spend inside it is
  the session's to decide
- **irreversible** / **external** -- an act that cannot be undone, or sharing outside the
  project, beyond what was already authorised
- **human-reserved** -- an artefact the rules reserve to a person, such as a signature

Everything else -- anything a measurement, the code, the plan, a prior ruling or a query settles,
and the choice among git, PR and CI mechanics -- is decided by the agent, recorded, and reported as
an outcome. Deciding is not authorising: a merge, force-push, deploy or other irreversible or
external act is carried out only with the user's explicit go-ahead for that act, asked as a bare
yes/no. The separator may be an em dash, an en dash, a hyphen or a colon, followed by a reason (a
separator alone does not count); the class is case-insensitive.

## Install

1. Copy `skills/deep-dive/` into your skills directory (for a personal install,
   `~/.claude/skills/deep-dive/`). The skill works without the hook.
2. Optionally, copy `deep_dive_gate.py` somewhere stable and merge the three blocks of
   [`settings-hook-snippet.json`](settings-hook-snippet.json) into the `hooks` object of your
   settings file, replacing the placeholder path. Nothing here edits your configuration for you:
   a hook wired to the wrong path fails silently, so the merge is yours to read and make.
3. Open a new session. Settings are read at startup.

Then run the suite where you installed it, to prove the copy is the one that was tested:

```bash
python test_deep_dive_gate.py
```

## What each mode does

| Mode | Wire it to | Effect |
|---|---|---|
| `ask` | `PreToolUse` on `AskUserQuestion` | Denies the question call unless **every** question carries its own valid line, in its text or in an option's description. Judged on content: a re-ask without the line is denied again, and a first ask with it passes the first time |
| `stop` | `Stop` | Blocks once when the final message hands the user a decision with fewer valid lines than questions, or any invalid one. It **counts** lines; it cannot tell which question a line sits under (the `ask` mode checks per question), and lines in a fenced code block or a blockquote are examples that never count. A rewrite after that block that still falls short, keeps a git/PR mechanics choice, or asks about spend with no worst case is blocked **once more**, and then the next stop passes -- one shared re-block budget per session. A block is emitted only after its ownership record is written, so the hook never blocks two continuations in a row |
| `endrun` | `SubagentStop` (and `Stop` in a headless run) | Nobody on the loop can answer, so the final message must be a settled outcome or carry exactly one `ESCALATE: <question> \| default: <...> \| evidence: <...>` line for whoever launched it |

Two narrowing rules keep the `stop` mode from firing on reports. Phrases other than the two
unambiguous request forms ("should I proceed", "do you want me to") count only in the final
paragraph, where a hand-over sits; and quoted spans, blockquotes, third-party report lines ("Lane B
needs you to have merged #12; nothing to do") and negations ("nothing here needs you") are removed
before matching. A negation removes only itself and a short object phrase, never a request later in
the same sentence -- "nothing here needs you, but should I merge?" still blocks.

A run counts as headless only when **both** `DEEP_DIVE_HEADLESS=1` (set by whatever launches the run)
and a `CLAUDE_CODE_ENTRYPOINT` starting with `sdk` are present. Either one alone can leak into an
interactive window, and a false "headless" would switch the interactive gate off.

## Fail-open, and how it is tested

**A broken gate must never wedge a session.** `main()` catches every exception and exits 0 with no
output, which lets the action through. Anything that fails before `main()` runs -- a syntax error,
a missing interpreter -- exits non-zero, and the harness documents that a hook that fails or times
out does not block on most events, unless the hook entry sets `onFailure` to block. Do not set that
for this hook.

`TestFailOpen` and `TestEndToEnd` in the suite assert it in both polarities: a positive control
proves `main()` does block a hand-over, then an exception injected into the matcher, the transcript
reader, the classification counter or a whole mode handler yields exit 0 and empty output; so do an
unwritable state directory (on every blocking path, first stop and repeated continuations alike:
a block whose record cannot be written is not emitted), malformed payloads, a non-dict payload, an
unknown mode, and garbage bytes on the real hook's stdin.

The harness also overrides a run of consecutive Stop-hook continuations on its own; the gate does
not rely on that, and bounds itself first.

## The optional classifier plug

The lint cannot always tell a *report* of a ruling ("I recorded your go-ahead") from a *request* for
one. For that ambiguous case only, you may plug in a classifier of your own. The default is no
classifier: the deterministic lint decides alone.

| Variable | Meaning |
|---|---|
| `DEEP_DIVE_CLASSIFIER_CMD` | A JSON argv list, e.g. `["python", "/path/to/adapter.py"]`. The adapter reads `{"tail": "<last 15 lines>"}` on stdin and prints `{"p_ask": <0..1>}` as its last stdout line |
| `DEEP_DIVE_CLASSIFIER_TIMEOUT_S` | Its budget. May only lower the built-in cap, which stays at most half the shipped Stop timeout (a test checks the pair) |
| `DEEP_DIVE_CLASSIFIER_PASS_BELOW` | The cut: `p_ask` strictly below it turns the block into a pass. Clamped to `[0, 0.5]`. The default is a conservative starting point, not a calibrated value -- freeze your own cut on a labelled set of your own messages before you rely on an adapter |

Three properties bound it, each asserted by a test:

- **It is consulted only for an ambiguous positive** -- never for an unambiguous request form, a
  mechanics choice, or a question or imperative to the reader in the final paragraph.
- **It can only turn a block into a pass. It is never a reason to block.** A lint miss stays a pass
  whatever it says.
- **Any failure is no opinion.** Unset, missing, over budget, a non-zero exit, unparseable output or
  an out-of-range value all leave the lint's verdict standing, so the gate is never weaker than the
  lint alone.

The hook holds no credentials and calls no service; whatever the adapter calls is the adapter's
business and its risk.

## Other knobs

- `DEEP_DIVE_GATE_STATE` -- where the per-session block records live. Default
  `~/.claude/hooks/.deep-dive-gate`. The gate's own files there older than a day are deleted
  whenever it writes state, so the folder does not grow with the number of sessions.
- `DEEP_DIVE_GATE_LOG` -- opt-in decision log. One JSON line per non-silent decision: mode, verdict,
  the matched phrase (at most 120 characters) and the session id. Never the message text. Past
  1 MiB it is renamed to `<name>.1` (replacing the previous one) and a new file starts, so it stays
  at about 2 MiB.
- Wiring: keep the script path in double quotes as the snippet has it. The command runs through a
  shell, which splits an unquoted path at its spaces and the gate silently stops running. For an
  interpreter path with spaces, use the hook's exec form (`command` plus an `args` list), which runs
  no shell.

## What it does not do

- **It is a wording lint.** It catches the wording of a handed-over decision. It cannot prove that
  analysis ran, that a worst case was actually computed, or that an act was authorised, and passing
  it confers no authority. The skill carries the discipline; the hook only catches the moment.
- **It reads the chat, not files.** A decision written to a state file or a queue is outside its
  reach; the skill's gate-mode step on queued decisions covers that by procedure only.
- **It does not test that the hook fires in a live session.** The suite proves the logic and that
  the shipped wiring names the right modes; whether the tool invokes it as wired needs a real
  session. Treat that as unmeasured until you have watched it deny one question.
- **It is English-only and pattern-based.** Expect false blocks on unusual phrasing and misses on
  novel hand-over forms; the suite records the probes it was tuned against, and the narrowing rules
  above exist because each earlier version blocked real reports.

The hook-event behaviour this page relies on is pinned in
[`../claude-dev-practice/VERIFIED-AGAINST.md`](../claude-dev-practice/VERIFIED-AGAINST.md).
