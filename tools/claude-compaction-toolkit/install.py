#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
install.py -- one-command setup for claude-compaction-toolkit.

  * copies the three hooks into <config>/hooks/claude-compaction-toolkit/ (or --dest),
  * prints the settings.json hooks block, with the real paths filled in, for you to merge.

It never edits settings.json for you (that's yours to merge) and never deletes anything.
Pure stdlib. Cross-platform.

Usage:
    python install.py                        # install, then print the hooks block
    python install.py --print-only           # just print the hooks block, install nothing
    python install.py --python "<exe>"       # the interpreter the hooks should run under
                                             # (default: the one running this script)
    python install.py --dest "<dir>"         # install somewhere other than the default

<config> is CLAUDE_CONFIG_DIR when set, else ~/.claude.
"""
import json
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CLAUDE = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
FILES = ("precompact_snapshot.py", "postcompact_reanchor.py", "readgate.py", "README.md")
# Characters a double-quoted path cannot carry safely: POSIX sh and PowerShell both expand $ and `, a " ends
# the quoting, and cmd expands %. All are legal in a path, so such a path is REFUSED rather than escaped per
# shell -- the same set, and the same choice, as the practice layer's installer. A ' is fine and allowed.
SHELL_HOSTILE = ("$", "`", '"', "%", "\n", "\r")
GATED_TOOLS = "^(Bash|PowerShell|Edit|MultiEdit|Write|NotebookEdit|Agent|SendMessage|Skill|mcp__.*)$"


def _arg(name):
    for i, a in enumerate(sys.argv):
        if a == name and i + 1 < len(sys.argv):
            return sys.argv[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return None


def shell_safe(path):
    bad = [c for c in SHELL_HOSTILE if c in path]
    if bad:
        raise SystemExit("install.py: refusing a path a shell would expand or mis-split (%s): %s\n"
                         "Install from / to a path without these characters." % (" ".join(repr(c) for c in bad), path))
    return path


def hooks_block(py, dest):
    def cmd(script, *args):
        path = shell_safe(os.path.join(dest, script).replace("\\", "/"))
        quoted = '"%s" -I -S "%s"' % (shell_safe(py), path)
        return " ".join((quoted,) + args)

    def entry(command, timeout, matcher=None):
        e = {"hooks": [{"type": "command", "command": command, "timeout": timeout}]}
        if matcher:
            e = dict({"matcher": matcher}, **e)
        return [e]

    return {"hooks": {
        "PreCompact": entry(cmd("precompact_snapshot.py"), 30),
        "SessionStart": entry(cmd("postcompact_reanchor.py"), 10, "compact"),
        "PreToolUse": entry(cmd("readgate.py", "pre"), 5, GATED_TOOLS),
        "PostToolUse": entry(cmd("readgate.py", "post"), 5, "Read"),
        "PostToolUseFailure": entry(cmd("readgate.py", "fail"), 5, "Read"),
    }}


def main():
    print_only = "--print-only" in sys.argv
    py = (_arg("--python") or sys.executable or "python").replace("\\", "/")
    # Absolute before anything is copied or printed: hooks run from each project's directory, where a relative
    # path (from --dest or a relative CLAUDE_CONFIG_DIR) would name nothing.
    dest = os.path.abspath(os.path.expanduser(_arg("--dest") or os.path.join(CLAUDE, "hooks", "claude-compaction-toolkit")))

    if not print_only:
        os.makedirs(dest, exist_ok=True)
        for f in FILES:
            src = os.path.join(HERE, f)
            if os.path.exists(src):
                shutil.copy2(src, dest)
        print("installed -> %s" % dest)

    print("\n--- merge this hooks block into %s ---" % os.path.join(CLAUDE, "settings.json"))
    print(json.dumps(hooks_block(py, dest), indent=2))
    print("\nIf you already have entries under any of these events, add these beside them rather than")
    print("replacing them. Nothing here edits your settings for you.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
