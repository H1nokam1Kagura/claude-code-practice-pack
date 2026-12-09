#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
rebuild_memory_index.py — priority-ordered index for Claude Code auto-memory.

Claude Code loads only the FIRST ~200 lines / ~25 KB of MEMORY.md at session start, then
truncates the rest. If you accumulate more memory than that, the tail silently stops loading.
This script regenerates MEMORY.md from each topic file's frontmatter and ORDERS it so the
highest-value entries survive the cut:

  1. Type grouping   — `feedback` (cross-cutting rules) first, then `project`, `reference`, `other`.
  2. Citation-centrality — within each section, entries cited by >= FLOAT_INBOUND_MIN other
                       memories (via [[name]] links) float to the top; leaf entries sink to the
                       bottom, where truncation is harmless.
  3. Per-file override — frontmatter `pin: true` force-floats an entry to the top of its section.

Priority is computed DYNAMICALLY from the live link graph on every run — it is never stored
per-memory. (A brand-new memory has 0 inbound citations at birth; a stored score would drift
the instant another memory cites it.)

SAFETY: this only ever WRITES MEMORY.md (via an atomic temp+rename, with a one-time .bak of any
pre-existing hand-authored MEMORY.md) — plus, in pinned-only mode, MEMORY-spokes.md, the same way.
Topic files are only ever READ — never modified or deleted.

TOPIC-FILE FRONTMATTER SCHEMA (YAML):
    ---
    name: kebab-case-slug          # the [[link]] target; defaults to the filename stem
    description: one-line summary   # becomes the index hook (truncated to HOOK_LIMIT)
    metadata:
      type: feedback | project | reference
      index: false                  # optional — keep on disk but omit from the index
      pin: true                     # optional — force-float to the top of its section
    ---
    <body…>  link related memories with [[their-name]]

