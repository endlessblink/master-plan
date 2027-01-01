"""Two computers and one server, each with a home of its own, and a line between them that really breaks."""
import contextlib
import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent / "plan")]
import door  # noqa: E402
from test_plan import A, B, CHAN, PLAN, Case, wake  # noqa: E402

C = "claude:session-cccc"


class Line(threading.Thread):
    """The connection. `state`: up; cut (refused at once); silent (accepted, never answered); lost (the server gets it, the answer is lost)."""

    def __init__(self, port):
        super().__init__(daemon=True)
        self.to, self.state, self.s = port, "up", socket.create_server(("127.0.0.1", 0))
        self.asked = 0  # how often somebody called
        self.port = self.s.getsockname()[1]
        self.start()

    def run(self):
        while True:
            try:
                c, _ = self.s.accept()
            except OSError:
                return
            self.asked += 1
            threading.Thread(target=self.carry, args=(c, self.state), daemon=True).start()

    def carry(self, c, state):
        with c:
            if state == "cut":
                return
            if state == "silent":
                time.sleep(12)
                return
            data = b""
            while b"\r\n\r\n" not in data:
                more = c.recv(65536)
                if not more:
                    return
                data += more
            size = int(re.search(rb"content-length: (\d+)", data, re.I).group(1))
            while len(data) - data.index(b"\r\n\r\n") - 4 < size:
                data += c.recv(65536)
            try:
                with socket.create_connection(("127.0.0.1", self.to)) as s:
                    s.sendall(data)
                    got = b""
                    while more := s.recv(65536):
                        got += more
            except OSError:
                return
            if state != "lost":
                c.sendall(got)


