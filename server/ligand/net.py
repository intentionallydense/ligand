"""A network of its own for each sandbox: the internet, but nothing of the machine it runs on (docs/wire.md, Sandboxes).

With the host's network a sandboxed agent could ask any local service that has no login to do for it what the sandbox doesn't allow. So each
sandbox gets a network namespace, shared by all its calls and jobs (a dev server that runs as a job answers the next command):
- a holder process that only keeps the namespaces alive, made as the session user (no root needed);
- pasta (package passt) attached to it, which carries what goes to the internet. All its forwards are off: by default it passes the host's
  localhost ports into the namespace;
- rules that refuse the tailnet and every private range. Rules, not routes: a route to a local network that pasta copied would win.
Calls enter with nsenter, and then bwrap puts them in a user namespace below, without capabilities (sandbox.bwrap_argv). Without that the agent
would be root of this network and could delete the rules.

The holder outlives the worker, as background jobs do, and is found again through net.json in the session's cache dir, which no sandbox sees.
It ends when nothing has used it for IDLE seconds."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading
import time

DNS = "192.0.2.53"          # inside: questions to this address (reserved for documentation) go to the host's resolver
REFUSED = ("100.64.0.0/10", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "fc00::/7", "fe80::/10")
IDLE = 600.0
NEEDS = ("pasta", "nsenter", "unshare", "ip", "bash")
# $1 pid file of pasta (in the cache dir: the holder goes when that dir does), $2 dns, $3... refused ranges. Says "ok <holder>" when all of it is up; a failure anywhere is a failure of the whole.
MAKE = r"""
set -eu
pid=$1 dns=$2; shift 2
coproc H { exec unshare --user --map-root-user --net -- bash -c 'echo up; exec >/dev/null; while [ -d "$0" ]; do sleep 30; done' "${pid%/*}" 2>/dev/null; }
h=$H_PID
trap 'kill $h 2>/dev/null' ERR
read -r -t 10 up <&"${H[0]}"; [ "$up" = up ]
host=$(sed -n 's/^[[:space:]]*nameserver[[:space:]]\{1,\}\([0-9.]\{7,\}\)\([[:space:]].*\)\{0,1\}$/\1/p' /etc/resolv.conf | head -n 1)
pasta --config-net -q --no-map-gw -t none -u none -T none -U none --dns-forward "$dns" --dns-host "${host:-127.0.0.53}" \
  --pid "$pid" --userns "/proc/$h/ns/user" --netns "/proc/$h/ns/net" </dev/null >/dev/null
for r in "$@"; do
  case $r in *:*) v=-6 ;; *) v=-4 ;; esac
  nsenter -t "$h" -U -n --preserve-credentials -- ip $v rule add pref 100 to "$r" prohibit || [ $v = -6 -a ! -e /proc/net/if_inet6 ]
