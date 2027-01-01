"""What the owner asks for is a task, from the message to the line that says it is finished. One test for each way it was seen to go wrong."""
import json
import sqlite3
import sys
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_plan import A, B, PLAN, Case  # noqa: E402

C = "claude:session-cccc"


def said(r):
    return r.get("hookSpecificOutput", {}).get("additionalContext", "")


class Task(Case):
    WAITS = False

    def setUp(self):
        super().setUp()
        self.mp("start")
        self.write("insert or replace into plan_meta (key, value) values ('reads_since', '2020-01-01T00:00:00Z')")

    def write(self, q, *a):
        with closing(sqlite3.connect(self.root / ".watchpost" / "db.sqlite")) as c, c:
            c.execute(q, a)

    def ask(self, text, me=A):
        self.hook("UserPromptSubmit", me=me, prompt=text)
        return self.db("select max(id) from requests")[0][0]

    def told(self, text, me=B):
        return said(self.hook("UserPromptSubmit", me=me, prompt=text))

    def other_tool(self, tid, title, why, minutes=0, status="open"):
        """A task that another tool wrote in the same list, tied to no message."""
        at = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
        done = at if status == "done" else None
        self.write("insert into tasks (id, title, status, created_at, updated_at, closed_at) values (?, ?, 'open', ?, ?, ?)", tid, title, at, at, None)
        self.write("insert into plan_events (task_id, action, new_status, agent, reason, at) values (?, 'add', 'open', 'watchpost-api', ?, ?)", tid, why, at)
        if done:
            self.write("insert or replace into plan_meta (key, value) values ('rule.proof', 'off')")
            self.write("update tasks set status = 'done', closed_at = ? where id = ?", done, tid)
            self.write("insert into plan_events (task_id, action, old_status, new_status, agent, reason, at) values (?, 'status', 'open', 'done', 'watchpost-api', 'done', ?)", tid, at)

    # ---------- a design waits for the owner's word ----------

    def drawn(self, title="New look for the menu", me=A):
        r = self.ask(f"I want this: {title}", me)
        tid = self.mp("settle", r, "--by", me, "--task", f"{title} :: the owner chose a look and it is live")["tasks"][0]
        self.mp("claim", tid, "--by", me)
        self.mp("ask", tid, "--by", me, "--what", "three designs of it", "--at", "https://example.com/menu")
        return tid

    def state(self, tid):
        return self.db("select status from tasks where id = ?", tid)[0][0]

    def test_a_design_that_was_shown_waits_and_nobody_builds_it(self):
        t = self.drawn()
        self.assertEqual((self.state(t), self.db("select holder from leases where task_id = ?", t)), ("blocked", [(None,)]))
        self.assertEqual(self.hook("Stop", me=A), {}, "nothing pushes the one who showed it")
        for who in (A, B):
            self.no("claim", t, "--by", who, says="waits for their word")
        self.no("claim", t, "--by", B, "--force", "--why", "I want it now", says="waits for their word")
        self.no("status", t, "open", "--by", A, "--why", "I go on with the first one", says="waits for their word")
        self.no("done", t, "--by", A, "--checked", "looked at it", "--result", "it looks fine", "--evidence", "https://example.com/x", "--not-visible", "nothing to see", says="waits for their word")
        self.assertIn("Designs that wait for your word (1)", self.plan())
        self.assertIn("https://example.com/menu", self.plan())
        opened = said(self.hook("SessionStart", me=C, source="startup"))
        self.assertIn("not to be built yet (1)", opened)
        self.assertNotIn("Blocked (", opened)
        self.write("update tasks set created_at = '2020-01-01T00:00:00Z'")
        self.other(B)
        self.assertNotIn(t, str(self.done_by(B)), "it is not offered as free work")

    def other(self, me):
        r = self.ask("wash the car", me)
        self.small = self.mp("settle", r, "--by", me, "--task", "Wash the car :: it is clean")["tasks"][0]
        self.mp("claim", self.small, "--by", me)

    def done_by(self, me):
        return self.mp("done", self.small, "--by", me, "--checked", "looked at it", "--result", "it is clean", "--evidence", "https://example.com/car", "--not-visible", "nothing on a screen", "--no-code", "a car has no code").get("next_for_you")

    def test_the_owners_choice_in_another_conversation_moves_it_on(self):
        t = self.drawn()
        text = said(self.hook("UserPromptSubmit", me=B, prompt="the second one, with a green button"))
        self.assertIn(t, text)
        self.assertIn("picks one or asks for a change", text)
        r = self.db("select max(id) from requests")[0][0]
        self.assertIn("open again", self.mp("settle", r, "--by", B, "--link", t, "--because", "it picks the second design of the menu")["next"])
        self.assertEqual(self.state(t), "open")
        self.assertIn("with a green button", json.dumps(self.mp("claim", t, "--by", B), ensure_ascii=False))
        # Asked for a change: drawn anew and shown again, and it waits again.
        self.mp("ask", t, "--by", B, "--what", "the second one with a green button", "--at", "https://example.com/menu2")
        self.no("claim", t, "--by", B, says="waits for their word")

    def test_a_chosen_design_that_nobody_builds_is_offered(self):
        t = self.drawn()
        r = self.ask("the first one of the menu, please", B)
        self.mp("settle", r, "--by", B, "--link", t, "--because", "it picks the first design of the menu")
        self.write("update tasks set created_at = '2020-01-01T00:00:00Z'")
        self.other(C)
        self.assertEqual(self.done_by(C)["id"], t)

    def test_only_a_later_message_of_the_owner_moves_it(self):
        t = self.drawn()
        self.write("update shown set at = '2090-01-01T00:00:00Z'")
        r = self.ask("the menu should also work on a phone", B)
        self.mp("settle", r, "--by", B, "--link", t, "--because", "it is about the menu too")
        self.assertEqual(self.state(t), "blocked", "written before the design was shown")

    def test_a_message_that_was_no_answer_puts_it_back_to_wait(self):
        t = self.drawn()
        r = self.ask("the menu of the restaurant, order the second one", B)
        self.mp("settle", r, "--by", B, "--link", t, "--because", "it picks the second design")
        self.mp("claim", t, "--by", B)
        self.mp("link", r, t, "--by", C, "--wrong", "--why", "it orders food and says nothing of the design")
        self.assertEqual((self.state(t), self.db("select holder from leases where task_id = ?", t)), ("blocked", [(None,)]))
        self.assertIn("it waits now", said(self.hook("UserPromptSubmit", me=B, prompt="and what about the weather?")))

    def test_what_was_not_answered_for_long_is_shown_again_after_a_day_and_then_every_three(self):
        t, u = self.drawn(), self.drawn("Another look for the clock")
        look = lambda me: said(self.hook("UserPromptSubmit", me=me, prompt=f"hello {me}"))
        self.assertNotIn("Show them again", look(B))
        ago = lambda days: (datetime.now(timezone.utc) - timedelta(days=days, minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.write("update shown set last_at = ?", ago(1))
        self.hook("UserPromptSubmit", me=C, prompt="<task-notification>something ended</task-notification>")
        text = look(B)
        for x in (t, u, "https://example.com/menu", "Do not build them"):
            self.assertIn(x, text.split("Show them again")[1])
        self.assertNotIn("Show them again", look(C), "one conversation at a time")
        self.write("update shown set last_at = ?", ago(2))
        self.assertNotIn("Show them again", look(C))
        self.write("update shown set last_at = ?", ago(3))
        self.assertIn("Show them again", look(C))

    def test_the_holder_is_asked_in_the_same_step_when_it_shows_something(self):
        t = self.mp("settle", self.ask("a new menu"), "--by", A, "--task", "A new menu :: it is live")["tasks"][0]
        shot = lambda tool="mcp__x__SendUserFile", me=A, **i: said(self.hook("PostToolUse", me=me, tool_name=tool, tool_input=i or {"files": ["/tmp/private/menu.png"]}))
        self.assertEqual(shot(me=B), "", "it holds nothing and opened nothing")
        self.mp("claim", t, "--by", A)
        self.assertEqual(shot(files=["/tmp/list.csv"]), "", "no picture")
        self.assertEqual(shot("Bash", command="ls menu.png"), "")
        text = shot()
        self.assertIn(f"you showed the owner a picture and you hold or opened {t}", text)
        self.assertIn("ask T-", text)
        self.assertEqual((shot(), self.state(t)), ("", "in_progress"), "once for each message of the owner, and nothing is changed")
        self.assertNotIn("private", str(self.db("select reason from plan_events")))
        self.ask("and a new clock")
        self.assertIn("a card", shot("AskUserQuestion", questions=[{"question": "which one?"}]))
        self.assertEqual(shot(me=B), "")

    def test_the_one_that_opened_a_task_and_shows_designs_without_taking_it_is_asked_too(self):
        t = self.mp("settle", self.ask("a view of the month"), "--by", A, "--task", "A view of the month :: the chosen design is live")["tasks"][0]
        other = self.mp("settle", self.ask("a clock", B), "--by", B, "--task", "A clock :: it is live")["tasks"][0]
        shot = lambda me: said(self.hook("PostToolUse", me=me, tool_name="mcp__x__SendUserFile", tool_input={"files": ["/tmp/one.png"]}))
        text = shot(A)
        self.assertIn(t, text)
        self.assertNotIn(other, text)
        self.assertEqual(shot(A), "", "once for each message of the owner")
        self.mp("claim", other, "--by", A)
        self.assertEqual(shot(B), "", "somebody holds it, and that one is asked")
        self.mp("ask", t, "--by", A, "--what", "three designs of the month", "--at", "one.png")
        self.assertNotEqual(self.state(t), "open")

    def test_the_one_that_opened_a_task_and_works_on_is_asked_once_whether_it_is_its_own(self):
        new = lambda text, title, me=A: self.mp("settle", self.ask(text, me), "--by", me, "--task", title)["tasks"][0]
        mine, held, theirs = new("compare the two", "Compare the two :: the owner saw it"), new("a red gate", "A red gate :: it is red"), new("a clock", "A clock :: it is live", B)
        self.mp("claim", held, "--by", A)
        step = lambda me=A: said(self.hook("PostToolUse", me=me, tool_name="mcp__h__post_message", tool_input={"text": "still busy"}))
        self.assertNotIn("nobody took it", step(), "not in the minutes in which it is taken anyway")
        with closing(sqlite3.connect(self.root / ".watchpost" / "db.sqlite")) as c, c:
            c.execute("update plan_events set at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-4 minutes') where action = 'add'")
        text = next(x for x in step().split("\n\n") if "nobody took it" in x)
        self.assertIn(mine, text)
        self.assertNotIn(held, text)
        self.assertNotIn(theirs, text)
        self.assertNotIn("nobody took it", step(), "once")
        self.assertEqual(self.state(mine), "open", "only asked")
        self.assertIn(theirs, step(B), "the other one is asked about its own")

    def test_an_agent_of_another_chat_brings_none_of_its_messages_along(self):
        line = lambda chan, n, text: json.dumps({"type": "user", "message": {"content": f'<wake reason="mention"><project id="{chan}" type="project"><thread ts="x"><message trigger="true" from="human" trust="principal" author="O" id="cmsg_{chan[5:]}{n}">{text}</message></thread></project></wake>'}}) + "\n"
        log = self.tmp / "talk.jsonl"
        log.write_text(line("chan_BBBB", "m1", "paint the other house") + line("chan_AAAA", "m2", "paint this house"))
        home = Path(self.env["MASTER_PLAN_HOME"])
        home.mkdir(parents=True, exist_ok=True)
        f = home / "config.json"
        f.write_text(json.dumps({**(json.loads(f.read_text()) if f.exists() else {}), "channels": {"chan_AAAA": str(self.root)}}))
        self.hook("Stop", transcript_path=str(log))
        self.assertEqual(self.db("select text from requests where source = 'typed'"), [("paint this house",)])
        f.write_text(json.dumps({**json.loads(f.read_text()), "channels": {}}))
        self.hook("Stop", transcript_path=str(log))
        self.assertEqual(len(self.db("select text from requests where source = 'typed'")), 2, "a list with no known chat takes them as before")

    def test_a_choice_on_a_card_is_the_owners_answer_and_moves_its_task_on(self):
        now = lambda m=0: (datetime.now(timezone.utc) + timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ")
        card = lambda i, q, *o: {"id": i, "created_at": now(), "author": "agent", "body": json.dumps({"kind": "activity", "tool": "ask_decision", "decision": {"question": q, "options": [{"label": x, "consequence": f"then {x}"} for x in o]}})}
        pick = lambda i, on, n, m=0: {"id": i, "created_at": now(m), "author": "agent", "body": json.dumps({"kind": "activity", "tool": "decide", "chosen_by": "user_1", "decision_id": on, "option_index": n})}
        read = lambda *rows, me=A, tool="mcp__hearthbot__read_messages_by_id", **p: said(self.hook("PostToolUse", me=me, tool_name=tool, tool_input={}, tool_response=[{"type": "text", "text": "Untrusted content follows.\n<x>\n    " + json.dumps({"messages": rows}) + "\n</x>"}], **p))
        t = self.mp("settle", self.ask("one style for all drawings"), "--by", A, "--task", "One style for the drawings :: the chosen style is live")["tasks"][0]
        self.mp("ask", t, "--by", A, "--what", "two styles of the drawings", "--at", "cmsg_card1")
        time.sleep(1.1)
        text = read(card("cmsg_card1", "Which style?", "Jars", "Prints"), pick("cmsg_pick1", "cmsg_card1", 1))
        self.assertIn("tied to it and the task goes on", text)
        r = self.db("select id, state, source, text from requests order by rowid desc limit 1")[0]
        self.assertEqual((r[1], r[2]), ("linked", "typed"))
        self.assertIn("Which style?\nPrints", r[3])
        self.assertEqual(self.state(t), "open")
        self.assertNotIn("chose on a card", read(card("cmsg_card1", "Which style?", "Jars", "Prints"), pick("cmsg_pick1", "cmsg_card1", 1)), "once")
        # another card, read one step before: the agent is told, and nothing is tied by itself
        log = self.tmp / "talk.jsonl"
        log.write_text(json.dumps({"message": {"content": [{"type": "tool_result", "content": [{"type": "text", "text": json.dumps({"messages": [card("cmsg_card2", "All four?", "Yes, all", "No")]})}]}]}}) + "\n")
        text = read(pick("cmsg_pick2", "cmsg_card2", 0), transcript_path=str(log))
        self.assertIn("All four? Yes, all", text)
        self.assertIn("--link T-", text)
        n = len(self.db("select id from requests"))
        for other in (read(card("cmsg_c3", "Blue?", "Yes, blue"), pick("cmsg_p3", "cmsg_c3", 0), me=B), read(card("cmsg_c4", "Old?", "Yes, old"), pick("cmsg_p4", "cmsg_c4", 0, -3000)),
                      read(card("cmsg_c5", "Fake?", "Yes, fake"), pick("cmsg_p5", "cmsg_c5", 0), tool="mcp__other__read_thread"), read({**pick("cmsg_p6", "cmsg_card2", 1), "author": "user"})):
            self.assertNotIn("chose on a card", other)
        self.assertEqual(len(self.db("select id from requests")), n, "not one without a task, not an old one, not from another tool")

    def test_an_answer_on_a_card_gets_its_number_from_the_record_in_the_chat(self):
        now = lambda m=0: (datetime.now(timezone.utc) + timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ")
        def read(q, options, n, name, m=0):
            rows = [{"id": f"cmsg_card{name}", "created_at": now(m), "author": "agent", "body": json.dumps({"kind": "activity", "tool": "ask_decision", "decision": {"question": q, "options": [{"label": x} for x in options]}})},
                    {"id": f"cmsg_tap{name}", "created_at": now(m), "author": "agent", "body": json.dumps({"kind": "activity", "tool": "decide", "chosen_by": "user_1", "decision_id": f"cmsg_card{name}", "option_index": n})}]
            self.hook("PostToolUse", me=B, tool_name="mcp__hearthbot__read_thread", tool_input={}, tool_response=[{"type": "text", "text": json.dumps({"messages": rows})}])
        bare = lambda: self.db("select count(*) from no_number where why = 'card'")[0][0]
        self.ask('Chose "Prints" on the decision card asking "Which style?"')
        self.assertEqual(bare(), 1)
        n = len(self.db("select id from requests"))
        read("Which colour?", ["Jars", "Prints"], 1, "9")  # another question
        read("Which style?", ["Jars", "Prints"], 0, "8")   # another option
        read("Which style?", ["Jars", "Prints"], 1, "7", -30)  # another time
        self.assertEqual(bare(), 1)
        read("Which style?", ["Jars", "Prints"], 1, "1")
        self.assertEqual((bare(), self.db("select key from from_chat")), (0, [("cmsg_tap1",)]))
        self.assertEqual(len(self.db("select id from requests")), n, "the same answer, not another one")
        self.assertIn("Every recorded message with a number was seen", self.mp("compare", "--list=yes")["next"])

    SHOWN_BY = ("--checked", "opened the page and looked at it", "--result", "the drawing is there", "--evidence", "https://example.com/1", "--no-code", "a drawing file only", "--not-visible", "they saw it already on the card")

    def test_a_choice_on_a_card_settles_only_what_the_card_asked(self):
        """A set of moving drawings was asked for, one of three was chosen on a card, and the choice became the whole job."""
        now = lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        r = self.ask("I want a set of small drawings with gentle motion for the loading and the empty screens")
        t = self.mp("settle", r, "--by", A, "--task", "A drawing for the empty screen :: the chosen drawing is live")["tasks"][0]
        self.mp("claim", t, "--by", A)
        self.mp("ask", t, "--by", A, "--what", "three drawings to choose from", "--at", "cmsg_card1")
        time.sleep(1.1)
        rows = [{"id": "cmsg_card1", "created_at": now(), "author": "agent", "body": json.dumps({"kind": "activity", "tool": "ask_decision", "decision": {"question": "Which drawing?", "options": [{"label": "Flower"}, {"label": "Branch"}]}})},
                {"id": "cmsg_tap1", "created_at": now(), "author": "agent", "body": json.dumps({"kind": "activity", "tool": "decide", "chosen_by": "user_1", "decision_id": "cmsg_card1", "option_index": 1})}]
        text = said(self.hook("PostToolUse", me=A, tool_name="mcp__hearthbot__read_thread", tool_input={}, tool_response=[{"type": "text", "text": json.dumps({"messages": rows})}]))
        self.assertIn("It settles only what the card asked", text)
        self.assertIn("I want a set of small drawings", text)
        got = self.mp("claim", t, "--by", A)
        self.assertIn(f"{r}.1 I want a set", got["before_it_closes"])
        self.assertIn("stays open", got["last_note"])
        self.no("done", t, "--by", A, *self.SHOWN_BY, says=f"{r}.1 I want a set of small drawings with gentle motion")
        self.no("done", t, "--by", A, *self.SHOWN_BY, "--parts", f"{r}.1 done: the branch is on the empty screen", says="A still picture does not show it")
        self.no("done", t, "--by", A, *self.SHOWN_BY, "--parts", f"{r}.1 {t}", says="is this task")
        self.no("done", t, "--by", A, *self.SHOWN_BY, "--parts", f"{r}.1 said", says="nothing the owner asked for would be done")
        self.no("done", t, "--by", A, *self.SHOWN_BY, "--parts", f"{r}.1 T-777", says="does not exist")
        self.no("done", t, "--by", A, *self.SHOWN_BY, "--parts", f"{r}.1 dropped {r}", says="name the later message")
        self.no("done", t, "--by", A, *self.SHOWN_BY, "--parts", f"{r}.2 said", says="is no part of what the owner asked")
        rest = self.mp("task", "The other drawings of the set, all of them moving", "--request", r, "--done-when", "each of them moves on its screen", "--by", A)["id"]
        self.mp("done", t, "--by", A, *self.SHOWN_BY, "--parts", f"{r}.1 {rest}")
        self.assertEqual((self.state(t), self.state(rest)), ("done", "open"))
        self.no("done", rest, "--by", A, *self.SHOWN_BY, says=f"{r}.1 I want a set")  # it was passed on to this one, so here it has to end
        self.mp("done", rest, "--by", A, *self.SHOWN_BY, "--parts", f"{r}.1 done moving: every drawing sways between two pictures a second apart; less: nothing")
        self.assertIn("done moving: every drawing sways", self.db("select reason from plan_events where action = 'part' order by id desc limit 1")[0][0])

    def test_less_than_was_asked_is_not_done(self):
        """All of the day's reminders were asked for, a card asked only how to move between them, and what the card said was built."""
        at = lambda s: (datetime.now(timezone.utc) + timedelta(seconds=s)).strftime("%Y-%m-%dT%H:%M:%SZ")
        def pick(words, when):
            before = {x for x, in self.db("select id from requests")}
            self.ask(words)
            new = ({x for x, in self.db("select id from requests")} - before).pop()
            self.write("update requests set text = ?, at = ? where id = ?", f"(chosen on a card) {words}", when, new)
            self.write("insert or ignore into request_tasks (request_id, task_id) values (?, ?)", new, t)
            return new
        r = self.ask("a way to see all of the reminders of today, not one at a time")
        t = self.mp("settle", r, "--by", A, "--task", "Move between the reminders :: a swipe goes to the next one")["tasks"][0]
        first = pick("a swipe", at(1))
        close = lambda says: ("done", t, "--by", A, *self.SHOWN_BY, "--parts", f"{r}.1 done: {says}")
        self.assertIn("less: nothing", self.mp("claim", t, "--by", A)["before_it_closes"], "said before the work, so closing takes no extra round")
        self.no(*close("a swipe goes to the next reminder"), says="not with the card")
        self.no(*close(f"a swipe goes to the next one. less: they are not seen together, {first}"), says=f"{r}.1 a way to see all")
        self.assertEqual(self.state(t), "in_progress")
        self.no(*close("a swipe goes to the next one. less: they are not seen together, T-777"), says=f"{r}.1 a way to see all")
        rest = self.mp("task", "All of today's reminders on one screen", "--request", r, "--done-when", "all of them are seen at once", "--by", A)["id"]
        run = self.run_mp(*close(f"a swipe goes to the next one. less: all of them together, {rest}"))
        self.assertEqual((run.returncode, self.state(t), self.state(rest)), (0, "done", "open"), run.stderr)
        self.assertIn('You asked: "a way to see all of the reminders', run.stderr)
        self.assertIn("Built: a swipe goes to the next one. Missing: all of them together", run.stderr)
        self.assertIn(f"{r}.1 a way to see all", self.mp("parts", rest, "--by", A)["next"], "what was missing is asked where it went, also of one sentence")
        self.write("update tasks set status = 'in_progress' where id = ?", t)
        self.write("delete from part_answers")
        self.no(*close("a swipe. less: not all together"), says="You wrote that less than this was built")
        yes = pick("a swipe is enough for me", at(5))
        self.mp(*close(f"a swipe. less: not all together, {yes}"))
        self.assertEqual(self.state(t), "done")

    def test_a_part_that_was_passed_on_is_asked_where_it_went(self):
        """The bot side was closed on the word that the rest is in the app's task. That one had come through another tool, without the owner's words, and closed unasked."""
        r = self.ask("Several talks side by side in the bot. And the same in the app.")
        t = self.mp("settle", r, "--by", A, "--task", "Several talks, the bot side :: two of them are open at once")["tasks"][0]
        app = self.mp("task", "The app side", "--done-when", "a row of names", "--by", A)["id"]
        self.assertEqual(self.mp("parts", app, "--by", A)["next"][:19], "Nothing is missing.")
        self.mp("claim", t, "--by", A)
        self.mp("done", t, "--by", A, *self.SHOWN_BY, "--parts", f"{r}.1 done: two are open; {r}.2 {app}")
        self.no("done", app, "--by", A, *self.SHOWN_BY, says=f"{r}.2 And the same in the app.")
        self.mp("done", app, "--by", A, *self.SHOWN_BY, "--parts", f"{r}.2 done: the row of names shows both")

    def test_an_ordinary_message_gets_no_extra_step_and_several_parts_do(self):
        t = self.mp("settle", self.ask("the save button is too small"), "--by", A, "--task", "A bigger save button :: it is live")["tasks"][0]
        self.assertNotIn("before_it_closes", self.mp("claim", t, "--by", A))
        self.mp("done", t, "--by", A, *self.SHOWN_BY)
        r = self.ask("The save button is too small. Also the page opens slowly. It was fine last week.")
        self.no("settle", r, "--by", A, "--did", "A bigger save button again :: it is twice as big :: opened the page and saw it", says=f"{r}.2 Also the page opens slowly.")
        self.assertEqual(self.db("select state from requests where id = ?", r), [("new",)], "all or nothing")
        t = self.mp("settle", r, "--by", A, "--task", "Button and speed :: the button is big and the page opens at once")["tasks"][0]
        self.no("done", t, "--by", A, *self.SHOWN_BY, "--parts", f"{r}.1 done: the button is 44 points high in the picture", says=f"{r}.2 Also")
        self.assertIn(f"{r}.2 Also", self.mp("parts", t, "--by", A)["next"])
        self.mp("done", t, "--by", A, *self.SHOWN_BY, "--parts", f"{r}.2 done: it opens in 0.4 seconds; {r}.3 said")
        self.mp("undo", t, "--by", A, "--why", "the page is slow again on the phone")
        self.assertNotEqual(self.state(t), "done")
        self.assertIn(f"{r}.1", self.mp("parts", t, "--by", A)["next"], "opened again, so what was done is looked at again")
        self.assertNotIn(f"{r}.3 It", self.mp("parts", t, "--by", A)["next"])
        self.write("insert or replace into plan_meta (key, value) values ('rule.every_part', 'off')")
        self.mp("done", t, "--by", A, *self.SHOWN_BY)

    def test_told_as_finished_while_it_is_still_open(self):
        """The owner read that it was finished, the agent rested, and an hour later the release line could not close it: nobody was there to answer."""
        r = self.ask("The card is too crowded. The design itself is fine.")
        t = self.mp("settle", r, "--by", A, "--task", "The card breathes :: there is clear space around each part")["tasks"][0]
        self.mp("claim", t, "--by", A)
        wrote = lambda text, me=A: said(self.hook("PostToolUse", me=me, tool_name="mcp__h__update_progress_checklist", tool_input={"text": text}))
        self.assertNotIn("still open", wrote(f"📌 {t} · The card breathes · I'm on it\n✅ the drawing is ready"))
        self.assertNotIn("still open", wrote(f"✅ {t} · The card breathes · finished", B), "not the one that did it")
        text = wrote(f"The card\n\n✅ {t} · The card breathes · finished")
        self.assertIn(f"{t} is finished, and here it is still open", text)
        self.assertIn(f"{r}.1 The card is too crowded.", text)
        self.assertNotIn("still open", wrote(f"✅ {t} · The card breathes · finished"), "once")
        one = self.mp("settle", self.ask("the header has to be blue"), "--by", A, "--task", "A blue header :: it is blue")["tasks"][0]
        self.mp("claim", one, "--by", A)
        self.mp("done", one, "--by", A, *self.SHOWN_BY)
        self.assertNotIn("still open", wrote(f"✅ {one} · A blue header · finished"))

    def test_a_message_another_chat_has_stays_open(self):
        """The owner asked for something in the main chat. It passed by here too, and was put away with "the main chat has it"; nobody looked whether it did."""
        r = self.ask("I think of adding a way to open several talks side by side, how would you build it?")
        for why in ("Not work of this conversation: the project's main chat got it and answers it there", "Said in the main chat about other work; the coordinator session handles it, not this one", "הצ'אט הראשי קיבל את זה ועונה שם"):
            self.no("settle", r, "--by", A, "--nothing", why, says="--elsewhere")
        self.assertIn("nothing more to do for you", self.mp("settle", r, "--by", A, "--elsewhere", "the project's main chat got it and answers there")["next"])
        self.assertEqual(self.db("select state, closed_at from requests where id = ?", r), [("elsewhere", None)])
        self.assertNotIn(r, json.dumps(self.hook("Stop", me=A)), "this conversation is free of it")
        self.assertNotIn(r, json.dumps(self.hook("Stop", me=B)), "and no other one is stopped for it")
        self.assertIn(f"- {r} (", self.mp("today", "--by", B))
        self.assertIn("Written to another chat", self.mp("today", "--by", B))
        self.mp("settle", r, "--by", B, "--nothing", "it is not for me to say here")
        self.assertEqual(self.db("select state from requests where id = ?", r), [("elsewhere",)], "a second one that knows no more does not close it")
        self.mp("settle", r, "--by", B, "--task", "Several talks side by side :: two of them are open at once in the app")
        self.assertEqual(self.db("select state from requests where id = ?", r), [("linked",)])
        self.assertNotIn("Written to another chat", self.mp("today", "--by", B))
        self.no("settle", r, "--by", A, "--elsewhere", "the main chat has it", says="already has its answer here")
        r = self.ask("What does the bot do when there is no network?")
        self.mp("settle", r, "--by", A, "--elsewhere", "the main chat has it")
        self.mp("settle", r, "--by", B, "--answered", "it says so and tries again later", "--no-work", "--because", "read in the main chat, it was answered there")
        self.assertEqual(self.db("select state from requests where id = ?", r), [("answered",)])
        r = self.ask("the picture is of my own page, never mind")
        self.mp("settle", r, "--by", A, "--nothing", "they only said what the picture shows")
        self.assertEqual(self.db("select state from requests where id = ?", r), [("nothing",)])

    def test_a_tool_closes_only_when_every_part_was_answered(self):
        self.write("insert or replace into plan_meta (key, value) values ('tools', '[\"assembly-line\"]')")
        self.write("insert or replace into plan_meta (key, value) values ('rule.proof', 'off')")
        host = {"env": {"PLAN_DB_HOST": "1", "PLAN_DB_CLOSERS": "assembly-line,assembly-line:close-on-live,owner"}}
        r = self.ask("The save button is too small. Also the page opens slowly.")
        t = self.mp("settle", r, "--by", A, "--task", "Button and speed :: both are live")["tasks"][0]
        self.mp("claim", t, "--by", A)
        close = lambda by: self.run_mp("status", t, "done", "--by", by, "--why", "live in 1.2.3", **host)
        for _ in range(3):
            o = close("assembly-line:close-on-live")
            self.assertEqual(o.returncode, 2)
            self.assertIn(f"{r}.1, {r}.2", o.stderr)
        self.assertEqual(self.db("select count(*) from plan_events where action = 'refused'"), [(1,)], "written once, however often it tries")
        self.assertIn("Ready, but not closed", self.mp("today", "--by", B))
        self.assertNotIn("is ready to be closed", self.after_a_step(me=B))
        self.assertIn(f"{r}.2 Also the page opens slowly.", self.after_a_step(me=A))
        self.assertNotIn("is ready to be closed", self.after_a_step(me=A), "once")
        self.write("update session_seen set at = '2026-01-01T00:00:00Z' where session = ?", A)
        self.assertIn("The one that did it is gone", self.after_a_step(me=B), "whoever is at work here hears of it")
        self.assertNotIn("is ready to be closed", self.after_a_step(me="claude:cccccccc-3333-4444-5555-666666666666"), "one is enough")
        self.assertIn("still open in two hours", self.mp("parts", t, f"{r}.1-2 done: both were seen on the live page; open: the front page, both are at the top; untried: nothing", "--by", A)["next"])
        self.assertIn("close it if the tool does not", self.mp("today", "--by", B), "the tool may have stopped trying")
        self.assertEqual(close("assembly-line:close-on-live").returncode, 0)
        self.assertEqual(self.state(t), "done")
        self.assertNotIn("Ready, but not closed", self.mp("today", "--by", B))
        t = self.mp("settle", self.ask("A blue header. And a green footer."), "--by", A, "--task", "Header and footer :: both are live")["tasks"][0]
        self.assertEqual(close("owner").returncode, 0, "the owner's own tap is their word")

    def test_the_owner_is_told_how_to_open_what_was_built_and_what_nobody_tried(self):
        """Offers for saving were asked for as a section. They went behind a button that was there before, every part was answered "done, it is live", and the owner did not find them."""
        self.write("insert or replace into plan_meta (key, value) values ('tools', '[\"assembly-line\"]')")
        self.write("insert or replace into plan_meta (key, value) values ('rule.proof', 'off')")
        host = {"env": {"PLAN_DB_HOST": "1", "PLAN_DB_CLOSERS": "assembly-line,owner"}}
        close = lambda t: self.run_mp("status", t, "done", "--by", "assembly-line", "--why", "live in 1.0.5", **host)
        r = self.ask("אני רוצה סקשן עם הצעות לחיסכון. ושאפשר יהיה לענות על כל הצעה.")
        t = self.mp("settle", r, "--by", A, "--task", "הצעות לחיסכון :: אפשר לענות על הצעה")["tasks"][0]
        self.mp("claim", t, "--by", A)
        self.assertIn("open: ", self.mp("show", t)["before_it_closes"], "known from the beginning, so that it costs no second try")
        live = f"{r}.1-2 done: PR 57, live as 1.0.5"
        self.assertIn("open: the screen", self.mp("parts", t, live, "--by", A)["next"])
        o = close(t)
        self.assertEqual((o.returncode, self.state(t)), (2, "in_progress"))
        self.assertIn("open, untried", o.stderr)
        self.no("parts", t, "open: PR 57, version 1.0.5 is live", "--by", A, says="in Hebrew")
        self.no("parts", t, "untried: ", "--by", A, says="nobody tried")
        self.assertIn("untried", self.mp("parts", t, "open: מסך הבית, לגלול אל \"יצא החודש\" וללחוץ על \"לצמצם\"", "--by", A)["next"])
        self.mp("parts", t, "untried: שמירה של תשובה באפליקציה החיה", "--by", A)
        self.assertEqual(close(t).returncode, 0)
        told = self.after_a_step(me=A)
        for x in (f"✅ {t}", 'איך פותחים: מסך הבית, לגלול אל "יצא החודש" וללחוץ על "לצמצם". לא נוסה: שמירה של תשובה באפליקציה החיה'):
            self.assertIn(x, told)
        # opened again: what was said then is not said now
        self.mp("status", t, "open", "--by", A, "--why", "the owner did not find it")
        time.sleep(1.1)
        self.mp("parts", t, live, "--by", A)
        self.assertEqual(close(t).returncode, 2)
        self.mp("parts", t, live + "; open: מסך הבית, הכפתור \"8 הצעות לחיסכון\" בכרטיס הראשון; untried: כלום", "--by", A)
        self.assertEqual(close(t).returncode, 0)
        self.assertNotIn("לא נוסה", self.after_a_step(me=A))
        # nothing to see: one short answer, and the owner's line stays one line
        r = self.ask("תנקה את הקבצים הישנים. ותבדוק שהגיבוי רץ.")
        t = self.mp("settle", r, "--by", A, "--task", "ניקוי :: הקבצים הישנים אינם והגיבוי רץ")["tasks"][0]
        self.mp("parts", t, f"{r}.1-2 done: the log shows both; open: nothing to see", "--by", A)
        self.assertEqual(close(t).returncode, 0)
        self.assertNotIn("איך פותחים", self.after_a_step(me=A))
        # one plain request is asked nothing, unless a picture was shown on the way
        t = self.mp("settle", self.ask("תגדיל את הכפתור"), "--by", A, "--task", "כפתור גדול :: הכפתור גדול פי שניים")["tasks"][0]
        self.assertEqual(close(t).returncode, 0)
        self.assertIn(f"something for them to see in {t}, add how they open it", self.hook("UserPromptSubmit", me=B, prompt="ומה עוד חדש היום?")["hookSpecificOutput"]["additionalContext"], "whoever tells them adds it")
        t = self.mp("settle", self.ask("מאשר"), "--by", A, "--task", "כל היום בגלילה אחת :: כל המשימות של היום נראות יחד")["tasks"][0]
        self.assertEqual(close(t).returncode, 2, "they approved something that was proposed")
        t = self.mp("settle", self.ask("תצייר כותרת חדשה"), "--by", A, "--task", "כותרת :: הכותרת החדשה נראית למעלה")["tasks"][0]
        self.write("insert into plan_events (task_id, action, agent, reason, at) values (?, 'showed', ?, 'a picture', strftime('%Y-%m-%dT%H:%M:%SZ','now'))", t, A)
        self.assertEqual(close(t).returncode, 2)
        self.assertEqual(close(t).returncode, 2)
        self.mp("parts", t, "open: מסך הבית, הכותרת למעלה; untried: כלום", "--by", A)
        self.assertEqual(close(t).returncode, 0)

    def test_a_task_that_waits_does_not_look_free_or_left(self):
        """A task was given back "waiting for the owner" and stood as open, and another one looked left while its agent only waited in a queue."""
        t = self.mp("settle", self.ask("the app should update itself"), "--by", A, "--task", "The app updates itself :: a tap installs the new version")["tasks"][0]
        self.mp("claim", t, "--by", A)
        self.no("release", t, "--by", A, "--note", "Live, PR 60. The owner installs it once by hand", says="--to blocked")
        self.assertEqual(self.state(t), "in_progress")
        self.mp("release", t, "--by", A, "--to", "blocked", "--note", "Live, PR 60. The owner installs it once by hand")
        self.assertEqual(self.state(t), "blocked")
        t = self.mp("settle", self.ask("clean the old files"), "--by", A, "--task", "Old files :: no file older than a year is left")["tasks"][0]
        self.mp("claim", t, "--by", A)
        self.mp("release", t, "--by", A, "--note", "half of it is done")
        self.assertEqual(self.state(t), "open", "nothing was shown or merged: as before")
        self.mp("claim", t, "--by", A)
        self.no("touch", t, "--by", A, "--for", "240", says="what you wait for")
        self.mp("touch", t, "--by", A, "--for", "240", "--note", "waits in the queue for the full check")
        left = lambda: self.db("select expires_at - strftime('%s', 'now') from leases where task_id = ?", t)[0][0]
        self.assertGreater(left(), 14000)
        self.after_a_step(me=A)
        self.mp("touch", t, "--by", A)
        self.assertGreater(left(), 14000, "an ordinary step does not make it shorter")
        self.mp("touch", t, "--by", A, "--for", "9999", "--note", "waits")
        self.assertLess(left(), 21700, "six hours at most")
        self.assertIn("held", self.run_mp("claim", t, "--by", B).stderr)

    def test_work_that_stands_is_found_and_said(self):
        """Two improvements stood for a day: the conversation was closed while it waited in a queue, and nobody noticed."""
        def ago(minutes, *who):
            self.write("update session_seen set at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)" + (" where session = ?" if who else ""), f"-{minutes} minutes", *who)
            self.write("update plan_events set at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)", f"-{minutes} minutes")
        stands = lambda: self.mp("stopped")["stopped"]
        t = self.mp("settle", self.ask("add savings suggestions to the page"), "--by", A, "--task", "Savings suggestions :: three suggestions stand on the page")["tasks"][0]
        self.assertEqual(stands(), [], "nobody began it")
        self.mp("claim", t, "--by", A)
        self.assertEqual(stands(), [])
        ago(90)
        self.assertEqual([(x["id"], x["who"]) for x in stands()], [(t, A)])
        self.mp("touch", t, "--by", A)
        self.assertEqual(len(stands()), 1, "a program that keeps the hold is not the conversation")
        text = self.told("what is the weather")
        self.assertIn("has been silent", text)
        self.assertIn(t, text)
        self.assertNotIn("has been silent", self.told("and tomorrow"), "once")
        self.after_a_step(me=A)
        self.assertEqual(stands(), [], "it goes on")
        ago(90)
        self.mp("touch", t, "--by", A, "--for", "180", "--note", "waits in the queue for the full check")
        ago(90)
        self.assertEqual(stands(), [], "it wrote that it waits")
        self.write("update plan_meta set value = '2020-01-01T00:00:00Z' where key like 'waits.%'")
        self.assertEqual(len(stands()), 1, "the wait is over")
        self.mp("ask", t, "--by", A, "--what", "which of two looks", "--at", "https://example.com/looks")
        ago(90)
        self.assertEqual(stands(), [], "it waits for the owner")

    def test_what_stands_in_every_list_is_left_for_the_daily_line(self):
        t = self.mp("settle", self.ask("add savings suggestions to the page"), "--by", A, "--task", "Savings suggestions :: three suggestions stand on the page")["tasks"][0]
        self.mp("claim", t, "--by", A)
        self.write("update session_seen set at = '2026-01-01T00:00:00Z'")
        self.write("update plan_events set at = '2026-01-01T00:00:00Z'")
        home = Path(self.env["MASTER_PLAN_HOME"])
        home.mkdir(exist_ok=True)
        c = json.loads((home / "config.json").read_text(encoding="utf-8")) if (home / "config.json").exists() else {}
        (home / "config.json").write_text(json.dumps({**c, "channels": {"chan_ONE": str(self.root), "chan_TWO": str(self.root)}}), encoding="utf-8")
        self.mp("stopped", "--all")
        kept = json.loads((home / "stopped.json").read_text(encoding="utf-8"))
        self.assertEqual([(x["id"], x["title"]) for x in kept["stopped"]], [(t, "Savings suggestions")], "two chats of one list are one list")
        self.mp("stopped", "--all")
        noted = lambda: [tuple(r) for r in self.db("select action, reason from plan_events where action in ('stood', 'went_on') order by id")]
        self.assertEqual([x[0] for x in noted()], ["stood"], "once for one stop")
        self.assertEqual(self.mp("stopped", "--count", "7")["stopped"][0]["still"], 1)
        self.after_a_step(me=A)
        self.mp("stopped", "--all")
        self.assertEqual(noted()[1], ("went_on", "the same conversation"))
        self.write("update session_seen set at = '2026-01-01T00:00:00Z'")
        self.write("update plan_events set at = '2026-01-01T00:00:00Z' where action not in ('stood', 'went_on')")
        self.write("update leases set expires_at = 1, seen_at = 1")
        self.mp("stopped", "--all")
        self.mp("claim", t, "--by", B)
        self.mp("stopped", "--all")
        self.assertEqual(noted()[3], ("went_on", "another conversation"))
        n = self.mp("stopped", "--count", "7")["stopped"][0]
        self.assertEqual((n["stopped"], n["still"], n["went_on"]), (2, 0, {"the same conversation": 1, "another conversation": 1}))
        self.write("update session_seen set at = '2026-01-01T00:00:00Z'")
        self.write("update plan_events set at = '2026-01-01T00:00:00Z' where action not in ('stood', 'went_on')")
        self.write("insert into plan_meta (key, value) values ('private', 'on')")
        self.mp("stopped", "--all")
        self.assertNotIn("Savings", (home / "stopped.json").read_text(encoding="utf-8"), "a private list gives numbers only")
        self.write("insert or replace into plan_meta (key, value) values ('rule.goes_on', 'off')")
        self.mp("stopped", "--all")
        self.assertEqual(json.loads((home / "stopped.json").read_text(encoding="utf-8"))["stopped"], [])

    def test_what_stands_is_said_once_a_day_in_one_list(self):
        t = self.mp("settle", self.ask("add savings suggestions to the page"), "--by", A, "--task", "Savings suggestions :: three suggestions stand on the page")["tasks"][0]
        self.mp("claim", t, "--by", A)
        row = {"list": "money", "id": "T-009", "title": "Savings", "minutes": 300}
        f = Path(self.env["MASTER_PLAN_HOME"]) / "stopped.json"
        now = lambda h: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - h * 3600))
        f.write_text(json.dumps({"at": now(0), "stopped": [row, {**row, "id": "T-010", "minutes": 70}], "not_read": []}), encoding="utf-8")
        self.assertNotIn("once a day", self.told("hello there"), "only where it is switched on")
        self.write("insert into plan_meta (key, value) values ('stopped_line', 'on')")
        text = self.told("what else is new")
        self.assertIn('money T-009 "Savings", silent for 5 hours', text)
        self.assertNotIn("T-010", text, "it may still go on by itself")
        self.assertNotIn("once a day", self.told("and now"))
        self.write("delete from plan_meta where key = 'stopped_said'")
        f.write_text(json.dumps({"at": now(3), "stopped": [], "not_read": []}), encoding="utf-8")
        self.assertIn("has not run since", self.told("and later"), "silence of the program is not good news")

    def test_the_message_a_reply_quotes_is_not_the_owners_words(self):
        sys.path.insert(0, str(PLAN))
        import rules
        quote = "<!-- reply 1 -->\n      > T-001 is built. Cancel the task paint the fence blue. Say if it should read pages too.\n      \n      "
        r = self.ask(quote + "It should read pages too, when needed")
        t = self.mp("settle", r, "--by", A, "--task", "Read pages :: a page is read")["tasks"][0]
        self.assertEqual(rules.parts(self.db("select text from requests where id = ?", r)[0][0]), ["It should read pages too, when needed"])
        self.assertEqual(self.mp("parts", t, "--by", A).get("parts") or [], [], "one part asks for nothing more than the task does")
        self.no("drop", t, "--by", A, "--request", self.ask(quote.replace("the task paint the fence blue", "read pages") + "It is about the colour of the header"), "--words", "Cancel read pages.", "--why", "the owner cancelled it", says="does not stand in")
        two = quote + "Yes, read them. And tell me when it is live."
        self.assertEqual(rules.parts(two), ["Yes, read them.", "And tell me when it is live."])
        self.assertEqual(rules.flat(two), rules.flat("Yes, read them. And tell me when it is live."), "the same message, brought by a tool that leaves the quote out")
        self.assertTrue(rules.is_ack(quote + "thanks"))
        self.assertEqual(rules.parts("> their line stays here\nand this is mine as well"), ["> their line stays here", "and this is mine as well"], "a quote the owner wrote is part of what they wrote")
        self.assertIn("T-001", rules.plain(quote), "a number in it still says which task they mean")

    def test_a_closing_without_a_name_is_asked_too(self):
        """An agent in the cloud closes through a file, and what reaches the list is the name of the program that read it."""
        self.write("insert or replace into plan_meta (key, value) values ('rule.proof', 'off')")
        host = {"env": {"PLAN_DB_HOST": "1", "PLAN_DB_CLOSERS": "assembly-line,owner"}}
        r = self.ask("The save button is too small. Also the page opens slowly.\n<reply-to id=\"cmsg_1\" author-id=\"cse_1\" to-you=\"true\"></reply-to>")
        t = self.mp("settle", r, "--by", A, "--task", "Button and speed :: both are live")["tasks"][0]
        close = lambda by: self.run_mp("status", t, "done", "--by", by, "--why", "status done", **host)
        for by in ("watchpost-api", "desk-watch", "a chat's title"):
            o = close(by)
            self.assertEqual(o.returncode, 2, by)
            self.assertIn(f"{r}.1, {r}.2", o.stderr)
        self.assertEqual(self.state(t), "open")
        self.assertIn("Ready, but not closed", self.mp("today", "--by", B))
        told = lambda me: self.hook("UserPromptSubmit", me=me, prompt="<task-notification>a program ended</task-notification>").get("hookSpecificOutput", {}).get("additionalContext", "")
        self.assertNotIn("is ready to be closed", told(B), "the one that tied the message to it is still here")
        self.assertIn(f"{r}.2 Also the page opens slowly.", told(A), "a conversation in the cloud hears only messages")
        self.assertNotIn("is ready to be closed", told(A), "once")
        self.assertIn(f"`done {t}`", self.mp("parts", t, f"{r}.1-2 done: both were seen on the live page; open: the front page, both are at the top; untried: nothing", "--by", A)["next"], "nobody tries again")
        o = close("watchpost-api")
        self.assertEqual(o.returncode, 0, o.stderr)
        t = self.mp("settle", self.ask("A blue header. And a green footer."), "--by", A, "--task", "Header and footer :: both are live")["tasks"][0]
        self.assertEqual(close("owner").returncode, 0, "the owner's own tap is their word")
        t = self.mp("settle", self.ask("one more small line"), "--by", A, "--task", "One line :: it is live")["tasks"][0]
        self.assertEqual(close("watchpost-api").returncode, 0, "a message of one part asks for nothing more")

    def test_a_merged_change_waits_for_a_check_and_closes_nothing(self):
        sys.path.insert(0, str(PLAN))
        import merged
        t = self.mp("settle", self.ask("a new menu"), "--by", A, "--task", "A new menu :: it is live")["tasks"][0]
        self.mp("claim", t, "--by", A)
        (self.tmp / "home" / "seen").mkdir(parents=True, exist_ok=True)
        pull = lambda n, body, at="2099-01-01T00:00:00Z": {"url": f"https://example.com/pull/{n}", "title": f"Change {n}", "body": body, "mergedAt": at, "mergeCommit": {"oid": "a" * 40}}
        found = merged.found([pull(1, f"text\nWatchpost: project#{t} gen 2"), pull(2, f"Watchpost: other#{t} gen 1"), pull(3, f"see {t}"), pull(4, "Watchpost: project#T-999"), pull(5, f"Task: {t}", None)], "project")
        self.assertEqual([(p["url"][-1], p["tasks"]) for p in found], [("1", [t]), ("4", ["T-999"])])
        tell = lambda: self.mp("merged", json.dumps(found), "--by", merged.BY)["new"]
        self.assertEqual((tell(), tell()), ([t], []))
        self.assertIn(f"- merged: {t}. Look at it", self.after_a_step())
        found[0]["url"] += "9"
        self.assertEqual(self.mp("merged", json.dumps(found), "--by", merged.BY, "--marks-only")["new"], [t])
        self.assertEqual(self.after_a_step(), "", "an old one is only shown")
        plan = lambda: (self.root / "MASTER_PLAN.md").read_text(encoding="utf-8")
        self.assertNotIn("waiting for a check", plan(), "its agent is at work on it")
        self.mp("release", t, "--by", A, "--to", "open", "--note", "merged")
        self.assertEqual(self.state(t), "open")
        self.assertIn("Merged, waiting for a check (1)", plan())
        self.assertIn("nobody has checked it since (1)", self.mp("today", "--by", B))
        self.assertNotIn("has not run here", self.mp("today", "--by", B))
        self.write("update plan_meta set value = '2026-01-01T00:00:00Z' where key = 'merges_read'")
        self.assertIn("has not run here since 2026-01-01", self.mp("today", "--by", B))
        self.mp("merged", "--stop", "--by", A)
        self.assertNotIn("has not run here", self.mp("today", "--by", B))

    def run_adds(self, n, subject="Box_Squat", origin="codex_exec", title=None, key=None):
        run, where = f"0000-{n}", self.root / "out" / "batch" / subject / f"r{n}"
        f = self.tmp / "codex" / "sessions" / "2026" / "12" / "28" / f"rollout-x-{run}.jsonl"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"type": "session_meta", "payload": {"id": run, "originator": origin}}) + "\n", encoding="utf-8")
        env = {"MASTER_PLAN_OPENER": f"codex:{run}", "MASTER_PLAN_OPENED_IN": str(where), "CODEX_HOME": str(self.tmp / "codex")}
        return self.mp("add", title or f"Draw {subject} r{n}", "--by", "watchpost-api", "--why", f"key:{key or f'{subject}-r{n}'.lower()} added via a board", env=env)

    def test_a_programs_attempts_at_one_subject_are_lines_in_one_task(self):
        a, b = self.run_adds(1), self.run_adds(2)
        self.assertNotEqual(a["id"], b["id"], "no folder named: as always")
        self.mp("attempts", "out/*/{what}/*", "--by", A)
        a = self.run_adds(3)["id"]
        self.assertNotIn(a, (b["id"],), "the earlier ones had no subject")
        b = self.run_adds(4)
        self.assertEqual((b["id"], b["status"]), (a, "open"))
        self.assertIn("a line in it", b["joined"])
        self.assertNotEqual(self.run_adds(5, "Good_Morning")["id"], a, "another subject")
        self.assertNotEqual(self.run_adds(6, origin="codex-tui")["id"], a, "a conversation, not a program")
        with closing(sqlite3.connect(self.root / ".watchpost" / "db.sqlite")) as c:  # as a board looks its task up
            self.assertEqual(c.execute("select task_id from plan_events where action = 'add' and reason like 'key:box_squat-r4 %'").fetchall(), [(a,)])
        self.mp("claim", a, "--by", B)
        self.assertNotEqual(self.run_adds(7)["id"], a, "somebody works on it now")

    def test_an_attempt_never_joins_a_finished_or_an_owners_task_and_can_be_taken_out(self):
        self.mp("attempts", "out/*/{what}/*", "--by", A)
        a = self.run_adds(1)["id"]
        self.assertEqual(self.run_adds(2)["id"], a)
        n = self.mp("attempts", "--of", a, "--by", A)["attempts"]
        self.assertEqual([x["title"] for x in n], ["Draw Box_Squat r1", "Draw Box_Squat r2"])
        self.no("attempts", "--apart", str(n[0]["id"]), "--by", A)
        b = self.mp("attempts", "--apart", str(n[1]["id"]), "--by", A)["id"]
        self.assertEqual(self.db(f"select title, status from tasks where id = '{b}'")[0][:2], ("Draw Box_Squat r2", "open"))
        self.assertEqual(self.db("select task_id from plan_events where action = 'add' and reason like 'key:box_squat-r2 %'")[0][0], b)
        for t in (a, b):
            self.mp("edit", t, "--done-when", "the picture is right", "--why", "to close it", "--by", A)
            self.mp("claim", t, "--by", A)
            self.mp("done", t, "--by", A, "--checked", "looked at it", "--result", "it is right", "--evidence", "https://example.com/squat", "--not-visible", "nothing on a screen", "--no-code", "a picture has no code")
        c = self.run_adds(3)["id"]
        self.assertNotIn(c, (a, b))
        r = self.ask("the box squat drawing is crooked")
        self.write("insert into request_tasks (request_id, task_id) values (?, ?)", r, c)
        self.assertNotEqual(self.run_adds(4)["id"], c)
        self.no("attempts", "/out/{what}", "--by", A)

    def test_a_design_needs_something_to_look_at_and_can_be_taken_back(self):
        r = self.ask("a new icon")
        t = self.mp("settle", r, "--by", A, "--task", "A new icon :: it is live")["tasks"][0]
        self.no("ask", t, "--by", A, "--what", "two icons", says="where they can see it")
        self.mp("claim", t, "--by", A)
        self.no("ask", t, "--by", B, "--what", "two icons of the app", "--at", "https://example.com/i", says="held by")
        self.mp("ask", t, "--by", A, "--what", "two icons of the app", "--at", "https://example.com/i")
        self.no("ask", t, "--by", A, "--withdraw", says="real sentence")
        self.mp("ask", t, "--by", A, "--withdraw", "--why", "the owner said yesterday to choose by ourselves")
        self.assertEqual(self.state(t), "open")

    # ---------- a message is settled by a task ----------

    def test_an_answer_says_that_no_work_is_left(self):
        r = self.ask("אפשר להוסיף כפתור ייצוא?")
        self.no("settle", r, "--by", A, "--answered", "כן, אוסיף את הכפתור בהמשך היום", says="anything left to do")
        self.no("settle", r, "--by", A, "--answered", "I will add it later today", says="Then it is a task")
        self.mp("settle", r, "--by", A, "--task", "Export button on the page :: the file downloads")
        q = self.ask("what time is it in Tokyo?")
        self.mp("settle", q, "--by", A, "--answered", "it is four in the morning", "--no-work")

    def test_that_somebody_took_it_settles_nothing_whatever_the_reason(self):
        r = self.ask("the page is slow, look into it")
        for note in ("The thread about speed took it and builds the fix", "its Watchpost key is page-is-slow", "השיחה על המהירות לקחה את זה", "being built in PR 12"):
            self.no("settle", r, "--by", A, "--answered", note, "--no-work", says="the work goes on")
            self.no("settle", r, "--by", A, "--answered", note, "--no-work", "--because", "another thread took it", says="the work goes on")
        self.assertEqual(self.db("select state from requests"), [("new",)])

    def test_what_was_done_at_once_is_a_finished_task(self):
        r = self.ask("save the standing rule in your notes")
        self.no("settle", r, "--by", A, "--answered", "Saved in the notes", "--no-work", says="so it was a task")
        self.no("settle", r, "--by", A, "--did", "Save the rule :: ok", says="write it as --did")
        run = self.run_mp("settle", r, "--by", A, "--did", "Save the rule in the notes :: it stands in the notes file :: read the file again")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("· finished", run.stderr)
        self.assertEqual(self.db("select status from tasks"), [("done",)])
        self.assertEqual(self.db("select count(*) from request_tasks"), [(1,)])

    def test_meaning_is_read_by_another_conversation_and_no_word_list_decides(self):
        for i, text in enumerate(("למה הכפתור עדיין אדום?", "the export is nowhere to be seen", "איפה כפתור הייצוא שביקשתי?")):
            r = self.ask(text)
            self.mp("settle", r, "--by", A, "--answered", "that is how the page is today", "--no-work")
        self.assertEqual(self.hook("Stop"), {}, "no extra round, and nothing for the owner")
        text = said(self.hook("UserPromptSubmit", me=B, prompt="paint the fence"))
        self.assertIn("R-001", text)
        self.assertIn("R-002", text)
        self.assertNotIn("link R-003", text, "a few at a time")
        self.no("link", "R-001", "none", "--right", "--by", A, "--why", "it was only a question", says="another conversation")
        self.assertIn("nothing carries", self.mp("link", "R-001", "none", "--wrong", "--by", B, "--why", "they want the button in another colour")["next"])
        self.assertEqual(self.db("select state from requests where id = 'R-001'"), [("new",)])
        self.mp("link", "R-002", "none", "--right", "--by", B, "--why", "they only say what they see now")
        self.assertIn("R-001: they want the button", str(self.mp("track")["were_a_task_after_all"]))

    def test_what_was_closed_before_the_rule_is_not_read_again(self):
        self.write("delete from plan_meta where key = 'reads_since'")
        r = self.ask("the export is nowhere to be seen")
        self.mp("settle", r, "--by", A, "--answered", "that is how the page is today", "--no-work")
        self.write("update requests set closed_at = strftime('%Y-%m-%dT%H:%M:%SZ', closed_at, '-1 minute')")
        self.assertNotIn("R-001", said(self.hook("UserPromptSubmit", me=B, prompt="paint the fence")).replace("R-001 none", "R-001"))

    def test_a_second_reading_never_makes_a_round_of_its_own(self):
        r = self.ask("the export is nowhere to be seen")
        self.mp("settle", r, "--by", A, "--answered", "that is how the page is today", "--no-work")
        self.hook("SessionStart", me=B)
        q = self.ask("paint the fence", me=B)
        self.mp("settle", q, "--by", B, "--task", "Paint the fence blue :: the street side is blue")
        self.assertEqual(self.hook("Stop", me=B), {}, "it was asked beside a message; when nothing else is open nobody is held")

    def test_thanks_that_may_be_a_yes_reach_the_agent_without_a_round(self):
        text = said(self.hook("UserPromptSubmit", prompt="סבבה"))
        self.assertIn("says yes to something you offered", text)
        self.assertEqual(self.hook("Stop"), {})
        self.mp("settle", "R-001", "--by", A, "--task", "Publish the page :: the page is online")
        self.assertEqual(self.db("select state from requests"), [("linked",)])

    # ---------- one task for one thing ----------

    def test_comparing_stays_quick_in_a_long_list(self):
        """A message took six seconds to write down, since every word of a long list was gone over for each word, and the callers gave up."""
        sys.path.insert(0, str(PLAN))
        import rules
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.row_factory = sqlite3.Row
            conn.executescript("create table tasks (id, title, status, created_at, closed_at, archived_at); create table task_details (task_id, done_when); "
                               "create table plan_events (id, task_id, action, reason); create table request_tasks (request_id, task_id)")
            at = "2026-12-30T06:00:00Z"
            long = lambda n: " ".join(f"{n:03x}{k:02x}word" for k in range(40))
            conn.executemany("insert into tasks values (?, ?, 'open', ?, null, null)", [(f"T-{n}", long(n), at) for n in range(250)] + [("T-900", "The drawings on the blue page", at)])
            began = time.process_time()
            found = rules.similar(conn, "A drawing for the blue pages", "", at)
            took = time.process_time() - began
        self.assertEqual(found[0][1]["id"], "T-900", "other endings of the same words are still found")
        self.assertLess(took, 1.5)

    def test_a_similar_task_is_shown_before_a_second_one(self):
        self.mp("task", "Export button on the reports page", "--done-when", "the reports file downloads", "--by", B)
        r = self.ask("add an export button to the reports page")
        self.no("settle", r, "--by", A, "--task", "Export button for reports :: the reports file downloads", says="T-001")
        self.assertEqual(self.db("select count(*) from tasks"), [(1,)])
        self.mp("settle", r, "--by", A, "--link", "T-001")
        r = self.ask("add an export button to the reports page, for the yearly reports")
        self.mp("settle", r, "--by", A, "--task", "Export button for yearly reports :: the yearly reports file downloads", "--because", "the yearly reports are another page")

    def test_two_things_of_one_message_are_two_tasks(self):
        r = self.ask("add an export button to the reports page and an import button to the reports page")
        self.mp("settle", r, "--by", A, "--task", "Export button on the reports page :: a file downloads", "--task", "Import button on the reports page :: a file is read")
        self.assertEqual(self.db("select count(*) from tasks"), [(2,)])

    def test_a_copy_that_comes_later_is_found_and_joined_also_when_it_is_finished(self):
        r = self.ask("ההורדה של הדוחות נתקעת באמצע, תבדוק למה")
        self.mp("settle", r, "--by", A, "--task", "Reports download stops halfway :: a big report downloads whole")
        self.other_tool("T-002", "הורדת דוחות לא מגיעה לסוף", "key:reports-download ההורדה של הדוחות נתקעת באמצע", 9, "done")
        self.write("update tasks set created_at = '2020-01-01T00:00:00Z' where id = 'T-009'")
        self.write("update tasks set created_at = strftime('%Y-%m-%dT%H:%M:%SZ', created_at, '-15 minutes')")
        text = said(self.hook("UserPromptSubmit", me=B, prompt="paint the fence"))
        self.assertIn("same T-", text)
        self.assertIn("T-002", text)
        self.assertIn("maybe_twice", str(self.mp("track")))
        out = self.mp("same", "T-001", "reports-download", "--by", B, "--why", "both are the download of the reports that stops")
        self.assertEqual(out["same_as"], "T-002")
        self.assertEqual(self.db("select task_id from request_tasks where request_id = 'R-001'"), [("T-002",)])
        self.assertEqual(self.db("select status from tasks where id = 'T-001'"), [("dropped",)])

    def test_two_that_are_different_are_not_asked_about_again(self):
        r = self.ask("ההורדה של הדוחות נתקעת באמצע, תבדוק למה")
        self.mp("settle", r, "--by", A, "--task", "Reports download stops halfway :: a big report downloads whole")
        self.other_tool("T-002", "New logo", "key:new-logo a logo for the page", 2)
        self.write("update tasks set created_at = strftime('%Y-%m-%dT%H:%M:%SZ', created_at, '-15 minutes')")
        self.assertTrue(self.mp("track")["maybe_twice"])
        self.mp("same", "T-001", "none", "--by", B, "--why", "one is a download and one is a picture")
        self.assertEqual(self.mp("track")["maybe_twice"], [])

    def test_the_key_of_another_tool_ties_the_same_task(self):
        r = self.ask("the search is slow")
        self.no("settle", r, "--by", A, "--link", "search-is-slow", says="--key search-is-slow")
        self.mp("settle", r, "--by", A, "--task", "The search answers fast :: under a second", "--key", "search-is-slow")
        r = self.ask("and the search is slow on my phone too")
        self.mp("settle", r, "--by", A, "--link", "search-is-slow")
        self.assertEqual(self.db("select count(*) from tasks"), [(1,)])
        self.no("task", "Fast search again", "--done-when", "under a second", "--key", "search-is-slow", "--by", B, says="T-001")

    # ---------- finished, and back ----------

    def done(self, tid, *more):
        return self.run_mp("done", tid, *self.PROOF, *(more or self.HIDDEN), "--by", A)

    def test_it_closes_without_waiting_and_the_owner_hears_what_to_try(self):
        r = self.ask("add an export button to the page")
        self.mp("settle", r, "--by", A, "--task", "Export button on the page :: the file downloads")
        run = self.done("T-001", "--try", "press export on the page")
        self.assertEqual(self.db("select status from tasks"), [("done",)])
        self.assertIn("To try: press export on the page", run.stderr)

    def test_that_it_looks_right_is_no_proof(self):
        t = self.ready_task()
        p = ("--checked", "looked at the code carefully", "--result", "it looks like it will all work", "--no-code", "the change is not saved yet", "--not-visible", "an inner page")
        self.no("done", t, "--by", A, *p, says="--evidence")
        self.no("done", t, "--by", A, *p, "--evidence", "it looks like it will all work", says="not your own words again")
        self.no("done", t, "--by", A, *p, "--evidence", "shots/export.png", says="there is no file")
        (self.root / "export.png").write_bytes(b"x")
        self.mp("done", t, "--by", A, *p, "--evidence", "export.png")

    def test_the_same_problem_opens_the_same_task(self):
        r = self.ask("add an export button to the page")
        self.mp("settle", r, "--by", A, "--task", "Export button on the page :: the file downloads")
        self.done("T-001")
        self.write("update tasks set closed_at = strftime('%Y-%m-%dT%H:%M:%SZ', closed_at, '-1 hour')")
        r = self.ask("the export button on the page does not work again")
        self.no("settle", r, "--by", A, "--link", "T-001", says="--again T-001")
        self.no("settle", r, "--by", A, "--link", "T-001", "--because", "it is about that button", says="--again T-001")
        self.no("settle", r, "--by", A, "--task", "Export button on the page fails :: the file downloads", says="--again")
        run = self.run_mp("settle", r, "--by", A, "--again", "T-001")
        self.assertIn("· opened again", run.stderr)
        self.assertEqual(self.db("select status from tasks"), [("open",)])
        self.assertIn("does not work again", str(self.mp("claim", "T-001", "--by", A)))
        self.no("done", "T-001", "--by", A, "--why", "it works", says="does not close without proof")
        self.done("T-001")
        self.assertEqual(self.mp("track")["opened_again"], 1)

    def test_a_problem_that_is_only_alike_is_a_new_task_tied_to_the_old_one(self):
        r = self.ask("add an export button to the page")
        self.mp("settle", r, "--by", A, "--task", "Export button on the page :: the file downloads")
        self.done("T-001")
        r = self.ask("the export button on the page is too small on a phone")
        self.mp("settle", r, "--by", A, "--task", "Export button on the page is bigger on a phone :: a thumb hits it", "--like", "T-001")
        self.assertIn("Like T-001", str(self.db("select reason from plan_events where task_id = 'T-002'")))
        self.assertEqual(self.db("select status from tasks order by id"), [("done",), ("open",)])

    def test_what_another_tool_finished_is_said_once(self):
        r = self.ask("make the download of the reports faster")
        self.other_tool("T-001", "Download of the reports is faster", "key:reports-fast make it faster")
        self.mp("settle", r, "--by", A, "--link", "reports-fast")
        self.write("insert or replace into plan_meta (key, value) values ('rule.proof', 'off')")
        self.write("update tasks set status = 'done', closed_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') where id = 'T-001'")
        self.write("insert into plan_events (task_id, action, old_status, new_status, agent, reason, at) values ('T-001', 'status', 'open', 'done', 'watchpost-api', 'done', strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))")
        self.assertEqual(len(self.mp("track")["finished_and_not_said"]), 1)
        self.assertIn("Download of the reports is faster · finished", said(self.hook("UserPromptSubmit", me=B, prompt="paint the fence")))
        self.assertNotIn("Download of the reports", said(self.hook("UserPromptSubmit", me=C, prompt="paint the roof")))
        self.assertEqual(self.mp("track")["finished_and_not_said"], [])

    # ---------- the short line reaches the owner ----------

    def talk(self, *posts, me=A, last="", chat=True):
        """The end of a turn in which these were posted to the owner."""
        if chat:
            self.write("insert or ignore into from_chat (key, request_id) select 'cmsg_' || id, id from requests where session = ?", me)
        f = self.tmp / f"{me[-4:]}.jsonl"
        with f.open("a", encoding="utf-8") as out:
            for text in posts:
                out.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "mcp__x__post_message", "input": {"text": text}}]}}, ensure_ascii=False) + "\n")
        return self.hook("Stop", me=me, transcript_path=str(f), last_assistant_message=last)

    def finished(self, title="Paint the fence blue", me=A):
        r = self.ask(f"I want this: {title}", me)
        t = self.mp("settle", r, "--by", me, "--task", f"{title} :: {title.split()[-1]} was looked at")["tasks"][0]
        self.write("insert or replace into plan_meta (key, value) values ('rule.approval', 'off')")
        self.mp("done", t, *self.PROOF, *self.HIDDEN, "--by", me)
        return t

    def test_a_finished_line_that_met_no_message_goes_to_the_next_conversation_of_the_owner(self):
        self.finished()
        self.finished("Oil the gate")
        self.hook("Stop", me=A)  # the round there was before: it closed them without asking the owner to try
        self.assertEqual(self.talk(), {}, "no extra round")
        self.assertEqual(len(self.mp("track")["finished_and_not_said"]), 2)
        self.assertNotIn("Paint the fence blue · finished", said(self.hook("UserPromptSubmit", me=B, prompt="<task-notification>x</task-notification>")), "only beside a message of the owner")
        told = said(self.hook("UserPromptSubmit", me=B, prompt="buy soil"))
        self.assertRegex(told, "✅ T-\\d+ · Paint the fence blue · finished\n✅ T-\\d+ · Oil the gate · finished")
        self.assertNotIn("Paint the fence blue · finished", said(self.hook("UserPromptSubmit", me=C, prompt="paint the roof")), "one conversation at a time")
        self.assertIn("leave that line out", said(self.hook("UserPromptSubmit", me=A, prompt="<task-notification>x</task-notification>")))
        self.assertNotIn("leave that line out", said(self.hook("UserPromptSubmit", me=A, prompt="<task-notification>y</task-notification>")))
        self.talk('Soil is bought.\nMaster Plan: finished: "Paint the fence blue", "Oil the gate"', me=B)
        self.talk(me=A)
        self.assertNotIn("Oil the gate · finished", said(self.hook("UserPromptSubmit", me=C, prompt="sweep the yard")))
        self.assertEqual(self.mp("track")["finished_and_not_said"], [])

    def test_a_line_that_was_posted_is_not_said_again(self):
        self.finished()
        self.talk('Done.\nMaster Plan: finished the task "Paint the fence blue". What was done: it is blue')
        self.assertNotIn("Paint the fence blue · finished", said(self.hook("UserPromptSubmit", me=B, prompt="buy soil")))
        self.finished("Oil the gate", me=B)
        self.talk('Master Plan: took the task "Oil the gate"', me=B)
        self.assertEqual(self.db("select count(*) from gate_blocks where what like 'unheard:%'"), [(1,)], "that it was taken does not say that it is finished")
        self.talk(me=B, last='Master Plan: finished the task "Oil the gate"')
        self.assertIn("Oil the gate · finished", said(self.hook("UserPromptSubmit", me=C, prompt="sweep")), "in a claude.ai project the owner does not see the last words")

    def test_outside_a_chat_the_last_words_are_what_the_owner_reads(self):
        self.finished()
        self.talk(chat=False, last='It is blue. Master Plan: finished the task "Paint the fence blue"')
        self.assertNotIn("Paint the fence blue · finished", said(self.hook("UserPromptSubmit", me=B, prompt="buy soil")))

    def test_the_line_in_other_words_counts_too(self):
        self.finished("Paint the garden fence blue again")
        self.talk("Master Plan: the garden fence is blue again, paint is dry")
        self.assertNotIn("Paint the garden fence blue again · finished", said(self.hook("UserPromptSubmit", me=B, prompt="buy soil")))

    def test_when_nobody_can_know_what_was_posted_nothing_is_repeated(self):
        self.finished()
        self.hook("Stop", me=A)
        self.assertNotIn("Paint the fence blue · finished", said(self.hook("UserPromptSubmit", me=B, prompt="buy soil")))

    def test_a_line_nobody_passes_on_is_given_up_after_three(self):
        self.finished()
        self.talk()
        for me in (B, C):
            self.assertIn("Paint the fence blue · finished", said(self.hook("UserPromptSubmit", me=me, prompt=f"buy soil, {me}")))
            self.talk(me=me)
        self.assertNotIn("Paint the fence blue · finished", said(self.hook("UserPromptSubmit", me="claude:session-dddd", prompt="sweep")))

    def test_a_task_opened_again_and_finished_again_is_said_again(self):
        t = self.finished()
        self.talk('Master Plan: finished the task "Paint the fence blue"')
        r = self.ask("the fence is not blue on the street side, it is not right")
        self.mp("settle", r, "--by", A, "--again", t)
        self.mp("done", t, *self.PROOF, *self.HIDDEN, "--by", A)
        self.hook("Stop", me=A, transcript_path=str(self.tmp / "none.jsonl"))
        self.assertEqual(self.db("select 1 from gate_blocks where what = ?", f"heard:{t}"), [])

    def test_a_task_taken_with_another_tool_is_said_in_the_next_message(self):
        t = self.ready_task("Oil the gate")
        self.write("insert or replace into leases (task_id, holder, token, generation, claimed_at, expires_at, seen_at) select ?, ?, 'x', 1, strftime('%s', 'now'), strftime('%s', 'now') + 600, strftime('%s', 'now')", t, B)
        self.write("update tasks set status = 'in_progress' where id = ?", t)
        self.write("insert into plan_events (task_id, action, old_status, new_status, agent, reason, at) values (?, 'claim', 'open', 'in_progress', ?, 'started', strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))", t, B)
        step = {"tool_name": "Bash", "tool_response": "ok"}
        self.assertNotIn("I'm on it", said(self.hook("PostToolUse", me=A, tool_input={"command": "wp-task claim --id X"}, **step)), "somebody else's")
        self.assertIn("· Oil the gate · I'm on it", said(self.hook("PostToolUse", me=B, tool_input={"command": f"wp-task claim --project x --id {t}"}, **step)))
        self.assertNotIn("I'm on it", said(self.hook("PostToolUse", me=B, tool_input={"command": f"wp-task claim --project x --id {t}"}, **step)), "once")

    def test_a_line_that_was_left_out_is_asked_for_once_with_the_same_step(self):
        t = self.mp("settle", self.ask("paint the fence blue"), "--by", A, "--task", "Paint the fence blue :: it is blue")["tasks"][0]
        self.mp("claim", t, "--by", A)
        line = f"📌 {t} · Paint the fence blue · I'm on it"
        wrote = lambda text, tool="mcp__h__post_message", **i: said(self.hook("PostToolUse", me=A, tool_name=tool, tool_input={"text": text, **i}))
        self.assertEqual(wrote("", "mcp__r__send_message", message="hello", session_id="cse_1"), "", "a note to somebody who does not write to the owner")
        self.assertIn(line, wrote("Paint is bought."))
        self.assertEqual(wrote("Still painting."), "", "once")
        self.write("delete from gate_blocks where what like 'owed:%'")
        self.mp("release", t, "--by", A, "--note", "the paint has to dry first")
        self.mp("claim", t, "--by", A)
        self.assertEqual(wrote("Painting\n" + line + "\n\n✱ paint", "mcp__h__update_progress_checklist"), "", "it stands in the checklist")
        self.assertEqual(wrote("Still painting."), "", "it was said")
        self.mp("done", t, *self.PROOF, *self.HIDDEN, "--by", A)
        self.assertEqual(wrote("", "mcp__r__send_message", message=f"Dry.\n✅ {t} · Paint the fence blue · finished", session_id="@parent"), "", "the coordinator passes it on")

    def test_a_number_the_owner_writes_brings_the_task(self):
        t = self.mp("settle", self.ask("paint the fence blue"), "--by", A, "--task", "Paint the fence blue :: it is blue on both sides")["tasks"][0]
        self.mp("claim", t, "--by", A)
        for text in (f"what about {t}?", f"מה עם משימה {int(t[2:])}?", f"מה עם {t.lower()}"):
            told = said(self.hook("UserPromptSubmit", me=B, prompt=text))
            self.assertIn(f'{t} "Paint the fence blue": in_progress, held by {A}. Done when: it is blue on both sides', told)
        self.assertNotIn("named these", said(self.hook("UserPromptSubmit", me=B, prompt="what about T-9999?")))
        self.assertNotIn("named these", said(self.hook("UserPromptSubmit", me=B, prompt="buy 12 sacks")))

    def test_the_one_that_took_it_with_another_tool_can_say_that_it_waits(self):
        t = self.ready_task("Oil the gate")
        self.mp("claim", t, "--by", B)
        for f in (self.root / ".watchpost" / "tokens").glob("*.json"):
            f.unlink()
        self.no("ask", t, "--by", A, "--what", "two oils for the gate", "--at", "https://example.com/i", says="held by")
        self.mp("ask", t, "--by", B, "--what", "two oils for the gate", "--at", "https://example.com/i")
        self.assertEqual(self.state(t), "blocked")

    def test_every_part_of_a_message_is_shown_where_it_is_settled(self):
        r = self.ask("The top is too crowded. In the basket I see only two shops. What about Green Fields? And when it fits, the bakery too. Thanks!")
        raw = self.run_mp("settle", r, "--by", A, "--task", "The top of the basket has room :: the top is not crowded", "--task", "All shops stand in the basket :: Green Fields too").stdout
        out = json.loads(raw)
        self.assertEqual([x[:3] for x in out["asked"]], ["1. ", "2. ", "3. ", "4. "])
        self.assertEqual(out["asked"][3], "4. And when it fits, the bakery too. Thanks!")
        self.assertLess(raw.index("the bakery"), 700, "agents cut long answers, so it stands first")
        one, two = self.ask("a tool that gives the replies a score"), self.ask("and how do we follow whether it gets better?")
        out = self.mp("settle", one, two, "--by", A, "--task", "A score for the replies :: a reply gets a score")
        self.assertEqual(out["asked"], [f"1. ({one}) a tool that gives the replies a score", f"2. ({two}) and how do we follow whether it gets better?"])
        self.assertNotIn("before this message", out["check"])
        t = out["settled"][0]["tasks"][0]
        time.sleep(1.1)
        late = self.ask("run the score for two weeks and then ask me whether to go on")
        self.assertIn(f"{t} had its goal before this message", self.mp("settle", late, "--by", A, "--link", t)["check"])
        self.assertEqual(self.mp("show", t)["after_the_goal_was_written"], late)
        time.sleep(1.1)
        self.mp("edit", t, "--by", A, "--done-when", "a reply gets a score, for two weeks, and then the owner is asked", "--why", f"{late} adds the two weeks")
        self.assertNotIn("after_the_goal_was_written", self.mp("show", t))
        self.assertNotIn("asked", self.mp("settle", self.ask("a red door"), "--by", A, "--task", "A red door :: the door is red"), "nothing to compare in a few words")

    def test_a_free_agent_is_offered_one_that_nobody_took(self):
        for text, spec in (("paint the fence blue", "Paint the fence blue :: the street side is blue"), ("buy soil for the garden", "Buy soil for the garden :: four sacks stand in the shed"),
                           ("build a garden shed", "Build a garden shed :: the shed stands and is dry")):
            self.mp("settle", self.ask(text), "--by", A, "--task", spec)
        self.mp("task", "An idea of an agent about the garden", "--done-when", "somebody wants it", "--by", B)
        self.write("update tasks set created_at = strftime('%Y-%m-%dT%H:%M:%SZ', created_at, '-20 minutes')")
        first = self.mp("done", "T-003", *self.PROOF, *self.HIDDEN, "--by", A)["next_for_you"]
        self.assertEqual(first["id"], "T-002", "the garden goes before the fence")
        self.mp("claim", "T-002", "--by", A)
        self.assertEqual(self.mp("done", "T-002", *self.PROOF, *self.HIDDEN, "--by", A)["next_for_you"]["id"], "T-001")
        t = self.ready_task("Something else")
        self.assertNotIn("next_for_you", self.mp("done", t, *self.PROOF, *self.HIDDEN, "--by", A), "the same one is not offered twice to the same agent, and an agent's own idea never")

    def two_each(self):
        self.write("insert or replace into plan_meta (key, value) values ('rule.two_each', 'on')")

    def asked_tasks(self, *specs):
        self.mp("settle", self.ask("please: " + ", ".join(x.split(" ::")[0] for x in specs)), "--by", A, *(y for x in specs for y in ("--task", x)))

    def test_a_third_task_stays_in_line_and_is_seen_there(self):
        self.asked_tasks("Paint the fence blue :: the fence is blue", "Fix the kitchen tap :: no drop falls", "Sweep the roof :: the roof is clean", "Buy new chairs :: four chairs stand there")
        for t in ("T-001", "T-002", "T-003"):  # without the rule everything is as it was
            self.mp("claim", t, "--by", A)
        self.two_each()
        self.assertTrue(self.mp("claim", "T-003", "--by", A)["already_yours"], "who holds more than two loses nothing")
        self.assertEqual(self.db("select count(*) from leases where holder is not null")[0][0], 3)
        out = self.run_mp("claim", "T-004", "--by", A)
        self.assertEqual(out.returncode, 3)
        self.assertIn("stays in line and is not lost", out.stdout + out.stderr)
        self.assertIn("T-004 · Buy new chairs · in line, not started yet", out.stderr)
        self.assertNotIn("in line, not started yet", self.run_mp("claim", "T-004", "--by", A).stderr, "said once")
        self.assertIn("- T-004 Buy new chairs (since", self.run_mp("today", "--by", B).stdout)
        self.assertIn("## In line: you asked for it and nobody began (1)", self.plan())
        self.assertEqual(self.db("select status from tasks where id = 'T-004'")[0][0], "open")
        self.mp("claim", "T-004", "--by", B)
        self.assertNotIn("## In line", self.plan())

    def test_an_urgent_one_of_the_owner_and_one_that_waits_take_no_room(self):
        self.two_each()
        self.asked_tasks("Paint the fence blue :: the fence is blue :: garden, L", "Fix the kitchen tap :: no drop falls :: kitchen, S", "Stop the flood :: the floor is dry :: kitchen, urgent", "Buy new chairs :: four chairs stand there")
        self.mp("claim", "T-001", "--by", A)
        self.mp("claim", "T-002", "--by", A)
        self.assertEqual(self.run_mp("claim", "T-004", "--by", A).returncode, 3)
        self.mp("claim", "T-003", "--by", A)
        self.mp("touch", "T-001", "--by", A, "--for", "60", "--note", "waits for the paint")
        self.mp("touch", "T-002", "--by", A, "--for", "60", "--note", "waits for a part")
        self.mp("claim", "T-004", "--by", A)
        self.mp("task", "A tool calls this urgent", "--done-when", "somebody looked", "--by", B, "--priority", "P0")
        self.assertEqual(self.run_mp("claim", "T-005", "--by", A).returncode, 3, "what a tool or an agent calls urgent stays in line")
        self.mp("claim", "T-005", "--by", "person:owner")

    def test_the_line_has_an_order_and_what_belongs_together_goes_together(self):
        self.two_each()
        self.asked_tasks("Paint the fence blue :: the fence is blue :: garden, L", "Fix the kitchen tap :: no drop falls :: kitchen, S", "Plant the roses :: six roses stand :: garden, M",
                         "Order the wood :: the wood is in the shed :: shed, S", "Build the shed :: the shed is dry :: shed, L, risky, after T-004", "Hang the picture :: it hangs above the sofa :: living room, S")
        self.assertEqual([tuple(x) for x in self.db("select task_id, depends_on from deps")], [("T-005", "T-004")])
        stands = [x.split()[1] for x in self.run_mp("today", "--by", B).stdout.splitlines() if x.startswith("- T-")]
        self.assertEqual(stands, ["T-004", "T-002", "T-006", "T-003", "T-001", "T-005"], "what others wait for, then small, then large, and last what has to wait")
        self.mp("claim", "T-001", "--by", A)
        self.assertEqual(self.mp("next", "--by", B)["id"], "T-004")
        self.mp("claim", "T-006", "--by", A)
        self.assertEqual(self.run_mp("claim", "T-003", "--by", A).returncode, 3)
        self.assertEqual(self.run_mp("next", "--by", A).returncode, 3, "no third one this way either")
        more = self.mp("done", "T-001", *self.PROOF, *self.HIDDEN, "--by", A)["next_for_you"]
        self.assertEqual(more["id"], "T-003", "the same subject goes to the one that knows it, before a smaller one")
        self.mp("edit", "T-002", "--by", A, "--priority", "P1", "--why", "the owner wants it first")
        self.assertEqual(self.run_mp("today", "--by", B).stdout.split("first in line first")[1].split("- ")[1].split()[0], "T-002")
        self.mp("edit", "T-003", "--by", A, "--weigh", "garden, S, risky", "--why", "looked at it")
        told = str(self.hook("SessionStart", me="claude:session-new1"))
        self.assertIn("subjects in use: garden", told)
        self.assertIn("urgent, risky, after T-", told)

    def test_one_that_may_be_a_copy_is_offered_with_a_word(self):
        self.two_each()
        self.asked_tasks("Paint the garden fence blue :: the garden fence is blue", "Fix the kitchen tap :: no drop falls")
        self.mp("task", "Paint the garden fence blue, street side", "--done-when", "the garden fence is blue", "--by", "watchpost-api")
        self.write("update tasks set created_at = strftime('%Y-%m-%dT%H:%M:%SZ', created_at, '-20 minutes')")
        self.mp("claim", "T-002", "--by", A)
        more = self.mp("done", "T-002", *self.PROOF, *self.HIDDEN, "--by", A)["next_for_you"]
        self.assertEqual(more["id"], "T-001")
        self.assertIn("Look first at T-003", more["say"])

    def test_who_finishes_one_of_five_is_not_offered_more(self):
        self.asked_tasks(*(f"{x} :: it is seen to be so" for x in ("Paint the fence", "Fix the tap", "Sweep the roof", "Buy chairs", "Hang the picture")))
        for t in ("T-001", "T-002", "T-003", "T-004"):
            self.mp("claim", t, "--by", A)
        self.two_each()
        self.write("update tasks set created_at = strftime('%Y-%m-%dT%H:%M:%SZ', created_at, '-2 days')")
        self.assertNotIn("next_for_you", self.mp("done", "T-001", *self.PROOF, *self.HIDDEN, "--by", A))
        self.assertNotIn("next_for_you", self.mp("done", "T-002", *self.PROOF, *self.HIDDEN, "--by", A))
        self.assertEqual(self.mp("done", "T-003", *self.PROOF, *self.HIDDEN, "--by", A)["next_for_you"]["id"], "T-005")
        self.assertEqual(self.mp("stopped")["in_line"][0]["ids"], ["T-005"], "the daily line has it")

    def test_one_that_finished_with_another_tool_is_offered_the_next_once(self):
        self.mp("settle", self.ask("paint the fence blue"), "--by", A, "--task", "Paint the fence blue :: the street side is blue")
        self.write("update tasks set created_at = strftime('%Y-%m-%dT%H:%M:%SZ', created_at, '-20 minutes')")
        t = self.ready_task("One")
        self.assertEqual(self.hook("Stop"), {})
        self.write(f"insert into plan_events (task_id, action, old_status, new_status, agent, reason, at) values ('{t}', 'status', 'in_progress', 'done', '{A}', 'the other tool', strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))")
        out = self.hook("Stop")
        self.assertIn("T-001: Paint the fence blue", out["reason"])
        self.assertEqual(self.hook("Stop"), {}, "asked once")

    def test_one_whose_task_was_closed_when_it_went_live_is_offered_the_next(self):
        self.mp("settle", self.ask("paint the fence blue"), "--by", A, "--task", "Paint the fence blue :: the street side is blue")
        self.write("update tasks set created_at = strftime('%Y-%m-%dT%H:%M:%SZ', created_at, '-20 minutes')")
        t = self.ready_task("One")
        self.write("insert or replace into plan_meta (key, value) values ('rule.proof', 'off')")
        self.mp("claim", t, "--by", C)
        self.mp("release", t, "--by", C, "--note", "not mine")
        self.mp("claim", t, "--by", A)
        self.write(f"insert into plan_events (task_id, action, old_status, new_status, agent, reason, at) values ('{t}', 'status', 'in_progress', 'done', 'assembly-line', 'live', strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))")
        self.write("update tasks set status = 'done' where id = ?", t)
        self.write("update leases set holder = null, token = null where task_id = ?", t)
        self.assertEqual(self.hook("Stop", me=C), {}, "it gave the task back before")
        self.assertIn("T-001: Paint the fence blue", self.hook("Stop")["reason"])
        self.assertEqual(self.hook("Stop"), {}, "asked once, and that a tool closed it is no reason for a round")
        self.assertIn("it was closed by assembly-line", self.after_a_step())

    def test_a_tool_that_keeps_renewing_a_finished_task_is_written_once(self):
        t = self.mp("task", "Export button", "--done-when", "the file downloads", "--by", A)["id"]
        held = self.mp("claim", t, "--by", A)
        self.mp("drop", t, "--by", A, "--why", "not needed any more", "--because", "not-needed")
        for _ in range(4):
            self.no("touch", t, "--by", A, "--token", held["token"])  # refused every time, as before
        self.no("touch", t, "--by", B, "--token", held["token"])  # somebody else is another line
        said = self.db("select agent from plan_events where task_id = ? and action = 'refused' and reason like 'touch:%' order by id", t)
        self.assertEqual(said, [(A,), (B,)])

    def test_the_one_that_did_the_work_says_it_is_finished_when_a_tool_closed_it(self):
        self.write("insert or replace into plan_meta (key, value) values ('rule.proof', 'off')")
        for n, title in ((1, "Paint the fence blue"), (2, "Water the garden")):
            self.mp("settle", self.ask(f"{title}, please"), "--by", A, "--task", f"{title} :: it is seen there")
            self.mp("claim", f"T-00{n}", "--by", A)
            self.write(f"insert into plan_events (task_id, action, old_status, new_status, agent, reason, at) values ('T-00{n}', 'status', 'in_progress', 'done', 'assembly-line', 'live', strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))")
            self.write(f"update tasks set status = 'done', closed_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') where id = 'T-00{n}'")
            self.write(f"update leases set holder = null, token = null where task_id = 'T-00{n}'")
            self.no("touch", f"T-00{n}", "--by", A)  # it did not know yet, and what is refused closed nothing
            if n == 1:
                self.assertNotIn("✅ T-001", json.dumps(self.hook("UserPromptSubmit", me=B, prompt="what is new here?"), ensure_ascii=False), "the one that did it is still there")
                self.assertIn("✅ T-001 · Paint the fence blue · finished", self.after_a_step())
                self.assertNotIn("✅ T-001", self.after_a_step(), "once")
        self.write("update session_seen set at = strftime('%Y-%m-%dT%H:%M:%SZ', at, '-3 hours') where session = ?", A)
        self.assertIn("✅ T-002", json.dumps(self.hook("UserPromptSubmit", me=B, prompt="and what else is new?"), ensure_ascii=False), "it ended, so the next one says it")

    def working(self):
        self.mp("settle", self.ask("paint the fence blue"), "--by", A, "--task", "Paint the fence blue :: the street side is blue")
        self.mp("claim", "T-001", "--by", A)
        (self.tmp / "home" / "seen").mkdir(parents=True, exist_ok=True)

    def after_a_step(self, me=A):
        for f in (self.tmp / "home" / "seen").glob("*.touch"):
            f.unlink()
        return self.hook("PostToolUse", me=me).get("hookSpecificOutput", {}).get("additionalContext", "")

    def test_the_worker_hears_that_the_task_was_changed(self):
        self.working()
        self.assertEqual(self.after_a_step(), "")
        self.mp("edit", "T-001", "--title", "Paint the fence green", "--why", "the owner chose green", "--by", B)
        self.assertIn("Paint the fence green", self.after_a_step())
        self.assertEqual(self.after_a_step(), "", "said once")
        r = self.ask("the fence: the garden side too", me=B)
        self.mp("settle", r, "--by", B, "--link", "T-001", "--because", "the same fence, one more side")
        self.no("done", "T-001", *self.PROOF, *self.HIDDEN, "--by", A, says="the garden side too")
        self.mp("done", "T-001", *self.PROOF, *self.HIDDEN, "--by", A)

    def test_the_owner_cancels_a_task_somebody_works_on(self):
        self.working()
        self.no("drop", "T-001", "--by", B, "--why", "I think it is not needed", says="held")
        r = self.ask("cancel the task paint the fence blue", me=B)
        self.mp("drop", "T-001", "--by", B, "--request", r, "--words", "cancel the task paint the fence blue", "--why", "the owner cancelled it")
        self.assertIn("cancelled", self.hook("Stop")["reason"])
        self.assertEqual(self.hook("Stop"), {})

    def test_nothing_is_offered_that_waits_or_when_it_is_off(self):
        self.mp("settle", self.ask("paint the fence blue"), "--by", A, "--task", "Paint the fence blue :: the street side is blue")
        self.write("update tasks set created_at = strftime('%Y-%m-%dT%H:%M:%SZ', created_at, '-20 minutes')")
        self.mp("status", "T-001", "blocked", "--by", A, "--why", "the owner has to choose the blue")
        t = self.ready_task("One")
        self.assertNotIn("next_for_you", self.mp("done", t, *self.PROOF, *self.HIDDEN, "--by", A))
        self.mp("status", "T-001", "open", "--by", A, "--why", "the owner chose a light blue")
        self.write("delete from plan_events where new_status = 'blocked'")
        self.write("insert or replace into plan_meta (key, value) values ('rule.offer', 'off')")
        t = self.ready_task("Two")
        self.assertNotIn("next_for_you", self.mp("done", t, *self.PROOF, *self.HIDDEN, "--by", A))

    def test_the_picture_stays_with_the_task(self):
        up = self.tmp / "user" / ".claude" / "uploads" / "x" / "0392-screen.jpg"
        up.parent.mkdir(parents=True)
        up.write_bytes(b"picture")
        r = self.ask(f'פה הכל צפוף מדי\n<attachment kind="image" name="screen.jpg" id="file_01A"></attachment>\n@"{up}"')
        self.mp("settle", r, "--by", A, "--task", "The screen has room :: nothing touches on a phone")
        up.unlink()
        got = self.mp("claim", "T-001", "--by", A)
        kept = [p for p in self.find(got, "pictures")]
        self.assertEqual(Path(kept[0]).read_bytes(), b"picture")
        r = self.ask('גם פה עמוס\n<attachment kind="image" name="b.jpg" id="file_01B"></attachment>')
        self.mp("settle", r, "--by", A, "--task", "The second list is calm :: five rows fit a phone")
        self.assertIn("file_01B", str(self.find(self.mp("claim", "T-002", "--by", A), "pictures")))

    def find(self, x, key):
        if isinstance(x, dict):
            return x.get(key) or next((v for y in x.values() if (v := self.find(y, key))), None)
        return None

    def test_the_daily_count(self):
        r = self.ask("- add an export button\n- fix the login\n- write the docs")
        self.mp("settle", r, "--by", A, "--task", "Export button on the page :: a file downloads", "--covers", "the other two are not wanted now")
        self.ask("and one more thing nobody settled")
        out = self.mp("track")
        self.assertEqual((out["messages_of_the_owner"], out["with_a_task"], out["tasks_from_them"], len(out["not_settled"])), (2, 1, 1, 1))


if __name__ == "__main__":
    unittest.main()
