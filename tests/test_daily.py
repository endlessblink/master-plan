"""The daily use around the list: turning it on and off, a second computer, a missing Python, a damaged list, Codex's sandbox, and the owner's exact words."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent / "plan")]
import test_plan as tp  # noqa: E402
import test_shared as ts  # noqa: E402

A, B, PLAN = tp.A, tp.B, tp.PLAN
REPO = PLAN.parent
GIT_BASH = r"C:\Program Files\Git\bin\bash.exe"


class Shells(tp.Case):
    """The very line that stands in hooks.json, in the shells that run it."""

    def setUp(self):
        super().setUp()
        self.mp("start")
        self.line = json.loads((REPO / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
        self.where = {"CLAUDE_PLUGIN_ROOT": str(REPO), "PLUGIN_ROOT": str(REPO)}

    def shell(self, argv, env=None):
        p = {"hook_event_name": "UserPromptSubmit", "session_id": "shell-1234", "cwd": str(self.root), "prompt": f"תוסיף כפתור with {Path(argv[0]).stem if isinstance(argv, list) else 'cmd'} \"x\" $HOME %PATH% {time.time_ns()}"}
        return p["prompt"], subprocess.run(argv, input=json.dumps(p, ensure_ascii=False), capture_output=True, text=True, encoding="utf-8", errors="replace", env={**self.env, **self.where, **(env or {})})

    def stored(self, argv, env=None):
        said, r = self.shell(argv, env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Stored as", r.stdout, r.stderr)
        self.assertEqual(self.db("select text from requests order by rowid desc limit 1"), [(said,)])

    def only(self, **programs):
        """A PATH with nothing on it but these names, each a door to this Python."""
        d = self.tmp / f"path-{time.time_ns()}"
        d.mkdir()
        for name, works in programs.items():
            (d / name).write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n' if works else "#!/bin/sh\nexit 9\n", encoding="utf-8")
            (d / name).chmod(0o755)
        for x in ("git", "sh"):
            (d / x).symlink_to(shutil.which(x))
        return {"PATH": str(d)}

    @unittest.skipIf(os.name == "nt", "sh")
    def test_sh(self):
        self.stored(["/bin/sh", "-c", self.line])
        self.stored(["/bin/sh", "-c", self.line], self.only(python=True))
        self.stored(["/bin/sh", "-c", self.line], self.only(python3=False, python=True))
        said, r = self.shell(["/bin/sh", "-c", self.line], self.only(python3=False))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("NOT recorded", r.stderr)

    @unittest.skipUnless(os.name == "nt", "Windows")
    def test_windows(self):
        self.line = self.line.replace("${CLAUDE_PLUGIN_ROOT}", str(REPO))  # Claude Code puts the folder in before the shell sees the line
        self.stored(["powershell.exe", "-NoProfile", "-Command", self.line])
        if shutil.which("pwsh"):
            self.stored(["pwsh", "-NoProfile", "-Command", self.line])
        self.stored([GIT_BASH, "-c", self.line])
        codex = json.loads((REPO / "hooks" / "codex.json").read_text(encoding="utf-8"))["hooks"]["UserPromptSubmit"][0]["hooks"][0]["commandWindows"]
        said, r = self.shell("cmd.exe /d /s /c \"" + codex.replace("%PLUGIN_ROOT%", str(REPO)) + "\"")  # one line: a list would get its quotes escaped, which cmd does not know
        self.assertIn("Stored as", r.stdout, r.stderr)
        away = {"PATH": r"C:\Windows\System32;C:\Windows"}
        said, r = self.shell([r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe", "-NoProfile", "-Command", self.line], away)
        if "Stored as" not in r.stdout:  # no Python at all on that path: then it is said aloud
            self.assertIn("NOT recorded", r.stderr)


class OnAndOff(tp.Case):
    def say(self, text, me=A, **k):
        return self.hook("UserPromptSubmit", me=me, prompt=text, **k)

    def test_off_and_on_again(self):
        self.mp("start")
        self.say("please add an export button")
        self.no("off", "--by", A, "--why", "the owner asked for it", "--request", "R-001", says="exactly this")
        self.say("Turn off Master Plan in project.")
        self.mp("off", "--by", A, "--why", "the owner asked for it", "--request", "R-002")
        self.assertEqual(self.say("a message while it is off"), {})
        (self.root / "MASTER_PLAN.md").write_text("mine again\n", encoding="utf-8")
        self.assertEqual(self.hook("Stop"), {})
        self.assertEqual((self.root / "MASTER_PLAN.md").read_text(encoding="utf-8"), "mine again\n", "it is the owner's file now")
        self.mp("start", "--by", A)
        self.assertTrue(self.say("and it is on again"))
        texts = [r[0] for r in self.db("select text from requests")]
        self.assertIn("please add an export button", texts)
        self.assertIn("and it is on again", texts)

    def test_the_plugins_own_commands_are_no_requests(self):
        self.mp("start")
        self.say("/master-plan:next")
        self.assertEqual(self.db("select count(*) from requests where state = 'new'"), [(0,)])
        self.say("/master-plan:task the export button is missing in Safari")
        self.assertEqual(self.db("select count(*) from requests where state = 'new'"), [(1,)])

    def test_a_blocked_task_is_seen(self):
        self.mp("start")
        t = self.ready_task()
        self.mp("status", t, "blocked", "--by", A, "--why", "waits for the bank to answer")
        self.assertIn("Blocked (1)", self.mp("today"))
        self.assertIn("waits for the bank", self.mp("today"))

    def test_the_folder_was_cloned_anew(self):
        self.mp("start")
        self.ready_task()
        shutil.copytree(self.root / ".git", self.tmp / "new" / ".git")
        tp.gone(self.root)
        new = self.tmp / "new"
        r = self.mp("start", cwd=new)
        self.assertEqual(r["copies_of_the_same_project"][0]["tasks"], 1)
        self.assertEqual(len(self.mp("restore", "--list", cwd=new)["copies"]), 2)
        self.mp("restore", "--project", str(self.root), "--by", A, "--why", "the same project, cloned again", cwd=new)
        self.assertIn("Export button", self.mp("today", cwd=new))

    def test_another_project_in_the_same_folder(self):
        """The old list does not come back into it, is not written over, and the owner's words are not lost while it is undecided."""
        self.mp("start")
        self.ready_task()
        tp.gone(self.root)
        self.root.mkdir()
        self.git("init", "-q")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "a different project")
        self.assertIn("saved aside", str(self.say("hello from the new project")))
        self.mp("start")
        self.assertNotIn("Export button", self.mp("today"))
        self.hook("Stop")
        self.assertEqual(self.db("select text from requests"), [("hello from the new project",)])
        kept = [f for f in (self.tmp / "home" / "backups").glob("*.before-*")]
        self.assertEqual(len(kept), 1)

    def test_a_damaged_list_with_no_copy_is_said_aloud(self):
        self.mp("start")
        for x in ("-wal", "-shm", ""):
            (self.root / ".watchpost" / f"db.sqlite{x}").unlink(missing_ok=True)
        (self.root / ".watchpost" / "db.sqlite").write_bytes(b"not a database" * 500)
        shutil.rmtree(self.tmp / "home" / "backups")
        self.assertIn("damaged", str(self.hook("SessionStart", source="startup")))
        self.assertIn("saved aside", str(self.say("please fix the login page")))
        self.assertIn("damaged", self.no("doctor").stdout)

    def test_a_busy_list_is_not_a_list_that_is_off(self):
        self.mp("start")
        c = sqlite3.connect(self.root / ".watchpost" / "db.sqlite", isolation_level=None)
        c.execute("pragma locking_mode=exclusive")
        c.execute("begin exclusive")
        out = self.say("a message while another tool holds the list", env={"MASTER_PLAN_LOCK_WAIT": "1"})
        c.execute("commit")
        c.close()
        self.assertTrue(out)
        for f in (self.tmp / "home" / "spool").glob("*") if (self.tmp / "home" / "spool").exists() else []:
            os.utime(f, (time.time() - 100,) * 2)
        self.hook("Stop")
        self.assertEqual(self.db("select count(*) from requests"), [(1,)])

    def test_codex_may_write_after_the_owner_allows_it(self):
        self.mp("start")
        codex = self.tmp / "user" / ".codex"
        codex.mkdir()
        self.git("worktree", "add", "-q", str(self.root / ".worktrees" / "w1"), "-b", "w1")
        for text in ("", "model = \"x\"\n", "[sandbox_workspace_write]\nnetwork_access = true\n[other]\na = 1\n", "[sandbox_workspace_write]\nwritable_roots = [\"/elsewhere\"]\n"):
            (codex / "config.toml").write_text(text, encoding="utf-8")
            self.assertIn("setup --codex", self.run_mp("doctor").stdout)
            self.mp("setup", "--codex")
            got = (codex / "config.toml").read_text(encoding="utf-8")
            self.assertIn(json.dumps(str(self.root / ".watchpost")), got)
            for x in text.splitlines():
                self.assertIn(x.split("[\"")[0], got)
            self.assertEqual(self.mp("setup", "--codex")["codex"], "nothing to add")
        self.assertEqual((codex / "config.toml.before-master-plan").read_text(encoding="utf-8"), text)

    def test_only_its_own_everyday_commands_are_let_through(self):
        self.mp("start")
        mp = str(PLAN / "mp.py").replace("\\", "/")

        def ask(line):
            return self.hook("PermissionRequest", tool_name="Bash", tool_input={"command": line})
        fine = f'python3 "{mp}" settle R-001 --by {A} --answered "the meeting; is at ten & not later"'
        self.assertEqual(ask(fine), {}, "off until the owner turns it on")
        self.mp("setup", "--own-commands", "on")
        self.assertEqual(ask(fine)["hookSpecificOutput"]["decision"]["behavior"], "allow")
        for bad in (f'python3 "{mp}" today; rm -rf x', f'python3 "{mp}" today && ls', f'python3 "{mp}" settle R-001 --answered "$(cat x)"', f'python3 "{mp}" today > x', f'python3 "{mp}" today\nls',
                    f'python3 "{mp}" off --by x --why y', f'python3 "{mp}" rule proof off', f'python3 "{mp}" approve T-001 --request R-1', f'python3 "{mp}" drop T-001', "python3 /elsewhere/mp.py today", "ls",
                    f'FOO=1 python3 "{mp}" today', f'python3 "{mp}" restore --by x --why y', f'python3 "{mp}" settle R-1 --answered `id`'):
            self.assertEqual(ask(bad), {}, bad)


