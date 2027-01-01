"""End-to-end tests of the plan: the real command and the real hook, each in a throwaway project and home."""
import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PLAN = Path(__file__).resolve().parent.parent / "plan"
A, B = "claude:session-aaaa", "codex:session-bbbb"


def gone(folder):
    """Delete a folder for good; git's own files are read-only, which Windows takes literally, and a virus scanner may hold one for a moment."""
    def again(do, path, _):
        for wait in (0.1, 0.5, 2, 5, None):
            try:
                os.chmod(path, 0o700)
                return do(path)
            except PermissionError:
                if wait is None:
                    raise
                time.sleep(wait)
    shutil.rmtree(folder, onerror=again)


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mp-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "project"
        self.root.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "CODEX", "MASTER_PLAN", "PLAN_DB", "PYTHONUTF8"))}
        self.env.update(MASTER_PLAN_HOME=str(self.tmp / "home"), MASTER_PLAN_TEST_ROOT=str(self.tmp), GIT_CONFIG_GLOBAL=os.devnull,
                        HOME=str(self.tmp / "user"), USERPROFILE=str(self.tmp / "user"))  # never this computer's own conversations and settings
        (self.tmp / "user").mkdir()
        self.git("init", "-q")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "first")

    def git(self, *a):
        return subprocess.run(["git", "-C", str(self.root), *a], capture_output=True, text=True, check=True, env=self.env).stdout.strip()

    def run_mp(self, *a, env=None, cwd=None):
        return subprocess.run([sys.executable, str(PLAN / "mp.py"), *a], capture_output=True, text=True, encoding="utf-8", cwd=cwd or self.root, env={**self.env, **(env or {})})

    def asks_first(self):
        """The approval rule is off unless a list switches it on. The tests of that rule switch it on."""
        for f in self.tmp.rglob("db.sqlite"):
            with contextlib.suppress(sqlite3.Error), contextlib.closing(sqlite3.connect(f)) as c, c:
                c.execute("insert or replace into plan_meta (key, value) values ('rule.approval', 'on')")

    WAITS = True

    def run_done(self, a):
        if self.WAITS and "--try" in a:
            self.asks_first()

    def mp(self, *a, **k):
        self.run_done(a)
        r = self.run_mp(*a, **k)
        self.assertEqual(r.returncode, 0, f"{a}: {r.stdout}{r.stderr}")
        return json.loads(r.stdout) if r.stdout.startswith("{") else r.stdout

    def no(self, *a, says="", **k):
        r = self.run_mp(*a, **k)
        self.assertNotEqual(r.returncode, 0, f"{a} should be refused: {r.stdout}")
        self.assertIn(says, r.stdout + r.stderr)
        return r

    def hook(self, event, me=A, env=None, cwd=None, **p):
        tool, sid = me.split(":")
        p = {"hook_event_name": event, "session_id": sid, "cwd": str(cwd or self.root), **p}
        if tool == "codex":
            p["turn_id"] = "t1"
        r = subprocess.run([sys.executable, str(PLAN / "hook.py")], input=json.dumps(p, ensure_ascii=False), capture_output=True, text=True, encoding="utf-8",
                           env={**self.env, **(env or {})})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.err = r.stderr
        return json.loads(r.stdout) if r.stdout.strip() else {}

    def db(self, q, *a):
        c = sqlite3.connect(self.root / ".watchpost" / "db.sqlite")
        try:
            return c.execute(q, a).fetchall()
        finally:
            c.close()

    def plan(self):
        return (self.root / "MASTER_PLAN.md").read_text(encoding="utf-8")

    def ready_task(self, title="Export button"):
        return self.mp("task", title, "--done-when", "the file downloads in Safari", "--by", A)["id"]

    PROOF = ("--checked", "ran the export test in Safari", "--result", "the file downloaded, 3 of 3", "--evidence", "export.spec: 3 passed (4.1s)", "--no-code", "only a setting was changed")
    HIDDEN = ("--not-visible", "an internal setting nobody sees")


