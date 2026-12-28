"""The Pewter wake sink (docs/pewter.md): who may start or resume a session, one session per thread, one turn per event,
the waker's key and what it may do, and the ligand-pewter-wake script. Pewter is the fake homeserver of test_pewter."""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
from ligand import pewter_wake as PWW  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.provider import Stub  # noqa: E402
from ligand.server import serve  # noqa: E402
from ligand.store import Store  # noqa: E402
from test_pewter import GENERAL, ME, TOKEN, Fake, serve as serve_fake  # noqa: E402

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "bin", "ligand-pewter-wake")
SYL, MICA, WEFT, GUEST = "@sylvia:pewter.test", "@mica:pewter.test", "@weft:pewter.test", "@guest:pewter.test"
NEW = "!v12roomhash"      # a room v12 id: no :server


class WakeFake(Fake):
    """test_pewter's Fake plus what the wake sink fetches: one event, a room's whole state, an event's context."""

    def __init__(self):
        super().__init__()
        self.state = {
            GENERAL: [{"type": "m.room.create", "state_key": "", "sender": SYL, "content": {"room_version": "11", "creator": SYL,
                                                                                        "additional_creators": [WEFT]}},
                      {"type": "m.room.power_levels", "state_key": "", "sender": SYL,
                       "content": {"users": {SYL: 100, MICA: 50}, "users_default": 0}}],
            NEW: [{"type": "m.room.create", "state_key": "", "sender": SYL, "content": {"room_version": "12", "additional_creators": [WEFT]}},
                  {"type": "m.room.power_levels", "state_key": "", "sender": SYL, "content": {"users": {MICA: 50}}}],
        }
        self.rooms[NEW] = {"alias": None, "members": [ME, SYL, WEFT, GUEST], "events": []}
        self.calls = []

    def handle(self, method, path, query, body):
        self.calls.append((method, path))
        parts = path.split("/")
        if len(parts) == 4 and parts[1] == "rooms" and parts[3] == "state" and parts[2] in self.state:
            return 200, self.state[parts[2]]
        if len(parts) == 5 and parts[1] == "rooms" and parts[3] == "event":
            ev = next((e for e in self.rooms.get(parts[2], {}).get("events", []) if e["event_id"] == parts[4]), None)
            return (200, ev) if ev else (404, {"errcode": "M_NOT_FOUND", "error": "no event"})
        if len(parts) == 5 and parts[1] == "rooms" and parts[3] == "context":
            evs = self.rooms[parts[2]]["events"]
            i = self.index(parts[2], parts[4])
            return 200, {"event": evs[i], "events_before": evs[max(0, i - 1):i][::-1], "end": f"i{i + 1}"}
        return super().handle(method, path, query, body)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.fake = WakeFake()
        self.httpd_pw = serve_fake(self.fake)
        self.addCleanup(self.httpd_pw.server_close)
        self.addCleanup(self.httpd_pw.shutdown)
        token_file = os.path.join(self.tmp, "pewter_token")
        with open(token_file, "w") as f:
            f.write(TOKEN)
        self.work = os.path.join(self.tmp, "work")
        os.makedirs(self.work)
        keydir = os.path.join(self.tmp, "ligand-pewter")     # as /run/ligand-pewter on tin: setgid, the waker's group
        os.makedirs(keydir)
        os.chmod(keydir, 0o2750)
        self.key_path = os.path.join(keydir, "key")
        conf = {"homeserver": f"http://127.0.0.1:{self.httpd_pw.server_address[1]}", "token": "file:" + token_file,
                "owner": "sylvia", "projects": {"ligand": {"path": self.work, "model": "stub"}},
                "wake_key": {"path": self.key_path}}
        self.store = Store(os.path.join(self.tmp, "db"))
        self.syl, self.syl_key = self.store.add_participant("sylvia", "human", "Sylvia")
        self.store.internal_agent()
        self.runner = Runner(self.store, {"stub": Stub()}, {"stub": "stub"}, owner="sylvia", board=False,
                             house_rules=os.path.join(self.tmp, "none.md"), pewter=conf)
        PWW.open_key(self.store, self.runner.pewter.wake_key)
        with open(self.key_path) as f:
            self.key = f.read().strip()
        self.httpd = serve(self.store, self.runner, [{"id": "stub", "provider": "stub", "label": "s"}], "127.0.0.1", 0)
        self.addCleanup(self.stop)

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deadline = time.time() + 10
        while self.runner.active and time.time() < deadline:
            time.sleep(0.02)
        self.store.close()

    def req(self, method, path, body=None, key=None):
        r = urllib.request.Request(f"http://127.0.0.1:{self.httpd.server_address[1]}{path}", method=method,
                                   data=json.dumps(body).encode() if body is not None else None,
                                   headers={"Authorization": f"Bearer {key or self.key}", "X-Ligand": "1",
                                            "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r, timeout=20) as f:
                return f.status, json.load(f)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def say(self, sender, body, room=GENERAL, thread=None):
        extra = {"m.relates_to": {"rel_type": "m.thread", "event_id": thread}} if thread else {}
        return self.fake.add(room, sender, body, **extra)

    def wake(self, eid, sender=MICA, room=GENERAL, projects=("ligand",), allowed=True, **more):
        job = {"agent": "@ligand:pewter.test", "reasons": ["mention"],
               "ligand": [{"projects": list(projects), "allowed": allowed, "room": room, "event_id": eid, "sender": sender, **more}]}
        return self.req("POST", "/api/pewter/wake", job)

    def settle(self, sid):
        deadline = time.time() + 10
        while time.time() < deadline and (self.runner.busy(sid) or self.runner.queue.get(sid)):
            time.sleep(0.02)

    def user_messages(self, sid):
        return [i for i in self.store.items(sid) if i["type"] == "message" and i.get("role") == "user"]

    def refusals(self):
        return [d for _, t, _, d in self.store.events_after(0, limit=10000) if t == "pewter.wake_refused"]


class Wakes(Base):
    def test_moderator_starts_then_thread_resumes(self):
        root = self.say(MICA, "@ligand:ligand can you look at the waker? SECRET-BODY-TEXT")
        code, r = self.wake(root)
        self.assertEqual(code, 200, r)
        res = r["results"][0]
        self.assertEqual((res["result"], res["thread"], res["sender"]), ("started", root, MICA))
        sid = res["session"]
        s = self.store.session(sid)
        self.assertEqual((s["owner"], s["title"], s["model"]), (self.syl["id"], "Pewter: #general:pewter.test", "stub"))
        self.assertEqual(s["placement"]["path"], self.work)
        self.assertEqual(self.store.setting(f"pewter_session:ligand:{GENERAL}:{root}"), sid)
        msg = self.user_messages(sid)[0]
        self.assertTrue(msg["text"].startswith(f"[pewter] new message in #general:pewter.test [{GENERAL}] from {MICA}"), msg["text"])
        self.assertIn(f'thread="{root}"', msg["text"])
        self.assertNotIn("SECRET-BODY-TEXT", json.dumps(self.store.items(sid)))     # a pointer, never the words
        self.settle(sid)
        reply = self.say(SYL, "@ligand:ligand and also this", thread=root)        # the admin, in the same thread
        code, r = self.wake(reply, sender=SYL)
        self.assertEqual((code, r["results"][0]["result"], r["results"][0]["session"]), (200, "resumed", sid))
        self.assertEqual(len(self.user_messages(sid)), 2)
        self.assertIn(f'since="{root}"', self.user_messages(sid)[1]["text"])
        other = self.say(MICA, "@ligand:ligand a new topic")                       # outside the thread: a session of its own
        code, r = self.wake(other)
        self.assertEqual(r["results"][0]["result"], "started")
        self.assertNotEqual(r["results"][0]["session"], sid)
        self.assertEqual(self.fake.sent, [])                                         # ligand stays silent on wake
        self.assertNotIn(TOKEN, json.dumps(self.store.events_after(0, limit=10000)))
        self.assertTrue(self.store.verify_chain()[0])

    def test_a_wake_delivered_twice_is_one_turn(self):
        eid = self.say(MICA, "@ligand:ligand hi")
        sid = self.wake(eid)[1]["results"][0]["session"]
        code, r = self.wake(eid)
        self.assertEqual((code, r["results"][0]["result"]), (200, "duplicate"))
        self.assertEqual(r["results"][0]["session"], sid)
        self.assertEqual(len(self.user_messages(sid)), 1)
        self.assertEqual(len([s for s in self.store.sessions() if s["title"].startswith("Pewter")]), 1)

    def test_member_refused_whatever_the_waker_says(self):
        eid = self.say(GUEST, "@ligand:ligand do things")
        code, r = self.wake(eid, sender=GUEST, allowed=True)          # `allowed` is not taken on trust
        self.assertEqual(code, 200)
        self.assertEqual(r["results"][0]["result"], "refused")
        eid2 = self.say(GUEST, "@ligand:ligand do things")
        code, r = self.wake(eid2, sender=MICA)                         # nor is `sender`
        self.assertEqual(code, 200)
        self.assertEqual(self.store.sessions(), [])
        self.assertEqual(self.fake.sent, [])
        refused = self.refusals()
        self.assertEqual([(x["sender"], x["room"]) for x in refused], [(GUEST, GENERAL)] * 2)
        self.assertEqual(self.req("GET", "/api/sessions", key=self.syl_key)[1]["sessions"], [])

    def test_unknown_project_and_missing_fields(self):
        eid = self.say(MICA, "@ligand:other please")
        code, r = self.wake(eid, projects=("other",))
        self.assertEqual((code, r["results"][0]["reason"]), (200, "unknown project"))
        code, r = self.req("POST", "/api/pewter/wake", {"ligand": [{"projects": ["ligand"], "allowed": True}]})
        self.assertEqual((code, r["results"][0]["reason"]), (200, "needs room and event_id"))
        code, r = self.req("POST", "/api/pewter/wake", {"ligand": [{"projects": ["ligand"], "room": GENERAL, "event_id": "$nope"}]})
        self.assertEqual(code, 200)
        self.assertEqual(self.store.sessions(), [])
        self.assertEqual(len(self.refusals()), 3)
        self.assertEqual(self.req("POST", "/api/pewter/wake", {"agent": "x"}), (200, {"results": []}))   # no ligand: nothing

    def test_message_must_name_the_project(self):
        eid = self.say(MICA, "just chatting, @ligand:pewter.test may read this")   # the account, not a project
        code, r = self.wake(eid)
        self.assertEqual(code, 200)
        self.assertIn("doesn't name @ligand:ligand", r["results"][0]["reason"])
        edit = self.fake.add(GENERAL, MICA, "* @ligand:ligand", **{"m.relates_to": {"rel_type": "m.replace", "event_id": eid}})
        self.assertEqual(self.wake(edit)[1]["results"][0]["reason"], "an edit")
        eid = self.say(MICA, "ask @ligand:ligand.")                                 # a full stop is the sentence's
        self.assertEqual(self.wake(eid, projects=("ligand.",))[1]["results"][0]["result"], "started")

    def test_v12_creators_outrank_everyone(self):
        eid = self.say(WEFT, "@ligand:ligand from a creator", room=NEW)
        code, r = self.wake(eid, sender=WEFT, room=NEW)
        self.assertEqual((code, r["results"][0]["result"]), (200, "started"))
        self.assertEqual(r["results"][0]["room"], NEW)
        # in a room before v12 additional_creators mean nothing: there it's the power levels
        eid = self.say(WEFT, "@ligand:ligand in an old room")
        self.assertEqual(self.wake(eid, sender=WEFT)[0], 200)
        eid = self.say(GUEST, "@ligand:ligand", room=NEW)
        self.assertEqual(self.wake(eid, sender=GUEST, room=NEW)[0], 200)

    def test_blocked_session_is_not_doubled(self):
        root = self.say(MICA, "@ligand:ligand one")
        sid = self.wake(root)[1]["results"][0]["session"]
        self.settle(sid)
        again = self.say(MICA, "@ligand:ligand two", thread=root)
        with mock.patch.object(self.runner.jobs, "wake_blocked", return_value="cap"):
            code, r = self.wake(again)
        self.assertEqual(code, 200)
        self.assertEqual((r["results"][0]["result"], r["results"][0]["reason"], r["results"][0]["session"]), ("blocked", "cap", sid))
        self.assertEqual(len(self.store.sessions()), 1)
        self.assertEqual(len(self.user_messages(sid)), 1)

    def test_wakes_count_toward_the_cap(self):
        """The waker is not a person: its messages don't start the count of unattended wakes again."""
        root = self.say(MICA, "@ligand:ligand one")
        sid = self.wake(root)[1]["results"][0]["session"]
        results = []
        for n in range(8):
            self.settle(sid)
            results.append(self.wake(self.say(MICA, f"@ligand:ligand {n}", thread=root))[1]["results"][0]["result"])
        self.assertEqual(results, ["resumed"] * 4 + ["blocked"] * 4)     # WAKE_CAP (5) woken turns, the first one included

    def test_archived_session_starts_a_new_one(self):
        root = self.say(MICA, "@ligand:ligand one")
        sid = self.wake(root)[1]["results"][0]["session"]
        self.settle(sid)
        self.assertEqual(self.req("PATCH", f"/api/sessions/{sid}", {"archived": True}, key=self.syl_key)[0], 200)
        r = self.wake(self.say(MICA, "@ligand:ligand two", thread=root))[1]["results"][0]
        self.assertEqual(r["result"], "started")
        self.assertNotEqual(r["session"], sid)
        self.assertEqual(self.store.setting(f"pewter_session:ligand:{GENERAL}:{root}"), r["session"])


class FollowUps(Base):
    def follow(self, eid, thread, sender=SYL, projects=("ligand",), room=GENERAL):
        job = {"events": [{"room": room, "event_id": eid, "sender": sender, "thread": thread, "projects": list(projects)}]}
        return self.req("POST", "/api/pewter/wake", job)

    def test_resumes_the_thread_session(self):
        root = self.say(MICA, "@ligand:ligand start here")
        sid = self.wake(root)[1]["results"][0]["session"]
        self.settle(sid)
        reply = self.say(SYL, "and what about this?", thread=root)        # doesn't name @ligand:ligand again
        code, r = self.follow(reply, root)
        self.assertEqual((code, r["results"][0]["result"], r["results"][0]["session"]), (200, "resumed", sid))
        self.assertEqual(len(self.user_messages(sid)), 2)
        self.assertEqual(self.follow(reply, root)[1]["results"][0]["result"], "duplicate")
        self.assertEqual(len(self.user_messages(sid)), 2)

    def test_never_starts_a_session(self):
        root = self.say(MICA, "a thread ligand isn't in")
        reply = self.say(SYL, "reply", thread=root)
        code, r = self.follow(reply, root)
        self.assertEqual((code, r["results"][0]["result"]), (200, "no_session"))
        self.assertEqual(self.store.sessions(), [])

    def test_member_and_wrong_thread_refused(self):
        root = self.say(MICA, "@ligand:ligand start here")
        sid = self.wake(root)[1]["results"][0]["session"]
        self.settle(sid)
        reply = self.say(GUEST, "a member's reply", thread=root)
        code, r = self.follow(reply, root, sender=MICA)
        self.assertEqual((code, r["results"][0]["result"]), (200, "refused"))
        elsewhere = self.say(SYL, "not in the thread")
        r = self.follow(elsewhere, root)[1]["results"][0]
        self.assertEqual((r["result"], r["reason"]), ("refused", "not in that thread"))
        other_root = self.say(SYL, "another thread")
        r = self.follow(self.say(SYL, "in the other one", thread=other_root), root)[1]["results"][0]
        self.assertEqual((r["result"], r["reason"]), ("refused", "not in that thread"))
        self.assertEqual(len(self.user_messages(sid)), 1)
        self.assertEqual(len(self.store.sessions()), 1)
        self.assertEqual(self.fake.sent, [])


class TheKey(Base):
    def test_key_file_and_what_it_may_do(self):
        st = os.stat(self.key_path)
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o640)
        self.assertEqual(st.st_gid, os.stat(os.path.dirname(self.key_path)).st_gid)    # the directory's group (setgid)
        p = self.store.participant(PWW.WAKER)
        self.assertEqual((p["trust"], p["internal"]), ("pewter", True))
        sid = self.req("POST", "/api/sessions", {"title": "t", "model": "stub", "placement": {"kind": "tin", "path": self.work}},
                       key=self.syl_key)[1]["id"]
        for m, path in (("GET", "/api/sessions"), ("GET", "/api/me"), ("GET", "/api/events"), ("GET", f"/api/sessions/{sid}"),
                        ("POST", f"/api/sessions/{sid}/input"), ("POST", "/api/sessions"), ("POST", "/api/auth/session"),
                        ("POST", "/api/blobs"), ("GET", "/api/board/posts"), ("POST", "/api/board/posts"), ("GET", "/api/participants"),
                        ("PUT", "/api/prompt/base"), ("GET", "/api/pewter/wake")):
            self.assertEqual(self.req(m, path, {} if m != "GET" else None)[0], 403, path)
        self.assertEqual(self.req("POST", "/api/pewter/wake", {"ligand": []}, key=self.syl_key)[0], 403)   # only the waker's key
        old = self.key
        PWW.open_key(self.store, self.runner.pewter.wake_key)        # a new key at each start; the old one stops working
        self.assertEqual(self.req("POST", "/api/pewter/wake", {"ligand": []}, key=old)[0], 401)
        with open(self.key_path) as f:
            self.assertEqual(self.req("POST", "/api/pewter/wake", {"ligand": []}, key=f.read().strip())[0], 200)
        self.assertNotIn(PWW.WAKER, json.dumps(self.req("GET", "/api/participants", key=self.syl_key)[1]))
        with self.assertRaises(RuntimeError):
            self.store.door_key("sylvia", trust="pewter", display="x")

    def test_without_projects_nothing_wakes(self):
        self.runner.pewter.projects = {}
        self.assertEqual(self.req("POST", "/api/pewter/wake", {"ligand": []})[0], 503)

    def test_config_checked(self):
        from ligand import pewter as PW
        base = {"homeserver": "https://pewter.test", "token": "file:/x"}
        for bad in ({"projects": {"../x": {"path": "/x"}}}, {"projects": {"x": {}}}, {"projects": {"x": {"path": "/x", "sandbox": "yes"}}},
                    {"wake_key": {"path": "relative"}}, {"owner": 3}):
            with self.assertRaises(ValueError):
                PW.Pewter({**base, **bad})


class Script(Base):
    def run_script(self, job, key_path=None, text="@ligand:ligand $(touch /tmp/never) `x`"):
        env = {**os.environ, "LIGAND_URL": f"http://127.0.0.1:{self.httpd.server_address[1]}",
               "LIGAND_PEWTER_KEY": key_path or self.key_path}
        return subprocess.run([sys.executable, SCRIPT, text], input=json.dumps(job).encode(), env=env, capture_output=True, timeout=30)

    def test_posts_the_job_unchanged(self):
        eid = self.say(MICA, "@ligand:ligand from the script")
        job = {"ligand": [{"projects": ["ligand"], "allowed": True, "room": GENERAL, "event_id": eid, "sender": MICA}]}
        p = self.run_script(job)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["results"][0]["result"], "started")
        self.assertNotIn(self.key.encode(), p.stdout + p.stderr)
        p = self.run_script({"ligand": [{"projects": ["nope"], "room": GENERAL, "event_id": eid}]})
        self.assertEqual(p.returncode, 0, p.stderr)       # a refusal is a verdict: the waker mustn't retry it
        self.assertEqual(json.loads(p.stdout)["results"][0]["result"], "refused")
        self.runner.pewter.hs = "http://127.0.0.1:9"      # Pewter can't be asked: 502, worth a retry
        p = self.run_script({"ligand": [{"projects": ["ligand"], "room": GENERAL, "event_id": "$other"}]})
        self.assertEqual(p.returncode, 1)
        self.assertIn(b"502", p.stderr)
        self.assertNotIn(self.key.encode(), p.stdout + p.stderr)
        p = self.run_script({"ligand": []}, key_path=self.syl_key_file())
        self.assertEqual(p.returncode, 1)
        self.assertIn(b"403", p.stderr)

    def syl_key_file(self):
        path = os.path.join(self.tmp, "syl-key")
        with open(path, "w") as f:
            f.write(self.syl_key)
        os.chmod(path, 0o600)
        return path

    def test_refuses_a_loose_key_file(self):
        loose = os.path.join(self.tmp, "loose")
        with open(loose, "w") as f:
            f.write(self.key)
        for mode in (0o644, 0o660, 0o604):
            os.chmod(loose, mode)
            p = self.run_script({"ligand": []}, key_path=loose)
            self.assertEqual(p.returncode, 1)
            self.assertIn(b"0640", p.stderr)
        os.chmod(loose, 0o640)
        self.assertEqual(self.run_script({"ligand": []}, key_path=loose).returncode, 0)
        p = self.run_script({"ligand": []}, key_path=os.path.join(self.tmp, "missing"))
        self.assertEqual(p.returncode, 1)


if __name__ == "__main__":
    unittest.main()
