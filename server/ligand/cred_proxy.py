"""Host-side Git credential proxy for throwaway VM sessions (docs: ligand-design/vm-jobs.md).

A VM session holds no GitHub token or SSH deploy key of ours. Instead, ssh reverse-forwards a loopback port on the VM
to `CredProxy` on `127.0.0.1` on the worker, and the VM receives only `LIGAND_PROXY_URL` + a short-lived capability
token (`vmtok_<id>_<secret>`) bound to one repository (`owner/repo`) and one allowed branch prefix
(by default `refs/heads/ligand/`).

On every smart-HTTP request (`/git/<owner>/<repo>.git/{info/refs,git-upload-pack,git-receive-pack}`):
  1. The capability token is checked in constant time against active, unexpired grants, and `<owner>/<repo>` must match
     that grant's repository exactly (any other path, query parameter, encoding trick, or repo is refused before
     opening an upstream connection).
  2. On `POST .../git-receive-pack`, the body (chunked or Content-Length, plain or gzip-compressed with a hard
     decompression cap) is decoded once on the host and every pkt-line ref command before the `0000` flush packet is
     verified: only valid refnames under `grant.branch_prefix` are allowed (`refs/heads/main`, `refs/tags/*`, `..`,
     `push-cert`, zero-command flushes, and ref deletions are refused with HTTP 403 before touching upstream).
  3. Only the verified, already-decoded bytes and a strict allowlist of headers are forwarded to `upstream_base`
     with the worker's real GitHub credentials injected, and redirects are disabled so credentials never follow a 30x.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, replace
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import re
import secrets
import threading
import time
from typing import Callable, NamedTuple
import urllib.error
import urllib.parse
import urllib.request
import zlib

from . import provider

DEFAULT_BRANCH_PREFIX = "refs/heads/ligand/"
NEW_REPO_PREFIX = "refs/heads/"   # in a repo the job created: any branch (main too), no tags, no deletes
DEFAULT_TTL_S = 7200.0
DEFAULT_MAX_BODY_BYTES = 128 * 1024 * 1024
PROXY_URL_ENV = "LIGAND_PROXY_URL"
PROXY_TOKEN_ENV = "LIGAND_PROXY_TOKEN"

_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_ROUTE_RE = re.compile(
    r"^/git/([A-Za-z0-9][A-Za-z0-9._-]{0,99})/([A-Za-z0-9][A-Za-z0-9._-]{0,99})"
    r"/(info/refs|git-upload-pack|git-receive-pack)$"
)
_TOKEN_RE = re.compile(r"^vmtok_([0-9a-f]{12})_[0-9a-f]{48}$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_FORBIDDEN_REF_CHARS = set("~^:?*[\\")
_SERVICES = frozenset(("git-upload-pack", "git-receive-pack"))
_LOOPBACK_HOSTS = frozenset(("127.0.0.1", "localhost", "::1"))


class RefGuardError(ValueError):
    """Raised when a `git-receive-pack` payload attempts a forbidden or malformed ref update."""


class _HttpError(Exception):
    def __init__(self, status: int, message: str, *, authenticate: bool = False):
        super().__init__(message)
        self.status = status
        self.message = message
        self.authenticate = authenticate


class RefCommand(NamedTuple):
    old_oid: str
    new_oid: str
    refname: str


def normalize_repo(repo: str) -> str:
    """Validate and normalize `owner/repo` (stripping a single optional `.git` suffix)."""
    if not isinstance(repo, str):
        raise ValueError("repo must be a string 'owner/repo'")
    s = repo.strip()
    if s.endswith(".git"):
        s = s[:-4]
    if not _REPO_RE.fullmatch(s) or ".." in s:
        raise ValueError(f"invalid repository name {repo!r}")
    owner, name = s.split("/", 1)
    if owner in (".", "..") or name in (".", "..") or name.endswith("."):
        raise ValueError(f"invalid repository name {repo!r}")
    return s


def valid_git_refname(refname: str) -> bool:
    """Strict subset of `git-check-ref-format` rules for full `refs/...` branch names."""
    if not refname or not refname.startswith("refs/") or len(refname) > 255:
        return False
    if ".." in refname or "//" in refname or "@{" in refname:
        return False
    if refname.startswith("/") or refname.endswith(("/", ".")):
        return False
    for ch in refname:
        code = ord(ch)
        if code <= 0x20 or code >= 0x7F or ch in _FORBIDDEN_REF_CHARS:
            return False
    parts = refname.split("/")
    if len(parts) < 3:
        return False
    for part in parts:
        if not part or part.startswith(".") or part.endswith(".lock"):
            return False
    return True


def ref_matches_prefix(refname: str, branch_prefix: str) -> bool:
    """Check whether `refname` falls within `branch_prefix` on a clean ref-path boundary.

    - Trailing slash (`'refs/heads/ligand/'`): allows any branch strictly beneath that namespace.
    - Exact job branch (`'refs/heads/ligand/job-42'`): allows `'refs/heads/ligand/job-42'` and
      sub-branches `'refs/heads/ligand/job-42/*'`, while refusing sibling jobs (`'refs/heads/ligand/job-99'`
      or prefix collision `'refs/heads/ligand/job-420'`).
    """
    if not branch_prefix or not branch_prefix.startswith("refs/"):
        return False
    if branch_prefix.endswith("/"):
        return refname.startswith(branch_prefix) and len(refname) > len(branch_prefix)
    return refname == branch_prefix or refname.startswith(branch_prefix + "/")


def check_receive_pack_refs(
    body: bytes,
    branch_prefix: str = DEFAULT_BRANCH_PREFIX,
    *,
    allow_delete: bool = False,
) -> list[RefCommand]:
    """Parse every pkt-line before the first `0000` flush packet in a `git-receive-pack` request body.

    Returns the non-empty list of validated `RefCommand`s, or raises `RefGuardError` before anything is sent upstream.
    Handles optional `shallow <oid>` lines emitted by shallow clones prior to the ref command list, and refuses
    `push-cert`, malformed/truncated pkt-lines, zero-command flushes, ref deletions (unless `allow_delete=True`),
    and any ref outside `branch_prefix`.
    """
    if not isinstance(body, (bytes, bytearray, memoryview)):
        raise RefGuardError("receive-pack body must be bytes")
    if not branch_prefix or not branch_prefix.startswith("refs/"):
        raise RefGuardError("pushing is disabled for this grant")

    buf = memoryview(body)
    n = len(buf)
    pos = 0
    oid_len: int | None = None
    commands: list[RefCommand] = []
    flushed = False

    while pos < n:
        if pos + 4 > n:
            raise RefGuardError("truncated pkt-line length header")
        hdr = bytes(buf[pos : pos + 4]).decode("ascii", errors="surrogateescape")
        if not (len(hdr) == 4 and _HEX_RE.fullmatch(hdr)):
            raise RefGuardError("malformed pkt-line length header")
        pkt_len = int(hdr, 16)
        if pkt_len == 0:
            flushed = True
            pos += 4
            break
        if pkt_len < 4:
            raise RefGuardError(f"unexpected special pkt-line {hdr}")
        if pos + pkt_len > n:
            raise RefGuardError("truncated pkt-line payload")

        raw_pkt = bytes(buf[pos + 4 : pos + pkt_len])
        pos += pkt_len
        if raw_pkt.endswith(b"\n"):
            raw_pkt = raw_pkt[:-1]

        # Optional `shallow <oid>` lines are valid only before the first ref command (shallow clone pushes).
        if not commands and raw_pkt.startswith(b"shallow "):
            if b"\x00" in raw_pkt:
                raise RefGuardError("NUL byte in shallow line")
            sh_oid = raw_pkt[8:].decode("ascii", errors="surrogateescape")
            if len(sh_oid) not in (40, 64) or not _HEX_RE.fullmatch(sh_oid):
                raise RefGuardError("invalid OID in shallow line")
            oid_len = oid_len or len(sh_oid)
            if len(sh_oid) != oid_len:
                raise RefGuardError("mixed OID lengths in receive-pack stream")
            continue

        if raw_pkt.startswith(b"push-cert"):
            raise RefGuardError("push-cert is not supported by credential proxy")

        if not commands:
            cmd_bytes, _, _caps = raw_pkt.partition(b"\x00")
        else:
            if b"\x00" in raw_pkt:
                raise RefGuardError("unexpected NUL byte after first command")
            cmd_bytes = raw_pkt

        try:
            cmd_str = cmd_bytes.decode("ascii")
        except UnicodeDecodeError:
            raise RefGuardError("non-ASCII bytes in ref command") from None

        parts = cmd_str.split(" ")
        if len(parts) != 3:
            raise RefGuardError("malformed ref update command")
        old_oid, new_oid, refname = parts

        if len(old_oid) not in (40, 64) or len(new_oid) != len(old_oid):
            raise RefGuardError("invalid OID length in ref command")
        if not (_HEX_RE.fullmatch(old_oid) and _HEX_RE.fullmatch(new_oid)):
            raise RefGuardError("non-hex OID in ref command")
        if oid_len is None:
            oid_len = len(old_oid)
        elif len(old_oid) != oid_len:
            raise RefGuardError("mixed OID lengths in receive-pack stream")

        zero_oid = "0" * oid_len
        if new_oid == zero_oid:
            if old_oid == zero_oid:
                raise RefGuardError("all-zero old and new OIDs in ref command")
            if not allow_delete:
                raise RefGuardError(f"ref deletion is not allowed ({refname})")

        if not valid_git_refname(refname):
            raise RefGuardError(f"invalid git refname {refname!r}")
        if not ref_matches_prefix(refname, branch_prefix):
            raise RefGuardError(f"ref {refname!r} is outside allowed prefix {branch_prefix!r}")

        commands.append(RefCommand(old_oid=old_oid.lower(), new_oid=new_oid.lower(), refname=refname))

    if not flushed:
        raise RefGuardError("missing 0000 flush packet after ref commands")
    if not commands:
        # Before streaming a push larger than `http.postBuffer` (1 MiB), git's `remote-curl.c:probe_rpc()` sends a
        # 4-byte `0000` flush probe to check auth; exact `b"0000"` updates zero refs, while any trailing data is refused.
        if pos == n == 4:
            return []
        raise RefGuardError("receive-pack contained zero ref update commands")
    return commands


@dataclass(frozen=True)
class Grant:
    """A time-bounded capability token scoped to a single repository and branch prefix."""

    id: str
    token: str
    repo: str
    branch_prefix: str
    expires_at: float
    proxy_url: str = ""
    repo_url: str = ""
    allow_delete: bool = False
    # repos this job made itself (create_repo): any branch under refs/heads/ may be pushed there, never a delete or a tag;
    # the grant's own `repo` keeps its narrow prefix
    extra_repos: tuple[str, ...] = ()

    def for_repo(self, repo: str) -> Grant | None:
        """This grant as it applies to `repo`: itself, a copy for one of its own new repos, or None."""
        low = repo.lower()   # GitHub names are case-insensitive (Mica 01-01): the grant's own repo is checked first, so a
        if low == self.repo.lower():   # case variant of it can never pick up the wide new-repo prefix
            return self
        for x in self.extra_repos:
            if x.lower() == low:   # upstream gets the name as GitHub gave it
                return replace(self, repo=x, branch_prefix=NEW_REPO_PREFIX, allow_delete=False, extra_repos=())
        return None

    def expired(self, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        return t >= self.expires_at

    def for_port(self, port: int, host: str = "127.0.0.1") -> Grant:
        """Return a copy with `proxy_url` and `repo_url` bound to the VM's reverse-forwarded `host:port`."""
        h = f"[{host}]" if ":" in host and not host.startswith("[") else host
        p_url = f"http://{h}:{int(port)}"
        r_url = f"http://x-access-token:{self.token}@{h}:{int(port)}/git/{self.repo}.git"
        return Grant(
            id=self.id,
            token=self.token,
            repo=self.repo,
            branch_prefix=self.branch_prefix,
            expires_at=self.expires_at,
            proxy_url=p_url,
            repo_url=r_url,
            allow_delete=self.allow_delete,
            extra_repos=self.extra_repos,
        )

    def remote_url(self, port: int | None = None, host: str = "127.0.0.1", *, embed_token: bool = False) -> str:
        g = self.for_port(port, host=host) if port is not None else self
        if embed_token:
            return g.repo_url
        return f"{g.proxy_url}/git/{g.repo}.git"

    def vm_env(self, port: int | None = None, host: str = "127.0.0.1") -> dict[str, str]:
        g = self.for_port(port, host=host) if port is not None else self
        return {
            PROXY_URL_ENV: g.proxy_url,
            PROXY_TOKEN_ENV: g.token,
        }

    @staticmethod
    def git_credential_helper() -> str:
        """Git `credential.helper` value reading `$LIGAND_PROXY_TOKEN` from the process environment (nothing on disk)."""
        return (
            '!f() { [ "$1" = get ] || exit 0; '
            'printf "username=x-access-token\\npassword=%s\\n" "$LIGAND_PROXY_TOKEN"; }; f'
        )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _basic_github_auth(token: str) -> str:
    raw = f"x-access-token:{token}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _extract_client_token(headers) -> tuple[str | None, bool]:
    """Return `(token, had_credentials)`.

    Supports `Authorization: Bearer <vmtok>`, `Authorization: Basic <base64(user:vmtok)>`, and `X-Ligand-Token: <vmtok>`.
    """
    had_creds = False
    x_tok = headers.get("X-Ligand-Token")
    if x_tok is not None:
        had_creds = True
        cand = x_tok.strip()
        if cand:
            return cand, True

    auth = headers.get("Authorization")
    if auth is not None:
        had_creds = True
        scheme, _, rest = auth.strip().partition(" ")
        scheme_lo = scheme.lower()
        rest = rest.strip()
        if scheme_lo == "bearer" and rest:
            return rest, True
        if scheme_lo == "basic" and rest:
            try:
                decoded = base64.b64decode(rest, validate=True).decode("utf-8", errors="surrogateescape")
            except ValueError:
                return None, True
            user, sep, pw = decoded.partition(":")
            if sep and pw:
                return pw, True
            if user:
                return user, True
    return None, had_creds


