"""The far side of the door: a conversation that does not run on the computer that holds the tasks (a claude.ai cloud thread).

It keeps no tasks. Hook events and commands go over https to the one database (door.py), and the answer comes back.

  MASTER_PLAN_URL   the door's address; set, it switches this mode on
  MASTER_PLAN_KEY   only where nothing adds the key to the request; in a claude.ai environment a network secret does

A message that could not be delivered is kept here and sent again at the next step. The owner hears of it at most once per outage in a
conversation, when a turn ends; no message asks for a notice, and coming back is told to the agent only.
"""
from __future__ import annotations

import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import backup

HOOK_FIELDS = ("hook_event_name", "session_id", "prompt", "user_prompt", "turn_id", "agent_id", "stop_hook_active", "source", "shows", "took", "posted", "ended_with", "spoke", "said", "chose")
TIMEOUT = float(os.environ.get("MASTER_PLAN_HOOK_WAIT") or 8)  # the program ends a hook after 20 s; the tests give a slow computer more
HEAVY = 200_000  # letters; a kept message this long may need more than one wait, so it goes after the others
LONGEST = 4_000_000  # letters of one message; the server takes no more than this in one request


class Unreachable(Exception):
    pass


class Refusing(Unreachable):
    """The server is there and answered this very request with an error."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # the key goes to the address it was given for and nowhere else
        return None


def url() -> str:
    return os.environ.get("MASTER_PLAN_URL", "").strip().rstrip("/")


def post(path: str, body: dict) -> dict:
    head = {"Content-Type": "application/json", "User-Agent": "master-plan"}
    if os.environ.get("MASTER_PLAN_KEY"):
        head["Authorization"] = f"Bearer {os.environ['MASTER_PLAN_KEY']}"
    try:
        req = urllib.request.Request(url() + path, json.dumps(body, ensure_ascii=False).encode(), head)
        with urllib.request.build_opener(NoRedirect).open(req, timeout=TIMEOUT if path == "/hook" else 40) as r:
            got = json.loads(r.read().decode())
            if not isinstance(got, dict):
                raise ValueError("answer")
            return got
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 429):
            raise Unreachable("the key was refused" if e.code != 429 else "the task server asks to wait") from None
        raise Refusing(f"the task server answered {e.code}") from None
    except (OSError, ValueError, http.client.HTTPException) as e:  # the last one: cut off in the middle of the answer
        raise Unreachable(f"no answer from the task server ({type(e).__name__})") from None


def waiting(session: str) -> Path:
    return backup.home() / "undelivered" / f"{''.join(c for c in session if c.isalnum() or c in '-_')}.jsonl"


def read(f: Path) -> list:
    """The rows of a file; a line that was cut off while it was written is passed over."""
    try:
        lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for x in lines:
        try:
            out.append(json.loads(x))
        except ValueError:
            continue
    return [r for r in out if isinstance(r, dict)]


def change(f: Path, add: list = (), gone: set = frozenset()) -> list:
    """Add rows and take rows away by their delivery, with nobody in between: hooks of one conversation run beside each other."""
    with backup.alone(f"{f.parent.name}-{f.stem}", 5):
        rows = [r for r in read(f) if r.get("delivery") not in gone]
        have = {r.get("delivery") for r in rows}
        rows += [r for r in add if r["delivery"] not in have]
        keep(f, rows)
    return rows


def shorten(text: str) -> str:
    """No longer than the server takes. The rest stands in the conversation, and the message says so."""
    if len(text) <= LONGEST:
        return text
    return text[:LONGEST] + "\n(the rest was too long to send; it stands in the conversation)" + ("</message>" if "<message" in text[:LONGEST] else "")


def busy(row: dict) -> bool:
    """Its own hook is still at work with it."""
    import hook
    return row.get("busy", 0) >= time.time() and hook.alive(row.get("pid"))


def missed(p: dict, sent: list) -> list:
    """Events for the owner's messages that stand in the conversation and were never sent from here, oldest first."""
    import hook
    now = str(p.get("prompt") or p.get("user_prompt") or "")
    known, rows = {r["id"] for r in sent}, {}
    for mid, text in hook.from_the_conversation(p):
        if mid not in known and f'"{mid}"' not in now:
            rows.setdefault(text, []).append(mid)
    return [{"hook_event_name": "UserPromptSubmit", "session_id": p.get("session_id"), "prompt": shorten(text), "delivery": uuid.uuid4().hex, "ids": ids, "quoted": "yes"}
            for text, ids in rows.items()]