done
echo "ok $h"
"""


class NetError(RuntimeError):
    pass


def _start_ticks(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return int(f.read().rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def _parent(pid) -> int | None:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return int(f.read().rsplit(")", 1)[1].split()[1])
    except (OSError, IndexError, ValueError):
        return None


def _netns(pid) -> str | None:
    try:
        return os.readlink(f"/proc/{pid}/ns/net")
    except OSError:
        return None


class Nets:
    def __init__(self):
        self.lock = threading.Lock()
        self.locks: dict[str, threading.Lock] = {}      # cache dir -> its lock: making one takes a moment, and calls come side by side
        self.used: dict[str, float] = {}                # cache dir -> last call
        self.reaper: threading.Thread | None = None

    def unavailable(self) -> str | None:
        missing = [x for x in NEEDS if not shutil.which(x)]
        if missing:
            return (f"a sandbox needs a network of its own, and {', '.join(missing)} isn't installed for the ligand worker (packages passt, util-linux, "
                    "iproute2). Nothing was run on the machine's own network.")
        return None

    def enter(self, cache: str) -> list[str]:
        """argv prefix that runs a command in the network of the sandbox with this cache dir; made if there is none. Raises NetError."""
        err = self.unavailable()
        if err:
            raise NetError(err)
        with self.lock:
            lock = self.locks.setdefault(cache, threading.Lock())
        with lock:
            self.used[cache] = time.monotonic()
            pid = self._alive(cache) or self._make(cache)
        self._watch()
        return [shutil.which("nsenter"), "-t", str(pid), "-U", "-n", "--preserve-credentials", "--"]

    def resolv(self, cache: str) -> str:
        """The /etc/resolv.conf for inside."""
        p = os.path.join(cache, "resolv.conf")
        if not os.path.exists(p):
            tmp = f"{p}.{os.getpid()}.{threading.get_ident()}"
            with open(tmp, "w") as f:
                f.write(f"nameserver {DNS}\n")
            os.replace(tmp, p)
        return p

    def _alive(self, cache: str) -> int | None:
        try:
            with open(os.path.join(cache, "net.json")) as f:
                d = json.load(f)
            if d["start"] == _start_ticks(d["pid"]) and d["pasta_start"] == _start_ticks(d["pasta"]):      # both, or it has no internet
                return d["pid"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def _make(self, cache: str) -> int:
        self._end(cache)      # one half may still be there
        from . import tools as T
        pf = os.path.join(cache, "pasta.pid")
        argv, env = ["bash", "-c", MAKE, "ligand-net", pf, DNS, *REFUSED], dict(os.environ)
        if T.job_systemd():      # its own scope: it stays when the worker restarts, as the jobs in it do
            env.update(T._user_bus_env())
            argv = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--expand-environment=no", "--", *argv]
        try:
            p = subprocess.run(argv, cwd="/", env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, start_new_session=True)
            said = p.stdout.split()
            if p.returncode or len(said) != 2 or said[0] != "ok":
                raise NetError(f"couldn't make the sandbox's network: {(p.stderr or p.stdout).strip()[-500:] or f'exit {p.returncode}'}")
            pid = int(said[1])
            with open(pf) as f:
                pasta = int(f.read())
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            raise NetError(f"couldn't make the sandbox's network: {e}") from None
        d = {"pid": pid, "start": _start_ticks(pid), "pasta": pasta, "pasta_start": _start_ticks(pasta)}
        tmp = os.path.join(cache, "net.json.new")
        with open(tmp, "w") as f:
            json.dump(d, f)
        os.replace(tmp, os.path.join(cache, "net.json"))
        return pid

    def _end(self, cache: str) -> None:
        p = os.path.join(cache, "net.json")
        try:
            with open(p) as f:
                d = json.load(f)
        except (OSError, ValueError):
            return
        for k in ("pid", "pasta"):
            if d.get(k) and d.get(("start" if k == "pid" else "pasta_start")) == _start_ticks(d[k]) is not None:
                try:
                    os.kill(d[k], signal.SIGTERM)
                except OSError:
                    pass
        try:
            os.unlink(p)
        except OSError:
            pass

    # ---- the end ----------------------------------------------------------------------------------------------------
    def busy(self, pid: int) -> bool:
        """Does anything but the holder and its sleep live in its network? (A job, above all. pasta itself isn't in it.)"""
        ns = _netns(pid)
        return ns is not None and any(p.isdigit() and int(p) != pid and _netns(p) == ns and _parent(p) != pid for p in os.listdir("/proc"))

    def adopt(self, root: str) -> None:
        """At worker start: those a previous worker made count as used now."""
        try:
            names = os.listdir(root)
        except OSError:
            return
        for n in names:
            c = os.path.join(root, n)
            if os.path.exists(os.path.join(c, "net.json")):
                self.used.setdefault(c, time.monotonic())
        if self.used:
            self._watch()

    def sweep(self, idle: float | None = None) -> None:
        for cache, at in list(self.used.items()):
            if time.monotonic() - at < (IDLE if idle is None else idle):
                continue
            with self.lock:
                lock = self.locks.setdefault(cache, threading.Lock())
            with lock:
                if self.used.get(cache) != at:
                    continue
                pid = self._alive(cache)
                if pid and self.busy(pid):
                    self.used[cache] = time.monotonic()
                    continue
                self._end(cache)
                del self.used[cache]

    def _watch(self) -> None:
        with self.lock:
            if self.reaper and self.reaper.is_alive():
                return

            def run():
                while True:
                    time.sleep(60)
                    try:
                        self.sweep()
                    except Exception:  # noqa: BLE001 - the next round tries again
                        pass
            self.reaper = threading.Thread(target=run, daemon=True, name="sandbox-nets")
            self.reaper.start()


NETS = Nets()
