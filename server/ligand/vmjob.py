"""One VM job's ssh half, and the single-process VmJob that tests the whole sequence (docs: ligand-design/vm-jobs.md).

Tool calls run in the WORKER (the session user), so everything ssh is the worker's: its key, the job's known_hosts and
the ssh master socket. The Hetzner token and the credential proxy (GitHub auth) stay in the SERVER (vmjobs.py). So a
job is split in two:
  server: create the VM → grant → `vm_attach` (worker) → … → `vm_detach` (worker) → revoke → delete (always).
  worker: attach(): wait for ssh (accept-new, once, into the job's own known_hosts) → the job's ssh master with a
          reverse forward to the proxy → push the ligand package to /opt/ligand → write /run/ligand.env (0600, over
          stdin) → clone through the proxy and switch to ligand/<job>.
          detach(): push the branch (the env file on the VM has the token) → close the master.
The grant's token crosses server → worker once, inside the executor request (a unix socket), and worker → VM on ssh's
stdin. It is never in an argv (`ps`), here or on the VM.

The worker's ssh key: ~/.cache/ligand/vm/id_ed25519 (made once, 0600); the server uploads its .pub to Hetzner. No
sandbox mounts it: $HOME is an empty tmpfs in bwrap and ~/.cache/ligand is never bound back (sandbox.bwrap_argv);
it is in sandbox.HIDE_HOME as well, so a `sandbox_ro_paths` entry that contains it is refused.

VmJob (create + grant + attach / detach + revoke + delete in one object) is what the fake-run tests drive.
"""
from __future__ import annotations

import glob
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import time

from . import tools as T
from . import vm as V

RPORT = 18080          # on the VM, 127.0.0.1 only: the far end of the reverse forward (a fresh VM has nothing there)
WS = "/root/ws"
ENV_FILE = "/run/ligand.env"   # tmpfs: gone with the VM's memory
VM_DIR = "~/.cache/ligand/vm"  # the worker user's: key, per-job known_hosts, master sockets
KEY_NAME = "id_ed25519"
EUR_HOUR = {"cx23": 0.0105, "cx33": 0.0163, "cx43": 0.0307, "cx53": 0.0568, "cpx11": 0.0105, "cax11": 0.0115,
            "ccx13": 0.0827, "ccx23": 0.1654, "ccx33": 0.2663, "ccx43": 0.5308}   # gross, Germany/Finland, Hetzner API 12-31
# what a job can ask for (config vm.server_types picks from these): vCPUs, GB RAM, GB disk
SIZES = {"cx23": (2, 4, 40), "cx33": (4, 8, 80), "cx43": (8, 16, 160), "cx53": (16, 32, 320),
         "ccx13": (2, 8, 80), "ccx23": (4, 16, 160), "ccx33": (8, 32, 240), "ccx43": (16, 64, 360)}
SSH_TRIES, SSH_WAIT = 60, 3.0   # a new VM answers ssh in ~20-60 s


def git_env(helper: str) -> dict:
    """git config by environment: the proxy's credential helper only (it reads $LIGAND_PROXY_TOKEN)."""
    return {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "",
            "GIT_CONFIG_KEY_1": "credential.helper", "GIT_CONFIG_VALUE_1": helper, "GIT_TERMINAL_PROMPT": "0"}


_git_env = git_env   # the old name


def root_for(repo: str, ws: str = WS) -> str:
    return f"{ws}/{repo.removesuffix('.git').rsplit('/', 1)[-1]}"


def branch_for(job: str) -> str:
    return f"ligand/{V._job_label(job)}"


def _dir(path: str) -> str:
    """A 0700 dir of the worker user's (made if missing), absolute."""
    path = os.path.abspath(os.path.expanduser(path))
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def ensure_key(base: str | None = None, run=subprocess.run, name: str = KEY_NAME, comment: str = "ligand-vm") -> tuple[str, str]:
    """(private key path, public key line): made once, without a passphrase, 0600."""
    d = _dir(base or VM_DIR)
    key = os.path.join(d, name)
    if not os.path.exists(key):
        run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", key], check=True,
            capture_output=True, timeout=30)
    os.chmod(key, 0o600)
    with open(key + ".pub") as f:
        return key, f.read().strip()


