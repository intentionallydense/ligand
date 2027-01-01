"""Tests for `ligand.cred_proxy`:
1. Unit & adversarial pkt-line tests for `check_receive_pack_refs` (`refs/heads/ligand/*` allowlist,
   `main`/tags/deletes/`..`/`.lock`/control chars/multi-ref smuggling/push-cert/shallow pushes/truncated packets).
2. HTTP protocol hardening tests (gzip & zip-bomb cap, chunked Transfer-Encoding, Content-Length+TE smuggling,
   cross-repo rejection, path traversal `%2e%2e`, expired & revoked tokens, read-only grants, redirect refusal,
   and upstream credential stripping/injection).
3. Real `git` CLI + `/usr/lib/git-core/git-http-backend` end-to-end tests:
   - `git clone` via `LIGAND_PROXY_URL` + `LIGAND_PROXY_TOKEN` credential helper (zero token on disk in `.git/config`)
   - `git clone --depth=1` shallow clone + `git push origin HEAD:refs/heads/ligand/shallow-fix`
   - `git push origin HEAD:refs/heads/ligand/job-1` succeeds and lands in upstream bare repo
   - `git push origin HEAD:refs/heads/main`, `git push --tags`, `git push origin :refs/heads/ligand/job-1`,
     and multi-ref `git push origin HEAD:refs/heads/ligand/ok HEAD:refs/heads/main` all fail with HTTP 403 and leave
     upstream `main` and tags completely untouched.
"""
from __future__ import annotations

import base64
import gzip
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import cred_proxy as CP  # noqa: E402

ZERO40 = "0" * 40
OID_A = "a" * 40
OID_B = "b" * 40


def pkt(payload: bytes) -> bytes:
    return f"{len(payload) + 4:04x}".encode("ascii") + payload


def make_receive_body(lines: list[bytes], pack: bytes = b"PACK\x00\x00\x00\x02\x00\x00\x00\x00") -> bytes:
    return b"".join(pkt(ln) for ln in lines) + b"0000" + pack


def git_http_backend_path() -> str | None:
    try:
        ep = subprocess.run(["git", "--exec-path"], capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    cand = os.path.join(ep, "git-http-backend")
    return cand if os.path.isfile(cand) and os.access(cand, os.X_OK) else None


class _LocalGitUpstream:
    """Real `git-http-backend` HTTP server requiring `tin`'s secret upstream auth header."""

    def __init__(self, git_project_root: str, required_secret: str = "ghs_real_host_secret_999"):
        self.root = git_project_root
        self.expected_auth = "Basic " + base64.b64encode(f"x-access-token:{required_secret}".encode()).decode("ascii")
        self.backend = git_http_backend_path()
        assert self.backend is not None
        self.seen_requests: list[tuple[str, str, str | None]] = []
        self._server: ThreadingHTTPServer | None = None

    def start(self) -> _LocalGitUpstream:
        up = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                up._serve(self)

            def do_POST(self) -> None:
                up._serve(self)

            def log_message(self, fmt: str, *args) -> None:
                return

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._server = Server(("127.0.0.1", 0), Handler)
        import threading

        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    @property
    def base_url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._thread.join(timeout=5.0)
            self._server = None

    def _serve(self, h: BaseHTTPRequestHandler) -> None:
        auth = h.headers.get("Authorization")
        path_part, _, query = h.path.partition("?")
        self.seen_requests.append((h.command, path_part, auth))
        if auth != self.expected_auth:
            body = b"upstream bad auth\n"
            h.send_response(401)
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body)
            return

        cl = int(h.headers.get("Content-Length") or "0")
        req_body = h.rfile.read(cl) if cl else b""
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_PROJECT_ROOT": self.root,
            "GIT_HTTP_EXPORT_ALL": "1",
            "PATH_INFO": path_part,
            "QUERY_STRING": query,
            "REQUEST_METHOD": h.command,
            "CONTENT_TYPE": h.headers.get("Content-Type") or "",
            "CONTENT_LENGTH": str(len(req_body)),
            "REMOTE_USER": "ligand-host",
            "REMOTE_ADDR": "127.0.0.1",
        }
        gp = h.headers.get("Git-Protocol")
        if gp:
            env["GIT_PROTOCOL"] = gp
        proc = subprocess.run([self.backend], input=req_body, env=env, capture_output=True, timeout=30)
        raw_out = proc.stdout
        sep = b"\r\n\r\n" if b"\r\n\r\n" in raw_out else b"\n\n"
        hdr_block, _, out_body = raw_out.partition(sep)
        status = 200
        out_headers: list[tuple[str, str]] = []
        for line in hdr_block.decode("latin-1").splitlines():
            if not line.strip():
                continue
            k, _, v = line.partition(":")
            v = v.strip()
            if k.lower() == "status":
                status = int(v.split()[0])
            else:
                out_headers.append((k, v))
        h.send_response(status)
        for k, v in out_headers:
            if k.lower() not in ("transfer-encoding", "content-length", "connection"):
                h.send_header(k, v)
        h.send_header("Content-Length", str(len(out_body)))
        h.send_header("Connection", "close")
        h.end_headers()
        h.wfile.write(out_body)


