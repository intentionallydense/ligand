"""The Claude Code backend (claude_code.py): a fake `claude` that prints stream-json, run as a job by the worker."""
import json
import os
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
import json, sys, time
a = sys.argv[1:]
prompt = a[a.index("-p") + 1]
model = a[a.index("--model") + 1]
resume = a[a.index("--resume") + 1] if "--resume" in a else None
def out(o):
    print(json.dumps(o), flush=True)
sid = resume or "cc-sess-1"
print("some stderr noise", file=sys.stderr, flush=True)
out({"type": "system", "subtype": "init", "session_id": sid, "model": "claude-test-" + model})
if prompt.startswith("slow"):
    time.sleep(30)
if prompt.startswith("die"):
    print("boom: login expired", flush=True)
    sys.exit(3)
out({"type": "assistant", "session_id": sid, "message": {"model": "claude-test", "content": [
    {"type": "thinking", "thinking": "hmm"},
    {"type": "text", "text": "running ls"},
    {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "ls"}}]}})
out({"type": "user", "session_id": sid, "message": {"content": [
    {"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": "a.txt\nb.txt"}]}]}})
out({"type": "assistant", "session_id": sid, "message": {"content": [
    {"type": "text", "text": "you said: " + prompt + (" (resumed " + resume + ")" if resume else "")}]}})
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

    def test_turn_becomes_items_and_resumes(self):
        s = self.session()
        self.say(s["id"], "hello there")
        self.idle(s["id"])
        msgs = [m["text"] for m in self.of(s["id"], "message") if m.get("role") == "assistant"]
        self.assertEqual(msgs, ["running ls", "you said: hello there"])
        self.assertEqual(self.of(s["id"], "thinking")[0]["text"], "hmm")
        call, res = self.of(s["id"], "tool_call")[0], self.of(s["id"], "tool_result")[0]
        self.assertEqual((call["tool"], call["args"], call["status"]), ("Bash", {"command": "ls"}, "done"))
        self.assertEqual((res["call_id"], res["ok"], res["text"]), ("toolu_1", True, "a.txt\nb.txt"))
        self.assertEqual(self.store.session(s["id"])["cc"]["session_id"], "cc-sess-1")
        u = self.store.session(s["id"])["usage"]
        self.assertEqual((u["prompt_tokens"], u["completion_tokens"], u["cached_tokens"]), (10, 20, 300))
        self.assertEqual(self.prov.calls, 0)      # the native provider was never asked
        # the second turn resumes the same Claude Code session, and is sent only what's new
        self.say(s["id"], "again")
        self.idle(s["id"])
        last = [m["text"] for m in self.of(s["id"], "message") if m.get("role") == "assistant"][-1]
        self.assertEqual(last, "you said: again (resumed cc-sess-1)")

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

    def test_sandboxed_refused_by_driver(self):
        import threading
        s = self.session(placement={"kind": "sandbox", "path": self.work})
        t = self.store.create_turn({"id": new_id("trn"), "session": s["id"], "actor": self.human["id"],
                                    "client_id": None, "started": now(), "ended": None})
        self.runner.cc.run_turn(s, t, threading.Event())
        self.assertTrue(any("sandboxed" in i["text"] for i in self.of(s["id"], "notice")))

    def test_command_quotes_prompt(self):
        cmd = self.runner.cc.command({"model": "opus", "cc": {"session_id": "x y"}}, "it's $(rm -rf /)")
        self.assertIn("'it'\"'\"'s $(rm -rf /)'", cmd)
        self.assertIn("--resume 'x y'", cmd)
        self.assertTrue(CC.valid_model("claude-opus-5-5") and not CC.valid_model("opus; rm"))


if __name__ == "__main__":
    unittest.main()
