#!/usr/bin/env python3
"""master-plan: the command agents and people run. Python standard library only (3.9 or newer)."""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quiet  # noqa: E402
os.environ.setdefault("PLAN_DB_PROG", "master-plan")
for stream in (sys.stdout, sys.stderr):  # Hebrew on a Windows console
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

NAMED = {"add", "task", "edit", "settle", "approve", "undo", "claim", "next", "touch", "release", "handoff", "status", "done", "start", "today",
         "restore", "rule", "off", "join", "import", "drop", "report", "compare", "conflict", "share", "unshare", "link", "same", "setup", "ask", "parts", "merged"}

NEEDS_IT = {"today", "requests", "task", "edit", "settle", "approve", "undo", "report", "link", "same", "track", "sweep", "stopped", "failures", "compare", "rule", "backup", "ask", "parts"}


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
    for stream in (sys.stdin, sys.stdout, sys.stderr):  # Windows reads and writes them in its own old alphabet
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    quiet.streams()
    if sys.argv[1:] == ["--argv-on-stdin"]:
        import json
        sys.argv[1:] = json.loads(sys.stdin.read())
    sys.argv[1:] = map(quiet.without, sys.argv[1:])  # no command takes a key, so one that is in the words is not stored or drawn on the board either
    argv = sys.argv[1:]
    at = 2 if argv[:1] == ["--cwd"] else 0
    if argv[at:at + 1] == ["compare"] and "--messages" not in argv and "-h" not in argv and "--help" not in argv:
        import master_plan
        import plan_db
        far = bool(os.environ.get("MASTER_PLAN_URL"))
        try:
            parts = master_plan.compare_batches(argv[at:], Path.cwd() if far else plan_db.resolve_root(argv[1] if at else None))
        except OSError as e:
            print(f"refused: {e}", file=sys.stderr)
            return 2
        if len(parts) == 1:
            return run([*argv[:at], *parts[0]])
        import contextlib
        import io
        import json
        said, codes = [], []
        for x in parts:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                codes.append(run([*argv[:at], *x]))
            try:
                said.append(json.loads(out.getvalue()))
            except ValueError:  # refused; the reason was said already
                sys.stdout.write(out.getvalue())
                return max(codes) or 2
        return master_plan.say(master_plan.one_answer(said)) or max(codes)
    return run(argv)


def at_a_terminal() -> bool:
    if not (sys.stdin and sys.stdin.isatty()):
        return False
    if os.name != "nt":
        return True
    try:  # there the null device calls itself a terminal too, and a program that gives no input is no person; only a console has a mode
        import ctypes
        import msvcrt
        return bool(ctypes.windll.kernel32.GetConsoleMode(ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno())), ctypes.byref(ctypes.c_uint32())))
    except (OSError, ValueError):
        return False


def terminal_user() -> str:
    """A person at a terminal has no session; their name on this computer is enough."""
    if not at_a_terminal():
        return ""
    import getpass
    import platform
    return "person:" + (re.sub(r"[^A-Za-z0-9._-]", "", f"{getpass.getuser()}-{platform.node()}").strip("-._") or "owner")[:60]


def sandboxed(root: Path) -> str:
    """The folder Codex's sandbox does not let this command write to, when it is so."""
    if not any(k.startswith("CODEX_") for k in os.environ) or os.environ.get("MASTER_PLAN_URL"):
        return ""
    import backup
    import master_plan
    import shared
    own = root / ".watchpost"
    for d in [own] * own.exists() + [backup.home()] * bool(master_plan.store(root) != root or backup.home() in root.parents or shared.link(root)):
        probe = d / f".may-write-{os.getpid()}"
        try:
            probe.touch()
            probe.unlink()
        except OSError:
            return str(d)
    return ""


def run(argv: list) -> int:
    if os.environ.get("MASTER_PLAN_URL"):
        import remote
        return remote.command(argv, me())
    import plan_db
    import shared
    at = 2 if argv[:1] == ["--cwd"] else 0
    if not os.environ.get("MASTER_PLAN_OP"):
        root = project = plan_db.resolve_root(argv[1] if at and len(argv) > 1 else None)
        import master_plan
        if argv[at:at + 1] and argv[at] not in ("setup", "start", "door"):
            root = master_plan.store(project)
            if root != project:
                argv = ["--cwd", str(root), *argv[at:]]
                at = 2
        if argv[at:at + 1] and argv[at] in NEEDS_IT and not master_plan.is_on(project) and "-h" not in argv and "--help" not in argv:  # nothing is created, and no old list looks alive
            off = str(project) in (master_plan.config().get("off") or [])
            print("refused: " + ("the owner turned master-plan off for this project" if off else "this project is not on master-plan yet") + " (`start` turns it on)", file=sys.stderr)
            return 2
        if argv[at:at + 1] == ["settle"]:
            seen = master_plan.seen_tasks(argv[at:], project)
            if seen:
                os.environ["MASTER_PLAN_SEEN_TASKS"] = seen
        closed = sandboxed(root) if argv[at:at + 1] and argv[at] not in ("doctor", "check-file", "-h", "--help") else ""
        if closed:
            print(f"refused: Codex's sandbox does not let this command write to {closed}, so nothing was changed. The owner can allow it once: `setup --codex`, run outside the sandbox. "
                  "Until then tell the owner in one line; their message stays open for the next conversation.", file=sys.stderr)
            return 2
        far = shared.link(root)
        if far:
            who = me() or terminal_user()
            if who and argv[at:at + 1] and argv[at] in NAMED & shared.HERE_ONLY and not any(a == "--by" or a.startswith("--by=") for a in argv):
                argv += ["--by", who]
            return shared.command(argv[at:], root, far, who)
        os.environ["MASTER_PLAN_LOCAL"] = "1"
    given = any(a == "--by" or a.startswith("--by=") for a in argv)
    who = me() or terminal_user()
    if not given and who:
        if len(argv) > at and argv[at] in NAMED:
            argv += ["--by", who]
    import sqlite3
    try:
        return plan_db.main(argv)
    except shared.Moved:  # connected to the server while this waited for its turn; nothing was written
        os.environ.pop("MASTER_PLAN_LOCAL", None)
        return run(sys.argv[1:] if argv[at:at + 1] != ["compare"] else argv)
    except (PermissionError, sqlite3.OperationalError, TimeoutError) as e:
        print(f"refused: the task list could not be written now ({type(e).__name__}: {e}). Nothing was changed; try once more, and if it stays so run `doctor`.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