class RefGuardUnitTests(unittest.TestCase):
    def test_allows_valid_ligand_branches_and_shallow_prefix(self):
        body = make_receive_body(
            [
                f"shallow {OID_A}\n".encode(),
                f"{ZERO40} {OID_B} refs/heads/ligand/job-42\x00report-status side-band-64k agent=git/2.45\n".encode(),
                f"{OID_A} {OID_B} refs/heads/ligand/sub/part-2".encode(),
            ]
        )
        cmds = CP.check_receive_pack_refs(body)
        self.assertEqual(
            cmds,
            [
                CP.RefCommand(ZERO40, OID_B, "refs/heads/ligand/job-42"),
                CP.RefCommand(OID_A, OID_B, "refs/heads/ligand/sub/part-2"),
            ],
        )

    def test_exact_per_job_branch_prefix_blocks_sibling_job_branches_and_allows_force_push_to_own_branch(self):
        # Per-job grant `branch_prefix='refs/heads/ligand/job-42'` (no trailing slash):
        # allows exact `refs/heads/ligand/job-42` and `refs/heads/ligand/job-42/sub`,
        # blocks `refs/heads/ligand/job-99` AND prefix-collision `refs/heads/ligand/job-420`!
        prefix = "refs/heads/ligand/job-42"
        for ok_ref in ("refs/heads/ligand/job-42", "refs/heads/ligand/job-42/step-2"):
            body = make_receive_body([f"{OID_A} {OID_B} {ok_ref}\x00report-status".encode()])
            cmds = CP.check_receive_pack_refs(body, branch_prefix=prefix)
            self.assertEqual(cmds[0].refname, ok_ref)
        for nope_ref in ("refs/heads/ligand/job-99", "refs/heads/ligand/job-420", "refs/heads/ligand/", "refs/heads/main"):
            body = make_receive_body([f"{OID_A} {OID_B} {nope_ref}\x00report-status".encode()])
            with self.assertRaises(CP.RefGuardError, msg=nope_ref):
                CP.check_receive_pack_refs(body, branch_prefix=prefix)

    def test_rejects_main_tags_pull_empty_leaf_and_traversal(self):
        bad_refs = [
            "refs/heads/main",
            "refs/heads/master",
            "refs/tags/v1.0.0",
            "refs/heads/ligand/",
            "refs/heads/ligand",
            "refs/heads/ligand/../main",
            "refs/heads/ligand/job..2",
            "refs/heads/ligand/.hidden",
            "refs/heads/ligand/foo.lock",
            "refs/heads/ligand/foo@{0}",
            "refs/heads/ligand/foo\\bar",
            "refs/heads/ligand/foo:bar",
            "refs/heads/ligand/foo bar",
        ]
        for ref in bad_refs:
            with self.subTest(ref=ref):
                body = make_receive_body([f"{ZERO40} {OID_B} {ref}\x00report-status".encode()])
                with self.assertRaises(CP.RefGuardError):
                    CP.check_receive_pack_refs(body)

    def test_rejects_second_command_smuggling_main_after_allowed_first_command(self):
        body = make_receive_body(
            [
                f"{ZERO40} {OID_B} refs/heads/ligand/clean\x00report-status atomic".encode(),
                f"{OID_A} {OID_B} refs/heads/main".encode(),
            ]
        )
        with self.assertRaises(CP.RefGuardError) as ctx:
            CP.check_receive_pack_refs(body)
        self.assertIn("refs/heads/main", str(ctx.exception))

    def test_rejects_ref_delete_by_default_and_allows_when_opted_in(self):
        del_body = make_receive_body([f"{OID_A} {ZERO40} refs/heads/ligand/job-1\x00report-status".encode()], pack=b"")
        with self.assertRaises(CP.RefGuardError):
            CP.check_receive_pack_refs(del_body)
        cmds = CP.check_receive_pack_refs(del_body, allow_delete=True)
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0].new_oid, ZERO40)

    def test_rejects_push_cert_zero_commands_nul_smuggling_and_truncation(self):
        # push-cert
        with self.assertRaises(CP.RefGuardError):
            CP.check_receive_pack_refs(make_receive_body([b"push-cert\x00report-status\n"]))
        # exact 4-byte `0000` is git's `remote-curl.c:probe_rpc()` pre-chunked auth probe (updates zero refs)
        self.assertEqual(CP.check_receive_pack_refs(b"0000"), [])
        # zero commands before 0000 WITH trailing payload is rejected
        with self.assertRaises(CP.RefGuardError):
            CP.check_receive_pack_refs(b"0000PACK")
        # missing 0000 flush
        with self.assertRaises(CP.RefGuardError):
            CP.check_receive_pack_refs(pkt(f"{ZERO40} {OID_B} refs/heads/ligand/x\x00report-status".encode()))
        # NUL byte hiding a second ref or trailing junk on command 2
        with self.assertRaises(CP.RefGuardError):
            CP.check_receive_pack_refs(
                make_receive_body(
                    [
                        f"{ZERO40} {OID_B} refs/heads/ligand/a\x00report-status".encode(),
                        f"{ZERO40} {OID_B} refs/heads/ligand/b\x00refs/heads/main".encode(),
                    ]
                )
            )
        # special delimiter packet 0001
        with self.assertRaises(CP.RefGuardError):
            CP.check_receive_pack_refs(b"00010000")


