"""VM sessions (vm.py): the runner, the remote command's quoting, and real tool calls + a background job through it.
The transport is swapped for `sh -c`, so the "VM" is this machine: same code path as ssh, no network, no money."""
import os
import subprocess
import sys
import tempfile
import time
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

    def test_remote_command_survives_a_shell(self):
        argv = ["printf", "%s|", "a b", "$HOME", "'q'", "x;y"]
        cmd = V.remote_command({"pkg": "/p", "env": {"LIGAND_PROXY_URL": "http://h:1"}}, "/tmp", argv)
        out = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True).stdout
        self.assertEqual(out, "a b|$HOME|'q'|x;y|")

    def test_worker_python_becomes_the_vms(self):
        self.assertEqual(V.remote_inner({}, [sys.executable, "-m", "x"]), ["python3", "-m", "x"])
        self.assertEqual(V.remote_inner({"python": "/usr/bin/python3.12"}, ["bash"]), ["bash"])

    def test_runner_for(self):
        self.assertIs(SB.runner_for({"workspace": "worktree"}), SB.RUNNER)
        self.assertIsInstance(SB.runner_for({"vm": {"host": "h"}}), V.VmRunner)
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


if __name__ == "__main__":
    unittest.main()
