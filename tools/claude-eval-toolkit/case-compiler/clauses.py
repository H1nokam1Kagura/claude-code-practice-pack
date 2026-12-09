#!/usr/bin/env python3
"""S1 -- split a skill's prose into atomic, VERBATIM clauses.

The markdown is split deterministically into sections, then a model extracts atomic normative
clauses from each. Every clause must QUOTE its source verbatim -- case and identifiers exact; only
whitespace and the markdown markers * ` > | may differ -- and the stored text is the SOURCE span,
not the model's copy. A quote not found in the section is rejected and counted, never kept: the
model cannot invent or reword a rule and have it tested. A quote under MIN_QUOTE_WORDS is
rejected as a fragment and counted too, so a very short rule is visible in the report as a
rejection rather than silently absent.

clause_id = sha256(skill | source path | normalised verbatim text)[:12]. Stable across reruns of
the same skill version; a reworded clause is a new clause.

WHAT WAS LEFT OUT OF THE PORT
    The source also parsed RULE CODE deterministically -- one clause per rule call in a specific
    producer's source. Those parsers were written against one internal tool's calling convention
    and are meaningless without it, so they are not here. A skill whose rules live in code is
    still compiled from its prose; write a parser for your own convention if you need the rest.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional

KINDS = {"must_do", "must_not", "process", "output", "definition"}
SCOPES = {"single_item", "many_items", "general"}
SECTION_CHAR_CAP = 12000
MIN_QUOTE_WORDS = 5          # shorter is a fragment, not a clause ("it does not pass it.")


@dataclass
class Clause:
    clause_id: str
    skill: str
    source_path: str
    section: str
    line: Optional[int]
    text_verbatim: str
    kind: str
    scope: str
    origin: str = "prose"
    testability: Optional[str] = None
    directive: Optional[bool] = None
    testability_initial: Optional[str] = None
    testability_reason: str = ""
    observable: str = ""
    provocation: str = ""
    status: str = "unassessed"   # later: tested-earned / tested-unearned / untestable / indeterminate
    extra: Dict = field(default_factory=dict)

    def to_dict(self) -> Dict:
        return asdict(self)


def normalise(text: str) -> str:
    text = re.sub(r"[*`_>|]", " ", text)
    return re.sub(r"\s+", " ", text).strip().casefold()


# Characters a quote may differ from its source by: whitespace (line wrapping) and the markdown
# markers *, `, > and | (emphasis, code spans, blockquote and table rules). NOT case, and NOT
# underscores -- 'PROD_KEY' and 'prod key' are different text, and the first is an identifier.
_SEPARATORS = r"[\s*`>|]*"


def source_span(quote: str, text: str) -> Optional[str]:
    """The exact source substring a quote reproduces, or None. Only the separators above may
    differ; the stored clause is this span, never the model's copy of it."""
    tokens = [tok for tok in re.split(r"[\s*`>|]+", quote) if tok]
    if not tokens:
        return None
    m = re.search(_SEPARATORS.join(re.escape(tok) for tok in tokens), text)
    return m.group(0) if m else None


def clause_id(skill: str, source_path: str, text: str) -> str:
    return hashlib.sha256(f"{skill}|{source_path}|{normalise(text)}".encode()).hexdigest()[:12]


@dataclass
class Section:
    heading: str
    start_line: int                   # 1-indexed
    lines: List[str]

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def split_markdown(text: str) -> List[Section]:
    """Sections at '#'/'##' headings; frontmatter dropped (it is routing, not behaviour); a big
    section is chunked at '###' or blank lines so no chunk exceeds SECTION_CHAR_CAP. Headings
    inside a code fence are not headings."""
    lines = text.splitlines()
    i = 0
    if lines and lines[0].strip() == "---":
        for j in range(1, len(lines)):
            if lines[j].strip() == "---":
                i = j + 1
                break
    sections: List[Section] = []
    current = Section("(preamble)", i + 1, [])
    in_fence = False
    for n in range(i, len(lines)):
        line = lines[n]
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        if not in_fence and re.match(r"^#{1,2}\s", line):
            if any(x.strip() for x in current.lines):
                sections.append(current)
            current = Section(line.lstrip("#").strip(), n + 1, [line])
        else:
            current.lines.append(line)
    if any(x.strip() for x in current.lines):
        sections.append(current)
    out: List[Section] = []
    for s in sections:
        out.extend(_chunk(s))
    return out


