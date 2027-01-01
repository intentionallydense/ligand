"""VM jobs end to end in one process, without a VM or money: the server half (vmjobs.VmJobs, the API) with a fake
Hetzner and a real CredProxy on loopback, and the worker half's tools with a fake ssh. The "VM" that tool calls reach
is this machine (vm["ssh"] = sh -c), as in test_vm.py."""
import json
import io
import urllib.error
import os
import shutil
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import test_sandbox as TS  # noqa: E402
from ligand import cred_proxy as CP  # noqa: E402
from ligand import sandbox as SB  # noqa: E402
from ligand import tools as T  # noqa: E402
from ligand import vm as V  # noqa: E402
from ligand import vmjob as VJ  # noqa: E402
from ligand import vmjobs as VJS  # noqa: E402

CONF = {"hcloud_token_file": "/nonexistent/hcloud", "github_token_file": "/nonexistent/gh"}


class FakeHetzner:
    def __init__(self):
        self.servers, self.keys, self.calls, self.n = [], [], [], 100
        self.fail_resize = None
        self.images = []

    def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        if path.startswith("/ssh_keys"):
            if method == "GET":
                return {"ssh_keys": list(self.keys)}
            self.keys.append({"id": len(self.keys) + 1, **body})
            return {"ssh_key": self.keys[-1]}
        if "/actions/" in path:      # shutdown / poweroff / change_type / poweron: done at once
            sid, act = int(path.split("/")[2]), path.rsplit("/", 1)[1]
            srv = next(x for x in self.servers if x["id"] == sid)
            if act == "create_image":
                self.n += 1
                self.images.append({"id": self.n, "labels": body["labels"], "from": sid})
                return {"image": {"id": self.n}, "action": {"id": 2, "command": act, "status": "success"}}
            if act == "change_type":
                if self.fail_resize:
                    return {"action": {"id": 9, "command": act, "status": "error", "error": {"message": self.fail_resize}}}
                srv["server_type"] = body["server_type"]
            srv["status"] = "off" if act in ("shutdown", "poweroff") else "running" if act == "poweron" else srv.get("status")
            return {"action": {"id": 1, "command": act, "status": "success"}}
        if method == "GET" and path.startswith("/servers/"):
            srv = next((x for x in self.servers if f"/servers/{x['id']}" == path), None)
            if srv is None:
                raise urllib.error.HTTPError(path, 404, "not found", None, None)
            return {"server": srv}
        if method == "GET":
            return {"servers": list(self.servers)}
        if method == "POST":
            self.n += 1
            s = {"id": self.n, "labels": body["labels"], "created": "2026-12-30T21:00:00+00:00", "name": body["name"],
                 "public_net": {"ipv4": {"ip": "192.0.2.7"}}, "server_type": body["server_type"],
                 "location": body["location"], "image": body["image"], "ssh_keys": body["ssh_keys"]}
            self.servers.append(s)
            return {"server": s}
        if method == "DELETE" and path.startswith("/images/"):
            self.images = [i for i in self.images if f"/images/{i['id']}" != path]
            return {}
        if method == "DELETE":
            self.servers = [s for s in self.servers if f"/servers/{s['id']}" != path]
            return {}


class Base(TS.Base):
    def setUp(self):
        super().setUp()
        self.hz = FakeHetzner()
        self.proxy = CP.CredProxy(upstream_auth="")
        self.addCleanup(self.proxy.close)
        self.ws = os.path.join(self.tmp, "vmws")
        self.mgr = VJS.VmJobs(self.runner, CONF, api=V.Hetzner(call=self.hz), proxy=self.proxy)
        self.mgr.ws = self.ws
        self.runner.vmjobs = self.mgr
        self.worker_calls, self.fail_attach, self.master_dead, self.fail_reattach, self.load = [], None, False, None, "0.02"
        real = self.runner.executor

        def executor(name, args, ctx):   # the worker, with ssh replaced: everything else is the real one
            if name in ("vm_key", "vm_attach", "vm_detach", "vm_reattach", "vm_restore", "vm_check", "vm_load", "vm_add_agents"):
                self.worker_calls.append((name, json.loads(json.dumps(args))))
            if name == "vm_key":
                return T.ToolResult(True, json.dumps({"public": "ssh-ed25519 AAAAC3fake ligand-vm"}), "ok")
            if name == "vm_attach":
                if self.fail_attach:
                    return T.ToolResult(False, self.fail_attach, "error")
                os.makedirs(args["root"], exist_ok=True)
                return T.ToolResult(True, json.dumps({"host": args["host"], "ssh": ["sh", "-c"], "control": "/fake-c", "python": sys.executable,
                                                      "pkg": SB.PKG_ROOT, "key": "/k"}), "ok")
            if name == "vm_detach":
                return T.ToolResult(True, json.dumps({"pushed": True, "uncommitted": 0}), "ok")
            if name == "vm_reattach":
                if self.fail_reattach:
                    return T.ToolResult(False, self.fail_reattach, "error")
                return T.ToolResult(True, json.dumps(args["vm"]), "ok")
            if name == "vm_add_agents":
                return T.ToolResult(True, "installed", "ok")
            if name == "vm_load":
                return T.ToolResult(True, self.load, "ok")
            if name == "vm_check":
                return T.ToolResult(not self.master_dead, "no master" if self.master_dead else "alive", "ok")
            if name == "vm_restore":
                return T.ToolResult(True, json.dumps({"host": args["host"], "ssh": ["sh", "-c"], "control": "/fake-c", "python": sys.executable,
                                                      "pkg": SB.PKG_ROOT, "key": "/k"}), "ok")
            return real(name, args, ctx)
        self.runner.executor = executor
        old = VJS.VM_KEYS
        VJS.VM_KEYS = old + ("ssh", "pkg")      # the local transport; production keeps paths only
        self.addCleanup(setattr, VJS, "VM_KEYS", old)
        self.other, _ = self.store.add_participant("mica-h", "human", "Mica")

    def vm_session(self, **vm):
        return self.api.create_session(self.human, {"model": "m", "vm": {"repo": "o/r", **vm}}, {})


