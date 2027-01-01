"""`install`: one step that makes a project ready. Its list starts, and conversations opened in its folder on this computer are recorded and shown it.

Another program that has a button for it (a board) finds the command under "command" in Master Plan's settings file, and shows what `install --check` says."""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import backup
import master_plan
import plan_db
import rules
from rules import Refused

HERE = Path(__file__).resolve().parent
EVENTS = {"SessionStart": 20, "UserPromptSubmit": 20, "PostToolUse": 10, "Stop": 20}  # as in hooks/hooks.json; seconds
WITH_BOARD = {"proof", "approval", "hand_edits", "held_note"}  # these stay off where a board also closes tasks: it has no way to answer them yet
PLANS = ("MASTER_PLAN.md", "docs/MASTER_PLAN.md")
SETTINGS = ".claude/settings.local.json"


def hook_line() -> str:
    exe = os.environ.get("MASTER_PLAN_PY") or ("python" if os.name == "nt" else "python3")
    return f'{exe} "{(HERE / "hook.py").as_posix()}"'


def ours(group) -> bool:
    return isinstance(group, dict) and any("plan/hook.py" in str(h.get("command", "")).replace("\\", "/") for h in group.get("hooks") or [] if isinstance(h, dict))


def plugin_is_here() -> bool:
    """The plugin is installed for every project of this person, with its own hooks: the same lines again would run everything twice."""
    f = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "plugins" / "installed_plugins.json"
    try:
        all_of = json.loads(f.read_text(encoding="utf-8"))["plugins"]
        return any(x.get("scope") == "user" and (Path(x["installPath"]) / "plan" / "hook.py").exists() for k, v in all_of.items() if k.startswith("master-plan@") for x in v)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def with_hooks(root: Path) -> dict | None:
    """The project's own local settings with Master Plan's lines in them; None when nothing has to be added. Nothing else in the file changes."""
    if plugin_is_here():
        return None
    f = root / SETTINGS
    if master_plan.git(root, "ls-files", "--error-unmatch", SETTINGS) is not None:
        raise Refused(f"refused: {SETTINGS} is committed in this project's git, and the lines for this computer do not belong there. Nothing was changed.")
    try:
        have = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
        hooks = have.get("hooks", {})
        good = isinstance(hooks, dict) and all(isinstance(hooks.get(e, []), list) for e in EVENTS)
    except (ValueError, AttributeError):
        good = False
    if not good:
        raise Refused(f"refused: {f} cannot be read as settings. Nothing was changed.")
    new = {**hooks}
    for event, seconds in EVENTS.items():
        line = {"hooks": [{"type": "command", "command": hook_line(), "timeout": seconds}]}
        new[event] = [g for g in hooks.get(event, []) if not ours(g)] + [line]
    return None if new == hooks else {**have, "hooks": new}


def tasks_in(db: Path) -> int:
    if not db.exists():
        return 0
    import contextlib
    import sqlite3
    with contextlib.closing(backup.reader(db, 15)) as c:
        try:
            return c.execute("select count(*) from tasks").fetchone()[0]
        except sqlite3.OperationalError:
            return 0


def look(root: Path) -> dict:
    """What an install would meet. Changes nothing. `state` is ready, installed, or has_list; `why` is a sentence for a person."""
    out = {"ok": True, "root": str(root)}
    if master_plan.is_on(root):
        return {**out, "state": "installed", "connected": with_hooks(root) is None}
    plan = next((x for x in PLANS if (root / x).exists()), None)
    n = tasks_in(root / ".watchpost" / "db.sqlite")
    if plan or n:
        return {**out, "state": "has_list", "why": f"This project already has a task list ({plan or f'{n} tasks'}). Bringing it in is a step of its own, with a copy and a check."}
    if master_plan.git(root, "rev-parse", "--git-dir") is None:
        return {**out, "state": "no_git", "why": "This folder is not a git project. Master Plan keeps its list and copies by the project's git."}
    with_hooks(root)  # says no here, before anything is written
    return {**out, "state": "ready"}


def cmd_install(args, root: Path) -> int:
    got = look(root)
    if args.check:
        return master_plan.say(got)
    if got["state"] not in ("ready", "installed"):
        raise Refused(f"refused: {got['why']} Nothing was changed.")
    settings = with_hooks(root)
    if got["state"] == "ready":
        if str(root) in (master_plan.config().get("off") or []):
            raise Refused("refused: Master Plan was turned off here before. `start` brings the list back.")
        argv = ["--cwd", str(root), "start", "--only", *(r for r in rules.RULES if r not in WITH_BOARD and r not in rules.OPT_IN)]
        keep, sys.stdout = sys.stdout, open(os.devnull, "w", encoding="utf-8")
        try:
            code = plan_db.main([*argv, *(["--by", args.by] if args.by else [])])
        finally:
            sys.stdout.close()
            sys.stdout = keep
        if code or not master_plan.is_on(root):
            return code or 1
    if settings is not None:
        f = root / SETTINGS
        f.parent.mkdir(exist_ok=True)
        if f.exists():
            shutil.copyfile(f, backup.folder(root) / "settings.local.before.json")
        part = f.with_name(f"{f.name}.{os.getpid()}.part")
        part.write_text(json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        backup.put(part, f)
        master_plan.keep_out_of_git(root, f"/{SETTINGS}")
    with master_plan.change_config() as c:
        c["command"] = str(HERE / "mp.py")
    return master_plan.say({"ok": True, "root": str(root), "state": "installed", "connected": True, "new": got["state"] == "ready",
                            "note": "Conversations opened in this folder from now on are recorded. One that is open already joins after it is opened again."})
