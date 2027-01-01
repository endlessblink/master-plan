#!/usr/bin/env python3
"""plan-db: Standalone, zero-dependency per-project task DB CLI (pure Python stdlib).

Works 100% offline with or without Watchpost installed.
- One SQLite DB per project at <main-repo-root>/.watchpost/db.sqlite (WAL + flock).
- Auto-resolves the main repo root even from inside git worktrees.
- Validates status transitions, prevents double-claiming, logs every change with agent & reason.
- Leases (15.12.2026, reliable claiming): one holder per task, one identity per agent session (<tool>:<session-id>),
  a lease (default 30 min, `plan-db lease-seconds`) renewed with `touch`, and a token whose generation goes up on every
  new claim; every later write of the holder needs its current token. `next` claims the most important free task in one
  step. Leases work in markdown mode too (the lease here, the status in MASTER_PLAN.md). Exit codes: 0 ok, 1 not
  found, 2 refused (bad name or arguments), 3 held by someone else or your token is old, 5 none free.
- Auto-renders <main-repo-root>/MASTER_PLAN.md after every write while preserving any
  <!-- NOTES --> ... <!-- /NOTES --> freeform block at the top of the file.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager, ExitStack, suppress
from datetime import datetime, timezone, timedelta
from pathlib import Path

import backup
import failures
import importer
import rules

def lock_file(f, shared: bool = False) -> None:
    """Wait for the project's lock: without end on Linux and up to 60 s on Windows, or as long as MASTER_PLAN_LOCK_WAIT says (a hook has 20 s in all)."""
    given = os.environ.get("MASTER_PLAN_LOCK_WAIT")
    end = time.monotonic() + float(given) if given else time.monotonic() + 60 if os.name == "nt" else None
    while True:
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(1 << 30)  # one byte far past the end, so a reader of the file is never blocked
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | (fcntl.LOCK_NB if end else 0))
            return
        except OSError:
            if not end or time.monotonic() > end:
                raise RuntimeError("another process holds the task database") from None
            time.sleep(0.05)


def unlock_file(f) -> None:
    if os.name == "nt":
        import msvcrt
        f.seek(1 << 30)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)


VALID_STATUSES = ("open", "in_progress", "blocked", "done", "dropped")
NOTES_START = "<!-- NOTES -->"
NOTES_END = "<!-- /NOTES -->"

SCHEMA = """
create table if not exists tasks (
  id text primary key,
  title text not null,
  status text not null default 'open',
  priority text not null default 'normal',
  lane text not null default 'general',
  created_at text not null,
  updated_at text not null,
  closed_at text,
  archived_at text,
  archive_reason text,
  archive_status text,
  archive_disposition text
);
create table if not exists deps (
  task_id text not null,
  depends_on text not null,
  primary key (task_id, depends_on)
);
create table if not exists comments (
  id integer primary key autoincrement,
  task_id text not null,
  content text not null,
  created_at text not null
);
create table if not exists plan_meta (
  key text primary key,
  value text not null
);
create table if not exists claims (
  task_id text primary key,
  holder text not null,
  claimed_at text not null,
  seen_at text not null,
  note text not null default ''
);
create table if not exists plan_events (
  id integer primary key autoincrement,
  task_id text not null,
  action text not null,
  old_status text,
  new_status text,
  agent text not null,
  reason text not null,
  at text not null
);
"""


