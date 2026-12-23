"""The rules master-plan adds on top of the task store (plan_db.py): requests, closing with proof, approval, hand edits.

Every table here is additional, so an older plan-db still reads the same database. Each rule is a switch stored in
plan_meta (`rule.<name>` = on/off). A database that was never told to use the rules (`rules` not set) behaves exactly
like plain plan-db.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

RULES = {
    "capture": "every message the owner types is recorded, word for word",
    "stop_gate": "an agent is stopped before it finishes with something of this conversation left open",
    "held_note": "an agent that holds a task says where it stands before it finishes, and its hold is kept while it works",
    "session_start": "every conversation opens with what is still open",
    "proof": "a task closes only with what was checked and what came out",
    "approval": "a change the owner can see waits for the owner's own words",
    "hand_edits": "a line written by hand in MASTER_PLAN.md is kept and shown, never overwritten silently",
    "backup": "a copy after every write and a checked copy every day, outside the project",
}

SCHEMA = """
create table if not exists requests (
  id text primary key,
  session text not null default '',
  source text not null,
  text text not null,
  text_hash text not null,
  at text not null,
  state text not null,
  note text not null default '',
  closed_at text
);
create index if not exists requests_state on requests(state, session);
create table if not exists request_also (
  request_id text not null,
  session text not null,
  at text not null,
  settled_at text,
  primary key (request_id, session)
);
create table if not exists request_tasks (
  request_id text not null,
  task_id text not null,
  primary key (request_id, task_id)
);
create table if not exists task_details (
  task_id text primary key,
  parent text,
  details text not null default '',
  done_when text not null default '',
  due text,
  priority_raw text
);
create table if not exists receipts (
  id integer primary key autoincrement,
  task_id text not null,
  scope_sha256 text not null,
  checked text not null,
  result text not null,
  commit_sha text,
  no_code_why text,
  visible text,
  actor text not null,
  at text not null,
  void_at text,
  void_reason text
);
create table if not exists approvals (
  task_id text primary key,
  receipt_id integer not null,
  what_to_try text not null,
  asked_at text not null,
  asked_by text not null
);
create table if not exists gate_blocks (
  session text not null,
  what text not null,
  times integer not null,
  primary key (session, what)
);
create trigger if not exists tasks_are_never_deleted before delete on tasks
when (select value from plan_meta where key = 'rules') = 'on'
begin select raise(abort, 'tasks are never deleted; drop the task with a reason'); end;
create trigger if not exists done_needs_proof before update of status on tasks
when new.status = 'done' and old.status != 'done' and (select value from plan_meta where key = 'rules') = 'on'
  and coalesce((select value from plan_meta where key = 'rule.proof'), 'on') != 'off'
  and not exists (select 1 from receipts where task_id = new.id and void_at is null)