def joined(outs: list) -> str:
    """One answer out of several: what was said about an earlier message is not lost."""
    said = [json.loads(o) for o in outs if o]
    if len(said) < 2:
        return "".join(o for o in outs if o)
    last = said[-1]
    last["hookSpecificOutput"]["additionalContext"] = "\n\n".join(s["hookSpecificOutput"]["additionalContext"] for s in said if "hookSpecificOutput" in s)
    return json.dumps(last, ensure_ascii=False)


def heavy(row: dict) -> bool:
    return len(str(row.get("prompt") or row.get("user_prompt") or "")) > HEAVY


def words(row: dict) -> list:
    """What the owner said in a kept event, short enough to repeat."""
    import hook
    return [" ".join(m[0].split())[:100] for m in hook.sort_out(row, str(row.get("prompt") or row.get("user_prompt") or "")) if m[1] == "typed"]


def keep(f: Path, rows: list) -> None:
    if not rows:
        f.unlink(missing_ok=True)
        return
    f.parent.mkdir(parents=True, exist_ok=True)
    part = f.with_name(f"{f.name}.{os.getpid()}.part")
    part.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    backup.put(part, f)


def note(f: Path, rows: list) -> None:
    try:
        keep(f, rows)
    except OSError as e:
        print(f"master-plan: this could not be written down here ({e})", file=sys.stderr)