class Sessions(Base):
    def test_create_run_finish(self):
        code, s = self.vm_session(hours=1.5)
        self.assertEqual(code, 201, s)
        sid, pl = s["id"], s["placement"]
        self.assertEqual((pl["kind"], pl["workspace"], pl["branch"], pl["github"]), ("sandbox", "vm", f"ligand/{sid}", "o/r"))
        self.assertEqual(pl["root"], os.path.join(self.ws, "r"))
        self.assertEqual(pl["server_id"], 101)
        # Hetzner: the worker's key uploaded once and named in create; labels with the job and a deadline
        self.assertEqual(len(self.hz.keys), 1)
        srv = self.hz.servers[0]
        self.assertEqual(srv["ssh_keys"], [self.hz.keys[0]["name"]])
        self.assertEqual((srv["image"], srv["server_type"], srv["location"]), ("debian-13", "cx23", "nbg1"))
        self.assertEqual(srv["labels"]["job"], sid)
        # the grant crossed to the worker once, in the request; nothing secret in the session or its events
        _, att = next(c for c in self.worker_calls if c[0] == "vm_attach")
        tok = att["env"]["LIGAND_PROXY_TOKEN"]
        self.assertTrue(tok.startswith("vmtok_"))
        self.assertEqual(att["lport"], self.proxy.port)
        self.assertNotIn(tok, att["repo_url"])
        self.assertNotIn(tok, json.dumps(self.store.session(sid)))
        self.assertNotIn(tok, json.dumps(list(self.store.events_after(0, limit=100000)), default=str))
        g = self.proxy._verify_token(tok)
        self.assertEqual((g.repo, g.branch_prefix), ("o/r", f"refs/heads/ligand/{sid}"))
        # the spec carries the vm; a turn's tool call runs through the VM runner, in the clone
        self.assertEqual(SB.spec(self.store.session(sid), self.runner.jobs.root)["vm"]["host"], "192.0.2.7")
        items = self.say(sid, "fg: pwd")
        res = self.result(items)
        self.assertTrue(res["ok"], res)
        self.assertIn(pl["root"], res["text"])
        # nothing to diff, merge or switch off: a clear answer, not a crash
        for r in (self.api.get_diff(self.human, {}, {}, sid), self.api.post_merge(self.human, {"fingerprint": "x"}, {}, sid),
                  self.api.post_sandbox(self.human, {"on": False}, {}, sid)):
            self.assertEqual((r[0], r[1]["reason"]), (409, "vm"), r)
            self.assertIn(f"ligand/{sid}", r[1]["error"])
        st = SB.refresh(self.runner, sid)
        self.assertEqual((st["workspace"], st["pending"], st["branch"]), ("vm", False, f"ligand/{sid}"))
        self.assertEqual(self.api.pending_merges(self.human, {}, {})[1]["count"], 0)
        # finish: someone else can't; the owner can. Push, revoke, delete
        self.assertEqual(self.api.post_vm_finish(self.other, {}, {}, sid)[0], 403)
        code, out = self.api.post_vm_finish(self.human, {}, {}, sid)
        self.assertEqual(code, 200, out)
        self.assertTrue(out["pushed"])
        self.assertEqual(self.worker_calls[-1][0], "vm_detach")
        self.assertEqual(self.worker_calls[-1][1]["branch"], f"ligand/{sid}")
        self.assertIsNone(self.proxy._verify_token(tok))
        self.assertEqual(self.hz.servers, [])
        s = self.store.session(sid)
        self.assertEqual(s["placement"]["vm"]["state"], "deleted")
        self.assertEqual(s["workspace_status"]["state"], "discarded")
        # after: no more turns, and the runner says why if one gets there
        code, out = self.api.post_input(self.human, {"text": "hi", "client_id": "c1"}, {}, sid)
        self.assertEqual(code, 409, out)
        self.assertIn("finished", out["error"])
        self.assertIsNotNone(SB.runner_for(SB.spec(s, self.runner.jobs.root)).unavailable())
        n = len(self.worker_calls)
        self.assertEqual(self.api.post_vm_finish(self.human, {}, {}, sid)[1].get("already"), True)   # idempotent
        self.assertEqual(len(self.worker_calls), n)

    def test_peers_end_with_the_job(self):
        """docs/job-peers.md: finishing a peer touches neither the VM nor the push; finishing the job ends its peers."""
        sid = self.vm_session()[1]["id"]
        pl = self.store.session(sid)["placement"]
        peer = {"id": "ses_peer1", "title": "p", "owner": self.human["id"], "participants": [self.human["id"]],
                "agent": self.store.session(sid)["agent"], "model": "m", "state": "idle", "mode": "bypass", "grants": [],
                "backoff_until": None, "created": "x", "updated": "x", "crew": {"job": sid, "name": "scout"},
                "placement": {**{k: v for k, v in pl.items() if k != "server_id"}, "root": pl["root"] + "-scout",
                              "path": pl["root"] + "-scout", "branch": pl["branch"] + "-scout", "peer_of": sid}}
        self.store.create_session(peer, self.human["id"])
        n = len(self.worker_calls)
        code, out = self.api.post_vm_finish(self.human, {}, {}, "ses_peer1")
        self.assertEqual((code, out.get("peer")), (200, True), out)
        self.assertEqual(len(self.worker_calls), n)                 # no detach: that would close the coordinator's master
        self.assertEqual(len(self.hz.servers), 1)                   # the VM stays
        self.store.update_session("ses_peer1", {"placement": peer["placement"]})   # up again, then the job finishes
        code, out = self.api.post_vm_finish(self.human, {}, {}, sid)
        self.assertEqual(code, 200, out)
        self.assertEqual(self.hz.servers, [])
        self.assertEqual(self.store.session("ses_peer1")["placement"]["vm"]["state"], "deleted")
        self.assertEqual([c[1]["branch"] for c in self.worker_calls if c[0] == "vm_detach"], [f"ligand/{sid}"])

    def test_discard_finishes(self):
        sid = self.vm_session()[1]["id"]
        code, out = self.api.post_discard(self.human, {}, {}, sid)
        self.assertEqual(code, 200, out)
        self.assertTrue(out["discarded"])
        self.assertEqual(self.hz.servers, [])
        self.assertEqual(self.proxy.revoke_all(), 0)

    def test_archive_finishes(self):
        sid = self.vm_session()[1]["id"]
        code, _ = self.api.patch_session(self.human, {"archived": True}, {}, sid)
        self.assertEqual(code, 200)
        t0 = time.time()
        while self.hz.servers and time.time() - t0 < 10:
            time.sleep(0.02)
        self.assertEqual(self.hz.servers, [])
        t0 = time.time()
        while (self.store.session(sid)["placement"]["vm"].get("state") != "deleted") and time.time() - t0 < 10:
            time.sleep(0.02)
        self.assertEqual(self.store.session(sid)["placement"]["vm"]["state"], "deleted")

    def test_failed_attach_leaves_nothing(self):
        self.fail_attach = "VM setup failed: the VM never answered ssh"
        n = len(self.store.sessions())
        code, out = self.vm_session()
        self.assertEqual(code, 502, out)
        self.assertIn("never answered", out["error"])
        self.assertEqual(self.hz.servers, [])
        self.assertEqual(self.proxy.revoke_all(), 0)
        self.assertEqual(len(self.store.sessions()), n)

    def test_server_type_pick(self):
        """Sylvia 12-31: a job may ask for a bigger box, from config vm.server_types only."""
        code, s = self.vm_session(server_type="cx53")
        self.assertEqual(code, 201, s)
        self.assertEqual((self.hz.servers[-1]["server_type"], s["placement"]["server_type"]), ("cx53", "cx53"))
        n = len(self.hz.servers)
        for bad in ("ccx63", "cx22", 5, ""):
            code, out = self.vm_session(server_type=bad)
            self.assertEqual(code, 400, (bad, out))
        self.assertEqual(len(self.hz.servers), n)        # refused before anything was made
        self.assertEqual([t["id"] for t in VJS.sizes(self.runner.vmjobs.conf)], ["cx23", "cx33", "cx43", "cx53"])
        self.assertTrue(VJS.sizes(self.runner.vmjobs.conf)[0].get("default"))

    def test_resize_in_place(self):
        """Sylvia 12-31: move a job to a bigger box. Same server (id, disk), new type; a fresh grant is written again
        (the old one revoked); the placement keeps what it cost so far; refusals before anything happens."""
        code, s = self.vm_session()
        sid = s["id"]
        old_tok = next(a for n, a in self.worker_calls if n == "vm_attach")["env"]["LIGAND_PROXY_TOKEN"]
        code, out = self.api.post_vm_resize(self.human, {"server_type": "cx53"}, {}, sid)
        self.assertEqual(code, 200, out)
        self.assertEqual((out["from"], out["server_type"]), ("cx23", "cx53"))
        acts = [p.rsplit("/", 1)[1] for m, p, b in self.hz.calls if "/actions/" in p]
        self.assertEqual(acts, ["shutdown", "change_type", "poweron"])
        ct = next(b for m, p, b in self.hz.calls if p.endswith("/change_type"))
        self.assertEqual(ct, {"server_type": "cx53", "upgrade_disk": False})     # disk kept: it can go back down
        self.assertEqual((len(self.hz.servers), self.hz.servers[0]["server_type"]), (1, "cx53"))
        pl = self.store.session(sid)["placement"]
        self.assertEqual((pl["server_type"], pl["resized"][0]["from"], pl["resized"][0]["to"]), ("cx53", "cx23", "cx53"))
        self.assertGreater(pl["cost_before_eur"], 0)
        new_tok = next(a for n, a in self.worker_calls if n == "vm_reattach")["env"]["LIGAND_PROXY_TOKEN"]
        self.assertNotEqual(new_tok, old_tok)
        self.assertIsNone(self.proxy._verify_token(old_tok))      # the old grant is revoked
        self.assertIsNotNone(self.proxy._verify_token(new_tok))
        self.assertNotIn(new_tok, json.dumps(self.store.session(sid)))
        # refusals
        self.assertEqual(self.api.post_vm_resize(self.human, {"server_type": "ccx63"}, {}, sid)[0], 400)
        self.assertEqual(self.api.post_vm_resize(self.human, {}, {}, sid)[0], 400)
        self.assertEqual(self.api.post_vm_resize(self.other, {"server_type": "cx33"}, {}, sid)[0], 403)
        same = self.api.post_vm_resize(self.human, {"server_type": "cx53"}, {}, sid)
        self.assertEqual((same[0], same[1]["resized"]), (200, False))
        # Hetzner refusing: still running at the old size, reconnected, the error said
        self.hz.fail_resize = "server type not available"
        code, out = self.api.post_vm_resize(self.human, {"server_type": "cx33"}, {}, sid)
        self.assertEqual(code, 502, out)
        self.assertIn("not available", out["error"])
        self.assertEqual((self.hz.servers[0]["server_type"], self.hz.servers[0]["status"]), ("cx53", "running"))
        self.assertEqual(self.store.session(sid)["placement"]["server_type"], "cx53")
        self.assertNotIn(sid, self.runner.held)
        self.mgr.finish(sid)
        self.assertGreaterEqual(self.store.session(sid)["placement"]["vm"]["cost_eur"], pl["cost_before_eur"])

    def test_reattach_after_restart(self):
        """Sylvia 12-31: a switch restarted ligand and her live cc job lost its tunnel ("can't reach ligand's Pewter MCP
        bridge"). On startup every live coordinator VM gets a fresh grant and its tunnel again; finished ones don't."""
        code, s = self.vm_session()
        sid = s["id"]
        old_tok = next(a for n, a in self.worker_calls if n == "vm_attach")["env"]["LIGAND_PROXY_TOKEN"]
        self.mgr.grants.clear()                       # what a new process has: no grants
        self.assertEqual([j["id"] for j in self.mgr.live_jobs()], [sid])
        self.assertEqual(self.mgr.reattach_all(), {sid: "ok"})
        new_tok = [a for n, a in self.worker_calls if n == "vm_reattach"][-1]["env"]["LIGAND_PROXY_TOKEN"]
        self.assertNotEqual(new_tok, old_tok)
        self.assertIsNotNone(self.proxy._verify_token(new_tok))
        self.assertEqual(self.mgr.grants[sid] is not None, True)
        n = len([1 for n, a in self.worker_calls if n == "vm_reattach"])
        self.mgr.ensure_attached(sid)                  # attached: nothing to do
        self.assertEqual(len([1 for n, a in self.worker_calls if n == "vm_reattach"]), n)
        self.mgr.grants.clear()                        # the startup pass failed or never ran: the next turn heals it
        self.mgr._heal_tried.clear()
        self.mgr.ensure_attached(sid)
        self.assertEqual(len([1 for n, a in self.worker_calls if n == "vm_reattach"]), n + 1)
        self.assertIn(sid, self.mgr.grants)
        self.master_dead = True                        # a worker restart killed the master, the grant is still here
        self.mgr.ensure_attached(sid)
        self.assertEqual(len([1 for n, a in self.worker_calls if n == "vm_reattach"]), n + 2)
        self.master_dead = False
        n += 1
        self.mgr.grants.clear()                        # tried just now: not again before HEAL_RETRY_S
        self.mgr.ensure_attached(sid)
        self.assertEqual(len([1 for n, a in self.worker_calls if n == "vm_reattach"]), n + 1)
        self.fail_reattach = "ssh: remote port forwarding failed"   # Mica 12-31: a failed reattach keeps no grant
        self.mgr.grants.clear()
        self.assertEqual(self.mgr.reattach_all(), {sid: "ssh: remote port forwarding failed"})
        self.assertNotIn(sid, self.mgr.grants)
        self.fail_reattach = None
        self.mgr._heal_tried.clear()                   # (the steps above tried a moment ago)
        self.mgr.ensure_attached(sid)                  # so the next turn tries again
        self.assertIn(sid, self.mgr.grants)
        self.mgr.finish(sid)
        self.assertEqual(self.mgr.live_jobs(), [])
        self.assertEqual(self.mgr.reattach_all(), {})

    def test_one_agent_per_session(self):
        """Mica 12-31: after a dropped master the old agent ran on and a second `--resume` started beside it. A new
        start ends the session's previous process first; another session's is left alone."""
        import subprocess, tempfile, shutil as _sh
        d = tempfile.mkdtemp()
        fake = os.path.join(d, "claude")
        with open(fake, "w") as f:
            f.write("#!/bin/sh\nsleep 60\n")
        os.chmod(fake, 0o755)
        start = lambda sid: subprocess.Popen(["sh", "-c", VJ.one_agent(sid, "claude", d) + f"exec {fake}"])
        a, other = start("ses_A"), start("ses_B")
        time.sleep(0.5)
        b = start("ses_A")
        self.assertIsNotNone(a.wait(timeout=10))         # the first one was ended
        time.sleep(0.3)
        self.assertIsNone(b.poll())
        self.assertIsNone(other.poll())
        for p in (b, other):
            p.kill(); p.wait()
        _sh.rmtree(d)

    def test_add_agent_for_a_peer(self):
        """A peer of another backend: its agent is installed once, and every later reattach brings it again."""
        code, s = self.vm_session()
        sid = s["id"]
        self.assertIsNone(self.mgr.add_agent(sid, "agy"))
        self.assertIsNone(self.mgr.add_agent(sid, "agy"))
        self.assertIsNone(self.mgr.add_agent(sid, "native"))
        self.assertEqual(len([1 for n, a in self.worker_calls if n == "vm_add_agents"]), 1)
        self.assertEqual(self.store.session(sid)["placement"]["agents_extra"], ["agy"])
        self.mgr.grants.clear()
        self.mgr.reattach_all()
        self.assertIn("agy", [a for n, a in self.worker_calls if n == "vm_reattach"][-1]["agents"])

    def test_add_agent_twice_at_once_installs_once(self):
        """Two spawn_peer calls of one reply: one install on the VM, recorded once; and what another thread put in the
        placement while a slow step ran (create_repo's repos) is still there after it."""
        import threading
        code, s = self.vm_session()
        sid = s["id"]
        real, inside, go = self.runner.executor, threading.Event(), threading.Event()

        def slow(name, args, ctx):
            if name == "vm_add_agents":
                inside.set()
                go.wait(10)
            return real(name, args, ctx)
        self.runner.executor = slow
        out = []
        ts = [threading.Thread(target=lambda: out.append(self.mgr.add_agent(sid, "agy"))) for _ in range(2)]
        for t in ts:
            t.start()
        self.assertTrue(inside.wait(10))
        pl = self.store.session(sid)["placement"]
        self.store.update_session(sid, {"placement": {**pl, "repos": ["o/made-meanwhile"]}})
        go.set()
        for t in ts:
            t.join(10)
        self.assertEqual(out, [None, None])
        self.assertEqual(len([1 for n, a in self.worker_calls if n == "vm_add_agents"]), 1)
        pl = self.store.session(sid)["placement"]
        self.assertEqual(pl["agents_extra"], ["agy"])
        self.assertEqual(pl["repos"], ["o/made-meanwhile"])

    def test_vm_gone(self):
        """Sylvia 12-31 wrote into a reaped job's thread and heard nothing: a VM deleted under the job is noticed and
        marked, its grant goes; a sleeping one isn't gone."""
        code, s = self.vm_session()
        sid = s["id"]
        self.assertFalse(self.mgr.vm_gone(sid))
        self.hz.servers.clear()                        # the reaper, at the deadline
        self.assertTrue(self.mgr.vm_gone(sid))
        self.assertEqual(self.store.session(sid)["placement"]["vm"]["state"], "deleted")
        self.assertNotIn(sid, self.mgr.grants)
        self.assertEqual(self.mgr.live_jobs(), [])
        self.assertTrue(self.mgr.vm_gone(sid))

    def test_a_wake_that_fails_says_why(self):
        """01-01: gecko's sleeping VM failed to wake in 1 s on every turn, and only the owner's event log said why.
        ensure_attached now returns the reason, for the turn to put in the session."""
        code, s = self.vm_session()
        sid = s["id"]
        self.assertEqual(self.mgr.idle_check(), [])
        self.load = "0.03"
        self.mgr.last_active[sid] -= 31 * 60
        self.assertEqual(self.mgr.idle_check(), [sid])
        def refuse(*a, **k):
            raise RuntimeError("412 resource_unavailable: server type cx43 not available")
        self.mgr.wake = refuse
        why = self.mgr.ensure_attached(sid)
        self.assertIn("didn't wake", why)
        self.assertIn("resource_unavailable", why)
        self.assertEqual(self.store.session(sid)["placement"]["vm"]["state"], "sleeping")

    def test_sleep_and_wake(self):
        """Sylvia 12-31: after idle_minutes with no turn the VM is pushed, snapshotted and deleted; the next turn wakes it
        from the snapshot (new server, same disk), which is then deleted. Finished while asleep: the snapshot goes."""
        code, s = self.vm_session()
        sid = s["id"]
        self.assertEqual(self.mgr.idle_check(), [])                 # just started: not idle
        self.mgr.last_active[sid] -= 31 * 60
        self.load = "1.97"                                           # a render left running after the turn: not idle
        self.assertEqual(self.mgr.idle_check(), [])
        self.load = "0.03"
        self.mgr.last_active[sid] -= 31 * 60
        self.assertEqual(self.mgr.idle_check(), [sid])
        pl = self.store.session(sid)["placement"]
        self.assertEqual((pl["vm"]["state"], pl["server_id"]), ("sleeping", None))
        self.assertEqual([i["id"] for i in self.hz.images], [pl["image_id"]])
        self.assertEqual(self.hz.servers, [])                      # nothing running, nothing billed but the image
        self.assertNotIn(sid, self.mgr.grants)
        self.assertIn(("vm_detach", True), [(n, a.get("push")) for n, a in self.worker_calls])
        self.assertEqual(self.mgr.live_jobs(), [])
        self.mgr.ensure_attached(sid)                              # a turn: wake it first
        pl2 = self.store.session(sid)["placement"]
        self.assertEqual(pl2["vm"]["state"], "running")
        self.assertEqual(len(self.hz.servers), 1)
        self.assertEqual(self.hz.servers[0]["image"], str(pl["image_id"]))   # made from the snapshot
        self.assertEqual(self.hz.images, [])                       # and the snapshot deleted
        self.assertIn(sid, self.mgr.grants)
        self.assertNotIn("image_id", pl2)
        self.assertGreater(pl2["cost_before_eur"], 0)
        # asleep again, then finished: the image is deleted
        self.mgr.last_active[sid] -= 31 * 60
        self.mgr.idle_check()
        self.assertEqual(len(self.hz.images), 1)
        asleep = self.store.session(sid)["placement"]
        self.assertIsNone(asleep["started"])
        self.mgr.finish(sid)
        self.assertEqual(self.hz.images, [])
        self.assertEqual(self.store.session(sid)["placement"]["vm"]["state"], "deleted")
        self.assertEqual(self.store.session(sid)["placement"]["vm"].get("cost_eur", asleep["cost_before_eur"]),
                         asleep["cost_before_eur"])   # Mica 12-31: the time asleep isn't billed as running

    def test_refusals(self):
        self.assertEqual(self.vm_session(hours=-1)[0], 400)
        self.assertEqual(self.api.create_session(self.human, {"model": "m", "vm": {"repo": "../x"}}, {})[0], 400)
        self.assertEqual(self.api.create_session(self.human, {"model": "m", "vm": True}, {})[0], 400)
        code, out = self.api.create_session(self.human, {"vm": {"repo": "o/r"}, "backend": "claude-code"}, {})
        self.assertEqual(code, 502, out)                     # no setup-token configured: refused before anything is made
        self.assertIn("claude setup-token", out["error"])
        self.assertEqual(self.hz.servers, [])
        self.runner.vmjobs = VJS.VmJobs(self.runner, CONF)   # its Hetzner token file isn't there
        code, out = self.vm_session()
        self.assertEqual(code, 502, out)
        self.assertIn("/nonexistent/hcloud", out["error"])
        self.runner.vmjobs = None
        self.assertEqual(self.vm_session()[0], 503)

    def test_agents_on_the_vm(self):
        """cc / agy VM sessions (Sylvia 12-31): the agent is installed on the VM; Claude Code's setup-token goes in the
        VM's env file only (read by the server, handed over once like the proxy token)."""
        tok = os.path.join(self.tmp, "cc_token")
        with open(tok, "w") as f:
            f.write("sk-ant-oat01-fake\n")
        self.mgr.conf["claude_token_file"] = tok
        code, s = self.api.create_session(self.human, {"vm": {"repo": "o/r"}, "backend": "claude-code"}, {})
        self.assertEqual(code, 201, s)
        self.assertEqual((s["backend"], s["placement"]["agent"]), ("claude-code", "claude-code"))
        _, att = [c for c in self.worker_calls if c[0] == "vm_attach"][-1]
        self.assertEqual(att["agents"], ["claude-code"])
        self.assertEqual((att["env"]["CLAUDE_CODE_OAUTH_TOKEN"], att["env"]["IS_SANDBOX"]), ("sk-ant-oat01-fake", "1"))
        self.assertNotIn("sk-ant-oat01-fake", json.dumps(self.store.session(s["id"])))
        self.assertNotIn("sk-ant-oat01-fake", json.dumps(list(self.store.events_after(0, limit=100000)), default=str))
        from ligand import claude_code as CCM
        cmd = CCM.Driver(self.runner).command(self.store.session(s["id"]))
        self.assertIn("\nexec /root/.local/bin/claude ", cmd)
        self.assertIn("/run/ligand-agent-", cmd)
        code, s = self.api.create_session(self.human, {"vm": {"repo": "o/r"}, "backend": "agy"}, {})
        self.assertEqual(code, 201, s)
        _, att = [c for c in self.worker_calls if c[0] == "vm_attach"][-1]
        self.assertEqual(att["agents"], ["agy"])
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", att["env"])
        from ligand import agy as AGY
        cmd = AGY.Driver(self.runner).command(self.store.session(s["id"]))
        self.assertIn("exec /opt/agents/antigravity acp", cmd)
        self.assertIn("--gemini-dir /run/agy", cmd)

    def test_stdin_job_on_the_vm(self):
        """A long-lived cc / agy process: a background job on the VM whose stdin is the FIFO here, carried by ssh."""
        sid = self.vm_session()[1]["id"]
        s = self.store.session(sid)
        d = self.runner.jobs.job_dir(sid)
        r = self.runner.executor("job_start", {"dir": d, "job": "job_cat1", "command": "head -n 2", "stdin_fifo": True},
                                 self.runner.tool_ctx(s))
        self.assertTrue(r.ok, r.text)
        for line in ("one\n", "two\n"):
            w = self.runner.executor("job_write", {"dir": d, "job": "job_cat1", "data": line}, self.runner.tool_ctx(s))
            self.assertTrue(w.ok, w.text)
        deadline = time.time() + 10
        st = {}
        while time.time() < deadline:
            st = json.loads(self.runner.executor("job_tail", {"dir": d, "job": "job_cat1", "lines": 5}, self.runner.tool_ctx(s)).text)
            if st["state"] != "running":
                break
            time.sleep(0.05)
        self.assertEqual((st["state"], st.get("exit_code")), ("exited", 0), st)
        self.assertIn("one\ntwo", st.get("tail", ""))

    def test_key_uploaded_once(self):
        self.vm_session()
        self.vm_session()
        self.assertEqual(len(self.hz.keys), 1)
        self.assertEqual(len(self.hz.servers), 2)

    def test_config(self):
        self.assertEqual(VJS.check_config(CONF)["server_type"], "cx23")
        self.assertEqual(VJS.check_config({**CONF, "server_type": "ccx33"})["server_types"][0], "ccx33")   # default always allowed
        for bad_types in ([], ["cx99"], "cx53"):
            with self.assertRaises(ValueError):
                VJS.check_config({**CONF, "server_types": bad_types})
        for bad in ({}, {**CONF, "hcloud_token_file": "rel"}, {**CONF, "hours": 0}, {**CONF, "max": 3}, "x"):
            with self.assertRaises(ValueError):
                VJS.check_config(bad)


