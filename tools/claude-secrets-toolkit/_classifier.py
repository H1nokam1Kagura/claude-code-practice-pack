"""Resolve the pack's ONE secret classifier. Imported by every control in this toolkit.

SPEC.md R1 says a control must not carry a private pattern list, and that the classifier is
claude-compliance-toolkit/findings.py. This module is how that requirement is met WITHIN this
toolkit: redact_output.py and scan_session.py both need to reach the classifier, and two copies of
the resolution logic would be the very duplication R1 forbids -- one directory down, in the file
arguing against it. A second copy would also be the more embarrassing kind, because it would drift
in a way nothing compares.

Leading underscore because it is internal to this toolkit: it is not a control, it has no exit
contract, and nothing outside these two scripts should import it.

IT NEVER RETURNS A HALF-LOADED CLASSIFIER. Every failure path returns an error string and no
callables, so a caller cannot accidentally proceed with `classify` bound to something that does not
classify. That is R6 at the module level -- a control that could not load its instrument must not
report clean.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Resolved relative to this file, not by package name: this pack is a tree somebody copies into
# place, never something that gets installed.
CLASSIFIER = Path(__file__).resolve().parent.parent / "claude-compliance-toolkit" / "findings.py"

_ABSENT = (
    "the shared classifier is not at %s -- this toolkit classifies with "
    "claude-compliance-toolkit/findings.py and deliberately carries no patterns of its own "
    "(SPEC.md R1), so there is nothing to classify WITH. In a single-toolkit distribution this is "
    "expected: copy claude-compliance-toolkit/ alongside this one."
)


def load():
    """Return (classify, redact, class_names, error).

    On any failure the three values are None and `error` says why. Callers turn that into SKIPPED
    -- never into a clean result.
    """
    if not CLASSIFIER.is_file():
        return None, None, None, _ABSENT % CLASSIFIER

    import importlib.util

    spec = importlib.util.spec_from_file_location("_pack_findings", CLASSIFIER)
    if spec is None or spec.loader is None:
        return None, None, None, "cannot build an import spec for %s" % CLASSIFIER
    mod = importlib.util.module_from_spec(spec)

    # REGISTERED BEFORE EXECUTION, and this line is load-bearing rather than tidy. findings.py
    # declares a @dataclass, and dataclasses resolves a class's module through
    # sys.modules[cls.__module__] while the decorator runs. A module built by module_from_spec is
    # not in sys.modules yet, so that lookup returns None and the import dies with
    # "'NoneType' object has no attribute '__dict__'" -- an error that names neither dataclasses
    # nor this omission. Measured 2026-09-25 on Python 3.12.
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception as exc:  # noqa: BLE001 -- any import failure is a SKIP, with the reason kept
        sys.modules.pop(spec.name, None)
        return None, None, None, "%s did not import: %s" % (CLASSIFIER.name, exc)

    for fn in ("classify", "redact"):
        if not hasattr(mod, fn):
            return None, None, None, (
                "%s has no %s() -- the classifier's shape changed, and a control here must not "
                "fall back to patterns of its own" % (CLASSIFIER.name, fn)
            )

    # The class list IS the contract the controls are checked against, in both directions. Without
    # it a control table cannot be proved complete, so failing to read it is a load failure rather
    # than a degraded success.
    try:
        names = [n for n, _ in mod._SECRET_PATTERNS]  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001
        return None, None, None, (
            "cannot read the class list out of %s (%s) -- without it the controls cannot be "
            "checked in both directions" % (CLASSIFIER.name, exc)
        )
    if not names:
        return None, None, None, (
            "%s declares no secret classes at all -- an empty classifier finds nothing and reads "
            "exactly like a clean scan" % CLASSIFIER.name
        )

    return mod.classify, mod.redact, names, ""
