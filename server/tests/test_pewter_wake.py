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
from ligand import pewter as PW_PEWTER  # noqa: E402
from ligand import tools as PW_T  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.provider import Stub  # noqa: E402
from ligand.server import Api, serve  # noqa: E402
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
        self.puts = []                  # job state events ligand wrote: (room, type, state_key, content)
        self.state_forbidden = False    # as if @ligand had power 0 in the room

    def handle(self, method, path, query, body):
        self.calls.append((method, path))
        parts = path.split("/")
        if method == "PUT" and len(parts) == 6 and parts[1] == "rooms" and parts[3] == "state":
            if self.state_forbidden:
                return 403, {"errcode": "M_FORBIDDEN", "error": "you don't have permission to post that to the room"}
            self.puts.append((parts[2], parts[4], parts[5], body))
            return 200, {"event_id": f"$state{len(self.puts)}"}
        if method == "GET" and len(parts) == 6 and parts[3] == "state" and parts[4] == "m.room.pinned_events":   # the last pins put
            put = [c for r, t, k, c in self.puts if (r, t, k) == (parts[2], parts[4], parts[5])]
            return (200, put[-1]) if put else (404, {"errcode": "M_NOT_FOUND", "error": "no state"})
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

    def job_states(self, root, room=GENERAL):
        return [c for r, t, k, c in self.fake.puts if (r, t, k) == (room, PWW.JOB_TYPE, root)]

    def wait_state(self, root, want, room=GENERAL):
        deadline = time.time() + 10
        while time.time() < deadline and not (self.job_states(root, room) and self.job_states(root, room)[-1]["state"] == want):
            time.sleep(0.02)
        states = self.job_states(root, room)
        self.assertTrue(states and states[-1]["state"] == want, [c["state"] for c in states])
        return states[-1]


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
        notes = [m for m in self.fake.sent if "not delivered" in json.dumps(m)]
        self.assertEqual(len(notes), 1, self.fake.sent)                    # said once in the thread, not on every wake

    def test_the_owner_restarts_a_stopped_job(self):
        """After Stop, the owner's Pewter message starts the job again (as a message in ligand does); an agent's doesn't."""
        root = self.say(SYL, "@ligand:ligand one")
        sid = self.wake(root, sender=SYL)[1]["results"][0]["session"]
        self.settle(sid)
        with mock.patch.object(self.runner.jobs, "wake_blocked", return_value="interrupted"):
            self.assertEqual(self.wake(self.say(MICA, "@ligand:ligand go", thread=root))[1]["results"][0]["result"], "blocked")
            self.assertEqual(self.wake(self.say(SYL, "@ligand:ligand go on", thread=root), sender=SYL)[1]["results"][0]["result"],
                             "resumed")

    def test_the_owner_is_never_capped(self):
        """Sylvia's follow-ups are a person's word: they resume past the cap and start its count again."""
        root = self.say(MICA, "@ligand:ligand one")
        sid = self.wake(root)[1]["results"][0]["session"]
        for n in range(6):
            self.settle(sid)
            self.wake(self.say(MICA, f"@ligand:ligand {n}", thread=root))
        self.settle(sid)
        self.assertEqual(self.wake(self.say(MICA, "@ligand:ligand still?", thread=root))[1]["results"][0]["result"], "blocked")
        self.assertEqual(self.wake(self.say(SYL, "@ligand:ligand helo?", thread=root), sender=SYL)[1]["results"][0]["result"],
                         "resumed")
        self.settle(sid)
        self.assertEqual(self.wake(self.say(MICA, "@ligand:ligand again", thread=root))[1]["results"][0]["result"], "resumed")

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

    def test_a_follow_up_joins_the_running_turn(self):
        root = self.say(MICA, "@ligand:ligand start here")
        sid = self.wake(root)[1]["results"][0]["session"]
        self.settle(sid)
        running = self.store.create_turn({"id": "trn_running", "session": sid, "actor": "agent", "client_id": None,
                                          "started": "2027-01-01T00:00:00Z", "ended": None})
        with self.runner.lock:
            self.runner.active_turn[sid] = running["id"]
        try:
            reply = self.say(SYL, "stop, try the other deck first", thread=root)
            code, r = self.follow(reply, root)
            self.assertEqual((code, r["results"][0]["result"]), (200, "resumed"))
            mine = [i for i in self.store.items(sid) if i["type"] == "message" and i.get("role") == "user"][-1]
            self.assertEqual(mine["turn"], running["id"])           # into the turn that's running, at its next step
            self.assertTrue(mine.get("steered"))
            self.assertFalse(mine.get("queued"))
            self.assertEqual(self.runner.queue.get(sid, []), [])    # not held back until the turn ends
        finally:
            with self.runner.lock:
                self.runner.active_turn.pop(sid, None)

    def test_a_message_for_someone_else_stays_out(self):
        """Sylvia 01-01: `@weft can you check this` in a job's thread was steered into the job's turn."""
        root = self.say(MICA, "@ligand:ligand start here")
        sid = self.wake(root)[1]["results"][0]["session"]
        self.settle(sid)
        n = len(self.user_messages(sid))
        pill = self.fake.add(GENERAL, SYL, "weft can you check this", **{"m.relates_to": {"rel_type": "m.thread", "event_id": root},
                                                                          "m.mentions": {"user_ids": [WEFT]}})
        self.assertEqual(self.follow(pill, root)[1]["results"][0]["result"], "not_addressed")
        typed = self.say(SYL, f"{WEFT} and @mica:pewter.test, look", thread=root)
        self.assertEqual(self.follow(typed, root)[1]["results"][0]["result"], "not_addressed")
        self.assertEqual(len(self.user_messages(sid)), n)
        both = self.say(SYL, f"{WEFT} see this, and @ligand:pewter.test too", thread=root)
        self.assertEqual(self.follow(both, root)[1]["results"][0]["result"], "resumed")
        self.settle(sid)
        plain = self.say(SYL, "how was this trained?", thread=root)
        self.assertEqual(self.follow(plain, root)[1]["results"][0]["result"], "resumed")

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
                    {"projects": {"x": {"path": "/x", "backend": "unknown"}}},
                    {"projects": {"x": {"path": "/x", "backend": "agy", "sandbox": True}}},
                    {"projects": {"x": {"path": "/x", "backend": "claude-code", "sandbox": True}}},
                    {"wake_key": {"path": "relative"}}, {"owner": 3}):
            with self.assertRaises(ValueError):
                PW.Pewter({**base, **bad})


