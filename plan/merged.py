"""Tells the list which tasks had their change merged. No agent and no model: it reads the merged pull requests of the project's own repository
and the task each one names on a line of its own ("Watchpost: shop#T-12 gen 1", or "Task: T-12").

  merged.py [--project <folder>] [--limit 40] [--named SHOP]      for a timer; the same pull request twice changes nothing
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

import quiet

LINE = re.compile(r"(?m)^\W*(?:Watchpost: *(\S+?)#|Task: *)([A-Z][A-Z0-9]*-\d+)\b")
BY = "master-plan:merged"


def found(pulls: list, *names: str) -> list:
    out = []
    for p in pulls:
        tasks = sorted({tid for name, tid in LINE.findall(p.get("body") or "") if name in ("", *names)})
        if tasks and p.get("mergedAt"):
            out.append({"url": p["url"], "title": p.get("title") or "", "sha": (p.get("mergeCommit") or {}).get("oid") or "", "at": p["mergedAt"], "tasks": tasks})
    return out


def main() -> int:
    quiet.streams()
    a = argparse.ArgumentParser()
    a.add_argument("--project", default=".")
    a.add_argument("--limit", type=int, default=40)
    a.add_argument("--named", action="append", default=[], help="another name of this project in such a line")
    a.add_argument("--marks-only", action="store_true", help="for the first run: old ones are shown, and no agent is told")
    args = a.parse_args()
    root = Path(args.project).resolve()
    r = subprocess.run(["gh", "pr", "list", "--state", "merged", "--limit", str(args.limit), "--json", "url,title,body,mergedAt,mergeCommit"],
                       cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=60)
    if r.returncode:
        print(f"master-plan: the merged pull requests could not be read ({r.stderr.strip()[:200]})", file=sys.stderr)
        return 1
    names = found(json.loads(r.stdout), root.name, *args.named)
    return subprocess.run([sys.executable, str(Path(__file__).with_name("mp.py")), "--cwd", str(root), "merged", json.dumps(names, ensure_ascii=False), "--by", BY,
                           *(["--marks-only"] if args.marks_only else [])]).returncode


if __name__ == "__main__":
    sys.exit(main())