def _read_http_body(headers, rfile, max_bytes: int) -> bytes:
    """Read an HTTP/1.1 request body supporting both `Content-Length` and `Transfer-Encoding: chunked`,
    then decode optional `Content-Encoding: gzip` with a strict decompression-bomb cap (`max_bytes`)."""
    te_vals = [v.strip() for v in (headers.get_all("Transfer-Encoding") or []) if v.strip()]
    cl_vals = [v.strip() for v in (headers.get_all("Content-Length") or []) if v.strip()]
    if te_vals and cl_vals:
        raise _HttpError(400, "ambiguous Content-Length and Transfer-Encoding")

    if te_vals:
        te_tokens = [t.strip().lower() for v in te_vals for t in v.split(",") if t.strip()]
        if te_tokens != ["chunked"]:
            raise _HttpError(501, "unsupported Transfer-Encoding")
        parts: list[bytes] = []
        total = 0
        while True:
            line = rfile.readline(4096)
            if not line or not line.endswith(b"\n"):
                raise _HttpError(400, "truncated chunk size line")
            size_hex = line.rstrip(b"\r\n").split(b";", 1)[0].strip()
            if not size_hex or len(size_hex) > 16 or not all(c in b"0123456789abcdefABCDEF" for c in size_hex):
                raise _HttpError(400, "invalid chunk size")
            chunk_len = int(size_hex, 16)
            if total + chunk_len > max_bytes:
                raise _HttpError(413, f"request body exceeds {max_bytes} bytes")
            if chunk_len == 0:
                while True:
                    trailer = rfile.readline(8192)
                    if not trailer:
                        raise _HttpError(400, "unterminated chunk trailer")
                    if trailer in (b"\r\n", b"\n"):
                        break
                break
            chunk = rfile.read(chunk_len)
            if len(chunk) != chunk_len:
                raise _HttpError(400, "truncated chunk payload")
            crlf = rfile.read(2)
            if crlf != b"\r\n":
                raise _HttpError(400, "missing CRLF after chunk")
            parts.append(chunk)
            total += chunk_len
        raw = b"".join(parts)
    elif cl_vals:
        if len(cl_vals) > 1 or not cl_vals[0].isdigit():
            raise _HttpError(400, "invalid Content-Length")
        cl = int(cl_vals[0])
        if cl > max_bytes:
            raise _HttpError(413, f"request body exceeds {max_bytes} bytes")
        raw = rfile.read(cl) if cl else b""
        if len(raw) != cl:
            raise _HttpError(400, "truncated request body")
    else:
        raw = b""

    ce_vals = [v.strip() for v in (headers.get_all("Content-Encoding") or []) if v.strip()]
    ce_tokens = [t.strip().lower() for v in ce_vals for t in v.split(",") if t.strip()]
    if not ce_tokens or ce_tokens == ["identity"]:
        return raw
    if ce_tokens not in (["gzip"], ["x-gzip"]):
        raise _HttpError(415, "unsupported Content-Encoding")
    return _gunzip_bounded(raw, max_bytes)


