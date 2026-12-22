"""Copies of a project's tasks, kept outside the project so that `git clean`, a deleted folder or a bad script cannot take them.

  <MASTER_PLAN_HOME>/backups/<project>-<hash of its path>/latest.sqlite      after every write
  <MASTER_PLAN_HOME>/backups/<project>-<hash of its path>/YYYY-MM-DD.sqlite  the first write of each day, 14 kept
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

KEEP_DAYS = 14


def home() -> Path:
    given = os.environ.get("MASTER_PLAN_HOME")
    if given:
        return Path(given)
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "master-plan"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "master-plan"


def folder(root: Path) -> Path:
    digest = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:8]
    return home() / "backups" / f"{re.sub(r'[^A-Za-z0-9._-]+', '_', root.name) or 'project'}-{digest}"


def count(path: Path) -> int:
    """Number of tasks in a copy; raises when the copy is not a whole, readable task database."""
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=15)) as c:
        got = c.execute("pragma integrity_check").fetchone()[0]
        if got != "ok":
            raise sqlite3.DatabaseError(f"{path.name}: {got}")
        return c.execute("select count(*) from tasks").fetchone()[0]


def copy(conn: sqlite3.Connection, dest: Path) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f"{dest.name}.{os.getpid()}.part")
    try:
        tmp.unlink(missing_ok=True)
        with closing(sqlite3.connect(str(tmp))) as out:
            conn.backup(out)
            out.execute("pragma journal_mode=delete")
        n = count(tmp)
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        os.replace(tmp, dest)
        return n
    finally:
        tmp.unlink(missing_ok=True)


def after_write(conn: sqlite3.Connection, root: Path) -> None:
    f = folder(root)
    latest = f / "latest.sqlite"
    copy(conn, latest)
    (f / "project.txt").write_text(str(root) + "\n", encoding="utf-8")
    day = f / f"{datetime.now(timezone.utc):%Y-%m-%d}.sqlite"
    if not day.exists():
        copy(conn, day)
        for old in days(root)[:-KEEP_DAYS]:
            old.unlink(missing_ok=True)


def days(root: Path) -> list[Path]:
    f = folder(root)
    return sorted(p for p in f.glob("*.sqlite") if re.fullmatch(r"\d{4}-\d\d-\d\d", p.stem)) if f.exists() else []


def restore(root: Path, which: str = "latest") -> dict:
    """Put a copy back. The database that is there now, if any, is moved aside, never overwritten."""
    if which != "latest" and not re.fullmatch(r"\d{4}-\d\d-\d\d", which):
        raise ValueError("--from is `latest` or a day like 2027-01-31")
    src = folder(root) / f"{which}.sqlite"
    if not src.exists():
        raise FileNotFoundError(f"no copy named {which} for {root}")
    n = count(src)
    db = root / ".watchpost" / "db.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    aside = None
    if db.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        aside = db.with_name(f"db.sqlite.before-restore-{stamp}")
        with closing(sqlite3.connect(str(db), timeout=15)) as c:
            copy_error = None
            try:
                copy(c, aside)
            except sqlite3.DatabaseError as e:  # a damaged database: keep its bytes as they are
                copy_error = e
        if copy_error is not None:
            os.replace(db, aside)
    for x in ("-wal", "-shm"):
        db.with_name(db.name + x).unlink(missing_ok=True)
    tmp = db.with_name("db.sqlite.restoring")
    tmp.write_bytes(src.read_bytes())
    os.replace(tmp, db)
    return {"tasks": n, "from": str(src), "moved_aside": str(aside) if aside else None}
