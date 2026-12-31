"""VM sessions (vm.py): the runner, the remote command's quoting, and real tool calls + a background job through it.
The transport is swapped for `sh -c`, so the "VM" is this machine: same code path as ssh, no network, no money."""
import os
import subprocess
import sys
import tempfile
import time
import json
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import sandbox as SB  # noqa: E402
from ligand import tools as T  # noqa: E402
from ligand import vm as V  # noqa: E402


def local_vm(**more):
    return {"ssh": ["sh", "-c"], "python": sys.executable, "pkg": SB.PKG_ROOT, **more}


class Quoting(unittest.TestCase):
    def test_ssh_argv(self):
        a = V.ssh_argv({"host": "10.0.0.5", "key": "/k", "port": 2222, "known_hosts": "/kh"})
        self.assertEqual(a[0], "ssh")
        self.assertEqual(a[-2:], ["root@10.0.0.5", "--"])
        self.assertIn("BatchMode=yes", a)
        self.assertIn("StrictHostKeyChecking=yes", a)
        self.assertEqual(a[a.index("-p") + 1], "2222")
        self.assertIn("ControlPath=/c/%C", V.ssh_argv({"host": "h", "control": "/c/%C"}))

    def test_remote_command_survives_a_shell(self):
        argv = ["printf", "%s|", "a b", "$HOME", "'q'", "x;y"]
        cmd = V.remote_command({"pkg": "/p", "env": {"LIGAND_PROXY_URL": "http://h:1"}}, "/tmp", argv)
        out = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True).stdout
        self.assertEqual(out, "a b|$HOME|'q'|x;y|")

    def test_env_file_is_sourced(self):
        d = tempfile.mkdtemp()
        f = os.path.join(d, "e")
        with open(f, "w") as fh:
            fh.write("SECRET_X='a b'\n")
        cmd = V.remote_command({"env_file": f}, "/", ["sh", "-c", 'echo "$SECRET_X"'])
        self.assertNotIn("a b", cmd)
        self.assertEqual(subprocess.run(["sh", "-c", cmd], capture_output=True, text=True).stdout, "a b\n")

    def test_worker_python_becomes_the_vms(self):
        self.assertEqual(V.remote_inner({}, [sys.executable, "-m", "x"]), ["python3", "-m", "x"])
        self.assertEqual(V.remote_inner({"python": "/usr/bin/python3.12"}, ["bash"]), ["bash"])

    def test_runner_for(self):
        self.assertIs(SB.runner_for({"workspace": "worktree"}), SB.RUNNER)
        self.assertIsInstance(SB.runner_for({"vm": {"host": "h"}}), V.VmRunner)
        self.assertIsInstance(SB.runner_for({"vm": {}}), V.VmRunner)              # a VM not there yet: never bwrap
        self.assertIsInstance(SB.runner_for({"workspace": "vm"}), V.VmRunner)
        self.assertIsNotNone(V.VmRunner({}).unavailable())
        self.assertIsNotNone(V.VmRunner({"host": "h"}).overlay_unavailable())


