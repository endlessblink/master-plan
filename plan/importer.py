"""Read a hand-kept MASTER_PLAN.md without losing anything.

Understands task headings (`### ~~TASK-12~~: Title (DONE)`), tables with a header row, and checkbox lists, including
parts inside a task. Ids, parts, notes and priorities are kept. Everything it does not recognise is returned as a
leftover line, so the caller can show it instead of dropping it. When the same id has two different statuses, the one
that is still open wins and the conflict is reported: an open task must never arrive closed.
"""
from __future__ import annotations

import re
from typing import Any

ID = r"[A-Z][A-Z0-9]{0,15}(?:-[A-Z][A-Z0-9]{0,15})*[-.]\d+(?:\.\d+)*[a-z]?"
LEAD_ID = re.compile(rf"^\W*(?:\[)?({ID})(?:\](?:\([^)]*\))?)?(?![\w-])")
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
CHECK = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+\[([ xX~-])\]\s+(.*)$")
BULLET = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+(.*)$")
SEP_ROW = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
FIELD = re.compile(r"^\s*(?:[-*]\s+)?\**(priority|status|depends on|dependencies|done when|acceptance|עדיפות|סטטוס)\**\s*:\s*\**\s*(.+?)\s*$", re.I)
ORDER = {"in_progress": 0, "open": 1, "blocked": 2, "done": 3, "dropped": 4}
STATUS_WORD = re.compile(
    r"done|complete|fixed|shipped|live|closed|released|dropped|supersed|cancel|won.?t|in[ _-]?progress|working|active|wip|"
    r"block|paus|wait|review|verif|hold|planned|todo|to do|open|backlog|new|not started|ready|partial|"
    r"need|pending|implement|deploy|decision|disabled|✅|🔄|👀|⏸|בוצע|הושלם|בעבודה|ממתין|חסום|פתוח", re.I)


def plain(s: str, title: bool = False) -> str:
    """Without the marks of markdown. In a title the names in it stay whole: `code`, __init__."""
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"\*\*|~~", "", s)
    s = re.sub(r"(?<!\w)__(?=\S)([^_]*\s[^_]*?)__(?!\w)", r"\1", s)
    s = s if title and s.count("`") % 2 == 0 else s.replace("`", "")
    return re.sub(r"\s+", " ", s).strip(" \t|")


FINISHED = (r"done|completed?|fixed|shipped|live|closed|released|finished|dropped|superseded|cancell?ed|won.?t(?: do| fix)?|בוצע|הושלם")


def finished(s: str) -> bool:
    """The text says that something is finished, and does not only hold such a word: `Live`, `Done (2026)`, `Closed items`, not `Live chat` or `Closed captions`."""
    return bool(re.search(rf"(?<![\w-])(?:{FINISHED})(?=\s*(?:$|[^\w\s]|\d|(?:in|on|since|by|at|for|to|and|with|from|via|as|but|tasks?|items?|work|features?|bugs?|issues?|list|log|archive|this|last|today|yesterday|recently|v\d)\b))", s, re.I))


def status_of(raw: str) -> str | None:
    s = raw.casefold()
    if not STATUS_WORD.search(raw):
        return None
    if re.search(r"\bnot\b|\bneeds?\b|pending|לא (בוצע|הושלם)", s):
        return "open"
    if re.search(r"partial|partly|half|\b[1-9]?\d ?%|חלקי", s):
        return "in_progress"
    if re.search(r"dropped|supersed|cancel|won.?t", s):
        return "dropped"
    if re.search(r"in[ _-]?progress|working|\bactive\b|\bwip\b|🔄|בעבודה", s):
        return "in_progress"
    if re.search(r"block|paus|wait|\breview|verif|on hold|👀|⏸|ממתין|חסום", s):
        return "blocked"
    if re.search(r"\bdone\b|complete|fixed|shipped|\blive\b|closed|released|✅|בוצע|הושלם", s):
        return "done"
    return "open"