class CreateRepo(Base):
    """create_repo (Sylvia 01-01): a private repo, the job's grant widened to it, the count and the reattach kept."""
    def setUp(self):
        super().setUp()
        self.gh = []

        def github(method, url, body=None):
            self.gh.append((method, url, body))
            if body and body.get("name") == "taken":
                raise urllib.error.HTTPError(url, 422, "x", {}, io.BytesIO(b'{"message":"Repository creation failed.","errors":[{"message":"name already exists on this account"}]}'))
            return {"full_name": f"sylvestris/{body['name']}"}
        self.mgr._github = github

    def test_makes_a_private_repo_the_grant_can_push_to(self):
        code, s = self.vm_session()
        sid = s["id"]
        ok, text = self.mgr.create_repo(sid, "balatro-lab", "a new thing")
        self.assertTrue(ok, text)
        self.assertEqual(self.gh[-1], ("POST", "https://api.github.com/user/repos",
                                       {"name": "balatro-lab", "private": True, "auto_init": False, "has_wiki": False,
                                        "description": "a new thing"}))
        self.assertIn("git remote add origin http://127.0.0.1:18080/git/sylvestris/balatro-lab.git", text)
        g = self.proxy._grants[self.mgr.grants[sid]]
        self.assertEqual(g.extra_repos, ("sylvestris/balatro-lab",))
        self.assertEqual(g.for_repo("sylvestris/balatro-lab").branch_prefix, "refs/heads/")
        self.assertEqual(g.for_repo("o/r").branch_prefix, f"refs/heads/ligand/{sid}")     # its project repo: unchanged
        self.assertIsNone(g.for_repo("sylvestris/other"))
        self.assertEqual(self.store.session(sid)["placement"]["repos"], ["sylvestris/balatro-lab"])
        self.assertNotIn(g.token, text)
        # a new grant for the job (restart, resize) keeps it
        self.mgr._attach(sid, self.store.session(sid)["placement"])
        g2 = self.proxy._grants[self.mgr.grants[sid]]
        self.assertNotEqual(g2.id, g.id)
        self.assertEqual(g2.extra_repos, ("sylvestris/balatro-lab",))

    def test_refusals(self):
        code, s = self.vm_session()
        sid = s["id"]
        for bad in ("", "-x", "a/b", "x" * 101, "ok.git", "../up"):
            ok, text = self.mgr.create_repo(sid, bad)
            self.assertFalse(ok, bad)
        self.assertEqual(self.gh, [])
        ok, text = self.mgr.create_repo(sid, "taken")
        self.assertFalse(ok)
        self.assertIn("name already exists", text)
        self.assertNotIn("repos", self.store.session(sid)["placement"])
        for i in range(VJS.REPOS_MAX):
            self.assertTrue(self.mgr.create_repo(sid, f"r{i}")[0])
        ok, text = self.mgr.create_repo(sid, "one-more")
        self.assertFalse(ok)
        self.assertIn("already", text)
        # not a VM job: nothing asked of GitHub
        n = len(self.gh)
        self.assertFalse(self.mgr.create_repo("ses_not_a_vm_job", "x")[0])
        self.assertEqual(len(self.gh), n)

    def test_org_from_config(self):
        self.mgr.conf = {**self.mgr.conf, "repo_owner": "weft-jobs"}
        code, s = self.vm_session()
        self.mgr._github = lambda m, u, b=None: (self.gh.append((m, u, b)), {"full_name": f"weft-jobs/{b['name']}"})[1]
        self.assertTrue(self.mgr.create_repo(s["id"], "lab")[0])
        self.assertEqual(self.gh[-1][1], "https://api.github.com/orgs/weft-jobs/repos")
        with self.assertRaises(ValueError):
            VJS.check_config({**CONF, "repo_owner": "bad/owner"})