def now_iso() -> str:
    if os.environ.get("MASTER_PLAN_AT"):
        return os.environ["MASTER_PLAN_AT"]
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_root(cwd: str | None = None) -> Path:
    """Resolve the main git repository root even when called inside a worktree."""
    start = Path(cwd or os.getcwd()).resolve()
    try:
        common = subprocess.check_output(
            ["git", "-C", str(start), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
        ).strip()
        if common:
            p = Path(common)
            if p.name == ".git":
                return p.parent
            top = subprocess.run(["git", "-C", str(start), "rev-parse", "--path-format=absolute", "--show-toplevel"], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()
            return Path(top) if top else p.parent  # a submodule, or a repository whose .git is kept elsewhere
    except Exception:
        pass
    cur = start
    for cand in [cur, *cur.parents]:
        if (cand / ".watchpost" / "db.sqlite").exists() or (cand / "MASTER_PLAN.md").exists():
            return cand
    return start


def guard_tests(root: Path) -> None:
    """A test run may only touch the folder it names (a test once wiped a live plan three times)."""
    allowed = os.environ.get("MASTER_PLAN_TEST_ROOT")
    if allowed and not root.resolve().is_relative_to(Path(allowed).resolve()):
        raise RuntimeError(f"a test tried to open {root}, outside {allowed}")


@contextmanager
def open_db(root: Path):
    guard_tests(root)
    canonical = canonical_binding(root)
    wp_dir = root / ".watchpost"
    wp_dir.mkdir(parents=True, exist_ok=True)
    lock_path = wp_dir / "db.lock"
    db_path = wp_dir / "db.sqlite"
    with lock_path.open("a+") as lf:
        lock_file(lf)
        back = None
        why = "" if canonical else backup.unusable(db_path)
        if why and str(root) in (master_plan.config().get("off") or []):
            raise rules.Refused("refused: the owner turned master-plan off here; `start` brings the list back")
        if why and not backup.has_own(root) and master_plan.was_on(root) and not shared.link(root):
            raise sqlite3.DatabaseError(f"the task database is {why}, and there is no copy of it")
        if why and backup.has_own(root):
            back = backup.restore(root)  # the folder was cleaned, or the file broke: the tasks come back by themselves
            shared.set_state(root, rev="")  # a copy of the server's list is fetched whole the next time
            print(f"plan-db: the task database was {why}; restored {back['tasks']} tasks and {back['messages']} messages from {back['from']}", file=sys.stderr)
        conn = sqlite3.connect(str(db_path), timeout=15.0)
        conn.create_function("id_order", 1, id_order)
        conn.row_factory = sqlite3.Row
        conn.execute("pragma journal_mode=WAL")
        conn.execute("pragma busy_timeout=10000")
        if not canonical:
            conn.executescript(SCHEMA)
        conn.executescript(LEASE_SCHEMA)
        if canonical:
            conn.execute('CREATE TABLE IF NOT EXISTS canonical_lease_scopes (task_id TEXT PRIMARY KEY, scope_sha256 TEXT NOT NULL, scope_revision INTEGER NOT NULL)')
        else:
            migrate_claims(conn)
            if rules.rules_on(conn):
                rules.ensure(conn)
                shared.on_open(conn, root)
                master_plan.stands_here(conn, root)
        if back:
            with conn:
                rules.event(conn, "-", "restore", None, None, "master-plan", f"database was {why}; {back['tasks']} tasks from {back['from']}")
                rules.set_meta(conn, "restored", f"{rules.now_iso()} The task list on this computer was {why} and came back from the copy: {back['tasks']} tasks and {back['messages']} messages. What was there is kept beside it.")
        changes = conn.total_changes
        try:
            yield conn
            if not canonical and conn.total_changes != changes and rules.on(conn, "backup"):
                try:
                    backup.after_write(conn, root)
                except (OSError, sqlite3.Error) as e:  # the write itself is saved; say that the copy is not
                    if os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SANDBOX"):  # its sandbox does not let it; the hook, which runs outside, copies at the next step
                        return
                    print(f"plan-db: WARNING, the backup copy failed: {e}", file=sys.stderr)
        finally:
            conn.close()
            unlock_file(lf)


def set_damaged_aside(root: Path) -> bool:
    """A list that is damaged in the middle opens well and breaks later. When there is a whole copy, the damaged file is moved aside, and
    `open_db` brings the copy back and says so."""
    db = root / ".watchpost" / "db.sqlite"
    with (root / ".watchpost" / "db.lock").open("a+") as lf:
        lock_file(lf)
        try:
            with suppress(sqlite3.Error, OSError):
                backup.count(db)
                return False  # whole again: somebody else repaired it
            with suppress(sqlite3.Error, OSError):
                if not backup.has_own(root) or backup.count(backup.folder(root) / "latest.sqlite") < 0:
                    return False
                stamp = time.strftime("%Y%m%dT%H%M%S")
                for end in ("", "-wal", "-shm"):
                    f = db.with_name(db.name + end)
                    if f.exists():
                        f.rename(db.with_name(f"db.damaged-{stamp}.sqlite{end}"))
                return True
            return False
        finally:
            unlock_file(lf)


def is_db_first(conn: sqlite3.Connection) -> bool:
    if os.environ.get('PLAN_DB_CANONICAL_ROOT') and os.environ.get('PLAN_DB_CANONICAL_DB'):
        return False
    row = conn.execute("select value from plan_meta where key = 'mode'").fetchone()
    return bool(row and row["value"] == "db_first")


def id_order(tid: str) -> str:
    return re.sub(r"\d+", lambda m: m.group().zfill(12), str(tid))  # T-999 comes before T-1000


def by_priority(conn) -> str:
    """The order of importance in SQL, with P0 before every other high one."""
    first = "case when exists (select 1 from task_details x where x.task_id = tasks.id and x.priority_raw = 'P0') then 0 else 1 end" if rules.rules_on(conn) else "1"
    return f"case when {by_tool(conn)} then 10 else 0 end + case priority when 'high' then {first} when 'normal' then 2 else 3 end"


def tools(conn) -> list:
    """The tools that open tasks by themselves in this list (`tools`): a name (`assembly-line`), or the beginning of the key they give (`key:unstable-`)."""
    row = conn.execute("select value from plan_meta where key = 'tools'").fetchone()
    return json.loads(row["value"]) if row else []


def by_tool(conn) -> str:
    """In SQL: a tool opened this task by itself, and no message of the owner is linked to it. It comes after every other task, whatever priority the tool gave it."""
    q = lambda x: "'" + x.replace("'", "''") + "'"
    who = [f"substr(coalesce(e.reason, ''), 1, {len(x)}) = {q(x)}" if x.startswith("key:") else f"e.agent = {q(x)} or substr(e.agent, 1, {len(x) + 1}) = {q(x + ':')}" for x in [*tools(conn), failures.BY]]
    asked = " and not exists (select 1 from request_tasks l join requests r on r.id = l.request_id where l.task_id = tasks.id and r.source in ('typed', 'reported'))" if rules.rules_on(conn) else ""
    return f"(tasks.id in (select e.task_id from plan_events e where e.action = 'add' and ({' or '.join(who)})){asked})"  # read once, not once for each task


def next_id(conn: sqlite3.Connection, prefix: str = "T") -> str:
    if os.environ.get("MASTER_PLAN_OFFLINE"):
        return shared.temp_id(prefix)
    nums = []
    for r in conn.execute("select id from tasks"):
        m = re.match(rf"^{re.escape(prefix)}-(\d+)$", str(r["id"]))
        if m:
            nums.append(int(m.group(1)))
    return f"{prefix}-{max([*nums, int(rules.meta(conn, f'floor.{prefix}') or 0)]) + 1:03d}"


def parse_iso(ts: str) -> datetime:
    """Times written here are %Y-%m-%dT%H:%M:%SZ; other writers may use a space or fractions. Unreadable = now."""
    try:
        return datetime.strptime(str(ts)[:19].replace(" ", "T"), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return datetime.now(timezone.utc)


# ---------- leases (15.12.2026, watchpost-reliable-claiming) ----------
# One claims store per project, whatever holds the task text: the `leases` table of <root>/.watchpost/db.sqlite,
# written only under the project's flock. A claim is a lease: a holder (one identity per agent session,
# "<tool>:<session-id>"), an expiry (default 30 min, per project), and a token "<generation>.<random>". The generation
# goes up on every new claim of the task and never goes down, so a holder that comes back after its lease was taken
# (a zombie) presents an old token and every write it tries is refused. Watchpost's own writes never take a hold.

DEFAULT_LEASE_SECONDS = 1800.0
LONGEST_WAIT = 360  # minutes a task can be kept by one that only waits for something
IDENT_RE = re.compile(r"^([a-z][a-z0-9-]{1,30}):([A-Za-z0-9][A-Za-z0-9._-]{3,99})$")
GENERIC_NAMES = {"", "watchpost-api", "watchpost", "claude", "claude-code", "codex", "gpt", "agent", "unknown", "plan-db",
                 "ai", "bot", "assistant", "openai", "anthropic", "session", "default", "anonymous", "user"}
# Who may close (done/dropped) a task another identity holds. Nobody by default: a name anyone can type is not proof.
# A host application that closes tasks itself (after a release, say) lists its names in PLAN_DB_CLOSERS, comma separated.
CLOSERS = {x.strip().casefold() for x in os.environ.get("PLAN_DB_CLOSERS", "").split(",") if x.strip()}
EXIT_HELD = 3       # held by someone else, or your token is no longer the current one
EXIT_NONE_FREE = 5  # `next` found no free task

LEASE_SCHEMA = """
create table if not exists leases (
  task_id text primary key,
  holder text,
  display text not null default '',
  token text,
  generation integer not null default 0,
  claimed_at real,
  seen_at real,
  expires_at real,
  note text not null default '',
  released_at real,
  reserved_for text,
  wanted_reason text
);
create table if not exists plan_events (
  id integer primary key autoincrement,
  task_id text not null,
  action text not null,
  old_status text,
  new_status text,
  agent text not null,
  reason text not null,
  at text not null
);
create table if not exists plan_meta (
  key text primary key,
  value text not null
);
"""


def now_s() -> float:
    return time.time()


def iso_of(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if ts else None


def identity_problem(by: str | None) -> str | None:
    """None when `by` names one agent session; else why not (the message the agent sees)."""
    b = (by or "").strip()
    if b.casefold() in GENERIC_NAMES:
        return (f"refused: '{b or '(no name)'}' is not one agent session. Claim as <tool>:<session-id>, for example "
                "claude:$CLAUDE_CODE_SESSION_ID or codex:$CODEX_SESSION_ID (wp-task fills it in for you).")
    m = IDENT_RE.match(b)
    if not m:
        return (f"refused: '{b}' is not <tool>:<session-id> (tool: lower-case letters, session id: 4-100 letters, digits, . _ -), "
                "for example claude:01Bq7f3c.")
    if m.group(2).casefold() in GENERIC_NAMES:
        return f"refused: '{b}' has no real session id after the colon."
    return None


def is_closer(by: str | None) -> bool:
    b = (by or "").strip().casefold()
    return b in CLOSERS or any(b.startswith(c + ":") for c in CLOSERS if ":" not in c)


def same_agent(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and a.strip().casefold() == b.strip().casefold()


def lease_seconds(conn: sqlite3.Connection) -> float:
    for raw in (os.environ.get("PLAN_DB_LEASE_SECONDS"),
                (conn.execute("select value from plan_meta where key = 'lease_seconds'").fetchone() or {"value": None})["value"]):
        try:
            if raw not in (None, "") and float(raw) > 0:
                return float(raw)
        except ValueError:
            pass
    return DEFAULT_LEASE_SECONDS


STILL_ACTIVE_LEASES = 24  # with half an hour a lease: twelve hours without a renewal end a hold, however busy its conversation is with other things


def last_words(f: Path) -> float:
    """When something was last said or done in a conversation's file. The app touches the file when it closes the conversation: that is no sign of it."""
    try:
        with f.open("rb") as h:
            h.seek(max(0, f.stat().st_size - 262144))
            at = re.findall(rb'"timestamp": ?"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)', h.read())
        said = [datetime.strptime(a.decode(), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp() for a in at]
        return max([x for x in said if x <= time.time() + 60] or [f.stat().st_mtime])
    except (OSError, ValueError):
        return 0.0


AWAKE = 2 * 3600  # seconds back that a computer tells of its conversations


def print_of(holder: str) -> str:
    """A conversation's fingerprint: who has its name can recognize it, and the name cannot be read from it."""
    return hashlib.sha256(holder.casefold().encode()).hexdigest()[:24]


def awake_here() -> dict:
    """The conversations of this computer that said or did something lately: fingerprint, and how many seconds ago."""
    now, out = time.time(), {}
    for f in (Path.home() / ".claude" / "projects").glob("*/*.jsonl"):
        try:
            if now - f.stat().st_mtime > AWAKE:
                continue
        except OSError:
            continue
        ago = now - last_words(f)
        if 0 <= ago <= AWAKE:
            out[print_of(f"claude:{f.stem}")] = round(ago)
    return dict(sorted(out.items(), key=lambda x: x[1])[:200])


def signs_file() -> Path:
    import backup
    return backup.home() / "awake.json"


def signs() -> dict:
    try:
        got = json.loads(signs_file().read_text(encoding="utf-8"))
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def keep_signs(said) -> None:
    """What a computer told of its conversations, kept for every list on this machine: a task is not always in the list of the folder its conversation stands in."""
    if not isinstance(said, dict) or not 0 < len(said) <= 200:
        return
    now, kept = time.time(), signs()
    for k, ago in said.items():
        if re.fullmatch(r"[0-9a-f]{24}", str(k)) and type(ago) is int and 0 <= ago <= AWAKE:
            kept[k] = max(kept.get(k, 0), round(now - ago))
    f = signs_file()
    new = f.with_suffix(f".{os.getpid()}-{threading.get_ident()}.new")
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        new.write_text(json.dumps({k: at for k, at in kept.items() if now - at < 30 * 86400}), encoding="utf-8")
        os.replace(new, f)
    except OSError:
        new.unlink(missing_ok=True)


def last_sign(conn: sqlite3.Connection, holder: str) -> float:
    """When the holder's conversation was last active: what it did in this list, its own file on this computer, and what another computer told of it. 0: no sign of it."""
    at = [0.0]
    for sql in ("select strftime('%s', max(at)) from session_seen where lower(session) = lower(?)", "select strftime('%s', max(at)) from plan_events where lower(agent) = lower(?)"):
        try:
            at.append(float(conn.execute(sql, (holder,)).fetchone()[0] or 0))
        except sqlite3.OperationalError:
            pass  # a list without the rules' tables
    tool, _, session = holder.partition(":")
    if tool.casefold() == "claude" and re.fullmatch(r"[0-9A-Za-z-]{8,}", session):
        for f in (Path.home() / ".claude" / "projects").glob(f"*/{session}.jsonl"):
            at.append(last_words(f))
        at.append(float(signs().get(print_of(holder), 0)))
    now = now_s()
    return max(a for a in at if a <= now + 60)  # a time in the future says nothing


def lease_of(conn: sqlite3.Connection, tid: str, now: float | None = None) -> dict | None:
    row = conn.execute("select * from leases where task_id = ?", (tid,)).fetchone()
    if not row:
        return None
    d = dict(row)
    now = now if now is not None else now_s()
    if d["holder"] and is_db_first(conn):
        # Another writer may change a status straight in the database (the factory, an old script): a task that is
        # not in progress there holds nothing.
        t = conn.execute("select status, archived_at from tasks where id = ?", (tid,)).fetchone()
        if t and (t["status"] != "in_progress" or t["archived_at"] is not None):
            d["holder"] = None
    if d["holder"]:
        ahead = (d["seen_at"] or 0) > now + 3600  # written while a clock was wrong: it says nothing
        d["state"] = "live" if (d["expires_at"] or 0) > now and not ahead else "expired"
        if d["state"] == "expired" and not ahead:
            secs = lease_seconds(conn)
            until = min(last_sign(conn, d["holder"]) + secs, (d["seen_at"] or 0) + STILL_ACTIVE_LEASES * secs)
            if until > now:  # it could not renew (Watchpost was down, a long step), but it is there and works
                d["state"], d["renewed_until"], d["expires_at"] = "live", d["expires_at"], until
        d["seconds_left"] = max(0, round((d["expires_at"] or 0) - now, 1))
        d["seen_ago_seconds"] = round(now - (d["seen_at"] or now), 1)
    else:
        d["state"] = "free"
    return d


def public_lease(l: dict | None) -> dict | None:
    if not l:
        return None
    out = {k: l.get(k) for k in ("holder", "display", "generation", "state", "seconds_left", "seen_ago_seconds", "note",
                                 "reserved_for", "wanted_reason")}
    out["expires_at"] = iso_of(l.get("expires_at"))
    out["seen_at"] = iso_of(l.get("seen_at"))
    out["claimed_at"] = iso_of(l.get("claimed_at"))
    return {k: v for k, v in out.items() if v not in (None, "")}


def log_event(conn, tid, action, old, new, agent, reason, ts):
    conn.execute(
        "insert into plan_events (task_id, action, old_status, new_status, agent, reason, at) values (?, ?, ?, ?, ?, ?, ?)",
        (tid, action, old, new, agent or "(none)", reason or "", ts),
    )


def last_note(conn: sqlite3.Connection, tid: str) -> str:
    l = lease_of(conn, tid)
    if l and l.get("note"):
        return l["note"]
    row = conn.execute(
        "select reason from plan_events where task_id = ? and action in ('release','handoff','take','note','unheld') "
        "order by id desc limit 1", (tid,)).fetchone()
    return row["reason"] if row else ""


def build_note(args) -> str:
    parts = []
    for label, val in (("branch", getattr(args, "branch", None)), ("worktree", getattr(args, "worktree", None)), ("PR", getattr(args, "pr", None)),
                       ("next", getattr(args, "next", None))):
        if val:
            parts.append(f"{label}: {val}")
    note = (getattr(args, "note", None) or "").strip()
    return " | ".join([x for x in [note, *parts] if x])


def issue_lease(conn, tid: str, by: str, display: str, now: float, note: str = "") -> dict:
    """A new claim: generation + 1 and a fresh token. The row is never deleted, so the generation only goes up."""
    old = conn.execute("select generation from leases where task_id = ?", (tid,)).fetchone()
    gen = (old["generation"] if old else 0) + 1
    token = f"{gen}.{secrets.token_hex(16)}"
    secs = lease_seconds(conn)
    conn.execute(
        "insert into leases (task_id, holder, display, token, generation, claimed_at, seen_at, expires_at, note, released_at, "
        "reserved_for, wanted_reason) values (?, ?, ?, ?, ?, ?, ?, ?, ?, null, null, null) on conflict(task_id) do update set "
        "holder = excluded.holder, display = excluded.display, token = excluded.token, generation = excluded.generation, "
        "claimed_at = excluded.claimed_at, seen_at = excluded.seen_at, expires_at = excluded.expires_at, note = excluded.note, "
        "released_at = null, reserved_for = null, wanted_reason = null",
        (tid, by, display or "", token, gen, now, now, now + secs, note or ""),
    )
    return {"token": token, "generation": gen, "expires_at": iso_of(now + secs), "lease_seconds": secs}


def free_lease(conn, tid: str, now: float, reserved_for: str | None = None, wanted: str | None = None, note: str | None = None):
    conn.execute(
        "insert into leases (task_id, holder, token, generation, released_at, reserved_for, wanted_reason, note) "
        "values (?, null, null, 0, ?, ?, ?, ?) on conflict(task_id) do update set holder = null, token = null, "
        "released_at = excluded.released_at, reserved_for = excluded.reserved_for, wanted_reason = excluded.wanted_reason, "
        "note = coalesce(?, leases.note)",
        (tid, now, reserved_for, wanted, note or "", note),
    )


def token_problem(l: dict | None, by: str, token: str | None) -> str | None:
    """None when `by` holds the task with this exact token (a lease past its time still counts until someone takes it)."""
    if not l or not l.get("holder"):
        return "refused: nobody holds this task now (your lease ended or it was released); claim it again with next or claim"
    if not same_agent(l["holder"], by):
        return (f"refused: {l['holder']} holds it now (generation {l['generation']}); your lease was taken after it ran out. "
                "Stop working on it; write your note with `plan-db show` reading the last state, or take another task.")
    if not token:
        return f"refused: give your lease token (--token); you got it from claim/next (generation {l['generation']})"
    if token != l["token"]:
        try:
            gen = int(str(token).split(".", 1)[0])
        except ValueError:
            gen = "?"
        return f"refused: token of generation {gen} is not the current one ({l['generation']}); you no longer hold this task"
    return None


def refuse(payload: dict, message: str, code: int) -> int:
    print(json.dumps({"ok": False, **payload, "message": message}, ensure_ascii=False))
    print(message, file=sys.stderr)
    return code


def held_message(tid: str, l: dict) -> str:
    who = f"{l['holder']}{' (' + l['display'] + ')' if l.get('display') else ''}"
    if l.get("renewed_until"):
        return (f"refused: {tid} is held by {who} (generation {l['generation']}). It did not renew in time, but its conversation is still active. "
                f"Without another sign of it the task is free in {max(1, round(l['seconds_left'] / 60))} min. Take another task (next).")
    return (f"refused: {tid} is held by {who}, lease {l['seconds_left']:g}s left (generation {l['generation']}). "
            "Take another task (next), or ask the holder to hand it over.")


# ---------- the task list: the database, or the plan file (markdown mode) ----------

def canonical_binding(root: Path) -> str | None:
    """Only a server-owned pair enables canonical ownership; incomplete pairs never fall back."""
    bound, database = os.environ.get('PLAN_DB_CANONICAL_ROOT'), os.environ.get('PLAN_DB_CANONICAL_DB')
    if not bound and not database:
        return None
    if not bound or not database or Path(bound).resolve() != root.resolve():
        raise ValueError('Canonical ownership binding does not match this project')
    return database


def helpers_dir() -> Path:
    """Where the host application (Watchpost) keeps the readers it lends plan-db; by default, beside this file."""
    return Path(os.environ.get("PLAN_DB_HELPERS") or Path(os.path.realpath(__file__)).parent)


def canonical_snapshot(database: str) -> dict:
    helper = helpers_dir() / 'termfleet-plan-read'
    out = subprocess.run(['node', str(helper), database], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
    if out.returncode:
        raise ValueError(out.stderr.strip()[:400] or 'Canonical plan unavailable')
    return json.loads(out.stdout)

DONE_STATES = ("done", "dropped")
PRIO_BUCKET = {"high": 0, "p0": 0, "p1": 0, "critical": 0, "normal": 1, "medium": 1, "p2": 1, "low": 2, "p3": 2, "p4": 2}
BUCKET_NAME = {0: "high", 1: "normal", 2: "low"}
MD_STATUS = {"planned": "open", "in_progress": "in_progress", "paused": "blocked", "review": "review", "done": "done"}
TO_PLAN_FILE = {"open": "todo", "in_progress": "in-progress", "blocked": "paused", "done": "done", "dropped": "done"}


def id_key(tid: str):
    m = re.match(r"^(.*?)(\d+)([a-z]?)$", tid)
    return (m.group(1), int(m.group(2)), m.group(3)) if m else (tid, 0, "")


def plan_md_cmd() -> list[str] | None:
    given = os.environ.get("PLAN_MD_PATH")
    here = helpers_dir()
    for cand in ([given] if given else []) + [str(here / "plan-md"), str(Path.home() / ".watchpost" / "bin" / "plan-md")]:
        if cand and Path(cand).exists():
            return ["node", cand]
    return None


class Tasks:
    """Database mode: the tasks table. Markdown mode: MASTER_PLAN.md read with Watchpost's own board parser (plan-md),
    and a status written with Watchpost's own plan writer, or the project's own tool (plan_meta status_cmd)."""

    def __init__(self, conn, root: Path, readonly: bool = False):
        self.conn, self.root = conn, root
        self.readonly = readonly
        self.canonical = canonical_binding(root)
        self.db_mode = not self.canonical and is_db_first(conn)
        self._md = None
        self._canonical = None

    def _canonical_plan(self):
        if self._canonical is None:
            # 20.12: copying a 2 GB plan store to a temp folder on every context call took longer than Watchpost's
            # 60 s plan-db limit on a busy disk, so every claim said "Watchpost unreachable", and each killed call left its
            # copy behind (8 GB by evening). Context must never create files beside the store, so it reads in place only
            # when a live writer already keeps both WAL sidecars there (the reader opens it read-only, in one transaction:
            # a consistent snapshot that adds nothing); otherwise, and for a rollback journal, it keeps the old snapshot.
            db = Path(self.canonical)
            sidecars = [db.with_name(db.name + s) for s in ('-wal', '-shm')]
            if self.readonly and not (all(s.exists() for s in sidecars) and not db.with_name(db.name + '-journal').exists()):
                with context_snapshot(db) as snapshot:
                    source = canonical_snapshot(str(snapshot))
            else:
                source = canonical_snapshot(self.canonical)
            aliases = {}
            tasks = {}
            for t in source['tasks']:
                tid = t['sourceId']
                for alias in (tid, t['id']):
                    if alias in aliases and aliases[alias] != tid:
                        raise ValueError('Ambiguous canonical task alias')
                    aliases[alias] = tid
                tasks[tid] = {'id': tid, 'display_id': t['id'], 'title': t['title'], 'status': MD_STATUS.get(t['status'], t['status']),
                              'prio': PRIO_BUCKET.get(str(t['priority']).lower(), 1), 'lane': t['lane'],
                              'deps': t['deps'], 'updated': None, 'archived': t['status'] in ('done', 'superseded'),
                              'scope_sha256': t['scope_sha256'], 'scope_revision': t['scope_revision'],
                              'source_progress': t.get('progress', '')}
            self._canonical = (tasks, aliases)
        return self._canonical

    def scope_matches(self, t):
        if not self.canonical:
            return True
        scope = self.conn.execute('SELECT scope_sha256,scope_revision FROM canonical_lease_scopes WHERE task_id=?', (t['id'],)).fetchone()
        return bool(scope and scope['scope_sha256'] == t['scope_sha256'] and scope['scope_revision'] == t['scope_revision'])

    def bind_scope(self, t):
        if self.canonical:
            self.conn.execute('INSERT OR REPLACE INTO canonical_lease_scopes VALUES (?,?,?)', (t['id'], t['scope_sha256'], t['scope_revision']))

    def _cache_path(self) -> Path:
        return self.root / ".watchpost" / "plan-md-cache.json"

    def _stamp(self):
        st = (self.root / "MASTER_PLAN.md").stat()
        return [st.st_mtime_ns, st.st_size]

    def _save_cache(self):
        if self.readonly:
            return
        try:
            tmp = self._cache_path().with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps({"stamp": self._stamp(), "tasks": self._md}), encoding="utf-8")
            os.replace(tmp, self._cache_path())
        except OSError:
            pass

    def _plan(self) -> dict:
        if self._md is None and not self.readonly:
            # Reading a big plan takes a node start and a parse: kept per file version (time and size), under the flock.
            try:
                cached = json.loads(self._cache_path().read_text(encoding="utf-8"))
                if cached.get("stamp") == self._stamp():
                    self._md = cached["tasks"]
                    return self._md
            except (OSError, ValueError, KeyError):
                pass
        if self._md is None:
            cmd = plan_md_cmd()
            if not cmd:
                raise RuntimeError("markdown mode needs Watchpost's plan reader (plan-md) next to plan-db or in ~/.watchpost/bin")
            out = subprocess.run([*cmd, "tasks", str(self.root / "MASTER_PLAN.md")], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
            if out.returncode != 0:
                raise RuntimeError(f"could not read MASTER_PLAN.md: {out.stderr.strip()[:300]}")
            self._md = {}
            for t in json.loads(out.stdout):
                self._md[t["id"]] = {"id": t["id"], "title": t.get("title") or "", "status": MD_STATUS.get(t.get("status"), "open"),
                                     "prio": PRIO_BUCKET.get(str(t.get("priority") or "").lower(), 1), "lane": t.get("lane") or "",
                                     "deps": list(t.get("deps") or []), "updated": None, "archived": False}
            self._save_cache()
        return self._md

    def get(self, tid: str) -> dict | None:
        if self.canonical:
            tasks, aliases = self._canonical_plan()
            return tasks.get(aliases.get(tid))
        if not self.db_mode:
            return self._plan().get(tid)
        r = self.conn.execute("select * from tasks where id = ?", (tid,)).fetchone()
        if not r:
            return None
        deps = [d["depends_on"] for d in self.conn.execute("select depends_on from deps where task_id = ?", (tid,))]
        return {"id": r["id"], "title": r["title"], "status": r["status"], "prio": PRIO_BUCKET.get(str(r["priority"]).lower(), 1),
                "lane": r["lane"], "deps": deps, "updated": parse_iso(r["updated_at"]).timestamp() if r["updated_at"] else None,
                "archived": r["archived_at"] is not None}

    def all(self) -> list[dict]:
        if self.canonical:
            return list(self._canonical_plan()[0].values())
        if not self.db_mode:
            return list(self._plan().values())
        return [self.get(r["id"]) for r in self.conn.execute("select id from tasks where archived_at is null")]

    def dep_open(self, t: dict) -> bool:
        for d in t["deps"]:
            dt = self.get(d)
            if not dt or dt["status"] not in DONE_STATES:
                return True
        return False

    def set_status_db(self, tid: str, status: str, ts: str):
        """Database mode only, inside the caller's transaction."""
        if self.db_mode:
            closed = ts if status in DONE_STATES else None
            self.conn.execute("update tasks set status = ?, updated_at = ?, closed_at = ? where id = ?", (status, ts, closed, tid))

    def write_plan_file(self, tid: str, status: str) -> str | None:
        """Markdown mode, after the lease is saved: the plan file shows the status. None = written; else why not."""
        if self.canonical or self.db_mode:
            return None
        row = self.conn.execute("select value from plan_meta where key = 'status_cmd'").fetchone()
        board = TO_PLAN_FILE.get(status, status)
        if row:
            argv = [a.replace("{id}", tid).replace("{status}", board) for a in json.loads(row["value"])]
        else:
            cmd = plan_md_cmd()
            if not cmd:
                return "plan-md not found"
            argv = [*cmd, "set-status", str(self.root / "MASTER_PLAN.md"), tid, board]
        out = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, cwd=str(self.root))
        if out.returncode == 0 and not row:
            # The file now differs from the cache by this one status: keep the cache in step instead of reading it again.
            self._plan()
            if tid in self._md:
                self._md[tid]["status"] = status
                self._save_cache()
        return None if out.returncode == 0 else (out.stderr or out.stdout).strip()[:300]


def migrate_claims(conn: sqlite3.Connection) -> None:
    """Once per project: the old `claims` holds become leases. A hold by a real session keeps its holder (a lease
    from its last sign of life); a hold by Watchpost itself or by a shared name (watchpost-api, claude, ...) held
    nothing real, so the task stays in progress with no holder, logged (15.12, gap 2 and fix 9)."""
    if conn.execute("select 1 from plan_meta where key = 'leases_migrated'").fetchone():
        return
    has_claims = conn.execute("select 1 from sqlite_master where type = 'table' and name = 'claims'").fetchone()
    has_tasks = conn.execute("select 1 from sqlite_master where type = 'table' and name = 'tasks'").fetchone()
    ts, now = now_iso(), now_s()
    secs = lease_seconds(conn)
    with conn:
        if has_claims and has_tasks:
            for c in conn.execute("select c.* from claims c join tasks t on t.id = c.task_id "
                                  "where t.status = 'in_progress' and t.archived_at is null").fetchall():
                if conn.execute("select 1 from leases where task_id = ?", (c["task_id"],)).fetchone():
                    continue
                if identity_problem(c["holder"]) is None:
                    seen = parse_iso(c["seen_at"]).timestamp()
                    conn.execute("insert into leases (task_id, holder, token, generation, claimed_at, seen_at, expires_at, note) "
                                 "values (?, ?, ?, 1, ?, ?, ?, ?)",
                                 (c["task_id"], c["holder"], f"1.{secrets.token_hex(16)}", parse_iso(c["claimed_at"]).timestamp(),
                                  seen, seen + secs, c["note"] or ""))
                else:
                    free_lease(conn, c["task_id"], now, note=c["note"] or None)
                    log_event(conn, c["task_id"], "unheld", "in_progress", "in_progress", "plan-db",
                              f"in progress, no holder: the hold by '{c['holder']}' named no agent session "
                              f"(Watchpost's own write or a shared name); free to take after {secs:g}s without activity", ts)
            conn.execute("delete from claims")
        conn.execute("insert or ignore into plan_meta (key, value) values ('leases_migrated', ?)", (ts,))


def extract_notes(plan_path: Path) -> str:
    if not plan_path.exists():
        return ""
    text = backup.read_text(plan_path)
    m = re.search(rf"{re.escape(NOTES_START)}(.*?){re.escape(NOTES_END)}", text, re.S)
    return m.group(1).strip() if m else ""


def render_markdown(conn: sqlite3.Connection, root: Path) -> Path:
    """Write MASTER_PLAN.md. When the file cannot be written (an editor holds it, say), what was saved stays saved and the next write tries again."""
    try:
        return render(conn, root)
    except OSError as e:
        print(f"plan-db: WARNING, saved, but MASTER_PLAN.md could not be written now ({e.strerror or e}); it is written again with the next change", file=sys.stderr)
        return root / "MASTER_PLAN.md"


FILE_TASK = re.compile(r"^#{2,4}[ \t]+(?:~~)?([A-Z][A-Z0-9]*-\d+)(?:~~)?[ \t]*:[ \t]*(\S.*)$", re.M)  # we write no colon after an id: such a line is never ours

FILE_SECTION = re.compile(FILE_TASK.pattern + r"\n?(?:(?!#{1,4} ).*\n?)*", re.M)


def written_at(p: Path) -> str:
    """When we wrote this plan file, by its own line; empty when it is not one of ours."""
    try:
        m = re.search(r"^> Last rendered: (\S+)", backup.read_text(p)[:2000], re.M)
    except OSError:
        return ""
    return m.group(1) if m else ""


def put_file_back(conn: sqlite3.Connection, root: Path) -> bool:
    """Git took MASTER_PLAN.md away, or put an old one in its place (a folder that switched to a branch that still has the file, or
    took the commit that stops following it): what we wrote last takes its place, the owner's notes included. Only a file whose
    very text git has, and that is older than ours, is replaced: what somebody wrote in it is in no commit."""
    plan, last = root / "MASTER_PLAN.md", root / ".watchpost" / "last-render.md"
    if not rules.rules_on(conn) or not is_db_first(conn) or not written_at(last):
        return False
    at, before = written_at(plan), written_at(last.with_name("last-render.before.md"))
    if at and (not before or at >= before):  # as old as the one before: the writing was cut off, and what was edited in it still counts
        return False
    if plan.exists():
        blob = master_plan.git(root, "hash-object", "--", "MASTER_PLAN.md")
        if not blob or master_plan.git(root, "cat-file", "-t", blob) != "blob":
            return False
    tmp = plan.with_name(f"{plan.name}.{os.getpid()}.tmp")
    try:
        shutil.copyfile(last, tmp)
        backup.put(tmp, plan)
    except OSError:  # it is written again with the next change
        tmp.unlink(missing_ok=True)
        return False
    return True


def file_tasks(conn: sqlite3.Connection, root: Path) -> list[str]:
    """Tasks that another program added to the written MASTER_PLAN.md and not to the list. Only in a file that we (or plan-db) wrote:
    an old plan file that came back from git is no news. Returns the ids they have in the list."""
    try:
        text = backup.read_text(root / "MASTER_PLAN.md")
    except OSError:
        return []
    if "\n> Last rendered: " not in text[:2000] or not is_db_first(conn):
        return []
    text = re.sub(rf"{re.escape(NOTES_START)}.*?{re.escape(NOTES_END)}", "", text, flags=re.S)
    norm = lambda s: " ".join(s.replace("~~", "").split()).casefold()
    taken, ts = [], now_iso()
    for m in FILE_TASK.finditer(text):
        end = re.compile(r"^#{1,4} ", re.M).search(text, m.end())
        for t in master_plan.importer.parse(text[m.start():end.start() if end else len(text)]).tasks[:1]:
            said = f"it was only in MASTER_PLAN.md, as {m[1]}: {one_line(m[2], 200)}"
            if conn.execute("select 1 from plan_events where action = 'add' and agent = 'file' and reason = ?", (said,)).fetchone():
                continue
            row = conn.execute("select title from tasks where id = ?", (m[1],)).fetchone()
            if row and norm(row[0]) in (norm(t["title"]), norm(m[2])):
                continue
            tid = next_id(conn) if row else m[1]  # the other program counted the numbers in the file only
            with conn:
                status = "open" if t["status"] == "in_progress" else t["status"]  # nobody holds it here
                conn.execute("insert into tasks (id, title, status, priority, lane, created_at, updated_at, closed_at) values (?, ?, ?, ?, ?, ?, ?, ?)",
                             (tid, t["title"], status, master_plan.PRIORITY.get(t["priority"] or "", "normal"), t["lane"] or "general", ts, ts, ts if status in DONE_STATES else None))
                rules.set_details(conn, tid, details="\n".join(t["details"]).strip(), done_when=t["done_when"], priority_raw=t["priority"] or "")
                log_event(conn, tid, "add", None, status, "file", said, ts)
            taken.append(tid)
    return taken


def render(conn: sqlite3.Connection, root: Path) -> Path:
    plan_path = root / "MASTER_PLAN.md"
    ruled = rules.rules_on(conn)
    put_file_back(conn, root)
    if ruled and rules.on(conn, "file_tasks"):
        file_tasks(conn, root)
    last_path = root / ".watchpost" / "last-render.md"
    if ruled and rules.on(conn, "hand_edits"):
        with conn:
            taken = rules.on(conn, "file_tasks")  # what is a task of the list by now is no open question as well
            rules.take_hand_edits(conn, plan_path, last_path, (lambda x: comparable(FILE_SECTION.sub("", x))) if taken else comparable)
    notes = extract_notes(plan_path)
    rows = [
        dict(r)
        for r in conn.execute(
            "select * from tasks where archived_at is null order by "
            "case status when 'in_progress' then 0 when 'open' then 1 when 'blocked' then 2 when 'done' then 3 else 4 end, "
            f"{by_priority(conn)}, id_order(id)"
        )
    ]
    holders = {}
    for r in conn.execute("select task_id from leases where holder is not null"):
        l = lease_of(conn, r["task_id"])
        if not l["holder"]:  # its status was changed by another tool, so nobody holds it any more
            continue
        holders[r["task_id"]] = f"{l['holder']} ({'lease ran out' if l['state'] == 'expired' else str(int(l['seconds_left'] // 60)) + ' min left'})"

    by_status = {s: [r for r in rows if r["status"] == s] for s in VALID_STATUSES}
    asked = {r[0] for r in conn.execute("select task_id from approvals")} | {w["task_id"] for w in rules.waits_for_word(conn)} if ruled else set()  # these have a list of their own at the top
    waits_for_you = f"| Waiting for you: {len(asked)} " if asked else ""
    by_status["blocked"] = [r for r in by_status["blocked"] if r["id"] not in asked]
    out = [
        f"# MASTER PLAN — {root.name}",
        "",
        "> Written by master-plan after every change. Ask your agent to add or change a task; what you change here by hand is kept and shown to it." if ruled else
        "> Auto-generated from `.watchpost/db.sqlite` via `plan-db`. Do NOT edit task tables by hand — use `plan-db` (or Watchpost).",
        f"> Last rendered: {now_iso()} | Open: {len(by_status['open'])} | In Progress: {len(by_status['in_progress'])} {waits_for_you}| Blocked: {len(by_status['blocked'])} | Done: {len(by_status['done'])}",
        "",
        NOTES_START,
        notes if notes else "<!-- הערות חופשיות שלך כאן — האזור הזה לא נדרס לעולם -->",
        NOTES_END,
        "",
    ]

    PRIO_TAG = {"high": "P1", "normal": "P2", "low": "P3"}

    first = {r[0] for r in conn.execute("select task_id from task_details where priority_raw = 'P0'")} if ruled else set()
    tag = lambda it: "P0" if it["id"] in first and it["priority"] == "high" else PRIO_TAG.get(it["priority"], "P2")
    lane = lambda it: str(it["lane"]).replace("|", "\\|").replace("\n", " ")

    def section(title: str, items: list[dict], show_holder: bool = False):
        out.append(f"## {title} ({len(items)})")
        out.append("")
        if not items:
            out.append("_None_")
            out.append("")
            return
        if show_holder:
            out.append("| ID | Status | Task | Priority | Lane | Holder | Updated |")
            out.append("|---|---|---|---|---|---|---|")
            for it in items:
                ttl = str(it["title"]).replace("|", "\\|").replace("\n", " ")
                out.append(f"| {it['id']} | {it['status']} | {ttl} | {tag(it)} | {lane(it)} | {holders.get(it['id'], '')} | {it['updated_at'][:16]} |")
        else:
            out.append("| ID | Status | Task | Priority | Lane | Updated |")
            out.append("|---|---|---|---|---|---|")
            for it in items:
                ttl = str(it["title"]).replace("|", "\\|").replace("\n", " ")
                out.append(f"| {it['id']} | {it['status']} | {ttl} | {tag(it)} | {lane(it)} | {it['updated_at'][:16]} |")
        out.append("")

    if ruled:
        out += waiting_sections(conn)
    section("In Progress", by_status["in_progress"], show_holder=True)
    section("Open", by_status["open"])
    section("Blocked / Waiting", by_status["blocked"])
    section("Done / Live", by_status["done"])
    if by_status["dropped"]:
        section("Dropped", by_status["dropped"])

    if ruled:
        out += detail_section(conn, rows)
    text = "\n".join(out) + "\n"
    if ruled and last_path.exists():  # cut off between the two files, the plan is still the one before: not a hand edit
        shutil.copyfile(last_path, last_path.with_name("last-render.before.md"))
    for p in ([last_path] if ruled else []) + [plan_path]:
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        with tmp.open("w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        try:
            backup.put(tmp, p)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise
    return plan_path


def comparable(text: str) -> list[str]:
    """The lines a hand edit can change: without the free notes block and the render time."""
    text = re.sub(rf"{re.escape(NOTES_START)}.*?{re.escape(NOTES_END)}", "", text, flags=re.S)
    return [x.rstrip() for x in text.splitlines() if not x.startswith("> Last rendered:")]


def one_line(s: str, n: int = 160) -> str:
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def waiting_sections(conn: sqlite3.Connection) -> list[str]:
    out = []
    waits = conn.execute("select a.*, t.title from approvals a join tasks t on t.id = a.task_id order by a.asked_at").fetchall()
    if waits:
        out += [f"## Waiting for you ({len(waits)})", ""] + [f"- **{w['task_id']}** {one_line(w['title'])}. Try: {one_line(w['what_to_try'], 300)}" for w in waits] + [""]
    if rules.on(conn, "two_each") and (stand := rules.line(conn)):
        out += [f"## In line: you asked for it and nobody began ({len(stand)})", ""] + [f"- **{x['id']}** {one_line(x['title'])} ({rules.line_says(x)})" for x in stand] + [""]
    looks = rules.waits_for_word(conn)
    if looks:
        out += [f"## Designs that wait for your word ({len(looks)})", ""] + [f"- **{w['task_id']}** {one_line(w['title'])}. {one_line(w['what'], 200)}: {one_line(w['seen_at'], 300)}" for w in looks] + [""]
    merged = rules.waits_for_check(conn)
    if merged:
        out += [f"## Merged, waiting for a check ({len(merged)})", ""] + [f"- **{m['id']}** {one_line(m['title'])}: {m['url']} ({m['at'][:10]})" for m in merged] + [""]
    reqs = rules.open_requests(conn)
    if reqs:
        out += [f"## Your messages that are not a task yet ({len(reqs)})", ""] + [f"- **{r['id']}** ({r['at'][:16]}) {one_line(r['text'], 300)}" for r in reqs] + [""]
    if far := rules.elsewhere(conn):
        out += [f"## Written to another chat, no task or answer here yet ({len(far)})", ""] + [f"- **{r['id']}** ({r['at'][:16]}) {one_line(r['text'], 300)}" for r in far] + [""]
    links = [x for x in rules.unchecked_links(conn) if not x["asked"] and x["closed_at"] < (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")] if rules.on(conn, "second_look") else []
    if links:
        out += [f"## Links nobody else has read yet ({len(links)})", ""] + [f"- **{x['request']}** {one_line(x['text'], 160)} → **{x['task']}** {one_line(x['title'], 120)}" for x in links[:10]] + [""]
    seen = rules.unanswered_links(conn)
    if seen:
        out += [f"## Links that were looked at, but no answer was saved ({len(seen)})", ""] + [f"- {one_line(x, 600)}" for x in seen[:10]] + [""]
    return out


def detail_section(conn: sqlite3.Connection, rows: list[dict]) -> list[str]:
    out = []
    for r in rows:
        if r["status"] in DONE_STATES:
            continue
        d = rules.details(conn, r["id"])
        bits = []
        if d["parent"]:
            bits.append(f"- Part of: {d['parent']}")
        if d["due"]:
            bits.append(f"- Due: {d['due']}")
        deps = [x[0] for x in conn.execute("select depends_on from deps where task_id = ? order by 1", (r["id"],))]
        if deps:
            bits.append(f"- After: {', '.join(deps)}")
        if d["done_when"]:
            bits.append(f"- Done when: {one_line(d['done_when'], 600)}")
        for q in conn.execute("select r.id, r.text from request_tasks x join requests r on r.id = x.request_id where x.task_id = ?", (r["id"],)):
            bits.append(f"- You asked ({q['id']}): {one_line(q['text'], 300)}")
        if d["details"]:
            bits.append(f"- Notes: {one_line(d['details'], 600)}")
        if bits:
            out += [f"### {r['id']} {one_line(r['title'])}", *bits, ""]
    return (["## Details", ""] + out) if out else []


def parse_markdown_tasks(md_path: Path) -> list[dict]:
    """Parse tasks from either table-style MASTER_PLAN.md (like desk) or checklist-style markdown."""
    text = backup.read_text(md_path)
    sec = "general"
    status_for_sec = "open"
    items = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("## "):
            sec = line[3:].strip()
            low = sec.lower()
            if "live" in low or "done" in low or "completed" in low:
                status_for_sec = "done"
            elif "waiting" in low or "blocked" in low:
                status_for_sec = "blocked"
            elif "in progress" in low:
                status_for_sec = "in_progress"
            elif "dropped" in low:
                status_for_sec = "dropped"
            else:
                status_for_sec = "open"
            continue
        if line.startswith("| ") and not line.startswith("|---") and not re.match(r"^\|\s*(What|ID)\s*\|", line, re.I):
            cols = [c.strip() for c in line.split("|")[1:-1]]
            if not cols:
                continue
            # Skip already-rendered plan-db rows if re-importing
            if re.match(r"^[A-Z]+-\d+$", cols[0]) and len(cols) >= 2:
                tid, title = cols[0], cols[1]
                lane = cols[2] if len(cols) > 2 else sec[:32]
                detail = ""
            else:
                tid, title = None, cols[0]
                lane = sec[:32]
                detail = " | ".join(c for c in cols[1:] if c)
            if not title or title == "_None_":
                continue
            prio = "high" if "broken" in sec.lower() or "first" in sec.lower() else "normal"
            items.append({"id": tid, "title": title, "status": status_for_sec, "lane": lane, "priority": prio, "detail": detail})
        elif re.match(r"^[-*]\s+\[( |x|X)\]\s+", line):
            done = line[3].lower() == "x"
            title = re.sub(r"^[-*]\s+\[[ xX]\]\s+", "", line).strip()
            if title:
                items.append({"id": None, "title": title, "status": "done" if done else status_for_sec, "lane": sec[:32], "priority": "normal", "detail": ""})
    return items


def import_markdown(conn: sqlite3.Connection, md_path: Path, agent: str = "plan-db") -> int:
    if rules.rules_on(conn):
        return master_plan.import_plan(conn, md_path, agent)["imported"]
    parsed = parse_markdown_tasks(md_path)
    existing_titles = {r["title"].strip().casefold() for r in conn.execute("select title from tasks")}
    existing_ids = {r["id"] for r in conn.execute("select id from tasks")}
    ts = now_iso()
    added = 0
    with conn:
        for it in parsed:
            if it["id"] and it["id"] in existing_ids:
                continue
            if it["title"].strip().casefold() in existing_titles:
                continue
            tid = it["id"] or next_id(conn)
            existing_ids.add(tid)
            existing_titles.add(it["title"].strip().casefold())
            conn.execute(
                "insert into tasks (id, title, status, priority, lane, created_at, updated_at, closed_at) "
                "values (?, ?, ?, ?, ?, ?, ?, ?)",
                (tid, it["title"], it["status"], it["priority"], it["lane"], ts, ts, ts if it["status"] in ("done", "dropped") else None),
            )
            if it["detail"]:
                conn.execute(
                    "insert into comments (task_id, content, created_at) values (?, ?, ?)",
                    (tid, f"[{agent}] {it['detail'][:2000]}", ts),
                )
            conn.execute(
                "insert into plan_events (task_id, action, old_status, new_status, agent, reason, at) values (?, 'import', null, ?, ?, ?, ?)",
                (tid, it["status"], agent, f"Imported from {md_path.name}", ts),
            )
            added += 1
    return added


def cmd_init(args, root: Path) -> int:
    plan_path = root / (args.from_file or "MASTER_PLAN.md")
    backup = root / ".watchpost" / "MASTER_PLAN.pre-db.md"
    with open_db(root) as conn:
        with conn:
            conn.execute("insert into plan_meta (key, value) values ('mode', 'db_first') on conflict(key) do update set value='db_first'")
            conn.execute("insert into plan_meta (key, value) values ('initialized_at', ?) on conflict(key) do nothing", (now_iso(),))
        added = 0
        if plan_path.exists():
            if not backup.exists():
                shutil.copy2(plan_path, backup)
            added = import_markdown(conn, plan_path, agent=args.by)
        rendered = render_markdown(conn, root)
        total = conn.execute("select count(*) from tasks where archived_at is null").fetchone()[0]
    print(json.dumps({"ok": True, "root": str(root), "mode": "db_first", "imported": added, "total": total, "rendered": str(rendered)}, ensure_ascii=False))
    return 0


def cmd_leave_db_mode(args, root: Path) -> int:
    """Turn database mode off: MASTER_PLAN.md is the source again (the reverse of init, 15.12.2026).

    For a project whose plan file is written by its own tool. The database is backed up first and its rows are
    kept. MASTER_PLAN.md is not touched. `init` turns database mode back on, but it re-renders MASTER_PLAN.md in
    plan-db's format and imports only tasks with new titles, so copy the plan file first if it must survive.
    """
    if not args.why or not args.why.strip():
        print("refused: say why the plan file should own the tasks (--why)", file=sys.stderr)
        return 2
    db_path = root / ".watchpost" / "db.sqlite"
    if master_plan.is_on(root):
        print("refused: this project is on master-plan; `off` turns it off and gives back an ordinary MASTER_PLAN.md", file=sys.stderr)
        return 2
    if not db_path.exists() or plan_file_owns_tasks(root):
        print(f"refused: {root} is not in database mode", file=sys.stderr)
        return 2
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = root / ".watchpost" / f"db.sqlite.before-leave-db-mode-{stamp}"
    with open_db(root) as conn:
        conn.execute("vacuum into ?", (str(backup),))
        with conn:
            conn.execute("insert into plan_meta (key, value) values ('mode', 'plan_file') on conflict(key) do update set value='plan_file'")
            conn.execute("insert into plan_meta (key, value) values ('left_db_mode', ?) on conflict(key) do update set value=excluded.value",
                         (json.dumps({"at": now_iso(), "by": args.by, "why": args.why.strip(), "backup": str(backup)}, ensure_ascii=False),))
        kept = conn.execute("select count(*) from tasks").fetchone()[0]
    print(json.dumps({"ok": True, "root": str(root), "mode": "plan_file", "backup": str(backup), "tasks_kept": kept,
                      "undo": "plan-db init (re-renders MASTER_PLAN.md; copy it first)"}, ensure_ascii=False))
    return 0


def cmd_list(args, root: Path) -> int:
    with open_db(root) as conn:
        if args.status == "all":
            rows = conn.execute("select id, status, priority, lane, title from tasks where archived_at is null order by status, id_order(id)").fetchall()
        else:
            rows = conn.execute("select id, status, priority, lane, title from tasks where archived_at is null and status = ? order by id_order(id)", (args.status,)).fetchall()
        if args.json:
            print(json.dumps([dict(r) for r in rows], ensure_ascii=False, indent=2))
            return 0
        for r in rows:
            print(f"{r['id']}  [{r['status']:11s}]  ({r['lane']})  {r['title'][:90]}")
        print(f"Total: {len(rows)}")
    return 0


def cmd_add(args, root: Path) -> int:
    if args.status not in VALID_STATUSES:
        print(f"invalid status: {args.status}", file=sys.stderr)
        return 2
    ts = now_iso()
    with open_db(root) as conn:
        if rules.rules_on(conn) and args.status in ("done", "dropped"):
            raise rules.Refused(f"refused: a task does not start as {args.status}. Add it, then close it with `done` or `drop`, which say what was checked.")
        if not args.opener and (known := rules.opened_by(root)):
            args = argparse.Namespace(**{**vars(args), "opener": known[0].split("=", 1)[1], "opened_in": known[1].split("=", 1)[1], "program": "--program" in known})
        subject = rules.subject_of(conn, args.opened_in or "") if args.opener and args.program and rules.rules_on(conn) else ""
        if args.status == "open" and (tid := rules.same_attempt(conn, subject, now_s())):
            status = conn.execute("select status from tasks where id = ?", (tid,)).fetchone()[0]
            with conn:  # its key stands at the start of the line, so whoever looks by that key finds this task
                log_event(conn, tid, "add", status, status, args.by, f"{args.why} | another attempt at {subject}: {args.title.strip()}", ts)
                rules.keep_attempt(conn, tid, args, subject, conn.execute("select last_insert_rowid()").fetchone()[0], ts)
                conn.execute("update tasks set updated_at = ? where id = ?", (ts, tid))
            if is_db_first(conn):
                render_markdown(conn, root)
            print(json.dumps({"ok": True, "id": tid, "status": status, "joined": f"{tid} is the open task of the earlier attempts at {subject}; this attempt is a line in it"}, ensure_ascii=False))
            return 0
        waits = [d.strip() for d in args.depends_on.split(",") if d.strip()]
        if unknown := [d for d in waits if not conn.execute("select 1 from tasks where id = ?", (d,)).fetchone()]:
            raise rules.Refused(f"refused: no such task to wait for: {', '.join(unknown)}")
        if args.details.strip() and not rules.rules_on(conn):
            raise rules.Refused("refused: a task's text is kept in a project whose tasks Master Plan keeps")
        tid = next_id(conn)
        with conn:
            conn.execute(
                "insert into tasks (id, title, status, priority, lane, created_at, updated_at, closed_at) values (?, ?, ?, ?, ?, ?, ?, ?)",
                (tid, args.title.strip(), args.status, args.priority, args.lane, ts, ts, ts if args.status in ("done", "dropped") else None),
            )
            conn.execute(
                "insert into plan_events (task_id, action, old_status, new_status, agent, reason, at) values (?, 'add', null, ?, ?, ?, ?)",
                (tid, args.status, args.by, args.why, ts),
            )
            conn.executemany("insert or ignore into deps (task_id, depends_on) values (?, ?)", [(tid, d) for d in waits])
            if args.details.strip():
                rules.set_details(conn, tid, details=args.details.strip())
            if args.opener and rules.rules_on(conn):
                rules.keep_attempt(conn, tid, args, subject, conn.execute("select last_insert_rowid()").fetchone()[0], ts)
            if args.status == "in_progress":
                if identity_problem(args.by) is None:
                    issue_lease(conn, tid, args.by, "", now_s())
                else:
                    free_lease(conn, tid, now_s())
        if is_db_first(conn):
            render_markdown(conn, root)
    print(json.dumps({"ok": True, "id": tid, "status": args.status}, ensure_ascii=False))
    return 0


def cmd_merged(args, root: Path) -> int:
    """Merged pull requests and the tasks each one names, as `merged.py` reads them. The same one twice changes nothing."""
    new = []
    with open_db(root) as conn:
        if not rules.rules_on(conn):
            raise rules.Refused("refused: this works in a project whose tasks Master Plan keeps")
        with conn:
            if args.stop:
                rules.set_meta(conn, "merges_read", "")
            elif conn.execute("select ? < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-50 minutes')", (rules.meta(conn, "merges_read") or "",)).fetchone()[0]:
                rules.set_meta(conn, "merges_read", now_iso())  # the sign that it runs; once an hour, so that a quiet run writes nothing
            for p in json.loads(args.found):
                for tid in p["tasks"]:
                    t = conn.execute("select status from tasks where id = ? and status in ('open', 'in_progress', 'blocked')", (tid,)).fetchone()
                    if t and conn.execute("insert or ignore into merges (task_id, url, title, sha, at) values (?, ?, ?, ?, ?)", (tid, p["url"], p["title"][:200], p["sha"], p["at"])).rowcount:
                        log_event(conn, tid, "merged-before" if args.marks_only else "merged", None, None, args.by, f"{p['title'][:120]} {p['url']}", now_iso())
                        new.append(tid)
        if new and is_db_first(conn):
            render_markdown(conn, root)
    print(json.dumps({"ok": True, "new": new}, ensure_ascii=False))
    return 0


def cmd_attempts(args, root: Path) -> int:
    with open_db(root) as conn:
        if not rules.rules_on(conn):
            raise rules.Refused("refused: this works in a project whose tasks Master Plan keeps")
        if args.pattern and (args.pattern.count("{what}") != 1 or args.pattern.startswith("/") or "/{what}" not in f"/{args.pattern}" or not re.search(r"\{what\}(/|$)", args.pattern)):
            raise rules.Refused("refused: write the folder inside the project with {what} as the one part that names the subject, such as out/*/{what}/*")
        if args.apart:
            a = conn.execute("select * from attempts where id = ?", (args.apart,)).fetchone()
            first = a and conn.execute("select min(id) from attempts where task_id = ?", (a["task_id"],)).fetchone()[0]
            if not a or a["id"] == first:
                raise rules.Refused("refused: no such later attempt; `attempts --of T-…` lists them")
            tid, ts = next_id(conn), now_iso()
            with conn:
                conn.execute("insert into tasks (id, title, status, priority, lane, created_at, updated_at) select ?, ?, 'open', priority, lane, ?, ? from tasks where id = ?", (tid, a["title"], a["at"], ts, a["task_id"]))
                conn.execute("update plan_events set task_id = ?, old_status = null, new_status = 'open' where id = ?", (tid, a["event_id"]))
                conn.execute("update attempts set task_id = ? where id = ?", (tid, a["id"]))
                log_event(conn, a["task_id"], "note", None, None, args.by, f"the attempt \"{a['title']}\" is a task of its own now: {tid}. {args.why}", ts)
                log_event(conn, tid, "note", None, None, args.by, f"taken out of {a['task_id']}: {args.why}", ts)
            if is_db_first(conn):
                render_markdown(conn, root)
            print(json.dumps({"ok": True, "id": tid, "from": a["task_id"]}, ensure_ascii=False))
            return 0
        if args.pattern or args.none:
            with conn:
                rules.set_meta(conn, "attempts", args.pattern or "")
                rules.event(conn, "-", "attempts", None, None, args.by, f"a program's attempts are kept in one task by the folder {args.pattern}" if args.pattern else "each attempt of a program is a task of its own")
        rows = conn.execute("select * from attempts where task_id = ? order by id", (args.of,)).fetchall() if args.of else []
        print(json.dumps({"ok": True, "folder": rules.meta(conn, "attempts") or "", **({"attempts": [{k: r[k] for k in ("id", "title", "subject", "opener", "at")} for r in rows]} if args.of else {})}, ensure_ascii=False))
    return 0


def reserved_match(reserved: str | None, by: str) -> bool:
    if not reserved or reserved == "any":
        return True
    if ":" in reserved:
        return same_agent(reserved, by)
    return by.strip().casefold().startswith(reserved.strip().casefold() + ":")


def grant(conn, tasks: Tasks, t: dict, by: str, display: str, why: str, now: float, ts: str, l: dict | None, forced: bool = False):
    """The claim itself, inside the caller's flock: status in progress (database mode), a new lease, the events."""
    note = last_note(conn, t["id"])
    took = l if (l and l.get("holder") and not same_agent(l["holder"], by)) else None
    with conn:
        tasks.set_status_db(t["id"], "in_progress", ts)
        if took:
            how = ("forced: " + why) if forced and took["state"] == "live" else f"its lease ran out {round(now - (took['expires_at'] or now))}s ago"
            log_event(conn, t["id"], "take", t["status"], t['status'] if tasks.canonical else "in_progress", by,
                      f"took over from {took['holder']} (generation {took['generation']}, {how}); their last note: {took['note'] or note or '(none)'}", ts)
        if tasks.db_mode and rules.rules_on(conn) and rules.void(conn, t["id"], f"taken up again by {by}"):
            log_event(conn, t["id"], "receipt-void", t["status"], "in_progress", by, "work on it goes on, so the old proof and the question to the owner no longer count", ts)
        lease = issue_lease(conn, t["id"], by, display, now, note="")
        tasks.bind_scope(t)
        log_event(conn, t["id"], "claim", t["status"], t["status"] if tasks.canonical else "in_progress", by, f"{why} (generation {lease['generation']})", ts)
    if tasks.db_mode:
        rules.say_status(conn, "took", [t["id"]], by)
    if rules.rules_on(conn):
        master_plan.save_token(tasks.root, by, t["id"], lease["token"])
    problem = tasks.write_plan_file(t["id"], "in_progress") if t["status"] != "in_progress" else None
    out = {"ok": True, "id": t["id"], "title": t["title"], "status": t["status"] if tasks.canonical else "in_progress", "holder": by, **lease,
           "branch": f"task/{t['id'].lower()}-g{lease['generation']}", "worktree": f".worktrees/{t['id']}-g{lease['generation']}"}
    if tasks.canonical:
        out['aliases'] = [t['id'], t['display_id']]
    if took:
        out["took_from"] = took["holder"]
    if note:
        out["last_note"] = note
    if problem:
        out["plan_file_not_written"] = problem
    return out


def do_claim(conn, tasks: Tasks, tid: str, by: str, display: str, why: str, force: bool) -> tuple[int, dict | str]:
    problem = identity_problem(by)
    if problem:
        return 2, problem
    t = tasks.get(tid)
    if not t:
        return 1, f"task not found: {tid}"
    tid = t['id']
    if t["status"] in DONE_STATES or t.get('archived'):
        return 2, f"refused: {tid} is {t['status']}; there is nothing to claim"
    if tasks.canonical and tasks.dep_open(t):
        return 2, f"refused: {tid} has an unfinished dependency"
    if rules.rules_on(conn):
        try:
            rules.hold_for_word(conn, tid, "in_progress")
        except rules.Refused as e:
            return 2, str(e)
    now, ts = now_s(), now_iso()
    l = lease_of(conn, tid, now)
    if l and l.get("holder"):
        if same_agent(l["holder"], by) and tasks.scope_matches(t):  # same session, same scope
            secs = lease_seconds(conn)
            with conn:
                conn.execute("update leases set seen_at = ?, expires_at = ? where task_id = ?", (now, now + secs, tid))
            return 0, {"ok": True, "id": tid, "title": t["title"], "status": t["status"] if tasks.canonical else "in_progress", "holder": by, "token": l["token"],
                       "generation": l["generation"], "expires_at": iso_of(now + secs), "lease_seconds": secs, "already_yours": True,
                       **({'aliases': [t['id'], t['display_id']]} if tasks.canonical else {})}
        if l["state"] == "live" and not force and not same_agent(l['holder'], by):
            return EXIT_HELD, {"refused": "held", "id": tid, "holder": l["holder"], "seconds_left": l["seconds_left"],
                               "generation": l["generation"], "message": held_message(tid, l)}
    if l and not l.get("holder") and not reserved_match(l.get("reserved_for"), by) and not force \
            and now - (l.get("released_at") or 0) < lease_seconds(conn):
        return EXIT_HELD, {"refused": "reserved", "id": tid, "reserved_for": l["reserved_for"],
                           "message": f"refused: {tid} was handed to {l['reserved_for']}; it is free for others after the lease time"}
    if not force and tasks.db_mode and not tasks.canonical and (held := rules.full(conn, by)) and not rules.goes_first(conn, tid):
        return EXIT_HELD, rules.stays_in_line(conn, tid, by, held)
    return 0, grant(conn, tasks, t, by, display, why, now, ts, l, forced=force)


def finish(code: int, res) -> int:
    if code == 0:
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if isinstance(res, str):
        return refuse({}, res, code)
    msg = res.pop("message", "refused")
    return refuse(res, msg, code)


def cmd_claim(args, root: Path) -> int:
    with open_db(root) as conn:
        tasks = Tasks(conn, root)
        code, res = do_claim(conn, tasks, args.id, args.by, args.display, args.why, args.force)
        if code == 0 and tasks.db_mode:
            render_markdown(conn, root)
            if not res.get("already_yours") and rules.rules_on(conn):
                res = {**res, **rules.pack(conn, root, res["id"])}
    return finish(code, res)


def cmd_next(args, root: Path) -> int:
    problem = identity_problem(args.by)
    if problem:
        return refuse({}, problem, 2)
    with open_db(root) as conn:
        tasks = Tasks(conn, root)
        now, ts = now_s(), now_iso()
        secs = lease_seconds(conn)
        lane = (args.lane or "").strip().casefold()
        prio = (args.priority or "").strip().lower()
        prio = BUCKET_NAME.get(PRIO_BUCKET.get(prio, -1)) if prio else ""
        cands, start_clock = [], []
        for t in tasks.all():
            if tasks.canonical and t['status'] != 'open':
                continue  # Historical Working tasks may be owned through an older board.
            if t["archived"] or t["status"] not in ("open", "in_progress"):
                continue
            if lane and str(t["lane"]).casefold() != lane:
                continue
            if prio and BUCKET_NAME[t["prio"]] != prio:
                continue
            l = lease_of(conn, t["id"], now)
            if l and l.get("holder"):
                if l["state"] == "live":
                    continue
            else:
                if l and not reserved_match(l.get("reserved_for"), args.by) and now - (l.get("released_at") or 0) < secs:
                    continue
                if t["status"] == "in_progress":
                    # In progress with no holder (Watchpost's own write, a hand edit, an old shared-name hold):
                    # it is offered once nothing touched it for a lease time.
                    since = max(t["updated"] or 0, (l or {}).get("released_at") or 0)
                    if not since:
                        start_clock.append(t["id"])
                        continue
                    if now - since < secs:
                        continue
            if tasks.dep_open(t):
                continue
            cands.append((t, l))
        if start_clock:
            with conn:
                for tid in start_clock:
                    free_lease(conn, tid, now)
        first = {r[0] for r in conn.execute("select task_id from task_details where priority_raw = 'P0'")} if rules.rules_on(conn) else set()
        tooled = {x[0] for x in conn.execute(f"select id from tasks where {by_tool(conn)}")} if tasks.db_mode else set()
        broken = failures.failing(conn) if tasks.db_mode and rules.on(conn, "failures") else {}  # what worked and fails now comes before new work, also before what the owner asked for
        cands.sort(key=lambda c: (c[0]["id"] not in broken, c[0]["id"] in tooled, c[0]["prio"], 0 if c[0]["id"] in first and c[0]["prio"] == 0 else 1, 0 if (c[1] or {}).get("wanted_reason") else 1,
                                  0 if c[0]["status"] == "open" else 1, id_key(c[0]["id"])))
        if not cands:
            print(json.dumps({"ok": False, "none_free": True, "message": "none free: no open task without a holder, a block "
                              "or an open dependency" + (" in this lane" if lane else "")}, ensure_ascii=False))
            return EXIT_NONE_FREE
        if tasks.db_mode and not tasks.canonical and rules.on(conn, "two_each"):  # what belongs to somebody's work waits for them while they have room
            theirs = [rules.weight(conn, x)["subject"] for who, in conn.execute("select distinct holder from leases where holder is not null and lower(holder) != lower(?) and expires_at > ?", (args.by, now)).fetchall() if not rules.full(conn, who) for x in rules.in_hand(conn, who)]
            cands.sort(key=lambda c: (c[0]["id"] not in broken, c[0]["id"] in tooled, c[0]["prio"], any(rules.one_subject(rules.weight(conn, c[0]["id"])["subject"], s) for s in theirs), -rules.points(conn, c[0]["id"])))
            if held := rules.full(conn, args.by):
                if not (urgent := [c for c in cands if rules.goes_first(conn, c[0]["id"])]):
                    return finish(EXIT_HELD, rules.stays_in_line(conn, cands[0][0]["id"], args.by, held))
                cands = urgent
        t, l = cands[0]
        out = grant(conn, tasks, t, args.by, args.display, args.why or "next free task", now, ts, l)
        if tasks.db_mode:
            render_markdown(conn, root)
            if rules.rules_on(conn):
                out = {**out, **rules.pack(conn, root, out["id"])}
        if waiting := sum(c[0]["id"] in tooled for c in cands[1:]):
            out["opened_by_tools_waiting"] = waiting
    print(json.dumps(out, ensure_ascii=False))
    return 0


def refused_once(conn, tid: str, old, new, by: str, why: str, ts: str) -> None:
    """A tool that tries again every few seconds or minutes writes the same refusal once."""
    last = conn.execute("select action, agent, reason from plan_events where task_id = ? order by id desc limit 1", (tid,)).fetchone()
    if not last or tuple(last) != ("refused", by, why):
        with conn:
            log_event(conn, tid, "refused", old, new, by, why, ts)


def holder_write(args, root: Path, verb: str, fn) -> int:
    """touch / release / handoff: only the holder, with its current token."""
    problem = identity_problem(args.by)
    if problem:
        return refuse({}, problem, 2)
    with open_db(root) as conn:
        tasks = Tasks(conn, root)
        t = tasks.get(args.id)
        if not t:
            return refuse({}, f"task not found: {args.id}", 1)
        args.id = t['id']
        now, ts = now_s(), now_iso()
        l = lease_of(conn, args.id, now)
        tp = token_problem(l, args.by, args.token)
        if tasks.canonical and verb == 'touch' and (t.get('archived') or not tasks.scope_matches(t)):
            tp = 'refused: canonical task closed or its scope changed; claim the current scope again'
        if tp:
            refused_once(conn, args.id, t["status"], t["status"], args.by, f"{verb}: {tp}", ts)
            return refuse({"refused": "not_holder", "id": args.id, "holder": (l or {}).get("holder"),
                           "generation": (l or {}).get("generation")}, tp, EXIT_HELD)
        out, file_status = fn(conn, tasks, t, l, now, ts)
        if tasks.canonical and 'status' in out:
            out['status'] = t['status']
        problem = tasks.write_plan_file(args.id, file_status) if file_status else None
        if problem:
            out["plan_file_not_written"] = problem
        if tasks.db_mode:
            render_markdown(conn, root)
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_touch(args, root: Path) -> int:
    def fn(conn, tasks, t, l, now, ts):
        import rules
        note = build_note(args)
        secs = lease_seconds(conn)
        if args.wait and not note:
            raise rules.Refused("refused: `--for` keeps the task while you wait, so say in --note what you wait for")
        until = max(now + secs, now + min(args.wait, LONGEST_WAIT) * 60 if args.wait else min(l["expires_at"] or 0, now + LONGEST_WAIT * 60))
        secs = round(until - now)
        with conn:
            conn.execute("update leases set seen_at = ?, expires_at = ?, note = coalesce(?, note) where task_id = ?",
                         (now, until, note or None, args.id))
            if args.wait and tasks.db_mode and rules.rules_on(conn):
                rules.set_meta(conn, f"waits.{args.id}", iso_of(until))
            if note:
                log_event(conn, args.id, "note", t["status"], t["status"], args.by, note, ts)
        return {"ok": True, "id": args.id, "holder": l["holder"], "generation": l["generation"],
                "expires_at": iso_of(now + secs), "lease_seconds": secs}, None
    return holder_write(args, root, "touch", fn)


def cmd_release(args, root: Path) -> int:
    def fn(conn, tasks, t, l, now, ts):
        import rules
        note = build_note(args)
        if not args.to:
            if tasks.db_mode and rules.rules_on(conn) and os.environ.get("PLAN_DB_HOST") != "1" and rules.may_wait(conn, args.id, note):
                raise rules.Refused(f"refused: {args.id} was shown to the owner, merged or put in a pull request, so say what it waits for. Add `--to blocked` when the next step is the owner's "
                                   "(a yes, a pick, a try on their phone) or a check that runs by itself: it is then shown as waiting. Add `--to open` when another agent can go on now, with what to do first in the note")
            args.to = "open"
        with conn:
            tasks.set_status_db(args.id, args.to, ts)
            free_lease(conn, args.id, now, note=note)
            log_event(conn, args.id, "release", t["status"], t['status'] if tasks.canonical else args.to, args.by, f"released (generation {l['generation']}): {note}", ts)
            if tasks.db_mode:
                conn.execute("insert into comments (task_id, content, created_at) values (?, ?, ?)",
                             (args.id, f"[{args.by} released -> {args.to}] {note}", ts))
        return {"ok": True, "id": args.id, "status": args.to, "released_by": args.by, "note": note}, args.to
    return holder_write(args, root, "release", fn)


def cmd_handoff(args, root: Path) -> int:
    """Hand the task to another agent: a named session, any session of one tool (`--to codex`), or anyone (`--to any`),
    with the reason (stuck, quota, ...). The task goes back to open, first in `next`, with the note, so another agent,
    of any provider, picks it up where this one stopped (15.12: an agent stuck or out of tokens)."""
    to = (args.to or "any").strip()
    if to != "any" and ":" in to and identity_problem(to):
        return refuse({}, identity_problem(to), 2)

    def fn(conn, tasks, t, l, now, ts):
        note = build_note(args)
        reason = (args.reason or "handoff").strip()
        with conn:
            tasks.set_status_db(args.id, "open", ts)
            free_lease(conn, args.id, now, reserved_for=None if to == "any" else to, wanted=reason, note=note)
            log_event(conn, args.id, "handoff", t["status"], t['status'] if tasks.canonical else "open", args.by,
                      f"handed to {to} ({reason}, generation {l['generation']}): {note}", ts)
            if tasks.db_mode:
                conn.execute("insert into comments (task_id, content, created_at) values (?, ?, ?)",
                             (args.id, f"[{args.by} handed to {to}: {reason}] {note}", ts))
        return {"ok": True, "id": args.id, "status": "open", "from": args.by, "to": to, "reason": reason, "note": note}, "open"
    return holder_write(args, root, "hand over", fn)


def change_status(conn, tasks: Tasks, tid: str, new: str, by: str, token: str | None, why: str, force: bool = False,
                  proof: dict | None = None):
    """Every status change goes through here (plan-db status/done, Watchpost's status routes, the board).
    Returns (code, result, plan_file_status)."""
    t = tasks.get(tid)
    if not t:
        return 1, f"task not found: {tid}", None
    now, ts = now_s(), now_iso()
    l = lease_of(conn, tid, now)
    held = bool(l and l.get("holder"))
    ident = identity_problem(by) is None
    ruled = tasks.db_mode and rules.rules_on(conn)
    if ruled and t["status"] in DONE_STATES and new in DONE_STATES:
        return 2, f"refused: {tid} is already {t['status']}", None
    if ruled and t["status"] in DONE_STATES and new not in DONE_STATES and not rules.says_something(why):
        return 2, f"refused: reopening {tid} needs a real reason in --why", None
    mine = held and ident and same_agent(l["holder"], by)

    def refused(problem: str):
        with conn:
            log_event(conn, tid, "refused", t["status"], new, by, f"status {new}: {problem}", ts)
        return EXIT_HELD, {"refused": "held", "id": tid, "holder": l.get("holder"), "generation": l.get("generation"),
                           "seconds_left": l.get("seconds_left"), "message": problem}, None

    if new == "in_progress":
        if ident:
            code, res = do_claim(conn, tasks, tid, by, "", why, force)
            return code, res, None  # do_claim wrote the plan file
        if held and l["state"] == "live":
            return refused(held_message(tid, l) + " (a write with no agent session never takes or moves a hold)")
        with conn:
            tasks.set_status_db(tid, "in_progress", ts)
            free_lease(conn, tid, now)
            if held:
                log_event(conn, tid, "unheld", t["status"], "in_progress", by, f"{l['holder']}'s lease had run out", ts)
            log_event(conn, tid, "status", t["status"], "in_progress", by, why or "", ts)
        return 0, {"ok": True, "id": tid, "old": t["status"], "status": "in_progress", "holder": None}, "in_progress"

    if held:
        if mine:
            tp = token_problem(l, by, token)
            if tp:
                return refused(tp)
        elif is_closer(by) and new in DONE_STATES:
            pass  # logged below as an override
        elif ruled and new == "dropped" and (proof or {}).get("request") and conn.execute("select 1 from request_tasks where task_id = ?", (tid,)).fetchone():
            pass  # the owner cancels it, whoever works on it: their words are checked below, and the one who holds it is told
        elif new not in DONE_STATES and (l["state"] == "expired" or is_closer(by)):
            pass
        else:
            return refused(f"refused: {tid} is held by {l['holder']} (generation {l['generation']}); only its holder (with its "
                           "token) may " + ("close" if new in DONE_STATES else "move") + " it")
    proof = dict(proof or {})
    asked = None
    host = os.environ.get("PLAN_DB_HOST") == "1"  # through a host application, which has rules of its own for closing
    shown = ruled and (rules.on(conn, "proof") or rules.on(conn, "own_proof") and not host)
    if ruled and new == "done" and ident and rules.on(conn, "worker_hears"):
        with conn:
            news = rules.changed_for(conn, by)
        if news := [x for x in news if x.startswith(f"- {tid} ")]:
            return 2, "refused: this changed while you worked on it. Read it, do what is missing, and close it again:\n" + "\n".join(news), None
    if ruled:
        try:
            rules.hold_for_word(conn, tid, new)
            if new == "done":
                left = ""
                try:
                    if rules.must_answer(conn, by) and (rules.asked_parts(conn, tid) or rules.opening_open(conn, tid)):
                        with conn:  # kept, also when another part is still missing
                            if proof.get("not_visible") and rules.says_something(proof["not_visible"]):
                                rules.say_opening(conn, tid, "open", "nothing to see", by)
                            elif proof.get("try_it") and "open" in rules.opening_open(conn, tid) and not re.search(r"(?i)(?:^|[;\n])\s*open\s*:", proof.get("parts") or ""):
                                rules.say_opening(conn, tid, "open", proof["try_it"], by)
                            if proof.get("parts"):
                                rules.answer_parts(conn, tid, proof["parts"], by)
                    with conn:
                        rules.every_part(conn, tid, None, by, f"Say it with Master Plan's own command, then close it: `parts {tid} --by {by}` and" if host else "")
                except rules.Refused as e:
                    left = str(e)
                if shown:
                    try:
                        proof = rules.check_close(conn, root_of(tasks), tid, proof)
                    except rules.Refused as e:  # both at once, so that it takes one more try and not two
                        raise rules.Refused(f"{e}\n{left}".strip()) from None
                if left:
                    raise rules.Refused(left)
            elif new == "dropped" and not (host and is_closer(by)):
                with conn:
                    rules.check_drop(conn, tid, why, proof.get("request"), proof.get("duplicate_of"), proof.get("because"), proof.get("words"), by)
        except rules.Refused as e:
            refused_once(conn, tid, t["status"], new, by, str(e), ts)
            return 2, str(e), None
    unasked = False
    with conn:
        if ruled and new == "done" and shown:
            receipt = rules.write_receipt(conn, tid, by, proof)
            if proof.get("try_it") and rules.on(conn, "approval"):
                conn.execute("insert or replace into approvals (task_id, receipt_id, what_to_try, asked_at, asked_by) values (?, ?, ?, ?, ?)",
                             (tid, receipt, proof["try_it"], ts, by))
                asked, new = proof["try_it"], "blocked"
        elif ruled and new != "blocked" and new != "dropped" and rules.void(conn, tid, f"{new}: {why}"):
            log_event(conn, tid, "receipt-void", t["status"], new, by, why or "", ts)
        elif ruled and new == "dropped":
            conn.execute("delete from approvals where task_id = ?", (tid,))
        tasks.set_status_db(tid, new, ts)
        if l:
            free_lease(conn, tid, now)
        if held and not mine:
            log_event(conn, tid, "override" if l["state"] == "live" else "unheld", t["status"], new, by,
                      f"{by} set {new} while {l['holder']} held it (generation {l['generation']}, lease {l['state']})", ts)
        if ruled and new == "done" and proof.get("not_visible") and rules.asked_for(conn, tid):
            unasked = True
            rules.doubt(conn, tid, by, f"{tid} \"{rules.title_of(conn, tid)}\" was closed without asking the owner to try it ({' '.join(str(proof['not_visible']).split())[:160]})", quiet=rules.says_status(conn, by))
        log_event(conn, tid, "status", t["status"], new, by, why or "", ts)
        if why and tasks.db_mode:
            conn.execute("insert into comments (task_id, content, created_at) values (?, ?, ?)", (tid, f"[{by} -> {new}] {why}", ts))
    if asked:
        return 0, {"ok": True, "id": tid, "old": t["status"], "status": "waiting_for_owner", "tell_the_owner_to_try": asked}, new
    if ruled and new == "done":
        rules.say_status(conn, "finished", [tid], by, unasked)
        if rules.on(conn, "offer") and not identity_problem(by):
            with conn:
                more = rules.offer(conn, by, tid)
            if more:
                return 0, {"ok": True, "id": tid, "old": t["status"], "status": new, "next_for_you": more}, new
    return 0, {"ok": True, "id": tid, "old": t["status"], "status": new}, new


PARTS_HELP = 'where each part of what the owner asked went: "R-012.1 done: what shows it; R-012.2 T-034; R-012.3 said; open: how the owner opens it, or nothing to see; untried: what nobody tried, or nothing"'


def root_of(tasks: Tasks) -> Path:
    return tasks.root


def cmd_status(args, root: Path) -> int:
    new_st = args.new_status
    if new_st not in VALID_STATUSES:
        return refuse({}, f"invalid status: {new_st}", 2)
    with open_db(root) as conn:
        tasks = Tasks(conn, root)
        code, res, file_status = change_status(conn, tasks, args.id, new_st, args.by, args.token, args.why, getattr(args, "force", False),
                                               proof={**(getattr(args, "proof", None) or {}), "parts": getattr(args, "parts", None)})
        if code == 0 and file_status and getattr(args, "write_plan", True):
            problem = tasks.write_plan_file(args.id, file_status)
            if problem:
                res["plan_file_not_written"] = problem
        if code == 0 and tasks.db_mode:
            render_markdown(conn, root)
    return finish(code, res)


@contextmanager
def context_snapshot(source: Path):
    """Ephemeral DB+WAL snapshot; SQLite readonly itself may create source WAL/SHM files."""
    with ExitStack() as stack:
        lock = source.with_name('db.lock')
        if lock.exists():
            lf = stack.enter_context(lock.open('rb'))
            lock_file(lf, shared=True)
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='wp-context-')))
        files = [source, source.with_name(source.name + '-wal'), source.with_name(source.name + '-journal')]
        def stamps():
            result = []
            for f in files:
                try:
                    s = f.stat()
                    result.append((s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns))
                except FileNotFoundError:
                    result.append(None)
            return result
        before = stamps()
        if before[0] is None:
            raise RuntimeError('task database is missing')
        if before[2] and before[2][2]:
            raise RuntimeError('task database has a rollback journal; retry when its writer finishes')
        for f, stamp in zip(files[:2], before[:2]):
            if stamp is not None:
                shutil.copyfile(f, folder / f.name)
        # Other SQLite writers need not honor plan-db's flock. Refuse a changing snapshot.
        if before != stamps():
            raise RuntimeError('task database changed while reading context; retry')
        yield folder / source.name


@contextmanager
def context_db(root: Path):
    """Snapshot ownership without creating files, migrating claims, or writing source tables."""
    conn = sqlite3.connect(':memory:')
    conn.create_function("id_order", 1, id_order)
    conn.row_factory = sqlite3.Row
    try:
        source = root / '.watchpost' / 'db.sqlite'
        if source.exists():
            with context_snapshot(source) as snapshot:
                reader = sqlite3.connect(snapshot.as_uri() + '?mode=ro', uri=True, timeout=15)
                try:
                    reader.backup(conn)
                finally:
                    reader.close()
        # Older projects may not have ownership tables. Defaults live only in memory.
        conn.executescript(LEASE_SCHEMA)
        conn.execute('CREATE TABLE IF NOT EXISTS canonical_lease_scopes (task_id TEXT PRIMARY KEY, scope_sha256 TEXT NOT NULL, scope_revision INTEGER NOT NULL)')
        yield conn
    finally:
        conn.close()


def cmd_context(args, root: Path) -> int:
    try:
        with context_db(root) as conn:
            tasks = Tasks(conn, root, readonly=True)
            all_tasks = tasks.all()  # Missing/corrupt authority is an error, never an empty successful overview.
            selected = [tasks.get(args.id)] if args.id else all_tasks
            if args.id and not selected[0]:
                return refuse({}, f'task not found: {args.id}', 1)
            now = now_s()
            secs = lease_seconds(conn)
            lane = (args.lane or '').strip().casefold()
            priority = (args.priority or '').strip().lower()
            priority = BUCKET_NAME.get(PRIO_BUCKET.get(priority, -1)) if priority else ''
            out, candidates = [], []
            for t in selected:
                if not args.id and (t['archived'] or t['status'] in DONE_STATES):
                    continue
                tid = t['id']
                lease = lease_of(conn, tid, now)
                events = [dict(e) for e in conn.execute(
                    "SELECT action,agent,reason,at FROM plan_events WHERE task_id=? AND action IN ('claim','take','release','handoff','note','unheld') ORDER BY id DESC LIMIT 10", (tid,))]
                note = last_note(conn, tid)
                scope_ok = not tasks.canonical or tasks.scope_matches(t)
                ownership = (lease or {}).get('state', 'free')
                blockers = []
                unheld_working = t['status'] == 'in_progress' and not (lease or {}).get('holder')
                since = max(t['updated'] or 0, (lease or {}).get('released_at') or 0)
                stale_unheld = not tasks.canonical and unheld_working and bool(since) and now - since >= secs
                if tasks.canonical and lease and not scope_ok:
                    ownership = 'ownership_unknown'
                    blockers.append('scope_changed')
                elif tasks.canonical and t['status'] == 'in_progress' and (not lease or not lease.get('generation')):
                    ownership = 'ownership_unknown'
                    blockers.append('ownership_unknown')
                elif unheld_working and not tasks.canonical:
                    ownership = 'ownership_unknown'  # Age permits explicit review, not proof an agent abandoned work.
                    if not stale_unheld:
                        blockers.append('inactivity_not_confirmed')
                if t['archived'] or t['status'] in DONE_STATES:
                    blockers.append('closed')
                elif t['status'] not in ('open', 'in_progress'):
                    blockers.append('status_not_ready')
                if lease and lease.get('holder') and lease['state'] == 'live':
                    blockers.append('held')
                if tasks.dep_open(t):
                    blockers.append('unfinished_dependencies')
                if lease and not lease.get('holder') and not reserved_match(lease.get('reserved_for'), args.by) and now - (lease.get('released_at') or 0) < secs:
                    blockers.append('reserved')
                if lane and str(t['lane']).casefold() != lane:
                    blockers.append('different_lane')
                if priority and BUCKET_NAME[t['prio']] != priority:
                    blockers.append('different_priority')
                # A recorded release/expiry is evidence; a historical Working row alone is not.
                inactive = stale_unheld or bool(lease and (lease.get('state') == 'expired' or (not lease.get('holder') and lease.get('generation', 0) > 0)))
                if inactive and not blockers:
                    candidates.append(tid)
                # Plain updates must not erase saved locations. Read fields from the generation
                # containing the latest progress note, never borrowing fields across generations.
                latest = conn.execute("SELECT id FROM plan_events WHERE task_id=? AND action IN ('note','release','handoff') ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
                progress, provenance = {}, {}
                if latest:
                    start = conn.execute("SELECT id,reason FROM plan_events WHERE task_id=? AND action='claim' AND id<=? ORDER BY id DESC LIMIT 1", (tid, latest['id'])).fetchone()
                    generation = re.search(r'\(generation (\d+)\)$', start['reason']) if start else None
                    for event in conn.execute("SELECT agent,reason,at FROM plan_events WHERE task_id=? AND id>=? AND id<=? AND action IN ('note','release','handoff') ORDER BY id DESC", (tid, start['id'] if start else 0, latest['id'])):
                        reason = re.sub(r'^(?:released \(generation \d+\)|handed to .+? \(.+?, generation \d+\)): ', '', event['reason'])
                        for item in reason.split(' | '):
                            key, sep, value = item.partition(': ')
                            key = key.lower()
                            if sep and key in ('branch', 'worktree', 'pr', 'next') and key not in progress:
                                progress[key] = value
                                provenance[key] = {'agent': event['agent'], 'at': event['at'], 'generation': int(generation[1]) if generation else None}
                previous_event = conn.execute("SELECT agent FROM plan_events WHERE task_id=? AND action IN ('release','handoff','claim') ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
                previous = previous_event['agent'] if previous_event else None
                out.append({'id': tid, 'aliases': [tid, t['display_id']] if tasks.canonical else [tid],
                            'title': t['title'], 'status': t['status'], 'lane': t['lane'],
                            'ownership': ownership, 'lease': public_lease(lease), 'previous_holder': previous,
                            'last_note': note, 'source_progress': t.get('source_progress', ''),
                            **({'scope_sha256': t['scope_sha256'], 'scope_revision': t['scope_revision']} if tasks.canonical else {}),
                            'progress': progress, 'progress_provenance': provenance,
                            'progress_events': [e for e in events if e['action'] != 'claim'],
                            'blockers': blockers, 'continuable': inactive and not blockers})
            print(json.dumps({'ok': True, 'tasks': out, 'candidates': candidates, 'observed_at': iso_of(now)}, ensure_ascii=False))
            return 0
    except (OSError, ValueError, sqlite3.Error, RuntimeError, subprocess.SubprocessError) as error:
        return refuse({}, f'Context unavailable: {error}', 2)


def cmd_holders(args, root: Path) -> int:
    with open_db(root) as conn:
        tasks = Tasks(conn, root)
        if tasks.canonical:
            tasks.all()  # A failed canonical read must not return legacy ownership.
        secs = lease_seconds(conn)
        out = []
        for r in conn.execute("select task_id from leases order by task_id"):
            l = lease_of(conn, r["task_id"])
            if tasks.canonical:
                t = tasks.get(r['task_id'])
                if not t or t.get('archived') or not tasks.scope_matches(t):
                    continue
            wanted = not l.get("holder") and l.get("wanted_reason")
            if not l.get("holder") and not wanted:
                continue
            if args.agent and not same_agent(l.get("holder"), args.agent):
                continue
            if args.stale and l.get("state") != "expired":
                continue
            out.append({"id": r["task_id"], **public_lease(l)})
    if args.json:
        print(json.dumps({"lease_seconds": secs, "holders": out}, ensure_ascii=False, indent=2))
        return 0
    for h in out:
        if not h.get("holder"):
            flag = f"WAITING for {h.get('reserved_for') or 'any agent'} ({h['wanted_reason']})"
        elif h["state"] == "expired":
            flag = "lease ran out, free to take"
        else:
            flag = f"{h['seconds_left']:g}s left, seen {h['seen_ago_seconds']:g}s ago"
        print(f"{h['id']}  {h.get('holder') or '-':<30s} gen {h.get('generation', 0)}  {flag}")
        if h.get("note"):
            print(f"        note: {h['note'][:200]}")
    print(f"Leases: {len(out)} (a lease lasts {secs:g}s unless renewed with touch)")
    return 0


def cmd_show(args, root: Path) -> int:
    with open_db(root) as conn:
        tasks = Tasks(conn, root)
        t = tasks.get(args.id)
        if not t:
            print(f"task not found: {args.id}", file=sys.stderr)
            return 1
        args.id = t['id']
        l = lease_of(conn, args.id)
        if tasks.canonical and (t.get('archived') or not tasks.scope_matches(t)):
            l = None
        events = [dict(e) for e in conn.execute(
            "select action, old_status, new_status, agent, reason, at from plan_events where task_id = ? order by id desc limit ?",
            (args.id, args.events))]
        task = dict(conn.execute("select * from tasks where id = ?", (args.id,)).fetchone() or {}) if tasks.db_mode else \
            {k: t[k] for k in ("id", "title", "status", "lane")}
        note = last_note(conn, args.id)
        more = rules.pack(conn, root, args.id) if tasks.db_mode and rules.rules_on(conn) else {}
    print(json.dumps({"task": task, **more, "lease": public_lease(l), "holder": (l or {}).get("holder"), "last_note": note,
                      "events": events}, ensure_ascii=False, indent=2))
    return 0


def cmd_lease_seconds(args, root: Path) -> int:
    if args.seconds <= 0:
        return refuse({}, "seconds must be > 0", 2)
    with open_db(root) as conn:
        with conn:
            conn.execute("insert into plan_meta (key, value) values ('lease_seconds', ?) "
                         "on conflict(key) do update set value = excluded.value", (str(args.seconds),))
    print(json.dumps({"ok": True, "lease_seconds": args.seconds}))
    return 0


def cmd_tools(args, root: Path) -> int:
    with open_db(root) as conn:
        if args.names or args.none:
            with conn:
                conn.execute("insert into plan_meta (key, value) values ('tools', ?) on conflict(key) do update set value = excluded.value",
                             (json.dumps(sorted({n.strip() for n in args.names if n.strip()}), ensure_ascii=False),))
            if is_db_first(conn):
                render_markdown(conn, root)
        names = tools(conn)
        open_ones = conn.execute(f"select count(*) from tasks where status = 'open' and archived_at is null and {by_tool(conn)}").fetchone()[0]
    print(json.dumps({"ok": True, "tools": names, "open_tasks_after_the_others": open_ones}, ensure_ascii=False))
    return 0


def cmd_status_cmd(args, root: Path) -> int:
    """Markdown mode: the project's own tool that changes a task's status ({id}, {status} filled in)."""
    with open_db(root) as conn:
        with conn:
            if args.argv:
                conn.execute("insert into plan_meta (key, value) values ('status_cmd', ?) on conflict(key) do update set "
                             "value = excluded.value", (json.dumps(args.argv),))
            else:
                conn.execute("delete from plan_meta where key = 'status_cmd'")
    print(json.dumps({"ok": True, "status_cmd": args.argv or None}))
    return 0


def cmd_render(args, root: Path) -> int:
    with open_db(root) as conn:
        path = render_markdown(conn, root)
    print(json.dumps({"ok": True, "rendered": str(path)}, ensure_ascii=False))
    return 0


def cmd_import(args, root: Path) -> int:
    src = Path(args.file) if args.file else (root / "MASTER_PLAN.md")
    if not src.exists():
        print(f"file not found: {src}", file=sys.stderr)
        return 1
    with open_db(root) as conn:
        added = import_markdown(conn, src, agent=args.by)
        if is_db_first(conn):
            render_markdown(conn, root)
    print(json.dumps({"ok": True, "imported": added}, ensure_ascii=False))
    return 0


def cmd_hook_check(args, root: Path) -> int:
    """Pre-commit guard for DB-first projects: blocks staging MASTER_PLAN.md and warns if no task is active/recent."""
    db_file = root / ".watchpost" / "db.sqlite"
    if not db_file.exists():
        return 0
    with open_db(root) as conn:
        if not is_db_first(conn):
            return 0
        staged = subprocess.check_output(["git", "diff", "--cached", "--name-only"], text=True, encoding="utf-8", errors="replace").splitlines()
        if "MASTER_PLAN.md" in staged:
            print("plan-db guard: MASTER_PLAN.md is auto-generated from .watchpost/db.sqlite and stays outside git. Unstage it and use `plan-db`.", file=sys.stderr)
            return 1
        active = conn.execute("select count(*) from tasks where status = 'in_progress' and archived_at is null").fetchone()[0]
        recent = conn.execute("select count(*) from plan_events where at >= datetime('now', '-2 hours')").fetchone()[0]
        if active == 0 and recent == 0:
            print("plan-db reminder: no task is in_progress or updated in the last 2h. Update the project DB with `plan-db claim/done`.", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog=os.environ.get("PLAN_DB_PROG", "plan-db"), description="Standalone per-project task DB CLI (single source of truth)")
    ap.add_argument("--cwd", help="Project directory (defaults to current directory, auto-resolves main repo root from worktrees)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="Enable DB-first mode for this project and import MASTER_PLAN.md")
    p.add_argument("--from", dest="from_file", default="MASTER_PLAN.md")
    p.add_argument("--by", default="plan-db")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("leave-db-mode", help="Turn database mode off: MASTER_PLAN.md is the source again (backs up the DB; undo with init)")
    p.add_argument("--by", default="plan-db")
    p.add_argument("--why", default="")
    p.set_defaults(fn=cmd_leave_db_mode)

    p = sub.add_parser("list", help="List tasks")
    p.add_argument("--status", default="open", choices=(*VALID_STATUSES, "all"))
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser("add", help="Add a task")
    p.add_argument("title")
    p.add_argument("--lane", default="general")
    p.add_argument("--priority", default="normal", choices=("high", "normal", "low"))
    p.add_argument("--status", default="open", choices=VALID_STATUSES)
    p.add_argument("--by", required=True)
    p.add_argument("--why", default="added")
    p.add_argument("--details", default="", help="what to do, in full")
    p.add_argument("--depends-on", default="", help="ids of tasks it waits for, separated by commas")
    p.add_argument("--opener", help="the agent session that opened it; kept beside the task, it does not hold it")
    p.add_argument("--opened-in", help="the folder inside the project where that session works")
    p.add_argument("--program", action="store_true", help="that session is a program's run, not a conversation")
    p.set_defaults(fn=cmd_add)

    p = sub.add_parser("merged", help="Note the merged pull requests and the tasks they name (merged.py calls it)")
    p.add_argument("found", nargs="?", default="[]")
    p.add_argument("--marks-only", action="store_true", help="show them in the list, and tell nobody: for the first run, over what was merged long ago")
    p.add_argument("--stop", action="store_true", help="the timer was switched off on purpose, so its silence is no fault")
    p.add_argument("--by", required=True)
    p.set_defaults(fn=cmd_merged)

    p = sub.add_parser("attempts", help="Keep a program's repeated attempts at one subject in one task, by the folder it runs in: out/*/{what}/*")
    p.add_argument("pattern", nargs="?")
    p.add_argument("--none", action="store_true", help="each attempt is a task of its own again")
    p.add_argument("--of", metavar="T-…", help="the attempts kept in this task")
    p.add_argument("--apart", type=int, metavar="N", help="make attempt N of `--of` a task of its own")
    p.add_argument("--by", required=True)
    p.add_argument("--why", default="it was not the same work")
    p.set_defaults(fn=cmd_attempts)

    p = sub.add_parser("claim", help="Claim a task: a lease and a token (exit 3: someone else holds it)")
    p.add_argument("id")
    p.add_argument("--by", required=True, help="<tool>:<session-id>, one per agent session")
    p.add_argument("--display", default="", help="a name to show beside the holder")
    p.add_argument("--why", default="started")
    p.add_argument("--force", action="store_true", help="take it from a live holder; only on the owner's word, say so in --why")
    p.set_defaults(fn=cmd_claim)

    p = sub.add_parser("next", help="Claim the most important free task in one step (exit 5: none free)")
    p.add_argument("--by", required=True, help="<tool>:<session-id>")
    p.add_argument("--display", default="")
    p.add_argument("--lane")
    p.add_argument("--priority", help="high, normal or low (P0-P3 too)")
    p.add_argument("--why", default="")
    p.set_defaults(fn=cmd_next)

    def note_args(p, required):
        p.add_argument("--note", required=required, help="the state of the work: what is done, what is not")
        p.add_argument("--branch")
        p.add_argument("--worktree")
        p.add_argument("--pr")
        p.add_argument("--next", help="the next step")

    def lease_args(p):
        p.add_argument("id")
        p.add_argument("--by", required=True)
        p.add_argument("--token", default=os.environ.get("PLAN_DB_TOKEN"), help="the token claim/next gave you")

    p = sub.add_parser("touch", help="Renew your lease (every 10 min while you work); optional note")
    lease_args(p)
    p.add_argument("--for", dest="wait", type=int, default=0, metavar="MINUTES", help="you wait for something that takes longer (a queue, a long check): keep the task this long, 360 at most, and say in --note what you wait for")
    note_args(p, False)
    p.set_defaults(fn=cmd_touch)

    p = sub.add_parser("release", help="Give a task back (default: open) with a note on the state of the work")
    lease_args(p)
    p.add_argument("--to", choices=("open", "blocked"), help="blocked: it waits for the owner or for a check; open: another agent can go on now")
    note_args(p, True)
    p.set_defaults(fn=cmd_release)

    p = sub.add_parser("handoff", help="Hand a task to another agent (--to any|<tool>|<tool:session>), e.g. stuck or out of tokens")
    lease_args(p)
    p.add_argument("--to", default="any")
    p.add_argument("--reason", default="handoff", help="stuck, quota, ...")
    note_args(p, True)
    p.set_defaults(fn=cmd_handoff)

    p = sub.add_parser("context", help="Read-only overview of unfinished work, ownership and saved progress")
    p.add_argument('--id')
    p.add_argument('--by', default='')
    p.add_argument('--lane')
    p.add_argument('--priority')
    p.set_defaults(fn=cmd_context)

    p = sub.add_parser("holders", help="Who holds what, lease time left, and tasks waiting for another agent")
    p.add_argument("--agent")
    p.add_argument("--stale", action="store_true", help="only leases that ran out")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_holders)

    p = sub.add_parser("show", help="One task, whole: the owner's words, the done line, the notes, its files, who holds it (JSON)")
    p.add_argument("id")
    p.add_argument("--events", type=int, default=10)
    p.set_defaults(fn=cmd_show)

    p = sub.add_parser("lease-seconds", help="How long a lease lasts without touch in this project (default 1800)")
    p.add_argument("seconds", type=float)
    p.set_defaults(fn=cmd_lease_seconds)

    p = sub.add_parser("stale-hours", help="Old name of lease-seconds, in hours")
    p.add_argument("hours", type=float)
    p.set_defaults(fn=lambda a, r: cmd_lease_seconds(argparse.Namespace(seconds=a.hours * 3600), r))

    p = sub.add_parser("tools", help="The tools that open tasks by themselves here, by name or by `key:<beginning>`; such a task comes after all others")
    p.add_argument("names", nargs="*")
    p.add_argument("--none", action="store_true", help="no tool: every task by its priority alone")
    p.set_defaults(fn=cmd_tools)

    p = sub.add_parser("status-cmd", help="Markdown mode: the project's own status tool, argv with {id} and {status}")
    p.add_argument("argv", nargs=argparse.REMAINDER)
    p.set_defaults(fn=cmd_status_cmd)

    def status_args(p, why: bool = True):
        p.add_argument("--by", required=True)
        p.add_argument("--why", required=why)
        p.add_argument("--token", default=os.environ.get("PLAN_DB_TOKEN"))
        p.add_argument("--no-plan-write", dest="write_plan", action="store_false",
                       help="markdown mode: check and update the lease only; the caller writes the plan file")

    p = sub.add_parser("status", help="Change a task's status (a held task: its holder with --token, or the host application)")
    p.add_argument("id")
    p.add_argument("new_status", choices=VALID_STATUSES)
    p.add_argument("--parts", help=PARTS_HELP)
    status_args(p)
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("done", help="Close a task with what was checked and what came out")
    p.add_argument("id")
    p.add_argument("--checked", help="what you ran or looked at")
    p.add_argument("--result", help="what came out")
    p.add_argument("--evidence", help="what shows it: a link, a file, or the lines the check printed")
    p.add_argument("--commit", help="the commit that holds the change")
    p.add_argument("--no-code", help="why no code changed")
    p.add_argument("--try", dest="try_it", help="the owner can see it: what to try. They are told; it waits for their yes only where the approval rule is on")
    p.add_argument("--not-visible", help="why the owner cannot see it. It closes now")
    p.add_argument("--parts", help=PARTS_HELP)
    status_args(p, why=False)
    p.set_defaults(fn=lambda a, r: cmd_status(argparse.Namespace(**{**vars(a), "new_status": "done", "why": a.why or a.result or "done", "proof": {
        "checked": a.checked, "result": a.result, "evidence": a.evidence, "commit": a.commit, "no_code": a.no_code, "try_it": a.try_it, "not_visible": a.not_visible}}), r))

    p = sub.add_parser("drop", help="Close a task that will not be done")
    p.add_argument("id")
    p.add_argument("--request", help="the owner's message that says so, when the owner asked for the task")
    p.add_argument("--duplicate-of", help="another live task that covers it")
    p.add_argument("--words", metavar="\"…\"", help="the owner's own sentence that drops it, copied whole from that message")
    p.add_argument("--because", help="when it was refused and is right: how the other task covers it")
    status_args(p)
    p.set_defaults(fn=lambda a, r: cmd_status(argparse.Namespace(**{**vars(a), "new_status": "dropped",
                                                                   "proof": {"request": a.request, "duplicate_of": a.duplicate_of, "because": a.because, "words": a.words}}), r))

    p = sub.add_parser("render", help="Re-render MASTER_PLAN.md from the DB")
    p.set_defaults(fn=cmd_render)

    p = sub.add_parser("import", help="Import new tasks from a markdown file without overwriting DB statuses")
    p.add_argument("file", nargs="?")
    p.add_argument("--by", default="plan-db")
    p.set_defaults(fn=cmd_import)

    master_plan.add_commands(sub)

    p = sub.add_parser("hook-check", help="Git pre-commit guard for DB-first projects")
    p.set_defaults(fn=cmd_hook_check)

    args = ap.parse_args(argv)
    root = resolve_root(args.cwd)
    try:
        master_plan.find_moved(root)
        guard_tests(root)
    except (RuntimeError, rules.Refused) as error:
        return refuse({}, str(error), 2)
    try:
        canonical = canonical_binding(root)
        if canonical:
            if args.cmd not in ('claim', 'next', 'show', 'holders', 'touch', 'release', 'handoff', 'context'):
                return refuse({}, 'Canonical ownership does not change task status; use the canonical plan editor', 2)
            if args.cmd == 'release' and args.to != 'open':
                return refuse({}, 'Canonical release does not change task status; omit --to', 2)
            if args.cmd != 'context':
                canonical_snapshot(canonical)  # Fail before creating a lease store on unreadable authority.
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        return refuse({}, str(error), 2)
    if args.cmd in ("task", "add", "edit", "approve", "claim", "next", "touch", "release", "handoff", "status", "done", "drop", "import", "init", "start") \
            and master_plan.messages_only(root):
        return refuse({}, "refused: only messages are recorded for this project. Its tasks are in its own list; work there as usual. "
                          f"From here: {', '.join(sorted(master_plan.MESSAGE_COMMANDS))}", 2)
    if getattr(args, "token", "") is None and getattr(args, "id", None):
        args.token = master_plan.saved_token(root, args.by, args.id)
    if args.cmd in WRITE_COMMANDS and plan_file_owns_tasks(root):
        print(
            f"refused: {root} keeps its tasks in MASTER_PLAN.md (not in database mode). Watchpost refills "
            ".watchpost/db.sqlite from that file and deletes what the file does not have, so this write would be lost. "
            "Write the task in MASTER_PLAN.md, or switch the project to database mode with `plan-db init`.",
            file=sys.stderr,
        )
        return 2
    try:
        return args.fn(args, root)
    except rules.Refused as error:
        return refuse({}, str(error), 2)
    except sqlite3.OperationalError:
        raise
    except sqlite3.DatabaseError as error:
        return refuse({}, f"refused: the task database of this project is damaged ({error}). `restore --by <you> --why \"it was damaged\"` brings back the last good copy.", 2)


# Writes that a project whose plan file is the source would undo on Watchpost's next sync (14.12.2026: two tasks lost).
# Since 15.12.2026 claims, leases and statuses work in markdown mode too (the lease in the database, the status in the
# plan file); only adding a task must go through the plan file.
WRITE_COMMANDS = {"add", "task", "edit", "settle", "approve", "undo", "conflict", "same", "ask"}


def plan_file_owns_tasks(root: Path) -> bool:
    if not (root / "MASTER_PLAN.md").exists():
        return False
    db_path = root / ".watchpost" / "db.sqlite"
    if not db_path.exists():
        return True
    try:
        conn = backup.reader(Path(db_path), 15)
        try:
            row = conn.execute("select value from plan_meta where key = 'mode'").fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return True  # no plan_meta yet: never initialized, so the plan file is still the source
    return not (row and row[0] == "db_first")


import master_plan  # noqa: E402  (its commands use this module)
import shared  # noqa: E402
