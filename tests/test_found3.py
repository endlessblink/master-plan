"""The fourth round of the independent testers, kept so that it stays fixed: turning off and on, two computers, a yes that was not one, and messages
the server would not store."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent / "plan")]
import backup  # noqa: E402
import test_found2  # noqa: E402
import test_plan as tp  # noqa: E402
from test_found2 import POSIX, kill  # noqa: E402

A, B, PLAN, CHAN, wake = tp.A, tp.B, tp.PLAN, tp.CHAN, tp.wake


def dbq(root,q,*a):
    c=sqlite3.connect(root/".watchpost"/"db.sqlite"); x=c.execute(q,a).fetchall(); c.close(); return x
class Off(tp.Case):
    def setUp(self): super().setUp(); self.mp("start"); self.home=self.tmp/"home"
    def say(self,text,me=A,**k): return self.hook("UserPromptSubmit",me=me,prompt=text,**k)
    def rid(self): return self.db("select id from requests order by rowid desc limit 1")[0][0]
    def off(self,text): self.say(text); return self.run_mp("off","--request",self.rid(),"--by",A,"--why","the owner asked for it")
    def test_o1_off_and_on(self):
        self.ready_task(); r=self.off("turn off master plan in project"); self.assertEqual(r.returncode,0,r.stderr); self.say("while it is off"); self.mp("start"); self.say("after it is on")
        t=[x[0] for x in self.db("select text from requests")]; self.assertNotIn("while it is off",t); self.assertIn("after it is on",t); self.assertEqual(self.db("select count(*) from tasks"),[(1,)])
    def test_o2_task_written_by_hand_while_off(self):
        self.ready_task(); self.off("turn off master plan in project"); p=self.root/"MASTER_PLAN.md"; p.write_text(p.read_text(encoding="utf-8").replace("## ","- [ ] T-050 a task written by hand meanwhile\n\n## ",1),encoding="utf-8"); self.mp("start"); self.say("something new")
        self.assertIn("a task written by hand meanwhile"," ".join(x[0] for x in self.db("select text from requests")+self.db("select title from tasks"))+p.read_text(encoding="utf-8"))
    def test_o3_not_asked_off(self):
        r=self.off("please don't break the master plan when you fix the login page"); self.assertNotEqual(r.returncode,0,r.stdout[:200]+r.stderr[:300])
    def test_o3b_not_asked_off_he(self):
        r=self.off("תוסיף את זה למאסטר פלן בלי לשנות את הסדר"); self.assertNotEqual(r.returncode,0,r.stdout[:200]+r.stderr[:300])
    def test_o4_css_rule(self):
        self.say("please stop using the old css rules on the page"); self.no("rule","proof","off","--request",self.rid(),"--by",A)
    def test_o5_wait_with_a_message_aside(self):
        f=(self.root/".watchpost"/"db.lock").open("a+"); backup.lock(f,None); self.say("a message that was saved aside"); backup.unlock(f); f.close(); self.off("turn off master plan in project"); self.mp("start"); self.hook("Stop"); self.assertIn(("a message that was saved aside",),self.db("select text from requests"))
    def test_d1_only_on_mobile(self):
        self.say("please add an export button"); self.mp("settle","R-001","--by",A,"--task","Export button :: the file downloads fine"); time.sleep(1.1); self.say("remove the export button on mobile"); self.no("drop","T-001","--by",A,"--why","the owner asked for that","--request","R-002")
    def yes(self,text):
        self.ready_task(); self.mp("done","T-001",*self.PROOF,"--try","press export in Safari","--by",A); self.say(text); return self.run_mp("approve","T-001","--request",self.rid(),"--by",A)
    def yn(self,text): r=self.yes(text); self.assertNotEqual(r.returncode,0,r.stdout[:300])
    def test_y1_only_in_chrome(self): self.yn("it works only in Chrome")
    def test_y2_only_he(self): self.yn("עובד רק בכרום")
    def test_y3_almost(self): self.yn("almost works")
    def test_y4_when(self): self.yn("ok I will test the export")
    def test_y5_sure(self): self.yn("ok, go on with the export")
    def test_y6_he_later(self): self.yn("טוב, אנסה את הייצוא אחר כך")
    def test_y7_nearly_he(self): self.yn("עובד חלקית")
    def test_y8_sometimes(self): self.yn("works sometimes")
    def test_c1_compare_message_with_a_key(self):
        from datetime import datetime,timezone
        text="here is the key ghp_"+"a1B2c3D4e5"*3+" please save it"; self.say(text); now=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"); u=self.tmp/"user"
        slug="".join(c if c.isalnum() and c.isascii() else "-" for c in str(self.root)); f=u/".claude"/"projects"/slug/"s.jsonl"; f.parent.mkdir(parents=True); f.write_text(json.dumps({"type":"user","uuid":"u1","timestamp":now,"cwd":str(self.root),"message":{"content":text}})+"\n",encoding="utf-8")
        r=self.run_mp("compare","--by",A,env={"HOME":str(u)}); self.assertEqual(self.db("select count(*) from requests"),[(1,)],r.stdout+r.stderr[-200:])
    # --- links, taking over
    def back(self,h=3):
        c=sqlite3.connect(self.root/".watchpost"/"db.sqlite")
        try: c.create_function("master_plan_here",0,lambda:1)
        except Exception: pass
        s=f"-{h} hours"
        for t,cols in (("requests",("at","closed_at")),("session_seen",("at",)),("request_also",("at","settled_at")),("link_checks",("at",))):
            for x in cols: c.execute(f"update {t} set {x}=strftime('%Y-%m-%dT%H:%M:%SZ',{x},?) where {x} is not null",(s,))
        c.execute("update plan_meta set value=strftime('%Y-%m-%dT%H:%M:%SZ',value,?) where key='links_asked_at'",(s,)); c.commit(); c.close()
    def test_t1_passed_on_until_somebody_settles(self):
        self.say("please add an export button",me="claude:sess-0000"); held=[]
        for i in range(1,6):
            self.back(); o=self.say(f"good morning number {i} please paint fence {i}",me=f"claude:sess-000{i}"); held.append("export button" in str(o)); rid=self.rid(); self.mp("settle",rid,"--by",f"claude:sess-000{i}","--nothing","the fence was painted by someone else"); 
            for _ in range(3): b=self.hook("Stop",me=f"claude:sess-000{i}")
        self.assertEqual(held,[True]*5); self.assertEqual(self.db("select state from requests where id='R-001'"),[("new",)])
    def test_t2_many_left(self):
        for i in range(9): self.say(f"please fix page number {i}",me=f"claude:olds-000{i}")
        self.back(); o=self.say("hello there please help",me=B); st=self.hook("Stop",me=B); s=self.hook("SessionStart",me="claude:sess-0099"); self.assertIn("page number 8",str(s)+self.plan())
    def test_t3_wrong_link_comes_back(self):
        self.say("please add an export button to the orders page"); self.mp("settle","R-001","--by",A,"--task","Export button :: the file downloads fine"); self.back(); o=self.say("another conversation begins here",me=B); self.assertIn("second look",str(o))
        self.mp("link","R-001","T-001","--by",B,"--wrong","--why","this task is about another export entirely"); self.assertEqual(self.db("select state from requests where id='R-001'"),[("new",)]); self.assertIn("R-001",str(self.hook("Stop",me=B)))
    def test_t4_wrong_leaves_a_closed_task_message(self):
        self.say("please add an export button to the orders page"); self.mp("settle","R-001","--by",A,"--task","Export button :: the file downloads fine"); self.mp("done","T-001",*self.PROOF,*self.HIDDEN,"--by",A); self.mp("link","R-001","T-001","--by",B,"--right","--why","the task adds exactly that button"); self.assertEqual(self.db("select verdict from link_checks"),[("right",)])
        self.no("link","R-001","T-001","--by",A,"--wrong","--why","I changed my mind about this")
    def test_t5_settled_by_one_owner_of_two(self):
        self.say("please add an export button"); self.back(); self.say("please paint the fence",me=B); self.mp("settle","R-001","--by",B,"--nothing","it was there already on the page"); self.assertNotIn("R-001",str(self.hook("Stop")))
    def test_p1_commands(self):
        import hook; m=str(PLAN/"mp.py"); bad=[]
        for c in (f'python3 "{m}" today; rm x',f'python3 "{m}" today && id',f'python3 "{m}" report --text "$(id)"',f'python3 "{m}" today > /tmp/x',f'X=1 python3 "{m}" today',f'python3 -c "x" "{m}" today',f'python3 "{m}" off',f'python3 "{m}" share',f'python3 "{m}" --cwd today off',f'python3 "{m}" --cwd=/x off',f'python3 "{m}" today\nrm x',f'python3 "{m}" restore',f'python3 "{m}"today x',f'python3 "{m}" drop T-1',f'python3 "{m}" --cwd x today | sh',f'/tmp/python3 "{m}" today',f'python3 "{m}" today &'):
            if hook.own_command({"tool_input":{"command":c}}): bad.append(c.replace(m,"mp"))
        self.assertEqual(bad,[]); self.assertTrue(hook.own_command({"tool_input":{"command":f'python3 "{m}" today'}}))
    def test_q1_done_by_hand_while_off(self):
        self.ready_task("Export button"); self.ready_task("Print button"); self.off("turn off master plan in project"); p=self.root/"MASTER_PLAN.md"; t=p.read_text(encoding="utf-8"); l=[x for x in t.splitlines() if "Print button" in x]; p.write_text("\n".join(x for x in t.splitlines() if x not in l)+"\n",encoding="utf-8"); s=self.mp("start"); self.say("hello there again please"); o=" ".join(x[0] for x in self.db("select text from requests")); self.assertTrue("removed" in o and "Print button" in o or "Print button" in json.dumps(s),"the owner took it out by hand and nobody hears")
    def test_q2_messages_do_not_become_tasks(self):
        for i in range(3): self.say(f"please fix page number {i}",me=f"claude:sess-000{i}")
        self.off("turn off master plan in project"); self.mp("start"); self.assertEqual(self.db("select id,title from tasks"),[])
    def test_q3_many_times(self):
        self.ready_task()
        for i in range(3): self.off("turn off master plan in project"); self.mp("start")
        self.assertEqual(self.db("select count(*) from tasks"),[(1,)])
class Folder(tp.Case):
    def test_a_message_longer_than_a_command_line_and_in_hebrew(self):
        import door
        self.mp("start")
        text = "עברית 🙈 " * 30000
        r = door.child("mp.py", ["--cwd", str(self.root), "report", "--message", "cmsg_01LongOne", "--by", A, "--text", text], "", {"MASTER_PLAN_HOME": self.env["MASTER_PLAN_HOME"], "MASTER_PLAN_LOCAL": "1"})
        self.assertEqual(r.returncode, 0, r.stderr[-300:])
        self.assertEqual(dbq(self.root, "select text from requests")[0][0], text.strip())

    def test_the_same_event_twice_when_the_second_had_to_wait(self):
        import rules
        self.mp("start")
        began = lambda s: {"MASTER_PLAN_AT": f"2026-12-25T10:00:{s:02d}Z"}
        c = sqlite3.connect(self.root / ".watchpost" / "db.sqlite")
        c.row_factory = sqlite3.Row
        for at, n in ((0, 1), (1, 1), (9, 2)):  # the second hook began with the first and was let in long after; the third is a message of its own
            with mock.patch.dict(os.environ, began(at)):
                rules.record_request(c, "please add one", A)
            self.assertEqual(c.execute("select count(*) from requests").fetchone()[0], n)
        c.close()

    def test_a_folder_with_a_hebrew_name(self):
        here = self.tmp / "הפרויקט של אבא 📁" / "sub"
        here.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(here.parent)], env=self.env, check=True)
        self.mp("start", cwd=here)
        self.hook("UserPromptSubmit", prompt="תצבע את הגדר", cwd=here)
        self.assertEqual(dbq(here.parent, "select text from requests"), [("תצבע את הגדר",)])
        self.assertIn("תצבע את הגדר", (here.parent / "MASTER_PLAN.md").read_text(encoding="utf-8"))
        self.assertEqual(self.run_mp("doctor", cwd=here).returncode, 0)


class Chan(tp.Elsewhere):
    HOOK_WAIT = "8"  # as in use: here the server is silent on purpose
    def test_m1_off_then_on_the_cloud_is_back_or_told(self):
        self.there("UserPromptSubmit",prompt=wake("turn off master plan in project",mid="cmsg_AAAAo1")); r=self.mp("off","--by",A,"--request","R-001","--why","asked by the owner"); s=self.mp("start"); o=self.there("UserPromptSubmit",prompt=wake("please paint the fence blue",mid="cmsg_AAAAo2")); self.assertTrue(self.db("select 1 from requests where text like '%fence%'"),(r,s,o)); self.assertEqual(s["channels"],[CHAN])
    def test_m3_edited_while_the_line_was_down(self):
        dead={"MASTER_PLAN_URL":"http://127.0.0.1:9"}
        for text in ("paint the fence blue","paint the fence green"): self.there("UserPromptSubmit",prompt=wake(text,mid="cmsg_AAAAe1"),env=dead)
        self.there("UserPromptSubmit",me=B,prompt='<project_claude_message session="s" thread_id="cmsg_AAAAt9"><relay from="coordinator" session="s"><cited author="user" id="cmsg_AAAAe1">paint the fence green</cited><note>take it</note></relay></project_claude_message>')
        self.there("Stop"); self.assertEqual(self.db("select text from requests"),[("paint the fence green",)])
    def test_m2_moved_to_another_disk(self):
        new=self.tmp/"new"; shutil.copytree(self.root,new); tp.gone(self.root); self.hook("SessionStart",cwd=new); o=self.there("UserPromptSubmit",prompt=wake("please paint the fence blue",mid="cmsg_AAAAo2")); n=dbq(new,"select count(*) from requests where text like '%fence%'"); d=self.run_mp("doctor",cwd=new)
        self.assertTrue(n==[(1,)] or "goes to" in d.stdout or "--moved-here" in d.stdout or "NOT" in str(o),(n,str(o)[:400],d.stdout[-300:],self.err[-200:],self.root.exists()))
    def test_x1_codex_say(self):
        import codex_cloud; f=self.away/".master-plan"/"say.py"; f.parent.mkdir(); f.write_text(codex_cloud.SCRIPT%True,encoding="utf-8"); r=subprocess.run([sys.executable,str(f)],input="לצבוע את הגדר \"בכחול\" $HOME",text=True,encoding="utf-8",capture_output=True,cwd=self.away,env={**self.env,"MASTER_PLAN_URL":self.url,"MASTER_PLAN_KEY":self.key})
        self.assertEqual(self.db("select text from requests"),[("לצבוע את הגדר \"בכחול\" $HOME",)],r.stdout+r.stderr)
class Join(test_found2.Moving):
    def setUp(self):
        super().setUp(); self.e2={"MASTER_PLAN_HOME":str(self.tmp/"home2")}; self.lap=self.tmp/"laptop"; shutil.copytree(self.root/".git",self.lap/".git"); self.at=("--url",f"http://127.0.0.1:{self.line.port}","--admin",str(self.admin))
    def join(self): return self.run_mp("join","--name","shop",*self.at,cwd=self.lap,env=self.e2)
    def say2(self,t,me=B): return self.hook("UserPromptSubmit",me=me,prompt=t,cwd=self.lap,env=self.e2)
    def test_j1_off_then_join_does_not_reopen_the_past(self):
        self.mp("start",cwd=self.lap,env=self.e2); self.say2("please fix the old laptop page"); self.mp("settle","R-001","--by",B,"--answered","it was fixed a long time ago","--no-work",cwd=self.lap,env=self.e2); self.say2("turn off master plan in laptop"); self.mp("off","--by",B,"--request","R-002","--why","asked by the owner",cwd=self.lap,env=self.e2)
        r=self.join(); self.assertEqual(r.returncode,0,r.stderr[-300:]); self.run_mp("sync",cwd=self.lap,env=self.e2); self.assertEqual(self.there("select text,state from requests where state='new'"),[],r.stderr[-400:])
    def test_j2_cut_then_again(self):
        self.cut(); a=self.join(); self.line.state="up"; b=self.join(); self.assertEqual(b.returncode,0,a.stderr[-200:]+"|"+b.stderr[-300:]); self.say2("written on the laptop"); self.assertIn(("written on the laptop",),self.there("select text from requests"))
    def test_j3_killed(self):
        bad=[]
        for i in range(14):
            lap=self.tmp/f"l{i}"; shutil.copytree(self.root/".git",lap/".git"); e={"MASTER_PLAN_HOME":str(self.tmp/f"h{i}")}
            p=subprocess.Popen([sys.executable,str(PLAN/"mp.py"),"join","--name","shop",*self.at],cwd=lap,env={**self.env,**e},stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True); time.sleep(.12+i*.06); kill(p) if p.poll() is None else p.wait()
            r=self.run_mp("join","--name","shop",*self.at,cwd=lap,env=e); self.hook("UserPromptSubmit",me=B,prompt=f"from laptop {i} please",cwd=lap,env=e); self.run_mp("sync",cwd=lap,env=e)
            if not self.there("select 1 from requests where text=?",f"from laptop {i} please") or r.returncode and "already" not in r.stderr: bad.append((i,r.stderr[-200:]))
        self.assertEqual(bad,[])
    def test_j6_a_first_start_that_was_killed_early_is_simply_done_again(self):
        for i, sql in enumerate((None, "pragma journal_mode=wal", "create table meta(x)")):
            for how in ("join", "start"):
                with self.subTest(sql=sql, how=how):
                    lap, e = self.tmp / f"k{how}{i}", {"MASTER_PLAN_HOME": str(self.tmp / f"kh{how}{i}")}
                    shutil.copytree(self.root / ".git", lap / ".git")
                    (lap / ".watchpost").mkdir()
                    c = sqlite3.connect(lap / ".watchpost" / "db.sqlite")
                    c.execute(sql) if sql else (lap / ".watchpost" / "db.sqlite").touch()
                    c.commit(), c.close()
                    r = self.run_mp(*(("join", "--name", "shop", *self.at) if how == "join" else ("start",)), cwd=lap, env=e)
                    self.assertEqual(r.returncode, 0, r.stderr[-300:])
                    self.hook("UserPromptSubmit", me=B, prompt=f"message {i} from here", cwd=lap, env=e)
                    self.assertEqual(dbq(lap, "select count(*) from requests where text = ?", f"message {i} from here"), [(1,)])

    def test_j7_what_is_typed_after_a_join_that_was_killed_goes_along(self):
        import textwrap
        early = textwrap.dedent("""
            import sys, os
            sys.path.insert(0, sys.argv.pop(1))
            import mp, shared, master_plan
            real = shared.run_here
            def stop(*a):
                real(*a)
                os._exit(9)
            shared.run_here = stop
            sys.exit(mp.main())""")
        r = subprocess.run([sys.executable, "-c", early, str(PLAN), "join", "--name", "shop", *self.at], cwd=self.lap, env={**self.env, **self.e2}, capture_output=True)
        self.assertEqual(r.returncode, 9, r.stderr)
        self.say2("typed after the kill please")
        r = self.join()
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        self.assertEqual(self.there("select count(*) from requests where text = 'typed after the kill please'"), [(1,)])

    def test_j5_killed_in_the_middle_of_a_write(self):
        d=self.lap/".watchpost"/"db.sqlite"; self.mp("start",cwd=self.lap,env=self.e2); self.say2("turn off master plan in laptop"); self.mp("off","--by",B,"--request","R-001","--why","asked by the owner",cwd=self.lap,env=self.e2)
        subprocess.run([sys.executable,"-c",f"import sqlite3,os;c=sqlite3.connect({str(d)!r});c.execute('pragma journal_mode=delete');c.execute('pragma cache_size=2');c.execute('create table t(x)');c.commit();c.execute('begin');c.executemany('insert into t values(?)',[('x'*3000,)]*300);os._exit(1)"])
        self.assertTrue(d.with_name("db.sqlite-journal").exists()); r=self.join(); self.assertEqual(r.returncode,0,r.stderr[-300:])
    def test_j4_two_computers_without_connection(self):
        self.join(); self.cut()
        for i in range(4):
            self.hook("UserPromptSubmit",prompt=f"desk message {i} please"); self.say2(f"laptop message {i} please"); self.mp("task",f"desk{i} thing","--done-when","it is seen","--by",A); self.mp("task",f"lap{i} thing","--done-when","it is seen","--by",B,cwd=self.lap,env=self.e2)
        self.line.state="up"; self.run_mp("sync"); self.run_mp("sync",cwd=self.lap,env=self.e2); self.run_mp("sync"); self.same(); self.assertEqual(self.there("select count(*),count(distinct text) from requests"),[(8,8)]); self.assertEqual(self.there("select count(*),count(distinct title) from tasks"),[(9,9)])
    def test_j5_same_task_from_two_computers(self):
        self.join(); self.cut(); self.mp("edit",self.first,"--title","from the desk","--by",A,"--why","better name"); self.mp("edit",self.first,"--title","from the laptop","--by",B,"--why","better name",cwd=self.lap,env=self.e2); self.line.state="up"; self.run_mp("sync"); self.run_mp("sync",cwd=self.lap,env=self.e2)
        self.assertEqual(self.there("select title from tasks where id=?",self.first),[("from the desk",)]); self.assertEqual(self.there("select count(*) from conflicts where state='open'"),[(1,)])
    def test_k1_commands_while_share_runs(self):
        bad=[]
        for k in range(4):
            r=self.fresh(f"kk{k}"); s=subprocess.Popen([sys.executable,str(PLAN/"mp.py"),"share","--name",f"kk{k}",*self.at],cwd=r,env=self.env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True); qs=[]
            for i in range(8): qs.append(subprocess.Popen([sys.executable,str(PLAN/"mp.py"),"task",f"thing number {i}","--done-when","it is seen here","--by",A],cwd=r,env=self.env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)); time.sleep(.12)
            o=[(q.communicate(),q.returncode) for q in qs]; so=s.communicate()[0]; self.run_mp("sync",cwd=r); n=self.far(f"kk{k}","select count(*),count(distinct title) from tasks"); ok=sum(x[1]==0 for x in o)
            if s.returncode or n!=[(ok,ok)]: bad.append((k,s.returncode,n,ok,so[-200:],[x[0][1][-200:] for x in o if x[1]]))
        self.assertEqual(bad,[])
    def test_n1_server_in_trouble_for_a_while(self):
        self.line.state="poison"; self.hook("UserPromptSubmit",prompt="this is the poison message please"); [self.run_mp("sync") for _ in range(8)]; self.line.state="up"; r=self.run_mp("sync"); o=self.hook("SessionStart",me=B); self.assertIn(("this is the poison message please",),self.there("select text from requests"),"never sent again; told: "+str("not-stored" in str(o)+r.stdout))


class Leaving(test_found2.Moving):
    """Two computers, one list. What one does with its own connection does not touch the other."""

    def setUp(self):
        super().setUp()
        self.two, self.e2 = self.tmp / "two", {"MASTER_PLAN_HOME": str(self.tmp / "home2")}
        shutil.copytree(self.root / ".git", self.two / ".git")
        self.at = ("--url", f"http://127.0.0.1:{self.line.port}", "--admin", str(self.admin))
        self.mp("join", "--name", "shop", *self.at, cwd=self.two, env=self.e2)

    def second(self, *a):
        return self.mp(*a, cwd=self.two, env=self.e2)

    def test_one_computer_leaves_and_the_other_goes_on(self):
        r = self.second("unshare")
        self.assertIn("stays on the server", r["note"])
        self.mp("task", "Written at home", "--done-when", "it is seen here", "--by", A)
        self.mp("sync")
        self.assertIn(("Written at home",), self.there("select title from tasks"))
        self.second("task", "Written at work", "--done-when", "it is seen here", "--by", B)
        self.assertNotIn(("Written at work",), self.there("select title from tasks"))
        self.no("unshare", cwd=self.two, env=self.e2, says="only here")

    def test_what_was_written_apart_comes_along(self):
        self.second("unshare")
        t = self.second("task", "Written at work", "--done-when", "it is seen at home", "--by", B)["id"]
        self.hook("UserPromptSubmit", me=B, prompt="please paint the gate too", cwd=self.two, env=self.e2)
        self.mp("task", "Written at home", "--done-when", "it is seen here", "--by", A)  # the same number there
        self.assertIn("join --name shop", self.second("start").get("server", "") or self.run_mp("today", cwd=self.two, env=self.e2).stdout)
        out = self.run_mp("join", "--name", "shop", "--by", B, cwd=self.two, env=self.e2)
        r = json.loads(out.stdout)
        self.assertEqual(set(r["brought_along"]) & {t}, {t}, out.stderr)
        self.assertEqual(self.there("select count(*) from tasks where title in ('Written at work', 'Written at home')"), [(2,)])
        self.assertEqual(self.there("select count(*), max(state) from requests where text = 'please paint the gate too'"), [(1, "new")])
        self.assertEqual(sorted(dbq(self.two, "select id, title from tasks")), sorted(self.there("select id, title from tasks")))
        self.assertNotIn("left the shared list", self.run_mp("today", cwd=self.two, env=self.e2).stdout)
        self.second("sync")
        self.assertEqual(self.there("select count(*) from tasks where title = 'Written at work'"), [(1,)])

    def test_a_join_that_was_killed_goes_on_later(self):
        self.second("unshare")
        said = [f"apart number {i} please" for i in range(6)]
        for x in said:
            self.hook("UserPromptSubmit", me=B, prompt=x, cwd=self.two, env=self.e2)
        self.second("task", "Written at work", "--done-when", "it is seen at home", "--by", B)
        there = lambda: self.there("select text from requests where text like 'apart number%' order by text")
        p = subprocess.Popen([sys.executable, str(PLAN / "mp.py"), "join", "--name", "shop"], cwd=self.two, env={**self.env, **self.e2}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        for _ in range(600):
            if len(there()) >= 2:
                break
            time.sleep(0.03)
        kill(p)
        self.assertLess(len(there()), 6)
        self.assertIn("still on its way", str(self.hook("SessionStart", me=B, cwd=self.two, env=self.e2)))
        for _ in range(4):
            self.hook("Stop", me=B, cwd=self.two, env=self.e2)
        self.second("sync")
        self.assertEqual(there(), [(x,) for x in said], "each of them once")
        self.assertEqual(self.there("select count(*) from tasks where title = 'Written at work'"), [(1,)])

    def test_work_on_a_shared_task_while_apart_is_named(self):
        self.second("unshare")
        self.second("done", "T-001", *tp.Case.PROOF, *tp.Case.HIDDEN, "--by", B)
        self.hook("UserPromptSubmit", me=B, prompt="please paint the gate too", cwd=self.two, env=self.e2)
        rid = dbq(self.two, "select id from requests where text like '%gate%'")[0][0]
        self.second("settle", rid, "--task", "Paint the gate :: the gate is green", "--by", B)
        r = self.second("join", "--name", "shop")  # without the name of a conversation, as in a script
        self.assertIn("T-001", str(r["changed_while_apart_and_NOT_taken_over"]))
        self.assertIn("NOT in the shared list", r["note"])
        self.assertNotIn("only_in_the_file", r)
        self.assertEqual(self.there("select r.state, t.title from requests r join request_tasks q on q.request_id = r.id join tasks t on t.id = q.task_id where r.text like '%gate%'"), [("linked", "Paint the gate")])

    def test_a_renamed_folder_keeps_a_message_the_server_refused(self):
        self.line.state = "poison"
        self.hook("UserPromptSubmit", me=B, prompt="this is the poison message please", cwd=self.two, env=self.e2)
        for _ in range(6):
            self.run_mp("sync", cwd=self.two, env=self.e2)
        new = self.tmp / "two, renamed"
        self.two.rename(new)
        self.two = new
        self.line.state = "up"
        self.second("sync")
        self.assertEqual(self.there("select count(*) from requests where text = 'this is the poison message please'"), [(1,)])
        self.assertIn(("this is the poison message please",), dbq(new, "select text from requests"))

    def test_off_and_start_again_says_where_the_list_is(self):
        self.hook("UserPromptSubmit", me=B, prompt="turn off master plan in two", cwd=self.two, env=self.e2)
        rid = self.there("select id from requests where text like 'turn off%'")[0][0]
        self.assertIn("join --name shop", self.second("off", "--by", B, "--request", rid, "--why", "the owner asked")["back"])
        self.assertIn("join --name shop", self.second("start")["server"])
        self.assertIn("left the shared list", self.run_mp("today", cwd=self.two, env=self.e2).stdout)
        self.assertEqual(self.second("join", "--name", "shop")["project"], "shop")

    def test_off_without_connection_changes_nothing(self):
        self.hook("UserPromptSubmit", me=B, prompt="turn off master plan in two", cwd=self.two, env=self.e2)
        rid = self.there("select id from requests where text like 'turn off%'")[0][0]
        self.line.state = "cut"
        self.no("off", "--by", B, "--request", rid, "--why", "the owner asked", cwd=self.two, env=self.e2, says="still on")
        self.assertEqual(dbq(self.two, "select state from requests where id = ?", rid), [("new",)])
        self.line.state = "up"
        self.second("off", "--by", B, "--request", rid, "--why", "the owner asked")

    def test_leaving_names_what_never_reached_the_server(self):
        self.line.state = "poison"
        self.hook("UserPromptSubmit", prompt="this is the poison message please")
        for _ in range(6):
            self.run_mp("sync")
        self.assertIn("poison message", self.mp("unshare")["note"])

    def test_the_name_of_a_message_that_stepped_aside_goes_on_working(self):
        self.line.state = "poison"
        self.hook("UserPromptSubmit", prompt="this is the poison message please")
        for _ in range(6):
            self.run_mp("sync")
        rid = self.db("select id from requests")[0][0]
        self.assertTrue(rid.startswith("R-9"), rid)
        self.line.state = "up"
        self.run_mp("sync")
        self.mp("settle", rid, "--by", A, "--task", "Poison thing :: the message is handled well", "--because", "it is that very thing")
        self.assertEqual(self.there("select id, state from requests"), [("R-001", "linked")])

    def test_the_computer_that_receives_keeps_a_fresh_copy(self):
        self.mp("task", "Written at home", "--done-when", "it is seen here", "--by", A)
        self.second("sync")
        d = self.run_mp("doctor", cwd=self.two, env=self.e2).stdout
        self.assertNotIn("the backup has", d)

    def test_off_on_a_shared_project_leaves_only_this_computer(self):
        self.hook("UserPromptSubmit", me=B, prompt="turn off master plan in two", cwd=self.two, env=self.e2)
        rid = self.there("select id from requests where text like 'turn off%'")[0][0]
        self.second("off", "--by", B, "--request", rid, "--why", "the owner asked for it")
        self.assertEqual(self.there("select state from requests where id = ?", rid), [("answered",)])
        self.mp("task", "Written at home", "--done-when", "it is seen here", "--by", A)
        self.assertIn(("Written at home",), self.there("select title from tasks"))
        self.assertEqual(self.hook("UserPromptSubmit", me=B, prompt="nobody records this", cwd=self.two, env=self.e2), {})

    def test_off_finds_the_message_whose_answer_was_lost_on_the_way_here(self):
        self.line.state = "lost"  # the server has it, and this computer does not know
        self.hook("UserPromptSubmit", me=B, prompt="turn off master plan in two", cwd=self.two, env=self.e2)
        self.line.state = "up"
        rid = self.there("select id from requests where text like 'turn off%'")[0][0]
        self.second("off", "--by", B, "--request", rid, "--why", "the owner asked for it")
        self.assertEqual(self.there("select state from requests where id = ?", rid), [("answered",)])

    def test_taking_it_off_the_server_needs_the_owners_words_and_the_other_is_told(self):
        self.no("unshare", "--remove-from-server", "--by", A)
        self.hook("UserPromptSubmit", prompt="please add an export button")
        rid = self.there("select id from requests")[0][0]
        self.no("unshare", "--remove-from-server", "--by", A, "--request", rid, says="delete shop from the task server")
        self.cut("lost")  # stored there, and the answer does not come: the number is not known here yet
        self.hook("UserPromptSubmit", prompt="Delete shop from the task server.")
        rid = self.there("select id from requests order by rowid desc limit 1")[0][0]
        self.no("unshare", "--remove-from-server", "--by", A, "--request", rid, says="not known on this computer yet; nothing was lost")
        self.line.state = "up"
        self.assertIn("1 other computer", self.mp("unshare", "--remove-from-server", "--by", A, "--request", rid)["note"])
        self.second("task", "Written later", "--done-when", "it is seen here", "--by", B)
        d = self.run_mp("doctor", cwd=self.two, env=self.e2)
        self.assertIn("no longer on the task server", d.stdout)
        self.assertNotEqual(d.returncode, 0)
        self.assertIn("no longer on the task server", str(self.hook("SessionStart", me=B, cwd=self.two, env=self.e2)))
        self.assertIn("list of its own", self.second("unshare")["note"])
        self.assertEqual(dbq(self.two, "select count(*) from tasks where title = 'Written later'"), [(1,)])


class Before(tp.Case):
    """A project that is off is left as it is."""

    def test_reading_creates_nothing(self):
        for c in ("today", "requests"):
            self.no(c, says="not on master-plan")
        self.assertFalse((self.root / ".watchpost").exists())

    def test_a_cleaned_folder_does_not_look_alive(self):
        self.mp("start")
        self.ready_task()
        self.hook("UserPromptSubmit", prompt="turn off master plan in project")
        self.mp("off", "--by", A, "--request", "R-001", "--why", "the owner asked for it")
        self.assertEqual(self.db("select state from requests"), [("answered",)])
        shutil.rmtree(self.root / ".watchpost")
        self.no("today", says="turned master-plan off")
        self.assertFalse((self.root / ".watchpost").exists())
        self.mp("start")
        self.assertEqual(self.db("select count(*) from tasks"), [(1,)])

    def test_a_folder_that_moved_to_another_disk_is_connected_again(self):
        self.mp("start")
        self.mp("setup", "--channel", tp.CHAN, "--root", str(self.root))
        new = self.tmp / "new"
        shutil.copytree(self.root, new)
        tp.gone(self.root)
        self.assertIn("--moved-here", self.run_mp("doctor", cwd=new).stdout)
        self.mp("setup", "--moved-here", cwd=new)
        self.assertEqual(json.loads((self.tmp / "home" / "config.json").read_text(encoding="utf-8"))["channels"], {tp.CHAN: str(new)})

    def test_half_a_sentence_is_not_the_owners_word(self):
        self.mp("start")
        self.ready_task()
        self.mp("done", "T-001", *self.PROOF, "--try", "press export in Safari", "--by", A)
        self.hook("UserPromptSubmit", prompt="it works only in Chrome")
        self.no("approve", "T-001", "--request", "R-001", "--by", A, "--words", "it works", says="cut out of a longer sentence")

    def test_the_owner_reads_the_first_line(self):
        self.mp("start")
        self.hook("UserPromptSubmit", prompt="תוסיף כפתור ייצוא")
        self.assertTrue(self.hook("Stop")["reason"].startswith("מאסטר פלן: נשאר דבר אחד"))

    def test_several_messages_in_one_moment_are_all_found_by_the_comparison(self):
        from datetime import datetime, timezone
        self.mp("start")
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        f = self.tmp / "user" / ".codex" / "sessions" / "2026" / "12" / "25" / "rollout-1.jsonl"
        f.parent.mkdir(parents=True)
        rows = [{"type": "session_meta", "payload": {"cwd": str(self.root), "source": "cli"}},
                *({"type": "event_msg", "timestamp": now, "payload": {"type": "user_message", "message": m}} for m in ("fix the login", "add a button", "check it on the phone"))]
        f.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        self.assertEqual(len(self.mp("compare", "--by", A)["were_missing"]), 3)
        self.assertEqual(self.mp("compare", "--by", A)["were_missing"], [])

    def test_an_older_wording_passed_on_by_an_agent_is_not_a_change_back(self):
        self.mp("start")
        self.mp("setup", "--channel", tp.CHAN, "--root", str(self.root))
        m = f"cmsg_{tp.CHAN[5:]}m1"
        for text in ("paint the fence blue", "paint the fence green"):
            self.hook("UserPromptSubmit", prompt=wake(text, mid=m))
        for text in ("paint the fence blue", "paint the fence green"):
            self.hook("UserPromptSubmit", me=B, prompt=f'<project_claude_message session="s" thread_id="cmsg_{tp.CHAN[5:]}t9"><relay from="coordinator" session="s"><cited author="user" id="{m}">{text}</cited><note>take it</note></relay></project_claude_message>')
        self.assertEqual(self.db("select count(*) from requests where source = 'typed'"), [(2,)])

    def test_own_commands_says_so(self):
        self.mp("start")
        self.assertTrue(self.mp("setup", "--own-commands", "on")["own_commands"])


def none_of(cls, base):
    """The tests of the class it is built on run where they stand."""
    for n in dir(base):
        if n.startswith("test_") and getattr(cls, n) is getattr(base, n):
            setattr(cls, n, None)


none_of(Join, test_found2.Moving)
none_of(Chan, tp.Elsewhere)
none_of(Leaving, test_found2.Moving)
