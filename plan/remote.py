"""The far side of the door: a conversation that does not run on the computer that holds the tasks (a claude.ai cloud thread).

It keeps no tasks. Hook events and commands go over https to the one database (door.py), and the answer comes back.

  MASTER_PLAN_URL   the door's address; set, it switches this mode on
  MASTER_PLAN_KEY   only where nothing adds the key to the request; in a claude.ai environment a network secret does

A message that could not be delivered is kept here, sent again at the next step, and the agent is not let go in silence.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import backup

HOOK_FIELDS = ("hook_event_name", "session_id", "prompt", "user_prompt", "turn_id", "agent_id", "stop_hook_active", "source")
TIMEOUT = 8


class Unreachable(Exception):
    pass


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
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise Unreachable({401: "the key was refused", 403: "the key was refused"}.get(e.code, f"the task server answered {e.code}")) from None
    except (OSError, ValueError) as e:
        raise Unreachable(f"no answer from the task server ({type(e).__name__})") from None


def waiting(session: str) -> Path:
    return backup.home() / "undelivered" / f"{''.join(c for c in session if c.isalnum() or c in '-_')}.jsonl"


def read(f: Path) -> list:
    try:
        return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()]
    except OSError:
        return []


def missed(p: dict, sent: list) -> list:
    """Events for the owner's messages that stand in the conversation and were never sent from here, oldest first."""
    import hook
    now = str(p.get("prompt") or p.get("user_prompt") or "")
    known, rows = {r["id"] for r in sent}, {}
    for mid, text in hook.from_the_conversation(p):
        if mid not in known and f'"{mid}"' not in now:
            rows.setdefault(text, []).append(mid)
    return [{"hook_event_name": "UserPromptSubmit", "session_id": p.get("session_id"), "prompt": text, "delivery": uuid.uuid4().hex, "ids": ids}
            for text, ids in rows.items()]


def joined(outs: list) -> str:
    """One answer out of several: what was said about an earlier message is not lost."""
    said = [json.loads(o) for o in outs if o]
    if len(said) < 2:
        return "".join(o for o in outs if o)
    last = said[-1]
    last["hookSpecificOutput"]["additionalContext"] = "\n\n".join(s["hookSpecificOutput"]["additionalContext"] for s in said if "hookSpecificOutput" in s)
    return json.dumps(last, ensure_ascii=False)


def keep(f: Path, rows: list) -> None:
    if not rows:
        f.unlink(missing_ok=True)
        return
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def hook(p: dict, tool: str) -> None:
    event, session = p.get("hook_event_name"), str(p.get("session_id") or "")
    f = waiting(session)
    rows, log, before = read(f), f.parent.parent / "sent" / f.name, []
    sent, until = read(log), time.monotonic() + 9
    waits = {i for r in rows for i in r.get("ids", [])}
    body = {k: p[k] for k in HOOK_FIELDS if k in p}
    body.update(tool=tool, delivery=uuid.uuid4().hex, kind="codex" if "turn_id" in p else "claude")
    import hook as sorter
    text = str(p.get("prompt") or p.get("user_prompt") or "")
    owner = event == "UserPromptSubmit" and any(source == "typed" for _, source, _ in sorter.sort_out(p, text))
    body["ids"] = [m[2] for m in sorter.sort_out(p, text) if m[1] == "typed" and str(m[2]).startswith("cmsg_")] if owner else []
    if event in ("UserPromptSubmit", "Stop"):
        rows += [dict(m, tool=tool, kind=body["kind"]) for m in missed(p, sent) if not waits & set(m["ids"])]
    out, failed = "", ""
    try:
        while rows and time.monotonic() < until:  # in order, so the first message of the conversation is the one that names its project
            before.append(post("/hook", rows[0]).get("out", ""))
            sent += [{"id": i} for i in rows.pop(0).get("ids", [])]
        out = post("/hook", body).get("out", "")
        sent += [{"id": i} for i in body["ids"]]
        out = joined([*before, out]) if event == "UserPromptSubmit" else out
    except Unreachable as e:
        failed = str(e)
        if owner:  # a note from another agent or a program is not worth keeping, and nobody is told it was lost
            rows.append(body)
    keep(f, rows)
    keep(log, sent)
    if out:
        print(out)
    if not failed:
        return
    print(f"master-plan: {failed}", file=sys.stderr)
    if owner:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext":
              f"Master Plan: {failed}. This message is NOT in the task list yet; it is kept here and sent again at every step. "
              "If it is still not delivered when you finish, say so to the owner in one line."}}))
    elif event == "Stop" and rows and not p.get("stop_hook_active"):
        print(json.dumps({"decision": "block", "reason": f"Not finished yet. Master Plan: {failed}, so {len(rows)} message(s) of this conversation are "
                          "NOT in the task list. Tell the owner that in one line, with what was asked, so it is not lost. Then finish."}))


def command(argv: list, me: str) -> int:
    try:
        r = post("/run", {"argv": argv, "session": me})
    except Unreachable as e:
        print(f"refused: {e}. Nothing was changed; try again, and tell the owner if it stays this way.", file=sys.stderr)
        return 4
    sys.stdout.write(r.get("out", ""))
    sys.stderr.write(r.get("err", ""))
    return int(r.get("code", 1))
