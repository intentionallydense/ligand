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

import contextlib
import json
import os
import secrets
import shutil
import signal
import subprocess
import threading
import time
import weakref

DNS = "192.0.2.53"          # inside: questions to this address (reserved for documentation) go to the host's resolver
# The tailnet, private networks and link-local addresses; then what is no place on the internet either: this network, protocol assignments,
# benchmarks, multicast (mDNS, UPnP), reserved, NAT64 (an IPv4 address in disguise).
REFUSED = ("100.64.0.0/10", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "fc00::/7", "fe80::/10", "fec0::/10",
           "0.0.0.0/8", "192.0.0.0/24", "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4", "ff00::/8", "64:ff9b::/96", "64:ff9b:1::/48")
IDLE = 600.0
NEEDS = ("pasta", "nsenter", "bwrap", "ip", "bash")
# $1 pid file of pasta (in the cache dir: the holder goes when that dir does), $2 dns, $3 a holder that has lost its pasta, or "",
# $4... refused ranges. Says "ok <holder>" when all of it is up; a failure anywhere is a failure of the whole, and _make clears up.
# The rules come first: there is no moment with internet and without them. bwrap makes the holder, as Ubuntu lets nobody else make user namespaces.
# The holder waits without a child process (a read that never gets anything), so that nothing of it is left when it is killed.
MAKE = r"""
set -eu
pid=$1 dns=$2 h=$3; shift 3
rm -f "$pid"
if [ -z "$h" ]; then
  exec 8< <(exec bwrap --unshare-user --uid 0 --gid 0 --unshare-net --ro-bind / / --dev /dev -- \
    bash -c 'exec 9<> <(:); wait $!; echo $$; exec >/dev/null 2>&1; while [ -d "$0" ]; do read -t 30 -u 9; done' "${pid%/*}" 2>"$pid.err")
  read -r -t 10 h <&8 || { cat "$pid.err" >&2; exit 1; }
  own=$(ip -o addr | awk '$2 != "lo" && $4 !~ /^fe80/ { sub("/.*", "", $4); print $4 }')      # the machine's other addresses; its main one is "local" inside
  for r in "$@" $own; do
    case $r in *:*) v=-6 ;; *) v=-4 ;; esac
    nsenter -t "$h" -U -n --preserve-credentials -- ip $v rule add pref 100 to "$r" prohibit || [ $v = -6 -a ! -e /proc/net/if_inet6 ]
  done
  # The table "local" comes first of all and has multicast in it (IPv6 only), so that goes before it.
  if [ -e /proc/net/if_inet6 ]; then
    for x in "add pref 10 to ff00::/8 prohibit" "add pref 50 lookup local" "del pref 0"; do nsenter -t "$h" -U -n --preserve-credentials -- ip -6 rule $x; done
  fi
fi
host=$(sed -n 's/^[[:space:]]*nameserver[[:space:]]\{1,\}\([0-9.]\{7,\}\)\([[:space:]].*\)\{0,1\}$/\1/p' /etc/resolv.conf | head -n 1)
# A gateway is often in a private range itself, and then pasta couldn't set its route: it alone is allowed, only until pasta is up.
# (pasta sets the default route before the one to the gateway, and tries again if the answer is "unreachable", but not if it is "prohibited".)
gws=$( (ip -4 -o route show default; ip -6 -o route show default) | grep -oE 'via (inet6 )?[0-9a-f.:]+' | awk '{ print $NF }')
inside() { nsenter -t "$h" -U -n --preserve-credentials -- ip "$@"; }
close() { for v in -4 -6; do for n in 90 91; do while inside $v rule del pref $n 2>/dev/null; do :; done; done; done; }
trap close EXIT
for g in $gws; do
  case $g in *:*) v=-6 ;; *) v=-4 ;; esac
  inside $v rule add pref 90 to "$g" lookup main && inside $v rule add pref 91 to "$g" unreachable || [ $v = -6 -a ! -e /proc/net/if_inet6 ]
done
pasta --config-net -q --no-map-gw -t none -u none -T none -U none --dns-forward "$dns" --dns-host "${host:-127.0.0.53}" \
  --pid "$pid" --userns "/proc/$h/ns/user" --netns "/proc/$h/ns/net" </dev/null >/dev/null
close
[ -z "$( (inside -4 rule; inside -6 rule 2>/dev/null) | grep -E '^9[01]:')" ]
echo "ok $h"
"""


class NetError(RuntimeError):
    pass


def _start_ticks(pid: int) -> int | None:
    from . import tools as T
    return T._proc_start(pid)      # None for a zombie too


def _kill(pid, start, sig=signal.SIGTERM) -> None:
    if isinstance(pid, int) and start is not None and start == _start_ticks(pid):
        try:
            os.kill(pid, sig)
        except OSError:
            pass


