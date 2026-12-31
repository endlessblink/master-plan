#!/usr/bin/env python3
"""The door: lets conversations that run elsewhere use the one task database on this computer. Standard library only.

  master-plan door --new-key <name> --channel chan_...   make a key for the listed projects (printed once, stored as a hash)
  master-plan door --key-link <name> [--channel chan_...]  a page address that makes the key and shows it once, to whoever presses its
                                                         button within a day; an older key of that name stops at that moment
  master-plan door --remove-key <name>                   the key opens nothing from now on; its name stays known, for the log
  master-plan door --decoy <name>                        a key that opens nothing, to leave where nobody has a reason to look: whoever
                                                         tries it gets the answer of a wrong key, and door.log says which decoy it was
  master-plan door --port <n>                            listen on this computer only; put https (a tunnel or a proxy) in front

  POST /hook   one hook event; the same hook.py runs here, against the project the conversation belongs to
  POST /run    one command of a conversation the door already knows, from a short list, always under that conversation's own name

A conversation belongs to the project its first message came from (`setup --channel`). It cannot name a folder.
Nothing is answered without a key. An address that keeps trying wrong keys is shut out for a while, and every request is written to
door.log beside the settings, one line each, never the words:
  at, from   when, and the address
  key, kind  the key's name, and "active", "cancelled" or "decoy"; null for something that was never a key here
  do, what   which event or command; session: the end of the conversation's id
  list       the list it was for, also one this key does not open; null when it named none that is here
  accepted   whether the key opened what was asked; answer: the number that was sent back
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import quiet  # noqa: E402
COMMANDS = {"task", "edit", "settle", "approve", "undo", "claim", "next", "touch", "release", "handoff", "done", "drop", "today", "requests", "show", "list", "report", "compare", "conflict", "link", "same", "track", "ask", "parts", "stopped"}
EVENTS = {"SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"}
LIMIT = 24_000_000  # one long message, or a long line of them; the size of a request is looked at only after the key
WRONG, WITHIN, SHUT_OUT = 20, 600, 900  # so many wrong keys in so many seconds, and the address waits this long
LOG_LIMIT = 5_000_000
LINK_HOURS = 24
PAGE = {
    "he": ("rtl", "מפתח לרשימת המשימות", "המפתח יוצג פעם אחת בלבד. כדאי לפתוח קודם את הטופס שאליו מדביקים אותו, ורק אז ללחוץ.", "להציג את המפתח",
           "זה המפתח. מעתיקים אותו ומדביקים בטופס:", "להעתיק", "הועתק", "הקישור הזה כבר לא פעיל. אם המפתח לא הוצג אצלך, מבקשים קישור חדש."),
    "en": ("ltr", "Key for the task list", "The key is shown once only. Open the form you will paste it into first, then press.", "Show the key",
           "This is the key. Copy it into the form:", "Copy", "Copied", "This link no longer works. If you did not see the key, ask for a new link."),
}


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
            out.write(quiet.without(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **row}, ensure_ascii=False)) + "\n")


def digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def save(c: dict) -> None:
    import apart
    import backup
    home = backup.home()
    home.mkdir(parents=True, exist_ok=True)
    c, keys = apart.split(c)
    for name, what in (("keys", keys), ("config", c)):  # the keys first: whoever reads in between finds each in one of the two
        if name == "keys" and not keys:
            continue
        for to in (home / f"{name}.json", home / f"{name}.before.json"):  # the second is read when the first is damaged
            part = home / f"{name}.{secrets.token_hex(4)}.part"
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(json.dumps(what, indent=2) + "\n")
            backup.put(part, to)


def new_key(c: dict, name: str, channels: list) -> str:
    key, was = "mp_" + secrets.token_urlsafe(32), c.setdefault("keys", {}).get(name) or {}
    if was.get("sha256"):
        cancel(c, name, was)
    c["keys"][name] = {**was, "sha256": digest(key), "channels": channels}
    return key


def cancel(c: dict, name: str, was: dict) -> None:
    """A key that stopped is still known by its print: conversations that hold it are no attack, and the log can say which key it was."""
    c["replaced"] = [*(c.get("replaced") or []), {"name": name, "sha256": was["sha256"], "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}][-50:]


def key_for(auth: str) -> tuple:
    """(the key's name, its kind, the projects it opens, is it a computer's). The kind is None for no key and for one that was never made here."""
    import master_plan
    c, got, found = master_plan.config(), digest(auth[7:].strip()) if auth.startswith("Bearer ") else "", (None, None, [], False)
    for k in c.get("replaced") or []:
        k = k if isinstance(k, dict) else {"sha256": k}  # until 3.0.2 only the print was kept
        if hmac.compare_digest(got, k["sha256"]):
            found = (k.get("name"), "cancelled", [], False)
    for name, k in (c.get("keys") or {}).items():
        if hmac.compare_digest(got, k["sha256"]):
            found = (name, "decoy", [], False) if k.get("decoy") else (name, "active", k["channels"], bool(k.get("computer")))
    return found


def child(script: str, argv: list, stdin: str, extra: dict) -> subprocess.CompletedProcess:
    """The real tool in a process of its own, with nothing of the door's surroundings that could pass for an agent's."""
    import backup
    empty = backup.home() / "door"  # not a project, so only the channel decides where a message goes
    empty.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "CODEX", "PLAN_DB_HOST", "PLAN_DB_CLOSERS")) and (not k.startswith("MASTER_PLAN") or k in ("MASTER_PLAN_HOME", "MASTER_PLAN_TEST_ROOT"))}
    if script == "mp.py" and not stdin:  # a long message is longer than a command line may be (32 KB on Windows)
        argv, stdin = ["--argv-on-stdin"], json.dumps(argv, ensure_ascii=False)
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


def meant(do: str, p: dict, allowed: list) -> tuple:
    """(the name of the list a request is for, may the key open it), for the log only. A name always comes from the settings here, never from the request."""
    import backup
    import hook
    import master_plan
    known, argv, root = master_plan.config().get("channels") or {}, p.get("argv"), None
    if do == "sync":
        root = known.get(str(p.get("project")))
    else:
        me = str(p.get("session") or "") if do == "run" else hook.agent_of(cleaned(p)) or ""
        with contextlib.suppress(OSError, ValueError):
            root = (backup.home() / "sessions" / re.sub(r"[^A-Za-z0-9._-]", "_", me)).read_text(encoding="utf-8") if me else None
        if not root and do == "hook":
            c = cleaned(p)
            root = known.get(hook.channel_of(c.get("prompt") or c.get("user_prompt") or "", known))
        elif not root and isinstance(argv, list) and argv[:1] == ["report"] and len(allowed) == 1:
            root = known.get(allowed[0])
    return (Path(root).name, root in [known.get(x) for x in allowed]) if root else (None, do == "hook")


def cleaned(p: dict) -> dict:
    """What the hook here is given of an event: the known fields, and only text."""
    clean = {k: p[k] for k in ("hook_event_name", "session_id", "prompt", "user_prompt", "agent_id", "delivery", "source", "quoted", "shows", "took", "posted", "ended_with", "spoke", "said", "chose") if isinstance(p.get(k), str)}
    if p.get("kind") == "codex":
        clean["turn_id"] = "remote"
    return clean


def do_hook(p: dict, allowed: list) -> dict:
    import backup
    if p.get("hook_event_name") not in EVENTS:
        return {"out": ""}
    clean = {**cleaned(p), "cwd": str(backup.home() / "door")}
    tool = str(p.get("tool") or "")[:400]
    r = child("hook.py", [], json.dumps(clean, ensure_ascii=False), {"MASTER_PLAN_TYPED_AT": str(p.get("typed_at") or "")[:20], "MASTER_PLAN_TOOL_LINE": tool, "MASTER_PLAN_ONLY_CHANNELS": ",".join(allowed) or "-"})
    if r.stderr.strip():
        print(f"hook: {r.stderr.strip()[:300]}", file=sys.stderr, flush=True)
        if clean["hook_event_name"] == "UserPromptSubmit" and not r.stdout.strip():
            raise RuntimeError("the message was not stored")  # the other side keeps it and sends it again
    return {"out": r.stdout.strip()}


def sync(p: dict, allowed: list) -> dict:
    """The operations of a computer that has a copy of the list; only for a key that was made for a computer."""
    import master_plan
    import shared
    root = (master_plan.config().get("channels") or {}).get(p.get("project")) if p.get("project") in allowed else None
    if not root:
        raise NotHere("project")
    return shared.do_sync(p, Path(root))


def do_run(p: dict, allowed: list) -> dict:
    argv, me = p.get("argv"), str(p.get("session") or "")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv) or argv[0] not in COMMANDS:
        return {"code": 2, "err": f"refused: from here you can use: {', '.join(sorted(COMMANDS))}\n"}
    root = session_root(me, allowed)
    if not root and argv[0] == "report" and len(allowed) == 1:  # a place without hooks; the key says which project, and a reported message approves nothing
        import master_plan
        about = next((argv[i + 1] if a == "--message" else a.split("=", 1)[1] for i, a in enumerate(argv) if a.startswith("--message=") or a == "--message" and argv[i + 1:]), "")
        if about.startswith("cmsg_") and allowed[0].startswith("chan_") and not about[5:].startswith(allowed[0][5:]):  # a message's id begins with its project's
            return {"code": 2, "err": "refused: that message was written in another project, and the key used here does not open that one. Nothing was recorded\n"}
        root = (master_plan.config().get("channels") or {}).get(allowed[0])
    if not root:
        return {"code": 2, "err": "refused: this conversation is not connected to a project here\n"}
    if not Path(root).is_dir():
        return {"code": 2, "err": "refused: the project's folder is not on that computer now (moved, or on a disk that is not connected), so nothing was changed. What the owner writes is kept aside there. Tell them in one line\n"}
    if argv[0] == "stopped" and any(a.startswith("--a") for a in argv):
        return {"code": 2, "err": "refused: a conversation sees only the list of its own project\n"}
    if argv[0] == "compare" and "--messages" not in argv:
        return {"code": 2, "err": "refused: files are read where they are, not on the server\n"}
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
    import shared
    r = child("mp.py", ["--cwd", str(root), *rest], "", {"MASTER_PLAN_BY": me, "MASTER_PLAN_SEEN_COMMITS": shared.seen(p), "MASTER_PLAN_SEEN_DATES": shared.dates(p), "MASTER_PLAN_SEEN_TASKS": str(p.get("tasks") or "")[:20000]})
    return {"code": r.returncode, "out": r.stdout, "err": r.stderr}


class NotHere(Exception):
    """No such project for this key: it was taken off the server."""


class Door(BaseHTTPRequestHandler):
    server_version, sys_version, timeout = "master-plan", "", 30

    def log_message(self, fmt, *args):  # every request has its own line in door.log
        pass

    body_read = False
    key = kind = None
    opened = True

    def answer(self, code: int, body: dict) -> None:
        log(**{"from": self.who(), "key": self.key, "kind": self.kind, "do": f"{self.command} {'/key/' if self.path.startswith('/key/') else self.path[:40]}", "list": None, **self.what,
               "accepted": code == 200 and self.opened, "answer": code})
        if self.command == "POST" and not self.body_read:  # refused before it was read: Windows would cut the line, and the caller would never see why
            with contextlib.suppress(OSError, ValueError):
                self.connection.settimeout(2)
                self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1 << 16))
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

    def key_page(self) -> None:
        """The one page: makes a key and shows it once. Its address is as secret as a key until the button is pressed, and worth nothing after."""
        import master_plan
        self.key, self.what, w = None, {}, PAGE["he" if "he" in self.headers.get("Accept-Language", "he") else "en"]
        if self.headers.get("X-Forwarded-Proto", "https").split(",")[-1].strip().lower() != "https":
            return self.answer(403, {"error": "https only"})
        if GUARD.shut(self.who()):
            return self.answer(429, {"error": "wait"})
        token, key = digest(self.path[len("/key/"):]), None
        with master_plan.change_config() as c:
            link = (c.get("links") or {}).get(token)
            if link and link["until"] < time.time():
                link = None
            if link and self.command == "POST":
                del c["links"][token]
                key = new_key(c, link["name"], link["channels"])
        if not link:
            GUARD.miss(self.who())
            code, body = 404, f"<p>{w[7]}</p>"
        elif not key:
            code, body = 200, f'<p>{w[2]}</p><form method="post"><button>{w[3]}</button></form>'
        else:
            self.key = link["name"]
            code, body = 200, (f'<p><label for="k">{w[4]}</label></p><textarea id="k" readonly dir="ltr" rows="3">{html.escape(key)}</textarea>'
                               f"<p><button onclick=\"navigator.clipboard.writeText(document.getElementById('k').value);this.textContent='{w[6]}'\">{w[5]}</button></p>")
        log(**{"from": self.who(), "key": self.key, "do": f"{self.command} /key/", "what": "key shown" if key else "key page", "answer": code})
        data = (f'<!doctype html><html dir="{w[0]}"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><meta name="robots" content="noindex"><title>{w[1]}</title>'
                "<style>body{font:18px/1.6 system-ui;max-width:32rem;margin:2rem auto;padding:0 1rem;color:#111;background:#fff}h1{font-size:1.4rem}"
                "button{font:inherit;padding:.8rem 1.4rem}textarea{width:100%;box-sizing:border-box;font:16px monospace}</style>"
                f"<h1>{w[1]}</h1>{body}</html>").encode()
        self.send_response(code)
        for k, v in (("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(data))), ("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer"),
                     ("X-Frame-Options", "DENY"), ("Connection", "close")):
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        self.close_connection = True

    def allowed(self) -> list | None:
        """The projects this request may touch; None when it was already refused."""
        auth = self.headers.get("Authorization", "")
        self.what, (self.key, self.kind, opens, self.computer) = {}, key_for(auth)
        if self.headers.get("X-Forwarded-Proto", "https").split(",")[-1].strip().lower() != "https":
            self.answer(403, {"error": "https only"})  # the key would travel in the open
            return None
        if self.kind == "active":
            return opens
        if GUARD.shut(self.who()):
            self.answer(429, {"error": "wait"})
            return None
        if auth.strip() not in ("", "Bearer") and self.kind != "cancelled":  # a decoy counts like any wrong key, or it could be told from one
            GUARD.miss(self.who())
        self.answer(401, {"error": "no"})
        return None

    def refuse(self):
        if self.allowed() is not None:
            self.answer(405, {"error": "no"})

    do_PUT = do_PATCH = do_DELETE = do_OPTIONS = refuse

    def do_GET(self):
        self.key_page() if self.path.startswith("/key/") else self.refuse()

    do_HEAD = do_GET

    def do_POST(self):
        if self.path.startswith("/key/"):
            return self.key_page()
        allowed = self.allowed()
        if allowed is None:
            return
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            size = 0
        if not 0 < size <= LIMIT:
            return self.answer(413, {"error": "size"})
        do = {"hook": do_hook, "run": do_run, **({"sync": sync} if self.computer else {})}.get(self.path.rsplit("/", 1)[-1])
        if not do:
            return self.answer(404, {"error": "no"})
        try:
            self.body_read = True
            p = json.loads(self.rfile.read(size))
            p = p if isinstance(p, dict) else {}
            argv, me = p.get("argv"), str(p.get("session") or p.get("session_id") or "")
            first = argv[0] if isinstance(argv, list) and argv else None
            known = isinstance(first, str) and first in COMMANDS
            if isinstance(p.get("ops"), list):
                self.what = {"what": f"sync {len(p['ops'])}", "session": str(p.get("replica"))[-12:]}
            else:
                self.what = {"what": first if known else "refused command" if argv else str(p.get("hook_event_name"))[:30], "session": me[-12:]}
            self.what["list"], self.opened = meant(self.path.rsplit("/", 1)[-1], p, allowed)
            if do is do_hook and not self.opened and p.get("hook_event_name") == "UserPromptSubmit":  # a connected project, and another project's key: say so, and the message is kept there until the key is right
                return self.answer(403, {"error": "project"})
            self.answer(200, do(p, allowed))
        except NotHere:
            self.answer(404, {"error": "project"})
        except ValueError:
            self.answer(400, {"error": "json"})
        except Exception as e:  # whatever it was, the other side hears "not now" and keeps what it sent
            at = traceback.extract_tb(e.__traceback__)[-1]  # where, never the words of a message
            print(f"door: {type(e).__name__} at {Path(at.filename).name}:{at.lineno}", file=sys.stderr, flush=True)
            self.answer(503, {"error": "try again"})


def cmd_door(args, root: Path) -> int:
    import master_plan
    from rules import Refused
    if args.new_key or args.remove_key or args.key_link or args.decoy:
        with master_plan.change_config() as c:
            keys = c.setdefault("keys", {})
            if args.remove_key:
                if args.remove_key not in keys:
                    raise Refused(f"refused: there is no key named {args.remove_key}")
                cancel(c, args.remove_key, keys.pop(args.remove_key))
            if (keys.get(args.new_key or args.key_link) or {}).get("decoy"):
                raise Refused(f"refused: {args.new_key or args.key_link} is a decoy. A key that opens something needs another name")
            out = {"ok": True}
            if args.decoy:
                if args.decoy in keys:
                    raise Refused(f"refused: there is already a key named {args.decoy}, and it stays as it is. A decoy needs a name of its own")
                out["key"] = new_key(c, args.decoy, [])
                keys[args.decoy]["decoy"] = True
            if args.new_key or args.key_link:
                channels = args.channel or (keys.get(args.key_link) or {}).get("channels") or []
                if not channels or [x for x in channels if x not in (c.get("channels") or {})]:
                    raise Refused("refused: name the claude.ai projects this key opens (--channel chan_...), each connected with `setup --channel` first")
                if args.new_key:
                    out["key"] = new_key(c, args.new_key, channels)
                else:
                    token = secrets.token_urlsafe(32)
                    live = {t: k for t, k in (c.get("links") or {}).items() if k["until"] > time.time() and k["name"] != args.key_link}
                    c["links"] = {**live, digest(token): {"name": args.key_link, "channels": channels, "until": int(time.time()) + LINK_HOURS * 3600}}
                    out["page"] = f"/key/{token}"
        quiet.hand_over(json.dumps({**out, "keys": {k: v["channels"] for k, v in keys.items()}}))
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
    p.add_argument("--key-link", metavar="NAME", help="a page that makes this key and shows it once, for pasting from a phone")
    p.add_argument("--remove-key", metavar="NAME")
    p.add_argument("--decoy", metavar="NAME", help="a key that opens nothing: door.log tells when somebody tries it")
    p.add_argument("--channel", action="append", default=[], help="a claude.ai project the key opens (repeat)")
    p.set_defaults(fn=cmd_door)
