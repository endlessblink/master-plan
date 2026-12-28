"""What two independent testers found by trying to break it, kept so that it stays fixed. One test, one way in which something went wrong."""
import json
import os
import random
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent / "plan")]
import test_plan as tp  # noqa: E402
import test_shared as ts  # noqa: E402

A, B, PLAN, wake, CHAN = tp.A, tp.B, tp.PLAN, tp.wake, tp.CHAN


class Local1(tp.Case):
    def setUp(self):
        super().setUp(); self.mp("start")
    def say(self, text, me=A, **k): return self.hook("UserPromptSubmit", me=me, prompt=text, **k)
    def rows(self): return self.db("select id,text,state,source from requests order by rowid")

    # --- capture
    def test_c01_words_with_sk_inside(self):
        t = "please finish task-watchpost-reliable-claiming today and the risk-assessment-of-the-server"
        self.say(t); self.assertEqual(self.rows()[0][1], t)
    def test_c02_own_key_is_removed(self):
        k = "mp_" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5bC7dE9f"
        self.say("here is the key " + k + " for the cloud"); self.assertNotIn(k, self.rows()[0][1])
    def test_c03_sixth_conversation_with_same_opening(self):
        pre = "You work on my shop. Rules: answer in Hebrew, keep the design as it is, never touch the payment page, and always run the tests before you finish. " * 2
        for i in range(7): self.say(pre + f"\nNow do thing number {i}: fix page {i}", me=f"claude:sess-{i:04d}")
        self.assertEqual({r[2] for r in self.rows()}, {"new"})
    def test_c04_flood_never_hits_a_message_known_as_the_owners(self):
        pre = "You work on my shop. Rules: answer in Hebrew, keep the design as it is, never touch the payment page, and always run the tests before you finish. " * 2
        for i in range(7): self.say(wake(pre + f" Now do thing {i}", mid=f"cmsg_AAAAx{i}"), me=f"claude:sess-{i:04d}")
        self.assertEqual({r[2] for r in self.rows()}, {"new"})
    def test_c05_lone_surrogate(self):
        p = {"hook_event_name": "UserPromptSubmit", "session_id": "session-aaaa", "cwd": str(self.root), "prompt": "fix the button \ud83d now"}
        r = subprocess.run([sys.executable, str(PLAN/"hook.py")], input=json.dumps(p), capture_output=True, text=True, env=self.env)
        self.hook("Stop"); self.assertEqual(len(self.rows()), 1, r.stderr)
    def test_c06_picture_only_locally(self):
        self.say(""); self.assertEqual(len(self.rows()), 1)
    def test_c07_reminder_before_owner_text(self):
        self.say("<system-reminder>x</system-reminder>\nplease fix the login page"); self.assertEqual(self.rows()[0][2], "new")
    def test_c08_hebrew_lettered_list(self):
        self.say("בבקשה:\nא. לתקן את דף הכניסה\nב. להוסיף ייצוא\nג. לכתוב תיעוד")
        self.no("settle", "R-001", "--by", A, "--task", "דף הכניסה :: אפשר להיכנס לאתר שוב")

    def test_c10_two_hooks_one_message(self):
        self.say("please fix the login page"); self.say("please fix the login page"); self.assertEqual(len(self.rows()), 1)
    def test_c11_long_emoji_quotes(self):
        t = "שלום 👨‍👩‍👧 \"x\" 'y' `z` \\n $HOME %PATH%\r\n\t" + "א" * 300000 + " end"
        self.say(t); self.assertEqual(self.rows()[0][1], t.strip())

    def test_c13_owner_reverts_edit(self):
        for x in ("paint the fence blue", "paint the fence red", "paint the fence blue"): self.say(wake(x))
        self.assertIn("blue", self.rows()[-1][1])

    # --- settling
    def settled(self, rid="R-001"): return self.db("select state from requests where id=?", rid)[0][0]
    def test_s01_task_request_with_a_list(self):
        self.say("please:\n1. fix login\n2. add export\n3. write the docs")
        self.run_mp("task", "Fix login", "--done-when", "a user can log in", "--request", "R-001", "--by", A)
        self.assertEqual(self.hook("Stop").get("decision"), "block", "two of three things have no task")
    def test_s02_link_to_a_task_dropped_after_the_message(self):
        self.mp("task", "Export button", "--done-when", "the file downloads fine", "--by", A)
        self.say("please add an export button"); self.db("select 1")
        time.sleep(1.1); self.mp("drop", "T-001", "--by", A, "--why", "nobody needs this thing now")
        self.no("settle", "R-001", "--by", A, "--link", "T-001")
    def test_s03_drop_with_the_request_that_asked_for_it(self):
        self.say("please add an export button"); self.mp("settle", "R-001", "--by", A, "--task", "Export button :: the file downloads fine")
        self.no("drop", "T-001", "--by", A, "--why", "too much work for today", "--request", "R-001")

    def test_s05_yes_with_a_new_wish(self):
        self.ready_task(); self.mp("done", "T-001", *self.PROOF, "--try", "press export in Safari", "--by", A)
        self.say("works great. now also add a print button on the orders page")
        self.run_mp("approve", "T-001", "--request", "R-001", "--by", A)
        self.assertEqual(self.hook("Stop").get("decision"), "block")

    def test_s07_rule_off_by_unrelated_message(self):
        self.say("please add an export button"); self.no("rule", "proof", "off", "--request", "R-001", "--by", A)

    # --- closing
    def test_d01_add_done(self):
        self.no("add", "Export button", "--status", "done", "--by", A)
    def test_d02_old_commit_is_no_proof(self):
        self.git("-c","user.name=t","-c","user.email=t@t","commit","-q","--allow-empty","-m","old","--date","2020-01-01T00:00:00Z")
        subprocess.run(["git","-C",str(self.root),"-c","user.name=t","-c","user.email=t@t","commit","-q","--amend","--allow-empty","-m","old"],env={**self.env,"GIT_COMMITTER_DATE":"2020-01-01T00:00:00Z"},check=True)
        self.ready_task(); self.no("done","T-001",*self.PROOF[:4],"--commit",self.git("rev-parse","HEAD"),*self.HIDDEN,"--by",A)
    def test_d03_waiting_then_reworked(self):
        self.ready_task(); self.mp("done","T-001",*self.PROOF,"--try","press export in Safari","--by",A)
        self.mp("claim","T-001","--by",B); self.say("great, the export works now")
        self.no("approve","T-001","--request","R-001","--by",A)
    def test_d04_new_part_under_closed_task(self):
        self.ready_task(); self.mp("done","T-001",*self.PROOF,*self.HIDDEN,"--by",A)
        self.no("task","Part two","--parent","T-001","--done-when","part two is seen","--by",A)
    def test_d05_waiting_circle(self):
        self.ready_task("One"); self.ready_task("Two"); self.mp("edit","T-001","--after","T-002","--by",A,"--why","order")
        self.no("edit","T-002","--after","T-001","--by",A,"--why","order")
    def test_d06_waits_for_its_own_part(self):
        self.ready_task("One"); self.mp("task","Part","--parent","T-001","--done-when","x y z","--by",A)
        self.no("edit","T-002","--after","T-001","--by",A,"--why","order")
    def test_d07_approve_then_release_open(self):
        self.ready_task(); self.mp("done","T-001",*self.PROOF,"--try","press export in Safari","--by",A)
        self.mp("claim","T-001","--by",A); self.mp("release","T-001","--by",A,"--note","found another bug")
        self.assertEqual(self.db("select count(*) from approvals"),[(0,)])

    # --- storage
    def test_f01_empty_database_file(self):
        self.ready_task()
        for x in ("","-wal","-shm"):
            f=self.root/".watchpost"/("db.sqlite"+x)
            if f.exists(): f.unlink()
        (self.root/".watchpost"/"db.sqlite").write_bytes(b"")
        out=self.say("please fix the login page")
        self.assertTrue(out, "the message was not recorded and nobody was told")
    def test_f02_half_written_spool_line(self):
        import backup
        os.environ["MASTER_PLAN_HOME"]=self.env["MASTER_PLAN_HOME"]; sp=backup.home()/"spool"; sp.mkdir(parents=True,exist_ok=True)
        f=sp/(backup.folder(self.root).name+".jsonl")
        f.write_text(json.dumps({"text":"fix the login page","source":"typed","key":"k1","session":A})+"\n"+'{"text":"half')
        self.say("another thing to do here"); self.hook("Stop"); self.say("third thing to do here")
        self.assertIn("fix the login page",[r[1] for r in self.rows()])
        self.assertGreaterEqual(len(self.rows()), 3)
    def test_f03_killed_while_taking_the_spool(self):
        import backup
        os.environ["MASTER_PLAN_HOME"]=self.env["MASTER_PLAN_HOME"]; sp=backup.home()/"spool"; sp.mkdir(parents=True,exist_ok=True)
        (sp/(backup.folder(self.root).name+".jsonl.4242.taking")).write_text(json.dumps({"text":"fix the login page","source":"typed","key":"k1","session":A})+"\n")
        self.say("another thing"); self.hook("Stop")
        self.assertIn("fix the login page",[r[1] for r in self.rows()])
    def test_f04_plan_file_cannot_be_written(self):
        p=self.root/"MASTER_PLAN.md"; keep=p.read_text(); p.unlink(); p.mkdir(); (p/"x").write_text("")
        self.say("please fix the login page"); (p/"x").unlink(); p.rmdir(); p.write_text(keep)
        self.hook("Stop"); self.say("second message for you")
        self.assertEqual(len([r for r in self.rows() if "login" in r[1]]),1)
    def test_f05_command_when_plan_file_cannot_be_written(self):
        p=self.root/"MASTER_PLAN.md"; p.unlink(); p.mkdir(); (p/"x").write_text("")
        r=self.run_mp("task","Export","--done-when","a b c","--by",A)
        self.assertTrue(r.returncode==0 or self.db("select count(*) from tasks")==[(0,)], "failed but the task was written: "+r.stderr[-200:])
    def test_f06_killed_between_the_two_plan_files(self):
        old=self.plan(); self.ready_task("Export"); (self.root/"MASTER_PLAN.md").write_bytes(old.encode())
        self.ready_task("Second"); self.assertEqual(self.rows(),[])
    def test_f07_message_while_the_list_is_locked(self):
        import backup
        f=(self.root/".watchpost"/"db.lock").open("a+"); backup.lock(f,None)
        p={"hook_event_name":"UserPromptSubmit","session_id":"session-aaaa","cwd":str(self.root),"prompt":"fix the login page"}
        try: subprocess.run([sys.executable,str(PLAN/"hook.py")],input=json.dumps(p),text=True,capture_output=True,env=self.env,timeout=20)
        except subprocess.TimeoutExpired: pass
        f.close(); self.hook("Stop"); self.assertEqual(len(self.rows()),1)
    def test_f08_submodule(self):
        sup=self.tmp/"super"; sup.mkdir(); e=self.env
        g=lambda *a: subprocess.run(["git","-c","protocol.file.allow=always","-c","user.name=t","-c","user.email=t@t","-C",str(sup),*a],check=True,capture_output=True,env=e)
        g("init","-q"); g("submodule","add",str(self.root),"sub")
        r=self.mp("start",cwd=sup/"sub"); self.assertEqual(Path(r["root"]),sup/"sub")
    def test_f09_parallel_setup_keeps_all_channels(self):
        ps=[subprocess.Popen([sys.executable,str(PLAN/"mp.py"),"setup","--channel",f"chan_X{i}","--root",str(self.root)],cwd=self.root,env=self.env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL) for i in range(12)]
        [p.wait() for p in ps]
        self.assertEqual(len(json.loads((self.tmp/"home"/"config.json").read_text())["channels"]),12)
    def test_f10_damaged_settings_are_not_silent(self):
        self.mp("setup","--channel",CHAN,"--root",str(self.root)); f=self.tmp/"home"/"config.json"; f.write_text(f.read_text()[:20])
        self.mp("setup","--auto","on")
        self.assertEqual(json.loads(f.read_text(encoding="utf-8"))["channels"],{CHAN:str(self.root)},"what was set before is taken from the copy")
        f.write_text("{"); (f.parent/"config.before.json").unlink(); self.no("setup","--auto","on")
    def test_f11_restore_then_ids(self):
        self.say("first thing to do here"); time.sleep(.1); import backup, shutil
        os.environ["MASTER_PLAN_HOME"]=self.env["MASTER_PLAN_HOME"]
        fo=backup.folder(self.root); shutil.copy(fo/"latest.sqlite",fo/"2026-01-01.sqlite")
        self.say("second thing to do here"); self.mp("settle","R-002","--by",A,"--task","Second thing :: it is really done")
        self.mp("restore","--from","2026-01-01","--by",A,"--why","testing the old copy")
        r=self.say("a third thing to do"); self.assertNotIn("R-002", [x[0] for x in self.rows() if "third" in x[1]])

    # --- import
    def imp(self, text):
        root=self.tmp/"p2"; root.mkdir(); subprocess.run(["git","init","-q",str(root)],env=self.env); (root/"MASTER_PLAN.md").write_text(text,encoding="utf-8")
        self.mp("start",cwd=root); c=sqlite3.connect(root/".watchpost"/"db.sqlite"); r=dict((a,(b,s)) for a,b,s in c.execute("select id,title,status from tasks")); c.close(); return r
    def test_i01_live_in_title(self):
        r=self.imp("# P\n## Open\n### T-5: Preview page (live preview)\ntext\n"); self.assertEqual(r["T-5"],("Preview page (live preview)","open"))
    def test_i02_live_section(self):
        r=self.imp("# P\n## Live chat\n### T-5: Typing indicator\ntext\n\n## Closed captions\n| ID | Task |\n|---|---|\n| T-6 | Hebrew captions |\n"); self.assertEqual({k:v[1] for k,v in r.items()},{"T-5":"open","T-6":"open"})
    def test_i03_empty_box(self):
        r=self.imp("# P\n## Open\n- [ ] T-5 Replace the old player (live)\n"); self.assertEqual(r["T-5"][1],"open")
    def test_i04_underscores(self):
        r=self.imp("# P\n## Open\n### T-5: Fix __init__ of the server\nx\n"); self.assertEqual(r["T-5"][0],"Fix __init__ of the server")

