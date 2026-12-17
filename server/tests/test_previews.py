"""Previews: the proxy, tickets and logins against real sockets. The "sandbox" is this machine here; tests/test_net.py has the real network."""
import http.client
import http.server
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
from test_e2e import free_port, tmpdir  # noqa: E402
from ligand import previews as PV, tools as T  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.provider import Stub  # noqa: E402
from ligand.server import serve  # noqa: E402
from ligand.store import Store  # noqa: E402


class Dev(http.server.BaseHTTPRequestHandler):
    """A dev server that shows what it was sent."""
    protocol_version = "HTTP/1.1"
    release = threading.Event()
    left = threading.Event()

    def log_message(self, *a):
        pass

    def answer(self, code=200, body=b"", **headers):
        self.send_response(code)
        for k, v in headers.items():
            for x in v if isinstance(v, list) else [v]:
                self.send_header(k.replace("_", "-"), x)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        p = self.path.partition("?")[0]
        if p == "/ws":
            self.send_response_only(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.end_headers()
            self.wfile.write(b"first;")
            while b := self.rfile.read1(65536):
                self.wfile.write(b.upper())
            self.close_connection = True
        elif p == "/stream":
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"3\r\none\r\n")
            Dev.release.wait(10)
            self.wfile.write(b"3\r\ntwo\r\n0\r\n\r\n")
        elif p == "/silent":
            self.send_response(200)
            self.end_headers()
            self.wfile.flush()
            if not self.connection.recv(1):
                Dev.left.set()
            self.close_connection = True
        elif p == "/short":
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"only this")
            self.close_connection = True
        elif p == "/unasked":
            self.send_response_only(101)
            self.end_headers()
            self.close_connection = True
        elif p == "/deaf":      # a WebSocket that says nothing and takes nothing
            self.send_response_only(101)
            self.send_header("Upgrade", "websocket")
            self.end_headers()
            Dev.sock = self.connection
            Dev.release.wait(20)
            self.close_connection = True
        elif p == "/until-close":
            self.send_response(200)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"all of it")
            self.close_connection = True
        elif p == "/go":
            self.answer(302, Location=f"http://localhost:{self.server.server_port}/there?x=1")
        elif p == "/away":
            self.answer(302, Location=f"http://localhost:{self.server.server_port}0/")
        elif p == "/cookies":
            self.answer(200, b"ok", Set_Cookie=["a=1; Domain=example.net; Path=/", "domain=mine; domain = .example.net", "ligand-preview=mine; Path=/", "b=2; HttpOnly"], Clear_Site_Data='"cookies"')
        elif p == "/unchanged":
            self.send_response(304)
            self.end_headers()
        elif p == "/garbage":
            self.wfile.write(b"not http\r\n\r\n")
            self.close_connection = True
        else:
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n).decode()
            self.answer(200, json.dumps({"method": self.command, "path": self.path, "headers": [[k.lower(), v] for k, v in self.headers.items()], "body": body}).encode())

    do_POST = do_HEAD = do_PUT = do_OPTIONS = do_GET


