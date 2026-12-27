"""The same test many times, several at once: how often a message comes late, and whether one is ever lost."""
import re, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
def one(n):
    r = subprocess.run([sys.executable, "-m", "unittest", "-q", "tests.test_found.Cloud2.test_e08_two_conversations_same_second"], capture_output=True, text=True)
    late = re.search(r"LATE (\d+) (.*)", r.stderr)
    return n, r.returncode, int(late[1]) if late else -1, late[2] if late else "", r.stderr
bad = 0; counts = {}
for jobs, times in ((1, 10), (4, 40), (10, 40)):
    with ThreadPoolExecutor(jobs) as ex:
        for n, code, late, what, err in ex.map(one, range(times)):
            counts[jobs, late] = counts.get((jobs, late), 0) + 1
            if late: print(f"jobs {jobs} run {n}: late {late} {what[:600]}", flush=True)
            if code: bad += 1; print(f"jobs {jobs} run {n} FAILED\n{err[-2500:]}", flush=True)
print("runs by (at once, late):", counts); print("failed runs:", bad)
sys.exit(1 if bad else 0)
