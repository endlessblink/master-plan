#!/usr/bin/env python3
"""The door: lets conversations that run elsewhere use the one task database on this computer. Standard library only.

  master-plan door --new-key <name> --channel chan_...   make a key for the listed projects (printed once, stored as a hash)
  master-plan door --remove-key <name>
  master-plan door --port <n>                            listen on this computer only; put https (a tunnel or a proxy) in front

  POST /hook   one hook event; the same hook.py runs here, against the project the conversation belongs to
  POST /run    one command of a conversation the door already knows, from a short list, always under that conversation's own name

A conversation belongs to the project its first message came from (`setup --channel`). It cannot name a folder.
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
COMMANDS = {"task", "edit", "settle", "approve", "claim", "next", "touch", "release", "handoff", "done", "drop", "today", "requests", "show", "list", "report"}
EVENTS = {"SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"}
LIMIT = 1_000_000


def digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def channels_for(auth: str) -> list | None:
    """The projects this key opens; None for no key or a wrong one."""
    import master_plan
    got = digest(auth[7:].strip()) if auth.startswith("Bearer ") else ""
    found = None
    for k in (master_plan.config().get("keys") or {}).values():
        if hmac.compare_digest(got, k["sha256"]):
            found = k["channels"]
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
        if argv[i] == "--by":
            i += 2
            continue
        if not argv[i].startswith("--by="):
            rest.append(argv[i])
        i += 1
    if "--commit" in rest and rest[0] == "done":  # work pushed from elsewhere is not in this copy yet
        subprocess.run(["git", "-C", str(root), "fetch", "--quiet", "origin"], capture_output=True, timeout=25)
    r = child("mp.py", ["--cwd", str(root), *rest], "", {"MASTER_PLAN_BY": me})
    return {"code": r.returncode, "out": r.stdout, "err": r.stderr}


class Door(BaseHTTPRequestHandler):
    server_version, sys_version, timeout = "master-plan", "", 30

    def log_message(self, fmt, *args):  # never the words of a message
        print(f"{self.command} {self.path[:40]} {args[1] if len(args) > 1 else ''}", file=sys.stderr, flush=True)

    def answer(self, code: int, body: dict) -> None:
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def do_POST(self):
        allowed = channels_for(self.headers.get("Authorization", ""))
        if allowed is None:
            return self.answer(401, {"error": "no"})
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
            self.answer(200, do(p if isinstance(p, dict) else {}, allowed))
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