def priority_of(raw: str) -> str | None:
    m = re.search(r"\bP([0-4])\b", raw or "", re.I)
    if m:
        return f"P{m.group(1)}"
    m = re.search(r"critical|urgent|high|medium|normal|low|דחוף|גבוה|נמוך", raw or "", re.I)
    return {"critical": "P0", "urgent": "P0", "דחוף": "P0", "high": "P1", "גבוה": "P1", "medium": "P2", "normal": "P2",
            "low": "P3", "נמוך": "P3"}[m.group(0).lower()] if m else None


def cells(line: str) -> list[str]:
    body = line.strip()
    body = body[1:] if body.startswith("|") else body
    body = body[:-1] if body.endswith("|") and not body.endswith("\\|") else body
    return [c.replace("\\|", "|").strip() for c in re.split(r"(?<!\\)\|", body)]


def split_heading(text: str) -> tuple[str | None, str, str | None, bool]:
    """id, title, raw status, struck. The status is the last parenthesis when it holds a status word."""
    struck = text.lstrip().startswith("~~")
    m = LEAD_ID.match(text)
    tid = m.group(1) if m else None
    rest = plain(text[m.end():] if m else text, title=True).lstrip(":-–—. ")
    raw = None
    p = re.search(r"\s*\(([^()]*(?:\([^()]*\)[^()]*)*)\)\s*$", rest)
    if p and status_of(p.group(1)) and (status_of(p.group(1)) not in ("done", "dropped") or finished(p.group(1))):
        raw, rest = p.group(1), rest[:p.start()]
    elif re.search(r"✅\s*$|^✅", rest):
        raw = "✅"
    return tid, rest.replace("✅", "").strip(" :-–—"), raw, struck


class Plan:
    def __init__(self) -> None:
        self.tasks: list[dict[str, Any]] = []
        self.by_id: dict[str, dict[str, Any]] = {}
        self.leftovers: list[tuple[int, str]] = []
        self.conflicts: list[str] = []

    def put(self, tid: str | None, title: str, status: str | None, line: int, *, raw: str | None = None, lane: str = "",
            parent: dict[str, Any] | None = None, priority: str | None = None, default: str = "open", deps: list[str] | None = None) -> dict[str, Any]:
        old = self.by_id.get(tid) if tid else None
        if old:
            if status and old["said"] and status != old["status"]:
                keep = min(status, old["status"], key=ORDER.__getitem__)
                self.conflicts.append(f"{tid}: {old['status']} on line {old['line']}, {status} on line {line}; kept {keep}")
                old["status"] = keep
            elif status and not old["said"]:
                old["status"], old["said"] = status, True
            if title and len(title) > len(old["title"]) and not old["heading"]:
                old["details"] += ([old["title"]] if old["title"] and old["title"] not in title else [])
                old["title"] = title
            elif title and title != old["title"]:
                old["details"].append(title)
            old["priority"] = old["priority"] or priority
            old["deps"] = sorted(set(old["deps"]) | set(deps or []))
            return old
        t: dict[str, Any] = {"id": tid, "title": title, "status": status or default, "said": bool(status), "line": line, "lane": lane,
                             "parent": parent, "priority": priority, "details": [], "done_when": "", "deps": deps or [], "heading": False}
        if raw and (status == "blocked" or len(plain(raw)) > 14):
            t["details"].append(f"Status in the old plan: {plain(raw)}")
        self.tasks.append(t)
        if tid:
            self.by_id[tid] = t
        return t


def section_status(title: str) -> str:
    s = title.casefold()
    if re.search(r"in progress|active work|working|now\b", s):
        return "in_progress" if "progress" in s else "open"
    if finished(title) and not re.search(r"\bnot\b", s):
        return "dropped" if re.search(r"dropped|cancel|supersed|won.?t", s) else "done"
    if re.search(r"blocked|waiting|paused|on hold", s):
        return "blocked"
    return "open"


def table_columns(header: list[str]) -> dict[str, int]:
    names = [plain(h).casefold() for h in header]
    out: dict[str, int] = {}
    for key, rx in (("id", r"^(id|#|task id|מזהה)$"), ("status", r"status|state|סטטוס|מצב"), ("priority", r"priority|^p$|עדיפות"),
                    ("deps", r"depend|blocked by|תלוי"), ("title", r"title|task|what|item|description|feature|bug|name|משימה|כותרת")):
        for i, n in enumerate(names):
            if i not in out.values() and re.search(rx, n):
                out[key] = i
                break
    return out


