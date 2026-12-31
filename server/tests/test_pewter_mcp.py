"""Tests for `ligand.pewter_mcp`:
1. Real `pewter_mcp.py` stdio JSON-RPC 2.0 subprocess (`server/discover` -32601 fallback, `initialize`, `ping`,
   `tools/list`, `tools/call`, newline-delimited + `Content-Length:` framing, unknown tool / bad args handling).
2. Capability boundary & zero-secret checks (`mcptok_` vs `vmtok_` separation on `CredProxy`, no Matrix token in MCP
   configs/VM/store/events, no `mcptok_` in `argv`/store/events, immediate revocation on archive & `vm/finish`).
3. End-to-end `claude-code` and `agy` sessions on both local `tin` and throwaway `#jobs` VMs (including coordinator
   `spawn_peer` -> same-VM `claude-code` peer posting in the Pewter thread and waking the coordinator).
"""
from __future__ import annotations

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from ligand import cred_proxy as CP  # noqa: E402
from ligand import pewter_mcp as PM  # noqa: E402
from ligand import pewter_wake as PWW  # noqa: E402
from ligand import sandbox as SB  # noqa: E402
from ligand import tools as T  # noqa: E402
from ligand import vm as V  # noqa: E402
from ligand import vmjobs as VJS  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.provider import Stub  # noqa: E402
from ligand.server import Api  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402
from test_pewter import GENERAL, TOKEN  # noqa: E402
from test_pewter import serve as serve_fake  # noqa: E402
from test_pewter_wake import SYL, WakeFake  # noqa: E402
from test_vmjobs import CONF as VM_CONF, FakeHetzner  # noqa: E402


# Fake `claude` that reads `--mcp-config`, spawns the real `pewter_mcp.py` over stdio, and drives MCP tool calls.
FAKE_CC_MCP = r'''#!/usr/bin/env python3
import json, os, subprocess, sys

argv = sys.argv[1:]
assert "--mcp-config" in argv, f"missing --mcp-config in {argv}"
assert not any("mcptok_" in a for a in argv), f"mcptok leaked in argv: {argv}"
cfg_path = argv[argv.index("--mcp-config") + 1]
st_mode = os.stat(cfg_path).st_mode & 0o777
assert st_mode == 0o600, f"expected 0600 on {cfg_path}, got {oct(st_mode)}"
cfg = json.load(open(cfg_path))
srv = cfg["mcpServers"]["pewter"]

mcp = subprocess.Popen(
    [srv["command"], *srv["args"]],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    text=True, env={**os.environ, **(srv.get("env") or {})},
)

rpc_id = 0
def mcp_call(method, params=None, notify=False):
    global rpc_id
    if notify:
        mcp.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params or {}}) + "\n")
        mcp.stdin.flush()
        return None
    rpc_id += 1
    mcp.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params or {}}) + "\n")
    mcp.stdin.flush()
    return json.loads(mcp.stdout.readline())

# Exercise Claude Code 2.1's `server/discover` probe first, then standard `initialize` + `tools/list`.
disc = mcp_call("server/discover", {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}})
assert disc.get("error", {}).get("code") == -32601, disc
init = mcp_call("initialize", {"protocolVersion": "2025-11-25", "clientInfo": {"name": "fake-cc", "version": "2.1"}})
assert "tools" in init["result"]["capabilities"], init
mcp_call("notifications/initialized", notify=True)
tools = [t["name"] for t in mcp_call("tools/list")["result"]["tools"]]
assert set(tools) == {"pewter_read", "pewter_post", "pewter_inbox", "pewter_search", "spawn_peer"}, tools

sid = argv[argv.index("--resume") + 1] if "--resume" in argv else f"cc-mcp-{os.getpid()}"
def emit(o):
    print(json.dumps(o), flush=True)

turn_n = 0
for raw in sys.stdin:
    msg = json.loads(raw)
    if msg.get("type") != "user":
        continue
    turn_n += 1
    prompt = msg["message"]["content"]
    emit({"type": "system", "subtype": "init", "session_id": sid, "model": "claude-opus-test"})

    if "You are 'scout'" in prompt:
        # Peer turn: verify coordinator-only spawn_peer guard, then post progress to wake coordinator.
        bad_spawn = mcp_call("tools/call", {"name": "spawn_peer", "arguments": {"name": "sub", "task": "nope"}})["result"]
        assert bad_spawn["isError"] is True and "coordinator" in bad_spawn["content"][0]["text"], bad_spawn
        room = prompt.split('pewter_read(room="', 1)[1].split('"', 1)[0]
        thread = prompt.split('thread="', 1)[1].split('"', 1)[0]
        post = mcp_call("tools/call", {"name": "pewter_post",
                                       "arguments": {"room": room, "thread": thread, "text": "scout: lemma 1 verified"}})["result"]
        assert post["isError"] is False, post
        summary = post["content"][0]["text"]
    elif "spawn_peer" in prompt and turn_n == 1:
        # VM coordinator turn 1: read room, spawn peer `scout`, post update.
        room = prompt.split('pewter_read(room="', 1)[1].split('"', 1)[0]
        thread = prompt.split('thread="', 1)[1].split('"', 1)[0]
        rd = mcp_call("tools/call", {"name": "pewter_read", "arguments": {"room": room}})["result"]
        assert rd["isError"] is False, rd
        sp = mcp_call("tools/call", {"name": "spawn_peer",
                                     "arguments": {"name": "scout", "task": "verify lemma 1 in worktree"}})["result"]
        assert sp["isError"] is False, sp
        summary = f"read_ok + {sp['content'][0]['text']}"
    else:
        # Local tin turn or coordinator turn 2 after peer wake: read #general and post reply.
        rd = mcp_call("tools/call", {"name": "pewter_read", "arguments": {"room": "#general"}})["result"]
        assert rd["isError"] is False, rd
        thread = None
        if 'thread="' in prompt:
            thread = prompt.split('thread="', 1)[1].split('"', 1)[0]
        args = {"room": "#general", "text": f"cc-turn-{turn_n} ack"}
        if thread:
            args["thread"] = thread
        post = mcp_call("tools/call", {"name": "pewter_post", "arguments": args})["result"]
        assert post["isError"] is False, post
        summary = rd["content"][0]["text"].splitlines()[0] + " -> " + post["content"][0]["text"]

    emit({"type": "assistant", "session_id": sid, "message": {"model": "claude-opus-test", "content": [
        {"type": "tool_use", "id": f"tu_{turn_n}", "name": "mcp__pewter__pewter_post", "input": {"turn": turn_n}},
    ]}})
    emit({"type": "user", "session_id": sid, "message": {"content": [
        {"type": "tool_result", "tool_use_id": f"tu_{turn_n}", "content": [{"type": "text", "text": summary}]},
    ]}})
    emit({"type": "assistant", "session_id": sid, "message": {"content": [
        {"type": "text", "text": f"done turn {turn_n}: {summary}"},
    ]}})
    emit({"type": "result", "subtype": "success", "is_error": False, "session_id": sid, "result": "ok",
          "total_cost_usd": 0.01, "num_turns": 1, "usage": {"input_tokens": 12, "output_tokens": 8}})
'''