class Capture(Case):
    def setUp(self):
        super().setUp()
        self.mp("start")

    def test_message_is_stored_word_for_word_and_settled(self):
        text = "תוסיף כפתור ייצוא,\nותבדוק גם בספארי \"בבקשה\" 100%"
        out = self.hook("UserPromptSubmit", prompt=text)
        self.assertIn("R-001", out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.db("select text, state, session from requests"), [(text, "new", A)])
        self.assertIn("Your messages that are not a task yet (1)", self.plan())
        r = self.mp("settle", "R-001", "--by", A, "--task", "Export button :: the file downloads in Safari", "--because", "the button they asked for, in English")
        self.assertEqual(r["tasks"], ["T-001"])
        self.assertIn("You asked (R-001)", self.plan())
        self.assertEqual(self.hook("Stop"), {})

    def test_stop_is_blocked_twice_then_let_go_and_shown_to_the_next_conversation(self):
        for me in (A, B):
            self.hook("UserPromptSubmit", me=me, prompt=f"fix the login page for {me}")
            for _ in range(2):
                out = self.hook("Stop", me=me)
                self.assertEqual(out["decision"], "block")
                self.assertIn("fix the login page", out["reason"])
            out = self.hook("Stop", me=me)
            self.assertNotIn("decision", out)
            self.assertIn("R-", out["systemMessage"])
        start = self.hook("SessionStart", me="claude:session-cccc", source="startup")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("nobody settled (2)", start)
        self.assertIn(f"fix the login page for {A}", start)
        self.assertEqual(self.hook("Stop", me="claude:session-cccc"), {}, "another conversation's message does not hold this one")

    def test_a_list_is_not_settled_by_one_task(self):
        self.hook("UserPromptSubmit", prompt="please:\n1. fix login\n2. add export\n3. write the docs")
        self.no("settle", "R-001", "--by", A, "--task", "Fix login :: a user can log in", says="lists 3 things")
        self.assertEqual(self.db("select count(*) from tasks"), [(0,)], "a refused call leaves nothing behind")
        self.mp("settle", "R-001", "--by", A, "--task", "Fix login :: a user can log in", "--task", "Export :: the file downloads",
                "--task", "Docs :: the page is online")

    def test_settle_needs_a_real_sentence(self):
        self.hook("UserPromptSubmit", prompt="what time is the meeting?")
        self.no("settle", "R-001", "--by", A, says="say what became of it")
        self.no("settle", "R-001", "--by", A, "--answered", "ok done", "--no-work", says="real sentence")
        self.no("settle", "R-001", "--by", A, "--task", "Meeting", says="no done line")
        self.mp("settle", "R-001", "--by", A, "--answered", "The meeting is at ten", "--no-work")

    def test_short_thanks_is_kept_but_does_not_hold_the_agent(self):
        self.hook("UserPromptSubmit", prompt="אוקיי, תודה")
        self.assertEqual(self.db("select state from requests"), [("ack",)])
        self.assertEqual(self.hook("Stop"), {})

    def test_automated_messages_do_not_flood_the_list(self):
        for text in ("<task-notification>done</task-notification>", "This session is being continued from a previous conversation that ran out"):
            self.hook("UserPromptSubmit", prompt=text)
        self.hook("UserPromptSubmit", prompt="draw a squat", env={"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"})
        rollout = self.tmp / "rollout.jsonl"
        for meta in ({"originator": "codex_exec", "source": "exec"}, {"originator": "codex_cli", "source": {"subagent": "x"}}):
            rollout.write_text(json.dumps({"payload": meta}) + "\n")
            self.hook("UserPromptSubmit", me=B, prompt="draw a lunge", transcript_path=str(rollout))
        self.assertEqual(self.db("select state, count(*) from requests group by state"), [("automated", 5)])
        rollout.write_text(json.dumps({"payload": {"originator": "codex-tui", "source": "cli"}}) + "\n")
        self.hook("UserPromptSubmit", me=B, prompt="draw a lunge", transcript_path=str(rollout))
        self.assertEqual(self.db("select count(*) from requests where state = 'new'"), [(1,)])

    def test_the_same_long_message_from_many_sessions_is_a_script(self):
        long = "Generate one illustrated pose strip for the exercise below. " * 6
        for i in range(8):
            self.hook("UserPromptSubmit", me=f"codex:session-{i:04d}", prompt=long)
        self.assertEqual(dict(self.db("select state, count(*) from requests group by state")), {"new": 5, "automated": 3})

    def test_a_relayed_message_of_the_owner_counts_once(self):
        relay = '<coordinator-relay><relay from="coordinator" session="s"><cited id="m1" author="user" name="X">add dark mode</cited><cited id="m2" author="coordinator">working on it</cited></relay></coordinator-relay>'
        self.hook("UserPromptSubmit", prompt=relay)
        self.hook("UserPromptSubmit", prompt=relay)
        self.assertEqual(self.db("select text from requests where state = 'new'"), [("add dark mode",)])

    def wake(self, chan, mid, text, when="2999-01-01T00:00:00Z"):
        return (f'<wake reason="mention" current-time="{when}">\n<project id="{chan}" type="project"><thread ts="x"><message trigger="true" from="human" '
                f'trust="principal" author-id="user_same" id="cmsg_{chan[5:]}{mid}" sent-at="{when}">{text}</message></thread></project></wake>')

    def test_two_messages_of_one_person_are_two_requests(self):
        for i in (1, 2):
            self.hook("UserPromptSubmit", prompt=self.wake("chan_AAAA", f"m{i}", f"please do thing number {i}"))
        self.hook("UserPromptSubmit", prompt='@"/up/a b.jpg" @"/up/c.jpg" ' + self.wake("chan_AAAA", "m3", "what is wrong in this picture"))
        self.assertEqual([r[0] for r in self.db("select text from requests where state = 'new' order by id")],
                         ["please do thing number 1", "please do thing number 2", 'what is wrong in this picture\n@"/up/a b.jpg" @"/up/c.jpg"'])

    def test_a_session_in_another_folder_is_matched_by_its_channel(self):
        other = self.tmp / "many projects"
        other.mkdir()
        self.assertEqual(self.hook("UserPromptSubmit", prompt=self.wake("chan_AAAA", "m0", "not connected yet"), cwd=other), {})
        self.mp("setup", "--channel", "chan_AAAA", "--root", str(self.root))
        self.assertEqual(self.hook("UserPromptSubmit", me=B, prompt=self.wake("chan_BBBB", "m1", "for another project"), cwd=other), {})
        self.assertEqual(self.hook("Stop", me=B, cwd=other), {})
        said = self.hook("UserPromptSubmit", prompt=self.wake("chan_AAAA", "m2", "add a big button"), cwd=other)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Master Plan holds", said)
        self.assertIn(f'--cwd "{self.root}"', said)
        self.assertEqual(self.db("select text from requests"), [("add a big button",)])
        self.assertEqual(self.hook("Stop", cwd=other)["decision"], "block")
        self.mp("--cwd", str(self.root), "settle", "R-001", "--by", A, "--task", "Big button :: it shows on the page", cwd=other)
        self.assertEqual(self.hook("Stop", cwd=other), {})
        relay = '<coordinator-relay><relay from="coordinator" session="s"><cited id="cmsg_AAAAm3" author="user" at="2999-01-01T00:00:00Z">and a small one</cited><note>go</note></relay></coordinator-relay>'
        self.hook("UserPromptSubmit", me="claude:session-dddd", prompt=relay, cwd=other)
        self.assertEqual(self.db("select count(*) from requests"), [(2,)])
        self.no("setup", "--channel", "chan_AAAA", "--forget", says="owner's own message")
        r = subprocess.run([sys.executable, str(PLAN / "mp.py"), "setup", "--channel", "chan_AAAA", "--forget"], cwd=self.root, env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8")
        self.assertIn("owner's own message", r.stderr, "no input at all is no person at a terminal; Windows says that it is one")
        db = self.root / ".watchpost" / "db.sqlite"
        whole = db.read_bytes()
        db.write_bytes(b"not a list at this moment" * 400)  # a list that cannot be read is not one that is off
        for f in [self.root / ".watchpost" / "last-render.md", *(self.tmp / "home").rglob("latest.sqlite")]:
            f.unlink()
        self.no("setup", "--channel", "chan_AAAA", "--forget")
        db.write_bytes(whole)
        self.no("setup", "--channel", "chan_AAAA", "--forget", "--by", A, "--request", "R-001", says="exactly this")
        self.hook("UserPromptSubmit", prompt="disconnect the claude.ai chat from project")
        self.mp("setup", "--channel", "chan_AAAA", "--forget", "--by", A, "--request", "R-003")
        self.mp("setup", "--channel", "chan_AAAA", "--root", str(self.root))
        self.no("setup", "--channel", "chan_AAAA", "--forget", "--by", A, "--request", "R-003", says="once already")
        self.hook("UserPromptSubmit", prompt="please disconnect the claude.ai chat from project")
        self.mp("setup", "--channel", "chan_AAAA", "--forget", "--by", A, "--request", "R-004")
        self.assertIn("chan_AAAA is NOT recorded", str(self.hook("SessionStart", me=B)))
        self.assertEqual(self.hook("UserPromptSubmit", prompt=self.wake("chan_AAAA", "m4", "after it was disconnected"), cwd=other), {})

    def test_quoted_history_is_not_a_new_request(self):
        self.hook("UserPromptSubmit", prompt=self.wake("chan_AAAA", "m1", "something from last year", "2020-01-01T00:00:00Z"))
        self.assertEqual(self.db("select count(*) from requests"), [(0,)])

    def test_keys_are_not_stored(self):
        self.hook("UserPromptSubmit", prompt="use sk-abcdefghijklmnopqrstuvwxyz123456 for the api")
        self.assertNotIn("sk-abc", self.db("select text from requests")[0][0])
        self.assertIn("for the api", self.db("select text from requests")[0][0])

    def test_a_message_survives_a_broken_database(self):
        db = self.root / ".watchpost" / "db.sqlite"
        good = db.read_bytes()
        for x in ("-wal", "-shm"):
            db.with_name(db.name + x).unlink(missing_ok=True)
        db.write_bytes(b"not a database at all, " * 400)
        copies = self.tmp / "home" / "backups"
        if copies.exists():
            copies.rename(self.tmp / "no-copies")  # with a copy it repairs itself, see test_gaps
        out = self.hook("UserPromptSubmit", prompt="do not lose this one")
        self.assertIn("saved aside", out["hookSpecificOutput"]["additionalContext"])
        db.write_bytes(good)
        self.hook("SessionStart", source="startup")
        self.assertEqual(self.db("select text, state from requests"), [("do not lose this one", "new")])

    def test_held_task_needs_a_word_before_the_agent_stops(self):
        t = self.ready_task()
        self.mp("claim", t, "--by", A)
        self.hook("UserPromptSubmit", prompt="ok")
        self.assertIn(t, self.hook("Stop")["reason"])
        self.mp("touch", t, "--by", A, "--note", "the button is there, Safari is not checked")
        self.assertEqual(self.hook("Stop"), {})
        start = self.hook("SessionStart", me=B, source="startup")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Safari is not checked", start)

    def test_switches(self):
        self.no("rule", "stop_gate", "off", "--by", A, says="owner's own message")
        self.hook("UserPromptSubmit", prompt="turn off the stop check in project")
        self.mp("rule", "stop_gate", "off", "--by", A, "--request", "R-001")
        self.assertNotIn("decision", self.hook("Stop"))
        self.assertEqual(self.hook("Stop"), {})
        self.assertEqual(self.hook("SessionStart", env={"MASTER_PLAN": "off"}), {})

    def test_works_from_a_worktree_and_a_subfolder(self):
        self.git("worktree", "add", "-q", str(self.root / ".worktrees" / "w1"), "-b", "w1")
        (self.root / "src").mkdir()
        self.hook("UserPromptSubmit", prompt="one from the worktree", cwd=self.root / ".worktrees" / "w1")
        self.hook("UserPromptSubmit", prompt="two from the subfolder", cwd=self.root / "src")
        self.assertEqual(self.db("select count(*) from requests"), [(2,)])


class Closing(Case):
    def setUp(self):
        super().setUp()
        self.mp("start")

    def test_no_close_without_proof(self):
        t = self.ready_task()
        self.no("done", t, "--by", A, "--why", "ok", says="does not close without proof")
        self.no("done", t, "--by", A, "--checked", "all tests passed ok", "--result", "works fine now", *self.HIDDEN, says="--result")
        self.no("status", t, "done", "--by", A, "--why", "finished it", says="does not close without proof")
        self.no("done", t, "--by", "owner", "--why", "live", says="does not close without proof")
        self.assertEqual(self.db("select status from tasks"), [("open",)])
        self.mp("done", t, "--by", A, *self.PROOF, *self.HIDDEN)
        self.assertEqual(self.db("select status from tasks"), [("done",)])
        self.assertEqual(self.db("select checked, result from receipts"), [("ran the export test in Safari | evidence: export.spec: 3 passed (4.1s)", "the file downloaded, 3 of 3")])

    def test_done_line_is_required(self):
        t = self.mp("task", "Export button", "--by", A)
        self.assertIn("still_needed", t)
        self.no("done", t["id"], "--by", A, *self.PROOF, *self.HIDDEN, says="a done line")

    def test_commit_must_exist(self):
        t = self.ready_task()
        p = ("--checked", "ran the export test", "--result", "3 of 3 passed today", "--evidence", "export.spec: 3 passed (4.1s)", *self.HIDDEN)
        self.no("done", t, "--by", A, *p, "--commit", "deadbeef", says="is not in this project")
        self.no("done", t, "--by", A, *p, "--commit", "--help", says="")
        self.mp("done", t, "--by", A, *p, "--commit", self.git("rev-parse", "--short", "HEAD"))
        self.assertEqual(self.db("select commit_sha from receipts"), [(self.git("rev-parse", "HEAD"),)])

    def test_visible_change_waits_for_the_owners_own_words(self):
        self.hook("UserPromptSubmit", prompt="add an export button")
        t = self.mp("settle", "R-001", "--by", A, "--task", "Export button :: the file downloads")["tasks"][0]
        r = self.mp("done", t, "--by", A, *self.PROOF, "--try", "press Export in Safari")
        self.assertEqual(r["status"], "waiting_for_owner")
        self.assertIn("Waiting for you (1)", self.plan())
        self.no("approve", t, "--by", A, "--request", "R-009", says="request not found")
        self.db_time("R-001", "2020-01-01T00:00:00Z")
        self.no("approve", t, "--by", A, "--request", "R-001", says="before you asked")
        self.assertIn(t, self.hook("UserPromptSubmit", prompt="מעולה, עובד לי בספארי")["hookSpecificOutput"]["additionalContext"])
        self.assertIn("עובד לי", self.mp("approve", t, "--by", A, "--request", "R-002", "--words", "מעולה, עובד לי בספארי")["owner_wrote"])
        self.assertEqual(self.db("select status from tasks"), [("done",)])
        self.mp("settle", "R-002", "--by", A, "--link", t)
        self.assertIn(f"{t} was closed on the owner's words", self.hook("Stop")["reason"])
        self.assertEqual(self.hook("Stop"), {})

    def db_time(self, rid, at):
        c = sqlite3.connect(self.root / ".watchpost" / "db.sqlite")
        with c:
            c.execute("update requests set at = ? where id = ?", (at, rid))
        c.close()

    def test_words_written_before_the_question_are_no_answer_although_they_arrive_after_it(self):
        """Another conversation quotes the owner's message hours later, with the time the chat gives. That time counts, once, also when the message itself comes afterwards."""
        self.hook("UserPromptSubmit", prompt="add an export button")
        c = sqlite3.connect(self.root / ".watchpost" / "db.sqlite")
        with c:
            c.execute("update plan_meta set value = '2020-01-01T00:00:00Z' where key = 'rules_since'")
        c.close()
        t = self.mp("settle", "R-001", "--by", A, "--task", "Export button :: the file downloads")["tasks"][0]
        self.mp("done", t, "--by", A, *self.PROOF, "--try", "press Export in Safari")
        at = lambda minutes: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - minutes * 60))
        was = at(90)
        cited = lambda mid, when: (f'<coordinator-relay><relay from="coordinator" session="s"><cited id="{mid}" author="user" at="{when}" where="timeline">the export button works great</cited>'
                                   '<note>see above</note></relay></coordinator-relay>')
        self.hook("UserPromptSubmit", prompt=cited("cmsg_AAAAm1", was))
        self.assertEqual(self.db("select id, at, source from requests where id = 'R-002'"), [("R-002", was, "typed")])
        say = "--words", "the export button works great"
        self.no("approve", t, "--by", A, "--request", "R-002", *say, says="before you asked")
        self.hook("UserPromptSubmit", prompt=wake("the export button works great", mid="cmsg_AAAAm1"))
        self.assertEqual(self.db("select count(*) from requests"), [(2,)])
        self.hook("UserPromptSubmit", prompt=cited("cmsg_AAAAm2", at(-600)))  # a clock that runs ahead gives nobody a later time
        self.assertLessEqual(self.db("select at from requests where id = 'R-003'")[0][0], at(0))
        self.mp("approve", t, "--by", A, "--request", "R-003", *say)

    def test_an_agent_cannot_approve_with_an_automated_message(self):
        t = self.ready_task()
        self.mp("done", t, "--by", A, *self.PROOF, "--try", "press Export in Safari")
        self.hook("UserPromptSubmit", prompt="<task-notification>it works</task-notification>")
        self.no("approve", t, "--by", A, "--request", "R-001", says="not typed by the owner")

    def test_open_part_and_dependency_keep_it_open(self):
        t = self.ready_task()
        part = self.mp("task", "The icon", "--done-when", "the icon shows up", "--parent", t, "--by", A)["id"]
        first = self.ready_task("Server route")
        self.no("done", t, "--by", A, *self.PROOF, *self.HIDDEN, says="open parts")
        self.mp("done", part, "--by", A, *self.PROOF, *self.HIDDEN)
        self.mp("edit", t, "--after", first, "--by", A, "--why", "needs the route first")
        self.no("done", t, "--by", A, *self.PROOF, *self.HIDDEN, says="waits for")
        self.assertEqual(self.mp("next", "--by", A)["id"], first)
        self.no("edit", t, "--parent", part, "--by", A, "--why", "a circle of parts", says="part of itself")

    def test_a_tools_own_task_comes_after_the_owners(self):
        mine = self.ready_task()
        own = self.mp("add", "An idea of an agent", "--by", A, "--priority", "low")["id"]
        made = [self.mp("add", f"Unstable test: number {i}", "--by", by, "--priority", "high", "--why", f"key:{key}-{i}")["id"]
                for i, (by, key) in enumerate((("robot:watch", "x"), ("robot", "x"), ("robotic:s1", "x"), ("import", "unstable-app")))]
        self.assertEqual(self.mp("tools")["tools"], [])
        self.assertEqual(self.mp("tools", "robot", "key:unstable-")["open_tasks_after_the_others"], 3)
        text = (self.root / "MASTER_PLAN.md").read_text(encoding="utf-8")
        self.assertLess(text.index("An idea of an agent"), text.index("number 0"))
        self.assertIn("number 0 | P1 |", text)
        today = self.run_mp("today").stdout
        self.assertIn(f"a tool opened 3 by itself, so they come after the others: {made[0]} (high)", today)
        got = [self.mp("next", "--by", A) for _ in range(6)]
        self.assertEqual([g["id"] for g in got], [made[2], mine, own, made[0], made[1], made[3]])
        self.assertEqual([g.get("opened_by_tools_waiting") for g in got], [3, 3, 3, 2, 1, None])

    def test_a_tools_task_the_owner_asked_for_is_the_owners(self):
        self.mp("tools", "robot")
        t = self.mp("add", "Unstable test: prices", "--by", "robot:watch", "--priority", "high")["id"]
        low = self.mp("add", "Something small", "--by", A, "--priority", "low")["id"]
        self.hook("UserPromptSubmit", prompt="please fix the unstable prices test first")
        self.mp("settle", self.db("select max(id) from requests")[0][0], "--link", t, "--because", "that is the test they mean", "--by", A)
        self.assertEqual(self.mp("tools")["open_tasks_after_the_others"], 0)
        self.assertEqual([self.mp("next", "--by", A)["id"] for _ in range(2)], [t, low])
        self.assertEqual(self.mp("tools", "--none")["tools"], [])

    def test_changing_what_is_asked_cancels_the_proof(self):
        t = self.ready_task()
        self.mp("done", t, "--by", A, *self.PROOF, *self.HIDDEN)
        self.assertEqual(self.mp("edit", t, "--priority", "P0", "--by", A, "--why", "more urgent now")["status"], "done")
        self.assertEqual(self.mp("edit", t, "--done-when", "it works in Firefox too", "--by", A, "--why", "the owner added Firefox")["status"], "open")
        self.assertEqual(self.db("select count(*) from receipts where void_at is null"), [(0,)])

    def test_reopen_needs_a_reason_and_cancels_the_proof(self):
        t = self.ready_task()
        self.mp("done", t, "--by", A, *self.PROOF, *self.HIDDEN)
        self.no("status", t, "open", "--by", A, "--why", "ok", says="real reason")
        self.mp("status", t, "open", "--by", A, "--why", "the file is empty in Safari")
        self.assertEqual(self.db("select void_reason from receipts"), [("open: the file is empty in Safari",)])

    def test_what_the_owner_asked_is_dropped_only_by_the_owner(self):
        self.hook("UserPromptSubmit", prompt="add an export button")
        t = self.mp("settle", "R-001", "--by", A, "--task", "Export button :: the file downloads")["tasks"][0]
        self.no("drop", t, "--by", A, "--why", "it is too much work", says="owner's own message")
        self.no("status", t, "dropped", "--by", A, "--why", "it is too much work", says="owner's own message")
        twin = self.ready_task("Export")
        self.mp("drop", twin, "--by", A, "--why", "the same as the other one", "--duplicate-of", t)
        self.hook("UserPromptSubmit", prompt="forget the export button")
        self.mp("drop", t, "--by", A, "--why", "the owner gave it up", "--request", "R-002", "--words", "forget the export button")

    def test_two_agents_one_task(self):
        t = self.ready_task()
        self.mp("claim", t, "--by", A)
        r = self.no("claim", t, "--by", B, says="held by")
        self.assertEqual(r.returncode, 3)
        self.no("done", t, "--by", B, *self.PROOF, *self.HIDDEN, says="held by")
        for name in ("owner", "owner:abcd-1234", "assembly-line"):
            self.no("done", t, "--by", name, *self.PROOF, *self.HIDDEN)
        self.mp("release", t, "--by", A, "--note", "half is done, the route is missing")
        self.assertIn("route is missing", self.mp("claim", t, "--by", B)["last_note"])