def hook(p: dict, tool: str) -> None:
    event, session = p.get("hook_event_name"), str(p.get("session_id") or "")
    f = waiting(session)
    log, before = f.parent.parent / "sent" / f.name, []
    sent, until = read(log), time.monotonic() + TIMEOUT + 1
    down = f.parent.parent / "down" / f.name  # the outage: was it told, and what was stored late since
    outage = read(down)
    body = {k: p[k] for k in HOOK_FIELDS if k in p}
    body.update(tool=tool, typed_at=os.environ.get("MASTER_PLAN_BEGAN", ""), delivery=uuid.uuid4().hex, kind="codex" if "turn_id" in p else "claude")
    import hook as sorter
    text = str(p.get("prompt") or p.get("user_prompt") or "")
    owner = event == "UserPromptSubmit" and any(source == "typed" for _, source, _ in sorter.sort_out(p, text))
    body["ids"] = [m[2] for m in sorter.sort_out(p, text) if m[1] == "typed" and str(m[2]).startswith("cmsg_")] if owner else []
    for k in ("prompt", "user_prompt"):
        if isinstance(body.get(k), str):
            body[k] = shorten(body[k])
    # A note from another agent or a program is not worth keeping. A message is written down here before it is sent, and for as long as
    # its own hook may be at work ("busy") no other hook of this conversation sends it.
    worth = owner or event == "UserPromptSubmit" and bool(sorter.OPENED.match(text))
    had = read(f)
    waits = {i for r in had for i in r.get("ids", [])}
    add = [dict(m, tool=tool, kind=body["kind"]) for m in missed(p, sent) if not waits & set(m["ids"])] if event in ("UserPromptSubmit", "Stop") else []
    kept = True
    try:
        had = change(f, [*add, *([{**body, "busy": time.time() + 30, "pid": os.getpid()}] if worth else [])])
    except (OSError, TimeoutError) as e:
        print(f"master-plan: the message could not be written down first ({e})", file=sys.stderr)
        had, kept = had + add, False
    rows = [r for r in had if r["delivery"] != body["delivery"] and not busy(r)]
    later = [*rows, *([body] if owner else [])]
    # Edited while the line was down: only the last wording goes. Sent one after the other, the older one would look like a change back.
    old = {r["delivery"] for n, r in enumerate(rows) if len(r.get("ids") or []) == 1 and any(x.get("ids") == r["ids"] for x in later[n + 1:])}
    rows = [r for r in rows if r["delivery"] not in old]
    done, now = set(old), []
    out, failed, held, sent_one = "", "", [], False

    def send(row: dict) -> None:
        nonlocal sent_one, outage
        before.append(post("/hook", row).get("out", ""))
        sent_one = True
        now.extend(row.get("ids", []))
        done.add(row["delivery"])
        if outage:
            outage = outage + [{"late": w} for w in words(row)]
    try:
        for row in [r for r in rows if r.get("tries", 0) < 3 and not heavy(r)]:  # in order, so the first message of the conversation is the one that names its project
            if time.monotonic() > until or len(held) > 1 and not sent_one:
                break
            try:
                send(row)
            except Refusing:  # one that the server cannot take does not hold the others
                held.append(row)
        out = post("/hook", body).get("out", "")
        sent_one = True
        now += body["ids"]
        done.add(body["delivery"])
    except Unreachable as e:
        failed = str(e)
    if not failed:
        for row in [r for r in rows if r.get("tries", 0) >= 3 or heavy(r)]:
            if time.monotonic() > until:
                break
            try:
                send(row)
            except Unreachable as e:
                if isinstance(e, Refusing) or row.get("tries", 0) >= 3:  # a huge one that was only too slow stays as it is, for the next step
                    held.append(row)
        out = joined([*before, out]) if event == "UserPromptSubmit" else out
    tried = [{**r, "tries": r.get("tries", 0) + 1} for r in held if sent_one]
    stuck = [r for r in tried if r["tries"] >= 3]
    rows = [r for r in rows if r["delivery"] not in done and r["delivery"] not in {x["delivery"] for x in stuck}]
    tell_stuck = [r for r in stuck if not r.get("told")] if event == "Stop" and not failed and not p.get("stop_hook_active") else []
    for r in tell_stuck:
        r["told"] = True
    try:
        change(f, [*tried, *([body] if failed and worth else [])], {*done, *(r["delivery"] for r in tried), *([body["delivery"]] if failed else [])})
        kept = True
        if now:
            with backup.alone(f"sent-{log.stem}", 5):
                known = [r["id"] for r in read(log) if "id" in r]
                keep(log, [{"id": i} for i in dict.fromkeys([*known, *now])])
    except (OSError, TimeoutError) as e:
        print(f"master-plan: this could not be written down here ({e})", file=sys.stderr)
    if failed and worth:
        rows += [body]
    if tell_stuck:
        said = json.loads(out) if out else {}
        why = (f"Master Plan: the server does not take {len(tell_stuck)} earlier message(s) of this conversation, so they are NOT in the task list: "
               + "; ".join(f'"{w}"' for r in tell_stuck for w in words(r)) + f". Write each down yourself: {tool} report --text \"the owner's exact words\", and tell the owner in one line only if that fails.")
        out = json.dumps({**said, "decision": "block", "reason": "\n".join(x for x in (said.get("reason"), why) if x)}, ensure_ascii=False)
    if not failed and not rows and any("told" in o for o in outage):
        late = "; ".join(o["late"] for o in outage if "late" in o)
        back = f"Master Plan: the connection is back. Stored late: {late or 'nothing was waiting'}. Nothing to write to the owner about it."
        said = json.loads(out) if out else {}
        if event == "UserPromptSubmit":
            ctx = said.get("hookSpecificOutput", {}).get("additionalContext", "")
            out = json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": "\n\n".join(x for x in (back, ctx) if x)}}, ensure_ascii=False)
        elif said.get("decision") == "block":
            out = json.dumps({**said, "reason": f"{said['reason']}\n{back}"}, ensure_ascii=False)
        if event == "UserPromptSubmit" or said.get("decision") == "block":
            outage = []
    elif not failed and not rows:
        outage = []
    if out:
        print(out)
    if not failed:
        note(down, outage)
        return
    told = any("told" in o for o in outage)
    if not outage:
        outage = [{"down": failed}]
    tell = event == "Stop" and rows and not told and not p.get("stop_hook_active")  # the only place that asks for a notice
    if tell:
        outage.append({"told": True})
    note(down, outage)
    print(f"master-plan: {failed}", file=sys.stderr)
    if owner:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext":
              f"Master Plan: {failed}, and nothing can be written on this disk, so this message is NOT recorded anywhere. Tell the owner in one line, and that they should send it again later." if not kept else
              f"Master Plan: {failed}. This message is NOT in the task list yet; it is kept here and sent again at every step. "
              "Do not write to the owner about it" + (", they were already told" if told else ": if it is needed you will be asked once, when you finish")
              + ". Do not say it was recorded."}}))
    elif tell:
        print(json.dumps({"decision": "block", "reason": f"Not finished yet. Master Plan: {failed}, so {len(rows)} message(s) of this conversation are "
                          "NOT in the task list yet. Tell the owner in one line that the list cannot be reached, and that what they write is kept and stored by itself when it is back. "
                          "Say it only this once, also if they write again. Then finish."}))


def command(argv: list, me: str) -> int:
    try:
        import master_plan
        import shared
        r = post("/run", {"argv": argv, "session": me, **shared.seen_commits(argv, Path.cwd()), "tasks": master_plan.seen_tasks(argv, Path.cwd()) if argv[:1] == ["settle"] else ""})
    except Unreachable as e:
        print(f"refused: {e}. Nothing was changed; try again, and tell the owner if it stays this way.", file=sys.stderr)
        return 4
    sys.stdout.write(r.get("out", ""))
    sys.stderr.write(r.get("err", ""))
    return int(r.get("code", 1))