class Tailnet(Base):
    """tag:job join (01-01): the key crosses in the request only, never into the session, events or an argv."""
    def test_attach_passes_the_key_and_keeps_nothing_of_it(self):
        kf = os.path.join(self.tmp, "ts.key")
        with open(kf, "w") as f:
            f.write("tskey-auth-SECRETxyz\n")
        self.mgr.conf = {**self.mgr.conf, "tailscale_key_file": kf}
        code, s = self.vm_session()
        self.assertEqual(code, 201, s)
        _, att = next(c for c in self.worker_calls if c[0] == "vm_attach")
        self.assertEqual(att["tailnet"], {"key": "tskey-auth-SECRETxyz", "hostname": VJ.tailnet_host(s["id"])})
        self.assertNotIn("SECRETxyz", json.dumps(self.store.session(s["id"])))
        self.assertNotIn("SECRETxyz", json.dumps(list(self.store.events_after(0, limit=100000)), default=str))

    def test_no_key_file_no_join(self):
        code, s = self.vm_session()
        _, att = next(c for c in self.worker_calls if c[0] == "vm_attach")
        self.assertNotIn("tailnet", att)
        with self.assertRaises(ValueError):
            VJS.check_config({**CONF, "tailscale_key_file": "relative/path"})


class SshHosts(Base):
    """vm.ssh_hosts (01-01): job VMs get one ligand-made key and `ssh spark`; only the public side ever leaves the worker."""
    HOSTS = [{"name": "spark", "host": "spark-5bb2", "user": "jobs", "host_key": "ssh-ed25519 " + "A" * 68}]

    def test_hosts_ride_with_the_tailnet_key(self):
        kf = os.path.join(self.tmp, "ts.key")
        with open(kf, "w") as f:
            f.write("tskey-auth-SECRETxyz\n")
        self.mgr.conf = {**self.mgr.conf, "tailscale_key_file": kf, "ssh_hosts": self.HOSTS}
        code, s = self.vm_session()
        self.assertEqual(code, 201, s)
        _, att = next(c for c in self.worker_calls if c[0] == "vm_attach")
        self.assertEqual(att["tailnet"]["hosts"], self.HOSTS)

    def test_config(self):
        ok = {**CONF, "tailscale_key_file": "/k"}
        VJS.check_config({**ok, "ssh_hosts": self.HOSTS})
        VJS.check_config({**ok, "ssh_hosts": [{"name": "spark", "host": "100.107.196.38", "user": "jobs"}]})
        for bad in ([], [{"name": "spark", "host": "h", "user": "jobs; rm"}], [{"name": "Spark!", "host": "h", "user": "u"}],
                    [{"name": "s", "host": "h", "user": "u", "host_key": "spark-5bb2 ssh-ed25519 AAAA"}],
                    [{"name": "s", "host": "h", "user": "u", "extra": 1}], self.HOSTS * 2):
            with self.assertRaises(ValueError, msg=bad):
                VJS.check_config({**ok, "ssh_hosts": bad})
        with self.assertRaises(ValueError):
            VJS.check_config({**CONF, "ssh_hosts": self.HOSTS})   # no tailnet