class Far1(ts.Shared):
    def ctx(self, r): return r.get("hookSpecificOutput",{}).get("additionalContext","")
    def quiet(self):
        f=next((self.tmp/"home"/"replicas").glob("*.json")); return f
    def test_n01_long_line_over_a_megabyte(self):
        self.cut()
        for i in range(12): self.hook("UserPromptSubmit",prompt=f"message {i} please fix "+"log line of the server\n"*5000)
        self.line.state="up"; r=self.run_mp("sync"); self.assertEqual(r.returncode,0,r.stdout); self.assertEqual(self.there("select count(*) from requests"),[(12,)])
    def test_n02_one_huge_message(self):
        self.hook("UserPromptSubmit",prompt="please read this "+"log line of the server\n"*50000)
        time.sleep(.1); r=self.run_mp("sync"); self.hook("UserPromptSubmit",prompt="please add a print button")
        self.assertEqual(r.returncode,0,r.stdout); self.assertEqual(self.there("select count(*) from requests"),[(2,)])
    def test_n03_option_before_the_id(self):
        self.cut(); self.mp("edit","--title","Export button (offline)",self.first,"--by",A,"--why","better name")
        self.on_server("edit",self.first,"--title","Export button (cloud)","--by",ts.C,"--why","better name"); self.back()
        self.assertEqual(self.there("select title from tasks where id=?",self.first),[("Export button (cloud)",)])
    def test_n04_lost_state_file(self):
        self.cut(); t=self.mp("task","Offline one","--done-when","one is seen here","--by",A)["id"]; self.back()
        self.quiet().unlink(); self.mp("sync"); self.cut(); t2=self.mp("task","Offline two","--done-when","two is seen here","--by",A)["id"]
        self.mp("edit",t2,"--details","this belongs to two","--by",A,"--why","more words"); self.back()
        self.assertEqual(self.there("select t.title from tasks t join task_details d on d.task_id=t.id where d.details like '%belongs%'"),[("Offline two",)],(t,t2))
    def test_n05_half_known_messages(self):
        self.mp("setup","--channel",CHAN,"--root",str(self.root))
        two=wake("please fix the login page",mid="cmsg_AAAAm1").replace("</thread>",'<message from="human" id="cmsg_AAAAm2">please paint the fence blue</message></thread>')
        self.cut(); self.hook("UserPromptSubmit",prompt=two)
        rid=self.db("select id from requests where text like '%login%'")[0][0]
        self.mp("settle",rid,"--by",A,"--nothing","the login page works already here")
        self.on_server("report","--message","cmsg_AAAAm1","--text","please fix the login page","--by",ts.C)
        self.line.state="up"; self.run_mp("sync")
        self.assertEqual(self.there("select state from requests where text like '%fence%'"),[("new",)], self.there("select id,text,state,note from requests"))
    def test_n06_damaged_copy_here(self):
        for x in ("-wal","-shm"): (self.root/".watchpost"/("db.sqlite"+x)).unlink(missing_ok=True)
        (self.root/".watchpost"/"db.sqlite").write_bytes(b"not a database at all"*500)
        out=self.hook("UserPromptSubmit",prompt="please add a print button")
        kept=list((self.tmp/"home"/"spool").glob("*")) if (self.tmp/"home"/"spool").exists() else []
        self.assertTrue(out or kept or self.there("select count(*) from requests")!=[(0,)], self.err)
    def test_n07_clock_behind(self):
        self.on_server("done",self.first,*self.PROOF,"--try","press export in Safari","--by",ts.C)
        # the computer's clock is ten minutes behind the server's
        behind=time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime(time.time()-600))
        self.hook("UserPromptSubmit",prompt="I tried it, the export works",env={"MASTER_PLAN_AT":behind})
        rid=self.db("select id from requests")[0][0]; self.mp("approve",self.first,"--request",rid,"--by",A,"--words","I tried it, the export works")
    def test_n08_not_stored_there_is_not_forgotten_here(self):
        for k in ("MASTER_PLAN_HOME","MASTER_PLAN_TEST_ROOT"): os.environ[k]=self.env[k]
        import shared; self.cut(); self.hook("UserPromptSubmit",prompt="please add a print button")
        n=json.loads(self.quiet().read_text())["n"]; real=shared.post
        shared.post=lambda l,b,t: {"results":[{"id":o["id"],"code":1,"out":"","err":""} for o in b["ops"]],"n":n,"rev":""}
        try:
            with self.assertRaises(shared.Unreachable): shared.exchange(self.root,shared.link(self.root),[],always=True)
        finally: shared.post=real
        self.assertEqual(self.db("select count(*) from outbox"),[(1,)])


