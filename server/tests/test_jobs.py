"""Background jobs: bash background=true, job_status/kill/list, exit notices that wake the session."""
import json
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
from ligand import tools as T  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402
from ligand.worker import RemoteExecutor, make_server  # noqa: E402


class Scripted:
    """Fake model. User text 'bg: CMD' -> bash background; 'fg: CMD' -> bash foreground; 'tool: NAME {json}' ->
    that tool. A job notice -> 'saw: <first line>'. After a tool result -> 'ok'."""

    def __init__(self):
        self.calls = 0

    def stream(self, model, messages, tools, session_id=None):
        self.calls += 1
        last = messages[-1]
        c = last.get("content") or ""
        if last["role"] == "user" and "[ligand job notice]" in c:
            line = c[c.index("[ligand job notice]"):].splitlines()[0]
            yield ("text", "saw: " + line)
        elif last["role"] == "user" and ":" in c:
            kind, rest = c.split(":", 1)
            kind, rest = kind.strip().split()[-1], rest.strip()
            if kind in ("bg", "fg"):
                args = {"command": rest, "background": kind == "bg"}
                yield ("tool_call", {"id": f"call_{time.time_ns()}", "name": "bash", "arguments": json.dumps(args)})
            elif kind == "tool":
                name, a = rest.split(" ", 1) if " " in rest else (rest, "{}")
                yield ("tool_call", {"id": f"call_{time.time_ns()}", "name": name, "arguments": a})
            else:
                yield ("text", "?")
        else:
            yield ("text", "ok")
        yield ("done", {"finish": "stop", "usage": None})


