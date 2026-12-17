"""Previews: the owner opens an agent's dev server in the browser (docs/wire.md, Previews).

Worker side: which ports a sandbox listens on (ports), and a connection to one (connect). Nothing listens on the machine for it.
Server side: `session.previews`, one-time tickets, and a proxy on names of its own, p-<handle>-<port>.<domain>. A name per preview: the browser
keeps the pages, which agents wrote, apart from ligand and from each other."""
from __future__ import annotations

import contextlib
import html
import http.client
import io
import json
import os
import re
import secrets
import select
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

from . import tools as T
from .net import NETS, _netns
from .store import now

# ---- worker side ----------------------------------------------------------------------------------------------------
# In the sandbox's network, one per sandbox: gets a port, connects to it on localhost, hands the connection over. Ends when not asked for a minute.
HELPER = """
import socket
s = socket.socket(fileno=0)
while True:
    s.settimeout(60)
    try: d = s.recv(16)
    except OSError: break
    if not d: break
    for fam, a in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            c = socket.socket(fam)
            c.settimeout(2)
            c.connect((a, int(d)))
        except OSError: continue
        c.settimeout(None)
        socket.send_fds(s, [b"+"], [c.fileno()])
        c.close()
        break
    else: s.send(b"-")
"""
ANY = {"00000000", "0100007F", "0" * 32, "0" * 24 + "01000000", "0" * 16 + "FFFF0000" + "0100007F", "0" * 16 + "FFFF0000" + "0" * 8}    # what localhost reaches


