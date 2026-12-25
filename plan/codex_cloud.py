"""Codex in the cloud runs no hooks, so nothing there can catch a message by itself. It does read AGENTS.md and does what it says. So the
project carries a small script and an instruction to run it with the owner's words before the work. The words go straight to the task
server when the cloud environment has its address and key, and otherwise into a file in the branch, which `compare` reads from git.
An agent can still skip it: a branch of Codex that says nothing about who asked for what is listed by `compare` and shown in every conversation."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

PLACE = ".master-plan/asked"
START, END = "<!-- master-plan: codex cloud, start -->", "<!-- master-plan: codex cloud, end -->"
TEXT = """## Codex cloud tasks: first write down what was asked

Only in a Codex cloud task (not on a person's own computer, where this happens by itself). Before any other step, and again for every
later message of the person, run this with their words copied exactly, not shortened, translated or corrected:

    python3 .master-plan/say.py <<'ASKED'
    the person's message
    ASKED

If it says NOT RECORDED, begin your final answer with that line. If it wrote a file, commit the file with your work, also when there is
nothing else to commit.
"""
SCRIPT = '''#!/usr/bin/env python3
"""Records what the owner asked in a Codex cloud task. Written by master-plan; see AGENTS.md."""
import datetime, json, os, pathlib, sys, urllib.request, uuid
FILES = %s  # False: this repository may be public, so the owner's words are never written into it
sys.stdin.reconfigure(encoding="utf-8")
text = sys.stdin.read().strip()
if not text:
    sys.exit("NOT RECORDED: no words were given")
mid = "codex-" + uuid.uuid4().hex
url, key, why = os.environ.get("MASTER_PLAN_URL", "").rstrip("/"), os.environ.get("MASTER_PLAN_KEY", ""), "this environment has no address of a task server"
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None
if url:
    try:
        body = json.dumps({"argv": ["report", "--text=" + text, "--message", mid], "session": "codex:" + mid[6:18]}).encode()
        req = urllib.request.Request(url + "/run", body, {"Content-Type": "application/json", "User-Agent": "master-plan", **({"Authorization": "Bearer " + key} if key else {})})
        with urllib.request.build_opener(NoRedirect).open(req, timeout=20) as r:
            back = json.loads(r.read())
        if back.get("code") == 0:
            sys.exit(print("recorded in the task list"))
        why = str(back.get("err") or "the task server refused it").strip()
    except Exception as e:
        why = "the task server did not answer (" + type(e).__name__ + ")"
if not FILES:
    sys.exit("NOT RECORDED: " + why)
f = pathlib.Path(__file__).resolve().parent / "asked" / (mid + ".json")
f.parent.mkdir(exist_ok=True)
f.write_text(json.dumps({"id": mid, "at": datetime.datetime.now(datetime.timezone.utc).strftime("%%Y-%%m-%%dT%%H:%%M:%%SZ"), "text": text}, ensure_ascii=False, indent=1), encoding="utf-8")
print("written to " + str(f) + "; commit this file with your work")
'''


def run(root: Path, *cmd: str, timeout: int = 40) -> str:
    try:
        r = subprocess.run([shutil.which(cmd[0]) or cmd[0], *cmd[1:]], cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


def write(root: Path) -> dict:
    """Put the instruction and the script in the project. Words are kept in files only where GitHub says the repository is private."""
    private = run(root, "gh", "repo", "view", "--json", "visibility", "-q", ".visibility").strip().upper() in ("PRIVATE", "INTERNAL")
    f = root / "AGENTS.md"
    old = f.read_text(encoding="utf-8") if f.exists() else ""
    if START in old and END in old:
        old = old[:old.index(START)].rstrip() + "\n" + old[old.index(END) + len(END):].lstrip("\n")
    f.write_text(f"{old.rstrip()}\n\n{START}\n{TEXT}{END}\n".lstrip("\n"), encoding="utf-8")
    s = root / ".master-plan" / "say.py"
    s.parent.mkdir(exist_ok=True)
    s.write_text(SCRIPT % private, encoding="utf-8")
    return {"ok": True, "wrote": ["AGENTS.md", ".master-plan/say.py"], "words_in_files": private,
            "next": "commit both; to record at once instead of at the next `compare`, give the Codex environment MASTER_PLAN_URL, the key as MASTER_PLAN_KEY and network access to that address"
                    + ("" if private else ". Without them nothing is recorded, because this repository is not known to be private")}


def recorded(root: Path) -> list:
    """Every record that was ever committed on any branch, as [id, when, words]; one that was deleted since still counts."""
    out, seen = [], set()
    for line in run(root, "git", "log", "--all", "--diff-filter=A", "--name-only", "--format=@%H", "--", PLACE).splitlines():
        if line.startswith("@"):
            commit = line[1:]
        elif line.endswith(".json") and line not in seen:
            seen.add(line)
            try:
                x = json.loads(run(root, "git", "show", f"{commit}:{line}"))
                if str(x["id"]).startswith("codex-") and str(x["text"]).strip():
                    out.append([str(x["id"]), str(x.get("at") or ""), str(x["text"])])
            except (ValueError, KeyError, TypeError):
                continue
    return out


def silent(root: Path) -> list:
    """Branches Codex pushed in the last two weeks that say nothing about what was asked."""
    main = run(root, "git", "rev-parse", "--abbrev-ref", "origin/HEAD").strip() or next(
        (b for b in ("origin/main", "origin/master") if run(root, "git", "rev-parse", "-q", "--verify", b)), "")
    recent = run(root, "git", "for-each-ref", "--sort=-committerdate", "--format=%(refname:short)%09%(contents:subject)", "refs/remotes/origin/codex")
    out = []
    for name, _, subject in (x.partition("\t") for x in recent.splitlines()[:40]):
        own = [name, *([f"^{main}"] if main else [])]
        if run(root, "git", "log", "-1", "--since=14 days ago", "--format=%H", *own) and not run(root, "git", "log", "-1", "--format=%H", *own, "--", PLACE):
            out.append(f"{name.partition('/')[2]}: {subject[:100]}")
    return out


def look(root: Path) -> tuple:
    """What Codex left in git, or nothing for a project that never turned this on."""
    if not run(root, "git", "rev-parse", "--git-dir"):
        return [], None
    run(root, "git", "fetch", "--quiet", "origin")
    on = START in (run(root, "git", "show", "HEAD:AGENTS.md") or "")
    return recorded(root), silent(root) if on else None
