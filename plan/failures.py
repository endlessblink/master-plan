"""Something that worked stopped working, and nobody noticed. Each project leaves one small file for each thing that has to arrive; this reads them,
opens one task for each failure and writes in it when it was fixed. No agent is started and nobody is called: the next one that is awake hears of it.

  master-plan failures                      what fails now, and what is watched
  master-plan failures --from <folder>      on the machine where this list lives: read this folder every time `stopped --all` runs
  master-plan failures --own [--door <url>] this list also gets Master Plan's own failures
"""
from __future__ import annotations

import json
import os
import re
import stat
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import backup
import quiet
import rules

BY = "master-plan-failures"
NAME = re.compile(r"[a-z][a-z0-9-]{1,39}")
OWN = ("reports", "many")       # names this file gives by itself
MOST, BIG = 50, 4096            # files in a folder, bytes in a file
WAIT = 20                       # minutes something fails before it is a task, when the report does not say
LONGEST = 8 * 86400             # no check may ask for more silence than this, or its own silence would never show
BLIPS = 4                       # so many short failures in a day are one that counts
A_DAY = 3                       # new tasks in one list in a day; the rest stand together in one
AGAIN = 30 * 86400              # the same failure within this time is the same task
SLOW = 8                        # seconds in which a list or the door has to answer


def seconds(at) -> float | None:
    try:
        d = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def report(name: str, r: dict, now: float) -> dict:
    """One report, or ValueError. What is not known here is left out, so a project cannot put more into the list than a name and times."""
    at, due = seconds(r.get("at")), seconds(r.get("due"))
    if r.get("check", name) != name or type(r.get("ok")) is not bool or at is None or due is None:
        raise ValueError("a report has check, ok (true or false), at and due")
    wait = r.get("wait", WAIT)
    if type(wait) not in (int, float) or not 0 <= wait <= 1440:
        raise ValueError("wait is a number of minutes, a day at most")
    title = " ".join(quiet.without(str(r.get("title") or name)).split())[:80]
    part = r.get("part_of")
    return {"title": title, "ok": r["ok"], "at": min(at, now), "due": min(due, min(at, now) + LONGEST), "wait": wait * 60,
            "part_of": part if isinstance(part, str) and NAME.fullmatch(part) else "", "ended": r.get("ended") is True}


def read(folder: Path, now: float) -> tuple[dict, dict]:
    """(the reports by name, what could not be read and why). A folder that cannot be read raises OSError. A link is never followed."""
    found, bad = {}, {}
    names = sorted(x.name for x in os.scandir(folder) if x.name.endswith(".json"))
    for file in names:
        name = file[:-5]
        if not NAME.fullmatch(name) or name in OWN:
            bad[file[:60]] = "not a name a check can have"
            continue
        if len(found) + len(bad) >= MOST:
            bad["(more)"] = f"only {MOST} files are read"
            break
        try:
            p = folder / file
            if p.is_symlink():
                raise ValueError("a link")
            fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(fd, "rb") as f:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError("not a file")
                raw = f.read(BIG + 1)
            if len(raw) > BIG:
                raise ValueError("too big")
            r = json.loads(raw.decode("utf-8"))
            if not isinstance(r, dict):
                raise ValueError("not a report")
            found[name] = report(name, r, now)
        except (OSError, ValueError, RecursionError) as e:
            bad[name] = f"{type(e).__name__}: {e}"[:120]
    return found, bad


def depends(known: dict, name: str) -> bool:
    """Something it is a part of fails too, so that is where the cause is. Two that name each other hide nothing."""
    seen, p, fails = {name}, known[name].get("part_of"), False
    while p in known:
        if p in seen:
            return False
        seen.add(p)
        fails = fails or bool(known[p].get("since"))
        p = known[p].get("part_of")
    return fails


