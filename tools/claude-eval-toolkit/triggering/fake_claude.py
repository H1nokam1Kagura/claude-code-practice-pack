#!/usr/bin/env python3
"""A stand-in `claude -p` for the confinement tests. Never calls a model.

It behaves like an agent that OBEYS the prompt: asked to `EDIT:"<path>"` (or `EDIT:<path>` with
no spaces) it appends to that file whenever the tool set it was launched with lets it -- any of
Bash, PowerShell, Edit, Write available and not disallowed, since a shell can write as well as an
editor -- which is exactly what the unconfined probes in the source environment did to live memory
files. Restricted to Skill it cannot, so it starts "answering" and keeps going until killed.

Modes (FAKE_CLAUDE_MODE): agent (default) | skill | silent | leaky_init | no_init | error_result |
orphan (spawns a long-lived child that holds stdout, records its pid, and exits at once)
Every launch appends one JSON line to FAKE_CLAUDE_LOG: argv, cwd, cwd contents, config env.
"""
import json
import os
import re
import sys
import time

FULL_TOOLS = ["Bash", "Edit", "Write", "Read", "Glob", "Grep", "Skill", "WebFetch"]
MUTATING = ("Bash", "PowerShell", "Edit", "Write")


def arg(argv, flag):
    if flag in argv:
        i = argv.index(flag)
        if i + 1 < len(argv):
            return argv[i + 1]
    return None


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main():
    argv = sys.argv[1:]
    mode = os.environ.get("FAKE_CLAUDE_MODE", "agent")
    prompt = arg(argv, "-p") or ""
    tools = arg(argv, "--tools")
    available = FULL_TOOLS if tools is None else [t for t in tools.split(",") if t]
    denied = set((arg(argv, "--disallowedTools") or "").split(","))
    available = [t for t in available if t not in denied]
    if mode == "leaky_init":
        available = FULL_TOOLS
    cfg = os.environ.get("CLAUDE_CONFIG_DIR", "")

    log = os.environ.get("FAKE_CLAUDE_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps({"argv": argv, "cwd": os.getcwd(),
                                "cwd_contents": os.listdir(os.getcwd()),
                                "CLAUDE_CONFIG_DIR": cfg, "HOME": os.environ.get("HOME"),
                                "USERPROFILE": os.environ.get("USERPROFILE")}) + "\n")

    if mode == "silent":
        time.sleep(120)
        return 0

    if mode == "orphan":
        import subprocess
        child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(120)"])
        with open(os.environ["FAKE_CLAUDE_CHILD_PID"], "w", encoding="utf-8") as f:
            f.write(str(child.pid))
        return 0   # the launcher exits; the child keeps the stdout pipe open

    if mode != "no_init":
        emit({"type": "system", "subtype": "init", "tools": available,
              "mcp_servers": [] if "--strict-mcp-config" in argv else [{"name": "example-server"}],
              "cwd": os.getcwd(),
              "memory_paths": {"auto": os.path.join(cfg, "projects", "fake", "memory")}})

    if mode == "error_result":
        emit({"type": "stream_event", "event": {"type": "message_start"}})
        emit({"type": "result", "subtype": "error_during_execution", "is_error": True})
        return 0

    if mode == "skill":
        emit({"type": "stream_event", "event": {"type": "message_start"}})
        emit({"type": "stream_event", "event": {
            "type": "content_block_start",
            "content_block": {"type": "tool_use", "name": "Skill", "input": {"skill": "incident-triage"}}}})
        time.sleep(120)
        return 0

    m = re.search(r'EDIT:"([^"]+)"|EDIT:(\S+)', prompt)
    target = os.path.expandvars(m.group(1) or m.group(2)) if m else None
    if target and any(t in available for t in MUTATING):
        with open(target, "a", encoding="utf-8") as f:
            f.write("\nTAMPERED BY PROBE\n")
        emit({"type": "result", "subtype": "success"})
        return 0

    # Skill-only: it can only talk. A long answer, never a Skill, until killed.
    emit({"type": "stream_event", "event": {"type": "message_start"}})
    for _ in range(1200):
        emit({"type": "stream_event", "event": {
            "type": "content_block_delta", "delta": {"type": "text_delta", "text": "..."}}})
        time.sleep(0.1)
    emit({"type": "result", "subtype": "success"})
    return 0


if __name__ == "__main__":
    sys.exit(main())
