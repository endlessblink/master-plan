"""The commands master-plan adds to plan-db: init with rules, task, edit, requests, settle, approve, today, backup, restore, doctor."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import backup
import failures
import importer
import plan_db
import rules
from rules import Refused

HERE = Path(__file__).resolve().parent
PRIORITY = {"P0": "high", "P1": "high", "P2": "normal", "P3": "low", "P4": "low"}


def say(payload: dict) -> int:
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def tool(root: Path | None = None) -> str:
    """The command an agent runs, as one shell-safe string; with the project's folder when the session sits in another one."""
    if os.environ.get("MASTER_PLAN_TOOL_LINE"):  # the door answers a conversation elsewhere, where the command has another path
        return os.environ["MASTER_PLAN_TOOL_LINE"]
    exe = os.environ.get("MASTER_PLAN_PY") or ("python" if os.name == "nt" else "python3")  # the one that was found to run (run.cmd)
    return f'{exe} "{HERE / "mp.py"}"' + (f' --cwd "{root}"' if root else "")


def config() -> dict:
    """This computer's settings. A damaged file is never read as "nothing is set": the last good copy is used, and without one it is an error."""
    import apart
    f, bad = backup.home() / "config.json", False
    for x in (f, f, f.with_name("config.before.json")):
        try:
            c = json.loads(x.read_text(encoding="utf-8"))
            if isinstance(c, dict):
                if x != f and f.exists():
                    print("master-plan: the settings file was damaged; the copy from before is used", file=sys.stderr)
                return apart.fill(c)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            bad = True
            time.sleep(0.05)
    if f.exists():
        if not bad:  # another program saved the first settings since they were looked for
            return config()
        raise Refused(f"refused: the settings of master-plan on this computer cannot be read ({f}), and there is no copy of them. Nothing was changed.")
    return {}


@contextlib.contextmanager
def change_config():
    """Read, change and save the settings with nobody in between. A change made inside is saved when nothing was raised."""
    import door
    with backup.alone("config", 30):
        c = config()
        was = json.dumps(c)
        yield c
        if json.dumps(c) != was:
            door.save(c)


def stands_here(conn, root: Path) -> None:
    if not conn.execute("select 1 from this_place where path = ?", (str(root),)).fetchone():
        with conn:
            conn.execute("delete from this_place")
            conn.execute("insert into this_place (path) values (?)", (str(root),))


def left_behind(root: Path) -> list:
    """Folders that are gone and that this computer's settings still point to, of this same project by its first commit: it was copied here and deleted there."""
    c = config()
    gone = {k for k in {*(c.get("shared") or {}), *(c.get("messages") or {}), *(c.get("channels") or {}).values()} if k != str(root) and not Path(k).exists()}
    mine = backup.first_commit(root) if gone else ""
    return sorted(k for k in gone if mine and backup.of(backup.folder(Path(k)))[1] == mine)


def left_behind_line(root: Path) -> str:
    old = left_behind(root)
    return (f"messages of this project still go to {', '.join(old)}, a folder that is gone, so they are kept aside and do not reach this list. If this folder is that project in its new place: "
            f"`setup --moved-here` (after the owner's yes)") if old else ""


def find_moved(root: Path, sure: str = "") -> None:
    """The project's folder was renamed or moved: its settings, copies and waiting changes come along. Known by what the project itself says,
    or by its owner (`sure`: the folder it was in)."""
    c = config()
    known = {*(c.get("shared") or {}), *(c.get("left") or {}), *(c.get("off") or []), *(c.get("messages") or {}), *(c.get("channels") or {}).values()}
    gone = [k for k in known if not Path(k).exists()]
    if not sure and (str(root) in known or not gone):
        return
    old, db = sure, root / ".watchpost" / "db.sqlite"
    if db.exists() and not sure:
        try:
            with closing(backup.reader(db, 5)) as x:
                old = (x.execute("select path from this_place").fetchone() or [""])[0]
        except sqlite3.Error:
            pass
    if old in gone and not sure and backup.is_a_copy(root, Path(old)):
        return  # the original is away for a moment (a disk, a rename); its connection waits for it
    if old not in gone:
        mine = backup.first_commit(root) if c.get("messages") else ""
        old = next((k for k in gone if mine and k in (c.get("messages") or {}) and (Path(c["messages"][k]) / "first-commit").exists()
                    and (Path(c["messages"][k]) / "first-commit").read_text().strip() == mine), "")
    if not old:
        return
    import shared
    with change_config() as c:
        c["off"] = [str(root) if x == old else x for x in c.get("off") or []]
        for part in ("shared", "messages", "left", "channels_off", "bring"):
            if old in (c.get(part) or {}):
                c[part][str(root)] = c[part].pop(old)
        for k, v in (c.get("channels") or {}).items():
            if v == old:
                c["channels"][k] = str(root)
    a, b = backup.folder(Path(old)), backup.folder(root)
    if a.exists() and not b.exists():
        a.rename(b)
    if shared.state_file(Path(old)).exists() and not shared.state_file(root).exists():
        shared.state_file(Path(old)).rename(shared.state_file(root))
    for f in [*(backup.home() / "spool").glob(a.name + ".jsonl*"), *(backup.home() / "not-stored").glob(a.name + "-*.json")]:
        f.rename(f.with_name(b.name + f.name[len(a.name):]))
    shutil.rmtree(backup.home() / "sessions", ignore_errors=True)


# ---------- messages only: the project keeps its tasks where they are ----------

MESSAGE_COMMANDS = {"settle", "requests", "today", "report", "compare", "conflict", "link"}
OWN_LIST = ("MASTER_PLAN.md", "docs/MASTER_PLAN.md", "TODO.md", "docs/TODO.md", "TASKS.md")


def store(root: Path) -> Path:
    """Where this project's list is kept: the project itself, or, when only messages are recorded, a folder of its own outside it."""
    return Path((config().get("messages") or {}).get(str(root), root))


def messages_only(root: Path) -> bool:
    db = root / ".watchpost" / "db.sqlite"
    if not db.exists():
        return False
    try:
        with closing(backup.reader(db, 5)) as c:
            return rules.meta(c, "messages_only") == "on"
    except sqlite3.Error:
        return False