class GrantScopeTests(unittest.TestCase):
    def test_repo_names_match_without_case_and_the_own_repo_never_widens(self):   # Mica 01-01
        g = CP.Grant(id="a" * 12, token="t", repo="Owner/Widget", branch_prefix="refs/heads/ligand/x", expires_at=1e18,
                     extra_repos=("owner/Fresh",))
        self.assertIs(g.for_repo("owner/widget"), g)
        self.assertEqual(g.for_repo("OWNER/WIDGET").branch_prefix, "refs/heads/ligand/x")
        f = g.for_repo("owner/fresh")
        self.assertEqual((f.repo, f.branch_prefix, f.allow_delete), ("owner/Fresh", "refs/heads/", False))
        self.assertIsNone(g.for_repo("owner/other"))
        with CP.CredProxy(upstream_auth="") as p:
            gr = p.grant("Owner/Widget", extra_repos=["owner/widget", "owner/FRESH", "owner/fresh"])
            self.assertEqual(gr.extra_repos, ("owner/FRESH",))          # its own repo in any case is never an extra
            self.assertTrue(p.add_repo(gr.id, "OWNER/WIDGET"))
            self.assertEqual(p._grants[gr.id].extra_repos, ("owner/FRESH",))
            self.assertEqual(p._grants[gr.id].for_repo("owner/widget").branch_prefix, "refs/heads/ligand/")


