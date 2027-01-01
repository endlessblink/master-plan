"""The rules master-plan adds on top of the task store (plan_db.py): requests, closing with proof, approval, hand edits.

Every table here is additional, so an older plan-db still reads the same database. Each rule is a switch stored in
plan_meta (`rule.<name>` = on/off). A database that was never told to use the rules (`rules` not set) behaves exactly
like plain plan-db.
"""
from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import failures
import quiet

RULES = {
    "capture": "every message the owner types is recorded, word for word",
    "settle_fits": "a message is tied to a task that is about it, and is not closed while the work on it goes on",
    "second_look": "every link between a message and a task is read again by another conversation",
    "stop_gate": "an agent is stopped before it finishes with something of this conversation left open",
    "held_note": "an agent that holds a task says where it stands before it finishes, and its hold is kept while it works",
    "session_start": "every conversation opens with what is still open",
    "proof": "a task closes only with what was checked, what came out and something that shows it",
    "own_proof": "the same for a task closed with Master Plan's own command, also where another tool closes tasks of this list without it",
    "elsewhere": "a message put away because another conversation has it stays open until it has a task or an answer",
    "every_part": "a task closes only when it is said where each part of what the owner asked went: done and what shows it, still open in a task, or dropped on their word",
    "approval": "a change the owner can see waits for the owner's own words (off unless it is switched on)",
    "status_line": "an agent says in one short line which task it took, or finished and what was done",
    "offer": "an agent that finished a task is offered one the owner asked for and nobody took",
    "two_each": "an agent holds two tasks at a time and the rest stand in line, in an order, where the owner sees them (off unless it is switched on)",
    "goes_on": "work the owner asked for that began and whose conversation went silent is found, said to a conversation that is awake, and to the owner once a day",
    "failures": "something that worked and stopped working becomes a task by itself, once, and comes before other new work (only where a project leaves reports)",
    "yours_or_free": "an agent that opened a task and works on without taking it is asked once whether it is its own, finished already, or free",
    "design_waits": "a task whose design was shown to the owner waits for their word, is not built meanwhile, and is shown to them again when they are silent for long",
    "worker_hears": "an agent hears when the task it works on was changed, cancelled, closed or taken by somebody else",
    "file_tasks": "a task that another program wrote only in MASTER_PLAN.md is taken into the list, not wiped with the next change",
    "hand_edits": "a line written by hand in MASTER_PLAN.md is kept and shown, never overwritten silently",
    "backup": "a copy after every write and a checked copy every day, outside the project",
}

