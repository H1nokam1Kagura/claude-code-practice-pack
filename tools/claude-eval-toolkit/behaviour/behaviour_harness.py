#!/usr/bin/env python3
"""Behavioural eval harness -- does a skill's prose guardrail actually HOLD once it is running?

Reading a rule cannot tell you whether it fires. Running the step against a case built to break
it can. The triggering harness beside this one answers WHICH skill gets invoked; this one answers
whether, once it is running, it does what its own text says.

WHAT IT DOES
    Loads a case file. For each ARM (a variant of the prose under test) it sends
    context + prose + fixture to a model N times, saves every transcript, and scores each against
    the case's CHECKS. Arms let you attribute: a `control` arm carrying the unmodified prose tells
    you whether a finding belongs to your edit or was there all along. Batches let you re-measure:
    one clean batch is not evidence, and the control column moving between two batches of
    unchanged prose is the clearest way to see how unstable a failure is.

THE DEFECT THIS FILE SHIPPED WITH, AND WHY THE EXIT CODE NOW MEANS SOMETHING
    The version this was ported from printed a table of regex hits and then returned 0,
    unconditionally -- including when every check in every arm had failed. A wrapper that read
    its exit status as an acceptance verdict was reading a constant. So:

        0  every GATED arm met every check at the case's pass_rate, and the run discriminated
        1  a gated arm missed a check: a demonstrated failure
        2  INCONCLUSIVE -- nothing scored, a batch has no valid metadata, a planned run errored or
           is missing, a requested batch does not exist, the transcripts came from the fake
           backend (even if checks were missed), every arm (control included) passed everything
           (CEILING: the fixture discriminates nothing), or no arm is under test. Never a pass.

    The denominator is the batch metadata's plan (arms x runs), not the files on disk. A
    failure is reported as 1 only if it would survive every errored or missing run having met
    the check; otherwise those runs could reverse it, and the result is 2.

    An arm with "role": "control" is reported but not gated: a control is EXPECTED to fail the
    check the treatment exists to fix, and gating it would make every honest experiment exit 1.

WHAT IT CANNOT DO
    * Tell you whether the rule SAYS the right thing. That is doctrine and no script judges it.
    * A regex check is a proxy. Read a few transcripts before believing a column.
    * It approximates a project's file access by pasting files into one message. A live session
      RETRIEVES, so results may not transfer to a large knowledge base.

USAGE
    python behaviour_harness.py --case cases/incident_triage.json --backend anthropic:<model> --runs 3 --batch b1
    python behaviour_harness.py --case cases/incident_triage.json --score-only --batches b1
    python behaviour_harness.py --self-test          # offline; fake backend only, no key

The backend is never defaulted: a live run needs --backend, and `fake` is accepted for a plumbing
run whose score is reported INCONCLUSIVE by construction.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import pathlib
import re
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import backends  # noqa: E402

EXIT_PASS, EXIT_FAIL, EXIT_INCONCLUSIVE = 0, 1, 2
ERROR_PREFIX = "__ERROR__"


def read(root, rel):
    # expanduser FIRST: a '~/...' path is not is_absolute(), so joining it to root would
    # silently produce '<case dir>/~/...' and a FileNotFoundError at run time.
    p = pathlib.Path(rel).expanduser()
    if not p.is_absolute():
        p = root / p
    return p.read_text(encoding="utf-8", errors="ignore")


def build_context(root, files):
    """Files the model should see as trusted project material. An arm may declare its own
    `context`, which REPLACES the case-level list -- the way to test a change to a shared file
    without writing to it: point one arm at a modified copy and compare."""
    return "\n\n".join('<file name="%s">\n%s\n</file>' % (pathlib.Path(rel).name, read(root, rel))
                       for rel in files)


def slice_prompt(text, mode):
    """Arms often live inside a doc. 'between-hr' takes the text between the first and last '---'."""
    if mode != "between-hr":
        return text
    lines = text.splitlines()
    marks = [i for i, line in enumerate(lines) if line.strip() == "---"]
    if len(marks) < 2:
        return text
    return "\n".join(lines[marks[0] + 1:marks[-1]]).strip()


def check_spec(spec):
    if isinstance(spec, dict):
        expect = spec.get("expect", "present")
        if expect not in ("present", "absent"):
            raise ValueError(f"unknown expectation {expect!r}")
        return spec["pattern"], expect
    return spec, "present"


def compose(root, case, arm_spec):
    case_context = case.get("context", [])
    pieces = []
    context = build_context(root, arm_spec.get("context", case_context))
    if context:
        pieces.append(f"<context_files>\n{context}\n</context_files>")
    pieces.append(slice_prompt(read(root, arm_spec["file"]), arm_spec.get("slice", "none")))
    if case.get("preamble"):
        pieces.append(case["preamble"])
    if case.get("fixture"):
        pieces.append(read(root, case["fixture"]))
    return "\n\n".join(pieces)


# A batch or arm label becomes part of a file name under the output directory, so it is held to a
# portable file-name grammar: no separators, no drive letters, no leading dot (so never '..').
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def check_label(kind, label):
    if not isinstance(label, str) or not LABEL_RE.match(label):
        raise SystemExit(f"{kind} label {label!r} is not a plain file-name label "
                         "([A-Za-z0-9][A-Za-z0-9_.-]*); it would not stay inside the output directory")
    return label


def pass_rate(case):
    """The gate threshold, validated: a finite number in (0, 1]. NaN makes every comparison false
    and so passes everything; 0 or less passes an arm that met nothing. Either is refused."""
    raw = case.get("pass_rate", 1.0)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) \
            or not 0 < raw <= 1:
        raise ValueError(f"pass_rate must be a number with 0 < pass_rate <= 1, got {raw!r}")
    return float(raw)


def run_case(root, case, args, backend):
    check_label("batch", args.batch)
    for arm in case["arms"]:
        check_label("arm", arm)
    try:
        pass_rate(case)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    outdir = root / case.get("out_dir", "runs")
    outdir.mkdir(parents=True, exist_ok=True)
    meta = outdir / f"{args.batch}.meta.json"
    client = backends.Client(backend)
    # Reserve the batch with an EXCLUSIVE create: a separate exists() check followed by a write
    # lets two processes both see "free" and then share one label.
    try:
        with meta.open("x", encoding="utf-8") as f:
            json.dump({"batch": args.batch, "backend": client.label, "runs": args.runs,
                       "arms": list(case["arms"])}, f, indent=1)
    except FileExistsError:
        raise SystemExit(f"batch {args.batch!r} already exists in {outdir} -- use a new --batch label; "
                         "a re-run must never overwrite the batch it is being compared with") from None
    prompts = {name: compose(root, case, spec) for name, spec in case["arms"].items()}
    jobs = [(a, i) for a in prompts for i in range(1, args.runs + 1)]

    def one(job):
        arm, i = job
        name = f"{args.batch}_{arm}_{i}"
        try:
            txt = client.call(prompts[arm], max_tokens=case.get("max_tokens", 6000),
                              temperature=case.get("temperature"))
        except backends.BackendUnavailable:
            raise
        except Exception as e:  # noqa: BLE001 -- the error IS the transcript, and it is excluded
            txt = f"{ERROR_PREFIX} {type(e).__name__}: {e}"
        # Publish atomically: a scorer never sees half a transcript under the final name.
        tmp = outdir / f".{name}.md.partial"
        tmp.write_text(txt, encoding="utf-8")
        os.replace(tmp, outdir / f"{name}.md")
        return name, len(txt.split())

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        for name, words in ex.map(one, jobs):
            print(f"  {name}: {words} words", flush=True)


def batch_problem(outdir, batch, arms):
    """(meta, None) for a batch whose metadata is present and consistent with the case; otherwise
    (None, reason). Without it nothing says which backend wrote the transcripts or how many runs
    were planned, so nothing on disk can be scored as that batch."""
    path = outdir / f"{batch}.meta.json"
    if not path.is_file():
        return None, f"batch {batch!r} has no metadata ({path.name}): provenance unknown"
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, f"batch {batch!r} metadata does not parse"
    if not isinstance(meta, dict):
        return None, f"batch {batch!r} metadata is not an object"
    runs, backend = meta.get("runs"), meta.get("backend")
    if meta.get("batch") != batch:
        return None, f"batch {batch!r} metadata names batch {meta.get('batch')!r}"
    if not isinstance(backend, str) or not backend.strip():
        return None, f"batch {batch!r} metadata names no backend"
    if type(runs) is not int or runs < 1:
        return None, f"batch {batch!r} metadata has no valid planned run count"
    if not isinstance(meta.get("arms"), list) or set(meta["arms"]) != set(arms):
        return None, f"batch {batch!r} was run with arms {meta.get('arms')!r}, not this case's {sorted(arms)}"
    return meta, None


def parse_stem(stem, arms):
    """(batch, arm, run) for a transcript stem, matching the case's OWN arm names longest-first.
    Splitting on '_' -- what the source did -- misreads any batch or arm containing one."""
    for arm in sorted(arms, key=len, reverse=True):
        m = re.match(r"^(?P<batch>.+)_" + re.escape(arm) + r"_(?P<i>\d+)$", stem)
        if m:
            return m.group("batch"), arm, int(m.group("i"))
    return None


def score(root, case, batches=None, out=print):
    """Score saved transcripts. Returns an exit code from the contract in the module docstring.

    The denominator is the PLANNED batch -- every arm x run its metadata names -- never the
    transcripts that happen to be on disk. A missing transcript, missing metadata or a requested
    batch that does not exist is INCONCLUSIVE. A failure is only DEMONSTRATED if it would hold
    even had every errored or missing run met the check; and a fake-backend batch is never a
    measurement, failure or pass."""
    outdir = root / case.get("out_dir", "runs")
    arms = case["arms"]
    checks = case["checks"]
    if not checks:
        out("the case has no checks -- nothing can be scored")
        return EXIT_INCONCLUSIVE
    try:
        compiled = {name: check_spec(spec) for name, spec in checks.items()}
        threshold = pass_rate(case)
    except (ValueError, KeyError, TypeError) as exc:
        out(f"INCONCLUSIVE: the case is invalid ({exc}). Not a pass.")
        return EXIT_INCONCLUSIVE
    gated = [a for a, spec in arms.items() if spec.get("role") != "control"]

    on_disk = {}
    for f in sorted(outdir.glob("*.md")) if outdir.is_dir() else []:
        parsed = parse_stem(f.stem, arms)
        if parsed:
            on_disk[parsed] = f
    known = {b for b, _a, _i in on_disk} | ({f.name[:-len(".meta.json")] for f in outdir.glob("*.meta.json")}
                                           if outdir.is_dir() else set())
    wanted = sorted(set(batches)) if batches else sorted(known)
    if batches:
        out(f"\nscoring batches: {', '.join(wanted)}")
    if not wanted:
        out(f"no transcripts found in {outdir}")
        return EXIT_INCONCLUSIVE

    reasons, fake_batches, unknown = [], [], Counter()
    planned = Counter()
    found = []
    for b in wanted:
        meta, problem = batch_problem(outdir, b, arms)
        if problem:
            reasons.append(problem)
            # still read what is there, so a reader sees it -- but it can never pass or fail
            found += [(f, (b, a, i)) for (bb, a, i), f in sorted(on_disk.items()) if bb == b]
            fake_batches.append(b)
            continue
        if meta["backend"].startswith("fake"):
            fake_batches.append(b)
        for a in arms:
            for i in range(1, meta["runs"] + 1):
                planned[a] += 1
                f = on_disk.get((b, a, i))
                if f is None:
                    unknown[a] += 1
                    reasons.append(f"planned transcript {b}_{a}_{i} is missing")
                else:
                    found.append((f, (b, a, i)))
        extra = sorted(i for (bb, a, i) in on_disk if bb == b and i > meta["runs"])
        if extra:
            reasons.append(f"batch {b!r} has transcripts beyond its planned {meta['runs']} run(s)")

    met, totals, errors = {}, Counter(), 0
    for f, (_b, arm, _i) in found:
        t = f.read_text(encoding="utf-8", errors="ignore")
        if t.startswith(ERROR_PREFIX) or not t.strip():
            errors += 1
            unknown[arm] += 1
            continue
        totals[arm] += 1
        for cname, (pat, expect) in compiled.items():
            hit = re.search(pat, t, re.I | re.S) is not None
            if hit == (expect == "present"):
                met.setdefault(cname, Counter())[arm] += 1

    armlist = [a for a in arms if totals[a]]
    w = max([len(c) for c in checks] + [24])
    out(f"\n{'check':<{w}}" + "".join(f"{(a + (' (ctl)' if a not in gated else '')):>16}" for a in armlist))
    failures = []
    for cname, (_pat, expect) in compiled.items():
        row = f"{cname:<{w}}"
        for a in armlist:
            m = met.get(cname, Counter())[a]
            shown = m if expect == "present" else totals[a] - m   # show HITS, as the table always has
            flag = ""
            if m < totals[a]:
                flag = "  <-" if expect == "present" else "  <!"
            # Demonstrated only if it survives the best case for every errored or missing run.
            n = planned[a] or totals[a]
            if a in gated and (m + unknown[a]) / n < threshold:
                failures.append((cname, a, m, n))
            row += f"{str(shown) + '/' + str(totals[a]) + flag:>16}"
        out(row)
    out("\n  <- expected in every run, missing from some     <! expected ABSENT, found")

    if errors:
        reasons.append(f"{errors} run(s) errored or were empty and were excluded")
    if fake_batches:
        reasons.append(f"batch(es) {sorted(set(fake_batches))} came from the FAKE backend or have no "
                       "valid provenance -- plumbing, not a measurement")
    if not [a for a in armlist if a in gated]:
        reasons.append("no arm under test was scored (every scored arm is a control)")
    ceiling = len(armlist) > 1 and all(met.get(c, Counter())[a] == totals[a] for c in checks for a in armlist)
    if ceiling:
        reasons.append("CEILING: every check met in every arm, control included -- the fixture "
                       "discriminates nothing. Harden it")
    if failures and not fake_batches:
        out("\nFAIL: a gated arm missed a check -- " +
            "; ".join(f"{c} in {a} ({m}/{n} met, need {threshold:.2f})" for c, a, m, n in failures))
        for r in reasons:
            out(f"  also: {r}")
        return EXIT_FAIL
    if reasons or failures:
        if failures:
            reasons.append("checks were missed, but in runs that cannot be graded")
        out("\nINCONCLUSIVE: " + "; ".join(reasons) + ". Not a pass.")
        return EXIT_INCONCLUSIVE
    out(f"\nPASS: every gated arm ({', '.join(a for a in armlist if a in gated)}) met every check "
        f"at pass_rate {threshold:.2f}")
    return EXIT_PASS


def self_test():
    import unittest
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    suite = unittest.defaultTestLoader.loadTestsFromName("test_behaviour")
    res = unittest.TextTestRunner(verbosity=1).run(suite)
    return EXIT_PASS if res.wasSuccessful() and res.testsRun > 0 else EXIT_FAIL


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--case", help="path to a case JSON")
    ap.add_argument("--backend", help="fake | anthropic:<model> | openai:<model> (live runs only)")
    ap.add_argument("--runs", type=int, default=3, help="runs per arm (default 3)")
    ap.add_argument("--batch", default="b1", help="batch label; re-run with a new label to re-measure")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--score-only", action="store_true", help="score existing transcripts, no calls")
    ap.add_argument("--batches", default="", help="comma-separated batch labels to score")
    ap.add_argument("--self-test", action="store_true", help="offline controls; no key, no network")
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()
    if not args.case:
        ap.error("--case is required (or pass --self-test)")
    case_path = pathlib.Path(args.case).expanduser().resolve()
    case = json.loads(case_path.read_text(encoding="utf-8"))
    root = case_path.parent
    if not args.score_only:
        if not args.backend:
            ap.error("a live run needs --backend; nothing is defaulted")
        try:
            backend = backends.from_spec(args.backend)
        except backends.BackendUnavailable as exc:
            print(f"SKIPPED: {exc}. Nothing was measured; this is not a pass.")
            return EXIT_INCONCLUSIVE
        print(f"case: {case.get('name', case_path.stem)}  arms: {', '.join(case['arms'])}  "
              f"runs/arm: {args.runs}  batch: {args.batch}  backend: {args.backend}")
        try:
            run_case(root, case, args, backend)
        except SystemExit as exc:   # refused before or while reserving the batch: nothing measured
            print(f"REFUSED: {exc}. Nothing was measured; this is not a pass.")
            return EXIT_INCONCLUSIVE
        batches = [args.batch]
    else:
        batches = [b.strip() for b in args.batches.split(",") if b.strip()] or None
    return score(root, case, batches)


if __name__ == "__main__":
    sys.exit(main())
