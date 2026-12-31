"""Job accounts (docs/job-accounts.md): each #jobs agent posts as its own Pewter account through an appservice. A fake
homeserver that knows the appservice's token, identity assertion (`user_id=`), registration and room membership."""
import json
import os
import re
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
from ligand import pewter as PW  # noqa: E402
from ligand import pewter_mcp as PM  # noqa: E402
from ligand import pewter_wake as PWW  # noqa: E402
from ligand import vmjobs as VJS  # noqa: E402
from ligand.server import Api  # noqa: E402
import test_pewter_wake as TW  # noqa: E402
from test_pewter import GENERAL, ME, QUIET  # noqa: E402
from test_pewter_wake import MICA, SYL, WakeFake  # noqa: E402

AS_TOKEN = "as_secret_do_not_show"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0\0\0\rIHDR" + b"\0\0\0\2\0\0\0\3" + b"\x08\x06\0\0\0" + b"\0" * 8


class AsFake(WakeFake):
    """WakeFake plus an appservice for @job-*: `query["_as"]` (set by the HTTP side) says the AS token was used."""
    as_token = AS_TOKEN

    def __init__(self):
        super().__init__()
        self.users, self.names, self.invited, self.log = set(), {}, set(), []
        self.lost = set()        # steps that are done, but answered with a 504
        self.after_send = None   # (status, errcode): the answer to a post that is in the room all the same
        self.fail = {}       # step -> (status, errcode)

    def handle(self, method, path, query, body):
        user, is_as = query.get("user_id"), query.pop("_as", False)
        if user and not is_as:
            return 403, {"errcode": "M_FORBIDDEN", "error": "only an appservice may use user_id"}
        step = ("register" if path == "/register" else "displayname" if path.endswith("/displayname") else
                path.rsplit("/", 1)[1] if re.fullmatch(r"/rooms/[^/]+/(invite|join|leave)", path) else
                "send" if "/send/" in path else None)
        if step:
            self.log.append((step, user, body))
        if step in self.fail and (is_as or step == "invite"):
            code, err = self.fail[step]
            return code, {"errcode": err, "error": f"no {step}"}
        room = self.rooms.get(path.split("/")[2]) if path.startswith("/rooms/") else None
        if step == "register":
            if not is_as or body["type"] != "m.login.application_service":
                return 401, {"errcode": "M_MISSING_TOKEN", "error": "appservice only"}
            uid = f"@{body['username']}:pewter.test"
            if uid in self.users:
                return 400, {"errcode": "M_USER_IN_USE", "error": "taken"}
            self.users.add(uid)
            return 200, {"user_id": uid}
        if is_as and user not in self.users:
            return 403, {"errcode": "M_FORBIDDEN", "error": "no such user"}
        if step == "displayname":
            self.names[user] = body["displayname"]
            return 200, {}
        if step == "invite":
            if body["user_id"] in room["members"]:
                return 403, {"errcode": "M_FORBIDDEN", "error": "already in the room"}
            self.invited.add(body["user_id"])
            return 200, {}
        if step == "join":
            if user in room["members"]:
                return 200, {}
            if user not in self.invited:
                return 403, {"errcode": "M_FORBIDDEN", "error": "not invited"}
            self.invited.discard(user)
            room["members"].append(user)
            if step in self.lost:
                return 504, {"errcode": "M_UNKNOWN", "error": "late"}
            return 200, {}
        if step == "leave":
            if user not in room["members"]:
                return 403, {"errcode": "M_FORBIDDEN", "error": "not in the room"}
            room["members"].remove(user)
            return 200, {}
        if is_as and room is not None and user not in room["members"]:
            return 403, {"errcode": "M_FORBIDDEN", "error": "not in the room"}
        code, out = super().handle(method, path, query, body)
        if step == "send" and code == 200:
            room["events"][-1]["sender"] = user or ME
            if self.after_send:
                return self.after_send[0], {"errcode": self.after_send[1], "error": "late"}
        return code, out

    def posts(self):
        """(sender, body) of every message sent through the API."""
        ids = {e["event_id"]: e for r in self.rooms.values() for e in r["events"]}
        return [(e["sender"], e["content"]["body"]) for e in ids.values() if (e["content"].get("net.intentiondense.ligand"))]

    def notes(self):
        return [b["body"] for _, _, b in self.sent if b.get("msgtype") == "m.notice"]


