#!/usr/bin/env python3
"""The door: lets conversations that run elsewhere use the one task database on this computer. Standard library only.

  master-plan door --new-key <name> --channel chan_...   make a key for the listed projects (printed once, stored as a hash)
  master-plan door --remove-key <name>
  master-plan door --port <n>                            listen on this computer only; put https (a tunnel or a proxy) in front

  POST /hook   one hook event; the same hook.py runs here, against the project the conversation belongs to
  POST /run    one command of a conversation the door already knows, from a short list, always under that conversation's own name

A conversation belongs to the project its first message came from (`setup --channel`). It cannot name a folder.
Nothing is answered without a key. An address that keeps trying wrong keys is shut out for a while, and every request is written to
door.log beside the settings: when, from where, which key, which event or command, the answer; never the words.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
COMMANDS = {"task", "edit", "settle", "approve", "claim", "next", "touch", "release", "handoff", "done", "drop", "today", "requests", "show", "list", "report"}
EVENTS = {"SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"}
LIMIT = 1_000_000
WRONG, WITHIN, SHUT_OUT = 20, 600, 900  # so many wrong keys in so many seconds, and the address waits this long
LOG_LIMIT = 5_000_000


class Guard:
    """Wrong keys, counted by address. A missing key is refused but not counted: a conversation without the secret is no attack."""

    def __init__(self):
        self.lock, self.wrong, self.out = threading.Lock(), {}, {}

    def shut(self, who: str) -> bool:
        with self.lock:
            return self.out.get(who, 0) > time.monotonic()

    def miss(self, who: str) -> None:
        now = time.monotonic()
        with self.lock:
            self.out = {k: t for k, t in self.out.items() if t > now}
            self.wrong = {k: v for k, v in self.wrong.items() if v[-1] > now - WITHIN}
            tries = [t for t in self.wrong.get(who, []) if t > now - WITHIN] + [now]
            self.wrong[who] = tries
            if len(tries) >= WRONG:
                self.out[who] = now + SHUT_OUT
                del self.wrong[who]


GUARD, LOG_LOCK = Guard(), threading.Lock()


def log(**row) -> None:
    import backup
    f = backup.home() / "door.log"
    with LOG_LOCK:
        f.parent.mkdir(parents=True, exist_ok=True)
        if f.exists() and f.stat().st_size > LOG_LIMIT:
            f.replace(f.with_suffix(".log.1"))
        with f.open("a", encoding="utf-8") as out:
            out.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **row}, ensure_ascii=False) + "\n")


def digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def key_for(auth: str) -> tuple | None:
    """The key's name and the projects it opens; None for no key or a wrong one."""
    import master_plan
    got = digest(auth[7:].strip()) if auth.startswith("Bearer ") else ""
    found = None
    for name, k in (master_plan.config().get("keys") or {}).items():
        if hmac.compare_digest(got, k["sha256"]):
            found = (name, k["channels"])
    return found


def child(script: str, argv: list, stdin: str, extra: dict) -> subprocess.CompletedProcess:
    """The real tool in a process of its own, with nothing of the door's surroundings that could pass for an agent's."""
    import backup
    empty = backup.home() / "door"  # not a project, so only the channel decides where a message goes
    empty.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "CODEX", "MASTER_PLAN_BY", "MASTER_PLAN_URL", "MASTER_PLAN_KEY", "MASTER_PLAN_TOOL"))}
    return subprocess.run([sys.executable, str(HERE / script), *argv], input=stdin, capture_output=True, text=True, encoding="utf-8",
                          cwd=empty, env={**env, **extra}, timeout=35)


def session_root(me: str, allowed: list) -> Path | None:
    import backup
    import master_plan
    try:
        root = (backup.home() / "sessions" / re.sub(r"[^A-Za-z0-9._-]", "_", me)).read_text(encoding="utf-8")
    except OSError:
        return None
    known = master_plan.config().get("channels") or {}
    return Path(root) if root in [known.get(c) for c in allowed] else None


def do_hook(p: dict, allowed: list) -> dict:
    import backup
    if p.get("hook_event_name") not in EVENTS:
        return {"out": ""}
    clean = {k: p[k] for k in ("hook_event_name", "session_id", "prompt", "user_prompt", "agent_id", "delivery", "source") if isinstance(p.get(k), str)}
    if p.get("kind") == "codex":
        clean["turn_id"] = "remote"
    clean["cwd"] = str(backup.home() / "door")
    tool = str(p.get("tool") or "")[:400]
    r = child("hook.py", [], json.dumps(clean, ensure_ascii=False), {"MASTER_PLAN_TOOL_LINE": tool, "MASTER_PLAN_ONLY_CHANNELS": ",".join(allowed) or "-"})
    if r.stderr.strip():
        print(f"hook: {r.stderr.strip()[:300]}", file=sys.stderr, flush=True)
        if clean["hook_event_name"] == "UserPromptSubmit" and not r.stdout.strip():
            raise RuntimeError("the message was not stored")  # the other side keeps it and sends it again
    return {"out": r.stdout.strip()}


