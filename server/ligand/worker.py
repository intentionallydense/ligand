"""ligand-worker: executes tool calls for the ligand server, as the session user (iodide on tin).

The server (system user `ligand`) owns the database and log; the worker owns nothing but the ability to act.
Protocol on a unix socket: one connection per call. Client sends one JSON line
  {"tool": "bash", "args": {...}, "cwd": "/home/iodide/x", "timeout": 600, "sandbox": null | {...}, "session": "ses_..."}
and the worker answers with one JSON line {"ok", "text", "summary"}.
"preview_connect" (args dir, port) is answered with one byte, "+" and the open connection itself (SCM_RIGHTS), or "-" (previews.py).
Closing the connection early cancels the call (the process group is killed).
Only peers whose uid is in --allow-uid may connect (SO_PEERCRED), on top of the socket's file mode.
With "sandbox" set (a sandboxed session), the call runs inside bubblewrap (sandbox.py).
"""
from __future__ import annotations

import argparse
import json
import os
import select
import socket
import socketserver
import struct
import threading
import time

from . import previews as PV
from . import sandbox as SB
from .net import NETS
from . import tools as T


def peer_uid(sock: socket.socket) -> int:
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


def make_server(path: str, allow_uids: set[int], mode: int = 0o660):
    class H(socketserver.StreamRequestHandler):
        def handle(self):
            if peer_uid(self.request) not in allow_uids:
                return
            line = self.rfile.readline(4_000_000)
            try:
                req = json.loads(line)
                name, args, cwd = req["tool"], req.get("args") or {}, req["cwd"]
                if name == "preview_connect":
                    return self._connect(str(args["dir"]), int(args["port"]))
                if name not in T.TOOLS and name not in T.INTERNAL:
                    raise KeyError(name)
                sandbox = req.get("sandbox")
            except (ValueError, KeyError) as e:
                return self._reply(T.ToolResult(False, f"bad request: {e}", "bad request"))
            cancelled = threading.Event()

            def watch():  # EOF from the server = cancel
                while not cancelled.is_set():
                    r, _, _ = select.select([self.request], [], [], 0.2)
                    if r:
                        try:
                            if not self.request.recv(1, socket.MSG_PEEK):
                                cancelled.set()
                        except OSError:
                            cancelled.set()
                        return

            threading.Thread(target=watch, daemon=True).start()
            ctx = T.Ctx(cwd=cwd, timeout=float(req.get("timeout") or 600), cancelled=cancelled.is_set,
                        sandbox=sandbox, session=str(req.get("session") or ""))
            try:
                res = SB.dispatch(name, args, ctx)
            except T.FolderGone as e:
                res = T.gone(e)
            except TypeError as e:
                res = T.ToolResult(False, f"bad arguments: {e}", "bad arguments")
            except Exception as e:  # noqa: BLE001
                res = T.ToolResult(False, f"{type(e).__name__}: {e}", "error")
            if not cancelled.is_set():
                self._reply(res)
            cancelled.set()

        def _connect(self, dir: str, port: int):
            s = None
            try:
                s = PV.connect(dir, port)
                socket.send_fds(self.request, [b"+" if s else b"-"], [s.fileno()] if s else [])
            except OSError:
                pass
            finally:
                if s:
                    s.close()

        def _reply(self, res: T.ToolResult):
            try:
                self.wfile.write((json.dumps({"ok": res.ok, "text": res.text, "summary": res.summary,
                                              "cwd": res.cwd, "unsure": res.unsure}) + "\n").encode())
            except OSError:
                pass

    if os.path.exists(path):
        os.unlink(path)
    srv = socketserver.ThreadingUnixStreamServer(path, H)
    srv.daemon_threads = True
    os.chmod(path, mode)
    return srv


class RemoteExecutor:
    """Server-side client. execute() blocks until the result, or cancels when cancel() turns true."""

    def __init__(self, path: str):
        self.path = path

    def __call__(self, name: str, args: dict, ctx: T.Ctx) -> T.ToolResult:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.setblocking(False)   # connecting and sending can block too, when the worker hangs: cancelled() ends those as well
        stopped = T.ToolResult(False, "[ligand: interrupted]", "interrupted")
        try:
            while True:
                try:
                    s.connect(self.path)
                    break
                except BlockingIOError:   # its queue is full
                    if ctx.cancelled():
                        s.close()
                        return stopped
                    time.sleep(0.05)
        except OSError as e:
            s.close()
            return T.ToolResult(False, f"ligand-worker unavailable: {e}", "worker unavailable")
        try:
            req = memoryview((json.dumps({"tool": name, "args": args, "cwd": ctx.cwd, "timeout": ctx.timeout,
                                   "sandbox": ctx.sandbox, "session": ctx.session}, ensure_ascii=False) + "\n").encode())
            while req:
                if ctx.cancelled():
                    return stopped
                if select.select([], [s], [], 0.2)[1]:
                    try:
                        req = req[s.send(req):]
                    except BlockingIOError:
                        pass
            buf = b""
            while not buf.endswith(b"\n"):
                if ctx.cancelled():
                    return stopped
                r, _, _ = select.select([s], [], [], 0.2)
                if r:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
            if not buf:
                return T.ToolResult(False, "ligand-worker closed the connection", "worker error")
            d = json.loads(buf)
            return T.ToolResult(d["ok"], d["text"], d["summary"], cwd=d.get("cwd"), unsure=bool(d.get("unsure")))
        except (OSError, ValueError, KeyError) as e:
            return T.ToolResult(False, f"ligand-worker error: {e}", "worker error")
        finally:
            s.close()

    def connect(self, dir: str, port: int) -> socket.socket | None:
        """A connection to localhost:<port> in a sandbox (previews.py)."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(20)
            try:
                s.connect(self.path)
                s.sendall((json.dumps({"tool": "preview_connect", "args": {"dir": dir, "port": port}, "cwd": "/"}) + "\n").encode())
                _, fds, _, _ = socket.recv_fds(s, 1, 1)
            except OSError:
                return None
        return socket.socket(fileno=fds[0]) if fds else None


def local_executor(name: str, args: dict, ctx: T.Ctx) -> T.ToolResult:
    return SB.dispatch(name, args, ctx)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ligand-worker")
    ap.add_argument("--socket", required=True)
    ap.add_argument("--allow-uid", type=int, action="append", required=True)
    ap.add_argument("--mode", default="660", help="socket file mode (octal); the uid allowlist is the real gate")
    a = ap.parse_args(argv)
    srv = make_server(a.socket, set(a.allow_uid), int(a.mode, 8))
    NETS.adopt(os.path.expanduser(SB.CACHE_ROOT + "/sessions"))
    srv.serve_forever()


if __name__ == "__main__":
    main()