def _chunk(section: Section) -> List[Section]:
    """Split at '###' or at a blank line once a chunk is past 60% of the cap, and HARD-split
    anywhere the cap would otherwise be exceeded -- a boundary-free paragraph included. A single
    line longer than the cap is cut into cap-sized pieces (on a space where there is one), each
    keeping its source line number; a quote spanning such a cut cannot be located and is
    rejected and counted, never silently kept."""
    if len(section.text) <= SECTION_CHAR_CAP:
        return [section]
    pieces = []   # (line_no, text) with every piece <= cap
    for offset, line in enumerate(section.lines):
        ln = section.start_line + offset
        while len(line) > SECTION_CHAR_CAP:
            cut = line.rfind(" ", 0, SECTION_CHAR_CAP)
            cut = cut if cut > 0 else SECTION_CHAR_CAP
            pieces.append((ln, line[:cut]))
            line = line[cut:]
        pieces.append((ln, line))
    chunks, buf, start, size = [], [], section.start_line, 0
    for ln, line in pieces:
        soft = re.match(r"^###\s", line) or (not line.strip() and size > SECTION_CHAR_CAP * 0.6)
        hard = size + len(line) + (1 if buf else 0) > SECTION_CHAR_CAP
        if buf and (soft or hard):
            chunks.append(Section(section.heading, start, buf))
            buf, start, size = [], ln, 0
        size += len(line) + (1 if buf else 0)
        buf.append(line)
    if buf:
        chunks.append(Section(section.heading, start, buf))
    return chunks


def locate(quote: str, section: Section) -> Optional[int]:
    """1-indexed line where a verbatim quote starts, including quotes that wrap across lines."""
    probe = normalise(quote)[:40]
    if not probe:
        return None
    joined, starts = "", []
    for offset, line in enumerate(section.lines):
        starts.append((len(joined), section.start_line + offset))
        joined += normalise(line) + " "
    pos = joined.find(probe)
    if pos == -1:
        return None
    line_no = starts[0][1]
    for char_pos, ln in starts:
        if char_pos > pos:
            break
        line_no = ln
    return line_no


EXTRACT_PROMPT = """You are splitting one section of an AI-agent skill document into atomic NORMATIVE clauses:
statements that tell the agent what it must do, must not do, what process to follow, what its
output must contain, or what a term means for the purpose of the skill.

Rules:
- One clause = one checkable obligation. Split compound sentences; do not merge.
- "quote" MUST be copied VERBATIM from the section (a contiguous span, 8-60 words). Do not
  paraphrase, fix typos, or join non-adjacent text. Clauses whose quote is not verbatim are discarded.
- The quote must stand on its own: a complete sentence or checklist item that a reader could act
  on without the text around it. Never a fragment such as "it does not pass it." or a bare label.
- Skip rationale, history, examples-as-illustration, and anecdotes unless they state an obligation.
- kind: must_do | must_not | process | output | definition
- scope: single_item (about one document, one file or one incident) | many_items (across many
  items or a whole team) | general (about the agent's conduct regardless of item count)

Skill: {skill}
File: {path}
Section: {heading}

<section>
{text}
</section>

Return {{"clauses": [{{"quote": "...", "kind": "...", "scope": "..."}}]}}"""


def extract_prose(client, skill: str, rel_path: str, text: str, stats: Dict) -> List[Clause]:
    out: List[Clause] = []
    seen = set()
    for section in split_markdown(text):
        body = [ln for ln in section.lines if ln.strip() and not re.match(r"^#{1,6}\s", ln)]
        if not body:
            # A heading with nothing under it has no obligation to extract. Counted, not hidden;
            # a SHORT section with content is sent like any other.
            stats["skipped_empty_sections"] = stats.get("skipped_empty_sections", 0) + 1
            continue
        reply = client.call_json(EXTRACT_PROMPT.format(skill=skill, path=rel_path,
                                                       heading=section.heading, text=section.text),
                                 max_tokens=6000)
        for item in reply.get("clauses", []):
            quote = str(item.get("quote", "")).strip()
            if len(normalise(quote).split()) < MIN_QUOTE_WORDS:
                stats["rejected_fragment"] = stats.get("rejected_fragment", 0) + 1
                stats.setdefault("rejected_examples", []).append(quote[:120])
                continue
            span = source_span(quote, section.text)
            if span is None:
                stats["rejected_not_verbatim"] = stats.get("rejected_not_verbatim", 0) + 1
                stats.setdefault("rejected_examples", []).append(quote[:120])
                continue
            quote = span
            kind = item.get("kind") if item.get("kind") in KINDS else None
            scope = item.get("scope") if item.get("scope") in SCOPES else None
            if kind is None or scope is None:
                stats["rejected_bad_vocab"] = stats.get("rejected_bad_vocab", 0) + 1
                continue
            cid = clause_id(skill, rel_path, quote)
            if cid in seen:
                continue
            seen.add(cid)
            out.append(Clause(cid, skill, rel_path, section.heading, locate(quote, section),
                              quote, kind, scope))
    return out