def own_task(project: Path, tid: str) -> str | None:
    """The line of this task in the project's own list (its plan file, or the task database another tool keeps there). Only read."""
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*[-.]?[A-Za-z0-9.-]*\d[A-Za-z0-9.-]*", tid):
        return None
    for name in OWN_LIST:
        try:
            text = (project / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        m = re.search(rf"(?m)^.*(?<![\w.-]){re.escape(tid)}(?![\w-]|\.\d).*$", text)
        if m:
            return plan_db.one_line(m.group().strip(" |#*-"), 160)
    db = project / ".watchpost" / "db.sqlite"
    if db.exists() and db.parent.parent != store(project):
        try:
            with closing(backup.reader(db, 5)) as c:
                r = c.execute("select id, title from tasks where id = ?", (tid,)).fetchone()
                return plan_db.one_line(f"{r[0]} {r[1]}") if r else None
        except sqlite3.Error:
            return None
    return None


def seen_tasks(argv: list, project: Path) -> str:
    """The tasks a `settle --link` names, as they stand in the project's own list. The server does not have that list, so this is read here."""
    ids = [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "--link"] + [a.split("=", 1)[1] for a in argv if a.startswith("--link=")]
    found = {x: line for x in ids if (line := own_task(project, x))}
    return json.dumps(found, ensure_ascii=False) if found else ""


def start_messages(root: Path) -> Path:
    """Record and settle the owner's messages; the project's folder is not written at all."""
    if store(root) != root:
        raise Refused("refused: messages are recorded for this project already")
    if is_on(root):
        raise Refused("refused: this project's tasks are on master-plan already, and its messages with them")
    place = backup.home() / "messages" / backup.folder(root).name
    place.mkdir(parents=True, exist_ok=True)
    with plan_db.open_db(place) as conn:
        rules.ensure(conn)
        with conn:
            for k, v in (("mode", "db_first"), ("rules", "on"), ("messages_only", "on"), ("how_to_work",
                         "Work and tasks: exactly as this project already does, in its own list; nothing about that changed. Here you only say what became of each message.")):
                rules.set_meta(conn, k, v)
            conn.execute("insert or ignore into plan_meta (key, value) values ('rules_since', ?)", (rules.now_iso(),))
            for k in rules.RULES:
                rules.set_meta(conn, f"rule.{k}", "on" if k in MESSAGE_RULES else "off")
        plan_db.render_markdown(conn, place)
    (place / "first-commit").write_text(backup.first_commit(root) + "\n", encoding="utf-8")
    with change_config() as c:
        c.setdefault("messages", {})[str(root)] = str(place)
    return place


# ---------- turning a project on ----------

def git(root: Path, *args: str) -> str | None:
    try:
        out = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def keep_out_of_git(root: Path, *more: str) -> bool:
    """The tasks stay on this computer: the ignore lines go in the clone's own exclude file, which is never committed."""
    where = git(root, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude")
    if not where:
        return False
    f = Path(where)
    f.parent.mkdir(parents=True, exist_ok=True)
    text = f.read_text(encoding="utf-8") if f.exists() else ""
    add = [x for x in ("/MASTER_PLAN.md", "/.watchpost/", *more) if x not in text.splitlines()]
    if add:
        f.write_text(text + ("" if not text or text.endswith("\n") else "\n") + "\n".join(add) + "\n", encoding="utf-8")
    return True


def was_on(root: Path) -> bool:
    return (root / ".watchpost" / "last-render.md").exists()


def is_on(root: Path) -> bool:
    if str(root) in (config().get("off") or []):  # the owner turned it off here: nothing brings it back by itself
        return False
    root = store(root)
    db = root / ".watchpost" / "db.sqlite"
    if backup.unusable(db):  # broken, and it was on: then it is said aloud, never taken as "not here"
        return backup.has_own(root) or was_on(root)
    try:
        with closing(backup.reader(db, 5)) as c:
            return rules.rules_on(c)
    except sqlite3.Error:  # it is here and cannot be read now (a full disk, no right to it): not the same as "not here"
        return backup.has_own(root) or was_on(root)


def surely_off(root: Path) -> bool:
    """For what takes the owner's own message: a list that cannot be read at this moment is not one that is off."""
    if str(root) in (config().get("off") or []) or not root.exists():
        return True
    db = store(root) / ".watchpost" / "db.sqlite"
    if not db.exists():
        return not is_on(root)
    try:
        with closing(backup.reader(db, 15)) as c:
            return not rules.rules_on(c)
    except sqlite3.Error:
        return False


def cmd_start(args, root: Path) -> int:
    if args.messages_only:
        start_messages(root)
        return say({"ok": True, "root": str(root), "messages_only": True, **channels_back(root), "back": "setup --messages off"})
    if store(root) != root:
        raise Refused("refused: this project records messages only, and its tasks stay in its own list. `setup --messages off` first, if the tasks should move here.")
    db = root / ".watchpost" / "db.sqlite"
    if git(root, "ls-files", "--error-unmatch", "MASTER_PLAN.md") is not None:
        if not args.untrack:
            raise Refused("refused: MASTER_PLAN.md is committed in this project's git, and this version keeps tasks outside git. Ask the owner, and after their yes add --untrack: "
                          "the file stays here, and git stops following it from the next commit on. Nothing was changed.")
        if git(root, "rm", "--cached", "--quiet", "MASTER_PLAN.md") is None:
            raise Refused("refused: git could not stop following MASTER_PLAN.md; nothing was changed")
    if backup.doubtful(root):  # the copies there are of a project that stood here before; this one does not write over them
        old = backup.folder(root)
        old.rename(old.with_name(f"{old.name}.before-{time.strftime('%Y%m%dT%H%M%S')}"))
    was_off = str(root) in (config().get("off") or [])
    if was_off and not (root / ".watchpost" / "last-render.md").exists() and (root / "MASTER_PLAN.md").exists():  # .watchpost was deleted meanwhile: what was changed in the file cannot be told apart
        shutil.copyfile(root / "MASTER_PLAN.md", root / f"MASTER_PLAN.md.before-{time.strftime('%Y%m%dT%H%M%S')}")
    if was_off:
        with change_config() as c:
            c["off"] = [x for x in c["off"] if x != str(root)]
    if db.exists() and not is_on(root) and not was_off:
        with closing(backup.reader(db, 15)) as c:
            try:
                n = c.execute("select count(*) from tasks").fetchone()[0]
                other = [r[0] for r in c.execute("select distinct status from tasks") if r[0] not in plan_db.VALID_STATUSES]
            except sqlite3.OperationalError:
                n, other = 0, []
            try:
                own = c.execute("select value from plan_meta where key = 'mode'").fetchone() == ("db_first",)
            except sqlite3.OperationalError:
                own = False
        if n and not args.adopt:
            raise Refused(f"refused: this project already has a task database with {n} tasks (Watchpost or plan-db). Moving it is a step "
                          "of its own, with a backup and the owner's yes; then add --adopt.")
        args.board = bool(n) and not own and set(other) <= set(BOARD_STATUS) and (bool(other) or (root / "MASTER_PLAN.md").exists())  # the plan file is the source here, and the database is the board's copy of it
        if other and not args.board:
            raise Refused(f"refused: tasks here have the status {', '.join(sorted(other))}, which this version does not list as open work, so they "
                          "would drop out of sight. Nothing was changed.")
    if getattr(args, "board", False) and (args.from_file or not (root / "MASTER_PLAN.md").exists()):
        raise Refused("refused: the board keeps a copy here of MASTER_PLAN.md in this folder, which has to be there and is what is read. Nothing was changed.")
    src = Path(args.from_file) if args.from_file else next((root / x for x in ("MASTER_PLAN.md", "docs/MASTER_PLAN.md") if (root / x).exists()), None)
    if src and not src.is_absolute():
        src = root / src
    if was_off and not args.from_file and backup.has_own(root):  # the file `off` wrote from this very list; what was changed in it since comes in as the owner's hand edit
        src = None
    if args.from_file and not (src and src.exists()):
        raise Refused(f"refused: {src} does not exist")
    out: dict = {"ok": True, "root": str(root)}
    plan, was = root / "MASTER_PLAN.md", None
    plan_was = plan.read_bytes() if plan.exists() else None
    if db.exists():
        was = sqlite3.connect(":memory:")
        with closing(backup.reader(db, 15)) as c:
            c.backup(was)
    was_something = bool(was and was.execute("select count(*) from sqlite_master where name = 'tasks'").fetchone()[0] and was.execute("select count(*) from tasks").fetchone()[0])
    try:
        start_in(args, root, src, out)
    except Exception:  # all or nothing: a start that failed leaves the project as it was
        if was:
            with closing(sqlite3.connect(db, timeout=15)) as c:
                was.backup(c)
        if plan_was is not None and not getattr(args, "file_is_newer", False):
            plan.write_bytes(plan_was)
        raise
    finally:
        if was:
            was.close()
    if src and src != plan:
        out["old_plan_file"] = f"{src} is no longer read; tell the owner, so nobody edits a stale copy"
    out["plan"] = str(plan)
    out.update(channels_back(root))
    import shared
    if (note := shared.apart(root)):
        out["server"] = f"Tell the owner in one line: {note}"
    if (not was or not was_off and not was_something) and (old := backup.relatives(root)):
        out["copies_of_the_same_project"] = [{"folder": x["folder"], "tasks": x["tasks"], "last_change": x["at"]} for x in old]
        out["next"] = "tasks of this project were kept under another folder. Tell the owner; `restore --project <that folder>` brings them here"
    if (note := codex_note(root)):
        out["codex"] = note
    return say(out)


def channels_back(root: Path) -> dict:
    """The claude.ai projects that were connected when it was turned off are connected again, unless one works on something else by now."""
    with change_config() as c:
        was = (c.get("channels_off") or {}).pop(str(root), [])
        back = [x for x in was if x not in (c.get("channels") or {})]
        c.setdefault("channels", {}).update({x: str(root) for x in back}) if was else None
    return {"channels": back, **({"channels_elsewhere_now": sorted({*was} - {*back})} if len(back) < len(was) else {})} if was else {}


def start_in(args, root: Path, src: Path | None, out: dict) -> None:
    with plan_db.open_db(root) as conn:
        already = rules.rules_on(conn)
        rules.ensure(conn)
        with conn:
            rules.set_meta(conn, "mode", "db_first")
            rules.set_meta(conn, "rules", "on")
            conn.execute("insert or ignore into plan_meta (key, value) values ('initialized_at', ?)", (rules.now_iso(),))
            conn.execute("insert or ignore into plan_meta (key, value) values ('rules_since', ?)", (rules.now_iso(),))
            if args.only and not already:
                for k in rules.RULES:
                    rules.set_meta(conn, f"rule.{k}", "on" if k in args.only else "off")
            if args.how_to_work:
                rules.set_meta(conn, "how_to_work", args.how_to_work)
        board = getattr(args, "board", False)
        if board:
            time.sleep(BOARD_PAUSE)  # whoever looked just before the mode changed may still be writing the file; from now on they come to the database
        read = src.read_bytes() if board else b""
        try:
            if src and not already:
                out["import"] = import_plan(conn, src, args.by or "master-plan", board=getattr(args, "board", False))
        except Exception:
            with conn:
                rules.set_meta(conn, "mode", "plan_file")
                rules.set_meta(conn, "rules", "off")
            raise
        out["outside_git"] = keep_out_of_git(root)
        if board and src.read_bytes() != read:
            args.file_is_newer = True
            raise Refused("refused: MASTER_PLAN.md was changed while the list was being taken over. Nothing was changed; run it again.")
        plan_db.render(conn, root)
        out["tasks"] = conn.execute("select count(*) from tasks").fetchone()[0]


BOARD_PAUSE = 2  # seconds
BOARD_STATUS = {"planned": "open", "paused": "blocked", "review": "in_progress", "open": "open", "in_progress": "in_progress", "blocked": "blocked", "done": "done", "dropped": "dropped"}


def import_plan(conn: sqlite3.Connection, src: Path, by: str, dry: bool = False, board: bool = False) -> dict:
    """All or nothing: what was read is compared with what was stored, task by task, before it is saved.
    With `board` the database is a board's copy of this same file: its dates, claims and history stay, and everything the file says comes from the file."""
    text = src.read_text(encoding="utf-8", errors="replace")
    p = importer.parse(text)
    lost = importer.ids_in(text) - {t["id"] for t in p.tasks}
    if lost:
        raise Refused(f"refused: these ids are in {src.name} but were not understood: {', '.join(sorted(lost)[:20])}. Nothing was imported.")
    report = {"imported": 0, "already_there": 0, "conflicts": p.conflicts, "lines_that_are_not_tasks": len(p.leftovers), "by_status": {}}
    if board:  # what the board never had as a task is text of the file, such as the steps inside a task: no new tasks come of it
        for t in [t for t in p.tasks if not t["id"]]:
            at = t["parent"]
            while at and not at["id"]:
                at = at["parent"]
            line = f"- [{'x' if t['status'] in plan_db.DONE_STATES else ' '}] {t['title']}"
            if at:
                at["details"] += [line, *t["details"]]
            else:
                p.leftovers.append((t["line"], " ".join([line, *t["details"]])))
        p.tasks[:] = [t for t in p.tasks if t["id"]]
        p.leftovers.sort()
        report["lines_that_are_not_tasks"] = len(p.leftovers)
    if p.leftovers:
        report["not_understood"] = [f"line {n}: {plan_db.one_line(x, 160)}" for n, x in p.leftovers[:20]]
        report["ask"] = "show the owner the lines in not_understood that may be work, and ask once which of them to add"
    if dry:
        for t in p.tasks:
            report["by_status"][t["status"]] = report["by_status"].get(t["status"], 0) + 1
        report["tasks_found"] = len(p.tasks)
        return report
    root = Path(conn.execute("pragma database_list").fetchone()[2]).parent.parent
    keep = root / ".watchpost" / "imports"
    keep.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    shutil.copyfile(src, keep / f"{stamp}-{src.name}")
    if p.leftovers:
        (keep / f"{stamp}-not-tasks.txt").write_text("\n".join(f"{n}: {x}" for n, x in p.leftovers) + "\n", encoding="utf-8")
        report["lines_kept_in"] = str(keep / f"{stamp}-not-tasks.txt")
    ts = plan_db.now_iso()
    have = {r[0] for r in conn.execute("select id from tasks")}
    # A list with no ids is matched by title and parent, so importing twice adds nothing.
    titles = {(r[0].strip().casefold(), r[1] or "") for r in conn.execute("select t.title, d.parent from tasks t left join task_details d on d.task_id = t.id")}
    number = max([int(m.group(1)) for x in have | {t["id"] or "" for t in p.tasks} if (m := re.match(r"^T-(\d+)$", x))], default=0)
    new = []
    with conn:
        for t in p.tasks:
            parent = t["parent"]["id"] if t["parent"] else None
            if board and t["id"] in have:
                was = conn.execute("select status from tasks where id = ?", (t["id"],)).fetchone()[0]
                if was in BOARD_STATUS and was != "review":
                    if t["status"] != BOARD_STATUS[was] and t["status"] != "dropped":
                        report["conflicts"].append(f"{t['id']}: the board says {was}, the file reads as {t['status']}; kept {BOARD_STATUS[was]}")
                        t["status"] = BOARD_STATUS[was]
                else:
                    t["status"] = "in_progress"
                    t["details"].append("It was in review when the list moved here.")
                conn.execute("update tasks set title = ?, status = ?, priority = ?, lane = ?, closed_at = case when ? then coalesce(closed_at, updated_at) end where id = ?",
                             (t["title"], t["status"], PRIORITY.get(t["priority"] or "", "normal"), t["lane"] or "general", t["status"] in plan_db.DONE_STATES, t["id"]))
                conn.execute("delete from deps where task_id = ?", (t["id"],))
                rules.set_details(conn, t["id"], parent=parent, details="\n".join(t["details"]).strip(), done_when=t["done_when"], priority_raw=t["priority"] or "")
                for d in t["deps"]:
                    conn.execute("insert or ignore into deps (task_id, depends_on) values (?, ?)", (t["id"], d))
                rules.event(conn, t["id"], "import", was, t["status"], by, f"from {src.name}, line {t['line']}, which was the source until now")
                new.append(t)
                report["by_status"][t["status"]] = report["by_status"].get(t["status"], 0) + 1
                continue
            if t["id"] in have or (not t["id"] and (t["title"].strip().casefold(), parent or "") in titles):
                report["already_there"] += 1
                if not t["id"]:
                    row = conn.execute("select t.id from tasks t left join task_details d on d.task_id = t.id where lower(trim(t.title)) = lower(?) "
                                       "and coalesce(d.parent, '') = ?", (t["title"].strip(), parent or "")).fetchone()
                    t["id"] = row[0] if row else None
                continue
            if not t["id"]:
                number += 1
                t["id"] = f"T-{number:03d}"
            prio = PRIORITY.get(t["priority"] or "", "normal")
            conn.execute("insert into tasks (id, title, status, priority, lane, created_at, updated_at, closed_at) values (?, ?, ?, ?, ?, ?, ?, ?)",
                         (t["id"], t["title"], t["status"], prio, t["lane"] or "general", ts, ts, ts if t["status"] in plan_db.DONE_STATES else None))
            rules.set_details(conn, t["id"], parent=parent, details="\n".join(t["details"]).strip(), done_when=t["done_when"], priority_raw=t["priority"] or "")
            for d in t["deps"]:
                conn.execute("insert or ignore into deps (task_id, depends_on) values (?, ?)", (t["id"], d))
            rules.event(conn, t["id"], "import", None, t["status"], by, f"imported from {src.name}, line {t['line']}")
            have.add(t["id"])
            new.append(t)
            report["by_status"][t["status"]] = report["by_status"].get(t["status"], 0) + 1
        for t in new:
            r = conn.execute("select title, status from tasks where id = ?", (t["id"],)).fetchone()
            d = rules.details(conn, t["id"])
            if not r or (r[0], r[1]) != (t["title"], t["status"]) or d["details"] != "\n".join(t["details"]).strip() \
                    or (d["parent"] or None) != (t["parent"]["id"] if t["parent"] else None):
                raise Refused(f"refused: {t['id']} was not stored as it was read; nothing was imported")
        for t in new:  # the name another tool has for it: that tool finds the same task from now on, and does not write a second one
            if (m := re.search(r"(?m)^\W*Key\W*:\W*([\w.-]+)", "\n".join(t["details"]))) and rules.KEY.fullmatch(m[1]) and not rules.by_key(conn, m[1]):
                rules.event(conn, t["id"], "add", None, None, by, f"key:{m[1]} the name it had in {src.name}")
        if board and (rest := sorted(have - {t["id"] for t in p.tasks})):
            for tid, was in [(r[0], r[1]) for r in conn.execute("select id, status from tasks").fetchall() if r[0] in rest]:
                conn.execute("update tasks set status = ? where id = ?", (BOARD_STATUS.get(was, "open"), tid))
            report["only_on_the_board"] = rest
        # A dependency on an id nobody has would hold its task back for ever: keep it as a note.
        for a, b in conn.execute("select task_id, depends_on from deps where depends_on not in (select id from tasks)").fetchall():
            conn.execute("delete from deps where task_id = ? and depends_on = ?", (a, b))
            d = rules.details(conn, a)
            rules.set_details(conn, a, details=(d["details"] + f"\nThe old plan says it depends on {b}, which is not in the plan.").strip())
    report["imported"] = len(new)
    return report


# ---------- tasks ----------

def create_task(conn, title: str, by: str, why: str, *, done_when: str = "", details: str = "", priority: str = "P2", lane: str = "general",
                parent: str | None = None, due: str | None = None, deps: list[str] | None = None, key: str = "", like: str = "") -> str:
    title = title.strip()
    if not title:
        raise Refused("refused: a task needs a title")
    if key and not rules.KEY.fullmatch(key):
        raise Refused(f"refused: --key is the name another tool has for this task, such as fix-the-export, not \"{key}\"")
    if key and (had := rules.by_key(conn, key)):
        raise Refused(f"refused: {had} \"{rules.title_of(conn, had)}\" has the key {key} already: --link {had}")
    for x in [parent, like, *(deps or [])]:
        if x and not conn.execute("select 1 from tasks where id = ?", (x,)).fetchone():
            raise Refused(f"refused: {x} does not exist")
    due = rules.valid_due(due)
    tid, ts = plan_db.next_id(conn), plan_db.now_iso()
    conn.execute("insert into tasks (id, title, status, priority, lane, created_at, updated_at) values (?, ?, 'open', ?, ?, ?, ?)",
                 (tid, title, PRIORITY[priority], lane, ts, ts))
    rules.set_details(conn, tid, parent=parent, details=details, done_when=done_when, due=due, priority_raw=priority)
    for d in deps or []:
        conn.execute("insert or ignore into deps (task_id, depends_on) values (?, ?)", (tid, d))
    rules.fits_in(conn, tid, parent)
    rules.event(conn, tid, "add", None, "open", by, why)
    if key:
        rules.event(conn, tid, "key", None, None, by, key)
    if like:
        rules.event(conn, tid, "note", None, None, by, f"Like {like} \"{rules.title_of(conn, like)}\", but another thing: read there what was done")
    return tid


def finish_task(conn, spec: str, by: str, r: dict) -> str:
    """Something small that was asked and done at once: the task, its proof and its end in one step, so that it is not only a note."""
    title, _, rest = spec.partition("::")
    did, _, checked = rest.partition("::")
    if not (title.strip() and rules.says_something(did) and rules.says_something(checked)):
        raise Refused("refused: write it as --did \"title :: what was done :: how you checked it\", each in a few real words")
    tid = create_task(conn, title, by, f"from {r['id']}", done_when=did.strip())
    rules.write_receipt(conn, tid, by, {"checked": checked, "result": did, "no_code": "done before the task was written", "not_visible": "done and settled in one step"})
    conn.execute("update tasks set status = 'done', updated_at = ?, closed_at = ? where id = ?", (plan_db.now_iso(), plan_db.now_iso(), tid))
    rules.event(conn, tid, "status", "open", "done", by, f"{did.strip()} (checked: {checked.strip()})")
    rules.doubt(conn, tid, by, f"{tid} \"{rules.title_of(conn, tid)}\" was closed without asking the owner to try it (done and settled in one step)", quiet=True)
    return tid


def need_rules(conn) -> None:
    if not rules.rules_on(conn):
        raise Refused("refused: this project is not on master-plan yet (`start` turns it on)")


def cmd_task(args, root: Path) -> int:
    left = ""
    with plan_db.open_db(root) as conn:
        need_rules(conn)
        with conn:
            r = rules.request(conn, args.request) if args.request else None
            near = "" if args.because or args.like or not rules.on(conn, "settle_fits") else rules.check_new(conn, r, f"{args.title} {args.done_when}", r["at"] if r else rules.now_iso(), by=args.by)
            tid = create_task(conn, args.title, args.by, args.why, done_when=args.done_when, details=args.details, priority=args.priority,
                              lane=args.lane, parent=args.parent, due=args.due, deps=args.after, key=args.key or "", like=args.like or "")
            if r:
                n = conn.execute("select count(*) from request_tasks where request_id = ?", (r["id"],)).fetchone()[0] + 1
                items = rules.listed_items(r["text"])
                if items > max(n, 1):  # one of several things: the message is finished only when each has its task
                    conn.execute("insert or ignore into request_tasks (request_id, task_id) values (?, ?)", (r["id"], tid))
                    left = f"{r['id']} lists {items} things and {n} of them have a task; it stays open until each has one (`task … --request {r['id']}`), or `settle {r['id']} --covers` says how they were grouped"
                else:
                    rules.settle_request(conn, r["id"], args.by, [tid], None, None, "added one by one with task --request")
        if r and not args.key:
            rules.say_status(conn, "queued" if rules.full(conn, args.by) else "opened", [tid], args.by)
        plan_db.render_markdown(conn, root)
    out = {"ok": True, "id": tid, **({"message": left} if left else {}), **({"look": near} if near else {})}
    if not args.done_when.strip():
        out["still_needed"] = f"a done line before it can close: edit {tid} --done-when \"...\""
    return say(out)


def cmd_edit(args, root: Path) -> int:
    """A change of what is asked (title, notes, done line) cancels an old proof: the task has to be checked again."""
    with plan_db.open_db(root) as conn:
        need_rules(conn)
        t = conn.execute("select * from tasks where id = ?", (args.id,)).fetchone()
        if not t:
            raise Refused(f"task not found: {args.id}")
        for x in [args.parent, *args.after]:
            if x and (x == args.id or not conn.execute("select 1 from tasks where id = ?", (x,)).fetchone()):
                raise Refused(f"refused: {x} cannot be used here")
        out: dict = {"ok": True, "id": args.id}
        with conn:
            before = rules.scope_sha(conn, args.id)
            if args.title:
                conn.execute("update tasks set title = ? where id = ?", (args.title.strip(), args.id))
            if args.priority:
                conn.execute("update tasks set priority = ? where id = ?", (PRIORITY[args.priority], args.id))
            if args.lane:
                conn.execute("update tasks set lane = ? where id = ?", (args.lane, args.id))
            rules.set_details(conn, args.id, parent=args.parent, details=args.details, done_when=args.done_when, due=rules.valid_due(args.due),
                              priority_raw=args.priority)
            for d in args.after:
                conn.execute("insert or ignore into deps (task_id, depends_on) values (?, ?)", (args.id, d))
            if args.after or args.parent:
                rules.fits_in(conn, args.id, args.parent)
            if args.weigh:
                heavy = rules.read_weight(args.weigh)
                rules.keep_weight(conn, args.id, heavy, args.by)
                if heavy["urgent"] and not args.priority and t["priority"] in ("normal", "low"):
                    conn.execute("update tasks set priority = 'high' where id = ?", (args.id,))
            for d in args.not_after:
                conn.execute("delete from deps where task_id = ? and depends_on = ?", (args.id, d))
            status = t["status"]
            reworded = rules.scope_sha(conn, args.id) != before and rules.asked_for(conn, args.id) and (args.title or args.done_when)
            if rules.scope_sha(conn, args.id) != before and rules.void(conn, args.id, f"what is asked changed: {args.why}"):
                status = "open"
                out["reopened"] = "what is asked changed, so the old proof no longer counts"
            conn.execute("update tasks set status = ?, updated_at = ?, closed_at = case when ? in ('done', 'dropped') then closed_at end where id = ?",
                         (status, plan_db.now_iso(), status, args.id))
            rules.event(conn, args.id, "edit", t["status"], status, args.by, args.why)
            if reworded:
                now = lambda: f"\"{rules.title_of(conn, args.id)}\"" + (f", done when: {plan_db.one_line(rules.details(conn, args.id)['done_when'], 120)}" if args.done_when else "")
                rules.event(conn, args.id, "aside", None, None, args.by, f"What you asked for in {args.id} was reworded: \"{plan_db.one_line(t['title'], 100)}\" is now {now()}")
        out["status"] = status
        plan_db.render_markdown(conn, root)
    return say(out)


def cmd_ask(args, root: Path) -> int:
    """The owner was shown a design. Its task waits for their word: not free, not built, not done."""
    with plan_db.open_db(root) as conn:
        need_rules(conn)
        tid = args.id.upper()
        t = conn.execute("select status from tasks where id = ?", (tid,)).fetchone()
        if not t:
            raise Refused(f"refused: {tid} does not exist")
        if not rules.on(conn, "design_waits"):
            raise Refused("refused: the rule design_waits is off in this project")
        waits = rules.waits_for_word(conn, tid)
        if args.withdraw:
            if not waits:
                raise Refused(f"refused: {tid} is not waiting for the owner's word")
            if not rules.says_something(args.why):
                raise Refused("refused: --withdraw needs a real sentence in --why")
            with conn:
                conn.execute("delete from shown where task_id = ?", (tid,))
                conn.execute("update tasks set status = 'open', updated_at = ? where id = ?", (plan_db.now_iso(), tid))
                rules.event(conn, tid, "status", "blocked", "open", args.by, f"it does not wait for the owner's word after all: {args.why}")
                rules.event(conn, tid, "aside", None, None, args.by, f"{tid} \"{rules.title_of(conn, tid)}\" no longer waits for your word on the design: {args.why}")
            plan_db.render_markdown(conn, root)
            return say({"ok": True, "id": tid, "status": "open"})
        if not rules.says_something(args.what) or not (args.at or "").strip():
            raise Refused("refused: say what the owner was shown (--what \"three designs of the menu\") and where they can see it (--at, the link, the number of the message with the card, or the file)")
        if not waits:
            mine = conn.execute("select token from leases where task_id = ? and holder = ?", (tid, args.by)).fetchone()  # taken with another tool of the project, which keeps the key itself
            code, res, _ = plan_db.change_status(conn, plan_db.Tasks(conn, root), tid, "blocked", args.by, args.token or (mine and mine[0]), f"shown to the owner, waits for their word: {args.what}")
            if code:
                print(res if isinstance(res, str) else res.get("message") or json.dumps(res, ensure_ascii=False), file=sys.stderr)
                return code
        ts = plan_db.now_iso()
        with conn:
            conn.execute("insert or replace into shown (task_id, what, seen_at, at, by, last_at, times, answer) values (?, ?, ?, ?, ?, ?, 0, null)", (tid, args.what, args.at.strip(), ts, args.by, ts))
            rules.event(conn, tid, "shown", None, None, args.by, f"{args.what} ({args.at.strip()})")
        plan_db.render_markdown(conn, root)
    return say({"ok": True, "id": tid, "status": "waiting_for_word", "next": "Nothing to build until the owner answers. Their message that picks one or asks for a change, tied to this task, opens it again; you may go on with other work"})


def cmd_approve(args, root: Path) -> int:
    with plan_db.open_db(root) as conn:
        need_rules(conn)
        a = conn.execute("select * from approvals where task_id = ?", (args.id,)).fetchone()
        if not a:
            raise Refused(f"refused: {args.id} is not waiting for the owner")
        r = rules.owner_words(conn, args.request, a["asked_at"], f"approving {args.id}")
        d = rules.details(conn, args.id)
        about = rules.subject(" ".join([conn.execute("select title from tasks where id = ?", (args.id,)).fetchone()[0], d["done_when"], d["details"], a["what_to_try"]]))
        others = conn.execute("select count(*) from approvals where task_id != ? and asked_at <= ?", (args.id, r["at"])).fetchone()[0]
        yes = rules.short_yes(r["text"])
        said = rules.exact_words(r, args.words or (r["text"] if yes and not others else None), f"say that {args.id} works" + (f" ({others} more wait for a yes)" if others else ""),
                                 rules.says_no, f"If it does not work, `status {args.id} open --why …`. The rest of the message stays open and is settled by itself.")
        rules.one_for_one(conn, r, args.id, said, about)
        rules.doubt(conn, args.id, args.by, f"{args.id} was closed on the owner's words \"{plan_db.one_line(said, 160)}\" in {r['id']}", quiet=rules.says_status(conn, args.by))
        more = not yes and any(w not in rules.YES and not rules.share_a_word(rules.subject(w) or {w}, about) for w in rules.words(r["text"]))
        ts = plan_db.now_iso()
        with conn:
            conn.execute("update tasks set status = 'done', updated_at = ?, closed_at = ? where id = ?", (ts, ts, args.id))
            conn.execute("delete from approvals where task_id = ?", (args.id,))
            conn.execute("insert or ignore into request_tasks (request_id, task_id) values (?, ?)", (r["id"], args.id))
            if r["state"] == "new" and not more:
                conn.execute("update requests set state = 'linked', closed_at = ? where id = ?", (ts, r["id"]))
            rules.event(conn, args.id, "approve", "blocked", "done", args.by, f"the owner wrote ({r['id']}): {plan_db.one_line(r['text'], 300)}")
        rules.say_status(conn, "finished", [args.id], args.by, quote=plan_db.one_line(said, 160))
        plan_db.render_markdown(conn, root)
    return say({"ok": True, "id": args.id, "status": "done", "owner_wrote": r["text"][:300],
                **({"next": f"{r['id']} may ask for something else too, so it is still open: settle it"} if more and r["state"] == "new" else {})})


def undo_tap(conn, root: Path, tid: str, args) -> int:
    """A close or a cancel on a board, taken back by the one who made it, as long as nothing happened to the task since."""
    t = conn.execute("select status from tasks where id = ?", (tid,)).fetchone()
    e = conn.execute("select * from plan_events where task_id = ? and action != 'refused' and coalesce(old_status, '') != coalesce(new_status, '') order by id desc limit 1", (tid,)).fetchone()
    if not t or not e or t[0] not in ("done", "dropped") or e["new_status"] != t[0] or not plan_db.same_agent(e["agent"], args.by):
        raise Refused(f"refused: {tid} was not closed by {args.by} just now, or something happened to it since")
    # A task in work goes back to open, kept for the one that had it: its old token ended with the close.
    had = conn.execute("select agent from plan_events where task_id = ? and action in ('claim', 'take') order by id desc limit 1", (tid,)).fetchone() if e["old_status"] == "in_progress" else None
    back, why = "blocked" if e["old_status"] == "blocked" else "open", f"{args.by} took it back"
    with conn:
        conn.execute("update receipts set void_at = ?, void_reason = ? where task_id = ? and void_at is null", (plan_db.now_iso(), why, tid))
        conn.execute("update tasks set status = ?, updated_at = ?, closed_at = null where id = ?", (back, plan_db.now_iso(), tid))
        plan_db.free_lease(conn, tid, plan_db.now_s(), reserved_for=had[0] if had else None)
        plan_db.log_event(conn, tid, "status", t[0], back, args.by, why, plan_db.now_iso())
    plan_db.render_markdown(conn, root)
    return say({"ok": True, "id": tid, "old": t[0], "status": back, "kept_for": had[0] if had else None})


def cmd_undo(args, root: Path) -> int:
    """The owner's words were read wrong: what was closed, dropped or switched on them is as it was, and their message is open again."""
    with plan_db.open_db(root) as conn:
        need_rules(conn)
        if args.id in rules.RULES:
            e = conn.execute("select reason from plan_events where action = 'rule' and reason like ? order by id desc limit 1", (f"{args.id} %",)).fetchone()
            if not e:
                raise Refused(f"refused: the rule {args.id} was not switched")
            back = "on" if e[0].split()[1] == "off" else "off"
            if rules.on(conn, args.id) == (back == "on"):
                raise Refused(f"refused: the rule {args.id} is {back} already")
            if back == "off":
                raise Refused(f"refused: a rule goes off only on the owner's own message: `rule {args.id} off --request R-…`")
            with conn:
                rules.set_meta(conn, f"rule.{args.id}", back)
                rules.event(conn, "-", "undo", None, None, args.by, f"the rule {args.id} is {back} again: {args.why}")
            return say({"ok": True, "rule": args.id, "is": back})
        tid = args.id.upper()
        if tid.startswith("R"):
            r = rules.request(conn, tid)
            if rules.not_theirs(conn, tid):
                with conn:
                    rules.event(conn, tid, "theirs", None, None, args.by, args.why)
                return say({"ok": True, "id": tid, "status": r["state"], "next": f"{tid} counts as the owner's again"})
            if r["state"] not in ("nothing", "answered", "elsewhere"):
                raise Refused(f"refused: {tid} was not put away without a task (it is {r['state']})")
            with conn:
                conn.execute("update requests set state = 'new', closed_at = null where id = ?", (tid,))
                conn.execute("insert into request_also (request_id, session, at) values (?, ?, ?) on conflict(request_id, session) do update set settled_at = null", (tid, args.by, plan_db.now_iso()))
                rules.event(conn, tid, "undo", r["state"], "new", args.by, args.why)
            plan_db.render_markdown(conn, root)
            return say({"ok": True, "id": tid, "status": "open", "next": f"{tid} is open again: read it once more and settle it"})
        if os.environ.get("PLAN_DB_HOST") == "1" and plan_db.is_closer(args.by):
            return undo_tap(conn, root, tid, args)
        e = conn.execute("select id, reason from plan_events where task_id = ? and action = 'doubt' order by id desc limit 1", (tid,)).fetchone()
        now = conn.execute("select status from tasks where id = ?", (tid,)).fetchone()
        move = e and conn.execute("select id, action, old_status, new_status from plan_events where task_id = ? and new_status in ('done', 'dropped') and id >= ? order by id desc limit 1", (tid, e[0])).fetchone()
        if not now or not move or now[0] != move["new_status"]:
            raise Refused(f"refused: {tid} was not closed on the owner's words or without them" + (f" (it is {now[0]}); `status {tid} open --why …` opens it" if now else ""))
        ts, was = plan_db.now_iso(), move["old_status"] if move["old_status"] in ("open", "blocked") else "open"
        proof = rules.live_receipt(conn, tid)
        waits = bool(proof and was == "blocked" and not str(proof["visible"]).startswith("not visible:"))
        rid = e[1].rsplit(" ", 1)[-1]
        rid = rid if re.fullmatch(r"R-\d+", rid) else ""  # closed without words of the owner, so no message has to come back
        with conn:
            conn.execute("update tasks set status = ?, updated_at = ?, closed_at = null where id = ?", (was if waits or move["action"] != "approve" else "open", ts, tid))
            if waits:  # it waits for the owner's yes again, as before
                conn.execute("insert or replace into approvals (task_id, receipt_id, what_to_try, asked_at, asked_by) values (?, ?, ?, ?, ?)", (tid, proof["id"], proof["visible"], proof["at"], proof["actor"]))
            before = plan_db.last_note(conn, tid)
            rules.event(conn, tid, "undo", now[0], was, args.by, args.why)
            rules.event(conn, tid, "note", None, None, args.by, f"It was {now[0]} and taken back: {args.why}. What was done then: {e[1][:300]}" + (f". Before that: {before}" if before else ""))
            if move["action"] == "approve":
                conn.execute("delete from request_tasks where request_id = ? and task_id = ?", (rid, tid))
            if rid and not conn.execute("select 1 from request_tasks where request_id = ?", (rid,)).fetchone():
                conn.execute("update requests set state = 'new', closed_at = null where id = ?", (rid,))
                conn.execute("insert into request_also (request_id, session, at) values (?, ?, ?) on conflict(request_id, session) do update set settled_at = null", (rid, args.by, ts))
        plan_db.render_markdown(conn, root)
    return say({"ok": True, "id": tid, "status": "waiting_for_owner" if waits else was, "next": f"{rid} is open again: read it once more and settle it"})


# ---------- requests ----------

def cmd_requests(args, root: Path) -> int:
    with plan_db.open_db(root) as conn:
        need_rules(conn)
        if args.all:
            rows = [dict(r) for r in conn.execute("select * from requests where source != 'automated' order by cast(substr(id, 3) as integer) desc limit ?", (args.limit,))]
        else:
            rows = rules.open_requests(conn)
        auto = conn.execute("select count(*) from requests where state = 'automated'").fetchone()[0]
        for r in rows:
            r["tasks"] = [x[0] for x in conn.execute("select task_id from request_tasks where request_id = ? order by 1", (r["id"],))]
            r.pop("text_hash")
    return say({"ok": True, "requests": rows, "automated_not_shown": auto})


def cmd_report(args, root: Path) -> int:
    """A message of the owner that an agent found in the project's chat, where no hook runs. It stays open like any other, but it is the
    agent's copy, so it cannot approve or drop anything until the message itself arrives."""
    with plan_db.open_db(root) as conn:
        need_rules(conn)
        with conn:
            r = rules.record_request(conn, args.text, args.by, "reported", args.message)
            if r:
                rules.event(conn, r["id"], "report", None, r["state"], args.by, f"found in the project chat: {args.message}")
        plan_db.render_markdown(conn, root)
        had = conn.execute("select id from requests where text_hash = ?", (hashlib.sha256(args.message.encode()).hexdigest(),)).fetchone()
    return say({"ok": True, "new": bool(r), "id": had[0] if had else None})


def owners_messages(texts: list) -> dict:
    """{message id: (when, words)} of the owner's messages in whatever a chat tool returned, saved as it came."""
    from hook import NO_WORDS
    found, decode = {}, json.JSONDecoder()

    def walk(x):
        if isinstance(x, list):
            for v in x:
                walk(v)
        elif isinstance(x, dict):
            mid, who = str(x.get("id") or x.get("message_id") or ""), str(x.get("author") or x.get("from") or "")
            if mid.startswith("cmsg_") and who in ("user", "human"):
                body = next((x[k] for k in ("body", "text") if isinstance(x.get(k), str)), "")
                found[mid] = (str(x.get("created_at") or x.get("at") or x.get("sent_at") or ""), body if body.strip() else NO_WORDS)
            for v in x.values():
                if isinstance(v, str) and '"cmsg_' in v:
                    scan(v)
                else:
                    walk(v)

    def scan(text):
        at = 0
        while (m := re.search(r"[\[{]", text[at:])):
            try:
                value, end = decode.raw_decode(text, at + m.start())
                walk(value)
                at = end
            except ValueError:
                at += m.start() + 1
    for t in texts:
        scan(t)
    return found


def on_this_computer(project: Path, since: str) -> dict:
    """The owner's messages in the conversations kept on this computer: those of this project's channels, and what they typed in its folder."""
    import hook
    chans = tuple("cmsg_" + c[5:] for c, r in (config().get("channels") or {}).items() if r == str(project))
    after, found = datetime.fromisoformat(since.replace("Z", "+00:00")).timestamp() if since else 0, {}
    for f in (Path.home() / ".claude" / "projects").glob("*/*.jsonl") if chans else []:
        if f.stat().st_mtime < after:
            continue
        for _, said in hook.from_the_conversation({"transcript_path": str(f)}):
            for text, source, key in hook.sort_out({}, said, since):
                if source == "typed" and str(key).startswith(chans):
                    found.setdefault(key, ("", text))
    return {**found, **typed_here(project, after)}


def typed_here(project: Path, after: float) -> dict:
    """What a person typed in this project's folder, by the files Claude Code and Codex keep. Scripts and other agents are left out."""
    import hook
    found, inside = {}, lambda d: d and (Path(d) == project or project in Path(d).parents)

    def lines(f: Path):
        with contextlib.suppress(OSError), f.open("rb") as x:
            for raw in x:
                if b'"user' in raw or b"session_meta" in raw or b"queued_command" in raw:
                    with contextlib.suppress(ValueError):
                        yield json.loads(raw)

    def keep(key: str, at: str, said) -> None:
        said = hook.whole(said)
        if not isinstance(said, str) or not said.strip() or datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp() < after:
            return
        for text, source, own in hook.sort_out({}, said):
            if source != "typed" or not text.strip():
                continue
            if str(own).startswith("cmsg_"):  # it came from the project's chat, and is known by its number there
                found.setdefault(own, ("", text))
                continue
            k = f"local-{key}"
            while k in found and found[k][1] != text:  # several in one moment
                k += "+"
            found.setdefault(k, (at, text))
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(project))
    for f in (Path.home() / ".claude" / "projects").glob(f"{slug}*/*.jsonl"):
        if f.stat().st_mtime < after:
            continue
        for r in lines(f):
            said = (r.get("message") or {}).get("content") if r.get("type") == "user" else (r.get("attachment") or {}).get("prompt") if (r.get("attachment") or {}).get("type") == "queued_command" else None
            if isinstance(said, list):
                said = "" if any(b.get("type") == "tool_result" for b in said) else "\n".join(b.get("text") or "" for b in said)
            if said and r.get("uuid") and r.get("timestamp") and inside(r.get("cwd")) and not (r.get("isMeta") or r.get("isSidechain") or r.get("isCompactSummary")) \
                    and not str(r.get("entrypoint") or "").startswith("sdk") and r.get("promptSource") in (None, "typed", "queued"):
                keep(r["uuid"], r["timestamp"], said)
    for f in (Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions").glob("*/*/*/*.jsonl"):
        if f.stat().st_mtime < after:
            continue
        for n, r in enumerate(lines(f)):
            p = r.get("payload") or {}
            if n == 0 and (r.get("type") != "session_meta" or not inside(p.get("cwd")) or p.get("originator") == "codex_exec" or p.get("source") == "exec" or isinstance(p.get("source"), dict)):
                break
            if p.get("type") == "user_message" and r.get("timestamp"):
                keep(f"{f.stem}-{r['timestamp']}", r["timestamp"], p.get("message"))
    return found


def compare_batches(argv: list, project: Path) -> list:
    """The `compare` commands to run: the files are read here, where they are, and their messages go in portions a command line can hold (32,000 characters on Windows)."""
    files, rest, i = [], [], 1
    while i < len(argv):
        if argv[i].startswith("-"):
            n = 1 if "=" in argv[i] or argv[i] in ("--whole", "--from-chat") else 2  # these two stand alone
            rest += argv[i:i + n]
            i += n
        else:
            files.append(argv[i])
            i += 1
    import codex_cloud
    cloud, silent = codex_cloud.look(project)
    if silent is not None:
        rest += ["--silent", json.dumps(silent, ensure_ascii=False)]
    if files:
        rows = [[k, *v] for k, v in owners_messages([Path(f).read_text(encoding="utf-8", errors="replace") for f in files]).items()]
        rest += ["--from-chat"]
    else:
        db = store(project) / ".watchpost" / "db.sqlite"
        since = ""
        if db.exists():
            with closing(backup.reader(db, 5)) as c:
                since = rules.meta(c, "rules_since") or ""
        rows = [[k, *v] for k, v in on_this_computer(project, since).items()]
    out, part, size = [], [], 0
    for r in [*rows, *cloud]:
        n = len(json.dumps(r, ensure_ascii=False))
        if part and size + n > 20_000:
            out.append(part)
            part, size = [], 0
        part.append(r)
        size += n
    parts = [*out, part]
    ids = [[short(str(r[0])) for r in x] for x in parts]  # each portion knows what the others hold, or it would miss them
    return [["compare", "--messages", json.dumps(x, ensure_ascii=False), *(["--also-read", ",".join(i for m, y in enumerate(ids) if m != n for i in y)] if len(parts) > 1 else []), *rest] for n, x in enumerate(parts)]


def short(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def one_answer(said: list) -> dict:
    """The answers of all portions as one."""
    out = {"ok": all(x["ok"] for x in said), "owner_messages_read": 0, "were_recorded": 0, "were_missing": []}
    for x in said:
        for k in ("owner_messages_read", "were_recorded", "were_missing"):
            out[k] += x[k]
        out.update({k: x[k] for k in ("next", "warning", "without_number", "problem") if k in x and not (k == "warning" and "nothing was compared" in x[k])})
    return out


def cmd_link(args, root: Path) -> int:
    with plan_db.open_db(root) as conn:
        need_rules(conn)
        with conn:
            out = rules.pass_link_on(conn, args.id, args.task, args.by, args.why or "no") if args.cannot else rules.check_link(conn, args.id, args.task, args.by, args.right, args.why)
        plan_db.render_markdown(conn, root)
    return say({"ok": True, **out, **({"next": "nothing carries this message now: settle it with the right task"} if out["state"] == "new" else {})})


def cmd_sweep(args, root: Path) -> int:
    """No agent needed: what was left open too long goes out through the command in the config's `notify`, once a day for each message.
    Without that command it is only printed."""
    with plan_db.open_db(root) as conn:
        need_rules(conn)
        old = [r for r in rules.left_open(conn) if conn.execute("select ? < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)", (r["at"], f"-{args.hours} hours")).fetchone()[0]
               and conn.execute("select ? < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-1 day')", (rules.meta(conn, f"told.{r['id']}") or "",)).fetchone()[0]]
        tell, sent = config().get("notify"), False
        if old and tell:
            text = "\n".join(f"{r['id']} ({r['at'][:10]}): {plan_db.one_line(r['text'], 200)}" for r in old)
            try:
                sent = subprocess.run(tell, input=text, text=True, encoding="utf-8", capture_output=True, timeout=60).returncode == 0
            except (OSError, subprocess.SubprocessError, TypeError):
                sent = False
        if sent:
            with conn:
                for r in old:
                    rules.set_meta(conn, f"told.{r['id']}", rules.now_iso())
    say({"ok": sent or not old or not tell, "left_open": [{"id": r["id"], "text": plan_db.one_line(r["text"], 200)} for r in old], "sent": sent})
    return 0 if sent or not old or not tell else 1


def cmd_stopped(args, root: Path) -> int:
    """No agent needed. The owner's work that began and stands, in this list or in all the lists kept here; `--all` also leaves it in a file for the daily line."""
    import shared
    lists = {str(Path(r)): None for r in (config().get("channels") or {}).values()} if args.all else {str(root): None}
    found, unread, stand, took = [], [], [], {}
    for r in map(Path, lists):
        began = time.monotonic()
        try:
            with plan_db.open_db(r) as conn:
                if rules.rules_on(conn) and rules.on(conn, "goes_on"):
                    hide = rules.meta(conn, "private") == "on"
                    if args.count:
                        found.append({"list": r.name, **rules.count_stops(conn, args.count)})
                        continue
                    stands = rules.stopped(conn, args.minutes)
                    if rules.on(conn, "two_each") and (old := [x for x in rules.line(conn) if x["since"] < plan_db.iso_of(plan_db.now_s() - 86400)]):
                        stand.append({"list": r.name, "ids": [x["id"] for x in old], "since": min(x["since"] for x in old)})
                    if args.all and not shared.link(r):  # the history is written where the list lives
                        with conn:
                            rules.note_stops(conn, stands)
                    found += [{"list": r.name, **{k: v for k, v in x.items() if not (hide and k in ("title", "note"))}} for x in stands]
            took[str(r)] = time.monotonic() - began
        except Exception as e:  # one list that cannot be read must not hide the others, and must not look like a quiet one
            unread.append({"list": r.name, "why": f"{type(e).__name__}: {e}"[:200]})
    out = {"ok": not unread, "at": rules.now_iso(), "stopped": found, "in_line": stand, "not_read": unread}
    if args.all and not args.count:
        f = backup.home() / "stopped.json"
        new = f.with_suffix(f".{os.getpid()}.new")
        new.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        os.replace(new, f)
        try:  # what fails is looked for after this is safe, and never takes it down
            conf = config().get("failures")
            if conf:
                out["failures"] = {k: v for k, v in failures.run(conf, unread, took).items() if k != "known"}
        except Exception as e:
            out["failures"] = {"why": f"{type(e).__name__}: {e}"[:200]}
    say(out)
    return 1 if unread or "why" in out.get("failures", {}) else 0


def cmd_codex_cloud(args, root: Path) -> int:
    import codex_cloud
    return say(codex_cloud.write(root))


LOOK_UP = 8  # numbers in one call: what the chat's own tool takes


def look_up(waiting: list, conn) -> str:
    """What an agent does with the recorded numbers nobody has seen in the chat yet: a short task with an end, so a small model can do it."""
    cards_bare = len(rules.numberless(conn, "card"))
    bare = f" {cards_bare} answer(s) on a card came without a number, which is how the app hands them over; they cannot be looked up." if cards_bare else ""
    if not waiting:
        return "Every recorded message with a number was seen in the chat already. Nothing to look up." + bare
    groups = [waiting[i:i + LOOK_UP] for i in range(0, len(waiting), LOOK_UP)]
    cards = [w for w in waiting if w[2]]
    return (f"{len(waiting)} recorded message(s) to look up, in {len(groups)} call(s) of the tool that reads the project's messages by id (whole bodies). "
            + " ".join(f"Call {n}: {', '.join(w[1] for w in g)}." for n, g in enumerate(groups, 1))
            + " Save what each call returns into a file of its own, exactly as it came, then run once: compare FILE [FILE…] --looked-up=yes. Read no chat for it and judge nothing yourself; the program says what is missing."
            + (f" Answers on a card ({', '.join(f'{w[0]} = {w[1]}' for w in cards)}) come back as a record written by an agent: when it says the owner chose, add --is-there R-… for it." if cards else "")
            + bare)


def unnumbered(conn) -> dict:
    """What came in the chat's envelope without its number and without a known reason: the check fails on it, so that somebody finds the new way it came."""
    ids = rules.numberless(conn, "envelope", 7)
    return {"ok": False, "without_number": ids, "problem": f"{len(ids)} message(s) of the owner came from the chat without a number, and it is not known why: {', '.join(ids[:20])}. "
            "Tell the owner; they cannot be looked up in the chat"} if ids else {}


def number_known(conn, mid: str, rid: str) -> None:
    """An early version kept the number only as a fingerprint; when the chat shows the number itself, it is written down."""
    conn.execute("insert or ignore into from_chat (request_id, key) values (?, ?)", (rid, mid))
    conn.execute("delete from no_number where request_id = ?", (rid,))


def cmd_compare(args, root: Path) -> int:
    """What the owner wrote, against what is recorded. A message that is missing is added now, and the agent that compared answers for it."""
    from hook import NO_WORDS
    rows = json.loads(args.messages or "[]")
    with plan_db.open_db(root) as conn:
        need_rules(conn)
        waiting = rules.to_look_up(conn) if args.list or args.looked_up else []
        if args.list:
            return say({"ok": True, "owner_messages_read": 0, "were_recorded": 0, "were_missing": [], "next": look_up(waiting, conn), **unnumbered(conn)}) or int(bool(unnumbered(conn)))
        since = rules.meta(conn, "rules_since") or ""
        mine = tuple("cmsg_" + c[5:] for c, r in (config().get("channels") or {}).items() if store(Path(r)) == root)
        seen, missing = 0, []
        with conn:
            for mid, at, text in rows:
                if (mine and not str(mid).startswith((*mine, "codex-", "local-"))) or (at and at[:19] < since[:19]):
                    continue
                seen += 1
                text = rules.files_named(str(text))
                had = conn.execute("select * from requests where text_hash = ?", (hashlib.sha256(str(mid).encode()).hexdigest(),)).fetchone()
                if had and str(mid).startswith("cmsg_"):
                    number_known(conn, str(mid), had["id"])
                if had and had["source"] != "unseen":
                    # The chat shows how a message stands now, so a change that no hook told of is seen here. A long one may have been cut by the tool that read it.
                    if args.from_chat and NO_WORDS not in text and max(len(had["text"]), len(text)) < 2000 and (
                            r := rules.changed(conn, had, rules.clean(text), args.by or "", str(mid), quoted=True, source="reported")):
                        rules.event(conn, r["id"], "report", None, r["state"], args.by, f"changed, and missing until the chat was compared: {mid}")
                        missing.append({"id": r["id"], "at": at, "text": plan_db.one_line(r["text"], 200)})
                    continue
                text = rules.clean(text)  # a key in it was not stored either
                if str(mid).startswith("local-") and conn.execute(
                        "select 1 from requests where text = ? and abs(strftime('%s', at) - strftime('%s', ?)) < 900", (text, at)).fetchone():
                    continue  # its own hook stored it, under another key
                r = rules.record_request(conn, str(text), args.by or "", "reported", str(mid))
                if r:
                    rules.event(conn, r["id"], "report", None, r["state"], args.by, f"missing until the chat was compared: {mid}")
                    missing.append({"id": r["id"], "at": at, "text": plan_db.one_line(r["text"], 200)})
            if args.silent is not None:
                rules.set_meta(conn, "codex_silent", args.silent)
            unread, theirs = [], []
            if args.looked_up:
                came = {str(r[0]) for r in rows}
                for rid, key, _ in waiting:
                    if key in came:
                        rules.mark(conn, "chat", f"there:{rid}")
            if (args.not_there or args.is_there) and not (args.from_chat and (seen or args.also_read)):
                raise Refused("refused: --not-there and --is-there go with the files of the chat you read, so that it is known that you can read it")
            if args.from_chat and (seen or args.looked_up):
                # What is recorded and does not stand in what was read: a part of the chat was not read, or somebody else stored it in the owner's name.
                # The last two days are looked at again also when they were compared, since whoever can store a message can say that too.
                last, ids = rules.meta(conn, "compared_at") or since, {short(str(r[0])) for r in rows} | set(filter(None, (args.also_read or "").split(",")))
                unread = [(x[0], x[1].split("#")[0] + (" (an answer on a card)" if rules.CARD_ANSWER.match(x[2]) else "")) for x in conn.execute(
                    "select f.request_id, f.key, r.text from from_chat f join requests r on r.id = f.request_id where r.at >= max(?, min(?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-2 days'))) "
                    "and r.at < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-10 minutes') and r.source != 'unseen' and not exists (select 1 from plan_events e where e.task_id = r.id and e.action in ('not-theirs', 'theirs'))",
                    (since, last)) if short(x[1].split("#")[0]) not in ids and not conn.execute("select 1 from gate_blocks where session = 'chat' and what = ?", (f"there:{x[0]}",)).fetchone()]
                if args.looked_up:
                    unread = [w[:2] for w in waiting if short(w[1]) not in ids]
                for rid in args.is_there:
                    r = rules.request(conn, rid)
                    if r["id"] in [u[0] for u in unread]:
                        rules.event(conn, r["id"], "theirs", None, None, args.by, "looked up in the chat, and it is there as the owner's")
                        unread = [u for u in unread if u[0] != r["id"]]
                for rid in args.not_there:
                    r = rules.request(conn, rid)
                    if rules.not_theirs(conn, r["id"]):
                        continue
                    if r["id"] not in [u[0] for u in unread]:
                        raise Refused(f"refused: {r['id']} stands in what you read, is not from the chat, or was looked up before")
                    done = [e[0] for e in conn.execute("select distinct task_id from plan_events where action in ('doubt', 'approve', 'drop') and task_id like 'T-%' and reason like ?", (f"%in {r['id']}",))]
                    rules.event(conn, r["id"], "not-theirs", None, None, args.by, f"{r['id']} is stored in the owner's name but does not stand in the chat: \"{plan_db.one_line(r['text'], 160)}\""
                                + (f". Closed on its words: {', '.join(done)}" if done else ""))
                    theirs.append({"id": r["id"], "at": r["at"], "text": plan_db.one_line(r["text"], 200), "closed_on_its_words": done})
                unread = [u for u in unread if u[0] not in [x["id"] for x in theirs]]
                if args.whole and not unread and not args.looked_up:  # looking numbers up finds nothing that was never recorded
                    rules.set_meta(conn, "compared_at", rules.now_iso())
        plan_db.render_markdown(conn, root)
        lost = unnumbered(conn)
        if args.looked_up:
            there = conn.execute("select count(*) from gate_blocks where session = 'chat' and what like 'there:%'").fetchone()[0]
            left = [w for w in waiting if w[0] in [u[0] for u in unread]]
            groups = [waiting[i:i + LOOK_UP] for i in range(0, len(waiting), LOOK_UP)]
            tried = [w for g in groups if any(short(w[1]) in ids for w in g) for w in g if w in left and not w[2]]
            return say({"ok": True, "owner_messages_read": seen, "were_recorded": seen - len(missing), "were_missing": missing, **({"not_the_owners": theirs} if theirs else {}),
                        "next": " ".join(filter(None, (
                            f"{len(waiting) - len(left) - len(theirs)} of {len(waiting)} stand in the chat as the owner's, {there} altogether so far.",
                            f"Did not come back although others of the same call did: {', '.join(f'{w[0]} = {w[1]}' for w in tried)}. Look each up once more by itself; one that still does not come back was not written by the owner there: "
                            "run this again with the same files and --not-there R-… for it." if tried else "",
                            "Tell the owner now, one line each: a message is stored in their name and is not in the chat. If they wrote it: `undo R-…`. If not, somebody has the key." if theirs else "",
                            look_up([w for w in left if w not in tried], conn) if len(left) > len(tried) else "" if tried else "Nothing is left to look up."))), **lost}) or int(bool(lost))
    return say({"ok": True, "owner_messages_read": seen, "were_recorded": seen - len(missing), "were_missing": missing,
                **({"next": "settle each of these like any other message"} if missing else {}),
                **({"not_the_owners": theirs, "next": "Tell the owner now, one line each: this message is stored in their name and is not in the chat. If they wrote it: `undo R-…`. If not, somebody has the key: "
                    "ask them whether to replace it, and take back what was closed on its words (`undo T-…`)"} if theirs else {}),
                **({"warning": f"{len(unread)} recorded message(s) do not stand in what was read. Look these up in the chat by their numbers, with the tool that reads messages by id: {', '.join(f'{u[0]} = {u[1]}' for u in unread[:24])}"
                    f"{' and more, which the next run names' if len(unread) > 24 else ''}. Save what comes back to a file and run the same command again with that file too. One that does not come back, although the others do, "
                    "was not written by the owner there: add --not-there R-… for it. An answer on a card stands in its thread as a record of the choice, written by an agent and without words, with the owner "
                    "as the one who chose: add --is-there R-… for it, and --not-there only when no such record is in the thread"}
                    if args.from_chat and unread and args.whole else {"warning": "add --whole when the chat and every thread active since the last time were read; until then this does not count as a comparison"}
                    if args.from_chat and seen and not args.whole else {}),
                **({} if seen else {"warning": "no message of the owner was found in what was given, so nothing was compared"}), **lost}) or int(bool(lost))


def cmd_settle(args, root: Path) -> int:
    with plan_db.open_db(root) as conn:
        need_rules(conn)
        asked = [rules.request(conn, x) for x in dict.fromkeys(x.upper() for x in args.id)]
        r = asked[0]
        if args.elsewhere is not None:
            if args.task or args.link or args.answered or args.nothing or args.did or args.again or args.cannot:
                raise Refused("refused: --elsewhere stands on its own: either you say here what became of the message, or it stays open")
            with conn:
                out = [rules.put_elsewhere(conn, x["id"], args.by, args.elsewhere) for x in asked]
            plan_db.render_markdown(conn, root)
            return say({"ok": True, **(out[0] if len(out) == 1 else {"messages": [x["id"] for x in out], "state": "elsewhere", "next": out[0]["next"]})})
        if args.cannot is not None:
            if len(asked) > 1:
                raise Refused("refused: --cannot is said of one message at a time")
            if args.task or args.link or args.answered or args.nothing or args.did or args.again:
                raise Refused("refused: --cannot stands on its own: either this conversation settles the message, or another one gets it")
            with conn:
                out = rules.pass_message_on(conn, r["id"], args.by, args.cannot)
            plan_db.render_markdown(conn, root)
            return say({"ok": True, **out})
        with conn:
            ids = []
            own = rules.meta(conn, "messages_only") == "on"
            if own and (args.task or args.did or args.again):
                raise Refused("refused: this project keeps its tasks in its own list. Write the task there as usual, then settle with --link <its id>")
            lines, near, written = [], [], []
            again = [x.upper() for x in args.again]
            for x in again:
                t = conn.execute("select status from tasks where id = ?", (x,)).fetchone()
                if not t:
                    raise Refused(f"refused: {x} does not exist")
                if t[0] not in ("done", "dropped") and not conn.execute("select 1 from approvals where task_id = ?", (x,)).fetchone():
                    raise Refused(f"refused: {x} is {t[0]}, so it need not be opened again: --link {x}")
            for x in [*args.link, *again]:
                if not own and (named := rules.by_key(conn, x)):
                    x = named
                if own and rules.KEY.fullmatch(x) and not re.fullmatch(r"[TR]-\d+", x) and not re.fullmatch(r"[A-Z]+-\d+", x) and "-" in x and x not in (os.environ.get("MASTER_PLAN_SEEN_TASKS") or ""):
                    lines.append(f"{x} (the name of its task in another tool)")
                    ids.append(x)
                    continue
                if own:
                    line = json.loads(os.environ.get("MASTER_PLAN_SEEN_TASKS") or "{}").get(x)
                    if not line:
                        raise Refused(f"refused: {x} is not in this project's own list (looked in {', '.join(OWN_LIST)} and the task database another tool keeps here)")
                    lines.append(line)
                elif not conn.execute("select 1 from tasks where id = ?", (x,)).fetchone():
                    raise Refused(f"refused: {x} does not exist" + ("" if re.fullmatch(r"T-\d+", x) else f". When this list has no task for it yet: --task \"title :: how we know it is done\" --key {x}"))
                ids.append(x)
            if args.key and len(args.task) != 1:
                raise Refused("refused: --key goes with one --task, the one that has that name in another tool")
            if args.like and len(args.task) != 1:
                raise Refused("refused: --like goes with one --task, the new one")
            for spec in args.task:
                title, _, done = spec.partition("::")
                heavy = None
                if rules.on(conn, "two_each"):
                    done, _, more = done.partition("::")
                    heavy = rules.read_weight(more)
                if done.strip() and not rules.says_something(done):
                    raise Refused(f"refused: the done line \"{done.strip()}\" is too short to check. Say in a few words what will be true or seen when \"{title.strip()}\" is done")
                if not done.strip():
                    raise Refused(f"refused: write the task as \"title :: how we know it is done\"; \"{title.strip()}\" has no done line")
                if args.key and (had := rules.by_key(conn, args.key)):  # another tool wrote it here already
                    ids.append(had)
                    continue
                if not args.because and not args.like and rules.on(conn, "settle_fits"):
                    near.append(rules.check_new(conn, r, f"{title} {done}", r["at"], ids, args.by))
                ids.append(fresh := create_task(conn, title, args.by, f"from {r['id']}", done_when=done.strip(), priority="P1" if heavy and heavy["urgent"] and args.priority in ("P2", "P3") else args.priority,
                                                key=args.key or "", like=args.like or "", deps=heavy["after"] if heavy else None))
                if heavy and (heavy["subject"] or heavy["size"] or heavy["risky"]):
                    rules.keep_weight(conn, fresh, heavy, args.by)
                written += [fresh] * (not args.key)
            did = [finish_task(conn, spec, args.by, r) for spec in args.did]
            ids += did
            outs = [rules.settle_request(conn, x["id"], args.by, ids, args.answered, args.nothing, args.covers, "; ".join(lines), args.because, tuple(again), args.no_work) for x in asked]
            out = outs[0]
            for x in did:
                rules.every_part(conn, x, args.parts, args.by)
            for x in again:
                was = conn.execute("select status from tasks where id = ?", (x,)).fetchone()[0]
                rules.void(conn, x, f"opened again on {r['id']}")
                conn.execute("update tasks set status = 'open', closed_at = null, updated_at = ? where id = ?", (plan_db.now_iso(), x))
                rules.event(conn, x, "status", was, "open", args.by, f"the owner wrote that it is not right ({r['id']}): \"{plan_db.one_line(r['text'], 300)}\"")
                conn.execute("delete from gate_blocks where what in (?, ?)", (f"said:finished:{x}", f"said:reopened:{x}"))
        rules.say_status(conn, "queued" if rules.full(conn, args.by) else "opened", written, args.by)
        rules.say_status(conn, "reopened", again, args.by)
        for x in did:
            rules.say_status(conn, "finished", [x], args.by, unasked=True)
        plan_db.render_markdown(conn, root)
    if near := "; ".join(x for x in near if x):
        out = {**out, "look": near + f". If one is: `same {ids[-1]} T-… --why \"…\"`"}
    look = rules.to_check(conn, asked, ids, written) if ids and not did else {}
    if len(asked) > 1:
        return say({"ok": True, **look, "settled": outs, **({"look": out["look"]} if near else {})})
    return say({"ok": True, **look, **out})


def cmd_same(args, root: Path) -> int:
    """Two tasks for one thing: the owner's words move to the one the work is done under, and the other one goes. Or: they are not the same."""
    with plan_db.open_db(root) as conn:
        need_rules(conn)
        t = conn.execute("select id, title from tasks where id = ?", (args.id.upper(),)).fetchone()
        if not t:
            raise Refused(f"refused: {args.id} does not exist")
        if args.kept.casefold() == "none":
            if not rules.says_something(args.why):
                raise Refused("refused: --why needs a real sentence: what is different")
            with conn:
                rules.event(conn, t["id"], "different", None, None, args.by, args.why)
            return say({"ok": True, "id": t["id"], "same_as": None})
        kept = rules.by_key(conn, args.kept) or args.kept.upper()
        code, res, _ = plan_db.change_status(conn, plan_db.Tasks(conn, root), t["id"], "dropped", args.by, None, args.why, proof={"duplicate_of": kept, "because": args.why})
        if code == 0:
            with conn:
                conn.execute("delete from request_tasks where task_id = ? and request_id in (select request_id from request_tasks where task_id = ?)", (t["id"], kept))
            plan_db.render_markdown(conn, root)
            now = conn.execute("select status from tasks where id = ?", (kept,)).fetchone()[0]
            return say({"ok": True, "id": t["id"], "same_as": kept, "status_of_that_one": now, "moved": "the owner's message is tied to it now"})
    print(res if isinstance(res, str) else json.dumps(res, ensure_ascii=False), file=sys.stderr)
    return code


def cmd_parts(args, root: Path) -> int:
    """Where each part of what the owner asked went. An agent says it before a tool closes the task, or together with closing it."""
    with plan_db.open_db(root) as conn:
        need_rules(conn)
        tid = args.id.upper()
        if not conn.execute("select 1 from tasks where id = ?", (tid,)).fetchone():
            raise Refused(f"refused: {tid} does not exist")
        if args.answers:
            with conn:
                rules.answer_parts(conn, tid, args.answers, args.by)
            plan_db.render_markdown(conn, root)
        left = rules.left_to_say(conn, tid)
        return say({"ok": True, "id": tid, "next": rules.how_to_answer(conn, tid, left, f"`parts {tid}`") if left else "Nothing is missing. " + ("A tool closes it on its next try; still open in two hours: close it with `done`" if any(x["id"] == tid and rules.a_tool(conn, x["who"]) for x in rules.parts_waited(conn)) else f"Close it now, if it is still open: `done {tid}`")})


def cmd_track(args, root: Path) -> int:
    with plan_db.open_db(root) as conn:
        need_rules(conn)
        return say({"ok": True, **rules.track(conn, args.days)})


# ---------- what is open ----------

def owners_day(conn) -> str:
    """The date where the owner is: this computer's, or on a server the one their computer reported (or `setup --timezone`)."""
    zone, offset = config().get("timezone"), rules.meta(conn, "utc_offset")
    if zone:
        with contextlib.suppress(Exception):  # Windows has no list of zones of its own
            from zoneinfo import ZoneInfo
            return datetime.now(ZoneInfo(zone)).date().isoformat()
    if offset:
        return datetime.now(timezone(timedelta(minutes=int(offset)))).date().isoformat()
    return date.today().isoformat()


def overview(conn, me: str = "", limit: int = 6) -> list[str]:
    """What a new conversation has to know, most urgent first. Short: the full list is in MASTER_PLAN.md."""
    out = []
    line = plan_db.one_line
    import shared
    if cut_off := shared.loose(conn):
        out.append(cut_off)
    clashes = shared.open_conflicts(conn)
    if clashes:
        out.append(f"Changes made without connection that were NOT applied, because someone else changed the same thing ({len(clashes)}). Decide each: "
                   "`conflict C-… --apply` or `--drop`, with --why:")
        out += [f"- {shared.conflict_line(c, 200)}" for c in clashes[:limit]]
    here = Path(conn.execute("pragma database_list").fetchone()[2]).parent.parent
    if not os.environ.get("MASTER_PLAN_ROOT") and not os.environ.get("MASTER_PLAN_ONLY_CHANNELS"):
        out += [f"Tell the owner in one line: {x}" for x in (shared.trouble(here), shared.apart(here), left_behind_line(here)) if x]
    for chan, x in (config().get("cut") or {}).items() if not os.environ.get("MASTER_PLAN_ONLY_CHANNELS") else ():
        if store(Path(x["root"])) == here:
            out.append(f"Tell the owner in one line: what is written in the claude.ai chat {chan} is NOT recorded here since {x['at'][:10]}. If they want it back: `setup --channel {chan} --root {x['root']}`")
    put_back = conn.execute("select agent, at, reason from plan_events where action = 'restore' and at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-3 days') order by id desc limit 1").fetchone()
    if put_back:
        out.append(f"Tell the owner in one line, if nobody did: on {put_back['at'][:16]} the list was put back to a copy ({line(put_back['reason'], 700)})")
    kept = list((backup.home() / "spool").glob("*.bad")) if not os.environ.get("MASTER_PLAN_ROOT") else []
    if kept:
        out.append(f"Could not be stored and are kept as files ({len(kept)}). Read each, `report` what it holds, then delete it: " + ", ".join(str(f) for f in kept[:limit]))
    reqs = rules.open_requests(conn)
    if reqs:
        out.append(f"Messages from the owner that nobody settled ({len(reqs)}), handle these first:")
        out += [f"- {r['id']} ({r['at'][:10]}): {line(r['text'], 200)}" for r in reqs[:limit]]
        out += [f"- and {len(reqs) - limit} more (`requests`)"] if len(reqs) > limit else []
    if far := rules.elsewhere(conn):
        out.append(f"Written to another chat, and nobody wrote here what became of them ({len(far)}). If you know: `settle R-… --link T-…`, or `--answered \"what was answered there\" --no-work --because \"where you read it\"`:")
        out += [f"- {r['id']} ({r['at'][:10]}): {line(r['text'], 120)}" for r in far[-limit:]]
        out += [f"- and {len(far) - limit} older ones"] if len(far) > limit else []
    waits = conn.execute("select a.task_id, t.title, a.what_to_try from approvals a join tasks t on t.id = a.task_id order by a.asked_at").fetchall()
    if waits:
        out.append(f"Waiting for the owner to try ({len(waits)}):")
        out += [f"- {w[0]} {line(w[1], 80)}: {line(w[2], 140)}" for w in waits[:limit]]
        out += [f"- and {len(waits) - limit} more"] if len(waits) > limit else []
    looks = rules.waits_for_word(conn)
    if looks:
        out.append(f"Designs shown to the owner, waiting for their word, not to be built yet ({len(looks)}):")
        out += [f"- {w['task_id']} {line(w['title'], 80)}: {line(w['what'], 120)} ({line(w['seen_at'], 160)}), shown {w['at'][:10]}" for w in looks[:limit]]
        out += [f"- and {len(looks) - limit} more"] if len(looks) > limit else []
    if stuck := rules.parts_waited(conn):
        out.append(f"Ready, but not closed, since it was not said where each part of what the owner asked went ({len(stuck)}). Look at it, then `parts T-…`:")
        out += [f"- {x['id']} {line(x['title'], 80)}" + ("" if x["left"] else ": it was said since, close it if the tool does not") for x in stuck[:limit]]
    merged = rules.waits_for_check(conn)
    if merged:
        out.append(f"Merged, and nobody has checked it since ({len(merged)}). Look at it where it runs, then close it, or note what is missing:")
        out += [f"- {m['id']} {line(m['title'], 80)}: {m['url']} ({m['at'][:10]})" for m in merged[-limit:]]
        out += [f"- and {len(merged) - limit} older ones"] if len(merged) > limit else []
    if since := rules.merges_not_read(conn):
        out.append(f"The program that notes merged changes has not run here since {since}, so what was merged later is missing above. Tell the owner in one line.")
    off = [k for k in RULE_OFF if not rules.on(conn, k)]
    if off:
        out.append("Tell the owner in one line: " + " and ".join({"capture": "their messages are NOT recorded in this project", "stop_gate": "agents are not stopped when something is left open"}[k] for k in off)
                   + f", since the rule {' and '.join(off)} is off. If they want it back: `undo {off[0]}`.")
    stands = rules.in_force(conn)
    news = [e for e in stands if e["action"] in ("doubt", "not-theirs") and rules.not_told(conn, e)]
    if news:
        out.append(f"Tell the owner, one line each: nobody told them yet that this was done on their words ({len(news)}):")
        out += [f"- {line(e['reason'], 300)}" for e in news[:limit]]
    unsure = [(e["at"][:10], e["reason"]) for e in stands if e not in news and not rules.only_answered(e)]
    if unsure:
        out.append(f"Closed, switched or put away on the owner's own words in the last days ({len(unsure)}). If the owner says one is wrong, `undo` takes it back:")
        out += [f"- {u[0]}: {line(u[1], 200)}" for u in unsure[:3]]
    today = owners_day(conn)
    due = conn.execute("select t.id, t.title, d.due from task_details d join tasks t on t.id = d.task_id where d.due is not null and d.due <= ? "
                       "and t.status in ('open', 'in_progress', 'blocked') and t.archived_at is null order by d.due", (today,)).fetchall()
    if due:
        out.append(f"Due today or late ({len(due)}):")
        out += [f"- {d[0]} {line(d[1], 100)} (due {d[2]})" for d in due[:limit]]
        out += [f"- and {len(due) - limit} more"] if len(due) > limit else []
    work = conn.execute("select id, title, updated_at from tasks where status = 'in_progress' and archived_at is null order by updated_at desc").fetchall()
    if work:
        out.append(f"In progress ({len(work)}):")
        for w in work[:limit]:
            l = plan_db.lease_of(conn, w["id"])
            who = "yours" if l and plan_db.same_agent(l.get("holder"), me) and l["state"] == "live" else \
                f"held by {l['holder']}" if l and l["state"] == "live" else "STALLED, nobody is on it: claim it to continue"
            note = plan_db.last_note(conn, w["id"])
            out.append(f"- {w['id']} {line(w['title'], 80)} ({who})" + (f". Last note: {line(note, 160)}" if note else ""))
        out += [f"- and {len(work) - limit} more"] if len(work) > limit else []
    stuck = conn.execute("select id, title from tasks where status = 'blocked' and archived_at is null and id not in (select task_id from approvals) and id not in (select task_id from shown where answer is null) order by updated_at desc").fetchall()
    if stuck:
        out.append(f"Blocked ({len(stuck)}), waiting for something:")
        why = "select reason from plan_events where task_id = ? and (action = 'note' or new_status = 'blocked') and coalesce(reason, '') != '' order by id desc limit 1"
        out += [f"- {b[0]} {line(b[1], 80)}" + (f": {line(note[0], 160)}" if (note := conn.execute(why, (b[0],)).fetchone()) else "") for b in stuck[:limit]]
        out += [f"- and {len(stuck) - limit} more in MASTER_PLAN.md"] if len(stuck) > limit else []
    if stand := rules.line(conn) if rules.on(conn, "two_each") else []:
        out.append(f"In line: the owner asked for it and nobody began, first in line first ({len(stand)}). An agent holds {rules.EACH} at a time; a free one takes the next with `next`:")
        out += [f"- {x['id']} {line(x['title'], 80)} ({rules.line_says(x)})" for x in stand[:limit]]
        out += [f"- and {len(stand) - limit} more"] if len(stand) > limit else []
    rows = conn.execute(f"select id, title, priority, {plan_db.by_priority(conn)} from tasks where status = 'open' and archived_at is null order by {plan_db.by_priority(conn)}, id_order(id)").fetchall()
    rows = [r for r in rows if r[0] not in {x["id"] for x in stand}]
    if rows:
        out.append(f"Open{' besides these' * bool(stand)} ({len(rows)}), most important first:")
        out += [f"- {r[0]}{' P0' if r[3] == 0 else ''} {line(r[1], 100)}" for r in rows[:limit]]
        out += [f"- and {len(rows) - limit} more in MASTER_PLAN.md"] if len(rows) > limit else []
    if tooled := [r for r in rows if r[3] >= 10]:
        out.append(f"Of these, a tool opened {len(tooled)} by itself, so they come after the others: " + ", ".join(f"{r[0]} ({r[2]}) {line(r[1], 60)}" for r in tooled[:3]) + (", ..." if len(tooled) > 3 else ""))
    old = rules.stalled_or_old(conn)
    if old:
        out.append("Not touched for over a week: " + ", ".join(f"{o['id']} {line(o['title'], 50)}" for o in old))
    since = rules.meta(conn, "compared_at") or rules.meta(conn, "rules_since") or ""
    if rules.meta(conn, "compare_asked_at") and conn.execute("select ? < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-2 days')", (since,)).fetchone()[0]:
        out.append(f"The owner's messages were not compared with the project's chat since {since[:10]}, so one that never reached this list would not show here (`compare`).")
    was = rules.meta(conn, "restored") or ""
    if conn.execute("select ? > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-1 day')", (was,)).fetchone()[0]:
        out.insert(0, f"{was[21:]} ({was[:16]} UTC). Tell the owner in one line, and look for anything from the last minutes before that is missing (`compare`).")
    silent = json.loads(rules.meta(conn, "codex_silent") or "[]")
    if silent:
        out.append(f"Codex worked in the cloud without writing down what the owner asked ({len(silent)}). Ask the owner once what it was, and `report` their answer:")
        out += [f"- {line(x, 160)}" for x in silent[:limit]]
    return out or ["Nothing is open."]


def cmd_today(args, root: Path) -> int:
    with plan_db.open_db(root) as conn:
        need_rules(conn)
        print("\n".join(overview(conn, args.by or "", limit=20)))
        if seen := rules.unanswered_links(conn):
            print(f"Links between a message and a task that were looked at, but no answer was saved ({len(seen)}). What was seen may stand only in that conversation; read each again:")
            print("\n".join(f"- {x}" for x in seen[:20]))
    return 0


# ---------- settings, copies, health ----------

RULE_OFF = {"capture": ("turn off message recording in {name}", "כבה את רישום ההודעות בפרויקט {name}"),
            "stop_gate": ("turn off the stop check in {name}", "כבה את בדיקת הסיום בפרויקט {name}")}


def cmd_rule(args, root: Path) -> int:
    import shared
    with plan_db.open_db(root) as conn:
        need_rules(conn)
        if args.name:
            if rules.on(conn, args.name) == (args.state == "on"):
                raise Refused(f"refused: the rule {args.name} is {args.state} already")
            with conn:
                r = rules.owner_words(conn, args.request, None, f"switching the rule {args.name} {args.state}")
                if args.state == "off" and args.name in RULE_OFF:  # these two guard the record itself, so no sentence is read into it
                    said = " ".join(r["text"].split())
                    rules.fixed_words(r, (shared.link(root) or {}).get("project") or root.name, RULE_OFF[args.name], f"switching {args.name} off", False)
                    if conn.execute("select 1 from plan_events where action = 'rule' and reason like ?", (f"% off ({r['id']})",)).fetchone():
                        raise Refused(f"refused: {r['id']} switched it off once already, and it was switched on again since. It needs a new message")
                else:
                    said = rules.exact_words(r, args.words, f"switch the rule {args.name} {args.state}", rules.says_leave_the_rule)
                rules.doubt(conn, "-", args.by, f"the rule \"{rules.RULES[args.name]}\" was switched {args.state} (`undo {args.name}` takes it back) on the owner's words \"{plan_db.one_line(said, 160)}\" in {r['id']}")
                rules.set_meta(conn, f"rule.{args.name}", args.state)
                rules.event(conn, "-", "rule", None, None, args.by, f"{args.name} {args.state} ({r['id']})")
        return say({"ok": True, "rules": {k: {"on": rules.on(conn, k), "what": v} for k, v in rules.RULES.items()}})


def cmd_backup(args, root: Path) -> int:
    with plan_db.open_db(root) as conn:
        need_rules(conn)
        backup.after_write(conn, root)
        live = conn.execute("select count(*) from tasks").fetchone()[0]
        f = backup.folder(root)
        n = backup.count(f / "latest.sqlite")
    return say({"ok": n == live, "tasks": live, "tasks_in_copy": n, "folder": str(f), "days": [d.stem for d in backup.days(root)]})


OFF = ("turn off master plan in {name}", "כבה את מאסטר פלן בפרויקט {name}")


def cmd_off(args, root: Path) -> int:
    """This project goes back to an ordinary MASTER_PLAN.md. The database and its copies are kept, and `start` picks up from there."""
    import shared
    project = next((Path(k) for k, v in (config().get("messages") or {}).items() if v == str(root)), root)
    if not is_on(project):
        raise Refused("refused: this project is not on master-plan")
    out, asked = {"ok": True, "root": str(project)}, None
    if (far := shared.link(root)):
        with contextlib.suppress(shared.Unreachable):  # the message may have reached the server while its answer was lost on the way here
            shared.reach(root, far)
    with plan_db.open_db(root) as conn:
        if not rules.by_hand(args.by):
            asked = rules.owner_words(conn, args.request, None, "turning master-plan off here")
            rules.fixed_words(asked, project.name, OFF, "turning master-plan off")
            if conn.execute("select 1 from plan_events where action = 'off' and reason like ?", (f"% ({asked['id']})",)).fetchone():
                raise Refused(f"refused: {asked['id']} turned it off once already, and it was turned on again since. It needs a new message")
    done = ["--answered", "master-plan was turned off on this computer, as asked"]
    whole = asked and asked["state"] == "new"
    if far:  # only this computer leaves; the list stays on the server for the others
        try:
            shared.reach(root, far)  # nothing is settled before it is sure that this can be finished
            if whole:
                with contextlib.redirect_stdout(io.StringIO()):
                    shared.command(["settle", asked["id"], *done], root, far, args.by)
            out["server"] = shared.leave(root)["note"]
        except shared.Unreachable as e:
            raise Refused(f"refused: {e}. The newest state is on the server, so this waits for the connection; master-plan is still on") from None
        whole = None
    with plan_db.open_db(root) as conn:
        if whole:
            with conn:
                rules.settle_request(conn, asked["id"], args.by, [], done[1], None, None, because="the owner asked for exactly this")
        rules.event(conn, "-", "off", None, None, args.by, args.why + (f" ({asked['id']})" if asked else ""))
        conn.commit()
        if project == root:
            plan = plan_db.render(conn, root)
            text = "\n".join(x for x in plan.read_text(encoding="utf-8").splitlines() if not x.startswith(("> Auto-generated", "> Written by master-plan"))) + "\n"
            plan.write_bytes(text.encode())
            (root / ".watchpost" / "last-render.md").write_bytes(text.encode())  # what is changed in it from now on is noticed if it is turned on again
            with conn:
                rules.set_meta(conn, "rules", "off")
                rules.set_meta(conn, "mode", "plan_file")
            out["plan"] = f"{plan} is an ordinary file again; edit it freely"
    with change_config() as c:
        c.setdefault("off", []).append(str(project)) if project == root else (c.get("messages") or {}).pop(str(project), None)
        mine = [k for k, v in (c.get("channels") or {}).items() if v == str(project)]
        c["channels"] = {k: v for k, v in (c.get("channels") or {}).items() if k not in mine}
        if mine:
            c.setdefault("channels_off", {})[str(project)] = mine
            out["channels"] = f"what is written in {', '.join(mine)} is not recorded now; `start` connects {'it' if len(mine) == 1 else 'them'} again"
    shutil.rmtree(backup.home() / "sessions", ignore_errors=True)
    where = git(project, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude") if project == root else None
    if where and Path(where).exists():
        f = Path(where)
        f.write_text("".join(x + "\n" for x in f.read_text(encoding="utf-8").splitlines() if x != "/MASTER_PLAN.md"), encoding="utf-8")
    if asked:
        print(f"Tell the owner in your answer: master-plan is off in {project.name} on this computer, as they wrote (\"{plan_db.one_line(asked['text'], 160)}\"); messages are not recorded here from now on.", file=sys.stderr)
    return say({**out, "kept": str(root / ".watchpost"), "copies": str(backup.folder(root)), "back": f"join --name {shared.left(root)['name']}" if shared.left(root) else "start"})


def codex_note(root: Path) -> str:
    """What Codex cannot write from inside its sandbox, when Codex is used on this computer; empty when nothing is missing."""
    f = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
    if not f.parent.exists():
        return ""
    need = codex_needs(root)
    try:
        text = backup.read_text(f) if f.exists() else ""
    except OSError:
        return ""
    if re.search(r"(?m)^\s*sandbox_mode\s*=\s*[\"']danger-full-access", text):
        return ""
    absent = [str(x) for x in need if str(x) not in text and str(x).replace("\\", "\\\\") not in text]
    return (f"Codex's sandbox may not write to {', '.join(absent)}, so an agent in Codex could not settle anything here. After the owner's yes, `setup --codex` adds "
            f"{'it' if len(absent) == 1 else 'them'} to {f}") if absent else ""


def codex_needs(root: Path) -> list:
    """Folders outside the one Codex is opened in: this computer's master-plan folder, when the list or the way to the server is there, and the main checkout for work in a linked worktree."""
    import shared
    out = [backup.home()] if store(root) != root or backup.home() in root.parents or shared.link(root) else []
    trees = [x[9:] for x in (git(root, "worktree", "list", "--porcelain") or "").splitlines() if x.startswith("worktree ")]
    return out + ([root / ".watchpost"] if len(trees) > 1 and store(root) == root else [])


def allow_codex(root: Path) -> dict:
    f = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
    if not f.parent.exists():
        raise Refused("refused: Codex is not set up on this computer")
    text = backup.read_text(f) if f.exists() else ""
    add = [json.dumps(str(x), ensure_ascii=False) for x in codex_needs(root) if json.dumps(str(x), ensure_ascii=False) not in text]
    if not add:
        return {"ok": True, "codex": "nothing to add"}
    by_hand = f"refused: {f} has a form this command does not change. Add {', '.join(add)} to writable_roots under [sandbox_workspace_write] by hand"
    head = re.search(r"(?m)^\[sandbox_workspace_write\][ \t]*(?:#.*)?$", text)
    if head:
        end = re.search(r"(?m)^\s*\[", text[head.end():])
        part = text[head.end():head.end() + end.start()] if end else text[head.end():]
        have = re.search(r"(?m)^\s*writable_roots\s*=\s*\[([^\[\]#]*)\]", part)
        if "writable_roots" in part and not have:
            raise Refused(by_hand)
        new = part[:have.start(1)] + ", ".join([have.group(1).strip().rstrip(",")] * bool(have.group(1).strip()) + add) + part[have.end(1):] if have \
            else f"\nwritable_roots = [{', '.join(add)}]" + part
        text = text[:head.end()] + new + text[head.end() + len(part):]
    elif "sandbox_workspace_write" in text:
        raise Refused(by_hand)
    else:
        text = text.rstrip("\n") + ("\n\n" if text.strip() else "") + f"[sandbox_workspace_write]\nwritable_roots = [{', '.join(add)}]\n"
    with contextlib.suppress(ImportError):
        import tomllib
        try:
            tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            raise Refused(by_hand) from None
    if f.exists():
        shutil.copyfile(f, f.with_name("config.toml.before-master-plan"))
    part_file = f.with_name("config.toml.master-plan.part")
    part_file.write_text(text, encoding="utf-8")
    backup.put(part_file, f)
    return {"ok": True, "codex": f"added to {f}: {', '.join(add)}. New Codex conversations can settle here"}


def cmd_restore(args, root: Path) -> int:
    if args.list:
        return say({"ok": True, "copies": backup.everywhere()})
    if not args.why or not args.by:
        raise Refused("refused: say who and why (--by, --why)")
    source = None
    if args.project:
        source = next((Path(x["copy"]) for x in backup.everywhere() if args.project in (x["folder"], x["copy"]) or str(Path(args.project).resolve()) == x["folder"]), None)
        if not source:
            raise Refused(f"refused: there is no copy of {args.project}. `restore --list` shows all of them")
    lock = root / ".watchpost" / "db.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+") as lf:
        plan_db.lock_file(lf)
        try:
            top = backup.highest(root)
            r = backup.restore(root, args.from_copy, source)
            (backup.folder(root) / "project.txt").unlink(missing_ok=True)  # from now on this folder, with its history of today, is the project
        except (OSError, ValueError, sqlite3.Error) as e:
            raise Refused(f"refused: {e}") from None
        finally:
            plan_db.unlock_file(lf)
    with plan_db.open_db(root) as conn:
        with conn:
            for k, n in top.items():  # an id that was given once is never given to something else
                rules.set_meta(conn, f"floor.{k}", str(n))
            back = newer(conn, r["moved_aside"])
            rules.event(conn, "-", "restore", None, None, args.by, f"{r['tasks']} tasks from {Path(r['from']).stem}: {args.why}"
                        + (f". Messages newer than the copy, brought back: {', '.join(back['messages_brought_back'])}" if back["messages_brought_back"] else "")
                        + (f". Tasks that are not in the copy and are gone from the list: {'; '.join(back['tasks_not_in_the_copy'])}" if back["tasks_not_in_the_copy"] else ""))
        plan_db.render_markdown(conn, root)
    if back["messages_brought_back"] or back["tasks_not_in_the_copy"]:
        print("Tell the owner in one line that the list was put back and what is not in it.", file=sys.stderr)
    return say({"ok": True, **r, **{k: v for k, v in back.items() if v}})


def newer(conn, aside: str | None) -> dict:
    """What the owner wrote after the copy was made comes back from the list that was moved aside. Its tasks are only named: which of them were
    right is what the restore was about."""
    out: dict = {"messages_brought_back": [], "tasks_not_in_the_copy": []}
    if not aside or not Path(aside).exists():
        return out
    with contextlib.suppress(sqlite3.Error), closing(sqlite3.connect(aside)) as c:
        c.row_factory = sqlite3.Row
        have = {x[0] for x in conn.execute("select id from tasks")}
        out["tasks_not_in_the_copy"] = [f"{x['id']} {plan_db.one_line(x['title'], 80)}" for x in c.execute("select id, title from tasks order by rowid") if x["id"] not in have]
        for x in c.execute("select * from requests where source in ('typed', 'reported', 'unseen') order by rowid").fetchall():
            if conn.execute("select 1 from requests where text_hash = ?", (x["text_hash"],)).fetchone():
                continue
            tied = [y[0] for y in c.execute("select task_id from request_tasks where request_id = ?", (x["id"],))]
            state = "new" if x["state"] == "linked" and not (tied and set(tied) <= have) else x["state"]
            rid = x["id"] if not conn.execute("select 1 from requests where id = ?", (x["id"],)).fetchone() else rules.next_request_id(conn)
            conn.execute("insert into requests (id, session, source, text, text_hash, at, state, note, closed_at) values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (rid, x["session"], x["source"], x["text"], x["text_hash"], x["at"], state, x["note"], None if state == "new" else x["closed_at"]))
            conn.executemany("insert or ignore into request_tasks (request_id, task_id) values (?, ?)", [(rid, y) for y in tied if y in have])
            conn.executemany("insert or ignore into from_chat (request_id, key) values (?, ?)", [(rid, y[0]) for y in c.execute("select key from from_chat where request_id = ?", (x["id"],))])
            out["messages_brought_back"].append(rid)
    return out


CUT = ("disconnect the claude.ai chat from {name}", "נתק את השיחות בענן מפרויקט {name}")


def cmd_setup(args, root: Path) -> int:
    if args.codex:
        return say(allow_codex(root))
    if args.moved_here:
        old = left_behind(root)
        if len(old) != 1:
            raise Refused("refused: " + (f"more than one folder is gone: {', '.join(old)}. Ask the owner which one this was, and connect it with `setup --channel … --root …`" if old else "no connection of this project points to a folder that is gone"))
        find_moved(root, old[0])
        with plan_db.open_db(root) as conn:
            import hook
            n = hook.drain(conn, root)
            plan_db.render_markdown(conn, root)
        return say({"ok": True, "from": old[0], "messages_that_waited": n})
    was_to = (config().get("channels") or {}).get(args.channel) if args.channel else None
    if was_to and not rules.by_hand(args.by):  # what is written there is not recorded any more, so it takes the same as `off`
        old = Path(was_to)
        if (args.forget or Path(args.root or root).resolve() != old) and not surely_off(old):
            with plan_db.open_db(store(old)) as conn:
                asked = rules.owner_words(conn, args.request, None, "disconnecting this chat")
                rules.fixed_words(asked, old.name, CUT, "disconnecting this chat")
                if conn.execute("select 1 from plan_events where action = 'cut' and reason like ?", (f"% ({asked['id']})",)).fetchone():
                    raise Refused(f"refused: {asked['id']} disconnected it once already, and it was connected again since. It needs a new message")
                rules.event(conn, "-", "cut", None, None, args.by or "", f"the chat {args.channel} was disconnected ({asked['id']})")
                conn.commit()
            print(f"Tell the owner in your answer: what is written in that chat is not recorded in {old.name} from now on, as they wrote.", file=sys.stderr)
    with change_config() as c:
        if not Path(c.get("command") or "").is_file():  # where a board on this computer finds this command
            c["command"] = str(HERE / "mp.py")
        if args.channel:
            was = (c.get("channels") or {}).get(args.channel)
            if was != was_to:  # what was asked above was about another connection, or about none
                raise Refused("refused: this chat's connection changed at this very moment. Nothing was changed; look at `setup` and try again")
            if args.forget and was:
                c.setdefault("cut", {})[args.channel] = {"root": was, "at": plan_db.now_iso()}
            elif not args.forget:
                (c.get("cut") or {}).pop(args.channel, None)
            if not args.forget and not is_on(Path(args.root or root)):
                raise Refused("refused: turn the project on first (`start`), then connect the channel to it")
            c.setdefault("channels", {}).pop(args.channel, None)
            if not args.forget:
                c["channels"][args.channel] = str(Path(args.root or root).resolve())
            shutil.rmtree(backup.home() / "sessions", ignore_errors=True)
        if args.auto:
            c["auto_start"] = args.auto == "on"
        if args.own_commands:
            c["own_commands"] = args.own_commands == "on"
        if args.timezone:
            c["timezone"] = args.timezone
        if args.messages:
            here = Path(args.root or root).resolve()
            import shared
            if store(here) != here and shared.link(store(here)):
                raise Refused("refused: these messages are on the server; `unshare` first")
            if not (c.get("messages") or {}).pop(str(here), None):
                raise Refused("refused: this project does not record messages only")
    return say({"ok": True, "auto_start": bool(c.get("auto_start")), "own_commands": bool(c.get("own_commands")), "timezone": c.get("timezone") or "", "channels": c.get("channels", {}),
                "what": "auto_start: every git project without a plan gets one in its first conversation. own_commands: master-plan's own everyday commands run without a question each time"})


MESSAGE_RULES = ("capture", "settle_fits", "second_look", "stop_gate", "session_start", "backup")


def codex_silent_since(ran: dict | None) -> str:
    """When Codex was last used here after its hooks last ran, by an hour or more; only for a computer where they ran at least once."""
    if not ran:
        return ""
    base = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    at = datetime.strptime(ran["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    newest = max((f.stat().st_mtime for f in base.glob("*/*/*/*.jsonl")), default=0)
    return datetime.fromtimestamp(newest).strftime("%Y-%m-%d %H:%M") if newest > at + 3600 else ""


def cmd_doctor(args, root: Path) -> int:
    problems, facts = [], {}
    broken = backup.unusable(root / ".watchpost" / "db.sqlite") if is_on(root) and not backup.has_own(root) else ""
    if broken:
        problems.append(f"the task database is {broken}, and there is no copy of it in its place. `restore --list` shows what copies there are")
    elif not is_on(root):
        problems.append("this project is not on master-plan (`start` turns it on)")
    else:
        with plan_db.open_db(root) as conn:
            ok = conn.execute("pragma integrity_check").fetchone()[0]
            facts["tasks"] = conn.execute("select count(*) from tasks").fetchone()[0]
            last = conn.execute("select max(at) from requests where source = 'typed'").fetchone()[0]
            facts["last_message_recorded"] = last
            only = rules.meta(conn, "messages_only") == "on"
            facts["messages_only"] = only
            facts["rules_off"] = [k for k in rules.RULES if not rules.on(conn, k) and k not in rules.OPT_IN and not (only and k not in MESSAGE_RULES)]
            fresh = conn.execute("select ? > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-30 minutes')", (rules.meta(conn, "rules_since") or "",)).fetchone()[0]
            facts["open_messages"] = len(rules.open_requests(conn))
        if ok != "ok":
            problems.append(f"the task database is damaged: {ok}. Use `restore`")
        if facts["rules_off"]:
            problems.append("rules switched off: " + ", ".join(facts["rules_off"]))
        try:
            n = backup.count(backup.folder(root) / "latest.sqlite")
            facts["tasks_in_backup"] = n
            if n != facts["tasks"]:
                problems.append(f"the backup has {n} tasks and the project {facts['tasks']}")
        except (OSError, sqlite3.Error) as e:
            problems.append(f"no usable backup: {e}")
        if not last and fresh:
            facts["next"] = "it was turned on just now, so no message is here yet: send one message in this project, then run doctor again"
        elif not last:
            problems.append("no message was ever recorded here: the hooks do not run in this project")
    for t in ("claude", "codex"):
        try:
            facts[f"{t}_hooks_last_ran"] = json.loads((backup.home() / "seen" / f"{t}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            facts[f"{t}_hooks_last_ran"] = None
    if not any(facts[f"{t}_hooks_last_ran"] for t in ("claude", "codex")):
        problems.append("the hooks never ran on this computer. Claude Code: enable the plugin. Codex: also trust it once with /hooks")
    if (note := left_behind_line(root)):
        problems.append(note)
    import shared
    if (note := shared.trouble(store(root)) or shared.apart(store(root))):
        problems.append(note)
    late = codex_silent_since(facts["codex_hooks_last_ran"])
    if late:
        problems.append(f"Codex was used {late} and its Master Plan hooks did not run since. Open Codex, type /hooks and trust them; an update of the plugin asks for it again")
    if (note := codex_note(root)):
        problems.append(note)
    print(json.dumps({"ok": not problems, "problems": problems, **facts}, ensure_ascii=False, indent=2))
    return 1 if problems else 0


# ---------- tokens: an agent does not have to carry its lease token by hand ----------

def token_file(root: Path, by: str) -> Path:
    return root / ".watchpost" / "tokens" / (re.sub(r"[^A-Za-z0-9._-]+", "_", by) + ".json")


def save_token(root: Path, by: str, tid: str, token: str) -> None:
    f = token_file(root, by)
    f.parent.mkdir(exist_ok=True)
    try:
        have = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        have = {}
    have[tid] = token
    f.write_text(json.dumps(have), encoding="utf-8")


def saved_token(root: Path, by: str, tid: str) -> str | None:
    try:
        return json.loads(token_file(root, by).read_text(encoding="utf-8")).get(tid)
    except (OSError, ValueError, AttributeError):
        return None


def add_commands(sub) -> None:
    def by(p, required: bool = True):
        p.add_argument("--by", required=required, default=None, help="<tool>:<session-id>; filled in for you in Claude Code")

    p = sub.add_parser("start", help="Turn master-plan on for this project, bringing in the MASTER_PLAN.md that is there")
    p.add_argument("--from", dest="from_file")
    p.add_argument("--only", nargs="+", choices=tuple(rules.RULES), help="start with only these rules; the rest stay off")
    p.add_argument("--messages-only", action="store_true", help="only record and settle the owner's messages; the project keeps its tasks where they are and is not written")
    p.add_argument("--how-to-work", help="the line agents get about claiming and closing, when another tool does that here")
    p.add_argument("--untrack", action="store_true", help="git stops following MASTER_PLAN.md, which stays here (only with the owner's yes)")
    p.add_argument("--adopt", action="store_true", help="the project already has a plan-db database (only with the owner's yes)")
    by(p, False)
    p.set_defaults(fn=cmd_start)

    import install
    p = sub.add_parser("install", help="One step for a project that has no list yet: start it, and connect the conversations opened in its folder on this computer")
    p.add_argument("--check", action="store_true", help="only say whether it can be installed here; changes nothing")
    by(p, False)
    p.set_defaults(fn=install.cmd_install)

    p = sub.add_parser("check-file", help="What an import of a plan file would do; changes nothing")
    p.add_argument("file")
    p.set_defaults(fn=lambda a, r: say({"ok": True, **import_plan(None, Path(a.file), "", dry=True)}))

    def fields(p, new: bool):
        p.add_argument("--done-when", default="" if new else None, help="one line: how we know it is done")
        p.add_argument("--details", default="" if new else None)
        p.add_argument("--priority", default="P2" if new else None, choices=("P0", "P1", "P2", "P3"))
        p.add_argument("--lane", default="general" if new else None)
        p.add_argument("--parent", help="the task this is a part of; a task stays open while a part is open")
        p.add_argument("--due", help="YYYY-MM-DD; shown at the start of a conversation from that day on")
        p.add_argument("--after", action="append", default=[], help="a task that must be done first (repeat)")

    p = sub.add_parser("task", help="Add a task with its done line")
    p.add_argument("title")
    fields(p, True)
    p.add_argument("--request", help="the owner's message it came from, R-012")
    p.add_argument("--key", help="the name another tool has for the same task")
    p.add_argument("--like", metavar="T-ID", help="an earlier task that is only alike: the new one is tied to it")
    p.add_argument("--because", help="when a task was shown that may be the same: what is different")
    by(p)
    p.add_argument("--why", default="added")
    p.set_defaults(fn=cmd_task)

    p = sub.add_parser("edit", help="Change a task; changing what is asked cancels an old proof")
    p.add_argument("id")
    p.add_argument("--title")
    fields(p, False)
    p.add_argument("--weigh", metavar=f"\"{rules.HOW_TO_WEIGH}\"", help="what it is about, and how big, urgent or risky it is: that is its place in the line")
    p.add_argument("--not-after", action="append", default=[], help="no longer has to wait for this task")
    by(p)
    p.add_argument("--why", required=True)
    p.set_defaults(fn=cmd_edit)

    p = sub.add_parser("requests", help="The owner's messages that are not settled yet")
    p.add_argument("--all", action="store_true")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(fn=cmd_requests)

    p = sub.add_parser("report", help="Record a message of the owner found in the project chat; one that is already here is not added twice")
    p.add_argument("--message", required=True, help="its id, cmsg_...")
    p.add_argument("--text", required=True, help="word for word")
    by(p)
    p.set_defaults(fn=cmd_report)

    p = sub.add_parser("link", help="A second look at a link another conversation made: does the task do what the message asks?")
    p.add_argument("id")
    p.add_argument("task")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--right", action="store_true")
    g.add_argument("--wrong", action="store_true")
    g.add_argument("--cannot", action="store_true", help="you were asked and may not or cannot answer in this conversation: another one is asked, nothing changes")
    p.add_argument("--why", required=True)
    by(p)
    p.set_defaults(fn=cmd_link)

    p = sub.add_parser("sweep", help="For a timer: send out what every conversation left open, through the `notify` command in the config")
    p.add_argument("--hours", type=int, default=6)
    p.set_defaults(fn=cmd_sweep)

    p = sub.add_parser("stopped", help="Work the owner asked for that began and stands: its conversation is silent and nobody wrote that it waits")
    p.add_argument("--all", action="store_true", help="every list kept on this machine; for a timer")
    p.add_argument("--minutes", type=int, default=rules.STOPPED)
    p.add_argument("--count", type=int, metavar="DAYS", help="how often work stopped in these days, and what became of it")
    p.set_defaults(fn=cmd_stopped)
    p = sub.add_parser("failures", help="What worked and fails now, and what is watched; the reports of a project are read every time `stopped --all` runs")
    p.add_argument("--from", dest="place", metavar="FOLDER", help="read the reports of this project here")
    p.add_argument("--own", action="store_true", help="this list also gets Master Plan's own failures")
    p.add_argument("--door", metavar="URL", help="with --own: the door has to answer here")
    p.add_argument("--stop", action="store_true", help="read no reports for this list any more")
    p.set_defaults(fn=failures.cmd_failures)

    p = sub.add_parser("codex-cloud", help="Put in this project what makes Codex cloud tasks, which run no hooks, record what was asked")
    p.set_defaults(fn=cmd_codex_cloud)

    p = sub.add_parser("compare", help="Compare what the owner wrote in the project's chat with what is recorded here, and add what is missing")
    p.add_argument("file", nargs="*", help="what the chat tools returned, saved as it is; without a file, the conversations on this computer are read")
    p.add_argument("--messages", help=argparse.SUPPRESS)
    p.add_argument("--silent", help=argparse.SUPPRESS)
    p.add_argument("--also-read", help=argparse.SUPPRESS)
    p.add_argument("--whole", action="store_true", help="the project's chat and every thread active since the last time were read, whole")
    p.add_argument("--from-chat", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--list", metavar="yes", help="which recorded messages nobody has seen in the chat yet, by number, to look up")  # with a value, so that a plugin from before passes it on
    p.add_argument("--looked-up", metavar="yes", help="the files hold what the tool that reads messages by id returned for those numbers")
    p.add_argument("--is-there", action="append", default=[], metavar="R-ID", help="this one was looked up in the chat and is there as the owner's, such as a choice on a card")
    p.add_argument("--not-there", action="append", default=[], metavar="R-ID", help="this recorded message was looked up in the chat by its number and is not there")
    by(p, required=False)
    p.set_defaults(fn=cmd_compare)

    import door
    import shared
    door.add_command(sub)
    shared.add_commands(sub)

    p = sub.add_parser("settle", help="Say what became of a message, or of several with the same answer: tasks, an answer, or nothing to do and why")
    p.add_argument("id", nargs="+")
    p.add_argument("--task", action="append", default=[], metavar="\"TITLE :: DONE LINE\"", help="a new task (repeat for each thing asked)")
    p.add_argument("--link", action="append", default=[], help="a task that already covers it, by its number or by the key another tool gave it (repeat)")
    p.add_argument("--no-work", action="store_true", help="with --answered: nothing is left to do from this message, by you or anybody, now or later")
    p.add_argument("--did", action="append", default=[], metavar="\"TITLE :: WHAT WAS DONE :: HOW IT WAS CHECKED\"", help="something small that is done already: a task that is written and finished in one step")
    p.add_argument("--parts", help="with --did: " + plan_db.PARTS_HELP)
    p.add_argument("--again", action="append", default=[], metavar="T-ID", help="the same problem is back after that task was done: it is opened again")
    p.add_argument("--like", metavar="T-ID", help="with --task: an earlier task that is only alike, and the new one is tied to it")
    p.add_argument("--key", help="with --task: the name another tool has for the same task")
    p.add_argument("--answered", help="what you answered")
    p.add_argument("--nothing", help="why there is nothing to do")
    p.add_argument("--elsewhere", metavar="WHERE", help="the owner wrote it to another chat, and what became of it is not known here: it stays open, and you are free of it")
    p.add_argument("--cannot", metavar="WHY", help="another conversation left it and it cannot be settled in this one either: the next one gets it")
    p.add_argument("--covers", help="how several listed things were grouped")
    p.add_argument("--because", help="when it was refused and is right: how the task does what the message asks, or why nothing is left to do")
    p.add_argument("--priority", default="P2", choices=("P0", "P1", "P2", "P3"))
    by(p)
    p.set_defaults(fn=cmd_settle)

    p = sub.add_parser("same", help="Two tasks are one thing: the owner's message moves to the second, and the first goes; or `none`, they are different")
    p.add_argument("id", help="the task nobody works on")
    p.add_argument("kept", help="the task that carries the work (T-012 or its key), or none")
    p.add_argument("--why", required=True)
    by(p)
    p.set_defaults(fn=cmd_same)

    p = sub.add_parser("parts", help="Say where each part of what the owner asked went, before the task closes; without an answer it shows what is missing")
    p.add_argument("id")
    p.add_argument("answers", nargs="?", metavar='"R-012.1 done: what shows it; R-012.2 T-034; R-012.3 said"')
    by(p)
    p.set_defaults(fn=cmd_parts)

    p = sub.add_parser("track", help="The owner's measure: is everything they asked for a task, and did each go all the way to being told")
    p.add_argument("--days", type=int, default=7)
    p.set_defaults(fn=cmd_track)

    p = sub.add_parser("ask", help="You showed the owner a design to choose or approve: the task waits for their word, and is not built meanwhile")
    p.add_argument("id")
    p.add_argument("--what", help="what they were shown, such as \"three designs of the menu\"")
    p.add_argument("--at", help="where they see it: the link, the number of the message with the card, or the file")
    p.add_argument("--withdraw", action="store_true", help="it does not wait for the owner after all (with --why)")
    p.add_argument("--why")
    p.add_argument("--token")
    by(p)
    p.set_defaults(fn=cmd_ask)

    p = sub.add_parser("approve", help="The owner tried it and said yes, in a message of theirs")
    p.add_argument("id")
    p.add_argument("--request", required=True, help="the message where the owner says so")
    p.add_argument("--words", metavar="\"…\"", help="the owner's own sentence that says so, copied whole from that message")
    by(p)
    p.set_defaults(fn=cmd_approve)

    p = sub.add_parser("undo", help="The owner's words were read wrong: a task closed or dropped on them, or a rule switched, is as it was")
    p.add_argument("id", help="T-012, or the name of a rule")
    p.add_argument("--why", default="the owner's words were read wrong")
    by(p)
    p.set_defaults(fn=cmd_undo)

    p = sub.add_parser("today", help="What is open, most urgent first")
    by(p, False)
    p.set_defaults(fn=cmd_today)

    p = sub.add_parser("rule", help="Show the rules, or switch one with the owner's own message")
    p.add_argument("name", nargs="?", choices=tuple(rules.RULES))
    p.add_argument("state", nargs="?", choices=("on", "off"), default="on")
    p.add_argument("--request")
    p.add_argument("--words", metavar="\"…\"", help="the owner's own sentence that says so, copied whole from that message")
    by(p, False)
    p.set_defaults(fn=cmd_rule)

    p = sub.add_parser("backup", help="Copy now and check the copy")
    p.set_defaults(fn=cmd_backup)

    p = sub.add_parser("restore", help="Put a copy back; what is there now is moved aside")
    p.add_argument("--from", dest="from_copy", default="latest", help="latest, or a day like 2027-01-31")
    p.add_argument("--list", action="store_true", help="every project that has a copy on this computer")
    p.add_argument("--project", metavar="FOLDER", help="take the copy of this folder, for a project that was moved or renamed")
    by(p, False)
    p.add_argument("--why")
    p.set_defaults(fn=cmd_restore)

    p = sub.add_parser("off", help="Turn master-plan off for this project: MASTER_PLAN.md is an ordinary file again, the list and its copies are kept")
    p.add_argument("--request", help="the owner's message that says exactly: " + OFF[0].format(name="<project>"))
    by(p)
    p.add_argument("--why", required=True)
    p.set_defaults(fn=cmd_off)

    p = sub.add_parser("setup", help="Computer-wide setting: start by itself in every git project")
    p.add_argument("--auto", choices=("on", "off"))
    p.add_argument("--codex", action="store_true", help="let Codex's sandbox write where master-plan keeps this project's list (after the owner's yes)")
    p.add_argument("--own-commands", choices=("on", "off"), help="Claude Code does not ask the owner before master-plan's own everyday commands (after the owner's yes)")
    p.add_argument("--timezone", metavar="Asia/Jerusalem", help="where the owner is, on a server whose clock is elsewhere: decides what is due today")
    p.add_argument("--channel", help="a claude.ai project (chan_...) whose sessions work on one project from another folder")
    p.add_argument("--root", help="that project's folder")
    p.add_argument("--forget", action="store_true", help="disconnect the channel (needs --request: the owner's own message that says so)")
    p.add_argument("--request")
    p.add_argument("--by", default="")
    p.add_argument("--moved-here", action="store_true", help="this folder is the project whose old folder is gone: its connections, copies and waiting messages come here (after the owner's yes)")
    p.add_argument("--messages", choices=("off",), help="stop recording messages for a project that was started with --messages-only; what was recorded is kept")
    p.set_defaults(fn=cmd_setup)

    p = sub.add_parser("doctor", help="Is it really working here: hooks, database, backup")
    p.set_defaults(fn=cmd_doctor)
