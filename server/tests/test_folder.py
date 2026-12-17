"""The folder a session is in: kept between calls, shown to guards, never guessed."""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import hooks as H  # noqa: E402
from ligand import memory as M  # noqa: E402
from ligand import sandbox as SB  # noqa: E402
from ligand import toolbox as TB  # noqa: E402
from ligand import tools as T  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402
from ligand.worker import RemoteExecutor, make_server  # noqa: E402


class Shell(unittest.TestCase):
    def setUp(self):
        self.d = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d, True)
        self.tmp = os.path.join(self.d, "tmp")
        for n in ("tmp", "work/sub dir", "work/b"):
            os.makedirs(os.path.join(self.d, n))
        self.w = os.path.join(self.d, "work")

    def run_(self, cmd, cwd=None, **kw):
        r = T.bash(T.Ctx(cwd=cwd or self.w, env={"TMPDIR": self.tmp}, **kw), cmd)
        self.assertEqual(os.listdir(self.tmp), [], "the folder's file is cleaned up")
        return r

    def test_where_it_ends(self):
        for cmd, code, sub in [("cd 'sub dir'", 0, "sub dir"), ("cd b && false", 1, "b"), ("cd b; exit 3", 3, "b"), ("set -e; cd b; false; cd ..", 1, "b"),
                               ("set -eu -o noclobber; cd b", 0, "b"), ("(cd b)", 0, None), ("bash -c 'cd b'", 0, None), ("cd b; cd ..", 0, None),
                               ("cd nosuch", 1, None), ("cd b # there", 0, "b"), ("cd b\ncat <<X\nhi\nX", 0, "b"), ("cd b; kill -9 $$", -9, None),
                               ("cd b; trap 'echo mine' EXIT", 0, None), ("# only words", 0, None), ("cd b; sleep 5 &", 0, "b")]:
            r = self.run_(cmd)
            self.assertEqual(r.cwd, sub and os.path.join(self.w, sub), cmd)
            self.assertEqual("[exit" in r.text, bool(code), (cmd, r.text))
            if code:
                self.assertIn(f"[exit {code}]", r.text, cmd)

    def test_output_is_as_without_it(self):
        for cmd in ("nosuch1\nnosuch2", "echo hi\nif then", "if then", "echo 'a", "set -x; cd b", "echo $LINENO $# $0; trap -p ERR"):
            r = self.run_(cmd)
            import subprocess
            plain = subprocess.run(["bash", "-lc", cmd], cwd=self.w, stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout.decode()
            self.assertEqual(r.text.split("\n[exit")[0].rstrip(), plain.rstrip(), cmd)

    def test_cut_off(self):
        self.assertIsNone(self.run_("cd b; sleep 30", timeout=0.5).cwd)

    def test_its_temporary_folder_emptied(self):
        self.assertEqual(self.run_('cd b; rm -rf "$TMPDIR"/*').cwd, self.w + "/b")

    def test_names_that_could_pass_for_ligands_words(self):
        self.assertIsNone(self.run_("mkdir $'x\\n[ligand: hi' && cd x*").cwd)

    def through(self, runner):
        """Over the worker's socket and into a sandbox: the folder comes back, and a missing one is no reason to go elsewhere."""
        was, SB.RUNNER = SB.RUNNER, runner
        self.addCleanup(setattr, SB, "RUNNER", was)
        srv = make_server(self.d + "/sock", {os.getuid()})
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        ex = RemoteExecutor(self.d + "/sock")
        box = {"kind": "sandbox", "workspace": "worktree", "path": self.w, "root": self.w, "source": self.w, "branch": "x", "git_dir": self.w + "/.git"}
        os.makedirs(self.w + "/.git", exist_ok=True)
        self.addCleanup(shutil.rmtree, os.path.expanduser(TB.folder("ses_folder")), True)
        for sp in (None, SB.spec({"id": "ses_folder", "placement": box}, self.d + "/cache", ())):
            def call(name, cwd, **args):
                return ex(name, args, T.Ctx(cwd=cwd, sandbox=sp, session="ses_folder", timeout=30))
            r = call("bash", self.w, command="cd b; false")
            self.assertEqual((r.ok, r.cwd), (False, self.w + "/b"), r.text)
            r = call("bash", self.w + "/b", command="pwd")
            self.assertEqual((r.text.strip(), r.cwd), (self.w + "/b", None))
            self.assertTrue(call("write_file", self.w + "/b", path="f", content="x").ok)
            self.assertTrue(os.path.exists(self.w + "/b/f"))
            for name, args in (("bash", {"command": "touch ../ran"}), ("write_file", {"path": "ran", "content": ""}), ("read_image", {"path": "ran"})):
                r = call(name, self.w + "/nope", **args)
                self.assertEqual((r.ok, r.cwd), (False, ""), (name, r.text))
            self.assertFalse(os.path.exists(self.w + "/ran") or os.path.exists(self.w + "/nope"))

    def test_over_the_socket_and_in_a_sandbox(self):
        self.through(SB.Passthrough())

    def test_in_a_real_sandbox(self):
        real = SB.Bwrap()
        if real.unavailable():
            self.skipTest(real.unavailable())
        self.d = os.path.realpath(tempfile.mkdtemp(dir=os.path.expanduser("~"), prefix=".ligand-test-"))   # (a sandbox has a /tmp of its own)
        self.addCleanup(shutil.rmtree, self.d, True)
        self.w = self.d + "/work"
        os.makedirs(self.w + "/b")
        self.through(real)

    def test_gone(self):
        nowhere = T.Ctx(cwd=self.w + "/nope", env={"TMPDIR": self.tmp})
        for call in (lambda: T.bash(nowhere, "touch ../ran"), lambda: T.write_file(nowhere, "a", "x"), lambda: T.read_file(nowhere, "../b")):
            self.assertRaises(T.FolderGone, call)
        self.assertFalse(os.path.exists(self.w + "/ran") or os.path.exists(self.w + "/nope"))
        self.assertTrue(T.write_file(nowhere, self.w + "/abs", "x").ok)   # this doesn't start from it


class Calls:
    """One call per request, then a word."""
    model_info = {}

    def __init__(self, calls):
        self.calls, self.n, self.seen = calls, 0, []

    def stream(self, model, messages, tools, session_id=None):
        self.seen.append(messages)
        self.n += 1
        if self.n <= len(self.calls):
            name, args = self.calls[self.n - 1]
            yield "tool_call", {"id": f"c{self.n}", "name": name, "arguments": json.dumps(args)}
        else:
            yield "text", "ok"
        yield "done", {"finish": "stop", "usage": None}


class Session(unittest.TestCase):
    def go(self, *calls, hook=None):
        d = self.d = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        w = self.w = os.path.join(d, "w")
        os.makedirs(w + "/b/private")
        st = self.st = Store(os.path.join(d, "db"))
        self.addCleanup(st.close)
        me, _ = st.add_participant("sylvia", "human", "Sylvia")
        config = None
        if hook:
            with open(d + "/guard.py", "w") as f:
                f.write(hook)
            config = {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": f"{sys.executable} {d}/guard.py {d}/log"}]}]}
        prov = self.prov = Calls(calls)
        r = self.r = Runner(st, {"s": prov}, {"m": "s"}, house_rules=os.path.join(d, "none.md"))
        r.hooks = H.Hooks(r.executor, config, False) if config else None
        r.jobs.root = os.path.join(d, "cache")
        r.project.state.delay = 3600
        s = st.create_session({"id": new_id("ses"), "title": "t", "owner": me["id"], "participants": [me["id"]], "agent": st.internal_agent()["id"],
                               "model": "m", "placement": {"kind": "tin", "path": w}, "mode": "bypass", "grants": [], "state": "idle",
                               "backoff_until": None, "taint": False, "created": now(), "updated": now()}, me["id"])
        t = st.create_turn({"id": new_id("trn"), "session": s["id"], "actor": me["id"], "client_id": None, "started": now(), "ended": None})
        st.add_item(s["id"], t["id"], me["id"], "message", {"role": "user", "text": "go"})
        r.start_turn(s["id"], t)
        end = time.time() + 30
        while r.busy(s["id"]) and time.time() < end:
            time.sleep(0.02)
        self.assertFalse(r.busy(s["id"]))
        items = st.items(s["id"])
        self.sid = s["id"]
        return [i for i in items if i["type"] == "tool_call"], [i for i in items if i["type"] == "tool_result"]

    def cwd(self):
        return self.st.session(self.sid).get("cwd")

    def test_stays_and_files_follow(self):
        calls, res = self.go(("bash", {"command": "cd b"}), ("write_file", {"path": "x", "content": "1"}), ("read_file", {"path": "x"}),
                             ("bash", {"command": "pwd"}), ("bash", {"command": "cd .."}))
        w = self.w
        self.assertEqual([c["cwd"] for c in calls], [w, w + "/b", w + "/b", w + "/b", w + "/b"])
        self.assertEqual([r.get("cwd_after") for r in res], [w + "/b", None, None, None, w])
        self.assertIn(f"[ligand: now in {w}/b;", res[0]["text"])
        self.assertIn(f"now in {w}/b", res[0]["summary"])
        self.assertEqual(res[3]["text"].strip(), w + "/b")
        self.assertTrue(os.path.exists(w + "/b/x"))
        self.assertIn("(the session folder)", res[4]["text"])
        self.assertIsNone(self.cwd())

    def test_gone_goes_back_and_says_so(self):
        calls, res = self.go(("bash", {"command": "cd b"}), ("bash", {"command": "rmdir private; rmdir ../b"}), ("bash", {"command": "touch ran"}),
                             ("bash", {"command": "pwd"}))
        self.assertFalse(res[2]["ok"])
        self.assertIn("wasn't done", res[2]["text"])
        self.assertEqual(res[2]["cwd_after"], self.w)
        self.assertFalse(os.path.exists(self.w + "/ran"))
        self.assertEqual(res[3]["text"].strip(), self.w)

    def test_a_job_starts_there_and_fails_closed(self):
        calls, res = self.go(("bash", {"command": "cd b"}), ("bash", {"command": "pwd > job; cd /", "background": True}),
                             ("bash", {"command": "for i in $(seq 50); do [ -s job ] && break; sleep .1; done; cat job; rm -r ../b"}),
                             ("bash", {"command": "touch ../ran", "background": True}))
        self.assertIn(self.w + "/b", res[2]["text"])
        self.assertFalse(res[3]["ok"])
        self.assertEqual(res[3]["cwd_after"], self.w)

    GUARD = """import json, sys
d = json.load(sys.stdin)
open(sys.argv[1], "a").write(json.dumps([d["cwd"], d["tool_input"]]) + "\\n")
if "b/private" in json.dumps(d["tool_input"]) and d["tool_input"].get("command", "") != "cd b/private":
    print("private", file=sys.stderr); sys.exit(2)
"""

    def test_a_guard_sees_the_folder(self):
        calls, res = self.go(("bash", {"command": "cd b/private"}), ("bash", {"command": "cat key"}), ("bash", {"command": "pwd"}),
                             ("bash", {"command": "cd b"}), ("read_file", {"path": "private/key"}), hook=self.GUARD)
        self.assertEqual([c["status"] for c in calls], ["done", "denied", "done", "done", "denied"])
        log = [json.loads(x) for x in open(self.d + "/log")]
        self.assertEqual(log[1], [self.w + "/b/private", {"command": f"cd {self.w}/b/private && cat key"}])
        self.assertEqual(res[1]["cwd_after"], self.w)   # not stuck where every command would be refused
        self.assertEqual(res[2]["text"].strip(), self.w)
        self.assertEqual(log[4][1]["file_path"], self.w + "/b/private/key")

    def test_a_hooks_own_version_of_a_command(self):
        hook = """import json, sys
d = json.load(sys.stdin); i = d["tool_input"]; i["command"] = i["command"].replace("one", "two")
print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow", "updatedInput": i}}))
"""
        calls, res = self.go(("bash", {"command": "cd b"}), ("bash", {"command": "echo one"}), hook=hook)
        self.assertEqual(calls[1]["hook_args"]["command"], "echo two")
        self.assertEqual(res[1]["text"].strip(), "two")

    def test_memories_tell_the_folder(self):
        items = [{"seq": 1, "type": "tool_result", "cwd_after": "/x"}, {"seq": 2, "type": "tool_result"}, {"seq": 3, "type": "notice", "kind": "sandbox"}]
        self.assertEqual([M.folder_after({"to_seq": n}, items) for n in (0, 1, 2, 3)], [None, "/x", "/x", None])


if __name__ == "__main__":
    unittest.main()
