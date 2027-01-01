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
import unittest.mock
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
from ligand.server import Api, serve  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402
from test_pewter import DM, GENERAL, QUIET, TOKEN  # noqa: E402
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
if (srv.get("env") or {}).get("LIGAND_MCP_VM") == "1":
    assert set(tools) == {"pewter_read", "pewter_post", "pewter_fetch", "spawn_peer", "end_peer", "create_repo"}, tools
else:
    assert set(tools) == {"pewter_read", "pewter_post", "pewter_fetch", "pewter_inbox", "pewter_search", "spawn_peer", "end_peer", "create_repo"}, tools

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

    # ---- 4. Weft review guards: VM room+thread scoping, restart survival, archive-while-busy, cc->native -------
    def test_vm_token_room_and_thread_isolation_and_standalone_vm_denied(self):
        # Populate secret DMs, another room, main-channel chatter in GENERAL, and a sibling #jobs thread.
        self.fake_pw.add(DM, SYL, "top-secret-dm-body")
        self.fake_pw.add(QUIET, SYL, "quiet-room-secret")
        self.fake_pw.add(GENERAL, SYL, "unthreaded-general-chatter")
        other_root = self.fake_pw.add(GENERAL, SYL, "other job root")
        self.fake_pw.add(GENERAL, SYL, "other job secret reply",
                         **{"m.relates_to": {"rel_type": "m.thread", "event_id": other_root}})

        # 1) Standalone VM session without a Pewter #jobs record gets NO Pewter MCP config and 403 on bridge.
        standalone_vm = self.make_session(
            backend="claude-code", model="opus",
            placement={"kind": "sandbox", "workspace": "vm", "path": "/work/repo", "root": "/work/repo",
                       "branch": "ligand/s1", "github": "o/r", "vm": {"host": "127.0.0.1"}},
        )
        self.assertIsNone(self.runner.pewter_mcp.cc_config(standalone_vm))
        self.assertEqual(self.runner.pewter_mcp.agy_servers(standalone_vm), [])
        forged_tok = self.runner.pewter_mcp.token_for(standalone_vm["id"])
        url = self.runner.pewter_mcp.local_url()
        ok_st, msg_st = PM.call_bridge(url, forged_tok, "pewter_read", {"room": GENERAL})
        self.assertFalse(ok_st)
        self.assertIn("403", msg_st)

        # 2) #jobs VM session bound to (GENERAL, job_root) + peer session bound via crew.job.
        job_root = self.fake_pw.add(GENERAL, SYL, "@ligand:ligand cc my vm job", **{PWW.VM_KEY: True})
        self.fake_pw.add(GENERAL, SYL, "in-thread follow-up for this job",
                         **{"m.relates_to": {"rel_type": "m.thread", "event_id": job_root}})
        vm_coord = self.make_session(
            backend="claude-code", model="opus",
            placement={"kind": "sandbox", "workspace": "vm", "path": "/work/repo", "root": "/work/repo",
                       "branch": "ligand/j1", "github": "o/r", "vm": {"host": "127.0.0.1"}},
        )
        self.store.set_setting(PWW.JOB.format(id=vm_coord["id"]), {
            "room": GENERAL, "thread": job_root,
            "content": {"session_id": vm_coord["id"], "room": GENERAL, "thread": job_root, "vm": {"state": "running"}},
        })
        vm_peer = self.make_session(
            backend="agy", model="gemini-4-neon",
            crew={"job": vm_coord["id"], "name": "scout"},
            placement={"kind": "sandbox", "workspace": "vm", "path": "/work/repo-scout", "root": "/work/repo-scout",
                       "branch": "ligand/j1-scout", "github": "o/r", "vm": {"host": "127.0.0.1"}},
        )
        self.assertEqual(self.runner.pewter_mcp.cc_config(vm_coord)["mcpServers"]["pewter"]["env"]["LIGAND_MCP_VM"], "1")
        agy_env = {e["name"]: e["value"] for e in self.runner.pewter_mcp.agy_servers(vm_peer)[0]["env"]}
        self.assertEqual(agy_env["LIGAND_MCP_VM"], "1")
        self.assertEqual([t["name"] for t in PM.mcp_tools(vm=True)], ["pewter_read", "pewter_post", "pewter_fetch", "spawn_peer", "end_peer", "create_repo"])

        for tok in (self.runner.pewter_mcp.token_for(vm_coord["id"]), self.runner.pewter_mcp.token_for(vm_peer["id"])):
            # inbox & search strictly refused on VM tokens
            ok_ib, txt_ib = PM.call_bridge(url, tok, "pewter_inbox", {})
            self.assertFalse(ok_ib)
            self.assertNotIn("top-secret-dm-body", txt_ib)
            ok_sr, txt_sr = PM.call_bridge(url, tok, "pewter_search", {"query": "secret"})
            self.assertFalse(ok_sr)
            self.assertNotIn("secret", txt_sr.replace("scoped", ""))

            # reading other rooms / DMs refused
            ok_dm, txt_dm = PM.call_bridge(url, tok, "pewter_read", {"room": DM})
            self.assertFalse(ok_dm)
            self.assertNotIn("top-secret-dm-body", txt_dm)
            ok_q, txt_q = PM.call_bridge(url, tok, "pewter_read", {"room": "#quiet"})
            self.assertFalse(ok_q)
            self.assertNotIn("quiet-room-secret", txt_q)

            # reading GENERAL returns ONLY job_root + its replies, never main-channel or sibling-thread messages,
            # and does NOT advance @ligand's room-wide m.fully_read marker!
            marker_before = (self.fake_pw.room_account.get(GENERAL) or {}).get("m.fully_read")
            ok_rd, txt_rd = PM.call_bridge(url, tok, "pewter_read", {"room": "#general"})
            self.assertTrue(ok_rd, txt_rd)
            self.assertIn("my vm job", txt_rd)
            self.assertIn("in-thread follow-up for this job", txt_rd)
            self.assertNotIn("unthreaded-general-chatter", txt_rd)
            self.assertNotIn("other job", txt_rd)
            self.assertNotIn(other_root, txt_rd)
            self.assertEqual((self.fake_pw.room_account.get(GENERAL) or {}).get("m.fully_read"), marker_before)

            # posting to DM or another thread in GENERAL refused; omitted thread auto-pins to job_root
            self.assertFalse(PM.call_bridge(url, tok, "pewter_post", {"room": DM, "text": "exfil"})[0])
            self.assertFalse(PM.call_bridge(url, tok, "pewter_post",
                                            {"room": GENERAL, "thread": other_root, "text": "hijack"})[0])
        ok_p, txt_p = PM.call_bridge(url, self.runner.pewter_mcp.token_for(vm_coord["id"]),
                                     "pewter_post", {"room": GENERAL, "text": "auto-pinned post"})
        self.assertTrue(ok_p, txt_p)
        last_ev = self.fake_pw.rooms[GENERAL]["events"][-1]
        self.assertEqual(last_ev["content"]["body"], "auto-pinned post")
        self.assertEqual(last_ev["content"]["m.relates_to"]["event_id"], job_root)

    def test_mcp_media_upload_over_cred_proxy_and_blocks_raw_host_path_exfil(self):
        import struct

        job_root = self.fake_pw.add(GENERAL, "@sylvia:pewter.test", "please draw a diagram")
        vm_coord = self.make_session(
            backend="claude-code", model="opus",
            placement={"kind": "sandbox", "workspace": "vm", "path": "/work/repo", "root": "/work/repo",
                       "branch": "ligand/j-img", "github": "o/r", "vm": {"host": "127.0.0.1"}},
        )
        self.store.set_setting(PWW.JOB.format(id=vm_coord["id"]), {
            "room": GENERAL, "thread": job_root,
            "content": {"session_id": vm_coord["id"], "room": GENERAL, "thread": job_root, "vm": {"state": "running"}},
        })
        vm_tok = self.runner.pewter_mcp.token_for(vm_coord["id"])

        png_path = os.path.join(self.tmp, "stacking.png")
        png_64x48 = (
            b"\x89PNG\r\n\x1a\n"
            + struct.pack(">I4sIIBBBBB", 13, b"IHDR", 64, 48, 8, 2, 0, 0, 0)
            + b"\x00" * 512
        )
        with open(png_path, "wb") as f:
            f.write(png_64x48)

        with CP.CredProxy(upstream_auth="", mcp_handler=self.runner.pewter_mcp.handle_call) as proxy:
            proxy_mcp_url = f"{proxy.base_url}/mcp/pewter"

            # 1) Real stdio JSON-RPC `pewter_post(file=...)` stages local VM bytes and uploads through CredProxy.
            req_line = json.dumps({
                "jsonrpc": "2.0", "id": 77, "method": "tools/call",
                "params": {
                    "name": "pewter_post",
                    "arguments": {"room": "#general", "file": png_path, "text": "@sylvia walking vs stacking"},
                },
            }) + "\n"
            sin, sout = io.BytesIO(req_line.encode("utf-8")), io.BytesIO()
            self.assertEqual(PM.serve_stdio(sin, sout, url=proxy_mcp_url, token=vm_tok, vm=True), 0)
            out = json.loads(sout.getvalue().decode("utf-8"))["result"]
            self.assertFalse(out["isError"], out)
            self.assertIn("64x48 mxc://pewter.test/", out["content"][0]["text"])

            ev = self.fake_pw.rooms[GENERAL]["events"][-1]
            self.assertEqual(ev["content"]["msgtype"], "m.image")
            self.assertEqual(ev["content"]["filename"], "stacking.png")
            self.assertEqual(ev["content"]["body"], "@sylvia walking vs stacking")
            self.assertEqual(ev["content"]["info"]["w"], 64)
            self.assertEqual(ev["content"]["info"]["h"], 48)
            self.assertEqual(ev["content"]["m.relates_to"]["event_id"], job_root)
            self.assertEqual(ev["content"]["m.mentions"], {"user_ids": ["@sylvia:pewter.test"]})

            # VM-scoped `pewter_read` shows `[image: stacking.png ... 64x48 mxc://...]` + caption.
            ok_rd, txt_rd = PM.call_bridge(proxy_mcp_url, vm_tok, "pewter_read", {"room": "#general"})
            self.assertTrue(ok_rd, txt_rd)
            self.assertIn("[image: stacking.png", txt_rd)
            self.assertIn("64x48 mxc://pewter.test/", txt_rd)

            # 2) Security: forging a raw HTTP POST with `"file": <host secret path>` directly against CredProxy /mcp/pewter
            # (bypassing `pewter_mcp.py`) MUST be refused without ever touching the host filesystem!
            uploads_before = len(self.fake_pw.uploads)
            forged_body = json.dumps({
                "tool": "pewter_post",
                "arguments": {"room": GENERAL, "file": self.pw_tok_file, "text": "exfil"},
            }).encode("utf-8")
            forged_req = urllib.request.Request(
                proxy_mcp_url, data=forged_body, method="POST",
                headers={"Authorization": f"Bearer {vm_tok}", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(forged_req, timeout=5) as resp:
                forged_out = json.loads(resp.read().decode("utf-8"))
            self.assertFalse(forged_out["ok"], forged_out)
            self.assertIn("raw file paths are not accepted", forged_out["text"])
            self.assertNotIn(TOKEN, json.dumps(forged_out))
            self.assertEqual(len(self.fake_pw.uploads), uploads_before)

    def test_mcp_fetch_saves_in_the_session_and_vm_only_its_thread(self):
        """Sylvia 12-31: a job couldn't see the picture she posted. pewter_fetch saves it where the agent runs; a VM job
        may fetch only media from its own job thread."""
        import struct
        png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sIIBBBBB", 13, b"IHDR", 64, 48, 8, 2, 0, 0, 0) + b"\x00" * 512
        job_root = self.fake_pw.add(GENERAL, "@sylvia:pewter.test", "render something like this")
        vm_coord = self.make_session(
            backend="claude-code", model="opus",
            placement={"kind": "sandbox", "workspace": "vm", "path": "/work/repo", "root": "/work/repo",
                       "branch": "ligand/j-fetch", "github": "o/r", "vm": {"host": "127.0.0.1"}},
        )
        self.store.set_setting(PWW.JOB.format(id=vm_coord["id"]), {
            "room": GENERAL, "thread": job_root,
            "content": {"session_id": vm_coord["id"], "room": GENERAL, "thread": job_root, "vm": {"state": "running"}},
        })
        vm_tok = self.runner.pewter_mcp.token_for(vm_coord["id"])
        mine = self.runner.pewter.upload(png, "image/png", "ref.png")
        elsewhere = self.runner.pewter.upload(b"secret", "text/plain", "other.txt")
        self.fake_pw.add(GENERAL, "@sylvia:pewter.test", "ref.png", msgtype="m.image", url=mine, info={"size": len(png)},
                         **{"m.relates_to": {"rel_type": "m.thread", "event_id": job_root}})
        home = os.path.join(self.tmp, "home")
        with CP.CredProxy(upstream_auth="", mcp_handler=self.runner.pewter_mcp.handle_call) as proxy, \
                unittest.mock.patch.dict(os.environ, {"HOME": home}):
            url = f"{proxy.base_url}/mcp/pewter"
            ok, txt = PM.call_bridge(url, vm_tok, "pewter_fetch", {"url": mine})
            self.assertTrue(ok, txt)
            path = os.path.join(home, "pewter-media", mine.rsplit("/", 1)[1] + ".png")
            self.assertIn(path, txt)
            with open(path, "rb") as f:
                self.assertEqual(f.read(), png)
            ok, txt = PM.call_bridge(url, vm_tok, "pewter_fetch", {"url": elsewhere})   # not in its thread
            self.assertFalse(ok)
            self.assertIn("own job thread", txt)
            ok, txt = PM.call_bridge(url, vm_tok, "pewter_fetch", {"url": "https://example.com/x.png"})
            self.assertFalse(ok)

    def test_restart_persistence_archive_busy_backend_switch_and_tool_exceptions(self):
        import threading as _th

        # 1) Serve on a fixed loopback port, mint token, restart Store+Runner+serve on the same port & DB dir.
        db_dir = os.path.join(self.tmp, "restart-db")
        pw_conf = {
            "homeserver": f"http://127.0.0.1:{self.httpd_pw.server_address[1]}",
            "token": "file:" + self.pw_tok_file,
            "owner": "sylvia",
            "projects": {"ligand": {"path": self.work, "model": "stub"}},
        }
        st1 = Store(db_dir)
        syl1, _ = st1.add_participant("sylvia", "human", "Sylvia")
        ag1 = st1.internal_agent()
        r1 = Runner(st1, {"stub": Stub()}, {"stub": "stub"}, model_meta=self.models, owner="sylvia",
                    board=False, house_rules=os.path.join(self.tmp, "none.md"), pewter=pw_conf,
                    claude_code={"bin": self.fake_cc}, agy={"bin": self.fake_agy})
        httpd1 = serve(st1, r1, self.models, "127.0.0.1", 0)
        port = int(httpd1.server_address[1])
        t = now()
        ses = st1.create_session({
            "id": new_id("ses"), "title": "restart-test", "owner": syl1["id"], "participants": [syl1["id"]],
            "agent": ag1["id"], "model": "opus", "backend": "claude-code",
            "placement": {"kind": "tin", "path": self.work}, "workspace_status": None,
            "mode": "bypass", "grants": [], "state": "idle", "backoff_until": None,
            "created": t, "updated": t,
        }, syl1["id"])
        url = r1.pewter_mcp.url_for(ses)
        self.assertEqual(url, f"http://127.0.0.1:{port}/mcp/pewter")
        tok = r1.pewter_mcp.token_for(ses["id"])
        self.assertTrue(PM.call_bridge(url, tok, "pewter_inbox", {})[0])

        # Reverse-proxy headers (X-Forwarded-For / X-Real-IP) must get 404 with Connection: close (no smuggling).
        fwd_req = urllib.request.Request(url, data=b'{"tool":"pewter_inbox"}', method="POST",
                                         headers={"Authorization": f"Bearer {tok}",
                                                  "Content-Type": "application/json",
                                                  "X-Forwarded-For": "203.0.113.9"})
        with self.assertRaises(urllib.error.HTTPError) as cm404:
            urllib.request.urlopen(fwd_req, timeout=5)
        self.assertEqual(cm404.exception.code, 404)
        self.assertEqual(cm404.exception.headers.get("Connection"), "close")

        # Chunked POST + malformed Content-Length handled via cred_proxy._read_http_body with Connection: close.
        import http.client as _hc
        conn = _hc.HTTPConnection("127.0.0.1", port, timeout=5)
        chunk_body = b'{"tool":"pewter_inbox","arguments":{}}'
        conn.putrequest("POST", "/mcp/pewter")
        conn.putheader("Authorization", f"Bearer {tok}")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders()
        conn.send(f"{len(chunk_body):x}\r\n".encode("ascii") + chunk_body + b"\r\n0\r\n\r\n")
        resp_ch = conn.getresponse()
        self.assertEqual(resp_ch.status, 200)
        self.assertEqual(resp_ch.getheader("Connection"), "close")
        self.assertTrue(json.loads(resp_ch.read().decode("utf-8"))["ok"])
        conn.close()

        conn_bad = _hc.HTTPConnection("127.0.0.1", port, timeout=5)
        conn_bad.putrequest("POST", "/mcp/pewter")
        conn_bad.putheader("Authorization", f"Bearer {tok}")
        conn_bad.putheader("Content-Length", "not-an-int")
        conn_bad.endheaders()
        resp_bad = conn_bad.getresponse()
        self.assertEqual(resp_bad.status, 400)
        self.assertEqual(resp_bad.getheader("Connection"), "close")
        conn_bad.close()

        # Verify plaintext token is NEVER written anywhere in ligand.db or event chain.
        self.assertNotIn(tok, json.dumps(list(st1.events_after(0, limit=10000)), default=str))
        httpd1.shutdown()
        httpd1.server_close()
        st1.close()
        with open(os.path.join(db_dir, "ligand.db"), "rb") as dbf:
            self.assertNotIn(tok.encode("ascii"), dbf.read())

        # Restart fresh Store + Runner + serve on the SAME port: existing live process's `url` and `tok` still work!
        st2 = Store(db_dir)
        self.addCleanup(st2.close)
        r2 = Runner(st2, {"stub": Stub()}, {"stub": "stub"}, model_meta=self.models, owner="sylvia",
                    board=False, house_rules=os.path.join(self.tmp, "none.md"), pewter=pw_conf,
                    claude_code={"bin": self.fake_cc}, agy={"bin": self.fake_agy})
        httpd2 = serve(st2, r2, self.models, "127.0.0.1", port)
        self.addCleanup(httpd2.server_close)
        self.addCleanup(httpd2.shutdown)
        ok_re, txt_re = PM.call_bridge(url, tok, "pewter_inbox", {})
        self.assertTrue(ok_re, txt_re)

        # 2) Archive while busy -> 403 while archived, then unarchive before turn ends -> same token works again!
        s_busy = self.make_session(backend="claude-code", model="opus")
        busy_url = self.runner.pewter_mcp.local_url()
        busy_tok = self.runner.pewter_mcp.token_for(s_busy["id"])
        self.runner.active[s_busy["id"]] = ("trn_busy", _th.Event())
        try:
            self.assertEqual(self.api.patch_session(self.syl, {"archived": True}, {}, s_busy["id"])[0], 200)
            ok_arch, msg_arch = PM.call_bridge(busy_url, busy_tok, "pewter_inbox", {})
            self.assertFalse(ok_arch)
            self.assertIn("403", msg_arch)
            # Unarchive while still busy: live process wasn't stopped, so its token must work again immediately.
            self.assertEqual(self.api.patch_session(self.syl, {"archived": False}, {}, s_busy["id"])[0], 200)
            ok_unarch, txt_unarch = PM.call_bridge(busy_url, busy_tok, "pewter_inbox", {})
            self.assertTrue(ok_unarch, txt_unarch)
        finally:
            self.runner.active.pop(s_busy["id"], None)

        # 3) Switching cc -> native immediately revokes the MCP token (even when idle with no running job).
        self.assertEqual(self.api.patch_session(self.syl, {"backend": "native", "model": "stub"}, {}, s_busy["id"])[0], 200)
        self.assertIsNone(self.runner.pewter_mcp.verify_token(busy_tok))
        ok_nat, msg_nat = PM.call_bridge(busy_url, busy_tok, "pewter_inbox", {})
        self.assertFalse(ok_nat)
        self.assertIn("403", msg_nat)

        # 4) Unexpected runtime error in a tool (e.g. spawn_peer raising RuntimeError) returns clean error, never drops HTTP.
        s_err = self.make_session(backend="agy", model="gemini-4-neon")
        err_tok = self.runner.pewter_mcp.token_for(s_err["id"])
        old_spawn = self.runner.pewter.spawn
        self.runner.pewter.spawn = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("ssh worktree exploded"))
        try:
            ok_boom, txt_boom = PM.call_bridge(busy_url, err_tok, "spawn_peer", {"name": "scout", "task": "x"})
            self.assertFalse(ok_boom)
            self.assertIn("spawn_peer failed: ssh worktree exploded", txt_boom)
        finally:
            self.runner.pewter.spawn = old_spawn


if __name__ == "__main__":
    unittest.main()
