"""VM jobs, server side (docs/wire.md "VM jobs"; design: ligand-design/vm-jobs.md).

The server process holds what the session user must never read: the Hetzner token and the credential proxy with the
GitHub auth (cred_proxy.CredProxy, one per server, started at the first VM job). The worker does everything ssh
(vmjob.vm_attach / vm_detach, as the session user). One job:
  start:  the worker's .pub on Hetzner (once) → create the VM (labels + deadline) → grant (repo, refs/heads/ligand/<job>)
          → vm_attach → the placement. Any failure: revoke, delete, nothing stored.
  finish: vm_detach (push the branch, close the master) → revoke → delete. Delete always; `vm.py reap` (its own timer)
          deletes any VM past its deadline, so a lost finish costs at most the hours asked for.
No caps (Sylvia 12-30). Config `vm`: {hcloud_token_file, github_token_file, image?, server_type?, location?, hours?}.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
import re
import urllib.error
import urllib.request

from . import cred_proxy as CP
from . import vm as V
from . import vmjob as VJ
from .store import now
from .tools import Ctx

DEFAULTS = {"image": "debian-13", "server_type": "cx23", "location": "nbg1", "hours": 2.0, "idle_minutes": 30,
            "server_types": ["cx23", "cx33", "cx43", "cx53"]}   # what a job may pick (Sylvia 12-31: bigger boxes for Lean)
ATTACH_SECONDS = 600     # wait for ssh (≤ 3 min) + package + apt git + clone
DETACH_SECONDS = 600
VM_KEYS = ("host", "key", "known_hosts", "control", "env_file", "python", "tailnet", "ssh_hosts")   # tailnet: "joined" or why not   # what the placement keeps: no secrets
KEYS = ("hcloud_token_file", "github_token_file", "claude_token_file", "image", "server_type", "location", "hours",
        "proxy_port", "server_types", "idle_minutes", "repo_owner", "tailscale_key_file",
        "ssh_hosts")
AGENT_BACKENDS = ("claude-code", "agy")   # backends that run their own tools, on the VM (docs/backends.md, "On a VM")


REPO_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
REPOS_MAX = 5   # new repos per job (create_repo)


SSH_HOST_NAME = re.compile(r"[a-z][a-z0-9-]{0,30}")
SSH_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}")
SSH_USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
SSH_HOST_KEY = re.compile(r"(ssh-ed25519|ecdsa-sha2-nistp256|ssh-rsa) [A-Za-z0-9+/=]{20,1000}")


def check_ssh_hosts(hosts, tailnet: bool) -> None:
    """vm.ssh_hosts: [{name, host, user, host_key?}]: tailnet hosts a job VM may ssh to (`ssh <name>`), with the one
    ligand-made key (GET /api/vm/hosts-key). Needs vm.tailscale_key_file: the hosts are reached over the tailnet."""
    if not tailnet:
        raise ValueError("config vm.ssh_hosts needs vm.tailscale_key_file (the hosts are on the tailnet)")
    if not isinstance(hosts, list) or not 1 <= len(hosts) <= 8:
        raise ValueError("config vm.ssh_hosts must be a list of 1-8 {name, host, user, host_key?}")
    names = set()
    for h in hosts:
        if not isinstance(h, dict) or set(h) - {"name", "host", "user", "host_key"}:
            raise ValueError("config vm.ssh_hosts: each is {name, host, user, host_key?}")
        for k, rx in (("name", SSH_HOST_NAME), ("host", SSH_HOST), ("user", SSH_USER)):
            if not isinstance(h.get(k), str) or not rx.fullmatch(h[k]):
                raise ValueError(f"config vm.ssh_hosts: bad {k} {h.get(k)!r}")
        if "host_key" in h and not (isinstance(h["host_key"], str) and SSH_HOST_KEY.fullmatch(h["host_key"])):
            raise ValueError("config vm.ssh_hosts: host_key is 'ssh-ed25519 AAAA…' (type and key, no host)")
        if h["name"] in names:
            raise ValueError(f"config vm.ssh_hosts: {h['name']} twice")
        names.add(h["name"])


class VmError(Exception):
    pass


def check_config(conf) -> dict:
    """The `vm` config section, with defaults; ValueError says what is wrong."""
    if not isinstance(conf, dict):
        raise ValueError("config vm must be {hcloud_token_file, github_token_file, image?, server_type?, location?, hours?}")
    bad = set(conf) - set(KEYS)
    if bad:
        raise ValueError(f"config vm: unknown key(s) {', '.join(sorted(bad))}")
    for k in ("hcloud_token_file", "github_token_file"):
        if not isinstance(conf.get(k), str) or not conf[k].startswith("/"):
            raise ValueError(f"config vm.{k} must be an absolute path")
    if "tailscale_key_file" in conf and not (isinstance(conf["tailscale_key_file"], str) and conf["tailscale_key_file"].startswith("/")):
        raise ValueError("config vm.tailscale_key_file must be an absolute path (a tag:job auth key: reusable, ephemeral, pre-approved)")
    if "ssh_hosts" in conf:
        check_ssh_hosts(conf["ssh_hosts"], "tailscale_key_file" in conf)
    if "repo_owner" in conf and not (isinstance(conf["repo_owner"], str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", conf["repo_owner"])):
        raise ValueError("config vm.repo_owner must be a GitHub org name (where create_repo makes repos; default: the token's own account)")
    if "claude_token_file" in conf and not (isinstance(conf["claude_token_file"], str) and conf["claude_token_file"].startswith("/")):
        raise ValueError("config vm.claude_token_file must be an absolute path")
    out = {**DEFAULTS, **conf}
    if not isinstance(out["hours"], (int, float)) or isinstance(out["hours"], bool) or out["hours"] <= 0:
        raise ValueError("config vm.hours must be a positive number")
    im = out["idle_minutes"]
    if im is not None and (not isinstance(im, (int, float)) or isinstance(im, bool) or im <= 0):
        raise ValueError("config vm.idle_minutes must be a positive number, or null (never put a job to sleep)")
    types = out["server_types"]
    if not isinstance(types, list) or not types or any(t not in VJ.SIZES for t in types):
        raise ValueError(f"config vm.server_types must be a list of some of {', '.join(VJ.SIZES)}")
    if out["server_type"] not in types:
        out["server_types"] = [out["server_type"], *types]   # the default is always allowed
    return out


def sizes(conf: dict) -> list[dict]:
    """The server types a job may pick, for pickers: id, vCPUs, GB RAM, GB disk, EUR per hour."""
    return [{"id": t, "cpus": VJ.SIZES[t][0], "ram_gb": VJ.SIZES[t][1], "disk_gb": VJ.SIZES[t][2],
             "eur_hour": VJ.EUR_HOUR.get(t), **({"default": True} if t == conf["server_type"] else {})}
            for t in conf["server_types"] if t in VJ.SIZES]


def status(pl: dict, finished: dict | None = None) -> dict:
    """The workspace_status of a VM session: nothing to diff or merge here, the work is a branch on GitHub."""
    branch = pl.get("branch")
    where = f"the work is on branch {branch} of {pl.get('github')}"
    st = {"state": "active", "workspace": "vm", "branch": branch, "base_rev": None, "target_branch": None,
          "pending": False, "mergeable": False, "fingerprint": None, "files": 0,
          "merge_blocker": where + (" (pushed when the VM job finishes)" if not finished else ""),
          "merge_blocker_code": "vm"}
    if finished:
        st.update({"state": "discarded", "discarded_at": now(), "discarded_by": finished.get("by"),
                   "pushed": finished.get("pushed"), "push_error": finished.get("error"),
                   "uncommitted": finished.get("uncommitted"), "cleanup_error": finished.get("delete_error")})
    return st


def refusal(pl: dict) -> dict:
    """409 body for diff / merge / switching off a VM session."""
    return {"error": f"this session works on a VM: its work is on branch {pl.get('branch')} of {pl.get('github')}, "
                     "pushed when the VM job finishes (POST /vm/finish, archive or discard); there is nothing to "
                     "diff or merge here", "reason": "vm", "branch": pl.get("branch"), "github": pl.get("github")}


def is_vm(s: dict | None) -> bool:
    pl = (s or {}).get("placement") or {}
    return pl.get("kind") == "sandbox" and pl.get("workspace") == "vm"


BUSY_LOAD = 0.5   # 1-min load: a VM above it isn't idle, whatever its turns say
HEAL_RETRY_S = 300   # a VM a turn couldn't connect to is tried again after this, not before every turn


class VmJobs:
    """One per server (runner.vmjobs). api / proxy injectable (tests)."""

    def __init__(self, runner, conf: dict, api: V.Hetzner | None = None, proxy: CP.CredProxy | None = None):
        self.runner, self.conf = runner, check_config(conf)
        self._api, self._proxy = api, proxy
        if self._proxy is not None and self._proxy.mcp_handler is None:
            self._proxy.mcp_handler = self._mcp_call
        self.lock = threading.Lock()
        self._key_lock = threading.Lock()
        self._repo_lock = threading.Lock()   # create_repo: one at a time, so the per-job count holds
        self.grants: dict[str, str] = {}      # session -> grant id (in memory: a restarted server has no grants)
        self.finishing: set[str] = set()
        self._heal_locks: dict[str, threading.Lock] = {}
        self._agent_locks: dict[str, threading.Lock] = {}   # coordinator -> add_agent: one install on its VM at a time
        self._heal_tried: dict[str, float] = {}   # coordinator -> when a turn last tried to connect (monotonic)
        self.last_active: dict[str, float] = {}   # coordinator -> when a crew turn last started or ran (monotonic)
        self._idle_thread = None
        self.key_name: str | None = None
        self.ws = VJ.WS

    # ---- what only the server holds ------------------------------------------------------------------------------
    @property
    def api(self) -> V.Hetzner:
        if self._api is None:
            with open(self.conf["hcloud_token_file"]) as f:
                self._api = V.Hetzner(f.read().strip())
        return self._api

    def _mcp_call(self, headers, body: bytes) -> tuple[int, dict]:
        mcp = getattr(self.runner, "pewter_mcp", None)
        if mcp is None:
            return 404, {"ok": False, "error": "Pewter isn't set up on this ligand"}
        return mcp.handle_call(headers, body)

    def proxy(self) -> CP.CredProxy:
        with self.lock:
            if self._proxy is None:
                self._proxy = CP.CredProxy(key_spec="file:" + self.conf["github_token_file"],
                                           port=int(self.conf.get("proxy_port") or 0),
                                           mcp_handler=self._mcp_call)
            elif self._proxy.mcp_handler is None:
                self._proxy.mcp_handler = self._mcp_call
            return self._proxy.start()

    def _key(self) -> str:
        """The Hetzner name of the worker's ssh key, uploaded if it isn't there."""
        r = self.runner.executor("vm_key", {}, Ctx(cwd="/", timeout=60))
        if not r.ok:
            raise VmError(r.text)
        pub = json.loads(r.text)["public"]
        words = pub.split()[:2]
        with self._key_lock:   # two VM sessions starting at once must not both upload (Hetzner says 409)
            return self._key_locked(pub, words)

    def _key_locked(self, pub: str, words: list) -> str:
        if self.key_name and self.key_name.endswith(hashlib.sha256(" ".join(words).encode()).hexdigest()[:12]):
            return self.key_name
        for k in self.api.call("GET", "/ssh_keys?per_page=50").get("ssh_keys", []):
            if (k.get("public_key") or "").split()[:2] == words:
                self.key_name = k["name"]
                return k["name"]
        name = "ligand-worker-" + hashlib.sha256(" ".join(words).encode()).hexdigest()[:12]
        self.api.call("POST", "/ssh_keys", {"name": name, "public_key": pub, "labels": {"ligand": "worker"}})
        self.key_name = name
        return name

    # ---- start ---------------------------------------------------------------------------------------------------
    @staticmethod
    def vm_agents(pl: dict) -> list:
        """Every agent installed on the job's VM: the coordinator's, and any a peer of another backend brought (add_agent)."""
        return [a for a in dict.fromkeys([pl.get("agent") or "native", *(pl.get("agents_extra") or [])]) if a in AGENT_BACKENDS]

    def agents_env(self, agents: list) -> dict:
        out = {}
        for a in agents:
            out.update(self.agent_env(a))
        return out

    def add_agent(self, sid: str, backend: str) -> str | None:
        """Put another agent on a job's VM, for a peer of that backend (Sylvia 12-31: mixed-lineage crews). None, or why not.
        Recorded in the coordinator's placement so a reattach or wake installs and logs it in again."""
        if backend not in AGENT_BACKENDS:
            return None
        with self.lock:
            lk = self._agent_locks.setdefault(sid, threading.Lock())
        with lk:   # two spawn_peer calls of one reply must not both install it (two installers on one VM), nor both record it
            s = self.runner.store.session(sid) or {}
            pl = s.get("placement") or {}
            if backend in self.vm_agents(pl):
                return None
            try:
                env = self.agent_env(backend)
            except VmError as e:
                return str(e)
            rr = self.runner.executor("vm_add_agents", {"vm": pl["vm"], "agents": [backend], "env": env}, Ctx(cwd="/", timeout=ATTACH_SECONDS))
            if not rr.ok:
                return rr.text[:300]
            self._placement(sid, lambda cur: {**cur, "agents_extra": list(dict.fromkeys([*(cur.get("agents_extra") or []), backend]))})
            return None

    def _placement(self, sid: str, change, actor: str | None = None) -> dict:
        """Store change(the session's placement as it is now), read and written in one step. What a slow step (an install,
        a snapshot, a resize: minutes) read before it began may be stale by its end: writing that back would drop what
        another thread put there meanwhile (create_repo's `repos`, add_agent's `agents_extra`)."""
        st = self.runner.store
        with st.lock:
            cur = (st.session(sid) or {}).get("placement") or {}
            return st.update_session(sid, {"placement": change(cur)}, actor=actor)

    def agent_env(self, backend: str) -> dict:
        """What a cc / agy session's VM needs in its env file. Claude Code: its setup-token (config vm.claude_token_file,
        read here, by the server: the worker never holds it) and IS_SANDBOX=1, without which it refuses bypass mode as root."""
        if backend != "claude-code":
            return {}
        path = self.conf.get("claude_token_file")
        if not path:
            raise VmError("Claude Code on a VM needs a long-lived login: `claude setup-token`, in config vm.claude_token_file")
        try:
            with open(path) as f:
                tok = f.read().strip()
        except OSError as e:
            raise VmError(f"can't read vm.claude_token_file: {e}") from e
        if not tok:
            raise VmError("vm.claude_token_file is empty")
        return {"CLAUDE_CODE_OAUTH_TOKEN": tok, "IS_SANDBOX": "1"}

    def start(self, sid: str, repo: str, hours: float | None = None, backend: str = "native",
              server_type: str | None = None) -> dict:
        """Create, grant and attach; the session's placement. VmError / ValueError (bad repo, or a server type not in
        config vm.server_types) on failure, with nothing left behind (the VM is deleted, the grant revoked).
        backend cc / agy: that agent is installed on the VM too."""
        stype = server_type or self.conf["server_type"]
        if stype not in self.conf["server_types"]:
            raise ValueError(f"server type {stype!r} isn't allowed here (config vm.server_types: {', '.join(self.conf['server_types'])})")
        repo = CP.normalize_repo(repo)
        hours = float(hours or self.conf["hours"])
        branch, root = VJ.branch_for(sid), VJ.root_for(repo, self.ws)
        extra = self.agent_env(backend)      # before anything is made: a missing token costs nothing
        try:
            key = self._key()
            proxy = self.proxy()
        except (OSError, urllib.error.URLError, KeyError, ValueError) as e:   # token files, Hetzner, the proxy's port
            raise VmError(f"VM jobs can't start here: {e}") from e
        try:
            server = V.create(self.api, sid, key, self.conf["image"], hours, server_type=stype,
                              location=self.conf["location"])
        except (OSError, urllib.error.URLError, KeyError, RuntimeError) as e:
            raise VmError(f"couldn't create the VM: {e}") from e
        grant = None
        try:
            if not server.get("host"):
                raise VmError("Hetzner gave the new VM no IPv4 address")
            grant = proxy.grant(repo, branch_prefix=f"refs/heads/{branch}", ttl_s=hours * 3600, rport=VJ.RPORT)
            env = {**grant.vm_env(), **VJ.git_env(grant.git_credential_helper()), **extra}
            r = self.runner.executor("vm_attach", {"host": server["host"], "job": sid, "lport": proxy.port,
                                                   "repo_url": grant.remote_url(), "branch": branch, "root": root,
                                                   "env": env, "rport": VJ.RPORT, **self._tailnet(sid),
                                                   **({"agents": [backend]} if backend in AGENT_BACKENDS else {})},
                                     Ctx(cwd="/", timeout=ATTACH_SECONDS))
            if not r.ok:
                raise VmError(r.text)
            vm = json.loads(r.text)
        except BaseException:
            if grant:
                proxy.revoke(grant.id)
            self._delete(server["id"])
            raise
        with self.lock:
            self.grants[sid] = grant.id
        return {"kind": "sandbox", "workspace": "vm", "path": root, "root": root, "github": repo, "branch": branch,
                **({"agent": backend} if backend in AGENT_BACKENDS else {}),
                "vm": {k: vm[k] for k in VM_KEYS if k in vm},
                "server_id": server["id"], "server_type": stype, "hours": hours,
                "started": time.time()}

    def crew_ids(self, sid: str) -> list[str]:
        """The coordinator and every peer on its VM (docs/job-peers.md)."""
        return [sid] + [p["id"] for p in (self.runner.store.sessions() if hasattr(self.runner.store, "sessions") else ())
                        if (p.get("placement") or {}).get("peer_of") == sid]

    def _attach(self, sid: str, pl: dict):
        """Connect to a job's VM again: a fresh git grant (the old one revoked), the env file, the tunnel back to this
        server's proxy (git, Pewter MCP). After a resize, and after a restart of this server (reattach_all)."""
        r = self.runner
        backend = pl.get("agent") or "native"
        proxy = self.proxy()
        hours_left = max(0.25, float(pl.get("hours") or self.conf["hours"]) - (time.time() - (pl.get("started") or time.time())) / 3600)
        grant = proxy.grant(pl["github"], branch_prefix=f"refs/heads/{pl['branch']}", ttl_s=hours_left * 3600, rport=VJ.RPORT,
                            extra_repos=pl.get("repos") or ())   # repos it made (create_repo) stay pushable
        agents = self.vm_agents(pl)
        env = {**grant.vm_env(), **VJ.git_env(grant.git_credential_helper()), **self.agents_env(agents)}
        rr = r.executor("vm_reattach", {"vm": pl["vm"], "lport": proxy.port, "env": env, "rport": VJ.RPORT,
                                        **({"agents": agents} if agents else {})},
                        Ctx(cwd="/", timeout=ATTACH_SECONDS))
        with self.lock:
            gid = self.grants.pop(sid, None)
            if rr.ok:   # Mica 12-31: a failed reattach keeps no grant, so ensure_attached tries again (after HEAL_RETRY_S)
                self.grants[sid] = grant.id
        if gid:
            proxy.revoke(gid)
        if not rr.ok:
            proxy.revoke(grant.id)
        return rr

    def live_jobs(self) -> list[dict]:
        """Coordinator sessions whose VM is up (not peers: they share their coordinator's)."""
        out = []
        for s in (self.runner.store.sessions() if hasattr(self.runner.store, "sessions") else ()):
            pl = s.get("placement") or {}
            if is_vm(s) and not pl.get("peer_of") and pl.get("server_id") and (pl.get("vm") or {}).get("state") != "deleted" \
                    and s.get("id") not in self.finishing:
                out.append(s)
        return out

    def ensure_attached(self, sid: str) -> str | None:
        """Before a VM session's turn (Mica 12-31): a job with no grant in this process (restarted, or the startup
        reattach failed) is connected again first. Peers heal through their coordinator. Never raises; returns why a
        sleeping VM didn't wake (01-01: gecko's wakes failed in 1 s and only the owner's event log said why), else None."""
        s = self.runner.store.session(sid)
        if not is_vm(s):
            return None
        coord = (s.get("placement") or {}).get("peer_of") or sid
        self.last_active[coord] = time.monotonic()
        c = self.runner.store.session(coord)
        if ((c or {}).get("placement") or {}).get("vm", {}).get("state") == "sleeping":   # asleep: wake it first
            with self.lock:
                lk = self._heal_locks.setdefault(coord, threading.Lock())
            with lk:
                try:
                    self.wake(coord)
                except Exception as e:  # noqa: BLE001 - the turn goes ahead and says what it can't reach
                    why = f"{type(e).__name__}: {e}"[:300]
                    try:
                        self.runner.store.emit("vm.wake_failed", {"session": coord, "error": why})
                    except Exception:  # noqa: BLE001
                        pass
                    return f"the job's VM didn't wake: {why}"
            return None
        vm = (((c or {}).get("placement") or {}).get("vm") or {})
        if coord in self.grants and vm.get("host") and vm.get("control"):   # connected in this process: is the link still up? (a worker restart
            chk = self.runner.executor("vm_check", {"vm": vm}, Ctx(cwd="/", timeout=20))   # kills the master, not the grant)
            if not chk.ok and chk.text == "no master":
                with self.lock:
                    self.grants.pop(coord, None)
                    self._heal_tried.pop(coord, None)
        with self.lock:
            if coord in self.grants or coord in self.finishing \
                    or time.monotonic() - self._heal_tried.get(coord, -1e9) < HEAL_RETRY_S:   # an unreachable VM: not every turn
                return
            lk = self._heal_locks.setdefault(coord, threading.Lock())
        with lk:
            if coord in self.grants or time.monotonic() - self._heal_tried.get(coord, -1e9) < HEAL_RETRY_S:
                return
            self._heal_tried[coord] = time.monotonic()
            c = self.runner.store.session(coord)
            pl = (c or {}).get("placement") or {}
            if not pl.get("server_id") or (pl.get("vm") or {}).get("state") == "deleted":
                return
            try:
                rr = self._attach(coord, pl)
                res = "ok" if rr.ok else rr.text[:300]
            except Exception as e:  # noqa: BLE001 - the turn goes ahead and says what it can't reach
                res = f"{type(e).__name__}: {e}"[:300]
            try:
                self.runner.store.emit("vm.reattached", {"session": coord, "result": res, "before_turn": sid})
            except Exception:  # noqa: BLE001
                pass

    # ---- sleep and wake (Sylvia 12-31: "30 minutes inactivity reaps the session and also saves everything on disk") ----
    def sleep_job(self, sid: str, by: str | None = None) -> dict:
        """Push the branch (commits only), snapshot the whole disk, delete the VM. The placement keeps the image; the next
        turn wakes it (ensure_attached → wake). VmError says why not."""
        s = self.runner.store.session(sid)
        if not is_vm(s):
            raise VmError("this session doesn't work on a VM")
        pl = s["placement"]
        if pl.get("peer_of"):
            raise VmError(f"a peer shares its coordinator's VM: sleep {pl['peer_of']}")
        vm = pl.get("vm") or {}
        if vm.get("state") in ("deleted", "sleeping") or not pl.get("server_id"):
            return {"slept": False, "reason": f"the VM is {vm.get('state') or 'gone'} already"}
        crew, r = self.crew_ids(sid), self.runner
        with r.lock:
            if sid in self.finishing or any(c in r.held for c in crew) or any(c in r.active for c in crew):
                return {"slept": False, "reason": "busy"}
            for c in crew:
                r.held[c] = "sleeping"
        try:
            with self.lock:
                self.finishing.add(sid)
            for c in crew:
                b = (r.store.session(c) or {}).get("backend")
                drv = r.cc if b == "claude-code" else r.agy if b == "agy" else None
                if drv is not None:
                    drv.stop(c)
            out = {}
            if vm.get("host"):
                d = r.executor("vm_detach", {"vm": vm, "root": pl["root"], "branch": pl["branch"], "push": True},
                               Ctx(cwd="/", timeout=DETACH_SECONDS))
                out = json.loads(d.text) if d.ok else {"error": d.text[:500]}
            image = V.snapshot(self.api, pl["server_id"], sid)
            err = self._delete(pl["server_id"])
            with self.lock:
                gid = self.grants.pop(sid, None)
            if gid and self._proxy is not None:
                self._proxy.revoke(gid)
            t = time.time()
            spent = float(pl.get("cost_before_eur") or 0) + VJ.cost(pl.get("server_type") or "", pl.get("started") or t, t)
            self._placement(sid, lambda cur: {
                **cur, "server_id": None, "image_id": image, "cost_before_eur": round(spent, 4), "started": None,   # (Mica: finish while asleep counted the sleep)
                "vm": {k: v for k, v in vm.items() if k in VM_KEYS and k != "host"} | {"state": "sleeping", "slept_at": now(),
                                                                                       "pushed": out.get("pushed")}},
                actor=by)
            for hook in getattr(r, "vm_resize_hooks", ()):   # the #jobs card: "asleep"
                try:
                    hook(sid)
                except Exception:  # noqa: BLE001
                    pass
            return {"slept": True, "image_id": image, **out, **({"delete_error": err} if err else {})}
        finally:
            with self.lock:
                self.finishing.discard(sid)
            with r.lock:
                for c in crew:
                    r.held.pop(c, None)

    def wake(self, sid: str) -> dict:
        """A sleeping job's VM again, from its snapshot: same disk, new address. The snapshot is deleted once it's up."""
        s = self.runner.store.session(sid)
        pl = s["placement"]
        if (pl.get("vm") or {}).get("state") != "sleeping" or not pl.get("image_id"):
            return {"woken": False, "reason": "not asleep"}
        backend = pl.get("agent") or "native"
        stype = pl.get("server_type") or self.conf["server_type"]
        key, proxy = self._key(), self.proxy()
        server = V.create(self.api, sid, key, str(pl["image_id"]), float(self.conf["hours"]), server_type=stype,
                          location=self.conf["location"])
        grant = None
        try:
            if not server.get("host"):
                raise VmError("Hetzner gave the woken VM no IPv4 address")
            grant = proxy.grant(pl["github"], branch_prefix=f"refs/heads/{pl['branch']}",
                                ttl_s=float(self.conf["hours"]) * 3600, rport=VJ.RPORT, extra_repos=pl.get("repos") or ())
            agents = self.vm_agents(pl)
            env = {**grant.vm_env(), **VJ.git_env(grant.git_credential_helper()), **self.agents_env(agents)}
            rr = self.runner.executor("vm_restore", {"host": server["host"], "job": sid, "lport": proxy.port, "env": env, **self._tailnet(sid),
                                                     "rport": VJ.RPORT, **({"agents": agents} if agents else {})},
                                      Ctx(cwd="/", timeout=ATTACH_SECONDS))
            if not rr.ok:
                raise VmError(rr.text)
            vm = json.loads(rr.text)
        except BaseException:
            if grant:
                proxy.revoke(grant.id)
            self._delete(server["id"])
            raise
        with self.lock:
            self.grants[sid] = grant.id
        image = pl["image_id"]
        self._placement(sid, lambda cur: {
            **{k: v for k, v in cur.items() if k != "image_id"}, "server_id": server["id"], "started": time.time(),
            "vm": {k: vm[k] for k in VM_KEYS if k in vm} | {"state": "running"},
            "woken": [*(cur.get("woken") or []), now()][-20:]})
        try:
            V.delete_image(self.api, image)
        except Exception:  # noqa: BLE001 - a leftover snapshot costs ~1 ct/month; finish deletes what it knows of
            pass
        for hook in getattr(self.runner, "vm_resize_hooks", ()):
            try:
                hook(sid)
            except Exception:  # noqa: BLE001
                pass
        return {"woken": True, "server_id": server["id"]}

    def idle_check(self) -> list[str]:
        """Put every job whose crew hasn't run for idle_minutes to sleep. Returns the ids put to sleep."""
        mins = self.conf.get("idle_minutes")
        if not mins:
            return []
        out, r, t = [], self.runner, time.monotonic()
        for s in self.live_jobs():
            sid = s["id"]
            if any(c in r.active for c in self.crew_ids(sid)):
                self.last_active[sid] = t
                continue
            last = self.last_active.setdefault(sid, t)   # unknown (a restart): counts from now
            if t - last >= mins * 60 and self._vm_busy(s):   # something still runs on it in the background
                self.last_active[sid] = t
                continue
            if t - last >= mins * 60:
                try:
                    if self.sleep_job(sid, None).get("slept"):
                        out.append(sid)
                except Exception as e:  # noqa: BLE001 - try again next round
                    try:
                        r.store.emit("vm.sleep_failed", {"session": sid, "error": str(e)[:300]})
                    except Exception:  # noqa: BLE001
                        pass
        return out

    def _vm_busy(self, s: dict) -> bool:
        """1-min load above BUSY_LOAD: a background job (a render, a training run) the agent left going after its turn.
        Unreadable counts as not busy, so a broken VM still sleeps."""
        vm = ((s.get("placement") or {}).get("vm") or {})
        if not vm.get("host"):
            return False
        try:
            rr = self.runner.executor("vm_load", {"vm": vm}, Ctx(cwd="/", timeout=40))
            return bool(rr.ok) and float(rr.text.split()[0]) >= BUSY_LOAD
        except Exception:  # noqa: BLE001
            return False

    def start_idle_watch(self, every: float = 60.0) -> None:
        if self._idle_thread is not None or not self.conf.get("idle_minutes"):
            return

        def loop():
            said = None
            while not getattr(self.runner.store, "closing", threading.Event()).is_set():
                time.sleep(every)
                try:
                    self.idle_check()
                    said = None
                except Exception as e:  # noqa: BLE001 - the next round tries again; on the record, once for each
                    why = f"{type(e).__name__}: {e}"[:300]   # kind of trouble: while this fails no idle VM sleeps, and each costs
                    if why != said:
                        said = why
                        try:
                            self.runner.store.emit("vm.idle_check_failed", {"error": why})
                        except Exception:  # noqa: BLE001 - what broke the check (the database) can break this, too
                            pass
        self._idle_thread = threading.Thread(target=loop, name="vm-idle", daemon=True)
        self._idle_thread.start()

    def reattach_all(self) -> dict:
        """After this server restarts, its jobs' VMs lost the tunnel (the ssh master died with it) and their git grants
        (in memory): connect each one again, so cc/agy reach Pewter and can push (Sylvia 12-31: a switch cut a live job
        off with "can't reach ligand's Pewter MCP bridge"). Errors are logged per job, never raised."""
        out = {}
        for s in self.live_jobs():
            sid = s["id"]
            with self.lock:
                lk = self._heal_locks.setdefault(sid, threading.Lock())
            try:
                with lk:   # not beside a first turn's ensure_attached
                    rr = self._attach(sid, s["placement"])
                out[sid] = "ok" if rr.ok else rr.text[:300]
            except Exception as e:  # noqa: BLE001 - one job's failure must not stop the others
                out[sid] = f"{type(e).__name__}: {e}"[:300]
            try:
                self.runner.store.emit("vm.reattached", {"session": sid, "result": out[sid]})
            except Exception:  # noqa: BLE001
                pass
        return out

    def resize(self, sid: str, server_type: str, by: str | None = None, wait_s: float = 60.0) -> dict:
        """Move a job's VM to another size in place (Sylvia 12-31, "moving from one machine to another"): stop the crew's
        turns and agents, Hetzner shutdown → change_type (disk kept, so it can go down again) → power on, then connect
        again with a fresh git grant. Same VM, IP, checkout and commits; running processes and /run are lost, background
        jobs on the VM end. A coordinator's VM only (a peer shares it). VmError says why not."""
        s = self.runner.store.session(sid)
        if not is_vm(s):
            raise VmError("this session doesn't work on a VM")
        pl = s["placement"]
        if pl.get("peer_of"):
            raise VmError(f"a peer shares its coordinator's VM: resize {pl['peer_of']}")
        if (pl.get("vm") or {}).get("state") == "deleted" or not pl.get("server_id"):
            raise VmError("this job's VM is gone already")
        old = pl.get("server_type") or self.conf["server_type"]
        if server_type not in self.conf["server_types"]:
            raise VmError(f"server type {server_type!r} isn't allowed here ({', '.join(self.conf['server_types'])})")
        if server_type == old:
            return {"resized": False, "server_type": old, "reason": "already that size"}
        crew = self.crew_ids(sid)
        r = self.runner
        with r.lock:
            if sid in self.finishing or any(c in r.held for c in crew):
                raise VmError("this job is being finished or resized already")
            for c in crew:
                r.held[c] = "resized"          # no turn starts on the crew while the VM is down
        try:
            for c in crew:                     # stop what runs: a turn, Claude Code / agy (they resume on the next turn)
                r.interrupt(c)
            end = time.monotonic() + wait_s
            while any(c in r.active for c in crew) and time.monotonic() < end:
                time.sleep(0.5)
            for c in crew:
                b = (r.store.session(c) or {}).get("backend")
                drv = r.cc if b == "claude-code" else r.agy if b == "agy" else None
                if drv is not None:
                    drv.stop(c)
            try:
                V.resize(self.api, pl["server_id"], server_type)
                err = None
            except (OSError, urllib.error.URLError, KeyError, RuntimeError) as e:
                err = f"Hetzner resize failed: {e}"
                try:     # whatever size it has now, get it running again
                    V._wait_action(self.api, self.api.call("POST", f"/servers/{int(pl['server_id'])}/actions/poweron", {})["action"], 120)
                except Exception:  # noqa: BLE001 - it may be on already
                    pass
            now_type = server_type if err is None else old
            rr = self._attach(sid, pl)
            if not rr.ok:
                err = (err + "; " if err else "") + rr.text[:500]
            t = time.time()
            spent = float(pl.get("cost_before_eur") or 0) + VJ.cost(old, pl.get("started") or t, t)
            if now_type != old:
                self._placement(sid, lambda cur: {**cur, "server_type": now_type, "started": t,
                                                  "cost_before_eur": round(spent, 4),
                                                  "resized": [*(cur.get("resized") or []),
                                                              {"at": now(), "from": old, "to": now_type, "by": by}]})
            for hook in getattr(r, "vm_resize_hooks", ()):   # Pewter's #jobs card (pewter_wake.Wake.vm_resized)
                try:
                    hook(sid)
                except Exception:  # noqa: BLE001 - a card is a nicety
                    pass
            return {"resized": err is None, "server_type": now_type, "from": old, **({"error": err} if err else {})}
        finally:
            with r.lock:
                for c in crew:
                    r.held.pop(c, None)

    def _tailnet(self, sid: str) -> dict:
        """{"tailnet": {key, hostname}} for vm_attach / vm_restore when config vm.tailscale_key_file is set, else {}.
        Read per VM, so a new key in sops works after the next switch without more. The key crosses to the worker in
        the request, like the git grant, and is never stored or logged."""
        path = self.conf.get("tailscale_key_file")
        if not path:
            return {}
        try:
            with open(path) as f:
                key = f.read().strip()
        except OSError:
            return {}
        if not key:
            return {}
        hosts = self.conf.get("ssh_hosts")
        return {"tailnet": {"key": key, "hostname": VJ.tailnet_host(sid), **({"hosts": hosts} if hosts else {})}}

    def hosts_key(self) -> str:
        """The public line of the job VMs' key for vm.ssh_hosts (made by the worker on first ask)."""
        r = self.runner.executor("vm_key", {"hosts": True}, Ctx(cwd="/", timeout=60))
        if not r.ok:
            raise VmError(r.text)
        return json.loads(r.text)["public"]

    def create_repo(self, sid: str, name: str, description: str = "") -> tuple[bool, str]:
        """A new private GitHub repo for job `sid` (its coordinator), pushable from its VM through the proxy with the grant it
        already has: any branch, no tags, no deletes (Sylvia 01-01). At most REPOS_MAX per job. (ok, text for the agent)."""
        s = self.runner.store.session(sid) or {}
        pl = s.get("placement") or {}
        if pl.get("workspace") != "vm" or (pl.get("vm") or {}).get("state") == "deleted":
            return False, "create_repo works only in a live #jobs VM job"
        if not isinstance(name, str) or not REPO_NAME.fullmatch(name) or name.endswith(".git"):
            return False, "name: 1-100 letters, digits, '.', '-' or '_', starting with a letter or digit"
        if description is not None and (not isinstance(description, str) or len(description) > 300):
            return False, "description: at most 300 characters"
        with self.lock:
            gid = self.grants.get(sid)
        if not gid:
            return False, "this job's VM isn't attached right now (asleep, or reconnecting); try again in a minute"
        with self._repo_lock:
            pl = ((self.runner.store.session(sid) or {}).get("placement") or {})
            have = list(pl.get("repos") or [])
            if len(have) >= REPOS_MAX:
                return False, f"this job has made {REPOS_MAX} repos already (the most for one job): {', '.join(have)}"
            owner = self.conf.get("repo_owner")
            url = f"https://api.github.com/orgs/{owner}/repos" if owner else "https://api.github.com/user/repos"
            body = {"name": name, "private": True, "auto_init": False, "has_wiki": False,
                    **({"description": description.strip()} if description and description.strip() else {})}
            try:
                made = self._github("POST", url, body)
            except urllib.error.HTTPError as e:
                detail = ""
                try:
                    j = json.loads(e.read().decode("utf-8", "replace"))
                    detail = "; ".join([j.get("message") or ""] + [str(x.get("message") or x.get("code") or "")
                                                                   for x in j.get("errors") or [] if isinstance(x, dict)]).strip("; ")
                except Exception:  # noqa: BLE001
                    pass
                if e.code == 422:
                    return False, f"GitHub refused the name {name!r}: {detail or 'it may exist already'}"
                if e.code in (401, 403, 404):
                    return False, f"ligand's GitHub token can't create repos there (HTTP {e.code}{': ' + detail if detail else ''})"
                return False, f"GitHub: HTTP {e.code}{': ' + detail if detail else ''}"
            except Exception as e:  # noqa: BLE001
                return False, f"couldn't reach GitHub: {e}"
            full = made.get("full_name") if isinstance(made, dict) else None
            try:
                full = CP.normalize_repo(full)
            except ValueError:
                return False, f"GitHub answered without a usable repo name ({full!r})"
            self._placement(sid, lambda cur: {**cur, "repos": list(cur.get("repos") or []) + [full]})
            with self.lock:   # _attach may have rotated the grant while GitHub answered (Mica 01-01): widen the live one
                gid = self.grants.get(sid)
            added = bool(gid) and self.proxy().add_repo(gid, full)
        self.runner.store.emit("vm.repo_created", {"session": sid, "repo": full})
        remote = f"http://127.0.0.1:{VJ.RPORT}/git/{full}.git"
        return True, (f"Created the private repo {full} (https://github.com/{full}). Push from this VM with:\n"
                      f"  git remote add origin {remote}\n  git push -u origin main\n"
                      "Any branch may be pushed there; tags and deletes are refused. Git's credentials are already set up."
                      + ("" if added else "\n(Pushing starts working once the VM is attached again.)"))

    def _github(self, method: str, url: str, body: dict | None = None) -> dict:
        from . import provider
        key = provider._read_key("file:" + self.conf["github_token_file"])
        req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None, headers={
            "Authorization": f"Bearer {key}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "ligand", "Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), CP._NoRedirect)   # no env proxy, no redirect
        with opener.open(req, timeout=30) as r:                                                  # carries the token
            return json.loads(r.read().decode("utf-8"))

    def vm_gone(self, sid: str) -> bool:
        """The job's VM was deleted under it (the reaper at its deadline, or by hand): marked so, and True. Sylvia 12-31
        wrote into a reaped job's thread and heard nothing. Asleep isn't gone; a failed lookup isn't either."""
        s = self.runner.store.session(sid) or {}
        pl = s.get("placement") or {}
        if pl.get("peer_of"):
            return self.vm_gone(pl["peer_of"])
        if pl.get("workspace") != "vm":
            return False
        vm = pl.get("vm") or {}
        if vm.get("state") == "deleted":
            return True
        if vm.get("state") == "sleeping" or not pl.get("server_id") or self.api is None:
            return False
        try:
            self.api.call("GET", f"/servers/{int(pl['server_id'])}")
            return False
        except urllib.error.HTTPError as e:
            if e.code != 404:
                return False
        except Exception:  # noqa: BLE001 - can't tell: let the turn try
            return False
        self._placement(sid, lambda cur: {**cur, "vm": {**vm, "state": "deleted", "deleted_at": now(), "reaped": True}})
        with self.lock:
            gid = self.grants.pop(sid, None)
        if gid:
            try:
                self.proxy().revoke(gid)
            except Exception:  # noqa: BLE001
                pass
        for hook in getattr(self.runner, "vm_gone_hooks", ()):   # the crew's Pewter accounts leave (pewter_wake.Wake.crew_leaves)
            try:
                hook(sid)
            except Exception:  # noqa: BLE001
                pass
        return True

    def _delete(self, server_id) -> str | None:
        """Delete, whatever; an error (the reaper is the backstop) as text. A VM that is gone already is deleted."""
        try:
            V.delete(self.api, server_id)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                return f"Hetzner said {e.code} to deleting VM {server_id}; it is deleted at its deadline"
        except Exception as e:  # noqa: BLE001
            return f"couldn't delete VM {server_id} ({e}); it is deleted at its deadline"
        return None

    # ---- finish --------------------------------------------------------------------------------------------------
    def finish(self, sid: str, by: str | None = None, push: bool = True) -> dict:
        """Push, revoke, delete (always), and mark the session's VM gone. Idempotent."""
        with self.lock:
            if sid in self.finishing:
                return {"finished": False, "error": "this VM job is being finished already", "reason": "busy"}
            self.finishing.add(sid)
        gone_now = False
        try:
            s = self.runner.store.session(sid)
            if not is_vm(s):
                raise VmError("this session doesn't work on a VM")
            pl = s["placement"]
            vm = pl.get("vm") or {}
            if vm.get("state") == "deleted":
                return {"finished": True, "already": True, "workspace_status": s.get("workspace_status")}
            if pl.get("peer_of"):   # a peer (docs/job-peers.md): the VM and the push are the coordinator's
                self._end_peer(s, by)
                return {"finished": True, "peer": True, "workspace_status": self.runner.store.session(sid).get("workspace_status")}
            for p in self.runner.store.sessions() if hasattr(self.runner.store, "sessions") else ():
                if (p.get("placement") or {}).get("peer_of") == sid:
                    self._end_peer(p, by)
            out: dict = {"pushed": False}
            try:
                if vm.get("host"):
                    r = self.runner.executor("vm_detach", {"vm": vm, "root": pl["root"], "branch": pl["branch"],
                                                           "push": push}, Ctx(cwd="/", timeout=DETACH_SECONDS))
                    if r.ok:
                        out.update(json.loads(r.text))
                    else:
                        out["error"] = r.text[:500]
            finally:
                with self.lock:
                    gid = self.grants.pop(sid, None)
                if gid and self._proxy is not None:
                    self._proxy.revoke(gid)
                if getattr(self.runner, "pewter_mcp", None) is not None:
                    self.runner.pewter_mcp.revoke_session(sid)
                err = self._delete(pl["server_id"]) if pl.get("server_id") else None
                if err:
                    out["delete_error"] = err
                if pl.get("image_id"):   # finished while asleep: its snapshot goes too
                    try:
                        V.delete_image(self.api, pl["image_id"])
                    except Exception as e:  # noqa: BLE001
                        out["delete_error"] = f"snapshot {pl['image_id']}: {e}"
                gone = {"state": "deleted", "deleted_at": now(), "pushed": out.get("pushed"),
                        "cost_eur": round(float(pl.get("cost_before_eur") or 0)
                                          + (VJ.cost(pl.get("server_type") or "", pl["started"]) if pl.get("started") else 0), 4)}
                self._placement(sid, lambda cur: {**cur, "vm": gone}, actor=by)
                gone_now = True
                st = status(pl, {**out, "by": by})
                self.runner.store.set_workspace_status(sid, {**(s.get("workspace_status") or {}), **st,
                                                            "updated_at": now()})
            for hook in getattr(self.runner, "vm_hooks", ()):   # Pewter's #jobs card (pewter_wake.Wake.vm_finished)
                try:
                    hook(sid)
                except Exception:  # noqa: BLE001 - a card is a nicety; the VM is gone either way
                    pass
            return {"finished": True, **out, "branch": pl["branch"], "github": pl.get("github"),
                    "workspace_status": self.runner.store.session(sid).get("workspace_status")}
        finally:
            with self.lock:
                self.finishing.discard(sid)
                if gone_now:
                    for d in (self._heal_tried, self.last_active, self._agent_locks):   # else one entry for each job ever run
                        d.pop(sid, None)

    def _end_peer(self, p: dict, by: str | None) -> None:
        """Stop a peer's turn and mark its share of the VM gone; its unmerged branch goes with the VM."""
        self.runner.interrupt(p["id"])
        if getattr(self.runner, "pewter_mcp", None) is not None:
            self.runner.pewter_mcp.revoke_session(p["id"])
        pl = p["placement"]
        if (pl.get("vm") or {}).get("state") == "deleted":
            return
        self.runner.store.update_session(p["id"], {"placement": {**pl, "vm": {"state": "deleted", "deleted_at": now()}}}, actor=by)
        self.runner.store.set_workspace_status(p["id"], {**(p.get("workspace_status") or {}), **status(pl, {"by": by}),
                                                         "updated_at": now()})
        for hook in getattr(self.runner, "vm_peer_hooks", ()):   # its Pewter account leaves (job_accounts.Accounts.leave)
            try:
                hook(p["id"])
            except Exception:  # noqa: BLE001
                pass

    def finish_later(self, sid: str, by: str | None, wait_s: float = 600.0) -> None:
        """For archive: in the background, once no turn or job holds the session (at most wait_s, then anyway)."""
        def run():
            end = time.monotonic() + wait_s
            while not self.runner.store.closing.is_set():
                with self.runner.hold(sid, "finishing its VM") as busy:
                    if not busy or time.monotonic() > end:
                        self.finish(sid, by)
                        return
                time.sleep(2)
        self.runner.store.spawn(run, name=f"vm-finish-{sid}")