def _gunzip_bounded(data: bytes, max_bytes: int) -> bytes:
    """Decompress one or more concatenated RFC 1952 gzip members without ever allocating beyond `max_bytes`."""
    if not data:
        raise _HttpError(400, "empty gzip body")
    out: list[bytes] = []
    total = 0
    rem = memoryview(data)
    while rem:
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        pos = 0
        step = 65536
        try:
            while pos < len(rem) and not decomp.eof:
                piece = rem[pos : pos + step]
                pos += len(piece)
                room = max_bytes - total + 1
                chunk = decomp.decompress(piece, room)
                total += len(chunk)
                if total > max_bytes or decomp.unconsumed_tail:
                    raise _HttpError(413, f"decompressed body exceeds {max_bytes} bytes")
                if chunk:
                    out.append(chunk)
            if not decomp.eof:
                raise _HttpError(400, "truncated gzip stream")
            tail = decomp.flush()
            total += len(tail)
            if total > max_bytes:
                raise _HttpError(413, f"decompressed body exceeds {max_bytes} bytes")
            if tail:
                out.append(tail)
        except zlib.error as exc:
            raise _HttpError(400, f"corrupt gzip stream: {exc}") from None
        unused_len = len(decomp.unused_data)
        consumed = pos - unused_len
        if consumed <= 0:
            raise _HttpError(400, "stalled gzip stream")
        rem = rem[consumed:]
    return b"".join(out)