class JobState(Base):
    """The #jobs header: a net.intentiondense.pewter.job state event, keyed by the thread root, written with ligand's token."""

    def test_written_on_start_and_after_each_turn(self):
        root = self.say(MICA, "@ligand:ligand go")
        sid = self.wake(root)[1]["results"][0]["session"]
        first = self.job_states(root)[0]
        self.assertEqual({k: first[k] for k in ("session_id", "project", "folder", "model", "state", "thread", "room", "sandbox")},
                         {"session_id": sid, "project": "ligand", "folder": self.work, "model": "stub", "state": "running",
                          "thread": root, "room": GENERAL, "sandbox": False})
        self.assertIsInstance(first["started_at"], int)
        self.assertLessEqual(abs(first["started_at"] - time.time()), 5)
        self.settle(sid)
        done = self.wait_state(root, "waiting")
        self.assertTrue(done["waiting_for_human"])
        self.assertEqual(done["started_at"], first["started_at"])
        self.assertIn("tokens_used", done)
        self.assertEqual(self.store.setting(f"pewter_job:{sid}")["thread"], root)
        reply = self.say(SYL, "@ligand:ligand more", thread=root)            # a resume says running again, then waiting
        self.assertEqual(self.wake(reply, sender=SYL)[1]["results"][0]["result"], "resumed")
        self.settle(sid)
        self.wait_state(root, "waiting")
        self.assertIn("running", [c["state"] for c in self.job_states(root)[1:]])
        self.assertEqual(self.fake.sent, [])                                  # still no message posted

    def test_a_refused_put_doesnt_touch_the_session(self):
        self.fake.state_forbidden = True                                      # @ligand without power 50 in the room
        root = self.say(MICA, "@ligand:ligand go")
        code, r = self.wake(root)
        self.assertEqual((code, r["results"][0]["result"]), (200, "started"))
        sid = r["results"][0]["session"]
        self.settle(sid)
        self.assertTrue([i for i in self.store.items(sid) if i["type"] == "message" and i.get("role") == "assistant"])
        deadline = time.time() + 10
        failed = []
        while time.time() < deadline and len(failed) < 2:
            failed = [d for _, t, _, d in self.store.events_after(0, limit=10000) if t == "pewter.job_state_failed"]
            time.sleep(0.02)
        self.assertGreaterEqual(len(failed), 2)                               # at the start and after the turn: logged
        self.assertEqual((failed[0]["session"], failed[0]["room"]), (sid, GENERAL))
        self.assertNotIn(TOKEN, json.dumps(failed))

    def test_a_new_job_is_pinned_once(self):
        """Sylvia 12-31: however a job was launched, its root is pinned in the room, next to what was pinned before."""
        pins = lambda: [c["pinned"] for r, t, k, c in self.fake.puts if (r, t, k) == (GENERAL, "m.room.pinned_events", "")]  # noqa: E731
        first = self.say(MICA, "@ligand:ligand one")
        sid = self.wake(first)[1]["results"][0]["session"]
        self.assertEqual(pins(), [[first]])
        self.settle(sid)
        self.wake(self.say(MICA, "@ligand:ligand more", thread=first))      # a resume pins nothing again
        second = self.say(MICA, "@ligand:ligand two")
        self.wake(second)
        self.assertEqual(pins(), [[first], [first, second]])

    def test_a_refused_pin_doesnt_stop_the_job(self):
        self.fake.state_forbidden = True
        root = self.say(MICA, "@ligand:ligand go")
        self.assertEqual(self.wake(root)[1]["results"][0]["result"], "started")
        failed = [d for _, t, _, d in self.store.events_after(0, limit=10000) if t == "pewter.pin_failed"]
        self.assertEqual([(d["room"], d["thread"]) for d in failed], [(GENERAL, root)])
        self.assertNotIn(TOKEN, json.dumps(failed))

    def test_sessions_not_from_pewter_write_nothing(self):
        sid = self.req("POST", "/api/sessions", {"title": "t", "model": "stub", "placement": {"kind": "tin", "path": self.work}},
                       key=self.syl_key)[1]["id"]
        self.req("POST", f"/api/sessions/{sid}/input", {"text": "hi", "client_id": "c1"}, key=self.syl_key)
        self.settle(sid)
        time.sleep(0.2)
        self.assertEqual(self.fake.puts, [])


class InAHome(Base):
    """An owner's home with places sandboxes hide, symlinks in and out, and what sessions were asked to be made in."""

    def setUp(self):
        super().setUp()
        self.home = os.path.realpath(os.path.join(self.tmp, "home"))
        for d in ("src/a", "src/b", ".ssh/keys", "nix-config/secrets", "nix-config/hosts", ".config/pewter", ".gemini"):
            os.makedirs(os.path.join(self.home, d))
        os.symlink(os.path.join(self.home, ".ssh"), os.path.join(self.home, "sneaky"))
        os.symlink(self.tmp, os.path.join(self.home, "out"))
        open(os.path.join(self.home, "file"), "w").close()
        old = os.environ.get("HOME")
        os.environ["HOME"] = self.home
        self.addCleanup(lambda: os.environ.__setitem__("HOME", old) if old else os.environ.pop("HOME"))
        self.bodies = []
        orig = Api._new_session

        def record(api, owner, body):   # sandboxes are off in these tests: what was asked for is what counts
            self.bodies.append(body)
            return orig(api, owner, {**body, "sandbox": False})
        mock.patch.object(Api, "_new_session", autospec=True, side_effect=record).start()
        self.addCleanup(mock.patch.stopall)


