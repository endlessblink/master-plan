"""The keys of this computer stand in a file of their own (keys.json), so that whoever looks at the settings does not see one."""
from __future__ import annotations

import json

import backup

# What the settings say in its place. No header of a request can hold a line break, so a program that does not know the other file never sends it:
# it works as without a connection, and what it wrote down waits.
MARK = "in keys.json\n"


def places(c: dict) -> list:
    """(name in the file, the part of the settings that holds the key) for each."""
    return ([("server", c["server"])] if c.get("server") else []) + [(f"shared {r}", x) for r, x in (c.get("shared") or {}).items()]


def file():
    return backup.home() / "keys.json"


def fill(c: dict) -> dict:
    """The settings with the keys in their places. One that cannot be found stays a mark."""
    empty = [(n, x) for n, x in places(c) if x.get("key") == MARK]
    for f in (file(), file().with_name("keys.before.json")) if empty else ():
        try:
            have = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for n, x in empty:
            if x["key"] == MARK and isinstance(have, dict) and have.get(n):
                x["key"] = have[n]
    server = c.get("server") or {}
    if empty and server.get("key") == MARK:
        del server["key"]  # then connecting the next project asks for a new one
    for n, x in empty:
        if x.get("key") == MARK and server.get("key") and x.get("url") == server.get("url"):  # one key opens all of them on the same server
            x["key"] = server["key"]
    return c


def split(c: dict) -> tuple:
    """(the settings with marks, the keys)."""
    c = json.loads(json.dumps(c))
    keys = {n: x["key"] for n, x in places(c) if x.get("key") and x["key"] != MARK}
    for n, x in places(c):
        if n in keys:
            x["key"] = MARK
    return c, keys


def move() -> None:
    """Settings from before this still have the key inside: it moves out, once."""
    import door
    import master_plan
    f = backup.home() / "config.json"

    def inside() -> bool:
        try:
            return bool(split(json.loads(f.read_text(encoding="utf-8")))[1])
        except (OSError, ValueError):
            return False
    if inside():
        with backup.alone("config", 30):
            if inside():
                door.save(master_plan.config())
