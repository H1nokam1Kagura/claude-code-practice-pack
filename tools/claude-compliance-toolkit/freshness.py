#!/usr/bin/env python3
"""freshness.py -- prove the pinned control catalog still matches the live standards.

Every failure mode in this file is silent. A control catalog is a MIRROR of documents that
live in SharePoint and are re-approved on an annual cycle; when one of them moves and the
mirror does not, nothing errors -- the skill simply keeps citing a requirement that changed,
with a confident tone and a stale clause. That is worse than having no catalog, because the
output looks sourced.

So the catalog is only trusted for as long as this gate says it is.

THE SPLIT, AND WHY
    This script CANNOT reach the store your standards live in. A connector to one is typically
    reachable only from inside an agent session, so the AGENT is the transport: it walks
    source-map.json, reads each `uri`, and writes the observed last-modified timestamp into a
    probe-results file. This script owns the compare-and-verdict half, which is the half that
    must be deterministic and testable. README.md carries the handshake.

USAGE
    python freshness.py --emit-probe-plan            # what the agent must go and read
    python freshness.py --probe-results probe.json   # the gate itself
    python freshness.py --no-connector               # honest degraded run

EXIT CONTRACT (the convention comes from the local-CI runner in ../ci/Invoke-LocalCI.ps1)
    0  every document probed and still at its pinned version
    1  a BINDING document MOVED -- the catalog is stale, re-read before citing it
       ...or the run compared NOTHING (INCONCLUSIVE); see below
    2  ran, but at least one document could not be probed, or a mode was chosen that does not
       compare at all -- SKIPPED, never PASS

A check that could not run must never report PASS. Zero coverage reported as success is the
single failure mode this whole gate exists to prevent.

INCONCLUSIVE IS NOT SKIPPED, and both of them live at the far end of that sentence.
    SKIPPED (2)       "I chose not to run the comparison."  --no-connector, --emit-probe-plan
    INCONCLUSIVE (1)  "It ran and compared nothing."        an empty or unusable source map

The second is a failure because nobody asked for it: if the comparison executes and the
denominator turns out to be zero, the gate has learned nothing and must say so in the register
reserved for things being wrong. This file had the skip half from the start and got the sharper
half late -- the two shape-checks in load_source_map were already refusing to "report zero
coverage as success", but they did it with a bare SystemExit that no caller could tell from a
genuinely moved binding document.
"""
from __future__ import annotations

import argparse
import functools
import io
import json
import os
import sys

if hasattr(sys.stdout, "buffer"):  # see the note in scan.py
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

print = functools.partial(print, flush=True)  # noqa: A001 -- block buffering hides progress

HERE = os.path.dirname(os.path.abspath(__file__))
# Your populated map if you have written one, the shipped generic starter otherwise. Which one
# loaded is REPORTED on every run rather than silently substituted: a gate that fell back to the
# example compared placeholder documents and nothing of yours, which is a fact about the run and
# not a footnote about the setup. Same three-way shape -- real, else example, else refuse -- as
# the hold-list load in ../Build-SharePack.ps1.
SOURCE_MAP = os.path.join(HERE, "source-map.json")
SOURCE_MAP_EXAMPLE = os.path.join(HERE, "source-map.example.json")

EXIT_OK, EXIT_FAIL, EXIT_SKIPPED = 0, 1, 2
EXIT_INCONCLUSIVE = 1  # ran and compared nothing -- a failure, same code as a stale binding doc


# ── verdicts ──────────────────────────────────────────────────────────────────────────────
PINNED = "PINNED"      # live == pinned
MOVED = "MOVED"        # live != pinned -> the catalog entry is stale
UNPROBED = "UNPROBED"  # no observation -> SKIPPED, not PASS

# There is deliberately NO fourth ROW verdict. INCONCLUSIVE here is a property of the RUN, not of
# a document: every row that exists has been compared by definition, so a per-row state nothing
# could ever produce would be vocabulary for its own sake. It is carried by the exit code and by
# the banner instead, which is where the reader meets it.

# Printed to STDERR, never stdout. --emit-probe-plan's stdout is JSON that the agent parses;
# a banner mixed into it would break the one caller this mode has.
NO_COMPARISON_BANNER = (
    "[HALF] --emit-probe-plan: NOTHING WAS COMPARED. This mode prints the list of documents an\n"
    "       agent must go and read; it does not read them, and it does not look at a single\n"
    "       pinned timestamp. Exit 2 -- deliberately not run. It is NOT a freshness result, and\n"
    "       a report produced after this run is still POLICY SNAPSHOT STALE."
)


