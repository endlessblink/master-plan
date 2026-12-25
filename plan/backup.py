"""Copies of a project's tasks, kept outside the project so that `git clean`, a deleted folder or a bad script cannot take them.

  <MASTER_PLAN_HOME>/backups/<project>-<hash of its path>/latest.sqlite      after every write
  <MASTER_PLAN_HOME>/backups/<project>-<hash of its path>/YYYY-MM-DD.sqlite  the first write of each day, 14 kept
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import re
import sqlite3
import subprocess
import time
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


def put(part: Path, to: Path) -> None:
    """Move a finished file into place. On Windows another program may hold the old one for a moment."""
    for wait in (0.05, 0.1, 0.2, 0.4, 0.8, None):
        try:
            return os.replace(part, to)
        except PermissionError:
            if wait is None:
                part.unlink(missing_ok=True)
                raise
            time.sleep(wait)


@contextlib.contextmanager
def alone(name: str, wait: float = 10):
    """One at a time on this computer, by the name of what is written. Raises TimeoutError."""
    f = home() / "locks" / f"{re.sub(r'[^A-Za-z0-9._-]', '_', name)}.lock"
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a+") as lf:
        lock(lf, wait)
        try:
            yield
        finally:
            unlock(lf)


def lock(lf, wait: float | None) -> None:
    end = None if wait is None else time.monotonic() + wait
    while True:
        try:
            if os.name == "nt":
                import msvcrt
                lf.seek(0)
                msvcrt.locking(lf.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lf, fcntl.LOCK_EX | (0 if end is None else fcntl.LOCK_NB))
            return
        except OSError:
            if end is not None and time.monotonic() > end:
                raise TimeoutError("another program is still busy with it") from None
            time.sleep(0.05)


def unlock(lf) -> None:
    if os.name == "nt":
        import msvcrt
        lf.seek(0)
        msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(lf, fcntl.LOCK_UN)


def read_text(f: Path) -> str:
    """A text file whatever editor saved it: Windows editors add a mark at the start, or write UTF-16."""
    b = f.read_bytes()
    if b[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return b.decode("utf-16", "replace").replace("\r\n", "\n")
    return b.decode("utf-8-sig", "replace").replace("\r\n", "\n")


def unusable(db: Path) -> str:
    """Why this database file cannot be used; empty when it can."""
    if not db.exists():
        return "missing"
    wal = db.with_name(db.name + "-wal")
    if db.stat().st_size == 0 and not (wal.exists() and wal.stat().st_size):
        return "empty"
    try:
        with closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as c:
            c.execute("select count(*) from sqlite_master").fetchone()
    except sqlite3.OperationalError:  # busy, or without the right to read it: not damaged
        return ""
    except sqlite3.DatabaseError as e:
        return f"damaged ({e})"
    return ""


def first_commit(root: Path) -> str:
    try:
        r = subprocess.run(["git", "-C", str(root), "rev-list", "--max-parents=0", "HEAD"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (r.stdout.split() or [""])[-1] if r.returncode == 0 else ""


def of(f: Path) -> tuple:
    """(the project's folder, its first commit) a backup folder was made for."""
    try:
        x = (f / "project.txt").read_text(encoding="utf-8").splitlines()
    except OSError:
        return "", ""
    return (x + [""])[0], (x + ["", ""])[1]


def has_own(root: Path) -> bool:
    """There is a copy, and it is of this project and not of another one that once stood in the same folder."""
    f = folder(root)
    if not (f / "latest.sqlite").exists():
        return False
    was, now = of(f)[1], first_commit(root)
    return not (was and now) or was == now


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
    at, commit = of(f)
    if at != str(root) or not commit:
        (f / "project.txt").write_text(f"{root}\n{commit or first_commit(root)}\n", encoding="utf-8")
    day = f / f"{datetime.now(timezone.utc):%Y-%m-%d}.sqlite"
    if not day.exists():
        copy(conn, day)
        for old in days(root)[:-KEEP_DAYS]:
            old.unlink(missing_ok=True)


def days(root: Path) -> list[Path]:
    f = folder(root)
    return sorted(p for p in f.glob("*.sqlite") if re.fullmatch(r"\d{4}-\d\d-\d\d", p.stem)) if f.exists() else []


def highest(root: Path) -> dict:
    """The highest numbers ever given to tasks and messages, by the list that is here and by every copy."""
    top = {"T": 0, "R": 0}
    for f in [root / ".watchpost" / "db.sqlite", *folder(root).glob("*.sqlite")]:
        if not f.exists():
            continue
        try:
            with closing(sqlite3.connect(f"{f.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as c:
                for k, table in (("T", "tasks"), ("R", "requests")):
                    n = c.execute(f"select max(cast(substr(id, 3) as integer)) from {table} where id like '{k}-%' and id not like '{k}-9_______%'").fetchone()[0]
                    top[k] = max(top[k], n or 0)
        except sqlite3.Error:
            continue
    return top


def restore(root: Path, which: str = "latest", source: Path | None = None) -> dict:
    """Put a copy back. The database that is there now, if any, is moved aside, never overwritten."""
    if which != "latest" and not re.fullmatch(r"\d{4}-\d\d-\d\d", which):
        raise ValueError("--from is `latest` or a day like 2027-01-31")
    src = (source or folder(root)) / f"{which}.sqlite"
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