class Folders(InAHome):
    """An admin (power 100, or a room v12 creator) may name a folder under the owner's home in the message's content;
    a moderator may not; never a path from the text. Such a session is always sandboxed."""

    def ask(self, sender, folder, room=GENERAL, body="@ligand:ligand work there"):
        eid = self.fake.add(room, sender, body, **{PWW.FOLDER_KEY: folder})
        return self.wake(eid, sender=sender, room=room)[1]["results"][0]

    def test_admin_names_a_folder(self):
        r = self.ask(SYL, "src/a")
        self.assertEqual(r["result"], "started", r)
        self.assertEqual(self.bodies[-1]["placement"]["path"], os.path.join(self.home, "src/a"))
        self.assertIs(self.bodies[-1]["sandbox"], True)                             # forced on
        self.assertEqual(self.job_states(r["thread"])[0]["folder"], "~/src/a")
        self.assertIs(self.job_states(r["thread"])[0]["sandbox"], True)
        r = self.ask(WEFT, "src/b/", room=NEW)                                       # a room v12 creator
        self.assertEqual(r["result"], "started", r)
        self.assertEqual(self.bodies[-1]["placement"]["path"], os.path.join(self.home, "src/b"))

    def test_moderator_may_not(self):
        r = self.ask(MICA, "src/a")
        self.assertEqual((r["result"], r["reason"]), ("refused", "only an admin (power 100) may name a folder"))
        self.assertEqual(self.store.sessions(), [])
        self.assertEqual(self.refusals()[-1]["sender"], MICA)

    def test_bad_folders_refused(self):
        for folder in ("../x", "src/../../etc", "/etc", "~/src/a", "", "  ", ".ssh", ".ssh/keys", "sneaky", "sneaky/keys", "out",
                       "nix-config", "nix-config/secrets", ".config/pewter", ".gemini", "missing", "file", "src/a\nx", 5,
                       None, ["src/a"], ".", "x" * 600):
            r = self.ask(SYL, folder)
            self.assertEqual(r["result"], "refused", (folder, r))
        self.assertEqual(self.store.sessions(), [])
        self.assertEqual(self.bodies, [])

    def test_paths_in_the_text_are_not_folders(self):
        eid = self.say(SYL, "@ligand:ligand work in ~/src/a please")
        r = self.wake(eid, sender=SYL)[1]["results"][0]
        self.assertEqual(r["result"], "started")
        self.assertEqual(self.bodies[-1]["placement"]["path"], self.work)        # the project's own folder
        self.assertIs(self.bodies[-1]["sandbox"], False)

    def test_a_failed_resume_doesnt_leave_it_running(self):
        root = self.say(MICA, "@ligand:ligand start")
        sid = self.wake(root)[1]["results"][0]["session"]
        self.settle(sid)
        self.wait_state(root, "waiting")
        with mock.patch.object(Api, "_input", return_value=(409, {"error": "no"})):
            r = self.wake(self.say(MICA, "@ligand:ligand again", thread=root))[1]["results"][0]
        self.assertEqual(r["result"], "blocked")
        last = self.job_states(root)[-1]
        self.assertEqual((last["state"], last["waiting_for_human"]), ("waiting", True))

    def test_external_backend_project_refuses_folder_wake(self):
        self.runner.pewter.projects["agyproj"] = {"path": self.work, "backend": "agy"}
        eid = self.fake.add(GENERAL, SYL, "@ligand:agyproj work there", **{PWW.FOLDER_KEY: "src/a"})
        code, full = self.wake(eid, sender=SYL, projects=("agyproj",))
        r = full["results"][0]
        self.assertEqual(code, 200)
        self.assertEqual(r["result"], "refused")
        self.assertIn("sandboxed folder wake", r["reason"])

    def test_a_follow_up_only_resumes(self):
        root = self.say(MICA, "@ligand:ligand start")
        sid = self.wake(root)[1]["results"][0]["session"]
        self.settle(sid)
        reply = self.fake.add(GENERAL, MICA, "and there", **{"m.relates_to": {"rel_type": "m.thread", "event_id": root},
                                                              PWW.FOLDER_KEY: "src/a"})
        job = {"events": [{"room": GENERAL, "event_id": reply, "sender": MICA, "thread": root, "projects": ["ligand"]}]}
        r = self.req("POST", "/api/pewter/wake", job)[1]["results"][0]
        self.assertEqual((r["result"], r["session"]), ("resumed", sid))
        self.assertEqual(len(self.bodies), 1)


class BackendWord(unittest.TestCase):
    """backend_choice: only the word right after the mention, aliases mapped, anything else is text."""

    def test_words(self):
        for body, want in (("@ligand:p cc fix it", "claude-code"), ("@ligand:p Claude please", None),
                           ("@ligand:p CLAUDE-CODE", "claude-code"), ("@ligand:p agy, look", "agy"),
                           ("hey @ligand:p antigravity.", "agy"), ("@ligand:p native", "native"),
                           ("@ligand:p  agy", "agy"), ("@ligand:p\u200b agy", "agy"),
                           ("@ligand:p please use cc", None), ("@ligand:p ccx", None), ("@ligand:p claude's idea", None),
                           ("@ligand:p. cc is down", None), ("@ligand:p\ncc", None), ("@ligand:other cc @ligand:p hi", None),
                           ("@ligand:p", None), ("@ligand:p cc and again @ligand:p cc", "claude-code")):
            self.assertEqual(PWW.backend_choice(body, "p"), want, body)

    def test_two_picks_refused(self):
        with self.assertRaises(PWW.Refused):
            PWW.backend_choice("@ligand:p cc or @ligand:p agy", "p")