def do_run(p: dict, allowed: list) -> dict:
    argv, me = p.get("argv"), str(p.get("session") or "")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv) or argv[0] not in COMMANDS:
        return {"code": 2, "err": f"refused: from here you can use: {', '.join(sorted(COMMANDS))}\n"}
    root = session_root(me, allowed)
    if not root:
        return {"code": 2, "err": "refused: this conversation is not connected to a project here\n"}
    rest, i = [argv[0]], 1
    while i < len(argv):  # a conversation speaks only for itself
        if argv[i] in ("--by", "--b"):
            i += 2
            continue
        if not argv[i].startswith(("--by=", "--b=")):
            rest.append(argv[i])
        i += 1
    if "--commit" in rest and rest[0] == "done":  # work pushed from elsewhere is not in this copy yet
        subprocess.run(["git", "-C", str(root), "fetch", "--quiet", "origin"], capture_output=True, timeout=25)
    r = child("mp.py", ["--cwd", str(root), *rest], "", {"MASTER_PLAN_BY": me})
    return {"code": r.returncode, "out": r.stdout, "err": r.stderr}


class Door(BaseHTTPRequestHandler):
    server_version, sys_version, timeout = "master-plan", "", 30

    def log_message(self, fmt, *args):  # every request has its own line in door.log
        pass

    def answer(self, code: int, body: dict) -> None:
        log(**{"from": self.who(), "key": self.key, "do": f"{self.command} {self.path[:40]}", **self.what, "answer": code})
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def who(self) -> str:
        """The caller's address: the last one written by the tunnel or proxy in front, which is the only thing that can reach this port."""
        return self.headers.get("X-Forwarded-For", "").split(",")[-1].strip()[:60] or self.client_address[0]

    def allowed(self) -> list | None:
        """The projects this request may touch; None when it was already refused."""
        self.key, self.what, auth = None, {}, self.headers.get("Authorization", "")
        if self.headers.get("X-Forwarded-Proto", "https").split(",")[-1].strip().lower() != "https":
            self.answer(403, {"error": "https only"})  # the key would travel in the open
            return None
        if GUARD.shut(self.who()):
            self.answer(429, {"error": "wait"})
            return None
        found = key_for(auth)
        if not found:
            if auth.strip() not in ("", "Bearer"):
                GUARD.miss(self.who())
            self.answer(401, {"error": "no"})
            return None
        self.key = found[0]
        return found[1]

    def refuse(self):
        if self.allowed() is not None:
            self.answer(405, {"error": "no"})

    do_GET = do_HEAD = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = refuse

    def do_POST(self):
        allowed = self.allowed()
        if allowed is None:
            return
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            size = 0
        if not 0 < size <= LIMIT:
            return self.answer(413, {"error": "size"})
        do = {"hook": do_hook, "run": do_run}.get(self.path.rsplit("/", 1)[-1])
        if not do:
            return self.answer(404, {"error": "no"})
        try:
            p = json.loads(self.rfile.read(size))
            p = p if isinstance(p, dict) else {}
            argv, me = p.get("argv"), str(p.get("session") or p.get("session_id") or "")
            first = argv[0] if isinstance(argv, list) and argv else None
            known = isinstance(first, str) and first in COMMANDS
            self.what = {"what": first if known else "refused command" if argv else str(p.get("hook_event_name"))[:30], "session": me[-12:]}
            self.answer(200, do(p, allowed))
        except ValueError:
            self.answer(400, {"error": "json"})
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            print(f"door: {type(e).__name__}", file=sys.stderr, flush=True)
            self.answer(503, {"error": "try again"})


def cmd_door(args, root: Path) -> int:
    import backup
    import master_plan
    from rules import Refused
    c = master_plan.config()
    if args.new_key or args.remove_key:
        keys = c.setdefault("keys", {})
        if args.remove_key and not keys.pop(args.remove_key, None):
            raise Refused(f"refused: there is no key named {args.remove_key}")
        out = {"ok": True}
        if args.new_key:
            missing = [x for x in args.channel if x not in (c.get("channels") or {})]
            if not args.channel or missing:
                raise Refused("refused: name the claude.ai projects this key opens (--channel chan_...), each connected with `setup --channel` first")
            key = "mp_" + secrets.token_urlsafe(32)
            keys[args.new_key] = {"sha256": digest(key), "channels": args.channel}
            out["key"] = key
        f = backup.home() / "config.json"
        f.write_text(json.dumps(c, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({**out, "keys": {k: v["channels"] for k, v in keys.items()}}))
        return 0
    if not args.port:
        raise Refused("refused: --port says where to listen")
    s = ThreadingHTTPServer(("127.0.0.1", args.port), Door)
    s.daemon_threads = True
    print(f"door open on this computer, port {s.server_address[1]}", file=sys.stderr, flush=True)
    s.serve_forever()
    return 0


def add_command(sub) -> None:
    p = sub.add_parser("door", help="Let conversations that run elsewhere (claude.ai cloud threads) use this computer's tasks")
    p.add_argument("--port", type=int)
    p.add_argument("--new-key", metavar="NAME")
    p.add_argument("--remove-key", metavar="NAME")
    p.add_argument("--channel", action="append", default=[], help="a claude.ai project the key opens (repeat)")
    p.set_defaults(fn=cmd_door)
