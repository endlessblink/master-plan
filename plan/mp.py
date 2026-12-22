#!/usr/bin/env python3
"""master-plan: the command agents and people run. Python standard library only (3.9 or newer)."""
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("PLAN_DB_PROG", "master-plan")
for stream in (sys.stdout, sys.stderr):  # Hebrew on a Windows console
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

NAMED = {"add", "task", "edit", "settle", "approve", "claim", "next", "touch", "release", "handoff", "status", "done", "start", "today",
         "restore", "rule", "import", "drop", "report"}


def me() -> str:
    """This agent session's name, when the tool tells us."""
    if os.environ.get("MASTER_PLAN_BY"):
        return os.environ["MASTER_PLAN_BY"]
    for name, var in (("claude", "CLAUDE_CODE_SESSION_ID"), ("codex", "CODEX_THREAD_ID"), ("codex", "CODEX_SESSION_ID")):
        value = re.sub(r"[^A-Za-z0-9._-]", "", os.environ.get(var, ""))
        if len(value) >= 4:
            return f"{name}:{value}"
    return ""


def main() -> int:
    argv = sys.argv[1:]
    if os.environ.get("MASTER_PLAN_URL"):
        import remote
        return remote.command(argv, me())
    import plan_db
    given = any(a == "--by" or a.startswith("--by=") for a in argv)
    if not given and me():
        at = 2 if argv[:1] == ["--cwd"] else 0
        if len(argv) > at and argv[at] in NAMED:
            argv += ["--by", me()]
    return plan_db.main(argv)


if __name__ == "__main__":
    sys.exit(main())