class Accounts(TW.Crew):
    """Not run for its parents' tests (load_tests below)."""
    appservice = True

    def setUp(self):
        with mock.patch.object(TW, "WakeFake", AsFake):
            super().setUp()
        self.as_file = os.path.join(self.tmp, "as_token")
        with open(self.as_file, "w") as f:
            f.write(AS_TOKEN)
        if self.appservice:
            self.runner.pewter.appservice = {"token": "file:" + self.as_file, "prefix": "job-"}
        self.addCleanup(self.no_leak)

    def no_leak(self):
        """The AS token is nowhere but in requests to Pewter: not in the event log, a session, a card or a message."""
        self.assertNotIn(AS_TOKEN, json.dumps([self.fake.sent, self.fake.puts, self.fake.log], default=str))

    def until(self, f, what=""):
        end = time.time() + 10
        while time.time() < end:
            if f():
                return
            time.sleep(0.02)
        self.fail(what or "timed out")

    def members(self):
        return {m for m in self.fake.rooms[GENERAL]["members"] if m.startswith("@job-")}

    def crew(self, name="neon", **kw):
        sid, root = self.coordinator()
        res = self.spawn(sid, name=name, **kw)
        self.assertTrue(res.ok, res.text)
        peer = self.job_states(root)[-1]["members"][0]["session"]
        self.settle(peer)
        self.settle(sid)
        return sid, root, peer

    def post(self, sid, text, thread=None, room=GENERAL, **kw):
        res = PW.pewter_post(self.runner.pewter, self.store.session(sid), room=room, text=text, thread=thread, **kw)
        self.assertTrue(res.ok, res.text)
        return res

    # ---- the account ---------------------------------------------------------------------------------------------------
    def test_start_makes_the_account(self):
        sid, root = self.coordinator()
        s = self.store.session(sid)
        uid = f"@job-{s['handle']}:pewter.test"
        self.assertEqual((s["pewter_user"], s["pewter_room"]), (uid, GENERAL))
        self.assertEqual([(a, u) for a, u, _ in self.fake.log],
                         [("register", None), ("displayname", uid), ("invite", None), ("join", uid)])
        self.assertEqual(self.fake.log[0][2], {"type": "m.login.application_service", "username": uid[1:].split(":")[0],
                                               "inhibit_login": True})
        self.assertEqual(self.fake.names[uid], f"{s['handle']} (stub)")
        self.assertIn(uid, self.members())
        self.assertEqual(self.job_states(root)[-1]["mxid"], uid)
        self.assertIn(uid, self.user_messages(sid)[0]["text"])
        self.assertEqual(self.fake.notes(), [])
        self.assertNotIn(AS_TOKEN, json.dumps(self.store.events_after(0, limit=10000)))

    def test_not_only_vm_jobs(self):
        r = self.start(SYL, "@ligand:ligand hi")
        self.assertTrue(self.store.session(r["session"])["pewter_user"].startswith("@job-"))

    def test_already_registered_is_fine(self):
        with mock.patch.object(self.store, "_new_session_handle", return_value="calm-fox"):
            self.fake.users.add("@job-calm-fox:pewter.test")
            r = self.start(SYL, "@ligand:ligand hi")
        self.assertEqual(self.store.session(r["session"])["pewter_user"], "@job-calm-fox:pewter.test")
        self.assertEqual(self.fake.notes(), [])

    def test_names_unique_and_cut(self):
        acc = self.httpd_wake().accounts
        a = self.start(SYL, "@ligand:ligand a")["session"]
        s = self.store.session(a)
        local = acc._claim({**s, "id": "ses_other"})
        self.assertEqual(local, f"job-{s['handle']}-2")                          # never a second session's account
        self.assertEqual(acc._claim(s), f"job-{s['handle']}")                     # its own again
        long = acc._claim({**s, "id": "ses_long", "handle": "Über Lang_" * 40})
        self.assertRegex(long, r"^[a-z0-9-]{1,80}$")

    def httpd_wake(self):
        return self.runner.pewter.spawn.__self__

    # ---- posting ---------------------------------------------------------------------------------------------------------
    def test_each_agent_posts_as_itself(self):
        sid, root, peer = self.crew()
        slug = self.store.session(sid)["handle"]
        puid = f"@job-{slug}-neon:pewter.test"
        self.assertEqual(self.store.session(peer)["pewter_user"], puid)
        self.assertEqual(self.fake.names[puid], f"{slug} · neon (stub)")
        self.store.update_session(peer, {"backend": "agy", "model": "gemini-4-neon"})     # another model: the name follows
        self.httpd_wake().accounts.rename(peer)
        self.until(lambda: self.fake.names[puid] == f"{slug} · neon (Gemini Neon)")
        self.assertEqual(self.job_states(root)[-1]["members"][0]["mxid"], puid)
        self.assertNotIn('text="neon: ', self.user_messages(peer)[0]["text"])
        self.assertIn(f"as {puid}", self.post(peer, "neon: found it", root).text)     # an old habit: the prefix is dropped
        self.post(sid, "merged", root)
        self.assertEqual(self.fake.posts(), [(puid, "found it"), (f"@job-{slug}:pewter.test", "merged")])

    def test_a_file_as_itself(self):
        sid, root = self.coordinator()
        self.post(sid, "", root, _file_data=("a.png", PNG))
        self.assertEqual(self.fake.posts(), [(self.store.session(sid)["pewter_user"], "a.png")])
        self.assertEqual(self.fake.uploads[-1]["user"], self.store.session(sid)["pewter_user"])
        url = self.fake.sent[-1][2]["url"]
        self.assertTrue(PW.pewter_fetch(self.runner.pewter, self.store.session(sid), url=url).ok)
        self.assertEqual(self.fake.downloads[-1], self.store.session(sid)["pewter_user"])

    def test_another_room_is_ligands(self):
        sid, _ = self.coordinator()
        res = self.post(sid, "hello", room=QUIET)
        self.assertEqual(self.fake.posts(), [(ME, f"{self.store.session(sid)['handle']}: hello")])
        self.assertIn("only in the job's own room", res.text)
        self.assertEqual(self.fake.notes(), [])

    # ---- when it fails: as @ligand, and said -----------------------------------------------------------------------------
    def test_each_failed_step_falls_back_and_says_so(self):
        for step in ("register", "displayname", "invite", "join"):
            with self.subTest(step):
                self.fake.sent.clear()
                self.fake.fail = {step: (403, "M_EXCLUSIVE")}
                sid, root, peer = self.crew()
                self.assertNotIn("mxid", self.job_states(root)[-1])
                [note] = self.fake.notes()                                       # two agents, one job, one note
                self.assertIn("M_EXCLUSIVE", note)
                self.assertIn("goes on as @ligand", note)
                self.assertEqual(self.fake.sent[0][2]["m.relates_to"]["event_id"], root)
                self.assertIn('text="neon: ...', self.user_messages(peer)[0]["text"])   # told to say who it is, as before
                self.post(peer, "neon: hi", root)
                self.assertEqual(self.fake.posts()[-1], (ME, "neon: hi"))

    def test_a_failed_post_goes_out_as_ligand(self):
        sid, root, peer = self.crew()
        self.fake.rooms[GENERAL]["members"].remove(self.store.session(peer)["pewter_user"])     # kicked
        self.assertIn("as @ligand with your name in front", self.post(peer, "one", root).text)
        self.post(peer, "two", root, _file_data=("a.png", PNG))
        self.post(peer, "", root, _file_data=("b.png", PNG))
        self.assertEqual(self.fake.posts(), [(ME, "neon: one"), (ME, "neon: two"), (ME, "neon: b.png")])
        self.assertEqual(len(self.fake.notes()), 1)

    def test_no_token_no_appservice(self):
        sid, root = self.coordinator()
        with open(self.as_file, "w") as f:
            f.write("bad\ntoken " + AS_TOKEN)                                      # (http.client would quote it)
        res = self.post(sid, "one", root)
        self.assertNotIn(AS_TOKEN, res.text)
        os.unlink(self.as_file)
        self.post(sid, "two", root)
        self.runner.pewter.appservice = None                                       # taken out of the config
        self.post(sid, "three", root)
        h = self.store.session(sid)["handle"]
        self.assertEqual(self.fake.posts(), [(ME, f"{h}: {t}") for t in ("one", "two", "three")])
        self.assertEqual(len(self.fake.notes()), 3)                                # three different reasons
        self.assertNotIn(AS_TOKEN, json.dumps(self.store.events_after(0, limit=10000)))

    def test_a_rate_limit_isnt_dodged(self):
        sid, root = self.coordinator()
        self.fake.fail = {"send": (429, "M_LIMIT_EXCEEDED")}
        res = PW.pewter_post(self.runner.pewter, self.store.session(sid), room=GENERAL, text="x", thread=root)
        self.assertFalse(res.ok)
        self.assertEqual((self.fake.posts(), self.fake.notes()), ([], []))

    def test_a_5xx_is_never_posted_twice(self):
        sid, root = self.coordinator()
        self.fake.after_send = (504, "M_UNKNOWN")
        res = PW.pewter_post(self.runner.pewter, self.store.session(sid), room=GENERAL, text="x", thread=root)
        self.assertFalse(res.ok)                                                       # the agent is told
        self.assertEqual([x for x, _ in self.fake.posts()], [self.store.session(sid)["pewter_user"]])

    # ---- leaving -----------------------------------------------------------------------------------------------------------
    def test_end_peer_leaves(self):
        sid, root, peer = self.crew()
        self.assertEqual(len(self.members()), 2)
        self.assertTrue(self.runner.pewter.end(self.store.session(sid), name="neon").ok)
        self.until(lambda: self.members() == {self.store.session(sid)["pewter_user"]})
        self.assertIn(self.store.session(peer)["pewter_user"], self.fake.users)         # not deactivated
        self.assertEqual(self.fake.notes(), [])

    def test_finish_leaves(self):
        sid, root, _ = self.crew()
        for hook in self.runner.vm_hooks:       # what vmjobs.finish calls
            hook(sid)
        self.until(lambda: not self.members())
        self.assertEqual(self.job_states(root)[-1]["state"], "done")

    def test_vm_gone_leaves(self):
        sid, root, _ = self.crew()
        import urllib.error

        def gone(*a, **k):
            raise urllib.error.HTTPError("u", 404, "gone", {}, None)
        conf = {"hcloud_token_file": "/x", "github_token_file": "/y"}
        self.runner.vmjobs = VJS.VmJobs(self.runner, conf, api=mock.Mock(call=gone), proxy=mock.Mock())
        self.assertTrue(self.runner.vmjobs.vm_gone(sid))
        self.until(lambda: not self.members())

    def test_archive_leaves_and_unarchive_returns(self):
        sid = self.start(SYL, "@ligand:ligand hi")["session"]
        self.settle(sid)
        self.assertEqual(len(self.members()), 1)
        self.req("PATCH", f"/api/sessions/{sid}", {"archived": True}, key=self.syl_key)
        self.until(lambda: not self.members())
        self.req("PATCH", f"/api/sessions/{sid}", {"archived": False}, key=self.syl_key)
        self.until(lambda: len(self.members()) == 1)

    def test_a_failed_leave_is_said(self):
        sid, root, _ = self.crew()
        self.fake.fail = {"leave": (500, "M_UNKNOWN")}
        self.runner.pewter.end(self.store.session(sid), name="neon")
        self.until(self.fake.notes)
        self.assertIn("couldn't leave the room", self.fake.notes()[0])

        self.fake.fail = {}
        self.assertEqual(len(self.members()), 2)
        self.httpd_wake().crew_leaves(sid)                                                # the next occasion tries again
        self.until(lambda: not self.members())

    def test_no_appservice_to_leave_with_is_said(self):
        sid, root, _ = self.crew()
        self.runner.pewter.appservice = None
        self.runner.pewter.end(self.store.session(sid), name="neon")
        self.until(self.fake.notes)
        self.assertIn("isn't set up here any more", self.fake.notes()[0])

    def test_a_stop_leaves_it_for_the_next_start(self):
        sid, _ = self.coordinator()
        acc = self.httpd_wake().accounts
        with mock.patch.dict(self.runner.active, {sid: mock.Mock()}), \
                mock.patch.object(self.store.closing, "wait", return_value=True):          # stopped in mid-turn
            acc.leave(sid)
            time.sleep(0.2)
        self.assertEqual((len(self.members()), self.store.session(sid)["pewter_left"]), (1, "leaving"))
        acc.sweep()
        self.until(lambda: self.store.session(sid)["pewter_left"] is True)
        self.assertEqual(self.members(), set())

    def test_a_post_waits_for_the_way_back(self):
        sid = self.start(SYL, "@ligand:ligand hi")["session"]
        root = self.store.setting(PWW.JOB.format(id=sid))["thread"]
        self.settle(sid)
        self.req("PATCH", f"/api/sessions/{sid}", {"archived": True}, key=self.syl_key)
        self.until(lambda: self.store.session(sid)["pewter_left"] is True)
        acc = self.httpd_wake().accounts
        with mock.patch.object(self.store, "spawn"):                                      # its thread hasn't run yet
            self.store.update_session(sid, {"archived": None})
            acc.archived(sid)
        self.post(sid, "back", root)
        self.assertEqual(self.fake.posts(), [(self.store.session(sid)["pewter_user"], "back")])
        self.assertEqual(self.fake.notes(), [])

    def test_the_wakers_retry_of_a_failed_start(self):
        eid = self.say(SYL, "@ligand:ligand hi")
        with mock.patch.object(Api, "_input", return_value=(503, {"error": "busy"})):
            r = self.wake(eid, sender=SYL)[1]["results"][0]
        self.assertEqual(r["result"], "error")
        self.until(lambda: not self.members())
        self.assertEqual(self.wake(eid, sender=SYL)[1]["results"][0]["result"], "resumed")
        self.until(lambda: len(self.members()) == 1)

    def test_whats_over_doesnt_come_back(self):
        sid, root, peer = self.crew()
        acc = self.httpd_wake().accounts
        acc.leave(peer)
        self.until(lambda: self.store.session(peer)["pewter_left"] is True)
        pl = self.store.session(sid)["placement"]
        self.store.update_session(sid, {"placement": {**pl, "vm": {"state": "deleted"}}})     # the coordinator's VM: the peer's too
        acc.rejoin(peer)
        self.assertIs(self.store.session(peer)["pewter_left"], True)
        self.store.update_session(sid, {"placement": pl})
        self.store.set_workspace_status(peer, {"state": "discarded"})
        acc.rejoin(peer)
        self.assertIs(self.store.session(peer)["pewter_left"], True)

    def test_ended_while_it_was_let_in(self):
        sid, root = self.coordinator()
        acc = self.httpd_wake().accounts
        real = acc._enter

        def gone(pw, uid, room):       # as vmjobs.vm_gone, while Pewter is slow
            real(pw, uid, room)
            pl = self.store.session(sid)["placement"]
            self.store.update_session(sid, {"placement": {**pl, "vm": {"state": "deleted"}}})
            self.httpd_wake().crew_leaves(sid)
        with mock.patch.object(acc, "_enter", side_effect=gone):
            res = self.spawn(sid, name="neon")
        self.assertEqual(res.summary, "not started", res.text)
        self.until(lambda: not self.members())
        self.assertEqual(self.user_messages(self.job_states(root)[-1]["members"][0]["session"]), [])

    def test_a_join_whose_answer_is_lost_is_undone(self):
        self.fake.lost = {"join"}
        sid, root = self.coordinator()
        self.until(lambda: self.store.session(sid).get("pewter_left") is True)
        self.assertEqual(self.members(), set())                                          # not stuck in the room
        self.post(sid, "hi", root)
        self.assertEqual(self.fake.posts(), [(ME, f"{self.store.session(sid)['handle']}: hi")])
        self.assertEqual(len(self.fake.notes()), 1)

    def test_a_failed_way_back_is_one_note(self):
        sid, root = self.coordinator()
        acc = self.httpd_wake().accounts
        acc.leave(sid)
        self.until(lambda: self.store.session(sid)["pewter_left"] is True)
        self.fake.fail = {"join": (500, "M_UNKNOWN")}
        acc.rejoin(sid)
        self.until(self.fake.notes)
        sends = len([x for x in self.fake.log if x[0] == "send" and x[1]])
        self.assertIn("isn't in the room", self.post(sid, "one", root).text)
        self.assertEqual(len([x for x in self.fake.log if x[0] == "send" and x[1]]), sends)     # the account wasn't tried
        self.assertEqual((self.fake.posts()[-1][0], len(self.fake.notes())), (ME, 1))
        self.fake.fail = {}
        self.post(sid, "two", root)                                                       # the next post lets it back in
        self.assertEqual(self.fake.posts()[-1], (self.store.session(sid)["pewter_user"], "two"))

    def test_leaving_still_has_its_last_word(self):
        sid, root = self.coordinator()
        with mock.patch.dict(self.runner.active, {sid: mock.Mock()}):
            self.httpd_wake().accounts.leave(sid)
            self.post(sid, "last", root)
        self.assertEqual(self.fake.posts()[-1][0], self.store.session(sid)["pewter_user"])
        self.until(lambda: not self.members())

    def test_no_session_no_crash(self):
        acc = self.httpd_wake().accounts
        for f in (acc._leave, acc._rejoin, acc.leave, acc.rejoin):
            f("ses_gone")

    # ---- loops and mentions ------------------------------------------------------------------------------------------------
    def follow(self, eid, root, sender):
        job = {"events": [{"room": GENERAL, "event_id": eid, "sender": sender, "thread": root, "projects": ["gh"]}]}
        return self.req("POST", "/api/pewter/wake", job)[1]["results"][0]

    def test_no_loop_from_a_job_account(self):
        sid, root, peer = self.crew()
        puid = self.store.session(peer)["pewter_user"]
        self.fake.state[GENERAL][1]["content"]["users"][puid] = 100                   # even one with power
        n, m, k = len(self.user_messages(sid)), len(self.user_messages(peer)), len(self.store.sessions())
        eid = self.say(puid, "@ligand:gh @neon go on", thread=root)
        for r in (self.follow(eid, root, SYL), self.wake(eid, sender=SYL, projects=("gh",))[1]["results"][0]):
            self.assertEqual((r["result"], r["reason"]), ("refused", "ligand's own message"))
        self.assertEqual((len(self.user_messages(sid)), len(self.user_messages(peer)), len(self.store.sessions())), (n, m, k))
        self.assertEqual(self.fake.sent, [])                                           # and nothing is said back
        self.assertTrue(self.runner.pewter.owns(ME))
        self.assertTrue(self.runner.pewter.owns("@job:pewter.test"))                   # the appservice's own sender
        with self.assertRaises(ValueError):                                              # which no agent posts as
            self.runner.pewter.call("GET", "/account/whoami", as_user="@job:pewter.test")
        for other in ("@job-x:elsewhere.test", "@jobless:pewter.test", "@job:elsewhere.test", MICA, None):
            self.assertFalse(self.runner.pewter.owns(other), other)

    def test_own_posts_arent_unread(self):
        sid, root = self.coordinator()
        self.runner.pewter.mark_read(GENERAL, self.fake.rooms[GENERAL]["events"][-1]["event_id"])
        self.post(sid, "from the job", root)
        self.assertNotIn("from the job", PW.pewter_inbox(self.runner.pewter, {}).text)

    def test_mentions_wake_the_right_peer(self):
        sid, root, neon = self.crew()
        self.assertTrue(self.spawn(sid, name="neon-b").ok)
        other = self.job_states(root)[-1]["members"][1]["session"]
        self.settle(other)
        slug, uid = self.store.session(sid)["handle"], self.store.session(neon)["pewter_user"]
        for body, extra in (("look at this", {"m.mentions": {"user_ids": [uid]}}), (f"{uid}: and this", {}),
                            (f"ask {uid}.", {}), (f"@{slug} · neon (Gemini Neon) and this", {}), (f"@job-{slug}-neon this", {}),
                            (f"@job-{slug}-neon: this", {})):
            with self.subTest(body):
                n, o, c = (len(self.user_messages(x)) for x in (neon, other, sid))
                eid = self.fake.add(GENERAL, SYL, body, **{"m.relates_to": {"rel_type": "m.thread", "event_id": root}}, **extra)
                self.assertEqual(self.follow(eid, root, SYL)["result"], "resumed")
                self.settle(neon)
                self.settle(sid)
                self.assertEqual([len(self.user_messages(x)) for x in (neon, other, sid)], [n + 1, o, c + 1])

    def test_a_crew_post_names_a_peer_by_account(self):
        sid, root, neon = self.crew()
        n = len(self.user_messages(neon))
        self.post(sid, f"{self.store.session(neon)['pewter_user']} go on", root)
        self.until(lambda: len(self.user_messages(neon)) == n + 1)
        self.settle(neon)
        n = len(self.user_messages(sid))
        self.post(neon, f"{self.store.session(sid)['pewter_user']} done", root)
        self.until(lambda: len(self.user_messages(sid)) == n + 1)
        time.sleep(0.2)
        self.assertEqual(len(self.user_messages(sid)), n + 1)

    # ---- what a VM gets ------------------------------------------------------------------------------------------------------
    def test_the_bridge_posts_as_the_session_and_keeps_the_token(self):
        sid, root, peer = self.crew()
        self.store.update_session(peer, {"backend": "claude-code"})
        self.runner.vmjobs = mock.Mock()
        self.runner.vmjobs.proxy.return_value = mock.Mock(base_url="http://127.0.0.1:1")
        mcp = self.runner.pewter_mcp
        cfg = mcp.cc_config(self.store.session(peer))
        self.assertNotIn(AS_TOKEN, json.dumps(cfg))
        tok = cfg["mcpServers"]["pewter"]["env"][PM.MCP_TOKEN_ENV]
        call = {"tool": "pewter_post", "arguments": {"room": GENERAL, "text": "from the VM", "thread": root}}
        code, out = mcp.handle_call({"Authorization": f"Bearer {tok}"}, json.dumps(call).encode())
        self.assertTrue(out["ok"], out)
        self.assertNotIn(AS_TOKEN, json.dumps(out))
        self.assertEqual(self.fake.posts(), [(self.store.session(peer)["pewter_user"], "from the VM")])
        call["arguments"]["user_id"] = SYL                                            # it can't pick who it is
        self.assertFalse(mcp.handle_call({"Authorization": f"Bearer {tok}"}, json.dumps(call).encode())[1]["ok"])

    def test_only_the_appservices_users(self):
        for uid in (SYL, ME, "@job-x:elsewhere.test"):
            with self.assertRaises(ValueError):
                self.runner.pewter.call("GET", "/account/whoami", as_user=uid)