class Typed(tp.Case):
    def test_messages_typed_while_the_hooks_did_not_run_are_found(self):
        """Claude Code and Codex keep their conversations on the computer; `compare` reads those of this project."""
        self.mp("start")
        self.hook("UserPromptSubmit", prompt="this one was recorded")
        now = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        slug = "".join(c if c.isalnum() and c.isascii() else "-" for c in str(self.root))
        f = self.tmp / "user" / ".claude" / "projects" / slug / "s.jsonl"
        f.parent.mkdir(parents=True)

        def row(text, n, **k):
            return json.dumps({"type": "user", "uuid": f"u{n}", "timestamp": now, "cwd": str(self.root), "message": {"content": text}, **k})
        f.write_text("\n".join([row("this one was recorded", 1), row("this one was not", 2), row("from a script", 3, entrypoint="sdk-cli"), row("a note of the program", 4, isMeta=True),
                                row("<task-notification>x</task-notification>", 5), row("said elsewhere", 6, cwd=str(self.tmp))]) + "\n", encoding="utf-8")
        g = self.tmp / "user" / ".codex" / "sessions" / "2026" / "12" / "25" / "rollout-1.jsonl"
        g.parent.mkdir(parents=True)
        g.write_text("\n".join(json.dumps(x) for x in ({"type": "session_meta", "payload": {"cwd": str(self.root), "source": "cli"}},
                                                       {"type": "event_msg", "timestamp": now, "payload": {"type": "user_message", "message": "typed in codex"}})) + "\n", encoding="utf-8")
        r = self.mp("compare", "--by", A)
        self.assertEqual(sorted(m["text"] for m in r["were_missing"]), ["this one was not", "typed in codex"])
        self.assertEqual(self.mp("compare", "--by", A)["were_missing"], [])