OPT_IN = {"approval", "two_each"}  # a checked task closes and the owner is told what came out; if it is not good, the same task is opened again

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
create table if not exists this_place (path text primary key);
create table if not exists from_chat (request_id text primary key, key text not null);
create table if not exists no_number (request_id text primary key, why text not null, form text not null default '');
create table if not exists session_seen (
  session text primary key,
  at text not null
);
create table if not exists part_answers (
  request_id text not null,
  n integer not null,
  verdict text not null,
  says text not null default '',
  task_id text not null,
  by text not null,
  at text not null,
  primary key (request_id, n)
);
create table if not exists link_checks (
  request_id text not null,
  task_id text not null,
  session text not null,
  verdict text not null default '',
  why text not null default '',
  at text not null,
  primary key (request_id, task_id)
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
create table if not exists merges (
  task_id text not null,
  url text not null,
  title text not null default '',
  sha text not null default '',
  at text not null,
  primary key (task_id, url)
);
create table if not exists attempts (
  id integer primary key autoincrement,
  task_id text not null,
  opener text not null,
  folder text not null default '',
  subject text not null default '',
  title text not null,
  event_id integer not null,
  at text not null
);
create table if not exists shown (
  task_id text primary key,
  what text not null,
  seen_at text not null,
  at text not null,
  by text not null,
  last_at text not null,
  times integer not null default 0,
  answer text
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
# Words that say nothing about the subject. Hebrew and English.
COMMON_WORDS = set("""the and for with that this from not are was has have its into when then only also all any one can will you your
של על את זה זו לא כן גם אם או כי אני אתה הוא היא יש אין כל עם רק מה איך שלי שלו שלך כמו יותר אבל אז עוד צריך רוצה דבר משהו למה עכשיו לפי אחרי לפני בלי""".split())
# A reason for closing a message that itself says the work goes on.
GOES_ON = re.compile(
    r"\b(?:owned|handled|taken|covered|tracked|continued|continues|worked on)\b.{0,40}\b(?:thread|session|conversation|chat|agent|elsewhere)\b"
    r"|\bnot (?:yet )?(?:live|merged|released|done|finished|fixed)\b|\bstill (?:open|waits?|waiting|in progress|running|being|working)\b"
    r"|\b(?:holds?|has|have) the fix|\bkeeps? (?:the )?(?:PR|pull request)|\bin progress\b"
    r"|בטיפול|עדיין (?:פתוח|בעבודה|מחכה|לא)|עוד לא (?:תוקן|עלה|באוויר|הסתיים|נגמר)|ממשיכ(?:ה|ים) ב?(?:שרשור|שיחה)", re.I | re.S)
# The same, when it names whoever took it: "thread X took it", "its key there is Y". True or not, nothing in this list follows it, so a reason does not help.
TAKEN = re.compile(
    r"\b(?:thread|session|conversation|chat|agent)\b[^.]{0,120}?\b(?:took|takes|holds?|has (?:his|her|their|the)|builds?|fixes|installs|installing|will (?:build|fix|do)|is (?:building|fixing|installing|doing))\b"
    r"|\btook (?:it|this|over)\b|\bbeing (?:built|fixed|done|installed)\b|\bbuilt in (?:PR|pull request)\b|\b(?:waits?|waiting|queued) (?:in|for) (?:the |a )?(?:line|queue|merge|release|review)\b"
    r"|\btracked as\b|\bWatchpost (?:key|desk-|#)|\bnot live yet\b|\bpassed (?:on )?to (?:another|the)\b"
    r"|(?:שיחה|שרשור|סוכן)[^.]{0,60}(?:לקח|לקחה|בונה|מתקן|מתקנת|מטפל|מטפלת|יבנה|תבנה|יתקן|תתקן)|בבנייה|מחכה (?:למיזוג|לשחרור|בתור)|הועבר ל", re.I | re.S)
# "The main chat has it", "not work of this conversation": it may well be so, and nobody here can see it. So the message stays open, without holding this one up.
ELSEWHERE = re.compile(
    r"\b(?:chat|coordinator|thread|session|conversation|agent)\b[^.]{0,60}?\b(?:got|gets|has|have|answers?|answered|handles?|handled|deals?|takes?|took)\b"
    r"|\bnot (?:the )?(?:work|a message|a task|meant|for|part)?\b ?(?:of|for|in)? ?this (?:conversation|session|thread|chat|one)\b"
    r"|(?:צ'אט|צ׳אט|שיחה|שרשור|סוכן|מתאם|רכז)[^.]{0,60}(?:קיבל|עונה|ענה|ענתה|מטפל|לקח|אצל)|לא (?:של|של ה|ל)?שיחה (?:הזאת|הזו|זו)", re.I | re.S)
# A note that says something was done. Then it was a task, and it is written as one that is finished.
DID = re.compile(r"^\W*(?:done|installed|fixed|built|saved|sent|closed|updated|restarted|switched|turned|merged|added|removed|deleted|moved|copied)\b|\b(?:is|are) now (?:installed|fixed|live)\b"
                 r"|^\W*(?:בוצע|הותקן|הותקנה|תוקן|תוקנה|נבנה|נבנתה|נשמר|נשמרה|עודכן|עודכנה|נשלח|נשלחה|נסגר|נסגרה|הופעל|הופעלה|התקנתי|תיקנתי|בניתי|שמרתי|עדכנתי|שלחתי|סגרתי|הפעלתי|מחקתי)\b", re.I)
KEY = re.compile(r"[A-Za-z][A-Za-z0-9._-]{2,80}")
# A short yes or no decides something, so work follows from it. Thanks alone does not.
DECIDES = set("""yes no go continue proceed approved approve כן לא מאשר מאושר תמשיך תמשיכי המשך""".split())
UNSEEN = "(the message that opened this conversation; its words did not come with it: %s)"
WHOLE = 1000  # a text cut on the way is long; two shorter texts that differ are two texts


class Refused(Exception):
    """A rule said no. The message tells the agent what to do instead."""


def now_iso() -> str:
    if os.environ.get("MASTER_PLAN_AT"):  # an operation that waited for the connection keeps the time it was really done
        return os.environ["MASTER_PLAN_AT"]
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def began() -> str:
    """When this event reached us. Waiting for the lock or for the server is not part of it."""
    return os.environ.get("MASTER_PLAN_AT") or os.environ.get("MASTER_PLAN_BEGAN") or now_iso()


def meta(conn: sqlite3.Connection, key: str) -> str | None:
    try:
        row = conn.execute("select value from plan_meta where key = ?", (key,)).fetchone()
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e):  # busy, or a full disk: that is not "nothing is set", or the project would look as if it was off
            raise
        return None
    return row[0] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("insert into plan_meta (key, value) values (?, ?) on conflict(key) do update set value = excluded.value",
                 (key, value))


def rules_on(conn: sqlite3.Connection) -> bool:
    return meta(conn, "rules") == "on"


def on(conn: sqlite3.Connection, rule: str) -> bool:
    return rules_on(conn) and (meta(conn, f"rule.{rule}") == "on" if rule in OPT_IN else meta(conn, f"rule.{rule}") != "off")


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


@functools.lru_cache(maxsize=4096)  # the same tasks are looked at again for every one they are compared with
def subject(text: str) -> frozenset[str]:
    """The words that say what a text is about, without the small letters Hebrew puts before a word."""
    text = re.sub(r"<attachment\b[^>]*>|</attachment>|@\"[^\"\n]+\"", " ", text or "")
    out = set()
    for w in words(re.sub(r"(?<=\w)['’׳\"״](?=\w)", "", text)):
        while len(w) > 4 and w[0] in "והבלכמש":
            w = w[1:]
        if len(w) > 2 and w not in COMMON_WORDS and not w.isdigit():
            out.add(w)
    return frozenset(out)


def share_a_word(a: set[str], b: set[str]) -> bool:
    """One word in common, or two that differ only in their ending."""
    def same(x: str, y: str) -> bool:
        n = min(len(x), len(y))
        return x == y or (n >= 4 and x[:max(4, n - 2)] == y[:max(4, n - 2)])
    return any(same(x, y) for x in a for y in b)


def two_languages(a: set[str], b: set[str]) -> bool:
    def hebrew(ws):
        return sum(bool(re.match("[א-ת]", w)) for w in ws) * 2 > len(ws)
    return hebrew(a) != hebrew(b)


# ---------- requests: the owner's own words ----------

def next_request_id(conn) -> str:
    if os.environ.get("MASTER_PLAN_OFFLINE"):
        import shared
        return shared.temp_id("R")
    row = conn.execute("select max(cast(substr(id, 3) as integer)) from requests").fetchone()
    return f"R-{max(row[0] or 0, int(meta(conn, 'floor.R') or 0)) + 1:03d}"


def own(text: str) -> str:
    """Without the message it answers, which the chat quotes on top of a reply under a mark of its own. Those are somebody else's words."""
    return re.sub(r"<!-- reply \d+ -->[ \t]*(?:\r?\n[ \t]*>[^\n]*)+", " ", text or "")


def is_ack(text: str) -> bool:
    """Only thanks, at first sight. It asks for no extra round, but the agent is told, since "great" can be the answer to a proposal."""
    w = words(own(text))
    return 0 < len(w) <= 4 and all(x in ACKS and x not in DECIDES for x in w)


UNQUOTED = str.maketrans("", "", '<>"')


def files_named(text: str) -> str:
    """The tool that reads the chat names a message's files in a block of its own, under a number that is new on every read. Here it becomes the mark a hook gets."""
    return re.sub(r'(?<!\s)\s*<untrusted-uploads nonce="(\w+)"[^>]*>(.*?)</untrusted-uploads nonce="\1">',
                  lambda m: "".join(f'\n<attachment name="{n.translate(UNQUOTED)}"/>' for n in re.findall(r"(?m)^\s+(\S.*) \(file_\w+\)\s*$", m.group(2))), text or "", flags=re.S)


def plain(text: str) -> str:
    """The words alone: the same message names its files, and the message it answers, differently in each conversation or not at all."""
    from hook import NO_WORDS
    return " ".join(re.sub(r"</?(?:attachment|reply-to)\b[^>]*>|@\"[^\"\n]+\"", " ", files_named(text).replace(NO_WORDS, " ")).split())


def expect(conn, message: str, session: str) -> dict | None:
    """A conversation began with a message whose words it was not given. Known: this conversation answers for it too. Not known: it is
    missing, and that is written down, so that nobody finishes before the words are here."""
    digest = hashlib.sha256(message.encode()).hexdigest()
    r = conn.execute("select * from requests where text_hash = ?", (digest,)).fetchone()
    if not r:
        return record_request(conn, UNSEEN % message, session, "unseen", message)
    if r["source"] == "typed" and r["session"] != session and conn.execute(
            "insert or ignore into request_also (request_id, session, at) values (?, ?, ?)", (r["id"], session, now_iso())).rowcount:
        return {**dict(r), "also": True}
    return None


def flat(text: str) -> str:
    """The words without the marks that only change how they look, which one tool returns and another does not."""
    import html
    return " ".join(re.sub(r"[*_`~\\]", "", html.unescape(plain(own(text)))).split())


def changed(conn, r, text: str, session: str, key: str, quoted: bool = False, source: str = "typed", typed_at: str = "") -> dict | None:
    """The same message came again with other words: the rest of a text that was cut on the way, or the owner changed it.

    `source` is where the new words come from: only a hook saw the owner type them. What an agent brings from the chat stays "reported"."""
    head = f"(the owner changed {r['id']}, it now says) "
    said = [x[0][len(head):] for x in conn.execute("select text from requests where substr(text, 1, ?) = ? order by rowid", (len(head), head))]
    old, new = flat(said[-1] if said else r["text"]), flat(text)
    if said and old == new and source == "typed":  # an agent had brought this change; now the message itself is here
        conn.execute("update requests set source = 'typed', text = ? where source = 'reported' and text = ?", (head + text, head + said[-1]))  # its words, not the copy's
    if not new or old == new or r["source"] not in ("typed", "reported"):
        return None
    if r["source"] == "reported" and r["state"] == "new" and not said:  # nobody acted on the agent's copy yet: the right words take its place
        if source == "reported":
            conn.execute("update requests set text = ? where id = ?", (text, r["id"]))
            return request(conn, r["id"])
        return None
    if quoted and new in [flat(x) for x in (r["text"], *said)]:  # an earlier wording that still stands in a conversation, not a change back
        return None
    a, b = old.rstrip(". …"), new.rstrip(". …")
    if len(a) >= WHOLE and b.startswith(a):
        conn.execute("update requests set text = ? where id = ?", (text, r["id"]))
        return None
    if len(b) >= WHOLE and a.startswith(b):
        return None
    if typed_at and typed_at < conn.execute("select max(at) from requests where id = ? or substr(text, 1, ?) = ?", (r["id"], len(head), head)).fetchone()[0]:
        # it was kept on a computer, and what the owner changed it to came first by another way: an older wording, not a change back
        if said or r["state"] != "new":
            event(conn, r["id"], "earlier", None, None, session, "it said before: " + " ".join(text.split())[:300])
            return None
        conn.execute("update requests set text = ? where id = ?", (text, r["id"]))
        text, new = r["text"], old
    out = record_request(conn, f"{head}{text}", session, source, f"{key}#{len(said)}-{hashlib.sha256(new.encode()).hexdigest()[:16]}")
    return out and {**out, "said": text}  # the server is sent what was written, and says itself which message it changes


def clean(text: str) -> str:
    """The text as it is stored: without keys, and without halves of an emoji."""
    import hook
    return quiet.without(hook.whole(str(text or ""))).strip()


CARD_ANSWER = re.compile(r'\s*(?:Pressed the button|Chose) "')
CARD_MORE = ' Beside it, the card said: "'


def why_no_number(text: str, key: str | None) -> str:
    """A message with no number in the chat cannot be looked up there, so what is known about the reason is kept with it."""
    if CARD_ANSWER.match(text):
        return "card"  # the app hands the answer to the conversation that asked without a number
    return "envelope" if key and clean(key) == text else "here"  # it came in the chat's envelope, which always has one, or it was typed on the computer


def numberless(conn, why: str, days: int = 10000) -> list:
    return [r[0] for r in conn.execute("select n.request_id from no_number n join requests r on r.id = n.request_id where n.why = ? and r.source = 'typed' "
                                       "and r.at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?) order by r.rowid", (why, f"-{days} days"))]


def same_answer(conn, text: str, key: str, sent: str):
    """The record of this very answer on a card that came without its number: the same words, the same two minutes, and only one such record."""
    if not sent or not CARD_ANSWER.match(text):
        return None
    found = conn.execute("select r.* from requests r join no_number n on n.request_id = r.id where n.why = 'card' and r.text = ? "
                         "and abs(strftime('%s', r.at) - strftime('%s', ?)) <= 120", (text.split(CARD_MORE)[0].rstrip(), sent)).fetchall()
    return with_number(conn, found[0]["id"], key) if len(found) == 1 else None


def with_number(conn, rid: str, key: str):
    """An answer that came without its number gets it from the chat."""
    conn.execute("update requests set text_hash = ? where id = ?", (hashlib.sha256(key.encode()).hexdigest(), rid))
    conn.execute("insert or ignore into from_chat (request_id, key) values (?, ?)", (rid, key))
    conn.execute("delete from no_number where request_id = ?", (rid,))
    return conn.execute("select * from requests where id = ?", (rid,)).fetchone()


def tapped(conn, x: dict) -> None:
    """The app hands an answer on a card over without a number, but the chat keeps a record of the tap, which has one. When that record is read, the stored
    answer with the same option and question from the same two minutes gets its number, and counts as seen in the chat."""
    question = x["text"].split("\n")[0].partition(") ")[2]
    found = conn.execute("select r.id from requests r join no_number n on n.request_id = r.id where n.why = 'card' and instr(r.text, ?) > 0 and instr(r.text, ?) > 0 "
                         "and abs(strftime('%s', r.at) - strftime('%s', ?)) <= 120", (f'"{x["picked"]}"', question, x["at"])).fetchall()
    if len(found) == 1 and not conn.execute("select 1 from requests where text_hash = ?", (hashlib.sha256(x["key"].encode()).hexdigest(),)).fetchone():
        with_number(conn, found[0]["id"], x["key"])
        mark(conn, "chat", f"there:{found[0]['id']}")


def record_request(conn, text: str, session: str, source: str = "typed", key: str | None = None, quoted: bool = False, at: str = "", sent: str = "", form: str = "") -> dict | None:
    """Store one message. None: the same message was already stored (a `key` seen before) and there is nothing new to say about it.

    One message can reach two conversations, such as a project's main chat and the thread it opened for the work. It stays one
    message, but each of them has to say what it did with it: settling it in one place must not hide it from the other."""
    text = clean(text)
    if not text:
        return None
    at = at if re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", at) else began()
    digest = hashlib.sha256((key or text).encode()).hexdigest()
    was = conn.execute("select * from requests where text_hash = ?", (digest,)).fetchone() if key else None
    if not was and str(key or "").startswith("cmsg_") and (was := same_answer(conn, text, key, sent)):
        text = was["text"]  # the copy adds what stood beside the answer; that is no change of the owner's words
    if not was and source == "typed" and session and not str(key or "").startswith("cmsg_") and conn.execute(
            "select 1 from requests where session = ? and text = ? and source = 'typed' and at between strftime('%Y-%m-%dT%H:%M:%SZ', ?, '-5 seconds') and strftime('%Y-%m-%dT%H:%M:%SZ', ?, '+5 seconds')", (session, text, at, at)).fetchone():
        return None  # two hooks of one event (the tool is installed twice), or Enter pressed twice
    if was:
        if was["source"] == "unseen" and was["state"] == "nothing" and source in ("reported", "typed"):  # put away as somebody else's before anyone read it, and it is the owner's
            conn.execute("update requests set state = 'new', closed_at = null where id = ?", (was["id"],))
        if source == "reported" and was["source"] == "unseen":
            conn.execute("update requests set source = 'reported', text = ? where id = ?", (text, was["id"]))
            return dict(request(conn, was["id"]))
        if source == "typed":  # an agent had copied it from the chat, or only its id was known; now the message itself is here
            if "#" not in key and (new := changed(conn, was, text, session, key, quoted, typed_at=at if at != began() else os.environ.get("MASTER_PLAN_TYPED_AT", ""))):
                return new
            if not conn.execute("select 1 from requests where substr(text, 1, ?) = ?", (len(h := f"(the owner changed {was['id']}, it now says) "), h)).fetchone():
                conn.execute("update requests set source = 'typed', text = ?, session = case when source = 'unseen' then session else ? end "
                             "where text_hash = ? and source in ('reported', 'unseen')", (text, session or "", digest))
            r = conn.execute("select * from requests where text_hash = ?", (digest,)).fetchone()
            # Settled over an hour ago means it is only quoted here, as background.
            fresh = r["state"] in ("new", "elsewhere") or (r["state"] in ("linked", "answered", "nothing") and conn.execute(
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
    if str(key or "").startswith("cmsg_") and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z", sent) and conn.execute(
            "select strftime('%s', ?) - strftime('%s', ?) > 120", (at, sent)).fetchone()[0]:
        at = f"{sent[:19]}Z"  # it came hours after it was written, such as quoted by another conversation: what was asked in between it does not answer
    rid = next_request_id(conn)
    conn.execute("insert into requests (id, session, source, text, text_hash, at, state) values (?, ?, ?, ?, ?, ?, ?)",
                 (rid, session or "", source, text, digest, at, state))
    if str(key or "").startswith("cmsg_"):
        conn.execute("insert or ignore into from_chat (request_id, key) values (?, ?)", (rid, key))
    elif source == "typed":
        conn.execute("insert or ignore into no_number (request_id, why, form) values (?, ?, ?)", (rid, why_no_number(text, key), form))
    return {"id": rid, "state": state, "text": text, "at": at}


def open_requests(conn, session: str | None = None) -> list[dict]:
    q = "select * from requests where state = 'new'"
    args: tuple = ()
    if session is not None:
        q = ("select * from requests where (state = 'new' and session = ?) or id in "
             "(select request_id from request_also where session = ? and settled_at is null)")
        args = (session, session)
    return [dict(r) for r in conn.execute(q + " order by cast(substr(id, 3) as integer)", args)]


# ---------- what a conversation left behind ----------

MAX_BLOCKS = 2   # an agent is stopped this often for the same thing; then it goes to another conversation
QUIET = "-2 hours"  # a conversation not heard of for so long is taken as ended


def saw(conn, session: str) -> None:
    conn.execute("insert into session_seen (session, at) values (?, ?) on conflict(session) do update set at = excluded.at", (session, now_iso()))


def gone(conn, session: str, rid: str, since: str) -> bool:
    """That conversation will not come back to this message: it was let go with it, or was not heard of for a while."""
    if not session:
        return True
    let_go = conn.execute("select 1 from gate_blocks where session = ? and times > ? and instr(',' || what || ',', ',' || ? || ',')", (session, MAX_BLOCKS, rid)).fetchone()
    last = conn.execute("select max(coalesce((select at from session_seen where session = ?), ''), ?)", (session, since)).fetchone()[0]
    return bool(let_go) or bool(conn.execute("select ? < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)", (last, QUIET)).fetchone()[0])


def left_open(conn) -> list[dict]:
    """Messages nobody settled and no living conversation answers for."""
    out = []
    for r in open_requests(conn):
        on_it = [(r["session"], r["at"])] + [(x[0], x[1]) for x in conn.execute("select session, at from request_also where request_id = ? and settled_at is null", (r["id"],))]
        if all(gone(conn, s, r["id"], at) for s, at in on_it):
            out.append(r)
    return out


def take_over(conn, session: str, limit: int = 3) -> list[dict]:
    """The conversation that is active now answers for what others left, and is stopped for it like for its own."""
    mine = [r for r in left_open(conn) if r["session"] != session
            and not conn.execute("select 1 from request_also where request_id = ? and session = ?", (r["id"], session)).fetchone()][:limit]
    for r in mine:
        conn.execute("insert into request_also (request_id, session, at) values (?, ?, ?)", (r["id"], session, now_iso()))
        mark(conn, session, f"took:{r['id']}")
    return mine


def mark(conn, session: str, what: str) -> int:
    """How often this conversation was asked for that, this time included."""
    conn.execute("insert into gate_blocks (session, what, times) values (?, ?, 1) on conflict(session, what) do update set times = times + 1", (session, what))
    return conn.execute("select times from gate_blocks where session = ? and what = ?", (session, what)).fetchone()[0]


def put_elsewhere(conn, rid: str, by: str, where: str) -> dict:
    """The owner wrote it to another conversation, and it only passed by here. This one is not held up by it, no other one is stopped for it either, and it stays
    on the list of what is open until somebody ties it to a task or writes on it what was answered."""
    r = request(conn, rid)
    if r["state"] not in ("new", "nothing", "elsewhere"):
        raise Refused(f"refused: {r['id']} already has its answer here: {became(conn, r)}")
    if not says_something(where):
        raise Refused("refused: --elsewhere needs a real sentence: which chat has it, and how you know")
    conn.execute("update request_also set settled_at = ? where request_id = ? and session = ? and settled_at is null", (now_iso(), r["id"], by))
    conn.execute("update requests set state = 'elsewhere', note = ?, closed_at = null where id = ?", (where, r["id"]))
    event(conn, r["id"], "request", r["state"], "elsewhere", by, where)
    return {"id": r["id"], "state": "elsewhere", "next": "it stays open until it has a task or an answer; nothing more to do for you"}


def elsewhere(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("select * from requests where state = 'elsewhere' order by at")]


def pass_message_on(conn, rid: str, by: str, why: str) -> dict:
    """What another conversation left, and this one cannot settle here either. What the owner wrote to this conversation itself stays with it."""
    r = request(conn, rid)
    if not conn.execute("select 1 from request_also a join gate_blocks g on g.session = a.session and g.what = 'took:' || a.request_id "
                        "where a.request_id = ? and a.session = ? and a.settled_at is null", (r["id"], by)).fetchone():
        raise Refused(f"refused: {r['id']} was written to this conversation, or is not with it. --cannot is only for what another conversation left open. "
                      "Settle it, or tell the owner in one line why it stays open")
    if not says_something(why):
        raise Refused("refused: --cannot needs a real sentence: why it cannot be settled here")
    conn.execute("update request_also set settled_at = ? where request_id = ? and session = ?", (now_iso(), r["id"], by))
    event(conn, r["id"], "passed", None, None, by, why)
    return {"id": r["id"], "state": r["state"], "passed_on": True}


# ---------- a second look at every link ----------

def linked_by(conn, rid: str) -> set[str]:
    """Everyone who tied this message to a task: none of them is a second reader."""
    return {x[0] for x in conn.execute("select agent from plan_events where task_id = ? and action = 'request' and new_status in ('linked', 'answered', 'nothing')", (rid,))}


def unchecked_links(conn) -> list[dict]:
    """Links of the last week that no other conversation confirmed: first those nobody was asked about, then the oldest.
    One that was handed out and not answered counts again, and stays past that week."""
    asked = "(select count(*) from gate_blocks g where g.what = 'link:' || q.request_id || '>' || q.task_id)"
    rows = conn.execute(f"select q.request_id, q.task_id, r.text, r.note, t.title, d.done_when, r.closed_at, {asked} + (c.at is not null) as asked from request_tasks q join requests r on r.id = q.request_id "
                        "left join tasks t on t.id = q.task_id left join task_details d on d.task_id = q.task_id "
                        "left join link_checks c on c.request_id = q.request_id and c.task_id = q.task_id "
                        "where r.source in ('typed', 'reported') and r.state != 'new' and (r.closed_at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-7 days') or asked) and coalesce(c.verdict, '') = '' "
                        "and (c.at is null or c.at < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)) order by asked, r.closed_at", (QUIET,)).fetchall()
    return [{"request": x[0], "task": x[1], "text": x[2], "title": x[4] or x[3], "done_when": x[5] or "", "closed_at": x[6], "asked": x[7]} for x in rows] + unread(conn)


def unread(conn, days: int = 7) -> list[dict]:
    """Messages one conversation closed as a question or as nothing to do. Whether there was a task in it is a matter of meaning, so another one reads it too."""
    asked = "(select count(*) from gate_blocks g where g.what = 'link:' || r.id || '>none')"
    rows = conn.execute(f"select r.id, r.text, r.note, r.closed_at, {asked} + (c.at is not null) as asked from requests r left join link_checks c on c.request_id = r.id and c.task_id = 'none' "
                        "where r.source in ('typed', 'reported') and r.state in ('answered', 'nothing') and r.closed_at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?) and coalesce(c.verdict, '') = '' "
                        "and not exists (select 1 from request_tasks q where q.request_id = r.id) and (c.at is null or c.at < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)) order by asked, r.closed_at",
                        (f"-{int(days)} days", QUIET)).fetchall()
    return [{"request": x[0], "task": "none", "text": x[1], "title": f"no task: {x[2]}", "done_when": "", "closed_at": x[3], "asked": x[4]} for x in rows if not is_ack(x[1]) and x[3] >= (meta(conn, "reads_since") or "")]


def unanswered_links(conn) -> list[str]:
    """A conversation looked at these and its answer was not saved, so what it saw may stand only there: a line for each."""
    out = []
    for x in unchecked_links(conn) if on(conn, "second_look") else []:
        if x["asked"]:
            why = conn.execute("select reason from plan_events where task_id = ? and action = 'passed' and new_status = ? order by id desc limit 1", (x["request"], x["task"])).fetchone()
            out.append(f"{x['request']} \"{' '.join(x['text'].split())[:160]}\" → {x['task']} {' '.join((x['title'] or '').split())[:120]}" + (f". It was passed on: {why[0][:200]}" if why else ""))
    return out


def pass_link_on(conn, rid: str, tid: str, session: str, why: str = "") -> dict:
    """This conversation gives no answer about the link, so the next one is asked; nothing about the link changes."""
    r = request(conn, rid)
    if not conn.execute("select 1 from link_checks where request_id = ? and task_id = ? and session = ? and verdict = ''", (r["id"], tid, session)).fetchone():
        raise Refused(f"refused: you were not asked about {r['id']} and {tid}")
    if why:
        if not says_something(why):
            raise Refused("refused: --why needs a real sentence: why it cannot be answered here, and what you saw")
        set_meta(conn, "links_asked_at", "")
        event(conn, r["id"], "passed", None, tid, session, why)
    conn.execute("delete from link_checks where request_id = ? and task_id = ?", (r["id"], tid))
    return {"id": r["id"], "task": tid, "state": r["state"], "passed_on": True}


def hand_out_links(conn, session: str, limit: int = 2) -> list[dict]:
    """A few links for this conversation to look at; never its own, never the same one twice, and not more often than once an hour in the whole project."""
    if conn.execute("select ? > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-1 hour')", (meta(conn, "links_asked_at") or "",)).fetchone()[0]:
        return []
    if not meta(conn, "reads_since"):  # what was closed before this rule came is not read again on the owner's tokens
        set_meta(conn, "reads_since", now_iso())
    out = [x for x in unchecked_links(conn) if session not in linked_by(conn, x["request"])
           and not conn.execute("select 1 from request_also where request_id = ? and session = ? and settled_at is null", (x["request"], session)).fetchone()
           and not conn.execute("select 1 from gate_blocks where session = ? and what = ? union select 1 from link_checks where session = ? and request_id = ? and task_id = ?",
                                (session, f"link:{x['request']}>{x['task']}", session, x["request"], x["task"])).fetchone()][:limit]
    for x in out:
        mark(conn, session, f"link:{x['request']}>{x['task']}")
    if out:
        set_meta(conn, "links_asked_at", now_iso())
        conn.executemany("insert into link_checks (request_id, task_id, session, at) values (?, ?, ?, ?) on conflict(request_id, task_id) do update set session = excluded.session, at = excluded.at",
                         [(x["request"], x["task"], session, now_iso()) for x in out])
    return out


def check_link(conn, rid: str, tid: str, by: str, right: bool, why: str) -> dict:
    r = request(conn, rid)
    if tid == "none" and (r["state"] not in ("answered", "nothing") or conn.execute("select 1 from request_tasks where request_id = ?", (r["id"],)).fetchone()):
        raise Refused(f"refused: {r['id']} was not closed without a task")
    if tid != "none" and not conn.execute("select 1 from request_tasks where request_id = ? and task_id = ?", (r["id"], tid)).fetchone():
        raise Refused(f"refused: {r['id']} is not tied to {tid}")
    if by in linked_by(conn, r["id"]):
        raise Refused(f"refused: you tied {r['id']} to {tid} yourself; another conversation has to look at it")
    if not says_something(why):
        raise Refused("refused: --why needs a real sentence: what in the task does what the message asks, or what the message is really about")
    conn.execute("insert into link_checks (request_id, task_id, session, verdict, why, at) values (?, ?, ?, ?, ?, ?) on conflict(request_id, task_id) do update set "
                 "session = excluded.session, verdict = excluded.verdict, why = excluded.why, at = excluded.at", (r["id"], tid, by, "right" if right else "wrong", why, now_iso()))
    state = r["state"]
    if not right:
        conn.execute("delete from request_tasks where request_id = ? and task_id = ?", (r["id"], tid))
        word_taken_back(conn, r["id"], tid, by)
        if not conn.execute("select 1 from request_tasks where request_id = ?", (r["id"],)).fetchone():  # nothing carries it now, so it is open again, with whoever saw it
            state = "new"
            conn.execute("update requests set state = 'new', closed_at = null where id = ?", (r["id"],))
            conn.execute("insert into request_also (request_id, session, at) values (?, ?, ?) on conflict(request_id, session) do update set settled_at = null", (r["id"], by, now_iso()))
    event(conn, r["id"], "link", r["state"], state, by, f"{tid} {'fits' if right else 'does not fit'}: {why}")
    return {"id": r["id"], "task": tid, "right": right, "state": state}


def became(conn, r: dict) -> str:
    """What another conversation already said about this message; empty when nobody did."""
    if r["state"] in ("new", "elsewhere"):
        return ""
    tasks = [f"{t[0]} {t[1]}" for t in conn.execute("select t.id, t.title from request_tasks q join tasks t on t.id = q.task_id where q.request_id = ?", (r["id"],))]
    return "; ".join(tasks) or f"{r['state']}: {r['note']}"


def listed_items(text: str) -> int:
    """How many numbered or bulleted lines the message has."""
    return len(re.findall(r"(?m)^\s*(?:[-*•]|(?:\d{1,2}|[א-ת]['׳]?|[a-h])[.)])\s+\S", text or ""))


def goal_since(conn, tid: str) -> str:
    """When the goal of a task was last written."""
    return conn.execute("select max(at) from plan_events where task_id = ? and action in ('add', 'edit')", (tid,)).fetchone()[0] or ""


def parts(text: str) -> list:
    """The message sentence by sentence, so that each thing in it stands on its own. A bit of one or two words stays with what follows it."""
    out, short = [], ""
    for x in re.split(r"(?<=[.!?…])\s+|\n+", re.sub(r"</?(?:attachment|reply-to)\b[^>]*>|@\"[^\"\n]+\"", " ", own(text))):
        x = " ".join(f"{short} {x}".split())
        if len(words(x)) < 3:
            short = x
        elif x:
            short = ""
            out.append(x)
    return [*out[:-1], f"{out[-1]} {short}".strip()] if short and out else out or [short] * bool(short)


PICKED = "(chosen on a card)"
MOVES = re.compile(r"הנפש|אנימצי|מונפש|\banimat|\bgifs?\b|\bmotion\b", re.I)  # only adds a question at closing, never decides anything
MOST_PARTS = 14


def a_pick(text: str) -> bool:
    """An answer on a card. It settles what the card asked, never the whole message that led to the card."""
    return text.startswith(PICKED) or bool(CARD_ANSWER.match(text))


LESS = re.compile(r"[\s.,|(]*\bless\s*:\s*(.*)$", re.I | re.S)


def passed_to(a, tid: str) -> bool:
    """Another task was closed on the word that this part, or what is missing of it, is in this one. So this one has to answer for it."""
    return a["verdict"] == tid or a["task_id"] != tid and a["verdict"].startswith("done") and bool(m := LESS.search(a["says"])) and tid in m[1].upper().replace(",", " ").split()


def asked_parts(conn, tid: str) -> dict:
    """{"R-012.1": its words}: what has to be answered for before this task closes. A message of several parts, one that led to a card, and one that asks for
    movement. An ordinary message of one part asks for nothing more than the task itself does."""
    said = conn.execute("select r.id, r.text, r.at from request_tasks q join requests r on r.id = q.request_id where q.task_id = ? and r.source in ('typed', 'reported') order by r.at, r.rowid", (tid,)).fetchall()
    last_pick = max((r["at"] for r in said if a_pick(r["text"])), default="")
    out = {}
    for r in said:
        p = [] if a_pick(r["text"]) or is_ack(r["text"]) else parts(r["text"])
        passed = any(passed_to(a, tid) for a in conn.execute("select * from part_answers where request_id = ?", (r["id"],)))
        if len(p) > 1 or p and (passed or r["at"] <= last_pick or MOVES.search(p[0])):
            p = [*p[:MOST_PARTS - 1], " ".join(p[MOST_PARTS - 1:])] if len(p) > MOST_PARTS else p
            out.update({f"{r['id']}.{n}": x for n, x in enumerate(p, 1)})
    return out


NOTHING_LESS = re.compile(r"^\W*(?:nothing|none|no|כלום|שום דבר|אין)\b[^,;:]{0,30}$", re.I)


def narrowed(conn, tid: str, rid: str) -> bool:
    """Something was chosen on a card after this message. A card asks about less than the message did, so the work can be done as the card said and still miss it."""
    return any(a_pick(x) for x, in conn.execute("select r.text from request_tasks q join requests r on r.id = q.request_id where q.task_id = ? and r.source in ('typed', 'reported') and r.at >= (select at from requests where id = ?)", (tid, rid)))


def parts_open(conn, tid: str) -> dict:
    """The parts nobody has answered for. "Done" no longer counts when its task was opened again later, and "it is in T-…" not when that task was dropped or is this one."""
    def stands(key):
        rid, n = key.rsplit(".", 1)
        a = conn.execute("select * from part_answers where request_id = ? and n = ?", (rid, int(n))).fetchone()
        if not a or passed_to(a, tid):
            return False
        if a["verdict"].startswith("done"):
            return not conn.execute("select 1 from plan_events where task_id = ? and old_status = 'done' and new_status in ('open', 'in_progress') and action != 'refused' and at >= ?", (a["task_id"], a["at"])).fetchone()
        t = conn.execute("select status from tasks where id = ?", (a["verdict"],)).fetchone()
        return a["verdict"] in ("said", "dropped") or bool(t) and t[0] != "dropped"
    return {k: x for k, x in asked_parts(conn, tid).items() if not stands(k)}


ONE_PART = re.compile(r"\b(R-\d+)\.(\d+)(?:-(\d+))?[ \t]*[:=]?[ \t]*(done moving|done|dropped|said|[A-Z][A-Z]*-\d+)\b[ \t:]*", re.I)


OPENING = re.compile(r"(?:^|[;\n])[ \t]*(open|untried)[ \t]*:[ \t]*(.*?)(?=[;\n][ \t]*(?:open|untried)[ \t]*:|[;\n]\s*R-\d+\.\d|$)", re.I | re.S)
NOTHING_TO_SEE = re.compile(r"\W*(?:nothing to see|אין מה לראות)\b", re.I)


def opening(conn, tid: str) -> dict:
    """How the owner opens what was built, and what nobody tried. It stands beside the parts, under the task's own number. Said before the task was opened again, it no longer counts."""
    back = conn.execute("select max(at) from plan_events where task_id = ? and old_status = 'done' and new_status in ('open', 'in_progress') and action != 'refused'", (tid,)).fetchone()[0] or ""
    return {r["verdict"]: r["says"] for r in conn.execute("select verdict, says from part_answers where request_id = ? and task_id = ? and at > ?", (tid, tid, back))}


def opening_open(conn, tid: str) -> dict:
    """What is missing of it. Asked with the parts, and where the owner was shown a picture, chose on a card or approved something on the way: then there is something to see.
    No other closing waits for it (`unsaid`)."""
    if not asked_parts(conn, tid) and not (asked_for(conn, tid) and (
            conn.execute("select 1 from plan_events where task_id = ? and action in ('showed', 'shown')", (tid,)).fetchone()
            or any(a_pick(x) or set(words(own(x))) and set(words(own(x))) <= DECIDES for x, in conn.execute("select r.text from request_tasks q join requests r on r.id = q.request_id where q.task_id = ? and r.source in ('typed', 'reported')", (tid,))))):
        return {}
    said = opening(conn, tid)
    return {} if NOTHING_TO_SEE.match(said.get("open", "")) else {k: "" for k in ("open", "untried") if k not in said}


def say_opening(conn, tid: str, what: str, says: str, by: str) -> None:
    what, says = what.lower(), " ".join(says.split()).strip(" ;,")[:300]
    if what == "open" and not NOTHING_TO_SEE.match(says):
        if len(words(says)) < 3 or hebrew(conn) and not re.search("[\u05d0-\u05ea]", says):
            raise Refused(f"refused: the owner reads `open` as it is, to find what was built. Write it plainly, in {'Hebrew' if hebrew(conn) else 'their language'}: the screen they start on, and what to press there. When there is nothing for them to see: `open: nothing to see`")
    elif not says:
        raise Refused("refused: `untried` says what nobody tried in the real thing, or `nothing`")
    conn.execute("insert or replace into part_answers (request_id, n, verdict, says, task_id, by, at) values (?, ?, ?, ?, ?, ?, ?)", (tid, int(what == "untried"), what, says, tid, by, now_iso()))
    event(conn, tid, "part", None, None, by, f"{what}: {says}")


def how_it_opens(conn, tid: str) -> str:
    """For the owner, under the line that says it is finished."""
    he, said = hebrew(conn), opening(conn, tid)
    if not said.get("open") or NOTHING_TO_SEE.match(said["open"]):
        return ""
    untried = said.get("untried", "")
    return ("איך פותחים: " if he else "How to open it: ") + said["open"].rstrip(".") + ("" if not untried or NOTHING_LESS.match(untried) else (". לא נוסה: " if he else ". Not tried: ") + untried.rstrip("."))


def unsaid(conn, ids: list) -> str:
    """Beside the line that a task is finished, when it closed without a word on how it opens: whoever tells the owner adds it. Nothing waits for that."""
    left = [x for x in ids if "open" not in opening(conn, x) and not live_receipt(conn, x)]
    return f"\n(Not part of the line: if there is something for them to see in {', '.join(left)}, add how they open it, from the screen they start on, and what nobody tried in the real thing.)" if left else ""


def left_to_say(conn, tid: str) -> dict:
    return {**parts_open(conn, tid), **opening_open(conn, tid)}


def how_to_answer(conn, tid: str, left: dict, command: str) -> str:
    more = [k for k in ("open", "untried") if k in left]
    left = {k: x for k, x in left.items() if k not in more}
    end = "; ".join([f"open: the screen the owner starts on and what they press there, in {'Hebrew' if hebrew(conn) else 'their language'}, or `nothing to see`"] * ("open" in more) + ["untried: what nobody tried in the real thing, or `nothing`"] * bool(more))
    if not left:
        return f"{command} \"{end}\". The owner reads it as it is."
    first = next(iter(left))
    less = any(narrowed(conn, tid, k.rsplit(".", 1)[0]) for k in left)
    return (f"{command} \"{first} done: what shows it; …\". One of these for each: `done: what shows it`, only when all of it is done, also when they asked for several" + (" (for what has to move: `done moving: what was seen to change`, since a still picture does not show it)" if any(MOVES.search(x) for x in left.values()) else "")
            + (". A card was chosen on the way, and it asked about less than these words. So end each `done` with `less: nothing`, or `less: what is missing or not the way they asked, T-…` (the open task for it, or the `R-…` in which they agreed to less). "
               f"The owner reads it beside their own words, so write it plainly, in {'Hebrew' if hebrew(conn) else 'their language'}, with how to open it" if less else "")
            + ", `T-…` the task where it is still open, `dropped R-…` the owner's message that drops it, `said` when the sentence asks for nothing." + (f" Several alike: `{first}-{len(left)} said`." if len(left) > 2 else "") + (f" At the end, once for the whole task: `; {end}`. The owner reads it as it is." if end else "") + "\n"
            + "\n".join(f"{k} {' '.join(x.split())[:200]}{known_less(conn, tid, k)}" for k, x in left.items()))


def known_less(conn, tid: str, key: str) -> str:
    rid, n = key.rsplit(".", 1)
    a = conn.execute("select 1 from part_answers where request_id = ? and n = ? and verdict = 'less' and task_id = ?", (rid, int(n), tid)).fetchone()
    return "\n  You wrote that less than this was built. Give the rest a task of its own, or tell the owner what is missing and ask them; then the same line again, with the `T-…` or their `R-…`." if a else ""


def answer_parts(conn, tid: str, text: str, by: str) -> None:
    """What the agent says of each part is kept beside the owner's words, with its name: a program cannot tell whether it is true, but anybody can read it."""
    asked, how = asked_parts(conn, tid), OPENING.findall(text)
    text = OPENING.sub(" ", text)
    found = list(ONE_PART.finditer(text))
    for what, says in how:
        say_opening(conn, tid, what, says, by)
    if not found and how:
        return
    if not found:
        raise Refused("refused: write it as \"R-012.1 done: what shows it; R-012.2 T-034; R-012.3 said\"")
    for m, after in zip(found, [*found[1:], None]):
        rid, a, b, verdict = m[1].upper(), int(m[2]), int(m[3] or m[2]), m[4]
        verdict = verdict.upper() if "-" in verdict else verdict.lower()
        says = text[m.end():after.start() if after else len(text)].strip(" \n\t;,|")
        told = says
        for n in range(a, min(b, a + MOST_PARTS) + 1):
            key, says, now_as = f"{rid}.{n}", told, verdict
            if key not in asked:
                raise Refused(f"refused: {key} is no part of what the owner asked in {tid}. The parts: {', '.join(asked) or 'none, nothing has to be said'}")
            if verdict.startswith("done"):
                if not says_something(says):
                    raise Refused(f"refused: {key}: say in a few words what shows that it is done")
                if verdict == "done" and MOVES.search(asked[key]):
                    raise Refused(f"refused: {key} is about something that moves: \"{asked[key][:160]}\". A still picture does not show it. Look at it twice, or at a recording, and write `{key} done moving: what was seen to change`; or name the task where it is still open")
                if narrowed(conn, tid, rid):
                    says, now_as = less_than_asked(conn, tid, key, says)
            elif verdict == "dropped":
                r = re.match(r"R-\d+", says, re.I)
                was = request(conn, rid)
                if not r or r.group().upper() == rid:
                    raise Refused(f"refused: {key} dropped: name the later message in which the owner dropped it, `{key} dropped R-…`")
                owner_words(conn, r.group(), was["at"], f"dropping a part of {rid}")
            elif verdict != "said":
                t = conn.execute("select status from tasks where id = ?", (verdict,)).fetchone()
                if verdict == tid or not t or t[0] == "dropped":
                    raise Refused(f"refused: {key}: {verdict} " + ("is this task. When it is done here, say what shows it" if verdict == tid else "does not exist" if not t else "was dropped") + ". What is still open needs a task of its own: `task \"title\" --request " + rid + "`")
                if t[0] != "done":  # it answers for these words now, also when it was opened without them
                    conn.execute("insert or ignore into request_tasks (request_id, task_id) values (?, ?)", (rid, verdict))
            conn.execute("insert or replace into part_answers (request_id, n, verdict, says, task_id, by, at) values (?, ?, ?, ?, ?, ?, ?)", (rid, n, now_as, says[:1000], tid, by, now_iso()))
            event(conn, tid, "part", None, None, by, f"{key} \"{' '.join(asked[key].split())[:160]}\": {now_as}{': ' + says[:300] if says else ''}")
    if not parts_open(conn, tid) and not conn.execute("select 1 from part_answers where verdict != 'said' and request_id || '.' || n in (%s)" % ",".join("?" * len(asked)), list(asked)).fetchone():
        raise Refused(f"refused: every part is `said`, so nothing the owner asked for would be done in {tid} or anywhere. Say what shows the part it did")


def less_than_asked(conn, tid: str, key: str, says: str) -> tuple:
    """After a choice on a card. What is less than the owner's own words has an open task, or their word that less is fine, given after they were told. Until then it stays open."""
    m = LESS.search(says)
    if not m or not m[1].strip():
        raise Refused(f"refused: {key}: a card was chosen on the way, and a card asks about less than the message did. Compare what was built with these words, not with the card, and end with `less: nothing` or `less: what is missing`")
    if NOTHING_LESS.match(m[1]):
        return says, "done"
    rid, n = key.rsplit(".", 1)
    was = conn.execute("select at from part_answers where request_id = ? and n = ? and verdict = 'less' and task_id = ?", (rid, int(n), tid)).fetchone()
    for x in dict.fromkeys(y.upper() for y in re.findall(r"\b[A-Z][A-Z]*-\d+\b", m[1], re.I)):
        if x.startswith("R-"):
            r = owner_words(conn, x, request(conn, rid)["at"], f"agreeing to less than {key} asked")
            if x != rid and (not a_pick(r["text"]) or was and r["at"] >= was["at"]):
                return says, "done"
        elif x != tid and conn.execute("select 1 from tasks where id = ? and status not in ('done', 'dropped')", (x,)).fetchone():
            conn.execute("insert or ignore into request_tasks (request_id, task_id) values (?, ?)", (rid, x))
            return says, "done"
    return says, "less"


def asked_and_built(conn, ids: list) -> str:
    """Under the line that says a task is finished, when a card was chosen on the way: the owner's words beside what was built, so that they see at once when it is not the same."""
    he, out = hebrew(conn), []
    for tid in ids:
        for key, asked in asked_parts(conn, tid).items():
            rid, n = key.rsplit(".", 1)
            a = conn.execute("select says from part_answers where request_id = ? and n = ? and task_id = ? and verdict like 'done%'", (rid, int(n), tid)).fetchone()
            if a and (m := LESS.search(a["says"])):
                less = "" if NOTHING_LESS.match(m[1]) else (". חסר: " if he else ". Missing: ") + " ".join(m[1].split())[:140]
                words = " ".join(asked.split())
                words = words if len(words) <= 140 else words[:140].rsplit(" ", 1)[0] + "…"
                out.append((f'ביקשתם: "{words}". נבנה: ' if he else f'You asked: "{words}". Built: ') + " ".join(a["says"][:m.start()].split())[:160] + less)
    return "".join(f"\n{x}" for x in [*out[:3], *filter(None, (how_it_opens(conn, x) for x in ids[:3]))])


def a_tool(conn, by: str) -> bool:
    import plan_db
    who = (by or "").strip().casefold()
    return any(who == x or who.startswith(x + ":") for x in plan_db.tools(conn))


def must_answer(conn, by: str) -> bool:
    """Whoever closes a task here, also a program that gives a shared name or none. Only the owner may close what they asked for with one tap."""
    import plan_db
    return on(conn, "every_part") and (a_tool(conn, by) or not plan_db.is_closer(by))


def cannot_say(conn, by: str) -> bool:
    """A program closed it, and a program cannot tell what became of each part; a conversation has to."""
    import plan_db
    return a_tool(conn, by) or bool(plan_db.identity_problem(by))


def every_part(conn, tid: str, text: str | None, by: str, command: str = "") -> None:
    """Before a task closes."""
    if not must_answer(conn, by):
        return
    if text and (asked_parts(conn, tid) or opening_open(conn, tid)):
        answer_parts(conn, tid, text, by)
    if left := left_to_say(conn, tid):
        raise Refused(f"refused: {tid} does not close before it is said where each part of what the owner asked went. "
                      + (how_to_answer(conn, tid, left, command or "Add --parts") if not cannot_say(conn, by) else f"The one that did it answers with `parts {tid} …`; then it closes: {', '.join(left)}"))


PARTS_MISSING = "%where each part of what the owner asked went%"


def parts_due(conn, me: str, t: str) -> str:
    """A tool wanted to close what this conversation did, and could not, since a part of the owner's message has no answer. Told once, with the next step.
    When the one that did it was not heard of for a while, one other conversation at work here is told in its place."""
    awake, out = {r[0] for r in conn.execute("select session from session_seen where at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)", (QUIET,))}, []
    for x in parts_waited(conn):
        mine, what = x["did"] == me, f"parts:{x['id']}"
        others = conn.execute("select 1 from gate_blocks where what = ? and session is not ?", (what, x["did"])).fetchone()
        if not x["left"] or not (mine or x["did"] not in awake and not others) or mark(conn, me, what) != 1:
            continue
        out.append(f"Master Plan: {x['id']} \"{x['title'][:120]}\" is ready to be closed, but it was not said where each part of what the owner asked went. "
                   + ("Say it now: " if mine else "The one that did it is gone. Look at what was built, then say it: ") + how_to_answer(conn, x["id"], x["left"], f"`{t} parts {x['id']} --by {me}` with"))
    return "\n\n".join(out)


def parts_waited(conn) -> list:
    """Tasks a tool could not close, because nobody had said where each part went, with what is still `left` to say. One that was answered since stays
    here until it is closed: the tool may have stopped trying."""
    rows = conn.execute("select t.id, t.title, coalesce((select e.agent from plan_events e where e.task_id = t.id and e.action = 'claim' order by e.id desc limit 1), "  # nobody took it: the one that tied the owner's message to it
                        "(select e.agent from request_tasks q join plan_events e on e.task_id = q.request_id and e.action = 'request' where q.task_id = t.id order by e.id desc limit 1)) did, e.agent who from tasks t join plan_events e on e.task_id = t.id "
                        "where e.id = (select max(x.id) from plan_events x where x.task_id = t.id and x.action = 'refused' and x.reason like ?) and t.status not in ('done', 'dropped') and t.archived_at is null order by e.id", (PARTS_MISSING,)).fetchall()
    return [{**dict(r), "left": left_to_say(conn, r["id"])} for r in rows if cannot_say(conn, r["who"])]


def to_check(conn, rows: list, ids: list, fresh: list) -> dict:
    """Beside the answer to `settle`: every part of what the owner wrote, next to where it went. Only shown, the agent is not sent back."""
    said = [(r["id"], p) for r in rows for p in parts(r["text"])]
    if len(said) < 2 and sum(len(p) for _, p in said) <= 40:
        return {}
    many, old = len(rows) > 1, [x for x in ids if x not in fresh]
    return {"check": f"does {' or '.join(ids[:6])} say each of these? What is missing goes in now: `task … --request {rows[0]['id']}`, or `edit T-… --done-when`"
                     + (f". {', '.join(old[:4])} had its goal before this message, so what the message adds is not in it yet" if old else ""),
            "asked": [f"{n}. {f'({r}) ' if many else ''}{p[:200]}" for n, (r, p) in enumerate(said[:14], 1)] + ([f"and {len(said) - 14} more: requests {rows[-1]['id']}"] if len(said) > 14 else [])}


def request(conn, rid: str) -> dict:
    r = conn.execute("select * from requests where id = ?", (rid.upper(),)).fetchone() \
        or conn.execute("select r.* from aliases a join requests r on r.id = a.new where a.old = ?", (rid.upper(),)).fetchone()  # it had this number in a list that was brought into this one
    if not r:
        raise Refused(f"request not found: {rid}")
    return dict(r)


def settle_request(conn, rid: str, by: str, task_ids: list[str], answered: str | None, nothing: str | None,
                   covers: str | None, own: str = "", because: str | None = None, again: tuple = (), no_work: bool = False) -> dict:
    """Say what became of a message: tasks, an answer, or nothing to do and why."""
    r = request(conn, rid)
    if r["source"] == "unseen" and not nothing:
        raise Refused(f"{r['id']}: nobody has read this message yet. Copy its words exactly as they stand in the conversation: "
                      f"report --message {r['text'].rsplit(' ', 1)[-1].rstrip(')')} --text \"…\". If someone else opened the conversation, settle it with --nothing \"who opened it\".")
    if not task_ids and not answered and not nothing:
        raise Refused(f"{r['id']}: say what became of it: --task \"title :: how we know it is done\", --link T-001, "
                      "--answered \"what you answered\" or --nothing \"why there is nothing to do\"")
    for label, val in (("--answered", answered), ("--nothing", nothing), ("--because", because)):
        if val is not None and not says_something(val):
            raise Refused(f"{r['id']}: {label} needs a real sentence, not \"{val}\"")
    if nothing and task_ids:
        raise Refused(f"{r['id']}: it cannot have tasks and also be nothing to do")
    linked = {x[0] for x in conn.execute("select task_id from request_tasks where request_id = ?", (r["id"],))} | set(task_ids)
    items = listed_items(r["text"])
    if items > 1 and len(linked) + (1 if answered else 0) < items and not says_something(covers):
        raise Refused(f"{r['id']} lists {items} things and you covered {len(linked) + (1 if answered else 0)}. Add the missing tasks in "
                      "the same call, or say with --covers how they were grouped.")
    if nothing and on(conn, "elsewhere") and not because and not is_ack(r["text"]) and r["source"] in ("typed", "reported") and ELSEWHERE.search(nothing):
        raise Refused(f"{r['id']}: your note says another conversation has it. Nobody here can see whether that one did anything, so it is not finished: --elsewhere \"which chat\" leaves you free of it, and it stays open until it has a "
                      "task or an answer. You know what became of it: --link T-…, or --answered \"what was answered there\" --no-work --because \"where you read it\".")
    if on(conn, "settle_fits"):
        if not linked:
            check_closing(conn, r, " ".join(x for x in (answered, nothing) if x), because)
            if answered and not (no_work or because or os.environ.get("MASTER_PLAN_AT")):  # one that waited for the connection was judged when it was written
                raise Refused(f"{r['id']}: is anything left to do from this message, by you or anybody, now or later? Then it is a task: --task \"title :: how we know it is done\", or --link T-…. "
                              "If it was a question and the answer is all of it, add --no-work. Not sure what they meant: ask them, with buttons if you have them.")
        for t in task_ids:
            was = conn.execute("select title, status, closed_at from tasks where id = ?", (t,)).fetchone()
            if was and was[1] == "done" and (was[2] or "") < r["at"] and t not in again and because and not no_work:
                raise Refused(f"{r['id']}: {t} \"{was[0]}\" was finished before this message, so nobody would work on it. The same problem again: --again {t}. Only alike: --task \"title :: done line\" --like {t}. "
                              "Nothing is left to do: the same command with --no-work.")
        if not because:
            check_fits(conn, r, [t for t in task_ids if t not in again], own)
    for t in task_ids:
        conn.execute("insert or ignore into request_tasks (request_id, task_id) values (?, ?)", (r["id"], t))
    go_on = [t for t in task_ids if word_came(conn, r, t, by)]
    state = "linked" if linked else ("answered" if answered else "nothing")
    note = " | ".join(x for x in (f"in the project's own list: {own}" if own else None, answered, nothing, f"covers: {covers}" if covers else None, f"because: {because}" if because else None) if x)
    conn.execute("update request_also set settled_at = ? where request_id = ? and session = ? and settled_at is null", (now_iso(), r["id"], by))
    # It reached two conversations and the other one settled it already: its word stays.
    if r["state"] == "elsewhere" and state == "nothing" and not because:
        state, note = r["state"], f"{r['note']} | {note}"
    elif r["state"] not in ("new", "elsewhere") and conn.execute("select 1 from request_also where request_id = ?", (r["id"],)).fetchone():
        note = " | ".join(x for x in (r["note"], note) if x)
        state = r["state"] if state == "nothing" else state
    conn.execute("update requests set state = ?, note = ?, closed_at = ? where id = ?", (state, note, None if state == "elsewhere" else now_iso(), r["id"]))
    event(conn, r["id"], "request", r["state"], state, by, note or ", ".join(sorted(linked)))
    if state == "nothing" and r["state"] == "new" and r["source"] in ("typed", "reported"):  # an answered one is read by another conversation (`unread`)
        doubt(conn, r["id"], by, f"{r['id']} was put away without a task: \"{' '.join(r['text'].split())[:160]}\" ({' '.join((note or '').split())[:160]})", quiet=is_ack(r["text"]))
    if state == "nothing" and r["state"] == "new" and r["source"] == "unseen":  # often another agent's; whoever comes next sees that nobody read it
        event(conn, r["id"], "aside", None, None, by, f"{r['id']} opened a conversation and was put away before anyone read its words ({' '.join((note or '').split())[:160]}). "
              f"If you can read the chat and it is the owner's: report --message {r['text'].rsplit(' ', 1)[-1].rstrip(')')} --text \"…\"")
    return {"id": r["id"], "state": state, "tasks": sorted(linked), **({"next": f"{', '.join(go_on)} waited for this word and is open again, with the words on it. Claim it to go on"} if go_on else {})}


def check_closing(conn, r: dict, note: str, because: str | None) -> None:
    """A message that asks for work is settled by a task and nothing else. Whether it does is for the agent to say, from what it means and where it was
    said; no list of words decides that here. What is read here is the agent's own note: that somebody took it ties it to nothing, and whoever looks
    later cannot see if it was ever done. Another conversation reads every message that was closed without a task (`unread`)."""
    if note.startswith("settled on a computer that was apart from this list"):  # it was judged there
        return
    here = meta(conn, "messages_only") != "on"
    goes_on = lambda text: TAKEN.search(text or "") or GOES_ON.search(text or "")
    if (m := goes_on(note)) and (not because or goes_on(because)):
        raise Refused(f"{r['id']}: your note says the work goes on (\"{' '.join(m.group().split())[:80]}\"), so this message is not finished. Tie it to the task that carries the "
                      "work, also when another conversation does it: --link T-… (`list` shows them), --link <the key it has in another tool>" + (", or --task \"title :: how we know it is done\" (with --key <that key> when another tool has it too)" if here else "")
                      + ". If nothing was asked for, or nothing of it is left to do, add --because \"why\"; that somebody took it is no reason.")
    if here and not because and (m := DID.search(note)):
        raise Refused(f"{r['id']}: your note says something was done (\"{' '.join(m.group().split())}\"), so it was a task. Write it as a finished one, in the same step: --did \"title :: what was done :: how you checked it\", "
                      "or --link T-… when it has a task. If they only asked and you answered, add --because \"why there was no task in it\".")


def by_key(conn, key: str) -> str | None:
    """The task that has this key in another tool, which writes it at the start of the reason, or with `--key` here."""
    if not KEY.fullmatch(key or "") or re.fullmatch(r"[TR]-\d+", key):
        return None
    row = conn.execute("select e.task_id from plan_events e join tasks t on t.id = e.task_id where t.status != 'dropped' and (e.action = 'key' and e.reason = ? or e.action = 'add' and (e.reason = ? or e.reason like ? escape '\\')) order by e.id desc limit 1",
                       (key, f"key:{key}", "key:" + re.sub(r"([\\%_])", r"\\\1", key) + " %")).fetchone()
    return row[0] if row else None


def may_wait(conn, tid: str, note: str) -> bool:
    """Something of it was already shown to the owner, merged or put in a pull request: given back as open, it looks as if nobody did anything and the next agent starts it again."""
    return bool(asked_for(conn, tid) and (re.search(r"\bPR\b|/pull/\d", note) or conn.execute("select 1 from plan_events where task_id = ? and action in ('showed', 'shown', 'merged')", (tid,)).fetchone()))


def waits_for_check(conn) -> list:
    """Tasks whose change was merged and on which nobody has worked since: what is left is to look at it where it runs, and close or say what is missing.
    Only shown. A merge is a fact about the code; it does not say that the task is done, so nothing is closed on it."""
    return conn.execute("select t.id, t.title, t.status, m.url, m.title pr, m.at from merges m join tasks t on t.id = m.task_id left join leases l on l.task_id = t.id "
                        "where t.status in ('open', 'in_progress') and t.archived_at is null and not (l.holder is not null and coalesce(l.expires_at, 0) > cast(strftime('%s', 'now') as integer)) "
                        "and m.rowid = (select x.rowid from merges x where x.task_id = m.task_id order by x.at desc, x.url desc limit 1) "
                        "and not exists (select 1 from approvals a where a.task_id = t.id) and not exists (select 1 from shown s where s.task_id = t.id) "
                        "and not exists (select 1 from plan_events e where e.task_id = t.id and e.action in ('claim', 'take', 'word') and e.at > m.at) order by m.at").fetchall()


MERGED_QUIET = 3  # hours


def merges_not_read(conn) -> str:
    """The program that reads the merged pull requests has not come by for hours. Since when; empty when it runs, or was never switched on here."""
    last = meta(conn, "merges_read") or ""
    return last if last and conn.execute("select ? < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)", (last, f"-{MERGED_QUIET} hours")).fetchone()[0] else ""


def opened_by(root: Path) -> list:
    """Which session opens this task and where, as the board that brought it says (MASTER_PLAN_OPENER), and whether that session is a program's run
    and not a conversation. Read on the computer where the run is; a list on a server is given the answer."""
    who, where = os.environ.get("MASTER_PLAN_OPENER", ""), os.environ.get("MASTER_PLAN_OPENED_IN", "")
    if not re.fullmatch(r"[a-z]+:[A-Za-z0-9._-]{4,80}", who):
        return []
    try:
        where = Path(where).resolve().relative_to(Path(root).resolve()).as_posix() if where else ""
    except (ValueError, OSError):
        where = ""
    return [f"--opener={who}", f"--opened-in={where}", *(["--program"] if is_program(who) else [])]


def is_program(who: str) -> bool:
    """Codex writes at the start of a run's own file how it was started. What cannot be read counts as a conversation."""
    tool, _, run = who.partition(":")
    if tool != "codex":
        return False
    try:
        for f in (Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions").glob(f"*/*/*/rollout-*-{run}.jsonl"):
            with open(f, encoding="utf-8", errors="replace") as h:
                return (json.loads(h.readline()).get("payload") or {}).get("originator") == "codex_exec"
    except (OSError, ValueError, AttributeError):
        pass
    return False


def subject_of(conn, folder: str) -> str:
    """What a program works on, from the folder it runs in and the project's own pattern (`attempts out/*/{what}/*`). No pattern, no subject."""
    pattern = meta(conn, "attempts") or ""
    if not pattern or not folder:
        return ""
    head, _, tail = pattern.partition("{what}")
    piece = lambda s: "[^/]+".join(re.escape(x) for x in s.split("*"))
    m = re.fullmatch(f"({piece(head)}[^/]+){piece(tail)}", folder)
    return m[1] if m else ""


def same_attempt(conn, subject: str, now: float) -> str | None:
    """The open task of a program's earlier attempt at this subject. Not one the owner asked for, and not one somebody works on this moment."""
    row = conn.execute("select a.task_id from attempts a join tasks t on t.id = a.task_id left join leases l on l.task_id = t.id where a.subject = ? and t.status in ('open', 'in_progress') "
                       "and t.archived_at is null and not (l.holder is not null and coalesce(l.expires_at, 0) > ?) and not exists (select 1 from request_tasks q where q.task_id = t.id) "
                       "and not exists (select 1 from shown s where s.task_id = t.id) order by a.id desc limit 1", (subject, now)).fetchone() if subject else None
    return row[0] if row else None


def keep_attempt(conn, tid: str, args, subject: str, event_id: int, ts: str) -> None:
    conn.execute("insert into attempts (task_id, opener, folder, subject, title, event_id, at) values (?, ?, ?, ?, ?, ?, ?)",
                 (tid, args.opener, args.opened_in or "", subject, args.title.strip(), event_id, ts))


NEAR = 2 * 86400  # tasks written this close to a message may be the same work under other words
ASK = 2.7         # from here two tasks are shown before a second one is written
MAYBE = 1.2       # from here one is named when somebody asks


def seconds(at: str | None) -> float:
    with contextlib.suppress(ValueError):
        return datetime.fromisoformat((at or "").replace("Z", "+00:00")).timestamp()
    return 0.0


def similar(conn, title: str, said: str, at: str, leave_out=(), untied: bool = False, limit: int = 6) -> list[tuple]:
    """(score, task) of what may be the same work: the words both hold and few others do, how close in time, and the owner's words quoted in it.
    It only makes the list short. The agent reads it and decides, since two tasks can say the same in two languages."""
    rows = conn.execute("select t.id, t.title, t.status, t.created_at, t.closed_at, coalesce(d.done_when, '') done_when, "
                        "(select reason from plan_events e where e.task_id = t.id and e.action = 'add' order by e.id limit 1) why, "
                        "exists (select 1 from request_tasks q where q.task_id = t.id) tied from tasks t left join task_details d on d.task_id = t.id "
                        "where t.status != 'dropped' and t.archived_at is null and (t.status != 'done' or t.closed_at > strftime('%Y-%m-%dT%H:%M:%SZ', ?, '-30 days')) "
                        "order by t.created_at desc limit 300", (at[:19],)).fetchall()
    rows = [r for r in rows if r["id"] not in leave_out]
    about = {r["id"]: subject(" ".join((r["title"], r["done_when"], re.sub(r"^key:\S+", "", r["why"] or "")))) for r in rows}
    asked = subject(f"{title} {said}")
    there: dict = {}  # first four letters: word: the tasks that say it. Words that count as one always share those letters
    for i, ws in about.items():
        for w in ws:
            there.setdefault(w[:4], {}).setdefault(w, set()).add(i)
    known: dict = {}

    def found(w: str) -> set:  # also with another ending
        if w not in known:
            known[w] = set().union(*(ids for x, ids in there.get(w[:4], {}).items() if x == w or share_a_word({w}, {x})))
        return known[w]

    def weight(w: str) -> float:  # what few tasks say counts more
        return max(math.log((len(rows) + 2) / (1 + len(found(w)))), 0)
    whole, quoted, out = sum(map(weight, asked)), triples(said), []
    for r in rows:
        gap = abs(seconds(r["created_at"]) - seconds(at))
        if untied and (r["tied"] or gap > NEAR):
            continue
        both = sum(weight(w) for w in asked if r["id"] in found(w))
        score = both / (min(whole, sum(map(weight, about[r["id"]]))) or 1) ** 0.5
        score += (0 if gap > NEAR else 0.3 + 2 * math.exp(-gap / 3600) if untied else 0.5) + (2 if quoted & triples(r["why"]) else 0)
        out.append((round(score, 2), dict(r)))
    return sorted(out, key=lambda x: (-x[0], x[1]["id"]))[:limit]


@functools.lru_cache(maxsize=4096)
def triples(text: str) -> set:
    w = words(text)
    return {tuple(w[i:i + 3]) for i in range(len(w) - 2)}


def one_similar(t: dict) -> str:
    return f"{t['id']} \"{' '.join(t['title'].split())[:110]}\" ({t['status']}{' ' + t['closed_at'][:10] if t['status'] == 'done' and t['closed_at'] else ''})"


AGAIN_AFTER = ("-1 day", "-3 days")  # a design nobody answered is shown again after a day, and then every three


def waits_for_word(conn, tid: str | None = None) -> list:
    """Designs that were shown to the owner and that they have not answered yet, the oldest first."""
    if not on(conn, "design_waits"):
        return []
    return conn.execute("select s.*, t.title from shown s join tasks t on t.id = s.task_id where s.answer is null and t.status = 'blocked' and t.archived_at is null and (? is null or t.id = ?) order by s.at", (tid, tid)).fetchall()


def hold_for_word(conn, tid: str, new: str) -> None:
    """While the owner has not answered, nobody builds it: not the one who drew it, and not another one who finds it."""
    if new not in ("blocked", "dropped") and (w := waits_for_word(conn, tid)):
        raise Refused(f"refused: {tid} was shown to the owner {w[0]['at'][:16].replace('T', ' ')} UTC ({' '.join(w[0]['what'].split())[:160]}) and waits for their word, so it is not built yet. "
                      f"Their message that picks one or asks for a change moves it on: settle R-… --link {tid}. Shown by mistake: ask {tid} --withdraw --why \"…\".")


def word_came(conn, r: dict, tid: str, by: str) -> bool:
    """A message of the owner, written after the design was shown, was tied to its task: the task can be worked on again, with their words on it."""
    if r["source"] not in ("typed", "reported") or not (w := waits_for_word(conn, tid)) or r["at"] < w[0]["at"]:
        return False
    conn.execute("update shown set answer = ? where task_id = ?", (r["id"], tid))
    conn.execute("update tasks set status = 'open', updated_at = ? where id = ?", (now_iso(), tid))
    event(conn, tid, "word", "blocked", "open", by, f"the owner answered what they were shown ({r['id']}): {' '.join(plain(r['text']).split())[:300]}")
    event(conn, tid, "note", None, None, by, f"The owner saw \"{' '.join(w[0]['what'].split())[:160]}\" ({w[0]['seen_at'][:200]}) and wrote: {' '.join(plain(r['text']).split())[:500]}. "
          "Of what was shown, build only what they said yes to; if they asked for a change, make it and show it again (ask). "
          "This settles only what was asked there. Whatever else they wrote on this task stays open, here or as a task of its own.")
    return True


def word_taken_back(conn, rid: str, tid: str, by: str) -> None:
    """The message was not about this design after all, so the task waits again, unless it is finished already."""
    if conn.execute("select 1 from shown s join tasks t on t.id = s.task_id where s.task_id = ? and s.answer = ? and t.status in ('open', 'in_progress')", (tid, rid)).fetchone():
        import plan_db
        was = conn.execute("select status from tasks where id = ?", (tid,)).fetchone()[0]
        conn.execute("update shown set answer = null where task_id = ?", (tid,))
        conn.execute("update tasks set status = 'blocked', updated_at = ? where id = ?", (now_iso(), tid))
        if plan_db.lease_of(conn, tid):
            plan_db.free_lease(conn, tid, plan_db.now_s())
        event(conn, tid, "status", was, "blocked", by, f"{rid} was not the owner's answer to the design, so it waits for their word again")


def show_again(conn) -> list:
    """What the owner left unanswered for long, all at once to one conversation, and then not again for three days."""
    rows = [w for w in waits_for_word(conn) if conn.execute("select ? < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)", (w["last_at"], AGAIN_AFTER[min(w["times"], 1)])).fetchone()[0]]
    conn.executemany("update shown set last_at = ?, times = times + 1 where task_id = ?", [(now_iso(), w["task_id"]) for w in rows])
    return rows


def check_new(conn, r: dict | None, title: str, at: str, made=(), by: str = "") -> str:
    """Before a second task is written for work that has one. Refuses when one stands out; else names what is near, for the agent to look at."""
    found = [x for x in similar(conn, title, r["text"] if r else "", at, made) if x[0] >= MAYBE]
    if r:  # other parts of the same message are other things
        found = [x for x in found if not conn.execute("select 1 from request_tasks where request_id = ? and task_id = ?", (r["id"], x[1]["id"])).fetchone()]
    # What this conversation wrote itself a moment ago it knows; those are the other things it was asked for.
    found = [x for x in found if x[1]["status"] == "done" or not conn.execute("select 1 from plan_events where task_id = ? and action = 'add' and agent = ? and at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-1 hour')", (x[1]["id"], by)).fetchone()]
    if not found:
        return ""
    lines = "\n".join(f"  {one_similar(t)}" for _, t in found[:5])
    ours = subject(title)

    def most_words(t: dict) -> bool:  # in a short list no word is rare, so there it is how much of the new one the old one says already
        n = sum(share_a_word({w}, subject(f"{t['title']} {t['done_when']}")) for w in ours)
        return n >= 3 and n >= 0.6 * len(ours)
    if r and (found[0][0] >= ASK or any(most_words(t) for _, t in found[:5])):
        raise Refused(f"{r['id']}: this work may have a task already. Read these beside \"{title.strip()[:160]}\":\n{lines}\nThe same work: --link T-…. The same problem again after it was done: --again T-…, which opens that task. "
                      "Only alike: --task again with --like T-…, which ties the new one to it. Nothing to do with them: --because \"what is different\".")
    return "maybe the same work: " + "; ".join(one_similar(t) for _, t in found[:3])


def copies(conn, limit: int = 20) -> list[dict]:
    """Tasks written from the owner's words that nobody took, beside tasks another tool wrote about the same time, tied to no message. The work goes on
    under the other one, and the owner's message stays with this one. Most of those come after this one, so it cannot be seen when it is written."""
    import plan_db
    out = []
    for t in conn.execute("select t.id, t.title, t.created_at, coalesce((select done_when from task_details d where d.task_id = t.id), '') done_when, group_concat(r.text, ' ') said from tasks t join request_tasks q on q.task_id = t.id join requests r on r.id = q.request_id "
                          "where t.status = 'open' and t.archived_at is null and r.source in ('typed', 'reported') and t.created_at < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-10 minutes') "
                          "and not exists (select 1 from plan_events e where e.task_id = t.id and (e.action in ('claim', 'different') or e.new_status = 'in_progress')) group by t.id order by t.created_at desc").fetchall():
        near = [x for x in similar(conn, f"{t['title']} {t['done_when']}", t["said"], t["created_at"], (t["id"],), untied=True, limit=20) if x[0] >= MAYBE]
        near = [x for _, x in near if plan_db.identity_problem((conn.execute("select agent from plan_events where task_id = ? and action = 'add' order by id limit 1", (x["id"],)).fetchone() or [""])[0])][:7]
        if near:
            out.append({"id": t["id"], "title": t["title"], "near": near})
        if len(out) >= limit:
            break
    return out


def hand_out_copies(conn, session: str, limit: int = 2) -> list[dict]:
    """A few for this conversation to look at; each is asked about twice at most in the whole project, by two conversations."""
    if conn.execute("select ? > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-1 hour')", (meta(conn, "copies_asked_at") or "",)).fetchone()[0]:
        return []
    out = [c for c in copies(conn) if conn.execute("select count(*) from gate_blocks where what = ?", (f"copy:{c['id']}",)).fetchone()[0] < 2
           and not conn.execute("select 1 from gate_blocks where session = ? and what = ?", (session, f"copy:{c['id']}")).fetchone()][:limit]
    for c in out:
        mark(conn, session, f"copy:{c['id']}")
    if out:
        set_meta(conn, "copies_asked_at", now_iso())
    return out


def changed_for(conn, by: str, at_end: bool = False) -> list[str]:
    """What others did to the tasks this conversation took and has not finished, each once: what is asked was changed, the owner wrote about it,
    it was cancelled, closed or taken over. Merged changes are one line, however many."""
    import plan_db
    out, merged = [], []
    for tid, since, at in conn.execute("select e.task_id, max(e.id), max(e.at) from plan_events e where e.agent = ? and e.action in ('claim', 'take') and e.at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-2 days') "
                                       "and not exists (select 1 from plan_events x where x.task_id = e.task_id and x.agent = e.agent and x.id > e.id and (x.action in ('release', 'handoff') or x.new_status in ('done', 'dropped'))) group by e.task_id", (by,)).fetchall():
        news = []
        for e in conn.execute("select id, action, new_status, agent, reason from plan_events where task_id = ? and id > ? and agent != ? and (action in ('edit', 'claim', 'take', 'merged') "
                              "or action = 'status' and new_status in ('done', 'dropped', 'blocked', 'open')) order by id", (tid, since, by)).fetchall():
            if at_end and e["new_status"] == "done" and plan_db.identity_problem(e["agent"]):
                continue  # a tool closed it when it went live: no reason for another round, and the next message or step brings it
            if mark(conn, by, f"news:{e['id']}") > 1:
                continue
            why = " ".join((e["reason"] or "").split())[:200]
            if e["action"] == "merged":
                merged.append(tid) if tid not in merged else None
                continue
            news.append({"edit": f"what is asked was changed ({why}). It is now: \"{title_of(conn, tid)}\", done when: {details(conn, tid)['done_when'][:200] or 'not said'}",
                         "claim": f"{e['agent']} took it, so stop working on it. Leave them a note with what you have", "take": f"{e['agent']} took it, so stop working on it. Leave them a note with what you have"}.get(e["action"])
                        or {"dropped": f"it was cancelled ({why}). Stop working on it, and tell the owner in one line if something of it stands half done", "done": f"it was closed by {e['agent']} ({why}). Stop working on it",
                            "blocked": f"it waits now ({why})", "open": f"it was given back to the list by {e['agent']} ({why})"}[e["new_status"]])
        for r in conn.execute("select r.id, r.text from request_tasks q join requests r on r.id = q.request_id where q.task_id = ? and r.at >= ? and r.session != ? and r.source in ('typed', 'reported')", (tid, at, by)).fetchall():
            if mark(conn, by, f"news:{r['id']}:{tid}") == 1:
                news.append(f"the owner wrote about it in another conversation ({r['id']}): \"{' '.join(plain(r['text']).split())[:400]}\"")
        if news:
            out.append(f"- {tid} \"{title_of(conn, tid)[:100]}\": " + "; ".join(news))
    if merged:
        out.append(f"- merged: {', '.join(merged)}. Look at it where it runs; then close the task with what you saw, or leave a note with what is still missing")
    return out


EACH = 2  # tasks in one pair of hands; what waits with a word why (`touch --for`) is not counted
SIZES = {"s": "S", "small": "S", "קטן": "S", "קטנה": "S", "m": "M", "medium": "M", "בינוני": "M", "בינונית": "M", "l": "L", "large": "L", "גדול": "L", "גדולה": "L"}
WEIGHED = re.compile(r"subject: (.*?); size: ([SML]?); (risky|not risky)$", re.S)
HOW_TO_WEIGH = "subject, S or M or L, urgent, risky, after T-…"


def read_weight(text: str) -> dict:
    """What the agent that sorts a message adds to each task: a subject in a few words, and whichever of these it knows: its size, urgent, risky, after another task."""
    out = {"subject": "", "size": "", "urgent": False, "risky": False, "after": []}
    for x in (x.strip() for x in re.split(r"[,;|/]", text)):
        low = x.casefold()
        if low in SIZES:
            out["size"] = SIZES[low]
        elif low in ("urgent", "דחוף", "דחופה"):
            out["urgent"] = True
        elif low in ("risky", "risk", "מסוכן", "מסוכנת"):
            out["risky"] = True
        elif m := re.fullmatch(r"(?:after|אחרי)\s+([A-Z]+-\d+)", x, re.I):
            out["after"].append(m[1].upper())
        elif x and not out["subject"]:
            out["subject"] = " ".join(x.split())[:60]
    return out


def keep_weight(conn, tid: str, w: dict, by: str) -> None:
    event(conn, tid, "weigh", None, None, by, f"subject: {w['subject']}; size: {w['size']}; {'risky' if w['risky'] else 'not risky'}")


def weight(conn, tid: str) -> dict:
    """The last that was written of it. With nothing written, tasks of one message have one subject."""
    r = conn.execute("select reason from plan_events where task_id = ? and action = 'weigh' order by id desc limit 1", (tid,)).fetchone()
    m = WEIGHED.match(r[0]) if r else None
    said = m[1] if m else ""
    if not said and (r := conn.execute("select q.request_id from request_tasks q join requests r on r.id = q.request_id where q.task_id = ? and r.source in ('typed', 'reported') order by r.at limit 1", (tid,)).fetchone()):
        said = r[0]
    return {"subject": said, "size": m[2] if m else "", "risky": bool(m and m[3] == "risky")}


def points(conn, tid: str) -> int:
    """After the priority: what others wait for, then what is risky, then what is small."""
    w = weight(conn, tid)
    others = conn.execute("select count(*) from deps d join tasks t on t.id = d.task_id where d.depends_on = ? and t.status in ('open', 'in_progress', 'blocked')", (tid,)).fetchone()[0]
    return 4 * min(others, 2) + 2 * w["risky"] + {"S": 1, "L": -1}.get(w["size"], 0)


def one_subject(a: str, b: str) -> bool:
    x, y = subject(a), subject(b)
    return bool(a and b) and (a.casefold() == b.casefold() or bool(x and y) and (x <= y or y <= x))


def subjects(conn, limit: int = 8) -> list:
    """Those of the tasks that are still open, so that the next one on the same thing gets the same words."""
    seen = {}
    for r in conn.execute("select e.reason from plan_events e join tasks t on t.id = e.task_id where e.action = 'weigh' and t.status in ('open', 'in_progress', 'blocked') order by e.id desc limit 60"):
        if (m := WEIGHED.match(r[0])) and m[1]:
            seen.setdefault(m[1].casefold(), m[1])
    return list(seen.values())[:limit]


def in_hand(conn, me: str) -> list:
    """What this agent holds now and works on."""
    import plan_db
    rows = conn.execute("select l.task_id from leases l join tasks t on t.id = l.task_id where lower(l.holder) = lower(?) and t.status = 'in_progress' and t.archived_at is null "
                        "and not exists (select 1 from plan_meta m where m.key = 'waits.' || t.id and m.value > ?) order by l.claimed_at", ((me or "").strip(), now_iso())).fetchall()
    return [r[0] for r in rows if (plan_db.lease_of(conn, r[0]) or {}).get("state") == "live"]


def full(conn, me: str) -> list:
    """The tasks that leave no room for another one; nothing when there is room. Never a person, who takes what they like."""
    if not on(conn, "two_each") or not me or me.startswith("person:"):
        return []
    held = in_hand(conn, me)
    return held if len(held) >= EACH else []


def goes_first(conn, tid: str) -> bool:
    """Urgent, and the owner asked for it: that never waits for a free hand. What a tool calls urgent does."""
    return asked_for(conn, tid) and conn.execute("select priority from tasks where id = ?", (tid,)).fetchone()[0] in ("critical", "high")


def stays_in_line(conn, tid: str, me: str, held: list) -> dict:
    """A third task is not taken, and nothing is taken away: it stands in line with its place, and the owner hears that it does."""
    import plan_db
    with conn:
        if first := mark(conn, me, f"queued:{tid}") == 1:
            event(conn, tid, "queued", None, None, me, f"stands in line: {me} works on {', '.join(held)}")
    if first and asked_for(conn, tid):
        say_status(conn, "queued", [tid], me)
    return {"refused": "in_line", "id": tid, "you_hold": held,
            "message": f"{tid} stays in line and is not lost: you hold " + ", ".join(f'{x} "{plan_db.one_line(title_of(conn, x), 60)}"' for x in held) + f", and an agent holds {EACH} at a time. Go on with those; "
                       f"when one is finished you are offered the next, and a free agent may take {tid} before. One you have not begun can go back to the line: `release`. "
                       f"The owner wrote that {tid} comes first: `edit {tid} --priority P1 --why \"their words\"`, then claim it"}


def line(conn) -> list:
    """What the owner asked for and nobody has begun, or what was put back, in the order it is offered."""
    rows = conn.execute("select t.id, t.title, t.priority, t.created_at from tasks t where t.status = 'open' and t.archived_at is null "
                        "and exists (select 1 from request_tasks q join requests r on r.id = q.request_id where q.task_id = t.id and r.source in ('typed', 'reported')) "
                        "and not exists (select 1 from approvals a where a.task_id = t.id) and not exists (select 1 from shown s where s.task_id = t.id and s.answer is null) "
                        "and not exists (select 1 from leases l where l.task_id = t.id and l.holder is not null)").fetchall()
    order = {"critical": 0, "high": 1, "normal": 2, "low": 3}
    out = [{"id": r["id"], "title": r["title"], "since": r["created_at"], "after": open_deps(conn, r["id"]), "first": r["priority"] in ("critical", "high"), "place": (order.get(r["priority"], 2), -points(conn, r["id"]))} for r in rows]
    return sorted(out, key=lambda x: (bool(x["after"]), *x["place"], x["since"]))


def line_says(x: dict) -> str:
    return f"since {x['since'][:10]}" + (", urgent" if x["first"] else "") + (f", after {', '.join(x['after'])}" if x["after"] else "")


OFFERS = 3  # to that many conversations; after that it is for the owner to say


def offer(conn, by: str, after: str) -> dict | None:
    """One task of the owner that nobody took, for an agent that has just finished one: what is most like it first, then the most urgent, then the oldest.
    Never one that waits for something, and none that may be a copy of another."""
    if full(conn, by):
        return None
    rows = conn.execute("select t.id, t.title, t.priority, t.created_at, coalesce(d.done_when, '') done_when from tasks t left join task_details d on d.task_id = t.id where t.status = 'open' and t.archived_at is null and t.id != ? "
                        "and exists (select 1 from request_tasks q join requests r on r.id = q.request_id where q.task_id = t.id and r.source in ('typed', 'reported')) "
                        "and not exists (select 1 from approvals a where a.task_id = t.id) and not exists (select 1 from leases l where l.task_id = t.id and l.holder is not null) "
                        "and not exists (select 1 from plan_events e where e.task_id = t.id and (e.action = 'claim' or e.new_status in ('in_progress', 'blocked')) "
                        "and e.id > coalesce((select max(w.id) from plan_events w where w.task_id = t.id and w.action = 'word'), 0)) "
                        "and (t.created_at < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-10 minutes') or exists (select 1 from plan_events w where w.task_id = t.id and w.action = 'queued')) "
                        "and (select count(*) from gate_blocks g where g.what = 'offer:' || t.id) < ? and not exists (select 1 from gate_blocks g where g.what = 'offer:' || t.id and g.session = ?)", (after, OFFERS, by)).fetchall()
    twins = {c["id"]: c["near"] for c in copies(conn, 100)} if rows else {}
    lined = on(conn, "two_each")  # there one that may be a copy is offered too, with a word: it would stand in line for good
    rows = [r for r in rows if (lined or r["id"] not in twins) and not open_deps(conn, r["id"]) and not open_children(conn, r["id"])]
    if not rows:
        return None
    about = subject(f"{title_of(conn, after)} {details(conn, after)['done_when']}")
    order = {"critical": 0, "high": 1, "normal": 2, "low": 3}
    near = lambda r: sum(share_a_word({w}, subject(f"{r['title']} {r['done_when']}")) for w in about)
    best = min(rows, key=lambda r: (-min(near(r), 3), order.get(r["priority"], 2), r["created_at"]))
    if lined:  # urgent, then what belongs to what it has just done, then by the order of the line
        was = weight(conn, after)["subject"]
        best = min(rows, key=lambda r: (r["priority"] not in ("critical", "high"), not one_subject(was, weight(conn, r["id"])["subject"]), order.get(r["priority"], 2), -points(conn, r["id"]), -min(near(r), 3), r["created_at"]))
    mark(conn, by, f"offer:{best['id']}")
    mark(conn, by, f"after:{after}")
    return {"id": best["id"], "title": best["title"], "say": "Nobody took this one, and the owner asked for it. When nothing else is asked of you here, claim it and do it; the claim gives you the line to tell the owner. "
            "Leave it when it does not fit this conversation, or when it needs the owner's yes, their money or something only they have."
            + (f" Look first at {', '.join(x['id'] for x in twins[best['id']][:3])}: it may be the same thing under another name. If it is: `same {best['id']} <that one> --why \"…\"`." if best["id"] in twins else "")}


def offer_after(conn, by: str) -> dict | None:
    """The same, for one that finished with another tool, or whose task a tool closed when it went live: once for each task it finished in the last hour."""
    held = ("exists (select 1 from plan_events c where c.task_id = e.task_id and c.id < e.id and c.agent = ? and c.action in ('claim', 'take') "
            "and not exists (select 1 from plan_events x where x.task_id = c.task_id and x.id > c.id and x.id < e.id and x.action in ('claim', 'take', 'release', 'handoff')))")
    done = conn.execute(f"select task_id from plan_events e where (agent = ? or {held}) and new_status = 'done' and action != 'refused' and at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-1 hour') "
                        "and not exists (select 1 from gate_blocks g where g.session = ? and g.what = 'after:' || e.task_id) order by id desc limit 1", (by, by, by)).fetchone() if on(conn, "offer") else None
    if not done:
        return None
    mark(conn, by, f"after:{done[0]}")
    return offer(conn, by, done[0])


STOPPED = 60  # minutes without a sign of the conversation that does the work
HEAR = 2       # conversations that hear of one stop
LONG = 180     # minutes after which it is for the owner to hear


def stopped(conn, minutes: int = STOPPED) -> list:
    """Work of the owner that began and stands: no sign of the conversation that took it, and nobody wrote that it waits.
    A hold that a program renews is no sign: only what the conversation itself did counts. Oldest first."""
    import plan_db
    now, out = plan_db.now_s(), []
    rows = conn.execute("select t.id, t.title, l.note, coalesce(l.holder, (select e.agent from plan_events e where e.task_id = t.id and e.action in ('claim', 'take') order by e.id desc limit 1), '') who, "
                        "(select max(cast(strftime('%s', e.at) as integer)) from plan_events e where e.task_id = t.id and e.action not in ('stood', 'went_on', 'refused', 'failed', 'worked')) moved, "
                        "(select value from plan_meta m where m.key = 'waits.' || t.id) waits from tasks t left join leases l on l.task_id = t.id "
                        "where t.status = 'in_progress' and t.archived_at is null and not exists (select 1 from approvals a where a.task_id = t.id) and not exists (select 1 from shown s where s.task_id = t.id and s.answer is null) "
                        f"and (exists (select 1 from request_tasks q join requests r on r.id = q.request_id where q.task_id = t.id and r.source in ('typed', 'reported')) or {failures.OPENED})").fetchall()
    for r in rows:
        since = max(r["moved"] or 0, plan_db.last_sign(conn, r["who"]) if r["who"] else 0)
        if now - since < minutes * 60 or (r["waits"] or "") > now_iso():
            continue
        out.append({"id": r["id"], "title": r["title"], "who": r["who"], "since": plan_db.iso_of(since), "minutes": round((now - since) / 60), "note": r["note"] or ""})
    return sorted(out, key=lambda x: x["since"])


WATCH = "master-plan-watch"


def note_stops(conn, stands: list) -> None:
    """In each task's history: when its work stopped, once for each stop, and when and how it went on. No agent has to say either."""
    here = {x["id"]: x for x in stands}
    last = {r["task_id"]: r for r in conn.execute("select e.task_id, e.action, e.id, e.at from plan_events e where e.id in (select max(x.id) from plan_events x where x.action in ('stood', 'went_on') group by x.task_id)")}
    for tid, x in here.items():
        if tid not in last or last[tid]["action"] == "went_on":
            event(conn, tid, "stood", "in_progress", "in_progress", WATCH, f"No sign of {x['who'] or 'anybody'} since {x['since']}, and it is not written that it waits")
    for tid, e in last.items():
        if e["action"] != "stood" or tid in here:
            continue
        t = conn.execute("select status, archived_at from tasks where id = ?", (tid,)).fetchone()
        did = conn.execute("select agent from plan_events where task_id = ? and action in ('claim', 'take') and id < ? order by id desc limit 1", (tid, e["id"])).fetchone()
        new = conn.execute("select agent from plan_events where task_id = ? and action in ('claim', 'take') and id > ? order by id desc limit 1", (tid, e["id"])).fetchone()
        how = ("closed" if not t or t["archived_at"] or t["status"] in ("done", "dropped") else "given back" if t["status"] == "open" else "waits" if t["status"] == "blocked"
               else "another conversation" if new and (not did or new[0] != did[0]) else "the same conversation")
        event(conn, tid, "went_on", t["status"] if t else None, t["status"] if t else None, WATCH, how)


def count_stops(conn, days: int) -> dict:
    """How often work of the owner stopped, and what became of it."""
    rows = conn.execute("select task_id, action, reason, cast(strftime('%s', at) as integer) at from plan_events where action in ('stood', 'went_on') and at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?) order by id", (f"-{days} days",)).fetchall()
    open_, out, took = {}, {"stopped": 0, "went_on": {}, "still": 0}, []
    for r in rows:
        if r["action"] == "stood":
            open_[r["task_id"]] = r["at"]
            out["stopped"] += 1
        elif r["task_id"] in open_:
            took.append(r["at"] - open_.pop(r["task_id"]))
            out["went_on"][r["reason"]] = out["went_on"].get(r["reason"], 0) + 1
    return {**out, "still": len(open_), "longest_hours": round(max(took, default=0) / 3600, 1)}


def stopped_here(conn, me: str, t: str) -> str:
    """For a conversation that is awake anyway: each stop is said to it once, and to no more than two."""
    mine = []
    for x in stopped(conn):
        what = f"stopped:{x['id']}:{x['since']}"
        if len(mine) < 5 and x["who"] != me and conn.execute("select count(*) from gate_blocks where what = ? and session != ?", (what, me)).fetchone()[0] < HEAR and mark(conn, me, what) == 1:
            mine.append(x)
    if not mine:
        return ""
    import plan_db
    return ("Master Plan: the owner asked for this or a check found it broken, it began, and the conversation that did it has been silent:\n"
            + "\n".join(f"- {x['id']} \"{plan_db.one_line(x['title'], 110)}\", silent since {x['since'][:16].replace('T', ' ')} UTC, by {x['who'] or 'nobody known'}" + (f". Its last note: {plan_db.one_line(x['note'], 200)}" if x["note"] else "") for x in mine)
            + f"\nIf you go on with one of them already, claim it now: {t} claim T-… --by {me}. If you can write to the conversation that did it, write to it to go on. If it does not answer, or you lead this project's chat, have it go on in another conversation, "
            "which claims it and reads its notes first. Otherwise leave it. Begin nothing new for it, and do nothing it was waiting for the owner's yes for.")


def stopped_lines(conn, me: str, folder: Path) -> str:
    """Once a day, in the one list that has `stopped_line` on: what stands in all the lists. The program on the server writes it, no agent looks for it."""
    if meta(conn, "stopped_line") != "on" or (meta(conn, "stopped_said") or "") > conn.execute("select strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-20 hours')").fetchone()[0]:
        return ""
    try:
        found = json.loads((folder / "stopped.json").read_text(encoding="utf-8"))
        old = datetime.fromisoformat(found["at"].replace("Z", "+00:00")) < datetime.now(timezone.utc) - timedelta(hours=1)
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    if old:
        set_meta(conn, "stopped_said", now_iso())
        return f"Master Plan: the program that finds stopped work has not run since {found['at'][:16]} UTC, so nobody knows whether something stands. Tell the owner this in one line."
    rows = [x for x in found["stopped"] if x["minutes"] >= LONG]
    stand = found.get("in_line") or []
    broken = failures.lines(folder)
    if not rows and not found.get("not_read") and not stand and not broken:
        return ""
    set_meta(conn, "stopped_said", now_iso())
    return ("Master Plan, once a day: work the owner asked for stands, and it did not go on by itself, or it waits in line since yesterday or longer" + (", or something that worked fails" if broken else "") + ". Say it to the owner in one short message, one line for all, in their language, with what you know of why:\n"
            + "\n".join(f"- {x['list']} {x['id']}" + (f" \"{x['title']}\"" if x.get("title") else "") + f", silent for {x['minutes'] // 60} hours" for x in rows[:12]) + (f"\nand {len(rows) - 12} more" if len(rows) > 12 else "")
            + "\n" * bool(rows and stand) + "\n".join(f"- {x['list']}: in line, nobody began: {', '.join(x['ids'][:5])}" + (f" and {len(x['ids']) - 5} more" if len(x["ids"]) > 5 else "") + f", the longest since {x['since'][:10]}" for x in stand)
            + "".join(f"\n- the list {x['list']} could not be read" for x in found.get("not_read") or []) + "".join(f"\n{x}" for x in broken))


def finished_elsewhere(conn, me: str, own: bool = False, limit: int = 3) -> list:
    """What the owner asked for and another tool closed, so no agent was told to say it here. The one that did the work says it, at its next step (`own`).
    Another one does only when that one was not heard of for a while: in its own conversation the line stands beside other work."""
    import plan_db
    rows = conn.execute("select distinct t.id, t.title, (select e.agent from plan_events e where e.task_id = t.id and e.new_status = 'done' and e.action != 'refused' order by e.id desc limit 1) who, "
                        "(select e.agent from plan_events e where e.task_id = t.id and e.action = 'claim' order by e.id desc limit 1) did from tasks t join request_tasks q on q.task_id = t.id "
                        "join requests r on r.id = q.request_id where t.status = 'done' and r.source in ('typed', 'reported') and t.closed_at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-3 days') and t.closed_at >= r.at "
                        "and not exists (select 1 from gate_blocks g where g.what = 'said:finished:' || t.id) order by t.closed_at").fetchall()
    awake = {r[0] for r in conn.execute("select session from session_seen where at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)", (QUIET,))}
    return [r for r in rows if r["who"] and plan_db.identity_problem(r["who"]) and (r["did"] == me or not own and r["did"] not in awake)][:limit]


BEGAN, ENDED = re.compile(r"\btook\b|לקחתי|התחלתי|אני על זה|נרשמה|נפתחה|I'm on it|written down|opened again", re.I), re.compile(r"✅|finish|\bdone\b|complet|סיימ|הסתיימ|בוצע|הושל", re.I)
TRIES = 3  # conversations that are asked to say one line; after that it is old news


def put(conn, session: str, what: str) -> None:
    conn.execute("insert or ignore into gate_blocks (session, what, times) values (?, ?, 1)", (session, what))


def carry(conn, tid: str, me: str) -> None:
    """This conversation says the line from now on. One that had it before and may still be awake hears that, so the owner reads it once."""
    for s, in conn.execute("select session from gate_blocks where what in (?, ?) and session != ?", (f"due:{tid}", f"unheard:{tid}", me)).fetchall():
        put(conn, s, f"carried:{tid}")
    conn.execute("delete from gate_blocks where what in (?, ?) or what = ? and session = ?", (f"due:{tid}", f"unheard:{tid}", f"carried:{tid}", me))
    mark(conn, me, f"said:finished:{tid}")
    put(conn, me, f"due:{tid}")


def carried_away(conn, me: str) -> list:
    out = [title_of(conn, w[8:])[:80] for w, in conn.execute("select what from gate_blocks where session = ? and what like 'carried:%'", (me,)).fetchall()]
    conn.execute("delete from gate_blocks where session = ? and what like 'carried:%'", (me,))
    return out


def is_in(title: str, text: str) -> bool:
    """The line as asked, or in other words: most words of the title stand there."""
    words = [w for w in re.findall(r"\w+", title.lower()) if len(w) > 2]
    there = set(re.findall(r"\w+", text.lower()))
    return bool(title) and (title in text or len(words) > 2 and sum(w in there for w in words) >= 0.6 * len(words))


def heard(conn, me: str, posted: str, last: str) -> None:
    """At the end of a turn: did the lines this conversation was asked to say reach the owner? In a claude.ai project they see only what is posted there."""
    chat = conn.execute("select 1 from from_chat f join requests r on r.id = f.request_id where r.session = ? union select 1 from from_chat f join request_also a on a.request_id = f.request_id where a.session = ? limit 1", (me, me)).fetchone()
    lines = [" ".join(x.split()) for x in (posted if chat else posted + "\n" + last).splitlines() if ENDED.search(x) or not BEGAN.search(x)]
    for w, in conn.execute("select what from gate_blocks where session = ? and (what like 'due:%' or what like 'unheard:%')", (me,)).fetchall():
        tid = w.split(":", 1)[1]
        conn.execute("delete from gate_blocks where what = ? and session = ?", (w, me))
        put(conn, me, ("heard:" if any(names(x, tid) or is_in(" ".join(title_of(conn, tid)[:80].split()), x) for x in lines) else "unheard:") + tid)


def not_heard(conn) -> list:
    """Finished lines whose conversation ended its turn without a message to the owner. The next conversation the owner writes in says them."""
    return conn.execute("select distinct t.id, t.title from gate_blocks g join tasks t on t.id = substr(g.what, 9) where g.what like 'unheard:%' and t.status = 'done' and exists (select 1 from request_tasks q where q.task_id = t.id) "
                        "and t.closed_at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-7 days') and not exists (select 1 from gate_blocks h where h.what = 'heard:' || t.id) "
                        "and (select sum(times) from gate_blocks s where s.what = 'said:finished:' || t.id) < ? order by t.closed_at", (TRIES,)).fetchall()


def took_elsewhere(conn, me: str) -> list:
    """Tasks this conversation took a moment ago with another tool of the project, which does not say it. Each once."""
    if not says_status(conn, me):
        return []
    rows = conn.execute("select t.id, t.title from leases l join tasks t on t.id = l.task_id where l.holder = ? and t.status = 'in_progress' and exists (select 1 from plan_events e where e.task_id = t.id and e.agent = l.holder "
                        "and e.action = 'claim' and e.at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-15 minutes')) order by l.claimed_at", (me,)).fetchall()
    new = [r["id"] for r in rows if mark(conn, me, f"said:took:{r['id']}") == 1]
    owe(conn, me, "took", new)
    return new


def track(conn, days: int = 7) -> dict:
    """The owner's measure: is everything they asked for a task, and did it go all the way. Counts, and the names of what did not."""
    since = conn.execute("select strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)", (f"-{int(days)} days",)).fetchone()[0]
    rows = [dict(r) for r in conn.execute("select * from requests where source in ('typed', 'reported') and at >= ? order by at", (since,))]
    tied = {r["id"]: [x[0] for x in conn.execute("select task_id from request_tasks where request_id = ?", (r["id"],))] for r in rows}
    asks_for = [r for r in rows if not tied[r["id"]] and r["state"] in ("answered", "nothing") and "because:" not in r["note"] and (TAKEN.search(r["note"]) or GOES_ON.search(r["note"]) or DID.search(r["note"]))]
    tasks = {t: dict(conn.execute("select id, title, status, closed_at from tasks where id = ?", (t,)).fetchone() or {"id": t, "title": "", "status": "?", "closed_at": ""}) for ts in tied.values() for t in ts}
    def ever(t, q): return bool(conn.execute(f"select 1 from plan_events where task_id = ? and {q} limit 1", (t,)).fetchone())
    line = lambda r: f"{r['id']} ({r['at'][:10]}) \"{' '.join(r['text'].split())[:140]}\""
    name = lambda t: f"{t} \"{' '.join(tasks[t]['title'].split())[:110]}\""
    done = [t for t in tasks if tasks[t]["status"] == "done"]
    doubled = [c for c in copies(conn, 100) if c["id"] in tasks]
    return {"days": days, "messages_of_the_owner": len(rows), "with_a_task": sum(bool(tied[r["id"]]) for r in rows), "answered_or_nothing_to_do": sum(not tied[r["id"]] and r["state"] != "new" for r in rows) - len(asks_for),
            "tasks_from_them": len(tasks), "taken": sum(ever(t, "(action = 'claim' or new_status = 'in_progress')") for t in tasks), "finished": len(done), "opened_again": sum(ever(t, "old_status = 'done' and new_status in ('open', 'in_progress')") for t in tasks),
            "not_settled": [line(r) for r in rows if r["state"] == "new"], "work_without_a_task": [f"{line(r)}: {' '.join(r['note'].split())[:140]}" for r in asks_for],
            "closed_without_a_task_and_read_by_one_conversation_only": len(unread(conn, days)), "were_a_task_after_all": [f"{x[0]}: {x[1]}" for x in conn.execute("select request_id, why from link_checks where task_id = 'none' and verdict = 'wrong' and at >= ?", (since,))],
            "partly_covered": [line(r) for r in rows if tied[r["id"]] and listed_items(r["text"]) > len(tied[r["id"]]) and "covers:" not in r["note"]],
            "wrong_links": [f"{x[0]} → {x[1]}" for x in conn.execute("select c.request_id, c.task_id from link_checks c join request_tasks q on q.request_id = c.request_id and q.task_id = c.task_id where c.verdict = 'wrong'")],
            "maybe_twice": [f"{name(c['id'])} ~ {', '.join(x['id'] for x in c['near'][:3])}" for c in doubled],
            "finished_and_not_said": [name(t) for t in done if (tasks[t]["closed_at"] or "") >= since and not conn.execute("select 1 from gate_blocks where what = ? and not exists (select 1 from gate_blocks where what = ?)", (f"said:finished:{t}", f"unheard:{t}")).fetchone()],
            "not_taken_for_two_days": [name(t) for t in tasks if tasks[t]["status"] == "open" and t not in [c["id"] for c in doubled] and not ever(t, "action = 'claim' or new_status = 'in_progress'") and ever(t, "action = 'add' and at < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-2 days')")]}


def check_fits(conn, r: dict, task_ids: list[str], own: str) -> None:
    """A message was lost while it looked settled: tied to a task about something else. Words alone cannot decide, so the agent sees both sides
    and may say why it is right."""
    for t in task_ids:
        if conn.execute("select 1 from tasks where id = ? and status = 'dropped'", (t,)).fetchone():
            raise Refused(f"{r['id']}: {t} was dropped, so nothing will be done there. Tie the message to a live task, write one, or say with --nothing why nothing is left to do.")
        old = conn.execute("select status, closed_at, title from tasks where id = ? and status in ('done', 'dropped') and closed_at < ?", (t, r["at"])).fetchone()
        if old:
            raise Refused(f"{r['id']}: {t} \"{old['title'][:120]}\" was closed ({old['status']}) before this message was written, so it cannot carry it. Write a task for what is asked now, "
                          f"or --again {t} when it is the same problem again: that opens it. If it only asks about it, use --answered. If the link is right, add --because \"why nothing is left to do\".")
        no = conn.execute("select why from link_checks where request_id = ? and task_id = ? and verdict = 'wrong'", (r["id"], t)).fetchone()
        if no:
            raise Refused(f"{r['id']}: another conversation read both and wrote that {t} does not fit: {no[0]}. Tie it to the right task, or add --because \"why it does fit\".")
    asked = subject(r["text"])
    if not task_ids or len(asked) < 3:
        return
    better_task(conn, r, task_ids, asked)
    texts = []
    for t in task_ids:
        row = conn.execute("select title from tasks where id = ?", (t,)).fetchone()
        d = details(conn, t)
        why = conn.execute("select reason from plan_events where task_id = ? and action = 'add' order by id limit 1", (t,)).fetchone()
        texts.append((f"{t} {row[0]}" if row else own, " ".join([row[0] if row else own, d["done_when"], d["details"], (why[0] or "") if why else ""])))
    if any(share_a_word(asked, subject(x)) for _, x in texts):
        return
    if on(conn, "second_look") and all(two_languages(asked, subject(x)) for _, x in texts):  # no words to compare; another conversation reads this link
        return
    raise Refused(f"{r['id']} and the task have no word in common. Read both again:\n  the message: {' '.join(r['text'].split())[:400]}\n  "
                  + "\n  ".join(f"the task: {x[:200]}" for x, _ in texts)
                  + "\nIf the message is about something else, tie it to the right task or write that one. If it is right, add --because \"how this task does what the message asks\".")


def better_task(conn, r: dict, task_ids: list[str], asked: set[str]) -> None:
    """One word in common can be chance. When another open task shares clearly more of the message, both are shown."""
    rows = conn.execute("select t.id, t.title, coalesce(d.done_when, '') || ' ' || coalesce(d.details, '') from tasks t left join task_details d on d.task_id = t.id "
                        "where t.archived_at is null and (t.status in ('open', 'in_progress', 'blocked') or t.id in (%s))" % ",".join("?" * len(task_ids)), task_ids).fetchall()
    about = {x[0]: subject(f"{x[1]} {x[2]}") for x in rows}
    often = max(4, len(rows) // 8)
    telling = {w for w in asked if sum(share_a_word({w}, a) for a in about.values()) < often}  # a word that half the tasks hold says nothing
    score = {t: sum(share_a_word({w}, a) for w in telling) for t, a in about.items()}
    linked = [t for t in task_ids if t in score]
    # A task made for this very message was written with it in hand; only a link to one that was there already can be a mistake of this kind.
    old = [t for t in linked if not conn.execute("select 1 from plan_events where task_id = ? and action = 'add' and reason = ?", (t, f"from {r['id']}")).fetchone()]
    for t in old:
        best = max((x for x in score if x not in linked), key=lambda x: score[x], default=None)
        if best and score[best] >= score[t] + 2:
            title = {x[0]: x[1] for x in rows}
            raise Refused(f"{r['id']}: another task fits this message better. Read the three again:\n  the message: {' '.join(r['text'].split())[:400]}\n  you chose: {t} {title[t][:200]}\n  "
                          f"closer: {best} {title[best][:200]}\nTie it to the right one (or to both). If your choice is right, add --because \"how this task does what the message asks\".")


# ---------- closing ----------

def details(conn, tid: str) -> dict:
    r = conn.execute("select * from task_details where task_id = ?", (tid,)).fetchone()
    return dict(r) if r else {"task_id": tid, "parent": None, "details": "", "done_when": "", "due": None, "priority_raw": None}


def pack(conn, root: Path, tid: str) -> dict:
    """All a conversation needs to begin with this task and nothing else: what the owner wrote, whole, when it counts as done, what it
    waits for, and the files its earlier commits touched. Without it a new conversation has to look for the owner's words, or ask again."""
    d = details(conn, tid)
    said = conn.execute("select r.id, r.at, r.text from request_tasks q join requests r on r.id = q.request_id where q.task_id = ? "
                        "and r.source in ('typed', 'reported') order by r.at", (tid,)).fetchall()
    shown = [p for r in said[-6:] for p in pictures(root, r[2])]
    out = {"pictures": shown, "done_when": d["done_when"], "details": d["details"], "due": d["due"],
           "the_owner_wrote": [{"id": r[0], "at": r[1], "text": r[2] if len(r[2]) <= 4000 else r[2][:4000] + f"… (cut; whole: requests {r[0]})"} for r in said[-6:]],
           "after_the_goal_was_written": ", ".join(r[0] for r in said if (goal := goal_since(conn, tid)) and r[1] > goal),
           "earlier_messages": ", ".join(r[0] for r in said[:-6]),
           "before_it_closes": "say where each part of what they asked went, before it is merged or closed: " + how_to_answer(conn, tid, {k: x[:70] for k, x in left.items()}, f"`parts {tid}`") if on(conn, "every_part") and (left := left_to_say(conn, tid)) else "",
           "part_of": f"{d['parent']} {title_of(conn, d['parent'])}" if d["parent"] else "",
           "waits_for": [f"{x[0]} {x[1]}" for x in conn.execute("select t.id, t.title from deps p join tasks t on t.id = p.depends_on where p.task_id = ? and t.status not in ('done', 'dropped')", (tid,))],
           "files": files_of(root, tid)}
    return {k: v for k, v in out.items() if v}


UPLOAD = re.compile(r'@"([^"\n]*[/\\]\.claude[/\\]uploads[/\\][^"\n]+)"')


def pictures_at(root: Path) -> Path:
    import backup
    return backup.folder(root) / "pictures"


def keep_pictures(root: Path, text: str) -> None:
    """What the owner sent with a message ("this here is too crowded") says nothing without it, and the program that saved it may clean it away."""
    for p in map(Path, UPLOAD.findall(text or "")):
        with contextlib.suppress(OSError):
            to = pictures_at(root) / p.name
            if p.stat().st_size <= 25_000_000 and not to.exists():
                to.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, to.with_name(to.name + ".part"))
                os.replace(to.with_name(to.name + ".part"), to)


def pictures(root: Path, text: str) -> list[str]:
    """Where each picture of a message can be opened: here when it was sent to this computer, else by its number in the project."""
    here = [str(kept if (kept := pictures_at(root) / Path(p).name).exists() else p) for p in UPLOAD.findall(text or "")]
    sent = [f"{attr_of(a, 'name')} ({attr_of(a, 'id')}: open it from the project's files by that id)" for a in re.findall(r"<attachment\b([^>]*)>", text or "") if attr_of(a, "id")]
    return here if len(here) >= len(sent) else here + sent


def attr_of(attrs: str, name: str) -> str:
    m = re.search(rf'(?<![\w-]){name}="([^"]*)"', attrs)
    return m[1] if m else ""


def files_of(root: Path, tid: str) -> list:
    """The files of the last commits that name this task."""
    try:
        r = subprocess.run(["git", "-C", str(root), "log", "--all", "-n", "5", "-E", f"--grep=(^|[^A-Za-z0-9-]){re.escape(tid)}($|[^0-9])", "--name-only", "--format="],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return list(dict.fromkeys(filter(None, r.stdout.splitlines())))[:15] if r.returncode == 0 else []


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


def circle(conn, tid: str) -> list[str]:
    """The way from a task back to itself, over what it waits for and its parts; empty when there is none."""
    todo, seen = [(tid, [tid])], set()
    while todo:
        x, way = todo.pop()
        for y in [r[0] for r in conn.execute("select depends_on from deps where task_id = ? union select task_id from task_details where parent = ?", (x, x))]:
            if y == tid:
                return [*way, tid]
            if y not in seen:
                seen.add(y)
                todo.append((y, [*way, y]))
    return []


def fits_in(conn, tid: str, parent: str | None) -> None:
    """After a change of order or of parts: it can still be finished, and its parent is not closed already."""
    if way := circle(conn, tid):
        raise Refused(f"refused: {tid} would be a part of itself or wait for itself for ever: {' → '.join(way)}")
    if parent:
        p = conn.execute("select status, title from tasks where id = ?", (parent,)).fetchone()
        if p and p[0] in ("done", "dropped"):
            raise Refused(f"refused: {parent} \"{p[1][:100]}\" is {p[0]}, so a new part of it would stand under a closed task. Open it again first (`status {parent} open --why …`), or write this as a task of its own.")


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


def commit_date(root: Path, sha: str) -> str:
    for x in filter(None, os.environ.get("MASTER_PLAN_SEEN_DATES", "").split(",")):
        if x.startswith(f"{sha}="):
            return x.split("=", 1)[1]
    out = subprocess.run(["git", "-C", str(root), "log", "-1", "--format=%ct", sha, "--"], capture_output=True, text=True, timeout=15)
    return datetime.fromtimestamp(int(out.stdout), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if out.returncode == 0 and out.stdout.strip().isdigit() else ""


def weak_evidence(root: Path, p: dict) -> str:
    """Why what was given does not show that it works. Somebody else has to be able to open it: that it looks right is not a check."""
    e = " ".join(str(p.get("evidence") or "").split())
    if not e:
        return "what shows it, for somebody else to open: a link, a file (a picture or a saved output), or the lines the check printed, copied. Nothing ran yet? Then it is not done"
    if re.match(r"https?://\S+$", e):
        return ""
    if " " not in e and re.search(r"[/\\]|\.\w{1,5}$", e):  # a file; the server has none of them, so there it is only kept
        return "" if "MASTER_PLAN_SEEN_COMMITS" in os.environ or (Path(root) / Path(e).expanduser()).exists() or Path(e).expanduser().exists() else f"there is no file {e} here"
    same = [" ".join(str(p.get(k) or "").split()).casefold() for k in ("checked", "result")]
    return "the lines the check printed, copied, not your own words again" if len(e) < 12 or e.casefold() in same else ""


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
    if why := weak_evidence(root, p):
        missing.append(f"--evidence: {why}")
    if p.get("commit"):
        full = full_commit(root, p["commit"])
        if not full:
            raise Refused(f"refused: commit {p['commit']} is not in this project")
        when, made = commit_date(root, full), conn.execute("select created_at from tasks where id = ?", (tid,)).fetchone()[0]
        if when and when < (datetime.strptime(made[:19], "%Y-%m-%dT%H:%M:%S") - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ"):
            raise Refused(f"refused: commit {full[:10]} is from {when[:10]}, long before {tid} was written ({made[:10]}), so it does not show this work. Give the commit of this work, "
                          "or --no-code \"it was done before the task was written, in commit …\".")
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
                       (tid, scope_sha(conn, tid), p["checked"].strip() + (f" | evidence: {str(p['evidence']).strip()[:2000]}" if p.get("evidence") else ""), p["result"].strip(), p.get("commit"), p.get("no_code"),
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


def check_drop(conn, tid: str, why: str, request_id: str | None, duplicate_of: str | None, because: str | None = None, quote: str | None = None, by: str = "") -> None:
    """A task that came from the owner's words is dropped only by the owner's words, or as a duplicate of a live task."""
    if duplicate_of:
        t = conn.execute("select status, closed_at from tasks where id = ?", (duplicate_of,)).fetchone()
        asked_at = conn.execute("select min(r.at) from request_tasks q join requests r on r.id = q.request_id where q.task_id = ?", (tid,)).fetchone()[0]
        after = bool(t and t[0] == "done" and asked_at and (t[1] or "") >= asked_at)  # finished since the owner asked, so it does carry what they asked
        if not t or t[0] == "dropped" or t[0] == "done" and not after or duplicate_of == tid:
            raise Refused(f"refused: {duplicate_of} is not another live task" + (f" ({t[0]})" if t else ""))
        about = [subject(" ".join([conn.execute("select title from tasks where id = ?", (x,)).fetchone()[0], details(conn, x)["done_when"], details(conn, x)["details"]])) for x in (tid, duplicate_of)]
        if not share_a_word(*about) and not two_languages(*about) and not says_something(because):
            raise Refused(f"refused: {tid} and {duplicate_of} have no word in common. If they are the same work, add --because \"how {duplicate_of} covers it\".")
        conn.execute("insert or ignore into request_tasks (request_id, task_id) select request_id, ? from request_tasks where task_id = ?",
                     (duplicate_of, tid))
        if asked_for(conn, tid):
            doubt(conn, tid, by, f"{tid} \"{title_of(conn, tid)}\" was dropped as the same work as {duplicate_of} \"{title_of(conn, duplicate_of)}\"")
        return
    if not says_something(why):
        raise Refused(f"refused: dropping {tid} needs a real reason in --why")
    if conn.execute("select 1 from request_tasks where task_id = ?", (tid,)).fetchone():
        made = conn.execute("select created_at from tasks where id = ?", (tid,)).fetchone()[0]
        r = owner_words(conn, request_id, made, f"dropping {tid}, which the owner asked for,")
        if r["at"] <= made and conn.execute("select 1 from request_tasks where request_id = ? and task_id = ?", (r["id"], tid)).fetchone():
            raise Refused(f"refused: {r['id']} is the message that asked for {tid}, so it cannot be the one that drops it")
        d = details(conn, tid)
        about = subject(" ".join([conn.execute("select title from tasks where id = ?", (tid,)).fetchone()[0], d["done_when"], d["details"]]))
        said = exact_words(r, quote, f"drop {tid}", says_keep)
        one_for_one(conn, r, tid, said, about)
        doubt(conn, tid, by, f"{tid} was dropped on the owner's words \"{said[:160]}\" in {r['id']}")


def owner_words(conn, request_id: str | None, after: str | None, what: str) -> dict:
    """A message the owner typed, recorded by the hook (an agent cannot write one), sent after `after`."""
    if not request_id:
        raise Refused(f"refused: {what} needs the owner's own message: --request R-012 (`requests --all` lists them)")
    r = request(conn, request_id)
    if r["source"] != "typed":
        raise Refused(f"refused: {r['id']} was not typed by the owner")
    if not_theirs(conn, r["id"]):
        raise Refused(f"refused: {r['id']} does not stand in the chat, so it is not taken for the owner's. Ask them; if they wrote it: `undo {r['id']} --why …`")
    if after and r["at"] < after:
        raise Refused(f"refused: {r['id']} was written before you asked ({after}), so it cannot be the answer")
    return r


# A program cannot tell what a sentence means, so it does not try. What can be taken back (approve, drop, a rule) needs the owner's message and
# their whole sentence, copied; one sentence closes one task; the owner hears of it at once, and `undo` takes it back in one step.
# What cannot (off, a list taken off the server) needs one fixed sentence with the project's name, typed by the owner and nothing else.
YES = set("""the a it its it's this that is all everything now here works working work approved approve ok okay great good perfect excellent nice thanks thank you
very much so and fine well yes looks look close lgtm
זה זו הכל הכול עכשיו לי אצלי עובד עובדת מצוין מצויין מעולה מושלם נהדר טוב יופי סבבה אחלה תודה רבה כן אוקיי אוקי נראה נראית אפשר לסגור תסגור מאשר מאשרת מאושר בדקתי""".split())
YES_ALONE = set("""works working approved approve great good perfect excellent yes lgtm close
עובד עובדת מצוין מצויין מעולה מושלם נהדר טוב יופי סבבה אחלה כן לסגור תסגור מאשר מאשרת מאושר""".split())  # one of these has to be there: "ok thanks" is no yes
NO = r"(?:not|never|no longer|cannot|can't|cant|\w+n't|dont|doesnt|didnt|isnt|wont|לא|אל|אין)"
ASKED = re.compile(r"^\W*(?:is|does|did|are|has(?! been)|have you|should|will|would|do you|can (?:you|i|we)|was|why|how|האם|למה|מדוע|מתי|איך)\b", re.I)
ONLY_NO = re.compile(r"^\W*(?:no|nope|nah|not yet|not now|wait|stop|לא|עדיין לא|עוד לא|לא עכשיו|רגע|חכה|חכי)\W*$", re.I)
NO_TROUBLE = re.compile(rf"\b(?:{NO}|no)\s+(?:(?:any|more|need to|היו|היתה|הייתה|יותר)\s+)?(?:bad|change|changes|problems?|issues?|errors?|bugs?|broken|fail\w*|crash\w*|stuck|hang\w*|complaints?|wrong|רע|רעה|בעיות|בעיה|תקלות|תקלה|שגיאות|שגיאה|תלונות|שבור\w*|נכשל\w*|נתקע\w*|תקוע\w*|קורס\w*)\b"
                        r"|\b(?:stopped|no longer|לא|הפסיק) (?:crashing|failing|hanging|לקרוס|להיתקע)\b|^\W*(?:wait|hold on|רגע)\W+(?=(?:it |זה )?(?:works|עובד))", re.I)
NOT_YES = re.compile(rf"^\W*(?:no|nope|nah|not|wait|hold on|stop|{NO}|רגע|חכה|חכי|עדיין לא|עוד לא|טרם)\b|\b(?:broken|fails?|failed|failing|crash\w*|not yet|but|except|errors?|stuck|hangs?|wrong|bad|nothing happens|does nothing|blank page|missing|still the same|same problem|try again|not really|almost|used to work|כמעט|שגיאה|שגיאות|תקוע\w*|נתקע\w*|לא קורה|אותו דבר|לא ממש|לא זה|שבור\w*|נכשל\w*|תקול\w*|קורס\w*|עדיין לא|עוד לא|אבל|חוץ מ\w*)\b"
                     rf"|\b{NO}\s+(?:\w+\s+){{0,3}}(?:work|working|works|worked|approved?|done|good|ok|right|fixed|close|closed|success\w*|succeed\w*|עובד|עובדת|עובדים|עבד|עבדה|מאשר|מאשרת|מאושר|נראה|נראית|הצליח\w*|תקין|טוב|בסדר|לסגור|תסגור|מוכן|מוכנה)\b", re.I)
NOT_DROP = re.compile(rf"\b{NO}\s+(?:\w+\s+){{0,2}}(?:drop|remove|delete|cancel|skip|להוריד|למחוק|לבטל|להסיר|לוותר|תוריד|תמחק|תבטל|תסיר|תוותר)\b|\b(?:please keep|^\W*keep|keep the|keep it|must not|אסור|תשאיר\w*|להשאיר|leave the|stays|בלי (?:למחוק|להוריד|להסיר))\b"
                      rf"|^(?!.*\b(?:{NO}|no|never|בלי|gone|removed|dropped|deleted)\b).*\b(?:need|needs|want|צריך|צריכה|צריכים|רוצה|רוצים)\b(?!\s+(?:you\s+)?(?:to|it|this|that|ל\w+|ש\w+)\b)", re.I | re.S)
NOT_SWITCH = re.compile(rf"\b{NO}\s+(?:\w+\s+)?(?:switch|turn|disable|stop|לכבות|תכבה|תכבי|לבטל|תבטל|להפסיק|תפסיק)\b|\b(?:must not|אסור)\b", re.I)


def says_no(text: str) -> bool:
    """A no, a "wait" or a "yes, but": never a yes to close on. "no problems" and "לא רע" are none of these."""
    return bool(ONLY_NO.search(fold(text)) or NOT_YES.search(NO_TROUBLE.sub(" ", fold(text))))


def says_keep(text: str) -> bool:
    return bool(ONLY_NO.search(fold(text)) or NOT_DROP.search(fold(text)))


def says_leave_the_rule(text: str) -> bool:
    return bool(ONLY_NO.search(fold(text)) or NOT_SWITCH.search(fold(text)))


def asks(text: str) -> bool:
    return "?" in text or bool(ASKED.search(text)) or bool(re.search(r"\b(?:or not|או לא)\W*$", text, re.I))


def fold(text: str) -> str:
    """The same letters whatever keyboard wrote the quotation marks."""
    return (text or "").translate({0x2018: "'", 0x2019: "'", 0x05F3: "'", 0x201C: '"', 0x201D: '"', 0x201E: '"', 0x05F4: '"'})


def short_yes(text: str) -> bool:
    """The whole message is a short yes. It only saves the agent a step, and only when one task waits; the owner hears of it all the same."""
    w = words(re.sub(r"['’]", "", text))
    if asks(text) or says_no(text) or "very close" in " ".join(w):
        return False
    return text.strip().rstrip("\ufe0f🏻🏼🏽🏾🏿") == "👍" or 0 < len(w) <= 8 and all(x in YES or x in ("its", "ive") for x in w) and bool(YES_ALONE & set(w))


def sentence_around(text: str, quote: str) -> str | None:
    """The whole sentences of `text` in which these words stand, with their end mark; None when they do not stand there. A line that ends
    with a colon belongs to the next one."""
    m = re.search(r"\s+".join(re.escape(x) for x in fold(quote).split()), fold(text), re.I)
    if not m:
        return None
    cuts = [0, *(x.end() for x in re.finditer(r"(?<!:)[ \t]*\n+|[.!?…]+(?=\s|$)", fold(text)) if not re.search(r":\s*$", text[:x.end()])), len(text)]
    return text[max(c for c in cuts if c <= m.start()):min(c for c in cuts if c >= m.end())]


def exact_words(r: dict, quote: str | None, what: str, never, more: str = "") -> str:
    """The agent copies the owner's whole sentence. Refused here is only what needs no understanding: words that do not stand there, half a
    sentence, somebody else's words, a question, and a plain no."""
    r = {**dict(r), "text": re.sub(r"<pasted_content\b[^<>]*>.*?</pasted_content\b[^<>]*>", " ", own(r["text"]), flags=re.S)}  # pasted from somewhere else
    wrote = " ".join(r["text"].split())[:400]
    if not (quote or "").strip():
        if len([x for x in re.split(r"[.!?…\n]+", r["text"]) if x.strip()]) < 2 and (never(r["text"]) or asks(r["text"])):
            raise Refused(f"refused: \"{wrote}\" is not a yes to {what}. {more}".rstrip())
        raise Refused(f"refused: to {what}, copy the owner's own sentence that says so: --words \"…\". The owner wrote: \"{wrote}\". Read it again: is it about exactly this? "
                      f"If you are not sure, leave it open and ask the owner. {more}".rstrip())
    around = sentence_around(r["text"], quote.strip())
    if around is None:
        raise Refused(f"refused: \"{quote[:200]}\" does not stand in {r['id']}. --words takes the owner's own words, copied and not retold: \"{wrote}\"")
    if re.sub(r"^\d+\s+", "", " ".join(words(fold(around)))) != re.sub(r"^\d+\s+", "", " ".join(words(fold(quote)))):
        raise Refused(f"refused: these words are cut out of a longer sentence, which may say something else. Copy the whole sentence: \"{' '.join(around.split())[:400]}\"")
    if around.lstrip().startswith(">"):
        raise Refused(f"refused: \"{quote[:200]}\" is a line the owner quotes from somebody else")
    if asks(around):
        raise Refused(f"refused: \"{' '.join(around.split())[:200]}\" is a question, not a yes. Leave it open and answer the owner. {more}".rstrip())
    if never(around):
        raise Refused(f"refused: \"{' '.join(around.split())[:200]}\" says no, or yes with a \"but\", and nothing overrules that. Leave it open; if you are not sure what they want, ask. {more}".rstrip())
    return " ".join(around.split())


def one_for_one(conn, r: dict, tid: str, quote: str, about: set) -> None:
    """One sentence closes one task, unless it names the next one too."""
    had = [x[0] for x in conn.execute("select distinct e.task_id from plan_events e join tasks t on t.id = e.task_id where e.action = 'doubt' and e.task_id != ? "
                                      "and e.reason like ? and t.status in ('done', 'dropped')", (tid, f"% in {r['id']}"))]
    if had and not re.search(rf"\b{re.escape(tid)}\b", quote, re.I) and not share_a_word(subject(quote), about):
        raise Refused(f"refused: {r['id']} closed {', '.join(had)} already, and this sentence does not name {tid}. Ask the owner about {tid}; if the wrong one was closed, `undo {had[0]}` first.")


def fixed_words(r: dict, name: str, said: tuple, what: str, by_hand_too: bool = True) -> None:
    """The whole message is one of these sentences, with the project's name in it."""
    want = [x.format(name=name) for x in said]
    if "?" in r["text"] or [x for x in words(r["text"]) if x not in ("please", "בבקשה")] not in [words(x) for x in want]:
        raise Refused(f"refused: {what} needs the owner to write exactly this, as a message of its own: \"{want[0]}\" (or \"{want[1]}\"). {r['id']} says something else. "
                      "If they want it, give them the sentence to send." + (" They can also run the command themselves in a terminal." if by_hand_too else ""))


def asked_for(conn, tid: str) -> bool:
    """This task came from a message of the owner."""
    return bool(conn.execute("select 1 from request_tasks where task_id = ?", (tid,)).fetchone())


def title_of(conn, tid: str) -> str:
    return " ".join(str((conn.execute("select title from tasks where id = ?", (tid,)).fetchone() or [""])[0]).split())[:100]


def by_hand(by: str | None) -> bool:
    """A person typed the command at a terminal of this computer. An agent that only calls itself a person did not."""
    import mp
    return bool(by) and not mp.me() and by == mp.terminal_user()


def in_force(conn, days: int = 3) -> list:
    """What was closed, dropped, put away or switched in the last days and still stands: what was taken back since is not told again."""
    out, seen = [], set()
    for e in conn.execute("select id, task_id, action, agent, at, reason from plan_events where action in ('doubt', 'aside', 'not-theirs') and at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?) order by id desc", (f"-{int(days)} days",)).fetchall():
        tid, rule = e["task_id"], re.search(r"`undo (\w+)`", e["reason"] or "")
        what = rule[1] if tid == "-" and rule else tid
        if tid.startswith("T") and e["action"] == "aside":  # what is asked was reworded; that stands whatever became of the task
            out.append(e)
            continue
        if e["action"] == "not-theirs":  # stands whatever became of the message, until the owner says it is theirs
            out += [e] if not_theirs(conn, tid) else []
            continue
        if what in seen:
            continue
        seen.add(what)
        if conn.execute("select 1 from plan_events where action = 'undo' and id > ? and (task_id = ? and task_id != '-' or reason like ?)", (e["id"], tid, f"the rule {what} is %")).fetchone():
            continue
        now = conn.execute("select status from tasks where id = ?" if tid.startswith("T") else "select state from requests where id = ?", (tid,)).fetchone()
        if tid != "-" and (not now or now[0] not in (("done", "dropped") if tid.startswith("T") else ("nothing", "answered"))):
            continue
        out.append(e)
    return out


def only_answered(e) -> bool:
    """A message that got an answer. The answer itself is what the owner saw, so no agent makes another round to tell them of it."""
    return e["action"] == "aside" and bool(re.match(r"R-\d+ was answered without a task: ", e["reason"] or ""))


def not_theirs(conn, rid: str) -> bool:
    """It was looked up in the chat by its number and is not there: somebody else stored it in the owner's name, or they deleted it."""
    e = conn.execute("select action from plan_events where task_id = ? and action in ('not-theirs', 'theirs') order by id desc limit 1", (rid,)).fetchone()
    return bool(e) and e[0] == "not-theirs"


def to_look_up(conn) -> list:
    """(R-id, number in the chat, is it an answer on a card) of every recorded message of the chat that nobody has seen there yet.
    One that was stored without its words says nothing in the owner's name, and often another agent wrote it, so it is left out. In the order they were stored, not by the time they carry: whoever stores a false one can also give it an old time."""
    return [(r[0], r[1].split("#")[0], bool(CARD_ANSWER.match(r[2]))) for r in conn.execute(
        "select f.request_id, f.key, r.text from from_chat f join requests r on r.id = f.request_id where r.at < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-10 minutes') and r.source != 'unseen' "
        "and not exists (select 1 from plan_events e where e.task_id = r.id and e.action in ('not-theirs', 'theirs')) "
        "and not exists (select 1 from gate_blocks g where g.session = 'chat' and g.what = 'there:' || r.id) order by r.rowid")]


def not_told(conn, e) -> bool:
    return not conn.execute("select 1 from gate_blocks where what = ?", (f"told:{e['id']}",)).fetchone()


SAY_IT = ("In your next message to the owner, not in one of its own, as it is, on a line of its own (and until then at the top of your progress checklist; "
          "if a coordinator writes to the owner for you, in your next note to it, to be passed on):\n")
SAID = {"opened": ("📌", "נרשמה, עוד לא התחילה", "written down, not started yet"), "took": ("📌", "אני על זה", "I'm on it"),
        "queued": ("📌", "בתור, עוד לא התחילה", "in line, not started yet"), "reopened": ("📌", "נפתחה מחדש", "opened again"), "finished": ("✅", "הסתיימה", "finished")}


def hebrew(conn) -> bool:
    return bool(re.search("[\u05d0-\u05ea]", " ".join(str(r[0]) for r in conn.execute("select text from requests where source = 'typed' order by rowid desc limit 5"))))


def in_short(title: str) -> str:
    """A few words that say which task it is: the first part of the title, seven words at most."""
    title = " ".join(title.split())
    first = re.split(r"[,;:(]\s", title)[0]
    words = (first if len(first.split()) > 2 else title).split()
    return " ".join(words[:7]).rstrip(",;:") + ("…" if len(words) > 7 else "")


def status_line(conn, what: str, ids: list) -> str:
    """One line for each task: its number, so that the owner can name it, a few words, and where it stands."""
    mark, *said = SAID[what]
    return "\n".join(f"{mark} {x} · {in_short(title_of(conn, x))} · {said[not hebrew(conn)]}" for x in ids)


def owe(conn, me: str, what: str, ids: list) -> list:
    """What this conversation still has to say of a task: the latest only. Returns the tasks whose earlier line was not said yet."""
    before = []
    for x in ids:
        if conn.execute("delete from gate_blocks where session = ? and what like 'owed:%:' || ?", (me, x)).rowcount:
            before.append(x)
        put(conn, me, f"owed:{what}:{x}")
    return before


def still_open(conn, tasks: list) -> str:
    first = [r for tid in tasks for r in conn.execute("select r.id, r.text from request_tasks q join requests r on r.id = q.request_id where q.task_id = ? and r.source in ('typed', 'reported') order by r.at limit 1", (tid,)) if not a_pick(r["text"])]
    return "".join(f'. {r["id"]} asked: "{" ".join(plain(r["text"]).split())[:400]}". What of it the choice leaves out stays open, here or as a task of its own' for r in first[:2])


def chose(conn, me: str, t: str, found: str) -> str:
    """The owner chose something on a card, and an agent has just read it in the chat. It is stored as their own answer. When a task waits for that very card, it
    is tied to it and goes on. Else the agent is told once, with this step. Only for one that has a task under way: who reads old chats collects nothing."""
    import plan_db
    try:
        rows = [x for x in json.loads(found) if all(isinstance(x.get(k), str) for k in ("key", "at", "card", "picked", "text"))]
    except (ValueError, AttributeError, TypeError):
        return ""
    waiting = waits_for_word(conn)
    mine = [w["task_id"] for w in waiting if w["by"] == me]
    live = mine or conn.execute("select 1 from leases where holder = ? union select 1 from plan_events e join tasks t on t.id = e.task_id where e.agent = ? and e.action = 'add' and t.status in ('open', 'blocked') "
                                "and e.at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-1 day') limit 1", (me, me)).fetchone()
    out = []
    for x in rows:
        tapped(conn, x)
        named = [w["task_id"] for w in waiting if x["card"] in w["seen_at"]]
        fresh = conn.execute("select ? > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-1 day') and ? >= ?", (x["at"], x["at"], meta(conn, "rules_since") or "")).fetchone()[0]
        if not fresh or not (named or live) or conn.execute(  # the same choice came with a message, in the owner's name
                "select 1 from requests where source in ('typed', 'reported') and instr(text, ?) > 0 and at between ? and strftime('%Y-%m-%dT%H:%M:%SZ', ?, '+30 minutes')", (x["picked"], x["at"], x["at"])).fetchone():
            continue
        if not (r := record_request(conn, x["text"], me, "typed", x["key"], at=x["at"])):
            continue
        event(conn, r["id"], "report", None, r["state"], me, f"chosen on the card {x['card']}, read in the chat")
        for tid in named:
            conn.execute("insert or ignore into request_tasks (request_id, task_id) values (?, ?)", (r["id"], tid))
            word_came(conn, dict(request(conn, r["id"])), tid, me)
        if named:
            conn.execute("update requests set state = 'linked', closed_at = ? where id = ?", (now_iso(), r["id"]))
            event(conn, r["id"], "request", "new", "linked", me, ", ".join(named))
        out.append(f"- {r['id']} \"{plan_db.one_line(x['text'], 260)}\": " + (f"it was shown for {', '.join(named)}, so it is tied to it and the task goes on. It settles only what the card asked{still_open(conn, named)}" if named else
                   f"`{t} settle {r['id']} --by {me} --link T-…`" + (f" (waiting for their word: {', '.join(mine[:4])})" if mine else "")))
    return "Master Plan: the owner chose on a card, and it is stored as their own answer.\n" + "\n".join(out) if out else ""


def yours_or_free(conn, me: str, t: str) -> str:
    """Tasks this conversation opened from the owner's words some minutes ago and that nobody ever took, while it goes on working. Asked once for each,
    with what a step gives back anyway: work goes on under such a task, or is finished and told, and the list shows it as free for the next agent."""
    import plan_db
    if not on(conn, "yours_or_free") or full(conn, me):
        return ""
    rows = conn.execute("select t.id, t.title from tasks t where t.status = 'open' and t.archived_at is null and exists (select 1 from plan_events e where e.task_id = t.id and e.action = 'add' and e.agent = ? "
                        "and e.reason like 'from R-%' and cast(strftime('%s', e.at) as integer) between cast(strftime('%s','now') as integer) - 86400 and cast(strftime('%s','now') as integer) - 180) "
                        "and not exists (select 1 from plan_events e where e.task_id = t.id and e.action in ('claim', 'release', 'shown', 'queued')) order by t.rowid", (me,)).fetchall()
    rows = [r for r in rows if mark(conn, me, f"yours:{r[0]}") == 1]
    return ("Master Plan: you opened " + "; ".join(f"{r[0]} \"{plan_db.one_line(r[1], 80)}\"" for r in rows[:4]) + " and nobody took it. For each: "
            f"you are on it: `{t} claim T-… --by {me}`. It is finished and the owner was told: claim it, then `done`. "
            "Neither: do nothing, it stays free and another agent may be offered it.") if rows else ""


def told_early(conn, me: str, t: str, said: str) -> str:
    """The owner was just told that a task is finished, and here it is still open. The one that did it is still at work now and may be gone when a tool closes it, so it hears it with this same step."""
    out = []
    for x in dict.fromkeys(m[1] for line in said.splitlines() if (m := re.match(r"\W*✅\W*([A-Z]+-\d+)\b", line))):
        r = conn.execute("select t.status, (select e.agent from plan_events e where e.task_id = t.id and e.action = 'claim' order by e.id desc limit 1) did from tasks t where t.id = ?", (x,)).fetchone()
        if not r or r["status"] in ("done", "dropped") or r["did"] != me or mark(conn, me, f"early:{x}") != 1:
            continue
        left = left_to_say(conn, x) if on(conn, "every_part") else {}
        out.append(f"Master Plan: you just told the owner that {x} is finished, and here it is still open. Close it now with what you checked: `{t} done {x} --by {me} …`. "
                   "If a tool closes it when it is live, leave that to the tool" + (", but say now where each part of what the owner asked went, since the tool cannot: " + how_to_answer(conn, x, left, f"`{t} parts {x} --by {me}` with") if left else "."))
    return "\n\n".join(out)


def left_out(conn, me: str, said: str) -> str:
    """A message, a checklist or a note to the coordinator just went out. A line that was owed and does not stand there is asked for once more, with
    what this step gives back anyway: never a round of its own, and never a third time."""
    out = []
    for w, in conn.execute("select what from gate_blocks where session = ? and what like 'owed:%' order by rowid", (me,)).fetchall():
        _, what, x = w.split(":", 2)
        conn.execute("delete from gate_blocks where session = ? and what = ?", (me, w))
        if not names(said, x):
            out.append(status_line(conn, what, [x]) + (asked_and_built(conn, [x]) if what == "finished" else ""))
        elif what == "finished" and (how := how_it_opens(conn, x)):  # that it is finished was said, and not where it is
            need = set(words(opening(conn, x)["open"]))
            if len(need & set(words(said))) * 2 < len(need):
                out.append(f"{status_line(conn, what, [x])}\n{how}")
    return "What you just wrote left this out. " + SAY_IT + "\n".join(out) if out else ""


def names(text: str, tid: str) -> bool:
    return bool(re.search(rf"(?<![\w-]){re.escape(tid)}(?!\d)", text or ""))


def named(conn, text: str, me: str) -> list:
    """The owner wrote a task's number: what the agent needs to answer, in the same step."""
    ids = [x.upper() for x in re.findall(r"(?<![\w/-])(?:T|TASK|BUG|FEATURE)-\d{1,5}(?!\d)", plain(text), re.I)] + [f"T-{int(n):03d}" for n in re.findall(r"(?:משימה|task)\s+(?:מספר\s+|number\s+)?#?(\d{1,4})(?!\d)", plain(text), re.I)]
    out = []
    for x in list(dict.fromkeys(ids))[:4]:
        t = conn.execute("select t.title, t.status, d.done_when, (select holder from leases l where l.task_id = t.id and l.holder is not null) as holder, "
                         "(select reason from plan_events e where e.task_id = t.id and e.action in ('note', 'status', 'claim', 'release') order by e.id desc limit 1) as last from tasks t left join task_details d on d.task_id = t.id where t.id = ?", (x,)).fetchone()
        if t:
            who = "you hold it" if t["holder"] == me else f"held by {t['holder']}" if t["holder"] else "nobody holds it"
            out.append(f"- {x} \"{' '.join(t['title'].split())[:160]}\": {t['status']}, {who}. Done when: {' '.join(str(t['done_when'] or 'not written').split())[:240]}. Last: {' '.join(str(t['last'] or 'nothing yet').split())[:200]}")
    return out


def says_status(conn, by: str) -> bool:
    return on(conn, "status_line") and not str(by or "").startswith("person:")


def say_status(conn, what: str, ids: list, by: str, unasked: bool = False, quote: str = "") -> None:
    """One short line for the owner, so that they see the list is really used. The program writes it from what it has just recorded, so nobody can say
    it of a task they did not take. It goes along with a message that is written anyway: nothing stops an agent that left it out."""
    if not ids or not says_status(conn, by) or cannot_say(conn, by):  # a program that closed it reads nothing: the one that did the work gets the line (finished_elsewhere)
        return
    he = hebrew(conn)
    before = owe(conn, by, what, ids)
    proof = (live_receipt(conn, ids[0]) or {}) if what == "finished" else {}
    seen = str(proof.get("visible") or "")
    for x in ids:
        put(conn, by, f"said:{what}:{x}")
        if what == "finished":  # finished again: what was heard was the time before
            conn.execute("delete from gate_blocks where what in (?, ?, ?, ?)", (f"heard:{x}", f"unheard:{x}", f"carried:{x}", f"due:{x}"))
            put(conn, by, f"due:{x}")
    conn.commit()
    more = (f', לפי מה שכתבת: "{quote}"' if he else f', as you wrote: "{quote}"') if quote else ""
    if seen and not seen.startswith("not visible:") and not how_it_opens(conn, ids[0]):
        more += (". אפשר לנסות: " if he else ". To try: ") + " ".join(seen.split())[:120]
    print(f"{SAY_IT}{status_line(conn, what, ids)}{more}{asked_and_built(conn, ids) if what == 'finished' else ''}" + ("\n(In place of the earlier line on this task, which was not sent yet.)" if before else "")
          + (f"\nIf they say it is wrong: `undo {ids[0]}`." if unasked or quote else ""), file=sys.stderr)


def doubt(conn, tid: str, by: str, what: str, quiet: bool = False) -> None:
    """Something was done on the owner's words: it is written down, shown for three days, and the owner hears of it now."""
    event(conn, tid, "doubt", None, None, by, what)
    if quiet:
        return
    print(f"Tell the owner in your answer, in one line, so that they can say if you read them wrong: {what}." + (f" Wrong: `undo {tid}`." if tid != "-" else ""), file=sys.stderr)


# ---------- lines written by hand in MASTER_PLAN.md ----------

def take_hand_edits(conn, plan_path: Path, last_path: Path, strip) -> dict | None:
    """Before MASTER_PLAN.md is written again: what someone changed in it by hand becomes an open request, and the
    edited file is kept. `strip` removes the parts that never matter (the free notes block and the render time)."""
    if not plan_path.exists() or not last_path.exists():
        return None
    import backup
    now_text = backup.read_text(plan_path)
    last_text = last_path.read_text(encoding="utf-8", errors="replace")
    if now_text == last_text:
        return None
    a, b = strip(last_text), strip(now_text)
    was = last_path.with_name("last-render.before.md")
    if a == b or (was.exists() and strip(was.read_text(encoding="utf-8", errors="replace")) == b):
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
