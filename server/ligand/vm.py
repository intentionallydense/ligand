"""VM jobs: a session whose tools run on a throwaway VM instead of in bwrap on the worker (docs: ligand-design/vm-jobs.md).

The agent loop, transcript and API keys stay on the worker. Only tool execution moves: the VM runs the same
`python -m ligand.sandbox` (one JSON request line in, EOF = cancel, one JSON result line out), reached over ssh.
The VM holds no credentials of ours: git and API traffic go through the credential proxy (LIGAND_PROXY_URL plus a
per-job capability token, the only secrets it is given, both scoped to the one job).

A session is a VM session when its sandbox spec carries `vm`: {host, user?, port?, key?, known_hosts?, control?, python?,
pkg?, ssh?, env?}. Image: debian-13 or later.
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
    if vm.get("control"):   # one ssh connection per job, reused by every call: ~1.5 s of handshake each otherwise
        a += ["-o", "ControlMaster=auto", "-o", f"ControlPath={vm['control']}", "-o", "ControlPersist=600"]
    return a + [f"{vm.get('user', 'root')}@{vm['host']}", "--"]


def remote_command(vm: dict, chdir: str, argv: list[str]) -> str:
    """One shell string for the VM: go to chdir, set the env, exec argv (each word quoted)."""
    env = [("PYTHONPATH", vm.get("pkg", REMOTE_PKG)), *BASE_ENV, *sorted((vm.get("env") or {}).items())]
    sets = " ".join(f"{k}={shlex.quote(str(v))}" for k, v in env)
    # secrets (the proxy token) live in a 0600 file on the VM, never in an argv: sourced here, before the exec
    src = f"set -a && . {shlex.quote(vm['env_file'])} && set +a && " if vm.get("env_file") else ""
    return f"{src}cd {shlex.quote(chdir)} && exec env {sets} {' '.join(shlex.quote(w) for w in argv)}"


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
    if args[:1] == ["reap"]:   # from its own timer: token from HCLOUD_TOKEN_FILE (never argv, never printed)
        with open(os.environ["HCLOUD_TOKEN_FILE"]) as f:
            print(json.dumps({"deleted": reap(Hetzner(f.read().strip()))}))
        return
    if len(args) < 4 or args[0] != "run" or args[3] != "--":
        sys.exit("usage: vm.py run CONF CHDIR -- ARGV... | vm.py reap")
    vm, chdir = json.loads(args[1]), args[2]
    argv = ssh_argv(vm) + [remote_command(vm, chdir, remote_inner(vm, args[4:]))]
    os.execvp(argv[0], argv)


# ---- lifecycle: Hetzner Cloud ------------------------------------------------------------------------------
# Every VM we make carries the label ligand=job, the job id and a deadline (unix seconds). The reaper deletes any labelled
# VM past its deadline or older than MAX_HOURS, whatever the worker thinks: it runs from its own timer, so a crashed
# worker or a lost job can't leave a box running. Caps (Sylvia's, see vm-jobs.md) are checked before every create.
import calendar as _calendar
import re as _re
import time as _time
import urllib.error
import urllib.request as _url

API = "https://api.hetzner.cloud/v1"
CAPS = {"max_running": None, "max_hours": None}   # none for now (Sylvia 12-30): she'll set them once she knows her usage
LABEL = "ligand=job"


class HetznerError(urllib.error.HTTPError):
    """A Hetzner API error with its own code and message (e.g. 412 resource_limit_exceeded). Still an HTTPError with
    `.code` = the HTTP status, so `except HTTPError: if e.code == 404` keeps working."""

    def __init__(self, status: int, hz_code: str, message: str):
        super().__init__(API, status, message or f"HTTP {status}", None, None)
        self.hz_code, self.message = hz_code, message

    def __str__(self) -> str:
        return f"Hetzner {self.code} {self.hz_code}: {self.message}" if self.hz_code else f"Hetzner HTTP {self.code}"


def _hz_error(e) -> tuple[str, str]:
    try:
        err = (json.loads(e.read(65536) or b"{}") or {}).get("error") or {}
        return str(err.get("code") or "")[:80], str(err.get("message") or "")[:300]
    except Exception:  # noqa: BLE001 - no body, or not JSON: the status alone
        return "", ""


class Hetzner:
    """The few calls we use. `call` is injectable (tests): (method, path, body|None) -> dict."""

    def __init__(self, token: str | None = None, call=None):
        self.token, self._call = token, call

    def call(self, method: str, path: str, body: dict | None = None) -> dict:
        if self._call:
            return self._call(method, path, body)
        req = _url.Request(API + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                           headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        try:
            with _url.urlopen(req, timeout=30) as r:
                raw = r.read()
        except _url.HTTPError as e:   # 12-31: "HTTP Error 412" alone hid Hetzner's reason (its error code and message)
            raise HetznerError(e.code, *_hz_error(e)) from None
        return json.loads(raw) if raw else {}

    def jobs(self) -> list[dict]:
        return self.call("GET", f"/servers?label_selector={LABEL.replace('=', '%3D')}&per_page=50").get("servers", [])


def _job_label(job: str) -> str:
    return _re.sub(r"[^A-Za-z0-9_.-]", "-", job)[:63]


# ligand needs Python >= 3.12 (debian-12 has 3.11: its f-strings fail to parse). cx22 is gone; cx23 is 2 vCPU / 4 GB.
def server_name(job: str) -> str:
    """A valid hostname (Hetzner refuses anything else: ses_... has an underscore): [a-z0-9-], at most 63."""
    return _re.sub(r"-+", "-", _re.sub(r"[^a-z0-9-]", "-", f"ligand-{job}".lower()))[:63].strip("-")


def create(api: Hetzner, job: str, ssh_key: str, image: str, hours: float, server_type: str = "cx23",
           location: str = "nbg1", caps: dict = CAPS, now=None) -> dict:
    """Make the job's VM, within the caps. Returns {id, host}; raises RuntimeError (nothing made) past a cap."""
    now = now or _time.time()
    if caps.get("max_hours") and hours > caps["max_hours"]:
        raise RuntimeError(f"a VM job may run at most {caps['max_hours']:g} h (asked {hours:g})")
    if caps.get("max_running") and len(api.jobs()) >= caps["max_running"]:
        raise RuntimeError(f"already {caps['max_running']} VM jobs running; this one waits")
    s = api.call("POST", "/servers", {
        "name": server_name(job), "server_type": server_type, "image": image,
        "location": location, "ssh_keys": [ssh_key], "start_after_create": True,
        "labels": {"ligand": "job", "job": _job_label(job), "deadline": str(int(now + hours * 3600))}})["server"]
    return {"id": s["id"], "host": (s.get("public_net") or {}).get("ipv4", {}).get("ip")}