class SshHostsWorker(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(__import__("tempfile").mkdtemp(prefix="ligand-vmh-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_key_on_stdin_config_and_pinned_host(self):
        key = os.path.join(self.tmp, "id_hosts")
        with open(key, "w") as f:
            f.write("-----BEGIN OPENSSH PRIVATE KEY-----\nPRIVATEbits\n-----END OPENSSH PRIVATE KEY-----\n")
        calls = []

        def run(argv, input=None, **kw):
            calls.append((argv, input))
            return subprocess.CompletedProcess(argv, 0, "", "")
        vm = {"host": "192.0.2.7", "key": "/k", "known_hosts": "/kh", "control": "/c", "python": "python3"}
        self.assertIsNone(VJ.give_hosts(vm, SshHosts.HOSTS, key, run))
        argv, script = calls[0]
        self.assertNotIn("PRIVATEbits", " ".join(argv))
        self.assertIn("PRIVATEbits", script)
        self.assertIn("Host spark\n  HostName spark-5bb2\n  User jobs\n", script)
        self.assertIn("StrictHostKeyChecking yes", script)
        self.assertIn("spark-5bb2 ssh-ed25519 AAAA", script)
        # the script itself runs: a real bash, with /root/.ssh swapped for a temp dir
        home = os.path.join(self.tmp, "root")
        local = script.replace("/root/.ssh", home + "/.ssh")
        for _ in range(2):   # twice: the block is replaced, not doubled
            r = subprocess.run(["bash", "-c", local], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
        with open(home + "/.ssh/config") as f:
            conf = f.read()
        self.assertEqual(conf.count("Host spark"), 1)
        self.assertEqual(oct(os.stat(home + "/.ssh/ligand_hosts").st_mode & 0o777), "0o600")
        with open(home + "/.ssh/known_hosts_ligand") as f:
            self.assertEqual(f.read(), "spark-5bb2 ssh-ed25519 " + "A" * 68 + "\n")

    def test_not_joined_no_hosts(self):
        calls = []

        def run(argv, input=None, **kw):
            calls.append((argv, input))
            return subprocess.CompletedProcess(argv, 1, "", "nope")
        vm = {"host": "192.0.2.7", "key": "/k", "known_hosts": "/kh", "control": "/c", "python": "python3"}
        VJ._join(vm, {"key": "k", "hostname": "job-1", "hosts": SshHosts.HOSTS}, run)
        self.assertIn("exit 1", vm["tailnet"])
        self.assertNotIn("ssh_hosts", vm)
        self.assertEqual(len(calls), 1)


class TailnetWorker(unittest.TestCase):
    def run_fake(self, rc=0, err=""):
        calls = []

        def run(argv, input=None, **kw):
            calls.append((argv, input))
            return subprocess.CompletedProcess(argv, rc, "", err)
        return calls, run

    def test_key_on_stdin_only_and_removed(self):
        calls, run = self.run_fake()
        vm = {"host": "192.0.2.7", "key": "/k", "known_hosts": "/kh", "control": "/c", "python": "python3"}
        self.assertIsNone(VJ.join_tailnet(vm, {"key": "tskey-auth-SECRET", "hostname": "job-01abc"}, run))
        argv, script = calls[0]
        self.assertNotIn("SECRET", " ".join(argv))
        self.assertIn("tskey-auth-SECRET", script)
        self.assertIn("--auth-key=file:/run/ligand-ts.key", script)
        self.assertIn("rm -f /run/ligand-ts.key", script)
        self.assertNotIn("--force-reauth", script)
        VJ.join_tailnet(vm, {"key": "k", "hostname": "job-01abc"}, run, reauth=True)
        self.assertIn("--force-reauth", calls[-1][1])

    def test_failure_is_reported_without_the_key(self):
        calls, run = self.run_fake(rc=1, err="backend error: invalid key tskey-auth-SECRET")
        vm = {"host": "192.0.2.7", "key": "/k", "known_hosts": "/kh", "control": "/c", "python": "python3"}
        why = VJ.join_tailnet(vm, {"key": "tskey-auth-SECRET", "hostname": "job-01abc"}, run)
        self.assertIn("exit 1", why)
        self.assertNotIn("SECRET", why)
        self.assertEqual(VJ.join_tailnet(vm, {"key": "k", "hostname": "Bad_Host"}, run), "no key or a bad hostname")

    def test_hostname(self):
        self.assertEqual(VJ.tailnet_host("ses_01MB7ABC"), "job-01mb7abc")
        self.assertLessEqual(len(VJ.tailnet_host("ses_" + "x" * 100)), 63)


class WorkerSide(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(__import__("tempfile").mkdtemp(prefix="ligand-vmw-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        old = VJ.VM_DIR
        VJ.VM_DIR = os.path.join(self.tmp, "vm")
        self.addCleanup(setattr, VJ, "VM_DIR", old)

    @unittest.skipUnless(shutil.which("ssh-keygen"), "no ssh-keygen")
    def test_key_made_once_private(self):
        r = T.INTERNAL["vm_key"](T.Ctx(cwd="/"))
        self.assertTrue(r.ok, r.text)
        pub = json.loads(r.text)["public"]
        self.assertTrue(pub.startswith("ssh-ed25519 "))
        key = os.path.join(VJ.VM_DIR, VJ.KEY_NAME)
        self.assertEqual(os.stat(key).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(VJ.VM_DIR).st_mode & 0o777, 0o700)
        self.assertEqual(json.loads(T.INTERNAL["vm_key"](T.Ctx(cwd="/")).text)["public"], pub)

    def test_sandboxes_never_see_it(self):
        self.assertIn(".cache/ligand/vm", SB.HIDE_HOME)
        home = os.path.join(self.tmp, "home")
        os.makedirs(os.path.join(home, ".cache", "ligand", "vm"))
        self.assertIsNotNone(SB.hidden_overlap(os.path.join(home, ".cache"), "/nonexistent", home=home))

    def test_attach_and_detach_over_a_fake_ssh(self):
        calls = []

        def run(argv, **kw):
            inp = kw.get("input")
            calls.append((argv, inp if isinstance(inp, str) else None))
            return subprocess.CompletedProcess(argv, 0, "uncommitted=2\n", "")
        env = {"LIGAND_PROXY_URL": "http://127.0.0.1:18080", "LIGAND_PROXY_TOKEN": "vmtok_abc_secret"}
        vm = VJ.attach("192.0.2.9", "ses_X", lport=4444, repo_url="http://127.0.0.1:18080/git/o/r.git",
                       branch="ligand/ses_X", root="/root/ws/r", env=env, key="/k", run=run, sleep=lambda s: None)
        self.assertEqual(vm["known_hosts"], os.path.join(VJ.VM_DIR, "ses_X", "known_hosts"))
        self.assertTrue(vm["control"].startswith(VJ.VM_DIR + "/c-"))
        self.assertLess(len(vm["control"].replace("%C", "x" * 40)) + 17, 108)
        self.assertNotIn("vmtok_abc_secret", json.dumps(vm))
        self.assertFalse(any("vmtok_abc_secret" in a for argv, _ in calls for a in argv))   # stdin only
        master = next(argv for argv, _ in calls if "-R" in argv)
        self.assertIn("127.0.0.1:18080:127.0.0.1:4444", master)
        self.assertIn("ControlPersist=yes", master)
        self.assertNotIn("ControlPersist=600", master)
        self.assertIn("StrictHostKeyChecking=accept-new", calls[0][0])
        # after a resize (reboot): the old master closed, the same host key required, the master and env again
        n = len(calls)
        env2 = {**env, "LIGAND_PROXY_TOKEN": "vmtok_new_secret"}
        self.assertEqual(VJ.reattach(vm, lport=5555, env=env2, run=run, sleep=lambda s: None), vm)
        again = calls[n:]
        self.assertEqual(again[0][0][-3:-1], ["-O", "exit"])
        self.assertNotIn("StrictHostKeyChecking=accept-new", again[1][0])
        self.assertIn("127.0.0.1:18080:127.0.0.1:5555", next(argv for argv, _ in again if "-R" in argv))
        self.assertTrue(any("vmtok_new_secret" in (i or "") for _, i in again))
        self.assertFalse(any("vmtok_new_secret" in a for argv, _ in again for a in argv))
        out = VJ.detach(vm, "/root/ws/r", "ligand/ses_X", run=run)
        self.assertEqual(out, {"pushed": True, "uncommitted": 2})
        self.assertIn("git push -q origin HEAD:refs/heads/ligand/ses_X", calls[-2][1])
        self.assertEqual(calls[-1][0][-3:-1], ["-O", "exit"])
        self.assertFalse(os.path.exists(os.path.dirname(vm["known_hosts"])))

    def test_restore_pushes_todays_package(self):
        """A woken job's VM comes from a snapshot holding the ligand of its day: restore puts today's back (via _connect) before the env goes on."""
        calls = []

        def run(argv, **kw):
            inp = kw.get("input")
            calls.append((argv, inp if isinstance(inp, (str, bytes)) else None))
            return subprocess.CompletedProcess(argv, 0, "", "")
        env = {"LIGAND_PROXY_URL": "http://127.0.0.1:18080", "LIGAND_PROXY_TOKEN": "vmtok_abc_secret"}
        VJ.restore("192.0.2.10", "ses_Y", lport=4444, env=env, key="/k", run=run, sleep=lambda s: None)
        pkg = next(i for i, (argv, _) in enumerate(calls) if any("tar -C /opt/ligand -xzf -" in a for a in argv))
        envw = next(i for i, (_, inp) in enumerate(calls) if isinstance(inp, str) and "vmtok_abc_secret" in inp)
        self.assertLess(pkg, envw)


if __name__ == "__main__":
    unittest.main()