class ExactWords(tp.Case):
    """A program cannot tell what a sentence means. It takes the owner's whole sentence, once, says so to the owner, and takes it back in one step."""

    def yes(self, text, tasks=1):
        self.mp("start")
        for i in range(tasks):
            t = self.ready_task(f"Page number {i + 1}")
            self.mp("done", t, *self.PROOF, "--try", "press export in Safari", "--by", A)
        self.hook("UserPromptSubmit", prompt=text)

    def approve(self, *more, task="T-001"):
        return self.run_mp("approve", task, "--request", "R-001", "--by", A, *more)

    def test_a_yes_with_a_wish(self):
        text = "the export works great, remove the red button from the page"
        self.yes(text)
        self.assertIn("--words", self.approve().stderr)
        self.assertIn("does not stand in", self.approve("--words", "it all works perfectly").stderr)
        self.assertIn("Copy the whole sentence", self.approve("--words", "the export works great").stderr)
        r = self.approve("--words", text)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stderr, f'In your next message to the owner.*Master Plan: finished ".*", as you wrote: "{text}"')
        self.assertEqual(self.db("select state from requests"), [("new",)], "the wish in it is still open")
        self.assertIn(f'T-001 was closed on the owner\'s words "{text}" in R-001', self.mp("today"))
        self.assertIn("T-001 was closed", self.hook("Stop")["reason"])

    def test_a_short_yes_is_one_step_when_one_task_waits(self):
        for text in ("works", "עובד", "מעולה, עובד לי", "yes, everything works 👍", "כן", "נראה טוב", "אחלה, תסגור", "בדקתי, עובד", "זה עובד עכשיו, תודה רבה!", "אפשר לסגור", "looks good", "it’s working", "👍"):
            with self.subTest(text):
                shutil.rmtree(self.root / ".watchpost", ignore_errors=True)
                shutil.rmtree(self.tmp / "home", ignore_errors=True)
                (self.root / "MASTER_PLAN.md").unlink(missing_ok=True)
                self.yes(text)
                r = self.approve()
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertNotIn("still open", r.stdout)
                self.assertEqual(self.hook("Stop", last_assistant_message="T-001 is closed, as you wrote"), {})

    def test_the_owner_is_told_once(self):
        self.yes("works")
        self.approve()
        said = self.hook("Stop")
        self.assertIn("T-001 was closed", said["reason"])
        self.assertEqual(self.hook("Stop"), {})

    def test_a_no_and_a_question_never_close(self):
        for text in ("לא עובד", "it does not work", "the export doesn’t work at all", "not really working", "works?", "it works? I will check tomorrow", "no", "לא", "עדיין לא", "אל תסגור", "לא עכשיו", "רגע", "כן אבל תשנה לירוק", "not yet", "don't close it", "nope, it fails", "it is broken",
                     "it still fails", "עדיין שבור", "לא הצליח", "it doesn't seem to work", "I don't think it works", "לא נראה לי שזה עובד", "is it working", "האם זה עובד", "I see an error", "זה תקוע", "nothing happens when I press it", "this is wrong", "still the same", "almost", "זה עובד או לא"):
            with self.subTest(text):
                shutil.rmtree(self.root / ".watchpost", ignore_errors=True)
                shutil.rmtree(self.tmp / "home", ignore_errors=True)
                (self.root / "MASTER_PLAN.md").unlink(missing_ok=True)
                self.yes(text)
                for more in ((), ("--words", text), ("--words", text.split("?")[0])):
                    self.assertNotEqual(self.approve(*more).returncode, 0, more)
                self.assertEqual(self.db("select status from tasks"), [("blocked",)])

    def test_one_yes_closes_one_task(self):
        self.yes("it works", tasks=2)
        self.assertIn("1 more wait", self.approve().stderr)
        self.assertEqual(self.approve("--words", "it works").returncode, 0)
        r = self.approve("--words", "it works", task="T-002")
        self.assertIn("closed T-001 already", r.stderr)
        self.mp("undo", "T-001", "--by", A)
        self.assertEqual(self.approve("--words", "it works", task="T-002").returncode, 0)

    def test_undo_a_yes(self):
        self.yes("עובד על זה עכשיו")
        self.assertEqual(self.approve("--words", "עובד על זה עכשיו").returncode, 0)
        self.assertEqual(self.mp("undo", "T-001", "--by", A)["status"], "waiting_for_owner")
        self.assertEqual(self.db("select status from tasks"), [("blocked",)])
        self.assertEqual(self.db("select task_id, what_to_try from approvals"), [("T-001", "press export in Safari")])
        self.assertEqual(self.db("select state from requests"), [("new",)])
        self.assertEqual(self.db("select count(*) from request_tasks"), [(0,)])
        self.no("undo", "T-001", "--by", A, says="was not closed on the owner's words")
        self.assertIn("R-001", self.hook("Stop")["reason"])
        self.assertIn("press export", self.mp("today"))

    def test_a_refused_no_does_not_offer_a_way_around(self):
        self.yes("עדיין לא")
        self.assertNotIn("--words", self.approve().stderr)

    def test_a_yes_that_sounds_like_a_no(self):
        for text in ("works great, no problems", "לא רע בכלל, עובד מצוין", "אין בעיות, הכל עובד", "no longer broken, it works", "wait, it works now!", "no complaints, works great", "stopped crashing, works", "לא נתקע יותר, עובד מצוין", "has been working great all day", "it works now, no more errors"):
            with self.subTest(text):
                shutil.rmtree(self.root / ".watchpost", ignore_errors=True)
                shutil.rmtree(self.tmp / "home", ignore_errors=True)
                (self.root / "MASTER_PLAN.md").unlink(missing_ok=True)
                self.yes(text)
                r = self.approve("--words", text)
                self.assertEqual(r.returncode, 0, r.stderr)

    def test_thanks_alone_is_no_yes(self):
        for text in ("ok thanks", "תודה", "very close"):
            with self.subTest(text):
                shutil.rmtree(self.root / ".watchpost", ignore_errors=True)
                shutil.rmtree(self.tmp / "home", ignore_errors=True)
                (self.root / "MASTER_PLAN.md").unlink(missing_ok=True)
                self.yes(text)
                self.assertIn("--words", self.approve().stderr)

    def test_naming_the_task_is_not_telling_the_owner(self):
        self.yes("עובד")
        self.approve()
        import hook
        for text, told in (("T-001: closed the dialog and made it red", False), ("I worked on T-001 and closed the dialog", False), ("T-001 is closed.", True), ("I closed T-001 as you wrote", True), ("T-001 נסגרה לפי המילים שלך", True), ("סגרתי את T-001", True)):
            self.assertEqual(hook.says_so(text, "T-001"), told, text)
        dropped, reworded = 'T-001 "x" was dropped as the same work as T-002 "y"', 'What you asked for in T-001 was reworded: "x" is now "y"'
        for text, what, told in (("T-001 is done.", dropped, False), ("T-001 was dropped as the same work as T-002.", dropped, True), ("T-001 כפולה.", dropped, True),
                                 ("T-001 is done.", reworded, False), ("I reworded T-001.", reworded, True), ("T-001 is done.", 'T-001 "x" was closed without asking the owner to try it (y)', True)):
            self.assertEqual(hook.says_so(text, "T-001", what), told, (text, what))
        said = self.hook("Stop", last_assistant_message="I worked on T-001 and closed the dialog when it is pressed")
        self.assertIn("T-001 was closed", said["reason"])
        self.assertIn('T-001 נסגרה לפי המילים שלך "עובד"', said["systemMessage"])

    def test_a_wish_that_is_put_away_is_told_and_comes_back(self):
        self.mp("start")
        self.hook("UserPromptSubmit", prompt="please add an export button to the page")
        self.mp("settle", "R-001", "--by", A, "--nothing", "there is nothing to do about it")
        said = self.hook("Stop")
        self.assertIn("R-001 was put away without a task", said["reason"])
        self.assertIn("please add an export button", said["systemMessage"])
        self.assertIn("put away without a task", self.mp("today"))
        self.mp("undo", "R-001", "--by", A)
        self.assertEqual(self.db("select state from requests"), [("new",)])
        self.assertNotIn("put away without a task", self.mp("today"))
        self.assertIn("R-001", self.hook("Stop")["reason"])
        self.mp("settle", "R-001", "--by", A, "--answered", "the button is there on the page since yesterday")
        said = self.hook("Stop")  # an answer does not hold the agent up; the owner sees it all the same
        self.assertNotIn("decision", said)
        self.assertIn("please add an export button", said["systemMessage"])
        self.assertEqual(self.hook("Stop"), {})
        self.hook("UserPromptSubmit", prompt="what time is it now in Tokyo?")
        self.mp("settle", "R-002", "--by", A, "--answered", "it is four in the morning")
        self.assertEqual(self.hook("Stop"), {})

    def test_every_message_put_away_is_shown_whatever_its_words(self):
        self.mp("start")
        for i, text in enumerate(("can you add an export button?", "תוכל להוסיף כפתור ייצוא?", "fix login", "תוסיף חיפוש", "אפשר להוסיף חיפוש?", "the login page fails. can you look?",
                                  "is there a way to export to excel?", "what about an export button?", "מה עם כפתור ייצוא?", "יש מצב לכפתור ייצוא?", "למה אין חיפוש?"), 1):
            for how, more in (("--nothing", ""), ("--answered", " now")):
                self.hook("UserPromptSubmit", prompt=text + more)
                rid = self.db("select max(id) from requests")[0][0]
                self.mp("settle", rid, "--by", A, how, "there is nothing more to do about it")
                self.assertIn(text[:12], self.hook("Stop", last_assistant_message="All good.").get("systemMessage", ""), (text, how))

    def test_in_a_project_thread_the_agent_has_to_post_it(self):
        self.mp("start")
        self.hook("UserPromptSubmit", prompt=tp.wake("please add an export button to the page"))
        self.mp("settle", "R-001", "--by", A, "--nothing", "the button is there on the page since yesterday")
        said = self.hook("Stop", last_assistant_message="R-001 was closed")  # the owner does not see the agent's last words there
        self.assertIn("only what you post", said["reason"])
        self.assertIn("export button", said["reason"])
        self.assertEqual(self.hook("Stop"), {}, "asked once")

    def test_closing_without_the_owner_is_told_and_undone(self):
        self.mp("start")
        for n, text in enumerate(("please add an export button", "please add an export page"), 1):
            self.hook("UserPromptSubmit", prompt=text)
            self.mp("settle", f"R-00{n}", "--by", A, "--task", f"Export {text.split()[-1]} :: the file downloads fine")
        self.mp("done", "T-001", *self.PROOF, *self.HIDDEN, "--by", A)
        said = self.hook("Stop", last_assistant_message="All good.")
        self.assertIn("T-001", said["systemMessage"])
        self.assertIn("without asking the owner", said["reason"])
        self.mp("undo", "T-001", "--by", A, "--why", "they want to try it first")
        self.assertEqual(self.db("select status from tasks where id = 'T-001'"), [("open",)])
        self.assertEqual(self.db("select state from requests"), [("linked",), ("linked",)])
        self.mp("drop", "T-002", "--duplicate-of", "T-001", "--by", A, "--why", "the same work")
        self.assertIn("same work as T-001", self.hook("Stop", last_assistant_message="All good.")["systemMessage"])
        self.mp("undo", "T-002", "--by", A)
        self.assertEqual(self.db("select status from tasks where id = 'T-002'"), [("open",)])
        self.mp("edit", "T-002", "--done-when", "somebody looked at a button", "--by", A, "--why", "easier to do")
        said = self.hook("Stop")
        self.assertIn("reworded", said["systemMessage"])
        self.assertNotIn("decision", said)
        self.assertEqual(self.hook("Stop"), {})

    def test_an_older_day_comes_back_with_the_newer_messages(self):
        self.mp("start")
        self.hook("UserPromptSubmit", prompt="please add an export button")
        self.mp("settle", "R-001", "--by", A, "--task", "Export button :: the file downloads fine")
        self.mp("backup")
        day = next(d for d in self.tmp.rglob("backups/*") if d.is_dir())
        shutil.copy(day / "latest.sqlite", day / "2026-12-20.sqlite")
        for n, text in enumerate(("a second wish for the garden", "a third wish for the yard"), 2):
            self.hook("UserPromptSubmit", prompt=text)
            self.mp("settle", f"R-00{n}", "--by", A, "--task" if n == 2 else "--link", "Garden wish :: the garden is green" if n == 2 else "T-001", *([] if n == 2 else ["--because", "the yard is next to that button"]))
        r = self.mp("restore", "--from", "2026-12-20", "--by", A, "--why", "the list looked wrong to me")
        self.assertEqual(r["messages_brought_back"], ["R-002", "R-003"])
        self.assertIn("Garden wish", str(r["tasks_not_in_the_copy"]))
        self.assertEqual(self.db("select id, state from requests order by id"), [("R-001", "linked"), ("R-002", "new"), ("R-003", "linked")])
        said = str(self.hook("SessionStart", me=B))
        self.assertIn("put back to a copy", said)
        self.assertIn("a second wish for the garden", said)

    def test_a_waiting_task_stands_once_in_the_file(self):
        self.yes("a word about it")
        text = (self.root / "MASTER_PLAN.md").read_text(encoding="utf-8")
        self.assertIn("Waiting for you: 1", text)
        self.assertIn("Blocked: 0", text)
        self.assertNotIn("| T-001 |", text)

    def test_undo_never_switches_a_rule_off(self):
        self.mp("start")
        self.hook("UserPromptSubmit", prompt="make the button red")
        for rule in ("capture", "proof"):
            self.no("rule", rule, "on", "--request", "R-001", "--by", A, "--words", "make the button red", says="is on already")
            self.no("undo", rule, "--by", A, says="refused")
        self.hook("UserPromptSubmit", prompt="turn off message recording in project")
        self.mp("rule", "capture", "off", "--request", "R-002", "--by", A)
        self.mp("undo", "capture", "--by", A)
        self.no("undo", "capture", "--by", A, says="refused")
        self.no("rule", "capture", "off", "--request", "R-002", "--by", A, says="once already")
        self.hook("UserPromptSubmit", prompt="is this one kept?")
        self.assertEqual(self.db("select count(*) from requests where text = 'is this one kept?'"), [(1,)])

    def test_what_was_taken_back_is_not_told_again_and_the_reason_is(self):
        self.yes("works")
        self.approve()
        self.mp("undo", "T-001", "--by", A, "--why", "they meant the other button")
        self.assertNotIn("T-001 was closed", self.mp("today"))
        self.mp("settle", "R-001", "--by", A, "--answered", "asked which button they mean")
        self.assertNotIn("T-001 was closed", str(self.hook("Stop")))
        self.assertIn("they meant the other button", str(self.mp("show", "T-001")["last_note"]))

    def test_the_record_itself_is_guarded_by_a_fixed_sentence(self):
        self.mp("start")
        self.hook("UserPromptSubmit", prompt="make the button red")
        for rule, say in (("capture", "turn off message recording in project"), ("stop_gate", "כבה את בדיקת הסיום בפרויקט project")):
            self.no("rule", rule, "off", "--request", "R-001", "--by", A, "--words", "make the button red", says="exactly this")
        self.hook("UserPromptSubmit", prompt="turn off the stop check in project")
        self.mp("rule", "stop_gate", "off", "--request", "R-002", "--by", A)
        self.assertIn("stop_gate", self.hook("Stop")["systemMessage"], "told also when nothing stops the agent any more")
        self.assertIn("agents are not stopped", str(self.hook("SessionStart", me=B)))
        self.hook("UserPromptSubmit", prompt="turn off message recording in project")
        self.mp("rule", "capture", "off", "--request", "R-003", "--by", A)
        self.assertIn("NOT recorded", str(self.hook("SessionStart", me=B)))
        self.mp("undo", "capture", "--by", A)
        self.assertNotIn("NOT recorded", str(self.hook("SessionStart", me=B)))

    def test_a_question_drops_and_switches_nothing(self):
        self.mp("start")
        self.hook("UserPromptSubmit", prompt="please add an export button")
        self.mp("settle", "R-001", "--by", A, "--task", "Export button :: the file downloads fine")
        time.sleep(1.1)
        for i, text in enumerate(("should we drop the export button?", "why did you remove the export button", "please keep the export button", "do not ever drop the export button", "אסור למחוק את הייצוא", "no", "I still need the export button", "אני צריך את הייצוא", "don't you dare remove the export"), 2):
            self.hook("UserPromptSubmit", prompt=text)
            self.assertNotEqual(self.run_mp("drop", "T-001", "--by", A, "--why", "the owner gave it up", "--request", f"R-{i:03d}", "--words", text).returncode, 0, text)
        for i, text in enumerate(("don't switch off the proof rule", "should the proof rule be off?"), 11):
            self.hook("UserPromptSubmit", prompt=text)
            self.assertNotEqual(self.run_mp("rule", "proof", "off", "--by", A, "--request", f"R-{i:03d}", "--words", text).returncode, 0, text)

    def test_undo_opens_a_message_that_was_only_a_yes(self):
        self.yes("works")
        self.approve()
        self.assertNotEqual(self.db("select state from requests"), [("new",)])
        self.mp("undo", "T-001", "--by", A)
        self.assertEqual(self.db("select state from requests"), [("new",)])

    def test_dropping(self):
        self.mp("start")
        self.hook("UserPromptSubmit", prompt="please add an export button")
        self.mp("settle", "R-001", "--by", A, "--task", "Export button :: the file downloads fine")
        time.sleep(1.1)
        drop = ("drop", "T-001", "--by", A, "--why", "the owner gave it up", "--request")
        self.hook("UserPromptSubmit", prompt="never remove T-001")
        self.no(*drop, "R-002", says="is not a yes to drop")
        self.no(*drop, "R-002", "--words", "never remove T-001", says="says no")
        self.hook("UserPromptSubmit", prompt="Don't write this:\ndrop T-001")
        self.no(*drop, "R-003", "--words", "drop T-001", says="cut out of a longer")
        self.hook("UserPromptSubmit", prompt="> drop T-001\nthat is what he wrote to me")
        self.no(*drop, "R-004", "--words", "drop T-001", says="quotes from somebody else")
        self.hook("UserPromptSubmit", prompt="we don’t need “that one” anymore. fix the login instead")
        r = self.run_mp(*drop, "R-005", "--words", "we don't need \"that one\" anymore")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Tell the owner in your answer", r.stderr)
        self.mp("undo", "T-001", "--by", A)
        self.assertEqual(self.db("select status from tasks"), [("open",)])
        self.assertEqual(self.db("select task_id from request_tasks where request_id = 'R-001'"), [("T-001",)])

    def test_a_rule_is_switched_back(self):
        self.mp("start")
        self.hook("UserPromptSubmit", prompt="you can close without proof here")
        self.mp("rule", "proof", "off", "--request", "R-001", "--by", A, "--words", "you can close without proof here")
        self.assertEqual(self.mp("undo", "proof", "--by", A)["is"], "on")
        self.assertTrue(self.mp("rule")["rules"]["proof"]["on"])

    def test_off_takes_one_fixed_sentence_from_the_owner(self):
        self.mp("start")
        for i, text in enumerate(("switch on master plan here", "please paint the garden fence blue", "don't turn off master plan in project", "turn off master plan in another", "turn off master plan in project?"), 1):
            self.hook("UserPromptSubmit", prompt=text)
            self.no("off", "--by", A, "--why", "the owner asked", "--request", f"R-{i:03d}", says="exactly this")
        self.no("off", "--by", "person:owner", "--why", "quiet please now", says="owner's own message")
        self.hook("UserPromptSubmit", prompt="כבה את מאסטר פלן בפרויקט project, בבקשה")
        r = self.run_mp("off", "--by", A, "--why", "the owner asked", "--request", "R-006")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Tell the owner", r.stderr)
        self.mp("start")
        self.no("off", "--by", A, "--why", "the owner asked", "--request", "R-006", says="new message")

    @unittest.skipIf(os.name == "nt", "a terminal of another kind")
    def test_a_person_at_a_terminal_needs_no_message(self):
        import pty
        self.mp("start")
        a, b = pty.openpty()
        env = {k: v for k, v in self.env.items() if not k.startswith(("CLAUDE", "CODEX")) and k != "MASTER_PLAN_BY"}
        run = lambda **more: subprocess.run([sys.executable, str(tp.PLAN / "mp.py"), "off", "--why", "I want it off"], cwd=self.root, env={**env, **more}, stdin=b, capture_output=True, text=True)
        self.assertNotEqual(run(CLAUDE_CODE_SESSION_ID="session-aaaa").returncode, 0)
        r = run()
        os.close(a), os.close(b)
        self.assertEqual(r.returncode, 0, r.stderr)