class WorkerJobs(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.ctx = T.Ctx(cwd=self.d)
        self.jd = os.path.join(self.d, "jobs")

    def wait_state(self, job, want, timeout=5):
        t0 = time.time()
        while time.time() - t0 < timeout:
            s = T._job_state(self.jd, job)
            if s["state"] == want:
                return s
            time.sleep(0.05)
        self.fail(f"{job} never reached {want}: {s}")

    def test_exit_code_and_log(self):
        r = T.job_start(self.ctx, self.jd, "job_A1", "echo out; echo err >&2; sleep 0.2; exit 3")
        self.assertTrue(r.ok)
        info = json.loads(r.text)
        self.assertEqual(os.getpgid(info["pid"]), info["pid"], "job is not its own process group")
        self.assertEqual(T._job_state(self.jd, "job_A1")["state"], "running")
        s = self.wait_state("job_A1", "exited")
        self.assertEqual(s["exit_code"], 3)
        tail = json.loads(T.job_tail(self.ctx, self.jd, "job_A1", 10).text)["tail"]
        self.assertIn("out", tail)
        self.assertIn("err", tail)

    def test_kill_whole_group(self):
        marker = os.path.join(self.d, "alive")
        r = T.job_start(self.ctx, self.jd, "job_K1", f"(sleep 1.5; touch {marker}) & sleep 30")
        pid = json.loads(r.text)["pid"]
        time.sleep(0.2)
        k = json.loads(T.job_kill(self.ctx, self.jd, "job_K1").text)
        self.assertEqual(k["state"], "killed")
        time.sleep(1.8)
        self.assertFalse(os.path.exists(marker), "a process in the job's group survived job_kill")
        with self.assertRaises(ProcessLookupError):
            os.killpg(pid, 0)

    def test_lost_and_pid_reuse(self):
        os.makedirs(self.jd)
        # a record whose pid exists but started at another time (pid reused) must not count as running
        with open(os.path.join(self.jd, "job_L1.json"), "w") as f:
            json.dump({"job": "job_L1", "pid": os.getpid(), "start_ticks": 1}, f)
        self.assertEqual(T._job_state(self.jd, "job_L1")["state"], "lost")
        # and job_kill on it never signals that pid
        self.assertEqual(json.loads(T.job_kill(self.ctx, self.jd, "job_L1").text)["state"], "lost")
        self.assertEqual(T._job_state(self.jd, "job_nope")["state"], "lost")
        with self.assertRaises(ValueError):
            T._job_files(self.jd, "../etc")

    def test_survives_worker_restart(self):
        path = os.path.join(self.d, "w.sock")
        srv = make_server(path, {os.getuid()})
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        ex = RemoteExecutor(path)
        r = ex("job_start", {"dir": self.jd, "job": "job_R1", "command": "sleep 0.6; echo done"}, self.ctx)
        self.assertTrue(r.ok, r.text)
        srv.shutdown()
        srv.server_close()
        srv2 = make_server(path, {os.getuid()})   # a new worker re-adopts the job from its files
        threading.Thread(target=srv2.serve_forever, daemon=True).start()
        self.addCleanup(srv2.server_close)
        self.addCleanup(srv2.shutdown)
        st = json.loads(ex("job_poll", {"jobs": [{"dir": self.jd, "job": "job_R1"}]}, self.ctx).text)
        self.assertEqual(st["job_R1"]["state"], "running")
        time.sleep(1)
        st = json.loads(ex("job_poll", {"jobs": [{"dir": self.jd, "job": "job_R1"}]}, self.ctx).text)
        self.assertEqual((st["job_R1"]["state"], st["job_R1"]["exit_code"]), ("exited", 0))
        self.assertIn("done", st["job_R1"]["tail"])


class RunnerJobs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.work = os.path.join(self.tmp, "work")
        os.makedirs(self.work)
        self.store = Store(os.path.join(self.tmp, "db"))
        self.addCleanup(self.store.db.close)
        self.human, _ = self.store.add_participant("sylvia", "human", "Sylvia")
        self.prov = Scripted()
        self.runner = self.make_runner()

    def make_runner(self):
        r = Runner(self.store, {"s": self.prov}, {"m": "s"}, house_rules=os.path.join(self.tmp, "no-house-rules.md"))
        r.jobs.root = os.path.join(self.tmp, "cache")
        r.jobs.interval = 0.05
        return r

    def session(self, **extra):
        agent = self.store.internal_agent()
        t = now()
        return self.store.create_session({
            "id": new_id("ses"), "title": "t", "owner": self.human["id"], "participants": [self.human["id"]],
            "agent": agent["id"], "model": "m", "placement": {"kind": "tin", "path": self.work},
            "workspace_status": None, "mode": "bypass", "grants": [], "state": "idle", "backoff_until": None,
            "taint": False, "created": t, "updated": t, **extra}, self.human["id"])

    def say(self, sid, text):
        t = self.store.create_turn({"id": new_id("trn"), "session": sid, "actor": self.human["id"],
                                    "client_id": new_id("cli"), "started": now(), "ended": None})
        self.store.add_item(sid, t["id"], self.human["id"], "message", {"role": "user", "text": text})
        self.assertTrue(self.runner.start_turn(sid, t))
        return t

    def until(self, cond, timeout=8, msg="condition"):
        t0 = time.time()
        while time.time() - t0 < timeout:
            v = cond()
            if v:
                return v
            time.sleep(0.05)
        self.fail(f"timed out waiting for {msg}")

    def jobs(self, sid):
        return self.store.session(sid).get("jobs") or []

    def notices(self, sid):
        return [i for i in self.store.items(sid) if i["type"] == "notice" and i.get("kind") == "job"]

    def test_idle_session_wakes_on_exit(self):
        s = self.session()
        t1 = self.say(s["id"], "bg: echo building; sleep 0.4; echo built; exit 3")
        self.until(lambda: not self.runner.busy(s["id"]) and self.jobs(s["id"]), msg="turn end")
        res = [i for i in self.store.items(s["id"]) if i["type"] == "tool_result"][-1]
        self.assertTrue(res["ok"], res["text"])
        self.assertIn("started background job", res["text"])
        job = self.jobs(s["id"])[0]
        self.assertEqual(job["state"], "running")
        self.assertTrue(job["log"].startswith(self.runner.jobs.root))
        # the job ends: a notice appears and a new turn runs in which the model reacts to it
        n = self.until(lambda: self.notices(s["id"]), msg="job notice")[0]
        self.assertNotEqual(n["turn"], t1["id"])
        self.assertIn("exited 3", n["text"])
        self.assertIn("built", n["text"])
        self.until(lambda: any(i["type"] == "message" and i.get("role") == "assistant" and "saw:" in i["text"]
                               for i in self.store.items(s["id"])), msg="agent reaction")
        self.until(lambda: not self.runner.busy(s["id"]))
        job = self.jobs(s["id"])[0]
        self.assertEqual((job["state"], job["exit_code"]), ("exited", 3))
        self.assertIsNotNone(job["ended"])
        self.assertEqual(self.store.session(s["id"])["state"], "idle")

    def test_running_turn_gets_notice_like_a_steer(self):
        s = self.session()
        self.say(s["id"], "bg: sleep 0.2; echo quick")
        self.until(lambda: not self.runner.busy(s["id"]) and self.jobs(s["id"]))
        t2 = self.say(s["id"], "fg: sleep 1.5")   # a turn is running while the job ends
        n = self.until(lambda: self.notices(s["id"]), msg="job notice")[0]
        self.assertEqual(n["turn"], t2["id"], "the notice should join the running turn")
        self.until(lambda: not self.runner.busy(s["id"]))
        msgs = [i for i in self.store.items(s["id"]) if i["type"] == "message" and i.get("role") == "assistant"]
        self.assertTrue(any("saw:" in m["text"] for m in msgs), [m["text"] for m in msgs])
        # the model saw the notice as a user-side message
        rendered = self.runner.messages(self.store.session(s["id"]))
        self.assertTrue(any(m["role"] == "user" and "[ligand job notice]" in (m["content"] or "") for m in rendered))

    def test_rate_limited_waits_for_backoff(self):
        s = self.session()
        self.say(s["id"], "bg: sleep 0.2")
        self.until(lambda: not self.runner.busy(s["id"]) and self.jobs(s["id"]))
        until = (datetime.now(timezone.utc) + timedelta(seconds=1.5)).isoformat(timespec="seconds")
        self.store.update_session(s["id"], {"state": "rate_limited", "backoff_until": until.replace("+00:00", "Z")})
        calls = self.prov.calls
        self.until(lambda: self.notices(s["id"]), msg="job notice")
        time.sleep(0.3)
        self.assertEqual(self.prov.calls, calls, "woke during the backoff")
        self.assertFalse(self.runner.busy(s["id"]))
        self.until(lambda: self.prov.calls > calls, msg="wake after backoff")
        self.until(lambda: not self.runner.busy(s["id"]))
        self.assertEqual(self.store.session(s["id"])["state"], "idle")

    def test_failing_wake_does_not_loop(self):
        s = self.session()
        self.say(s["id"], "bg: true")
        self.until(lambda: not self.runner.busy(s["id"]) and self.jobs(s["id"]))
        from ligand.provider import ProviderError

        class Down:
            calls = 0

            def stream(self, *a, **k):
                Down.calls += 1
                raise ProviderError("down")
                yield
        self.runner.providers["s"] = Down()
        self.until(lambda: self.notices(s["id"]), msg="job notice")
        self.until(lambda: Down.calls >= 1)
        time.sleep(0.5)
        self.until(lambda: not self.runner.busy(s["id"]))
        self.assertEqual(Down.calls, 1, "a failing wake turn restarted itself")

    def test_pre_tool_use_hooks_see_background_bash(self):
        from ligand import hooks as H
        seen = os.path.join(self.tmp, "seen.json")
        hook = os.path.join(self.tmp, "hook.py")
        with open(hook, "w") as f:   # log the input; deny 'forbidden', rewrite 'rewrite-me' (keeping background)
            f.write(f"""import json, sys
d = json.load(sys.stdin)
open({seen!r}, "a").write(json.dumps(d) + "\\n")
cmd = d["tool_input"]["command"]
if "forbidden" in cmd:
    print("no background jobs like that", file=sys.stderr); sys.exit(2)
if "rewrite-me" in cmd:
    print(json.dumps({{"hookSpecificOutput": {{"hookEventName": "PreToolUse", "permissionDecision": "allow",
        "updatedInput": {{**d["tool_input"], "command": "echo rewritten"}}}}}}))
""")
        self.runner.hooks = H.Hooks(self.runner.executor, {"PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": f"{sys.executable} {hook}"}]}]}, False)
        s = self.session()
        self.say(s["id"], "bg: echo forbidden")
        self.until(lambda: not self.runner.busy(s["id"]))
        call = [i for i in self.store.items(s["id"]) if i["type"] == "tool_call"][-1]
        self.assertEqual(call["status"], "denied")
        self.assertEqual(self.jobs(s["id"]), [], "a denied background call must not start a job")
        d = json.loads(open(seen).read().splitlines()[0])
        self.assertEqual((d["tool_name"], d["tool_input"]), ("Bash", {"command": "echo forbidden",
                                                                     "run_in_background": True}))
        self.say(s["id"], "bg: rewrite-me")
        n = self.until(lambda: self.notices(s["id"]), msg="job notice")[0]
        self.assertEqual(self.jobs(s["id"])[0]["command"], "echo rewritten")
        self.assertIn("rewritten", n["text"])
        self.until(lambda: not self.runner.busy(s["id"]))

    def test_ended_session_not_woken(self):
        s = self.session()
        self.say(s["id"], "bg: sleep 0.2")
        self.until(lambda: not self.runner.busy(s["id"]) and self.jobs(s["id"]))
        self.store.update_session(s["id"], {"state": "ended"})
        calls = self.prov.calls
        self.until(lambda: self.notices(s["id"]), msg="job notice")
        time.sleep(0.3)
        self.assertEqual(self.prov.calls, calls)
        self.assertEqual(self.store.session(s["id"])["state"], "ended")

    def test_status_list_kill(self):
        s = self.session()
        self.say(s["id"], "bg: echo hi-there; sleep 30")
        self.until(lambda: not self.runner.busy(s["id"]) and self.jobs(s["id"]))
        jid = self.jobs(s["id"])[0]["id"]
        time.sleep(0.2)
        st = self.runner.jobs.status(self.store.session(s["id"]), jid, 5)
        self.assertIn("running", st.text)
        self.assertIn("hi-there", st.text)
        self.assertIn(jid, self.runner.jobs.listing(self.store.session(s["id"])).text)
        self.say(s["id"], "tool: job_kill " + json.dumps({"job": jid}))
        self.until(lambda: not self.runner.busy(s["id"]) and self.jobs(s["id"])[0]["state"] != "running")
        self.assertEqual(self.jobs(s["id"])[0]["state"], "killed")
        time.sleep(0.3)
        self.assertEqual(self.notices(s["id"]), [], "a requested kill shouldn't wake the agent")
        self.assertFalse(self.runner.jobs.status(self.store.session(s["id"]), "job_nope").ok)

    def test_http_job_view_and_kill(self):
        import urllib.request
        from ligand.server import serve
        from test_e2e import free_port
        _, key = self.store.add_participant("viewer", "human", "Viewer")
        port = free_port()
        httpd = serve(self.store, self.runner, [{"id": "m", "provider": "s", "label": "m"}], "127.0.0.1", port)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

        def req(method, path):
            r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                                       headers={"Authorization": f"Bearer {key}", "X-Ligand": "1"})
            try:
                with urllib.request.urlopen(r, timeout=10) as resp:
                    return resp.status, json.loads(resp.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())
        s = self.session()
        self.say(s["id"], "bg: echo visible; sleep 30")
        self.until(lambda: not self.runner.busy(s["id"]) and self.jobs(s["id"]))
        code, got = req("GET", f"/api/sessions/{s['id']}")
        self.assertEqual(code, 200)
        job = got["session"]["jobs"][0]
        self.assertEqual(set(job) >= {"id", "command", "state", "exit_code", "pid", "log", "started", "ended"}, True)
        time.sleep(0.2)
        code, got = req("GET", f"/api/sessions/{s['id']}/jobs/{job['id']}?lines=5")
        self.assertEqual((code, got["job"]["state"]), (200, "running"))
        self.assertIn("visible", got["tail"])
        code, got = req("POST", f"/api/sessions/{s['id']}/jobs/{job['id']}/kill")
        self.assertEqual((code, got["job"]["state"]), (200, "killed"))
        self.assertEqual(req("GET", f"/api/sessions/{s['id']}/jobs/job_NOPE")[0], 404)

    def test_server_restart_resumes_watching(self):
        s = self.session()
        self.runner.jobs.interval = 30   # this runner won't notice the exit in time
        self.say(s["id"], "bg: sleep 0.4; echo finished")
        self.until(lambda: not self.runner.busy(s["id"]) and self.jobs(s["id"]))
        r2 = self.make_runner()   # "restarted" server on the same store
        self.runner = r2
        self.assertEqual(r2.jobs.resume(), 1)
        n = self.until(lambda: self.notices(s["id"]), msg="job notice after restart")[0]
        self.assertIn("finished", n["text"])
        self.until(lambda: not r2.busy(s["id"]) and any(
            "saw:" in (i.get("text") or "") for i in self.store.items(s["id"]) if i["type"] == "message"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