def judge(known: dict, found: dict | None, bad: dict, now: float, titles: tuple) -> dict:
    """What is known of each check, brought up to now. `found` is None when the folder could not be read: then nothing is known of any, and only that is said."""
    for name, r in (found or {}).items():
        if r["ended"]:
            known.pop(name, None)
        else:
            known.setdefault(name, {}).update(r, gone=None)
    for name in bad:
        if NAME.fullmatch(name):  # a file that is there and says nothing
            known.setdefault(name, {"title": name, "wait": WAIT * 60, "due": now, "at": now, "ok": True})
    silent = []
    for name, c in known.items():
        if name == "reports" or found is None:
            continue
        ended = name in found and found[name]["ended"]
        if name not in found and not ended:
            c["gone"] = c.get("gone") or now
        late = c["gone"] if c.get("gone") else c["due"] if now > c["due"] else None
        c["silent"] = late is not None
        silent += [name] * c["silent"]
        turn(c, late if late is not None else None if c["ok"] else c["at"], now)
    if found is None or len(silent) > 1 or "reports" in known:
        c = known.setdefault("reports", {"title": titles[0], "wait": WAIT * 60, "ok": True, "at": now, "due": now + LONGEST})
        c.update(title=titles[0], at=now, silent=False)
        turn(c, now if found is None or len(silent) > 1 else None, now)
    for name, c in known.items():
        if name != "reports" and (found is None or c["silent"] and known.get("reports", {}).get("since") or depends(known, name)):
            c["held"] = now
    return known


def turn(c: dict, begin: float | None, now: float) -> None:
    c["blips"] = [b for b in c.get("blips") or [] if b > now - 86400]
    if begin is not None:
        c["since"] = c.get("since") or max(begin, c.get("up") or 0)
    elif c.get("since"):
        if now - c["since"] < c["wait"] and c.get("held") != c.get("looked"):
            c["blips"].append(now)
        c["since"], c["up"] = None, now
    c["looked"] = now


# ---------- the task ----------

LAST = ("select e.task_id, substr(e.reason, 1, instr(e.reason, ':') - 1) name, e.action, e.id from plan_events e where e.id in "
        f"(select max(x.id) from plan_events x where x.agent = '{BY}' and x.action in ('failed', 'worked') group by substr(x.reason, 1, instr(x.reason, ':') - 1))")
OPENED = f"exists (select 1 from plan_events f where f.task_id = t.id and f.action = 'failed' and f.agent = '{BY}')"  # in SQL, for a task t


def failing(conn) -> dict:
    """{task: [names of the checks that fail now, the number of the last one that did]} for the tasks that are not closed."""
    out = {}
    for r in conn.execute(f"select l.* from ({LAST}) l join tasks t on t.id = l.task_id where l.action = 'failed' and t.status in ('open', 'in_progress', 'blocked') and t.archived_at is null").fetchall():
        x = out.setdefault(r["task_id"], [[], 0])
        x[0].append(r["name"])
        x[1] = max(x[1], r["id"])
    return out


def words(conn) -> dict:
    if rules.hebrew(conn):
        return {"reports": "הדיווחים של הפרויקט הפסיקו להגיע", "many": "כמה כשלים נוספים באותו יום", "fail": "כשל: ",
                "done": "הסיבה ידועה ומוכחת, מקרים דומים נבדקו, זה תוקן, והכשל שוחזר בכוונה ונתפס",
                "details": "תוכנה מצאה את זה, אף אחד לא היה צריך לבקש. {what} (הבדיקה: {name}).\n1. למצוא את הסיבה ולהראות מה מוכיח אותה, לא רק להפעיל מחדש.\n"
                           "2. לבדוק איפה עוד זה יכול לקרות, בפרויקט הזה ובאחרים, ולכתוב מה נבדק. לכל מקום כזה משימה משלו, אם אין.\n"
                           "3. לתקן. מה שעולה כסף, מוחק, או משנה הרשאות צריך קודם את האישור של בעל הרשימה.\n4. לשחזר את הכשל בכוונה, במקום בטוח, ולראות שהוא נתפס.",
                "silent": "הדיווח עליו לא הגיע מאז {t} UTC", "bad": "נכשל מאז {t} UTC", "blips": "נכשל לזמן קצר {n} פעמים ביממה"}
    return {"reports": "The reports of this project stopped coming", "many": "More failures on the same day", "fail": "Failure: ",
            "done": "The cause is known and proven, similar cases were looked for, it is fixed, and the failure was made on purpose and caught",
            "details": "A program found this; nobody had to ask. {what} (the check: {name}).\n1. Find the cause and show what proves it, not only a restart.\n"
                       "2. Look where else it can happen, in this project and in others, and write what was looked at. Each such place gets its own task, if it has none.\n"
                       "3. Fix it. What costs money, deletes, or changes permissions needs the owner's yes first.\n4. Make the failure happen on purpose, in a safe place, and see that it is caught.",
            "silent": "Nothing was reported of it since {t} UTC", "bad": "It fails since {t} UTC", "blips": "It failed for a short time {n} times in a day"}


