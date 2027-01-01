"""The Claude Code backend (claude_code.py): a fake `claude` that prints stream-json, run as a job by the worker."""
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
from ligand import claude_code as CC  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402
from test_jobs import Scripted  # noqa: E402

FAKE = r'''#!/usr/bin/env python3
import json, os, select, sys, time
a = sys.argv[1:]
assert "--input-format" in a and a[a.index("--input-format") + 1] == "stream-json"
model = a[a.index("--model") + 1]
resume = a[a.index("--resume") + 1] if "--resume" in a else None
sysp = a[a.index("--append-system-prompt") + 1] if "--append-system-prompt" in a else None
def out(o):
    print(json.dumps(o), flush=True)
sid = resume or "cc-sess-1"
print("some stderr noise", file=sys.stderr, flush=True)
n = 0
for raw in sys.stdin:
    msg = json.loads(raw)
    if msg.get("type") != "user":
        continue
    n += 1
    prompt = msg["message"]["content"]
    out({"type": "system", "subtype": "init", "session_id": sid, "model": "claude-test-" + model})
    if prompt.startswith("slow"):
        r, _, _ = select.select([sys.stdin], [], [], 30)
        line = sys.stdin.readline() if r else ""
        if "interrupt" in line:
            out({"type": "result", "subtype": "error_during_execution", "is_error": True, "session_id": sid,
                 "usage": {"input_tokens": 1, "output_tokens": 1}})
            continue
    if prompt.startswith("die"):
        print("boom: login expired", flush=True)
        sys.exit(3)
    out({"type": "assistant", "session_id": sid, "message": {"model": "claude-test", "content": [
        {"type": "thinking", "thinking": "hmm"},
        {"type": "text", "text": "running ls"},
        {"type": "tool_use", "id": "toolu_%d" % n, "name": "Bash", "input": {"command": "ls"}}]}})
    out({"type": "user", "session_id": sid, "message": {"content": [
        {"type": "tool_result", "tool_use_id": "toolu_%d" % n, "content": [{"type": "text", "text": "a.txt\nb.txt"}]}]}})
    out({"type": "assistant", "session_id": sid, "message": {"content": [
        {"type": "text", "text": ("[sys: %s] " % sysp if sysp else "") + "you said: %s (pid %d, message %d%s)" % (prompt, os.getpid(), n,
                                                                         ", resumed " + resume if resume else "")}]}})
    out({"type": "result", "subtype": "success", "is_error": False, "session_id": sid, "result": "done",
         "total_cost_usd": 0.0123, "num_turns": 2,
         "usage": {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 300}})
'''