class Shared(Case):
    def setUp(self):
        super().setUp()
        self.server = {"MASTER_PLAN_HOME": str(self.tmp / "server")}
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.open_door()
        self.addCleanup(self.shut)
        self.line = Line(self.port)
        self.addCleanup(self.line.s.close)
        script = self.tmp / "admin.py"  # in Python, so that it runs on Windows too
        script.write_text(f'import os, subprocess, sys\nos.environ["MASTER_PLAN_HOME"] = {str(self.tmp / "server")!r}\nsys.exit(subprocess.run([sys.executable, {str(PLAN / "mp.py")!r}, *sys.argv[1:]]).returncode)\n', encoding="utf-8")
        self.admin = f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"'
        self.mp("start")
        self.first = self.mp("task", "Export button", "--done-when", "the file downloads in Safari", "--by", A)["id"]
        self.share(self.root, "shop")

    def share(self, root, name, *more, env=None):
        return self.mp("share", "--name", name, "--url", f"http://127.0.0.1:{self.line.port}", "--admin", str(self.admin), *more, cwd=root, env=env)

    def open_door(self):
        self.door = subprocess.Popen([sys.executable, str(PLAN / "mp.py"), "door", "--port", str(self.port)], cwd=self.tmp, env={**self.env, **self.server},
                                     stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", start_new_session=True)
        self.listen()

    heard: list = []  # what the server said about its own troubles

    def listen(self):
        """Read on: a pipe nobody reads is full after 4 KB on Windows, and then the server stands still."""
        self.assertIn("door open", self.door.stderr.readline())
        self.heard = heard = []

        def read(pipe):
            with contextlib.suppress(ValueError, OSError), pipe:
                for line in pipe:
                    heard.append(line.strip())
        self.reader = threading.Thread(target=read, args=(self.door.stderr,), daemon=True)
        self.reader.start()

    def shut(self):
        if self.door.poll() is None:
            os.killpg(self.door.pid, signal.SIGKILL) if os.name != "nt" else self.door.kill()
        self.door.wait()
        self.reader.join(5)

    def there(self, q, *a):
        """Straight from the server's database."""
        c = sqlite3.connect(self.tmp / "server" / "projects" / "shop" / ".watchpost" / "db.sqlite")
        try:
            return c.execute(q, a).fetchall()
        finally:
            c.close()

    def on_server(self, *a):
        """Someone else, working directly on the server (a cloud conversation)."""
        root = self.tmp / "server" / "projects" / "shop"
        return self.mp("--cwd", str(root), *a, env={**self.server, "MASTER_PLAN_ROOT": str(root)}, cwd=self.tmp)

    def cut(self, how="cut"):
        self.line.state = how

    def back(self):
        self.line.state = "up"
        return self.mp("sync")

    def test_a_task_in_work_stays_with_its_agent_when_the_list_changes_sides(self):
        root = self.tmp / "second"
        root.mkdir()
        subprocess.run(["git", "init", "-q", str(root)], check=True, env=self.env)
        self.mp("start", cwd=root)
        t = self.mp("task", "In work while the list moves", "--done-when", "it is seen", "--by", A, cwd=root)["id"]
        n = self.mp("task", "Taken on the server", "--done-when", "it is seen", "--by", A, cwd=root)["id"]
        self.mp("claim", t, "--by", A, cwd=root)
        self.share(root, "second")
        self.mp("touch", t, "--note", "after the move", "--by", A, cwd=root)
        self.no("touch", t, "--by", B, cwd=root)
        self.mp("claim", n, "--by", A, cwd=root)
        self.cut()
        self.assertIn("Done on the copy here", self.run_mp("touch", n, "--note", "without connection", "--by", A, cwd=root).stderr)
        self.line.state = "up"
        self.assertEqual(self.mp("sync", cwd=root)[root.name], {"waiting": 0, "conflicts": []})
        last = self.mp("task", "Taken just before the way back", "--done-when", "it is seen", "--by", A, cwd=root)["id"]
        self.mp("claim", last, "--by", A, cwd=root)
        self.mp("unshare", cwd=root)
        self.mp("touch", last, "--note", "back on this computer", "--by", A, cwd=root)
        self.mp("release", t, "--note", "half done", "--by", A, cwd=root)

    def test_the_timers_of_the_computer_work_with_a_shared_list(self):
        """They start in any folder, and what they write carries their name to the server."""
        self.on_server("task", "Opened by someone else", "--done-when", "it is seen here", "--by", B)
        r = self.run_mp("sync", "--all", cwd=self.tmp)
        self.assertEqual(r.returncode, 0, r.stderr[-300:])
        self.assertEqual(json.loads(r.stdout)["shop" if "shop" in r.stdout else self.root.name], {"waiting": 0, "conflicts": []})
        self.assertEqual(self.db("select count(*) from tasks where title = 'Opened by someone else'"), [(1,)])
        found = json.dumps([{"tasks": [self.first], "url": "https://example.com/pull/1", "title": "The export", "sha": "a" * 40, "at": "2099-01-01T00:00:00Z"}])
        self.assertEqual(self.mp("merged", found, "--by", "master-plan:merged")["new"], [self.first])
        self.assertEqual(self.there("select agent from plan_events where action = 'merged'"), [("master-plan:merged",)])
        self.same()

    def same(self):
        tables = ("select id, title, status, priority from tasks order by id", "select * from task_details order by task_id", "select id, state, text, note, session from requests order by id",
                  "select * from request_tasks order by 1, 2", "select id, task_id, action, agent, reason, at from plan_events order by id", "select * from receipts")
        for q in tables:
            self.assertEqual(self.db(q), self.there(q), q)
        self.assertEqual(self.db("select count(*) from outbox"), [(0,)])

    # ---------- connected ----------

    def test_connected_everything_runs_on_the_server_and_the_copy_here_is_the_same(self):
        t = self.mp("task", "Second thing", "--done-when", "the second thing is seen", "--by", A)["id"]
        self.assertEqual(self.there("select title from tasks where id = ?", t), [("Second thing",)])
        self.assertIn("Second thing", self.plan())
        text = self.hook("UserPromptSubmit", prompt="please add a print button")["hookSpecificOutput"]["additionalContext"]
        rid = re.search(r"R-\d+", text).group()
        self.assertEqual(self.there("select text, source, session from requests"), [("please add a print button", "typed", A)])
        self.assertEqual(self.hook("Stop")["decision"], "block")
        self.mp("settle", rid, "--task", "Print button :: a page prints", "--by", A)
        self.assertEqual(self.hook("Stop"), {})
        self.on_server("task", "From the cloud", "--done-when", "it is seen here", "--by", C)
        if self.db("select 1 from outbox"):  # a very slow machine: the server took over eight seconds, and this computer went on by itself
            self.back()
        r = self.run_mp("today")
        if "From the cloud" not in r.stdout:  # the same: what it shows may be older, but never without saying so
            self.assertIn("this is the copy on this computer", r.stderr)
            self.back()
            r = self.run_mp("today")
        self.assertIn("From the cloud", r.stdout, r.stderr)
        self.same()

    def test_an_old_copy_does_not_refuse_what_the_server_takes(self):
        """The server was slow once, and for a while this computer goes on by itself. What its copy refuses is asked there before the agent hears no."""
        self.cut()
        self.hook("UserPromptSubmit", prompt="I tried it, the export works")
        self.on_server("done", self.first, *self.PROOF, "--try", "press export in Safari", "--by", C)
        rid = self.db("select id from requests")[0][0]
        say = "approve", self.first, "--request", rid, "--by", A, "--words", "I tried it, the export works"
        self.no(*say, says="the copy on this computer")  # nobody answers: it says whose word this is
        self.no(*say, "--bogus", says="--bogus")
        self.assertEqual(self.there("select status from tasks where id = ?", self.first), [("blocked",)])
        self.line.state = "up"  # it answers again, and the pause is not over
        self.mp(*say)
        self.assertEqual(self.there("select status from tasks where id = ?", self.first), [("done",)])
        self.assertEqual(self.there("select count(*) from requests"), [(1,)])
        self.same()

    def test_a_task_closes_with_a_commit_that_only_this_computer_has(self):
        sha = self.git("rev-parse", "HEAD")
        self.mp("claim", self.first, "--why", "building", "--by", A)
        self.no("done", self.first, *self.PROOF[:6], "--commit", "0" * 40, *self.HIDDEN, "--by", A, says="not in this project")
        self.mp("done", self.first, *self.PROOF[:6], "--commit", sha[:10], *self.HIDDEN, "--by", A)
        self.assertEqual(self.there("select commit_sha from receipts"), [(sha,)])
        self.same()

    def test_another_tool_cannot_write_into_the_copy(self):
        c = sqlite3.connect(self.root / ".watchpost" / "db.sqlite")
        with self.assertRaises(sqlite3.OperationalError):
            c.execute("update tasks set title = 'x'")
        with self.assertRaises(sqlite3.OperationalError):  # a claim, a note or a link would be gone with the next exchange, without a word
            c.execute("insert into leases (task_id, holder) values (?, 'x')", (self.first,))
        with self.assertRaises(sqlite3.OperationalError):
            c.execute("insert into comments (task_id, content, created_at) values (?, 'x', 'x')", (self.first,))
        self.assertEqual(c.execute("select count(*) from tasks").fetchone(), (1,))
        c.close()
        self.no("import", "--by", A, says="on the server")

    def test_a_tap_on_the_board_is_taken_back_by_the_one_who_made_it(self):
        host = {"PLAN_DB_HOST": "1", "PLAN_DB_CLOSERS": "assembly-line,dana"}
        now = lambda t: self.there("select status from tasks where id = ?", t)[0][0]
        c = sqlite3.connect(self.tmp / "server" / "projects" / "shop" / ".watchpost" / "db.sqlite")
        c.executemany("insert or replace into plan_meta values (?, ?)", [("rule.proof", "off"), ("rule.own_proof", "on")])  # as in a project where a release line closes tasks
        c.commit()
        c.close()
        for to in ("done", "dropped"):
            t = self.mp("add", f"Tapped {to}", "--by", "watchpost-api", "--why", f"key:tap-{to} x", env=host)["id"]
            self.mp("status", t, to, "--by", "dana", "--why", "a tap", env=host)
            self.no("undo", t, "--by", "assembly-line", env=host, says="was not closed by assembly-line")
            self.assertEqual((self.mp("undo", t, "--by", "dana", env=host)["status"], now(t)), ("open", "open"))
            self.no("undo", t, "--by", "dana", env=host, says="something happened to it since")
        self.mp("status", t, "in_progress", "--by", A, "--why", "started", env=host)
        self.mp("status", t, "done", "--by", "dana", "--why", "a tap", env=host)
        self.assertEqual(self.mp("undo", t, "--by", "dana", env=host)["kept_for"], A)
        self.no("claim", t, "--by", B, env=host, says="was handed to")
        self.mp("claim", t, "--by", A, env=host)
        self.same()

    def test_a_tool_opens_a_task_with_its_text_and_what_it_waits_for(self):
        host = {"PLAN_DB_HOST": "1", "PLAN_DB_CLOSERS": "assembly-line,dana"}
        t = self.mp("add", "Second step", "--by", "factory:shop-line", "--why", "planned", "--details=All of it\nin two lines", f"--depends-on={self.first}", env=host)["id"]
        self.assertEqual(self.there("select d.details, w.depends_on from task_details d join deps w on w.task_id = d.task_id where d.task_id = ?", t), [("All of it\nin two lines", self.first)])
        self.no("add", "Third", "--by", "factory:shop-line", "--depends-on=T-999", env=host, says="no such task to wait for: T-999")
        u = self.mp("add", "The idea", "--by", "factory:shop-line", env=host)["id"]
        self.mp("edit", u, f"--after={t}", "--by", "factory:shop-line", "--why", "it waits for it", env=host)
        self.assertEqual(self.there("select depends_on from deps where task_id = ?", u), [(t,)])
        self.same()

    def test_a_board_on_this_computer_writes_through_the_same_command(self):
        """Watchpost and the release line hand their writes over: one list, with the rules of the host application for closing."""
        entry = json.loads((self.tmp / "home" / "config.json").read_text(encoding="utf-8"))["shared"][str(self.root)]["command"]
        self.assertEqual(Path(entry), PLAN / "mp.py")
        host = {"PLAN_DB_HOST": "1", "PLAN_DB_CLOSERS": "assembly-line,dana"}
        t = self.mp("add", "From the board", "--by", "watchpost-api", "--why", "key:board-1 x", env=host)["id"]
        self.assertEqual(self.there("select title, status from tasks where id = ?", t), [("From the board", "open")])
        f = self.tmp / "codex" / "sessions" / "2026" / "12" / "28" / "rollout-x-run-0001.jsonl"
        f.parent.mkdir(parents=True)
        f.write_text(json.dumps({"payload": {"originator": "codex_exec"}}) + "\n", encoding="utf-8")
        run = {**host, "MASTER_PLAN_OPENER": "codex:run-0001", "MASTER_PLAN_OPENED_IN": str(self.root / "out" / "squat" / "r1"), "CODEX_HOME": str(self.tmp / "codex")}
        c = sqlite3.connect(self.tmp / "server" / "projects" / "shop" / ".watchpost" / "db.sqlite")
        c.execute("insert or replace into plan_meta values ('attempts', 'out/{what}/*')")
        c.commit()
        c.close()
        d = [self.mp("add", f"Draw {n}", "--by", "watchpost-api", "--why", f"key:draw-{n} x", env=run)["id"] for n in (1, 2)]
        self.assertEqual((d[0], self.there("select opener, subject from attempts where task_id = ?", d[0])), (d[1], [("codex:run-0001", "out/squat")] * 2), "who opened it is read here, not on the server")
        got = self.mp("status", t, "in_progress", "--by", A, "--why", "started", env=host)
        self.assertEqual((got["holder"], self.there("select holder from leases where task_id = ?", t)), (A, [(A,)]))
        self.no("status", t, "done", "--by", B, "--why", "not mine", env=host, says="held by")
        self.on_server("claim", self.first, "--by", C)  # a cloud conversation took it
        self.no("claim", self.first, "--by", A, env=host, says="held")
        self.assertEqual({x["id"]: x["holder"] for x in self.mp("holders", "--json")["holders"]}, {t: A, self.first: C})
        self.no("status", t, "done", "--by", "assembly-line", "--why", "merged and live", env=host, says="does not close without proof")
        c = sqlite3.connect(self.tmp / "server" / "projects" / "shop" / ".watchpost" / "db.sqlite")
        c.executemany("insert or replace into plan_meta values (?, ?)", [("rule.proof", "off"), ("rule.own_proof", "on")])  # as in a project where a release line closes tasks
        c.commit()
        c.close()
        self.mp("status", t, "done", "--by", "assembly-line", "--why", "merged and live", env=host)
        self.no("status", self.first, "done", "--by", "assembly-line", "--why", "without the host", says="held by")
        self.mp("status", self.first, "dropped", "--by", "dana", "--why", "cancelled with a tap", env=host)
        self.assertEqual(self.there("select status from tasks where id != ? order by id", d[0]), [("dropped",), ("done",)])
        self.same()

    def test_a_board_goes_on_without_connection_and_a_key_for_conversations_cannot_do_it(self):
        self.cut()
        t = self.mp("add", "Written offline", "--by", "watchpost-api", "--why", "key:board-2 x")["id"]
        self.mp("status", t, "blocked", "--by", "watchpost-api", "--why", "waits for a part")
        self.back()
        self.assertEqual(self.there("select title, status from tasks order by id desc limit 1"), [("Written offline", "blocked")])
        self.same()
        for name in ("add", "status", "holders", "context"):
            self.assertNotIn(name, door.COMMANDS)

    def test_the_key_stands_in_a_file_of_its_own(self):
        home = self.tmp / "home"
        conf, keys = home / "config.json", home / "keys.json"
        k = self.key()
        for f in (conf, conf.with_name("config.before.json")):
            self.assertNotIn(k, f.read_text(encoding="utf-8"))
        if os.name != "nt":
            self.assertEqual({oct(f.stat().st_mode & 0o777) for f in (conf, keys, keys.with_name("keys.before.json"))}, {"0o600"})

        def waits(text):
            """It works as without a connection, nothing is lost and the server is not asked."""
            log = self.tmp / "server" / "door.log"
            n = log.stat().st_size
            self.mp("add", text, "--by", A)
            r = self.run_mp("sync")
            self.assertEqual(log.stat().st_size, n)
            return r.stdout + r.stderr
        # settings from before this, with the key inside: they work, and the first exchange moves it out
        c = json.loads(conf.read_text(encoding="utf-8"))
        old = json.loads(json.dumps(c))
        old["server"]["key"] = old["shared"][str(self.root)]["key"] = k
        for name in ("keys.json", "keys.before.json"):
            (home / name).unlink()
        for name in ("config.json", "config.before.json"):
            (home / name).write_text(json.dumps(old), encoding="utf-8")
        self.mp("add", "From before", "--by", A)
        self.mp("sync")
        self.assertEqual((self.key(), json.loads(conf.read_text(encoding="utf-8"))), (k, c))
        self.assertNotIn(k, conf.with_name("config.before.json").read_text(encoding="utf-8"))
        # a damaged file: the copy beside it is read
        keys.write_text(keys.read_text()[:9])
        self.mp("sync")
        # only the server's own is known: one key opens every project there
        keys.write_text(json.dumps({"server": k}))
        self.mp("sync")
        # both files gone
        aside = [f.rename(f.with_suffix(".aside")) for f in (keys, keys.with_name("keys.before.json"))]
        self.assertIn("bring that file back", waits("Written without a key"))
        for f in aside:
            f.rename(f.with_suffix(".json"))
        # a program from before this reads the mark as if it were the key
        code = f"import sys; sys.path.insert(0, {str(PLAN)!r}); import apart, shared; apart.MARK = None; apart.fill = lambda c: c\ntry: shared.post({{'url': {c['server']['url']!r}, 'key': {c['server']['key']!r}}}, {{}}, 5)\nexcept shared.Unreachable as e: print('waits', e)"
        n = (self.tmp / "server" / "door.log").stat().st_size
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=self.env)
        self.assertIn("waits", r.stdout, r.stderr)
        self.assertEqual((self.tmp / "server" / "door.log").stat().st_size, n)
        self.mp("sync")
        self.assertEqual({t for (t,) in self.there("select title from tasks where title in ('From before', 'Written without a key')")}, {"From before", "Written without a key"})

    def test_a_key_never_comes_out_of_what_is_said(self):
        """A check printed the computer's own key. Here it stands wherever a text can stand, and nothing that is said or logged shows it."""
        k = self.key()
        t = self.mp("task", f"Read {k} once", "--done-when", f"the key {k} is not shown", "--details", f"first line\n{k}\nBearer {k}", "--by", A)["id"]
        self.mp("claim", t, "--by", A)
        self.mp("touch", t, "--note", f"tried {k}", "--by", A)
        self.assertFalse(self.there("select 1 from tasks join task_details on task_id = id where instr(title || coalesce(details, '') || coalesce(done_when, ''), ?)", k), "it is not stored")
        self.assertNotIn(k, (self.root / "MASTER_PLAN.md").read_text(encoding="utf-8"))
        for db in (self.tmp / "server" / "projects" / "shop" / ".watchpost" / "db.sqlite", self.root / ".watchpost" / "db.sqlite"):  # one that was written before this
            with contextlib.closing(sqlite3.connect(db)) as c, c:
                c.create_function("master_plan_here", 0, lambda: 1)
                c.execute("update tasks set title = 'Read ' || ? where id = ?", (k, t))
                c.execute("update task_details set details = 'first line' || char(10) || ? where task_id = ?", (k, t))
        said = []
        for a in (["show", t], ["context", t], ["today"], ["list"], ["holders"], ["requests"], ["doctor"], ["sync"], ["rule"], ["backup"], ["conflict"], ["parts", t], ["touch", k, "--by", A], ["show", k], [k],
                  ["status", t, k, "--by", A], ["done", t, "--by", A, "--why", k], ["next", "--by", B], ["claim", t, "--by", B, "--why", k]):
            r = self.run_mp(*a)
            said.append((a[0], r.stdout + r.stderr))
        for event in ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"):
            said.append((event, json.dumps(self.hook(event, prompt=f"here it is\n{k}\nuse it", tool_name="Bash", tool_input={"command": f"echo {k}"}), ensure_ascii=False)))
        self.cut()
        said.append(("no line", self.run_mp("add", f"Written offline {k}", "--by", A).stderr + self.run_mp("sync").stdout))
        self.back()
        for what, x in said:
            self.assertNotIn(k, x, what)
        self.assertIn("a key or token was removed here", said[0][1], "it did stand there")
        self.assertNotIn(k, (self.tmp / "server" / "door.log").read_text(encoding="utf-8") + "".join(self.heard))
        for f in PLAN.glob("*.py"):
            code = f.read_text(encoding="utf-8")
            if '__name__ == "__main__"' in code:
                self.assertIn("quiet.streams()", code, f"{f.name} says things by itself")
        self.assertRegex(self.mp("door", "--new-key", "talk", "--channel", "shop", env=self.server)["key"], r"^mp_[\w-]{43}$", "a new key is still handed over")

    def test_a_key_for_conversations_cannot_send_a_computers_operations(self):
        import urllib.error
        import urllib.request
        key = self.mp("door", "--new-key", "talk", "--channel", "shop", env=self.server)["key"]
        for k, body, want in ((key, {"project": "shop", "replica": "x" * 9, "ops": []}, 404), (self.key(), {"project": "other", "replica": "x" * 9, "ops": []}, 404)):
            r = urllib.request.Request(f"http://127.0.0.1:{self.port}/sync", json.dumps(body).encode(), {"Authorization": f"Bearer {k}"})
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(r)
            self.assertEqual(e.exception.code, want)
            e.exception.close()

    def key(self):
        return json.loads((self.tmp / "home" / "keys.json").read_text())["server"]

    # ---------- not connected ----------

    def test_a_whole_day_without_connection_arrives_once_and_in_order(self):
        self.cut()
        text = self.hook("UserPromptSubmit", prompt="add a dark theme")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("cannot be reached", text)
        rid = re.search(r"R-\d+", text).group()
        self.assertRegex(rid, r"^R-9\d{6}$")
        self.assertEqual(self.hook("Stop")["decision"], "block")
        got = self.mp("settle", rid, "--task", "Dark theme :: the screen is dark", "--by", A)
        tid = got["tasks"][0]
        self.assertEqual(self.hook("Stop"), {})
        self.mp("claim", tid, "--why", "building", "--by", A)
        self.mp("touch", tid, "--note", "half of the colours are done", "--by", A)
        self.mp("done", tid, *self.PROOF, *self.HIDDEN, "--by", A)
        self.assertIn("Dark theme", self.plan())
        self.assertEqual(self.there("select count(*) from requests"), [(0,)])
        at = self.db("select at from requests")
        got = self.back()
        self.assertEqual((got["project"]["waiting"], got["project"]["conflicts"]), (0, []))
        self.assertEqual(self.there("select id, status from tasks where title = 'Dark theme'"), [("T-002", "done")])
        self.assertEqual(self.there("select action from plan_events where task_id = 'T-002' order by id"), [(x,) for x in ("add", "claim", "note", "doubt", "status")])
        self.assertEqual(self.there("select id, state, at from requests"), [("R-001", "linked", at[0][0])])
        self.assertEqual(self.mp("show", tid)["task"]["id"], "T-002")  # the temporary name still works
        self.mp("edit", tid, "--priority", "P1", "--why", "it is urgent", "--by", A)
        self.assertEqual(self.there("select priority from tasks where id = 'T-002'"), [("high",)])
        self.back()
        self.same()

    def test_the_answer_is_lost_after_the_server_acted(self):
        self.cut("lost")
        t = self.mp("task", "Only once", "--done-when", "there is one of it", "--by", A)["id"]
        self.assertEqual(self.there("select count(*) from tasks where title = 'Only once'"), [(1,)])
        self.hook("UserPromptSubmit", prompt="write this one time")
        self.back()
        self.back()
        self.assertEqual(self.there("select count(*) from tasks where title = 'Only once'"), [(1,)])
        self.assertEqual(self.there("select count(*) from requests"), [(1,)])
        self.assertEqual(self.mp("show", t)["task"]["title"], "Only once")
        self.same()

    def test_a_message_changed_without_connection_names_the_message_it_changes(self):
        say = lambda text: self.hook("UserPromptSubmit", prompt=f'<wake reason="mention"><project id="{CHAN}" type="project"><thread ts="cmsg_{CHAN[5:]}T1"><message trigger="true" from="human" trust="principal" author="Dana" '
                                                               f'id="cmsg_{CHAN[5:]}M1">{text}</message></thread></project></wake>')
        self.cut()
        say("please change the colour of the title to green")
        import backup
        with next((self.tmp / "home" / "replicas").glob("*.lock")).open("a+") as f:  # the change comes while the list is busy, and is saved aside
            backup.lock(f, None)
            say("please change the colour of the button instead")
            backup.unlock(f)
        self.mp("today")
        self.back()
        self.mp("sync")
        got = self.there("select id, text from requests where text like '%change the colour%' order by rowid")
        self.assertEqual([t for _, t in got], ["please change the colour of the title to green", f"(the owner changed {got[0][0]}, it now says) please change the colour of the button instead"])
        self.same()
        import shared  # and when a computer sends it once more just as it was stored there
        old = self.there("select old from aliases where new = ?", got[0][0])[0][0]
        op = {"id": "ab" * 16, "kind": "request", "session": A, "at": "2026-12-01T00:00:00Z", "source": "typed", "key": "cmsg_AAAAm9#0-x", "text": f"(the owner changed {old}, it now says) once more"}
        with patch.dict(os.environ, self.server):
            self.assertEqual(shared.apply(self.tmp / "server" / "projects" / "shop", "another-1", op)["code"], 0)
        self.assertEqual(self.there("select text from requests order by rowid")[-1][0], f"(the owner changed {got[0][0]}, it now says) once more")

    def test_the_line_breaks_again_while_the_waiting_changes_go_out(self):
        self.cut()
        for i in range(5):
            self.mp("task", f"Thing {i}", "--done-when", f"thing {i} is seen", "--by", A)
        self.line.state = "lost"
        self.no("sync")
        self.line.state = "silent"
        self.no("sync")
        self.assertIn(self.there("select count(*) from tasks")[0][0], range(2, 7))  # what was done before nobody heard the answer; a slow machine does fewer in its four seconds
        self.back()
        self.assertEqual(self.there("select title from tasks order by id"), [("Export button",)] + [(f"Thing {i}",) for i in range(5)])
        self.same()

    def test_a_long_line_goes_out_in_parts_and_a_slow_server_does_not_stop_it(self):
        self.shut()
        self.door = subprocess.Popen([sys.executable, "-c", "import sys, time; sys.path.insert(0, sys.argv.pop(1)); import shared, mp; real = shared.apply\n"
                                      "shared.WORK = 1\ndef slow(*a):\n    time.sleep(.5)\n    return real(*a)\nshared.apply = slow; sys.exit(mp.main())", str(PLAN), "door", "--port", str(self.port)],
                                     cwd=self.tmp, env={**self.env, **self.server}, stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.listen()
        self.cut()
        alone = 0  # the longest time one such command takes here without the server
        for i in range(16):
            t0 = time.monotonic()
            self.mp("task", f"Thing {i}", "--done-when", f"thing {i} is seen", "--by", A)
            alone = max(alone, time.monotonic() - t0)
        self.line.state = "up"
        time.sleep(0.1)
        home = next((self.tmp / "home" / "replicas").glob("*.json"))
        home.write_text(json.dumps({**json.loads(home.read_text()), "quiet_until": 0}))
        t0 = time.monotonic()
        self.mp("task", "While the line is long", "--done-when", "it is seen", "--by", A)  # not held up by the 16 before it
        # It waits 40 seconds at most, and 2 for the answer that is on its way. Then it does its own work here, after each part that went out has been written here
        # too, so a computer with a slow disk is given the time of that work, measured on the same kind of command.
        self.assertLess(time.monotonic() - t0, 42 + 4 * alone)
        self.assertGreater(self.there("select count(*) from tasks")[0][0], 3)
        self.back()
        self.assertEqual(self.there("select title from tasks order by id"), [("Export button",)] + [(f"Thing {i}",) for i in range(16)] + [("While the line is long",)])
        self.same()

    def test_a_server_that_does_not_answer_slows_nobody_down_for_long(self):
        def first():
            t0 = time.monotonic()
            self.hook("UserPromptSubmit", prompt="one thing")
            return time.monotonic() - t0

        def then():
            t0 = time.monotonic()
            self.hook("Stop")
            self.mp("task", "Quick one", "--done-when", "it is quick", "--by", A)
            return time.monotonic() - t0
        usual = first(), then()
        self.cut("silent")
        asked = self.line.asked
        slow = first()
        self.assertEqual(self.line.asked - asked, 1)  # the server is asked once, and nobody waits for it again
        rest = then()
        self.assertEqual(self.line.asked - asked, 1 if rest < 15 else self.line.asked - asked)
        self.back()
        again = first(), then()  # a busy computer is slow without us too, before or after: only what we add is measured
        self.assertLess(slow, 10 + 3 * max(usual[0], again[0]))
        self.assertLess(rest, 4 + 2 * max(usual[1], again[1]))

    def test_a_message_whose_answer_came_too_late_is_there_once_and_its_number_is_understood(self):
        """The server stored it and the answer never came, as on a very busy computer. The conversation goes on without connection and may know the number the server gave."""
        self.cut("lost")
        self.hook("UserPromptSubmit", prompt="add a savings page to the shop")
        self.assertEqual(self.there("select id from requests"), [("R-001",)])
        here = self.db("select id from requests")
        self.assertRegex(here[0][0], r"^R-9\d{6}$")  # kept here too, under a number of its own, and it waits
        self.assertEqual(self.db("select count(*) from outbox"), [(1,)])
        settle = "settle", "R-001", "--by", A, "--task", "Savings page :: the page stands"
        r = self.run_mp(*settle)
        self.assertEqual((r.returncode, self.there("select count(*) from tasks")), (4, [(1,)]))  # and it was not done there in secret
        self.assertIn("R-001 is not known on this computer yet; nothing was lost", r.stderr)
        self.line.state = "up"  # the pause after a failure is not over, and a number only the server knows does not wait for it
        self.assertEqual(self.mp(*settle)["tasks"], ["T-002"])
        for q in (self.there, self.db):
            self.assertEqual(q("select id, state from requests"), [("R-001", "linked")])
        self.assertEqual(self.db("select count(*) from outbox"), [(0,)])

    def test_work_done_from_another_folder_does_not_look_stopped(self):
        """The conversation stands in a folder without this list, so no step of it is told here; the computer says that it is at work."""
        me, home = "claude:11111111-2222-4333-8444-555555555555", self.tmp / "user"
        f = home / ".claude" / "projects" / "-elsewhere" / "11111111-2222-4333-8444-555555555555.jsonl"
        f.parent.mkdir(parents=True)
        env = {"HOME": str(home), "USERPROFILE": str(home)}
        self.hook("UserPromptSubmit", prompt="add a savings page to the shop")
        t = self.mp("settle", self.there("select id from requests")[0][0], "--by", A, "--task", "Savings page :: the page stands")["tasks"][0]
        self.mp("claim", t, "--by", me)
        c = sqlite3.connect(self.tmp / "server" / "projects" / "shop" / ".watchpost" / "db.sqlite")
        with c:
            c.execute("update session_seen set at = '2026-01-01T00:00:00Z'")
            c.execute("update plan_events set at = '2026-01-01T00:00:00Z'")
        c.close()

        def stands():
            r = subprocess.run([sys.executable, str(PLAN / "mp.py"), "--cwd", str(self.tmp / "server" / "projects" / "shop"), "stopped"],
                               env={**self.env, **self.server, "MASTER_PLAN_LOCAL": "1", "HOME": str(self.tmp / "nobody"), "USERPROFILE": str(self.tmp / "nobody")}, capture_output=True, text=True, encoding="utf-8")
            return [x["id"] for x in json.loads(r.stdout)["stopped"]]

        def said(minutes):
            f.write_text(json.dumps({"type": "user", "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - minutes * 60))}) + '\n{"type":"last-prompt"}\n', encoding="utf-8")
            self.mp("sync", env=env)
        self.assertEqual(stands(), [t])
        said(70)  # the app touched the file just now, when it closed the conversation
        self.assertEqual(stands(), [t])
        said(5)
        self.assertEqual(stands(), [])
        kept = (self.tmp / "server" / "awake.json").read_text(encoding="utf-8")
        self.assertNotIn("11111111", kept)  # only a fingerprint leaves the computer

    def test_the_server_is_killed_in_the_middle_and_starts_again(self):
        def many():
            for i in range(8):
                self.run_mp("task", f"Job {i}", "--done-when", f"job {i} is seen", "--by", A)
        w = threading.Thread(target=many)
        w.start()
        for wait in (0.7, 0.9):
            time.sleep(wait)
            self.shut()
            time.sleep(0.3)
            self.open_door()
        w.join()
        time.sleep(1)
        self.back()
        self.assertEqual(sorted(self.there("select title from tasks where title like 'Job%'")), [(f"Job {i}",) for i in range(8)])
        self.same()

    def test_a_command_cut_off_here_leaves_nothing_half_done(self):
        self.cut()
        self.mp("task", "Before", "--done-when", "it is seen", "--by", A)
        c = sqlite3.connect(self.root / ".watchpost" / "db.sqlite")
        op = json.loads(c.execute("select op from outbox").fetchone()[0])
        for i, kind in ((1, "command"), (2, "hook")):
            new = {**op, "id": f"{i}" * 32, "kind": kind, "argv": ["task", "Never answered", "--done-when", "it is seen"],
                   "event": {"hook_event_name": "UserPromptSubmit", "session_id": "session-aaaa", "prompt": "said while it died", "delivery": "d1"}}
            c.execute("insert into outbox (op_id, op, state) values (?, ?, 'started')", (new["id"], json.dumps(new)))
        c.commit()
        c.close()
        self.back()
        self.assertEqual(self.there("select title from tasks order by id"), [("Export button",), ("Before",)])
        self.assertEqual(self.there("select text from requests"), [("said while it died",)])
        self.same()

    def test_a_message_saved_aside_while_the_list_was_busy_goes_out_with_the_next_exchange(self):
        import backup
        self.mp("today")
        lock = next((self.tmp / "home" / "replicas").glob("*.lock"))
        with lock.open("a+") as f:
            backup.lock(f, None)
            self.hook("UserPromptSubmit", prompt="said while the list was busy")
            backup.unlock(f)
        self.assertEqual(self.there("select count(*) from requests"), [(0,)])
        self.back()
        self.assertEqual(self.there("select text, session from requests"), [("said while the list was busy", A)])
        self.same()

    # ---------- two sides change the same thing ----------

    def test_the_same_task_changed_on_both_sides_is_shown_and_not_overwritten(self):
        self.mp("today")
        self.cut()
        self.mp("edit", self.first, "--title", "Export to PDF", "--why", "the owner said PDF", "--by", A)
        self.mp("edit", self.first, "--priority", "P0", "--why", "it is urgent", "--by", A)
        self.mp("task", "Not related", "--done-when", "it is seen", "--by", A)
        self.on_server("edit", self.first, "--title", "Export to CSV", "--why", "the owner said CSV", "--by", C)
        self.assertEqual(self.back()["project"]["conflicts"], ["C-1", "C-2"])
        self.assertEqual(self.there("select title, priority from tasks order by id"), [("Export to CSV", "normal"), ("Not related", "normal")])
        stop = self.hook("Stop")
        self.assertEqual(stop["decision"], "block")
        self.assertIn("Export to PDF", stop["reason"])
        self.assertIn("the owner said CSV", stop["reason"])
        self.assertIn("NOT applied", self.hook("SessionStart", me=B)["hookSpecificOutput"]["additionalContext"])
        self.no("conflict", "C-2", "--apply", "--why", "the owner wants it first", "--by", A, says="C-1")
        self.no("conflict", "C-1", "--apply", "--why", "ok", "--by", A, says="real --why")
        self.mp("conflict", "C-1", "--drop", "--why", "the owner chose CSV in the other chat", "--by", A)
        self.mp("conflict", "C-2", "--apply", "--why", "the owner wants it first", "--by", A)
        self.assertEqual(self.there("select title, priority from tasks where id = ?", self.first), [("Export to CSV", "high")])
        self.assertEqual(self.hook("Stop"), {})
        self.same()

    def test_two_agents_take_the_same_task_while_one_is_not_connected(self):
        self.mp("today")
        self.cut()
        self.mp("claim", self.first, "--why", "building", "--by", A)
        self.mp("done", self.first, *self.PROOF, *self.HIDDEN, "--by", A)
        self.on_server("claim", self.first, "--why", "building it too", "--by", C)
        self.assertEqual(self.back()["project"]["conflicts"], ["C-1", "C-2"])
        self.assertEqual(self.there("select status from tasks"), [("in_progress",)])
        self.assertEqual(self.there("select holder from leases"), [(C,)])
        self.assertIn(C, self.hook("Stop")["reason"])

    def test_next_without_connection_takes_the_same_task_on_the_server(self):
        self.mp("task", "Later one", "--done-when", "it is seen", "--by", A)
        self.cut()
        self.assertEqual(self.mp("next", "--by", A)["id"], self.first)
        self.on_server("task", "Now first", "--done-when", "it is seen", "--priority", "P0", "--by", C)
        self.back()
        self.assertEqual(self.there("select task_id, holder from leases where holder is not null"), [(self.first, A)])

    def test_a_yes_written_before_the_question_does_not_count(self):
        self.cut()
        self.hook("UserPromptSubmit", prompt="it works great for me")
        rid = self.db("select id from requests")[0][0]
        time.sleep(1.1)
        self.on_server("claim", self.first, "--why", "building", "--by", C)
        self.on_server("done", self.first, *self.PROOF, "--try", "press the export button", "--by", C)
        self.back()
        self.assertEqual(self.there("select status from tasks"), [("blocked",)])
        self.no("approve", self.first, "--request", rid, "--by", A, says="before you asked")

    # ---------- what is written by hand, and moving ----------

    def test_a_line_written_by_hand_reaches_the_server_with_and_without_connection(self):
        f = self.root / "MASTER_PLAN.md"
        f.write_text(self.plan() + "- call the printer\n", encoding="utf-8")
        self.mp("task", "Another", "--done-when", "it is seen", "--by", A)
        self.assertEqual([("call the printer" in r[0]) for r in self.there("select text from requests")], [True])
        self.cut()
        f.write_text(self.plan() + "- call the baker\n", encoding="utf-8")
        self.mp("task", "One more", "--done-when", "it is seen", "--by", A)
        self.back()
        self.assertEqual(len(self.there("select text from requests")), 2)
        self.back()
        self.same()

    def test_a_deleted_folder_comes_back_with_what_was_waiting(self):
        import shutil
        self.cut()
        self.mp("task", "Made offline", "--done-when", "it is seen", "--by", A)
        shutil.rmtree(self.root / ".watchpost")
        self.assertIn("Made offline", self.mp("today"))
        self.back()
        self.assertEqual(self.there("select count(*) from tasks where title = 'Made offline'"), [(1,)])
        self.same()

    def test_each_computer_opens_only_its_own_projects(self):
        other, env = self.tmp / "second", {"MASTER_PLAN_HOME": str(self.tmp / "second-home")}
        other.mkdir()
        subprocess.run(["git", "init", "-q", str(other)], check=True, env=self.env)
        self.mp("door", "--new-key", "cloud", "--channel", "shop", env=self.server)
        self.share(other, "garden", "--channel", CHAN, "--open-to", "cloud", env=env)
        keys = json.loads((self.tmp / "server" / "config.json").read_text())["keys"]
        self.assertEqual(set(keys["cloud"]["channels"]), {"shop", "garden", CHAN})
        self.assertEqual(sorted(k["channels"] for k in keys.values() if k.get("computer")), [sorted([CHAN, "garden"]), ["shop"]])

    def test_a_cloud_conversation_and_this_computer_meet_in_one_list(self):
        root = self.tmp / "new"
        root.mkdir()
        subprocess.run(["git", "init", "-q", str(root)], check=True, env=self.env)
        key = self.mp("door", "--new-key", "cloud", "--channel", "shop", env=self.server)["key"]
        got = self.share(root, "new-one", "--channel", CHAN, "--open-to", "cloud")  # not on master-plan before: one step does it all
        self.assertEqual((got["ok"], got["tasks"]), (True, 0))
        far = {"MASTER_PLAN_HOME": str(self.tmp / "vm-home"), "MASTER_PLAN_URL": f"http://127.0.0.1:{self.port}", "MASTER_PLAN_KEY": key}
        self.hook("UserPromptSubmit", me=C, env=far, cwd=self.tmp, prompt=wake("please water the plants"))
        self.assertIn("please water the plants", self.mp("today", cwd=root))

    def test_messages_only_never_writes_in_the_project_here_and_through_the_server(self):
        root = self.tmp / "own"
        (root / ".watchpost").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(root)], check=True, env=self.env)
        (root / "MASTER_PLAN.md").write_text("# Plan\n| TASK-12 | Fix the lamp | todo |\n- BUG-3: the door squeaks\n", encoding="utf-8")
        c = sqlite3.connect(root / ".watchpost" / "db.sqlite")
        c.execute("create table tasks (id text primary key, title text)")
        c.execute("insert into tasks values ('W-7', 'Kept by another tool')")
        c.commit()
        c.close()
        before = {str(f.relative_to(root)): f.read_bytes() for f in root.rglob("*") if f.is_file()}

        self.told = False

        def talk(text, *settle):
            said = self.hook("UserPromptSubmit", cwd=root, prompt=text)["hookSpecificOutput"]["additionalContext"]
            self.assertEqual("own list" in said, not self.told, "the way to settle is said whole once")
            self.told = True
            rid = re.search(r"R-\d+", said).group()
            self.assertIn("own list", self.hook("Stop", cwd=root)["reason"])
            self.no("settle", rid, "--task", "a :: it is seen in the list", "--by", A, cwd=root, says="its own list")
            self.no("settle", rid, "--link", "TASK-1", "--by", A, cwd=root, says="not in this project's own list")
            self.mp("settle", rid, *settle, "--by", A, cwd=root)
            self.assertNotIn("decision", self.hook("Stop", cwd=root))  # it is shown to the owner, and holds nobody up

        self.mp("start", "--messages-only", cwd=root)
        self.no("task", "x", "--by", A, cwd=root, says="only messages are recorded")
        talk("the lamp is broken", "--link", "TASK-12")
        self.share(root, "own")
        talk("the door makes a noise", "--link", "BUG-3", "--link", "W-7")
        self.cut()
        talk("what time is it", "--answered", "it is ten past nine now", "--no-work")
        talk("the lamp again please", "--link", "TASK-12")
        self.no("sync", cwd=root)
        self.line.state = "up"
        self.mp("sync", cwd=root)
        c = sqlite3.connect(self.tmp / "server" / "projects" / "own" / ".watchpost" / "db.sqlite")
        got = c.execute("select text, state, note from requests order by id").fetchall()
        c.close()
        self.assertEqual([g[:2] for g in got], [("the lamp is broken", "linked"), ("the door makes a noise", "linked"), ("what time is it", "answered"), ("the lamp again please", "linked")])
        self.assertIn("Fix the lamp", got[3][2])
        self.assertIn("Kept by another tool", got[1][2])
        self.mp("unshare", cwd=root)
        self.mp("setup", "--messages", "off", cwd=root)
        self.assertEqual(self.hook("UserPromptSubmit", cwd=root, prompt="not recorded any more"), {})
        self.assertEqual({str(f.relative_to(root)): f.read_bytes() for f in root.rglob("*") if f.is_file()}, before)

    def test_the_list_of_the_chat_comes_into_the_list_of_the_tasks(self):
        """Tasks here, messages from the chat in a list of their own on the server, and the same numbers for other messages."""
        root, chat = self.tmp / "tasks", self.tmp / "chat"
        for d in (root, chat):
            d.mkdir()
            subprocess.run(["git", "init", "-q", str(d)], check=True, env=self.env)
        (chat / "MASTER_PLAN.md").write_text("- LAMP-1: the lamp\n- DOOR-1: gone\n", encoding="utf-8")
        self.mp("start", cwd=root)
        self.mp("start", "--messages-only", cwd=chat)
        ask = lambda where, text, key="": re.search(r"R-\d+", self.hook("UserPromptSubmit", cwd=where, prompt=text)["hookSpecificOutput"]["additionalContext"]).group()
        lamp = self.mp("task", "Fix the lamp", "--done-when", "it is lit", "--key", "LAMP-1", "--by", A, cwd=root)["id"]
        mine = ask(root, "something else that was written here")
        self.mp("settle", mine, "--answered", "it is ten past nine now", "--no-work", "--by", A, cwd=root)
        self.mp("report", "--message", "cmsg_both1", "--text", "the bell is too loud", "--by", A, cwd=root)
        first = ask(chat, "the lamp is broken")
        self.assertEqual(first, mine, "the same number for two messages")
        self.mp("settle", first, "--link", "LAMP-1", "--by", A, cwd=chat)
        second = ask(chat, "the door makes a noise")
        self.mp("settle", second, "--link", "DOOR-1", "--by", A, cwd=chat)
        self.mp("report", "--message", "cmsg_both1", "--text", "the bell is too loud", "--by", A, cwd=chat)
        third = ask(chat, "nobody read this one yet")
        far = str(next(f for f in self.tmp.rglob("db.sqlite") if b"messages_only" in f.read_bytes() and not {root, self.tmp / "server"} & set(f.parents)))
        self.no("take-list", str(root / ".watchpost" / "db.sqlite"), "--by", A, cwd=root, says="not a list with messages only")
        got = self.mp("take-list", far, "--by", A, cwd=root)
        self.assertEqual((got["messages_there"], got["were_here_already"], got["came_in"], got["names_without_a_task"]), (4, 1, 3, ["DOOR-1"]))
        with contextlib.closing(sqlite3.connect(root / ".watchpost" / "db.sqlite")) as c:
            rows = {t: (i, s) for i, t, s in c.execute("select id, text, state from requests")}
            ties = c.execute("select request_id, task_id from request_tasks").fetchall()
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows["something else that was written here"], (mine, "answered"))
        self.assertEqual(ties, [(rows["the lamp is broken"][0], lamp)])
        self.assertEqual(rows["the door makes a noise"][1], "answered", "the name led to no task, and its note still says it")
        self.assertEqual(rows["nobody read this one yet"], (third, "new"), "its number was free")
        again = self.mp("take-list", far, "--by", A, cwd=root)
        self.assertEqual(again["came_in"], 0, "twice changes nothing")
        self.share(root, "both")
        self.no("take-list", far, "--by", A, cwd=root, says="on the server already")

    def test_moving_is_all_or_nothing_and_can_be_undone(self):
        root = self.tmp / "third"
        root.mkdir()
        subprocess.run(["git", "init", "-q", str(root)], check=True, env=self.env)
        self.mp("start", cwd=root)
        self.mp("task", "Stays", "--done-when", "it is still here", "--by", A, cwd=root)
        self.no("share", "--name", "shop", cwd=root, says="already connected")
        self.cut()
        self.no("share", "--name", "third", cwd=root, says="only on this computer")
        self.assertFalse((self.tmp / "server" / "projects" / "third").exists())
        self.mp("task", "Still works", "--done-when", "it is seen", "--by", A, cwd=root)
        self.line.state = "up"
        self.assertEqual(self.mp("share", "--name", "third", cwd=root)["tasks"], 2)  # the address and the key are known by now
        self.mp("task", "On the server", "--done-when", "it is seen", "--by", A, cwd=root)
        self.assertEqual(self.mp("unshare", cwd=root)["tasks"], 3)
        self.mp("task", "Here again", "--done-when", "it is seen", "--by", A, cwd=root)
        c = sqlite3.connect(root / ".watchpost" / "db.sqlite")
        c.execute("update tasks set priority = 'low' where title = 'Here again'")
        self.assertEqual(c.execute("select count(*) from tasks").fetchone(), (4,))
        c.close()


del Case

if __name__ == "__main__":
    unittest.main()
