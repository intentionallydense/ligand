"""Background jobs: bash background=true, job_status/kill/list, exit notices that wake the session."""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
from ligand import tools as T  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402
from ligand.worker import RemoteExecutor, make_server  # noqa: E402


def _kill_quietly(pid):
    try:
        if T._proc_start(pid) is not None:
            os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


class Scripted:
    """Fake model. User text 'bg: CMD' -> bash background; 'fg: CMD' -> bash foreground; 'tool: NAME {json}' ->
    that tool. A job notice -> 'saw: <first line>'. After a tool result -> 'ok'."""

    def __init__(self):
        self.calls = 0

    def stream(self, model, messages, tools, session_id=None):
        self.calls += 1
        last = messages[-1]
        c = last.get("content") or ""
        if isinstance(c, str):
            c = re.sub(r"\[sent [^\]]*\]\n", "", c)      # when it was sent (memory.stamp)
        if isinstance(c, str):
            c = c.split("\n\n")[-1] if c.split("\n\n")[-1].split(":", 1)[0].strip() in ("bg", "fg", "tool") else c
        if last["role"] == "user" and "[ligand job notice]" in c:
            line = c[c.index("[ligand job notice]"):].splitlines()[0]
            if "loop-me" in line:   # an agent that keeps itself busy with short jobs
                yield ("tool_call", {"id": f"call_{time.time_ns()}", "name": "bash",
                                     "arguments": json.dumps({"command": "sleep 0.7; echo loop-me", "background": True})})
            else:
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

    def test_the_command_arrives_as_written(self):
        """systemd-run fills in ${...} itself unless told not to: ${a[1]} became empty, ${x} the worker's x."""
        out = os.path.join(self.d, "out")
        with unittest.mock.patch.dict(os.environ, {"LIGAND_T": "outside"}):
            T.job_start(self.ctx, self.jd, "job_V1", f"a=(x y); LIGAND_T=inside; echo \"${{a[1]}} ${{LIGAND_T}} $LIGAND_T ${{#a[@]}} $$\" > {out}.new; mv {out}.new {out}")
            self.until_file(out)
        with open(out) as f:
            said = f.read().split()
        self.assertEqual(said[:4], ["y", "inside", "inside", "2"])
        self.assertTrue(said[4].isdigit(), said)

    @unittest.skipUnless(T.job_systemd(), "no systemd user manager here")
    def test_job_runs_in_its_own_user_scope(self):
        r = json.loads(T.job_start(self.ctx, self.jd, "job_S1", "sleep 5").text)
        self.addCleanup(T.job_kill, self.ctx, self.jd, "job_S1", 0.5)
        self.assertEqual(r["unit"], "ligand-job-job_S1.scope")
        with open(f"/proc/{r['pid']}/cgroup") as f:
            self.assertIn("ligand-job-job_S1.scope", f.read(), "the job is still in the worker's cgroup")

    @unittest.skipUnless(T.job_systemd(), "no systemd user manager here")
    def test_kill_reaches_processes_that_left_the_group(self):
        pidf = os.path.join(self.d, "escapee")
        T.job_start(self.ctx, self.jd, "job_E1", f"setsid sleep 30 & echo $! > {pidf}; sleep 30")
        self.until_file(pidf)
        esc = int(open(pidf).read())
        self.addCleanup(lambda: _kill_quietly(esc))
        self.assertNotEqual(os.getpgid(esc), json.loads(T.job_tail(self.ctx, self.jd, "job_E1", 1).text)["pid"])
        self.assertEqual(json.loads(T.job_kill(self.ctx, self.jd, "job_E1", 1).text)["state"], "killed")
        t0 = time.time()
        while time.time() - t0 < 5 and T._proc_start(esc) is not None:
            time.sleep(0.05)
        self.assertIsNone(T._proc_start(esc), "a process that left the job's group survived job_kill")

    def test_fallback_without_systemd(self):
        old = os.environ.get("LIGAND_JOB_SYSTEMD")
        os.environ["LIGAND_JOB_SYSTEMD"] = "0"
        self.addCleanup(lambda: os.environ.pop("LIGAND_JOB_SYSTEMD") if old is None else
                        os.environ.__setitem__("LIGAND_JOB_SYSTEMD", old))
        r = json.loads(T.job_start(self.ctx, self.jd, "job_F1", "exit 4").text)
        self.assertIsNone(r["unit"])
        self.assertEqual(self.wait_state("job_F1", "exited")["exit_code"], 4)

    def until_file(self, p, timeout=5):
        t0 = time.time()
        while time.time() - t0 < timeout:
            if os.path.exists(p) and open(p).read().strip():
                return
            time.sleep(0.05)
        self.fail(f"{p} never appeared")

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


