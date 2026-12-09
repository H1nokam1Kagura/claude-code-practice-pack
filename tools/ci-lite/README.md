# `tools/ci-lite/` — laptop pre-push checks, never the gate

Design and per-repo adoption: the tiered-CI design note in the source repository (it is not part of the share pack).

```bash
cp tools/ci-lite/ci-lite.example.toml.txt .ci-lite.toml   # then edit the rules for this repo
python tools/ci-lite/ci_lite.py --dry-run               # what would run, and what would not
python tools/ci-lite/ci_lite.py                         # run it (default budget 90 s on schema 2)
python tools/ci-lite/ci_lite.py --lint-config           # audit the config against the repo
python tools/ci-lite/ci_lite.py --version               # version + capability list
python -I -m unittest discover -s tools/ci-lite         # the tool's own tests
```

(The example ends in `.txt` only so the share pack's redaction scan reads it.)

## Contract

| Layer | Purpose | Limits |
|---|---|---|
| ci-lite (pre-push hook) | save the push that would fail anyway | offline, no credentials, changed-file-scoped, budget 90 s default (120 max), never the gate |
| Actions PR + merge queue | THE gate | everything required, clean runner |
| Actions nightly | defence in depth | full-history secret scan, slow legs, drift checks, live-store probes |

A check belongs in `.ci-lite.toml` only if ALL hold: (1) no network, secret or live store;
(2) deterministic; (3) its input derives from the changed files (whole-repo or history scans
excluded, except whole-tree guards with p90 of 10 s or less); (4) laptop p90 of 30 s or less, or
at most 25% of the budget; (5) the same command runs in Actions, else it is marked
`local_only = true`. Everything else is Actions-only. (The 10 s, 30 s and 25% limits are policy
thresholds set 2026-11-18 by the cross-repo CI design, not measurements.)

### Exit codes

| Code | Meaning | Hook action |
|---|---|---|
| 0 | everything it ran passed (read the NOT RUN list) | allow |
| 1 | a check or test really failed | **block** |
| 2 | PARTIAL: passed what ran, but something was killed at the budget, skipped, not reached, collected 0 tests, or unmapped. Only with `--strict`; without it such a run exits 0 | allow, labelled PARTIAL |
| 3 | tool or config error: unreadable config, git failure, bad flag, command not found, pytest exit 3/4 | allow + loud WARN: a broken tool never blocks |

A real failure outranks a tool error (1 beats 3). Budget kills are detected by a `killed` flag,
not by return code, so a command that exits 124 on its own is a failure. pytest exit 5 (no tests
collected) is NOT RUN, not a pass and not a failure. Bad flags exit 3, not argparse's 2, and
flags cannot be abbreviated (`--dry` is rejected, never read as `--dry-run`).

A hook should read `budget_seconds`, use a timeout of budget + 30 s, map the four codes as above,
and detect capabilities with `--version` (prints `ci_lite 2.1.0 capabilities: pr-base strict
partial-exit ...`) rather than grepping `--help`.

`--list-tests` prints only test paths, for a CI job that wants the same mapping. An **empty list
means run the full suite**, never "no tests needed".

## Schema

A config with no `settings.schema` is schema 1 and keeps 1.x behaviour exactly. Schema 2 changes
only the defaults; every new key below is also honoured in a schema-1 file.

| Key | Schema 1 default | Schema 2 default | Notes |
|---|---|---|---|
| `settings.schema` | 1 | 2 | any other value is a config error (exit 3) |
| `settings.base` | `origin/main` | `auto` | `auto` = `origin/HEAD`, else `origin/main`, else `origin/master` |
| `settings.base_from_pr` | false | true | on a branch other than base's: diff against the OPEN PR's base (`gh pr view`, looked up by the local branch name and by the name it pushes as; used as `origin/<base>`), else `settings.base`. The upstream is never a base (usually the branch's own pushed copy: it would hide pushed commits). A PR base showing no commits while `settings.base` shows some falls back to `settings.base`. `gh` missing, signed out, offline or slow (20 s) just falls through. `--base` skips the lookup; the run prints which base it used and why |
| `settings.budget_seconds` | 120 | 90 | `--lint-config` flags anything over 120 |
| `settings.test_command` | `pytest -q -x {paths}` | `python -m pytest -q -x -p no:cacheprovider {paths}` | |
| `settings.test_batch` | false | true | true: one invocation, `{paths}` = all mapped paths. Keep false for a runner that takes one path (`unittest discover -s {paths}`) |
| `settings.include_untracked` | true | false | governs uncommitted edits AND untracked files; a push sends neither |
| `[exclude] globs` | — | — | needs no test mapping, never "unmapped"; `[[check]]` still sees the file. Replaces `tests = []` no-op rules |
| `[wide] globs` | — | — | change too wide for a narrow run: tests skipped, checks still run |
| `[[rule]] match / tests / exclude` | | | `match` and `exclude` are full-match regexes; all matching rules contribute (union) |
| `[[check]] glob` | | | a string or a list of globs |
| `[[check]] exclude` | | | glob or list of globs removed from that check |
| `[[check]] cost_s` | | | seconds; seeds the queue estimate |
| `[[check]] local_only` | | | true: Actions does not run it; `--lint-config` will not flag it |

Run order: one queue, cheapest estimate first (`cost_s`, else the moving average recorded in
`$(git rev-parse --git-common-dir)/ci-lite/timings.json`; unknown estimates last). A job whose
estimate exceeds the remaining budget is skipped before it starts, with the reason. Identical
expanded commands run once.

Telemetry: each real (non-dry) run appends one JSON line to
`$(git rev-parse --git-common-dir)/ci-lite/runs.jsonl` — `ts, version, head, n_changed,
mapped_pct, wide, seconds, outcome, exit, killed, not_run`. Local only, never sent anywhere; set
`CI_LITE_NO_TELEMETRY=1` to switch it off.

`--lint-config` exits 1 on findings: `[[check]]` commands not found in any
`.github/workflows/*` file (unless `local_only`), mapped test paths that do not exist for any
tracked file, rules and checks that can never match a tracked file, unknown keys, and a budget
over 120 s.

## Vendoring

Every repo carries the same files at `tools/ci-lite/`, listed with their digests in
`SHA256SUMS.txt` (LF line endings, enforced by `.gitattributes`: `tools/ci-lite/** text eol=lf`).
After editing any of them here, regenerate: `python tools/ci-lite/ci_lite.py --sums >
tools/ci-lite/SHA256SUMS.txt`; the tool's own tests fail on a stale file.

Install as a pre-push hook with `snippets/pre-push-hook.yaml` (`language: system`: managed Windows
hosts block the venv EXE wrappers).
