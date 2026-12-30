"""One VM job, start to end (docs: ligand-design/vm-jobs.md, "orchestration").

start(): create the VM → wait for ssh → open the job's ssh master with a reverse forward to the credential proxy → grant
→ clone the repo on the VM through the proxy (the token lives only in the environment of the calls that use it, never on
the VM's disk) → the `vm` dict that goes on the sandbox spec (vm.VmRunner).
finish(): push the job's branch through the proxy → revoke the grant → close the master → delete the VM. Delete happens
whatever went wrong before it; the reaper (vm.py reap) is the backstop for a worker that died.

Everything outside is injected (api: vm.Hetzner, proxy: cred_proxy.CredProxy, run: subprocess.run-like), so the
sequence is unit-tested without a VM.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import time

from . import vm as V

RPORT = 18080          # on the VM, 127.0.0.1 only: the far end of the reverse forward (a fresh VM has nothing there)
WS = "/root/ws"
ENV_FILE = "/run/ligand.env"   # tmpfs: gone with the VM's memory
EUR_HOUR = {"cx23": 0.0105, "cpx11": 0.0105, "cax11": 0.0115}   # gross, Germany/Finland, 12-30


def _git_env(helper: str) -> dict:
    """git config by environment: the proxy's credential helper only (it reads $LIGAND_PROXY_TOKEN)."""
    return {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "",
            "GIT_CONFIG_KEY_1": "credential.helper", "GIT_CONFIG_VALUE_1": helper, "GIT_TERMINAL_PROMPT": "0"}


class VmJob:
    def __init__(self, job: str, repo: str, *, api, proxy, key_name: str, key_path: str, cache: str,
                 hours: float, image: str = "debian-13", server_type: str = "cx23", run=subprocess.run,
                 sleep=time.sleep, log=lambda state, **kw: None):
        self.job, self.repo, self.api, self.proxy = job, repo, api, proxy
        self.key_name, self.key_path, self.cache, self.hours = key_name, key_path, cache, hours
        self.image, self.server_type, self.run, self.sleep, self.log = image, server_type, run, sleep, log
        self.branch = f"ligand/{V._job_label(job)}"
        self.server = self.grant = None
        self.vm: dict = {}

    @property
    def root(self) -> str:
        return f"{WS}/{self.repo.removesuffix('.git').rsplit('/', 1)[-1]}"

    def ssh(self, command: str, env: dict | None = None, check: bool = True, timeout: float = 600):
        """One command on the VM, over the job's master. The env (the proxy token among it) goes in on stdin, so it is
        never in an argv that `ps` shows, here or on the VM."""
        vm = {**self.vm, "env": {}}
        argv = V.ssh_argv(vm) + [V.remote_command(vm, "/", ["bash", "-s"])]
        script = "".join(f"export {k}={shlex.quote(str(v))}\n" for k, v in (env or {}).items()) + command + "\n"
        return self.run(argv, input=script, capture_output=True, text=True, check=check, timeout=timeout)

    def start(self) -> dict:
        self.log("creating", server_type=self.server_type, branch=self.branch)
        os.makedirs(self.cache, mode=0o700, exist_ok=True)
        self.server = V.create(self.api, self.job, self.key_name, self.image, self.hours, server_type=self.server_type)
        self.vm = {"host": self.server["host"], "key": self.key_path, "known_hosts": os.path.join(self.cache, "known_hosts"),
                   "control": os.path.join(self.cache, "ssh-%C"), "python": "python3"}
        self.t0 = time.time()
        bare = V.ssh_argv({k: v for k, v in self.vm.items() if k != "control"})   # no master yet
        host = bare[-2]
        first = [("StrictHostKeyChecking=accept-new" if a == "StrictHostKeyChecking=yes" else a) for a in bare[:-2]]
        for _ in range(60):     # a new VM: its host key is new, and is kept for every later call
            if self.run(first + ["-o", "ConnectTimeout=5", host, "--", "true"], capture_output=True).returncode == 0:
                break
            self.sleep(3)
        else:
            raise RuntimeError("the VM never answered ssh")
        # the master: carries every later call and the reverse forward to the proxy for the job's lifetime
        master = [("ControlMaster=yes" if a == "ControlMaster=auto" else a) for a in V.ssh_argv(self.vm)[:-2]] + [
            "-o", "ExitOnForwardFailure=yes", "-f", "-N", "-R", f"127.0.0.1:{RPORT}:127.0.0.1:{self.proxy.port}", host]
        self.run(master, check=True, capture_output=True, timeout=60)
        self.push_package()
        self.grant = self.proxy.grant(self.repo, branch_prefix=f"refs/heads/{self.branch}", ttl_s=self.hours * 3600,
                                      rport=RPORT)
        env = {**self.grant.vm_env(), **_git_env(self.grant.git_credential_helper())}
        url = self.grant.remote_url()   # no token in the URL: the helper gives it from the environment
        self.ssh("command -v git >/dev/null || (apt-get -qq update && apt-get -qq install -y git >/dev/null); "
                 f"mkdir -p {WS} && git clone -q {shlex.quote(url)} {shlex.quote(self.root)} && "
                 f"git -C {shlex.quote(self.root)} switch -q -c {shlex.quote(self.branch)}", env=env)
        # for tool calls: the env in a 0600 file on the VM's tmpfs (vm.remote_command sources it), not in any argv
        self.ssh(f"umask 077 && cat > {ENV_FILE} <<'LIGAND_ENV'\n" +
                 "".join(f"{k}={shlex.quote(str(v))}\n" for k, v in env.items()) + "LIGAND_ENV")
        self.vm["env_file"] = ENV_FILE
        self.env = env
        self.log("running", host=self.server["host"])
        return dict(self.vm)

    def push_package(self) -> None:
        """The worker's own ligand package to /opt/ligand on the VM (what VmRunner runs there), as a tar over the master."""
        import io
        import tarfile
        from .sandbox import PKG_ROOT
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            t.add(os.path.join(PKG_ROOT, "ligand"), arcname="ligand",
                  filter=lambda i: None if "__pycache__" in i.name else i)
        vm = {**self.vm, "env": {}}
        argv = V.ssh_argv(vm) + [f"rm -rf {V.REMOTE_PKG} && mkdir -p {V.REMOTE_PKG} && tar -C {V.REMOTE_PKG} -xzf -"]
        self.run(argv, input=buf.getvalue(), capture_output=True, check=True, timeout=120)

    def finish(self, push: bool = True) -> None:
        try:
            if push and self.grant and getattr(self, "env", None):
                self.log("pushing")
                self.ssh(f"cd {shlex.quote(self.root)} && git push -q origin HEAD:refs/heads/{shlex.quote(self.branch)}",
                         env=self.env, check=False)
        finally:
            if self.grant:
                self.proxy.revoke(self.grant.token)
            if self.vm.get("control"):
                self.run(V.ssh_argv(self.vm)[:-2] + ["-O", "exit", V.ssh_argv(self.vm)[-2]], capture_output=True)
            if self.server:
                V.delete(self.api, self.server["id"])
            self.log("deleted", cost_eur=self.cost())

    def cost(self) -> float:
        """What Hetzner charges for this VM so far: every started hour (an empty job costs one)."""
        if not self.server:
            return 0.0
        return round(-(-(time.time() - self.t0) // 3600) * EUR_HOUR.get(self.server_type, 0.0105) or
                     EUR_HOUR.get(self.server_type, 0.0105), 4)