def parse(text: str) -> Plan:
    plan = Plan()
    lines = text.splitlines()
    lane, default = "general", "open"
    current: dict[str, Any] | None = None   # the task whose heading we are under
    level = 0
    stack: list[tuple[int, dict[str, Any]]] = []  # checkboxes by indent
    cols: dict[str, int] | None = None
    fence = False
    i = 0
    while i < len(lines):
        line, no = lines[i], i + 1
        i += 1
        if re.match(r"^\s*(```|~~~)", line):
            fence = not fence
            if current:
                current["details"].append(line)
            else:
                plan.leftovers.append((no, line))
            continue
        if fence:
            (current["details"].append(line) if current else plan.leftovers.append((no, line)))
            continue
        if not line.strip():
            cols, stack = None, stack
            continue
        if re.match(r"^\s*(-{3,}|\*{3,}|_{3,})\s*$", line) or re.match(r"^\s*<!--.*-->\s*$", line):
            continue
        h = HEADING.match(line)
        if h:
            cols, stack = None, []
            depth, body = len(h.group(1)), h.group(2)
            tid, title, raw, struck = split_heading(body)
            if tid and title:
                status = status_of(raw) if raw else ("done" if struck else None)
                parent = current if current and depth > level else None
                t = plan.put(tid, title, status, no, raw=raw, lane=lane, parent=parent, default=default)
                if parent and not t["parent"] and t is not parent:
                    t["parent"] = parent
                if not t["heading"] and t["title"] != title:
                    t["details"].append(t["title"])
                    t["title"] = title
                t["heading"] = True
                if not parent:
                    current, level = t, depth
                continue
            if current and depth > level:
                current["details"].append(line.strip())
                continue
            current, level = None, 0
            if depth > 1:
                lane, default = plain(body)[:60] or "general", section_status(plain(body))
            continue
        if line.lstrip().startswith("|"):
            row = cells(line)
            if cols is None:
                if i < len(lines) and SEP_ROW.match(lines[i]):
                    cols = table_columns(row)
                    i += 1
                    continue
                cols = {}
            if SEP_ROW.match(line):
                continue
            add_row(plan, row, cols, no, lane, default, current, line)
            continue
        c = CHECK.match(line)
        if c:
            indent, mark, body = len(c.group(1).expandtabs(4)), c.group(2), c.group(3)
            tid, title, raw, struck = split_heading(body)
            while stack and stack[-1][0] >= indent:
                stack.pop()
            parent = stack[-1][1] if stack else current
            status = "done" if mark in "xX" else ("in_progress" if mark in "~-" else (status_of(raw) if raw else None))
            if struck and not status:
                status = "done"
            if mark == " " and raw and status in ("done", "dropped"):
                plan.conflicts.append(f"{tid or title}: an empty box, and \"{plain(raw)}\" on line {no}; kept open")
                status = "open"
            # An empty box is open whatever section it stands in.
            t = plan.put(tid, title or plain(body), status or "open", no, raw=raw, lane=lane, parent=parent, priority=priority_of(body))
            if t is not parent:
                stack.append((indent, t))
            continue
        f = FIELD.match(line)
        if f and current:
            name, value = f.group(1).casefold(), plain(f.group(2))
            if name in ("priority", "עדיפות"):
                current["priority"] = priority_of(value) or current["priority"]
                if priority_of(value) != value:
                    current["details"].append(line.strip())
                continue
            if name in ("status", "סטטוס"):
                s = status_of(value)
                if s and not current["said"]:
                    current["status"], current["said"] = s, True
                elif s and s != current["status"]:
                    keep = min(s, current["status"], key=ORDER.__getitem__)
                    plan.conflicts.append(f"{current['id']}: {current['status']} in its title, {s} on line {no}; kept {keep}")
                    current["status"] = keep
                current["details"].append(line.strip())
                continue
            if name in ("done when", "acceptance"):
                current["done_when"] = " ".join(x for x in (current["done_when"], value) if x)
                continue
            current["deps"] = sorted(set(current["deps"]) | set(re.findall(ID, value)) - {current["id"]})
            current["details"].append(line.strip())
            continue
        b = BULLET.match(line)
        if b and not current:
            tid, title, raw, struck = split_heading(b.group(2))
            if tid and title:
                plan.put(tid, title, status_of(raw) if raw else ("done" if struck else None), no, raw=raw, lane=lane, default=default,
                         priority=priority_of(b.group(2)))
                continue
        if stack and line.startswith((" ", "\t")):
            stack[-1][1]["details"].append(line.strip())
        elif current:
            current["details"].append(line.rstrip())
        else:
            plan.leftovers.append((no, line))
    return plan


