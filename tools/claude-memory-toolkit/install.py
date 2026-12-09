#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
install.py — one-command setup for claude-memory-toolkit.

  * finds your Claude Code memory directory (or takes --dir),
  * copies the toolkit into ~/.claude/hooks/claude-memory-toolkit/,
  * runs an initial index rebuild,
  * prints the settings.json snippet to auto-rebuild on every memory write,
  * and prints the optional recall / supersede-nudge / budget-check hook snippets.

It never edits settings.json for you (that's yours to merge) and never deletes anything.
Pure stdlib. Cross-platform.

Usage:
    python install.py                 # auto-detect the memory dir
    python install.py --dir "<path>"  # specify the memory dir explicitly
    python install.py --print-only    # just print the hook snippet, install nothing
"""
import os, sys, glob, shutil, subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
CLAUDE = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
DEST = os.path.join(CLAUDE, "hooks", "claude-memory-toolkit")


# Characters a double-quoted path cannot carry safely: POSIX sh and PowerShell both expand $ and `, a " ends
# the quoting, and cmd expands %. All are legal in a path, so such a path is REFUSED with a clear message
# rather than escaped per shell (the same set, and the same choice, as the practice layer's installer).
# A ' is fine inside double quotes and is allowed.
SHELL_HOSTILE = ("$", "`", '"', "%", "\n", "\r")


def shell_safe(path):
    bad = [c for c in SHELL_HOSTILE if c in path]
    if bad:
        raise SystemExit("install.py: refusing a path a shell would expand or mis-split (%s): %s\n"
                         "Install from / to a path without these characters." % (" ".join(repr(c) for c in bad), path))
    return path


FILES = ("rebuild_memory_index.py", "memory_paths.py", "memory_recall.py", "memory_supersede_check.py",
         "check_memory_hygiene.py", "memory_candidates.py", "memory_recall_report.py",
         "Invoke-MemoryMaintenance.ps1", "README.md")


def hooks_block(py, dest, win=None):
    """The optional recall / supersede / budget-check hooks, with real paths. Merge into settings.json."""
    import json
    win = (os.name == "nt") if win is None else win

    def cmd(script):
        path = shell_safe(os.path.join(dest, script).replace("\\", "/"))
        return ('& "%s" -I -S "%s"' if win else '"%s" -I -S "%s"') % (shell_safe(py), path)

    def hook(script, timeout, **extra):
        h = {"type": "command", "command": cmd(script), "timeout": timeout}
        if win:
            h["shell"] = "powershell"
        h.update(extra)
        return h
    return json.dumps({"hooks": {
        "UserPromptSubmit": [{"hooks": [hook("memory_recall.py", 20)]}],
        # No `if` filter on these: a Write(path) rule never matches, and `*memory*.md` names the FILE, which
        # a memory topic file's name does not contain -- the hook would never run. The script ignores any
        # file outside a memory store itself (memory_paths.is_memory_dir).
        "PostToolUse": [
            {"matcher": "Write", "hooks": [hook("memory_supersede_check.py", 10)]},
            {"matcher": "Edit", "hooks": [hook("memory_supersede_check.py", 10)]}],
        "SessionStart": [{"hooks": [hook("check_memory_hygiene.py", 10)]}],
    }}, indent=2)


def _arg(name):
    for i, a in enumerate(sys.argv):
        if a == name and i + 1 < len(sys.argv):
            return sys.argv[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return None


def find_memory_dirs():
    found = []
    for d in glob.glob(os.path.join(CLAUDE, "projects", "*", "memory")):
        if os.path.exists(os.path.join(d, "MEMORY.md")) or glob.glob(os.path.join(d, "*.md")):
            found.append(d)
    return found


def main():
    print_only = "--print-only" in sys.argv
    memdir = _arg("--dir")

    if not memdir and not print_only:
        cands = find_memory_dirs()
        if len(cands) == 1:
            memdir = cands[0]
            print("memory dir detected: %s" % memdir)
        elif len(cands) > 1:
            print("Multiple memory dirs found — re-run with --dir set to one of:")
            for c in cands:
                print("  " + c)
            return 1
        else:
            print("No Claude memory dir found under %s%sprojects%s*%smemory."
                  % (CLAUDE, os.sep, os.sep, os.sep))
            print("Re-run with:  python install.py --dir \"<path-to-your-memory-dir>\"")
            return 1

    py = (sys.executable or "python").replace("\\", "/")
    script = os.path.join(DEST, "rebuild_memory_index.py")

    if not print_only:
        os.makedirs(DEST, exist_ok=True)
        for f in FILES:
            src = os.path.join(HERE, f)
            if os.path.exists(src):
                shutil.copy2(src, DEST)
        print("installed -> %s" % DEST)
        print("running initial rebuild...")
        rc = subprocess.call([py, script, "--dir", memdir])
        if rc != 0:
            print("  (rebuild returned %d — check the memory dir path)" % rc)

    md = (memdir or "<YOUR_MEMORY_DIR>").replace("\\", "/")
    for p in (py, script, md):
        shell_safe(p)
    win = os.name == "nt"
    shell_line = '\n            "shell": "powershell",' if win else ""
    # Quote every path (spaces-safe). On Windows/PowerShell an exe invoked by a quoted path needs
    # the call operator `&`; POSIX shells don't.
    tmpl = '& "%s" "%s" --dir "%s"' if win else '"%s" "%s" --dir "%s"'
    cmd = (tmpl % (py, script.replace("\\", "/"), md)).replace('"', '\\"')
    snippet = ('''{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "Write",
        "hooks": [
          {
            "type": "command",
            "command": "%s",%s
            "if": "Write(*memory*.md)",
            "timeout": 20,
            "statusMessage": "Recomputing memory index priority order..."
          }
        ]
      }
    ]
  }
}''' % (cmd, shell_line))

    print("\n--- OPTIONAL: auto-rebuild on every memory write ---")
    print("Merge this PostToolUse block into ~/.claude/settings.json:")
    print(snippet)
    print("\nRecursion-safe: the script writes MEMORY.md via file I/O (not the Write tool), so it")
    print("does not re-trigger this hook. You can also just run the rebuild by hand any time.")

    print("\n--- OPTIONAL: recall, supersede nudge, budget check ---")
    print("Merge any of these into the same settings.json (see the README's 'Recall and hygiene' section).")
    print("If your store is not the one derived from the project, set CLAUDE_MEMORY_DIR in settings.json 'env'.")
    print(hooks_block(py, DEST))
    return 0


if __name__ == "__main__":
    sys.exit(main())