class Calls(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ligand-vm-")
        self.ws = os.path.join(self.tmp, "ws")
        os.makedirs(self.ws)
        self.sp = {"workspace": "worktree", "root": self.ws, "cache": os.path.join(self.tmp, "cache"),
                   "vm": local_vm(env={"LIGAND_PROXY_URL": "http://proxy:1"})}

    def ctx(self, **kw):
        return T.Ctx(cwd=self.ws, sandbox=self.sp, timeout=30, **kw)

    def test_bash_runs_through_the_vm_runner(self):
        r = SB.run_sandboxed("bash", {"command": "pwd; echo \"$LIGAND_PROXY_URL\"; echo 'it''s' > f.txt"}, self.ctx())
        self.assertTrue(r.ok, r.text)
        self.assertIn(self.ws, r.text)
        self.assertIn("http://proxy:1", r.text)
        with open(os.path.join(self.ws, "f.txt")) as f:
            self.assertEqual(f.read(), "its\n")

    def test_cancel_reaches_the_remote_end(self):
        t0 = time.monotonic()
        ctx = self.ctx(cancelled=lambda: time.monotonic() - t0 > 1)
        r = SB.run_sandboxed("bash", {"command": "sleep 20"}, ctx)
        self.assertFalse(r.ok)
        self.assertLess(time.monotonic() - t0, 12)

    def test_no_vm_yet_runs_nothing(self):
        self.sp["vm"] = {}
        r = SB.run_sandboxed("bash", {"command": "touch nope"}, self.ctx())
        self.assertFalse(r.ok)
        self.assertFalse(os.path.exists(os.path.join(self.ws, "nope")))

    def test_job_prefix_keeps_the_command_whole(self):
        prefix = SB.job_prefix(self.ctx())
        cmd = "echo \"a  b\" | tr a z; echo $LIGAND_PROXY_URL"
        out = subprocess.run([*prefix, "bash", "-c", cmd], capture_output=True, text=True, env={"PATH": os.environ["PATH"]},
                             timeout=30)
        self.assertEqual(out.stdout, "z  b\nhttp://proxy:1\n", out.stderr)


class FakeApi:
    def __init__(self, servers=()):
        self.servers, self.calls, self.n = list(servers), [], 100

    def __call__(self, method, path, body):
        self.calls.append((method, path))
        if method == "GET":
            return {"servers": [s for s in self.servers if (s.get("labels") or {}).get("ligand") == "job"]}
        if method == "POST":
            self.n += 1
            s = {"id": self.n, "labels": body["labels"], "created": "2026-12-30T21:00:00+00:00",
                 "public_net": {"ipv4": {"ip": "192.0.2.7"}}, "name": body["name"]}
            self.servers.append(s)
            return {"server": s}
        if method == "DELETE":
            self.servers = [s for s in self.servers if f"/servers/{s['id']}" != path]
            return {}


CAPS = {"max_running": 3, "max_hours": 2.0}


class Lifecycle(unittest.TestCase):
    T0 = 1798664400.0   # 2026-12-30 21:00 UTC

    def test_create_labels_and_caps(self):
        f = FakeApi()
        api = V.Hetzner(call=f)
        got = V.create(api, "job_Ab/1", "k", "img", 1.5, now=self.T0, caps=CAPS)
        self.assertEqual(got, {"id": 101, "host": "192.0.2.7"})
        lab = f.servers[0]["labels"]
        self.assertEqual((lab["ligand"], lab["job"], lab["deadline"]), ("job", "job_Ab-1", str(int(self.T0 + 5400))))
        with self.assertRaises(RuntimeError):
            V.create(api, "j", "k", "img", 3, now=self.T0, caps=CAPS)          # over max_hours
        V.create(api, "j2", "k", "img", 1, now=self.T0, caps=CAPS)
        V.create(api, "j3", "k", "img", 1, now=self.T0, caps=CAPS)
        with self.assertRaises(RuntimeError):
            V.create(api, "j4", "k", "img", 1, now=self.T0, caps=CAPS)         # 3 running
        self.assertEqual(len(f.servers), 3)

    def test_server_name_is_a_hostname(self):
        import re
        for job in ("ses_AbC123", "job_Ab/1", "x" * 90, "a__b..c"):
            n = V.server_name(job)
            self.assertRegex(n, r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$", job)
        f = FakeApi()
        V.create(V.Hetzner(call=f), "ses_X1", "k", "img", 1, now=self.T0)
        self.assertEqual(f.servers[0]["name"], "ligand-ses-x1")
        self.assertEqual(f.servers[0]["labels"]["job"], "ses_X1")     # labels may keep the real id

    def test_reap_only_ours_and_only_late(self):
        mine_late = {"id": 1, "labels": {"ligand": "job", "deadline": str(int(self.T0 - 1))}, "created": "2026-12-30T20:30:00Z"}
        mine_ok = {"id": 2, "labels": {"ligand": "job", "deadline": str(int(self.T0 + 600))}, "created": "2026-12-30T20:55:00Z"}
        mine_old = {"id": 3, "labels": {"ligand": "job", "deadline": str(int(self.T0 + 99999))}, "created": "2026-12-30T18:00:00Z"}
        mine_nodl = {"id": 4, "labels": {"ligand": "job"}, "created": "2026-12-30T20:59:00Z"}
        other = {"id": 5, "labels": {"app": "x"}, "created": "2026-01-01T00:00:00Z"}
        f = FakeApi([mine_late, mine_ok, mine_old, mine_nodl, other])
        self.assertEqual(sorted(V.reap(V.Hetzner(call=f), now=self.T0, caps=CAPS)), [1, 3, 4])
        self.assertEqual(sorted(s["id"] for s in f.servers), [2, 5])

    def test_no_caps_still_reaps_past_deadline(self):
        f = FakeApi([{"id": 1, "labels": {"ligand": "job", "deadline": str(int(self.T0 - 1))}, "created": "2026-12-01T00:00:00Z"},
                     {"id": 2, "labels": {"ligand": "job", "deadline": str(int(self.T0 + 60))}, "created": "2026-12-01T00:00:00Z"}])
        self.assertEqual(V.reap(V.Hetzner(call=f), now=self.T0), [1])
        for i in range(5):
            V.create(V.Hetzner(call=f), f"j{i}", "k", "img", 30, now=self.T0)


class FakeGrant:
    token, proxy_url = "vmtok_x", "http://127.0.0.1:18080"

    def vm_env(self):
        return {"LIGAND_PROXY_URL": self.proxy_url, "LIGAND_PROXY_TOKEN": self.token}

    def remote_url(self):
        return self.proxy_url + "/git/o/r.git"

    @staticmethod
    def git_credential_helper():
        return "!f() { :; }; f"


class FakeProxy:
    port = 40404

    def __init__(self):
        self.granted, self.revoked = [], []

    def grant(self, repo, branch_prefix, ttl_s, rport):
        self.granted.append((repo, branch_prefix, rport))
        return FakeGrant()

    def revoke(self, tok):
        self.revoked.append(tok)


class Job(unittest.TestCase):
    def make(self, fail_on=None):
        from ligand import vmjob as VJ
        self.calls, self.states = [], []

        def run(argv, **kw):
            inp = kw.get("input")
            self.calls.append(argv + ([inp if isinstance(inp, str) else "<bytes>"] if inp else []))
            bad = fail_on and any(fail_on in a for a in argv + [kw["input"] if isinstance(kw.get("input"), str) else ""])
            if bad and kw.get("check"):
                raise subprocess.CalledProcessError(1, argv)
            return subprocess.CompletedProcess(argv, 1 if bad else 0, "", "")
        self.api, self.proxy = FakeApi(), FakeProxy()
        return VJ.VmJob("job_A1", "o/r", api=V.Hetzner(call=self.api), proxy=self.proxy, key_name="k", key_path="/k",
                        cache=tempfile.mkdtemp(), hours=1, run=run, sleep=lambda s: None,
                        log=lambda st, **kw: self.states.append(st))

    def test_start_and_finish(self):
        j = self.make()
        vm = j.start()
        self.assertEqual(self.proxy.granted, [("o/r", "refs/heads/ligand/job_A1", 18080)])
        master = next(a for a in self.calls if "-R" in a)
        self.assertIn("127.0.0.1:18080:127.0.0.1:40404", master)
        self.assertIn("ControlMaster=yes", master)
        clone = next(c[-1] for c in self.calls if "git clone" in c[-1])
        self.assertTrue(any("tar -C /opt/ligand -xzf -" in c[-2] for c in self.calls))   # the package went first
        self.assertEqual(vm["env_file"], "/run/ligand.env")
        self.assertNotIn("env", vm)
        self.assertIn("git clone -q http://127.0.0.1:18080/git/o/r.git /root/ws/r", clone)
        self.assertNotIn("vmtok_x@", clone)                    # the token is never in a URL on the VM
        self.assertFalse(any("vmtok_x" in a for c in self.calls for a in c[:-1]))   # nor in any argv: stdin only
        envw = next(c[-1] for c in self.calls if "/run/ligand.env" in c[-1] and "cat >" in c[-1])
        self.assertIn("LIGAND_PROXY_TOKEN=vmtok_x", envw)   # written to the env file, via stdin
        j.finish()
        self.assertIn("git push -q origin HEAD:refs/heads/ligand/job_A1", self.calls[-2][-1])
        self.assertEqual(self.proxy.revoked, ["vmtok_x"])
        self.assertEqual(self.api.servers, [])
        self.assertEqual(self.states, ["creating", "running", "pushing", "deleted"])

    def test_failed_clone_still_deletes(self):
        j = self.make(fail_on="git clone")
        with self.assertRaises(subprocess.CalledProcessError):
            j.start()
        j.finish()
        self.assertEqual(self.api.servers, [])
        self.assertEqual(self.proxy.revoked, ["vmtok_x"])
        self.assertNotIn("pushing", self.states)


class HetznerErrors(unittest.TestCase):
    def test_the_reason_comes_through(self):
        """12-31: a job start said only "HTTP Error 412: Precondition Failed"; Hetzner's body says why."""
        import io, urllib.error
        body = json.dumps({"error": {"code": "resource_limit_exceeded", "message": "server limit exceeded"}}).encode()
        e = V.HetznerError(412, *V._hz_error(urllib.error.HTTPError(V.API, 412, "Precondition Failed", None, io.BytesIO(body))))
        self.assertEqual(str(e), "Hetzner 412 resource_limit_exceeded: server limit exceeded")
        self.assertIsInstance(e, urllib.error.HTTPError)   # callers still check e.code == 404
        self.assertEqual(e.code, 412)
        bare = V.HetznerError(404, *V._hz_error(urllib.error.HTTPError(V.API, 404, "Not Found", None, io.BytesIO(b"<html>"))))
        self.assertEqual((str(bare), bare.code), ("Hetzner HTTP 404", 404))


if __name__ == "__main__":
    unittest.main()