def add_row(plan: Plan, row: list[str], cols: dict[str, int], no: int, lane: str, default: str, current: dict[str, Any] | None, line: str) -> None:
    def cell(name: str) -> str:
        k = cols.get(name)
        return row[k] if k is not None and k < len(row) else ""

    tid, id_at, struck = None, None, False
    for k in range(min(2, len(row))):
        m = LEAD_ID.match(row[k])
        if m and (k == cols.get("id") or k == 0 or "id" not in cols):
            tid, id_at, struck = m.group(1), k, "~~" in row[k]
            break
    if not tid and ("status" not in cols or not plain(cell("title"))):
        if current:
            current["details"].append(line.strip())
        elif any(plain(c) for c in row) and plain(row[0]) != "_None_":
            plan.leftovers.append((no, line))
        return
    title_at = cols.get("title")
    if title_at is None or title_at == id_at:
        rest = plain(LEAD_ID.sub("", row[id_at], count=1)).lstrip(":-–— ") if id_at is not None else ""
        if rest:
            title_at, title = id_at, rest
        else:
            taken = {id_at, cols.get("status"), cols.get("priority"), cols.get("deps")}
            title_at = next((k for k in range(len(row)) if k not in taken and plain(row[k])), None)
            title = plain(row[title_at], title=True) if title_at is not None else ""
    else:
        title = plain(row[title_at], title=True)
    raw = cell("status")
    if not cols:  # a table without a header row: find what is recognisable
        raw = next((c for k, c in enumerate(row) if k not in (id_at, title_at) and len(plain(c)) < 40 and status_of(c)), "")
    status = status_of(raw) or ("done" if struck or title.startswith("✅") else None)
    if not status and plain(raw) not in ("", "-", "—"):
        status = "open"  # a status in words we do not know is never taken as done
    prio = priority_of(cell("priority")) or next((priority_of(c) for c in row if re.fullmatch(r"P[0-4]", plain(c))), None)
    deps = [d for d in re.findall(ID, cell("deps")) if d != tid]
    parent = current if current and current["id"] != tid else None
    t = plan.put(tid, title.replace("✅", "").strip() or (tid or ""), status, no, raw=raw, lane=lane, parent=parent if not tid else None,
                 priority=prio, default=default, deps=deps)
    used = {id_at, title_at, cols.get("status"), cols.get("priority"), cols.get("deps")}
    extra = [plain(c) for k, c in enumerate(row) if k not in used and plain(c) and plain(c) not in ("-", "—") and not re.fullmatch(r"P[0-4]", plain(c))]
    if extra:
        t["details"].append(" | ".join(extra))


def ids_in(text: str) -> set[str]:
    """Every id that stands where a task is defined: the check that nothing was missed."""
    out: set[str] = set()
    fence = False
    for line in text.splitlines():
        if re.match(r"^\s*(```|~~~)", line):
            fence = not fence
        if fence:
            continue
        h, c = HEADING.match(line), CHECK.match(line)
        if h:
            body = h.group(2)
        elif c:
            body = c.group(3)
        elif line.lstrip().startswith("|"):
            body = cells(line)[0]
        else:
            continue
        m = LEAD_ID.match(body)
        if m:
            out.add(m.group(1))
    return out
