#!/usr/bin/env python3
"""Scan durable session artifacts for credentials -- SPEC.md surface S4, requirement R9.

WHAT THIS IS FOR. The other three surfaces in SPEC.md are intercepted at a moment: before a
command runs, before a file is read, after a tool returns. S4 has no moment. A transcript, a
memory file, a handoff document and a committed deliverable are written by ordinary file writes,
spread over a session, and the credential is already in all of them by the time anybody thinks to
look. So the control here is a SCAN WITH AN EXIT CONTRACT rather than a hook -- R9 -- and it is
meant to run as a gate, on a schedule or in CI, not as something a person remembers to invoke.

IT CLASSIFIES WITH THE PACK'S ONE CLASSIFIER AND CARRIES NO PATTERNS OF ITS OWN. That is R1, and
it is the single most load-bearing decision in this file. A scanner with a private pattern list is
a second source of truth about what a credential looks like, and the two drift in the direction
that hides the failure: the copy with the older list keeps reporting clean. So the patterns are
imported from claude-compliance-toolkit/findings.py, and if that import fails this exits SKIPPED
with the reason named -- never clean. A missing classifier and a clean tree are different facts
(R6).

WHAT IT NEVER DOES: print the value. Findings are path, line number and CLASS NAME. That is R3,
and it is not a nicety -- the commonest way a leak-detector leaks is by reporting what it found,
into a CI log that is more widely readable than the file it was scanning. The `--show-redacted`
flag prints the LINE with every recognised value replaced by its class marker, which is the most a
reader can safely be given; there is deliberately no flag that prints the raw value.

THE CLASS CONTROLS RUN BEFORE THE SCAN, ON EVERY RUN, NOT ONLY IN --self-test. That is R2. A
pattern that has stopped matching finds nothing, reports nothing, and produces exactly the output
a clean tree produces. Both directions are checked: a class in the classifier with no control here
is unproved, and a control here for a class the classifier no longer has is stale. Either fails
the run before a single file is read, because a scan whose instrument was not verified is not
evidence.

EXIT CONTRACT -- the same one every gate in this pack uses:
  0  the scan ran, covered something, every named root existed, and found nothing
  1  credentials were found, OR the scan ran and measured nothing (INCONCLUSIVE), OR a named root
     does not exist (INCOMPLETE -- reported NOT SCANNED), OR the class controls failed, OR the
     environment could not be resolved
  2  the scan was deliberately not run, or could not be: no classifier, no readable path. SKIPPED,
     and never a pass

INCONCLUSIVE shares its code with FAIL on purpose. "It ran and measured nothing" is a broken
extractor, and an empty finding set is also what a clean scan produces; they must not share an
outcome with success. SKIPPED has its own code because "I did not run this" is a different
statement from "this is broken".

Stdlib only. Read-only: this script opens files for reading and writes nothing anywhere.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

EXIT_CLEAN, EXIT_FOUND, EXIT_SKIPPED = 0, 1, 2

HERE = Path(__file__).resolve().parent
CONTROLS = HERE / "secret-class-controls.json"

sys.path.insert(0, str(HERE))
import _classifier  # noqa: E402 -- path must be set before this import resolves

# Directories that are never session artifacts. Compiled residue and vendored trees are noise, and
# .git holds packed objects that are binary from this script's point of view.
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache", ".pytest_cache"}

# A line longer than this is classified in overlapping chunks rather than whole, so one pathological
# line cannot make the scan slow. It is NEVER skipped: a session transcript is JSON Lines, and one
# entry routinely runs to tens of thousands of characters -- skipping long lines skipped the very
# artifact S4 exists for. CHUNK_OVERLAP must exceed the longest credential a class can match, so a
# value straddling a chunk boundary is still whole in the next chunk. Long lines are still COUNTED
# and reported, so a reader can see how much of the scope was read this way.
MAX_LINE = 4000
CHUNK_OVERLAP = 512


def classify_line(line, classify):
    """Classes found anywhere in `line`, chunking it when it is over MAX_LINE."""
    if len(line) <= MAX_LINE:
        return set(classify(line))
    found = set()
    step = MAX_LINE - CHUNK_OVERLAP
    for start in range(0, len(line), step):
        found.update(classify(line[start:start + MAX_LINE]))
        if start + MAX_LINE >= len(line):
            break
    return found


def load_controls():
    """Load the class controls, fail-closed. Returns (entries, error)."""
    if not CONTROLS.is_file():
        return None, (
            "no %s beside this script -- the classifier's patterns would then be used unproved, "
            "and a pattern that has stopped matching produces exactly the output a clean tree "
            "produces (SPEC.md R2)" % CONTROLS.name
        )
    try:
        table = json.loads(CONTROLS.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return None, "%s does not parse as JSON (%s)" % (CONTROLS.name, exc)
    if "classes" not in table or not isinstance(table["classes"], list) or not table["classes"]:
        return None, (
            "%s has no non-empty 'classes' list -- shape check failed, and a run must not prove "
            "nothing by reading nothing" % CONTROLS.name
        )
    for entry in table["classes"]:
        for key in ("name", "example", "counter_example", "reason"):
            if not str(entry.get(key, "")).strip():
                return None, (
                    "%s has an entry missing '%s' -- a control without a subject, without both "
                    "halves, or without a justification cannot be trusted" % (CONTROLS.name, key)
                )
    return table["classes"], ""


def check_controls(classify, controls, class_names):
    """Prove the instrument before using it. Returns a list of failures; empty means healthy.

    BOTH DIRECTIONS, because each catches a different way this goes quietly wrong:
      forward  -- a class in the classifier with no control here is a pattern nobody proved
      reverse  -- a control for a class the classifier no longer has is a row that will pass
                  forever while testing nothing, which reads exactly like a healthy one
    """
    failures = []
    declared = {c["name"] for c in controls}
    live = set(class_names)

    for missing in sorted(live - declared):
        failures.append(
            "class '%s' is in the classifier and has no control here -- it is being used unproved"
            % missing
        )
    for stale in sorted(declared - live):
        failures.append(
            "control '%s' names a class the classifier no longer has -- it has outlived its "
            "pattern and now proves nothing while looking healthy" % stale
        )

    for entry in controls:
        name = entry["name"]
        if name not in live:
            continue  # already reported as stale; re-reporting the arithmetic adds nothing
        hit = classify(entry["example"])
        if name not in hit:
            failures.append(
                "class '%s' no longer matches its own worked example -- the pattern is broken, so "
                "it finds nothing and a run cannot tell that from a clean tree" % name
            )
        miss = classify(entry["counter_example"])
        if name in miss:
            failures.append(
                "class '%s' matches its counter-example, which must NOT be redacted -- the "
                "pattern has widened, and noisy output is how a control comes to be switched off"
                % name
            )
    return failures


def iter_files(roots, include_binary=False):
    """Yield readable files under the given roots. Directories are walked; files are taken."""
    for root in roots:
        p = Path(root)
        if p.is_file():
            yield p
            continue
        if not p.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(p):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for fn in sorted(filenames):
                fp = Path(dirpath) / fn
                if not include_binary and fp.suffix.lower() in {
                    ".png", ".jpg", ".jpeg", ".gif", ".pdf", ".zip", ".gz", ".exe", ".dll", ".woff",
                    ".woff2", ".ico", ".mp4", ".docx", ".xlsx", ".pptx",
                }:
                    continue
                yield fp


def scan(paths, classify, redact, show_redacted=False):
    """Return (findings, files_read, lines_read, unreadable, long_lines).

    A finding is (path, lineno, sorted class names, redacted_line_or_empty). The raw line is never
    carried out of this function -- R3.
    """
    findings = []
    files_read = lines_read = unreadable = long_lines = 0

    for fp in paths:
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            unreadable += 1
            continue
        files_read += 1
        for i, line in enumerate(text.splitlines(), start=1):
            lines_read += 1
            if len(line) > MAX_LINE:
                long_lines += 1   # counted for the report; still scanned, in chunks
            classes = classify_line(line, classify)
            if classes:
                findings.append(
                    (fp, i, sorted(classes), redact(line).strip() if show_redacted else "")
                )
    return findings, files_read, lines_read, unreadable, long_lines


def self_test():
    """Negative controls: prove this gate can FAIL, and that it never prints a value.

    A gate whose self-test only proves it can pass has proved nothing about the case that matters.
    """
    classify, redact, names, err = _classifier.load()
    if err:
        print("SELF-TEST SKIPPED -- %s" % err)
        return EXIT_SKIPPED

    checks = []

    def ok(label, expected, actual):
        checks.append((label, expected == actual, expected, actual))

    controls, cerr = load_controls()
    ok("the shipped control table loads and shape-checks", "", cerr)
    if cerr:
        controls = []

    ok("the live controls all pass against the live classifier", [],
       check_controls(classify, controls, names) if controls else ["(table did not load)"])

    # A class the classifier does not have must be reported as stale, not ignored.
    bogus = list(controls) + [{"name": "not-a-real-class", "example": "x",
                              "counter_example": "y", "reason": "z"}]
    ok("a control for a class the classifier lost is reported stale", True,
       any("not-a-real-class" in f for f in check_controls(classify, bogus, names)))

    # A class in the classifier with no control must be reported unproved.
    ok("a classifier class with no control is reported unproved", True,
       any("databricks-pat" in f for f in
           check_controls(classify, [c for c in controls if c["name"] != "databricks-pat"], names)))

    # A broken pattern must be caught by its own example.
    ok("a class that stopped matching its example is caught", True,
       any("worked example" in f for f in check_controls(
           lambda t: [], [{"name": names[0], "example": "a", "counter_example": "b",
                           "reason": "c"}], [names[0]])))

    # A widened pattern must be caught by its counter-example.
    ok("a class that matches its counter-example is caught", True,
       any("counter-example" in f for f in check_controls(
           lambda t: [names[0]], [{"name": names[0], "example": "a", "counter_example": "b",
                                   "reason": "c"}], [names[0]])))

    # The scan finds a planted credential, and reports the CLASS rather than the value.
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        planted = Path(td) / "notes.md"
        # Out of the registered corpus rather than inlined -- see redact_output.py's self-test for
        # the argument. A credential-shaped literal here would make this file a second thing the
        # pack's own secret scanner finds and a second place recording that it is deliberate.
        secret = next(c["example"] for c in controls if c["name"] == "databricks-pat")
        planted.write_text("a line\nDB_TOKEN=%s\nanother line\n" % secret, encoding="utf-8")
        found, files_read, lines_read, _, _ = scan([planted], classify, redact)
        ok("a planted credential is found", True, len(found) >= 1)
        ok("...and the file was actually read", 1, files_read)
        ok("...and every line was walked", 3, lines_read)
        ok("...and the class name is reported", True,
           any("databricks-pat" in f[2] for f in found))
        ok("...and the VALUE is never in the finding", True,
           all(secret not in repr(f) for f in found))

        redacted_found, _, _, _, _ = scan([planted], classify, redact, show_redacted=True)
        ok("--show-redacted still does not carry the value", True,
           all(secret not in f[3] for f in redacted_found))
        ok("...and it does carry the class marker instead", True,
           any("<redacted:" in f[3] for f in redacted_found))

        clean = Path(td) / "clean.md"
        clean.write_text("nothing to see\njust prose\n", encoding="utf-8")
        found2, _, _, _, _ = scan([clean], classify, redact)
        ok("a clean file yields nothing", [], found2)

        # A transcript line is routinely tens of thousands of characters. A scanner that skips long lines
        # skips the transcripts -- so a credential deep inside one, or straddling a chunk boundary, is found.
        deep = Path(td) / "transcript.jsonl"
        head = '{"a":"' + "x" * (MAX_LINE - len(secret) // 2 - 16) + " DB_TOKEN="
        head = head[:MAX_LINE - len(secret) // 2]   # the value starts before MAX_LINE and ends after it
        deep.write_text(head + secret + " " + "y" * (MAX_LINE * 3) + '"}\n', encoding="utf-8")
        found3, _, _, _, _ = scan([deep], classify, redact)
        ok("a credential inside a line over MAX_LINE is found", True,
           any("databricks-pat" in f[2] for f in found3))
        ok("...reported once for that line", 1, len(found3))
        ok("...and the VALUE is never in the finding", True, all(secret not in repr(f) for f in found3))

        # A named root that does not exist was NOT scanned, and must never read as a pass.
        def run_main(argv):
            import contextlib
            import io
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = main(argv)
            return code, buf.getvalue()

        missing = str(Path(td) / "no-such-dir")
        code, out = run_main([str(clean), missing])
        ok("a missing named root is not a pass", EXIT_FOUND, code)
        ok("...and it is reported as NOT SCANNED", True, "NOT SCANNED" in out and missing in out)
        code, _ = run_main([str(clean)])
        ok("control: the same scan without the missing root passes", EXIT_CLEAN, code)

    # An empty scan is INCONCLUSIVE, never clean.
    with tempfile.TemporaryDirectory() as td:
        _, files_read, _, _, _ = scan(list(iter_files([td])), classify, redact)
        ok("an empty tree reads no files, which the caller turns into INCONCLUSIVE", 0, files_read)

    print("=" * 78)
    for label, passed, expected, actual in checks:
        print("  %-5s %-62s expected %r, got %r"
              % ("ok" if passed else "FAIL", label, expected, actual))
    print("=" * 78)
    bad = [c for c in checks if not c[1]]
    if bad:
        print("SELF-TEST FAILED -- %d of %d control(s) did not behave as specified"
              % (len(bad), len(checks)))
        return EXIT_FOUND
    print("SELF-TEST PASSED -- %d control(s), including every way this gate must fail"
          % len(checks))
    return EXIT_CLEAN


def default_roots():
    """The artifacts a Claude Code session leaves behind, where they live by default.

    Returns (existing, missing). The caller scans the first and reports the second as NOT SCANNED
    -- a default list that silently shrinks to what happens to exist is the fail-open this whole
    file is arranged against.
    """
    home = Path.home()
    candidates = [
        home / ".claude" / "projects",   # transcripts
        home / ".claude" / "memory",     # memory store, when one is used
        Path.cwd(),                      # the working tree: handoffs, notes, deliverables
    ]
    return ([c for c in candidates if c.exists()], [c for c in candidates if not c.exists()])


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Scan durable session artifacts for credentials (SPEC.md S4 / R9).")
    ap.add_argument("paths", nargs="*",
                    help="files or directories to scan. Default: the session artifact roots.")
    ap.add_argument("--show-redacted", action="store_true",
                    help="print the matching line with every value replaced by its class marker. "
                         "There is no flag that prints the raw value.")
    ap.add_argument("--include-binary", action="store_true",
                    help="do not skip files with a binary-looking extension.")
    ap.add_argument("--self-test", action="store_true",
                    help="run the negative controls and exit.")
    args = ap.parse_args(argv)

    if args.self_test:
        return self_test()

    classify, redact, names, err = _classifier.load()
    if err:
        print("SESSION SECRET SCAN -- SKIPPED")
        print("  %s" % err)
        print("A scan that could not run must not report clean. Exiting %d." % EXIT_SKIPPED)
        return EXIT_SKIPPED

    controls, cerr = load_controls()
    if cerr:
        print("SESSION SECRET SCAN -- FAILED before reading anything")
        print("  %s" % cerr)
        return EXIT_FOUND

    # R2: the instrument is proved BEFORE the subject is read, on every run.
    control_failures = check_controls(classify, controls, names)
    if control_failures:
        print("SESSION SECRET SCAN -- FAILED before reading anything")
        print("  the class controls did not pass, so nothing this scan reported could be trusted:")
        for f in control_failures:
            print("    - %s" % f)
        return EXIT_FOUND

    if args.paths:
        roots = [r for r in args.paths if Path(r).exists()]
        named_missing = [r for r in args.paths if not Path(r).exists()]
        default_missing = []
    else:
        found_roots, absent = default_roots()
        roots, named_missing, default_missing = [str(p) for p in found_roots], [], [str(p) for p in absent]
    if not roots and not named_missing:
        print("SESSION SECRET SCAN -- SKIPPED")
        print("  no paths given and none of the default artifact roots exists on this machine")
        return EXIT_SKIPPED

    files = list(iter_files(roots, include_binary=args.include_binary))
    findings, files_read, lines_read, unreadable, long_lines = scan(
        files, classify, redact, show_redacted=args.show_redacted)

    print("SESSION SECRET SCAN -- SPEC.md surface S4")
    print("scope: %s" % (", ".join(str(r) for r in roots) or "(nothing)"))
    for r in named_missing:
        print("NOT SCANNED: %s -- named, but does not exist" % r)
    for r in default_missing:
        print("NOT SCANNED: %s -- default artifact root, does not exist on this machine" % r)
    print("=" * 78)
    print("Controls   PASS  %4d class(es) proved, each against its own example and counter-example"
          % len(controls))
    print("Coverage   %s  %4d file(s) read, %d line(s); %d unreadable, %d over %d chars (scanned in chunks)"
          % ("PASS" if files_read and not named_missing else "INCO", files_read, lines_read, unreadable,
             long_lines, MAX_LINE))

    if not files_read:
        print("=" * 78)
        print("RESULT: INCONCLUSIVE -- the scan ran and read nothing. That is not a clean result:")
        print("        the paths resolved to no readable file. Check the scope above.")
        return EXIT_FOUND

    if findings:
        print("Findings   FAIL  %4d line(s) carrying a credential class" % len(findings))
        print("-" * 78)
        for fp, lineno, classes, red in findings:
            print("  %s:%d  %s" % (fp, lineno, ",".join(classes)))
            if red:
                print("      %s" % red)
        print("=" * 78)
        print("RESULT: FAIL -- %d finding(s) across %d file(s). Values are NOT printed; rotate the"
              % (len(findings), len({f[0] for f in findings})))
        print("        credential before deciding whether the artifact can be salvaged.")
        return EXIT_FOUND

    print("Findings   PASS     0 line(s) carrying a credential class")
    print("=" * 78)
    if named_missing:
        print("RESULT: INCOMPLETE -- %d named root(s) do not exist and were NOT SCANNED. A root that was"
              % len(named_missing))
        print("        not read is not clean; fix the path or drop it from the scope.")
        return EXIT_FOUND
    print("RESULT: PASS -- %d file(s) read and no credential class found" % files_read)
    return EXIT_CLEAN


if __name__ == "__main__":
    sys.exit(main())