def delete(api: Hetzner, server_id: int) -> None:
    api.call("DELETE", f"/servers/{int(server_id)}")


def _wait_action(api: Hetzner, action: dict, timeout: float, sleep=_time.sleep) -> None:
    """Until a Hetzner action is done; RuntimeError on error or timeout."""
    end = _time.monotonic() + timeout
    while True:
        a = api.call("GET", f"/actions/{int(action['id'])}")["action"] if action.get("status") == "running" else action
        if a.get("status") == "success":
            return
        if a.get("status") == "error":
            raise RuntimeError(f"Hetzner {a.get('command')}: {(a.get('error') or {}).get('message', 'failed')}")
        if _time.monotonic() > end:
            raise RuntimeError(f"Hetzner {a.get('command')} didn't finish in {timeout:g} s")
        action = a
        sleep(2)


def resize(api: Hetzner, server_id: int, server_type: str, sleep=_time.sleep) -> None:
    """Move a job's VM to another server type in place (Sylvia 12-31): shut down (power off after 60 s), change type
    with upgrade_disk false (so it can go back down later; the disk keeps its size), power on. Same id, IP and disk;
    everything in memory and on /run (tmpfs) is lost, so the caller attaches again (vmjobs.resize)."""
    sid = int(server_id)
    shutdown(api, sid, sleep)
    _wait_action(api, api.call("POST", f"/servers/{sid}/actions/change_type",
                               {"server_type": server_type, "upgrade_disk": False})["action"], 600, sleep)
    _wait_action(api, api.call("POST", f"/servers/{sid}/actions/poweron", {})["action"], 120, sleep)


def shutdown(api: Hetzner, server_id: int, sleep=_time.sleep) -> None:
    """Off: a clean shutdown, power off after 60 s."""
    sid = int(server_id)
    srv = api.call("GET", f"/servers/{sid}")["server"]
    if srv.get("status") != "off":
        try:
            _wait_action(api, api.call("POST", f"/servers/{sid}/actions/shutdown", {})["action"], 60, sleep)
            end = _time.monotonic() + 60
            while api.call("GET", f"/servers/{sid}")["server"].get("status") != "off":
                if _time.monotonic() > end:
                    raise RuntimeError("still running after a shutdown")
                sleep(2)
        except RuntimeError:
            _wait_action(api, api.call("POST", f"/servers/{sid}/actions/poweroff", {})["action"], 60, sleep)


def snapshot(api: Hetzner, server_id: int, job: str, sleep=_time.sleep) -> int:
    """A sleeping job's whole disk (Sylvia 12-31: "30 minutes inactivity reaps the session and also saves everything on
    disk"): shut down, snapshot, return the image id. Labelled so it can be found and cleaned up."""
    sid = int(server_id)
    shutdown(api, sid, sleep)
    r = api.call("POST", f"/servers/{sid}/actions/create_image",
                 {"type": "snapshot", "description": f"ligand {job} asleep",
                  "labels": {"ligand": "job-snapshot", "job": _job_label(job)}})
    _wait_action(api, r["action"], 1800, sleep)
    return int(r["image"]["id"])


def delete_image(api: Hetzner, image_id: int) -> None:
    api.call("DELETE", f"/images/{int(image_id)}")


def reap(api: Hetzner, caps: dict = CAPS, now=None) -> list[int]:
    """Delete every ligand job VM past its deadline or older than max_hours. Returns the ids deleted."""
    now, gone = now or _time.time(), []
    for s in api.jobs():
        labels = s.get("labels") or {}
        if labels.get("ligand") != "job":
            continue          # never anything we didn't make
        try:
            deadline = int(labels.get("deadline", 0))
        except ValueError:
            deadline = 0
        try:
            created = _calendar.timegm(_time.strptime(s["created"][:19], "%Y-%m-%dT%H:%M:%S"))   # Hetzner gives UTC
        except (KeyError, TypeError, ValueError):
            created = None
        too_old = bool(caps.get("max_hours")) and created is not None and now > created + caps["max_hours"] * 3600
        if not deadline or now > deadline or too_old:
            delete(api, s["id"])
            gone.append(s["id"])
    return gone


if __name__ == "__main__":
    main(sys.argv[1:])