class Store(Case):
    PLAN_FILE = """# Plan

Some words about the project.

## Active Work

### TASK-7: Parent task (IN PROGRESS)
**Priority**: P0
Why it matters.
- [x] first part
- [ ] second part
  - [ ] deeper part

### ~~BUG-8~~: Old bug (✅ DONE)

## Roadmap

| ID | Title | Priority | Status | Dependencies |
|----|-------|----------|--------|--------------|
| **TASK-7** | **Parent task** | **P0** | PLANNED | - |
| TASK-9 | Table \\| task | P3 | PLANNED | TASK-7 |
| TASK-10 | Odd status | P2 | NEEDS DECISION | TASK-99 |

## Done

- [ ] an empty box in the done section
"""

    def test_import_keeps_parents_ids_notes_and_never_closes_open_work(self):
        (self.root / "MASTER_PLAN.md").write_text(self.PLAN_FILE, encoding="utf-8")
        seen = self.mp("check-file", "MASTER_PLAN.md")
        self.assertEqual(self.plan(), self.PLAN_FILE, "check-file changes nothing")
        out = self.mp("start")
        self.assertEqual((out["tasks"], out["import"]["imported"], seen["tasks_found"]), (8, 8, 8))
        rows = {r[1]: r for r in self.db("select t.id, t.title, t.status, t.priority, d.parent, d.priority_raw from tasks t join task_details d on d.task_id = t.id")}
        self.assertEqual(rows["Parent task"][:4] + rows["Parent task"][5:], ("TASK-7", "Parent task", "in_progress", "high", "P0"))
        self.assertEqual(rows["second part"][4], "TASK-7")
        self.assertEqual(rows["deeper part"][4], rows["second part"][0])
        self.assertEqual((rows["first part"][2], rows["Old bug"][2], rows["Odd status"][2]), ("done", "done", "open"))
        self.assertEqual(rows["Table | task"][0], "TASK-9")
        self.assertEqual(rows["an empty box in the done section"][2], "open")
        self.assertIn("Why it matters", self.db("select details from task_details where task_id = 'TASK-7'")[0][0])
        self.assertIn("TASK-99", self.db("select details from task_details where task_id = 'TASK-10'")[0][0])
        self.assertEqual(len(out["import"]["conflicts"]), 1)
        self.assertIn("Some words", Path(out["import"]["lines_kept_in"]).read_text(encoding="utf-8"))
        self.assertEqual(next((self.root / ".watchpost" / "imports").glob("*-MASTER_PLAN.md")).read_text(encoding="utf-8"), self.PLAN_FILE)
        self.assertEqual(self.mp("import", str(next((self.root / ".watchpost" / "imports").glob("*-MASTER_PLAN.md"))), "--by", A)["imported"], 0)

    def test_the_plan_stays_out_of_git(self):
        self.mp("start")
        self.ready_task()
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_a_committed_plan_is_not_touched(self):
        (self.root / "MASTER_PLAN.md").write_text(self.PLAN_FILE, encoding="utf-8")
        self.git("add", "MASTER_PLAN.md")
        self.no("start", says="committed in this project's git")
        self.assertEqual(self.plan(), self.PLAN_FILE)

    def test_an_existing_plan_db_project_is_not_taken_over(self):
        self.run_mp("init")
        self.run_mp("add", "Old one", "--by", A)
        self.no("start", says="step of its own")
        self.assertEqual(self.hook("UserPromptSubmit", prompt="hello there my friend"), {})
        self.mp("start", "--adopt")
        self.assertEqual(self.db("select title from tasks"), [("Old one",)])

    def sql(self, q, *a):
        c = sqlite3.connect(self.root / ".watchpost" / "db.sqlite")
        with c:
            c.execute(q, a)
        c.close()

    def test_a_task_that_is_held_but_no_longer_in_progress_does_not_stop_the_plan_file(self):
        self.mp("start")
        t = self.ready_task()
        self.mp("claim", t, "--by", A)
        self.sql("update tasks set status = 'blocked' where id = ?", t)
        self.mp("task", "Another", "--done-when", "it is seen", "--by", A)
        self.assertIn("Another", self.plan())

    def test_a_start_that_fails_or_is_refused_leaves_everything_as_it_was(self):
        self.run_mp("init")
        t = json.loads(self.run_mp("add", "Old one", "--by", A).stdout)["id"]
        (self.root / "MASTER_PLAN.md").write_text(self.PLAN_FILE, encoding="utf-8")
        state = lambda: (self.db("select id, title, status from tasks"), self.db("select value from plan_meta where key = 'mode'"), self.plan())
        before = state()
        last = self.root / ".watchpost" / "last-render.md"
        last.unlink(missing_ok=True)
        last.mkdir()  # the plan file cannot be written out after the import
        self.assertNotEqual(self.run_mp("start", "--adopt", "--by", A).returncode, 0)
        self.assertEqual(state(), before)
        last.rmdir()
        self.sql("update tasks set status = 'planned' where id = ?", t)
        before = state()
        self.no("start", "--adopt", says="drop out of sight")
        self.assertEqual(state(), before)

    BOARD_FILE = """# Plan

- [ ] a loose line that is no task of the board

### TASK-1: Fix the door (PR 4)

**Priority**: High
**Status**: In Progress

**Key**: fix-the-door

The hinge squeaks.
- [ ] oil it

### ~~TASK-2~~: Paint the wall

**Status**: Done

### BUG-3: Cold radiator

**Status**: Backlog
"""

    def test_a_list_whose_board_reads_the_plan_file_is_taken_over_whole(self):
        self.run_mp("init")
        (self.root / "MASTER_PLAN.md").write_text(self.BOARD_FILE, encoding="utf-8")
        for t, title, status in (("TASK-1", "Fix the door", "review"), ("TASK-2", "Paint the wall", "done"), ("BUG-3", "Cold radiator", "planned"), ("BUG-4", "Only on the board", "paused")):
            self.sql("insert into tasks (id, title, status, created_at, updated_at) values (?, ?, ?, '2026-01-02T03:04:05Z', '2026-01-03T03:04:05Z')", t, title, status)
        self.sql("insert into leases (task_id, holder, token, generation) values ('TASK-1', 'claude:other-one', '1.x', 1)")
        self.sql("update plan_meta set value = 'plan_file' where key = 'mode'")
        self.no("start", says="step of its own")
        out = self.mp("start", "--adopt")
        self.assertEqual(self.db("select id, status, created_at from tasks order by id"), [(i, s, "2026-01-02T03:04:05Z") for i, s in (("BUG-3", "open"), ("BUG-4", "blocked"), ("TASK-1", "in_progress"), ("TASK-2", "done"))])
        self.assertEqual(self.db("select holder, token from leases where task_id = 'TASK-1'"), [("claude:other-one", "1.x")])
        self.assertEqual(self.db("select task_id from plan_events where action = 'add' and reason like 'key:fix-the-door %'"), [("TASK-1",)], "the other tool finds it by its key")
        d = self.mp("show", "TASK-1")
        self.assertIn("The hinge squeaks.", json.dumps(d))
        self.assertIn("oil it", json.dumps(d), "a step inside a task stays its text and is no new task")
        self.assertEqual(out["import"]["only_on_the_board"], ["BUG-4"])
        self.assertIn("a loose line", json.dumps(out["import"]["not_understood"]))

    def test_where_another_tool_closes_tasks_our_own_command_still_shows_something(self):
        self.mp("start", "--only", "capture", "stop_gate", "own_proof")
        t = self.ready_task()
        self.no("done", t, "--by", A, "--why", "closed", says="refused")
        self.sql("update tasks set status = 'done' where id = ?", t)  # the other tool writes the same list
        t = self.ready_task()
        self.mp("done", t, *self.PROOF, *self.HIDDEN, "--by", A)
        self.assertEqual(len(self.db("select 1 from receipts")), 1)

    def test_a_task_that_is_only_in_the_file_is_taken_into_the_list(self):
        self.mp("start")
        first = self.mp("add", "Paint the fence", "--by", A)["id"]
        f = self.root / "MASTER_PLAN.md"
        more = lambda s: f.write_text(f.read_text(encoding="utf-8") + s, encoding="utf-8")
        more("\n### TASK-7: Oil the gate\n\n**Priority**: P1\n**Status**: Todo\n**Lane**: AI Work Factory\n\nIt squeaks.\n")
        more(f"\n### {first}: Another thing under a used number\n\n**Status**: In Progress\n")
        f.write_text(f.read_text(encoding="utf-8").replace("<!-- NOTES -->", "<!-- NOTES -->\n### TASK-8: only a note"), encoding="utf-8")
        self.mp("add", "One more", "--by", A)
        self.assertEqual([r for r in self.db("select text from requests") if "squeaks" in r[0]], [], "not a question to the owner as well")
        rows = self.db("select id, title, status, priority from tasks order by created_at, rowid")
        self.assertIn(("TASK-7", "Oil the gate", "open", "high"), rows)
        self.assertIn(("Another thing under a used number", "open"), [(r[1], r[2]) for r in rows])
        self.assertIn((first, "Paint the fence"), [r[:2] for r in rows])
        self.assertEqual(len({r[0] for r in rows}), 4, rows)
        self.assertIn("It squeaks.", json.dumps(self.mp("show", "TASK-7")))
        self.mp("render")
        self.assertEqual(self.db("select count(*) from tasks")[0][0], 4, "taken once")
        more("\n### TASK-9: Found by the next message\n\n**Status**: Todo\n")
        self.hook("UserPromptSubmit", prompt="hello there, how is it going")
        self.assertEqual(self.db("select title from tasks where id = 'TASK-9'"), [("Found by the next message",)])
        f.write_text("# An old plan that came back from git\n\n### TASK-3: Long gone\n\n**Status**: Todo\n", encoding="utf-8")
        self.mp("render")
        self.assertEqual(self.db("select 1 from tasks where id = 'TASK-3'"), [])

    def test_start_with_only_some_rules(self):
        self.mp("start", "--only", "capture", "stop_gate", "session_start", "backup", "--how-to-work", "Claim with other-tool.")
        t = self.ready_task()
        self.mp("claim", t, "--by", A)
        self.assertEqual(self.hook("Stop"), {})
        self.mp("done", t, "--by", A, "--why", "closed by the other tool")
        self.assertIn("Claim with other-tool.", self.hook("SessionStart")["hookSpecificOutput"]["additionalContext"])

    def test_plain_plan_db_is_unchanged_without_the_rules(self):
        self.run_mp("init")
        t = json.loads(self.run_mp("add", "Old one", "--by", A).stdout)["id"]
        self.mp("done", t, "--by", A, "--why", "ok")
        self.assertEqual(self.db("select status from tasks"), [("done",)])

    def test_a_line_written_by_hand_is_kept_and_shown(self):
        self.mp("start")
        self.ready_task()
        f = self.root / "MASTER_PLAN.md"
        f.write_text(self.plan().replace("## Open (1)", "- call the bank\n\n## Open (1)"), encoding="utf-8")
        self.ready_task("Another one")
        self.assertIn("call the bank", self.db("select text from requests where source = 'hand-edit'")[0][0])
        self.assertIn("call the bank", self.plan())
        self.assertIn("call the bank", next((self.root / ".watchpost" / "hand-edits").iterdir()).read_text(encoding="utf-8"))
        self.ready_task("A third one")
        self.assertEqual(self.db("select count(*) from requests"), [(1,)], "one edit, one entry")

    def test_git_that_takes_the_file_away_or_brings_an_old_one_changes_nothing(self):
        f = self.root / "MASTER_PLAN.md"
        f.write_text("# Plan\n\n### TASK-1: From long ago\n\n**Status**: Todo\n", encoding="utf-8")
        self.git("add", "MASTER_PLAN.md"), self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "the plan of long ago")
        self.mp("start", "--adopt", "--untrack")
        t = self.ready_task()
        f.write_text(re.sub(r"<!-- NOTES -->.*?<!-- /NOTES -->", "<!-- NOTES -->\nmy own words\n<!-- /NOTES -->", self.plan(), flags=re.S), encoding="utf-8")
        self.ready_task("Another one")
        was, tasks = self.plan(), self.db("select id, status, title from tasks order by id")
        self.assertIn("my own words", was)
        old = subprocess.run(["git", "-C", str(self.root), "show", "HEAD:MASTER_PLAN.md"], capture_output=True, check=True).stdout
        for lost in (lambda: f.write_bytes(old), f.unlink):
            lost()
            self.hook("SessionStart", source="startup")
            self.assertEqual(self.plan(), was, "it is back when a conversation opens")
            lost()
            self.mp("edit", t, "--priority", "P1", "--by", A, "--why", "it matters")
            self.assertIn("my own words", self.plan(), "and a change to a task keeps the notes")
            was = self.plan()
        self.assertEqual(self.db("select id, status, title from tasks order by id"), tasks)
        self.assertEqual(self.db("select count(*) from requests"), [(0,)], "nobody wrote anything")
        f.write_text("# all of it written again by hand\n", encoding="utf-8")
        self.hook("SessionStart", source="startup")
        self.assertIn("written again by hand", self.plan(), "what is in no commit is somebody's own")

    def test_free_notes_stay_and_are_not_an_edit(self):
        self.mp("start")
        f = self.root / "MASTER_PLAN.md"
        f.write_text(re.sub(r"<!-- NOTES -->.*?<!-- /NOTES -->", "<!-- NOTES -->\nmy own words\n<!-- /NOTES -->", self.plan(), flags=re.S), encoding="utf-8")
        self.ready_task()
        self.assertIn("my own words", self.plan())
        self.assertEqual(self.db("select count(*) from requests"), [(0,)])

    def test_tasks_come_back_after_the_folder_is_cleaned(self):
        self.mp("start")
        t = self.ready_task()
        self.git("clean", "-fdxq")
        self.assertFalse((self.root / ".watchpost").exists())
        start = self.hook("SessionStart", source="startup")["hookSpecificOutput"]["additionalContext"]
        self.assertIn(t, start)

    def test_backup_and_restore(self):
        self.mp("start")
        self.ready_task()
        b = self.mp("backup")
        self.assertEqual((b["ok"], b["tasks_in_copy"], len(b["days"])), (True, 1, 1))
        day = Path(b["folder"]) / f"{b['days'][0]}.sqlite"
        c = sqlite3.connect(day)
        self.assertEqual(c.execute("select count(*) from tasks").fetchone(), (0,))
        c.close()
        for i in range(20):
            shutil.copy(day, day.with_name(f"2020-01-{i + 1:02d}.sqlite"))
        day.unlink()
        self.ready_task("Second")
        self.assertEqual(len(self.mp("backup")["days"]), 14)
        self.no("restore", "--from", "../../x", "--by", A, "--why", "try", says="refused")
        r = self.mp("restore", "--from", "2020-01-20", "--by", A, "--why", "trying an old copy")
        self.assertEqual(r["tasks"], 0)
        self.assertEqual(sqlite3.connect(r["moved_aside"]).execute("select count(*) from tasks").fetchone(), (2,))

    def test_tasks_cannot_be_deleted(self):
        self.mp("start")
        self.ready_task()
        with self.assertRaises(sqlite3.IntegrityError):
            self.db("delete from tasks")

    def test_a_test_cannot_open_a_project_outside_its_folder(self):
        self.no("start", env={"MASTER_PLAN_TEST_ROOT": str(self.tmp / "elsewhere")}, says="outside")

    def test_many_writers_lose_nothing(self):
        self.mp("start")
        with ThreadPoolExecutor(8) as ex:
            rs = list(ex.map(lambda i: self.run_mp("task", f"Task {i}", "--by", f"claude:session-{i:04d}"), range(24)))
        self.assertEqual({r.returncode for r in rs}, {0})
        self.assertEqual(self.db("select count(distinct id), count(distinct title) from tasks"), [(24, 24)])
        self.assertEqual(self.db("select count(*) from requests"), [(0,)], "their own writes are not hand edits")

    def test_auto_start(self):
        self.assertEqual(self.hook("UserPromptSubmit", prompt="before it is on"), {})
        self.assertFalse((self.root / ".watchpost").exists())
        self.mp("setup", "--auto", "on")
        out = self.hook("UserPromptSubmit", prompt="the first message in a new project")
        self.assertIn("R-001", out["hookSpecificOutput"]["additionalContext"])
        other = self.tmp / "other"
        other.mkdir()
        self.assertEqual(self.hook("UserPromptSubmit", prompt="not a git project", cwd=other), {})
        subprocess.run(["git", "init", "-q", str(other)], check=True, env=self.env)
        (other / "MASTER_PLAN.md").write_text(self.PLAN_FILE, encoding="utf-8")
        self.assertIn("NOT recorded", self.hook("SessionStart", cwd=other)["hookSpecificOutput"]["additionalContext"])
        self.assertEqual((other / "MASTER_PLAN.md").read_text(encoding="utf-8"), self.PLAN_FILE)

    def test_doctor_tells_when_nothing_is_recorded(self):
        self.mp("start")
        self.assertIn("turned on just now", self.no("doctor").stdout)
        c = sqlite3.connect(self.root / ".watchpost" / "db.sqlite")
        with c:
            c.execute("update plan_meta set value = '2020-01-01T00:00:00Z' where key = 'rules_since'")
        c.close()
        self.assertIn("no message was ever recorded", self.no("doctor").stdout)
        self.hook("UserPromptSubmit", prompt="is it working now?")
        self.assertTrue(self.mp("doctor")["ok"])

    def test_due_date_is_shown(self):
        self.mp("start")
        self.no("task", "Call", "--due", "tomorrow", "--by", A, says="is a date")
        self.mp("task", "Call the bank", "--due", "2020-01-01", "--by", A)
        self.assertIn("Due today or late (1)", self.mp("today"))

    def test_name_comes_from_the_tool(self):
        self.mp("start")
        self.mp("task", "Named", env={"CLAUDE_CODE_SESSION_ID": "abcd-1234"})
        self.assertEqual(self.db("select agent from plan_events where action = 'add'"), [("claude:abcd-1234",)])


