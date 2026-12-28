"""python tests/run.py [JOBS] [PART/PARTS] [module[.Class[.test]] ...]: every test in a process of its own, several at once. Without names: all of them."""
import os
import signal
import subprocess
import sys
import tempfile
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


LONGEST = 480  # on Windows the two that kill a move at 24 and at 12 moments take about three minutes on a good day
ONE = ("import faulthandler, sys, unittest; faulthandler.dump_traceback_later(float(sys.argv[2]) - 10); "  # where it stands, just before it is stopped
       "unittest.main(module=None, argv=['test', sys.argv[1]])")


def run(name: str):
    start = time.monotonic()
    # Into a file and not a pipe: a program that a test left behind keeps a pipe open, and on Windows the wait for its end has no end.
    with tempfile.TemporaryFile() as f:
        p = subprocess.Popen([sys.executable, "-c", ONE, name, str(LONGEST)], cwd=HERE, stdin=subprocess.DEVNULL, stdout=f, stderr=f, start_new_session=True,
                             env={**os.environ, "PYTHONUTF8": "1"})  # for the test itself; the programs it starts get the computer's own setting (test_plan.Case)
        late = ""
        try:
            code = p.wait(LONGEST)
        except subprocess.TimeoutExpired:
            code, late = 9, f"\nstopped after {LONGEST} seconds"
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                os.killpg(p.pid, signal.SIGKILL)
            p.wait()
        f.seek(0)
        return name, code, f.read().decode("utf-8", "replace") + late, time.monotonic() - start


def main(argv: list) -> int:
    # Each test runs its own task server and many short programs against waits of a few seconds (8 for a hook); one test per core
    # on a computer that is busy with other work too makes those waits run out, and the tests see the copy kept for when the server
    # does not answer. Four at a time, like tests.yml.
    jobs = int(argv.pop(0)) if argv and argv[0].isdigit() else min(4, os.cpu_count() or 2)
    part, parts = map(int, argv.pop(0).split("/")) if argv and argv[0].replace("/", "").isdigit() and "/" in argv[0] else (1, 1)
    names = sorted({i for m in argv or [f.stem for f in sorted(HERE.glob("test_*.py"))] for i in ids(unittest.defaultTestLoader.loadTestsFromName(m))})
    names = names[part - 1::parts]
    bad = skipped = n = 0
    sys.stdout.reconfigure(errors="backslashreplace")  # what a test says may be Hebrew, and a Windows console cannot show it
    with ThreadPoolExecutor(jobs) as pool:
        for name, code, out, took in pool.map(run, names):
            skipped += "skipped=" in out
            n += 1
            if n % 25 == 0:
                print(f"{n} of {len(names)}, {bad} failed", flush=True)
            if took > LONGEST / 4:
                print(f"slow: {name} took {took:.0f} of {LONGEST} s", flush=True)
            if code:
                bad += 1
                print(f"FAILED {name} ({took:.0f}s)\n{out[-3000:]}\n", flush=True)
    print(f"{len(names)} tests, {bad} failed, {skipped} with a part skipped")
    return 1 if bad or not names else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
