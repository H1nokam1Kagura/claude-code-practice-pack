#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
memory_paths.py -- ONE definition of "where is the memory store", shared by every script in this toolkit
that runs as a hook, so no two of them can disagree about it. Loaded by path (the hooks run under
`python -I`, which keeps the script's own directory off sys.path), never imported by name.

Precedence, first match wins:
  1. an explicit directory (a script's --dir)
  2. CLAUDE_MEMORY_DIR -- one directory, or several joined with os.pathsep (';' on Windows, ':' elsewhere)
  3. DERIVED from the project: the git root above CLAUDE_PROJECT_DIR (else the hook payload's cwd, else the
     current directory), turned into a project key by replacing every character that is not a letter or a
     digit with '-', under <config>/projects/<key>/memory.

The derivation in 3 mirrors how Claude Code names a project's memory directory on the hosts this was
written on. It is an observation, not a documented contract, which is why 1 and 2 exist: if your store
lives somewhere the rule does not produce, set CLAUDE_MEMORY_DIR and the derivation is never consulted.
And if Claude Code itself has been pointed elsewhere (its own memory-directory setting), point
CLAUDE_MEMORY_DIR at the same place -- this module does not read Claude Code's settings.

<config> is CLAUDE_CONFIG_DIR when set, else ~/.claude. Logs go to CLAUDE_MEMORY_LOGS, else <config>/logs.
Pure stdlib.
"""
import os
import re


def config_dir():
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")


def logs_dir():
    return os.environ.get("CLAUDE_MEMORY_LOGS") or os.path.join(config_dir(), "logs")


def project_key(path):
    return re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(path))


def git_root(path):
    """The nearest directory at or above `path` holding a .git entry (a directory, or a worktree's file),
    else `path` itself."""
    d = os.path.abspath(path)
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return os.path.abspath(path)
        d = parent


def env_dirs():
    raw = os.environ.get("CLAUDE_MEMORY_DIR") or ""
    return [d for d in raw.split(os.pathsep) if d.strip()]


def memory_dirs(explicit=None, project_dir=None):
    """The memory directories to use, in precedence order (see the module docstring). May name a directory
    that does not exist yet; callers treat a missing one as an empty store."""
    if explicit:
        return [explicit]
    dirs = env_dirs()
    if dirs:
        return dirs
    base = os.environ.get("CLAUDE_PROJECT_DIR") or project_dir or os.getcwd()
    return [os.path.join(config_dir(), "projects", project_key(git_root(base)), "memory")]


def is_memory_dir(d):
    """True when `d` is a memory store: one named by CLAUDE_MEMORY_DIR, or any <config>/projects/<key>/memory.
    A write-time hook uses this to decide whether a written file is a memory at all."""
    nd = os.path.normcase(os.path.abspath(d))
    for e in env_dirs():
        if nd == os.path.normcase(os.path.abspath(e)):
            return True
    projects = os.path.normcase(os.path.abspath(os.path.join(config_dir(), "projects")))
    return os.path.basename(nd) == "memory" and os.path.dirname(os.path.dirname(nd)) == projects