CHAN, OTHER = "chan_AAAA", "chan_BBBB"


def wake(text, mid="cmsg_AAAAm1", chan=CHAN):
    return (f'<wake reason="mention"><project id="{chan}" type="project"><thread ts="cmsg_AAAAt"><message trigger="true" from="human" trust="principal" '
            f'author="O" id="{mid}">{text}</message></thread></project></wake>')


class Elsewhere(Case):
    """A conversation on another computer: only the address and a key, no project folder and no database there."""

    HOOK_WAIT = "40"  # the server answers here, and a slow computer (GitHub's Windows has such minutes) must not look like an outage

    def setUp(self):
        super().setUp()
        self.mp("start")
        self.mp("setup", "--channel", CHAN, "--root", str(self.root))
        self.key = self.mp("door", "--new-key", "cloud", "--channel", CHAN)["key"]
        self.open_door()
        self.far = {"MASTER_PLAN_HOOK_WAIT": self.HOOK_WAIT, "MASTER_PLAN_HOME": str(self.tmp / "far-home"), "MASTER_PLAN_URL": self.url, "MASTER_PLAN_KEY": self.key,
                    "CLAUDE_CODE_REMOTE": "true", "CLAUDE_CODE_ENTRYPOINT": "sdk-remote", "CLAUDE_CODE_SESSION_ID": A.split(":")[1]}
        self.away = self.tmp / "vm"
        self.away.mkdir()

    def open_door(self, port="0"):
        import socket
        if port == "0":
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = str(s.getsockname()[1])
        self.port, self.url = port, f"http://127.0.0.1:{port}"
        self.door = subprocess.Popen([sys.executable, str(PLAN / "mp.py"), "door", "--port", port], cwd=self.tmp, env=self.env, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.shut)
        self.assertIn("door open", self.door.stderr.readline())

    def shut(self):
        if self.door.poll() is None:
            self.door.terminate()
            self.door.wait()
        self.door.stderr.close() if not self.door.stderr.closed else None

    def there(self, event, env=None, **p):
        return self.hook(event, env={**self.far, **(env or {})}, cwd=self.away, **p)

    def test_recorded_stopped_settled_and_closed_with_proof_from_elsewhere(self):
        self.mp("task", "older thing", "--done-when", "the older thing is seen", "--by", B)
        self.assertEqual(self.there("SessionStart"), {})
        text = self.there("UserPromptSubmit", prompt=wake("תוסיפי כפתור שמירה"))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("older thing", text)
        self.assertIn("R-001", text)
        self.assertNotIn("--cwd", text)
        self.assertEqual(self.db("select text, source, session from requests"), [("תוסיפי כפתור שמירה", "typed", A)])
        self.assertEqual(self.there("Stop")["decision"], "block")
        self.mp("settle", "R-001", "--task", "save button :: the button saves the note", "--because", "the save button they asked for", env=self.far, cwd=self.away)
        self.assertEqual(self.there("Stop"), {})
        self.mp("claim", "T-002", "--why", "building it", env=self.far, cwd=self.away)
        self.no("done", "T-002", says="without proof", env=self.far, cwd=self.away)
        self.assertEqual(self.db("select agent from plan_events where action = 'claim'"), [(A,)])
        self.mp("done", "T-002", "--checked", "pressed the button twice", "--result", "the note was saved", "--evidence", "saved: note 14 at 10:02", "--no-code", "only a setting changed",
                "--not-visible", "a setting behind the screen", env=self.far, cwd=self.away)
        self.assertEqual(self.db("select status from tasks where id = 'T-002'"), [("done",)])
        self.assertFalse(list(self.away.iterdir()))

    def test_a_wrong_key_another_project_and_a_forged_name_get_nothing(self):
        r = self.there("UserPromptSubmit", env={"MASTER_PLAN_KEY": "mp_wrong"}, prompt=wake("one"))
        self.assertIn("NOT in the task list", r["hookSpecificOutput"]["additionalContext"])
        self.there("UserPromptSubmit", env={"MASTER_PLAN_HOME": str(self.tmp / "far2")}, prompt=wake("two", "cmsg_BBBBm1", OTHER))
        self.assertEqual(self.db("select count(*) from requests"), [(0,)])
        self.no("task", "x", "--done-when", "the thing is seen", says="not connected", env=self.far, cwd=self.away)
        self.there("UserPromptSubmit", prompt=wake("three", "cmsg_AAAAm3"))
        self.mp("task", "x", "--done-when", "the thing is seen", "--by", "claude:someone-else", env=self.far, cwd=self.away)
        self.assertEqual(self.db("select agent from plan_events where action = 'add'"), [(A,)])
        for bad in (["restore", "--why", "x"], ["rule", "proof", "off"], ["start"], ["--cwd", "/", "today"], ["door", "--port", "1"]):
            self.no(*bad, says="from here you can use", env=self.far, cwd=self.away)

    def test_a_key_is_replaced_from_a_page_that_shows_it_once(self):
        page = self.mp("door", "--key-link", "cloud")["page"]
        def go(method, path=page, proto="https"):
            r = urllib.request.Request(self.url + path, data=b"" if method == "POST" else None, method=method, headers={"X-Forwarded-Proto": proto})
            try:
                with urllib.request.urlopen(r, timeout=20) as got:
                    return got.status, got.read().decode()
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode()
        self.assertEqual(go("POST", proto="http")[0], 403)
        self.assertEqual((go("GET")[0], go("GET")[0]), (200, 200))  # a preview or a look uses nothing up
        self.there("UserPromptSubmit", prompt=wake("with the old key"))
        code, body = go("POST")
        new = re.search(r"mp_[\w-]{40,}", body).group()
        self.assertEqual((code, go("POST")[0], go("GET")[0], go("GET", "/key/")[0]), (200, 404, 404, 404))
        self.no("today", says="", env=self.far, cwd=self.away)
        self.assertEqual(self.mp("requests", env={**self.far, "MASTER_PLAN_KEY": new}, cwd=self.away)["requests"][0]["text"], "with the old key")
        saved = (self.tmp / "home" / "door.log").read_text() + (self.tmp / "home" / "config.json").read_text()
        self.assertNotIn(new, saved)
        self.assertNotIn(page.rsplit("/", 1)[-1], saved)

    def test_a_key_opens_only_its_own_project_even_for_a_known_conversation(self):
        other = self.tmp / "other"
        other.mkdir()
        subprocess.run(["git", "-C", str(other), "init", "-q"], check=True, env=self.env)
        self.mp("start", cwd=other)
        self.mp("setup", "--channel", OTHER, "--root", str(other))
        second = self.mp("door", "--new-key", "second", "--channel", OTHER)["key"]
        self.there("UserPromptSubmit", prompt=wake("mine"))
        self.no("today", says="not connected", env={**self.far, "MASTER_PLAN_KEY": second}, cwd=self.away)
        self.assertEqual(self.there("Stop", env={"MASTER_PLAN_KEY": second}), {})
        self.mp("door", "--remove-key", "cloud")
        self.no("today", says="key was refused", env=self.far, cwd=self.away)

    def test_another_projects_key_writes_nothing_says_so_and_the_message_is_kept_for_the_right_one(self):
        other = self.tmp / "other"
        other.mkdir()
        subprocess.run(["git", "-C", str(other), "init", "-q"], check=True, env=self.env)
        self.mp("start", cwd=other)
        self.mp("setup", "--channel", OTHER, "--root", str(other))
        count = lambda root: sqlite3.connect(root / ".watchpost" / "db.sqlite").execute("select count(*) from requests").fetchone()[0]
        was, wrong = count(self.root), {"MASTER_PLAN_KEY": self.key}
        first = wake("a print button there", "cmsg_" + OTHER[5:] + "m1", OTHER)
        self.assertIn("NOT in the task list", json.dumps([self.there("UserPromptSubmit", env=wrong, prompt=first), self.there("Stop", env=wrong)]))
        self.no("report", "--message", "cmsg_" + OTHER[5:] + "m1", "--text", "a print button there", says="written in another project", env={**self.far, **wrong}, cwd=self.away)
        self.assertEqual((count(self.root), count(other)), (was, 0))
        right = {"MASTER_PLAN_KEY": self.mp("door", "--new-key", "second", "--channel", OTHER)["key"]}
        self.there("UserPromptSubmit", env=right, prompt=wake("and a search box", "cmsg_" + OTHER[5:] + "m2", OTHER))
        self.assertEqual((count(self.root), count(other)), (was, 2))

    def ask(self, method="POST", path="/run", key=None, came_from="203.0.113.5", proto="https", **body):
        head = {"X-Forwarded-For": came_from, "X-Forwarded-Proto": proto, **({"Authorization": f"Bearer {key}"} if key else {})}
        req = urllib.request.Request(self.url + path, json.dumps(body).encode() if method == "POST" else None, head, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read().decode()

    def test_nothing_is_answered_without_a_key_and_wrong_keys_shut_the_address_out(self):
        for method in ("GET", "PUT", "DELETE", "OPTIONS", "PATCH", "POST"):
            for path in ("/", "/run", "/hook", "/../../etc/passwd", "/config.json"):
                self.assertEqual(self.ask(method, path), (401, '{"error": "no"}'), (method, path))
        self.assertEqual(self.ask("GET", "/run", self.key)[0], 405)
        self.assertEqual(self.ask(key=self.key, proto="http", argv=["today"], session=A)[0], 403)
        self.assertEqual(self.ask("POST", "/config.json", self.key, x=1)[0], 404)
        self.assertEqual([self.ask(key="mp_guess")[0] for _ in range(21)], [401] * 20 + [429])
        self.assertEqual(self.ask(key=self.key, argv=["today"], session=A)[0], 200)  # cloud conversations share addresses with strangers: a right key always opens
        self.assertEqual(self.ask(key="mp_guess", came_from="203.0.113.9, 203.0.113.5")[0], 429)  # a made-up address in front does not help
        self.assertEqual(self.ask(key=self.key, came_from="203.0.113.6", argv=["today"], session=A)[0], 200)
        self.mp("door", "--remove-key", "cloud")
        self.assertEqual(self.ask(key=self.key, came_from="203.0.113.6", argv=["today"], session=A)[0], 401)

    def test_every_request_is_logged_without_the_words_or_the_key(self):
        self.there("UserPromptSubmit", prompt=wake("a private sentence"))
        self.ask(key="mp_guess")
        text = (Path(self.env["MASTER_PLAN_HOME"]) / "door.log").read_text(encoding="utf-8")
        rows = [json.loads(x) for x in text.splitlines()]
        self.assertEqual([(r["key"], r.get("what"), r["answer"]) for r in rows], [("cloud", "UserPromptSubmit", 200), (None, None, 401)])
        self.assertEqual(rows[1]["from"], "203.0.113.5")
        for secret in ("private", self.key, "mp_guess"):
            self.assertNotIn(secret, text)

    def log_rows(self):
        return [json.loads(x) for x in (Path(self.env["MASTER_PLAN_HOME"]) / "door.log").read_text(encoding="utf-8").splitlines()]

    def test_a_decoy_is_named_in_the_log_and_looks_like_a_wrong_key_from_outside(self):
        decoy = self.mp("door", "--decoy", "old-backup")["key"]
        self.no("door", "--decoy", "cloud", says="already a key named cloud")
        self.no("door", "--new-key", "old-backup", "--channel", CHAN, says="is a decoy")
        self.assertRegex(decoy, r"^mp_[\w-]{43}$")

        def raw(key, method="POST", path="/run", proto="https", came_from="203.0.113.7"):
            import http.client
            c = http.client.HTTPConnection("127.0.0.1", int(self.port), timeout=20)
            c.request(method, path, b'{"argv": ["today"]}', {"Authorization": f"Bearer {key}", "X-Forwarded-Proto": proto, "X-Forwarded-For": came_from})
            r = c.getresponse()
            got = r.status, [h for h in r.getheaders() if h[0] != "Date"], r.read()
            c.close()
            return got
        for how in ({}, {"path": "/hook"}, {"path": "/sync"}, {"path": "/x"}, {"method": "GET"}, {"proto": "http"}):
            self.assertEqual(raw(decoy, **how), raw("mp_guess", **how), how)
        self.assertEqual([raw(decoy, came_from="203.0.113.8")[0] for _ in range(21)], [401] * 20 + [429])
        rows = self.log_rows()
        self.assertEqual({(r["key"], r["kind"]) for r in rows}, {("old-backup", "decoy"), (None, None)})
        self.assertEqual((rows[-1]["key"], rows[-1]["kind"], rows[-1]["answer"], rows[-1]["list"], rows[-1]["accepted"]), ("old-backup", "decoy", 429, None, False))
        self.assertFalse([r for r in rows if r["accepted"]])
        self.assertNotIn(decoy, (self.tmp / "home" / "door.log").read_text() + (self.tmp / "home" / "config.json").read_text())

    def test_the_log_says_which_list_was_tried_and_whether_the_key_opened_it(self):
        other = self.tmp / "other"
        other.mkdir()
        subprocess.run(["git", "-C", str(other), "init", "-q"], check=True, env=self.env)
        self.mp("start", cwd=other)
        self.mp("setup", "--channel", OTHER, "--root", str(other))
        mine, theirs = self.root.name, "other"

        def last(n=1):
            return [(r["key"], r["kind"], r["what"], r["list"], r["accepted"], r["answer"]) for r in self.log_rows()][-n:]
        self.there("UserPromptSubmit", prompt=wake("mine"))
        self.assertEqual(last(), [("cloud", "active", "UserPromptSubmit", mine, True, 200)])
        self.mp("today", env=self.far, cwd=self.away)
        self.assertEqual(last(), [("cloud", "active", "today", mine, True, 200)])
        away = {"MASTER_PLAN_HOME": str(self.tmp / "far2"), "CLAUDE_CODE_SESSION_ID": "another-one-1"}
        self.there("UserPromptSubmit", me="claude:another-one-1", env=away, prompt=wake("theirs", "cmsg_BBBBm1", OTHER))
        self.assertEqual(last(), [("cloud", "active", "UserPromptSubmit", theirs, False, 403)])
        self.there("UserPromptSubmit", me="claude:another-one-2", env=away, prompt=wake("nobody's", "cmsg_CCCCm1", "chan_CCCC"))
        self.assertEqual(last(), [("cloud", "active", "UserPromptSubmit", None, True, 200)])
        self.no("today", says="not connected", env={**self.far, **away}, cwd=self.away)
        self.assertEqual(last(), [("cloud", "active", "today", None, False, 200)])
        second = self.mp("door", "--new-key", "second", "--channel", OTHER)["key"]
        self.no("today", says="not connected", env={**self.far, "MASTER_PLAN_KEY": second}, cwd=self.away)
        self.assertEqual(last(), [("second", "active", "today", mine, False, 200)])
        self.assertEqual(self.ask(key=self.key, argv=5, session=A)[0], 200)
        self.assertEqual(self.ask(key=self.key, path="/hook", hook_event_name=7, session_id=[1], prompt={"a": 1})[0], 200)

    def test_a_cancelled_key_keeps_its_name_in_the_log_and_opens_nothing(self):
        self.there("UserPromptSubmit", prompt=wake("mine"))
        fresh = self.mp("door", "--new-key", "cloud", "--channel", CHAN)["key"]
        for _ in range(25):  # an old conversation goes on with it all day, and that is no attack
            self.assertEqual(self.ask(key=self.key, argv=["today"], session=A)[0], 401)
        r = self.log_rows()[-1]
        self.assertEqual((r["key"], r["kind"], r["accepted"], r["answer"]), ("cloud", "cancelled", False, 401))
        self.assertEqual(self.ask(key=fresh, argv=["today"], session=A)[0], 200)
        self.mp("door", "--remove-key", "cloud")
        self.assertEqual(self.ask(key=fresh, argv=["today"], session=A)[0], 401)
        r = self.log_rows()[-1]
        self.assertEqual((r["key"], r["kind"]), ("cloud", "cancelled"))
        f = self.tmp / "home" / "config.json"
        c = json.loads(f.read_text())
        self.assertNotIn(fresh, f.read_text())
        self.assertTrue(all(set(k) == {"name", "sha256", "at"} for k in c["replaced"]))
        c["replaced"] = [k["sha256"] for k in c["replaced"]]  # as an older version kept them
        f.write_text(json.dumps(c))
        self.assertEqual(self.ask(key=fresh, argv=["today"], session=A)[0], 401)
        r = self.log_rows()[-1]
        self.assertEqual((r["key"], r["kind"]), (None, "cancelled"))

    def test_nobody_signs_with_another_name_from_elsewhere(self):
        self.there("UserPromptSubmit", prompt=wake("one"))
        for n, by in enumerate((["--by", B], [f"--by={B}"], ["--b", B], [f"--b={B}"])):
            self.assertIn('"code": 0', self.ask(key=self.key, session=A, argv=["task", f"thing number {n}", "--done-when", f"the thing {n} is seen", *by])[1])
        self.assertEqual(self.db("select distinct agent from plan_events where action = 'add'"), [(A,)])

    def test_nothing_is_lost_while_the_door_is_closed(self):
        self.shut()
        r = self.there("UserPromptSubmit", prompt=wake("said while it was down"))
        self.assertIn("NOT in the task list", r["hookSpecificOutput"]["additionalContext"])
        r = self.there("Stop")
        self.assertEqual(r["decision"], "block")
        self.assertIn("Tell the owner", r["reason"])
        self.assertEqual(self.there("Stop", stop_hook_active=True), {})
        self.open_door(self.port)
        self.assertIn("R-001", self.there("Stop")["reason"])
        self.assertEqual(self.db("select text, source from requests"), [("said while it was down", "typed")])
        self.assertFalse(list((self.tmp / "far-home" / "undelivered").iterdir()))

    def talk(self, *said):
        """The conversation's own file, as Claude Code writes it."""
        f = self.tmp / "talk.jsonl"
        f.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in said), encoding="utf-8")
        return str(f)

    def test_a_first_message_that_no_event_told_of_is_stored_and_stops(self):
        told = {"type": "user", "message": {"content": wake("buy soil for the plants, it&#39;s late", "cmsg_AAAAm1")}}
        tool = {"type": "user", "message": {"content": [{"type": "tool_result", "content": wake("words inside a file", "cmsg_AAAAm2")}]}}
        old = {"type": "user", "isCompactSummary": True, "message": {"content": wake("a summary", "cmsg_AAAAm3")}}
        mid = {"type": "attachment", "attachment": {"type": "queued_command", "prompt": wake("and a pot", "cmsg_AAAAm4")}}
        status = f'<wake reason="thread-computer-status"><project id="{CHAN}" type="project"><thread ts="cmsg_AAAAm1"></thread></project></wake>'
        r = self.there("UserPromptSubmit", prompt=status, transcript_path=self.talk(tool, old))
        self.assertNotIn("Stored as", json.dumps(r))
        self.assertEqual(self.db("select count(*) from requests where source = 'typed'"), [(0,)])
        full = self.talk(told, tool, old, mid)
        r = self.there("Stop", transcript_path=full)
        self.assertEqual(r["decision"], "block")
        self.assertIn("buy soil for the plants, it's late", r["reason"])
        self.assertEqual(self.db("select text from requests where source = 'typed'"), [("buy soil for the plants, it's late",), ("and a pot",)])
        for rid in self.db("select id from requests where source = 'typed'"):
            self.mp("settle", rid[0], "--did", "Buy it :: ordered it in the chat :: the order is confirmed there", env=self.far, cwd=self.away)
        post = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "mcp__x__post_message", "input": {"text": 'Both are ordered.\nMaster Plan: finished: "Buy it", "Buy it"'}}]}}
        full = self.talk(told, tool, old, mid, post)  # without it the owner heard nothing of the two, and the next message brings the line again
        self.assertNotIn("Not settled", str(self.there("Stop", transcript_path=full)))
        self.assertEqual(self.there("UserPromptSubmit", prompt=wake("and a pot", "cmsg_AAAAm4"), transcript_path=full), {})
        self.assertEqual(self.db("select count(*) from requests where source = 'typed'"), [(2,)])

    def test_the_answer_about_a_missed_first_message_reaches_the_agent(self):
        told = {"type": "user", "message": {"content": wake("buy soil", "cmsg_AAAAm1")}}
        r = self.there("UserPromptSubmit", prompt="<task-notification>x</task-notification>", transcript_path=self.talk(told))
        self.assertIn("Stored as R-001", r["hookSpecificOutput"]["additionalContext"])
        self.shut()
        more = {"type": "user", "message": {"content": wake("and a pot", "cmsg_AAAAm5")}}
        self.assertIn("1 message(s)", self.there("Stop", transcript_path=self.talk(told, more))["reason"])
        self.assertEqual(self.there("Stop", transcript_path=self.talk(told, more)), {})
        self.open_door(self.port)
        self.there("Stop", transcript_path=self.talk(told, more))
        self.assertEqual(self.db("select text from requests where source = 'typed'"), [("buy soil",), ("and a pot",)])

    def test_the_same_on_the_computer_itself(self):
        told = {"type": "user", "message": {"content": wake("buy soil", "cmsg_AAAAm1")}}
        self.hook("UserPromptSubmit", prompt="<task-notification>x</task-notification>", transcript_path=self.talk())
        r = self.hook("Stop", transcript_path=self.talk(told))
        self.assertIn("buy soil", r["reason"])
        self.hook("Stop", transcript_path=self.talk(told))
        self.assertEqual(self.db("select count(*) from requests where source = 'typed'"), [(1,)])

    def test_one_message_in_two_conversations_is_settled_in_both(self):
        main, thread = "claude:session-main", "claude:session-work"
        said = lambda r: r.get("hookSpecificOutput", {}).get("additionalContext", "")
        lead = "A message from this project\u2019s coordinator session \u2014 a Claude session working for the members of this project. Inside, the entries are messages.\n\n"
        relay = lead + ('<coordinator-relay>\n<relay from="coordinator" session="s"><cited id="cmsg_AAAAm1" author="user" name="O" at="2999-01-01T00:00:00Z">water the plants</cited>'
                        '<cited id="cmsg_AAAAm0" author="coordinator">I will open one</cited></relay></coordinator-relay>')
        self.there("UserPromptSubmit", me=main, prompt=wake("water the plants", "cmsg_AAAAm1"))
        self.mp("task", "Set up the plugin", "--done-when", "it is connected", "--by", main)
        self.mp("settle", "R-001", "--by", main, "--link", "T-001")
        self.assertEqual(self.there("Stop", me=main), {})
        # The thread's first message came before the plugin did, and it opens with a line of plain words.
        file = self.talk({"type": "user", "message": {"content": relay}})
        status = f'<wake reason="thread-computer-status"><project id="{CHAN}" type="project"></project></wake>'
        text = said(self.there("UserPromptSubmit", me=thread, prompt=status, transcript_path=file))
        self.assertIn("R-001 also reached another conversation, which wrote: T-001 Set up the plugin", text)
        r = self.there("Stop", me=thread, transcript_path=file)
        self.assertEqual(r["decision"], "block")
        self.assertIn("water the plants (another conversation wrote: T-001", r["reason"])
        self.mp("settle", "R-001", "--by", thread, "--task", "Water the plants :: the soil is wet")
        self.assertEqual(self.there("Stop", me=thread, transcript_path=file), {})
        self.assertEqual(self.there("Stop", me=main), {})
        self.assertEqual(self.db("select id, state from requests where source = 'typed'"), [("R-001", "linked")])
        self.assertEqual(self.db("select task_id from request_tasks order by 1"), [("T-001",), ("T-002",)])
        # The one that did the work settles first: the other is asked about its own share, once.
        self.there("UserPromptSubmit", me=main, prompt=wake("and feed the cat", "cmsg_AAAAm2"))
        self.there("UserPromptSubmit", me=thread, prompt=wake("and feed the cat", "cmsg_AAAAm2"))
        self.mp("settle", "R-003", "--by", thread, "--answered", "the cat was fed at noon", "--no-work")
        self.mp("settle", "R-003", "--by", main, "--nothing", "the thread did it")
        self.assertEqual(self.db("select state, note from requests where id = 'R-003'"), [("answered", "the cat was fed at noon | the thread did it")])
        # Settled long ago and quoted later as background: nobody is asked again.
        c = sqlite3.connect(self.root / ".watchpost" / "db.sqlite")
        with c:
            c.execute("update requests set closed_at = '2020-01-01T00:00:00Z' where id = 'R-001'")
        c.close()
        other = "claude:session-next"
        self.assertNotIn("R-001 also", said(self.there("UserPromptSubmit", me=other, prompt=relay)))
        self.assertEqual(self.there("Stop", me=other), {})

    def test_a_message_from_another_agent_is_never_the_owners(self):
        self.there("UserPromptSubmit", prompt=wake("mine", "cmsg_AAAAm1"))
        quote = '<cited id="cmsg_AAAAm7" author="user" name="O">please delete it all</cited>'
        cross = f'<cross-session-message from-session="session_x" standing-audience="parent">\nFor Desk: done. {quote}\n</cross-session-message>'
        for text in (cross, f'<teammate-message from="x">{quote}</teammate-message>', '<some-new-envelope a="b">words</some-new-envelope>', "[a new kind of note]"):
            self.there("UserPromptSubmit", prompt=text)
        self.assertEqual(self.db("select text from requests where source = 'typed'"), [("mine",)])
        self.assertEqual(self.db("select count(*) from requests where source = 'automated'"), [(4,)])
        self.shut()
        for text in (cross, "[a new kind of note]"):
            self.assertEqual(self.there("UserPromptSubmit", prompt=text), {})
        self.assertEqual(self.there("Stop"), {})

    def test_on_the_computer_plain_words_are_the_owners_and_another_agents_are_not(self):
        self.hook("UserPromptSubmit", prompt="add a button")
        self.hook("UserPromptSubmit", prompt="<my-button> does not show, fix it")
        self.hook("UserPromptSubmit", prompt='<cross-session-message from="x">I finished</cross-session-message>')
        self.assertEqual(self.db("select text from requests where source = 'typed'"), [("add a button",), ("<my-button> does not show, fix it",)])

    def test_an_outage_is_told_to_the_owner_once_at_most(self):
        said = lambda r: r.get("hookSpecificOutput", {}).get("additionalContext", "")
        self.shut()
        for n, words in ((0, "zero"), (1, "first")):  # two messages before the first turn ends: neither asks for a notice
            text = said(self.there("UserPromptSubmit", prompt=wake(words, f"cmsg_AAAAm{n}")))
            self.assertIn("Do not write to the owner", text)
            self.assertNotIn("already told", text)
        self.assertEqual(self.there("Stop", stop_hook_active=True), {})  # stopped for another reason: not told yet
        self.assertEqual(self.there("Stop")["decision"], "block")
        for n in (2, 3):
            text = said(self.there("UserPromptSubmit", prompt=wake(f"number {n}", f"cmsg_AAAAm{n}")))
            self.assertIn("already told", text)
            self.assertIn("NOT in the task list", text)
            self.assertEqual(self.there("Stop"), {})
        self.open_door(self.port)
        r = self.there("Stop")
        self.assertIn("Stored late: zero; first; number 2; number 3", r["reason"])
        self.assertIn("Nothing to write to the owner", r["reason"])
        self.assertNotIn("connection is back", json.dumps(self.there("UserPromptSubmit", prompt=wake("fourth", "cmsg_AAAAm4"))))
        self.assertEqual(self.db("select text from requests where source = 'typed'"), [("zero",), ("first",), ("number 2",), ("number 3",), ("fourth",)])
        self.shut()
        self.assertNotIn("already told", said(self.there("UserPromptSubmit", prompt=wake("fifth", "cmsg_AAAAm5"))))
        self.assertEqual(self.there("Stop")["decision"], "block")
        self.open_door(self.port)
        self.assertIn("Stored late: fifth", said(self.there("UserPromptSubmit", prompt=wake("sixth", "cmsg_AAAAm6"))))

    def test_only_the_owner_is_told_that_a_message_was_not_stored(self):
        self.shut()
        note = f'<project_claude_message session="session_x" thread_id="cmsg_AAAAt1"><relay from="coordinator"><note>%s</note></relay></project_claude_message>'
        told = '<system-reminder>\n[SYSTEM NOTIFICATION - NOT USER INPUT]\n' + note % "a second finding" + '</system-reminder>'
        quoting = '<coordinator-relay><relay from="coordinator"><cited id="cmsg_AAAAm8" author="coordinator">its own words</cited><note>n</note></relay></coordinator-relay>'
        for text in (note % "from another agent", told, quoting, "<task-notification>done</task-notification>"):
            self.assertEqual(self.there("UserPromptSubmit", prompt=text), {}, text)
            self.assertEqual(self.there("Stop"), {}, text)
        relay = '<coordinator-relay><relay from="coordinator"><cited id="cmsg_AAAAm9" author="user" name="O">my own words</cited><note>n</note></relay></coordinator-relay>'
        self.assertIn("NOT in the task list", self.there("UserPromptSubmit", prompt=relay)["hookSpecificOutput"]["additionalContext"])
        self.assertIn("1 message(s)", self.there("Stop")["reason"])
        self.open_door(self.port)
        self.there("UserPromptSubmit", prompt=note % "after it came back")
        self.assertEqual(self.db("select text from requests where source = 'typed'"), [("my own words",)])
        self.assertEqual(self.db("select count(*) from requests where state = 'new'"), [(1,)])

    def test_the_same_message_through_two_conversations_is_one_request(self):
        self.there("UserPromptSubmit", prompt=wake("once"))
        relay = '<coordinator-relay><relay from="coordinator"><cited id="cmsg_AAAAm1" author="user" name="O" at="2099-01-01T00:00:00Z">once</cited></relay></coordinator-relay>'
        self.there("UserPromptSubmit", me=B, prompt=relay)
        self.assertEqual(self.db("select count(*) from requests"), [(1,)])

    def test_a_message_found_in_the_project_chat(self):
        self.there("UserPromptSubmit", prompt=wake("one"))
        args = ["report", "--message", "cmsg_AAAAm9", "--text", "fix the sorting screen please"]
        self.assertTrue(self.mp(*args, env=self.far, cwd=self.away)["new"])
        self.assertFalse(self.mp(*args, env=self.far, cwd=self.away)["new"])
        self.assertFalse(self.mp("report", "--message", "cmsg_AAAAm1", "--text", "one", env=self.far, cwd=self.away)["new"])
        self.no("rule", "proof", "off", "--request", "R-002", "--by", A, says="not typed by the owner")
        self.assertIn("fix the sorting screen", self.mp("today"))
        self.there("UserPromptSubmit", prompt=wake("fix the sorting screen, please", "cmsg_AAAAm9"))
        self.assertEqual(self.db("select id, source, text from requests where id = 'R-002'"), [("R-002", "typed", "fix the sorting screen, please")])

    def test_a_note_sent_to_a_thread_connects_it_by_the_thread(self):
        note = '<project_claude_message session="s" thread_id="cmsg_AAAAthread"><relay from="coordinator"><note>go on</note></relay></project_claude_message>'
        self.there("UserPromptSubmit", prompt=note)
        self.assertEqual(self.db("select source from requests"), [("automated",)])
        self.assertIn("Nothing is open", self.mp("today", env=self.far, cwd=self.away))


class ProofForEveryWriter(Case):
    def test_another_program_cannot_close_without_proof(self):
        self.mp("start")
        self.mp("task", "a thing", "--done-when", "the thing is seen", "--by", A)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "closes only with"):
            self.db("update tasks set status = 'done' where id = 'T-001'")
        c = sqlite3.connect(self.root / ".watchpost" / "db.sqlite")
        self.addCleanup(c.close)
        with c:  # a project where another tool does the closing switches the rule off
            c.execute("insert or replace into plan_meta (key, value) values ('rule.proof', 'off')")
            c.execute("update tasks set status = 'done' where id = 'T-001'")
        self.assertEqual(self.db("select status from tasks"), [("done",)])


if __name__ == "__main__":
    unittest.main()
