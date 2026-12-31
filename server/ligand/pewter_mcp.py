"""Pewter stdio MCP shim + host loopback bridge for Claude Code and Antigravity sessions (docs/backends.md).

Pewter's Matrix token lives only in the `ligand` server process (never on a throwaway VM, never in the worker user's
files, and never in `argv` / `ps`). When a `claude-code` or `agy` session runs—either locally on `tin` or on a
throwaway Hetzner VM (including same-VM `spawn_peer` crew members)—the driver attaches this module as a stdio MCP
server (`"pewter"`) with two environment variables:
  - `LIGAND_MCP_URL`: `http://127.0.0.1:<bridge_port>/mcp/pewter` on `tin`, or
    `http://127.0.0.1:18080/mcp/pewter` on a VM (forwarded over the job's existing SSH `-R` tunnel to `CredProxy`).
  - `LIGAND_MCP_TOKEN`: an in-memory per-session capability token (`mcptok_<id>_<secret>`) bound to `session["id"]`
    and revoked as soon as the session archives, ends, or finishes its VM.

Both `claude` (2.1+) and `antigravity acp` (1.6+) probe `server/discover` before falling back to `initialize` +
`tools/list` on `-32601`, so every unknown JSON-RPC request with an `id` returns `-32601` immediately.
"""
from __future__ import annotations

import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import secrets
import sys
import threading
from typing import BinaryIO
import urllib.error
import urllib.request

if __package__ in (None, ""):   # invoked directly as `python3 /opt/ligand/ligand/pewter_mcp.py` by claude / agy
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ligand import pewter as PW  # noqa: E402
from ligand import tools as T  # noqa: E402

MCP_PATH = "/mcp/pewter"
MCP_URL_ENV = "LIGAND_MCP_URL"
MCP_TOKEN_ENV = "LIGAND_MCP_TOKEN"
MCP_MAX_BODY_BYTES = 256 * 1024
BRIDGE_TIMEOUT = 150.0   # `spawn_peer` runs `git worktree add` over ssh (timeout=120s); Matrix calls take <= 30s
SUPPORTED_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")

_TOKEN_RE = re.compile(r"^mcptok_([0-9a-f]{12})_[0-9a-f]{48}$")
_LOOPBACK_HOSTS = frozenset(("127.0.0.1", "localhost", "::1"))


def mcp_tools() -> list[dict]:
    """MCP `tools/list` entries derived single-source-of-truth from `pewter.PEWTER_TOOLS`."""
    out = []
    for schema, _ in PW.PEWTER_TOOLS.values():
        fn = schema["function"]
        out.append({
            "name": fn["name"],
            "description": fn["description"],
            "inputSchema": fn["parameters"],
        })
    return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


class _ThreadingServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _extract_bearer(headers) -> tuple[str | None, bool]:
    x_tok = headers.get("X-Ligand-Token")
    if x_tok is not None:
        cand = x_tok.strip()
        return (cand or None), True
    auth = headers.get("Authorization")
    if auth is not None:
        scheme, _, rest = auth.strip().partition(" ")
        if scheme.lower() == "bearer" and rest.strip():
            return rest.strip(), True
        return None, True
    return None, False


