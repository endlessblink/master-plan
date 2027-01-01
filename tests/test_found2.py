"""The second round of the independent testers, kept so that it stays fixed: messages that were lost while a project was being connected, on a
full disk, behind a request the server refuses, after an older server list; and a yes that was about something else."""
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
import time
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent / "plan")]
import test_plan as tp  # noqa: E402
import test_shared as ts  # noqa: E402
from test_found import HalfLine  # noqa: E402

A, B, PLAN, wake = tp.A, tp.B, tp.PLAN, tp.wake
POSIX = unittest.skipIf(os.name == "nt", "file locks and limits of Linux")


def age(home):
    """As if more than a minute went by for what was saved aside."""
    for f in (home / "spool").glob("*") if (home / "spool").exists() else []:
        os.utime(f, (time.time() - 100,) * 2)


def full():
    import resource
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))


def start(case, prompt, env=None, cwd=None, pre=None, me=A, **p):
    q = subprocess.Popen([sys.executable, str(PLAN / "hook.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                         env={**case.env, **(env or {})}, preexec_fn=pre, start_new_session=True)
    q.stdin.write(json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": me.split(":")[1], "cwd": str(cwd or case.root), "prompt": prompt, **p}))
    q.stdin.close()
    q.stdin = None
    return q


def kill(q):
    try:
        os.killpg(q.pid, signal.SIGKILL) if os.name != "nt" else q.kill()
    except ProcessLookupError:
        pass
    q.communicate()


class Local(tp.Case):
    def setUp(self): super().setUp(); self.mp("start"); self.home=self.tmp/"home"
    def say(self,text,me=A,**k): return self.hook("UserPromptSubmit",me=me,prompt=text,**k)
    def texts(self): return [r[0] for r in self.db("select text from requests order by rowid")]
    def test_a01_killed_at_any_moment(self):
        R=random.Random(5); bad=[]; cut=0
        for i in range(45):
            q=start(self,f"please do thing number {i} of the list"); time.sleep(.03+R.random()*.17); fin=q.poll() is not None; kill(q); cut+=not fin
            safe=any(f'number {i} of' in f.read_text() for f in (self.home/"spool").glob("*")) if (self.home/"spool").exists() else False
            age(self.home); self.hook("Stop",me=B)
            n=sum(f"number {i} of" in t for t in self.texts())
            if n>1 or n==0 and (safe or fin): bad.append((i,n,safe,fin))
        self.assertGreater(cut,6); self.assertEqual(bad,[])
    @POSIX
    def test_a02_disk_full_somebody_is_told(self):
        q=start(self,"please fix the login page",pre=full); out,err=q.communicate(); self.assertIn("fix the login",out+" ".join(self.texts()) if "could not" not in out else "fix the login",(out,err))
    def test_a03_rule_off_by_please_work_on(self):
        self.say("please work on the export page"); self.no("rule","proof","off","--request","R-001","--by",A)
    def test_a03b_rule_off_real(self):
        self.say("switch off the proof rule please"); self.mp("rule","proof","off","--request","R-001","--by",A,"--words","switch off the proof rule please")
    def yes(self,text,*more):
        self.ready_task(); self.mp("done","T-001",*self.PROOF,"--try","press export in Safari","--by",A); self.say(text); rid=self.db("select max(id) from requests")[0][0]
        r=self.run_mp("approve","T-001","--request",rid,"--by",A,*more); return r.returncode==0, self.db("select state from requests where id=?",rid)[0][0], r.stdout+r.stderr
    def test_a04_works_but_too_small(self):
        ok,st,o=self.yes("it works, the button is too small though"); self.assertFalse(ok and st!="new",o)
    def test_a05_unlisted_wish_he(self):
        ok,st,o=self.yes("עובד יופי. תוריד את הכפתור האדום מהעמוד"); self.assertFalse(ok and st!="new",o)
    def test_a06_unlisted_wish_en(self):
        ok,st,o=self.yes("great, remove the red button from the page"); self.assertFalse(ok and st!="new",o)
    def test_a07_not_bad_works_great(self):
        ok,st,o=self.yes("לא רע בכלל, עובד מצוין","--words","לא רע בכלל, עובד מצוין"); self.assertTrue(ok,o)
    def test_a08_no_problems_works(self):
        ok,st,o=self.yes("works great, no problems","--words","works great, no problems"); self.assertTrue(ok,o)
    def test_a09_yes_about_another_thing(self):
        ok,st,o=self.yes("thanks, the login page looks good, I will test the export tomorrow"); self.assertFalse(ok,o)
    def test_a10_drop_by_unrelated_message(self):
        self.say("please add an export button"); self.mp("settle","R-001","--by",A,"--task","Export button :: the file downloads fine"); time.sleep(1.1)
        self.say("please paint the garden fence blue"); self.no("drop","T-001","--by",A,"--why","too much work for today","--request","R-002")
    def test_a11_damage_in_a_middle_page(self):
        self.say("first message to keep here")
        for i in range(30): self.say(f"message {i} "+"words of it "*80, me=f"claude:s-{i:04d}")
        self.db("pragma wal_checkpoint(truncate)"); p=self.root/".watchpost"/"db.sqlite"; c=sqlite3.connect(p); pg=c.execute("select rootpage from sqlite_master where name='requests'").fetchone()[0]; ps=c.execute("pragma page_size").fetchone()[0]; c.close()
        for x in("-wal","-shm"): p.with_name(p.name+x).unlink(missing_ok=True)
        b=bytearray(p.read_bytes()); b[(pg-1)*ps:pg*ps]=b"\xff"*ps; p.write_bytes(b)
        o1=self.say("message during the damage"); o2=self.hook("Stop"); r=self.run_mp("today"); s=self.hook("SessionStart"); self.say("another one later",me=B)
        self.assertTrue(o1); 
        try: t=self.texts()
        except sqlite3.DatabaseError as e: self.fail(f"still damaged, not repaired by itself: {e}; told: {str(o1)[:200]}; stop: {str(o2)[:100]}; today rc={r.returncode} {r.stderr[-150:]}")
        self.assertIn("message during the damage",t); self.assertIn("first message to keep here",t)
    def test_a12_history_rewritten_then_database_gone(self):
        self.ready_task(); self.git("-c","user.name=t","-c","user.email=t@t","commit","-q","--amend","--allow-empty","-m","other first"); shutil.rmtree(self.root/".watchpost")
        out=self.say("please fix the login page"); r=self.run_mp("today"); self.assertIn("Export button",r.stdout,(r.stderr[-200:],str(out)[:300]))
    def test_a13_slow_words(self):
        os.environ["MASTER_PLAN_HOME"]=str(self.home); bad=[]
        for name,t in {"spaces":" "*400000+"x","dashes":"-----BEGIN PRIVATE KEY-----"*20000,"lt":"<message from=\"human\" id=\"cmsg_A\">"*20000,"open":wake("x")[:60]+"<message "*40000,"rem":"<system-reminder>"*30000,"b64":"eyJ"+"A"*600000,"lines":"\n"*300000+"x","ex":"eyJabcdefghijk.eyJ"*30000}.items():
            def took(text):
                q=start(self,text,cwd=self.root); t0=time.time()
                try: q.communicate(timeout=40)
                except subprocess.TimeoutExpired: kill(q)
                return time.time()-t0
            usual,d=took("please paint the fence"),took(t)
            if d-usual>7: usual=max(usual,took("please paint the fence"))  # a busy computer is slow without us too, before or after: only what we add is measured
            if d-usual>7: bad.append((name,round(d,1),round(usual,1)))
        self.assertEqual(bad,[])
    def test_a14_spool_unwritable_and_list_broken(self):
        shutil.rmtree(self.home/"spool",ignore_errors=True); (self.home/"spool").write_text("x"); db=self.root/".watchpost"/"db.sqlite"; 
        for x in("-wal","-shm"): db.with_name(db.name+x).unlink(missing_ok=True)
        db.write_bytes(b"nope"*4000); shutil.rmtree(self.home/"backups",ignore_errors=True)
        out=self.say("please fix the login page"); self.assertTrue(out,self.err)
    @POSIX
    def test_a15_locked_and_the_agent_is_told_and_stop_waits(self):
        import fcntl
        f=(self.root/".watchpost"/"db.lock").open("a+"); fcntl.flock(f,fcntl.LOCK_EX); out=self.say("please fix the login page"); f.close(); self.assertIn("saved aside",str(out)); self.assertEqual(self.hook("Stop").get("decision"),"block")
    @POSIX
    def test_a16_killed_then_stop_at_once(self):
        """The message is on disk but its hook died; the conversation ends within the minute."""
        import fcntl; f=(self.root/".watchpost"/"db.lock").open("a+"); fcntl.flock(f,fcntl.LOCK_EX); q=start(self,"please fix the login page"); time.sleep(1); kill(q); f.close()
        self.assertEqual(self.hook("Stop").get("decision"),"block","the turn ends and nobody knows of the message")
class Poison(HalfLine):
    """503 for any load that holds the word poison, whatever stands beside it."""
    def carry(self,c,state):
        if state!="poison": return super().carry(c,state)
        with c:
            data=b""
            while b"\r\n\r\n" not in data: data+=c.recv(65536)
            size=int(re.search(rb"content-length: (\d+)",data,re.I)[1])
            while len(data)-data.index(b"\r\n\r\n")-4<size: data+=c.recv(65536)
            if b"poison" in data: c.sendall(b"HTTP/1.0 503 X\r\nContent-Length: 2\r\n\r\n{}"); return
            with socket.create_connection(("127.0.0.1",self.to)) as s:
                s.sendall(data); got=b""
                while m:=s.recv(65536): got+=m
            c.sendall(got)

def kept(folder):
    """What stands in the folder at one moment. A file that is taken away while it is read: look again."""
    while True:
        try: return [f.read_text() for f in folder.glob("*")]
        except FileNotFoundError: pass
class Far(ts.Shared):
    def setUp(self):
        real=ts.Line; ts.Line=Poison
        try: super().setUp()
        finally: ts.Line=real
        self.home=self.tmp/"home"
    def test_b01_killed_while_the_server_answers(self):
        R=random.Random(3); bad=[]
        for i in range(22):
            self.line.state=R.choice(["up","slow","silent","lost","cut"]); self.line.wait=.5
            q=start(self,f"please do thing number {i} of the list"); time.sleep(.15+R.random()*.9); safe=any(f"number {i} of" in x for x in kept(self.home/"spool")) if (self.home/"spool").exists() else False
            fin=q.poll() is not None; kill(q); s=self.line.state; self.line.state="up"; age(self.home); time.sleep(.3); r=self.run_mp("sync")
            n=self.there("select count(*) from requests where text like ?",f"%number {i} of%")[0][0]
            if n!=1 and (n or safe or fin): bad.append((i,s,n,safe,fin,r.stderr[-100:]))
        self.assertEqual(bad,[]); self.assertEqual(self.db("select count(*) from outbox"),[(0,)])
    def test_b02_damage_while_a_task_waits(self):
        self.cut(); self.hook("UserPromptSubmit",prompt="please add a print button to the page")
        rid=self.db("select id from requests")[0][0]; t=self.mp("settle",rid,"--by",A,"--task","Print button :: the page prints fine")["tasks"][0]
        for i in range(3): self.mp("task",f"filler {i}","--done-when","it is seen here","--by",A)
        self.db("pragma wal_checkpoint(truncate)"); p=self.root/".watchpost"/"db.sqlite"; c=sqlite3.connect(p); pg=c.execute("select rootpage from sqlite_master where name='requests'").fetchone()[0]; ps=c.execute("pragma page_size").fetchone()[0]; c.close()
        for x in("-wal","-shm"): p.with_name(p.name+x).unlink(missing_ok=True)
        b=bytearray(p.read_bytes()); b[(pg-1)*ps:pg*ps]=b"\xff"*ps; p.write_bytes(b)
        self.line.state="up"; r=self.run_mp("sync"); r2=self.run_mp("claim",t,"--by",A)
        self.assertEqual(self.there("select count(*) from requests where text like '%print%'"),[(1,)],r.stderr[-300:]); self.assertEqual(self.there("select count(*) from tasks where title='Print button'"),[(1,)],(self.there("select id,text,state from requests"),self.there("select names,why from conflicts"),r.stderr[-300:]))
        self.assertEqual(r2.returncode,0,(t,r2.stderr[-300:]))
    def test_b03_one_message_the_server_chokes_on(self):
        self.line.state="poison"; self.hook("UserPromptSubmit",prompt="this is the poison message"); 
        for i in range(34): self.run_mp("sync")
        self.hook("UserPromptSubmit",prompt="please paint the fence blue"); self.run_mp("sync"); self.assertIn(("please paint the fence blue",),self.there("select text from requests"))
    def test_b04_strange_answers(self):
        for k in("MASTER_PLAN_HOME","MASTER_PLAN_TEST_ROOT"): os.environ[k]=self.env[k]
        import shared; self.cut(); self.hook("UserPromptSubmit",prompt="please add a print button"); real=shared.post; bad=[]
        oid=self.db("select op_id from outbox")[0][0]
        for name,a in {"no n":{"results":[]},"rows without code":{"results":[{"id":oid}],"n":1,"rev":""},"strings":{"results":["ok"],"n":1},"extra":{"results":[{"id":"f"*32,"code":0,"out":"","err":""}],"n":1,"rev":""},"bad db":{"results":[{"id":oid,"code":0,"out":"","err":""}],"n":1,"rev":"x","db":"!!!"}}.items():
            shared.post=lambda l,b,t: a
            try: shared.exchange(self.root,shared.link(self.root),[],always=True)
            except shared.Unreachable: pass
            except Exception as e: bad.append((name,type(e).__name__))
            finally: shared.post=real
            if name!="bad db" and self.db("select count(*) from outbox")!=[(1,)]: bad.append((name,"forgotten"))
        self.assertEqual(bad,[])
    @POSIX
    def test_b05_disk_full(self):
        self.cut(); q=start(self,"please fix the login page",pre=full); out,err=q.communicate(); self.back(); self.assertTrue("could not" in out or self.there("select count(*) from requests")[0][0],(out,err[-300:]))
    def test_b06_a_copy_of_the_folder_while_the_first_is_away(self):
        two=self.tmp/"two"; shutil.copytree(self.root,two); away=self.tmp/"away"; self.root.rename(away); self.hook("UserPromptSubmit",cwd=two,prompt="a message in the copy"); away.rename(self.root)
        out=self.hook("UserPromptSubmit",prompt="please add a print button"); self.assertIn(("please add a print button",),self.there("select text from requests"),str(out)[:400]+self.err[-200:])
    def test_b08_plan_file_unwritable_offline_once(self):
        self.cut(); p=self.root/"MASTER_PLAN.md"; keep=p.read_text(); p.unlink(); p.mkdir(); (p/"x").write_text(""); self.hook("UserPromptSubmit",prompt="please fix the login page"); (p/"x").unlink(); p.rmdir(); p.write_text(keep); time.sleep(6)
        self.back(); self.hook("Stop"); self.assertEqual(self.there("select count(*) from requests where text like '%login%'"),[(1,)])
    def test_b09_server_list_gone_back_a_day(self):
        self.hook("UserPromptSubmit",prompt="the first message of today"); srv=self.tmp/"server"/"projects"/"shop"/".watchpost"/"db.sqlite"; c=sqlite3.connect(srv); d=sqlite3.connect(self.tmp/"old.sqlite"); c.backup(d); c.close(); d.close()
        self.hook("UserPromptSubmit",prompt="the second message of today"); self.shut()
        for x in("-wal","-shm"): srv.with_name(srv.name+x).unlink(missing_ok=True)
        shutil.copy(self.tmp/"old.sqlite",srv); self.open_door(); r=self.run_mp("sync"); out=self.hook("SessionStart")
        self.assertTrue([1 for x in self.db("select text from requests") if "second" in x[0]] or "older" in r.stdout+r.stderr+str(out),"a message known here was taken away in silence")

    def test_b10_share_cut_off_on_the_server(self):
        """What `host` leaves when it is killed after the list arrived and before the settings were saved."""
        r=self.tmp/"zz"; r.mkdir(); subprocess.run(["git","init","-q",str(r)],env=self.env); self.mp("start",cwd=r)
        (self.tmp/"server"/"projects"/"zz"/".watchpost").mkdir(parents=True); g=self.run_mp("share","--name","zz","--url",f"http://127.0.0.1:{self.line.port}","--admin",str(self.admin),cwd=r); self.assertEqual(g.returncode,0,g.stderr[-300:])

class Cloud(tp.Elsewhere):
    HOOK_WAIT = "8"  # as in use: here the server is silent on purpose
    def line(self,state):
        l=Poison(int(self.port)); l.state=state; self.addCleanup(l.s.close); return l,{"MASTER_PLAN_URL":f"http://127.0.0.1:{l.port}"}
    def test_e01_one_message_the_server_chokes_on(self):
        l,e=self.line("poison"); self.there("UserPromptSubmit",env=e,prompt=wake("this is the poison message"))
        for i in range(12): self.there("UserPromptSubmit",env=e,prompt=wake(f"please paint fence number {i}",mid=f"cmsg_AAAAm{i+5}"))
        self.assertTrue(self.db("select count(*) from requests")[0][0],"nothing after it arrives")
    def test_e02_killed(self):
        R=random.Random(8); bad=[]; l,e=self.line("up"); l.wait=.5
        for i in range(20):
            l.state=R.choice(["up","slow","silent","lost","half"]); q=start(self,wake(f"please do thing number {i} of it",mid=f"cmsg_AAAAk{i}"),env={**self.far,**e},cwd=self.away); time.sleep(.15+R.random()*.8); kill(q); s=l.state; l.state="up"
            f=self.tmp/"far-home"/"undelivered"/"session-aaaa.jsonl"; safe=f.exists() and f"number {i} of" in f.read_text()
            if f.exists(): f.write_text(re.sub(r'"busy": [\d.]+','"busy": 1',f.read_text()))
            time.sleep(.6); self.there("Stop",env=e); n=self.db("select count(*) from requests where text like ?",f"%number {i} of%")[0][0]
            if n>1 or safe and n!=1: bad.append((i,s,n,safe))
        self.assertEqual(bad,[])
    @POSIX
    def test_e03_cannot_write_and_cannot_send(self):
        l,e=self.line("cut"); q=start(self,wake("please paint the fence"),env={**self.far,**e},cwd=self.away,pre=full); out,err=q.communicate(); self.assertTrue(out,err)
    @POSIX
    def test_e04_cannot_write_but_can_send(self):
        q=start(self,wake("please paint the fence"),env=self.far,cwd=self.away,pre=full); q.communicate(); self.assertEqual(self.db("select count(*) from requests"),[(1,)])
    def test_e05_huge_message_found_in_the_conversation(self):
        f=self.tmp/"t.jsonl"; f.write_text("".join(json.dumps({"type":"user","message":{"content":wake(x,mid=m)}},ensure_ascii=False)+"\n" for x,m in (("read this "+"שורה של יומן\n"*1300000,"cmsg_AAAAh1"),)))
        self.there("Stop",transcript_path=str(f)); self.there("UserPromptSubmit",prompt=wake("please paint the fence blue",mid="cmsg_AAAAm2"))
        q="select count(*) from requests where text like ?"
        for _ in range(6):  # a busy computer answers the huge one too late: then both are kept and sent again at the next steps
            if self.db(q,"%fence blue%")[0][0]: break
            self.there("Stop")
        self.assertEqual([self.db(q,x)[0][0] for x in ("%fence blue%","read this%")],[1,1],self.err)
    def test_e06_a_huge_message_the_server_is_slow_with_holds_nobody(self):
        """It needs longer than a hook waits, every time. What comes after it is stored, and it stays kept here until the server takes it."""
        import threading
        from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
        slow=[True]; far=int(self.port)
        class Busy(BaseHTTPRequestHandler):
            def log_message(self,*a): pass
            def do_POST(self):
                import http.client
                body=self.rfile.read(int(self.headers["Content-Length"]))
                if slow[0] and len(body)>1_000_000: time.sleep(4); self.close_connection=True; return
                c=http.client.HTTPConnection("127.0.0.1",far,timeout=60); c.request("POST",self.path,body,{k:self.headers[k] for k in ("Content-Type","Authorization") if self.headers[k]}); r=c.getresponse(); got=r.read()
                self.send_response(r.status); self.send_header("Content-Length",str(len(got))); self.end_headers(); self.wfile.write(got)
        door=ThreadingHTTPServer(("127.0.0.1",0),Busy); threading.Thread(target=door.serve_forever,daemon=True).start(); self.addCleanup(door.server_close); self.addCleanup(door.shutdown)
        e={"MASTER_PLAN_URL":f"http://127.0.0.1:{door.server_address[1]}","MASTER_PLAN_HOOK_WAIT":"3"}
        n=lambda x:self.db("select count(*) from requests where text like ?",x)[0][0]
        self.there("UserPromptSubmit",env=e,prompt=wake("read this "+"a line of a log\n"*100000,mid="cmsg_AAAAh1"))
        for i in range(3): self.there("UserPromptSubmit",env=e,prompt=wake(f"please paint fence {i} blue",mid=f"cmsg_AAAAm{i+2}"))
        self.assertEqual((n("%fence%"),n("read this%")),(3,0),self.err)
        slow[0]=False
        for _ in range(4): self.there("Stop",env={**e,"MASTER_PLAN_HOOK_WAIT":"30"})
        self.assertEqual((n("%fence%"),n("read this%")),(3,1),self.err)


class Moving(Far):
    def fresh(self,name):
        r=self.tmp/name; r.mkdir(); subprocess.run(["git","init","-q",str(r)],env=self.env); self.mp("start",cwd=r); return r
    def far(self,name,q):
        c=sqlite3.connect(self.tmp/"server"/"projects"/name/".watchpost"/"db.sqlite"); x=c.execute(q).fetchall(); c.close(); return x
    def test_h1_messages_while_share_runs(self):
        bad=[]
        for k in range(5):
            r=self.fresh(f"pp{k}"); s=subprocess.Popen([sys.executable,str(PLAN/"mp.py"),"share","--name",f"pp{k}","--url",f"http://127.0.0.1:{self.line.port}","--admin",str(self.admin)],cwd=r,env=self.env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
            qs=[]
            for i in range(8): qs.append(start(self,f"please do thing number {i} of it",cwd=r,me=f"claude:w-{i:04d}")); time.sleep(.12)
            outs=[q.communicate() for q in qs]; o=s.communicate()[0]; age(self.home)
            self.run_mp("sync",cwd=r); n=self.far(f"pp{k}","select count(distinct text),count(*) from requests where source='typed'")
            if s.returncode or n!=[(8,8)]: bad.append((k,s.returncode,n,o[-200:]))
        self.assertEqual(bad,[])
    @POSIX
    def test_h2_saved_aside_before_share(self):
        r=self.fresh("qq"); import fcntl; f=(r/".watchpost"/"db.lock").open("a+"); fcntl.flock(f,fcntl.LOCK_EX); self.hook("UserPromptSubmit",cwd=r,prompt="please fix the login page"); f.close()
        self.share(r,"qq"); self.run_mp("sync",cwd=r); self.assertEqual(self.far("qq","select count(*) from requests"),[(1,)])
    def test_h3_many_at_once_without_connection(self):
        for st in ("cut","silent"):
            self.line.state=st; qs=[start(self,f"{st} please do thing number {i} of it",me=f"claude:w-{i:04d}") for i in range(10)]; [q.communicate() for q in qs]
        self.line.state="up"; age(self.home); self.run_mp("sync"); self.run_mp("sync"); self.assertEqual(self.there("select count(distinct text),count(*) from requests"),[(20,20)])
    def test_h4_unshare_with_messages(self):
        r=self.fresh("uu"); self.share(r,"uu"); s=subprocess.Popen([sys.executable,str(PLAN/"mp.py"),"unshare"],cwd=r,env=self.env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
        qs=[]
        for i in range(8): qs.append(start(self,f"please do thing number {i} of it",cwd=r,me=f"claude:w-{i:04d}")); time.sleep(.1)
        [q.communicate() for q in qs]; o=s.communicate()[0]; age(self.home); self.hook("Stop",cwd=r); c=sqlite3.connect(r/".watchpost"/"db.sqlite"); n=c.execute("select count(distinct text),count(*) from requests where source='typed'").fetchall(); c.close(); self.assertEqual((s.returncode,n),(0,[(8,8)]),o[-300:])


for cls, base in ((Far, ts.Shared), (Cloud, tp.Elsewhere)):  # their own tests run in their own files
    for n in dir(base):
        if n.startswith("test_"):
            setattr(cls, n, None)
for n in dir(Far):
    if n.startswith("test_b"):
        setattr(Moving, n, None)

if __name__ == "__main__":
    unittest.main()