class Backends(Base):
    """`@ligand:<project> cc|agy|native` on a start message: the project's own backend is anyone's, another only an admin's;
    never sandboxed (a sandboxed project or a folder refuses it); a resume keeps the session's backend. Sessions here are
    made native (no claude or agy in tests): what was asked for is what counts."""

    def setUp(self):
        super().setUp()
        self.runner.pewter.projects["agyproj"] = {"path": self.work, "backend": "agy", "model": "gemini-x"}
        self.runner.pewter.projects["boxed"] = {"path": self.work, "sandbox": True}
        self.bodies = []
        orig = Api._new_session

        def record(api, owner, body):
            self.bodies.append(body)
            return orig(api, owner, {k: v for k, v in body.items() if k not in ("backend", "model")} | {"model": "stub"})
        mock.patch.object(Api, "_new_session", autospec=True, side_effect=record).start()
        self.addCleanup(mock.patch.stopall)

    def start(self, sender, body, project="ligand", room=GENERAL, **content):
        eid = self.fake.add(room, sender, body, **content)
        return self.wake(eid, sender=sender, room=room, projects=(project,))[1]["results"][0]

    def test_admin_picks_a_backend(self):
        r = self.start(SYL, "@ligand:ligand cc fix the waker")
        self.assertEqual(r["result"], "started", r)
        self.assertEqual(self.bodies[-1]["backend"], "claude-code")
        self.assertNotIn("model", self.bodies[-1])                     # the project's model is for its own backend
        self.assertIs(self.bodies[-1]["sandbox"], False)
        self.assertEqual(self.job_states(r["thread"])[0]["backend"], "claude-code")
        r = self.start(WEFT, "@ligand:ligand Antigravity: look", room=NEW)   # a room v12 creator
        self.assertEqual((r["result"], self.bodies[-1]["backend"]), ("started", "agy"))
        r = self.start(SYL, "@ligand:agyproj native", project="agyproj")   # back to native from an agy project
        self.assertEqual(r["result"], "started", r)
        self.assertNotIn("backend", self.bodies[-1])
        self.assertEqual(self.job_states(r["thread"])[0]["backend"], "native")

    def test_default_and_the_projects_own_are_anyones(self):
        r = self.start(MICA, "@ligand:ligand go")
        self.assertEqual(r["result"], "started", r)
        self.assertNotIn("backend", self.bodies[-1])
        self.assertEqual(self.bodies[-1]["model"], "stub")
        self.assertEqual(self.job_states(r["thread"])[0]["backend"], "native")
        r = self.start(MICA, "@ligand:ligand native go")
        self.assertEqual(r["result"], "started", r)
        r = self.start(MICA, "@ligand:agyproj agy go", project="agyproj")
        self.assertEqual(r["result"], "started", r)
        self.assertEqual((self.bodies[-1]["backend"], self.bodies[-1]["model"]), ("agy", "gemini-x"))
        self.assertEqual(self.job_states(r["thread"])[0]["backend"], "agy")
        r = self.start(MICA, "@ligand:ligand use cc please")           # not right after the mention: just text
        self.assertEqual(r["result"], "started", r)
        self.assertNotIn("backend", self.bodies[-1])

    def test_admin_picks_a_model(self):
        r = self.start(SYL, "@ligand:ligand cc fix the waker", **{"net.intentiondense.pewter.model": "sonnet"})
        self.assertEqual(r["result"], "started", r)
        self.assertEqual((self.bodies[-1]["backend"], self.bodies[-1]["model"]), ("claude-code", "sonnet"))
        r = self.start(SYL, "@ligand:ligand agy look", **{"net.intentiondense.pewter.model": "gemini-4-carbon"})
        self.assertEqual((r["result"], self.bodies[-1]["backend"], self.bodies[-1]["model"]),
                         ("started", "agy", "gemini-4-carbon"))
        # non-admin or invalid model for the chosen backend: refused cleanly without starting a session
        n = len(self.bodies)
        r = self.start(MICA, "@ligand:ligand go", **{"net.intentiondense.pewter.model": "stub"})
        self.assertEqual(r["result"], "refused", r)
        self.assertIn("only an admin", r["reason"])
        r = self.start(SYL, "@ligand:ligand go", **{"net.intentiondense.pewter.model": "no-such-native-model"})
        self.assertEqual(r["result"], "refused", r)
        self.assertIn("unknown model", r["reason"])
        r = self.start(SYL, "@ligand:ligand cc go", **{"net.intentiondense.pewter.model": "bad model with spaces"})
        self.assertEqual(r["result"], "refused", r)
        self.assertEqual(len(self.bodies), n)
        # model key on a resume message is ignored rather than refusing the reply
        started = self.start(SYL, "@ligand:ligand go")
        self.settle(started["session"])
        resumed = self.wake(self.fake.add(
            GENERAL, MICA, "@ligand:ligand next",
            **{"m.relates_to": {"rel_type": "m.thread", "event_id": started["thread"]},
               "net.intentiondense.pewter.model": "sonnet"}))[1]["results"][0]
        self.assertEqual((resumed["result"], resumed["session"]), ("resumed", started["session"]))

    def test_moderator_may_not_pick_another(self):
        n = len(self.bodies)
        for body, project in (("@ligand:ligand cc", "ligand"), ("@ligand:agyproj native", "agyproj"),
                              ("@ligand:ligand agy", "ligand")):
            r = self.start(MICA, body, project=project)
            self.assertEqual(r["result"], "refused", (body, r))
            self.assertIn("only an admin (power 100) may pick a backend", r["reason"])
        self.assertEqual(len(self.bodies), n)
        self.assertEqual(self.store.sessions(), [])
        self.assertEqual(self.refusals()[-1]["sender"], MICA)

    def test_never_sandboxed(self):
        r = self.start(SYL, "@ligand:boxed cc", project="boxed")
        self.assertEqual(r["result"], "refused", r)
        self.assertEqual(r["reason"], "@ligand:boxed is sandboxed and claude-code can't run sandboxed")
        r = self.start(SYL, "@ligand:ligand agy", **{PWW.FOLDER_KEY: "src"})
        self.assertEqual(r["result"], "refused", r)
        self.assertIn("can't run in a sandboxed folder wake", r["reason"])
        self.assertEqual(self.bodies, [])
        self.assertEqual(self.store.sessions(), [])

    def test_two_picks_refused(self):
        r = self.start(SYL, "@ligand:ligand cc or @ligand:ligand agy")
        self.assertEqual((r["result"], r["reason"]), ("refused", "the message picks more than one backend for @ligand:ligand"))

    def test_a_resume_keeps_its_backend(self):
        root = self.say(MICA, "@ligand:ligand start")
        sid = self.wake(root)[1]["results"][0]["session"]
        self.settle(sid)
        for body in ("@ligand:ligand cc now", "@ligand:ligand agy"):    # a moderator's word on a resume: ignored, not refused
            r = self.wake(self.say(MICA, body, thread=root))[1]["results"][0]
            self.assertEqual((r["result"], r["session"]), ("resumed", sid), body)
            self.settle(sid)
        reply = self.say(SYL, "cc", thread=root)                          # a follow-up: never reads the word
        job = {"events": [{"room": GENERAL, "event_id": reply, "sender": SYL, "thread": root, "projects": ["ligand"]}]}
        r = self.req("POST", "/api/pewter/wake", job)[1]["results"][0]
        self.assertEqual((r["result"], r["session"]), ("resumed", sid))
        self.assertEqual(len(self.bodies), 1)
        self.assertEqual({c.get("backend") for c in self.job_states(root)}, {"native"})


