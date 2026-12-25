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
        p = {"hook_event_name": "UserPromptSubmit", "session_id": "shell-1234", "cwd": str(self.root), "prompt": f"תוסיף כפתור with {Path(argv[0]).stem} \"x\" $HOME %PATH% {time.time_ns()}"}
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
        said, r = self.shell(["cmd.exe", "/d", "/s", "/c", codex.replace("%PLUGIN_ROOT%", str(REPO))])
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
        self.no("off", "--by", A, "--why", "the owner asked for it", "--request", "R-001", says="--words")
        self.say("turn master-plan off in this project")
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
    """Words alone cannot tell what a yes is about. Anything beside a plain yes has to be quoted, stays open, and the owner is told."""

    def yes(self, text):
        self.mp("start")
        self.ready_task()
        self.mp("done", "T-001", *self.PROOF, "--try", "press export in Safari", "--by", A)
        self.hook("UserPromptSubmit", prompt=text)

    def test_a_yes_with_a_wish(self):
        self.yes("the export works great, remove the red button from the page")
        self.no("approve", "T-001", "--request", "R-001", "--by", A, says="--words")
        self.no("approve", "T-001", "--request", "R-001", "--by", A, "--words", "it all works perfectly", says="does not stand in")
        r = self.run_mp("approve", "T-001", "--request", "R-001", "--by", A, "--words", "the export works great, remove the red button from the page", "--because", "the first half says that the export works")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Tell the owner in one line", r.stderr)
        self.assertEqual(self.db("select state from requests"), [("new",)], "the wish in it is still open")
        self.assertIn("could be read another way (1)", self.mp("today"))
        self.assertEqual(self.hook("Stop")["decision"], "block")

    def test_a_yes_that_is_not_plain_needs_a_reason(self):
        self.yes("I guess that will do for the client")
        self.no("approve", "T-001", "--request", "R-001", "--by", A, "--words", "that will do", says="Copy the whole sentence")
        self.no("approve", "T-001", "--request", "R-001", "--by", A, "--words", "I guess that will do for the client", says="--because")
        self.mp("approve", "T-001", "--request", "R-001", "--by", A, "--words", "I guess that will do for the client", "--because", "the owner accepts the export as it is")

    def test_plain_yeses_need_nothing_more(self):
        for text in ("works", "עובד", "מעולה, עובד לי", "great, it works now", "yes, everything works 👍", "הכל עובד, תודה", "approved"):
            with self.subTest(text):
                shutil.rmtree(self.root / ".watchpost", ignore_errors=True)
                shutil.rmtree(self.tmp / "home", ignore_errors=True)
                (self.root / "MASTER_PLAN.md").unlink(missing_ok=True)
                self.yes(text)
                self.mp("approve", "T-001", "--request", "R-001", "--by", A)
                self.assertEqual(self.hook("Stop"), {})

    def test_dropping(self):
        self.mp("start")
        self.hook("UserPromptSubmit", prompt="please add an export button")
        self.mp("settle", "R-001", "--by", A, "--task", "Export button :: the file downloads fine")
        time.sleep(1.1)
        self.hook("UserPromptSubmit", prompt="remove the old logo from the export page")
        self.no("drop", "T-001", "--by", A, "--why", "the owner gave it up", "--request", "R-002", says="--words")
        self.no("drop", "T-001", "--by", A, "--why", "the owner gave it up", "--request", "R-002", "--words", "remove the old logo from the export page", says="it also says: old, logo, from")
        self.hook("UserPromptSubmit", prompt="we will do without that one. fix the login instead")
        self.no("drop", "T-001", "--by", A, "--why", "the owner gave it up", "--request", "R-003", "--words", "we will do without that one", says="--because")
        r = self.run_mp("drop", "T-001", "--by", A, "--why", "the owner gave it up", "--request", "R-003", "--words", "we will do without that one", "--because", "that one is the export we just spoke of")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Tell the owner in one line", r.stderr)
        self.assertEqual(self.db("select state from requests where id = 'R-003'"), [("new",)])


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