def resolve_source_map(path: str | None = None) -> tuple[str, bool]:
    """Decide WHICH map to load, and say so. Returns (path, is_generic_starter).

    Three-way and never silent: an explicit --source-map wins, then your own source-map.json,
    then the shipped source-map.example.json. Nothing at all is INCONCLUSIVE rather than a pass,
    because a run with no map compares nothing.

    The starter case is the one that needs the banner. Its documents are placeholders, so a run
    against it can report every document "pinned" while having looked at none of yours -- a green
    freshness gate covering zero of your policy surface, which is this file's own failure mode
    turned one level inward.
    """
    if path:
        if not os.path.exists(path):
            print(f"!! INCONCLUSIVE: no source map at {path}. Nothing to compare.",
                  file=sys.stderr)
            raise SystemExit(EXIT_INCONCLUSIVE)
        return path, os.path.basename(path).endswith(".example.json")
    if os.path.exists(SOURCE_MAP):
        return SOURCE_MAP, False
    if os.path.exists(SOURCE_MAP_EXAMPLE):
        return SOURCE_MAP_EXAMPLE, True
    print("!! INCONCLUSIVE: no source-map.json and no source-map.example.json beside this "
          "script. Refusing to report zero coverage as success.", file=sys.stderr)
    raise SystemExit(EXIT_INCONCLUSIVE)


STARTER_MAP_BANNER = (
    "[STARTER] This is the GENERIC EXAMPLE map, not yours. Its documents are placeholders, so\n"
    "          every verdict below is about them and about none of your policy surface. Write\n"
    "          your own source-map.json beside this script before believing any result."
)


def load_source_map(path: str | None = None) -> dict:
    """Load and shape-check the source map.

    Shape-checked rather than trusted: if the file loses its `documents` array or an entry
    loses `pinned_modified`, the gate would otherwise pass by checking nothing.
    """
    resolved, is_starter = resolve_source_map(path)
    print(f"[map] {os.path.basename(resolved)}", file=sys.stderr)
    if is_starter:
        print(STARTER_MAP_BANNER, file=sys.stderr)
    with open(resolved, encoding="utf-8") as f:
        sm = json.load(f)

    # Both refusals below are INCONCLUSIVE, and now say so. They were already exiting non-zero --
    # a bare `raise SystemExit(str)` exits 1 by Python's convention, which happened to be the
    # right number -- but untyped, so nothing downstream could tell "the catalog is stale" from
    # "the comparison was vacuous". Those call for opposite actions: re-read the standards, or
    # restore a file.
    docs = sm.get("documents")
    if not isinstance(docs, list) or not docs:
        print("!! INCONCLUSIVE: source-map.json has no 'documents' array, so there is nothing to "
              "compare. Refusing to report zero coverage as success. Restore the file from git.",
              file=sys.stderr)
        raise SystemExit(EXIT_INCONCLUSIVE)

    required = ("id", "title", "uri", "pinned_modified", "binding")
    for i, d in enumerate(docs):
        missing = [k for k in required if k not in d]
        if missing:
            print(f"!! INCONCLUSIVE: source-map.json documents[{i}] ({d.get('id', '?')}) is "
                  f"missing {missing}. Every entry needs all of {list(required)} or the "
                  f"comparison is vacuous.", file=sys.stderr)
            raise SystemExit(EXIT_INCONCLUSIVE)
    return sm


def normalise_ts(ts) -> str:
    """Compare timestamps as strings, but tolerate the shapes Graph actually returns.

    Graph is inconsistent about the trailing 'Z' vs '+00:00' and about millisecond precision
    ('...:00Z' vs '...:00.000Z'). Comparing raw strings would report MOVED on a document that
    did not move -- a false alarm that trains the operator to ignore this gate, which is the
    worst outcome available.
    """
    if ts is None:
        return ""
    s = str(ts).strip()
    if s.endswith("+00:00"):
        s = s[:-6] + "Z"
    if s.endswith("Z"):
        s = s[:-1]
    if "." in s:
        head, _, frac = s.partition(".")
        frac = frac.rstrip("0")
        s = head if not frac else f"{head}.{frac}"
    return s


def compare(sm: dict, observed: dict) -> list[dict]:
    """observed maps document id -> lastModifiedDateTime (or None if the read failed)."""
    rows = []
    for d in sm["documents"]:
        live = observed.get(d["id"], None)
        if live is None:
            verdict = UNPROBED
        elif normalise_ts(live) == normalise_ts(d["pinned_modified"]):
            verdict = PINNED
        else:
            verdict = MOVED
        rows.append(
            {
                "id": d["id"],
                "title": d["title"],
                "binding": bool(d.get("binding")),
                "tier": d.get("tier", ""),
                "families": d.get("families", []),
                "pinned_modified": d["pinned_modified"],
                "live_modified": live,
                "uri": d["uri"],
                "verdict": verdict,
            }
        )
    return rows


def verdict_exit_code(rows: list[dict]) -> int:
    """MOVED on a binding document fails the gate; anything UNPROBED downgrades to SKIPPED.

    Zero rows is INCONCLUSIVE, and it comes FIRST. `all()` and `any()` over an empty sequence are
    the classic vacuous pass: with no rows, nothing MOVED and nothing was UNPROBED, so the
    original fell through to EXIT_OK and printed "0 pinned | 0 moved | 0 unprobed (fresh)". The
    load-time shape check makes that hard to reach through the CLI, but this function is the
    public one -- it is imported and called directly -- and a guarantee that lives only in a
    caller is not a guarantee.
    """
    if not rows:
        return EXIT_INCONCLUSIVE
    if any(r["verdict"] == MOVED and r["binding"] for r in rows):
        return EXIT_FAIL
    if any(r["verdict"] == UNPROBED for r in rows):
        return EXIT_SKIPPED
    return EXIT_OK