class LostTheRace(unittest.TestCase):
    def run_it(self, first, times, sandboxed=True):
        """The wrapper itself, with a "sandbox" that says `first` and fails the first `times` times."""
        import subprocess
        from test_e2e import tmpdir
        d = tmpdir()
        with open(os.path.join(d, "box"), "w") as f:
            f.write(f"""#!/usr/bin/env bash
echo x >>{d}/tries
[ $(wc -l <{d}/tries) -gt {times} ] || {{ printf '%b' "{first}" >&2; exit 1; }}
exec "$@"
""")
        os.chmod(os.path.join(d, "box"), 0o755)
        subprocess.run(["bash", "-c", T.JOB_WRAP, "ligand-job", "echo ran; exit 3", f"{d}/log", f"{d}/exit", *([f"{d}/box"] if sandboxed else [])], timeout=20)
        return open(f"{d}/log").read().replace("\x1b]0;\x07", ""), open(f"{d}/exit").read().strip(), len(open(f"{d}/tries").readlines()) if sandboxed else 0

    def test_only_a_lost_overlay_mount_is_tried_again(self):
        lost = "bwrap: Can't make overlay mount on (null) with options x: Invalid argument\\n"
        self.assertEqual(self.run_it(lost, 0), ("ran\n", "3", 1))      # its own failure is its own
        self.assertEqual(self.run_it(lost, 2), ("ran\n", "3", 3))
        log, code, n = self.run_it(lost, 99)
        self.assertEqual((log.count("bwrap"), code, n), (1, "1", 5))
        for other in ("something else\\n", "said something\\n" + lost, lost + "and more\\n", ""):
            self.assertEqual(self.run_it(other, 1)[1:], ("1", 1), other)
        self.assertEqual(self.run_it("", 0, sandboxed=False)[:2], ("ran\n", "3"))


