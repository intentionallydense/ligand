"""ligand-worker over a unix socket: results, cancellation kills the process group, uid allowlist."""
import atexit
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import tools as T  # noqa: E402
from ligand.worker import RemoteExecutor, make_server  # noqa: E402


def tmpdir() -> str:
    """A temp dir that is gone when the test run ends (/tmp may be RAM)."""
    d = tempfile.mkdtemp()
    atexit.register(shutil.rmtree, d, ignore_errors=True)
    return d


class W(unittest.TestCase):
    def start(self, uids):
        d = tmpdir()
        path = os.path.join(d, "w.sock")
        srv = make_server(path, uids)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return RemoteExecutor(path), d

    def test_roundtrip(self):
        ex, d = self.start({os.getuid()})
        r = ex("bash", {"command": "echo hi; pwd"}, T.Ctx(cwd=d))
        self.assertTrue(r.ok)
        self.assertIn("hi", r.text)
        self.assertIn(os.path.realpath(d), os.path.realpath(r.text.split()[-1]))
        r = ex("web_fetch", {"url": "file:///etc/passwd"}, T.Ctx(cwd=d))
        self.assertFalse(r.ok)

    def test_cancel_kills(self):
        ex, d = self.start({os.getuid()})
        flag = threading.Event()
        marker = os.path.join(d, "alive")
        threading.Timer(0.5, flag.set).start()
        t0 = time.time()
        r = ex("bash", {"command": f"sleep 3; touch {marker}"}, T.Ctx(cwd=d, cancelled=flag.is_set))
        self.assertLess(time.time() - t0, 2)
        self.assertIn("interrupted", r.text)
        time.sleep(3.2)
        self.assertFalse(os.path.exists(marker), "process group survived cancellation")

    def test_uid_allowlist(self):
        ex, d = self.start({os.getuid() + 12345})
        r = ex("bash", {"command": "echo no"}, T.Ctx(cwd=d))
        self.assertFalse(r.ok)

    def test_check_dir(self):
        ex, d = self.start({os.getuid()})
        self.assertEqual(ex("check_dir", {"path": d}, T.Ctx(cwd="/")).text, os.path.realpath(d))
        self.assertFalse(ex("check_dir", {"path": d + "/nope"}, T.Ctx(cwd="/")).ok)

    def test_local_timeout(self):
        r = T.bash(T.Ctx(cwd="/tmp", timeout=0.5), "sleep 5")
        self.assertIn("killed after", r.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