def transcript(f, *msgs):
    f.write_text("".join(json.dumps({"type":"user","message":{"content":m}},ensure_ascii=False)+"\n" for m in msgs), encoding="utf-8")

class HalfLine(ts.Line):
    """half: the answer breaks in the middle; slow: every answer takes `wait` seconds."""
    wait = 0
    def carry(self, c, state):
        if state == "slow":
            time.sleep(self.wait); state = "up"
        if state != "half": return super().carry(c, state)
        with c:
            data=b""
            while b"\r\n\r\n" not in data: data+=c.recv(65536)
            size=int(re.search(rb"content-length: (\d+)",data,re.I)[1])
            while len(data)-data.index(b"\r\n\r\n")-4<size: data+=c.recv(65536)
            c.sendall(b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\nContent-Length: 5000\r\n\r\n{\"results\": [")

class Far2(ts.Shared):
    def setUp(self):
        real=ts.Line; ts.Line=HalfLine
        try: super().setUp()
        finally: ts.Line=real
    def test_m01_offline_stop_finds_a_message_no_event_told_of(self):
        self.mp("setup","--channel",CHAN,"--root",str(self.root))
        f=self.tmp/"t.jsonl"; transcript(f, wake("please paint the fence blue",mid="cmsg_AAAAm9"))
        self.cut(); out=self.hook("Stop",transcript_path=str(f)); self.assertEqual(out.get("decision"),"block")
        self.line.state="up"; self.run_mp("sync"); self.hook("Stop",transcript_path=str(f))
        self.assertEqual(self.there("select text from requests"),[("please paint the fence blue",)])
    def test_m02_answer_breaks_in_the_middle_message(self):
        self.line.state="half"; self.hook("UserPromptSubmit",prompt="please add a print button"); err=self.err
        self.back(); self.hook("Stop"); self.assertEqual(self.there("select count(*) from requests"),[(1,)],err)
    def test_m03_answer_breaks_in_the_middle_command(self):
        self.line.state="half"; r=self.run_mp("task","Second","--done-when","it is seen here","--by",A)
        self.assertNotIn("Traceback",r.stderr,r.stderr[-300:])
    def test_m04_moved_project_folder(self):
        new=self.tmp/"renamed"; self.root.rename(new); self.root=new
        out=self.hook("UserPromptSubmit",prompt="please add a print button",cwd=new)
        self.assertEqual(self.there("select count(*) from requests"),[(1,)], ("recorded only in the orphan copy, and the agent was told: "+str(out))[:300])
    def test_m05_repair_of_a_damaged_copy(self):
        for x in ("-wal","-shm"): (self.root/".watchpost"/("db.sqlite"+x)).unlink(missing_ok=True)
        (self.root/".watchpost"/"db.sqlite").write_bytes(b"not a database at all"*500)
        a=self.run_mp("sync"); b=self.run_mp("restore","--by",A,"--why","the copy is damaged"); c=self.run_mp("doctor")
        self.assertTrue(any(x.returncode==0 for x in (a,b)), a.stderr[-120:]+"|"+b.stderr[-160:]+"|"+c.stderr[-120:])


    def test_m08_dropped_there_while_linked_here(self):
        self.hook("UserPromptSubmit",prompt="please make the export button work in Safari"); self.cut()
        self.mp("settle","R-001","--link",self.first,"--by",A)
        time.sleep(1.1); self.on_server("drop",self.first,"--by",ts.C,"--why","nobody needs this now"); self.line.state="up"; self.run_mp("sync")
        st=self.there("select state from requests")[0][0]; cf=self.there("select count(*) from conflicts")[0][0]
        self.assertTrue(st=="new" or cf, "the message is tied to a dropped task and nobody hears of it")
    def test_m09_settings_lost(self):
        (self.tmp/"home"/"config.json").write_text(""); out=self.hook("UserPromptSubmit",prompt="please add a print button")
        self.assertRegex(str(out)+self.err, "server|settings|config", "stored in an orphan copy as if all is well")

class Cloud2(tp.Elsewhere):
    HOOK_WAIT = "8"  # as in use: here the server is silent on purpose
    def undelivered(self): return self.tmp/"far-home"/"undelivered"/"session-aaaa.jsonl"
    def test_e01_huge_message_does_not_hold_the_rest(self):
        self.there("UserPromptSubmit",prompt=wake("please read "+"log line of the server\n"*50000))
        self.there("UserPromptSubmit",prompt=wake("please paint the fence blue",mid="cmsg_AAAAm2"))
        self.assertIn(("please paint the fence blue",),self.db("select text from requests"))
    def test_e02_half_written_waiting_file(self):
        f=self.undelivered(); f.parent.mkdir(parents=True); f.write_text('{"hook_event_name": "UserPr')
        self.there("UserPromptSubmit",prompt=wake("please paint the fence blue")); self.there("Stop")
        self.assertEqual(self.db("select count(*) from requests"),[(1,)],self.err)
    def test_e03_answer_breaks_in_the_middle(self):
        l=HalfLine(int(self.port)); l.state="half"; self.addCleanup(l.s.close); e={"MASTER_PLAN_URL":f"http://127.0.0.1:{l.port}"}
        self.there("UserPromptSubmit",env=e,prompt=wake("please paint the fence blue")); err=self.err; l.state="up"; self.there("Stop",env=e)
        self.assertEqual(self.db("select count(*) from requests"),[(1,)],err)

    def test_e05_a_tool_hook_running_beside_a_message(self):
        l=HalfLine(int(self.port)); l.wait=3; l.state="slow"; self.addCleanup(l.s.close); e={"MASTER_PLAN_URL":f"http://127.0.0.1:{l.port}"}
        self.there("SessionStart"); 
        t=threading.Thread(target=lambda: subprocess.run([sys.executable,str(PLAN/"hook.py")],input=json.dumps({"hook_event_name":"PostToolUse","session_id":"session-aaaa","cwd":str(self.away)}),text=True,capture_output=True,env={**self.env,**self.far,**e}))
        t.start(); time.sleep(1); l.state="cut"; self.there("UserPromptSubmit",env=e,prompt=wake("please paint the fence blue")); self.assertTrue(self.undelivered().exists())
        t.join(); l.state="up"; self.there("Stop",env=e)
        self.assertEqual(self.db("select count(*) from requests"),[(1,)])
    def test_e06_old_key_shuts_out_the_new_one(self):
        self.there("UserPromptSubmit",prompt=wake("first thing to do"))
        for i in range(21): self.hook("PostToolUse",me=f"claude:old-{i:04d}",env={**self.far,"MASTER_PLAN_KEY":"mp_the_replaced_key"},cwd=self.away)
        self.there("UserPromptSubmit",prompt=wake("please paint the fence blue",mid="cmsg_AAAAm2"))
        self.assertIn(("please paint the fence blue",),self.db("select text from requests"),self.err)
    def test_e07_compare_cannot_read_the_servers_files(self):
        self.there("UserPromptSubmit",prompt=wake("first thing to do")); f=self.tmp/"secret.json"
        f.write_text(json.dumps([{"id":"cmsg_AAAAzz","author":"user","body":"words of another file"}]))
        body={"argv":["compare",str(f)],"session":A}
        r=tp.urllib.request.Request(self.url+"/run",json.dumps(body).encode(),{"Authorization":f"Bearer {self.key}"})
        got=json.loads(tp.urllib.request.urlopen(r).read()); self.assertNotIn("words of another file",json.dumps(got))
    def test_e09_the_older_wording_arrives_after_the_newer(self):
        cut={"MASTER_PLAN_URL":"http://127.0.0.1:1"}
        self.there("UserPromptSubmit",env=cut,prompt=wake("please paint the fence blue",mid="cmsg_AAAAm1")); time.sleep(1.2)
        self.there("UserPromptSubmit",me=B,prompt=wake("please paint the fence green",mid="cmsg_AAAAm1"))
        self.there("Stop"); self.there("Stop")
        self.assertEqual([r[0] for r in self.db("select text from requests order by rowid")],["please paint the fence blue","(the owner changed R-001, it now says) please paint the fence green"])
    def test_e11_the_older_wording_of_a_settled_message_changes_nothing(self):
        cut={"MASTER_PLAN_URL":"http://127.0.0.1:1"}
        self.there("UserPromptSubmit",env=cut,prompt=wake("please paint the fence blue",mid="cmsg_AAAAm1")); time.sleep(1.2)
        self.there("UserPromptSubmit",me=B,prompt=wake("please paint the fence green",mid="cmsg_AAAAm1"))
        self.mp("settle","R-001","--by",B,"--task","Paint the fence green :: the fence is green","--because","what they asked for")
        self.there("Stop"); self.assertFalse(self.undelivered().exists(),self.err)
        self.assertEqual([r[0] for r in self.db("select text from requests order by rowid")],["please paint the fence green"])
        self.assertIn("fence blue",self.db("select reason from plan_events where action='earlier'")[0][0])
    def test_e10_a_change_that_was_kept_is_still_a_change(self):
        cut={"MASTER_PLAN_URL":"http://127.0.0.1:1"}
        self.there("UserPromptSubmit",prompt=wake("please paint the fence blue",mid="cmsg_AAAAm1")); time.sleep(1.2)
        self.there("UserPromptSubmit",env=cut,prompt=wake("please paint the fence green",mid="cmsg_AAAAm1")); self.there("Stop")
        self.assertEqual([r[0] for r in self.db("select text from requests order by rowid")],["please paint the fence blue","(the owner changed R-001, it now says) please paint the fence green"])
    def test_e08_two_conversations_same_second(self):
        ps=[]; cut={"MASTER_PLAN_URL":"http://127.0.0.1:1"}
        for i in range(15):  # the last three never get through, which a slow machine may also do to the others
            p={"hook_event_name":"UserPromptSubmit","session_id":f"par-{i:04d}","cwd":str(self.away),"prompt":wake(f"thing number {i} to do",mid=f"cmsg_AAAAp{i}")}
            q=subprocess.Popen([sys.executable,str(PLAN/"hook.py")],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,env={**self.env,**self.far,**(cut if i>11 else {})}); q.stdin.write(json.dumps(p)); q.stdin.close(); ps.append(q)
        said=[]
        for q in ps: said.append(q.stdout.read()+q.stderr.read()); q.wait(); q.stdout.close(); q.stderr.close()
        there={r[0] for r in self.db("select text from requests")}
        kept=lambda i: (self.tmp/"far-home"/"undelivered"/f"par-{i:04d}.jsonl").exists() or any(f"thing number {i} to do" in f.read_text(encoding="utf-8") for f in (self.tmp/"home"/"spool").glob("*"))
        for i in range(15):  # what did not get through is kept, there or on the server, and that is said
            if f"thing number {i} to do" not in there:
                self.assertTrue(kept(i) or self.db("select 1 from requests where text = ?",f"thing number {i} to do"),f"{i} is nowhere: {said[i]}"); self.assertTrue(said[i].strip(),"kept and not said")
        for _ in range(6):  # and the next steps bring it; on a slow machine the first of them may be late too
            for i in range(15):
                if not self.db("select 1 from requests where text = ?",f"thing number {i} to do"): self.there("Stop",me=f"claude:par-{i:04d}")
            if self.db("select count(*) from requests")==[(15,)]: break
        self.assertEqual(self.db("select count(distinct text), count(*) from requests"),[(15,15)],said)


class Local3(tp.Case):
    def setUp(self): super().setUp(); self.mp("start")
    def reqs(self): return self.db("select text from requests")
    def test_g01_saved_with_a_bom(self):
        p=self.root/"MASTER_PLAN.md"; p.write_bytes(b"\xef\xbb\xbf"+p.read_bytes()); self.ready_task(); self.assertEqual(self.reqs(),[])
    def test_g02_notes_saved_as_utf16(self):
        p=self.root/"MASTER_PLAN.md"; t=re.sub(r"<!-- NOTES -->.*?<!-- /NOTES -->","<!-- NOTES -->\nההערה שלי\n<!-- /NOTES -->",self.plan(),flags=re.S)
        p.write_bytes(t.encode("utf-16")); self.ready_task(); self.assertIn("ההערה שלי",self.plan())
    def test_g03_due_by_the_owners_date(self):
        far=datetime.now(timezone(timedelta(hours=14))).date().isoformat()
        self.mp("task","Pay the bill","--done-when","the bill is paid","--due",far,"--by",A)
        for minutes,due in (("-720",False),("840",True)):  # the two ends of the world never have the same date, whatever this computer's clock and zone are
            c=sqlite3.connect(self.root/".watchpost"/"db.sqlite"); c.execute("insert or replace into plan_meta(key,value) values('utc_offset',?)",(minutes,)); c.commit(); c.close()
            for tz in ("UTC","XXX12","XXX-12"): self.assertEqual("Due today" in self.mp("today",env={"TZ":tz}),due,"the owner's computer said where they are, and it stands on a server elsewhere")
    def test_g04_order_after_999(self):
        c=sqlite3.connect(self.root/".watchpost"/"db.sqlite"); c.execute("insert into tasks(id,title,created_at,updated_at) select 'T-999','a','2026-12-25T00:00:00Z','2026-12-25T00:00:00Z'"); c.commit(); c.close()
        self.ready_task("newer"); o=self.mp("today"); self.assertLess(o.index("T-999"),o.index("T-1000"))
    def test_g05_comparing_one_thread_is_not_comparing_all(self):
        self.mp("setup","--channel",CHAN,"--root",str(self.root)); f=self.tmp/"one.json"
        f.write_text(json.dumps([{"id":"cmsg_AAAAzz","author":"user","body":"only one thread was read","created_at":"2099-01-01T00:00:00Z"}]))
        r=self.mp("compare",str(f),"--by",A); self.assertTrue("warning" in r or not self.db("select 1 from plan_meta where key='compared_at'"),"everything before now counts as compared")
    def test_g06_lane_with_a_bar(self):
        self.mp("task","Export","--done-when","a b c","--lane","web|app","--by",A)
        self.assertEqual({len(re.split(r"(?<!\\)\|",l)) for l in self.plan().splitlines() if l.startswith("| T-")},{8})
    def test_g07_two_agents_claim_at_once(self):
        self.ready_task(); ps=[subprocess.Popen([sys.executable,str(PLAN/"mp.py"),"claim","T-001","--by",f"claude:race-{i}"],cwd=self.root,env=self.env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL) for i in range(8)]
        self.assertEqual(sorted(p.wait() for p in ps),[0]+[3]*7)
    def test_g08_old_database_without_new_tables(self):
        self.ready_task(); c=sqlite3.connect(self.root/".watchpost"/"db.sqlite")
        for t in ("request_also","gate_blocks","conflicts","ops","op_made","op_events"): c.execute(f"drop table {t}")
        c.commit(); c.close(); self.hook("UserPromptSubmit",prompt="fix the login page"); self.assertEqual(len(self.reqs()),1)
    def test_g09_clock_jumped_back(self):
        self.ready_task(); self.mp("claim","T-001","--by",A); c=sqlite3.connect(self.root/".watchpost"/"db.sqlite"); c.create_function("master_plan_here",0,lambda:1)
        c.execute("update leases set seen_at=seen_at+86400*30, expires_at=expires_at+86400*30"); c.commit(); c.close()
        self.assertEqual(self.run_mp("claim","T-001","--by",B).returncode,0,"held for 30 days by nobody, after the clock was wrong once")

    def ran_out(self, minutes, seen=None):
        """T-001 is held by A, last renewed that long ago; the list last heard of A's conversation `seen` minutes ago."""
        self.ready_task(); self.mp("claim","T-001","--by",A); c=sqlite3.connect(self.root/".watchpost"/"db.sqlite"); c.create_function("master_plan_here",0,lambda:1)
        c.execute("update leases set seen_at=?, expires_at=?",(time.time()-minutes*60,time.time()-minutes*60+1800))
        c.execute("update plan_events set at='2020-01-01T00:00:00Z'"); c.execute("delete from session_seen")
        if seen is not None: c.execute("insert into session_seen(session,at) values(?,strftime('%Y-%m-%dT%H:%M:%SZ','now',?))",(A,f"-{seen} minutes"))
        c.commit(); c.close()
    def test_g10_a_hold_of_an_active_conversation_is_not_handed_over(self):
        self.ran_out(50,seen=5); r=self.run_mp("claim","T-001","--by",B); said=r.stdout+r.stderr
        self.assertEqual(r.returncode,3,said); self.assertIn(A,said); self.assertIn("still active",said); self.assertIn("25 min",said)
        self.assertEqual(self.run_mp("next","--by",B).returncode,5,"nor as the next free task")
        self.assertEqual(self.run_mp("touch","T-001","--by",A).returncode,0,"its holder renews it")
    def test_g11_a_dead_conversation_frees_its_task(self):
        self.ran_out(50); self.assertEqual(self.run_mp("claim","T-001","--by",B).returncode,0,"no sign of it at all")
    def test_g12_silent_for_half_an_hour_is_free(self):
        self.ran_out(50,seen=31); self.assertEqual(self.run_mp("next","--by",B).returncode,0)
    def test_g13_no_hold_lasts_for_ever(self):
        self.ran_out(12*60+1,seen=0); self.assertEqual(self.run_mp("claim","T-001","--by",B).returncode,0,"active, but with other things for twelve hours")
    def test_g14_a_long_step_shows_in_the_conversations_own_file(self):
        me="claude:0f0f0f0f-1111-4111-8111-111111111111"; home=self.tmp/"somebody"; d=home/".claude"/"projects"/"x"; d.mkdir(parents=True); f=d/f"{me.split(':')[1]}.jsonl"; f.write_text("{}")
        self.ran_out(50); c=sqlite3.connect(self.root/".watchpost"/"db.sqlite"); c.create_function("master_plan_here",0,lambda:1); c.execute("update leases set holder=?",(me,)); c.commit(); c.close()
        env={"HOME":str(home),"USERPROFILE":str(home)}; self.assertEqual(self.run_mp("claim","T-001","--by",B,env=env).returncode,3)
        os.utime(f,(time.time()-3600,)*2); self.assertEqual(self.run_mp("claim","T-001","--by",B,env=env).returncode,0,"and it ends with that file too")


class Move(ts.Shared):
    """share/unshare killed at different moments; afterwards the same command must finish the job."""
    def fresh(self, name):
        r=self.tmp/name; r.mkdir(); subprocess.run(["git","init","-q",str(r)],env=self.env); self.mp("start",cwd=r); self.mp("task",f"thing of {name}","--done-when","it is seen","--by",A,cwd=r); return r
    def killed(self, args, cwd, after):
        p=subprocess.Popen([sys.executable,str(PLAN/"mp.py"),*args],cwd=cwd,env=self.env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True); time.sleep(after)
        done=p.poll() is not None
        if not done: os.killpg(p.pid,signal.SIGKILL) if os.name!="nt" else subprocess.run(["taskkill","/T","/F","/PID",str(p.pid)],capture_output=True)
        p.wait(); return done
    def test_h01_share_killed(self):
        bad=[]; n=0
        for i in range(24):
            r=self.fresh(f"p{i}"); a=["share","--name",f"p{i}","--url",f"http://127.0.0.1:{self.line.port}","--admin",str(self.admin)]
            if self.killed(a,r,.10+i*.02): continue
            n+=1
            t=self.run_mp("task","after the crash","--done-when","it is seen","--by",A,cwd=r); g=self.run_mp(*a,cwd=r)
            if t.returncode or (g.returncode and "connected already" not in g.stderr+g.stdout): bad.append((round(.10+i*.02,2),(t.stderr+g.stderr).strip()[-110:]))
        print("killed", n); self.assertEqual(bad,[],bad)
    def test_h02_unshare_killed(self):
        bad=[]
        for i in range(12):
            r=self.fresh(f"q{i}"); self.share(r,f"q{i}")
            if self.killed(["unshare"],r,.12+i*.04): continue
            t=self.run_mp("task","after the crash","--done-when","it is seen","--by",A,cwd=r); g=self.run_mp("unshare",cwd=r)
            if g.returncode and "only here" not in g.stderr+g.stdout: bad.append((round(.12+i*.04,2),g.stderr.strip()[-160:]))
        self.assertEqual(bad,[],bad)
    def test_h03_share_when_the_answer_breaks(self):
        r=self.fresh("zz"); l=HalfLine(self.port); l.state="half"; self.addCleanup(l.s.close)
        a=["share","--name","zz","--admin",str(self.admin),"--url"]; g=self.run_mp(*a,f"http://127.0.0.1:{l.port}",cwd=r); self.assertNotEqual(g.returncode,0)
        self.mp("task","after","--done-when","it is seen","--by",A,cwd=r); self.mp(*a,f"http://127.0.0.1:{self.line.port}",cwd=r)
class Import(tp.Case):
    def test_h04_random_plans(self):
        import importer; bad=[]; R=random.Random(7)
        W=["login page","דף כניסה","export (Safari)","a | b","`code` here","live preview","closed captions","P1 thing","v2.1 update","fix: colon","not done yet","review tool","100% width","read-only mode"]
        for n in range(3000):
            k=[0]; want={}
            def tok(): k[0]+=1; return f"zq{n}x{k[0]}"
            L=["# Plan",""]
            for _ in range(R.randint(1,3)):
                L+=["## "+R.choice(["Open","Backlog","Next","Website"]),""]
                for _ in range(R.randint(1,4)):
                    t=tok(); w=R.choice(W); f=R.randint(0,3); i=f"T-{len(want)+1}"
                    if f==0: L+=[f"### {i}: {t} {w}",f"note {tok()} about it",""]
                    elif f==1: L+=[f"- [ ] {i} {t} {w}",f"  more {tok()}"]
                    elif f==2: L+=["| ID | Task | Status |","|---|---|---|",f"| {i} | {t} {w.replace('|',chr(92)+'|')} | todo |",""]
                    else: L+=[f"- [ ] {t} {w}"]; i=None
                    want[t]=(w,i)
            text="\n".join(L)+"\n"; p=importer.parse(text)
            all_=" ".join(x["title"]+" "+" ".join(x["details"])+" "+x["done_when"] for x in p.tasks)+" ".join(x for _,x in p.leftovers)
            for j in range(1,k[0]+1):
                if not re.search(rf"zq{n}x{j}\b",all_): bad.append(("lost words",text)); 
            for t,(w,i) in want.items():
                m=[x for x in p.tasks if x["title"].startswith(t+" ")]
                if len(m)!=1: bad.append(("not one task",w,i)); ex=text
                elif m[0]["status"]!="open": bad.append((m[0]["status"],w,"id" if i else "no id"))
                elif i and m[0]["id"]!=i: bad.append(("id",w))
        from collections import Counter
        c=Counter(b[:3] if b[0]!="lost words" else b[:1] for b in bad); self.assertEqual(c,{},text if 0 else c.most_common(12))


for cls, base in ((Far1, ts.Shared), (Far2, ts.Shared), (Move, ts.Shared), (Cloud2, tp.Elsewhere)):  # their helpers are used here, their tests run in their own file
    for name in dir(base):
        if name.startswith("test_"):
            setattr(cls, name, None)


if __name__ == "__main__":
    unittest.main()
