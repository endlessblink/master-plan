"""One project, one list on the server, and a whole copy of it on this computer, so that work goes on when the server cannot be reached.

The server's database is the one that counts. Every write is an operation with a number of its own:
  connected      it runs on the server, and the copy here is replaced by what the server has now
  not connected  the same command runs on the copy here, and the operation waits in line (the outbox, inside the same database file)
  connected again  the line is sent in order, each operation once: the server remembers the numbers it has seen

An operation carries what this computer had last seen. When someone else changed that task or message since, it is not applied: it
becomes a conflict (C-1) that stays open until someone decides, with `conflict C-1 --apply` or `--drop`, and what came after it on the
same task waits with it. An id made without connection is temporary (T-9010001); it keeps working after the server gave the real one.

  share --name <n> --url https://... --admin "ssh <host> <admin command>"   connect this project (one step; undone if anything differs)
  unshare        this computer goes on with a list of its own; --remove-from-server takes it off the server for everyone
  sync [--all]   send what waits and fetch what is new
  host <n>       (on the server) take in a project from standard input
"""
from __future__ import annotations

import base64
import contextlib
import gzip
import hashlib
import http.client
import io
import json
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zlib
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import backup
import quiet

READS = {"today", "requests", "show", "list", "track", "context", "holders"}
# What another tool on this computer (a board, a release line) needs besides the agents' commands. Only a computer sends them, never a
# conversation with a key.
FROM_COMPUTER = {"add", "merged", "status", "context", "holders"}
HERE_ONLY = {"setup", "take-list", "door", "doctor", "backup", "check-file", "share", "join", "unshare", "sync", "host", "off"}
CHECKED = {"status", "edit", "done", "drop", "approve", "undo", "settle", "same", "ask", "parts"}  # the rest is guarded by the lease itself
CHANGES = ("status", "word", "edit", "approve", "undo", "take", "handoff", "release", "override", "unheld", "request")
TEMP_ID = re.compile(r"\b[TR]-9\d{6,}\b")
NAME = re.compile(r"[a-z0-9][a-z0-9-]{1,40}")
QUIET = 20  # seconds without a new try after the server did not answer, so that offline work is not slow
BATCH, KEEP_OUT = 40, 20_000
LOAD = 700_000  # bytes in one request, unless one operation alone is larger
REFUSED = 5  # the same for one the server answers with an error while it takes everything else
TRIES = 30  # how often a message the server cannot store is sent before it steps aside
WORK = 4  # seconds the server works on one request; the rest of a long line goes with the next one

SCHEMA = """
create table if not exists replicas (name text primary key, n integer not null);
create table if not exists ops (
  id text primary key, replica text not null, session text not null, what text not null, at text not null,
  state text not null, code integer, out text not null default '', err text not null default ''
);
create table if not exists op_events (event_id integer primary key, op_id text not null);
create table if not exists op_made (seq integer primary key autoincrement, op_id text not null, id text not null);
create table if not exists aliases (old text primary key, new text not null);
create table if not exists conflicts (
  id integer primary key autoincrement, op_id text not null, replica text not null, session text not null, op text not null,
  names text not null, why text not null, at text not null, state text not null default 'open', decided text not null default ''
);
"""
OUTBOX = """
create table if not exists outbox (seq integer primary key autoincrement, op_id text not null unique, op text not null, state text not null);
"""
GUARD = "".join(f"""
create trigger if not exists only_master_plan_{t}_{w.replace(' ', '_')} before {w} on {t} when master_plan_here() = 0
begin select raise(abort, 'this list is a copy of the one on the server; use the master-plan command'); end;
""" for t, w in (("tasks", "insert"), ("tasks", "update"), ("tasks", "delete"), ("plan_events", "insert"),
                       ("leases", "insert"), ("leases", "update of holder"), ("comments", "insert"), ("deps", "insert"), ("deps", "delete")))


class Unreachable(Exception):
    pass


class Refusing(Unreachable):
    """The server is there and answered this very request with an error."""


class NotHere(Unreachable):
    """The server is there and does not have this project any more. Trying again will not help."""


class Moved(Exception):
    """The list went to the server after this program began, while it waited for its turn. What it wanted to do goes there."""


# ---------- which projects are shared ----------

def link(root: Path) -> dict | None:
    """How this project reaches the server; None for a project that lives only here."""
    import master_plan
    return (master_plan.config().get("shared") or {}).get(str(root))


def state_file(root: Path) -> Path:
    return backup.home() / "replicas" / f"{backup.folder(root).name}.json"


