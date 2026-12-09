# skill2env_vendor -- vendored parts of NVlabs/Skill2Env

Pinned to
[NVlabs/Skill2Env at commit 9beb0b6](https://github.com/NVlabs/Skill2Env/tree/9beb0b64a70290f862c8374bbef21f2ac88992ab),
Apache-2.0. The full manifest, the hashes and the not-vendored list are in `UPSTREAM.json`.

## Why this is here

Skill2Env compiles a `SKILL.md` into an executable, automatically graded task. Its pipeline is
not adopted -- that is hard-wired to one coding CLI and nested containers. What is taken is the
part that answers the question every harness in this toolkit runs into: **where do good eval
cases come from.** They are limited by case supply, not by grading.

## What is here

| Path | Status | What it gives |
|---|---|---|
| `upstream/prompts.py` | verbatim | The planner brief: per workflow a skill teaches, a scenario, an initial world, **planted defects**, a difficulty source, a solution sketch and a **verifier strategy**. The creator brief's **freeze boundary** -- write and challenge the verifier, freeze it, only then write the reference -- and its verifier-pattern catalogue. |
| `upstream/axes.py` | verbatim | Open vocabulary of archetypes, verifier patterns and personas, plus sampling. Stdlib only. |
| `upstream/models.py` | verbatim | The `SkillBundle`, `Workflow` and `CreatorResult` contracts the prompts consume. |
| `upstream/validation.py` | reference only | Does not import (it needs upstream's task-config module and third-party packages that were deliberately not vendored). Kept so the derivation of `adapted/gates.py` can be read against its source. |
| `upstream/LICENSE` | verbatim | Apache-2.0, as section 4(a) requires. Upstream ships no NOTICE file. |
| `adapted/gates.py` | **modified** | `acceptance_gate()` -- admit a case only if the reference answer scores 1 everywhere **and a do-nothing answer scores 0**. `scan_for_leaks()` -- answer or grader material visible to the solver. The changes from upstream are listed in the file header. |
| `adapted/prompts_local.py` | **modified** | The two-call case briefs the case compiler uses: fixtures and checks first, frozen and hashed, then answers written against checks that can no longer change. The changes are listed in its header. |
| `check_vendor.py` | this toolkit's | Drift check (sha256 against `UPSTREAM.json`), an import and planner-brief smoke test, and gate tests. `--self-test` proves the drift check fails on a one-byte change. |

`upstream/__init__.py` is this toolkit's, not upstream's -- it only makes the verbatim modules
importable as a package. It is not hashed, and says so on its face.

## Rules

- **Never edit `upstream/`.** The drift check fails, by design. Changes go in `adapted/`, with a
  header naming the upstream file, the commit, and every change (Apache-2.0 section 4(b)).
- **Line endings are pinned** by `.gitattributes` (`-text`). With `core.autocrlf=true` a Windows
  checkout would otherwise rewrite the bytes and fail the check with nothing wrong.
- **Never vendor upstream's bundled third-party skills** -- they carry their own licences.

## Re-vendoring

1. Pick the new upstream commit, and download the same files from it.
2. Confirm each matches upstream's git blob: `git hash-object --no-filters <file>` against the blob
   id the forge reports for that path at that commit.
3. Update `commit`, `git_blob` and `sha256` in `UPSTREAM.json`; re-derive `adapted/gates.py` if
   `validation.py` changed; run `python check_vendor.py` and `python check_vendor.py --self-test`.

## Known limitations of the verbatim upstream reference

`upstream/validation.py` is reference only: it is not imported or run by this toolkit, and it is
kept byte-identical so the drift check can hold it to upstream. A review of it found limitations
that matter only to anyone tempted to run it directly:

- its privileged-material check reads only literal `COPY`/`ADD` operands, so a `COPY .` build
  context holding verifier material is not caught;
- it exempts every file named `task.toml` from the provenance scan, not just the root digest field;
- its reward helpers drop non-numeric leaves and accept negative ones, so a malformed or
  cancelling reward can pass; and its text scan treats an undecodable file as "no match" and keeps
  a fixed 256-character overlap.

The Harbor/Dockerfile/`task.toml` checks are not carried into `adapted/gates.py` at all. The reward
and scan helpers ARE, and there they are corrected: every reward leaf must be a finite number in
[0, 1], the do-nothing answer must score 0 on every leaf, files are scanned as bytes with an overlap
the length of the longest token, and an unreadable file or a link is reported, never certified
clean. The changes are listed in that file's header.

## Not solved by any of this

Whether a generated case **faithfully captures what the skill author meant**. The oracle and
do-nothing gates prove a case is solvable and non-trivial, not that it tests the right thing.
Fidelity has to be measured against ground truth the skill's author did not write -- human
rulings on real output, catches from human review -- and nothing in this directory supplies it.