class Picker(InAHome):
    """GET /api/pewter/projects and /api/pewter/dirs: the control key or the owner; folders under the owner's home that
    sandboxes don't hide, no dot-folders, no symlinks."""

    def setUp(self):
        super().setUp()
        os.makedirs(os.path.join(self.home, "src/a/deep"))
        os.makedirs(os.path.join(self.home, "Docs"))
        os.symlink(os.path.join(self.home, "src"), os.path.join(self.home, "src-link"))   # inside, but a symlink: not listed
        self.ctl_path = os.path.join(os.path.dirname(self.key_path), "control.key")
        PWW.open_key(self.store, {"path": self.ctl_path}, PWW.CONTROL, PWW.CONTROL_TRUST, "Pewter's #jobs controls")
        with open(self.ctl_path) as f:
            self.ctl = f.read().strip()
        self.runner.pewter.projects = {"ligand": {"path": os.path.join(self.home, "src/a")}, "other": {"path": "/opt/x"},
                                       "tilde": {"path": "~/src/b"}}

    def dirs(self, path=None, key=None):
        from urllib.parse import quote
        return self.req("GET", "/api/pewter/dirs" + (f"?path={quote(path)}" if path is not None else ""), key=key or self.ctl)

    def test_projects(self):
        self.runner.vmjobs = object()
        self.addCleanup(setattr, self.runner, "vmjobs", None)
        self.runner.pewter.projects["boxed"] = {"path": os.path.join(self.home, "src/a"), "sandbox": True,
                                                "model": "stub", "github": "o/r"}
        code, r = self.req("GET", "/api/pewter/projects", key=self.ctl)
        self.assertEqual(code, 200)
        self.assertEqual(r["projects"], [
            {"name": "boxed", "folder": "~/src/a", "sandbox": True, "model": "stub", "has_vm": True},
            {"name": "ligand", "folder": "~/src/a"},
            {"name": "other", "folder": "/opt/x"},
            {"name": "tilde", "folder": "~/src/b"},
        ])
        self.assertEqual([b["id"] for b in r["backends"]], ["native", "claude-code", "agy"])
        self.assertTrue(any(m["id"] == "opus" for m in r["backends"][1]["models"]))
        self.assertTrue(any(m["id"] == "gemini-4-neon" for m in r["backends"][2]["models"]))
        self.assertEqual(self.req("GET", "/api/pewter/projects", key=self.syl_key)[0], 200)
        self.assertEqual(self.req("GET", "/api/pewter/projects")[0], 403)                   # the wake key
        mica_key = self.store.add_participant("mica", "human", "Mica")[1]                    # a person, not the owner
        self.assertEqual(self.req("GET", "/api/pewter/projects", key=mica_key)[0], 403)
        self.assertEqual(self.req("GET", "/api/pewter/dirs", key=mica_key)[0], 403)

    def test_dirs(self):
        code, r = self.dirs()
        self.assertEqual((code, r), (200, {"path": "", "dirs": [{"name": "Docs", "path": "Docs"}, {"name": "src", "path": "src"}]}))
        # not: .ssh/.gemini/.config (dot), nix-config (contains a hidden place), sneaky/out/src-link (symlinks), file
        self.assertEqual(self.dirs("")[1], r)
        self.assertEqual(self.dirs("src/")[1], {"path": "src", "dirs": [{"name": "a", "path": "src/a"}, {"name": "b", "path": "src/b"}]})
        self.assertEqual(self.dirs("src/a")[1]["dirs"], [{"name": "deep", "path": "src/a/deep"}])
        self.assertEqual(self.dirs("nix-config/hosts", key=self.syl_key), (200, {"path": "nix-config/hosts", "dirs": []}))

    def test_dirs_refused(self):
        for path in ("/", "/etc", "~", "~/src", "..", "src/../..", "../home", ".ssh", ".ssh/keys", "sneaky", "out", "nix-config",
                     "nix-config/secrets", ".gemini", "missing", "file", "src\\a", "src/a\x01", "x" * 600):
            code, r = self.dirs(path)
            self.assertEqual(code, 400, (path, r))
            self.assertNotIn(self.home, json.dumps(r))                                       # no real paths back
        self.assertEqual(self.dirs("src-link")[1]["dirs"], [{"name": "a", "path": "src-link/a"}, {"name": "b", "path": "src-link/b"}])
        # ^ a symlink that stays inside the home may be followed when named; out of it, never (`out` above)
        self.assertEqual(self.req("POST", "/api/pewter/dirs", {}, key=self.ctl)[0], 403)