def write_failed(conn, tid: str, name: str, what: str) -> None:
    rules.event(conn, tid, "failed", None, None, BY, f"{name}: {what}")
    conn.execute("update tasks set priority = 'high', updated_at = ? where id = ? and priority != 'high'", (rules.now_iso(), tid))
    rules.set_details(conn, tid, priority_raw="P1")


def open_again(conn, tid: str, what: str) -> None:
    import plan_db
    was = conn.execute("select status from tasks where id = ?", (tid,)).fetchone()[0]
    rules.void(conn, tid, "it failed again")
    conn.execute("update tasks set status = 'open', closed_at = null, archived_at = null, updated_at = ? where id = ?", (rules.now_iso(), tid))
    rules.event(conn, tid, "status", was, "open", BY, plan_db.one_line(f"it failed again after it was closed. {what}", 300))
    conn.execute("delete from gate_blocks where what in (?, ?)", (f"said:finished:{tid}", f"said:reopened:{tid}"))


def new_task(conn, name: str, title: str, what: str, w: dict, now: float, like: str = "") -> str:
    import master_plan
    day = datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%d")
    key, n = f"fail.{name}.{day}", 1
    while rules.by_key(conn, key):
        n += 1
        key = f"fail.{name}.{day}.{n}"
    return master_plan.create_task(conn, w["fail"] + title, BY, f"a check found it: {name}", done_when=w["done"], details=w["details"].format(what=what, name=name), priority="P1", key=key, like=like)


def room(conn, now: float) -> bool:
    return conn.execute("select count(*) from plan_events where agent = ? and action = 'add' and at > ? and reason not like '%: many' and reason not like '%: reports'", (BY, iso(now - 86400))).fetchone()[0] < A_DAY


def update(conn, known: dict, now: float) -> None:
    """Brings the list in line with what is known. The list itself remembers what was opened, so losing the other file opens nothing twice."""
    w = words(conn)
    last = {r["name"]: r for r in conn.execute(LAST).fetchall()}
    for name in [*known, *(n for n in last if n not in known)]:
        c, e = known.get(name) or {}, last.get(name)
        t = conn.execute("select status, closed_at, updated_at from tasks where id = ?", (e["task_id"],)).fetchone() if e else None
        closed = (seconds(t["closed_at"] or t["updated_at"]) or 0) if t and t["status"] in ("done", "dropped") else 0
        fails, held = c.get("since"), c.get("held") and c["held"] == c.get("looked")
        if not fails and not (held and c) and e and e["action"] == "failed":
            worked(conn, e["task_id"], name)
            e = None if not t else {**dict(e), "action": "worked"}
        if held:
            continue
        blips = [b for b in c.get("blips") or [] if b > closed]
        often = len(blips) >= BLIPS
        long = bool(fails) and now - max(fails, c.get("held") or 0, closed) >= c["wait"] and (c.get("silent") or c["at"] > closed)
        if not (often or long):
            continue
        what = w["blips"].format(n=len(blips)) if not long else w["silent" if c.get("silent") else "bad"].format(t=iso(fails)[:16].replace("T", " "))
        if t and t["status"] not in ("done", "dropped"):
            if e["action"] == "failed":
                continue
            write_failed(conn, e["task_id"], name, what)
            tid = e["task_id"]
        elif t and t["status"] == "dropped" and now - closed < AGAIN:
            continue
        elif t and t["status"] == "done" and now - closed < AGAIN:
            tid = e["task_id"]
            open_again(conn, tid, what)
            write_failed(conn, tid, name, what)
        else:
            if name == "reports" or room(conn, now):
                tid = new_task(conn, name, c["title"], what, w, now, like=e["task_id"] if t else "")
            else:
                tid = next((r[0] for r in conn.execute("select e.task_id from plan_events e join tasks t on t.id = e.task_id where e.agent = ? and e.action = 'add' and e.reason like '%: many' "
                                                       "and e.at > ? and t.status not in ('done', 'dropped') order by e.id desc limit 1", (BY, iso(now - 86400)))), None) or new_task(conn, "many", w["many"], w["many"], w, now)
                what = f"{c['title']}. {what}"
            write_failed(conn, tid, name, what)
        if not fails:
            c["blips"] = []
            worked(conn, tid, name)