def ssh_run(vm: dict, command: str, env: dict | None = None, run=subprocess.run, check: bool = True,
            timeout: float = 600):
    """One shell script on the VM, over the job's master. The env (the proxy token among it) goes in on stdin, so it is
    never in an argv that `ps` shows, here or on the VM. vm["env_file"], once there, is sourced first (vm.remote_command)."""
    vm = {**vm, "env": {}}
    argv = V.ssh_argv(vm) + [V.remote_command(vm, "/", ["bash", "-s"])]
    script = "".join(f"export {k}={shlex.quote(str(v))}\n" for k, v in (env or {}).items()) + command + "\n"
    return run(argv, input=script, capture_output=True, text=True, check=check, timeout=timeout)


TS_KEY = "/run/ligand-ts.key"


def join_tailnet(vm: dict, tailnet: dict, run=subprocess.run, reauth: bool = False) -> str | None:
    """The VM joins Sylvia's tailnet as a tag:job node (01-01; the key is reusable, ephemeral, pre-approved and tagged, so
    the node gets only what tag:job may reach and leaves the tailnet when the VM is gone). The key goes in on stdin to a
    root-only file that `tailscale up` reads (`--auth-key=file:`), never an argv, and is removed right after. Best effort:
    a job without the tailnet still works, so this returns an error text instead of raising."""
    key, host = tailnet.get("key") or "", tailnet.get("hostname") or ""
    if not key or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", host):
        return "no key or a bad hostname"
    script = (f"umask 077; cat > {TS_KEY} <<'LIGAND_TS_KEY'\n{key}\nLIGAND_TS_KEY\n"
              "command -v tailscale >/dev/null || (command -v curl >/dev/null || (apt-get -qq update && apt-get -qq install -y curl >/dev/null); "
              "curl -fsSL https://tailscale.com/install.sh | sh >/tmp/tailscale-install.log 2>&1); "
              "systemctl enable --now tailscaled >/dev/null 2>&1; "
              f"tailscale up --auth-key=file:{TS_KEY} --hostname={host}{' --force-reauth' if reauth else ''} --timeout=90s; e=$?; "
              f"rm -f {TS_KEY}; exit $e")
    try:
        r = ssh_run(vm, script, run=run, check=False, timeout=400)
    except (OSError, subprocess.SubprocessError) as e:
        return f"tailscale: {e}"
    if r.returncode:
        err = (r.stderr if isinstance(r.stderr, str) else "") or ""
        return f"tailscale up failed (exit {r.returncode}): {err.strip()[-300:]}".replace(key, "[key]")
    return None


HOSTS_KEY = "id_hosts"   # the key job VMs log in to tailnet hosts with (vm.ssh_hosts): not the worker's own VM key
HOSTS_KEY_COMMENT = "ligand-job"
VM_HOSTS_KEY = "/root/.ssh/ligand_hosts"
HOSTS_BEGIN, HOSTS_END = "# ligand ssh_hosts begin", "# ligand ssh_hosts end"


def hosts_key(base: str | None = None, run=subprocess.run) -> tuple[str, str]:
    """(private key path, public line) of the one key every job VM uses for vm.ssh_hosts (01-01: the Spark's `jobs`
    user). Made once by the worker; its owner pastes the public line into that user's authorized_keys."""
    return ensure_key(base, run, name=HOSTS_KEY, comment=HOSTS_KEY_COMMENT)