class Control(Base):
    """The #jobs bridge's key (trust "pewter-control"): stop (pause, resume) what a Pewter wake started, nothing else."""

    def setUp(self):
        super().setUp()
        self.ctl_path = os.path.join(os.path.dirname(self.key_path), "control.key")
        PWW.open_key(self.store, {"path": self.ctl_path}, PWW.CONTROL, PWW.CONTROL_TRUST, "Pewter's #jobs controls")
        with open(self.ctl_path) as f:
            self.ctl = f.read().strip()

    def pewter_session(self):
        root = self.say(MICA, "@ligand:ligand go")
        sid = self.wake(root)[1]["results"][0]["session"]
        self.settle(sid)
        return root, sid

    def test_key_file(self):
        st = os.stat(self.ctl_path)
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o640)
        self.assertEqual(st.st_gid, os.stat(os.path.dirname(self.ctl_path)).st_gid)
        p = self.store.participant(PWW.CONTROL)
        self.assertEqual((p["trust"], p["internal"]), ("pewter-control", True))
        self.assertNotEqual(self.ctl, self.key)

    def test_stops_a_pewter_session(self):
        root, sid = self.pewter_session()
        self.wait_state(root, "waiting")
        code, r = self.req("POST", f"/api/sessions/{sid}/interrupt", {}, key=self.ctl)
        self.assertEqual((code, r), (200, {"interrupted": False}))       # nothing was running
        self.assertEqual(self.job_states(root)[-1]["state"], "stopped")
        with mock.patch.object(self.runner, "interrupt", return_value=True) as it:   # a running turn: the runner's Stop
            self.assertEqual(self.req("POST", f"/api/sessions/{sid}/interrupt", {}, key=self.ctl), (200, {"interrupted": True}))
        it.assert_called_once_with(sid)

    def test_switches_backend_and_model_only(self):
        """Sylvia 12-31: a model/backend dropdown in the #jobs thread: the bridge may PATCH those two, nothing else."""
        root, sid = self.pewter_session()
        self.wait_state(root, "waiting")
        code, r = self.req("PATCH", f"/api/sessions/{sid}", {"model": "stub"}, key=self.ctl)
        self.assertEqual(code, 200, r)
        self.assertEqual(r["model"], "stub")
        self.assertEqual((self.job_states(root)[-1]["model"], self.job_states(root)[-1]["backend"]), ("stub", "native"))
        for body in ({}, {"title": "x"}, {"model": "stub", "mode": "bypass"}, {"archived": True}, {"notes": "hi"}):
            self.assertEqual(self.req("PATCH", f"/api/sessions/{sid}", body, key=self.ctl)[0], 400, body)
        self.assertEqual(self.req("PATCH", f"/api/sessions/{sid}", {"model": "nope-x"}, key=self.ctl)[0], 400)
        self.assertEqual(self.req("PATCH", "/api/sessions/ses_NOPE", {"model": "stub"}, key=self.ctl)[0], 403)

    def test_nothing_else(self):
        root, sid = self.pewter_session()
        own = self.req("POST", "/api/sessions", {"title": "t", "model": "stub", "placement": {"kind": "tin", "path": self.work}},
                       key=self.syl_key)[1]["id"]
        for m, path in (("POST", f"/api/sessions/{own}/interrupt"),             # not started by Pewter
                        ("POST", "/api/sessions/ses_NOPE/interrupt"), ("POST", "/api/swarms/swm_NOPE/end"),
                        ("POST", "/api/swarms/swm_NOPE/pause"), ("GET", f"/api/sessions/{sid}"),
                        ("POST", f"/api/sessions/{sid}/input"), ("PATCH", f"/api/sessions/{own}"), ("GET", "/api/sessions"),
                        ("POST", "/api/sessions"), ("GET", "/api/events"), ("POST", "/api/pewter/wake"), ("GET", "/api/me"),
                        ("POST", "/api/auth/session"), ("POST", "/api/blobs"), ("GET", "/api/board/posts"),
                        ("GET", "/api/participants"), ("GET", f"/api/sessions/{sid}/interrupt")):
            self.assertEqual(self.req(m, path, {} if m != "GET" else None, key=self.ctl)[0], 403, (m, path))
        self.assertEqual(self.req("POST", f"/api/sessions/{sid}/interrupt", {})[0], 403)          # not the wake key
        self.assertEqual(self.req("POST", f"/api/sessions/{sid}/interrupt", {}, key=self.syl_key)[0], 200)   # the owner as ever
        self.assertEqual(self.req("POST", f"/api/sessions/{own}/interrupt", {}, key=self.syl_key)[0], 200)
        self.assertEqual(self.req("POST", "/api/pewter/wake", {"ligand": []}, key=self.ctl)[0], 403)
        self.assertNotIn(PWW.CONTROL, json.dumps(self.req("GET", "/api/participants", key=self.syl_key)[1]))

    def test_swarms_only_if_pewter_started_them(self):
        wid = "swm_FROMPEWTER"
        self.assertEqual(self.req("POST", f"/api/swarms/{wid}/pause", {}, key=self.ctl)[0], 403)
        self.store.set_setting(f"pewter_job:{wid}", {"room": GENERAL, "thread": "$root", "content": {"swarm_id": wid}})
        code, r = self.req("POST", f"/api/swarms/{wid}/pause", {}, key=self.ctl)   # past the gate; no board here, so no swarms
        self.assertEqual(code, 404, r)
        self.assertEqual(self.req("POST", f"/api/swarms/{wid}/pause", {}, key=self.syl_key)[0], 404)

    def test_swarm_resume_never_raises_limits(self):
        wid = "swm_FROMPEWTER"
        self.store.set_setting(f"pewter_job:{wid}", {"room": GENERAL, "thread": "$root", "content": {"swarm_id": wid}})
        sws = mock.Mock()
        sws.view.return_value = {"id": wid}
        with mock.patch.object(self.runner, "swarms", sws):
            code, r = self.req("POST", f"/api/swarms/{wid}/resume", {"limits": {"tokens": 10**9, "hours": 99}}, key=self.ctl)
            self.assertEqual(code, 200, r)
            sws.resume.assert_called_once_with(wid, None)
            sws.resume.reset_mock()
            with mock.patch.object(Api, "_swarms", return_value=sws):          # the owner still may
                self.assertEqual(self.req("POST", f"/api/swarms/{wid}/resume", {"limits": {"tokens": 5}}, key=self.syl_key)[0], 200)
            sws.resume.assert_called_once_with(wid, {"tokens": 5})
        self.assertEqual([c["state"] for r_, t, k, c in self.fake.puts if k == "$root"], ["running", "running"])

    def test_config_checked(self):
        from ligand import pewter as PW
        with self.assertRaises(ValueError):
            PW.Pewter({"homeserver": "https://pewter.test", "token": "file:/x", "control_key": {"path": "relative"}})
        self.assertEqual(PW.Pewter({"homeserver": "https://pewter.test", "token": "file:/x",
                                    "control_key": {"path": "/run/ligand-pewter/control.key"}}).control_key["path"],
                         "/run/ligand-pewter/control.key")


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


class VmCard(unittest.TestCase):
    def test_no_floats(self):
        s = {"placement": {"server_type": "cx23", "branch": "ligand/x", "started": 0, "vm": {"state": "deleted", "cost_eur": 0.0105}}}
        self.assertEqual(PWW.vm_card(s), {"state": "deleted", "server_type": "cx23", "branch": "ligand/x", "cost_cents": 2})