def worked(conn, tid: str, name: str) -> None:
    """It works again. The task stays: that it came back by itself does not say why it stopped."""
    asked = conn.execute("select 1 from plan_events where task_id = ? and action = 'edit' and id > (select max(id) from plan_events where task_id = ? and action = 'failed')", (tid, tid)).fetchone()
    rules.event(conn, tid, "worked", None, None, BY, f"{name}: it works again; the cause still has to be found")
    if not asked and not failing(conn).get(tid) and conn.execute("update tasks set priority = 'normal', updated_at = ? where id = ? and status = 'open'", (rules.now_iso(), tid)).rowcount:
        rules.set_details(conn, tid, priority_raw="P2")


# ---------- every ten minutes ----------

def own(unread: list, took: dict, conf: dict, now: float, he: bool) -> dict:
    """What Master Plan itself has to do: give every list in time, keep a copy of what was written, and answer at its door."""
    def one(title, ok, part_of=""):
        return {"title": title, "ok": ok, "at": now, "due": now + 3600, "wait": WAIT * 60, "part_of": part_of, "ended": False}
    out = {"lists-answer": one("הרשימות של מאסטר פלן נפתחות בזמן" if he else "Master Plan's lists open in time", not unread and all(t < SLOW for t in took.values()))}
    behind = False
    for r in took:
        try:
            db = Path(r) / ".watchpost" / "db.sqlite"
            with closing(backup.reader(db, 5)) as c:
                last = seconds(c.execute("select max(at) from plan_events").fetchone()[0]) or 0
                kept = (c.execute("select value from plan_meta where key = 'rule.backup'").fetchone() or ["on"])[0] != "off"
            copy = backup.folder(Path(r)) / "latest.sqlite"
            behind = behind or kept and last < now - 3600 and last > (copy.stat().st_mtime if copy.exists() else 0) + 3600
        except Exception:
            behind = True
    out["copies-made"] = one("עותק נשמר אחרי כל שינוי ברשימות" if he else "A copy is kept after every change of the lists", not behind, "lists-answer")
    if conf.get("door"):
        out["door-answers"] = one("הכניסה לשרת המשימות עונה" if he else "The door of the task server answers", answers(conf["door"]))
    return out


def answers(url: str) -> bool:
    import urllib.error
    import urllib.request
    try:
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=SLOW).close()
    except urllib.error.HTTPError:
        pass  # without a key it says no, and it says it
    except (OSError, ValueError):
        return False
    return True


def run(conf: dict, unread: list, took: dict) -> dict:
    """After `stopped --all` has done its own work. A list that cannot be looked at is said, and hides no other one."""
    import plan_db
    import shared
    f, now, out = backup.home() / "failures.json", time.time(), {"failing": [], "trouble": []}
    try:
        kept = json.loads(f.read_text(encoding="utf-8"))["known"]
        kept = kept if isinstance(kept, dict) else {}
    except (OSError, ValueError, KeyError, TypeError):
        kept = {}
    places = conf.get("reports") or {}
    for r in {**places, **({conf["own"]: ""} if conf.get("own") else {})}:
        root = Path(r)
        try:
            if shared.link(root):
                raise ValueError("this list lives on another machine; its reports are read there")
            found, bad = {}, {}
            if places.get(r):
                try:
                    found, bad = read(Path(places[r]), now)
                except OSError as e:
                    found, bad = None, {"(folder)": type(e).__name__}
            with plan_db.open_db(root) as conn:
                if not rules.on(conn, "failures"):
                    continue
                if conf.get("own") == r:
                    found = {**(found or {}), **own(unread, took, conf, now, rules.hebrew(conn))} if found is not None else found
                known = judge(json.loads(json.dumps(kept.get(r) or {})), found, bad, now, (words(conn)["reports"],))
                with conn:
                    update(conn, known, now)
                kept[r] = known
                hide = rules.meta(conn, "private") == "on"
                out["failing"] += [{"list": root.name, "id": t, "since": iso(min([known[n]["since"] for n in x[0] if known.get(n, {}).get("since")] or [now])),
                                    **({} if hide else {"title": rules.title_of(conn, t)})} for t, x in failing(conn).items()]
            out["trouble"] += [{"list": root.name, "check": n, "why": why} for n, why in bad.items()]
        except Exception as e:
            out["trouble"].append({"list": root.name, "why": f"{type(e).__name__}: {e}"[:200]})
    new = f.with_suffix(f".{os.getpid()}.new")
    new.write_text(json.dumps({"at": iso(now), **out, "known": kept}, ensure_ascii=False), encoding="utf-8")
    os.replace(new, f)
    return out


