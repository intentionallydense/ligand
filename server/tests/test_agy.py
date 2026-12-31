"""The Antigravity ACP backend (agy.py): fake long-lived `antigravity acp` JSON-RPC 2.0 server, HTTP API switching
& sandbox guards, plus an optional live E2E smoke test when an authenticated `antigravity` binary is present."""
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
from ligand import agy as AGY  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.server import Api  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402
from test_jobs import Scripted  # noqa: E402

FAKE_AGY = r'''#!/usr/bin/env python3
import json, os, select, sys
a = sys.argv[1:]
assert a and a[0] == "acp"
assert "--stdio" in a

def send(obj):
    print(json.dumps(obj), flush=True)

print("agy startup stderr line", file=sys.stderr, flush=True)
sid = None
resumed_from = None
active_model = "gemini-4-neon"
prompts = 0

while True:
    raw = sys.stdin.readline()
    if not raw:
        break
    msg = json.loads(raw)
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}

    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": 1,
            "agentInfo": {"name": "Fake Antigravity ACP", "version": "1.6.5"},
            "agentCapabilities": {"loadSession": True, "sessionCapabilities": {"resume": {}, "close": {}}}
        }})
    elif method == "session/new":
        sid = "agy-sess-1"
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {"sessionUpdate": "usage_update", "used": 0, "size": 1048576}}})
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "sessionId": sid,
            "configOptions": [{"id": "model", "type": "select", "currentValue": active_model,
                               "options": [{"value": "gemini-4-neon", "name": "Gemini Neon"},
                                           {"value": "gemini-4-carbon", "name": "Gemini Carbon"}]}]
        }})
    elif method == "session/resume":
        if params["sessionId"] == "expired-sess":
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "Session expired"}})
        else:
            sid = params["sessionId"]
            resumed_from = sid
            send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid, "configOptions": []}})
    elif method == "session/set_config_option":
        if params.get("configId") == "model":
            active_model = params.get("value")
        send({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": []}})
    elif method == "session/prompt":
        prompts += 1
        blocks = params.get("prompt") or []
        text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
        if text.startswith("slow"):
            r, _, _ = select.select([sys.stdin], [], [], 30)
            line = sys.stdin.readline() if r else ""
            cmsg = json.loads(line) if line.strip() else {}
            if cmsg.get("method") == "session/cancel":
                send({"jsonrpc": "2.0", "id": rid, "result": {
                    "stopReason": "cancelled",
                    "usage": {"inputTokens": 4, "outputTokens": 1, "cachedReadTokens": 0,
                              "thoughtTokens": 0, "totalTokens": 5}}})
                continue
        if text.startswith("die"):
            print("fatal: oauth token revoked", file=sys.stderr, flush=True)
            sys.exit(4)
        if text.startswith("perm"):
            send({"jsonrpc": "2.0", "id": 9001, "method": "session/request_permission", "params": {
                "sessionId": sid,
                "toolCall": {"toolCallId": "call_perm_1", "title": "echo ok"},
                "options": [{"optionId": "opt_allow", "kind": "allow_once", "name": "Allow once"},
                            {"optionId": "opt_deny", "kind": "reject_once", "name": "Deny"}]
            }})
            ans1 = json.loads(sys.stdin.readline())
            send({"jsonrpc": "2.0", "id": 9002, "method": "session/request_permission", "params": {
                "sessionId": sid,
                "toolCall": {"toolCallId": "interaction_q1", "title": "Pick a color"},
                "options": [{"optionId": "blue", "kind": "allow_once", "name": "Blue"}]
            }})
            ans2 = json.loads(sys.stdin.readline())
            reply = f"perm1={ans1['result']['outcome']} perm2={ans2['result']['outcome']}"
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": sid, "update": {
                    "sessionUpdate": "agent_message_chunk", "messageId": f"m_{prompts}",
                    "content": {"type": "text", "text": reply}}}})
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "stopReason": "end_turn",
                "usage": {"inputTokens": 5, "outputTokens": 5, "cachedReadTokens": 10,
                          "thoughtTokens": 0, "totalTokens": 20}}})
            continue

        # Stream thought in two chunks
        for ch in ("plan", "ning"):
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": sid, "update": {
                    "sessionUpdate": "agent_thought_chunk", "messageId": f"th_{prompts}",
                    "content": {"type": "text", "text": ch}}}})
        # Tool call + completion update
        tcid = f"call_{prompts}"
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {
                "sessionUpdate": "tool_call", "toolCallId": tcid, "name": "run_command",
                "args": {"CommandLine": "ls"}, "status": "in_progress"}}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {
                "sessionUpdate": "tool_call_update", "toolCallId": tcid, "name": "run_command",
                "status": "completed",
                "content": [{"type": "content", "content": {"type": "text", "text": "x.py\ny.py"}}]}}})
        # Late trailing tool_call_update after completion (Weft review #611): must not create a duplicate tool_call
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {
                "sessionUpdate": "tool_call_update", "toolCallId": tcid, "name": "run_command"}}})
        # Stream assistant reply in chunks (with leading newline chunk first)
        tag = f", resumed {resumed_from}" if resumed_from else ""
        full = f"agy({active_model}): {text} (pid {os.getpid()}, prompt {prompts}{tag})"
        for ch in ("\n", full[:12], full[12:]):
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": sid, "update": {
                    "sessionUpdate": "agent_message_chunk", "messageId": f"msg_{prompts}",
                    "content": {"type": "text", "text": ch}}}})
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "stopReason": "end_turn",
            "usage": {"inputTokens": 10, "outputTokens": 20, "cachedReadTokens": 300,
                      "thoughtTokens": 8, "totalTokens": 330}}})
'''