class Without(Accounts):
    """No `pewter.appservice`: as before."""
    appservice = False

    def test_nothing_changes(self):
        sid, root, peer = self.crew()
        for x in (sid, peer):
            self.assertFalse([k for k in self.store.session(x) if k.startswith("pewter_")])
        self.assertNotIn("mxid", json.dumps(self.fake.puts))
        self.assertIn('text="neon: ...")', self.user_messages(peer)[0]["text"])
        self.assertNotIn("own Pewter account", self.user_messages(sid)[0]["text"] + self.user_messages(peer)[0]["text"])
        res = self.post(peer, "neon: hi", root)
        self.assertTrue(res.text.endswith(f"in thread {root}"), res.text)
        self.runner.pewter.end(self.store.session(sid), name="neon")
        self.assertEqual(self.fake.posts(), [(ME, "neon: hi")])
        self.assertEqual(([x for x in self.fake.log if x[0] != "send"], self.fake.notes()), ([], []))


class Config(unittest.TestCase):
    def test_checked(self):
        ok = {"homeserver": "https://p.test", "token": "env:X"}
        self.assertIsNone(PW.Pewter(ok).appservice)
        self.assertEqual(PW.Pewter({**ok, "appservice": {"token": "env:Y"}}).appservice, {"token": "env:Y", "prefix": "job-"})
        for bad in ({}, {"token": "plain"}, {"token": 1}, "env:Y", {"token": "env:Y", "prefix": ""}, {"token": "env:Y", "prefix": "job"},
                    {"token": "env:Y", "prefix": "J-"}, {"token": "env:Y", "prefix": None}, {"token": "env:Y", "nope": 1}):
            with self.assertRaises(ValueError, msg=str(bad)):
                PW.Pewter({**ok, "appservice": bad})


def load_tests(loader, tests, pattern):
    """Only the tests written here: the parents' run in test_pewter_wake."""
    suite = unittest.TestSuite()
    for cls in (Accounts, Without, Config):
        suite.addTests(cls(n) for n in loader.getTestCaseNames(cls) if n in cls.__dict__)
    return suite


if __name__ == "__main__":
    unittest.main()