def _comm(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/comm") as f:
            return f.read().strip().lstrip(".")
    except OSError:
        return ""


def _netns(pid) -> str | None:
    try:
        return os.readlink(f"/proc/{pid}/ns/net")
    except OSError:
        return None


class Nets:
    def __init__(self):
        self.lock = threading.Lock()
        self.locks = weakref.WeakValueDictionary()      # cache dir -> its lock: making one takes a moment, and calls come side by side
        self.used: dict[str, float] = {}                # cache dir -> last call
        self.reaper: threading.Thread | None = None

    def unavailable(self) -> str | None:
        missing = [x for x in NEEDS if not shutil.which(x)]
        if missing:
            return (f"a sandbox needs a network of its own, and {', '.join(missing)} isn't installed for the ligand worker (packages passt, bubblewrap, "
                    "util-linux, iproute2). Nothing was run on the machine's own network.")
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
            pid = self._alive(cache) or self._make(cache, self._holder(cache))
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

    @staticmethod
    def _read(cache: str) -> dict:
        try:
            with open(os.path.join(cache, "net.json")) as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _holder(self, cache: str) -> int | None:
        """The network is there, with or without its internet."""
        d = self._read(cache)
        return d["pid"] if d.get("pid") and d.get("start") is not None and d["start"] == _start_ticks(d["pid"]) else None

    def _alive(self, cache: str) -> int | None:
        """Holder and pasta are both there."""
        d = self._read(cache)
        return self._holder(cache) if d.get("pasta") and d.get("pasta_start") is not None and d["pasta_start"] == _start_ticks(d["pasta"]) else None

    def _make(self, cache: str, holder: int | None = None) -> int:
        """A new network, or a new pasta for one that has lost it: the servers in it stay reachable for the next call."""
        if not holder:
            self._end(cache)      # one half may still be there
        from . import tools as T
        pf = os.path.join(cache, "pasta.pid")
        argv, env = ["bash", "-c", MAKE, "ligand-net", pf, DNS, str(holder or ""), *REFUSED], dict(os.environ)
        unit = None
        if T.job_systemd():      # its own scope: it stays when the worker restarts, as the jobs in it do
            env.update(T._user_bus_env())
            unit = f"ligand-net-{secrets.token_hex(6)}"
            argv = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--expand-environment=no", f"--unit={unit}", "--", *argv]
        p = None
        try:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(pf)      # (so that what is there after a failure is of this attempt)
            p = subprocess.Popen(argv, cwd="/", env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                 start_new_session=True)
            out, err = p.communicate(timeout=30)
            said = out.split()
            if p.returncode or len(said) != 2 or said[0] != "ok":
                raise NetError((err or out).strip()[-500:] or f"exit {p.returncode}")
            pid, pasta = int(said[1]), self._pid_in(pf)
            d = {"pid": pid, "start": _start_ticks(pid), "pasta": pasta, "pasta_start": _start_ticks(pasta) if pasta else None}
            if d["start"] is None or d["pasta_start"] is None:
                raise NetError("it ended at once")
            tmp = os.path.join(cache, f"net.json.{os.getpid()}.{threading.get_ident()}")
            with open(tmp, "w") as f:
                json.dump(d, f)
            os.replace(tmp, os.path.join(cache, "net.json"))
            return pid
        except (OSError, ValueError, subprocess.SubprocessError, NetError) as e:
            self._abort(p, pf, unit, holder)
            raise NetError(f"couldn't make the sandbox's network: {e}") from None

    @staticmethod
    def _pid_in(pf: str) -> int | None:
        try:
            with open(pf) as f:
                return int(f.read())
        except (OSError, ValueError):
            return None

    def _abort(self, p: subprocess.Popen | None, pf: str, unit: str | None, holder: int | None) -> None:
        """Nothing stays of one that failed: the script and a new holder are one process group, pasta has left it."""
        if not p:
            return
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            p.communicate(timeout=5)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        pasta = self._pid_in(pf)
        if pasta and _comm(pasta).startswith(("pasta", "passt")):
            _kill(pasta, _start_ticks(pasta))
        if unit:      # whatever else it started
            from . import tools as T
            T._systemctl("stop", f"{unit}.scope")
        if holder:      # it stays, so the script's own last step (close) must be done for it
            for v in ("-4", "-6"):
                for pref in ("90", "91"):
                    for _ in range(50):
                        try:
                            if subprocess.run([shutil.which("nsenter") or "nsenter", "-t", str(holder), "-U", "-n", "--preserve-credentials", "--", "ip", v, "rule", "del",
                                               "pref", pref], capture_output=True, timeout=5).returncode:
                                break
                        except (OSError, subprocess.SubprocessError):
                            break

    def _end(self, cache: str) -> None:
        d = self._read(cache)
        _kill(d.get("pid"), d.get("start"), signal.SIGKILL)      # (a bash that waits in read may take its time over a SIGTERM)
        _kill(d.get("pasta"), d.get("pasta_start"))
        try:
            os.unlink(os.path.join(cache, "net.json"))
        except OSError:
            pass

    # ---- the end ----------------------------------------------------------------------------------------------------
    def busy(self, pid: int) -> bool:
        """Does anything but the holder live in its network? (A job, above all. pasta itself isn't in it.)"""
        ns = _netns(pid)
        return ns is not None and any(p.isdigit() and int(p) != pid and _netns(p) == ns for p in os.listdir("/proc"))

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
                pid = self._holder(cache)      # (a job may well live in one that has lost its pasta)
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
