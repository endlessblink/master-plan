"""Every way a message of the owner was found to get lost, tied to the wrong thing, doubled or closed too early. Each has a test of its own."""
import json
import sqlite3
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_plan  # noqa: E402
from test_plan import A, B, CHAN, Case, wake  # noqa: E402


def ago(**k):
    return (datetime.now(timezone.utc) - timedelta(**k)).strftime("%Y-%m-%dT%H:%M:%SZ")


def said(r):
    return r.get("hookSpecificOutput", {}).get("additionalContext", "")


class Fits(Case):
    """What became of a message has to be true."""

    def setUp(self):
        super().setUp()
        self.mp("start")

    def write(self, q, *a):
        c = sqlite3.connect(self.root / ".watchpost" / "db.sqlite")
        with c:
            c.execute(q, a)
        c.close()

    def test_a_link_to_a_task_about_something_else_is_refused_and_shows_both(self):
        self.mp("task", "Backup of the home folder to a USB drive", "--done-when", "a restored file opens", "--by", B)
        self.hook("UserPromptSubmit", prompt="the release line card is still here, make sure nothing is stuck there now")
        r = self.no("settle", "R-001", "--by", A, "--link", "T-001", says="no word in common")
        self.assertIn("nothing is stuck there", r.stdout + r.stderr)
        self.assertIn("Backup of the home folder", r.stdout + r.stderr)
        self.no("settle", "R-001", "--by", A, "--task", "Backup to the USB drive :: a restored file opens", says="no word in common")
        self.assertEqual(self.db("select count(*) from tasks"), [(1,)], "a refused call leaves nothing behind")
        self.no("settle", "R-001", "--by", A, "--link", "T-001", "--because", "ok", says="real sentence")
        self.mp("settle", "R-001", "--by", A, "--task", "Check that the release line is not stuck :: every job there moved today")

    def test_a_right_link_passes_in_hebrew_with_other_endings(self):
        self.mp("task", "קטגוריות ואייקון לכל רשימה", "--done-when", "רואים אייקון", "--by", B)
        self.hook("UserPromptSubmit", prompt="אולי להוסיף אייקונים לרשימות לפי התוכן שלהן")
        self.mp("settle", "R-001", "--by", A, "--link", "T-001")

    def test_a_right_link_between_two_languages_needs_one_sentence_that_is_kept(self):
        self.mp("task", "Offline checklists", "--done-when", "a tick survives without a connection", "--by", B)
        self.hook("UserPromptSubmit", prompt="אני רוצה שהרשימות יעבדו גם כשאין חיבור לרשת")
        self.no("settle", "R-001", "--by", A, "--link", "T-001", says="no word in common")
        self.mp("settle", "R-001", "--by", A, "--link", "T-001", "--because", "it makes the lists work with no connection")
        self.assertIn("because: it makes the lists work", self.db("select note from requests")[0][0])

    def test_a_short_message_is_not_judged_by_its_words(self):
        self.mp("task", "Backup of the home folder", "--done-when", "a restored file opens", "--by", B)
        self.hook("UserPromptSubmit", prompt="run it tonight")
        self.mp("settle", "R-001", "--by", A, "--link", "T-001")

    def test_a_task_that_was_closed_before_cannot_carry_a_new_message(self):
        tid = self.ready_task("Export button")
        self.mp("done", tid, *self.PROOF, *self.HIDDEN, "--by", A)
        self.write("update tasks set closed_at = ? where id = ?", ago(hours=2), tid)
        self.hook("UserPromptSubmit", prompt="the export button fails again on my phone")
        self.no("settle", "R-001", "--by", A, "--link", tid, says="closed (done) before this message")
        self.mp("settle", "R-001", "--by", A, "--task", "Export button on the phone :: the file downloads on the phone")

    def test_a_message_does_not_close_while_its_own_note_says_the_work_goes_on(self):
        for i, (how, note) in enumerate([("--nothing", "Owned by the project thread that solves the stuck releases"),
                                         ("--answered", "Two changes hold the fix, not live"),
                                         ("--nothing", "זה בטיפול של שיחה אחרת בפרויקט")], 1):
            self.hook("UserPromptSubmit", prompt=f"stop the release line from getting stuck, number {i}")
            self.no("settle", f"R-00{i}", "--by", A, how, note, says="the work goes on")
            self.assertEqual(self.db("select state from requests where id = ?", f"R-00{i}"), [("new",)])
        self.mp("task", "The release line never gets stuck", "--done-when", "a week with no stuck job", "--by", B)
        self.mp("settle", "R-001", "--by", A, "--link", "T-001", "--answered", "Owned by the other thread, which works on it")
        self.mp("settle", "R-002", "--by", A, "--answered", "Two changes hold the fix, not live", "--because", "the question was only where it stands")
        self.hook("UserPromptSubmit", prompt="what time is it there?")
        self.mp("settle", "R-004", "--by", A, "--answered", "It is ten in the morning there")

    def test_a_yes_has_to_lead_somewhere_and_thanks_does_not(self):
        self.hook("UserPromptSubmit", prompt="כן")
        self.assertIn("R-001", self.hook("Stop")["reason"])
        self.mp("settle", "R-001", "--by", A, "--answered", "started the export as they agreed")
        self.hook("UserPromptSubmit", prompt="תודה, מעולה")
        self.assertEqual(self.db("select state from requests where id = 'R-002'"), [("ack",)])
        self.assertEqual(self.hook("Stop"), {})

    def test_a_thread_in_the_folder_of_another_project_is_recorded_in_its_own(self):
        other = self.tmp / "other project"
        other.mkdir()
        subprocess.run(["git", "-C", str(other), "init", "-q"], check=True, env=self.env)
        self.mp("start", cwd=other)
        self.mp("setup", "--channel", CHAN, "--root", str(self.root))
        self.mp("setup", "--channel", "chan_BBBB", "--root", str(other), cwd=other)
        self.hook("UserPromptSubmit", prompt=wake("I like A and B", "cmsg_AAAAm1"), cwd=other)
        opening = f'<wake reason="thread-computer-status"><project id="{CHAN}" type="project"><thread ts="cmsg_AAAAm2"></thread></project></wake>'
        self.hook("UserPromptSubmit", me=B, prompt=opening, cwd=other)
        self.assertEqual(self.db("select text, source from requests order by id")[0], ("I like A and B", "typed"))
        self.assertEqual(self.db("select count(*) from requests where source = 'unseen'"), [(1,)])
        c = sqlite3.connect(other / ".watchpost" / "db.sqlite")
        self.assertEqual(c.execute("select count(*) from requests").fetchone(), (0,), "nothing in the list of the folder it runs in")
        c.close()
        self.assertEqual(self.hook("Stop", cwd=other)["decision"], "block")

    def other_tool(self, title, at=None):
        """Another program that writes tasks straight into the same database."""
        at = at or ago()
        n = self.db("select count(*) from tasks")[0][0] + 1
        self.write("insert into tasks (id, title, status, priority, lane, created_at, updated_at) values (?, ?, 'open', 'normal', 'app', ?, ?)", f"T-{n:03d}", title, at, at)
        self.write("insert into plan_events (task_id, action, new_status, agent, reason, at) values (?, 'add', 'open', 'other-api', '', ?)", f"T-{n:03d}", at)
        return f"T-{n:03d}"

    def test_the_same_work_written_by_two_tools_is_asked_about_once_and_the_message_moves(self):
        self.hook("UserPromptSubmit", prompt="הרשימות צריכות לעבוד בלי חיבור")
        self.mp("settle", "R-001", "--by", A, "--task", "הרשימות עובדות בלי חיבור :: סימון ברשימה נשמר גם אחרי שהחיבור חזר")
        twin = self.other_tool("Checklists work with no connection")
        r = self.hook("Stop")
        self.assertEqual(r["decision"], "block")
        self.assertIn("T-001", r["reason"])
        self.assertIn(f"{twin}: Checklists work", r["reason"])
        self.assertIn("--duplicate-of", r["reason"])
        self.assertEqual(self.hook("Stop"), {}, "asked once")
        self.mp("drop", "T-001", "--by", A, "--duplicate-of", twin, "--why", "the same work")
        self.assertIn((twin,), self.db("select task_id from request_tasks where request_id = 'R-001'"))

    def test_a_task_written_long_after_or_by_a_named_agent_is_not_asked_about(self):
        self.hook("UserPromptSubmit", prompt="the lists work with no connection")
        self.mp("settle", "R-001", "--by", A, "--task", "Lists with no connection :: a tick is kept")
        self.write("update tasks set created_at = ? where id = 'T-001'", ago(hours=3))
        self.other_tool("Something else")
        self.mp("task", "A task of another agent", "--done-when", "it is seen", "--by", B)
        self.assertEqual(self.hook("Stop"), {})

    def test_a_reminder_the_agent_set_for_itself_is_not_the_owners(self):
        text = "Health check of the queue, read only: see that the six watches still run and restart only those that ended."
        f = self.tmp / "talk.jsonl"
        call = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "CronCreate", "input": {"cron": "17 */2 * * *", "prompt": text}}]}}
        f.write_text(json.dumps(call) + "\n", encoding="utf-8")
        self.hook("UserPromptSubmit", prompt=text, transcript_path=str(f))
        self.hook("UserPromptSubmit", prompt=text + " Now please, I ask for it.", transcript_path=str(f))
        self.assertEqual(self.db("select source from requests order by id"), [("automated",), ("typed",)])
        # The same words inside what a tool returned are not a reminder that was set.
        f.write_text(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "content": f'"CronCreate" {text}'}]}}) + "\n", encoding="utf-8")
        self.hook("UserPromptSubmit", me=B, prompt=text, transcript_path=str(f))
        self.assertEqual(self.db("select source from requests order by id desc limit 1"), [("typed",)])