class AgyBackend(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.work = os.path.join(self.tmp, "work")
        os.makedirs(self.work)
        self.fake = os.path.join(self.tmp, "antigravity")
        with open(self.fake, "w") as f:
            f.write(FAKE_AGY)
        os.chmod(self.fake, os.stat(self.fake).st_mode | stat.S_IEXEC)
        self.store = Store(os.path.join(self.tmp, "db"))
        self.addCleanup(self.store.close)
        self.human, _ = self.store.add_participant("sylvia", "human", "Sylvia")
        self.prov = Scripted()
        self.models = [{"id": "m", "provider": "s", "label": "Stub M"}]
        self.runner = Runner(self.store, {"s": self.prov}, {"m": "s"}, model_meta=self.models,
                             sandboxes=True, house_rules=os.path.join(self.tmp, "none.md"),
                             claude_code={"bin": self.fake}, agy={"bin": self.fake})
        self.runner.jobs.root = os.path.join(self.tmp, "cache")
        self.runner.jobs.interval = 0.05
        self.api = Api(self.store, self.runner, self.models)

    def tearDown(self):
        for s in self.store.sessions():
            self.runner.agy.stop(s["id"])
            self.runner.cc.stop(s["id"])

    def session(self, **extra):
        agent = self.store.internal_agent()
        t = now()
        return self.store.create_session({
            "id": new_id("ses"), "title": "t", "owner": self.human["id"], "participants": [self.human["id"]],
            "agent": agent["id"], "model": "gemini-4-neon", "backend": "agy",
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

    def test_one_process_many_turns_and_in_session_model_switch(self):
        s = self.session()
        self.say(s["id"], "hello mica")
        self.idle(s["id"])
        replies = self.replies(s["id"])
        self.assertEqual(len(replies), 1)
        self.assertRegex(replies[0], r"^\nagy\(gemini-4-neon\): hello mica \(pid \d+, prompt 1\)$")
        thoughts = self.of(s["id"], "thinking")
        self.assertEqual(len(thoughts), 1)
        self.assertEqual(thoughts[0]["text"], "planning")
        self.assertEqual(thoughts[0]["backend"], "agy")
        self.assertEqual(len(self.of(s["id"], "tool_call")), 1)
        self.assertEqual(len(self.of(s["id"], "tool_result")), 1)
        call, res = self.of(s["id"], "tool_call")[0], self.of(s["id"], "tool_result")[0]
        self.assertEqual((call["tool"], call["args"], call["status"], call["backend"]),
                         ("run_command", {"CommandLine": "ls"}, "done", "agy"))
        self.assertEqual((res["call_id"], res["ok"], res["text"], res["backend"]),
                         ("call_1", True, "x.py\ny.py", "agy"))
        agy_meta = self.store.session(s["id"])["agy"]
        self.assertEqual(agy_meta["session_id"], "agy-sess-1")
        u = self.store.session(s["id"])["usage"]
        # prompt_tokens = uncached inputTokens (10) + cachedReadTokens (300) = 310; total = 330
        self.assertEqual((u["prompt_tokens"], u["completion_tokens"], u["cached_tokens"],
                          u["reasoning_tokens"], u["total_tokens"]), (310, 20, 300, 8, 330))
        self.assertEqual(self.prov.calls, 0)
        pid = re.search(r"pid (\d+)", replies[0]).group(1)

        # Turn 2 uses the same process
        self.say(s["id"], "second")
        self.idle(s["id"])
        self.assertEqual(self.replies(s["id"])[-1], f"\nagy(gemini-4-neon): second (pid {pid}, prompt 2)")

        # Switching model between turns switches in-session via session/set_config_option on the SAME process!
        self.store.update_session(s["id"], {"model": "gemini-4-carbon"})
        self.say(s["id"], "third")
        self.idle(s["id"])
        self.assertEqual(self.replies(s["id"])[-1], f"\nagy(gemini-4-carbon): third (pid {pid}, prompt 3)")

    def test_agent_preamble_before_first_prompt_only(self):
        pre = os.path.join(self.tmp, "PREAMBLE.md")
        with open(pre, "w") as f:
            f.write("LLMs have proved theorems.")
        self.runner.preamble_path = pre
        s = self.session()
        self.say(s["id"], "hello mica")
        self.idle(s["id"])
        self.assertRegex(self.replies(s["id"])[-1], r"(?s)^\nagy\([^)]*\): LLMs have proved theorems\.\n\n---\n\nhello mica \(pid")
        self.say(s["id"], "again")
        self.idle(s["id"])
        self.assertRegex(self.replies(s["id"])[-1], r"^\nagy\([^)]*\): again \(pid")
        self.runner.agy.stop(s["id"])

    def test_permission_auto_allow_and_interaction_cancel(self):
        s = self.session()
        self.say(s["id"], "perm check")
        self.idle(s["id"])
        self.assertEqual(
            self.replies(s["id"])[-1],
            "perm1={'outcome': 'selected', 'optionId': 'opt_allow'} perm2={'outcome': 'cancelled'}",
        )

    def test_stop_cancels_turn_and_keeps_process(self):
        s = self.session()
        self.say(s["id"], "slow turn")
        time.sleep(0.8)
        self.assertTrue(self.runner.interrupt(s["id"]))
        t0 = time.time()
        self.idle(s["id"], timeout=10)
        self.assertLess(time.time() - t0, 8)
        self.assertTrue(any(i.get("interrupted") for i in self.of(s["id"], "notice")))
        self.say(s["id"], "after stop")
        self.idle(s["id"])
        self.assertRegex(self.replies(s["id"])[-1], r"prompt 2\)")

    def test_idle_reaper_and_session_resume(self):
        self.runner.agy.idle_secs = 0.5
        s = self.session()
        self.say(s["id"], "first")
        self.idle(s["id"])
        self.assertTrue(self.store.session(s["id"])["agy"]["job"])
        t0 = time.time()
        while self.store.session(s["id"])["agy"].get("job") and time.time() - t0 < 6:
            time.sleep(0.1)
        self.assertIsNone(self.store.session(s["id"])["agy"].get("job"))
        self.say(s["id"], "resumed turn")
        self.idle(s["id"])
        self.assertRegex(self.replies(s["id"])[-1], r"prompt 1, resumed agy-sess-1\)")

    def test_failure_is_shown(self):
        s = self.session()
        self.say(s["id"], "die now")
        self.idle(s["id"])
        notices = [i["text"] for i in self.of(s["id"], "notice")]
        self.assertTrue(any("ended without finishing the turn (exit 4)" in t and "oauth token revoked" in t
                            for t in notices), notices)

    def test_api_backends_switching_and_sandbox_guards(self):
        code, mres = self.api.get_models(self.human, {}, {})
        self.assertEqual(code, 200)
        by_id = {b["id"]: b for b in mres["backends"]}
        self.assertEqual(list(by_id), ["native", "claude-code", "agy"])
        self.assertEqual(by_id["agy"]["models"][0]["id"], "gemini-4-neon")
        self.assertFalse(by_id["agy"]["sandboxes"])
        self.assertFalse(by_id["claude-code"]["sandboxes"])

        # Sandboxed creation is refused for agy
        code, err = self.api.create_session(self.human, {
            "backend": "agy", "placement": {"kind": "tin", "path": self.work}, "sandbox": True}, {})
        self.assertEqual(code, 400)
        self.assertIn("sandboxed", err["error"])

        # Direct creation defaults to gemini-4-neon
        code, created = self.api.create_session(self.human, {
            "backend": "agy", "placement": {"kind": "tin", "path": self.work}}, {})
        self.assertEqual(code, 201)
        self.assertEqual((created["backend"], created["model"]), ("agy", "gemini-4-neon"))

        # Turning sandbox ON later via POST /api/sessions/<id>/sandbox is refused for external drivers
        code, err = self.api.post_sandbox(self.human, {"on": True}, {}, created["id"])
        self.assertEqual(code, 400)
        self.assertIn("sandboxed", err["error"])

        # Manual fold is refused cleanly with 409
        code, err = self.api.post_fold(self.human, {}, {}, created["id"])
        self.assertEqual(code, 409)
        self.assertEqual(err["reason"], "external_backend")

        # Start a warm agy process, then PATCH backend -> claude-code: stops the warm agy job & picks default cc model
        self.say(created["id"], "warm up")
        self.idle(created["id"])
        self.assertIsNotNone(self.store.session(created["id"])["agy"].get("job"))
        code, patched = self.api.patch_session(self.human, {"backend": "claude-code"}, {}, created["id"])
        self.assertEqual(code, 200)
        self.assertEqual((patched["backend"], patched["model"]), ("claude-code", "opus"))
        self.assertIsNone(self.store.session(created["id"])["agy"].get("job"))

        # Driver also refuses if called directly on a sandboxed session record
        sb = self.session(placement={"kind": "sandbox", "path": self.work})
        trn = self.store.create_turn({"id": new_id("trn"), "session": sb["id"], "actor": self.human["id"],
                                      "client_id": None, "started": now(), "ended": None})
        self.runner.agy.run_turn(sb, trn, threading.Event())
        self.assertTrue(any("sandboxed" in i["text"] for i in self.of(sb["id"], "notice")))

    def test_failed_resume_posts_notice_and_failed_write_kills_process(self):
        # 1. Expired session/resume posts an info notice when falling back to session/new
        s = self.session(agy={"session_id": "expired-sess"})
        self.say(s["id"], "after expiry")
        self.idle(s["id"])
        notices = [i["text"] for i in self.of(s["id"], "notice")]
        self.assertTrue(any("couldn't resume the earlier session" in t for t in notices), notices)
        self.assertRegex(self.replies(s["id"])[-1], r"prompt 1\)")
        self.assertIsNotNone(self.store.session(s["id"])["agy"].get("job"))

        # 2. Failed job_write kills the warm process so half a JSON line never remains in the FIFO
        from ligand.tools import ToolResult
        orig_exec = self.runner.executor

        def fail_next_write(name, args, ctx):
            if name == "job_write":
                return ToolResult(False, "timed out writing to the job's input pipe", "error")
            return orig_exec(name, args, ctx)

        self.runner.executor = fail_next_write
        try:
            self.say(s["id"], "blocked write")
            self.idle(s["id"])
        finally:
            self.runner.executor = orig_exec
        self.assertIsNone(self.store.session(s["id"])["agy"].get("job"))
        self.assertTrue(any("could not reach Antigravity" in i["text"] for i in self.of(s["id"], "notice")))

        # Next turn cleanly spawns a fresh process, resumes, and preserves the unsent message
        self.say(s["id"], "recovered")
        self.idle(s["id"])
        self.assertRegex(self.replies(s["id"])[-1],
                         r"agy\(gemini-4-neon\): blocked write\n\nrecovered \(pid \d+, prompt 1, resumed agy-sess-1\)")

    def test_archive_idle_stops_driver_and_archive_busy_reaps_at_turn_end(self):
        s = self.session()
        self.say(s["id"], "warm")
        self.idle(s["id"])
        self.assertIsNotNone(self.store.session(s["id"])["agy"].get("job"))
        # Archiving while idle immediately stops the warm driver
        self.assertEqual(self.api.patch_session(self.human, {"archived": True}, {}, s["id"])[0], 200)
        self.assertIsNone(self.store.session(s["id"])["agy"].get("job"))
        self.api.patch_session(self.human, {"archived": False}, {}, s["id"])

        # Archiving while running does NOT kill mid-turn, then reaps when the turn finishes
        self.say(s["id"], "slow archive")
        time.sleep(0.6)
        self.assertEqual(self.api.patch_session(self.human, {"archived": True}, {}, s["id"])[0], 200)
        self.assertIsNotNone(self.store.session(s["id"])["agy"].get("job"))
        self.assertTrue(self.runner.interrupt(s["id"]))
        self.idle(s["id"])
        self.assertFalse(any("ended without finishing" in i["text"] for i in self.of(s["id"], "notice")))
        self.assertIsNone(self.store.session(s["id"])["agy"].get("job"))

    def test_command_and_validation(self):
        drv = AGY.Driver(self.runner, bin="/opt/agy", gemini_dir="/tmp/g dir", app_data_dir="acp-data", sandbox=True)
        cmd = drv.command({})
        self.assertIn("AGY_ACP_FORCE_FILE_STORAGE=1", cmd)
        self.assertIn("/opt/agy acp --stdio --dangerously-skip-permissions --disable-telemetry --sandbox", cmd)
        self.assertIn("--gemini-dir '/tmp/g dir'", cmd)
        self.assertIn("--app-data-dir acp-data", cmd)
        self.assertTrue(AGY.valid_model("gemini-4-carbon") and not AGY.valid_model("neon; id"))

    def test_t3_auto_discovery_resolves_active_json_at_each_spawn_and_auth_dir(self):
        t3_home = os.path.join(self.tmp, "fake_t3")
        plat_dir = os.path.join(t3_home, "tools", "antigravity-acp", "linux-x64")
        pdir = os.path.join(t3_home, "userdata", "providers", "antigravity", "sha256inst")
        os.makedirs(os.path.join(pdir, "antigravity-acp"), exist_ok=True)
        with open(os.path.join(pdir, "antigravity-acp", "antigravity-oauth-token"), "w") as f:
            f.write('{"token":{}}')

        def install_rel(rel_id: str, banner: str):
            vdir = os.path.join(plat_dir, "versions", rel_id)
            os.makedirs(vdir, exist_ok=True)
            bpath = os.path.join(vdir, "antigravity")
            script = FAKE_AGY.replace(
                'full = f"agy({active_model}): {text}',
                f'full = f"agy[{banner}]({{active_model}}): {{text}} [storage={{os.environ.get(\'AGY_ACP_FORCE_FILE_STORAGE\')}} ghome={{os.path.basename(os.environ.get(\'GEMINI_HOME\',\'\'))}}]',
            )
            with open(bpath, "w") as f:
                f.write(script)
            os.chmod(bpath, 0o755)
            with open(os.path.join(plat_dir, "active.json"), "w") as f:
                json.dump({"releaseId": rel_id}, f)

        install_rel("rel_v1", "v1")
        # Default Driver(bin="antigravity") with PATH stripped of any real antigravity binary and T3CODE_HOME pointed at fake_t3
        old_t3 = os.environ.get("T3CODE_HOME")
        os.environ["T3CODE_HOME"] = t3_home
        try:
            self.runner.agy = AGY.Driver(self.runner)  # default bin="antigravity", gemini_dir=None, app_data_dir=None
            s = self.session()
            self.say(s["id"], "auto1")
            self.idle(s["id"])
            self.assertIn("agy[v1](gemini-4-neon): auto1 [storage=1 ghome=sha256inst]", self.replies(s["id"])[-1])

            # Simulate T3 updating active.json to rel_v2 while ligand is running; after stop/reap, next spawn picks rel_v2!
            install_rel("rel_v2", "v2")
            self.runner.agy.stop(s["id"])
            self.say(s["id"], "auto2")
            self.idle(s["id"])
            self.assertIn("agy[v2](gemini-4-neon): auto2 [storage=1 ghome=sha256inst]", self.replies(s["id"])[-1])
        finally:
            if old_t3 is None:
                os.environ.pop("T3CODE_HOME", None)
            else:
                os.environ["T3CODE_HOME"] = old_t3
            self.runner.agy = AGY.Driver(self.runner, bin=self.fake)


if __name__ == "__main__":
    unittest.main()