def state(root: Path) -> dict:
    try:
        return json.loads(state_file(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def set_state(root: Path, **new) -> dict:
    s = {**state(root), **new}
    write_state(state_file(root), s)
    return s


def write_state(f: Path, s: dict) -> None:
    f.parent.mkdir(parents=True, exist_ok=True)
    part = f.with_name(f"{f.name}.{os.getpid()}.{threading.get_ident()}.part")
    part.write_text(json.dumps(s), encoding="utf-8")
    backup.put(part, f)


def temp_id(prefix: str) -> str:
    """An id nobody else can give: this computer's number and a counter that never goes back."""
    f = Path(os.environ["MASTER_PLAN_OFFLINE"])
    s = json.loads(f.read_text(encoding="utf-8"))
    # Without the counter (its file was lost) it goes on from the clock, which is past every number given before.
    s["seq"] = max(s["seq"] if isinstance(s.get("seq"), int) else int(time.time()) - 1_790_000_000, 0) + 1
    write_state(f, s)
    return f"{prefix}-9{s['n']:02d}{s['seq']:04d}"


def on_open(conn, root: Path) -> None:
    """Called for every opened database: what one operation writes is marked with its number, in the same transaction."""
    op = os.environ.get("MASTER_PLAN_OP")
    if op:
        op = re.sub(r"[^A-Za-z0-9-]", "", op)
        conn.executescript(f"""
create temp trigger mark_event after insert on main.plan_events begin insert into op_events (event_id, op_id) values (new.id, '{op}'); end;
create temp trigger mark_task after insert on main.tasks begin insert into op_made (op_id, id) values ('{op}', new.id); end;
create temp trigger mark_request after insert on main.requests begin insert into op_made (op_id, id) values ('{op}', new.id); end;
""")
    if link(root) and not os.environ.get("MASTER_PLAN_ROOT"):
        if os.environ.get("MASTER_PLAN_LOCAL"):
            conn.close()
            raise Moved(str(root))
        conn.create_function("master_plan_here", 0, lambda: 1)
        conn.executescript(OUTBOX + GUARD)


def loose(conn) -> str:
    """This folder's list was a copy of the one on the server, and nothing connects it now: a copy of the folder, or it was away when another took its place."""
    if os.environ.get("MASTER_PLAN_ROOT") or os.environ.get("MASTER_PLAN_ONLY_CHANNELS") or not conn.execute("select 1 from sqlite_master where name = 'outbox'").fetchone():
        return ""
    root = Path(conn.execute("pragma database_list").fetchone()[2]).parent.parent
    if link(root):
        return ""
    return ("Master Plan: this folder holds a copy of a list that is on the server, but it is NOT connected, so what is written here stays only here. Tell the owner in one line. "
            "If this is the folder to work in: `join --name <its name on the server>` connects it, and what was written here meanwhile goes there. If it should live only here: `unshare`.")


# ---------- this computer ----------

@contextlib.contextmanager
def one_at_a_time(root: Path, wait: float):
    """Operations of this project leave this computer one after the other."""
    f = state_file(root).with_suffix(".lock")
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a+") as lf:
        try:
            backup.lock(lf, wait)
        except TimeoutError:
            raise Unreachable("another conversation here is still busy with the list") from None
        try:
            yield
        finally:
            backup.unlock(lf)


def post(l: dict, body: dict, timeout: float) -> dict:
    import apart
    import remote
    import urllib.error
    import urllib.request
    if l.get("key") in (None, "", apart.MARK):
        raise Unreachable(f"this computer's key for it is not in keys.json ({apart.file()}); bring that file back from a backup")
    head = {"Content-Type": "application/json", "User-Agent": "master-plan", "Authorization": f"Bearer {l['key']}"}
    try:
        req = urllib.request.Request(l["url"].rstrip("/") + "/sync", json.dumps(body, ensure_ascii=False).encode(), head)
        with urllib.request.build_opener(remote.NoRedirect).open(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 429):
            raise Unreachable("the key was refused" if e.code != 429 else "the task server asks to wait") from None
        if e.code == 404 and b'"project"' in e.read(200):
            raise NotHere("this project's list is no longer on the task server") from None
        raise Refusing(f"the task server answered {e.code}") from None
    except (OSError, ValueError, http.client.HTTPException) as e:  # the last one: cut off in the middle of the answer
        raise Unreachable(f"no answer from the task server ({type(e).__name__})") from None


def sound(got, ops: list) -> dict:
    """The answer as it has to be, one row for each operation in order; anything else is no answer."""
    rows = got.get("results") if isinstance(got, dict) else None
    if not isinstance(rows, list) or len(rows) > len(ops) or not isinstance(got.get("n"), int):
        raise ValueError("answer")
    for r, op in zip(rows, ops):
        if not isinstance(r, dict) or r.get("id") != op["id"] or not isinstance(r.get("code"), int) or not isinstance(r.get("out"), str) or not isinstance(r.get("err"), str):
            raise ValueError("answer")
    return got


def new_op(kind: str, session: str, **more) -> dict:
    import rules
    return {"id": uuid.uuid4().hex, "kind": kind, "session": session, "at": rules.now_iso(), **more}


def waiting(root: Path) -> list[dict]:
    """What stands in line, oldest first. An operation that was cut off in the middle: a message is always sent, a command only when
    it took effect here, because whoever gave it got no answer."""
    import hook as h
    import plan_db
    with plan_db.open_db(root) as conn:
        h.drain(conn, root)  # a message that was saved aside, because the list was busy
        with conn:
            for r in conn.execute("select seq, op_id, op from outbox where state = 'started'").fetchall():
                took = conn.execute("select 1 from op_events where op_id = ? union select 1 from op_made where op_id = ?", (r["op_id"],) * 2).fetchone()
                if json.loads(r["op"])["kind"] == "command" and not took:
                    conn.execute("delete from outbox where seq = ?", (r["seq"],))
            conn.execute("update outbox set state = 'waits'")
        out = []
        for r in conn.execute("select op_id, op from outbox order by seq"):
            made = [x[0] for x in conn.execute("select id from op_made where op_id = ? order by seq", (r["op_id"],))]
            out.append({**json.loads(r["op"]), "late": True, "made": made, "made_of": {i: marks(conn, i) for i in made}})
    return out


def marks(conn, i: str) -> str:
    """What a thing is, whatever its id: a task by its title, a message by its key."""
    r = conn.execute("select title from tasks where id = ?" if i.startswith("T") else "select text_hash from requests where id = ?", (i,)).fetchone()
    return hashlib.sha256(str(r[0]).encode()).hexdigest() if r else ""


def one_load(todo: list) -> list:
    """As many operations as go together, by number and by size; one that is large goes alone."""
    n = size = 0
    for op in todo[:BATCH]:
        size += len(json.dumps(op, ensure_ascii=False).encode("utf-8", "replace"))
        if n and size > LOAD:
            break
        n += 1
    return todo[:n]


def mend(root: Path) -> None:
    """The copy here is damaged: it is moved aside and the whole list comes from the server. What waited in it is read if it can be."""
    import plan_db
    db, left = root / ".watchpost" / "db.sqlite", []
    try:
        with closing(backup.reader(db, 5)) as c:
            left = c.execute("select op_id, op from outbox order by seq").fetchall()
    except sqlite3.Error:
        pass
    stamp = f"damaged-{time.strftime('%Y%m%dT%H%M%S')}"
    for end in ("", "-wal", "-shm"):
        f = db.with_name(db.name + end)
        if f.exists():
            f.rename(db.with_name(f"db.{stamp}.sqlite{end}"))
    set_state(root, rev="")
    print(f"master-plan: the copy of the list on this computer was damaged; it is kept as db.{stamp}.sqlite and a new one comes from the server", file=sys.stderr)
    with plan_db.open_db(root) as conn:
        with conn:
            conn.executemany("insert or ignore into outbox (op_id, op, state) values (?, ?, 'waits')", left)


def exchange(root: Path, l: dict, ops: list[dict], timeout: float = 40, always: bool = False) -> list[dict]:
    try:
        return send(root, l, ops, timeout, always)
    except sqlite3.OperationalError:
        raise
    except sqlite3.DatabaseError:
        mend(root)
        return send(root, l, ops, timeout, True)


def send(root: Path, l: dict, ops: list[dict], timeout: float, always: bool) -> list[dict]:
    """Send what waits and then `ops`; bring the copy here up to date. Returns the answers to `ops`. Raises Unreachable."""
    import plan_db
    import rules
    s = state(root)
    if not always and s.get("quiet_until", 0) > time.time():
        raise Unreachable(s.get("why") or "no answer from the task server")
    end, answers = time.monotonic() + timeout, []
    try:
        again(root, l, s, end, always)
        for _ in range(3):  # a line changed by hand in MASTER_PLAN.md shows up while the new state is written, and goes right after
            line = waiting(root)
            todo, one = line + ops, False
            while True:
                if not always and time.monotonic() > end:
                    raise Unreachable(f"the changes that waited are still on their way ({len(todo)} left)")
                part = todo[:1] if one else one_load(todo)
                ask = {"project": l["project"], "replica": l["replica"], "have": s.get("rev", ""), "now": rules.now_iso(), "utc_offset": time.localtime().tm_gmtoff // 60, **({"awake": plan_db.awake_here()} if always else {})}
                left = timeout if always else max(2.0, end - time.monotonic())
                try:
                    got = sound(post(l, {**ask, "ops": part, "more": len(todo) > len(part)}, left), part)
                except ValueError:
                    raise Unreachable("the answer of the task server makes no sense") from None
                except Refusing:
                    if len(part) > 1:  # one of them is what it cannot take; the others do not wait for it
                        one = True
                        continue
                    if not part or part[0] in ops:
                        raise
                    post(l, {**ask, "ops": [], "more": True}, left)  # raises when the server refuses everything: then nothing is wrong with this one
                    with plan_db.open_db(root) as conn:
                        with conn:
                            aside = not_stored(conn, root, [part[0]["id"]], REFUSED)
                    if not aside:
                        raise Unreachable("the task server could not store a message that waits here") from None
                    todo, one = todo[1:], False
                    continue
                if not got["results"] and part:
                    raise Unreachable("the task server took nothing of what was sent")
                todo = todo[len(got["results"]):]
                mine = {o["id"] for o in ops}
                answers += [r for r in got["results"] if r["id"] in mine]
                kinds = {o["id"]: o["kind"] for o in part}
                refused = [r["id"] for r in got["results"] if r["code"] and kinds.get(r["id"]) != "command" and r["id"] not in mine]
                with plan_db.open_db(root) as conn:
                    with conn:
                        conn.executemany("delete from outbox where op_id = ?", [(r["id"],) for r in got["results"] if r["id"] not in refused])
                        gave_up = not_stored(conn, root, refused)
                if refused and not gave_up:
                    raise Unreachable("the task server could not store a message that waits here")
                if not todo:
                    break
            ops = []
            if got.get("db"):
                try:
                    take(root, base64.b64decode(got["db"]), got)
                except (ValueError, OSError, EOFError, zlib.error, KeyError, TypeError) as e:
                    raise Unreachable(f"the answer of the task server was damaged on the way ({type(e).__name__})") from None
            s = set_state(root, n=got["n"], quiet_until=0, why="", gone=False)
            with plan_db.open_db(root) as conn:
                if not conn.execute("select 1 from outbox").fetchone():
                    break
        return answers
    except Unreachable as e:
        set_state(root, quiet_until=time.time() + QUIET, why=str(e), **({"gone": True} if isinstance(e, NotHere) else {}))
        raise


def not_stored(conn, root: Path, ids: list, tries: int = TRIES) -> bool:
    """A message the server could not store stays in line. After many tries it steps aside, so that it does not hold everything behind it:
    it is kept in a file, stays in the list here, is sent again by itself (`again`), and the owner hears of it (`trouble`). True when none is left in line."""
    left = False
    for i in ids:
        op = json.loads(conn.execute("select op from outbox where op_id = ?", (i,)).fetchone()[0])
        op["tries"] = op.get("tries", 0) + 1
        if op["tries"] < tries:
            conn.execute("update outbox set op = ? where op_id = ?", (json.dumps(op, ensure_ascii=False), i))
            left = True
            continue
        f = backup.home() / "not-stored" / f"{backup.folder(root).name}-{i}.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        op["rows"] = [dict(r) for r in conn.execute("select q.* from op_made m join requests q on q.id = m.id where m.op_id = ?", (i,))]
        op["made"] = [r["id"] for r in op["rows"]]  # the name it had here goes on meaning it after the server gave another
        op["made_of"] = {r: marks(conn, r) for r in op["made"]}
        f.write_text(json.dumps({**op, "since": op.get("since") or op.get("at"), "next": time.time() + 60}, ensure_ascii=False), encoding="utf-8")
        gone = [r[0] for r in conn.execute("select q.text_hash from op_made m join requests q on q.id = m.id where m.op_id = ?", (i,))]
        set_state(root, let_go=[*(state(root).get("let_go") or []), *gone][-200:])  # `take` does not send it once more
        conn.execute("delete from outbox where op_id = ?", (i,))
    return not left


def aside(root: Path) -> list:
    """[(file, operation)] of the messages the server could not store, oldest first."""
    out = []
    for f in sorted((backup.home() / "not-stored").glob(f"{backup.folder(root).name}-*.json"), key=lambda f: f.stat().st_mtime):
        try:
            op = json.loads(f.read_text(encoding="utf-8"))
            out.append((f, op)) if isinstance(op, dict) and op.get("id") else None
        except (OSError, ValueError):
            continue
    return out


def again(root: Path, l: dict, s: dict, end: float, always: bool) -> None:
    """Send what stepped aside once more: each after a longer wait, up to six hours, and all of it with `sync`. What the server takes comes back with its list."""
    import rules
    for f, op in aside(root):
        if not always and (op.get("next", 0) > time.time() or time.monotonic() > end - 3):
            continue
        ask = {"project": l["project"], "replica": l["replica"], "now": rules.now_iso(), "more": True}
        send_it = {k: v for k, v in op.items() if k not in ("rows", "since", "next", "tries")}
        try:
            took = sound(post(l, {**ask, "ops": [send_it]}, 40 if always else max(2.0, end - time.monotonic())), [send_it])["results"]
        except (Refusing, ValueError):
            took = []
        if took and not took[0]["code"]:
            f.unlink(missing_ok=True)
            continue
        op["tries"] = op.get("tries", 0) + 1
        op["next"] = time.time() + min(6 * 3600, 60 * 2 ** max(0, op["tries"] - REFUSED))
        f.write_text(json.dumps(op, ensure_ascii=False), encoding="utf-8")


def trouble(root: Path) -> str:
    """What does not reach the server of this project and will not by simply waiting; for the owner. Empty when all is well."""
    if not link(root):
        return ""
    if state(root).get("gone"):
        return ("the list of this project is no longer on the task server: it was taken off there. What is written stays only on this computer. "
                "`unshare` makes the copy here a list of its own again, or `share` after that puts it back on the server")
    held = aside(root)
    if not held and to_bring(root):
        return "part of what was written here while this computer was apart from the shared list is still on its way there; `sync` finishes it, and nothing is lost"
    if not held:
        return s_said if (s_said := state(root).get("brought")) else ""
    texts = [str(r.get("text") or "") for _, op in held for r in op.get("rows") or []]
    return (f"{len(held)} message(s) could not be stored on the task server since {str(held[0][1].get('since') or '')[:16].replace('T', ' ')} UTC. Nothing is lost: they are in the list on this computer "
            f"and are sent again by themselves" + (": " + "; ".join(f"\"{' '.join(t.split())[:120]}\"" for t in texts[:3]) if texts else ""))


def take(root: Path, packed: bytes, got: dict) -> None:
    """The server's state replaces the copy here, unless something new was written here meanwhile; then it comes with the next exchange."""
    import plan_db
    import rules
    data = gzip.decompress(packed)
    if hashlib.sha256(data).hexdigest() != got["rev"]:
        raise Unreachable("the answer of the task server was damaged on the way")
    with tempfile.TemporaryDirectory(prefix="master-plan-") as d:
        f = Path(d) / "new.sqlite"
        f.write_bytes(data)
        backup.count(f)  # a whole, readable task database, or it raises
        with plan_db.open_db(root) as conn, closing(sqlite3.connect(f)) as new:
            if conn.execute("select 1 from outbox").fetchone():
                return
            back = went_back(conn, new, root)
            held = [r for _, op in aside(root) for r in op.get("rows") or []]
            if back:
                kept = root / ".watchpost" / f"db.before-older-{time.strftime('%Y%m%dT%H%M%S')}.sqlite"
                backup.copy(conn, kept)
            new.backup(conn)
            base = conn.execute("select coalesce(max(id), 0) from plan_events").fetchone()[0]
            set_state(root, rev=got["rev"], base=base, first=0)
            for r in held:  # the server does not have it yet; here it stays in sight
                with conn:
                    conn.execute(f"insert or ignore into requests ({', '.join(r)}) values ({', '.join('?' * len(r))})", tuple(r.values()))
        with plan_db.open_db(root) as conn:
            if back:
                send_again(conn, root, back, kept)
            plan_db.render_markdown(conn, root)
            if rules.on(conn, "backup"):  # what came from the server is copied here too, or a computer that mostly receives keeps an old copy
                with contextlib.suppress(OSError, sqlite3.Error):
                    backup.after_write(conn, root)


def went_back(conn, new, root: Path) -> dict:
    """What is known here and is not in the server's list any more: that list was put back from an older copy. Empty when nothing is."""
    let_go, first = set(state(root).get("let_go") or []), state(root).get("first") or 0  # joined just now: the messages up to this row were of another list
    have = {x for r in new.execute("select text_hash, text from requests") for x in r}
    said = [dict(r) for r in conn.execute("select q.*, q.rowid as n, (select key from from_chat c where c.request_id = q.id limit 1) as chat_key from requests q order by rowid")
            if r["text_hash"] not in have and r["text"] not in have and r["text_hash"] not in let_go and r["source"] in ("typed", "reported", "hand-edit") and r["n"] > first]
    base = state(root).get("base", 0)
    there = {tuple(r) for r in new.execute("select id, task_id, action, at from plan_events where id <= ?", (base,))}
    did = [dict(r) for r in conn.execute("select id, task_id, action, old_status, new_status, agent, reason, at from plan_events where id <= ? order by id", (base,))
           if not first and (r["id"], r["task_id"], r["action"], r["at"]) not in there]
    return {"said": said, "did": did, "titles": dict(tuple(r) for r in conn.execute("select id, title from tasks"))} if said or did else {}


def send_again(conn, root: Path, back: dict, kept: Path) -> None:
    import rules
    print(f"master-plan: the list on the server is an older one: {len(back['said'])} message(s) and {len(back['did'])} change(s) that were here are not in it. "
          f"The messages are sent again, and the list as it was here is kept as {kept.name}", file=sys.stderr)
    with conn:
        for r in back["said"]:
            key = r["chat_key"] or f"back:{r['text_hash']}"
            if new := rules.record_request(conn, r["text"], r["session"], r["source"], key):
                queue_request(conn, root, new, r["session"], r["source"], key)
        if back["did"]:
            rows = [f"- {e['at'][:16]} {e['task_id']} {back['titles'].get(e['task_id'], '')[:80]}: {e['action']}{' to ' + e['new_status'] if e['new_status'] else ''} by {e['agent']}{', ' + ' '.join(e['reason'].split())[:120] if e['reason'] else ''}"
                    for e in back["did"] if e["task_id"] != "-"]
            text = f"The list on the server went back to an older state. These changes were known on a computer and are not in it; do again what is still right (the whole list from before is there as {kept}):\n" + "\n".join(rows[-60:])
            key = "back:" + hashlib.sha256("".join(rows).encode()).hexdigest()
            if new := rules.record_request(conn, text, "", "hand-edit", key):
                queue_request(conn, root, new, "", "hand-edit", key)


def queue(conn, op: dict, how: str = "waits") -> None:
    conn.execute("insert or ignore into outbox (op_id, op, state) values (?, ?, ?)", (op["id"], json.dumps(op, ensure_ascii=False), how))


def queue_request(conn, root: Path, r: dict, session: str, source: str, key: str | None, quoted: bool = False) -> None:
    """A message that was written into the copy here outside an operation (a hand edit, a message saved aside): it has to reach the server."""
    if link(root) and not os.environ.get("MASTER_PLAN_ROOT"):
        op = new_op("request", session, text=r.get("said") or r["text"], source=source, key=key, **({"quoted": True} if quoted else {}), **({"at": r["at"]} if r.get("at") else {}))
        queue(conn, op)
        conn.execute("insert into op_made (op_id, id) values (?, ?)", (op["id"], r["id"]))


@contextlib.contextmanager
def locally(root: Path, op: dict):
    """Run something on the copy here as the operation `op`, which then waits in line. Yields a dict: set keep=False when it was refused."""
    import plan_db
    s = state(root)
    if not s.get("n"):
        raise Unreachable("this computer never reached the task server for this project")
    op = {**op, "base": s.get("base", 0)}
    with plan_db.open_db(root) as conn:
        with conn:
            queue(conn, op, "started")
        keep_tokens(conn, root)
    was = {k: os.environ.get(k) for k in ("MASTER_PLAN_OP", "MASTER_PLAN_OFFLINE", "MASTER_PLAN_AT")}
    os.environ.update(MASTER_PLAN_OP=op["id"], MASTER_PLAN_AT=op["at"], MASTER_PLAN_OFFLINE=str(state_file(root)))
    out = {"keep": True, "op": op}
    try:
        yield out
    except BaseException:
        out["keep"] = op["kind"] != "command"
        raise
    finally:
        for k, v in was.items():
            os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
        with plan_db.open_db(root) as conn:
            with conn:
                if out["keep"]:
                    conn.execute("update outbox set state = 'waits', op = ? where op_id = ?", (json.dumps(out["op"], ensure_ascii=False), op["id"]))
                else:
                    conn.execute("delete from outbox where op_id = ?", (op["id"],))


def learn(root: Path, l: dict, argv: list) -> None:
    """A number that the copy here does not know: the server may have given it while its answer did not reach this computer. So its list is fetched first,
    in spite of the pause after a failure. Without it the command is not sent: it could be done there while it looks refused here."""
    import plan_db
    asked = dict.fromkeys(a for a in argv if re.fullmatch(r"[RT]-\d+", a))  # only an argument that is a number, never one inside a sentence
    with plan_db.open_db(root) as conn:
        strange = [a for a in asked if not conn.execute("select 1 from aliases where old = ? union select 1 from requests where id = ? union select 1 from tasks where id = ?", (a, a, a)).fetchone()]
    if not strange or state(root).get("gone"):
        return
    set_state(root, quiet_until=0)
    try:
        exchange(root, l, [])
    except Unreachable as e:
        raise Unreachable(f"{e}, and {', '.join(strange)} is not known on this computer yet; nothing was lost") from None


def names_of(conn, argv: list) -> list:
    """The same words with the real ids in place of temporary ones."""
    def real(m):
        r = conn.execute("select new from aliases where old = ?", (m.group(),)).fetchone()
        return r[0] if r else m.group()
    return [TEMP_ID.sub(real, a) for a in argv]


def spoken_for(argv: list) -> tuple[list, str]:
    """The command without who says it and without a lease token, and the name that was given. Tokens differ between here and the server;
    each side keeps its own."""
    rest, by, i = [], "", 0
    while i < len(argv):
        a = argv[i]
        if a in ("--by", "--b", "--token"):
            by = argv[i + 1] if a != "--token" and i + 1 < len(argv) else by
            i += 2
            continue
        if a.startswith(("--by=", "--b=")):
            by = a.split("=", 1)[1]
        elif not a.startswith("--token="):
            rest.append(a)
        i += 1
    return rest, by


def host_app() -> dict:
    """The host application this command came through and the names it may close a held task under; empty for an agent's own command."""
    if os.environ.get("PLAN_DB_HOST") != "1":
        return {}
    return {"host": sorted({x.strip().casefold() for x in os.environ.get("PLAN_DB_CLOSERS", "").split(",") if x.strip()})}


def entry() -> str:
    """Where this computer's own command is, so that another tool can hand its writes over instead of writing into the copy."""
    return str(Path(__file__).resolve().with_name("mp.py"))


def seen_commits(argv: list, where: Path) -> dict:
    """The full names and dates of the commits in the command that exist in the code here. The server has no code, so this is checked where the code is."""
    import rules
    given = [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "--commit"] + [a.split("=", 1)[1] for a in argv if a.startswith("--commit=")]
    found = [full for g in given if (full := rules.full_commit(where, g))]
    return {"commits": found, "dates": {c: rules.commit_date(where, c) for c in found}}


def count_waiting(root: Path) -> int:
    import plan_db
    with plan_db.open_db(root) as conn:
        return conn.execute("select count(*) from outbox").fetchone()[0]


def run_here(argv: list, root: Path, by: str) -> tuple[int, str]:
    import mp
    import plan_db
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = plan_db.main(["--cwd", str(root), *argv, *(["--by", by] if by and argv[0] in mp.NAMED else [])])
    return code, out.getvalue()


def command(argv: list, root: Path, l: dict, me: str, oid: str = "") -> int:
    """One command of an agent on this computer, for a project whose list is on the server."""
    import door
    import plan_db
    name = argv[0] if argv else ""
    if name in HERE_ONLY or name.startswith("-") or not name:
        return plan_db.main(["--cwd", str(root), *argv])
    if name not in door.COMMANDS | FROM_COMPUTER:
        print(f"refused: this project's list is on the server; from here you can use: {', '.join(sorted(door.COMMANDS))}"
              + (". A rule is switched on the computer of the task server, in that project's folder; the owner can ask an agent there" if name == "rule" else ""), file=sys.stderr)
        return 2
    argv, given = spoken_for(argv)
    if name == "add":
        import rules
        argv += rules.opened_by(root)
    by = given or me
    try:
        with one_at_a_time(root, 60):
            if name in READS:
                try:
                    exchange(root, l, [], timeout=8)
                except Unreachable as e:
                    print(f"master-plan: {e}; this is the copy on this computer, {count_waiting(root)} change(s) wait here", file=sys.stderr)
                with plan_db.open_db(root) as conn:
                    argv = names_of(conn, argv)
                code, out = run_here(argv, root, by)
                sys.stdout.write(out)
                return code
            learn(root, l, argv)
            op = new_op("command", by, argv=argv, **host_app(), **seen_commits(argv, root), tasks=os.environ.get("MASTER_PLAN_SEEN_TASKS", ""))
            op["id"] = oid or op["id"]
            why, tried = "", state(root).get("quiet_until", 0) <= time.time()

            def there() -> int:
                r = exchange(root, l, [op])[0]
                sys.stdout.write(r["out"])
                sys.stderr.write(r["err"])
                return r["code"]
            try:
                return there()
            except Unreachable as e:
                why = str(e)
            with plan_db.open_db(root) as conn:
                here = names_of(conn, argv)
            said = io.StringIO()
            with locally(root, op) as ran:
                try:
                    with contextlib.redirect_stderr(said):
                        code, out = run_here(here, root, by)
                except BaseException:  # such as an option that does not exist: what is wrong with it must be seen
                    sys.stderr.write(said.getvalue())
                    raise
                ran["keep"] = code == 0
                if code == 0 and name == "next":  # the same task there, not whichever is first by then
                    ran["op"] = {**ran["op"], "argv": ["claim", json.loads(out)["id"], "--why", "next free task, taken without connection"]}
            if code and not tried and not state(root).get("gone"):  # only the pause kept it from being asked, and the copy here may be old
                set_state(root, quiet_until=0)
                try:
                    return there()
                except Unreachable as e:
                    why = str(e)
            sys.stdout.write(out)
            sys.stderr.write(said.getvalue())
            if code:
                print(f"master-plan: {why}. So this was checked only against the copy on this computer, which may be older than the list there. Nothing waits to be sent; try again later.", file=sys.stderr)
            else:
                print(f"master-plan: {why}. Done on the copy here" + (", and it stays only here." if state(root).get("gone") else f"; {count_waiting(root)} change(s) wait and go to the server by themselves.")
                      + (" Taking a task is certain only after that: someone may have taken it there first." if name in ("claim", "next") else ""), file=sys.stderr)
            return code
    except Unreachable as e:
        print(f"refused: {e}. Nothing was changed; try again.", file=sys.stderr)
        return 4


def with_trouble(root: Path, event: str, out: str) -> str:
    """The server's answer to a hook, with what only this computer knows. In a conversation that goes on, at most every six hours."""
    note = trouble(root) if event in ("SessionStart", "UserPromptSubmit") else ""
    if not note or event != "SessionStart" and state(root).get("told", 0) > time.time() - 6 * 3600:
        return out
    set_state(root, told=time.time(), brought="")
    try:
        x = json.loads(out) if out.strip() else {"hookSpecificOutput": {"hookEventName": event, "additionalContext": ""}}
        x["hookSpecificOutput"]["additionalContext"] = f"Tell the owner in one line: {note}.\n\n{x['hookSpecificOutput']['additionalContext']}".strip()
    except (ValueError, KeyError, TypeError):
        return out
    return json.dumps(x, ensure_ascii=False) + "\n"


def hook(p: dict, root: Path, l: dict, tool: str, first: bool, run) -> None:
    """One hook event for a shared project: answered by the server, or from the copy here (`run`), and then a message waits in line."""
    import hook as h
    import remote
    import rules
    event, me = p.get("hook_event_name"), h.agent_of(p)
    p.setdefault("delivery", uuid.uuid4().hex)
    log = backup.home() / "sent" / f"{re.sub(r'[^A-Za-z0-9._-]', '_', me)}.jsonl"
    known = {x["id"] for x in remote.read(log)}
    automated = h.is_automated_run(p)
    missed = [] if automated or event not in ("UserPromptSubmit", "Stop") else [(i, t) for i, t in h.of_this_chat(h.from_the_conversation(p), root) if i not in known]
    missed = [(i, remote.shorten(t)) for i, t in missed]
    p = {**p, **{k: remote.shorten(p[k]) for k in ("prompt", "user_prompt") if isinstance(p.get(k), str)}}
    sent = {k: p[k] for k in ("hook_event_name", "session_id", "prompt", "user_prompt", "agent_id", "delivery", "source", "turn_id", "stop_hook_active", "shows", "took", "posted", "ended_with", "spoke", "said", "chose") if k in p}
    op = new_op("hook", me, at=rules.began(), event={**sent, "first": first, "missed": list(dict.fromkeys(t for _, t in missed)), "codex": me.startswith("codex:")}, tool=tool, automated=automated)
    p["missed"] = op["event"]["missed"]
    with one_at_a_time(root, 6):
        try:
            r = exchange(root, l, [op], timeout=8)[0]
            if r["code"] == 0:
                sys.stdout.write(with_trouble(root, event, r["out"]))
            else:
                raise Unreachable("the task server could not store the message")
        except Unreachable as e:
            if isinstance(e, NotHere) or state(root).get("gone"):
                os.environ["MASTER_PLAN_GONE"] = "1"
            if event == "UserPromptSubmit":
                with locally(root, op):
                    run()
            else:
                was = os.environ.get("MASTER_PLAN_OFFLINE")
                os.environ["MASTER_PLAN_OFFLINE"] = str(state_file(root))
                try:
                    run()
                finally:
                    os.environ.pop("MASTER_PLAN_OFFLINE") if was is None else None
        if missed:
            remote.keep(log, [{"id": i} for i in known | {i for i, _ in missed}])
    if event == "Stop" and to_bring(root) and not os.environ.get("MASTER_PLAN_GONE"):  # a join that was cut off: a little more of it each time
        with contextlib.suppress(Unreachable, OSError, TimeoutError, sqlite3.Error), contextlib.redirect_stderr(io.StringIO()):
            came = bring(root, me, 5)
            if not came.get("more"):
                set_state(root, brought=json.dumps(came, ensure_ascii=False)[:1500], told=0)


# ---------- the server ----------

LOCKS: dict = {}
LOCKS_LOCK = threading.Lock()


def packed(root: Path) -> bytes:
    with tempfile.TemporaryDirectory(prefix="master-plan-") as d:
        f = Path(d) / "copy.sqlite"
        with closing(backup.reader((root / '.watchpost' / 'db.sqlite'), 15)) as c, closing(sqlite3.connect(f)) as out:
            c.backup(out)
            out.execute("pragma journal_mode=delete")
        return f.read_bytes()


def clock_late(now) -> float:
    """How many seconds that computer's clock is behind this one; a few seconds are the way here."""
    try:
        d = datetime.now(timezone.utc).timestamp() - datetime.strptime(str(now), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return 0
    return d if abs(d) > 30 else 0


def shifted(op: dict, late: float) -> dict:
    """The operation with its time on this clock."""
    try:
        at = datetime.strptime(str(op.get("at")), "%Y-%m-%dT%H:%M:%SZ") + timedelta(seconds=late)
    except (ValueError, OverflowError):
        return op
    return {**op, "at": at.strftime("%Y-%m-%dT%H:%M:%SZ")} if late else op


def do_sync(p: dict, root: Path) -> dict:
    """The operations of one computer, in order, each once; then the state, when that computer does not have it yet."""
    import plan_db
    import rules
    replica, ops = str(p.get("replica") or ""), p.get("ops")
    if not re.fullmatch(r"[A-Za-z0-9._-]{4,80}", replica) or not isinstance(ops, list) or len(ops) > BATCH + 1:
        raise ValueError("sync")
    with LOCKS_LOCK:
        lock = LOCKS.setdefault(str(root), threading.Lock())
    with lock:
        with plan_db.open_db(root) as conn:
            with conn:
                conn.execute("insert or ignore into replicas (name, n) values (?, (select coalesce(max(n), 0) + 1 from replicas))", (replica,))
                conn.execute("update ops set out = '', err = '' where at < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-7 days') and out || err != ''")
            n = conn.execute("select n from replicas where name = ?", (replica,)).fetchone()[0]
            with conn:
                if isinstance(p.get("utc_offset"), int) and abs(p["utc_offset"]) <= 900 and rules.meta(conn, "utc_offset") != str(p["utc_offset"]):
                    rules.set_meta(conn, "utc_offset", str(p["utc_offset"]))  # the owner's computer says what day it is for them
        plan_db.keep_signs(p.get("awake"))
        late = clock_late(p.get("now"))
        end, results = time.monotonic() + WORK, []
        for op in ops:
            if results and time.monotonic() > end:
                break
            results.append(apply(root, replica, shifted(op, late)))
        if p.get("more") or len(results) < len(ops):
            return {"results": results, "n": n}
        data = packed(root)
    rev = hashlib.sha256(data).hexdigest()
    return {"results": results, "n": n, "rev": rev, **({} if rev == p.get("have") else {"db": base64.b64encode(gzip.compress(data, 5)).decode()})}


FLAGS = {"--right", "--wrong", "--force", "--no-plan-write", "--write-plan", "--json", "--stale", "--all", "--apply", "--from-chat", "--whole"}


def subject(argv: list) -> str:
    """What the command is about, wherever it stands between the options."""
    i = 1
    while i < len(argv):
        a = argv[i]
        if not a.startswith("--"):
            return a
        i += 1 if a in FLAGS or "=" in a else 2
    return ""


def clash(conn, replica: str, op: dict, argv: list, names: list) -> str:
    """Why an operation that waited cannot simply be applied now; empty when it can."""
    for c in conn.execute("select id, names from conflicts where replica = ? and state = 'open' order by id", (replica,)):
        if set(json.loads(c["names"])) & set(names):
            return f"it follows C-{c['id']}, which is not decided"
    tid = subject(argv)
    if argv[0] not in CHECKED or not tid:
        return ""
    e = conn.execute(f"select e.agent, e.action, e.reason, e.at from plan_events e left join op_events m on m.event_id = e.id left join ops o on o.id = m.op_id "
                     f"where e.task_id = ? and e.id > ? and e.action in ({','.join('?' * len(CHANGES))}) and coalesce(o.replica, '') != ? order by e.id desc limit 1",
                     (tid.upper(), int(op.get("base") or 0), *CHANGES, replica)).fetchone()
    return f"{e['agent']} changed {tid} at {e['at']} ({e['action']}: {(e['reason'] or '')[:300]}), after this computer lost the connection" if e else ""


def apply(root: Path, replica: str, op: dict) -> dict:
    import door
    import plan_db
    import rules
    oid, kind, session = str(op.get("id") or ""), op.get("kind"), str(op.get("session") or "")[:140]
    if not re.fullmatch(r"[a-f0-9]{32}", oid):
        raise ValueError("op")
    made = [x for x in op.get("made") or [] if isinstance(x, str) and TEMP_ID.fullmatch(x)]
    late, at = bool(op.get("late")), min(str(op.get("at") or rules.now_iso())[:20], rules.now_iso())
    argv = [str(a) for a in op.get("argv") or []]
    if kind == "command" and (not argv or argv[0] not in door.COMMANDS | FROM_COMPUTER or argv[0] == "compare" and "--messages" not in argv):
        return {"id": oid, "code": 2, "out": "", "err": "refused: not a command for here\n"}

    def finish(conn, code: int, out: str, err: str) -> dict:
        conn.execute("update ops set state = 'done', code = ?, out = ?, err = ? where id = ?", (code, out[:KEEP_OUT], err[:KEEP_OUT], oid))
        return {"id": oid, "code": code, "out": out, "err": err}

    def pair(conn) -> None:
        """The ids given there and the ids given here, by what each thing is. By order alone, one thing that was here already would shift all the others."""
        real = [r[0] for r in conn.execute("select id from op_made where op_id = ? order by seq", (oid,))]
        conn.executemany("insert or ignore into aliases (old, new) values (?, ?)", pairs(conn, made, op.get("made_of"), real))

    def conflict(conn, why: str) -> dict:
        names = sorted(set(re.findall(r"\b[TR]-\d+\b", subject(argv).upper())) | set(made))
        conn.execute("insert into conflicts (op_id, replica, session, op, names, why, at) values (?, ?, ?, ?, ?, ?, ?)",
                     (oid, replica, session, json.dumps({"argv": argv, "commits": op.get("commits") or [], "dates": op.get("dates") or {}, "made": made, "made_of": op.get("made_of"), "tasks": str(op.get("tasks") or "")[:20000]}, ensure_ascii=False), json.dumps(names), why, at))
        return finish(conn, 9, "", f"not applied: {why}\n")

    with plan_db.open_db(root) as conn:
        with conn:
            had = conn.execute("select * from ops where id = ?", (oid,)).fetchone()
            argv = names_of(conn, argv)
            if kind == "request" and (m := re.match(r"\(the owner changed R-\d+, it now says\) ", str(op.get("text") or ""))):  # sent again as it was stored there; only our own words
                op = {**op, "text": names_of(conn, [m.group()])[0] + op["text"][m.end():]}
            if had:
                pair(conn)
                if had["state"] == "done":
                    return {"id": oid, "code": had["code"], "out": had["out"], "err": had["err"]}
                if conn.execute("select 1 from op_events where op_id = ? union select 1 from op_made where op_id = ?", (oid, oid)).fetchone():
                    return finish(conn, 0, "", "this was applied before the server stopped in the middle; look at the task to be sure\n")
            else:
                conn.execute("insert into ops (id, replica, session, what, at, state) values (?, ?, ?, ?, ?, 'started')", (oid, replica, session, argv[0] if argv else kind, at))
            if late and kind == "command":
                why = clash(conn, replica, op, argv, [subject(argv)] + made)
                if why:
                    return conflict(conn, why)
    env = {"MASTER_PLAN_OP": oid, "MASTER_PLAN_AT": at, "MASTER_PLAN_ROOT": str(root)}
    if isinstance(op.get("host"), list):
        env.update(PLAN_DB_HOST="1", PLAN_DB_CLOSERS=",".join(re.sub(r"[^A-Za-z0-9:._-]", "", str(x))[:60] for x in op["host"][:10]))
    if kind == "command":
        r = door.child("mp.py", ["--cwd", str(root), *argv], "", {**env, "MASTER_PLAN_BY": session, "MASTER_PLAN_SEEN_COMMITS": seen(op), "MASTER_PLAN_SEEN_DATES": dates(op), "MASTER_PLAN_SEEN_TASKS": str(op.get("tasks") or "")[:20000]})
    elif kind == "hook" and isinstance(op.get("event"), dict) and op["event"].get("hook_event_name") in door.EVENTS:
        event = {**op["event"], "cwd": str(root)}
        event.pop("transcript_path", None)
        r = door.child("hook.py", [], json.dumps(event, ensure_ascii=False), {**env, "MASTER_PLAN_TOOL_LINE": str(op.get("tool") or "")[:400],
                                                                             **({"MASTER_PLAN_CAPTURE": "off"} if op.get("automated") else {})})
        if r.stderr.strip():
            print(f"hook: {r.stderr.strip()[:300]}", file=sys.stderr, flush=True)
            if event["hook_event_name"] == "UserPromptSubmit":
                r.returncode = 1
    elif kind == "request":
        r = door.child("mp.py", ["--cwd", str(root), "take-message"], json.dumps({k: op.get(k) for k in ("text", "source", "key", "quoted")}, ensure_ascii=False), {**env, "MASTER_PLAN_BY": session})
    else:
        raise ValueError("op")
    with plan_db.open_db(root) as conn:
        with conn:
            if r.returncode == 0:
                pair(conn)
            elif late and kind == "command":
                return conflict(conn, " ".join((r.stderr or r.stdout).split())[:600] or "the server refused it")
            elif kind != "command":  # not stored: the other side keeps it and sends it again
                conn.execute("delete from ops where id = ?", (oid,))
                last = (r.stderr.strip() or "-").splitlines()[-1]
                print(f"door: a message was not stored: {last.split(':')[0][:120]}", file=sys.stderr, flush=True)  # the kind of error, never the words
                return {"id": oid, "code": 1, "out": "", "err": ""}
            return finish(conn, r.returncode, r.stdout, r.stderr)


def pairs(conn, made: list, what, real: list) -> list:
    if not isinstance(what, dict):  # a computer with an earlier version
        return list(zip(made, real))
    out, left = [], list(real)
    for old in made:
        w = what.get(old)
        new = next((r for r in left if r[0] == old[0] and marks(conn, r) == w), None)
        if not new and old.startswith("R"):  # stored before, by another way
            new = next((r[0] for r in conn.execute("select id, text_hash from requests order by rowid desc") if hashlib.sha256(str(r[1]).encode()).hexdigest() == w), None)
        if new:
            out.append((old, new))
            left = [r for r in left if r != new]
    return out


def dates(op: dict) -> str:
    given = op.get("dates") if isinstance(op.get("dates"), dict) else {}
    return ",".join(f"{c}={d}" for c, d in given.items() if re.fullmatch(r"[a-f0-9]{40,64}", str(c)) and re.fullmatch(r"[0-9TZ:-]{20}", str(d)))


def seen(op: dict) -> str:
    return ",".join(c for c in op.get("commits") or [] if isinstance(c, str) and re.fullmatch(r"[a-f0-9]{40,64}", c))


# ---------- conflicts ----------

def open_conflicts(conn, session: str | None = None) -> list[dict]:
    try:
        rows = conn.execute("select * from conflicts where state = 'open'" + (" and session = ?" if session is not None else "") + " order by id",
                            (session,) if session is not None else ()).fetchall()
    except sqlite3.OperationalError:
        return []
    return [{**dict(r), "id": f"C-{r['id']}", "op": json.loads(r["op"])} for r in rows]


def conflict_line(c: dict, n: int = 400) -> str:
    said = " ".join(shlex.quote(a) for a in c["op"]["argv"])
    return f"{c['id']}: {said[:n]} ({c['session']}, {c['at'][:16]}). Not applied: {c['why'][:n]}"


def cmd_conflict(args, root: Path) -> int:
    import plan_db
    import rules
    with plan_db.open_db(root) as conn:
        all_open = open_conflicts(conn)
        if not args.id:
            print("\n".join(conflict_line(c) for c in all_open) or "No conflicts.")
            return 0
        c = next((c for c in all_open if c["id"] == args.id.upper()), None)
        if not c:
            raise rules.Refused(f"refused: there is no open conflict {args.id}")
        if args.apply == args.drop or not rules.says_something(args.why):
            raise rules.Refused("refused: say --apply (do it now, on top of what is there) or --drop (leave what is there), with a real --why")
        first = next(x for x in all_open if x["replica"] == c["replica"] and set(json.loads(x["names"])) & set(json.loads(c["names"])))
        if args.apply and first["id"] != c["id"]:
            raise rules.Refused(f"refused: {first['id']} came before it on the same task; decide that one first")
        argv = names_of(conn, c["op"]["argv"])
        before = conn.execute("select coalesce(max(seq), 0) from op_made").fetchone()[0]
    out = ""
    if args.apply:
        os.environ.update(MASTER_PLAN_SEEN_COMMITS=seen(c["op"]), MASTER_PLAN_SEEN_DATES=dates(c["op"]), MASTER_PLAN_SEEN_TASKS=c["op"].get("tasks") or "")
        code, out = run_here(argv, root, c["session"])
        if code:
            return code
    with plan_db.open_db(root) as conn:
        with conn:
            if args.apply:
                real = [r[0] for r in conn.execute("select id from op_made where seq > ? and op_id = ? order by seq", (before, os.environ.get("MASTER_PLAN_OP", "")))]
                conn.executemany("insert or ignore into aliases (old, new) values (?, ?)", pairs(conn, c["op"].get("made") or [], c["op"].get("made_of"), real))
            conn.execute("update conflicts set state = ?, decided = ? where id = ?", ("applied" if args.apply else "dropped", f"{args.by}: {args.why}", int(c["id"][2:])))
            rules.event(conn, (json.loads(c["names"]) or ["-"])[0], "conflict", None, None, args.by, f"{c['id']} {'applied' if args.apply else 'dropped'}: {args.why}")
        plan_db.render_markdown(conn, root)
    print(json.dumps({"ok": True, "id": c["id"], "decided": "applied" if args.apply else "dropped", "answer": out.strip()[:2000]}, ensure_ascii=False))
    return 0


def cmd_take_message(args, root: Path) -> int:
    import plan_db
    import rules
    if not os.environ.get("MASTER_PLAN_OP"):  # only the program that brings what another computer kept calls this
        raise rules.Refused("refused: this is for the program itself. To write down a message you found, use `report`")
    p = json.loads(sys.stdin.read())
    with plan_db.open_db(root) as conn:
        with conn:
            r = rules.record_request(conn, str(p["text"]), os.environ.get("MASTER_PLAN_BY", ""), str(p.get("source") or "reported"), p.get("key"), quoted=bool(p.get("quoted")))
        plan_db.render_markdown(conn, root)
    print(json.dumps({"ok": True, "id": r["id"] if r else None}))
    return 0


# ---------- connecting a project ----------

def contents(conn) -> dict:
    """What must be the same on both sides after a move."""
    out = {}
    for t in ("tasks", "task_details", "deps", "requests", "request_tasks", "receipts", "part_answers", "approvals", "shown", "attempts", "comments", "plan_events"):
        rows = sorted(json.dumps([x for x in r], ensure_ascii=False, default=str) for r in conn.execute(f"select * from {t}"))
        out[t] = [len(rows), hashlib.sha256("\n".join(rows).encode()).hexdigest()]
    return out


def rows(conn) -> set:
    return {f"{t}:{json.dumps(list(r), ensure_ascii=False, default=str)}" for t in ("tasks", "task_details", "deps", "requests", "request_tasks", "receipts", "part_answers", "approvals", "shown", "attempts", "comments", "plan_events") for r in conn.execute(f"select * from {t}")}


def cmd_host(args, root: Path) -> int:
    """On the server: take a project in (its database on standard input) or put it aside. Never deletes a list."""
    import door
    import master_plan
    from rules import Refused
    if not NAME.fullmatch(args.name):
        raise Refused("refused: a project's name here is small letters, digits and -")
    with master_plan.change_config() as c:
        return host(args, c)


def host(args, c: dict) -> int:
    import door
    from rules import Refused
    known, keys, place = c.setdefault("channels", {}), c.setdefault("keys", {}), backup.home() / "projects" / args.name
    if args.join:
        if known.get(args.name) != str(place):
            raise Refused(f"refused: there is no project {args.name} here. Connected: {', '.join(sorted(k for k in known if not k.startswith('chan_'))) or 'none'}")
        import rules
        with closing(backup.reader((place / '.watchpost' / 'db.sqlite'), 15)) as conn:
            out = {"ok": True, "messages_only": rules.meta(conn, "messages_only") == "on", "first_commit": rules.meta(conn, "first_commit") or ""}
        if args.computer in keys and not keys[args.computer].get("computer"):
            raise Refused(f"refused: {args.computer} is a key for conversations, not for a computer")
        if args.computer not in keys or args.fresh_key:
            out["key"] = door.new_key(c, args.computer, (keys.get(args.computer) or {}).get("channels") or [])
            keys[args.computer]["computer"] = True
        keys[args.computer]["channels"] = sorted({*keys[args.computer]["channels"], *(k for k, r in known.items() if r == str(place))})
        quiet.hand_over(json.dumps(out))
        return 0
    if args.is_here:
        print(json.dumps({"here": args.name in known}))
        return 0
    if args.remove:
        if known.get(args.name) != str(place) or args.ticket and (c.get("tickets") or {}).get(args.name) != args.ticket:
            raise Refused(f"refused: there is no project {args.name} here" + (" from this move" if args.ticket else ""))
        gone = {k for k, r in known.items() if r == str(place)}
        c["channels"] = {k: r for k, r in known.items() if k not in gone}
        for k in keys.values():
            k["channels"] = [x for x in k["channels"] if x not in gone]
        aside = place.with_name(f"{args.name}.removed-{time.strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(2)}")
        place.rename(aside)
        print(json.dumps({"ok": True, "kept_as": str(aside)}))
        return 0
    names = [args.name, *args.channel]
    taken = [x for x in names if x in known]
    if place.exists() and not taken:  # cut off here before the project was written down; whatever it holds is kept aside
        place.rename(place.with_name(f"{args.name}.unfinished-{time.strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(2)}"))
    if taken:
        raise Refused(f"refused: {', '.join(taken) or args.name} is already connected here. Another computer comes to the same list with `join --name {args.name}`")
    absent = [k for k in args.open_to if k not in keys]
    if absent:
        raise Refused(f"refused: there is no key named {', '.join(absent)}")
    data = sys.stdin.buffer.read()
    place.mkdir(parents=True)
    try:
        db = place / ".watchpost" / "db.sqlite"
        db.parent.mkdir()
        db.write_bytes(data)
        if os.name != "nt":
            os.chmod(db, 0o600)
        with closing(sqlite3.connect(db)) as conn:
            import rules
            if conn.execute("pragma integrity_check").fetchone()[0] != "ok" or not rules.rules_on(conn):
                raise Refused("refused: this is not a whole list of a project that is on master-plan")
            what = contents(conn)
        import plan_db
        with plan_db.open_db(place) as conn:
            keep_tokens(conn, place)
            plan_db.render_markdown(conn, place)
    except Exception as e:
        shutil.rmtree(place)
        raise e if isinstance(e, Refused) else Refused(f"refused: the list did not arrive whole ({type(e).__name__})") from None
    for x in names:
        known[x] = str(place)
    if args.ticket:
        c.setdefault("tickets", {})[args.name] = args.ticket
    out: dict = {"ok": True, "contents": what}
    if args.computer in keys and not (args.fresh_key and keys[args.computer].get("computer")):
        if not keys[args.computer].get("computer"):
            raise Refused(f"refused: {args.computer} is a key for conversations, not for a computer")
    else:
        out["key"] = door.new_key(c, args.computer, (keys.get(args.computer) or {}).get("channels") or [])
        keys[args.computer]["computer"] = True
    for k in {args.computer, *args.open_to}:
        keys[k]["channels"] = sorted({*keys[k]["channels"], *names})
    quiet.hand_over(json.dumps(out))
    return 0


def ask_admin(admin: str, args: list, data: bytes = b"") -> dict:
    from rules import Refused
    try:
        r = subprocess.run([*shlex.split(admin), *args], input=data, capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        raise Refused(f"refused: the server could not be reached to connect the project ({type(e).__name__}). Nothing was changed.") from None
    if r.returncode:
        raise Refused(f"refused by the server: {r.stderr.decode(errors='replace').strip()[-400:]}. Nothing was changed here.")
    return json.loads(r.stdout)


def cmd_share(args, root: Path) -> int:
    """One step: the project is on master-plan, its list is on the server, this computer has the copy, and both are the same."""
    import master_plan
    import plan_db
    import rules
    import hook as h
    from rules import Refused
    os.environ.pop("MASTER_PLAN_LOCAL", None)  # this is the one that moves it
    c = master_plan.config()
    server = c.get("server") or {}
    url, admin = args.url or server.get("url"), args.admin or server.get("admin")
    if link(root):
        raise Refused("refused: this project is connected already")
    if not url or not admin or not (url.startswith("https://") or url.startswith("http://127.0.0.1:")):
        raise Refused("refused: the first project needs --url https://... and --admin \"<command that reaches the server's master-plan>\"")
    if not NAME.fullmatch(args.name):
        raise Refused("refused: a project's name is small letters, digits and -")
    project, was_on = root, master_plan.is_on(root)
    if args.messages_only and not master_plan.is_on(root):
        root = master_plan.start_messages(root)
    if not master_plan.is_on(root):
        code, _ = run_here(["start"], root, args.by or "")
        if code or not master_plan.is_on(root):
            raise Refused("refused: this project could not be turned on, so it was not connected")
    # Written down before the server is asked, so that a move that was cut off midway can be taken up again.
    with master_plan.change_config() as c:
        begun = c.setdefault("moving", {}).setdefault(str(root), {"name": args.name, "computer": server.get("computer") or f"computer-{secrets.token_hex(3)}", "ticket": secrets.token_hex(16)})
        again, begun["name"] = begun["name"], args.name
    computer, hosted = server.get("computer") or begun["computer"], False
    try:
        with contextlib.suppress(Refused):  # nothing there with this ticket: nothing was left over
            ask_admin(admin, ["host", again, "--remove", "--ticket", begun["ticket"]])
        with one_at_a_time(root, 60):
            with plan_db.open_db(root) as conn:  # nobody writes here until the list has moved
                h.drain(conn, root)  # what was saved aside moves with the list
                with conn:
                    rules.set_meta(conn, "first_commit", backup.first_commit(project))  # another computer that joins shows it is the same project
                backup.after_write(conn, root)
                kept = backup.folder(root) / f"before-share-{time.strftime('%Y%m%dT%H%M%S')}.sqlite"
                backup.copy(conn, kept)
                was, whole = contents(conn), rows(conn)
                got = ask_admin(admin, ["host", args.name, "--computer", computer, "--ticket", begun["ticket"], *([] if server.get("key") else ["--fresh-key"]), *(x for ch in args.channel for x in ("--channel", ch)), *(x for k in args.open_to for x in ("--open-to", k))],
                                kept.read_bytes())
                hosted = True
                if got["contents"] != was:
                    raise Refused("refused: the list on the server is not the same as here")
                key = got.get("key") or server.get("key")
                if not key:
                    raise Refused("refused: the server knows this computer, but its key is not here")
                with master_plan.change_config() as c:
                    c["server"] = {"url": url, "admin": admin, "computer": computer, "key": key}
                    c.setdefault("shared", {})[str(root)] = {"url": url, "key": key, "project": args.name, "replica": f"{computer}-{secrets.token_hex(4)}", "command": entry()}
                    (c.get("moving") or {}).pop(str(root), None)
                set_state(root, rev="", base=0, quiet_until=0, seq=0, gone=False)
            exchange(root, link(root), [], always=True)
            with plan_db.open_db(root) as conn:
                if not whole <= rows(conn):  # a message may have come in meanwhile; nothing that was here may be missing
                    raise Refused("refused: the list that came back is not the same")
    except BaseException as e:
        cut(root)
        if hosted:
            with contextlib.suppress(Refused):
                ask_admin(admin, ["host", args.name, "--remove"])
        raise Refused(f"{e} " + ("The project works only on this computer, as before." if was_on else "The project is on master-plan now, with its list only on this computer.")) from None if isinstance(e, (Refused, Unreachable)) else e
    print(json.dumps({"ok": True, "project": args.name, "tasks": was["tasks"][0], "messages": was["requests"][0], "copy_from_before": str(kept)}, ensure_ascii=False))
    return 0


def cmd_join(args, root: Path) -> int:
    """The second computer: the list that is on the server, with a whole copy here and a key of its own."""
    import master_plan
    import plan_db
    import rules
    from rules import Refused
    c = master_plan.config()
    server = c.get("server") or {}
    url, admin = args.url or server.get("url"), args.admin or server.get("admin")
    if link(root):
        raise Refused("refused: this project is connected already")
    if not url or not admin or not (url.startswith("https://") or url.startswith("http://127.0.0.1:")):
        raise Refused("refused: the first project on a computer needs --url https://... and --admin \"<command that reaches the server's master-plan>\"")
    if not NAME.fullmatch(args.name):
        raise Refused("refused: a project's name is small letters, digits and -")
    os.environ.pop("MASTER_PLAN_LOCAL", None)
    was_on, again, gone_from = master_plan.is_on(root), False, left(root)
    gone_from = gone_from if gone_from.get("name") == args.name else {}
    if was_on and not gone_from:  # a join that was cut off, and then somebody wrote here: that goes along, and nothing from before it
        cut_off = (master_plan.config().get("joining") or {}).get(str(root)) or {}
        gone_from = cut_off if cut_off.get("name") == args.name else {}
    if was_on:
        with plan_db.open_db(root) as conn:
            again = bool(loose(conn))  # a copy of that very list; what was written here since goes there (`took back`)
            n = [conn.execute(f"select count(*) from {t}").fetchone()[0] for t in ("tasks", "requests")]
        if any(n) and not again and not gone_from:
            raise Refused(f"refused: this folder has a list of its own ({n[0]} tasks, {n[1]} messages), and two lists are not joined into one. Turn it off here first (`off`), join, and add what is missing.")
    elif any((root / x).exists() for x in ("MASTER_PLAN.md", "docs/MASTER_PLAN.md")) and not master_plan.config().get("off"):
        raise Refused("refused: this folder has a MASTER_PLAN.md of its own. Show it to the owner; move it aside, join, and add what is missing.")
    computer = server.get("computer") or f"computer-{secrets.token_hex(3)}"
    got = ask_admin(admin, ["host", args.name, "--join", "--computer", computer, *([] if server.get("key") else ["--fresh-key"])])
    mine, project = backup.first_commit(root), root
    if got["first_commit"] and mine and got["first_commit"] != mine:
        raise Refused(f"refused: {args.name} on the server is another project than the one in this folder (their first commits differ). Nothing was changed here.")
    before, first = None, 0
    if not was_on or gone_from and not again:
        if backup.holds_a_list(old := root / ".watchpost" / "db.sqlite"):  # a list that was turned off here: it is kept, and nothing of it goes to the server
            before = old.with_name(f"db.before-join-{time.strftime('%Y%m%dT%H%M%S')}.sqlite")
            with closing(backup.reader(old, 15)) as c:
                backup.copy(c, before)
                first = (c.execute("select max(rowid) from requests").fetchone()[0] or 1) if c.execute("select 1 from sqlite_master where name = 'requests'").fetchone() else 1
        if not was_on:
            top = lambda c, t: c.execute(f"select coalesce(max(rowid), 0) from {t}").fetchone()[0] if c.execute("select 1 from sqlite_master where name = ?", (t,)).fetchone() else 0
            with closing(backup.reader(before, 15) if before else sqlite3.connect(":memory:")) as c:
                mark = {"name": args.name, "at": rules.now_iso(), "tasks": top(c, "tasks"), "requests": top(c, "requests"), "events": top(c, "plan_events")}
            with master_plan.change_config() as c:
                c.setdefault("joining", {})[str(root)] = mark
        if was_on:
            pass  # the list that is on here gives way to the shared one it came from
        elif got["messages_only"]:
            root = master_plan.start_messages(root)
        else:
            for x in ("MASTER_PLAN.md",):
                if (root / x).exists():
                    (root / x).rename(root / f"{x}.before-join-{time.strftime('%Y%m%dT%H%M%S')}")
            code, out = run_here(["start"], root, args.by or "")
            if code or not master_plan.is_on(root):
                raise Refused(f"refused: this project could not be turned on here, so it was not joined. {out.strip()[-300:]}")
    with master_plan.change_config() as c:
        key = got.get("key") or (c.get("server") or {}).get("key")
        c["server"] = {"url": url, "admin": admin, "computer": computer, "key": key}
        c.setdefault("shared", {})[str(root)] = {"url": url, "key": key, "project": args.name, "replica": f"{computer}-{secrets.token_hex(4)}", "command": entry()}
        if gone_from and before:
            c.setdefault("bring", {})[str(root)] = {"from": gone_from, "before": str(before), "by": args.by or "", "done": {}}
    set_state(root, rev="", base=0, quiet_until=0, seq=0, gone=False, **({} if again else {"first": first}))
    try:
        exchange(root, link(root), [], always=True)
    except BaseException as e:
        cut(root)
        with master_plan.change_config() as c:
            (c.get("bring") or {}).pop(str(root), None)
        raise Refused(f"{e} This computer did not join; run it again when the server answers.") from None if isinstance(e, Unreachable) else e
    try:
        came = bring(root)
    except Unreachable as e:
        came = {"note": f"{e}. The rest of what was written here while it was apart goes to the shared list with the next `sync`"}
    with master_plan.change_config() as c:
        for part in ("left", "joining"):
            (c.get(part) or {}).pop(str(root), None)
    with plan_db.open_db(root) as conn:
        n = [conn.execute(f"select count(*) from {t}").fetchone()[0] for t in ("tasks", "requests")]
    print(json.dumps({"ok": True, "project": args.name, "folder": str(project), "tasks": n[0], "messages": n[1],
                      **came,
                      **({"list_from_before": str(before), "note": "this folder had a list of its own from before. It is kept in that file and was not joined; tell the owner"} if before and not gone_from else {})}, ensure_ascii=False))
    return 0


def keep_tokens(conn, root: Path) -> None:
    """The list says who holds each task, but the holder's own token is kept in a file beside it, and that file does not travel with the list."""
    import master_plan
    for tid, holder, token in conn.execute("select task_id, holder, token from leases where holder is not null and token is not null").fetchall():
        if master_plan.saved_token(root, holder, tid) != token:
            master_plan.save_token(root, holder, tid, token)


def cut(root: Path) -> None:
    """This project's list lives here again: no link, no guard, nothing in line."""
    import master_plan
    import plan_db
    with master_plan.change_config() as c:
        (c.get("shared") or {}).pop(str(root), None)
    with plan_db.open_db(root) as conn:
        conn.create_function("master_plan_here", 0, lambda: 1)
        for r in conn.execute("select name from sqlite_master where type = 'trigger' and name like 'only_master_plan_%'").fetchall():
            conn.execute(f"drop trigger {r[0]}")
        conn.execute("drop table if exists outbox")
        keep_tokens(conn, root)


def reach(root: Path, l: dict) -> None:
    """Everything that waited here is on the server and the newest list is here, or Unreachable."""
    with one_at_a_time(root, 60), contextlib.suppress(NotHere):
        exchange(root, l, [], always=True)


def left(root: Path) -> dict:
    """The list on the server that this computer left; empty when it did not, or came back."""
    import master_plan
    return {} if link(root) else (master_plan.config().get("left") or {}).get(str(root)) or {}


def apart(root: Path) -> str:
    l = left(root)
    return (f"this computer left the shared list \"{l['name']}\" on {l['at'][:10]}. That list goes on on the server without it, and what is written here stays only here. "
            f"`join --name {l['name']}` goes back to it and brings along what was written here since") if l else ""


def to_bring(root: Path) -> dict:
    """What `join` still has to take to the shared list; it is written down before the first step, so a join that was cut off is finished later."""
    import master_plan
    return (master_plan.config().get("bring") or {}).get(str(root)) or {}


def bring(root: Path, by: str = "", seconds: float = 0) -> dict:
    """After coming back: the open tasks and the messages written here while it was apart go to the shared list, each under a new number there.
    What was done meanwhile to a task that was shared before is not repeated by itself: it is named, so that somebody does what is still right."""
    import master_plan
    todo = to_bring(root)
    if not todo:
        return {}
    since, before, by, end = todo["from"], Path(todo["before"]), by or todo.get("by") or "master-plan:join", time.monotonic() + seconds
    if not before.exists():
        with master_plan.change_config() as c:
            c["bring"].pop(str(root), None)
        return {"not_brought": f"{before} is gone, and with it what was written here while it was apart"}
    with closing(backup.reader(before, 15)) as c:
        c.row_factory = sqlite3.Row
        tasks = c.execute("select t.id, t.title, t.status, t.priority, coalesce(d.done_when, '') done_when, coalesce(d.details, '') details from tasks t left join task_details d on d.task_id = t.id "
                          "where t.rowid > ? order by t.rowid", (since["tasks"],)).fetchall()
        said = c.execute("select id, text, state, note from requests where rowid > ? and source in ('typed', 'reported') order by rowid", (since["requests"],)).fetchall()
        tied = c.execute("select request_id, task_id from request_tasks").fetchall()
        old = c.execute("select e.task_id, t.title, e.action, e.new_status, e.reason from plan_events e join tasks t on t.id = e.task_id where e.id > ? and t.rowid <= ? and e.action != 'doubt' order by e.id",
                        (since.get("events", 1 << 60), since["tasks"])).fetchall()
    done = dict(todo.get("done") or {})

    def once(i: str, argv: list) -> str:
        """Each thing under a name of its own: sent a second time after a cut, the server knows it."""
        if i not in done:
            got = to_server(root, argv, by, hashlib.sha256(f"{since['at']} {before.name} {i}".encode()).hexdigest()[:32])
            with master_plan.change_config() as c:
                c["bring"][str(root)]["done"] = {**(c["bring"][str(root)].get("done") or {}), i: got}
            done[i] = got
        return done[i]
    stay = []
    for x in tasks:
        if x["status"] in ("done", "dropped"):
            continue
        if seconds and time.monotonic() > end:
            return {"more": True}
        argv = ["task", x["title"], "--done-when", x["done_when"] or "as it was meant when it was written", "--priority", x["priority"] if x["priority"] in ("P0", "P1", "P2", "P3") else {"high": "P1", "low": "P3"}.get(x["priority"], "P2"), "--why", f"written on a computer that was apart from this list ({x['id']} there)"]
        once(x["id"], [*argv, *(["--details", x["details"]] if x["details"] else [])]) or stay.append(f"{x['id']} {x['title']}")
    for x in said:
        if seconds and time.monotonic() > end:
            return {"more": True}
        new = once(x["id"], ["report", "--message", "apart-" + hashlib.sha256((since["at"] + x["id"] + x["text"]).encode()).hexdigest()[:24], "--text", x["text"]])
        if not new:
            stay.append(f"{x['id']} {x['text'][:200]}")
        elif x["state"] not in ("new", "elsewhere"):  # it was settled there: it does not come back as something open
            ids = [done.get(t["task_id"]) or (t["task_id"] if t["task_id"] not in {y["id"] for y in tasks} else "") for t in tied if t["request_id"] == x["id"]]
            why = f"settled on a computer that was apart from this list: {(x['note'] or 'its task was done there')[:300]}"
            once(x["id"] + " settled", ["settle", new, *(y for i in ids if i for y in ("--link", i)), "--because", why] if any(ids) else ["settle", new, "--answered", why, "--because", why])
    with master_plan.change_config() as c:
        c["bring"].pop(str(root), None)
    out = {k: v for k, v in done.items() if v and " " not in k}
    changed = [f"{e['task_id']} {e['title'][:80]}: {e['action']}{' to ' + e['new_status'] if e['new_status'] else ''}{', ' + ' '.join(e['reason'].split())[:120] if e['reason'] else ''}" for e in old]
    return {**({"brought_along": out} if out else {}), **({"only_in_the_file": stay} if stay else {}),
            **({"changed_while_apart_and_NOT_taken_over": changed[-40:]} if changed else {}), "list_from_before": str(before),
            "note": " ".join(x for x in ("The open tasks and messages written here while it was apart are in the shared list now, under the new numbers in brought_along." if out else "",
                                         "These changes to shared tasks were made here meanwhile and are NOT in the shared list: look at each task and do again what is still right." if changed else "",
                                         "Tell the owner in one line." if out or changed or stay else "Nothing was written here while it was apart.") if x)}


def to_server(root: Path, argv: list, by: str, oid: str) -> str:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = command([*argv, "--by", by], root, link(root), by, oid)
    if code == 4:
        raise Unreachable(err.getvalue().strip()[-300:])
    if code:
        print(f"master-plan: not brought along: {err.getvalue().strip()[-300:]}", file=sys.stderr)
    try:
        return "" if code else str(json.loads(out.getvalue()).get("id") or "")
    except ValueError:
        return ""


def leave(root: Path) -> dict:
    """This computer goes on alone, with everything that was in the list. The list on the server stays for the others."""
    import master_plan
    import plan_db
    import rules
    l = link(root)
    with one_at_a_time(root, 60):
        try:
            exchange(root, l, [], always=True)
            note = f"the list stays on the server for the other computers and the cloud conversations; what is written here from now on does not go there. `join --name {l['project']}` connects again"
            with plan_db.open_db(root) as conn:
                mark = {"name": l["project"], "at": rules.now_iso(), **{t: conn.execute(f"select coalesce(max(rowid), 0) from {t}").fetchone()[0] for t in ("tasks", "requests")},
                        "events": conn.execute("select coalesce(max(id), 0) from plan_events").fetchone()[0]}
            with master_plan.change_config() as c:
                c.setdefault("left", {})[str(root)] = mark
        except NotHere:
            note = "it was not on the server any more; the copy here is a list of its own now"
        held = [" ".join(str(r.get("text") or "").split())[:200] for _, op in aside(root) for r in op.get("rows") or []]
        if held:
            note += f". Tell the owner: {len(held)} message(s) could not be stored on the server and are only in the list on this computer: " + "; ".join(f"\"{x}\"" for x in held)
        cut(root)
    return {"note": note}


REMOVE = ("delete {name} from the task server", "מחק את {name} משרת המשימות")


def cmd_take_list(args, root: Path) -> int:
    """The project's chat had a list of its own, with messages only. Its messages come into this one: a message that is in both stays one,
    a number stays where it is free here, and the name of a task becomes the task that has this name. What a program sent to that chat stays in the file."""
    import plan_db
    import rules
    from rules import Refused
    if link(root):
        raise Refused("refused: this list is on the server already. Bring the messages in before it moves there")
    if not Path(args.file).is_file():
        raise Refused(f"refused: there is no file {args.file}")
    with closing(sqlite3.connect(f"{Path(args.file).resolve().as_uri()}?mode=ro", uri=True)) as far, plan_db.open_db(root) as conn:
        far.row_factory = sqlite3.Row
        if rules.meta(far, "messages_only") != "on" or far.execute("select 1 from tasks").fetchone():
            raise Refused("refused: that is not a list with messages only")
        if not rules.rules_on(conn) or rules.meta(conn, "messages_only") == "on":
            raise Refused("refused: this project's tasks are not on master-plan")
        kept = backup.folder(root) / f"before-take-list-{time.strftime('%Y%m%dT%H%M%S')}.sqlite"
        backup.copy(conn, kept)
        top = max(c.execute("select coalesce(max(cast(substr(id, 3) as integer)), 0) from requests").fetchone()[0] for c in (far, conn))
        keys = dict(far.execute("select request_id, key from from_chat").fetchall())
        moved, joined, renamed, unknown = {}, [], {}, set()
        with conn:
            for r in far.execute("select * from requests where source != 'automated' order by at, id").fetchall():
                names = [x[0] for x in far.execute("select task_id from request_tasks where request_id = ?", (r["id"],))]
                tasks = {n: rules.by_key(conn, n) for n in names}
                unknown |= {n for n, t in tasks.items() if not t}
                here = conn.execute("select r.* from from_chat f join requests r on r.id = f.request_id where f.key = ?", (keys.get(r["id"]),)).fetchone() \
                    or conn.execute("select * from requests where text_hash = ? and at = ?", (r["text_hash"], r["at"])).fetchone()
                if here:
                    new, takes = here["id"], here["state"] == "new" and r["state"] != "new"
                    joined.append(new)
                    if takes:
                        conn.execute("update requests set state = ?, note = ?, closed_at = ? where id = ?", (r["state"], r["note"], r["closed_at"], new))
                else:
                    new, takes = r["id"], True
                    if conn.execute("select 1 from requests where id = ?", (new,)).fetchone():
                        top += 1
                        new = f"R-{top:03d}"
                    conn.execute("insert into requests (id, session, source, text, text_hash, at, state, note, closed_at) values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                 (new, r["session"], r["source"], r["text"], r["text_hash"], r["at"], r["state"], r["note"], r["closed_at"]))
                    if r["id"] in keys:
                        conn.execute("insert into from_chat (request_id, key) values (?, ?)", (new, keys[r["id"]]))
                moved[r["id"]] = new
                if takes and r["state"] == "linked":
                    conn.executemany("insert or ignore into request_tasks (request_id, task_id) values (?, ?)", [(new, t) for t in tasks.values() if t])
                    if not any(tasks.values()):
                        conn.execute("update requests set state = 'answered' where id = ?", (new,))
                if new != r["id"]:
                    renamed[r["id"]] = new
                    rules.event(conn, new, "moved", None, None, args.by, f"{r['id']} in the list of the project's chat" + (f": {r['state']}, {r['note']}"[:400] if here else ""))
                conn.executemany("insert or ignore into request_also (request_id, session, at, settled_at) values (?, ?, ?, ?)",
                                 [(new, *x) for x in far.execute("select session, at, settled_at from request_also where request_id = ?", (r["id"],)).fetchall()])
                conn.executemany("insert or ignore into no_number (request_id, why, form) values (?, ?, ?)", [(new, *x) for x in far.execute("select why, form from no_number where request_id = ?", (r["id"],)).fetchall()])
                conn.executemany("insert or ignore into link_checks (request_id, task_id, session, verdict, why, at) values (?, ?, ?, ?, ?, ?)",
                                 [(new, tasks.get(x[0]) or x[0], *x[1:]) for x in far.execute("select task_id, session, verdict, why, at from link_checks where request_id = ?", (r["id"],)).fetchall() if x[0] == "none" or tasks.get(x[0])])
                conn.executemany("insert into plan_events (task_id, action, old_status, new_status, agent, reason, at) values (?, ?, ?, ?, ?, ?, ?)",
                                 [(new, *x) for x in far.execute("select action, old_status, new_status, agent, reason, at from plan_events where task_id = ? order by id", (r["id"],)).fetchall()])
            conn.executemany("insert or ignore into aliases (old, new) values (?, ?)", [(a, b) for a, b in renamed.items() if not conn.execute("select 1 from requests where id = ?", (a,)).fetchone()])
            conn.executemany("insert or ignore into session_seen (session, at) values (?, ?)", [tuple(x) for x in far.execute("select session, at from session_seen").fetchall()])
            rules.set_meta(conn, "floor.R", str(max(top, int(rules.meta(conn, "floor.R") or 0))))
        plan_db.render_markdown(conn, root)
    print(json.dumps({"ok": True, "messages_there": len(moved), "were_here_already": len(joined), "came_in": len(moved) - len(joined), "another_number_now": len(renamed) - sum(1 for a in renamed if renamed[a] in joined),
                      "names_without_a_task": sorted(unknown), "copy_from_before": str(kept)}, ensure_ascii=False))
    return 0


def cmd_unshare(args, root: Path) -> int:
    import master_plan
    import plan_db
    import rules
    from rules import Refused
    l = link(root)
    os.environ.pop("MASTER_PLAN_LOCAL", None)
    if not l:
        with plan_db.open_db(root) as conn:
            left = loose(conn)
        if left:
            cut(root)
            print(json.dumps({"ok": True, "note": "this copy was not connected any more; it is a list of its own now"}))
            return 0
        raise Refused("refused: this project's list is only here")
    note, others, asked = "", 0, None
    if args.remove_from_server:
        try:
            with one_at_a_time(root, 60):
                learn(root, l, [args.request or ""])
        except Unreachable as e:
            raise Refused(f"refused: {e}. Nothing was changed; try again in a minute.") from None
        with plan_db.open_db(root) as conn:
            others = len({x[0].rsplit("-", 1)[0] for x in conn.execute("select name from replicas")} - {l["replica"].rsplit("-", 1)[0]})
            if not rules.by_hand(args.by):
                r = rules.owner_words(conn, args.request, None, "taking the list off the server")
                rules.fixed_words(r, l["project"], REMOVE, "taking the list off the server" + (f" ({others} other computer(s) were connected; for them it will be gone)" if others else ""))
                asked = r
    try:
        if not args.remove_from_server:
            note = leave(root)["note"]
        else:
            with one_at_a_time(root, 60):
                admin = (master_plan.config().get("server") or {}).get("admin") or "false"
                try:
                    exchange(root, l, [], always=True)
                    set_state(root, leaving=True)  # everything is here; from now on the server may let go of it
                    ask_admin(admin, ["host", l["project"], "--remove"])
                except Unreachable:
                    # Cut off the last time after the server let go of it: only then is what is here the newest.
                    if not state(root).get("leaving") or ask_admin(admin, ["host", l["project"], "--is-here"])["here"]:
                        raise
                cut(root)
                set_state(root, leaving=False)
            note = "the list was taken off the server; it is kept aside there" + (f". {others} other computer(s) were connected and are told now" if others else "")
    except Unreachable as e:
        raise Refused(f"refused: {e}. The newest state is on the server, so this waits for the connection.") from None
    with plan_db.open_db(root) as conn:
        n = conn.execute("select count(*) from tasks").fetchone()[0]
    if asked:
        print(f"Tell the owner in your answer: the list of {l['project']} was taken off the server, as they wrote (\"{' '.join(asked['text'].split())[:160]}\"). {note}", file=sys.stderr)
    print(json.dumps({"ok": True, "tasks": n, "note": note}, ensure_ascii=False))
    return 0


def cmd_sync(args, root: Path) -> int:
    import apart
    import master_plan
    apart.move()
    os.environ.pop("MASTER_PLAN_LOCAL", None)  # with --all it goes to other projects than the one it was started in, which may not be shared itself
    roots = [Path(r) for r in master_plan.config().get("shared") or {}] if args.all else [root]
    bad, out = 0, {}
    for r in roots:
        l = link(r)
        if not l:
            out[r.name] = "not shared"
            continue
        try:
            with one_at_a_time(r, 30):
                exchange(r, l, [], always=True)
            import plan_db
            came = bring(r)
            with plan_db.open_db(r) as conn:
                out[r.name] = {**came, "waiting": conn.execute("select count(*) from outbox").fetchone()[0], "conflicts": [c["id"] for c in open_conflicts(conn)]}
        except (Unreachable, OSError, sqlite3.Error) as e:
            bad, out[r.name] = 1, f"{e}; {count_waiting(r)} change(s) wait here"
    print(json.dumps({"ok": not bad, **out}, ensure_ascii=False))
    return bad


def add_commands(sub) -> None:
    p = sub.add_parser("conflict", help="Changes made without connection that someone else's change got ahead of: list them, or decide one")
    p.add_argument("id", nargs="?")
    p.add_argument("--apply", action="store_true", help="do it now, on top of what is there")
    p.add_argument("--drop", action="store_true", help="leave what is there")
    p.add_argument("--by", default="")
    p.add_argument("--why", default="")
    p.set_defaults(fn=cmd_conflict)

    p = sub.add_parser("take-message", help=argparse_hidden)
    p.set_defaults(fn=cmd_take_message)

    p = sub.add_parser("share", help="Move this project's list to the server and keep a whole copy here (one step)")
    p.add_argument("--name", required=True)
    p.add_argument("--url")
    p.add_argument("--admin", help="the command that reaches master-plan on the server, such as \"ssh host master-plan-admin\"; kept for the next project")
    p.add_argument("--channel", action="append", default=[], help="its claude.ai project (chan_...)")
    p.add_argument("--open-to", action="append", default=[], metavar="KEY", help="a key on the server that may use it too, such as the one of the cloud conversations")
    p.add_argument("--messages-only", action="store_true", help="a project that keeps its tasks where they are: only the owner's messages are recorded")
    p.add_argument("--by", default="")
    p.set_defaults(fn=cmd_share)

    p = sub.add_parser("join", help="On another computer: work on a project whose list is on the server already (one step)")
    p.add_argument("--name", required=True)
    p.add_argument("--url")
    p.add_argument("--admin", help="as in share; needed once on each computer")
    p.add_argument("--by", default="")
    p.set_defaults(fn=cmd_join)

    p = sub.add_parser("take-list", help="The project's chat had a list of its own, with messages only: bring its messages into this one, before this one moves to the server")
    p.add_argument("file", help="that list's db.sqlite, a copy nobody writes to")
    p.add_argument("--by", required=True)
    p.set_defaults(fn=cmd_take_list)
    p = sub.add_parser("unshare", help="This computer leaves the list on the server and goes on with its own copy; the others are not touched")
    p.add_argument("--remove-from-server", action="store_true", help="take the list off the server too, for everyone (the owner's own words)")
    p.add_argument("--request", help="the owner's message that says exactly: " + REMOVE[0].format(name="<its name there>"))
    p.add_argument("--by", default="")
    p.set_defaults(fn=cmd_unshare)

    p = sub.add_parser("sync", help="Send what waits here and fetch what is new")
    p.add_argument("--all", action="store_true", help="every shared project on this computer")
    p.set_defaults(fn=cmd_sync)

    p = sub.add_parser("host", help="On the server: take in a project's list from standard input")
    p.add_argument("name")
    p.add_argument("--computer", default="")
    p.add_argument("--channel", action="append", default=[])
    p.add_argument("--open-to", action="append", default=[])
    p.add_argument("--remove", action="store_true", help="disconnect it; its list is kept aside")
    p.add_argument("--ticket", help=argparse_hidden)
    p.add_argument("--fresh-key", action="store_true", help="this computer lost its key: make it a new one")
    p.add_argument("--join", action="store_true", help="another computer comes to a list that is here")
    p.add_argument("--is-here", action="store_true", help="only say if it is connected")
    p.set_defaults(fn=cmd_host)


argparse_hidden = "(used between a computer and the server)"