class Chat(test_plan.Elsewhere):
    """The project's chat: what a cloud conversation is told, and what it never hears of."""

    def opened(self, mid):
        return (f'<wake reason="thread-computer-status" current-time="2099-01-01T00:00:00Z">\n  <project id="{CHAN}" type="project">\n    <thread ts="{mid}"></thread>\n  </project>\n'
                "  <system-note>Begin the work in the message above.</system-note>\n</wake>")

    def test_the_message_that_opened_a_thread_is_missing_until_its_words_are_here(self):
        text = said(self.there("UserPromptSubmit", prompt=self.opened("cmsg_AAAAm1")))
        self.assertIn("did not come with its words", text)
        self.assertIn("report --message cmsg_AAAAm1", text)
        self.assertEqual(self.there("Stop")["decision"], "block")
        far = {"env": self.far, "cwd": self.away}
        self.no("settle", "R-001", "--answered", "it was all done", says="nobody has read this message yet", **far)
        self.assertEqual(self.mp("report", "--message", "cmsg_AAAAm1", "--text", "add to the list: buy a paint brush", **far)["id"], "R-001")
        self.mp("settle", "R-001", "--task", "Buy a paint brush :: it is on the list", **far)
        self.assertEqual(self.there("Stop"), {})
        # The main chat brings the message itself later: the owner's own words stay, once.
        self.there("UserPromptSubmit", me=B, prompt=wake("add to the list: buy a paint brush", "cmsg_AAAAm1"))
        self.assertEqual(self.db("select id, source, text from requests where source != 'automated'"), [("R-001", "typed", "add to the list: buy a paint brush")])

    def test_the_main_chat_was_first_and_the_thread_still_answers_for_it(self):
        self.there("UserPromptSubmit", me=B, prompt=wake("buy a paint brush", "cmsg_AAAAm1"))
        self.assertIn("R-001 also reached another conversation", said(self.there("UserPromptSubmit", prompt=self.opened("cmsg_AAAAm1"))))
        self.assertIn("buy a paint brush", self.there("Stop")["reason"])

    def test_the_main_chat_brings_the_words_while_the_thread_waits_for_them(self):
        self.there("UserPromptSubmit", prompt=self.opened("cmsg_AAAAm1"))
        self.there("UserPromptSubmit", me=B, prompt=wake("buy a paint brush", "cmsg_AAAAm1"))
        self.assertEqual(self.db("select text, session, state from requests where source = 'typed'"), [("buy a paint brush", A, "new")])
        for me in (A, B):
            self.assertIn("buy a paint brush", self.there("Stop", me=me)["reason"])

    def test_the_opening_is_not_forgotten_when_the_server_is_away(self):
        self.shut()
        self.there("UserPromptSubmit", prompt=self.opened("cmsg_AAAAm1"))
        self.assertIn("cannot be reached", self.there("Stop")["reason"])
        self.open_door(self.port)
        self.assertEqual(self.there("Stop")["decision"], "block")
        self.assertEqual(self.db("select count(*) from requests where source = 'unseen'"), [(1,)])

    def test_a_refused_key_loses_nothing_once_it_works_again(self):
        bad = {"MASTER_PLAN_KEY": "mp_wrong"}
        r = self.there("UserPromptSubmit", env=bad, prompt=wake("said with a dead key", "cmsg_AAAAm1"))
        self.assertIn("NOT in the task list", said(r))
        self.assertIn("the key was refused", self.there("Stop", env=bad)["reason"])
        self.assertIn("said with a dead key", self.there("Stop")["reason"])
        self.assertEqual(self.db("select text, source from requests"), [("said with a dead key", "typed")])

    def test_a_thread_someone_else_opened_is_settled_with_who_did(self):
        self.there("UserPromptSubmit", prompt=self.opened("cmsg_AAAAm1"))
        self.mp("settle", "R-001", "--nothing", "the coordinator opened this conversation", env=self.far, cwd=self.away)
        self.assertEqual(self.there("Stop"), {})

    def test_only_the_start_of_a_conversation_is_asked_about_its_opening(self):
        self.there("UserPromptSubmit", prompt=wake("one", "cmsg_AAAAm5"))
        self.there("UserPromptSubmit", prompt="<task-notification>x</task-notification>")
        self.there("UserPromptSubmit", prompt=self.opened("cmsg_AAAAm1"))
        self.assertEqual(self.db("select count(*) from requests where source = 'unseen'"), [(0,)])

    def test_a_picture_without_words_is_a_message(self):
        self.there("UserPromptSubmit", prompt=wake("", "cmsg_AAAAm1"))
        self.there("UserPromptSubmit", prompt=wake('<attachment kind="image" name="a.png" id="file_1"></attachment>', "cmsg_AAAAm2"))
        rows = self.db("select text, state from requests where source = 'typed' order by id")
        self.assertIn("a message without words", rows[0][0])
        self.assertIn("a.png", rows[1][0])
        self.assertEqual({r[1] for r in rows}, {"new"})
        # The same picture reaches another conversation without its name: still one message.
        self.there("UserPromptSubmit", me=B, prompt=wake("", "cmsg_AAAAm2"))
        self.assertEqual(self.db("select count(*) from requests where source = 'typed'"), [(2,)])

    def test_a_message_the_owner_changed_is_a_new_request_and_a_cut_one_is_completed(self):
        self.there("UserPromptSubmit", prompt=wake("buy a brush", "cmsg_AAAAm1"))
        self.there("UserPromptSubmit", prompt=wake("buy a brush and two rollers", "cmsg_AAAAm1"))
        self.there("UserPromptSubmit", prompt=wake("buy a brush and two rollers", "cmsg_AAAAm1"))
        self.there("UserPromptSubmit", prompt=wake('buy a brush <attachment kind="image" name="b.png" id="f"></attachment>', "cmsg_AAAAm1"))
        rows = self.db("select text from requests where source = 'typed' order by id")
        self.assertEqual(len(rows), 2)
        self.assertIn("changed R-001, it now says) buy a brush and two rollers", rows[1][0])
        whole = "word " * 400
        self.there("UserPromptSubmit", prompt=wake(whole[:1200] + "…", "cmsg_AAAAm2"))
        self.there("UserPromptSubmit", me=B, prompt=wake(whole, "cmsg_AAAAm2"))
        self.there("UserPromptSubmit", prompt=wake(whole[:1200] + "…", "cmsg_AAAAm2"))
        self.assertEqual(self.db("select text from requests where source = 'typed' order by id")[2:], [(whole.strip(),)])

    def chat_file(self, *rows, name="chat.json"):
        f = self.tmp / name
        body = {"messages": [{"id": i, "created_at": at, "author": who, "body": b} for i, at, who, b in rows], "has_more": False}
        f.write_text("Untrusted content follows.\n<out nonce=\"1\">\n    " + json.dumps(body, ensure_ascii=False) + "\n</out>", encoding="utf-8")
        return str(f)

    def test_what_the_owner_wrote_is_compared_with_what_is_recorded(self):
        self.there("UserPromptSubmit", prompt=wake("one", "cmsg_AAAAm1"))
        now = "2099-01-01T00:00:00Z"
        f = self.chat_file(("cmsg_AAAAm1", now, "user", "one"), ("cmsg_AAAAm2", now, "user", "גם את זה, בבקשה: \"לתקן\" את השער"), ("cmsg_AAAAm3", now, "agent", "I did it"),
                           ("cmsg_BBBBm4", now, "user", "of another project"), ("cmsg_AAAAm0", "2001-01-01T00:00:00Z", "user", "from before"), ("cmsg_AAAAm6", now, "user", ""))
        far = {"env": self.far, "cwd": self.away}
        r = self.mp("compare", f, **far)
        self.assertEqual((r["owner_messages_read"], r["were_recorded"], len(r["were_missing"])), (3, 1, 2))
        self.assertIn(("גם את זה, בבקשה: \"לתקן\" את השער", "reported", A), self.db("select text, source, session from requests"))
        self.assertIn("את השער", self.there("Stop")["reason"], "who found it answers for it")
        self.assertEqual(self.mp("compare", f, **far)["were_missing"], [])
        self.assertIn("nothing was compared", self.mp("compare", self.chat_file(name="none.json"), **far)["warning"])
        self.no("compare", str(self.tmp / "no-such-file"), says="refused", **far)

    def test_the_comparison_brings_the_words_of_an_opening_that_was_missing(self):
        self.there("UserPromptSubmit", prompt=self.opened("cmsg_AAAAm1"))
        r = self.mp("compare", self.chat_file(("cmsg_AAAAm1", "2099-01-01T00:00:00Z", "user", "buy a paint brush")), env=self.far, cwd=self.away)
        self.assertEqual([m["id"] for m in r["were_missing"]], ["R-001"])
        self.assertEqual(self.db("select text, source from requests where id = 'R-001'"), [("buy a paint brush", "reported")])

    def test_a_long_chat_goes_in_portions(self):
        self.there("UserPromptSubmit", prompt=wake("one", "cmsg_AAAAm1"))
        rows = [(f"cmsg_AAAAx{i}", "2099-01-01T00:00:00Z", "user", f"thing {i} " + "ארוך " * 300) for i in range(60)]
        r = self.run_mp("compare", self.chat_file(*rows), env=self.far, cwd=self.away)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertGreater(len(r.stdout.splitlines()), 1)
        self.assertEqual(self.db("select count(*) from requests where source = 'reported'"), [(60,)])

    def test_the_comparison_is_asked_for_once_a_day_and_its_absence_is_shown(self):
        self.assertNotIn("compared", said(self.there("UserPromptSubmit", prompt=wake("one", "cmsg_AAAAm1"))))
        c = sqlite3.connect(self.root / ".watchpost" / "db.sqlite")
        with c:
            c.execute("update plan_meta set value = ? where key = 'rules_since'", (ago(days=3),))
        c.close()
        self.assertIn("compare FILE", said(self.there("UserPromptSubmit", prompt=wake("two", "cmsg_AAAAm2"))))
        self.assertNotIn("compare FILE", said(self.there("UserPromptSubmit", prompt=wake("three", "cmsg_AAAAm3"))))
        self.assertIn("were not compared", self.mp("today"))
        self.mp("compare", self.chat_file(("cmsg_AAAAm1", "2099-01-01T00:00:00Z", "user", "one")), env=self.far, cwd=self.away)
        self.assertNotIn("were not compared", self.mp("today"))

    def test_the_conversations_on_this_computer_are_compared_without_a_file(self):
        home = self.tmp / "user"
        f = home / ".claude" / "projects" / "some-other-folder" / "x.jsonl"
        f.parent.mkdir(parents=True)
        f.write_text(json.dumps({"type": "user", "message": {"content": wake("said in a folder of another project", "cmsg_AAAAm7")}}) + "\n", encoding="utf-8")
        r = self.mp("compare", "--by", A, env={"HOME": str(home), "USERPROFILE": str(home)})
        self.assertEqual([m["text"] for m in r["were_missing"]], ["said in a folder of another project"])


for name in dir(test_plan.Elsewhere):  # its helpers are used here, its tests run in their own file
    if name.startswith("test_"):
        setattr(Chat, name, None)

if __name__ == "__main__":
    unittest.main()
