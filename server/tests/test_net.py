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
          "169.254.169.254", "fd7a:115c:a1e0::1", "fc00::1", "::ffff:10.0.0.1"):
    for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
        s = socket.socket(socket.AF_INET6 if ":" in a else socket.AF_INET, kind)
        s.settimeout(1)
        try: s.connect((a, 80)); print("OPEN", a)
        except OSError as e: print("ok" if e.errno == 13 else f"NOT BY RULE {e}", a)
E""")
        self.assertNotIn("OPEN", out)
        self.assertNotIn("NOT BY RULE", out)
        self.assertEqual(out.count("ok "), 26, out)

    def test_goes_with_its_folder(self):
        with mock.patch.object(N, "MAKE", N.MAKE.replace("sleep 30", "sleep 0.1")):
            self.sh("true")
        holder = N.NETS._alive(self.caches[0])
        self.assertFalse(N.NETS.busy(holder))      # its own sleep doesn't count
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
        v4 = sum(":" not in r for r in N.REFUSED)
        self.assertIn(f"\n{v4}\n{len(N.REFUSED) - v4}\n", out)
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

    def test_without_pasta_it_is_made_anew(self):
        self.sh("true")
        c = self.caches[0]
        with open(os.path.join(c, "net.json")) as f:
            d = json.load(f)
        os.kill(d["pasta"], 9)
        time.sleep(0.2)
        self.sh("true")
        self.assertNotEqual(N.NETS._alive(c), d["pid"])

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
