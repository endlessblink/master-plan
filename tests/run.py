"""python tests/run.py [JOBS] [PART/PARTS] [module[.Class[.test]] ...]: every test in a process of its own, several at once. Without names: all of them."""
import os
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def ids(suite):
    for t in suite:
        if isinstance(t, unittest.TestSuite):
            yield from ids(t)
        else:
            yield t.id()


def run(name: str):
    start = time.monotonic()
    try:
        r = subprocess.run([sys.executable, "-m", "unittest", name], cwd=HERE, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=240,
                           env={**os.environ, "PYTHONUTF8": "1"})  # for the test itself; the programs it starts get the computer's own setting (test_plan.Case)
        return name, r.returncode, r.stdout + r.stderr, time.monotonic() - start
    except subprocess.TimeoutExpired as e:
        return name, 9, f"stopped after {e.timeout} seconds", time.monotonic() - start


def main(argv: list) -> int:
    # Each test runs its own task server and many short programs against waits of a few seconds (8 for a hook); one test per core
    # on a computer that is busy with other work too makes those waits run out, and the tests see the copy kept for when the server
    # does not answer. Four at a time, like tests.yml.
    jobs = int(argv.pop(0)) if argv and argv[0].isdigit() else min(4, os.cpu_count() or 2)
    part, parts = map(int, argv.pop(0).split("/")) if argv and argv[0].replace("/", "").isdigit() and "/" in argv[0] else (1, 1)
    names = sorted({i for m in argv or [f.stem for f in sorted(HERE.glob("test_*.py"))] for i in ids(unittest.defaultTestLoader.loadTestsFromName(m))})
    names = names[part - 1::parts]
    bad = skipped = n = 0
    with ThreadPoolExecutor(jobs) as pool:
        for name, code, out, took in pool.map(run, names):
            skipped += "skipped=" in out
            n += 1
            if n % 25 == 0:
                print(f"{n} of {len(names)}, {bad} failed", flush=True)
            if code:
                bad += 1
                print(f"FAILED {name} ({took:.0f}s)\n{out[-3000:]}\n", flush=True)
    print(f"{len(names)} tests, {bad} failed, {skipped} with a part skipped")
    return 1 if bad or not names else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