class VmWake(Backends):
    """`net.intentiondense.pewter.vm: true` on a start message: admin only, needs the project's github repo and config vm,
    no folder, native only (cc/agy run their own tools on tin). The session body gets vm {repo}; the card gets vm."""
    VM = {"net.intentiondense.pewter.vm": True}

    def setUp(self):
        super().setUp()
        self.runner.pewter.projects["gh"] = {"path": self.work, "github": "o/r"}
        self.runner.vmjobs = object()      # set up (what it does is vmjobs' tests)
        self.addCleanup(setattr, self.runner, "vmjobs", None)
        mock.patch.stopall()
        orig = Api._new_session

        def record(api, owner, body):   # what was asked for; made as a plain session (no VM in tests)
            self.bodies.append(body)
            return orig(api, owner, {k: v for k, v in body.items() if k not in ("backend", "model", "vm")} | {"model": "stub"})
        mock.patch.object(Api, "_new_session", autospec=True, side_effect=record).start()

    def test_vm_start(self):
        r = self.start(SYL, "@ligand:gh go", project="gh", **self.VM)
        self.assertEqual(r["result"], "started", r)
        self.assertEqual(self.bodies[-1]["vm"], {"repo": "o/r"})
        self.assertIs(self.bodies[-1]["sandbox"], False)
        card = self.job_states(r["thread"])[0]
        self.assertEqual(card["folder"], "o/r")
        self.assertIn("vm", card)
        self.assertFalse([k for k, v in card["vm"].items() if isinstance(v, float)], card["vm"])   # canonical JSON

    def test_vm_size(self):
        self.runner.vmjobs = mock.Mock(conf={"server_types": ["cx23", "cx53"]})
        r = self.start(SYL, "@ligand:gh go", project="gh", **self.VM, **{"net.intentiondense.pewter.vm_size": "cx53"})
        self.assertEqual(r["result"], "started", r)
        self.assertEqual(self.bodies[-1]["vm"], {"repo": "o/r", "server_type": "cx53"})
        r = self.start(SYL, "@ligand:gh go", project="gh", **self.VM, **{"net.intentiondense.pewter.vm_size": "ccx63"})
        self.assertEqual(r["result"], "refused", r)
        self.assertIn("VM size must be one of cx23, cx53", r["reason"])
        self.assertIn("(ligand) not started: VM size must be one of cx23, cx53", self.fake.sent[-1][2]["body"])   # said, not silent
        # Sylvia 12-31: Hetzner had no cx43 and two job starts vanished without a word
        with mock.patch.object(Api, "_new_session", return_value=((502, {"error": "Hetzner: server type cx53 not available in nbg1"}), None)):
            r = self.start(SYL, "@ligand:gh go", project="gh", **self.VM, **{"net.intentiondense.pewter.vm_size": "cx53"})
        self.assertEqual(r["result"], "error", r)
        self.assertIn("(ligand) not started: Hetzner: server type cx53 not available", self.fake.sent[-1][2]["body"])

    def test_vm_refusals(self):
        for who, body, proj, why in ((MICA, "@ligand:gh go", "gh", "only an admin"),
                                     (SYL, "@ligand:ligand go", "ligand", "no github repo"),
                                     ):
            r = self.start(who, body, project=proj, **self.VM)
            self.assertEqual(r["result"], "refused", r)
            self.assertIn(why, r["reason"])
        r = self.start(SYL, "@ligand:gh cc go", project="gh", **self.VM)      # cc / agy run on the VM now (Sylvia 12-31)
        self.assertEqual(r["result"], "started", r)
        self.assertEqual((self.bodies[-1]["backend"], self.bodies[-1]["vm"]), ("claude-code", {"repo": "o/r"}))
        r = self.start(SYL, "@ligand:gh go", project="gh", **self.VM, **{"net.intentiondense.pewter.folder": "x"})
        self.assertIn("can't also name a folder", r["reason"])
        self.runner.vmjobs = None
        r = self.start(SYL, "@ligand:gh go", project="gh", **self.VM)
        self.assertIn("aren't set up", r["reason"])