class ProtocolHardeningTests(unittest.TestCase):
    def test_non_loopback_bind_refused_by_default(self):
        with self.assertRaises(ValueError):
            CP.CredProxy(host="0.0.0.0")

    def test_gzip_chunked_smuggling_zip_bomb_and_redirect_refusal(self):
        events: list[tuple[str, dict]] = []
        captured: list[tuple[str, dict, bytes]] = []

        class FakeUpstream(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if "redirect" in self.path:
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:1/leak")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                out = b"001e# service=git-upload-pack\n0000"
                self.send_response(200)
                self.send_header("Content-Type", "application/x-git-upload-pack-advertisement")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def do_POST(self) -> None:
                cl = int(self.headers.get("Content-Length") or "0")
                b = self.rfile.read(cl)
                captured.append((self.path, dict(self.headers.items()), b))
                out = b"000eunpack ok\n0000"
                self.send_response(200)
                self.send_header("Content-Type", "application/x-git-receive-pack-result")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, fmt: str, *args) -> None:
                return

        class UServer(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        up = UServer(("127.0.0.1", 0), FakeUpstream)
        import threading

        up_th = threading.Thread(target=up.serve_forever, daemon=True)
        up_th.start()
        try:
            up_base = f"http://127.0.0.1:{up.server_address[1]}"
            with CP.CredProxy(
                upstream_base=up_base,
                token_fn=lambda: "ghp_host_secret_abc",
                max_body_bytes=32 * 1024,
                on_event=lambda k, d: events.append((k, d)),
            ) as proxy:
                g = proxy.grant("owner/myrepo")

                # 1. Valid gzipped + chunked git-receive-pack succeeds, upstream receives plain decoded bytes + host auth
                valid_raw = make_receive_body([f"{ZERO40} {OID_B} refs/heads/ligand/job-9\x00report-status".encode()])
                gz = gzip.compress(valid_raw)
                conn = HTTPConnection("127.0.0.1", proxy.port, timeout=10)
                try:
                    conn.putrequest("POST", "/git/owner/myrepo.git/git-receive-pack")
                    conn.putheader("Authorization", f"Bearer {g.token}")
                    conn.putheader("Content-Type", "application/x-git-receive-pack-request")
                    conn.putheader("Content-Encoding", "gzip")
                    conn.putheader("Transfer-Encoding", "chunked")
                    conn.putheader("Git-Protocol", "version=2")
                    conn.endheaders()
                    mid = len(gz) // 2
                    for part in (gz[:mid], gz[mid:]):
                        conn.send(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
                    conn.send(b"0\r\n\r\n")
                    resp = conn.getresponse()
                    resp.read()
                    self.assertEqual(resp.status, 200)
                finally:
                    conn.close()

                self.assertEqual(len(captured), 1)
                up_path, up_hdrs, up_body = captured[0]
                self.assertEqual(up_path, "/owner/myrepo.git/git-receive-pack")
                self.assertEqual(up_body, valid_raw)
                self.assertNotIn("Content-Encoding", up_hdrs)
                self.assertNotIn("Git-Protocol", up_hdrs)  # stripped on receive-pack!
                self.assertNotIn(g.token, str(up_hdrs))
                self.assertEqual(
                    up_hdrs["Authorization"],
                    "Basic " + base64.b64encode(b"x-access-token:ghp_host_secret_abc").decode("ascii"),
                )

                # 2. Gzipped forbidden push to refs/heads/main is rejected 403 BEFORE touching upstream
                bad_gz = gzip.compress(make_receive_body([f"{ZERO40} {OID_B} refs/heads/main\x00report-status".encode()]))
                req = urllib.request.Request(
                    f"{proxy.base_url}/git/owner/myrepo.git/git-receive-pack",
                    data=bad_gz,
                    headers={
                        "Authorization": f"Bearer {g.token}",
                        "Content-Type": "application/x-git-receive-pack-request",
                        "Content-Encoding": "gzip",
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=10)
                ctx.exception.close()
                self.assertEqual(ctx.exception.code, 403)
                self.assertEqual(len(captured), 1)  # upstream untouched!

                # 3. Gzip bomb > max_body_bytes (32 KiB) is stopped with 413
                bomb = gzip.compress(b"A" * (128 * 1024))
                req_bomb = urllib.request.Request(
                    f"{proxy.base_url}/git/owner/myrepo.git/git-receive-pack",
                    data=bomb,
                    headers={
                        "Authorization": f"Bearer {g.token}",
                        "Content-Type": "application/x-git-receive-pack-request",
                        "Content-Encoding": "gzip",
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_bomb, timeout=10)
                ctx.exception.close()
                self.assertEqual(ctx.exception.code, 413)
                self.assertEqual(len(captured), 1)

                # 4. Path traversal / URL-encoding tricks / cross-repo / missing auth
                for bad_url, expected_code in (
                    (f"{proxy.base_url}/git/owner/other.git/info/refs?service=git-upload-pack", 403),
                    (f"{proxy.base_url}/git/owner/%2e%2e/other.git/info/refs?service=git-upload-pack", 400),
                    (f"{proxy.base_url}/git/owner/myrepo.git/HEAD", 404),
                    (f"{proxy.base_url}/git/owner/myrepo.git/info/refs?service=git-upload-pack&extra=1", 403),
                ):
                    r = urllib.request.Request(bad_url, headers={"Authorization": f"Bearer {g.token}"})
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(r, timeout=10)
                    ctx.exception.close()
                    self.assertEqual(ctx.exception.code, expected_code, bad_url)

                # 5. Upstream 302 redirect is refused (502) without following Location
                g_redir = proxy.grant("owner/redirect")
                r_redir = urllib.request.Request(
                    f"{proxy.base_url}/git/owner/redirect.git/info/refs?service=git-upload-pack",
                    headers={"Authorization": f"Bearer {g_redir.token}"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(r_redir, timeout=10)
                ctx.exception.close()
                self.assertEqual(ctx.exception.code, 502)

                # 6. Revoked token immediately fails 403
                self.assertTrue(proxy.revoke(g.token))
                r_rev = urllib.request.Request(
                    f"{proxy.base_url}/git/owner/myrepo.git/info/refs?service=git-upload-pack",
                    headers={"Authorization": f"Bearer {g.token}"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(r_rev, timeout=10)
                ctx.exception.close()
                self.assertEqual(ctx.exception.code, 403)
        finally:
            up.shutdown()
            up.server_close()
            up_th.join(timeout=5.0)


@unittest.skipUnless(shutil.which("git") and git_http_backend_path(), "git and git-http-backend required")
class RealGitEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="ligand-cred-proxy-")
        self.up_root = os.path.join(self.tmp, "upstream")
        os.makedirs(os.path.join(self.up_root, "owner"), exist_ok=True)
        self.bare_repo = os.path.join(self.up_root, "owner", "widget.git")
        self.other_repo = os.path.join(self.up_root, "owner", "secret.git")

        for bare in (self.bare_repo, self.other_repo):
            subprocess.run(["git", "init", "--bare", "--initial-branch=main", bare], check=True, capture_output=True)
            subprocess.run(["git", "-C", bare, "config", "http.receivepack", "true"], check=True)

        # Seed initial commit + tag v0.1 on `owner/widget.git`
        seed = os.path.join(self.tmp, "seed")
        subprocess.run(["git", "clone", self.bare_repo, seed], check=True, capture_output=True)
        self._git(seed, "config", "user.name", "Seed")
        self._git(seed, "config", "user.email", "seed@example.com")
        with open(os.path.join(seed, "README.md"), "w") as f:
            f.write("# Widget\n")
        self._git(seed, "add", "README.md")
        self._git(seed, "commit", "-m", "initial main commit")
        self._git(seed, "tag", "v0.1")
        self._git(seed, "push", "origin", "main", "--tags")
        self.initial_main_sha = self._git(self.bare_repo, "rev-parse", "refs/heads/main").stdout.strip()

        self.upstream = _LocalGitUpstream(self.up_root, required_secret="ghs_tin_real_secret").start()
        self.events: list[tuple[str, dict]] = []
        self.proxy = CP.CredProxy(
            upstream_base=self.upstream.base_url,
            token_fn=lambda: "ghs_tin_real_secret",
            on_event=lambda k, d: self.events.append((k, d)),
        ).start()

    def tearDown(self) -> None:
        self.proxy.close()
        self.upstream.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _git(self, cwd: str, *args: str, env_extra: dict[str, str] | None = None, check: bool = True):
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": self.tmp,
            "GIT_TERMINAL_PROMPT": "0",
            **(env_extra or {}),
        }
        return subprocess.run(["git", "-C", cwd, *args], env=env, capture_output=True, text=True, check=check, timeout=30)

    def test_a_repo_the_job_made_takes_any_branch_but_nothing_else_widens(self):
        """create_repo (Sylvia 01-01): the job's own grant may push main to a repo it made; its project repo stays
        ligand/-only, other repos stay shut, and tags and deletes are refused in the new one too."""
        fresh = os.path.join(self.up_root, "owner", "fresh.git")
        subprocess.run(["git", "init", "--bare", "--initial-branch=main", fresh], check=True, capture_output=True)
        subprocess.run(["git", "-C", fresh, "config", "http.receivepack", "true"], check=True)
        grant = self.proxy.grant("owner/widget", branch_prefix="refs/heads/ligand/job-5")
        env = grant.vm_env()
        work = os.path.join(self.tmp, "new-project")
        os.makedirs(work)
        self._git(work, "init", "-q", "-b", "main")
        self._git(work, "config", "credential.helper", grant.git_credential_helper())
        self._git(work, "config", "user.name", "VM")
        self._git(work, "config", "user.email", "vm@ligand.local")
        with open(os.path.join(work, "a.txt"), "w") as f:
            f.write("a\n")
        self._git(work, "add", "a.txt")
        self._git(work, "commit", "-qm", "first")
        url = f"{grant.proxy_url}/git/owner/fresh.git"
        before = self._git(work, "push", url, "HEAD:refs/heads/main", env_extra=env, check=False)
        self.assertNotEqual(before.returncode, 0)                    # not until it's made for this job
        self.assertIn("403", before.stderr)

        self.assertTrue(self.proxy.add_repo(grant.id, "owner/fresh"))
        ok = self._git(work, "push", url, "HEAD:refs/heads/main", env_extra=env)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        head = self._git(work, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(self._git(fresh, "rev-parse", "refs/heads/main").stdout.strip(), head)
        self.assertEqual(self._git(work, "push", url, "HEAD:refs/heads/dev", env_extra=env).returncode, 0)

        self._git(work, "tag", "v1")
        tag = self._git(work, "push", url, "refs/tags/v1", env_extra=env, check=False)
        self.assertNotEqual(tag.returncode, 0)
        self.assertIn("403", tag.stderr)
        gone = self._git(work, "push", url, ":refs/heads/dev", env_extra=env, check=False)
        self.assertNotEqual(gone.returncode, 0)
        self.assertEqual(self._git(fresh, "rev-parse", "--verify", "refs/heads/dev", check=False).returncode, 0)

        widget = self._git(work, "push", "--force", f"{grant.proxy_url}/git/owner/widget.git", "HEAD:refs/heads/main", env_extra=env, check=False)
        self.assertNotEqual(widget.returncode, 0)                    # the project repo keeps its narrow prefix
        self.assertIn("403", widget.stderr)
        self.assertEqual(self._git(self.bare_repo, "rev-parse", "refs/heads/main").stdout.strip(), self.initial_main_sha)
        other = self._git(work, "push", "--force", f"{grant.proxy_url}/git/owner/secret.git", "HEAD:refs/heads/main", env_extra=env, check=False)
        self.assertNotEqual(other.returncode, 0)
        self.assertIn("403", other.stderr)

        # a grant made again (reattach, resize) carries it; a revoked one doesn't
        again = self.proxy.grant("owner/widget", branch_prefix="refs/heads/ligand/job-5", extra_repos=["owner/fresh"])
        self.proxy.revoke(grant.id)
        self.assertFalse(self.proxy.add_repo(grant.id, "owner/other"))
        self.assertEqual(self._git(work, "push", url, "HEAD:refs/heads/again", env_extra=again.vm_env()).returncode, 0)
        dead = self._git(work, "push", url, "HEAD:refs/heads/late", env_extra=env, check=False)
        self.assertNotEqual(dead.returncode, 0)

    def test_real_git_clone_push_ligand_branch_and_block_main_tags_deletes_and_other_repo(self):
        grant = self.proxy.grant("owner/widget", branch_prefix="refs/heads/ligand/job-77")
        self.assertTrue(grant.proxy_url.startswith("http://127.0.0.1:"))
        self.assertIn(f"x-access-token:{grant.token}@127.0.0.1:", grant.repo_url)
        vm_env = grant.vm_env()
        helper_cfg = f"credential.helper={grant.git_credential_helper()}"

        # 1. Clone inside the "VM" using only LIGAND_PROXY_URL + LIGAND_PROXY_TOKEN (no token embedded in URL!)
        work = os.path.join(self.tmp, "vm-work")
        os.makedirs(work, exist_ok=True)
        clone_res = subprocess.run(
            ["git", "-c", helper_cfg, "clone", grant.remote_url(), work],
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": self.tmp, "GIT_TERMINAL_PROMPT": "0", **vm_env},
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(clone_res.returncode, 0, clone_res.stderr)
        with open(os.path.join(work, ".git", "config")) as f:
            git_cfg_text = f.read()
        self.assertNotIn(grant.token, git_cfg_text)
        self.assertNotIn("ghs_tin_real_secret", git_cfg_text)

        self._git(work, "config", "credential.helper", grant.git_credential_helper())
        self._git(work, "config", "user.name", "VM Worker")
        self._git(work, "config", "user.email", "vm@ligand.local")

        # Make a commit on local branch `ligand/job-77`
        self._git(work, "checkout", "-b", "ligand/job-77")
        with open(os.path.join(work, "feature.py"), "w") as f:
            f.write("VALUE = 77\n")
        self._git(work, "add", "feature.py")
        self._git(work, "commit", "-m", "implement feature 77")
        new_sha = self._git(work, "rev-parse", "HEAD").stdout.strip()

        # 2. Allowed push to `refs/heads/ligand/job-77` succeeds cleanly!
        ok_push = self._git(work, "push", "origin", "HEAD:refs/heads/ligand/job-77", env_extra=vm_env)
        self.assertEqual(ok_push.returncode, 0, ok_push.stderr)
        self.assertEqual(self._git(self.bare_repo, "rev-parse", "refs/heads/ligand/job-77").stdout.strip(), new_sha)

        # 2b. Force-push (non-ff) to THIS job's own branch (`refs/heads/ligand/job-77`) succeeds,
        # while pushing or force-pushing to ANOTHER job's branch (`refs/heads/ligand/job-other`) is refused 403!
        self._git(work, "commit", "--amend", "-m", "implement feature 77 (amended)")
        amended_sha = self._git(work, "rev-parse", "HEAD").stdout.strip()
        self.assertNotEqual(amended_sha, new_sha)
        force_own = self._git(work, "push", "--force", "origin", "HEAD:refs/heads/ligand/job-77", env_extra=vm_env)
        self.assertEqual(force_own.returncode, 0, force_own.stderr)
        self.assertEqual(self._git(self.bare_repo, "rev-parse", "refs/heads/ligand/job-77").stdout.strip(), amended_sha)
        new_sha = amended_sha

        bad_sibling = self._git(work, "push", "--force", "origin", "HEAD:refs/heads/ligand/job-other", env_extra=vm_env, check=False)
        self.assertNotEqual(bad_sibling.returncode, 0)
        self.assertIn("403", bad_sibling.stderr)

        # Widen grant for the remaining multi-branch namespace tests (`refs/heads/ligand/`)
        grant = self.proxy.grant("owner/widget", branch_prefix="refs/heads/ligand/")
        vm_env = grant.vm_env()

        # 3. Forbidden push to `refs/heads/main` fails 403 and leaves upstream `main` untouched!
        bad_main = self._git(work, "push", "origin", "HEAD:refs/heads/main", env_extra=vm_env, check=False)
        self.assertNotEqual(bad_main.returncode, 0)
        self.assertIn("403", bad_main.stderr)
        self.assertEqual(self._git(self.bare_repo, "rev-parse", "refs/heads/main").stdout.strip(), self.initial_main_sha)

        # 4. Forbidden tag push fails 403 and creates no tag upstream!
        self._git(work, "tag", "v9.9.9")
        bad_tag = self._git(work, "push", "origin", "refs/tags/v9.9.9", env_extra=vm_env, check=False)
        self.assertNotEqual(bad_tag.returncode, 0)
        self.assertIn("403", bad_tag.stderr)
        tags_up = self._git(self.bare_repo, "tag", "-l").stdout.split()
        self.assertEqual(tags_up, ["v0.1"])

        # 5. Forbidden multi-ref push (`ligand/also` + `main` in one git push invocation) fails atomically at proxy!
        bad_multi = self._git(
            work,
            "push",
            "origin",
            "HEAD:refs/heads/ligand/also",
            "HEAD:refs/heads/main",
            env_extra=vm_env,
            check=False,
        )
        self.assertNotEqual(bad_multi.returncode, 0)
        self.assertIn("403", bad_multi.stderr)
        self.assertEqual(self._git(self.bare_repo, "rev-parse", "refs/heads/main").stdout.strip(), self.initial_main_sha)
        self.assertNotEqual(self._git(self.bare_repo, "rev-parse", "--verify", "refs/heads/ligand/also", check=False).returncode, 0)

        # 6. Forbidden branch deletion (`git push origin :refs/heads/ligand/job-77`) fails 403 and branch remains intact!
        bad_del = self._git(work, "push", "origin", ":refs/heads/ligand/job-77", env_extra=vm_env, check=False)
        self.assertNotEqual(bad_del.returncode, 0)
        self.assertIn("403", bad_del.stderr)
        self.assertEqual(self._git(self.bare_repo, "rev-parse", "refs/heads/ligand/job-77").stdout.strip(), new_sha)

        # 7. Cross-repo clone attempt with the widget token against `owner/secret.git` fails 403!
        other_work = os.path.join(self.tmp, "steal")
        steal_res = subprocess.run(
            ["git", "-c", helper_cfg, "clone", f"{self.proxy.base_url}/git/owner/secret.git", other_work],
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": self.tmp, "GIT_TERMINAL_PROMPT": "0", **vm_env},
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(steal_res.returncode, 0)
        self.assertIn("403", steal_res.stderr)

        # 8. Shallow clone (`--depth=1`) + push to `refs/heads/ligand/shallow-ok` succeeds!
        sh_work = os.path.join(self.tmp, "shallow-work")
        sh_clone = subprocess.run(
            ["git", "-c", helper_cfg, "clone", "--depth=1", grant.remote_url(self.proxy.port), sh_work],
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": self.tmp, "GIT_TERMINAL_PROMPT": "0", **vm_env},
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(sh_clone.returncode, 0, sh_clone.stderr)
        self._git(sh_work, "config", "credential.helper", grant.git_credential_helper())
        self._git(sh_work, "config", "user.name", "Shallow VM")
        self._git(sh_work, "config", "user.email", "shallow@ligand.local")
        with open(os.path.join(sh_work, "shallow.txt"), "w") as f:
            f.write("from shallow clone\n")
        self._git(sh_work, "add", "shallow.txt")
        self._git(sh_work, "commit", "-m", "shallow commit")
        sh_sha = self._git(sh_work, "rev-parse", "HEAD").stdout.strip()
        sh_push = self._git(sh_work, "push", "origin", "HEAD:refs/heads/ligand/shallow-ok", env_extra=vm_env)
        self.assertEqual(sh_push.returncode, 0, sh_push.stderr)
        self.assertEqual(self._git(self.bare_repo, "rev-parse", "refs/heads/ligand/shallow-ok").stdout.strip(), sh_sha)

        # 9. Chunked streaming push (`http.postBuffer=65536` with 96 KiB random payload -> probe_rpc + chunked TE)
        self._git(work, "config", "http.postBuffer", "65536")
        with open(os.path.join(work, "blob.bin"), "wb") as f:
            f.write(os.urandom(98304))
        self._git(work, "add", "blob.bin")
        self._git(work, "commit", "-m", "large chunked blob")
        blob_sha = self._git(work, "rev-parse", "HEAD").stdout.strip()
        chunked_push = self._git(work, "push", "origin", "HEAD:refs/heads/ligand/chunked-ok", env_extra=vm_env)
        self.assertEqual(chunked_push.returncode, 0, chunked_push.stderr)
        self.assertEqual(self._git(self.bare_repo, "rev-parse", "refs/heads/ligand/chunked-ok").stdout.strip(), blob_sha)

        # Chunked push to `refs/heads/main` (> http.postBuffer, after probe_rpc) is still refused 403!
        bad_chunked_main = self._git(work, "push", "origin", "HEAD:refs/heads/main", env_extra=vm_env, check=False)
        self.assertNotEqual(bad_chunked_main.returncode, 0)
        self.assertIn("403", bad_chunked_main.stderr)
        self.assertEqual(self._git(self.bare_repo, "rev-parse", "refs/heads/main").stdout.strip(), self.initial_main_sha)

        # 10. Read-only grant (`branch_prefix=None`) can fetch/clone, cannot push even to `refs/heads/ligand/*`
        ro_grant = self.proxy.grant("owner/widget", branch_prefix=None)
        ro_env = ro_grant.vm_env(self.proxy.port)
        self._git(work, "fetch", "origin", env_extra=ro_env)
        ro_push = self._git(work, "push", "origin", "HEAD:refs/heads/ligand/ro-nope", env_extra=ro_env, check=False)
        self.assertNotEqual(ro_push.returncode, 0)
        self.assertIn("403", ro_push.stderr)


if __name__ == "__main__":
    unittest.main()