class ClaudeCodeBackend(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.work = os.path.join(self.tmp, "work")
        os.makedirs(self.work)
        self.fake = os.path.join(self.tmp, "claude")
        with open(self.fake, "w") as f:
            f.write(FAKE)
        os.chmod(self.fake, os.stat(self.fake).st_mode | stat.S_IEXEC)
        self.store = Store(os.path.join(self.tmp, "db"))
        self.addCleanup(self.store.close)
        self.human, _ = self.store.add_participant("sylvia", "human", "Sylvia")
        self.prov = Scripted()
        self.runner = Runner(self.store, {"s": self.prov}, {"m": "s"},
                             house_rules=os.path.join(self.tmp, "none.md"), claude_code={"bin": self.fake})
        self.runner.jobs.root = os.path.join(self.tmp, "cache")
        self.runner.jobs.interval = 0.05

    def session(self, **extra):
        agent = self.store.internal_agent()
        t = now()
        return self.store.create_session({
            "id": new_id("ses"), "title": "t", "owner": self.human["id"], "participants": [self.human["id"]],
            "agent": agent["id"], "model": "sonnet", "backend": "claude-code",
            "placement": {"kind": "tin", "path": self.work}, "workspace_status": None, "mode": "bypass",
            "grants": [], "state": "idle", "backoff_until": None, "created": t, "updated": t, **extra},
            self.human["id"])

    def say(self, sid, text):
        t = self.store.create_turn({"id": new_id("trn"), "session": sid, "actor": self.human["id"],
                                    "client_id": new_id("cli"), "started": now(), "ended": None})
        self.store.add_item(sid, t["id"], self.human["id"], "message", {"role": "user", "text": text})
        self.assertTrue(self.runner.start_turn(sid, t))
        return t

    def idle(self, sid, timeout=15):
        t0 = time.time()
        while time.time() - t0 < timeout:
            if not self.runner.busy(sid):
                return
            time.sleep(0.05)
        self.fail("turn didn't end")

    def of(self, sid, type_):
        return [i for i in self.store.items(sid) if i["type"] == type_]

    def replies(self, sid):
        return [m["text"] for m in self.of(sid, "message") if m.get("role") == "assistant"]

    def test_one_process_many_turns(self):
        s = self.session()
        self.say(s["id"], "hello there")
        self.idle(s["id"])
        self.assertEqual(self.replies(s["id"])[0], "running ls")
        self.assertRegex(self.replies(s["id"])[1], r"you said: hello there \(pid \d+, message 1\)")
        self.assertEqual(self.of(s["id"], "thinking")[0]["text"], "hmm")
        call, res = self.of(s["id"], "tool_call")[0], self.of(s["id"], "tool_result")[0]
        self.assertEqual((call["tool"], call["args"], call["status"]), ("Bash", {"command": "ls"}, "done"))
        self.assertEqual((res["call_id"], res["ok"], res["text"]), ("toolu_1", True, "a.txt\nb.txt"))
        cc = self.store.session(s["id"])["cc"]
        self.assertEqual(cc["session_id"], "cc-sess-1")
        u = self.store.session(s["id"])["usage"]
        self.assertEqual((u["prompt_tokens"], u["completion_tokens"], u["cached_tokens"]), (310, 20, 300))   # input + cache reads (Messages API usage)
        self.assertEqual(self.prov.calls, 0)      # the native provider was never asked
        pid = re.search(r"pid (\d+)", self.replies(s["id"])[1]).group(1)
        # the second turn goes to the same process: message 2, no --resume
        self.say(s["id"], "again")
        self.idle(s["id"])
        self.assertEqual(self.replies(s["id"])[-1], f"you said: again (pid {pid}, message 2)")
        # a model change starts a new process that resumes the session
        self.store.update_session(s["id"], {"model": "opus"})
        self.say(s["id"], "third")
        self.idle(s["id"])
        self.assertRegex(self.replies(s["id"])[-1], r"you said: third \(pid \d+, message 1, resumed cc-sess-1\)")
        self.assertNotIn(f"pid {pid}", self.replies(s["id"])[-1])
        self.runner.cc.stop(s["id"])

    def test_agent_preamble_in_system_prompt(self):
        """config agent_preamble: appended to Claude Code's system prompt at every process start (so compaction keeps
        it); the user's messages are untouched; a missing file means no flag."""
        pre = os.path.join(self.tmp, "PREAMBLE.md")
        with open(pre, "w") as f:
            f.write("LLMs have proved theorems.\n")
        self.runner.preamble_path = pre
        s = self.session()
        self.say(s["id"], "hello there")
        self.idle(s["id"])
        self.assertRegex(self.replies(s["id"])[1], r"^\[sys: LLMs have proved theorems\.\] you said: hello there \(pid")
        self.runner.cc.stop(s["id"])
        self.say(s["id"], "again")          # a new process resumes the session: still in its system prompt
        self.idle(s["id"])
        self.assertRegex(self.replies(s["id"])[-1], r"^\[sys: LLMs have proved theorems\.\] you said: again \(pid \d+, message 1, resumed")
        self.runner.cc.stop(s["id"])
        self.runner.preamble_path = os.path.join(self.tmp, "missing.md")
        self.assertNotIn("--append-system-prompt", self.runner.cc.command(self.store.session(s["id"])))

    def test_state_patch_without_change_writes_nothing(self):
        """The turn's poll patches the same output offset 4 times a second while Claude Code thinks: no event for those."""
        s = self.session()
        cc = self.runner.cc
        cc._cc(s["id"], offset=7)
        seq = self.store.last_seq
        self.assertEqual(cc._cc(s["id"], offset=7)["offset"], 7)
        self.assertEqual(self.store.last_seq, seq)
        cc._cc(s["id"], offset=8)
        self.assertEqual(self.store.last_seq, seq + 1)
        self.assertEqual(self.store.session(s["id"])["cc"]["offset"], 8)

    def test_failure_is_shown(self):
        s = self.session()
        self.say(s["id"], "die now")
        self.idle(s["id"])
        n = [i["text"] for i in self.of(s["id"], "notice")]
        self.assertTrue(any("ended without a result (exit 3)" in t and "login expired" in t for t in n), n)

    def test_stop_kills_it(self):
        s = self.session()
        self.say(s["id"], "slow please")
        time.sleep(1.0)
        self.runner.interrupt(s["id"])
        t0 = time.time()
        self.idle(s["id"], timeout=10)
        self.assertLess(time.time() - t0, 8)
        self.assertTrue(any(i.get("interrupted") for i in self.of(s["id"], "notice")))
        # it stopped on request and lives on: the next message goes to the same process
        self.say(s["id"], "after")
        self.idle(s["id"])
        self.assertRegex(self.replies(s["id"])[-1], r"you said: after \(pid \d+, message 2\)")
        self.runner.cc.stop(s["id"])

    def test_failed_write_stops_process(self):
        # a timed-out write may leave half a line in the pipe, so the process must not be written to again
        s = self.session()
        self.say(s["id"], "hi")
        self.idle(s["id"])
        job = self.store.session(s["id"])["cc"]["job"]
        real = self.runner.executor

        def flaky(name, args, ctx):
            if name == "job_write":
                from ligand.tools import ToolResult
                return ToolResult(False, "timed out writing to the job's input pipe", "error")
            return real(name, args, ctx)
        self.runner.executor = flaky
        self.say(s["id"], "again")
        self.idle(s["id"])
        self.runner.executor = real
        self.assertIsNone(self.store.session(s["id"])["cc"].get("job"))
        st = json.loads(real("job_tail", {"dir": self.runner.jobs.job_dir(s["id"]), "job": job, "lines": 0},
                             self.runner.tool_ctx(self.store.session(s["id"]))).text)
        self.assertNotEqual(st["state"], "running")
        self.say(s["id"], "third")      # a fresh process resumes the session, and the unsent message isn't lost
        self.idle(s["id"])
        self.assertRegex(self.replies(s["id"])[-1],
                         r"you said: again\n\nthird \(pid \d+, message 1, resumed cc-sess-1\)")
        self.runner.cc.stop(s["id"])

    def test_idle_process_ends(self):
        self.runner.cc.idle_secs = 0.5
        s = self.session()
        self.say(s["id"], "hi")
        self.idle(s["id"])
        self.assertTrue(self.store.session(s["id"])["cc"]["job"])
        t0 = time.time()
        while self.store.session(s["id"])["cc"].get("job") and time.time() - t0 < 6:
            time.sleep(0.1)
        self.assertIsNone(self.store.session(s["id"])["cc"].get("job"))
        self.say(s["id"], "back")     # a new process, resuming the session
        self.idle(s["id"])
        self.assertRegex(self.replies(s["id"])[-1], r"message 1, resumed cc-sess-1")
        self.runner.cc.stop(s["id"])

    def test_sandboxed_refused_by_driver(self):
        import threading
        s = self.session(placement={"kind": "sandbox", "path": self.work})
        t = self.store.create_turn({"id": new_id("trn"), "session": s["id"], "actor": self.human["id"],
                                    "client_id": None, "started": now(), "ended": None})
        self.runner.cc.run_turn(s, t, threading.Event())
        self.assertTrue(any("sandboxed" in i["text"] for i in self.of(s["id"], "notice")))

    def test_command_and_input(self):
        cmd = self.runner.cc.command({"model": "opus", "cc": {"session_id": "x y"}})
        self.assertIn("--input-format stream-json", cmd)
        self.assertIn("--resume 'x y'", cmd)
        line = self.runner.cc.user_line("it's\n$(rm -rf /)")
        self.assertEqual(json.loads(line)["message"]["content"], "it's\n$(rm -rf /)")
        self.assertTrue(line.endswith("\n") and line.count("\n") == 1)
        self.assertTrue(CC.valid_model("claude-opus-5-5") and not CC.valid_model("opus; rm"))


if __name__ == "__main__":
    unittest.main()


class CcUsage(unittest.TestCase):
    def test_prompt_counts_the_cache(self):
        from ligand import claude_code as CC
        from ligand import usage as U
        u = U.normalize(CC._cc_usage({"input_tokens": 5, "cache_read_input_tokens": 1000,
                                      "cache_creation_input_tokens": 200, "output_tokens": 9}))
        self.assertEqual((u["prompt_tokens"], u["cached_tokens"]), (1205, 1000))
        self.assertEqual(CC._cc_usage({"input_tokens": 5}), {"input_tokens": 5})