# Fake `antigravity acp` that reads `mcpServers` from `session/new` & `session/resume` and drives `pewter_mcp.py`.
FAKE_AGY_MCP = r'''#!/usr/bin/env python3
import json, os, subprocess, sys

def send(obj):
    print(json.dumps(obj), flush=True)

mcp = None
rpc_id = 0

def start_mcp(servers):
    global mcp, rpc_id
    assert len(servers) == 1 and servers[0]["name"] == "pewter", servers
    s = servers[0]
    env = {**os.environ, **{e["name"]: e["value"] for e in s.get("env") or []}}
    mcp = subprocess.Popen([s["command"], *s["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, text=True, env=env)
    rpc_id = 0

def mcp_call(method, params=None):
    global rpc_id
    rpc_id += 1
    mcp.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params or {}}) + "\n")
    mcp.stdin.flush()
    return json.loads(mcp.stdout.readline())

sid = None
n = 0
for raw in sys.stdin:
    msg = json.loads(raw)
    rid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}})
    elif method in ("session/new", "session/resume"):
        start_mcp(params.get("mcpServers") or [])
        disc = mcp_call("server/discover")
        assert disc.get("error", {}).get("code") == -32601, disc
        init = mcp_call("initialize", {"protocolVersion": "2025-11-25"})
        assert "tools" in init["result"]["capabilities"], init
        tools = [t["name"] for t in mcp_call("tools/list")["result"]["tools"]]
        assert "pewter_post" in tools and "spawn_peer" in tools, tools
        sid = params.get("sessionId") or "agy-mcp-sess-1"
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid, "configOptions": []}})
    elif method == "session/set_config_option":
        send({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": []}})
    elif method == "session/prompt":
        n += 1
        ib = mcp_call("tools/call", {"name": "pewter_inbox", "arguments": {}})["result"]
        assert ib["isError"] is False, ib
        post = mcp_call("tools/call", {"name": "pewter_post",
                                       "arguments": {"room": "#general", "text": f"agy-mcp-{n}"}})["result"]
        assert post["isError"] is False, post
        tcid = f"agy_tc_{n}"
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {"sessionUpdate": "tool_call", "toolCallId": tcid,
                                         "name": "mcp__pewter__pewter_post", "args": {"room": "#general"},
                                         "status": "in_progress"}}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {"sessionUpdate": "tool_call_update", "toolCallId": tcid,
                                         "name": "mcp__pewter__pewter_post", "status": "completed",
                                         "content": [{"type": "text", "text": post["content"][0]["text"]}]}}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "messageId": f"m_{n}",
                                         "content": {"type": "text", "text": f"agy posted ({n}): {post['content'][0]['text']}"}}}})
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "stopReason": "end_turn", "usage": {"inputTokens": 9, "outputTokens": 6, "cachedReadTokens": 0, "totalTokens": 15}}})
'''


class PewterMcpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ligand-pmcp-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

        self.fake_pw = WakeFake()
        self.httpd_pw = serve_fake(self.fake_pw)
        self.addCleanup(self.httpd_pw.server_close)
        self.addCleanup(self.httpd_pw.shutdown)

        self.pw_tok_file = os.path.join(self.tmp, "pewter_token")
        with open(self.pw_tok_file, "w") as f:
            f.write(TOKEN)

        self.work = os.path.join(self.tmp, "work")
        os.makedirs(self.work)
        subprocess.run(["git", "init", "-q", self.work], check=True)
        subprocess.run(["git", "-C", self.work, "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", self.work, "config", "user.name", "T"], check=True)
        with open(os.path.join(self.work, "README.md"), "w") as f:
            f.write("hi\n")
        subprocess.run(["git", "-C", self.work, "add", "."], check=True)
        subprocess.run(["git", "-C", self.work, "commit", "-q", "-m", "init"], check=True)

        self.fake_cc = os.path.join(self.tmp, "fake-claude")
        with open(self.fake_cc, "w") as f:
            f.write(FAKE_CC_MCP)
        os.chmod(self.fake_cc, 0o755)

        self.fake_agy = os.path.join(self.tmp, "fake-agy")
        with open(self.fake_agy, "w") as f:
            f.write(FAKE_AGY_MCP)
        os.chmod(self.fake_agy, 0o755)

        keydir = os.path.join(self.tmp, "ligand-pewter")
        os.makedirs(keydir, mode=0o2750)
        self.wake_key_path = os.path.join(keydir, "key")

        pw_conf = {
            "homeserver": f"http://127.0.0.1:{self.httpd_pw.server_address[1]}",
            "token": "file:" + self.pw_tok_file,
            "owner": "sylvia",
            "projects": {"ligand": {"path": self.work, "model": "stub", "github": "o/r"}},
            "wake_key": {"path": self.wake_key_path},
        }
        self.store = Store(os.path.join(self.tmp, "db"))
        self.addCleanup(self.store.close)
        self.syl, _ = self.store.add_participant("sylvia", "human", "Sylvia")
        self.store.internal_agent()
        self.models = [{"id": "stub", "provider": "stub", "label": "Stub"}]
        self.runner = Runner(
            self.store, {"stub": Stub()}, {"stub": "stub"}, model_meta=self.models,
            owner="sylvia", board=False, house_rules=os.path.join(self.tmp, "none.md"),
            pewter=pw_conf, claude_code={"bin": self.fake_cc}, agy={"bin": self.fake_agy},
        )
        self.runner.jobs.root = os.path.join(self.tmp, "cache")
        self.runner.jobs.interval = 0.05
        self.api = Api(self.store, self.runner, self.models)
        PWW.open_key(self.store, self.runner.pewter.wake_key)

    def tearDown(self):
        for s in self.store.sessions():
            self.runner.cc.stop(s["id"])
            self.runner.agy.stop(s["id"])

    def make_session(self, backend="claude-code", model="opus", **extra):
        agent = self.store.internal_agent()
        t = now()
        return self.store.create_session({
            "id": new_id("ses"), "title": "mcp-test", "owner": self.syl["id"], "participants": [self.syl["id"]],
            "agent": agent["id"], "model": model, "backend": backend,
            "placement": {"kind": "tin", "path": self.work}, "workspace_status": None,
            "mode": "bypass", "grants": [], "state": "idle", "backoff_until": None,
            "created": t, "updated": t, **extra,
        }, self.syl["id"])

    def say(self, sid, text):
        t = self.store.create_turn({"id": new_id("trn"), "session": sid, "actor": self.syl["id"],
                                    "client_id": new_id("cli"), "started": now(), "ended": None})
        self.store.add_item(sid, t["id"], self.syl["id"], "message", {"role": "user", "text": text})
        self.assertTrue(self.runner.start_turn(sid, t))
        return t

    def wait_idle(self, sid, timeout=15.0):
        t0 = time.time()
        while time.time() - t0 < timeout:
            if not self.runner.busy(sid):
                return
            time.sleep(0.05)
        self.fail(f"session {sid} did not go idle within {timeout}s")

    # ---- 1. Protocol & framing unit tests ----------------------------------------------------------------------
    def test_stdio_content_length_and_error_guards(self):
        s = self.make_session()
        url = self.runner.pewter_mcp.local_url()
        tok = self.runner.pewter_mcp.token_for(s["id"])

        def frame(obj):
            raw = json.dumps(obj).encode("utf-8")
            return f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw

        inp = io.BytesIO(
            frame({"jsonrpc": "2.0", "id": 1, "method": "ping"})
            + frame({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": "bash", "arguments": {"command": "id"}}})
            + frame({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                     "params": {"name": "pewter_read", "arguments": {"room": "#general", "unexpected": 1}}})
            + frame({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                     "params": {"name": "pewter_search", "arguments": {"query": "hello"}}})
        )
        out = io.BytesIO()
        self.assertEqual(PM.serve_stdio(inp, out, url=url, token=tok), 0)
        out.seek(0)
        replies = []
        while True:
            msg, framed = PM._read_rpc(out)
            if msg is None:
                break
            self.assertTrue(framed)
            replies.append(msg)
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4])
        self.assertEqual(replies[0]["result"], {})
        self.assertTrue(replies[1]["result"]["isError"])
        self.assertIn("unknown Pewter tool 'bash'", replies[1]["result"]["content"][0]["text"])
        self.assertTrue(replies[2]["result"]["isError"])
        self.assertIn("unexpected", replies[2]["result"]["content"][0]["text"])
        self.assertFalse(replies[3]["result"]["isError"])

    def test_auth_isolation_between_mcptok_and_vmtok_and_revocation(self):
        s = self.make_session()
        url = self.runner.pewter_mcp.local_url()
        tok = self.runner.pewter_mcp.token_for(s["id"])

        # Matrix token never appears in cc_config or agy_servers; mcptok never appears in store/events.
        self.assertNotIn(TOKEN, json.dumps(self.runner.pewter_mcp.cc_config(s)))
        self.assertNotIn(TOKEN, json.dumps(self.runner.pewter_mcp.agy_servers(s)))
        self.assertNotIn(tok, json.dumps(self.store.session(s["id"])))
        self.assertNotIn(tok, json.dumps(list(self.store.events_after(0, limit=10000)), default=str))

        # Missing auth -> 401; wrong token -> 403.
        req_no_auth = urllib.request.Request(url, data=b'{"tool":"pewter_inbox"}', method="POST",
                                             headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as cm401:
            urllib.request.urlopen(req_no_auth, timeout=5)
        self.assertEqual(cm401.exception.code, 401)

        ok, msg = PM.call_bridge(url, "mcptok_" + "0" * 12 + "_" + "f" * 48, "pewter_inbox", {})
        self.assertFalse(ok)
        self.assertIn("403", msg)

        # CredProxy capability separation: vmtok_ cannot call /mcp/pewter, and mcptok_ cannot access /git/...
        with CP.CredProxy(upstream_auth="", mcp_handler=self.runner.pewter_mcp.handle_call) as proxy:
            g = proxy.grant("o/r")
            ok_vm, msg_vm = PM.call_bridge(f"{proxy.base_url}/mcp/pewter", g.token, "pewter_inbox", {})
            self.assertFalse(ok_vm)
            self.assertIn("403", msg_vm)

            ok_mcp, txt_mcp = PM.call_bridge(f"{proxy.base_url}/mcp/pewter", tok, "pewter_inbox", {})
            self.assertTrue(ok_mcp, txt_mcp)

            git_req = urllib.request.Request(f"{proxy.base_url}/git/o/r.git/info/refs?service=git-upload-pack",
                                             headers={"Authorization": f"Bearer {tok}"})
            with self.assertRaises(urllib.error.HTTPError) as cm_git:
                urllib.request.urlopen(git_req, timeout=5)
            self.assertEqual(cm_git.exception.code, 403)

        # Archiving the session immediately revokes its MCP capability token.
        code, _ = self.api.patch_session(self.syl, {"archived": True}, {}, s["id"])
        self.assertEqual(code, 200)
        ok_after, msg_after = PM.call_bridge(url, tok, "pewter_inbox", {})
        self.assertFalse(ok_after)
        self.assertIn("403", msg_after)

    # ---- 2. Local `tin` E2E for `claude-code` and `agy` --------------------------------------------------------
    def test_local_claude_code_and_agy_post_to_pewter_via_stdio_mcp(self):
        self.fake_pw.add(GENERAL, SYL, "hello from pewter")

        # 1) Claude Code on tin
        cc_s = self.make_session(backend="claude-code", model="opus")
        self.say(cc_s["id"], "check #general and reply")
        self.wait_idle(cc_s["id"])
        cc_posts = [e for e in self.fake_pw.rooms[GENERAL]["events"]
                    if (e["content"].get("net.intentiondense.ligand") or {}).get("session") == cc_s["id"]]
        self.assertEqual(len(cc_posts), 1)
        self.assertEqual(cc_posts[0]["content"]["body"], "cc-turn-1 ack")
        self.assertEqual(cc_posts[0]["content"]["net.intentiondense.ligand"]["model"], "opus")

        # 2) Antigravity ACP on tin (including session/resume after process stop)
        agy_s = self.make_session(backend="agy", model="gemini-4-neon")
        self.say(agy_s["id"], "first agy turn")
        self.wait_idle(agy_s["id"])
        self.runner.agy.stop(agy_s["id"])   # force session/resume with fresh mcpServers on turn 2
        self.say(agy_s["id"], "second agy turn after resume")
        self.wait_idle(agy_s["id"])
        agy_posts = [e for e in self.fake_pw.rooms[GENERAL]["events"]
                     if (e["content"].get("net.intentiondense.ligand") or {}).get("session") == agy_s["id"]]
        self.assertEqual([e["content"]["body"] for e in agy_posts], ["agy-mcp-1", "agy-mcp-1"])

    # ---- 3. Throwaway VM `#jobs` E2E: `claude-code` coordinator + `spawn_peer` over `CredProxy` ----------------
    def test_vm_jobs_claude_code_coordinator_and_peer_over_cred_proxy(self):
        hz = FakeHetzner()
        proxy = CP.CredProxy(upstream_auth="")
        self.addCleanup(proxy.close)
        cc_tok = os.path.join(self.tmp, "cc_setup_tok")
        with open(cc_tok, "w") as f:
            f.write("sk-ant-oat01-fake-vm\n")
        vm_ws = os.path.join(self.tmp, "vmws")
        mgr = VJS.VmJobs(self.runner, {**VM_CONF, "claude_token_file": cc_tok},
                         api=V.Hetzner(call=hz), proxy=proxy)
        mgr.ws = vm_ws
        self.runner.vmjobs = mgr

        real_exec = self.runner.executor

        def vm_exec(name, args, ctx):
            if name == "vm_key":
                return T.ToolResult(True, json.dumps({"public": "ssh-ed25519 AAAAC3fake ligand-vm"}), "ok")
            if name == "vm_attach":
                root = args["root"]
                os.makedirs(root, exist_ok=True)
                subprocess.run(["git", "init", "-q", root], check=True)
                subprocess.run(["git", "-C", root, "config", "user.email", "vm@example.com"], check=True)
                subprocess.run(["git", "-C", root, "config", "user.name", "VM"], check=True)
                with open(os.path.join(root, "main.lean"), "w") as f:
                    f.write("-- theorem\n")
                subprocess.run(["git", "-C", root, "add", "."], check=True)
                subprocess.run(["git", "-C", root, "commit", "-q", "-m", "seed"], check=True)
                return T.ToolResult(True, json.dumps({"host": args["host"], "ssh": ["sh", "-c"],
                                                      "python": sys.executable, "pkg": SB.PKG_ROOT, "key": "/k"}), "ok")
            if name == "vm_detach":
                return T.ToolResult(True, json.dumps({"pushed": True, "uncommitted": 0}), "ok")
            return real_exec(name, args, ctx)

        self.runner.executor = vm_exec
        # Point VM claude binary at our fake_cc script for the local fake-ssh transport.
        from ligand import vmjob as VJ
        old_claude_bin, old_vm_keys = VJ.CLAUDE_BIN, VJS.VM_KEYS
        VJ.CLAUDE_BIN = self.fake_cc
        VJS.VM_KEYS = old_vm_keys + ("ssh", "pkg")
        self.addCleanup(setattr, VJ, "CLAUDE_BIN", old_claude_bin)
        self.addCleanup(setattr, VJS, "VM_KEYS", old_vm_keys)

        # Sylvia posts `@ligand:ligand cc ...` with `net.intentiondense.pewter.vm: True` in #general.
        start_ev = self.fake_pw.add(GENERAL, SYL, "@ligand:ligand cc prove lemma 1 with a scout peer",
                                    **{PWW.VM_KEY: True})
        waker = self.store.participant(PWW.WAKER)
        code, wake_out = self.api.pewter_wake(waker, {"ligand": [{"room": GENERAL, "event_id": start_ev,
                                                                  "projects": ["ligand"]}]}, {})
        self.assertEqual(code, 200, wake_out)
        self.assertEqual(wake_out["results"][0]["result"], "started", wake_out)
        coord_sid = wake_out["results"][0]["session"]

        # Wait for coordinator turn 1 -> spawns peer `scout` -> `scout` posts in thread -> wakes coordinator turn 2!
        t0 = time.time()
        peer_sid = None
        while time.time() - t0 < 20.0:
            job = (self.store.setting(PWW.JOB.format(id=coord_sid)) or {}).get("content") or {}
            members = job.get("members") or []
            if members:
                peer_sid = members[0]["session"]
            evs = self.fake_pw.rooms[GENERAL]["events"]
            bodies = [e["content"]["body"] for e in evs]
            if any("scout: lemma 1 verified" in b for b in bodies) and any("cc-turn-2 ack" in b for b in bodies):
                if not self.runner.busy(coord_sid) and (not peer_sid or not self.runner.busy(peer_sid)):
                    break
            time.sleep(0.05)
        else:
            self.fail(f"VM crew round-trip did not finish; events={self.fake_pw.rooms[GENERAL]['events']}")

        self.assertIsNotNone(peer_sid)
        self.assertEqual(self.store.session(peer_sid).get("backend"), "claude-code")

        # Verify distinct session/handle tagging on Pewter messages and clean git worktrees (no mcp.json inside repo!).
        scout_ev = next(e for e in self.fake_pw.rooms[GENERAL]["events"] if "scout: lemma 1 verified" in e["content"]["body"])
        self.assertEqual(scout_ev["content"]["net.intentiondense.ligand"]["session"], peer_sid)
        self.assertEqual(scout_ev["content"]["net.intentiondense.ligand"]["handle"], "scout")
        coord_ev = next(e for e in self.fake_pw.rooms[GENERAL]["events"] if "cc-turn-2 ack" in e["content"]["body"])
        self.assertEqual(coord_ev["content"]["net.intentiondense.ligand"]["session"], coord_sid)

        coord_root = self.store.session(coord_sid)["placement"]["root"]
        self.assertEqual(subprocess.run(["git", "-C", coord_root, "status", "--porcelain"],
                                        capture_output=True, text=True, check=True).stdout.strip(), "")

        # Verify PATCH (notes / model) works on a VM claude-code session and refuses uninstalled agy switch.
        self.assertEqual(self.api.patch_session(self.syl, {"notes": "lemma 1 done"}, {}, coord_sid)[0], 200)
        self.assertEqual(self.api.patch_session(self.syl, {"backend": "agy"}, {}, coord_sid)[0], 400)

        # Verify finishing the VM revokes both coordinator and peer MCP capability tokens.
        coord_tok = self.runner.pewter_mcp.token_for(coord_sid)
        peer_tok = self.runner.pewter_mcp.token_for(peer_sid)
        fin_code, fin_out = self.api.post_vm_finish(self.syl, {}, {}, coord_sid)
        self.assertEqual(fin_code, 200, fin_out)
        self.assertIsNone(self.runner.pewter_mcp.verify_token(coord_tok))
        self.assertIsNone(self.runner.pewter_mcp.verify_token(peer_tok))


if __name__ == "__main__":
    unittest.main()