class Shutdown(unittest.TestCase):
    """Store.close(): every thread shares one SQLite connection; closing it under a running query is a segfault."""

    def test_close_while_threads_are_querying(self):
        code = """if True:
            import sys, tempfile, threading, time
            from ligand.store import Store
            def hammer(st):
                try:
                    while True:
                        st.events_after(0); st.blob_info("blob_0"); st.uploaded_by("blob_0", "x")
                except Exception:
                    pass
            for i in range(40):
                with tempfile.TemporaryDirectory() as d:
                    st = Store(d)
                    for k in range(50):
                        st.emit("x", {"k": k})
                    ts = [threading.Thread(target=hammer, args=(st,), daemon=True) for _ in range(6)]
                    [t.start() for t in ts]
                    time.sleep(0.01)
                    getattr(st, "close", st.db.close)()
                    [t.join(5) for t in ts]
                    assert not any(t.is_alive() for t in ts)
            print("fine")"""
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=100,
                           cwd=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
        self.assertEqual((r.returncode, r.stdout), (0, "fine\n"), r.stderr[-2000:])

    def store(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        return Store(d)

    def test_close_waits_for_background_threads(self):
        st, done = self.store(), []

        def work():
            st.closing.wait(10)
            time.sleep(0.3)
            st.emit("x", {})   # still open: close() is waiting for this thread
            done.append(1)
        st.spawn(work, name="w")
        self.assertEqual(st.close(), [])
        self.assertEqual(done, [1])
        self.assertIsNone(st.spawn(work), "a thread started after close")
        self.assertEqual(st.close(), [])   # twice is fine

    def test_close_gives_up_on_a_stuck_thread(self):
        st, gate, err = self.store(), threading.Event(), []

        def work():
            gate.wait(10)
            try:
                st.emit("x", {})
            except Exception as e:
                err.append(type(e).__name__)
        t = st.spawn(work, name="stuck")
        t0 = time.time()
        self.assertEqual(st.close(timeout=0.2), ["stuck"])
        self.assertLess(time.time() - t0, 3)
        gate.set()
        t.join(5)
        self.assertEqual(err, ["ProgrammingError"])   # an exception, not a crash

    def test_runner_threads_stop(self):
        st = self.store()
        r = Runner(st, {"s": Scripted()}, {"m": "s"}, house_rules=os.path.join(st.dir, "none.md"))
        r.project.state.delay = 60
        r.jobs.interval = 60
        r.jobs.deferred.add("ses_x")
        r.jobs.poll_once = lambda: True
        r.jobs.ensure_watcher()
        r.project.state.kick("ses_x")
        self.assertEqual({t.name for t in st._threads}, {"jobs", "state-ses_x"})
        t0 = time.time()
        self.assertEqual(st.close(), [])
        self.assertLess(time.time() - t0, 3)


class RunnerJobs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.work = os.path.join(self.tmp, "work")
        os.makedirs(self.work)
        self.store = Store(os.path.join(self.tmp, "db"))
        self.addCleanup(self.store.close)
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
            "created": t, "updated": t, **extra}, self.human["id"])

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
        self.say(s["id"], "bg: sleep 1")
        self.until(lambda: not self.runner.busy(s["id"]) and self.jobs(s["id"]))
        self.assertEqual(self.notices(s["id"]), [], "the job ended before the test could rate-limit the session")
        until = (datetime.now(timezone.utc) + timedelta(seconds=2.5)).isoformat(timespec="milliseconds")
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
        go = os.path.join(self.tmp, "go")   # the job ends only once the failing provider is in place
        self.say(s["id"], f"bg: while [ ! -e {go} ]; do sleep 0.05; done")
        self.until(lambda: not self.runner.busy(s["id"]) and self.jobs(s["id"]))
        from ligand.provider import ProviderError

        class Down:
            calls = 0

            def stream(self, *a, **k):
                Down.calls += 1
                raise ProviderError("down")
                yield
        self.runner.providers["s"] = Down()
        open(go, "w").close()
        self.until(lambda: self.notices(s["id"]), msg="job notice")
        self.until(lambda: Down.calls >= 1, msg="wake")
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

    def wake_turns(self, sid):
        return {i["turn"] for i in self.store.items(sid) if i["type"] == "tool_call"}

    def test_job_wakeups_are_capped(self):
        from ligand import jobs as J
        self.runner.transcript.sync = lambda s: None   # it takes a moment, in which a job can end in the turn that started it
        s = self.session()
        self.say(s["id"], "bg: sleep 0.7; echo loop-me")     # longer than the turn that starts it, or it wakes nobody
        paused = self.until(lambda: [i for i in self.store.items(s["id"]) if i.get("kind") == "job_wake_paused"],
                            timeout=40, msg="wake cap")
        self.assertEqual(paused[0]["reason"], "cap")
        self.until(lambda: not self.runner.busy(s["id"]) and all(
            j["state"] != "running" for j in self.jobs(s["id"])))
        time.sleep(0.4)
        # the human's turn plus WAKE_CAP job-woken turns, each starting one job; then it stops
        self.assertEqual(len(self.wake_turns(s["id"])), 1 + J.WAKE_CAP)
        self.assertEqual(len(self.jobs(s["id"])), 1 + J.WAKE_CAP)
        self.assertEqual(len(self.notices(s["id"])), 1 + J.WAKE_CAP, "the last notice is still recorded")
        calls = self.prov.calls
        time.sleep(0.4)
        self.assertEqual(self.prov.calls, calls)
        # a human message resets the count: the next job wakes the agent again
        self.say(s["id"], "bg: sleep 0.7; echo after-human")
        self.until(lambda: any("saw:" in (i.get("text") or "") and "after-human" in i["text"]
                               for i in self.store.items(s["id"]) if i["type"] == "message"), msg="wake after reset")

    def test_what_comes_in_during_the_last_answer_is_answered(self):
        """The model's last request was already out: the answer is recorded after the notice (or the steer)."""
        for what in ("job", "steer"):
            with self.subTest(what):
                s, seen = self.session(), []
                sid = s["id"]

                def stream(model, messages, tools, session_id=None):
                    seen.append(messages)
                    if len(seen) == 1:
                        if what == "job":
                            self.runner.jobs.deliver(sid, "Background job job_1 exited", {"id": "job_1"})
                        else:
                            self.store.add_item(sid, self.runner.active_turn[sid], self.human["id"], "message", {
                                "role": "user", "text": "and this", "attachments": [], "steered": True})
                    yield ("text", "ok")
                    yield ("done", {"finish": "stop", "usage": None})
                self.prov.stream = stream
                self.say(sid, "hello")
                self.until(lambda: len(seen) > 1 and not self.runner.busy(sid), msg="an answer to it")
                time.sleep(0.3)
                self.assertEqual(len(seen), 2)
                self.assertEqual([m["role"] for m in seen[1]][-2:], ["assistant", "user"])
                self.assertIn("while you were working", seen[1][-1]["content"])
                self.assertIn({"job": "job_1", "steer": "and this"}[what], str(seen[1]))

    def steer(self, sid, text="and this"):
        return self.store.add_item(sid, self.runner.active_turn[sid], self.human["id"], "message", {
            "role": "user", "text": text, "attachments": [], "steered": True})

    def failing(self, sid, error, then_ok=99, come_in=None):
        """The provider fails with `error` until call number `then_ok`; during the first call something comes in."""
        seen = []

        def stream(model, messages, tools, session_id=None):
            seen.append(messages)
            if len(seen) == 1:
                (come_in or (lambda: self.steer(sid)))()
            if len(seen) < then_ok:
                raise error
            yield ("text", "ok")
            yield ("done", {"finish": "stop", "usage": None})
        self.prov.stream = stream
        self.say(sid, "hello")
        return seen

    def test_provider_failures_never_loop(self):
        from ligand import loop as L
        from ligand.provider import ProviderError, RateLimited
        notice = lambda sid: lambda: self.runner.jobs.deliver(sid, "Background job job_1 exited", {"id": "job_1"})  # noqa: E731
        for name, error, most in (("error", ProviderError("HTTP 500"), 1), ("crash", RuntimeError("x"), 1),
                                  ("429 without a wait", RateLimited(0), L.RETRIES)):
            for what in ("steer", "job"):
                with self.subTest(name, what=what):
                    sid = self.session()["id"]
                    seen = self.failing(sid, error, come_in=notice(sid) if what == "job" else None)
                    time.sleep(0.8)
                    self.assertFalse(self.runner.busy(sid))
                    self.assertEqual(len(seen), most)
                    # nothing is lost: the next turn has it
                    self.prov.stream = lambda model, messages, tools, session_id=None: (
                        seen.append(messages), iter([("text", "ok"), ("done", {"finish": "stop", "usage": None})]))[1]
                    self.say(sid, "again")
                    self.until(lambda: not self.runner.busy(sid))
                    self.assertIn({"steer": "and this", "job": "job_1"}[what], str(seen[-1]))
                    self.assertEqual(len(seen), most + 1)

    def test_a_steer_waits_for_the_backoff(self):
        from ligand.provider import RateLimited
        sid = self.session()["id"]
        seen = self.failing(sid, RateLimited(2), then_ok=2)
        time.sleep(0.6)
        self.assertEqual((len(seen), self.store.session(sid)["state"]), (1, "rate_limited"))
        self.until(lambda: len(seen) == 2 and not self.runner.busy(sid), msg="the turn after the backoff")
        self.assertIn("and this", str(seen[1][-1]))
        time.sleep(0.3)
        self.assertEqual(len(seen), 2)

    def test_late_messages_go_through_the_prompt_hooks(self):
        from ligand import hooks as H
        hook = os.path.join(self.tmp, "guard.py")
        with open(hook, "w") as f:
            f.write("import json, sys\nif 'forbidden' in json.load(sys.stdin)['prompt']:\n"
                    "    print('no', file=sys.stderr); sys.exit(2)\n")
        self.runner.hooks = H.Hooks(self.runner.executor, {"UserPromptSubmit": [
            {"hooks": [{"type": "command", "command": f"{sys.executable} {hook}"}]}]}, False)
        for texts, calls in ((["forbidden a"], 1), (["forbidden b", "fine"], 2)):
            with self.subTest(texts=texts):
                sid, seen = self.session()["id"], []

                def stream(model, messages, tools, session_id=None):
                    seen.append(messages)
                    if len(seen) == 1:
                        for t in texts:
                            self.steer(sid, t)
                    yield ("text", "ok")
                    yield ("done", {"finish": "stop", "usage": None})
                self.prov.stream = stream
                self.say(sid, "hello")
                self.until(lambda: sum(bool(i.get("hook_blocked")) and i["type"] == "message" for i in self.store.items(sid))
                           and not self.runner.busy(sid), msg="the hook's answer")
                time.sleep(0.2)
                self.say(sid, "next")
                self.until(lambda: not self.runner.busy(sid))
                self.assertNotIn("forbidden", str(seen))
                self.assertEqual(len(seen), calls + 1)
                self.assertEqual("while you were working" in str(seen[-1]), calls == 2)

    def test_a_queued_message_is_what_the_request_ends_with(self):
        from ligand.server import Api
        api, sid, seen = Api(self.store, self.runner, []), self.session()["id"], []

        def stream(model, messages, tools, session_id=None):
            seen.append(messages)
            if len(seen) == 1:
                self.assertTrue(api.post_input(self.human, {"text": "queued one", "client_id": "q"}, {}, sid)[1]["queued"])
            yield ("text", "ok")
            yield ("done", {"finish": "stop", "usage": None})
        self.prov.stream = stream
        self.say(sid, "hello")
        self.until(lambda: len(seen) == 2 and not self.runner.busy(sid))
        self.assertNotIn("queued one", str(seen[0]))
        self.assertIn("queued one", str(seen[1]))
        self.assertEqual(seen[1][-1]["role"], "user")

    def test_a_capped_late_notice_still_folds(self):
        sid, kicked = self.session()["id"], []
        self.runner.folder.kick = kicked.append
        self.runner.jobs.wake_blocked = lambda s: "cap"

        def stream(model, messages, tools, session_id=None):
            self.runner.jobs.deliver(sid, "Background job job_1 exited", {"id": "job_1"})
            yield ("text", "ok")
            yield ("done", {"finish": "stop", "usage": None})
        self.prov.stream = stream
        self.say(sid, "hello")
        self.until(lambda: not self.runner.busy(sid))
        self.until(lambda: kicked == [sid], msg="folding")

    def test_interrupt_stops_wakeups_until_human(self):
        s = self.session()
        self.say(s["id"], "bg: sleep 0.6; echo late")
        self.until(lambda: not self.runner.busy(s["id"]) and self.jobs(s["id"]))
        self.say(s["id"], "fg: sleep 5")
        time.sleep(0.2)
        self.assertTrue(self.runner.interrupt(s["id"]))
        self.until(lambda: not self.runner.busy(s["id"]))
        calls = self.prov.calls
        self.until(lambda: self.notices(s["id"]), msg="job notice")
        time.sleep(0.4)
        self.assertEqual(self.prov.calls, calls, "woke a session the user had interrupted")
        paused = [i for i in self.store.items(s["id"]) if i.get("kind") == "job_wake_paused"]
        self.assertEqual([p["reason"] for p in paused], ["interrupted"])
        # the next human message brings the notice along and wakes normally afterwards
        self.say(s["id"], "hello")
        self.until(lambda: not self.runner.busy(s["id"]) and self.prov.calls > calls)
        rendered = self.runner.messages(self.store.session(s["id"]))
        self.assertTrue(any("late" in str(m["content"]) for m in rendered if m["role"] == "user"))
        self.assertIsNone(self.runner.jobs.wake_blocked(s["id"]))

    def test_job_notice_after_image_message_renders(self):
        """Regression: a job notice merged into a user message whose content is image parts (a list)."""
        import struct
        import zlib

        def chunk(t, d):
            return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
        png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 3, 2, 8, 2, 0, 0, 0)) + \
            chunk(b"IDAT", zlib.compress(b"\0" + b"\0" * 9 + b"\0" + b"\0" * 9)) + chunk(b"IEND", b"")
        ref = self.store.put_blob(png, "image/png")
        items = [
            {"seq": 1, "turn": "t1", "type": "message", "role": "user", "text": "look",
             "attachments": [{"blob_id": ref["blob_id"], "name": "a.png", "mime": "image/png", "width": 3,
                              "height": 2}]},
            {"seq": 2, "turn": "t1", "type": "notice", "kind": "job", "text": "Background job job_X exited 0"}]
        msgs = self.runner.render(items, cut=None, images=True)
        self.assertEqual(len(msgs), 1)
        content = msgs[0]["content"]
        self.assertIsInstance(content, list)
        self.assertTrue(all(isinstance(p, dict) for p in content), content[:5])
        self.assertEqual(content[0], {"type": "text", "text": "look"})
        self.assertEqual(content[1]["type"], "image_url")
        self.assertEqual(content[-1], {"type": "text", "text": "[ligand job notice] Background job job_X exited 0"})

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

    def test_an_overlays_job_is_told_what_it_wont_see(self):
        s = self.session()
        for pl, told in ((s["placement"], False), ({**s["placement"], "workspace": "worktree"}, False), ({**s["placement"], "workspace": "overlay"}, True)):
            r = self.runner.jobs.start({**s, "placement": pl}, "true")
            self.assertEqual((r.ok, "Restart a server" in r.text), (True, told), r.text)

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