class Crew(VmWake):
    """docs/job-peers.md: the coordinator of a #jobs VM job may start peers on its VM (spawn_peer); a crew member's post in
    the job thread wakes the others; a person's `@name` in a follow-up wakes that peer; Finish ends the peers with the VM."""

    def setUp(self):
        super().setUp()
        self.cmds = []
        orig = self.runner.executor

        def ex(name, args, ctx):
            if name == "bash" and "worktree add" in args.get("command", ""):
                self.cmds.append(args["command"])
                return PW_T.ToolResult(True, "", "ok")
            return orig(name, args, ctx)
        self.runner.executor = ex
        self.addCleanup(setattr, self.runner, "executor", orig)

    def coordinator(self):
        r = self.start(SYL, "@ligand:gh build it", project="gh", **self.VM)
        sid = r["session"]
        self.settle(sid)
        pl = {"kind": "sandbox", "workspace": "vm", "path": "/root/ws/r", "root": "/root/ws/r", "github": "o/r",
              "branch": f"ligand/{sid}", "vm": {"host": "192.0.2.1", "control": "/x/c"}, "server_id": 7, "server_type": "cx23",
              "hours": 2.0, "started": time.time()}
        self.store.update_session(sid, {"placement": pl})
        return sid, r["thread"]

    def spawn(self, sid, name="scout", task="look around", model="", backend=""):
        return self.runner.pewter.spawn(self.store.session(sid), name=name, task=task, model=model, backend=backend)

    def test_spawn_peer(self):
        sid, root = self.coordinator()
        self.assertIn("spawn_peer", self.user_messages(sid)[0]["text"])       # the coordinator is told it can
        res = self.spawn(sid)
        self.assertTrue(res.ok, res.text)
        self.assertIn(f"worktree add -q -b ligand/{sid}-scout /root/ws/r-scout HEAD", self.cmds[-1])
        card = self.job_states(root)[-1]
        [m] = card["members"]
        self.assertEqual((m["name"], m["state"]), ("scout", "working"))
        peer = self.store.session(m["session"])
        self.assertEqual(peer["crew"], {"job": sid, "name": "scout"})
        self.assertEqual(peer["placement"]["peer_of"], sid)
        self.assertEqual((peer["placement"]["root"], peer["placement"]["branch"]), ("/root/ws/r-scout", f"ligand/{sid}-scout"))
        self.assertNotIn("server_id", peer["placement"])                       # a peer can never delete the VM
        self.assertNotIn("backend", peer)                                       # native, as its coordinator
        self.assertEqual(self.store.session(sid)["crew"], {"job": sid, "name": "coordinator"})
        self.settle(peer["id"])
        self.assertIn("look around", self.user_messages(peer["id"])[0]["text"])
        self.assertEqual(self.job_states(root)[-1]["members"][0]["state"], "idle")   # its turn ended

    def test_peer_takes_the_coordinators_backend(self):
        sid, root = self.coordinator()
        self.store.update_session(sid, {"backend": "claude-code", "model": "opus"})
        self.assertTrue(self.spawn(sid).ok)
        peer = self.store.session(self.job_states(root)[-1]["members"][0]["session"])
        self.assertEqual((peer["backend"], peer["model"]), ("claude-code", "opus"))    # the agent on this VM (Mica 12-31)
        # coordinator may also pick a specific valid model for a peer (e.g. sonnet for a helper)
        self.assertTrue(self.spawn(sid, name="fast", model="sonnet").ok)
        fast_peer = self.store.session(self.job_states(root)[-1]["members"][1]["session"])
        self.assertEqual((fast_peer["backend"], fast_peer["model"]), ("claude-code", "sonnet"))
        self.assertEqual(self.spawn(sid, name="badm", model="not a model").summary, "bad model")

    def test_peer_of_another_lineage(self):
        """Sylvia 12-31: 'at least 1 model of a different series / lineage'. A cc coordinator starts an agy peer (its agent
        goes on the VM first) and a native one (nothing to install)."""
        sid, root = self.coordinator()
        self.store.update_session(sid, {"backend": "claude-code", "model": "opus"})
        old_vmj = getattr(self.runner, "vmjobs", None)
        self.runner.vmjobs = mock.Mock()
        self.runner.vmjobs.add_agent.return_value = None
        self.addCleanup(setattr, self.runner, "vmjobs", old_vmj)
        res = self.spawn(sid, name="gem", backend="agy")
        self.assertTrue(res.ok, res.text)
        self.runner.vmjobs.add_agent.assert_called_once_with(sid, "agy")
        gem = self.store.session(self.job_states(root)[-1]["members"][0]["session"])
        self.assertEqual(gem["backend"], "agy")
        self.assertEqual(gem["model"], self.runner.pewter.spawn.__self__.api._default_model_for("agy"))
        res = self.spawn(sid, name="deep", backend="native")
        self.assertTrue(res.ok, res.text)
        deep = self.store.session(self.job_states(root)[-1]["members"][1]["session"])
        self.assertNotIn("backend", deep)
        self.assertEqual(self.spawn(sid, name="x", backend="gpt").summary, "bad backend")
        self.runner.vmjobs.add_agent.return_value = "no agy login on this ligand"
        self.assertEqual(self.spawn(sid, name="y", backend="agy").summary, "no agent")   # (agy already there in real life)

    def test_peer_model_must_fit_its_backend_and_end_peer(self):
        """ligand 12-31: a cc peer given gemini-4-neon said 'started' and died, then sat in the crew with no way to end it."""
        sid, root = self.coordinator()
        self.store.update_session(sid, {"backend": "claude-code", "model": "opus"})
        res = self.spawn(sid, name="reread", model="gemini-4-neon")
        self.assertEqual(res.summary, "bad model", res.text)
        self.assertIn("pick its backend", res.text)
        self.assertTrue(self.spawn(sid, name="a").ok)
        end = self.runner.pewter.end
        self.assertEqual(end(self.store.session(sid), name="nobody").summary, "no such peer")
        res = end(self.store.session(sid), name="a")
        self.assertTrue(res.ok, res.text)
        [m] = self.job_states(root)[-1]["members"]
        self.assertEqual(m["state"], "ended")
        for n in ("b", "c", "d", "e"):                 # an ended peer doesn't hold a place
            r_ = self.spawn(sid, name=n); self.assertTrue(r_.ok, (n, r_.text))
        self.assertEqual(self.spawn(sid, name="f").summary, "too many")
        self.assertTrue(self.spawn(sid, name="a").ok is False)   # (too many, before the name)
        peer = self.store.session(self.job_states(root)[-1]["members"][1]["session"])
        self.assertEqual(end(peer, name="c").summary, "not the coordinator")

    def test_refusals(self):
        sid, _ = self.coordinator()
        for name, why in (("Bad Name", "bad name"), ("coordinator", "bad name")):
            self.assertEqual(self.spawn(sid, name).summary, why)
        self.assertTrue(self.spawn(sid, "a").ok)
        self.assertEqual(self.spawn(sid, "a").summary, "name taken")
        for n in "bcd":
            self.assertTrue(self.spawn(sid, n).ok)
        self.assertEqual(self.spawn(sid, "e").summary, "too many")
        peer = self.job_states(self.store.setting(PWW.JOB.format(id=sid))["thread"])[-1]["members"][0]["session"]
        self.assertEqual(self.spawn(peer, "f").summary, "not the coordinator")
        plain = self.start(SYL, "@ligand:ligand hi")["session"]                 # not a VM job
        self.assertEqual(self.spawn(plain).summary, "not a VM job")

    def test_posts_wake_the_crew(self):
        sid, root = self.coordinator()
        self.assertTrue(self.spawn(sid).ok)
        peer = self.store.session(sid)["crew"] and self.job_states(root)[-1]["members"][0]["session"]
        self.settle(peer)
        n = len(self.user_messages(peer))
        PW_PEWTER.pewter_post(self.runner.pewter, self.store.session(sid), room=GENERAL, text="coordinator: status?", thread=root)
        time.sleep(0.3)
        self.assertEqual(len(self.user_messages(peer)), n)                    # not named: not woken (Mica: no N² fan-out)
        PW_PEWTER.pewter_post(self.runner.pewter, self.store.session(sid), room=GENERAL, text="coordinator: @scout also X", thread=root)
        deadline = time.time() + 10
        while time.time() < deadline and len(self.user_messages(peer)) == n:
            time.sleep(0.02)
        self.settle(peer)
        self.assertIn("a member of this job's crew", self.user_messages(peer)[-1]["text"])
        self.settle(sid)
        n = len(self.user_messages(sid))
        PW_PEWTER.pewter_post(self.runner.pewter, self.store.session(peer), room=GENERAL, text="elsewhere")   # not in the thread
        time.sleep(0.3)
        self.assertEqual(len(self.user_messages(sid)), n)
        PW_PEWTER.pewter_post(self.runner.pewter, self.store.session(peer), room=GENERAL, text="scout: done", thread=root)
        deadline = time.time() + 10
        while time.time() < deadline and len(self.user_messages(sid)) == n:   # a peer's post always wakes the coordinator
            time.sleep(0.02)
        self.assertEqual(len(self.user_messages(sid)), n + 1)

    def test_named_peer_woken_by_a_person(self):
        sid, root = self.coordinator()
        self.assertTrue(self.spawn(sid).ok)
        peer = self.job_states(root)[-1]["members"][0]["session"]
        self.settle(peer)
        n = len(self.user_messages(peer))
        reply = self.say(SYL, "@scout how is it going?", thread=root)
        job = {"events": [{"room": GENERAL, "event_id": reply, "sender": SYL, "thread": root, "projects": ["gh"]}]}
        code, r = self.req("POST", "/api/pewter/wake", job)
        self.assertEqual(r["results"][0]["result"], "resumed", r)
        self.settle(peer)
        self.assertEqual(len(self.user_messages(peer)), n + 1)


if __name__ == "__main__":
    unittest.main()


class VmBackendDefault(unittest.TestCase):
    """Sylvia 01-01: a --vm #jobs start with no backend picked gets the project's vm_backend (agy: Neon by default),
    while a plain wake of a sandboxed project stays native."""

    def test_vm_start_takes_vm_backend(self):
        from ligand.pewter_wake import Wake
        p = {"path": "~/src/x", "sandbox": True, "vm_backend": "agy"}
        self.assertEqual(Wake.backend_for(p, "x", 50, None, None, vm=True), ("agy", None))
        self.assertEqual(Wake.backend_for(p, "x", 50, None, None, vm=False), ("native", None))
        b, why = Wake.backend_for(p, "x", 50, None, "cc", vm=True)   # a non-admin can't pick another
        self.assertIsNotNone(why)