class PewterMcpBridge:
    """Server-side capability registry and HTTP handler executing `PEWTER_TOOLS` as the bound session."""

    def __init__(self, runner, *, host: str = "127.0.0.1", port: int = 0):
        if host not in _LOOPBACK_HOSTS:
            raise ValueError(f"PewterMcpBridge must bind to loopback (got {host!r})")
        self.runner = runner
        self.host = host
        self._bind_port = int(port)
        self._lock = threading.Lock()
        self._grants: dict[str, tuple[str, str]] = {}   # gid -> (session_id, full_token)
        self._by_session: dict[str, str] = {}           # session_id -> gid
        self._server: _ThreadingServer | None = None
        self._thread: threading.Thread | None = None
        self._watch_started = False

    def token_for(self, sid: str) -> str:
        """Return (or mint) the in-memory `mcptok_` capability token bound to `sid`."""
        if not isinstance(sid, str) or not sid:
            raise ValueError("session id is required")
        with self._lock:
            gid = self._by_session.get(sid)
            if gid and gid in self._grants:
                return self._grants[gid][1]
            gid = secrets.token_hex(6)
            tok = f"mcptok_{gid}_{secrets.token_hex(24)}"
            self._grants[gid] = (sid, tok)
            self._by_session[sid] = gid
            return tok

    def revoke_session(self, sid: str) -> bool:
        with self._lock:
            gid = self._by_session.pop(sid, None)
            if gid is None:
                return False
            self._grants.pop(gid, None)
            return True

    def revoke_all(self) -> int:
        with self._lock:
            n = len(self._grants)
            self._grants.clear()
            self._by_session.clear()
            return n

    def verify_token(self, token: str | None) -> str | None:
        if not token or not isinstance(token, str):
            return None
        m = _TOKEN_RE.fullmatch(token.strip())
        if not m:
            return None
        gid = m.group(1)
        with self._lock:
            entry = self._grants.get(gid)
        if entry is None:
            return None
        sid, expected = entry
        if not hmac.compare_digest(expected.encode("ascii"), token.strip().encode("ascii")):
            return None
        return sid

    def local_url(self) -> str:
        """Start the lazy loopback listener on `tin` if not running yet, and return its `/mcp/pewter` URL."""
        with self._lock:
            if self._server is None:
                bridge = self

                class Handler(BaseHTTPRequestHandler):
                    protocol_version = "HTTP/1.1"

                    def do_POST(self) -> None:
                        bridge._serve_http(self)

                    def do_GET(self) -> None:
                        bridge._reply_json(self, 405, {"ok": False, "error": "POST only"})

                    def log_message(self, fmt: str, *args) -> None:
                        return

                self._server = _ThreadingServer((self.host, self._bind_port), Handler)
                self._thread = threading.Thread(target=self._server.serve_forever, name="ligand-pewter-mcp", daemon=True)
                self._thread.start()
            port = int(self._server.server_address[1])
            need_watch = not self._watch_started
            self._watch_started = True
        if need_watch and getattr(self.runner, "store", None) is not None:
            self.runner.store.spawn(self._close_on_store_exit, name="pewter-mcp-close")
        h = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        return f"http://{h}:{port}{MCP_PATH}"

    def _close_on_store_exit(self) -> None:
        self.runner.store.closing.wait()
        self.close()

    def close(self) -> None:
        with self._lock:
            srv, th = self._server, self._thread
            self._server, self._thread = None, None
        self.revoke_all()
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        if th is not None:
            th.join(timeout=5.0)

    def url_for(self, session: dict) -> str:
        """Loopback `/mcp/pewter` URL reachable from where `session`'s CLI backend runs (`tin` or the job's VM)."""
        from . import vmjob as VJ
        from . import vmjobs as VJS
        if VJS.is_vm(session):
            vm = (session.get("placement") or {}).get("vm") or {}
            if getattr(self.runner, "vmjobs", None) is not None:
                proxy = self.runner.vmjobs.proxy()
                if vm.get("ssh"):   # local fake-ssh transport in tests: hit CredProxy directly without ssh -R
                    return f"{proxy.base_url}{MCP_PATH}"
            rport = int(vm.get("rport") or VJ.RPORT)
            return f"http://127.0.0.1:{rport}{MCP_PATH}"
        return self.local_url()

    @staticmethod
    def script_for(session: dict) -> tuple[str, str]:
        """`(python_bin, pewter_mcp_path)` inside `session`'s execution environment (`tin` worker or VM)."""
        from . import vm as V
        from . import vmjobs as VJS
        if VJS.is_vm(session):
            vm = (session.get("placement") or {}).get("vm") or {}
            py = vm.get("python") or V.REMOTE_PYTHON
            pkg = (vm.get("pkg") or V.REMOTE_PKG).rstrip("/")
            return py, f"{pkg}/ligand/pewter_mcp.py"
        return sys.executable, os.path.abspath(__file__)

    def cc_config(self, session: dict) -> dict | None:
        """JSON object for Claude Code's `0600` `--mcp-config` file, or `None` when Pewter is not configured."""
        if getattr(self.runner, "pewter", None) is None:
            return None
        py, script = self.script_for(session)
        return {
            "mcpServers": {
                "pewter": {
                    "type": "stdio",
                    "command": py,
                    "args": [script],
                    "env": {
                        MCP_URL_ENV: self.url_for(session),
                        MCP_TOKEN_ENV: self.token_for(session["id"]),
                    },
                }
            }
        }

    def agy_servers(self, session: dict) -> list[dict]:
        """`mcpServers` list for Antigravity ACP `session/new`, `session/resume`, and `session/load`."""
        if getattr(self.runner, "pewter", None) is None:
            return []
        py, script = self.script_for(session)
        return [{
            "name": "pewter",
            "command": py,
            "args": [script],
            "env": [
                {"name": MCP_URL_ENV, "value": self.url_for(session)},
                {"name": MCP_TOKEN_ENV, "value": self.token_for(session["id"])},
            ],
        }]

    @staticmethod
    def _reply_json(handler: BaseHTTPRequestHandler, status: int, payload: dict) -> None:
        handler.close_connection = True
        raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(raw)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(raw)

    def _serve_http(self, handler: BaseHTTPRequestHandler) -> None:
        from . import cred_proxy as CP
        handler.close_connection = True
        if handler.path != MCP_PATH:
            self._reply_json(handler, 404, {"ok": False, "error": "not found"})
            return
        try:
            body = CP._read_http_body(handler.headers, handler.rfile, MCP_MAX_BODY_BYTES)
        except CP._HttpError as err:
            self._reply_json(handler, err.status, {"ok": False, "error": err.message})
            return
        status, payload = self.handle_call(handler.headers, body)
        try:
            self._reply_json(handler, status, payload)
        except BrokenPipeError:
            return

    def handle_call(self, headers, raw_body: bytes) -> tuple[int, dict]:
        """Authenticate `mcptok_`, check that its session is still live, and execute one allowlisted Pewter tool."""
        st = getattr(self.runner, "store", None)
        if st is None or st.closing.is_set():
            return 503, {"ok": False, "error": "ligand server is closing"}
        pw = getattr(self.runner, "pewter", None)
        if pw is None:
            return 404, {"ok": False, "error": "Pewter isn't set up on this ligand"}

        tok, had_creds = _extract_bearer(headers)
        if not had_creds:
            return 401, {"ok": False, "error": "authentication required"}
        sid = self.verify_token(tok)
        if sid is None:
            return 403, {"ok": False, "error": "invalid or revoked MCP capability token"}

        s = st.session(sid)
        if not s or s.get("state") == "ended" or s.get("archived") \
                or ((s.get("workspace_status") or {}).get("state") == "discarded") \
                or (((s.get("placement") or {}).get("vm") or {}).get("state") == "deleted"):
            return 403, {"ok": False, "error": "session is no longer active"}

        try:
            req = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return 400, {"ok": False, "error": "request body must be valid UTF-8 JSON"}
        if not isinstance(req, dict):
            return 400, {"ok": False, "error": "request body must be a JSON object"}

        name = req.get("tool")
        if not isinstance(name, str) or name not in PW.PEWTER_TOOLS:
            return 400, {"ok": False, "error": f"unknown Pewter tool {name!r}"}
        args = req.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return 400, {"ok": False, "error": "arguments must be a JSON object"}

        schema, fn = PW.PEWTER_TOOLS[name]
        allowed = set((schema["function"]["parameters"].get("properties") or {}).keys())
        extra = sorted(set(args) - allowed)
        if extra:
            return 200, {"ok": False, "text": f"bad arguments for {name}: unexpected {', '.join(extra)}",
                         "summary": "bad arguments"}
        try:
            res: T.ToolResult = fn(pw, s, **args)
        except TypeError as exc:
            res = T.ToolResult(False, f"bad arguments: {exc}", "bad arguments")
        return 200, {"ok": bool(res.ok), "text": res.text, "summary": res.summary}