class JobReadLongLine(unittest.TestCase):
    """Sylvia 12-31: Claude Code's Read of an image is one multi-MB stream-json line; job_read returned nothing for it
    (no newline in its 256 KB window), forever, and the turn hung. Now it reads on to the line's end."""

    def test_a_line_longer_than_the_window(self):
        from ligand import tools as T
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        log = os.path.join(d, "j.log")
        big = json.dumps({"type": "user", "x": "A" * 3_000_000}) + "\n"
        with open(log, "wb") as f:
            f.write((big + '{"type":"result"}\n').encode())
        with unittest.mock.patch.object(T, "_job_state", lambda dir, job: {"state": "running", "log": log,
                                                                         "bytes": os.path.getsize(log)}):
            r = json.loads(T.job_read(None, d, "j", 0).text)
            self.assertEqual(r["data"], big)
            self.assertTrue(r["more"])
            r2 = json.loads(T.job_read(None, d, "j", r["next"]).text)
            self.assertEqual(r2["data"], '{"type":"result"}\n')
            # a line still being written stays unread until its newline comes
            with open(log, "ab") as f:
                f.write(b'{"partial": "' + b"B" * 400_000)
            r3 = json.loads(T.job_read(None, d, "j", r2["next"]).text)
            self.assertEqual((r3["data"], r3["next"]), ("", r2["next"]))
