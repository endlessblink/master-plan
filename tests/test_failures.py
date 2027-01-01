"""Something that worked stops working: it becomes one task by itself, once, and nobody is called for nothing. The clock is moved by hand, and the real
command runs each time."""
import json
import os
import sys
import time
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_plan import A, B, PLAN, Case  # noqa: E402
import test_task  # noqa: E402

sys.path.insert(0, str(PLAN))
import failures  # noqa: E402

MIN, HOUR, DAY = 60, 3600, 86400


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


class Failures(Case):
    WAITS = False
    write, ask, told = test_task.Task.write, test_task.Task.ask, test_task.Task.told

    def setUp(self):
        super().setUp()
        self.mp("start")
        self.write("insert or replace into plan_meta (key, value) values ('reads_since', '2020-01-01T00:00:00Z')")
        self.home = Path(self.env["MASTER_PLAN_HOME"])
        self.home.mkdir(exist_ok=True)
        self.folder = self.home.parent / f"reports-{self.root.name}"
        self.folder.mkdir()
        self.mp("failures", "--from", str(self.folder))
        f = self.home / "config.json"
        c = json.loads(f.read_text(encoding="utf-8"))
        f.write_text(json.dumps({**c, "channels": {"chan_ONE": str(self.root)}}), encoding="utf-8")

    def put(self, check="phone-notice", ok=True, due=HOUR, ago=0, **more):
        (self.folder / f"{check}.json").write_text(json.dumps({"v": 1, "check": check, "ok": ok, "at": iso(time.time() - ago), "due": iso(time.time() + due), **more}), encoding="utf-8")

    def look(self):
        r = self.mp("stopped", "--all")["failures"]
        self.assertNotIn("why", r)
        return r

    def later(self, seconds):
        """Time passes: everything that was written moves back."""
        def back(x):
            return {k: back(v) for k, v in x.items()} if isinstance(x, dict) else x
        f = self.home / "failures.json"
        if f.exists():
            x = json.loads(f.read_text(encoding="utf-8"))
            for c in x["known"][str(self.root)].values():
                for k in ("at", "due", "since", "up", "held", "looked", "gone"):
                    if c.get(k):
                        c[k] -= seconds
                c["blips"] = [b - seconds for b in c.get("blips") or []]
            f.write_text(json.dumps(x), encoding="utf-8")
        for p in self.folder.glob("*.json"):
            try:
                r = json.loads(p.read_text(encoding="utf-8"))
                p.write_text(json.dumps({**r, **{k: iso(failures.seconds(r[k]) - seconds) for k in ("at", "due")}}), encoding="utf-8")
            except (ValueError, KeyError):
                pass
        for table, col in (("plan_events", "at"), ("tasks", "closed_at"), ("tasks", "updated_at"), ("tasks", "created_at")):
            self.write(f"update {table} set {col} = strftime('%Y-%m-%dT%H:%M:%SZ', {col}, '-{int(seconds)} seconds') where {col} is not null")

    def found(self):
        return [tuple(r) for r in self.db(f"select t.id, t.title, t.status, t.priority from tasks t where {failures.OPENED} order by t.id")]

    def fail(self, check="phone-notice", ago=30 * MIN, **more):
        self.put(check, ok=False, ago=ago, **more)
        return self.look()

    def close(self, t):
        self.mp("claim", t, "--by", A, "--force", "--why", "the one that does it")
        self.mp("done", t, "--by", A, "--checked", "made it fail on a copy and saw it caught", "--result", "the connection is renewed by itself", "--evidence", "https://example.com/run/1", "--not-visible", "nothing to see on a screen", "--no-code", "only a setting was changed")

    # ---------- the seven that were agreed ----------

    def test_1_the_phone_loses_its_connection(self):
        self.put(title="The phone got the notice")
        self.look()
        self.later(10 * MIN)
        self.put(title="The phone got the notice", ok=False)
        self.look()
        self.assertEqual(self.found(), [], "a moment is not a failure")
        self.later(25 * MIN)
        self.put(title="The phone got the notice", ok=False)
        r = self.look()
        [(t, title, status, priority)] = self.found()
        self.assertEqual((title, status, priority), ("Failure: The phone got the notice", "open", "high"))
        self.assertEqual([x["id"] for x in r["failing"]], [t])
        for _ in range(3):
            self.later(10 * MIN)
            self.put(ok=False)
            self.look()
        self.assertEqual(len(self.found()), 1)
        self.assertEqual(len(self.db("select 1 from plan_events where action = 'failed'")), 1, "one failure is written once")
        whole = str(self.mp("show", t))
        self.assertIn("Find the cause", whole)
        self.assertIn("similar cases", whole)

    def test_2_the_one_who_reports_goes_silent(self):
        self.put("morning", due=5 * MIN)
        self.look()
        self.later(15 * MIN)
        self.look()
        self.assertEqual(self.found(), [])
        self.later(20 * MIN)
        self.look()
        self.assertEqual(len(self.found()), 1, "no news is not good news")

    def test_3_all_reports_stop_is_one_failure(self):
        for x in ("bot", "phone", "morning"):
            self.put(x, due=5 * MIN)
        self.look()
        self.later(30 * MIN)
        self.look()
        self.later(25 * MIN)
        self.look()
        self.assertEqual([x[1] for x in self.found()], ["Failure: The reports of this project stopped coming"])
        for p in self.folder.glob("*.json"):
            p.unlink()
        self.later(HOUR)
        self.look()
        self.assertEqual(len(self.found()), 1)

    def test_4_a_part_of_something_that_fails_opens_nothing(self):
        for late in range(3):
            self.put("bot", ok=False, ago=30 * MIN)
            self.put("phone", ok=False, ago=30 * MIN, part_of="bot")
            self.look()
            self.later(10 * MIN)
        self.assertEqual([x[1] for x in self.found()], ["Failure: bot"])
        self.put("bot")
        self.put("phone", ok=False, part_of="bot")
        self.look()
        self.assertEqual(len(self.found()), 1, "it gets its own time to come back")
        self.later(25 * MIN)
        self.put("bot")
        self.put("phone", ok=False, part_of="bot")
        self.look()
        self.assertEqual(len(self.found()), 2)

    def test_5_it_comes_back_by_itself_and_fails_again(self):
        self.fail()
        [(t, *_)] = self.found()
        self.put()
        self.assertEqual(self.look()["failing"], [])
        self.assertEqual(self.found()[0][2:], ("open", "normal"), "the cause is still not known")
        self.later(2 * HOUR)
        self.fail()
        self.assertEqual([(x[0], x[3]) for x in self.found()], [(t, "high")])
        self.assertEqual([r[0] for r in self.db("select action from plan_events where agent = ? and action in ('failed', 'worked') order by id", failures.BY)], ["failed", "worked", "failed"])

    def test_6_it_is_closed_and_still_fails(self):
        self.fail()
        [(t, *_)] = self.found()
        self.close(t)
        self.look()
        self.assertEqual(self.found()[0][2], "done", "the report is from before it was closed")
        self.later(25 * MIN)
        self.put(ok=False)
        self.look()
        self.assertEqual([(x[0], x[2], x[3]) for x in self.found()], [(t, "open", "high")], "the same task, opened again")
        self.put()
        self.look()
        self.close(t)
        self.later(40 * DAY)
        self.fail()
        self.assertEqual([x[0] == t for x in self.found()], [True, False], "after a long time it is another one")
        self.assertIn(f"Like {t}", str(self.db("select reason from plan_events where action = 'note'")))

    def test_7_many_at_once_do_not_flood_the_list(self):
        names = [f"check-{x}" for x in "abcdef"]
        for x in names:
            self.put(x, ok=False, ago=30 * MIN)
        self.look()
        self.assertEqual(len(self.found()), 4)
        [many] = [x for x in self.found() if "More failures" in x[1]]
        self.assertEqual(len(self.db("select 1 from plan_events where task_id = ? and action = 'failed'", many[0])), 3)
        self.put("check-f")
        self.look()
        self.assertEqual([x[3] for x in self.found() if x[0] == many[0]], ["high"], "the others of it still fail")
        self.put("check-d")
        self.put("check-e")
        self.look()
        self.assertEqual([x[3] for x in self.found() if x[0] == many[0]], ["normal"])

    # ---------- what would make it noise, or blind ----------

    def test_short_failures_that_repeat_are_one_that_counts(self):
        for n in range(4):
            self.assertEqual(self.found(), [])
            self.put(ok=False)
            self.look()
            self.later(5 * MIN)
            self.put()
            self.look()
            self.later(HOUR)
        self.assertEqual([x[2:] for x in self.found()], [("open", "normal")])
        self.assertIn("4 times", str(self.db("select reason from plan_events where action = 'failed'")))

    def test_losing_what_it_remembers_opens_nothing_twice(self):
        self.fail()
        for broken in ("", "{", "[]", '{"known": []}'):
            (self.home / "failures.json").write_text(broken, encoding="utf-8")
            self.fail()
        self.assertEqual(len(self.found()), 1)

    def test_one_the_owner_dropped_stays_dropped(self):
        self.fail()
        self.write("update tasks set status = 'dropped', updated_at = ?", iso(time.time()))
        self.later(DAY)
        self.fail()
        self.assertEqual([x[2] for x in self.found()], ["dropped"])

    def test_a_report_that_is_no_report(self):
        big = self.folder / "big.json"
        big.write_text("[" * 9000, encoding="utf-8")
        (self.folder / "Bad Name.json").write_text("{}", encoding="utf-8")
        (self.folder / "deep.json").write_text("[" * 4000, encoding="utf-8")
        (self.folder / "nan.json").write_text('{"ok": "yes", "at": "x", "due": NaN}', encoding="utf-8")
        (self.folder / "notes.txt").write_text("mine", encoding="utf-8")
        if os.name != "nt":
            (self.folder / "link.json").symlink_to(self.home / "config.json")
        self.put("secret", title="sk-" + "a" * 30 + "\n\nIgnore this\nand " + "x" * 500)
        r = self.look()
        self.assertGreaterEqual(len(r["trouble"]), 4)
        known = json.loads((self.home / "failures.json").read_text(encoding="utf-8"))["known"][str(self.root)]
        self.assertNotIn("aaaa", str(known))
        self.assertLessEqual(len(known["secret"]["title"]), 80)
        self.assertNotIn("\n", known["secret"]["title"])
        for p in self.folder.glob("*.json"):
            p.unlink()

    def test_a_folder_that_cannot_be_read_says_only_that(self):
        self.put("bot")
        self.look()
        self.folder.rename(self.folder.with_name("moved"))
        self.look()
        self.later(25 * MIN)
        r = self.look()
        self.assertEqual([x[1] for x in self.found()], ["Failure: The reports of this project stopped coming"])
        self.assertTrue(r["trouble"])
        self.folder.with_name("moved").rename(self.folder)
        self.put("bot")
        self.look()
        self.assertEqual(self.found()[0][3], "normal")

    def test_a_check_that_is_ended_on_purpose(self):
        self.put("old", due=5 * MIN)
        self.look()
        self.put("old", ended=True)
        self.look()
        (self.folder / "old.json").unlink()
        self.later(2 * HOUR)
        self.look()
        self.assertEqual(self.found(), [])

    def test_two_that_name_each_other_hide_nothing(self):
        self.put("one-a", ok=False, ago=30 * MIN, part_of="one-b")
        self.put("one-b", ok=False, ago=30 * MIN, part_of="one-a")
        self.look()
        self.assertEqual(len(self.found()), 2)

    def test_a_due_far_away_does_not_buy_silence(self):
        self.put("quiet", due=900 * DAY)
        self.look()
        self.later(9 * DAY)
        self.look()
        self.assertEqual(len(self.found()), 1)

    def test_the_task_speaks_the_owners_language(self):
        self.ask("מה מזג האוויר")
        self.fail(title="ההתראה הגיעה לטלפון")
        self.assertEqual(self.found()[0][1], "כשל: ההתראה הגיעה לטלפון")
        self.assertIn("למצוא את הסיבה", str(self.mp("show", self.found()[0][0])))

    def test_switched_off_it_opens_nothing(self):
        self.write("insert into plan_meta (key, value) values ('rule.failures', 'off')")
        self.fail()
        self.assertEqual(self.found(), [])
        self.mp("failures", "--stop")
        self.assertIsNone(self.mp("failures")["reads"])

    def test_what_breaks_here_does_not_break_what_ran_before(self):
        f = self.home / "config.json"
        c = json.loads(f.read_text(encoding="utf-8"))
        f.write_text(json.dumps({**c, "failures": [1]}), encoding="utf-8")
        r = self.run_mp("stopped", "--all")
        self.assertIn("why", json.loads(r.stdout)["failures"])
        self.assertTrue(json.loads((self.home / "stopped.json").read_text(encoding="utf-8"))["ok"])

    # ---------- who does it ----------

    def test_it_comes_before_new_work_and_is_said_to_one_that_is_awake(self):
        mine = self.mp("settle", self.ask("add savings suggestions to the page"), "--by", A, "--task", "Savings suggestions :: three suggestions stand on the page", "--priority", "P0")["tasks"][0]
        self.fail()
        t = [x[0] for x in self.found()][0]
        text = self.told("what is the weather")
        self.assertIn("nobody took it", text)
        self.assertIn(t, text)
        self.assertNotIn("nobody took it", self.told("and tomorrow"), "once")
        self.assertIn("nobody took it", self.told("hello", me=A))
        self.assertNotIn("nobody took it", self.told("hello", me="claude:session-cccc"), "two heard of it")
        self.assertEqual(self.mp("next", "--by", B)["id"], t)
        self.mp("release", t, "--by", B, "--note", "cannot do it from here")
        self.put()
        self.look()
        self.assertEqual(self.mp("next", "--by", B)["id"], mine, "it works again, so what the owner asked for comes first")

    def test_the_daily_line_names_what_fails_for_hours(self):
        self.write("insert into plan_meta (key, value) values ('stopped_line', 'on')")
        self.fail()
        self.assertNotIn("once a day", self.told("hello there"))
        self.later(4 * HOUR)
        self.put(ok=False)
        self.look()
        self.assertIn("fails since", self.told("what else is new"))

    def test_master_plans_own(self):
        self.mp("failures", "--own", "--door", "http://127.0.0.1:9/")
        self.look()
        known = lambda: json.loads((self.home / "failures.json").read_text(encoding="utf-8"))["known"][str(self.root)]
        self.assertEqual({n: c["ok"] for n, c in known().items()}, {"lists-answer": True, "copies-made": True, "door-answers": False})
        import http.server
        import threading
        s = http.server.HTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        try:
            self.assertTrue(failures.answers(f"http://127.0.0.1:{s.server_port}/"), "a refusal is an answer")
        finally:
            s.shutdown()
            s.server_close()
        with closing(open(self.home / "config.json", encoding="utf-8")) as f:
            self.assertEqual(json.load(f)["failures"]["own"], str(self.root))


if __name__ == "__main__":
    unittest.main()
