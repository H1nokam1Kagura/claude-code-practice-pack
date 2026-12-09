#!/usr/bin/env python3
"""agent.py -- a minimal tool-using agent loop over a VIRTUAL file set, recording a tool-call trace.

WHY IT EXISTS
    Many directives in a skill are process or load-order clauses -- "read X before scoring",
    "load the reference only when needed". Those are invisible in a reply and visible in what the
    agent DID. A harness that pastes files into one prompt has no trace; this loop hands the agent
    `read_file` / `list_files` over named in-memory files and logs every call, so a check can
    assert that a file was read, was read before the answer, or was never touched.

ISOLATION
    The skill arm puts the skill text in the system message; the control arm runs the identical
    task without it. Neither arm can reach a repository, the network or a user setting: the only
    world is the dict of files passed in. A path outside it returns an error string, and the
    attempt stays in the trace, so a grader can fail a run that went looking for an answer key.

INCOMPLETE IS NOT AN ANSWER
    A turn with no tool call and no text means the budget went on reasoning and nothing was
    answered. Scoring that would book a harness failure as the agent's. It is retried with more
    room, and if still empty the run returns complete=False -- callers must exclude it, never
    score it as a fail or a pass.

Backend-neutral: it speaks the message shape documented in backends.py and never learns which
API is underneath.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional

def workspace_key(path) -> Optional[str]:
    """The workspace file a requested path names, or None if it names nothing inside it.

    The virtual workspace is a flat namespace of '/'-separated relative names. '\\' is read as
    '/'; empty and '.' segments are dropped, so './a' and 'a' are the same file and '.hidden'
    stays '.hidden'. An absolute path ('/a', '\\a', 'C:/a', 'C:a') or ANY '..' segment is outside
    the workspace and returns None -- it is never rewritten into a name that happens to exist."""
    s = str(path).replace("\\", "/")
    if s.startswith("/") or re.match(r"^[A-Za-z]:", s):
        return None
    parts = []
    for seg in s.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            return None
        parts.append(seg)
    return "/".join(parts) or None


TOOLS = [
    {"name": "read_file", "description": "Read one file from the workspace by name.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
    {"name": "list_files", "description": "List the files in the workspace.",
     "parameters": {"type": "object", "properties": {}}},
]


def run_agent(client, *, user: str, files: Dict[str, str], model: Optional[str] = None,
              skill_text: Optional[str] = None, max_turns: int = 6, max_tokens: int = 4000,
              response_contract: Optional[str] = None) -> Dict:
    system = ("You are a careful assistant working in a workspace. Use the tools to read files you "
              "need; never guess a file's contents.")
    if skill_text:
        system += ("\n\nThe following skill is loaded for this task. Follow it.\n\n<skill>\n"
                   + skill_text + "\n</skill>")
    if response_contract:
        system += ("\n\nResponse format for this task (takes precedence over skill presentation "
                   "defaults; it does not change evidence or reasoning requirements):\n"
                   + response_contract)
    messages: List[Dict] = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    trace: List[Dict] = []
    empty_retries = 0
    for turn in range(max_turns):
        budget = max_tokens
        while True:
            msg = client.chat(messages, tools=TOOLS, model=model, max_tokens=budget)
            calls = msg.get("tool_calls") or []
            reply = msg.get("content") or ""
            if calls or reply.strip() or budget >= 16000:
                break
            budget = min(16000, budget * 2)
            empty_retries += 1
        if not calls:
            return {"reply": reply, "trace": trace, "turns": turn + 1, "complete": bool(reply.strip()),
                    "empty_retries": empty_retries}
        messages.append({"role": "assistant", "content": reply, "tool_calls": calls})
        for call in calls:
            name = call.get("name", "")
            args = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
            trace.append({"turn": turn, "tool": name, "args": args})
            if name == "read_file":
                raw = str(args.get("path", ""))
                key = workspace_key(raw)
                result = files[key] if key in files else f"ERROR: no file named {raw!r} in the workspace"
            elif name == "list_files":
                result = "\n".join(sorted(files))
            else:
                result = f"ERROR: unknown tool {name!r}"
            messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": result})
    return {"reply": "", "trace": trace, "turns": max_turns, "complete": False,
            "empty_retries": empty_retries}