class _Helper:
    def __init__(self, holder: int):
        self.holder = holder
        self.lock = threading.Lock()
        self.sock, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with theirs:
            import shutil
            self.p = subprocess.Popen([shutil.which("nsenter") or "nsenter", "-t", str(holder), "-U", "-n", "--preserve-credentials", "--",
                                       sys.executable, "-I", "-S", "-c", HELPER], cwd="/", stdin=theirs, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.sock.settimeout(8)

    def ask(self, port: int) -> socket.socket | None:
        """Raises OSError when the helper is gone."""
        with self.lock:
            self.sock.send(str(port).encode())
            said, fds, _, _ = socket.recv_fds(self.sock, 1, 1)
        if not said:
            raise ConnectionResetError("the helper ended")
        return socket.socket(fileno=fds[0]) if fds else None

    def close(self) -> None:
        """Not under _helpers_lock: somebody may be asking, and is woken first."""
        self.p.kill()
        _hang_up(self.sock)
        with self.lock:
            self.sock.close()
        self.p.wait()


_helpers: dict[str, _Helper] = {}
_helpers_lock = threading.Lock()


def connect(dir: str, port: int) -> socket.socket | None:
    """Worker side: a connection to localhost:<port> in the network of the sandbox with this cache dir; None if nothing answers."""
    cache = os.path.realpath(os.path.expanduser(dir))
    holder = NETS._holder(cache)
    if not holder or not 0 < port < 65536:
        return None
    for _ in range(2):      # it may have ended just now
        old = None
        with _helpers_lock:
            h = _helpers.get(cache)
            if h and (h.holder != holder or h.p.poll() is not None):
                old, h = h, None
            if not h:
                h = _helpers[cache] = _Helper(holder)
        if old:
            old.close()
        try:
            return h.ask(port)
        except OSError:
            with _helpers_lock:
                mine = _helpers.get(cache) is h and _helpers.pop(cache)
            if mine:
                h.close()
    return None


def _listening(holder: int) -> dict[int, str]:
    """port -> inode of the listening socket, as /proc shows it from outside."""
    out: dict[int, str] = {}
    for f in ("tcp", "tcp6"):
        try:
            with open(f"/proc/{holder}/net/{f}") as fh:
                rows = fh.read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            c = row.split()
            if len(c) > 9 and c[3] == "0A":
                addr, port = c[1].rsplit(":", 1)
                if addr in ANY:
                    out.setdefault(int(port, 16), c[9])
    return out


def _owners(holder: int, inodes: set[str]) -> dict[str, str | None]:
    """inode -> the background job its process belongs to (from the job's systemd scope)."""
    ns, want, out = _netns(holder), {f"socket:[{i}]": i for i in inodes}, {i: None for i in inodes}
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or ns is None or _netns(pid) != ns:
            continue
        try:
            mine = {want[x] for fd in os.listdir(f"/proc/{pid}/fd") if (x := _link(f"/proc/{pid}/fd/{fd}")) in want}
            if mine:
                with open(f"/proc/{pid}/cgroup") as f:
                    m = re.search(r"/ligand-job-(job_[A-Za-z0-9]{1,40})\.scope", f.read())
                for i in mine:
                    out[i] = out[i] or (m.group(1) if m else None)
        except OSError:
            continue
    return out


def _link(p: str) -> str:
    try:
        return os.readlink(p)
    except OSError:
        return ""


_jobs: dict[tuple[int, str], str | None] = {}      # (holder, inode) -> job: looked up once, as it means going through /proc


def ports() -> dict[str, list[dict]]:
    """Worker side: every sandbox network there is, by the name of its cache dir, and the ports somebody listens on in it."""
    out, known = {}, {}
    for cache in list(NETS.used):
        holder = NETS._holder(cache)
        if not holder:
            continue
        found = _listening(holder)
        new = {i for i in found.values() if (holder, i) not in _jobs}
        owners = _owners(holder, new) if new else {}
        for i in found.values():
            known[holder, i] = owners[i] if i in owners else _jobs.get((holder, i))
        out[os.path.basename(cache)] = [{"port": p, "job": known[holder, i]} for p, i in sorted(found.items())]
    _jobs.clear()
    _jobs.update(known)
    with _helpers_lock:
        ended = [_helpers.pop(c) for c in [c for c, h in _helpers.items() if h.p.poll() is not None]]
    for h in ended:
        h.close()
    return out


def preview_ports(ctx: T.Ctx) -> T.ToolResult:
    return T.ToolResult(True, json.dumps(ports()), "ok")


T.INTERNAL["preview_ports"] = preview_ports

# ---- server side ----------------------------------------------------------------------------------------------------
TICKET_SECS = 60
GRANT_SECS = 12 * 3600      # since it was last used
MAX_PORTS = 20
STALL = 120.0
PARAM = "_ticket"
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection", "te", "trailer", "transfer-encoding", "upgrade"}
NOT_UP = HOP | {"host", "cookie", "origin", "referer", "expect", "content-length", "forwarded", "x-real-ip"}
NOT_DOWN = HOP | {"content-length", "clear-site-data", "alt-svc"}      # Clear-Site-Data: cookies would log her out of everything under the domain
PAGE = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>{title}</title>
<style>:root{{color-scheme:light dark}}body{{font:16px/1.5 system-ui,sans-serif;max-width:46rem;margin:12vh auto;padding:0 1.2rem}}
pre{{font-size:13px;white-space:pre-wrap;overflow-wrap:anywhere;opacity:.8}}</style><h1 style="font-size:1.3rem">{title}</h1>{body}</html>"""


def cookies(header: str) -> dict[str, str]:
    """name -> value, the first of each. (http.cookies gives up on the whole header at the first one it finds odd, and any page under
    the domain can set odd ones.)"""
    out: dict[str, str] = {}
    for part in header.split(";"):
        k, eq, v = part.strip().partition("=")
        if eq:
            out.setdefault(k, v)
    return out


class _Gone(OSError):
    """The browser has left."""


class _Up(io.RawIOBase):
    """The dev server's side, for reading. While waiting it also sees when the browser leaves: a stream may say nothing for hours."""

    def __init__(self, sock: socket.socket, client: socket.socket):
        self.sock, self.client = sock, client

    def readable(self):
        return True

    def makefile(self, *a, **k):      # http.client asks the "socket" for its file
        return io.BufferedReader(self)

    def readinto(self, b):
        while self.client:
            r = select.select([self.sock, self.client], [], [])[0]
            if self.sock in r:
                break
            try:
                if not self.client.recv(1, socket.MSG_PEEK):
                    raise _Gone("the browser has left")
            except _Gone:
                raise
            except OSError as e:
                raise _Gone(str(e)) from None
            self.client = None      # it said something more: that is for later, and there's no telling any longer
        try:
            return self.sock.recv_into(b)
        except BlockingIOError:      # (_both_ways)
            return None


class Previews:
    def __init__(self, runner, address: str):
        """address: "https://*.example.net"; the names p-<handle>-<port> go where the star is."""
        self.runner, self.store = runner, runner.store
        u = urlsplit(address)
        if u.scheme not in ("http", "https") or not u.netloc.startswith("*.") or u.path.strip("/"):
            raise ValueError("previews.address must look like https://*.example.net")
        self.scheme, self.domain = u.scheme, u.netloc[1:].lower()      # ".example.net"
        self.cookie = "__Host-ligand-preview" if u.scheme == "https" else "ligand-preview"
        self.port = "" if ":" in u.netloc else {"https": ":443", "http": ":80"}[u.scheme]      # may be said, and means the same
        self.interval = 1.0
        self.lock = threading.Lock()
        self.shown = True      # some session may have previews on its record: from before a restart, at first
        self.seen: dict[str, dict[int, dict]] = {}      # session -> port -> {hits, misses, job, since}
        self.was_job: dict[tuple[str, int], str] = {}      # the job that listened there last, for "nothing is listening"
        self.tickets: dict[str, tuple] = {}      # secret -> (session, port, good until)
        self.grants: dict[str, tuple] = {}

    # ---- which there are -----------------------------------------------------------------------------------------
    def watch(self) -> None:
        closing = self.store.closing
        while not closing.is_set():
            try:
                wait = self.interval if self.look() else 3 * self.interval
            except Exception as e:  # noqa: BLE001 - keep watching
                if closing.is_set():
                    return
                print(f"previews: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                wait = 10.0
            closing.wait(wait)

    def look(self) -> bool:
        """One look. A port counts when it's there at two looks in a row and goes after two without, so that tests' servers and restarts
        don't flicker. True if there is any sandbox network."""
        r = self.runner.executor("preview_ports", {}, T.Ctx(cwd="/", timeout=15))
        if not r.ok:      # the worker restarts: what listens, listens on
            return True
        live = json.loads(r.text)
        for sid in set(live) | set(self.seen):
            ps = self.seen.setdefault(sid, {})
            there = {x["port"]: x["job"] for x in live.get(sid, ())}
            for p, job in there.items():
                e = ps.setdefault(p, {"hits": 0, "since": now()})
                e.update(hits=e["hits"] + 1, misses=0, job=job)
                if job:
                    self.was_job[sid, p] = job
            for p in [p for p in ps if p not in there]:
                ps[p]["misses"] += 1
                if ps[p]["hits"] < 2 or ps[p]["misses"] >= 2:
                    del ps[p]
            if not ps:
                del self.seen[sid]
        shown = False
        for s in self.store.sessions() if live or self.seen or self.shown else ():
            have = s.get("previews") or []
            want = [{"port": p, "job_id": e["job"], "since": e["since"]} for p, e in sorted(self.seen.get(s["id"], {}).items()) if e["hits"] >= 2][:MAX_PORTS]
            old = {x["port"]: x for x in have}
            for x in want:      # ligand restarted: it has been there since then
                if x["port"] in old and old[x["port"]]["job_id"] == x["job_id"]:
                    x["since"] = old[x["port"]]["since"]
            waiting = any(e["hits"] < 2 and p in old for p, e in self.seen.get(s["id"], {}).items())
            if want != have and not waiting:
                self.store.update_session(s["id"], {"previews": want})
            shown = shown or bool(want or have)
        self.shown = shown
        return bool(live)

    def connect(self, sid: str, port: int) -> socket.socket | None:
        from .sandbox import cache_dir
        return getattr(self.runner.executor, "connect", connect)(cache_dir(sid, self.runner.jobs.root), port)

    # ---- who may -------------------------------------------------------------------------------------------------
    def _new(self, kind: dict, sid: str, port: int, secs: float) -> str:
        key, t = secrets.token_urlsafe(32), time.monotonic()
        with self.lock:
            for k in [k for k, v in kind.items() if v[2] < t]:
                del kind[k]
            kind[key] = (sid, port, t + secs)
        return key

    def ticket(self, session: dict, port: int) -> str | None:
        """An address that opens the preview once, within a minute. None if nothing listens there."""
        s = self.connect(session["id"], port) if 0 < port < 65536 else None
        if not s:
            return None
        s.close()
        return f"{self.origin(session['handle'], port)}/?{PARAM}={self._new(self.tickets, session['id'], port, TICKET_SECS)}"

    def origin(self, handle: str, port: int) -> str:
        return f"{self.scheme}://p-{handle}-{port}{self.domain}"

    def name(self, host: str | None) -> tuple[str, int] | None:
        """(handle, port) of a preview's name, ("", 0) for one that can't be, None for any other name: those are ligand's."""
        host = (host or "").strip().lower()
        if self.port:
            host = host.removesuffix(self.port)
        if host.startswith("p-") and host.endswith("."):      # the same name to DNS, another one to the browser
            return ("", 0) if host[:-1].endswith(self.domain) else None
        if not (host.startswith("p-") and host.endswith(self.domain)):
            return None
        m = re.fullmatch(r"p-([a-z0-9][a-z0-9-]*)-([1-9][0-9]{0,4})", host[:-len(self.domain)])
        return (m.group(1), int(m.group(2))) if m else ("", 0)

    def _session(self, kind: dict, key: str, handle: str, port: int, once: bool = False) -> dict | None:
        with self.lock:
            sid, p, until = (kind.pop(key, None) if once else kind.get(key)) or (None, 0, 0)
            if not sid or p != port or until < time.monotonic():
                return None
            if not once:
                kind[key] = (sid, p, time.monotonic() + GRANT_SECS)
        s = self.store.session(sid)
        return s if s and s.get("handle") == handle else None

    # ---- the proxy -----------------------------------------------------------------------------------------------
    def serve(self, h, method: str, handle: str, port: int) -> None:
        """One request on a preview's name. h: the http.server handler; what it has read of the request, h.unread says."""
        own = self.origin(handle, port)
        if not h.path.startswith("/"):
            return self._page(h, 400, "Bad request", "")
        path, _, query = h.path.partition("?")
        left = [x for x in query.split("&") if not x.startswith(PARAM + "=")]
        jar = cookies("; ".join(h.headers.get_all("Cookie") or []))
        s = self._session(self.grants, jar.get(self.cookie, ""), handle, port)
        tickets = [x[len(PARAM) + 1:] for x in query.split("&") if x.startswith(PARAM + "=")]
        if tickets and method == "GET":
            new = self._session(self.tickets, tickets[0], handle, port, once=True)
            if not (new or s and self._from_itself(h, method, own)):
                return self._refuse(h)
            h.send_response_only(303)
            h.send_header("Location", own + path + ("?" + "&".join(left) if any(left) else ""))
            if new:
                h.send_header("Set-Cookie", f"{self.cookie}={self._new(self.grants, new['id'], port, GRANT_SECS)}; Path=/; HttpOnly; SameSite=Lax"
                              + ("; Secure" if self.scheme == "https" else ""))
            for k, v in (("Referrer-Policy", "no-referrer"), ("Cache-Control", "no-store"), ("Content-Length", "0")):
                h.send_header(k, v)
            return h.end_headers()
        named = {x.strip().lower() for v in h.headers.get_all("Connection") or [] for x in v.split(",")}
        upgrade = h.headers.get("Upgrade", "") if "upgrade" in named else ""
        if not s or tickets or not self._from_itself(h, method, own):
            return self._refuse(h)
        up = self.connect(s["id"], port)
        if not up:
            return self._nothing(h, s, port)
        with up:
            try:
                up.settimeout(60)      # for taking it; the answer may take as long as it likes
                self._request(h, up, method, own, port, jar, upgrade, named)
                up.settimeout(None)
                raw = _Up(up, h.connection)
                resp = http.client.HTTPResponse(raw, method=method)
                resp.begin()
                if resp.status == 101 and not upgrade:
                    raise ValueError("nobody asked for that")
                if resp.status == 101:
                    raw.client = None      # from here on it talks
            except _Gone:
                h.close_connection = True
                return None
            except (OSError, http.client.HTTPException, ValueError):
                h.close_connection = h.close_connection or bool(h.unread)
                return self._nothing(h, s, port, "It didn't answer the way a web server does.")
            return self._answer(h, up, resp, method, own, port)

    @staticmethod
    def _from_itself(h, method: str, own: str) -> bool:
        """Other pages under the domain, other previews above all, get the cookie sent along by the browser. They may link to this one, not use it."""
        if h.headers.get("Origin") not in (None, own):
            return False
        opened = method == "GET" and h.headers.get("Sec-Fetch-Mode") == "navigate" and h.headers.get("Sec-Fetch-Dest") == "document"
        return opened or h.headers.get("Sec-Fetch-Site") in (None, "same-origin", "none")

    def _request(self, h, up, method: str, own: str, port: int, jar: dict, upgrade: str, named: set) -> None:
        """To the dev server, as if she had opened localhost:<port>: many refuse any other name."""
        local = f"http://localhost:{port}"
        out = [f"{method} {h.path} HTTP/1.1", f"Host: localhost:{port}", f"X-Forwarded-Host: {own.partition('://')[2]}", f"X-Forwarded-Proto: {self.scheme}"]
        for k, v in h.headers.items():
            if k.lower() not in NOT_UP | named and not k.lower().startswith("x-forwarded-"):
                out.append(f"{k}: {_line(v)}")
        if "Origin" in h.headers:      # its own, then (_from_itself): the dev server checks it, or knows who asks
            out.append(f"Origin: {local}")
        v = h.headers.get("Referer")
        if v:
            out.append(f"Referer: {_line(local + v[len(own):] if v.startswith(own + '/') else v)}")
        rest = "; ".join(f"{k}={v}" for k, v in jar.items() if k != self.cookie)
        if rest:
            out.append(f"Cookie: {_line(rest)}")
        out += ["Connection: Upgrade", f"Upgrade: {_line(upgrade)}"] if upgrade else ["Connection: close"]
        if "Content-Length" in h.headers:
            out.append(f"Content-Length: {h.unread}")
        up.sendall(("\r\n".join(out) + "\r\n\r\n").encode("latin-1"))
        try:
            while h.unread:
                b = h.rfile.read1(min(h.unread, 65536))
                if not b:
                    raise _Gone("the browser has left")
                h.unread -= len(b)
                up.sendall(b)
        except (BrokenPipeError, ConnectionResetError):      # it has answered without wanting all of it, perhaps
            h.close_connection = True

    def _answer(self, h, up, resp, method: str, own: str, port: int) -> None:
        switched = resp.status == 101
        bare = switched or method == "HEAD" or resp.status in (204, 304)
        size = resp.length if not bare else resp.getheader("Content-Length") if resp.status == 304 or method == "HEAD" and resp.status != 204 else None
        if size is not None and not re.fullmatch(r"[0-9]{1,18}", str(size)):
            size = None
        chunked = not bare and size is None and h.request_version == "HTTP/1.1"
        local = re.compile(rf"https?://(localhost|127\.0\.0\.1|\[::1\]):{port}(?=[/?#]|$)", re.I)
        try:
            h.send_response_only(resp.status, _line(resp.reason or ""))
            for k, v in resp.msg.items():
                low, v = k.lower(), _line(v)
                if low in NOT_DOWN:
                    continue
                if low == "set-cookie":      # for this name only, and not ours
                    if v.partition("=")[0].strip() == self.cookie:
                        continue
                    first, *rest = v.split(";")
                    v = ";".join([first, *(x for x in rest if x.partition("=")[0].strip().lower() != "domain")])
                elif low == "location":
                    v = local.sub(own, v, count=1) if local.match(v) else v
                h.send_header(k, v)
            if switched:
                h.send_header("Connection", "Upgrade")
                h.send_header("Upgrade", _line(resp.getheader("Upgrade") or ""))
            elif size is not None:
                h.send_header("Content-Length", str(size))
            elif chunked:
                h.send_header("Transfer-Encoding", "chunked")
            elif not bare:
                h.close_connection = True
                h.send_header("Connection", "close")
            h.end_headers()
            if switched:
                return self._both_ways(h, up, resp.fp)
            sent = 0
            while not bare:
                b = resp.read1(65536)
                if not b:
                    break
                sent += len(b)
                h.wfile.write(b"%x\r\n%b\r\n" % (len(b), b) if chunked else b)
            if chunked:
                h.wfile.write(b"0\r\n\r\n")
            elif not bare and size is not None and sent < int(size):
                h.close_connection = True
        except (OSError, http.client.HTTPException, ValueError):      # either side ended early: the browser must see that it isn't all
            h.close_connection = True

    @staticmethod
    def _both_ways(h, up, fp) -> None:
        """A WebSocket: what one says goes to the other, until either leaves, takes nothing for STALL seconds, or both are silent for hours."""
        h.close_connection = True
        a, b = h.connection, up
        a.setblocking(False)
        b.setblocking(False)
        # for whom; first what was read along with the headers: all of it, in one go, so more than these files hold (128 KB in newer Pythons)
        pending = {b: h.rfile.read1(2**20) or b"", a: fp.read1(2**20) or b""}
        other, gone, full = {a: b, b: a}, None, 2**20
        poll, by_fd = select.poll(), {a.fileno(): a, b.fileno(): b}
        took = dict.fromkeys((a, b), time.monotonic())      # when it last took something, or nothing waited for it
        try:
            while not gone or pending[other[gone]]:      # what it said before it left still goes
                for x in (a, b):
                    if x is not gone:      # nothing more is read for somebody who doesn't take it, but that x leaves is still seen (RDHUP)
                        poll.register(x, (select.POLLIN if len(pending[other[x]]) < full else select.POLLRDHUP) | (select.POLLOUT if pending[x] else 0))
                said = poll.poll(1000 * (STALL if any(pending.values()) else 7200))
                t = time.monotonic()
                for x in (a, b):
                    if not pending[x]:
                        took[x] = t
                # With everything on the way full, the news that the other one has left is stuck behind it
                if not said or any(t - took[x] >= STALL for x in (a, b) if x is not gone):
                    return
                for fd, what in said:
                    x = by_fd[fd]
                    with contextlib.suppress(BlockingIOError):      # ready, and then not: the next round
                        if what & select.POLLOUT and pending[x]:
                            pending[x] = pending[x][x.send(pending[x]):]
                            took[x] = t
                        if what & ~(select.POLLIN | select.POLLOUT) and len(pending[other[x]]) >= full:
                            return
                        if what & ~select.POLLOUT:
                            got = x.recv(65536)
                            pending[other[x]] += got
                            if not got:
                                if gone:
                                    return
                                gone = x
                                poll.unregister(x)
        except (OSError, ValueError):
            pass
        finally:
            _hang_up(a)
            _hang_up(b)

    # ---- pages of our own ----------------------------------------------------------------------------------------
    def _refuse(self, h) -> None:
        """The same whatever the reason, and whether or not there is such a preview."""
        self._page(h, 403, "This preview isn't open here", "<p>Open it from its session in ligand: the link there lets this browser in.</p>")

    def _nothing(self, h, s: dict, port: int, why: str = "") -> None:
        tail, job = "", self.was_job.get((s["id"], port))
        if job:
            r = self.runner.executor("job_tail", {"dir": self.runner.jobs.job_dir(s["id"]), "job": job, "lines": 20}, T.Ctx(cwd="/", timeout=15))
            if r.ok:
                tail = (json.loads(r.text).get("tail") or "").strip()
        body = f"<p>{html.escape(why or 'The server may have ended, or be starting.')} Reload to try again.</p>"
        if tail:
            body += f"<p>The last lines of {html.escape(job)}:</p><pre>{html.escape(tail)}</pre>"
        self._page(h, 502, f"Nothing is listening on :{port} in @{s['handle']} right now" if not why else f":{port} in @{s['handle']}", body)

    @staticmethod
    def _page(h, code: int, title: str, body: str) -> None:
        data = PAGE.format(title=html.escape(title), body=body).encode()
        try:
            h.send_response_only(code)
            for k, v in (("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(data))), ("Cache-Control", "no-store"),
                         ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'")):
                h.send_header(k, v)
            h.end_headers()
            if h.command != "HEAD":
                h.wfile.write(data)
        except OSError:
            h.close_connection = True


def _line(v: str) -> str:
    """A header's value on one line (an old form may go over several)."""
    return re.sub(r"[\r\n\0]+[ \t]*", " ", v)


def _hang_up(s: socket.socket) -> None:
    try:
        s.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
