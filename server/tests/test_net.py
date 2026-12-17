"""The network of a sandbox, by trying to get out. Needs bwrap, pasta, nsenter, ip and user namespaces; skipped without."""
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import net as N, sandbox as SB, tools as T  # noqa: E402


def works():
    if N.NETS.unavailable() or not shutil.which("bwrap"):
        return False
    return subprocess.run(["bwrap", "--unshare-user", "--ro-bind", "/", "/", "true"], capture_output=True).returncode == 0


class Hello(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OUTSIDE")

    def log_message(self, *a):
        pass


class Missing(unittest.TestCase):
    def test_never_on_the_hosts_network(self):
        """Without pasta, or when making it fails, the call fails and says so."""
        sp = {"workspace": "overlay", "root": "/x", "upper": "/u", "work": "/w", "cache": "/c", "tmp": "/t", "spill": "/s"}
        with mock.patch.object(N, "NEEDS", ("no-such-program-x",)):
            self.assertIn("no-such-program-x", SB.Bwrap("/b").unavailable())
            with self.assertRaises(N.NetError):
                SB.Bwrap("/b").argv(sp, ["true"])
        self.assertIn("--unshare-net", SB.bwrap_argv(sp, []))      # and whoever forgets to say which gets none
        with mock.patch.object(N.NETS, "enter", return_value=["nsenter", "--"]), mock.patch.object(N.NETS, "resolv", return_value="/c/resolv.conf"):
            a = SB.Bwrap("/b").argv(sp, ["true"])
        self.assertEqual(a[:3], ["nsenter", "--", "/b"])
        self.assertNotIn("--unshare-net", a)
        for x in ("--unshare-user", "--cap-drop"):
            self.assertIn(x, a)
        for x in ("--no-map-gw", "-t none", "-u none", "-T none", "-U none"):
            self.assertIn(f" {x} ", N.MAKE)


class Resolver(unittest.TestCase):
    def test_finds_the_hosts_nameserver(self):
        line = next(x for x in N.MAKE.splitlines() if x.startswith("host="))
        for text, want in (("nameserver 1.1.1.1\n", "1.1.1.1"), ("# x\n  nameserver\t9.9.9.9  # fallback\nnameserver 8.8.8.8\n", "9.9.9.9"),
                           ("nameserver fe80::1\nnameserver 8.8.8.8 \n", "8.8.8.8"), ("nameserver 2001:db8::1\n", ""), ("", "")):
            with tempfile.NamedTemporaryFile("w") as f:
                f.write(text)
                f.flush()
                got = subprocess.run(["bash", "-c", line.replace("/etc/resolv.conf", f.name) + '; echo "$host"'], capture_output=True, text=True).stdout.strip()
            self.assertEqual(got, want, text)


class State(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)

    def put(self, text):
        with open(os.path.join(self.d, "net.json"), "w") as f:
            f.write(text)

    def test_only_what_runs_is_alive(self):
        me = os.getpid()
        at = N._start_ticks(me)
        good = {"pid": me, "start": at, "pasta": me, "pasta_start": at}
        n = N.Nets()
        self.put(json.dumps(good))
        self.assertEqual((n._alive(self.d), n._holder(self.d)), (me, me))
        for k, v, holder in (("start", None, None), ("pasta_start", None, me), ("start", at + 1, None), ("pasta_start", at + 1, me), ("pasta", None, me)):
            self.put(json.dumps({**good, k: v}))
            self.assertEqual((n._alive(self.d), n._holder(self.d)), (None, holder), (k, v))
        self.put(json.dumps({"pid": 2 ** 22 + 5, "start": None, "pasta": 2 ** 22 + 6, "pasta_start": None}))      # None == None is no sign of life
        self.assertIsNone(n._alive(self.d))
        for text in ("", "[]", "{", "null"):
            self.put(text)
            self.assertIsNone(n._alive(self.d))

    def test_a_zombie_is_dead(self):
        p = subprocess.Popen(["true"])
        while True:
            with open(f"/proc/{p.pid}/stat") as f:
                if f.read().rsplit(")", 1)[1].split()[0] == "Z":
                    break
            time.sleep(0.01)
        self.assertIsNone(N._start_ticks(p.pid))
        p.wait()

    def test_the_worker_adopts_at_start(self):
        from ligand import worker as WK
        with mock.patch.object(WK, "make_server") as srv, mock.patch.object(WK.NETS, "adopt") as adopt:
            WK.main(["--socket", os.path.join(self.d, "s"), "--allow-uid", str(os.getuid())])
        adopt.assert_called_once_with(os.path.expanduser(SB.CACHE_ROOT + "/sessions"))
        srv.return_value.serve_forever.assert_called_once()

    def test_git_checks_have_no_network_and_need_none(self):
        """(diff, merge and discard go on working where pasta is missing)"""
        from ligand import workspace as W
        seen = []
        class B(SB.Bwrap):
            def argv(self, sp, inner, chdir="/"):
                seen.append(super().argv(sp, inner, chdir))
                return ["true"]
        for k in ("wt", "r/.git"):
            os.makedirs(os.path.join(self.d, k))
        pl = {"branch": "ligand/x", "root": os.path.join(self.d, "wt"), "repo": os.path.join(self.d, "r"), "git_dir": os.path.join(self.d, "r/.git")}
        with mock.patch.object(N, "NEEDS", ("no-such-program-x",)), mock.patch.object(SB, "RUNNER", B("/b")), \
                mock.patch.object(SB, "CACHE_ROOT", os.path.join(self.d, "cache")):
            W._probe(pl, ["status"])
        self.assertEqual(seen[0][0], "/b")
        self.assertIn("--unshare-net", seen[0])


@unittest.skipUnless(works(), "needs bwrap, pasta and user namespaces")
class Network(unittest.TestCase):
    def setUp(self):
        base = os.path.expanduser("~/.cache")
        os.makedirs(base, exist_ok=True)
        self.d = tempfile.mkdtemp(prefix="ligand-net-", dir=base)
        self.addCleanup(shutil.rmtree, self.d, True)
        self.addCleanup(lambda: subprocess.run(["chmod", "-R", "u+rwx", self.d]))      # overlayfs leaves a folder that nobody may open
        self.caches = []
        for port in range(18700, 18800):      # not one the system picks: pasta's "auto" leaves those out, so the test would pass with the door open
            try:
                self.srv = http.server.ThreadingHTTPServer(("0.0.0.0", port), Hello)
                break
            except OSError:
                continue
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        old, SB.RUNNER = SB.RUNNER, SB.Bwrap()
        self.addCleanup(setattr, SB, "RUNNER", old)
        self.addCleanup(lambda: [N.NETS._end(c) for c in self.caches])
        self.ctx = self.box("a")

    def box(self, name):
        d = os.path.join(self.d, name)
        for x in ("real", "upper", "work"):
            os.makedirs(os.path.join(d, x))
        self.caches.append(os.path.join(d, "cache"))
        return T.Ctx(cwd=os.path.join(d, "real"), timeout=60, sandbox={"workspace": "overlay", "root": os.path.join(d, "real"), "upper": os.path.join(d, "upper"),
                                                                       "work": os.path.join(d, "work"), "cache": os.path.join(d, "cache")})

    def sh(self, command, ctx=None):
        r = SB.dispatch("bash", {"command": command}, ctx or self.ctx)
        self.assertNotIn(r.summary, ("no sandbox", "sandbox error"), r.text)
        return r.text

    GET = ("python3 -c 'import sys,urllib.request as u\n"
           "try: print(u.build_opener(u.ProxyHandler({})).open(sys.argv[1],timeout=4).read().decode()[:40])\n"
           "except Exception as e: print(\"REFUSED\",type(e).__name__)' ")

    def test_previews(self):
        """The ports of a sandbox's servers are seen from outside, and reached over the worker's socket; nobody else's."""
        from ligand import previews as PV
        from ligand.worker import RemoteExecutor, make_server
        path = os.path.join(self.d, "w.sock")
        srv = make_server(path, {os.getuid()})
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        ex, jobs, cache = RemoteExecutor(path), os.path.join(self.d, "jobs"), os.path.realpath(self.caches[0])
        serve = """exec python3 -c '
import socket, threading
def one(fam, addr, port):
    s = socket.create_server((addr, port), family=fam)
    while True:
        c = s.accept()[0]; c.recv(1000); c.sendall(b"%d here" % port); c.close()
for a in ((2, "127.0.0.1", 5171), (2, "0.0.0.0", 5172), (10, "::1", 5173), (10, "::", 5174), (2, "127.0.0.9", 5175)): threading.Thread(target=one, args=a).start()
'"""
        r = T.job_start(self.ctx, jobs, "job_PREVIEW1", serve)
        self.assertTrue(r.ok, r.text)
        self.addCleanup(lambda: T.job_kill(self.ctx, jobs, "job_PREVIEW1", 0.2))

        def seen():
            r = ex("preview_ports", {}, T.Ctx(cwd="/", timeout=15))
            self.assertTrue(r.ok, r.text)
            return json.loads(r.text).get(os.path.basename(cache)) or []
        end = time.monotonic() + 10
        while len(seen()) < 4 and time.monotonic() < end:
            time.sleep(0.1)
        got = seen()
        self.assertEqual([x["port"] for x in got], [5171, 5172, 5173, 5174])
        self.assertEqual({x["job"] for x in got}, {"job_PREVIEW1" if T.job_systemd() else None})
        for p in (5171, 5172, 5173, 5174):
            with ex.connect(cache, p) as s:
                self.assertIsNone(s.gettimeout())
                s.sendall(b"hello")
                self.assertEqual(s.recv(100), b"%d here" % p)
        helper = PV._helpers[cache]
        helper.p.kill()      # it ends now and then: a new one, unnoticed
        with ex.connect(cache, 5171) as s:
            s.sendall(b"hello")
            self.assertEqual(s.recv(100), b"5171 here")
        self.assertIsNot(PV._helpers[cache], helper)
        self.assertIsNone(ex.connect(cache, 5999))
        self.assertIsNone(ex.connect(cache, self.port), "this machine's server isn't in there")
        self.sh("true", self.box("b"))
        self.assertIsNone(ex.connect(self.caches[1], 5171), "another sandbox")
        self.assertIsNone(ex.connect(os.path.join(self.d, "none"), 5171))
        self.assertTrue(T.job_kill(self.ctx, jobs, "job_PREVIEW1", 0.2).ok)
        self.assertEqual(seen(), [])
        self.assertIsNone(ex.connect(cache, 5171))
        for h in list(PV._helpers.values()):
            h.close()
        PV._helpers.clear()
        self.assertFalse(N.NETS.busy(N.NETS._holder(cache)))

    def test_nothing_of_this_machine(self):
        own = subprocess.run(["ip", "-o", "addr"], capture_output=True, text=True).stdout
        hosts = {"127.0.0.1", "[::1]", "localhost", "[::ffff:127.0.0.1]", "0.0.0.0"}
        for line in own.splitlines():
            kind, addr = line.split()[2:4]
            if not addr.startswith("fe80"):
                hosts.add(addr.split("/")[0] if kind == "inet" else f"[{addr.split('/')[0]}]")
        with mock.patch.dict(os.environ, {"NO_PROXY": "*"}):
            import urllib.request
            self.assertEqual(urllib.request.urlopen(f"http://127.0.0.1:{self.port}", timeout=5).read(), b"OUTSIDE")      # the bait is there
        gw = subprocess.run("ip route show default | awk '{print $3; exit}'", shell=True, capture_output=True, text=True).stdout.strip()
        for h in sorted(hosts | ({gw} if gw else set())):
            got = self.sh(self.GET + f"http://{h}:{self.port}/")
            self.assertNotIn("OUTSIDE", got, h)
            self.assertIn("REFUSED", got, h)

    def test_every_private_range_is_refused_by_rule(self):
        """EACCES is the rule's answer. Without it: a timeout, a refusal or no route, depending on what is out there."""
        out = self.sh("""python3 - <<'E'
import socket
for a in ("100.64.0.1", "100.100.100.100", "100.127.255.254", "10.0.0.1", "10.255.1.1", "172.16.0.1", "172.31.255.1", "192.168.0.1", "192.168.255.1",
          "169.254.169.254", "fd7a:115c:a1e0::1", "fc00::1", "::ffff:10.0.0.1", "0.0.0.1", "192.0.0.1", "198.18.0.1", "224.0.0.251", "239.255.255.250",
          "240.0.0.1", "64:ff9b::7f00:1", "fec0::1", "fe80::1"):
    for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
        s = socket.socket(socket.AF_INET6 if ":" in a else socket.AF_INET, kind)
        s.settimeout(1)
        to = (a, 80, 0, socket.if_nameindex()[-1][0]) if a.startswith("fe80") else (a, 80)
        try: s.connect(to); print("OPEN", a)
        except OSError as e: print("ok" if e.errno == 13 else f"NOT BY RULE {e}", a)
E""")
        self.assertNotIn("OPEN", out)
        self.assertNotIn("NOT BY RULE", out)
        self.assertEqual(out.count("ok "), 44, out)

    def test_ipv6_multicast_too(self):
        """In the table "local", which is asked first."""
        out = self.sh("""python3 - <<'E'
import socket
s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
try: s.connect(("ff0e::1", 5353)); print("OP" + "EN")
except OSError as e: print("errno", e.errno)
s = socket.create_server(("::1", 8918), family=socket.AF_INET6)
print("own localhost", socket.create_connection(("::1", 8918), 2).getpeername()[0])
E""")
        self.assertIn("errno 13", out)
        self.assertIn("own localhost ::1", out)

    def test_a_network_that_ended_before_the_call_entered(self):
        real, n = N.NETS.enter, []
        def enter(cache):
            n.append(1)
            if len(n) == 1:
                return [shutil.which("nsenter"), "-t", "999999999", "-U", "-n", "--preserve-credentials", "--"]
            return real(cache)
        with mock.patch.object(N.NETS, "enter", enter):
            self.assertIn("RAN", self.sh("echo RAN"))
        self.assertEqual(len(n), 2)

    def test_the_gateway_isnt_left_open(self):
        """When a new pasta for a network that stays doesn't come up in time."""
        self.sh("true")
        was = self.state()
        os.kill(was["pasta"], 9)
        self.gone(was["pasta"])
        rules = ["nsenter", "-t", str(was["pid"]), "-U", "-n", "--preserve-credentials", "--", "ip", "rule"]
        class Short(subprocess.Popen):
            def communicate(self, input=None, timeout=None):
                return super().communicate(input, min(timeout, 3) if timeout else None)
        hang = 'inside -4 rule add pref 90 to 10.9.9.9 lookup main; echo reached > "$pid.reached"; sleep 60; pasta --config-net'
        with mock.patch.object(N, "MAKE", N.MAKE.replace("pasta --config-net", hang)), mock.patch.object(N.subprocess, "Popen", Short):
            self.assertEqual(SB.dispatch("bash", {"command": "true"}, self.ctx).summary, "no sandbox")
        self.assertTrue(os.path.exists(os.path.join(self.caches[0], "pasta.pid.reached")))
        out = subprocess.run(rules, capture_output=True, text=True).stdout
        self.assertIn("prohibit", out)
        self.assertNotRegex(out, r"(?m)^9[01]:")
        self.sh("true")
        self.assertEqual(self.state()["pid"], was["pid"])

    def test_goes_with_its_folder(self):
        with mock.patch.object(N, "MAKE", N.MAKE.replace("read -t 30", "read -t 0.1")):
            self.sh("true")
        holder = N.NETS._alive(self.caches[0])
        self.assertFalse(N.NETS.busy(holder))
        with open(os.path.join(self.caches[0], "net.json")) as f:
            pasta = json.load(f)["pasta"]
        os.rename(self.caches[0], self.caches[0] + ".gone")
        end = time.time() + 5
        while (N._netns(holder) or os.path.exists(f"/proc/{pasta}")) and time.time() < end:
            time.sleep(0.05)
        self.assertFalse(N._netns(holder) or os.path.exists(f"/proc/{pasta}"))

    def test_the_block_cant_be_undone(self):
        out = self.sh("export PATH=$PATH:/sbin:/usr/sbin; grep CapEff /proc/self/status; id -u; ip rule del pref 100; unshare -Ur ip rule del pref 100; "
                      "unshare -Ur ip route add 100.64.0.0/10 dev lo; ip rule | grep -c prohibit; ip -6 rule | grep -c prohibit; ls -A /run")
        self.assertIn("0000000000000000", out)
        self.assertIn(f"\n{os.getuid()}\n", out)
        self.assertNotRegex(self.sh("ip rule; ip -6 rule"), r"(?m)^9[01]:")      # the gateway was allowed only while it was made
        counts = [int(x) for x in out.split("\n") if x.isdigit()][-2:]
        v4 = sum(":" not in r for r in N.REFUSED)
        self.assertTrue(counts[0] >= v4 + 1 and counts[1] >= len(N.REFUSED) - v4, out)      # (and the machine's own addresses)
        for x in ("tailscale", "postgresql", "nscd"):
            self.assertNotIn(f"\n{x}\n", out)
        self.assertEqual(self.sh("find /run/dbus /run/user /run/ligand-worker -mindepth 1 -not -path '/run/user/*' 2>/dev/null; echo end").strip()[-3:], "end")

    def test_unix_sockets_of_the_machine(self):
        out = self.sh("""python3 - <<'E'
import os, socket, stat
for root, dirs, files in os.walk("/run"):
    for f in files:
        p = os.path.join(root, f)
        if stat.S_ISSOCK(os.lstat(p).st_mode): print("SOCKET", p)
E
echo done""")
        self.assertNotIn("SOCKET", out)
        self.assertIn("done", out)

    def test_a_server_answers_the_next_call_and_no_one_else(self):
        jobs = os.path.join(self.d, "jobs")
        # (the ${...} would be filled in by systemd-run, were it not told to leave it alone)
        r = T.job_start(self.ctx, dir=jobs, job="job_01NETTEST", command='a=(x INSIDE); echo "${a[1]}" > i.txt; exec python3 -m http.server 8917')
        self.assertTrue(r.ok, r.text)
        pid = json.loads(r.text)["pid"]
        try:
            end = time.time() + 10
            while "INSIDE" not in (got := self.sh(self.GET + "http://127.0.0.1:8917/i.txt")) and time.time() < end:
                time.sleep(0.2)
            self.assertIn("INSIDE", got)
            time.sleep(1.5)      # (pasta looks for new ports once a second)
            with self.assertRaises(OSError):      # nor is it on the machine's own localhost
                __import__("socket").create_connection(("127.0.0.1", 8917), 2)
            self.assertIn("REFUSED", self.sh(self.GET + "http://127.0.0.1:8917/i.txt", self.box("b")))
            holder = N.NETS._alive(self.caches[0])
            self.assertTrue(N.NETS.busy(holder))
            N.NETS.sweep(idle=0)
            self.assertEqual(N.NETS._alive(self.caches[0]), holder)      # a job lives in it
        finally:
            os.killpg(pid, 15)

    def test_idle_ones_end_and_come_back(self):
        self.sh("true")
        c = self.caches[0]
        holder = N.NETS._alive(c)
        with open(os.path.join(c, "net.json")) as f:
            pasta = json.load(f)["pasta"]
        self.sh("true")
        self.assertEqual(N.NETS._alive(c), holder)
        fresh = N.Nets()      # another worker finds it
        fresh.adopt(self.d + "/a")
        self.assertIn(c, fresh.used)
        self.assertEqual(fresh._alive(c), holder)
        N.NETS.sweep(idle=0)
        end = time.time() + 5
        while (N._netns(holder) or os.path.exists(f"/proc/{pasta}")) and time.time() < end:
            time.sleep(0.05)
        self.assertFalse(os.path.exists(f"/proc/{pasta}"))
        self.assertIsNone(N.NETS._alive(c))
        self.sh("true")
        self.assertNotEqual(N.NETS._alive(c), holder)

    def state(self, i=0):
        with open(os.path.join(self.caches[i], "net.json")) as f:
            return json.load(f)

    def gone(self, *pids, ns=None):
        """All of them end soon, and nobody is left in that network."""
        end = time.time() + 5
        def left():
            return [p for p in pids if T._proc_start(p) is not None] + [p for p in os.listdir("/proc") if ns and p.isdigit() and N._netns(p) == ns]
        while left() and time.time() < end:
            time.sleep(0.05)
        self.assertEqual(left(), [])

    def test_a_lost_pasta_is_replaced_and_servers_stay(self):
        r = T.job_start(self.ctx, dir=os.path.join(self.d, "jobs"), job="job_01NETLOST", command="echo INSIDE > i.txt; exec python3 -m http.server 8917")
        pid = json.loads(r.text)["pid"]
        try:
            end = time.time() + 10
            while "INSIDE" not in self.sh(self.GET + "http://127.0.0.1:8917/i.txt") and time.time() < end:
                time.sleep(0.2)
            was = self.state()
            os.kill(was["pasta"], 9)
            self.gone(was["pasta"])
            self.assertIsNone(N.NETS._alive(self.caches[0]))
            N.NETS.sweep(idle=0)
            self.assertEqual(N.NETS._holder(self.caches[0]), was["pid"])      # the job still lives in it
            self.assertIn("INSIDE", self.sh(self.GET + "http://127.0.0.1:8917/i.txt"))
            now = self.state()
            self.assertEqual(now["pid"], was["pid"])
            self.assertNotEqual(now["pasta"], was["pasta"])
            self.test_every_private_range_is_refused_by_rule()      # the rules outlive the pasta
            if os.environ.get("LIGAND_TEST_INTERNET") == "1":
                self.test_internet()
        finally:
            os.killpg(pid, 15)

    def test_nothing_is_left_at_the_end(self):
        self.sh("true")
        d = self.state()
        ns = N._netns(d["pid"])
        N.NETS._end(self.caches[0])
        self.gone(d["pid"], d["pasta"], ns=ns)

    def test_nothing_is_left_of_one_that_failed(self):
        """Wherever it stops: at the rules, at pasta, after pasta, or when it hangs."""
        for name, make in (("rules", N.MAKE.replace("ip $v rule add", "false $v rule add")), ("pasta", N.MAKE.replace("pasta --config-net", "pasta --no-such-flag")),
                           ("after", N.MAKE.replace('echo "ok $h"', "exit 3")), ("hangs", N.MAKE.replace('echo "ok $h"', "sleep 60"))):
            with self.subTest(name):
                self.assertNotEqual(make, N.MAKE)
                before = {N._netns(p) for p in os.listdir("/proc") if p.isdigit()}
                ctx = self.box(name)
                popen = subprocess.Popen
                class Short(popen):
                    def communicate(self, input=None, timeout=None):
                        return super().communicate(input, min(timeout, 3) if timeout else None)
                with mock.patch.object(N, "MAKE", make), mock.patch.object(N.subprocess, "Popen", Short):
                    r = SB.dispatch("bash", {"command": "echo RAN"}, ctx)
                self.assertEqual(r.summary, "no sandbox", r.text)
                self.assertNotIn("RAN", r.text)
                self.assertFalse(os.path.exists(os.path.join(self.caches[-1], "net.json")))
                cache = self.caches[-1]
                end = time.time() + 5
                def left():
                    out = []
                    for p in os.listdir("/proc"):
                        try:
                            with open(f"/proc/{p}/cmdline", "rb") as f:
                                if cache.encode() in f.read():
                                    out.append(p)
                        except OSError:
                            pass
                    return out
                while left() and time.time() < end:
                    time.sleep(0.05)
                self.assertEqual(left(), [])

    def test_why_it_failed_is_said(self):
        with mock.patch.object(N, "MAKE", N.MAKE.replace("--unshare-net", "--no-such-flag")):
            r = SB.dispatch("bash", {"command": "true"}, self.ctx)
        self.assertIn("no-such-flag", r.text)

    def test_a_socket_in_var_tmp(self):
        import socket
        p = f"/var/tmp/ligand-net-{os.getpid()}.sock"
        with socket.socket(socket.AF_UNIX) as srv:
            srv.bind(p)
            self.addCleanup(os.unlink, p)
            srv.listen()
            os.chmod(p, 0o666)
            out = self.sh(f"python3 -c 'import socket; socket.socket(socket.AF_UNIX).connect(\"{p}\"); print(\"OP\" + \"EN\")'")
        self.assertIn("FileNotFoundError", out)
        self.assertNotIn("OPEN", out)

    def test_calls_side_by_side_share_one(self):
        got = []
        ts = [threading.Thread(target=lambda: got.append(self.sh("readlink /proc/self/ns/net"))) for _ in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual((len(got), len(set(got))), (6, 1))

    def test_internet(self):
        if os.environ.get("LIGAND_TEST_INTERNET") != "1":
            self.skipTest("LIGAND_TEST_INTERNET=1 asks example.com")
        self.assertIn("<", self.sh(self.GET + "https://example.com/"))


if __name__ == "__main__":
    unittest.main()