# ---- stdio MCP server (`python3 .../pewter_mcp.py`) ------------------------------------------------------------------
def call_bridge(url: str, token: str, tool: str, arguments: dict, timeout: float = BRIDGE_TIMEOUT) -> tuple[bool, str]:
    """Forward one MCP `tools/call` over loopback HTTP to `PewterMcpBridge`."""
    if not url or not token:
        return False, "Pewter MCP is not configured (missing LIGAND_MCP_URL or LIGAND_MCP_TOKEN)"
    data = json.dumps({"tool": tool, "arguments": arguments}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "ligand-pewter-mcp/0.1",
        },
    )
    try:
        with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read(PW.MAX_BODY + 65536)
        payload = json.loads(raw.decode("utf-8") or "{}")
        return bool(payload.get("ok")), str(payload.get("text") if "text" in payload else payload.get("error") or "")
    except urllib.error.HTTPError as err:
        try:
            raw_err = err.read(65536).decode("utf-8", errors="replace")
            parsed = json.loads(raw_err)
            msg = parsed.get("error") or parsed.get("text") or raw_err.strip()
        except ValueError:
            msg = err.reason
        return False, f"Pewter MCP refused ({err.code}): {msg}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, f"can't reach ligand's Pewter MCP bridge: {getattr(exc, 'reason', exc)}"