def emit_probe_plan(sm: dict) -> None:
    """The handshake: exactly what the agent must read, in a form it can work through."""
    plan = {
        "instruction": (
            "For each entry read the document at `uri` -- through whatever connector reaches "
            "your store -- and record its last-modified timestamp under observed[<id>]. If a "
            "read fails or the connector is unavailable, record null -- do NOT omit the key "
            "and do NOT guess. Then run: python freshness.py --probe-results <file>"
        ),
        "pinned_at": sm.get("pinned_at"),
        "probe": [{"id": d["id"], "title": d["title"], "uri": d["uri"]} for d in sm["documents"]],
        "observed": {d["id"]: None for d in sm["documents"]},
    }
    print(json.dumps(plan, indent=2))


def render(rows: list[dict], code: int, degraded: bool) -> None:
    order = {MOVED: 0, UNPROBED: 1, PINNED: 2}
    rows = sorted(rows, key=lambda r: (order[r["verdict"]], not r["binding"], r["id"]))

    moved = [r for r in rows if r["verdict"] == MOVED]
    unprobed = [r for r in rows if r["verdict"] == UNPROBED]
    pinned = [r for r in rows if r["verdict"] == PINNED]

    print("")
    print("POLICY FRESHNESS")
    print("-" * 78)
    for r in rows:
        mark = {MOVED: "!!", UNPROBED: "??", PINNED: "ok"}[r["verdict"]]
        bind = "binding" if r["binding"] else r["tier"] or "-"
        print(f"  [{mark}] {r['id']:<42} {bind}")
        if r["verdict"] == MOVED:
            print(f"         pinned {r['pinned_modified']}  ->  live {r['live_modified']}")
    print("-" * 78)
    print(f"  {len(pinned)} pinned | {len(moved)} moved | {len(unprobed)} unprobed")

    if moved:
        print("")
        print("  ACTION: re-read each MOVED document, update the affected family in your")
        print("  control catalog, then re-pin pinned_modified in source-map.json.")
        print("  Do NOT edit pinned_modified on its own -- that silences the alarm without")
        print("  refreshing the control text, which is the exact drift this gate prevents.")

    if degraded or unprobed:
        print("")
        print("  POLICY SNAPSHOT STALE -- not freshness-verified.")
        print("  Any report produced from this run must carry that banner on its face.")

    print("")
    # EXIT_FAIL now carries two meanings and must say which. They call for opposite actions:
    # re-read the standards, or go and find out why the comparison had no denominator.
    fail_text = ("(INCONCLUSIVE -- nothing was compared)" if not rows
                 else "(stale -- binding document moved)")
    print(f"  exit {code} " + {EXIT_OK: "(fresh)", EXIT_FAIL: fail_text,
                               EXIT_SKIPPED: "(passed WITH SKIPPED checks)"}[code])
    print("")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--source-map", default=None,
                    help="Path to a source map. Default: source-map.json beside this "
                         "script, else source-map.example.json.")
    ap.add_argument("--probe-results", help="JSON with an 'observed' map of id -> timestamp|null")
    ap.add_argument("--emit-probe-plan", action="store_true")
    ap.add_argument("--no-connector", action="store_true",
                    help="Declare up front that M365 is unavailable. Everything is UNPROBED "
                         "and the run exits 2. Honest degraded mode -- never a pass.")
    ap.add_argument("--json", action="store_true", help="emit machine-readable rows")
    args = ap.parse_args(argv)

    sm = load_source_map(args.source_map)

    if args.emit_probe_plan:
        emit_probe_plan(sm)
        # NOT EXIT_OK. This returned 0 having compared nothing whatsoever, and it is the FIRST
        # command in this file's own usage block -- so the easiest possible mistake, a CI step
        # that runs the documented first line, reported a green freshness gate forever while
        # reading not one live timestamp. Same shape as the eval that exited 0 with a warning
        # when its API key was absent.
        print(NO_COMPARISON_BANNER, file=sys.stderr)
        return EXIT_SKIPPED

    observed: dict = {}
    if args.no_connector:
        pass  # everything stays unprobed, by declaration
    elif args.probe_results:
        with open(args.probe_results, encoding="utf-8") as f:
            payload = json.load(f)
        observed = payload.get("observed", payload) or {}
        if not isinstance(observed, dict):
            raise SystemExit("--probe-results must contain an 'observed' object of id -> timestamp")
    else:
        ap.error("one of --probe-results, --emit-probe-plan or --no-connector is required")

    rows = compare(sm, observed)
    code = verdict_exit_code(rows)

    if args.json:
        print(json.dumps({"rows": rows, "exit_code": code}, indent=2))
    else:
        render(rows, code, degraded=args.no_connector)
    return code


if __name__ == "__main__":
    sys.exit(main())