def give_hosts(vm: dict, hosts: list, key_path: str, run=subprocess.run) -> str | None:
    """The VM gets the hosts key (over stdin, 0600) and a ~/.ssh/config block per host, so `ssh spark` works on it; with
    a pinned host_key, a known_hosts line too (else accept-new). Best effort: returns why not, or None."""
    try:
        with open(key_path) as f:
            priv = f.read()
    except OSError as e:
        return f"hosts key: {e}"
    conf, known = [HOSTS_BEGIN], []
    for h in hosts:
        conf += [f"Host {h['name']}", f"  HostName {h['host']}", f"  User {h['user']}", f"  IdentityFile {VM_HOSTS_KEY}",
                 "  IdentitiesOnly yes", "  UserKnownHostsFile /root/.ssh/known_hosts_ligand",
                 f"  StrictHostKeyChecking {'yes' if h.get('host_key') else 'accept-new'}"]
        if h.get("host_key"):
            known.append(f"{h['host']} {h['host_key']}")
    conf.append(HOSTS_END)
    block = "\n".join(conf)
    script = ("umask 077; mkdir -p /root/.ssh; "
              f"cat > {VM_HOSTS_KEY} <<'LIGAND_HOSTS_KEY'\n{priv.strip()}\nLIGAND_HOSTS_KEY\n"
              f"chmod 600 {VM_HOSTS_KEY}; touch /root/.ssh/config; "
              f"sed -i '/^{HOSTS_BEGIN}$/,/^{HOSTS_END}$/d' /root/.ssh/config; "
              f"cat >> /root/.ssh/config <<'LIGAND_HOSTS_CONF'\n{block}\nLIGAND_HOSTS_CONF\n"
              f"printf '%s\\n' {' '.join(shlex.quote(k) for k in known)} > /root/.ssh/known_hosts_ligand\n")
    try:
        r = ssh_run(vm, script, run=run, check=False, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return f"ssh hosts: {e}"
    if r.returncode:
        err = (r.stderr if isinstance(r.stderr, str) else "") or ""
        return f"ssh hosts failed (exit {r.returncode}): {err.strip()[-300:]}"
    return None


def _join(vm: dict, tailnet: dict, run, reauth: bool = False) -> None:
    """join_tailnet, then (joined, with vm.ssh_hosts) the hosts key and ssh config: vm["tailnet"], vm["ssh_hosts"]."""
    vm["tailnet"] = join_tailnet(vm, tailnet, run, reauth=reauth) or "joined"
    if vm["tailnet"] == "joined" and tailnet.get("hosts"):
        try:
            key, _ = hosts_key(run=run)
        except (OSError, subprocess.SubprocessError) as e:
            vm["ssh_hosts"] = f"hosts key: {e}"
            return
        vm["ssh_hosts"] = give_hosts(vm, tailnet["hosts"], key, run) or "ok: " + ", ".join(h["name"] for h in tailnet["hosts"])


def tailnet_host(job: str) -> str:
    """job-<...>: the VM's name on the tailnet (lowercase, [a-z0-9-], at most 63)."""
    return ("job-" + re.sub(r"[^a-z0-9-]", "-", job.lower().removeprefix("ses_")))[:63].rstrip("-")


def push_package(vm: dict, run=subprocess.run) -> None:
    """The worker's own ligand package to /opt/ligand on the VM (what VmRunner runs there), as a tar over the master."""
    from .sandbox import PKG_ROOT
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        t.add(os.path.join(PKG_ROOT, "ligand"), arcname="ligand",
              filter=lambda i: None if "__pycache__" in i.name else i)
    vm = {**vm, "env": {}}
    argv = V.ssh_argv(vm) + [f"rm -rf {V.REMOTE_PKG} && mkdir -p {V.REMOTE_PKG} && tar -C {V.REMOTE_PKG} -xzf -"]
    run(argv, input=buf.getvalue(), capture_output=True, check=True, timeout=120)


AGENTS_DIR = "/opt/agents"           # agy's binary on the VM (Claude Code installs itself to /root/.local/bin)
CLAUDE_BIN = "/root/.local/bin/claude"


def one_agent(sid: str, name: str, run_dir: str = "/run") -> str:
    """Shell lines before a VM agent's `exec`: end the session's previous agent process, then record this one (exec keeps
    the pid). Mica 12-31: a dropped ssh master ends the job's ssh here, but the remote process has no tty and runs on;
    the next turn's `--resume` then ran a second copy beside it."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", sid)[:80] or "s"
    p = f"{run_dir}/ligand-agent-{safe}.pid"
    return (f"o=$(cat {p} 2>/dev/null); if [ -n \"$o\" ] && grep -qa {shlex.quote(name)} /proc/$o/cmdline 2>/dev/null; "
            f"then kill $o; for _ in 1 2 3 4 5 6 7 8 9 10; do kill -0 $o 2>/dev/null || break; sleep 0.5; done; "
            f"kill -9 $o 2>/dev/null; fi; echo $$ > {p}\n")
AGY_BIN = AGENTS_DIR + "/antigravity"
AGY_HOME = "/run/agy"                # tmpfs, 0700: agy's login (three files), gone with the VM
AGY_AUTH = ("antigravity-oauth-token", "acp_token.json", "installation_id")   # what agy needs to log in (tried on a VM 12-31)
CLAUDE_INSTALL = "curl -fsSL https://claude.ai/install.sh | bash"


def agy_local(t3: str | None = None) -> tuple[str, str]:
    """(agy's binary, its signed-in provider dir) as T3 Code keeps them for the worker user (agy.Driver.command's rule:
    active.json's release; the provider dir whose oauth token is newest). FileNotFoundError if either is missing."""
    t3 = os.path.expanduser(t3 or os.environ.get("T3CODE_HOME") or "~/.t3")
    binp = None
    for plat in sorted(glob.glob(os.path.join(t3, "tools", "antigravity-acp", "*"))):
        try:
            with open(os.path.join(plat, "active.json")) as f:
                rel = json.load(f).get("releaseId") or ""
        except (OSError, ValueError):
            continue
        cand = os.path.join(plat, "versions", os.path.basename(rel), "antigravity")
        if rel and os.access(cand, os.X_OK):
            binp = cand
            break
    best, best_t = None, -1.0
    for d in glob.glob(os.path.join(t3, "userdata", "providers", "antigravity", "*", "antigravity-acp")):
        tok = os.path.join(d, AGY_AUTH[0])
        if os.path.isfile(tok) and os.path.getmtime(tok) > best_t:
            best, best_t = d, os.path.getmtime(tok)
    if not binp or not best:
        raise FileNotFoundError("Antigravity isn't installed and signed in for the ligand worker user (T3 Code's ~/.t3)")
    return binp, best


def install_agents(vm: dict, agents: list, run=subprocess.run, agy: tuple[str, str] | None = None) -> None:
    """Claude Code (its installer) and/or agy (binary + login copied from the worker) on the VM, for a cc / agy session
    whose own tools then run there (docs/backends.md, "On a VM"). Claude Code's login is CLAUDE_CODE_OAUTH_TOKEN in the
    env file: a long-lived setup-token, never tin's ~/.claude (its refresh tokens rotate, so a copy would break tin's)."""
    if "claude-code" in agents:
        ssh_run(vm, f"command -v curl >/dev/null || (apt-get -qq update && apt-get -qq install -y curl >/dev/null); "
                    f"({CLAUDE_INSTALL}) >/tmp/claude-install.log 2>&1 && {CLAUDE_BIN} --version", run=run, timeout=600)
    if "agy" in agents:
        binp, auth = agy or agy_local()
        for src, names, dest, mode in ((os.path.dirname(binp), [os.path.basename(binp)], AGENTS_DIR, "755"),
                                       (os.path.dirname(auth), [os.path.join(os.path.basename(auth), n) for n in AGY_AUTH
                                                                if os.path.exists(os.path.join(auth, n))], AGY_HOME, "700")):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=1) as t:
                for n in names:
                    t.add(os.path.join(src, n), arcname=n)
            argv = V.ssh_argv({**vm, "env": {}}) + [f"mkdir -p -m {mode} {dest} && tar -C {dest} -xzf - --no-same-owner"]
            run(argv, input=buf.getvalue(), capture_output=True, check=True, timeout=600)


def _connect(vm: dict, lport: int, rport: int, run, sleep, cancelled, tries: int, new_host: bool) -> None:
    """Wait for the VM's ssh, open the job's master with the reverse forward to the proxy, put ligand on it."""
    bare = V.ssh_argv({k: v for k, v in vm.items() if k != "control"})   # no master yet
    target = bare[-2]
    first = ([("StrictHostKeyChecking=accept-new" if a == "StrictHostKeyChecking=yes" else a) for a in bare[:-2]]
             if new_host else bare[:-2])   # a new VM: its host key is new, and is kept for every later call
    for _ in range(tries):
        if cancelled():
            raise RuntimeError("cancelled while waiting for the VM's ssh")
        if run(first + ["-o", "ConnectTimeout=5", target, "--", "true"], capture_output=True, timeout=30).returncode == 0:
            break
        sleep(SSH_WAIT)
    else:
        raise RuntimeError("the VM never answered ssh")
    # the master: carries every later call and the reverse forward to the proxy for the job's lifetime. ControlPersist=yes:
    # with ssh_argv's 600 s an idle master (no call for 10 min) would exit and take the forward with it; a later call's
    # ControlMaster=auto would then make a new master without one. ssh keeps the first value of an option: replaced here.
    if not new_host:   # Mica 12-31: a worker killed without `-O exit` leaves the VM's old sshd child holding the forward's
        # port until keepalive gives up; ExitOnForwardFailure would then fail the new master. Evict it first.
        run(first + [target, "--", f"pids=$(ss -Htlnp 'sport = :{int(rport)}' | grep -o 'pid=[0-9]*' | cut -d= -f2); "
                     f"[ -n \"$pids\" ] && kill $pids && sleep 1; true"], capture_output=True, timeout=30)
    swap = {"ControlMaster=auto": "ControlMaster=yes", "ControlPersist=600": "ControlPersist=yes"}
    master = [swap.get(a, a) for a in V.ssh_argv(vm)[:-2]] + [
        "-o", "ExitOnForwardFailure=yes", "-f", "-N", "-R", f"127.0.0.1:{int(rport)}:127.0.0.1:{int(lport)}", target]
    run(master, check=True, capture_output=True, timeout=60)
    push_package(vm, run)


def _write_env(vm: dict, env: dict, run) -> None:
    """For tool calls: the env in a 0600 file on the VM's tmpfs (vm.remote_command sources it), not in any argv."""
    ssh_run(vm, f"umask 077 && cat > {ENV_FILE} <<'LIGAND_ENV'\n" +
            "".join(f"{k}={shlex.quote(str(v))}\n" for k, v in env.items()) + "LIGAND_ENV", run=run)


def reattach(vm: dict, *, lport: int, env: dict, rport: int = RPORT, run=subprocess.run, sleep=time.sleep,
             tries: int = SSH_TRIES, agents: list | None = None) -> dict:
    """Worker side, after the VM rebooted (vm.resize): the old master is dead and /run was emptied. Close the old
    master, connect again (same host key: same VM), write the env again, put the agents' logins back. Disk survives:
    the checkout, its branch and commits, installed agents and Claude Code's own session files."""
    argv = V.ssh_argv(vm)
    run(argv[:-2] + ["-O", "exit", argv[-2]], capture_output=True, timeout=15)   # gone already is fine
    _connect(vm, lport, rport, run, sleep, lambda: False, tries, new_host=False)
    push_package(vm, run)   # after a ligand upgrade the VM runs the new worker code too (job_read's long lines, 12-31)
    _write_env(vm, env, run)
    if agents:
        install_agents(vm, agents, run)
    return vm


def attach(host: str, job: str, *, lport: int, repo_url: str, branch: str, root: str, env: dict, key: str,
           base: str | None = None, rport: int = RPORT, run=subprocess.run, sleep=time.sleep, cancelled=lambda: False,
           tries: int = SSH_TRIES, agents: list | None = None, tailnet: dict | None = None) -> dict:
    """Worker side, after the server made the VM and the grant: everything up to a VM that tool calls can use. Returns
    the `vm` dict for the sandbox spec (vm.VmRunner): paths only, no secrets. Raises on failure (the server deletes the VM).
    env: the grant's vm_env + git_env, written to the VM's env file and used for the clone; never put in an argv."""
    base = base or VM_DIR
    jd = _dir(os.path.join(base, V._job_label(job)))
    kh = os.path.join(jd, "known_hosts")
    if os.path.exists(kh):    # a job id is used once; a stale file would hold another VM's key for this address
        os.unlink(kh)
    # the socket path: short (sun_path is 108 bytes, ssh adds ~17 while making it), one per VM address
    vm = {"host": host, "key": key, "known_hosts": kh, "control": os.path.join(_dir(base), "c-%C"), "python": "python3"}
    _connect(vm, lport, rport, run, sleep, cancelled, tries, new_host=True)
    _write_env(vm, env, run)
    ssh_run(vm, "command -v git >/dev/null || (apt-get -qq update && apt-get -qq install -y git >/dev/null); "
                f"mkdir -p {shlex.quote(os.path.dirname(root))} && git clone -q {shlex.quote(repo_url)} {shlex.quote(root)} && "
                f"git -C {shlex.quote(root)} switch -q -c {shlex.quote(branch)} && "
                # a fresh VM has no git identity, so a plain `git commit` failed (VM test 3, 12-31; Mica's review)
                "git config --global user.name ligand && git config --global user.email ligand@intentiondense.net",
                env=env, run=run)
    vm["env_file"] = ENV_FILE
    if agents:
        install_agents(vm, agents, run)
    if tailnet:
        _join(vm, tailnet, run)
    return vm


def restore(host: str, job: str, *, lport: int, env: dict, key: str, base: str | None = None, rport: int = RPORT,
            run=subprocess.run, sleep=time.sleep, cancelled=lambda: False, tries: int = SSH_TRIES,
            agents: list | None = None, tailnet: dict | None = None) -> dict:
    """Worker side, a sleeping job woken: a new VM made from its snapshot (new address, same disk: the checkout, its
    commits and uncommitted work, whatever was installed). Like attach, without the clone. Returns the `vm` dict."""
    base = base or VM_DIR
    jd = _dir(os.path.join(base, V._job_label(job)))
    kh = os.path.join(jd, "known_hosts")
    if os.path.exists(kh):    # the old address's entry: the snapshot keeps the host key, but the address is new
        os.unlink(kh)
    vm = {"host": host, "key": key, "known_hosts": kh, "control": os.path.join(_dir(base), "c-%C"), "python": "python3"}
    _connect(vm, lport, rport, run, sleep, cancelled, tries, new_host=True)
    _write_env(vm, env, run)
    vm["env_file"] = ENV_FILE
    if agents:
        install_agents(vm, agents, run)
    if tailnet:   # the snapshot's node was ephemeral and is gone: a new login
        _join(vm, tailnet, run, reauth=True)
    return vm


def detach(vm: dict, root: str, branch: str, push: bool = True, run=subprocess.run) -> dict:
    """Worker side, before the server revokes and deletes: push the job's branch through the proxy (the VM's env file
    has what git needs), then close the master and forget the VM's host key. {"pushed": bool, "error"?: str}."""
    out = {"pushed": False}
    try:
        if push and vm.get("host"):
            # commits only, as the agent made them: an automatic commit of everything could take in a node_modules and
            # go over the proxy's size cap, and then not even the commits would arrive. What wasn't committed is counted.
            r = ssh_run(vm, f"cd {shlex.quote(root)} && git push -q origin HEAD:refs/heads/{shlex.quote(branch)}; "
                            "e=$?; echo \"uncommitted=$(git status --porcelain | wc -l)\"; exit $e",
                        run=run, check=False, timeout=600)
            out["pushed"] = r.returncode == 0
            got = (r.stdout or "") if isinstance(r.stdout, str) else ""
            if "uncommitted=" in got:
                n = got.rsplit("uncommitted=", 1)[1].split()[0]
                out["uncommitted"] = int(n) if n.isdigit() else None
            if r.returncode:
                out["error"] = ((r.stderr or "") if isinstance(r.stderr, str) else "").strip()[-500:] or \
                    f"git push failed (exit {r.returncode})"
    finally:
        if vm.get("host") and vm.get("tailnet") == "joined":   # off the tailnet now, not when the ephemeral node times out
            try:
                ssh_run(vm, "tailscale logout >/dev/null 2>&1; true", run=run, check=False, timeout=30)
            except (OSError, subprocess.SubprocessError):
                pass
        if vm.get("control"):
            a = V.ssh_argv(vm)
            run(a[:-2] + ["-O", "exit", a[-2]], capture_output=True, timeout=30)
        kh = vm.get("known_hosts")
        if kh and os.path.basename(kh) == "known_hosts":
            shutil.rmtree(os.path.dirname(kh), ignore_errors=True)
    return out


# ---- the worker's internal tools (tools.INTERNAL: the server calls them, the model never sees them) ------------------
def vm_key(ctx: T.Ctx, hosts: bool = False) -> T.ToolResult:
    """{"public": "ssh-ed25519 AAAA… ligand-vm"}: the worker user's VM key, made on first use. hosts=True: the job VMs'
    key for vm.ssh_hosts instead."""
    try:
        _, pub = hosts_key() if hosts else ensure_key()
    except (OSError, subprocess.SubprocessError) as e:
        return T.ToolResult(False, f"couldn't make the ssh key: {e}", "error")
    return T.ToolResult(True, json.dumps({"public": pub}), "ok")


def vm_attach(ctx: T.Ctx, host: str, job: str, lport: int, repo_url: str, branch: str, root: str, env: dict,
              rport: int = RPORT, agents: list | None = None, tailnet: dict | None = None) -> T.ToolResult:
    """attach() as the session user; the answer is the `vm` dict for the placement (no secrets)."""
    try:
        key, _ = ensure_key()
        vm = attach(host, job, lport=lport, repo_url=repo_url, branch=branch, root=root, env=env, key=key, rport=rport,
                    cancelled=ctx.cancelled, agents=agents, tailnet=tailnet)
    except subprocess.CalledProcessError as e:
        err = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        return T.ToolResult(False, f"VM setup failed (exit {e.returncode}): {err.strip()[-500:] or 'no output'}", "error")
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        return T.ToolResult(False, f"VM setup failed: {e}", "error")
    return T.ToolResult(True, json.dumps(vm), "ok")


def vm_detach(ctx: T.Ctx, vm: dict, root: str, branch: str, push: bool = True) -> T.ToolResult:
    try:
        return T.ToolResult(True, json.dumps(detach(vm, root, branch, push)), "ok")
    except (OSError, subprocess.SubprocessError) as e:
        return T.ToolResult(False, f"VM detach failed: {e}", "error")


def vm_reattach(ctx: T.Ctx, vm: dict, lport: int, env: dict, rport: int = RPORT, agents: list | None = None) -> T.ToolResult:
    """reattach() as the session user, after a resize; the answer is the same `vm` dict."""
    try:
        return T.ToolResult(True, json.dumps(reattach(vm, lport=lport, env=env, rport=rport, agents=agents)), "ok")
    except subprocess.CalledProcessError as e:
        err = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        return T.ToolResult(False, f"VM reconnect failed (exit {e.returncode}): {err.strip()[-500:] or 'no output'}", "error")
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        return T.ToolResult(False, f"VM reconnect failed: {e}", "error")


def vm_restore(ctx: T.Ctx, host: str, job: str, lport: int, env: dict, rport: int = RPORT,
               agents: list | None = None, tailnet: dict | None = None) -> T.ToolResult:
    """restore() as the session user; the answer is the new `vm` dict."""
    try:
        key, _ = ensure_key()
        vm = restore(host, job, lport=lport, env=env, key=key, rport=rport, cancelled=ctx.cancelled, agents=agents,
                     tailnet=tailnet)
    except subprocess.CalledProcessError as e:
        err = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        return T.ToolResult(False, f"VM wake failed (exit {e.returncode}): {err.strip()[-500:] or 'no output'}", "error")
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        return T.ToolResult(False, f"VM wake failed: {e}", "error")
    return T.ToolResult(True, json.dumps(vm), "ok")


def vm_add_agents(ctx: T.Ctx, vm: dict, agents: list, env: dict) -> T.ToolResult:
    """Another agent on a running job's VM (a peer of another backend): installed, and its login added to the env file
    (appended: the proxy token and the coordinator's login stay)."""
    try:
        install_agents(vm, agents)
        if env:
            ssh_run(vm, f"umask 077 && cat >> {ENV_FILE} <<'LIGAND_ENV'\n" +
                    "".join(f"{k}={shlex.quote(str(v))}\n" for k, v in env.items()) + "LIGAND_ENV")
        return T.ToolResult(True, "installed " + ", ".join(agents), "ok")
    except (OSError, subprocess.SubprocessError, RuntimeError) as e:
        return T.ToolResult(False, f"couldn't install {', '.join(agents)} on the VM: {e}", "error")


def vm_check(ctx: T.Ctx, vm: dict) -> T.ToolResult:
    """Is the job's ssh master (and with it the tunnel back to ligand) alive? A restart of the worker kills it while the
    server still holds the grant (Sylvia 12-31, after a switch: "can't reach ligand's Pewter MCP bridge")."""
    argv = V.ssh_argv(vm)
    try:
        r = subprocess.run(argv[:-2] + ["-O", "check", argv[-2]], capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as e:
        return T.ToolResult(False, f"check failed: {e}", "error")
    return T.ToolResult(r.returncode == 0, "alive" if r.returncode == 0 else "no master", "ok")


def vm_load(ctx: T.Ctx, vm: dict) -> T.ToolResult:
    """The VM's 1-minute load average: before an idle VM is put to sleep (Sylvia 12-31: a render left running in the
    background after the turn must not be cut)."""
    try:
        r = ssh_run(vm, "cut -d' ' -f1 /proc/loadavg", check=False, timeout=30)
        return T.ToolResult(r.returncode == 0, (r.stdout or r.stderr or "").strip()[:200], "ok")
    except (OSError, subprocess.SubprocessError) as e:
        return T.ToolResult(False, f"load failed: {e}", "error")


T.INTERNAL.update(vm_key=vm_key, vm_attach=vm_attach, vm_detach=vm_detach, vm_reattach=vm_reattach, vm_restore=vm_restore,
                  vm_check=vm_check, vm_load=vm_load, vm_add_agents=vm_add_agents)


class VmJob:
    """The whole job in one process (create → grant → attach / detach → revoke → delete): the sequence, fake-tested.
    In ligand the halves run in different processes (vmjobs.VmJobs + the tools above)."""

    def __init__(self, job: str, repo: str, *, api, proxy, key_name: str, key_path: str, cache: str,
                 hours: float, image: str = "debian-13", server_type: str = "cx23", run=subprocess.run,
                 sleep=time.sleep, log=lambda state, **kw: None):
        self.job, self.repo, self.api, self.proxy = job, repo, api, proxy
        self.key_name, self.key_path, self.cache, self.hours = key_name, key_path, cache, hours
        self.image, self.server_type, self.run, self.sleep, self.log = image, server_type, run, sleep, log
        self.branch = branch_for(job)
        self.server = self.grant = None
        self.vm: dict = {}

    @property
    def root(self) -> str:
        return root_for(self.repo)

    def start(self) -> dict:
        self.log("creating", server_type=self.server_type, branch=self.branch)
        self.server = V.create(self.api, self.job, self.key_name, self.image, self.hours, server_type=self.server_type)
        self.t0 = time.time()
        self.grant = self.proxy.grant(self.repo, branch_prefix=f"refs/heads/{self.branch}", ttl_s=self.hours * 3600,
                                      rport=RPORT)
        env = {**self.grant.vm_env(), **git_env(self.grant.git_credential_helper())}
        self.vm = attach(self.server["host"], self.job, lport=self.proxy.port, repo_url=self.grant.remote_url(),
                         branch=self.branch, root=self.root, env=env, key=self.key_path, base=self.cache,
                         run=self.run, sleep=self.sleep)
        self.log("running", host=self.server["host"])
        return dict(self.vm)

    def finish(self, push: bool = True) -> None:
        try:
            if push and self.grant and self.vm.get("env_file"):
                self.log("pushing")
            detach(self.vm, self.root, self.branch, push=bool(push and self.vm.get("env_file")), run=self.run)
        finally:
            if self.grant:
                self.proxy.revoke(self.grant.token)
            if self.server:
                V.delete(self.api, self.server["id"])
            self.log("deleted", cost_eur=self.cost())

    def cost(self) -> float:
        """What Hetzner charges for this VM so far: every started hour (an empty job costs one)."""
        return cost(self.server_type, self.t0) if self.server else 0.0


def cost(server_type: str, t0: float, now: float | None = None) -> float:
    per = EUR_HOUR.get(server_type, 0.0105)
    return round(max(1, -(-((now or time.time()) - t0) // 3600)) * per, 4)