CONFIG (CLI arg wins, else env var, else default):
    CLAUDE_MEMORY_DIR            memory dir (default: this script's own directory)   --dir PATH
    CLAUDE_MEMORY_HOOK_LIMIT     max index-hook chars                 (default 46)
    CLAUDE_MEMORY_FLOAT_INBOUND  float-to-top citation threshold      (default 3)
    CLAUDE_MEMORY_LINE_BUDGET    lines that load before truncation    (default 200)
    CLAUDE_MEMORY_MARGIN         stability-warning band around the cut (default 15)
    CLAUDE_MEMORY_HUB_PINNED_ONLY=1   pinned-only hub mode (default off)       --pinned-only
    CLAUDE_MEMORY_DOMAIN_TOKENS  domain-token file, pinned-only mode only (default: none) --domain-tokens FILE

PINNED-ONLY HUB MODE (opt-in; with it off, everything above is exactly as it was):
    The flat index fills MEMORY.md to the load budget with one short teaser per memory, and a teaser cut
    to a few dozen characters carries almost none of the rule it points at. This mode inverts that. The
    rebuild then owns TWO files:

      MEMORY.md         the HUB, the only part that auto-loads: a short header, then a ROUTER naming the
                        spoke file and what it holds, then ONLY the pinned memories, each on one line
                        rendered in full from its own `hub:` frontmatter (`hub_title:` for the link text).
                        The router comes FIRST because truncation eats the tail: if the hub is ever cut,
                        it loses individual lines, never the map that says the other memories exist.
      MEMORY-spokes.md  the SPOKES, not auto-loaded: every other indexed memory, grouped Domains /
                        Projects / Unpinned. A navigable map for on-demand recall.

    Every indexed memory lands in exactly one of the two (total reachability; the run says BUG if not).

    ROUTING per indexed topic file, first match wins:
      1. `pin: true|float|yes`                   -> hub
      2. `spoke: false`                          -> spoke, Unpinned (kept out of the domain group)
      3. `spoke: domains|projects`               -> that spoke group
      4. `pin: domain|sink`                      -> spoke, Domains
      5. filename stem starts with a domain token -> spoke, Domains (no tokens by default)
      6. `type: project`                         -> spoke, Projects
      7. otherwise                               -> spoke, Unpinned

    REFUSALS (message on stderr, exit 2, NEITHER file written):
      - a pinned hub line longer than PIN_LINE_MAX characters. A pinned line is the whole rule in context,
        so it is refused rather than trimmed; shorten its `hub:` frontmatter.
      - an existing MEMORY-spokes.md this tool did not generate. It is never overwritten or moved; rename
        it and re-run.
      - a domain-token file that was named but cannot be read. An unreadable list is not an empty list.

    DOMAIN TOKENS are a config input with an empty default: a UTF-8 file, one token per line, `#` comments
    and blank lines ignored. A filename routes to Domains when its stem (after any feedback_/project_/
    reference_ prefix) starts with a token, compared on its first one or two `_`/`-`-separated words.

USAGE:  python rebuild_memory_index.py [--dir PATH] [--pinned-only] [--domain-tokens FILE]
Pure stdlib — no dependencies, any Python 3.6+. Safe to run on every memory write.
"""
import os, re, glob, io, sys


def _env_int(name, default):
    try:
        return int(os.environ.get(name, ""))
    except ValueError:
        return default


def _resolve_dir():
    for i, a in enumerate(sys.argv):
        if a == "--dir" and i + 1 < len(sys.argv):
            return sys.argv[i + 1]
        if a.startswith("--dir="):
            return a.split("=", 1)[1]
    return os.environ.get("CLAUDE_MEMORY_DIR") or os.path.dirname(os.path.abspath(__file__))


MEM = _resolve_dir()
HOOK_LIMIT = _env_int("CLAUDE_MEMORY_HOOK_LIMIT", 46)
FLOAT_INBOUND_MIN = _env_int("CLAUDE_MEMORY_FLOAT_INBOUND", 3)
LINE_BUDGET = _env_int("CLAUDE_MEMORY_LINE_BUDGET", 200)
# Entries landing within this many lines of the cut are "borderline" — a small unrelated memory
# change could flip them across the load boundary. The rebuild warns so you can `pin` the ones that
# matter. Keep LINE_BUDGET a little under the real 200 (e.g. 185) to bank headroom.
MARGIN = _env_int("CLAUDE_MEMORY_MARGIN", 15)


def parse(txt, fp):
    """Return (name, type, description, indexed, pin) from a topic file's frontmatter `txt`."""
    m = re.match(r"^---\s*\n(.*?)\n---", txt, re.S)
    fm = m.group(1) if m else ""

    def grab(k):
        # value match uses [ \t]* (not \s*) so an EMPTY field can't bleed onto the next line.
        mm = re.search(r"^[ \t]*%s:[ \t]*(.*)$" % k, fm, re.M)
        return mm.group(1).strip().strip('"').strip() if mm else ""

    name = grab("name") or os.path.splitext(os.path.basename(fp))[0]
    desc = grab("description").replace('\\"', '"').replace('\\', '')
    indexed = not re.search(r"^\s*index:\s*false", fm, re.M)
    pin = grab("pin").lower()
    t = "other"
    for line in fm.splitlines():
        s = line.strip()
        if s.startswith("type:") and "node_type" not in s:
            t = s.split("type:", 1)[1].strip() or "other"
            break
    return name, t, desc, indexed, pin


def title(name):
    s = re.sub(r"^(feedback|project|reference)_", "", name).replace("_", " ").strip()
    return s[:1].upper() + s[1:]


def hook(desc, limit=None):
    limit = HOOK_LIMIT if limit is None else limit
    d = " ".join(desc.split())
    if len(d) <= limit:
        return d
    cut = d[:limit]
    for sep in ["; ", ". ", " — ", ", ", " "]:
        idx = cut.rfind(sep)
        if idx > limit * 0.45:
            return cut[:idx].rstrip(" ;.,—") + " …"
    return cut.rstrip() + " …"


def main():
    files = sorted(f for f in glob.glob(os.path.join(MEM, "*.md"))
                   if os.path.basename(f) != "MEMORY.md")
    if not files:
        sys.stderr.write("no topic files in %s\n" % MEM)
        return

    # Pass 1: read each file ONCE (error-safe; handle closed promptly), parse, and skip non-memory
    # files (no frontmatter) or any file that fails to parse — a single bad file must never crash a
    # rebuild that runs on every memory write.
    meta = {}
    txts = {}
    skipped = []
    for fp in files:
        try:
            with io.open(fp, encoding="utf-8", errors="replace") as fh:
                txt = fh.read()
        except (IOError, OSError) as e:
            skipped.append("%s: unreadable (%s)" % (os.path.basename(fp), e))
            continue
        if not re.match(r"^---\s*\n.*?\n---", txt, re.S):
            continue  # not a memory (no frontmatter) — ignore stray .md files silently
        try:
            meta[fp] = parse(txt, fp)
            txts[fp] = txt
        except Exception as e:  # never let one malformed file abort the whole rebuild
            skipped.append("%s: parse error (%s)" % (os.path.basename(fp), e))
    files = [fp for fp in files if fp in meta]

    # Duplicate `name:` slugs collide in the citation graph (one overwrites the other) and mis-count.
    seen, dup_names = {}, []
    for fp in files:
        nm = meta[fp][0]
        if nm in seen:
            dup_names.append("%s & %s share name '%s'"
                             % (os.path.basename(seen[nm]), os.path.basename(fp), nm))
        else:
            seen[nm] = fp

    # Build the inbound-citation graph (count [[name]] links FROM active memories).
    inbound = {meta[fp][0]: 0 for fp in files}
    for fp in files:
        name, t, desc, indexed, pin = meta[fp]
        if not indexed:
            continue
        for tgt in set(re.findall(r"\[\[([A-Za-z0-9_-]+)\]\]", txts[fp])):
            if tgt in inbound and tgt != name:
                inbound[tgt] += 1

    # Pass 2: bucket by type.
    groups = {"feedback": [], "project": [], "reference": [], "other": []}
    dropped = 0
    for fp in files:
        name, t, desc, indexed, pin = meta[fp]
        if not indexed:
            dropped += 1
            continue
        ib = inbound.get(name, 0)
        row = (title(name), os.path.basename(fp), hook(desc), ib, pin)
        (groups[t] if t in groups else groups["other"]).append(row)

    def sortkey(r):
        # pinned + cited hubs (>= FLOAT_INBOUND_MIN) float to the top of the section, then alphabetical.
        floated = 0 if (r[4] in ("true", "float", "yes") or r[3] >= FLOAT_INBOUND_MIN) else 1
        return (floated, r[0].lower())

    order = [("feedback", "Feedback"), ("project", "Project"),
             ("reference", "Reference"), ("other", "Other")]
    out = ["# Memory Index",
           "_One line per memory; detail in each topic file. Superseded ones kept on disk (banner), omitted here._",
           "_Cross-cutting rules float first; within each section, memories cited by others float up and leaf "
           "entries sink — only the first %d lines load, so the least-referenced tail is the disposable one. "
           "`pin: true` locks an entry to the top._" % LINE_BUDGET]
    total = 0
    lineno = {}
    for key, label in order:
        rows = sorted(groups[key], key=sortkey)
        if not rows:
            continue
        out.append("")
        out.append("## " + label)
        for ttl, fn, hk, ib, pin in rows:
            out.append("- [%s](%s) — %s" % (ttl, fn, hk))
            lineno[fn] = len(out)
            total += 1

    content = "\n".join(out).rstrip() + "\n"
    path = os.path.join(MEM, "MEMORY.md")
    lines = content.count("\n")

    # Write ONLY if changed — idempotent; a no-op edit won't churn MEMORY.md or re-trigger anything.
    try:
        with io.open(path, encoding="utf-8", errors="replace") as fh:
            prev = fh.read()
    except (IOError, OSError):
        prev = None
    changed = (prev != content)
    if changed:
        # One-time safety net: if an existing MEMORY.md does NOT look like one this tool generated
        # (someone hand-authored it), preserve it as MEMORY.md.bak before the first overwrite. Never
        # clobber an existing .bak. Topic files are only ever READ — never touched.
        bak = path + ".bak"
        if prev is not None and not prev.lstrip().startswith("# Memory Index") and not os.path.exists(bak):
            try:
                with io.open(bak, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(prev)
                print("  safety: backed up your existing (non-generated) MEMORY.md -> MEMORY.md.bak")
            except (IOError, OSError):
                pass
        tmp = path + ".tmp"
        with io.open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        os.replace(tmp, path)  # atomic swap — a crash mid-write never corrupts MEMORY.md

    # --- robustness self-checks (advisory; never fatal) ---
    dropped_cited = []   # cited entries already past the cut (must pin or they're lost)
    borderline = []      # non-pinned entries within MARGIN of the cut (could flip on a small change)
    schema = []          # frontmatter drift that will mis-index quietly
    for fp in files:
        name, t, desc, indexed, pin = meta[fp]
        if not indexed:
            continue
        bn = os.path.basename(fp)
        lp = lineno.get(bn, 0)
        ib = inbound.get(name, 0)
        if not desc:
            schema.append("%s: blank `description` (empty index hook)" % bn)
        elif t == "other" and re.match(r"^(feedback|project|reference)_", bn):
            schema.append("%s: filename implies a type but `type:` is missing/unrecognized" % bn)
        if pin in ("true", "float", "yes"):
            continue
        if ib >= FLOAT_INBOUND_MIN and lp > LINE_BUDGET:
            dropped_cited.append((ib, lp, name))
        elif LINE_BUDGET - MARGIN <= lp <= LINE_BUDGET + MARGIN:
            borderline.append((ib, lp, name))

    print("entries=%d dropped=%d bytes=%d lines=%d budget=%d%s"
          % (total, dropped, len(content.encode("utf-8")), lines, LINE_BUDGET,
             "" if changed else " (unchanged, not rewritten)"))
    if lines > LINE_BUDGET:
        print("  note: %d lines exceed the %d-line load budget — the tail will not auto-load." % (lines, LINE_BUDGET))
    if dropped_cited:
        print("  WARNING: %d well-cited memor%s fell past the cut (dropped) — add `pin: true` to protect:"
              % (len(dropped_cited), "y" if len(dropped_cited) == 1 else "ies"))
        for ib, lp, nm in sorted(dropped_cited, reverse=True):
            print("    line=%d inbound=%d %s" % (lp, ib, nm))
    if borderline:
        print("  STABILITY: %d entr%s within %d lines of the cut — a small change could flip them across it; `pin: true` to lock:"
              % (len(borderline), "y" if len(borderline) == 1 else "ies", MARGIN))
        for ib, lp, nm in sorted(borderline, reverse=True):
            print("    line=%d [%s] inbound=%d %s" % (lp, "loaded" if lp <= LINE_BUDGET else "dropped", ib, nm))
    if schema:
        print("  SCHEMA: %d file(s) may mis-index — fix frontmatter:" % len(schema))
        for w in schema[:12]:
            print("    " + w)
    if dup_names:
        print("  DUPLICATE names (citation counts collide — rename one):")
        for w in dup_names[:12]:
            print("    " + w)
    if skipped:
        print("  SKIPPED %d file(s) (unreadable or unparseable — left out of the index):" % len(skipped))
        for w in skipped[:12]:
            print("    " + w)


# ---------------------------------------------------------------------------------------------------
# PINNED-ONLY HUB MODE. Everything below is reached only when the mode is switched on; main() above is
# the flat index and is deliberately left exactly as it was, so the default output cannot drift.
# ---------------------------------------------------------------------------------------------------
PRIMARY_NAME = "MEMORY.md"
SPOKE_NAME = "MEMORY-spokes.md"
HUB_HEADER = "# Memory Index"
SPOKE_HEADER = "# Memory Spokes"
# One pinned hub line, at most. Matches the per-line limit check_memory_hygiene.py warns on, so a hub
# this mode writes never trips that check.
PIN_LINE_MAX = 200
PIN_FLOAT = ("true", "float", "yes")
UNPINNED_ORDER = [("feedback", "Feedback"), ("reference", "Reference"),
                  ("project", "Project"), ("other", "Other")]


def _arg_value(flag):
    for i, a in enumerate(sys.argv):
        if a == flag and i + 1 < len(sys.argv):
            return sys.argv[i + 1]
        if a.startswith(flag + "="):
            return a.split("=", 1)[1]
    return None


def pinned_only_enabled():
    if "--pinned-only" in sys.argv:
        return True
    return os.environ.get("CLAUDE_MEMORY_HUB_PINNED_ONLY", "").strip().lower() in ("1", "true", "yes", "on")


class Refusal(Exception):
    """A condition under which the pinned-only rebuild writes nothing at all."""


def load_domain_tokens():
    """The domain-token set: from --domain-tokens, else CLAUDE_MEMORY_DOMAIN_TOKENS, else EMPTY. A file that
    was named but cannot be read is a Refusal, because an unreadable list would otherwise route nothing and
    look exactly like a list that matched nothing."""
    path = _arg_value("--domain-tokens") or os.environ.get("CLAUDE_MEMORY_DOMAIN_TOKENS") or ""
    if not path.strip():
        return set()
    try:
        with io.open(path, encoding="utf-8-sig") as fh:
            raw = fh.read()
    except (IOError, OSError) as e:
        raise Refusal("domain-token file %s could not be read (%s)" % (path, e))
    tokens = set()
    for line in raw.splitlines():
        t = line.split("#", 1)[0].strip().lower().replace("-", "_")
        if t:
            tokens.add(t)
    return tokens


def domain_token(fname, tokens):
    """The token a filename routes on, hyphenated for display, or None."""
    if not tokens:
        return None
    stem = re.sub(r"\.md$", "", fname)
    stem = re.sub(r"^(feedback|project|reference)_", "", stem).lower()
    parts = re.split(r"[_-]", stem)
    two = "_".join(parts[:2])
    if len(parts) >= 2 and two in tokens:
        return two.replace("_", "-")
    if parts[0] in tokens:
        return parts[0].replace("_", "-")
    return None


def parse_pinned(txt):
    """(spoke, hub_title, hub) from frontmatter — the keys only pinned-only mode reads."""
    m = re.match(r"^---\s*\n(.*?)\n---", txt, re.S)
    fm = m.group(1) if m else ""

    def grab(k):
        mm = re.search(r"^[ \t]*%s:[ \t]*(.*)$" % k, fm, re.M)
        return mm.group(1).strip().strip('"').strip().replace('\\"', '"') if mm else ""
    return grab("spoke").lower(), grab("hub_title"), grab("hub")


def route(t, pin, spoke, fname, tokens):
    """'hub', 'domains', 'projects' or 'unpinned'. First match wins (see the module docstring)."""
    if pin in PIN_FLOAT:
        return "hub"
    if spoke == "false":
        return "unpinned"
    if spoke in ("domain", "domains"):
        return "domains"
    if spoke in ("project", "projects"):
        return "projects"
    if pin in ("domain", "sink"):
        return "domains"
    if domain_token(fname, tokens):
        return "domains"
    if t == "project":
        return "projects"
    return "unpinned"


def wrap_tokens(tokens, width=170, sep=" · "):
    """Pack router tokens into lines under the per-line limit."""
    lines, cur = [], ""
    for t in tokens:
        add = (sep if cur else "") + t
        if cur and len(cur) + len(add) > width:
            lines.append(cur)
            cur = t
        else:
            cur += add
    if cur:
        lines.append(cur)
    return lines


def _read_or_none(path):
    try:
        with io.open(path, encoding="utf-8", errors="replace", newline="") as fh:
            return fh.read()
    except (IOError, OSError):
        return None


def _write_atomic(path, prev, content):
    """Atomic temp+rename; returns whether the file changed. The caller has already decided it may."""
    if prev == content:
        return False
    tmp = path + ".tmp"
    with io.open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
    os.replace(tmp, path)
    return True


def build_pinned(mem_dir, tokens):
    """Read the store and return everything both files and the report need. Reads only."""
    skip = {PRIMARY_NAME.lower(), SPOKE_NAME.lower()}
    files = sorted(f for f in glob.glob(os.path.join(mem_dir, "*.md")) if os.path.basename(f).lower() not in skip)
    meta, txts, extra, skipped = {}, {}, {}, []
    for fp in files:
        try:
            with io.open(fp, encoding="utf-8", errors="replace") as fh:
                txt = fh.read()
        except (IOError, OSError) as e:
            skipped.append("%s: unreadable (%s)" % (os.path.basename(fp), e))
            continue
        if not re.match(r"^---\s*\n.*?\n---", txt, re.S):
            continue
        try:
            meta[fp] = parse(txt, fp)
            extra[fp] = parse_pinned(txt)
            txts[fp] = txt
        except Exception as e:  # one malformed file never aborts the rebuild
            skipped.append("%s: parse error (%s)" % (os.path.basename(fp), e))
    files = [fp for fp in files if fp in meta]

    seen, dup_names = {}, []
    for fp in files:
        nm = meta[fp][0]
        if nm in seen:
            dup_names.append("%s & %s share name '%s'" % (os.path.basename(seen[nm]), os.path.basename(fp), nm))
        else:
            seen[nm] = fp

    inbound = {meta[fp][0]: 0 for fp in files}
    for fp in files:
        name, t, desc, indexed, pin = meta[fp]
        if not indexed:
            continue
        for tgt in set(re.findall(r"\[\[([A-Za-z0-9_-]+)\]\]", txts[fp])):
            if tgt in inbound and tgt != name:
                inbound[tgt] += 1

    hub = {k: [] for k, _ in UNPINNED_ORDER}
    unpinned = {k: [] for k, _ in UNPINNED_ORDER}
    dom_groups, dom_untagged, projects = {}, [], []
    dropped, schema = 0, []
    for fp in files:
        name, t, desc, indexed, pin = meta[fp]
        if not indexed:
            dropped += 1
            continue
        bn = os.path.basename(fp)
        spoke, hub_title, hub_line = extra[fp]
        tkey = t if t in hub else "other"
        if not desc and not (pin in PIN_FLOAT and hub_line):
            schema.append("%s: blank `description` (empty index hook)" % bn)
        elif t == "other" and re.match(r"^(feedback|project|reference)_", bn):
            schema.append("%s: filename implies a type but `type:` is missing/unrecognized" % bn)
        row = (title(name), bn, hook(desc), inbound.get(name, 0))
        dest = route(t, pin, spoke, bn, tokens)
        if dest == "hub":
            if hub_line:
                row = (hub_title or title(name), bn, " ".join(hub_line.split()), row[3])
            hub[tkey].append(row)
        elif dest == "projects":
            projects.append(row)
        elif dest == "domains":
            tok = domain_token(bn, tokens)
            if tok:
                dom_groups.setdefault(tok, []).append(row)
            else:
                dom_untagged.append(row)
        else:
            unpinned[tkey].append(row)

    by_name = lambda r: r[0].lower()

    # ---- the hub: header, router FIRST, then the pinned rows ----
    n_dom = sum(len(v) for v in dom_groups.values()) + len(dom_untagged)
    n_unpinned = sum(len(v) for v in unpinned.values())
    out = [HUB_HEADER,
           "_One line per memory; detail in each topic file. Superseded ones kept on disk (banner), omitted here._",
           "_PINNED-ONLY HUB (auto-loaded): only `pin: true` memories, each in full from its `hub:` line. Every "
           "other live memory is in `%s` and reached on demand; unpinned is not deprecated._" % SPOKE_NAME,
           "_The router comes first because truncation eats the tail, so the map is never what gets cut._",
           "",
           "## Spokes — recall on demand (in `%s`, NOT auto-loaded)" % SPOKE_NAME,
           "_When a topic below is active, open `%s` and read the matching entry, then its topic file._" % SPOKE_NAME]
    if n_dom:
        out.append("- **Domains / themes** (%d):" % n_dom)
        for wl in wrap_tokens(sorted(dom_groups.keys()) + (["(untagged)"] if dom_untagged else [])):
            out.append("  " + wl)
    if projects:
        out.append("- **Projects** (%d): all project memories → `%s` ## Projects" % (len(projects), SPOKE_NAME))
    if n_unpinned:
        parts = " + ".join("%d `%s`" % (len(unpinned[k]), k) for k, _ in UNPINNED_ORDER if unpinned[k])
        out.append("- **Unpinned** (%s — live, recalled on demand) → `%s` ## Unpinned" % (parts, SPOKE_NAME))
    hub_total = 0
    for key, label in UNPINNED_ORDER:
        rows = sorted(hub[key], key=by_name)
        if not rows:
            continue
        out.append("")
        out.append("## Pinned " + label.lower())
        for ttl, fn, hk, ib in rows:
            out.append("- [%s](%s) — %s" % (ttl, fn, hk))
            hub_total += 1
    hub_content = "\n".join(out).rstrip() + "\n"

    # ---- the spokes ----
    sp = [SPOKE_HEADER,
          "_On-demand memories — NOT auto-loaded. The hub (`%s`) routes here. Full text in the topic files; "
          "`pin: true` plus a `hub:` line in a topic file moves it into the hub._" % PRIMARY_NAME]
    spoke_total = 0
    if n_dom:
        sp += ["", "## Domains / themes"]
        for tok in sorted(dom_groups.keys()):
            for ttl, fn, hk, ib in sorted(dom_groups[tok], key=by_name):
                sp.append("- [%s](%s) — %s" % (ttl, fn, hk))
                spoke_total += 1
        for ttl, fn, hk, ib in sorted(dom_untagged, key=by_name):
            sp.append("- [%s](%s) — %s" % (ttl, fn, hk))
            spoke_total += 1
    if projects:
        sp += ["", "## Projects"]
        for ttl, fn, hk, ib in sorted(projects, key=by_name):
            sp.append("- [%s](%s) — %s" % (ttl, fn, hk))
            spoke_total += 1
    if n_unpinned:
        sp += ["", "## Unpinned — recall on demand"]
        for key, label in UNPINNED_ORDER:
            rows = unpinned[key]
            if not rows:
                continue
            sp.append("### " + label)
            # Cited memories first, as in the flat index, then alphabetical.
            for ttl, fn, hk, ib in sorted(rows, key=lambda r: (0 if r[3] >= FLOAT_INBOUND_MIN else 1, r[0].lower())):
                sp.append("- [%s](%s) — %s" % (ttl, fn, hk))
                spoke_total += 1
    spoke_content = "\n".join(sp).rstrip() + "\n"

    return {
        "hub": hub_content, "spokes": spoke_content, "hub_total": hub_total, "spoke_total": spoke_total,
        "indexed": sum(1 for fp in files if meta[fp][3]), "dropped": dropped, "schema": schema,
        "dup_names": dup_names, "skipped": skipped, "unpinned": n_unpinned,
    }


def main_pinned():
    """Pinned-only rebuild. Returns the exit code: 0 written or unchanged, 2 refused (nothing written)."""
    try:
        tokens = load_domain_tokens()
        b = build_pinned(MEM, tokens)

        # Refusals come before ANY write, so a refused run leaves both files exactly as they were.
        long_pins = [l for l in b["hub"].splitlines() if l.startswith("- [") and len(l) > PIN_LINE_MAX]
        if long_pins:
            msgs = []
            for l in long_pins:
                m = re.search(r"\]\(([^)]+)\)", l)
                msgs.append("pinned line for %s is %d chars (> %d) -- shorten its `hub:` frontmatter"
                            % (m.group(1) if m else "?", len(l), PIN_LINE_MAX))
            raise Refusal("; ".join(msgs))

        ppath = os.path.join(MEM, PRIMARY_NAME)
        spath = os.path.join(MEM, SPOKE_NAME)
        pprev = _read_or_none(ppath)
        sprev = _read_or_none(spath)
        if os.path.exists(spath) and (sprev is None or not sprev.lstrip().startswith(SPOKE_HEADER)):
            raise Refusal("%s exists and was not generated by this tool (it does not start with '%s'); it is "
                          "never overwritten or moved -- rename it and re-run" % (spath, SPOKE_HEADER))
    except Refusal as e:
        # stderr, not stdout: a hook runner that surfaces only stderr on a blocking exit would otherwise
        # show the refusal as an empty message.
        sys.stderr.write("  REFUSED: %s\n" % e)
        sys.stderr.write("  Nothing written; the previous %s / %s stay in place.\n" % (PRIMARY_NAME, SPOKE_NAME))
        return 2

    # The same one-time safety net as the flat index: a hand-authored MEMORY.md is kept as MEMORY.md.bak
    # before the first overwrite, and an existing .bak is never clobbered.
    bak = ppath + ".bak"
    if pprev is not None and pprev != b["hub"] and not pprev.lstrip().startswith(HUB_HEADER) \
            and not os.path.exists(bak):
        try:
            with io.open(bak, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(pprev)
            print("  safety: backed up your existing (non-generated) MEMORY.md -> MEMORY.md.bak")
        except (IOError, OSError):
            pass
    # Spokes first: if the second write fails, the hub still describes the store as it was.
    schanged = _write_atomic(spath, sprev, b["spokes"])
    pchanged = _write_atomic(ppath, pprev, b["hub"])

    state = []
    if not pchanged:
        state.append("MEMORY.md unchanged")
    if not schanged:
        state.append("spokes unchanged")
    hub_lines = b["hub"].count("\n")
    print("mode=pinned-only hub_entries=%d spoke_entries=%d unpinned=%d dropped=%d hub_lines=%d hub_bytes=%d "
          "budget=%d domain_tokens=%d%s"
          % (b["hub_total"], b["spoke_total"], b["unpinned"], b["dropped"], hub_lines,
             len(b["hub"].encode("utf-8")), LINE_BUDGET, len(tokens),
             (" (" + ", ".join(state) + ", not rewritten)") if state else ""))
    if b["hub_total"] + b["spoke_total"] != b["indexed"]:
        print("  BUG: %d indexed memories but %d placed (hub %d + spoke %d) -- an entry was lost, do not trust "
              "this run." % (b["indexed"], b["hub_total"] + b["spoke_total"], b["hub_total"], b["spoke_total"]))
    if hub_lines > LINE_BUDGET:
        print("  note: the hub is %d lines, over the %d-line budget -- un-pin something; the router is first, so "
              "only pinned lines past the cut are lost." % (hub_lines, LINE_BUDGET))
    for label, content in ((PRIMARY_NAME, b["hub"]), (SPOKE_NAME, b["spokes"])):
        longs = [(i + 1, len(l)) for i, l in enumerate(content.splitlines()) if len(l) > PIN_LINE_MAX]
        if longs:
            print("  LONG LINES in %s (> %d chars): %s"
                  % (label, PIN_LINE_MAX, ", ".join("line %d=%d" % x for x in longs)))
    if b["schema"]:
        print("  SCHEMA: %d file(s) may mis-index -- fix frontmatter:" % len(b["schema"]))
        for w in b["schema"][:12]:
            print("    " + w)
    if b["dup_names"]:
        print("  DUPLICATE names (citation counts collide -- rename one):")
        for w in b["dup_names"][:12]:
            print("    " + w)
    if b["skipped"]:
        print("  SKIPPED %d file(s) (unreadable or unparseable -- left out of the index):" % len(b["skipped"]))
        for w in b["skipped"][:12]:
            print("    " + w)
    return 0


if __name__ == "__main__":
    if pinned_only_enabled():
        sys.exit(main_pinned())
    main()