begin select raise(abort, 'a task closes only with what was checked and what came out: use done'); end;
"""

OPEN_STATES = ("open", "in_progress", "blocked")
# A proof made of only these words says nothing. Hebrew and English, compared without punctuation.
EMPTY_WORDS = set("""ok okay done fixed works working yes good fine complete completed finished all tested checked passed
pass verified it is was the and now everything task closed ready great success successful status via
בוצע הושלם נבדק תוקן עובד סיימתי גמור מוכן כן הכל הכול טוב תקין עבר זה אוקיי""".split())
ACKS = set("""ok okay yes no thanks thank you great good cool nice go continue proceed approved approve
כן לא תודה מעולה סבבה אוקיי אוקי מאשר מאושר תמשיך תמשיכי המשך יופי טוב""".split())
SECRETS = re.compile(
    r"(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----)", re.S)


class Refused(Exception):
    """A rule said no. The message tells the agent what to do instead."""


def now_iso() -> str:
    if os.environ.get("MASTER_PLAN_AT"):  # an operation that waited for the connection keeps the time it was really done
        return os.environ["MASTER_PLAN_AT"]
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def meta(conn: sqlite3.Connection, key: str) -> str | None:
    try:
        row = conn.execute("select value from plan_meta where key = ?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("insert into plan_meta (key, value) values (?, ?) on conflict(key) do update set value = excluded.value",
                 (key, value))


def rules_on(conn: sqlite3.Connection) -> bool:
    return meta(conn, "rules") == "on"


def on(conn: sqlite3.Connection, rule: str) -> bool:
    return rules_on(conn) and meta(conn, f"rule.{rule}") != "off"


def ensure(conn: sqlite3.Connection) -> None:
    import shared
    conn.executescript(SCHEMA + shared.SCHEMA)


def event(conn, tid: str, action: str, old, new, agent: str, reason: str) -> None:
    conn.execute("insert into plan_events (task_id, action, old_status, new_status, agent, reason, at) values (?, ?, ?, ?, ?, ?, ?)",
                 (tid, action, old, new, agent or "(none)", reason or "", now_iso()))


def words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", (text or "").casefold())


def says_something(text: str | None) -> bool:
    """At least three words, one of them outside the empty list, and not one word repeated."""
    w = words(text or "")
    return len(w) >= 3 and len(set(w)) >= 3 and any(x not in EMPTY_WORDS for x in w)


# ---------- requests: the owner's own words ----------

def next_request_id(conn) -> str:
    if os.environ.get("MASTER_PLAN_OFFLINE"):
        import shared
        return shared.temp_id("R")
    row = conn.execute("select max(cast(substr(id, 3) as integer)) from requests").fetchone()
    return f"R-{(row[0] or 0) + 1:03d}"


def is_ack(text: str) -> bool:
    w = words(text)
    return 0 < len(w) <= 4 and all(x in ACKS for x in w)


def record_request(conn, text: str, session: str, source: str = "typed", key: str | None = None) -> dict | None:
    """Store one message. None: the same message was already stored (a `key` seen before) and there is nothing new to say about it.

    One message can reach two conversations, such as a project's main chat and the thread it opened for the work. It stays one
    message, but each of them has to say what it did with it: settling it in one place must not hide it from the other."""
    text = SECRETS.sub("[a key or token was removed here]", text or "").strip()
    if not text:
        return None
    digest = hashlib.sha256((key or text).encode()).hexdigest()
    if key and conn.execute("select 1 from requests where text_hash = ?", (digest,)).fetchone():
        if source == "typed":  # an agent had copied it from the chat; now the message itself is here
            conn.execute("update requests set source = 'typed', text = ?, session = ? where text_hash = ? and source = 'reported'", (text, session or "", digest))
            r = conn.execute("select * from requests where text_hash = ?", (digest,)).fetchone()
            # Settled over an hour ago means it is only quoted here, as background.
            fresh = r["state"] == "new" or (r["state"] in ("linked", "answered", "nothing") and conn.execute(
                "select ? > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-1 hour')", (r["closed_at"] or "",)).fetchone()[0])
            if session and r["session"] and r["session"] != session and fresh and conn.execute(
                    "insert or ignore into request_also (request_id, session, at) values (?, ?, ?)", (r["id"], session, now_iso())).rowcount:
                return {**dict(r), "also": True}
        return None
    state = "new"
    if source == "automated":
        state = "automated"
        text = text[:4000]
    elif source == "typed" and is_ack(text):
        state = "ack"
    rid = next_request_id(conn)
    conn.execute("insert into requests (id, session, source, text, text_hash, at, state) values (?, ?, ?, ?, ?, ?, ?)",
                 (rid, session or "", source, text, digest, now_iso(), state))
    return {"id": rid, "state": state, "text": text}


def open_requests(conn, session: str | None = None) -> list[dict]:
    q = "select * from requests where state = 'new'"
    args: tuple = ()
    if session is not None:
        q = ("select * from requests where (state = 'new' and session = ?) or id in "
             "(select request_id from request_also where session = ? and settled_at is null)")
        args = (session, session)
    return [dict(r) for r in conn.execute(q + " order by cast(substr(id, 3) as integer)", args)]


def became(conn, r: dict) -> str:
    """What another conversation already said about this message; empty when nobody did."""
    if r["state"] == "new":
        return ""
    tasks = [f"{t[0]} {t[1]}" for t in conn.execute("select t.id, t.title from request_tasks q join tasks t on t.id = q.task_id where q.request_id = ?", (r["id"],))]
    return "; ".join(tasks) or f"{r['state']}: {r['note']}"


def listed_items(text: str) -> int:
    """How many numbered or bulleted lines the message has."""
    return len(re.findall(r"(?m)^\s*(?:[-*•]|\d{1,2}[.)])\s+\S", text or ""))


def request(conn, rid: str) -> dict:
    r = conn.execute("select * from requests where id = ?", (rid.upper(),)).fetchone()
    if not r:
        raise Refused(f"request not found: {rid}")
    return dict(r)


def settle_request(conn, rid: str, by: str, task_ids: list[str], answered: str | None, nothing: str | None,
                   covers: str | None, own: str = "") -> dict:
    """Say what became of a message: tasks, an answer, or nothing to do and why."""
    r = request(conn, rid)
    if not task_ids and not answered and not nothing:
        raise Refused(f"{r['id']}: say what became of it: --task \"title :: how we know it is done\", --link T-001, "
                      "--answered \"what you answered\" or --nothing \"why there is nothing to do\"")
    for label, val in (("--answered", answered), ("--nothing", nothing)):
        if val is not None and not says_something(val):
            raise Refused(f"{r['id']}: {label} needs a real sentence, not \"{val}\"")
    if nothing and task_ids:
        raise Refused(f"{r['id']}: it cannot have tasks and also be nothing to do")
    linked = {x[0] for x in conn.execute("select task_id from request_tasks where request_id = ?", (r["id"],))} | set(task_ids)
    items = listed_items(r["text"])
    if items > 1 and len(linked) + (1 if answered else 0) < items and not says_something(covers):
        raise Refused(f"{r['id']} lists {items} things and you covered {len(linked) + (1 if answered else 0)}. Add the missing tasks in "
                      "the same call, or say with --covers how they were grouped.")
    for t in task_ids:
        conn.execute("insert or ignore into request_tasks (request_id, task_id) values (?, ?)", (r["id"], t))
    state = "linked" if linked else ("answered" if answered else "nothing")
    note = " | ".join(x for x in (f"in the project's own list: {own}" if own else None, answered, nothing, f"covers: {covers}" if covers else None) if x)
    conn.execute("update request_also set settled_at = ? where request_id = ? and session = ? and settled_at is null", (now_iso(), r["id"], by))
    # It reached two conversations and the other one settled it already: its word stays.
    if r["state"] != "new" and conn.execute("select 1 from request_also where request_id = ?", (r["id"],)).fetchone():
        note = " | ".join(x for x in (r["note"], note) if x)
        state = r["state"] if state == "nothing" else state
    conn.execute("update requests set state = ?, note = ?, closed_at = ? where id = ?", (state, note, now_iso(), r["id"]))
    event(conn, r["id"], "request", r["state"], state, by, note or ", ".join(sorted(linked)))
    return {"id": r["id"], "state": state, "tasks": sorted(linked)}


# ---------- closing ----------

def details(conn, tid: str) -> dict:
    r = conn.execute("select * from task_details where task_id = ?", (tid,)).fetchone()
    return dict(r) if r else {"task_id": tid, "parent": None, "details": "", "done_when": "", "due": None, "priority_raw": None}


def set_details(conn, tid: str, **changes) -> None:
    conn.execute("insert or ignore into task_details (task_id) values (?)", (tid,))
    for k, v in changes.items():
        if k not in ("parent", "details", "done_when", "due", "priority_raw"):
            raise ValueError(k)
        if v is not None:
            conn.execute(f"update task_details set {k} = ? where task_id = ?", (v or None if k in ("parent", "due") else v, tid))


def valid_due(value: str | None) -> str | None:
    if value in (None, ""):
        return value
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise Refused(f"--due is a date like 2027-01-31, not \"{value}\"") from None


def scope_sha(conn, tid: str) -> str:
    t = conn.execute("select title from tasks where id = ?", (tid,)).fetchone()
    d = details(conn, tid)
    return hashlib.sha256(json.dumps([t[0], d["details"], d["done_when"]], ensure_ascii=False).encode()).hexdigest()


def open_children(conn, tid: str) -> list[str]:
    return [r[0] for r in conn.execute("select d.task_id from task_details d join tasks t on t.id = d.task_id where d.parent = ? "
                                       "and t.status not in ('done', 'dropped') and t.archived_at is null order by d.task_id", (tid,))]


def open_deps(conn, tid: str) -> list[str]:
    return [r[0] for r in conn.execute("select d.depends_on from deps d left join tasks t on t.id = d.depends_on where d.task_id = ? "
                                       "and (t.id is null or t.status not in ('done', 'dropped')) order by 1", (tid,))]


def full_commit(root: Path, sha: str) -> str | None:
    for x in filter(None, os.environ.get("MASTER_PLAN_SEEN_COMMITS", "").split(",")):  # checked on the computer that has the code
        if len(sha) >= 7 and x.startswith(sha.lower()):
            return x
    out = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "--quiet", "--end-of-options", f"{sha}^{{commit}}"],
                         capture_output=True, text=True, timeout=15)
    return out.stdout.strip() if out.returncode == 0 else None


def check_close(conn, root: Path, tid: str, proof: dict | None) -> dict:
    """What `done` needs. Returns the cleaned proof or raises Refused with what is missing."""
    p = dict(proof or {})
    missing = []
    kids, deps, d = open_children(conn, tid), open_deps(conn, tid), details(conn, tid)
    if kids:
        raise Refused(f"refused: {tid} has open parts: {', '.join(kids)}. Finish or drop them first; {tid} stays open.")
    if deps:
        raise Refused(f"refused: {tid} waits for {', '.join(deps)}, which is not done.")
    if not d["done_when"].strip():
        missing.append("a done line: `edit " + tid + " --done-when \"how we know it is done\" --why ...`")
    if not says_something(p.get("checked")):
        missing.append("--checked \"what you ran or looked at\"")
    if not says_something(p.get("result")):
        missing.append("--result \"what came out\"")
    if p.get("commit"):
        full = full_commit(root, p["commit"])
        if not full:
            raise Refused(f"refused: commit {p['commit']} is not in this project")
        p["commit"] = full
    elif not says_something(p.get("no_code")):
        missing.append("--commit <sha>, or --no-code \"why no code changed\"")
    if p.get("try_it") is not None and p.get("not_visible") is not None:
        raise Refused("refused: --try and --not-visible contradict each other")
    if p.get("try_it") is not None:
        if not says_something(p["try_it"]):
            missing.append("--try \"what the owner should try\" in a real sentence")
    elif not says_something(p.get("not_visible")):
        missing.append("--try \"what the owner should try\", or --not-visible \"why the owner cannot see it\"")
    if missing:
        raise Refused(f"refused: {tid} does not close without proof. Missing: " + "; ".join(missing))
    return p


def write_receipt(conn, tid: str, by: str, p: dict) -> int:
    cur = conn.execute("insert into receipts (task_id, scope_sha256, checked, result, commit_sha, no_code_why, visible, actor, at) "
                       "values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (tid, scope_sha(conn, tid), p["checked"].strip(), p["result"].strip(), p.get("commit"), p.get("no_code"),
                        p.get("try_it") or f"not visible: {p.get('not_visible')}", by, now_iso()))
    return int(cur.lastrowid)


def live_receipt(conn, tid: str) -> dict | None:
    r = conn.execute("select * from receipts where task_id = ? and void_at is null order by id desc limit 1", (tid,)).fetchone()
    return dict(r) if r else None


def void(conn, tid: str, reason: str) -> bool:
    """A receipt or a waiting approval no longer counts. True when there was one."""
    n = conn.execute("update receipts set void_at = ?, void_reason = ? where task_id = ? and void_at is null",
                     (now_iso(), reason, tid)).rowcount
    n += conn.execute("delete from approvals where task_id = ?", (tid,)).rowcount
    return n > 0


def check_drop(conn, tid: str, why: str, request_id: str | None, duplicate_of: str | None) -> None:
    """A task that came from the owner's words is dropped only by the owner's words, or as a duplicate of a live task."""
    if duplicate_of:
        t = conn.execute("select status from tasks where id = ?", (duplicate_of,)).fetchone()
        if not t or t[0] == "dropped" or duplicate_of == tid:
            raise Refused(f"refused: {duplicate_of} is not another live task")
        conn.execute("insert or ignore into request_tasks (request_id, task_id) select request_id, ? from request_tasks where task_id = ?",
                     (duplicate_of, tid))
        return
    if not says_something(why):
        raise Refused(f"refused: dropping {tid} needs a real reason in --why")
    if conn.execute("select 1 from request_tasks where task_id = ?", (tid,)).fetchone():
        owner_words(conn, request_id, None, f"dropping {tid}, which the owner asked for,")


def owner_words(conn, request_id: str | None, after: str | None, what: str) -> dict:
    """A message the owner typed, recorded by the hook (an agent cannot write one), sent after `after`."""
    if not request_id:
        raise Refused(f"refused: {what} needs the owner's own message: --request R-012 (`requests --all` lists them)")
    r = request(conn, request_id)
    if r["source"] != "typed":
        raise Refused(f"refused: {r['id']} was not typed by the owner")
    if after and r["at"] < after:
        raise Refused(f"refused: {r['id']} was written before you asked ({after}), so it cannot be the answer")
    return r


# ---------- lines written by hand in MASTER_PLAN.md ----------

def take_hand_edits(conn, plan_path: Path, last_path: Path, strip) -> dict | None:
    """Before MASTER_PLAN.md is written again: what someone changed in it by hand becomes an open request, and the
    edited file is kept. `strip` removes the parts that never matter (the free notes block and the render time)."""
    if not plan_path.exists() or not last_path.exists():
        return None
    now_text = plan_path.read_text(encoding="utf-8", errors="replace")
    last_text = last_path.read_text(encoding="utf-8", errors="replace")
    if now_text == last_text:
        return None
    a, b = strip(last_text), strip(now_text)
    if a == b:
        return None
    before = set(a)
    added = [x for x in b if x.strip() and x not in before]
    after = set(b)
    removed = [x for x in a if x.strip() and x not in after]
    if not added and not removed:
        return None
    keep = last_path.parent / "hand-edits"
    keep.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    kept = keep / f"{stamp}-MASTER_PLAN.md"
    kept.write_text(now_text, encoding="utf-8")
    text = "Changed by hand in MASTER_PLAN.md:\n" + "\n".join([f"+ {x}" for x in added] + [f"(removed) {x}" for x in removed])
    r = record_request(conn, text, "", source="hand-edit")
    if r:
        event(conn, r["id"], "hand-edit", None, "new", "owner", f"kept as {kept.name}")
        import shared
        shared.queue_request(conn, plan_path.parent, r, "", "hand-edit", stamp + text)
    return r


def stalled_or_old(conn, days: int = 7) -> list[dict]:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return [dict(r) for r in conn.execute("select id, title, updated_at from tasks where status in ('open', 'in_progress') and archived_at is null "
                                          "and updated_at < ? order by updated_at limit 3", (since,))]