def _read_rpc(rfile: BinaryIO) -> tuple[object, bool] | tuple[None, bool]:
    """Read one JSON-RPC message from `rfile`, supporting both MCP newline-delimited JSON and `Content-Length:` framing."""
    while True:
        line = rfile.readline()
        if not line:
            return None, False
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            cl = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = rfile.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = rfile.read(cl)
            if len(body) < cl:
                return None, True
            return json.loads(body.decode("utf-8")), True
        return json.loads(stripped.decode("utf-8")), False


def _write_rpc(wfile: BinaryIO, payload: object, framed: bool) -> None:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framed:
        wfile.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
    else:
        wfile.write(raw + b"\n")
    wfile.flush()


def _dispatch_rpc(msg: object, url: str, token: str) -> dict | None:
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    has_id = "id" in msg and msg["id"] is not None
    rid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if not isinstance(method, str):
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32600, "message": "Invalid Request"}} if has_id else None

    if not has_id:   # notifications/initialized, notifications/cancelled, etc.
        return None

    if method == "initialize":
        want = params.get("protocolVersion")
        ver = want if isinstance(want, str) and want in SUPPORTED_PROTOCOLS else "2024-11-05"
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": ver,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "pewter", "version": "0.1"},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": mcp_tools()}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(name, str) or name not in PW.PEWTER_TOOLS:
            return {"jsonrpc": "2.0", "id": rid,
                    "result": {"content": [{"type": "text", "text": f"unknown Pewter tool {name!r}"}], "isError": True}}
        if not isinstance(args, dict):
            return {"jsonrpc": "2.0", "id": rid,
                    "result": {"content": [{"type": "text", "text": "tool arguments must be an object"}], "isError": True}}
        ok, text = call_bridge(url, token, name, args)
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "content": [{"type": "text", "text": text}],
                "isError": not ok,
            },
        }

    # Unknown request (including `server/discover` sent by Claude Code 2.1+ and Antigravity 1.6+): -32601 triggers
    # immediate standard `initialize` fallback.
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def serve_stdio(
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
    *,
    url: str | None = None,
    token: str | None = None,
) -> int:
    rfile = stdin if stdin is not None else sys.stdin.buffer
    wfile = stdout if stdout is not None else sys.stdout.buffer
    eff_url = (url if url is not None else os.environ.get(MCP_URL_ENV) or "").strip()
    eff_tok = (token if token is not None else os.environ.get(MCP_TOKEN_ENV) or "").strip()

    while True:
        try:
            msg, framed = _read_rpc(rfile)
        except ValueError:
            _write_rpc(wfile, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, False)
            continue
        if msg is None:
            return 0
        if isinstance(msg, list):
            replies = [r for item in msg if (r := _dispatch_rpc(item, eff_url, eff_tok)) is not None]
            if replies:
                _write_rpc(wfile, replies, framed)
        else:
            reply = _dispatch_rpc(msg, eff_url, eff_tok)
            if reply is not None:
                _write_rpc(wfile, reply, framed)


if __name__ == "__main__":
    raise SystemExit(serve_stdio())
