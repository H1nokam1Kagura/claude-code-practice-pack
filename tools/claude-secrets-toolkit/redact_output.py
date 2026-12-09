#!/usr/bin/env python3
"""Redact credentials out of tool output before the model sees it.

A Claude Code PostToolUse hook -- SPEC.md surface S3, requirements R4 and R5.

THE SURFACE THIS CLOSES, AND WHY IT IS THE ONE PEOPLE MISS. S1 and S2 -- the command about to run,
the file about to be read -- are about what the AGENT DOES, and a guard there is easy to reason
about because the agent's intent is right there in the call. S3 is about what the WORLD RETURNS. A
command that was correctly allowed prints a config dump, a verbose error, an API response or a CI
log, and a credential is in the output. Nothing was done wrong at S1 or S2, every guard reported
clean, and the value is now in the context window where the model may quote it into a reply.

WHAT THIS HOOK CAN AND CANNOT DO, stated precisely because the difference decides whether the
control is worth anything:

  * IT CAN rewrite the output before the model processes it. PostToolUse supports
    hookSpecificOutput.updatedToolOutput, which REPLACES the tool's output before it is sent to the
    model, for built-in tools as well as MCP tools, provided the value keeps the tool's own output
    shape. (updatedMCPToolOutput is the older field and is honoured for MCP tools only; a field the
    harness does not recognise is ignored without error, so the name matters.) So this is redaction
    in flight, not a warning after the fact. (Claude Code hooks reference, read 2026-12-09 --
    registered in claude-dev-practice/VERIFIED-AGAINST.md, because it is a claim about harness
    behaviour and those go stale without announcing it.)

  * IT SCREENS ONLY stdout AND stderr. That is the Bash-style output shape. A tool whose output
    carries neither field -- a file Read, a fetched page, most MCP results -- passes through
    UNSCREENED, and the hook exits 0 in silence exactly as it does for clean output. Nothing here
    redacts those surfaces; S4 (scan_session.py) is the only control that sees them.

  * IT CANNOT stop the command from having run. The tool already executed; whatever the credential
    reached on the way -- a log file, a shell history, a remote service -- it reached before this
    hook was called. Blocking belongs at S1, and PreToolUse is where the pack's secret guards live.

  * IT CANNOT scrub what is already on disk. The transcript is written by the harness, and this
    hook has no authority over it. THAT IS WHY S4 EXISTS: scan_session.py beside this file sweeps
    transcripts and other durable artifacts, and a credential redacted here may still be sitting
    in one. Treating this hook as sufficient is the mistake the specification is arranged to
    prevent.

IT CLASSIFIES WITH THE PACK'S ONE CLASSIFIER AND CARRIES NO PATTERNS OF ITS OWN -- SPEC.md R1, for
the reason scan_session.py gives at length: two pattern lists drift, and the copy with the older
list goes on reporting clean.

FAIL-CLOSED, AND WHAT THAT MEANS FOR A HOOK THAT CANNOT BLOCK. A redactor that cannot run must not
exit 0 in silence, because exit 0 with no updatedToolOutput is indistinguishable from "ran, found
nothing" -- and that is the one outcome that must never be faked. So every path that could not
classify exits 2 with the reason on stderr, which Claude Code surfaces to the model as feedback.
The output still reaches the model in that case -- this hook has no power to prevent it -- but
nobody is told it was screened when it was not.

EXIT CONTRACT (the harness's, not this pack's -- PostToolUse reads them differently from a gate):
  0  ran to completion. stdout is the JSON response, which either carries updatedToolOutput or
     does not. Silence plus 0 means "stdout/stderr screened, nothing found" -- or that the output
     had no stdout/stderr field to screen at all (see above).
  2  the redactor could not do its job. stderr says why and the model is told. NEVER used to mean
     "found something" -- a finding is a successful run that rewrites, and conflating the two
     would make a broken hook look like a busy one.

Stdlib only. Reads stdin, writes stdout/stderr, touches no file.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

EXIT_OK, EXIT_HOOK_ERROR = 0, 2

HERE = Path(__file__).resolve().parent

sys.path.insert(0, str(HERE))
import _classifier  # noqa: E402 -- path must be set before this import resolves

# The output fields this hook screens. Both are model-visible; exit_code is a number and is passed
# through untouched. Named explicitly rather than "every string field", so a new field in a future
# payload shape is an UNSCREENED field somebody has to notice, not one this hook silently pretends
# to have covered.
SCREENED = ("stdout", "stderr")


def extract_output(payload):
    """Pull the tool's output object out of a PostToolUse payload.

    Two names are accepted. `tool_response` is what the current hooks reference documents; older
    material and some payload shapes use `tool_output`. Accepting both is
    not sloppiness -- a hook that silently screens nothing because a field was renamed is exactly
    the fail-open this file exists to avoid, and the alternative to accepting both is a redactor
    that quietly stops working on an upgrade.

    Returns (obj, key, error). `obj` is a dict with the screened fields; error explains a miss.
    """
    for key in ("tool_response", "tool_output"):
        if key in payload:
            obj = payload[key]
            if isinstance(obj, dict):
                return obj, key, ""
            # A string-shaped response is not a shape this hook knows how to rewrite: a replacement
            # must keep the tool's output shape, and a wrapper guessed here would not. Say so rather than guess at a wrapper.
            return None, key, (
                "'%s' is a %s, not an object with stdout/stderr -- this hook cannot rewrite a "
                "shape it does not recognise, and will not report the output as screened"
                % (key, type(obj).__name__)
            )
    return None, "", (
        "the payload carries neither 'tool_output' nor 'tool_response', so there is no output to "
        "screen -- the hook input shape has changed and this redactor is now inert"
    )


def screen(obj, classify, redact):
    """Redact the screened fields. Returns (updated_or_None, sorted class names found).

    Returns None for `updated` when nothing matched, so the caller can stay silent rather than
    emit an updatedToolOutput identical to what it was given -- a no-op rewrite on every single tool
    call is noise, and noise is how a control comes to be switched off.
    """
    found = set()
    updated = dict(obj)
    changed = False

    for field in SCREENED:
        val = obj.get(field)
        if not isinstance(val, str) or not val:
            continue
        classes = classify(val)
        if not classes:
            continue
        found.update(classes)
        updated[field] = redact(val)
        changed = True

    return (updated if changed else None), sorted(found)


def self_test():
    """Negative controls: prove this hook screens, rewrites, and fails closed."""
    classify, redact, _names, err = _classifier.load()
    if err:
        print("SELF-TEST SKIPPED -- %s" % err)
        return EXIT_HOOK_ERROR

    checks = []

    def ok(label, expected, actual):
        checks.append((label, expected == actual, expected, actual))

    # THE TEST VALUE COMES OUT OF THE REGISTERED CORPUS, never inlined here. Two reasons, and the
    # second is the one that bit: a credential-shaped literal in this file makes THIS file a thing
    # the pack's own secret scanner finds, so it would need registering as a fixture -- a second
    # place recording "these characters are deliberate", which is exactly the duplication R1 argues
    # against. secret-class-controls.json is already that registration, and already the corpus the
    # scanner proves its classes with, so reading it here keeps one file holding the fixtures.
    # This is not "generating" the sample: it is reusing the registered one.
    controls_path = HERE / "secret-class-controls.json"
    try:
        entries = json.loads(controls_path.read_text(encoding="utf-8"))["classes"]
        secret = next(c["example"] for c in entries if c["name"] == "databricks-pat")
    except Exception as exc:  # noqa: BLE001
        print("SELF-TEST SKIPPED -- cannot read a worked example out of %s (%s); the controls "
              "below would be asserting against a value this file invented"
              % (controls_path.name, exc))
        return EXIT_HOOK_ERROR

    # The core case: a credential in stdout is rewritten, and the value does not survive.
    obj = {"stdout": "token is %s\n" % secret, "stderr": "", "exit_code": 0}
    updated, found = screen(obj, classify, redact)
    ok("a credential in stdout is detected", True, "databricks-pat" in found)
    ok("...and the output is rewritten", True, updated is not None)
    ok("...and the value does not survive the rewrite", False, secret in json.dumps(updated))
    ok("...and the class marker is what replaces it", True, "<redacted:" in updated["stdout"])
    ok("...and exit_code is passed through untouched", 0, updated["exit_code"])

    # stderr is screened too -- a verbose error is one of the likeliest carriers.
    obj = {"stdout": "", "stderr": "auth failed for %s" % secret, "exit_code": 1}
    updated, found = screen(obj, classify, redact)
    ok("a credential in stderr is detected", True, bool(found))
    ok("...and does not survive", False, secret in json.dumps(updated))

    # Clean output must produce NO rewrite, so the hook stays silent on the common path.
    obj = {"stdout": "all tests passed\n", "stderr": "", "exit_code": 0}
    updated, found = screen(obj, classify, redact)
    ok("clean output is not rewritten", None, updated)
    ok("...and reports no classes", [], found)

    # A counter-example must survive: redacting ordinary URLs makes output useless.
    obj = {"stdout": "see https://example.invalid/path\n", "stderr": "", "exit_code": 0}
    updated, _ = screen(obj, classify, redact)
    ok("an ordinary URL is not redacted", None, updated)

    # Shape failures must be reported, never silently treated as clean.
    _, _, e = extract_output({"hook_event_name": "PostToolUse"})
    ok("a payload with no output object is an error", True, "neither" in e)
    _, _, e = extract_output({"tool_output": "a string"})
    ok("a string-shaped response is an error, not a silent pass", True, "cannot rewrite" in e)
    obj2, key, e = extract_output({"tool_response": {"stdout": "x"}})
    ok("the alternate field name is accepted", "tool_response", key)
    ok("...with no error", "", e)

    # A non-string field must not crash the screen.
    updated, found = screen({"stdout": None, "stderr": 5, "exit_code": 0}, classify, redact)
    ok("non-string fields are skipped rather than crashing", None, updated)

    # END TO END, THROUGH main() AND REAL STDIN. The checks above exercise screen(), which is the
    # logic; this exercises the thing the harness actually invokes -- payload in on stdin, hook
    # response out on stdout, exit code set. A unit-tested core behind a main() nobody ran is how a
    # hook ships broken while its tests are green.
    #
    # Driven in-process rather than by piping a shell command, deliberately: putting a
    # credential-shaped literal on a command line is the exact thing S1 blocks, and this pack's own
    # PreToolUse guard refuses it. A test that has to be written around a control is a test worth
    # writing differently.
    import contextlib
    import io

    def run_main(payload_text):
        out, errbuf = io.StringIO(), io.StringIO()
        stdin = sys.stdin
        sys.stdin = io.StringIO(payload_text)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(errbuf):
                code = main([])
        finally:
            sys.stdin = stdin
        return code, out.getvalue(), errbuf.getvalue()

    # The Bash shape the hooks reference documents for tool_response: stdout, stderr, interrupted, isImage.
    payload = json.dumps({
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_response": {"stdout": "host=db\nDB_TOKEN=%s\n" % secret, "stderr": "",
                          "interrupted": False, "isImage": False},
    })
    code, out, _ = run_main(payload)
    ok("end to end: a dirty payload exits 0 (it ran)", EXIT_OK, code)
    ok("...and emits a hook response", True, bool(out.strip()))
    ok("...and the value is nowhere in it", False, secret in out)
    parsed = json.loads(out) if out.strip() else {}
    hso = parsed.get("hookSpecificOutput", {})
    # updatedToolOutput is the field the harness honours for built-in tools. updatedMCPToolOutput is honoured
    # for MCP tools only, and a field the harness does not know is ignored without error -- so emitting the
    # wrong name is a redactor that reports success while the model reads the original output.
    ok("...and it carries updatedToolOutput, the field honoured for built-in tools", True,
       "updatedToolOutput" in hso)
    ok("...and no field name the harness ignores", [], sorted(set(hso) - {"hookEventName", "updatedToolOutput"}))
    ok("...and the replacement keeps the tool's output shape", ["interrupted", "isImage", "stderr", "stdout"],
       sorted(hso.get("updatedToolOutput", {})))
    ok("...and names the event the harness expects", "PostToolUse",
       parsed.get("hookSpecificOutput", {}).get("hookEventName"))
    ok("...and the systemMessage names the class, not the value", True,
       "databricks-pat" in parsed.get("systemMessage", "") and secret not in parsed.get("systemMessage", ""))

    code, out, _ = run_main(json.dumps({
        "hook_event_name": "PostToolUse",
        "tool_output": {"stdout": "all tests passed", "stderr": "", "exit_code": 0}}))
    ok("end to end: a clean payload exits 0", EXIT_OK, code)
    ok("...and stays silent", "", out)

    code, _, errtext = run_main("this is not json")
    ok("end to end: unparseable input fails closed, not silently", EXIT_HOOK_ERROR, code)
    ok("...and says the output was NOT screened", True, "NOT screened" in errtext)

    code, _, errtext = run_main("")
    ok("end to end: empty stdin fails closed", EXIT_HOOK_ERROR, code)

    code, _, errtext = run_main(json.dumps({"hook_event_name": "PostToolUse"}))
    ok("end to end: a payload with no output object fails closed", EXIT_HOOK_ERROR, code)

    print("=" * 78)
    for label, passed, expected, actual in checks:
        print("  %-5s %-58s expected %r, got %r"
              % ("ok" if passed else "FAIL", label, expected, actual))
    print("=" * 78)
    bad = [c for c in checks if not c[1]]
    if bad:
        print("SELF-TEST FAILED -- %d of %d control(s) did not behave as specified"
              % (len(bad), len(checks)))
        return 1
    print("SELF-TEST PASSED -- %d control(s), including every way this hook must fail closed"
          % len(checks))
    return EXIT_OK


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--self-test" in argv:
        return self_test()

    raw = sys.stdin.read()
    if not raw.strip():
        sys.stderr.write(
            "secret redactor: no hook payload on stdin, so this tool output was NOT screened for "
            "credentials. Treat it as unscreened.\n")
        return EXIT_HOOK_ERROR

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        sys.stderr.write(
            "secret redactor: the hook payload did not parse as JSON (%s), so this tool output "
            "was NOT screened for credentials. Treat it as unscreened.\n" % exc)
        return EXIT_HOOK_ERROR

    classify, redact, _names, err = _classifier.load()
    if err:
        sys.stderr.write(
            "secret redactor: %s. This tool output was NOT screened. Treat it as unscreened.\n"
            % err)
        return EXIT_HOOK_ERROR

    obj, _key, err = extract_output(payload)
    if err:
        sys.stderr.write("secret redactor: %s. Treat this output as unscreened.\n" % err)
        return EXIT_HOOK_ERROR

    updated, found = screen(obj, classify, redact)

    if updated is None:
        # Screened, nothing found. Stay silent: a message on every clean tool call is noise, and
        # this hook fires on every single one.
        return EXIT_OK

    # R3: the message names the CLASSES and never the values.
    response = {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "updatedToolOutput": updated,
        },
        "systemMessage": (
            "Credential-shaped values were removed from this tool's output before you saw it "
            "(%s). The value is gone from your context, but the command already ran and the "
            "credential may be in a log, a shell history or the session transcript. Do not try to "
            "recover it; if it was a live credential, say so plainly so it can be rotated."
            % ", ".join(found)
        ),
    }
    sys.stdout.write(json.dumps(response))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