class Previews(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store = Store(tmpdir())
        _, cls.key = cls.store.add_participant("sylvia", "human", "Sylvia")
        cls.agent, cls.akey = cls.store.add_participant("flash", "agent", "Flash", "stub", "ligand")
        cls.runner = Runner(cls.store, {"stub": Stub()}, {"stub": "stub"}, house_rules="/nonexistent")
        cls.port = free_port()
        cls.httpd = serve(cls.store, cls.runner, [{"id": "stub", "provider": "stub", "label": "Stub"}], "127.0.0.1", cls.port)
        # as serve() does it, without the thread: the tests do the looking
        from ligand.server import Api  # noqa: F401
        cls.pv = PV.Previews(cls.runner, f"http://*.preview.test:{cls.port}")
        cls.api = next(c.cell_contents for c in cls.httpd.RequestHandlerClass._dispatch.__closure__ if type(c.cell_contents).__name__ == "Api")
        cls.api.previews = cls.pv
        cls.dev = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Dev)
        cls.dev.daemon_threads = True
        threading.Thread(target=cls.dev.serve_forever, daemon=True).start()
        cls.dport = cls.dev.server_port
        cls.live = {}
        real = cls.runner.executor

        class Ex:
            def __call__(self, name, args, ctx):
                return T.ToolResult(True, json.dumps(cls.live), "ok") if name == "preview_ports" else real(name, args, ctx)

            def connect(self, dir, port):
                cls.asked = dir
                try:
                    s = socket.create_connection(("127.0.0.1", port), 2)
                    s.settimeout(None)      # (or a quiet stream would end by itself)
                    return s
                except OSError:
                    return None
        cls.runner.executor = Ex()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.dev.shutdown()
        cls.dev.server_close()
        cls.store.close()

    def setUp(self):
        code, _, b = self.http("POST", "/api/sessions", {"Authorization": f"Bearer {self.key}", "X-Ligand": "1"}, json.dumps(
            {"title": "t", "agent": "flash", "model": "stub", "placement": {"kind": "tin", "path": tempfile.gettempdir()}}).encode())
        self.assertEqual(code, 201, b)
        self.s = json.loads(b)
        self.host = f"p-{self.s['handle']}-{self.dport}.preview.test:{self.port}"
        self.own = f"http://{self.host}"

    def http(self, method, path, headers=None, body=None, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.putrequest(method, path, skip_host=bool(host), skip_accept_encoding=True)
            for k, v in ([("Host", host)] if host else []) + (headers if isinstance(headers, list) else list((headers or {}).items())) + (
                    [("Content-Length", str(len(body)))] if body is not None else []):
                c.putheader(k, v)
            c.endheaders(body)
            r = c.getresponse()
            return r.status, r.msg, r.read()
        finally:
            c.close()

    def ticket(self, port=None, key=None):
        return self.http("POST", f"/api/sessions/{self.s['id']}/previews/{port or self.dport}/ticket", {"Authorization": f"Bearer {key or self.key}", "X-Ligand": "1"}, b"{}")

    def enter(self):
        code, _, b = self.ticket()
        self.assertEqual(code, 200, b)
        url = json.loads(b)["url"]
        self.assertTrue(url.startswith(self.own + "/?_ticket="), url)
        code, h, _ = self.http("GET", url[len(self.own):], host=self.host)
        self.assertEqual((code, h["Location"], h["Referrer-Policy"]), (303, self.own + "/", "no-referrer"))
        c = h["Set-Cookie"]
        self.assertIn("; HttpOnly; SameSite=Lax", c)
        self.assertNotIn("Domain", c)
        return {"Cookie": c.split(";")[0]}

    def get(self, path, jar, method="GET", headers=None, body=None):
        return self.http(method, path, {**jar, **(headers or {})}, body, self.host)

    # ---- who may
    def test_ticket(self):
        url = json.loads(self.ticket()[2])["url"][len(self.own):]
        self.assertEqual(self.http("GET", url, host=self.host.replace(str(self.dport), "81", 1))[0], 403)      # for one port only; and it's spent
        self.assertEqual(self.http("GET", url, host=self.host)[0], 403)
        url = json.loads(self.ticket()[2])["url"][len(self.own):]
        code, h, _ = self.http("GET", "/a/b?x=1&" + url[2:] + "&y=%202", host=self.host)
        self.assertEqual((code, h["Location"]), (303, self.own + "/a/b?x=1&y=%202"))
        self.assertEqual(self.http("GET", url, host=self.host)[0], 403)      # once
        code, h, _ = self.http("GET", url, {"Cookie": h["Set-Cookie"].split(";")[0]}, host=self.host)      # going back to it, let in already
        self.assertEqual((code, h["Location"], h["Set-Cookie"]), (303, self.own + "/", None))
        url = json.loads(self.ticket()[2])["url"][len(self.own):]
        k = url.partition("=")[2]
        self.pv.tickets[k] = (*self.pv.tickets[k][:2], time.monotonic() - 1)
        self.assertEqual(self.http("GET", url, host=self.host)[0], 403)

    def test_only_the_owner_gets_one(self):
        self.assertEqual(self.ticket(key=self.akey)[0], 403)
        self.assertEqual(self.ticket(key="lgk_no")[0], 401)
        self.assertEqual(self.http("POST", f"/api/sessions/{self.s['id']}/previews/{self.dport}/ticket", {"Authorization": f"Bearer {self.key}"}, b"{}")[0], 403)
        for p in (free_port(), 99999):
            self.assertEqual(self.ticket(p)[0], 404)

    def test_the_same_refusal_for_all(self):
        jar = self.enter()
        want = self.http("GET", "/", host=self.host)
        self.assertEqual(want[0], 403)
        for host, j in ((self.host.replace(str(self.dport), str(free_port())), jar), (f"p-no-such-{self.dport}.preview.test:{self.port}", jar), (f"p-x.preview.test:{self.port}", jar),
                        (self.host, {"Cookie": "ligand-preview=wrong"}), (self.host.upper(), {})):
            got = self.http("GET", "/", j, host=host)
            self.assertEqual((got[0], got[2], got[1].items()), (403, want[2], want[1].items()), host)

    def test_ligand_itself_is_never_on_a_previews_name(self):
        jar, key = self.enter(), {"Authorization": f"Bearer {self.key}", "X-Ligand": "1"}
        self.assertEqual(self.http("GET", "/api/me", key, host=self.host)[0], 403)
        self.assertEqual(json.loads(self.get("/api/me", jar)[2])["path"], "/api/me")      # the dev server's
        self.assertEqual(self.http("GET", "/api/me", key, host=f"p-.preview.test:{self.port}")[0], 403)

    def test_other_pages_may_link_but_not_use(self):
        jar = self.enter()
        other = {"Origin": "http://p-other-1.preview.test", "Sec-Fetch-Site": "same-site"}
        nav = {"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "navigate"}
        ws = {"Connection": "Upgrade", "Upgrade": "websocket"}
        for m, h, code in (("GET", {}, 200), ("GET", {"Sec-Fetch-Site": "same-origin"}, 200), ("GET", {"Sec-Fetch-Site": "none"}, 200), ("GET", {**nav, "Sec-Fetch-Dest": "document"}, 200),
                           ("POST", {"Origin": self.own, "Sec-Fetch-Site": "same-origin"}, 200), ("GET", {"Sec-Fetch-Site": "same-site"}, 403), ("GET", other, 403),
                           ("GET", {**nav, "Sec-Fetch-Dest": "iframe"}, 403), ("POST", {**nav, "Sec-Fetch-Dest": "document"}, 403), ("POST", {"Origin": "null"}, 403), ("GET", {"Origin": other["Origin"]}, 403),
                           ("POST", {"Origin": other["Origin"]}, 403), ("GET", {**ws, "Origin": other["Origin"]}, 403), ("GET", {**ws, "Origin": self.own + ".evil"}, 403), ("GET", {"Origin": self.own + "/x"}, 403)):
            self.assertEqual(self.get("/", jar, m, h)[0], code, (m, h))

    # ---- what goes through
    def test_to_the_dev_server(self):
        jar = self.enter()
        got = json.loads(self.get("/a?b=%2F", {"Cookie": jar["Cookie"] + "; mine=1; odd name=2"}, "POST", {
            "Origin": self.own, "Referer": self.own + "/x", "X-Forwarded-Host": "lies", "X-Thing": "yes", "Connection": "X-Hop, keep-alive", "X-Hop": "no"}, b"hello")[2])
        self.assertEqual((got["method"], got["path"], got["body"]), ("POST", "/a?b=%2F", "hello"))
        hs = got["headers"]
        h = dict(hs)
        local = f"http://localhost:{self.dport}"
        self.assertEqual((h["host"], h["origin"], h["referer"], h["x-thing"], h["x-forwarded-host"], h["x-forwarded-proto"], h["cookie"]),
                         (local[7:], local, local + "/x", "yes", self.host, "http", "mine=1; odd name=2"))
        self.assertNotIn("x-hop", h)
        self.assertEqual(len(hs), len(h), "nothing twice")
        self.assertNotIn(jar["Cookie"].partition("=")[2], json.dumps(got))
        got = json.loads(self.get("/", jar, "GET", {"Referer": "http://elsewhere.example/"})[2])
        self.assertEqual(dict(got["headers"])["referer"], "http://elsewhere.example/")
        self.assertNotIn("cookie", dict(got["headers"]))

    def test_from_the_dev_server(self):
        jar = self.enter()
        self.assertEqual(self.get("/go", jar)[1]["Location"], self.own + "/there?x=1")
        self.assertEqual(self.get("/away", jar)[1]["Location"], f"http://localhost:{self.dport}0/")
        _, h, _ = self.get("/cookies", jar)
        self.assertEqual(h.get_all("Set-Cookie"), ["a=1; Path=/", "domain=mine", "b=2; HttpOnly"])
        self.assertIsNone(h["Clear-Site-Data"])
        self.assertEqual(self.get("/until-close", jar)[2], b"all of it")
        code, h, b = self.get("/unchanged", jar)
        self.assertEqual((code, b), (304, b""))
        code, h, b = self.get("/", jar, "HEAD")
        self.assertEqual((code, b, int(h["Content-Length"]) > 10), (200, b"", True))
        with self.assertRaises(http.client.IncompleteRead):      # half an answer must not pass for a whole one
            self.get("/short", jar)
        self.assertEqual(self.get("/", jar, "OPTIONS")[0], 200)

    def test_one_connection_for_more(self):
        jar = self.enter()
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        Dev.release.set()
        for m, p, body in (("GET", "/a", None), ("POST", "/b", b"x" * 100000), ("GET", "/stream", None), ("HEAD", "/", None), ("GET", "/unchanged", None), ("GET", "/c", None)):
            c.request(m, p, body, {**jar, "Host": self.host})
            first = c.sock if p == "/a" else first
            r = c.getresponse()
            r.read()
            self.assertIn(r.status, (200, 304))
            self.assertIs(c.sock, first, p)
        c.close()

    def test_stream_comes_as_it_is_said(self):
        jar = self.enter()
        Dev.release.clear()
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET", "/stream", headers={**jar, "Host": self.host})
        r = c.getresponse()
        self.assertEqual(r.read1(100), b"one")
        Dev.release.set()
        self.assertEqual(r.read(), b"two")
        c.close()

    def test_old_http_gets_it_without_chunks(self):
        jar = self.enter()
        Dev.release.set()
        with socket.create_connection(("127.0.0.1", self.port), 5) as s:
            s.sendall(f"GET /stream HTTP/1.0\r\nHost: {self.host}\r\nCookie: {jar['Cookie']}\r\n\r\n".encode())
            got = b""
            while b := s.recv(1000):
                got += b
        self.assertTrue(got.endswith(b"\r\n\r\nonetwo"), got)

    def test_a_browser_that_leaves_ends_it(self):
        jar = self.enter()
        Dev.left.clear()
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET", "/silent", headers={**jar, "Host": self.host})
        c.getresponse()
        self.assertFalse(Dev.left.wait(0.3))
        c.sock and c.sock.shutdown(socket.SHUT_RDWR)
        c.close()
        self.assertTrue(Dev.left.wait(3))

    def test_websocket(self):
        jar = self.enter()
        with socket.create_connection(("127.0.0.1", self.port), 5) as s:
            s.sendall(f"GET /ws HTTP/1.1\r\nHost: {self.host}\r\nOrigin: {self.own}\r\nConnection: keep-alive, Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Key: k\r\n"
                      f"Cookie: {jar['Cookie']}\r\n\r\nearly;".encode())
            got = b""
            while b"EARLY;" not in got:
                got += s.recv(1000)
            self.assertTrue(got.startswith(b"HTTP/1.1 101"))
            self.assertIn(b"\r\nUpgrade: websocket\r\n", got)
            self.assertTrue(got.endswith(b"first;EARLY;"), got)
            s.sendall(b"late")
            self.assertEqual(s.recv(100), b"LATE")
            s.shutdown(socket.SHUT_WR)
            self.assertEqual(s.recv(100), b"")

    def test_a_websockets_browser_leaves(self):
        """Also while the dev server takes nothing: no thread stays behind for it."""
        jar = self.enter()
        self.addCleanup(setattr, PV, "STALL", PV.STALL)
        PV.STALL = 2.0
        for said in (b"", b"x" * 300_000, b"x" * 20_000_000):      # the last is more than everything on the way holds
            Dev.release.clear()
            with socket.create_connection(("127.0.0.1", self.port), 5) as s:
                s.sendall(f"GET /deaf HTTP/1.1\r\nHost: {self.host}\r\nConnection: keep-alive\r\nConnection: Upgrade\r\nUpgrade: websocket\r\nCookie: x=1\r\n"
                          f"Cookie: {jar['Cookie']}\r\n\r\n".encode())
                self.assertTrue(s.recv(1000).startswith(b"HTTP/1.1 101"))
                busy = threading.active_count()
                s.settimeout(1)
                try:
                    s.sendall(said)
                except TimeoutError:
                    pass
            end = time.monotonic() + 5
            while threading.active_count() >= busy and time.monotonic() < end:
                time.sleep(0.02)
            self.assertLess(threading.active_count(), busy)
            Dev.release.set()
            time.sleep(0.1)

    def test_a_lot_through_a_websocket(self):
        jar = self.enter()
        data = os.urandom(3_000_000).lower().replace(b"\0", b"1")
        with socket.create_connection(("127.0.0.1", self.port), 10) as s:
            s.sendall(f"GET /ws HTTP/1.1\r\nHost: {self.host}\r\nConnection: Upgrade\r\nUpgrade: websocket\r\nCookie: {jar['Cookie']}\r\n\r\n".encode())
            threading.Thread(target=s.sendall, args=(data,), daemon=True).start()      # at once: some of it is read along with the headers
            got = bytearray()
            while b"first;" not in got[:1000] or len(got) < got.index(b"first;") + 6 + len(data):
                b = s.recv(65536)
                self.assertTrue(b, len(got))
                got += b
            self.assertEqual(bytes(got).partition(b"first;")[2], data.upper())

    # ---- nothing there
    def test_nothing_listens(self):
        jar = self.enter()
        with tempfile.TemporaryDirectory() as d:
            self.runner.jobs.root, old = d, self.runner.jobs.root
            try:
                r = self.runner.jobs.start(self.s, "echo '<script>x</script> started'", "call_x")
                self.assertTrue(r.ok, r.text)
                job = self.store.session(self.s["id"])["jobs"][-1]["id"]
                time.sleep(0.5)
                self.pv.was_job[self.s["id"], self.dport] = job
                real, self.runner.executor.__class__.connect = self.runner.executor.__class__.connect, lambda *a: None
                try:
                    code, h, b = self.get("/", jar)
                    self.assertEqual(self.http("GET", "/", host=self.host)[0], 403)
                finally:
                    self.runner.executor.__class__.connect = real
            finally:
                self.runner.jobs.root = old
        self.assertEqual(code, 502)
        self.assertIn(f"Nothing is listening on :{self.dport} in @{self.s['handle']}".encode(), b)
        self.assertIn(b"&lt;script&gt;x&lt;/script&gt; started", b)
        self.assertNotIn(b"<script>", b)
        self.assertIn("default-src 'none'", h["Content-Security-Policy"])
        self.assertEqual(self.get("/garbage", jar)[0], 502)
        self.assertEqual(self.get("/unasked", jar)[0], 502)

    # ---- which there are
    def looks(self, *ports):
        self.live.clear()
        self.live.update({self.s["id"]: [{"port": p, "job": j} for p, j in ports]} if ports else {})
        before = self.store.last_seq
        self.pv.look()
        s = self.store.session(self.s["id"])
        return [(x["port"], x["job_id"]) for x in s.get("previews") or []], self.store.last_seq - before

    def test_list(self):
        a, b = (5173, "job_a"), (8000, None)
        self.assertEqual(self.looks(a), ([], 0))
        self.assertEqual(self.looks(a), ([a], 1))
        since = self.store.session(self.s["id"])["previews"][0]["since"]
        self.assertEqual(self.looks(a, b), ([a], 0))
        self.assertEqual(self.looks(a, b), ([a, b], 1))
        self.assertEqual(self.looks(b), ([a, b], 0))      # away for a moment
        self.assertEqual(self.looks(a, b), ([a, b], 0))
        self.pv.seen.clear()      # ligand restarts
        self.assertEqual(self.looks(a, b), ([a, b], 0))
        self.assertEqual(self.looks(a, b), ([a, b], 0))
        self.assertEqual(self.store.session(self.s["id"])["previews"][0]["since"], since)
        self.assertEqual(self.looks(b)[0], [a, b])
        self.assertEqual(self.looks(b), ([b], 1))
        self.assertEqual(self.looks()[0], [b])
        self.assertEqual(self.looks(), ([], 1))
        self.pv.seen.clear()
        self.looks(a), self.looks(a)
        self.pv.seen.clear()      # ended while ligand was away
        self.pv.shown = True
        self.assertEqual(self.looks(), ([], 1))

    def test_names(self):
        for host, want in ((f"p-mossy-tern-5173.preview.test:{self.port}", ("mossy-tern", 5173)), (f"ligand.preview.test:{self.port}", None), ("p-mossy-tern-5173.preview.test", None),
                           (f"x.p-a-1.preview.test:{self.port}", None), (f"p-a-0.preview.test:{self.port}", ("", 0)), (f"p-a.b-1.preview.test:{self.port}", ("", 0)), (None, None)):
            self.assertEqual(self.pv.name(host), want, host)
        for bad in ("https://preview.test", "*.x.test", "https://*.x.test/a", ""):
            with self.assertRaises(ValueError):
                PV.Previews(self.runner, bad)
        pv = PV.Previews(self.runner, "https://*.x.test")
        self.assertEqual(pv.cookie, "__Host-ligand-preview")
        for host, want in (("p-a-1.x.test", ("a", 1)), ("p-a-1.x.test:443", ("a", 1)), ("p-a-1.x.test.", ("", 0)), ("p-a-1.x.test.:443", ("", 0)), ("ligand.x.test:443", None),
                           ("p-a-1.y.test.", None)):
            self.assertEqual(pv.name(host), want, host)

    # ---- ligand's own login
    def test_login_cookie_is_not_the_key(self):
        auth = {"Authorization": f"Bearer {self.key}", "X-Ligand": "1"}
        _, h, _ = self.http("POST", "/api/auth/session", auth, b"")
        c = h["Set-Cookie"].split(";")[0]
        self.assertNotIn(self.key, h["Set-Cookie"])
        self.assertEqual(self.http("GET", "/api/me", {"Cookie": "odd[=1; junk; " + c})[0], 200)
        for no in ({"Cookie": c.replace("=", "=x")}, {"Cookie": f"ligand_key={self.key}"}, {"Cookie": f"ligand_login={self.key}"},
                   {"Cookie": c, "X-Forwarded-Proto": "https"}):      # over https only the name that no other site can set
            self.assertEqual(self.http("GET", "/api/me", no)[0], 401, no)
        _, h, _ = self.http("POST", "/api/auth/session", {**auth, "Cookie": c + "; ligand_key=x"}, b"")
        self.assertEqual(h.get_all("Set-Cookie")[0].split(";")[0], c)      # kept
        self.assertTrue(h.get_all("Set-Cookie")[1].startswith("ligand_key=;"))
        _, h, _ = self.http("POST", "/api/auth/session", {**auth, "X-Forwarded-Proto": "https"}, b"")
        self.assertRegex(h["Set-Cookie"], r"^__Host-ligand_login=\S+; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000; Secure$")
        self.assertEqual(self.http("GET", "/api/me", {"Cookie": h["Set-Cookie"].split(";")[0], "X-Forwarded-Proto": "https"})[0], 200)
        self.assertEqual(self.http("GET", "/api/me", [("Cookie", "a=1"), ("Cookie", c)])[0], 200)      # in two lines
        self.assertEqual(self.http("DELETE", "/api/auth/session", {"Cookie": c})[0], 403)
        self.assertEqual(self.http("GET", "/api/me", {"Cookie": c})[0], 200)
        self.http("DELETE", "/api/auth/session", {"Cookie": c, "X-Ligand": "1"})
        self.assertEqual(self.http("GET", "/api/me", {"Cookie": c})[0], 401)      # gone on the server too

    def test_login_ends_with_the_key(self):
        p, key = self.store.add_participant(f"h{time.time_ns()}", "human", "H")
        c = self.store.login(p["id"])
        self.assertEqual(self.store.participant_by_login(c)["id"], p["id"])
        with self.store.lock:
            self.store.db.execute("UPDATE participants SET key_hash='other' WHERE id=?", (p["id"],))
        self.assertIsNone(self.store.participant_by_login(c))

    def test_nobody_frames_ligand(self):
        for path in ("/", "/api/me"):
            h = self.http("GET", path)[1]
            self.assertEqual((h["Content-Security-Policy"], h["Cross-Origin-Resource-Policy"]), ("frame-ancestors 'self'", "same-origin"))


if __name__ == "__main__":
    unittest.main()