class _ThreadingServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class CredProxy:
    """Loopback Git smart-HTTP credential & ref-guard proxy for throwaway VMs."""

    def __init__(
        self,
        *,
        upstream_base: str = "https://github.com",
        key_spec: str | None = None,
        token_fn: Callable[[], str | None] | None = None,
        auth_header_fn: Callable[[], str | None] | None = None,
        upstream_auth: str | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
        timeout: float = 120.0,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        allow_non_loopback: bool = False,
        git_suffix: bool = True,
        on_event: Callable[[str, dict], None] | None = None,
        mcp_handler: Callable[[object, bytes], tuple[int, dict]] | None = None,
    ):
        if not allow_non_loopback and host not in _LOOPBACK_HOSTS:
            raise ValueError(f"CredProxy must bind to loopback (got {host!r})")
        self.upstream_base = upstream_base.rstrip("/")
        self.key_spec = key_spec
        self.token_fn = token_fn
        self.auth_header_fn = auth_header_fn
        self._fixed_upstream_auth = upstream_auth
        self._cached_key: str | None = None
        self.host = host
        self._bind_port = int(port)
        self.timeout = float(timeout)
        self.max_body_bytes = int(max_body_bytes)
        self.git_suffix = bool(git_suffix)
        self.on_event = on_event
        self.mcp_handler = mcp_handler

        self._lock = threading.Lock()
        self._grants: dict[str, Grant] = {}
        self._opener = urllib.request.build_opener(_NoRedirect)
        self._server: _ThreadingServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("CredProxy has not been started")
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        h = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        return f"http://{h}:{self.port}"

    def start(self) -> CredProxy:
        if self._server is not None:
            return self
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                proxy._handle(self, "GET")

            def do_HEAD(self) -> None:
                proxy._handle(self, "HEAD")

            def do_POST(self) -> None:
                proxy._handle(self, "POST")

            def do_PUT(self) -> None:
                proxy._reply_error(self, 405, "method not allowed")

            def do_DELETE(self) -> None:
                proxy._reply_error(self, 405, "method not allowed")

            def log_message(self, fmt: str, *args) -> None:
                return

        self._server = _ThreadingServer((self.host, self._bind_port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, name="ligand-cred-proxy", daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        srv, th = self._server, self._thread
        self._server, self._thread = None, None
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        if th is not None:
            th.join(timeout=5.0)

    def __enter__(self) -> CredProxy:
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def grant(
        self,
        repo: str,
        *,
        branch_prefix: str | None = DEFAULT_BRANCH_PREFIX,
        ttl_s: float = DEFAULT_TTL_S,
        rport: int | None = None,
        rhost: str = "127.0.0.1",
        allow_delete: bool = False,
        extra_repos: tuple[str, ...] | list[str] = (),
    ) -> Grant:
        norm_repo = normalize_repo(repo)
        extras: tuple[str, ...] = ()
        for r in extra_repos:
            n = normalize_repo(r)
            if n.lower() != norm_repo.lower() and n.lower() not in {x.lower() for x in extras}:
                extras += (n,)
        if ttl_s <= 0:
            raise ValueError("ttl_s must be positive")
        prefix = "" if branch_prefix is None else str(branch_prefix)
        if prefix and not prefix.startswith("refs/"):
            raise ValueError("branch_prefix must start with 'refs/' (or be '' / None for read-only)")
        gid = secrets.token_hex(6)
        tok = f"vmtok_{gid}_{secrets.token_hex(24)}"
        eff_port = int(rport) if rport is not None else (self.port if self._server is not None else self._bind_port)
        g = Grant(
            id=gid,
            token=tok,
            repo=norm_repo,
            branch_prefix=prefix,
            expires_at=time.monotonic() + float(ttl_s),
            allow_delete=bool(allow_delete),
            extra_repos=extras,
        ).for_port(eff_port, host=rhost)
        with self._lock:
            self._prune_expired_locked()
            self._grants[gid] = g
        return g

    def add_repo(self, gid: str, repo: str) -> bool:
        """Let a live grant push to one more repo (one its job just created). False if the grant is gone."""
        norm = normalize_repo(repo)
        with self._lock:
            g = self._grants.get(gid)
            if g is None or g.expired():
                return False
            if norm.lower() != g.repo.lower() and norm.lower() not in {x.lower() for x in g.extra_repos}:
                self._grants[gid] = replace(g, extra_repos=g.extra_repos + (norm,))
            return True

    def revoke(self, token_or_id: str) -> bool:
        if not isinstance(token_or_id, str):
            return False
        m = _TOKEN_RE.fullmatch(token_or_id.strip())
        gid = m.group(1) if m else token_or_id.strip()
        with self._lock:
            return self._grants.pop(gid, None) is not None

    def revoke_all(self) -> int:
        with self._lock:
            n = len(self._grants)
            self._grants.clear()
            return n

    def _prune_expired_locked(self) -> None:
        now = time.monotonic()
        dead = [gid for gid, g in self._grants.items() if g.expired(now)]
        for gid in dead:
            self._grants.pop(gid, None)

    def _verify_token(self, token: str | None) -> Grant | None:
        if not token:
            return None
        m = _TOKEN_RE.fullmatch(token)
        if not m:
            return None
        gid = m.group(1)
        now = time.monotonic()
        with self._lock:
            cand = self._grants.get(gid)
            if cand is None:
                return None
            if cand.expired(now):
                self._grants.pop(gid, None)
                return None
        if not hmac.compare_digest(cand.token.encode("ascii"), token.encode("ascii")):
            return None
        return cand

    def _upstream_auth_header(self) -> str | None:
        if self._fixed_upstream_auth is not None:
            return self._fixed_upstream_auth or None
        if self.auth_header_fn is not None:
            hdr = self.auth_header_fn()
            return hdr.strip() if hdr and hdr.strip() else None
        if self.token_fn is not None:
            tok = self.token_fn()
            return _basic_github_auth(tok) if tok else None
        if self.key_spec is not None:
            with self._lock:
                if self._cached_key is None:
                    self._cached_key = provider._read_key(self.key_spec)
                key = self._cached_key
            return _basic_github_auth(key) if key else None
        return None

    def _emit(self, kind: str, data: dict) -> None:
        if self.on_event is not None:
            try:
                self.on_event(kind, data)
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _reply_error(handler: BaseHTTPRequestHandler, status: int, message: str, *, authenticate: bool = False) -> None:
        handler.close_connection = True
        payload = (message.rstrip("\n") + "\n").encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "text/plain; charset=utf-8")
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Connection", "close")
        if authenticate:
            handler.send_header("WWW-Authenticate", 'Basic realm="ligand-cred-proxy"')
        handler.end_headers()
        if handler.command != "HEAD":
            handler.wfile.write(payload)

    @staticmethod
    def _reply_json(handler: BaseHTTPRequestHandler, status: int, data: dict) -> None:
        import json as _json
        handler.close_connection = True
        payload = (_json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Connection", "close")
        handler.end_headers()
        if handler.command != "HEAD":
            handler.wfile.write(payload)

    def _parse_route(self, raw_target: str) -> tuple[str, str, str | None]:
        """Validate `/git/<owner>/<repo>[.git]/<endpoint>` without URL-decoding tricks.

        Returns `(repo, endpoint, service_or_none)` or raises `_HttpError`.
        """
        if "%" in raw_target or "\\" in raw_target or "//" in raw_target or "\x00" in raw_target:
            raise _HttpError(400, "forbidden characters in request target")
        parsed = urllib.parse.urlsplit(raw_target)
        if parsed.scheme or parsed.netloc or parsed.fragment:
            raise _HttpError(400, "invalid request target")
        m = _ROUTE_RE.fullmatch(parsed.path)
        if not m:
            raise _HttpError(404, "only smart-HTTP /git/<owner>/<repo>.git/{info/refs,git-upload-pack,git-receive-pack} is served")
        owner, raw_name, endpoint = m.group(1), m.group(2), m.group(3)
        name = raw_name[:-4] if raw_name.endswith(".git") else raw_name
        try:
            repo = normalize_repo(f"{owner}/{name}")
        except ValueError as exc:
            raise _HttpError(400, str(exc)) from None

        if endpoint == "info/refs":
            q = urllib.parse.parse_qs(parsed.query, keep_blank_values=True, strict_parsing=False)
            if set(q.keys()) != {"service"} or len(q["service"]) != 1 or q["service"][0] not in _SERVICES:
                raise _HttpError(403, "info/refs requires ?service=git-upload-pack or ?service=git-receive-pack")
            return repo, endpoint, q["service"][0]

        if parsed.query:
            raise _HttpError(400, "unexpected query string")
        return repo, endpoint, None

    def _handle(self, handler: BaseHTTPRequestHandler, method: str) -> None:
        handler.close_connection = True
        repo = ""
        endpoint = ""
        grant: Grant | None = None
        try:
            if self.mcp_handler is not None and handler.path == "/mcp/pewter":
                if method != "POST":
                    raise _HttpError(405, "/mcp/pewter only accepts POST")
                from . import pewter_mcp as PM
                mcp_body = _read_http_body(handler.headers, handler.rfile, min(self.max_body_bytes, PM.MCP_MAX_BODY_BYTES))
                st_code, payload = self.mcp_handler(handler.headers, mcp_body)
                self._reply_json(handler, st_code, payload)
                return

            repo, endpoint, service = self._parse_route(handler.path)

            if endpoint == "info/refs" and method not in ("GET", "HEAD"):
                raise _HttpError(405, "info/refs only accepts GET/HEAD")
            if endpoint != "info/refs" and method != "POST":
                raise _HttpError(405, f"{endpoint} only accepts POST")

            tok, had_creds = _extract_client_token(handler.headers)
            if not had_creds:
                # Drain any body cleanly, then challenge with 401 so git invokes credential.helper.
                _read_http_body(handler.headers, handler.rfile, self.max_body_bytes)
                raise _HttpError(401, "authentication required", authenticate=True)

            grant = self._verify_token(tok)
            if grant is None:
                _read_http_body(handler.headers, handler.rfile, self.max_body_bytes)
                self._emit("cred_proxy.refused", {"reason": "invalid_or_expired_token", "repo": repo, "endpoint": endpoint})
                raise _HttpError(403, "invalid, expired, or revoked capability token")

            scoped = grant.for_repo(repo)
            if scoped is None:
                _read_http_body(handler.headers, handler.rfile, self.max_body_bytes)
                self._emit(
                    "cred_proxy.refused",
                    {"reason": "repo_mismatch", "repo": repo, "grant_repo": grant.repo, "grant_id": grant.id, "endpoint": endpoint},
                )
                raise _HttpError(403, f"token is not authorized for repository {repo}")
            grant = scoped   # from here on: the repo asked for, with its own prefix (upstream URL included)

            is_receive = endpoint == "git-receive-pack" or service == "git-receive-pack"
            if is_receive and not grant.branch_prefix:
                _read_http_body(handler.headers, handler.rfile, self.max_body_bytes)
                self._emit(
                    "cred_proxy.refused",
                    {"reason": "read_only_grant", "repo": repo, "grant_id": grant.id, "endpoint": endpoint},
                )
                raise _HttpError(403, "grant is read-only (pushing disabled)")

            body = _read_http_body(handler.headers, handler.rfile, self.max_body_bytes) if method == "POST" else None
            commands: list[RefCommand] = []

            if endpoint == "git-upload-pack":
                ctype = (handler.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ctype != "application/x-git-upload-pack-request":
                    raise _HttpError(415, "expected Content-Type: application/x-git-upload-pack-request")
            elif endpoint == "git-receive-pack":
                ctype = (handler.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ctype != "application/x-git-receive-pack-request":
                    raise _HttpError(415, "expected Content-Type: application/x-git-receive-pack-request")
                assert body is not None
                try:
                    commands = check_receive_pack_refs(
                        body,
                        grant.branch_prefix,
                        allow_delete=grant.allow_delete,
                    )
                except RefGuardError as exc:
                    self._emit(
                        "cred_proxy.refused",
                        {"reason": str(exc), "repo": repo, "grant_id": grant.id, "endpoint": endpoint},
                    )
                    raise _HttpError(403, f"push refused by credential proxy: {exc}") from None

            self._forward_upstream(handler, method, grant, endpoint, service, body, commands)
        except _HttpError as err:
            self._reply_error(handler, err.status, err.message, authenticate=err.authenticate)
        except BrokenPipeError:
            return

    def _forward_upstream(
        self,
        handler: BaseHTTPRequestHandler,
        method: str,
        grant: Grant,
        endpoint: str,
        service: str | None,
        body: bytes | None,
        commands: list[RefCommand],
    ) -> None:
        # Construct the upstream URL strictly from `grant.repo` and the allowlisted endpoint/service.
        repo_seg = f"{grant.repo}.git" if self.git_suffix else grant.repo
        url = f"{self.upstream_base}/{repo_seg}/{endpoint}"
        if service is not None:
            url += f"?service={service}"

        up_headers: dict[str, str] = {
            "User-Agent": handler.headers.get("User-Agent") or provider.USER_AGENT,
            "Accept": handler.headers.get("Accept") or "*/*",
        }
        auth_hdr = self._upstream_auth_header()
        if auth_hdr:
            up_headers["Authorization"] = auth_hdr

        # Allow Git protocol v2 on read-only upload-pack only; never on receive-pack so ref framing is always v0/v1.
        is_upload = endpoint == "git-upload-pack" or service == "git-upload-pack"
        git_proto = handler.headers.get("Git-Protocol")
        if is_upload and git_proto and re.fullmatch(r"version=[012]", git_proto.strip()):
            up_headers["Git-Protocol"] = git_proto.strip()

        if body is not None:
            up_headers["Content-Type"] = (
                "application/x-git-upload-pack-request"
                if endpoint == "git-upload-pack"
                else "application/x-git-receive-pack-request"
            )
            up_headers["Content-Length"] = str(len(body))

        req = urllib.request.Request(url, data=body, headers=up_headers, method=method)
        status: int
        resp_headers: list[tuple[str, str]]
        resp_body: bytes
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                status = int(resp.status)
                resp_headers = list(resp.headers.items())
                resp_body = resp.read()
        except urllib.error.HTTPError as err:
            try:
                if 300 <= err.code < 400:
                    self._emit(
                        "cred_proxy.refused",
                        {"reason": f"upstream_redirect_{err.code}", "repo": grant.repo, "grant_id": grant.id, "endpoint": endpoint},
                    )
                    self._reply_error(handler, 502, f"upstream returned redirect ({err.code}), refused for credential safety")
                    return
                status = int(err.code)
                resp_headers = list(err.headers.items()) if err.headers else []
                resp_body = err.read()
            finally:
                err.close()
        except (urllib.error.URLError, OSError) as exc:
            self._reply_error(handler, 502, f"upstream unreachable: {exc}")
            return

        if endpoint == "git-receive-pack" and commands:
            self._emit(
                "cred_proxy.push",
                {
                    "repo": grant.repo,
                    "grant_id": grant.id,
                    "status": status,
                    "refs": [{"old": c.old_oid, "new": c.new_oid, "ref": c.refname} for c in commands],
                },
            )

        handler.send_response(status)
        forwarded_ct = False
        for k, v in resp_headers:
            kl = k.lower()
            if kl in ("content-type", "cache-control", "pragma", "expires"):
                handler.send_header(k, v)
                if kl == "content-type":
                    forwarded_ct = True
        if not forwarded_ct:
            handler.send_header("Content-Type", "application/octet-stream")
        handler.send_header("Content-Length", str(len(resp_body)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        if method != "HEAD" and resp_body:
            handler.wfile.write(resp_body)