class SecondComputer(ts.Shared):
    def test_join_from_another_computer(self):
        other = self.tmp / "laptop"
        shutil.copytree(self.root / ".git", other / ".git")
        env = {"MASTER_PLAN_HOME": str(self.tmp / "home2")}
        at = ("--url", f"http://127.0.0.1:{self.line.port}", "--admin", str(self.admin))
        self.no("join", "--name", "nothing", *at, cwd=other, env=env, says="there is no project")
        r = self.mp("join", "--name", "shop", *at, cwd=other, env=env)
        self.assertEqual(r["tasks"], 1)
        self.hook("UserPromptSubmit", me=B, prompt="written on the laptop", cwd=other, env=env)
        self.assertIn(("written on the laptop",), self.there("select text from requests"))
        self.assertIn("written on the laptop", self.mp("today"))
        third = self.tmp / "third"
        third.mkdir()
        subprocess.run(["git", "init", "-q", str(third)], env=self.env, check=True)
        subprocess.run(["git", "-C", str(third), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "another"], env=self.env, check=True)
        self.no("join", "--name", "shop", cwd=third, env=env, says="another project")

    def test_a_copy_of_the_folder_says_it_is_not_connected_and_can_be_connected(self):
        two = self.tmp / "two"
        shutil.copytree(self.root, two)
        away = self.tmp / "away"
        self.root.rename(away)
        self.assertIn("NOT connected", str(self.hook("UserPromptSubmit", cwd=two, prompt="written in the copy")))
        away.rename(self.root)
        self.assertNotIn("NOT connected", str(self.hook("UserPromptSubmit", prompt="written in the first")))
        self.assertIn("NOT connected", self.mp("today", cwd=two))
        self.mp("join", "--name", "shop", cwd=two)
        self.mp("sync", cwd=two)
        self.assertEqual({r[0] for r in self.there("select text from requests")}, {"written in the copy", "written in the first"})

    def test_the_servers_list_went_back(self):
        """Tasks and changes that were known here are named in a message that stays open until somebody looked."""
        srv = self.tmp / "server" / "projects" / "shop" / ".watchpost" / "db.sqlite"
        with sqlite3.connect(srv) as c, sqlite3.connect(self.tmp / "old.sqlite") as d:
            c.backup(d)
        c.close(), d.close()
        self.mp("task", "Print button", "--done-when", "a page prints", "--by", A)
        self.hook("UserPromptSubmit", prompt="and a third thing")
        self.shut()
        for x in ("-wal", "-shm"):
            srv.with_name(srv.name + x).unlink(missing_ok=True)
        shutil.copy(self.tmp / "old.sqlite", srv)
        self.open_door()
        self.mp("sync")
        said = " ".join(r[0] for r in self.there("select text from requests where state = 'new'"))
        self.assertIn("and a third thing", said)
        self.assertIn("Print button", said)
        n = self.there("select count(*) from requests")
        self.mp("sync")
        self.assertEqual(self.there("select count(*) from requests"), n, "once")


for n in dir(ts.Shared):
    if n.startswith("test_"):
        setattr(SecondComputer, n, None)

if __name__ == "__main__":
    unittest.main()