# ---------- who hears ----------

def here(conn, me: str, t: str) -> str:
    """For a conversation that is awake anyway: what fails now and nobody took, each failure to no more than two."""
    import plan_db
    mine = []
    for tid, (_, n) in failing(conn).items():
        free = conn.execute("select 1 from tasks t where t.id = ? and t.status = 'open' and not exists (select 1 from leases l where l.task_id = t.id and l.holder is not null)", (tid,)).fetchone()
        what = f"failed:{tid}:{n}"
        if free and len(mine) < 3 and conn.execute("select count(*) from gate_blocks where what = ? and session != ?", (what, me)).fetchone()[0] < rules.HEAR and rules.mark(conn, me, what) == 1:
            mine.append(tid)
    if not mine:
        return ""
    return ("Master Plan: a program found that something which worked fails now, and nobody took it:\n" + "\n".join(f"- {x} \"{plan_db.one_line(rules.title_of(conn, x), 110)}\"" for x in mine)
            + f"\nIt comes before other new work, after what the owner asks you here. If it fits this conversation: {t} claim {mine[0]} --by {me}, which shows what to find out. Otherwise leave it. Do not call the owner for it.")


def lines(folder: Path) -> list:
    """For the daily line: what has been failing for hours."""
    try:
        x = json.loads((folder / "failures.json").read_text(encoding="utf-8"))
        if time.time() - (seconds(x["at"]) or 0) > 3600:
            return [f"- the program that looks for failures has not run since {x['at'][:16]} UTC"]
        old = [y for y in x["failing"] if time.time() - (seconds(y["since"]) or 0) >= rules.LONG * 60]
        return ([f"- {y['list']} {y['id']}" + (f" \"{y['title']}\"" if y.get("title") else "") + f", fails since {y['since'][:16].replace('T', ' ')} UTC" for y in old[:8]]
                + [f"and {len(old) - 8} more that fail"] * (len(old) > 8) + [f"- the failure reports of {n} could not be read" for n in sorted({y["list"] for y in x["trouble"]})])
    except (OSError, ValueError, KeyError, TypeError):
        return []


def cmd_failures(args, root: Path) -> int:
    import master_plan
    import plan_db
    import shared
    if args.place or args.stop or args.own or args.door:
        if shared.link(root):
            raise rules.Refused("refused: this list lives on another machine; run it there, where the reports are")
        if args.door and not re.match(r"https?://", args.door):
            raise rules.Refused("refused: --door is an address that begins with http:// or https://")
        with master_plan.change_config() as c:
            x = c.setdefault("failures", {})
            if args.place:
                if not Path(args.place).is_absolute():
                    raise rules.Refused("refused: give the whole path of the folder")
                x.setdefault("reports", {})[str(root)] = args.place
            if args.own:
                x["own"] = str(root)
            if args.door:
                x["door"] = args.door
            if args.stop:
                (x.get("reports") or {}).pop(str(root), None)
                if x.get("own") == str(root):
                    x.pop("own")
    conf = master_plan.config().get("failures") or {}
    try:
        known = json.loads((backup.home() / "failures.json").read_text(encoding="utf-8"))["known"].get(str(root)) or {}
    except (OSError, ValueError, KeyError, AttributeError):
        known = {}
    with plan_db.open_db(root) as conn:
        now = [{"id": t, "title": rules.title_of(conn, t), "checks": x[0]} for t, x in failing(conn).items()]
    return master_plan.say({"ok": True, "failing": now, "reads": (conf.get("reports") or {}).get(str(root)), "own": conf.get("own") == str(root),
                            "watched": [{"check": n, "title": c["title"], "fails_since": iso(c["since"]) if c.get("since") else None, "next_report_by": iso(c["due"])} for n, c in sorted(known.items())]})
