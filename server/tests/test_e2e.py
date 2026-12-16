"""End-to-end with the stub model: create participants, a session, run a turn with a tool call,
read it back over HTTP and SSE, check idempotency, interrupt, and the hash chain."""
import atexit
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand.__main__ import DEFAULT_CONFIG  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.provider import Stub  # noqa: E402
from ligand.server import serve  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402


def tmpdir() -> str:
    """A temp dir that is gone when the test run ends (/tmp may be RAM)."""
    d = tempfile.mkdtemp()
    atexit.register(shutil.rmtree, d, ignore_errors=True)
    return d


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class E2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tmpdir()
        cls.work = tmpdir()
        cls.store = Store(cls.tmp)
        cls.human, cls.hkey = cls.store.add_participant("sylvia", "human", "Sylvia")
        cls.agent, cls.akey = cls.store.add_participant("flash", "agent", "Flash", "stub", "ligand")
        cls.other, cls.okey = cls.store.add_participant("mica", "agent", "Mica")
        models = [{"id": "stub", "provider": "stub", "label": "Stub"}]
        cls.runner = Runner(cls.store, {"stub": Stub()}, {"stub": "stub"},
                            house_rules=os.path.join(cls.tmp, "no-house-rules.md"))   # hermetic: not ~/.claude
        cls.port = free_port()
        cls.httpd = serve(cls.store, cls.runner, models, "127.0.0.1", cls.port)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.store.close()

    def req(self, method, path, body=None, key=None, csrf=True):
        h = {"Authorization": f"Bearer {key or self.hkey}", "Content-Type": "application/json"}
        if csrf:
            h["X-Ligand"] = "1"
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method, headers=h,
                                   data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def new_session(self):
        code, s = self.req("POST", "/api/sessions", {"title": "t", "agent": "flash", "model": "stub",
                                                     "placement": {"kind": "tin", "path": self.work}})
        self.assertEqual(code, 201, s)
        return s

    def wait_idle(self, sid, timeout=10):
        t0 = time.time()
        while time.time() - t0 < timeout:
            if not self.runner.busy(sid):
                return
            time.sleep(0.05)
        self.fail("turn did not finish")

    def test_auth_and_csrf(self):
        self.assertEqual(self.req("GET", "/api/sessions", key="lgk_nope")[0], 401)
        self.assertEqual(self.req("POST", "/api/sessions", {}, csrf=False)[0], 403)
        self.assertEqual(self.req("POST", "/api/sessions", {"agent": "flash"}, key=self.akey)[0], 403)

    def test_turn_with_tool_call(self):
        s = self.new_session()
        code, r = self.req("POST", f"/api/sessions/{s['id']}/input", {"client_id": "c1", "text": "run: echo hello > f.txt; cat f.txt"})
        self.assertEqual(code, 202, r)
        self.wait_idle(s["id"])
        code, got = self.req("GET", f"/api/sessions/{s['id']}")
        types = [(i["type"], i.get("role")) for i in got["items"]]
        self.assertEqual(types, [("message", "user"), ("thinking", None), ("message", "assistant"),
                                 ("tool_call", None), ("tool_result", None), ("message", "assistant")])
        call, res, final = got["items"][3], got["items"][4], got["items"][5]
        self.assertEqual(call["status"], "done")
        self.assertIn("hello", res["text"])
        self.assertIn("hello", final["text"])
        self.assertEqual(open(os.path.join(self.work, "f.txt")).read(), "hello\n")
        self.assertEqual(got["session"]["state"], "idle")
        # idempotent retry: same client_id returns the original turn, no new items
        code, r2 = self.req("POST", f"/api/sessions/{s['id']}/input", {"client_id": "c1", "text": "run: echo again"})
        self.assertEqual((code, r2.get("duplicate")), (200, True))
        self.assertEqual(len(self.req("GET", f"/api/sessions/{s['id']}/items")[1]["items"]), 6)
        # history round-trips into valid provider messages
        msgs = self.runner.messages(self.store.session(s["id"]))
        self.assertEqual([m["role"] for m in msgs], ["system", "user", "assistant", "tool", "assistant"])
        self.assertEqual(msgs[2]["tool_calls"][0]["id"], msgs[3]["tool_call_id"])

    def test_sse_replay_and_live(self):
        s = self.new_session()
        url = f"http://127.0.0.1:{self.port}/api/events?after=0&session={s["id"]}"
        got = []

        def listen():
            r = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.hkey}"})
            with urllib.request.urlopen(r, timeout=10) as resp:
                ev = {}
                for raw in resp:
                    line = raw.decode().rstrip("\n")
                    if line.startswith("id: "):
                        ev["id"] = int(line[4:])
                    elif line.startswith("event: "):
                        ev["event"] = line[7:]
                    elif line.startswith("data: "):
                        ev["data"] = json.loads(line[6:])
                    elif line == "" and ev:
                        got.append(ev)
                        ev = {}
                        if got[-1]["event"] == "turn.ended":
                            return

        th = threading.Thread(target=listen, daemon=True)
        th.start()
        time.sleep(0.3)
        self.req("POST", f"/api/sessions/{s['id']}/input", {"client_id": "c2", "text": "run: echo sse"})
        th.join(10)
        kinds = [e["event"] for e in got]
        self.assertEqual(kinds[0], "session.created")
        self.assertIn("item.created", kinds)
        self.assertIn("turn.ended", kinds)
        ids = [e["id"] for e in got]
        self.assertEqual(ids, sorted(ids))
        # replay from the middle with Last-Event-ID gives exactly the tail
        mid = ids[len(ids) // 2]
        tail = self.store.events_after(mid, session=s["id"])
        self.assertEqual([t[0] for t in tail if t[0] <= ids[-1]], [i for i in ids if i > mid])

    def test_visibility(self):
        s = self.new_session()
        self.assertEqual(self.req("GET", f"/api/sessions/{s['id']}", key=self.okey)[0], 404)
        self.assertEqual(self.req("GET", f"/api/sessions/{s['id']}", key=self.akey)[0], 200)

    def test_interrupt(self):
        s = self.new_session()
        self.req("POST", f"/api/sessions/{s['id']}/input", {"client_id": "c3", "text": "run: sleep 30"})
        time.sleep(0.5)
        # bash ignores the cancel flag mid-command in v0; interrupt stops the loop before the next step
        self.assertEqual(self.req("POST", f"/api/sessions/{s['id']}/interrupt")[1]["interrupted"], True)

    def test_static_and_cookie(self):
        base = f"http://127.0.0.1:{self.port}"
        with urllib.request.urlopen(base + "/") as r:
            self.assertIn(b"<html", r.read().lower())
        r = urllib.request.Request(base + "/api/auth/session", method="POST",
                                   headers={"Authorization": f"Bearer {self.hkey}", "X-Ligand": "1"})
        with urllib.request.urlopen(r) as resp:
            cookie = resp.headers["Set-Cookie"].split(";")[0]
            self.assertIn("HttpOnly", resp.headers["Set-Cookie"])
        with urllib.request.urlopen(urllib.request.Request(base + "/api/me", headers={"Cookie": cookie})) as resp:
            self.assertEqual(json.loads(resp.read())["participant"]["handle"], "sylvia")
        # cookie alone can't change state without the X-Ligand header (CSRF)
        r = urllib.request.Request(base + "/api/sessions", method="POST", data=b"{}", headers={"Cookie": cookie})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(r)
        self.assertEqual(cm.exception.code, 403)

    def test_byte_offsets(self):
        s = self.new_session()
        it = self.store.add_item(s["id"], "trn_x", self.agent["id"], "message", {"role": "assistant", "text": "ü✓"})
        self.store.update_item(s["id"], it["id"], append=("text", "x"))
        ev = self.store.events_after(0, session=s["id"])[-1][3]
        self.assertEqual(ev["offset"], len("ü✓".encode()))  # UTF-8 bytes

    def test_recover(self):
        s = self.new_session()
        t = self.store.create_turn({"id": "trn_stuck", "session": s["id"], "actor": self.human["id"],
                                    "client_id": "stuck", "started": "x", "ended": None})
        self.store.update_session(s["id"], {"state": "running"})
        self.assertGreaterEqual(self.store.recover(), 1)
        self.assertEqual(self.store.session(s["id"])["state"], "idle")
        self.assertEqual(self.store.items(s["id"])[-1]["type"], "notice")

    def test_auto_title(self):
        code, s = self.req("POST", "/api/sessions", {"agent": "flash", "model": "stub",
                                                     "placement": {"kind": "tin", "path": self.work}})
        self.assertEqual(s["title"], "New session")
        self.req("POST", f"/api/sessions/{s['id']}/input", {"client_id": "t", "text": "hello there"})
        self.wait_idle(s["id"])
        time.sleep(0.3)
        self.assertEqual(self.store.session(s["id"])["title"], "You said: hello there")  # the stub's reply

    def test_fs_and_projects(self):
        os.makedirs(os.path.join(self.work, "sub", ".git"), exist_ok=True)
        code, d = self.req("GET", "/api/fs/dirs?path=" + self.work)
        self.assertEqual(code, 200, d)
        self.assertIn({"name": "sub", "path": os.path.join(os.path.realpath(self.work), "sub"), "is_git": True}, d["entries"])
        self.assertEqual(self.req("GET", "/api/fs/dirs", key=self.akey)[0], 403)
        self.assertEqual(self.req("GET", "/api/fs/dirs?path=/nonexistent-x")[0], 400)
        code, pr = self.req("GET", "/api/projects")
        self.assertEqual(code, 200)
        self.assertEqual(pr[0]["path"], os.path.realpath(self.work))

    def test_queue_and_steer(self):
        s = self.new_session()
        sid = s["id"]
        self.req("POST", f"/api/sessions/{sid}/input", {"client_id": "q0", "text": "run: sleep 1.5; echo first"})
        time.sleep(0.3)
        code, r1 = self.req("POST", f"/api/sessions/{sid}/input", {"client_id": "q1", "text": "queued one"})
        self.assertEqual((code, r1["queued"]), (202, True))
        code, r2 = self.req("POST", f"/api/sessions/{sid}/input", {"client_id": "q2", "text": "queued two"})
        code, r3 = self.req("POST", f"/api/sessions/{sid}/input", {"client_id": "q3", "text": "never mind"})
        items = self.req("GET", f"/api/sessions/{sid}/items")[1]["items"]
        cancel_id = [i for i in items if i.get("text") == "never mind"][0]["id"]
        self.assertEqual(self.req("DELETE", f"/api/sessions/{sid}/queued/{cancel_id}")[0], 200)
        code, st = self.req("POST", f"/api/sessions/{sid}/input", {"client_id": "s1", "text": "steer note", "delivery": "steer"})
        self.assertEqual((code, st["queued"]), (202, False))
        self.assertEqual(self.req("POST", f"/api/sessions/{sid}/input", {"client_id": "s1", "text": "steer note", "delivery": "steer"})[1].get("duplicate"), True)
        t0 = time.time()
        while time.time() - t0 < 10:
            items = self.req("GET", f"/api/sessions/{sid}/items")[1]["items"]
            if not self.runner.busy(sid) and not any(i.get("queued") for i in items) and \
                    any(i.get("text", "").startswith("You said: queued two") for i in items):
                break
            time.sleep(0.1)
        texts = [(i["type"], i.get("role"), i.get("text", "")[:30]) for i in items]
        user_msgs = [t for t in texts if t[1] == "user"]
        self.assertEqual([t[2] for t in user_msgs][-4:], ["queued one", "queued two", "never mind", "steer note"])
        self.assertTrue([i for i in items if i.get("text") == "never mind"][0]["cancelled"])
        msgs = self.runner.messages(self.store.session(sid))
        self.assertNotIn("never mind", [m.get("content") for m in msgs])
        self.assertEqual(self.req("DELETE", f"/api/sessions/{sid}/queued/{cancel_id}")[0], 404)

    def test_queued_message_survives_a_restart(self):
        """The queue is in memory: after a restart the message joins the conversation, unanswered, and says so."""
        s = self.new_session()
        sid = s["id"]
        st = self.store
        t = st.create_turn({"id": new_id("trn"), "session": sid, "actor": self.human["id"], "client_id": "r0",
                            "started": now(), "ended": None})
        q = st.create_turn({"id": new_id("trn"), "session": sid, "actor": self.human["id"], "client_id": "r1",
                            "started": now(), "ended": None})
        st.add_item(sid, t["id"], self.human["id"], "message", {"role": "user", "text": "first"})
        old = st.add_item(sid, q["id"], self.human["id"], "message", {"role": "user", "text": "was queued", "queued": True})
        gone = st.add_item(sid, q["id"], self.human["id"], "message", {"role": "user", "text": "never mind",
                                                                       "queued": False, "cancelled": True})
        st.add_item(sid, t["id"], s["agent"], "message", {"role": "assistant", "text": "half an answer"})
        st.recover()
        items = st.items(sid)
        new = next(i for i in items if i.get("recovered"))
        self.assertEqual((new["text"], new["queued"], new["actor"]), ("was queued", False, self.human["id"]))
        was = st.item(sid, old["id"])
        self.assertEqual(new["sent_at"], was["at"])      # when it was written, not when ligand came back
        self.assertEqual((was["cancelled"], was["queued"], was["moved_to"]), (True, False, new["id"]))
        self.assertNotIn("moved_to", st.item(sid, gone["id"]))
        notes = [i["text"] for i in items if i["type"] == "notice" and i["turn"] == q["id"]]
        self.assertEqual(len(notes), 1)      # what happened to it; not also "this turn was cut off"
        self.assertIn("was queued, so it wasn't answered", notes[0])
        self.assertTrue(st.turn_by_client_id(sid, "r1")["ended"])
        self.assertFalse(self.runner.busy(sid))
        st.recover()      # again: nothing more happens
        self.assertEqual(st.items(sid), items)
        self.req("POST", f"/api/sessions/{sid}/input", {"client_id": "r2", "text": "go on"})
        self.wait_idle(sid)
        msgs = self.runner.messages(st.session(sid))
        self.assertEqual(json.dumps(msgs).count("was queued"), 2)      # the message, and the stub's echo of it
        self.assertRegex(msgs[-2]["content"], r"\A\[sent [^\]]+ UTC\]\nwas queued\n\n\[sent [^\]]+ UTC\]\ngo on\Z")
        self.assertTrue(st.verify_chain()[0])

    def test_late_steer_answered(self):
        s = self.new_session()
        sid = s["id"]
        self.req("POST", f"/api/sessions/{sid}/input", {"client_id": "l0", "text": "run: sleep 1"})
        time.sleep(0.3)  # the stub's only model call is done; the bash call is running
        self.req("POST", f"/api/sessions/{sid}/input", {"client_id": "l1", "text": "late steer", "delivery": "steer"})
        t0 = time.time()
        while time.time() - t0 < 10:
            items = self.store.items(sid)
            if not self.runner.busy(sid) and items[-1]["type"] == "message" and items[-1]["role"] == "assistant":
                break
            time.sleep(0.1)
        self.assertIn("late steer", self.store.items(sid)[-1]["text"])

    def test_context_compaction(self):
        from ligand import loop
        old_dir = loop.SPILL_DIR
        loop.SPILL_DIR = os.path.join(self.tmp, "spill")
        self.addCleanup(setattr, loop, "SPILL_DIR", old_dir)
        s = self.new_session()
        big = "python3 -c \"print('x' * 3000 + ' MARK%d')\""
        for i in range(8):
            self.req("POST", f"/api/sessions/{s['id']}/input", {"client_id": f"k{i}", "text": "run: " + big % i})
            self.wait_idle(s["id"])
        tools = [m for m in self.runner.messages(self.store.session(s["id"])) if m["role"] == "tool"]
        self.assertEqual([f"MARK{i}" in t["content"] for i, t in enumerate(tools)], [True] * 8)   # all in full
        self.store.update_memory(s["id"], {"elide_to": 4})   # as "Fold now" does
        msgs = self.runner.messages(self.store.session(s["id"]))
        tools = [m for m in msgs if m["role"] == "tool"]
        self.assertEqual(len(tools), 8)
        # same provider call_id every turn: each call must still get its own output
        ids = [c["id"] for m in msgs for c in (m.get("tool_calls") or [])]
        self.assertEqual(len(set(ids)), 8, ids)
        # turns 1-4 elided, 5-8 in full
        self.assertTrue(all("elided" in t["content"] for t in tools[:4]), [t["content"][:80] for t in tools[:4]])
        for i, t in enumerate(tools[4:], 4):
            self.assertIn(f"MARK{i}", t["content"])
        # the stub points at a spill file that holds the full output
        res = [it for it in self.store.items(s["id"]) if it["type"] == "tool_result"]
        self.assertTrue(res[0]["spill"])
        self.assertIn(res[0]["spill"], tools[0]["content"])
        with open(res[0]["spill"]) as f:
            self.assertIn("MARK0", f.read())
        # session_recall finds elided text and fetches whole outputs
        sess = self.store.session(s["id"])
        r = loop.SESSION_TOOLS["session_recall"][1](self.runner, sess, query="mark1")
        self.assertIn("MARK1", r.text)
        r = loop.SESSION_TOOLS["session_recall"][1](self.runner, sess, call_id=res[2]["call_id"], limit=200)
        self.assertIn("more chars", r.text)
        r = loop.SESSION_TOOLS["session_recall"][1](self.runner, sess, call_id=res[2]["call_id"], offset=2900)
        self.assertIn("MARK2", r.text)
        # review fixes: recall must not find its own query; spill names stay distinct; ids keep provider format
        self.req("POST", f"/api/sessions/{s['id']}/input", {"client_id": "kz", "text": "hello"})
        self.wait_idle(s["id"])
        self.store.add_item(s["id"], self.store.items(s["id"])[-1]["turn"], s["agent"], "tool_call",
                            {"call_id": "rc1", "tool": "session_recall", "args": {"query": "zzz-nothing"}, "status": "done"})
        r = loop.SESSION_TOOLS["session_recall"][1](self.runner, sess, query="zzz-nothing")
        self.assertIn("no matches", r.text)
        self.assertNotEqual(loop._spill_name("functions.bash:0"), loop._spill_name("functions.bash_0"))
        self.assertEqual(len({c["id"] for m in msgs for c in (m.get("tool_calls") or [])}), 8)
        used = {"functions.bash:0"}
        c = {"id": "functions.bash:0", "name": "bash", "arguments": "{}"}
        turn = {"id": self.store.items(s["id"])[-1]["turn"]}
        it, _, _ = self.runner._record_call(sess, turn, c, used)
        self.assertEqual(it["call_id"], "functions.bash:1")

    def test_session_notes(self):
        from ligand import loop
        s = self.new_session()
        for i in range(2):
            self.req("POST", f"/api/sessions/{s['id']}/input", {"client_id": f"n{i}", "text": f"msg {i}"})
            self.wait_idle(s["id"])
        sess = self.store.session(s["id"])
        r = loop.SESSION_TOOLS["notes_update"][1](self.runner, sess, notes="Goal: test notes.\nNext: check.")
        self.assertTrue(r.ok)
        users = [m for m in self.runner.messages(self.store.session(s["id"])) if m["role"] == "user"]
        self.assertIn("Goal: test notes.", users[-1]["content"])
        self.assertNotIn("session-notes", users[0]["content"])
        self.assertTrue(users[-1]["content"].endswith("msg 1"))
        self.assertFalse(loop.SESSION_TOOLS["notes_update"][1](self.runner, sess, notes="x" * 7000).ok)
        code, r = self.req("PATCH", f"/api/sessions/{s['id']}", {"notes": "edited by human"})
        self.assertEqual(code, 200, r)
        self.assertEqual(self.store.session(s["id"])["notes"], "edited by human")
        self.assertEqual(self.req("PATCH", f"/api/sessions/{s['id']}", {"notes": 5})[0], 400)

    def test_connections_and_sessions_as_actors(self):
        code, c = self.req("GET", "/api/connections")
        self.assertEqual(code, 200)
        self.assertIn("stub", [x["id"] for x in c["connections"]])
        self.assertTrue(all("connection" in m for m in self.req("GET", "/api/models")[1]["models"]))
        code, s = self.req("POST", "/api/sessions", {"title": "t", "model": "stub",
                                                     "placement": {"kind": "tin", "path": self.work}})
        self.assertEqual(code, 201, s)
        internal = self.store.participant("ligand")
        self.assertTrue(internal and internal.get("internal"))
        self.assertEqual(s["agent"], internal["id"])
        self.assertTrue(s["handle"])
        ps = self.req("GET", "/api/participants")[1]["participants"]
        self.assertNotIn("ligand", [p["handle"] for p in ps])
        self.assertNotIn("flash", [p["handle"] for p in ps])       # built-in agent: not a participant
        self.assertIn("mica", [p["handle"] for p in ps])           # outside agent: still one
        self.req("POST", f"/api/sessions/{s['id']}/input", {"client_id": "m1", "text": "hello"})
        self.wait_idle(s["id"])
        msg = [it for it in self.store.items(s["id"]) if it["type"] == "message" and it["role"] == "assistant"]
        self.assertEqual(msg[-1].get("model"), "stub")
        sysmsg = self.runner.messages(self.store.session(s["id"]))[0]["content"]
        self.assertIn(s["handle"], sysmsg)

    def test_zz_chain(self):
        ok, n, _ = self.store.verify_chain()
        self.assertTrue(ok)
        self.assertGreater(n, 10)
        # tamper -> detected
        self.store.db.execute("UPDATE events SET data='{}' WHERE seq=2")
        self.assertFalse(self.store.verify_chain()[0])



class StoreTx(unittest.TestCase):
    def test_failed_write_rolls_back(self):
        st = Store(tmpdir())
        st.add_participant("s", "human", "S")
        with self.assertRaises(TypeError):
            st.add_participant("x", "agent", object())   # not JSON-serialisable, fails mid-transaction
        st.add_participant("y", "agent", "Y")            # a stuck transaction would make this raise
        self.assertTrue(st.verify_chain()[0])

if __name__ == "__main__":
    unittest.main(verbosity=2)
