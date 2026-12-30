"""VM jobs: a session whose tools run on a throwaway VM instead of in bwrap on the worker (docs: ligand-design/vm-jobs.md).

The agent loop, transcript and API keys stay on the worker. Only tool execution moves: the VM runs the same
`python -m ligand.sandbox` (one JSON request line in, EOF = cancel, one JSON result line out), reached over ssh.
The VM holds no credentials of ours: git and API traffic go through the credential proxy (LIGAND_PROXY_URL plus a
per-job capability token, the only secrets it is given, both scoped to the one job).

A session is a VM session when its sandbox spec carries `vm`: {host, user?, port?, key?, python?, pkg?, ssh?, env?}.
`ssh` replaces the transport (tests: ["sh", "-c"] runs the remote command locally); everything else is ssh's.

`python ligand/vm.py run CONF CHDIR -- ARGV...` is the local end: it quotes ARGV for the remote shell and execs ssh.
It exists because ssh joins its arguments with spaces, so a background job's `bash -lc "$1"` (tools.JOB_WRAP appends
it after the runner's prefix) would otherwise be split again on the VM.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import sys

REMOTE_PKG = "/opt/ligand"          # where the VM image keeps the pinned ligand package (the dir holding ligand/)
REMOTE_PYTHON = "python3"
# what the sandbox sets for every call (sandbox.SET_ENV) still applies on the VM
BASE_ENV = (("UV_PYTHON_INSTALL_DIR", "/tmp/uv-python"),)


def ssh_argv(vm: dict) -> list[str]:
    """The transport prefix; the remote command string goes after it as one argument."""
    if vm.get("ssh"):
        return list(vm["ssh"])
    a = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
         "-o", "StrictHostKeyChecking=yes"]
    if vm.get("known_hosts"):
        a += ["-o", f"UserKnownHostsFile={vm['known_hosts']}"]
    if vm.get("key"):
        a += ["-i", vm["key"], "-o", "IdentitiesOnly=yes"]
    if vm.get("port"):
        a += ["-p", str(int(vm["port"]))]
    return a + [f"{vm.get('user', 'root')}@{vm['host']}", "--"]


def remote_command(vm: dict, chdir: str, argv: list[str]) -> str:
    """One shell string for the VM: go to chdir, set the env, exec argv (each word quoted)."""
    env = [("PYTHONPATH", vm.get("pkg", REMOTE_PKG)), *BASE_ENV, *sorted((vm.get("env") or {}).items())]
    sets = " ".join(f"{k}={shlex.quote(str(v))}" for k, v in env)
    return f"cd {shlex.quote(chdir)} && exec env {sets} {' '.join(shlex.quote(w) for w in argv)}"


def remote_inner(vm: dict, inner: list[str]) -> list[str]:
    """The worker's own interpreter means nothing on the VM: run the VM's."""
    if inner and os.path.realpath(inner[0]) == os.path.realpath(sys.executable):
        return [vm.get("python", REMOTE_PYTHON), *inner[1:]]
    return list(inner)


class VmRunner:
    """A sandbox runner (same interface as sandbox.Bwrap) whose calls run on one VM."""

    def __init__(self, vm: dict):
        self.vm = vm

    def unavailable(self, net: bool = True) -> str | None:
        if not self.vm.get("host") and not self.vm.get("ssh"):
            return "this VM session has no VM yet (it's starting, or it was deleted). Nothing was run."
        if not self.vm.get("ssh") and not shutil.which("ssh"):
            return "ssh isn't installed for the ligand worker, so VM sessions are unavailable. Nothing was run."
        return None

    def overlay_unavailable(self) -> str | None:
        return "VM sessions work on a git clone on the VM, never an overlay of a local folder"

    def argv(self, sp: dict, inner: list[str], chdir: str = "/") -> list[str]:
        conf = json.dumps(self.vm, separators=(",", ":"))
        # as a script, not -m: a background job's environment has no PYTHONPATH to find the package by
        return [sys.executable, "-I", os.path.abspath(__file__), "run", conf, chdir, "--", *remote_inner(self.vm, inner)]


def main(args: list[str]) -> None:
    if len(args) < 4 or args[0] != "run" or args[3] != "--":
        sys.exit("usage: vm.py run CONF CHDIR -- ARGV...")
    vm, chdir = json.loads(args[1]), args[2]
    argv = ssh_argv(vm) + [remote_command(vm, chdir, remote_inner(vm, args[4:]))]
    os.execvp(argv[0], argv)


if __name__ == "__main__":
    main(sys.argv[1:])
