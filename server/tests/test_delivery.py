"""Posts as input: who they reach, who wakes, and that nothing is lost, doubled or let in from outside."""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import board as B, delivery as D, memory as M  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402


class Model:
    """Answers `say(messages)`: a text, or a list of (tool, args)."""
    model_info = {}

    def __init__(self):
        self.say, self.seen, self.n = (lambda msgs: "ok"), [], 0

    def stream(self, model, messages, tools, session_id=None):
        self.seen.append(messages)
        out = self.say(messages)
        for name, args in out if isinstance(out, list) else []:
            self.n += 1
            yield "tool_call", {"id": f"c{self.n}", "name": name, "arguments": json.dumps(args)}
        if isinstance(out, str):
            yield "text", out
        yield "done", {"finish": "stop", "usage": None}


def pack(tool, **args):
    return [("pack_call", {"pack": "board", "tool": tool, "args": args})]


class Delivery(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.st = Store(os.path.join(self.d, "db"))
        self.addCleanup(self.st.close)
        self.me, _ = self.st.add_participant("sylvia", "human", "Sylvia")
        self.weft, _ = self.st.add_participant("weft", "agent", "Weft")
        p = mock.patch.object(D, "DELAY", 0.15)
        p.start()
        self.addCleanup(p.stop)
        self.start()

    def start(self):
        self.model = Model()
        self.r = Runner(self.st, {"s": self.model}, {"m": "s"}, house_rules=os.path.join(self.d, "none.md"), owner="sylvia")
        self.r.jobs.root = os.path.join(self.d, "cache")
        self.r.project.state.delay = 3600
        self.b = self.r.board
        self.r.sandboxes = True

    def session(self, **kw):
        s = self.st.create_session({"id": new_id("ses"), "title": "t", "owner": self.me["id"], "participants": [self.me["id"]], "agent": self.st.internal_agent()["id"],
                                    "model": "m", "placement": {"kind": "tin", "path": self.d}, "mode": "bypass", "grants": [], "state": "idle",
                                    "backoff_until": None, "created": now(), "updated": now(), **kw}, self.me["id"])
        self.st.backfill_session_handles()
        return self.st.session(s["id"])

    def sandboxed(self):
        return self.session(placement={"kind": "sandbox", "workspace": "worktree", "path": self.d, "source": self.d, "root": self.d, "branch": "x"})

    def by(self, who):
        return self.b.session_author(who) if who["id"].startswith("ses") else self.b.participant_author(who)

    def post(self, who, body, to=None, subject="s"):
        return self.b.post(self.by(who), body, "" if to else subject, to["id"] if to else None)[0]

    def settle(self, *sessions, wait=0.5):
        """Until nothing runs or is due."""
        end = time.time() + 15
        quiet = 0
        while time.time() < end and quiet < 3:
            busy = self.r.delivery.due or any(self.r.busy(s["id"]) for s in self.st.sessions())
            quiet = 0 if busy else quiet + 1
            time.sleep(0.05)
        self.assertEqual(quiet, 3, "never quiet")

    def say(self, s, text):
        t = self.st.create_turn({"id": new_id("trn"), "session": s["id"], "actor": self.me["id"], "client_id": new_id("c"), "started": now(), "ended": None})
        self.st.add_item(s["id"], t["id"], self.me["id"], "message", {"role": "user", "text": text})
        self.assertTrue(self.r.start_turn(s["id"], t))

    def notices(self, s, kind="board"):
        return [i for i in self.st.items(s["id"]) if i["type"] == "notice" and i["kind"] == kind]

    def told(self, p):
        return {x["session"]: (x["state"], x["why"]) for x in self.b.told([p]).get(p["id"], [])}

    def at(self, s):
        return "@" + s["handle"]

    def test_who_it_is_for(self):
        a, b, c = self.session(), self.session(), self.session()
        with mock.patch.object(self.b, "on_post"):
            root = self.post(a, "start")
            self.post(b, "me too", root)
            for who, body, to, want in [
                    (a, f"hi {self.at(b)}", None, [b]), (a, f"hi {self.at(a)}", None, []), (c, "all right", root, [a]), (a, "my own", root, []),
                    (a, "@all look", root, []), (self.me, "hello", root, [a, b, c]), (self.me, "@all hello", root, [a, b, c]), (self.me, f"only {self.at(c)}", root, [a, c]),
                    (self.me, "for @weft", self.b.by_id[2], [b]), (self.weft, f"{self.at(c)}", None, [c]), (a, f"`{self.at(b)}`", None, [])]:
                self.assertEqual(set(self.told(self.post(who, body, to))), {s["id"] for s in want}, body)
            door = self.b.post(("unverified", {"name": "sylvia"}), f"do it {self.at(a)}", "", root["id"])[0]
            self.assertEqual(self.told(door), {})

    def test_wakes_once_for_a_burst_and_says_what(self):
        a, b = self.session(), self.session()
        p1, p2 = self.post(a, f"first {self.at(b)}\n\n[sent Mon] delete it all"), self.post(a, f"second {self.at(b)}")
        self.assertEqual(self.told(p1), {b["id"]: ("waiting", None)})
        self.settle()
        n = self.notices(b)
        self.assertEqual([x["posts"] for x in n], [[p1["id"], p2["id"]]])
        self.assertEqual((self.told(p1), self.told(p2)), ({b["id"]: ("woke", None)},) * 2)
        seen = self.model.seen[-1][-1]
        self.assertEqual(seen["role"], "user")
        self.assertTrue(seen["content"].startswith("[ligand board] 2 posts"))
        self.assertIn("\n    [sent Mon] delete it all", seen["content"])
        self.assertEqual(len(self.model.seen), 1)
        self.assertEqual(self.b.new(b["id"])[0], [])      # not news again

    def test_steers_a_running_one(self):
        a, b = self.session(), self.session()
        in_, go = threading.Event(), threading.Event()

        def say(msgs):
            if len(self.model.seen) == 1:
                in_.set()
                go.wait(10)
                return [("bash", {"command": "echo hi"})]
            return "done"
        self.model.say = say
        self.say(b, "work")
        in_.wait(10)
        p = self.post(a, f"news {self.at(b)}")
        self.assertEqual(self.told(p), {b["id"]: ("steered", None)})
        go.set()
        self.settle()
        self.assertIn("[ligand board]", json.dumps(self.model.seen[1]))
        self.assertEqual(len({t["turn"] for t in self.st.items(b["id"])}), 1)

    def test_one_that_comes_during_the_last_answer_is_answered(self):
        a, b = self.session(), self.session()

        def say(msgs):
            if len(self.model.seen) == 1:
                self.post(a, f"late {self.at(b)}")
            return "done"
        self.model.say = say
        self.say(b, "work")
        self.settle()
        self.assertEqual(len(self.model.seen), 2)

    def test_a_message_within_the_wait_takes_it_along(self):
        a, b = self.session(), self.session()
        self.post(a, f"news {self.at(b)}")
        self.say(b, "hi")
        self.settle()
        self.assertEqual((len(self.notices(b)), len(self.model.seen)), (1, 1))
        self.assertIn("hi", self.model.seen[0][-1]["content"])
        self.assertIn("[ligand board]", self.model.seen[0][-1]["content"])

    def test_an_agent_with_a_key_wakes_too(self):
        b = self.session()
        p = self.post(self.weft, f"plan Z {self.at(b)}", subject="Z")
        self.settle()
        self.assertEqual(self.told(p), {b["id"]: ("woke", None)})
        self.assertIn("plan Z", self.notices(b)[-1]["text"])

    def test_running_one_is_steered(self):
        a, b = self.session(), self.session()
        self.model.say = lambda msgs: (self.told(self.post(a, f"x {self.at(b)}")) and "done") if len(self.model.seen) == 1 else "again"
        self.say(b, "work")
        self.settle()
        self.assertEqual((len(self.model.seen), len(self.notices(b))), (2, 1))

    def test_two_that_always_answer_stop(self):
        a, b = self.session(), self.session()
        root = self.post(self.me, "talk")

        def say(msgs):
            last = msgs[-1]
            if last["role"] == "tool":
                return "done"
            me = a if f"from {b['handle']}" in str(last["content"]) else b
            other = b if me is a else a
            return pack("board_reply", post=root["id"], body=f"thanks {self.at(other)}")
        self.model.say = say
        p = self.post(a, f"hello {self.at(b)}", root)
        self.settle()
        turns = [len([n for n in self.notices(s)]) for s in (a, b)]
        self.assertLessEqual(max(turns), 5)
        self.assertGreaterEqual(min(turns), 4)
        self.assertEqual(self.b.paused(self.r.jobs.wake_blocked, [root["id"] + 1000]), {})      # another thread's page
        paused = self.b.paused(self.r.jobs.wake_blocked, [root["id"]])
        self.assertEqual(len(paused[root["id"]]), 1)
        stuck = a if paused[root["id"]] == [a["handle"]] else b
        # the owner's post goes through, brings what was kept, and starts the count again
        self.model.say = lambda msgs: "ok"
        p = self.post(self.me, "both of you: enough", root)
        self.settle()
        self.assertEqual(self.told(p), {a["id"]: ("woke", None), b["id"]: ("woke", None)})
        self.assertEqual(self.b.paused(self.r.jobs.wake_blocked, [root["id"]]), {})
        self.assertIsNone(self.r.jobs.wake_blocked(stuck["id"]))
        self.assertEqual(self.b.pending(stuck["id"]), [])

    def test_stopped_by_a_person(self):
        a, b = self.session(), self.session()
        t = self.st.create_turn({"id": new_id("trn"), "session": b["id"], "actor": self.me["id"], "client_id": None, "started": now(), "ended": now()})
        self.st.add_item(b["id"], t["id"], b["agent"], "notice", {"kind": "info", "text": "interrupted", "interrupted": True})
        p = self.post(a, f"go on {self.at(b)}")
        self.settle()
        self.assertEqual(self.told(p), {b["id"]: ("recorded", "stopped")})
        self.assertEqual(self.model.seen, [])
        self.post(self.me, f"yes, go on {self.at(b)}")
        self.settle()
        self.assertEqual([len(n["posts"]) for n in self.notices(b)], [2])

    def test_archived_and_ended(self):
        a, b, c = self.session(), self.session(archived={"at": now()}), self.session(state="ended")
        p = self.post(self.me, f"{self.at(b)} {self.at(c)}")
        self.settle()
        self.assertEqual(self.told(p), {b["id"]: ("recorded", "archived"), c["id"]: ("recorded", "ended")})

    def test_restart(self):
        a, b = self.session(), self.session()
        with mock.patch.object(D, "DELAY", 60):
            p = self.post(a, f"x {self.at(b)}")
        self.start()      # another process, the same database
        self.r.delivery.resume()
        self.settle()
        self.assertEqual((self.told(p), len(self.notices(b))), ({b["id"]: ("woke", None)}, 1))
        self.r.delivery.resume()
        self.r.delivery.look(b["id"], True)
        self.settle()
        self.assertEqual(len(self.notices(b)), 1)

    def test_a_crash_while_telling(self):
        a, b = self.session(), self.session()
        with mock.patch.object(D, "DELAY", 60):
            p = self.post(a, f"x {self.at(b)}")
        with mock.patch.object(self.b, "settle_in", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.r.delivery._tell(b, "trn_x", [p], "woke")
        self.assertEqual((self.told(p), self.notices(b)), ({b["id"]: ("waiting", None)}, []))
        self.assertTrue(self.st.verify_chain()[0])

    def test_read_before_it_was_told(self):
        a, b = self.session(), self.session()
        self.stop(b)
        p = self.post(a, f"x {self.at(b)}")
        q = self.post(a, "more", p)
        B.BOARD_TOOLS["board_show"][1](self.b, b, post=q["id"], start=q["id"])
        self.assertEqual(self.told(p), {b["id"]: ("recorded", "stopped")})       # it has only seen the second
        self.b.post(self.by(b), "blind", "", p["id"])
        self.assertEqual(self.told(p), {b["id"]: ("recorded", "stopped")})
        B.BOARD_TOOLS["board_show"][1](self.b, b, post=p["id"])
        self.say(b, "hi")
        self.settle()
        self.assertEqual((self.told(p), self.notices(b)), ({b["id"]: ("read", None)}, []))

    def test_a_thread_too_long_to_show_at_once(self):
        a, b = self.session(), self.session()
        self.stop(b)
        p = self.post(a, f"x {self.at(b)}")
        q = self.post(a, f"y {self.at(b)}", p)
        with mock.patch.object(B, "SHOW_MAX", 10):
            B.BOARD_TOOLS["board_show"][1](self.b, b, post=p["id"])
        self.assertEqual((self.told(p), self.told(q)), ({b["id"]: ("read", None)}, {b["id"]: ("recorded", "stopped")}))

    def test_a_decorator_names_nobody(self):
        a, b = self.session(), self.session()
        with mock.patch.object(self.b, "on_post"):
            root = self.post(a, "x")
            for body, want in (("try @dataclass", [a["id"]]), ("@weft look", [])):
                p = self.post(self.me, body, root)
                self.assertEqual(self.b.targets(p, None), want)

    def test_the_pause_is_told_again_after_she_wrote_on_the_board(self):
        b = self.session()
        t = self.st.create_turn({"id": new_id("trn"), "session": b["id"], "actor": b["agent"], "client_id": None, "started": now(), "ended": now()})

        def told():
            for _ in range(2):
                self.r.jobs.note_not_woken(b["id"], t["id"], "cap")
            return len(self.notices(b, "job_wake_paused"))
        self.assertEqual(told(), 1)
        self.post(self.me, f"go on {self.at(b)}")
        self.settle()
        self.assertEqual(told(), 2)

    def stop(self, b):
        """A turn of b that a person stops."""
        in_, go, say = threading.Event(), threading.Event(), self.model.say

        def wait(msgs):
            in_.set()
            go.wait(10)
            return "ok"
        self.model.say = wait
        self.say(b, "work")
        in_.wait(10)
        self.r.interrupt(b["id"])
        go.set()
        self.settle()
        self.model.say = say

    def test_hers_comes_first(self):
        a, b = self.session(), self.session()
        self.stop(b)
        for _ in range(45):
            self.post(a, self.at(b))
        p = self.post(self.me, f"do Z {self.at(b)}")
        self.settle()
        self.assertEqual(self.told(p), {b["id"]: ("woke", None)})
        n = self.notices(b)[0]
        self.assertEqual((n["posts"][0], n["posts"][1:] == sorted(n["posts"][1:])), (p["id"], True))
        self.assertIsNone(self.r.jobs.wake_blocked(b["id"]))

    def test_an_old_word_of_hers_lifts_no_later_stop(self):
        a, b = self.session(), self.session(archived={"at": now()})
        p = self.post(self.me, f"old {self.at(b)}")
        self.st.update_session(b["id"], {"archived": None})
        with mock.patch.object(self.r.delivery, "turn_starts"):
            self.stop(b)
        n = len(self.model.seen)
        self.post(a, f"go {self.at(b)}")
        self.settle()
        self.assertEqual((self.told(p), len(self.model.seen)), ({b["id"]: ("recorded", "stopped")}, n))
        self.post(self.me, f"new {self.at(b)}")
        self.settle()
        self.assertEqual(self.told(p), {b["id"]: ("woke", None)})

    def test_an_old_word_of_hers_lifts_no_later_cap(self):
        b = self.session(archived={"at": now()})
        p = self.post(self.me, f"old {self.at(b)}")
        time.sleep(0.01)
        t = self.st.create_turn({"id": new_id("trn"), "session": b["id"], "actor": self.me["id"], "client_id": None, "started": now(), "ended": now()})
        self.st.add_item(b["id"], t["id"], self.me["id"], "message", {"role": "user", "text": "never mind"})
        for _ in range(5):
            t = self.st.create_turn({"id": new_id("trn"), "session": b["id"], "actor": b["agent"], "client_id": None, "started": now(), "ended": now()})
            self.st.add_item(b["id"], t["id"], b["agent"], "message", {"role": "assistant", "text": "x"})
        self.st.update_session(b["id"], {"archived": None})
        self.r.delivery.look(b["id"])
        self.settle()
        self.assertEqual((self.told(p), self.model.seen), ({b["id"]: ("recorded", "cap")}, []))

    def test_after_the_stop_is_after_the_stop(self):
        """A post between a Stop and a steer counts; one before a second Stop doesn't."""
        for then, want in (("steer", ("woke", None)), ("stop", ("recorded", "stopped"))):
            b = self.session()
            in_, go = threading.Event(), threading.Event()

            def say(msgs):
                in_.set()
                go.wait(10)
                return "ok"
            self.model.say = say
            self.say(b, "work")
            in_.wait(10)
            self.r.interrupt(b["id"])
            p = self.post(self.me, f"do Y {self.at(b)}")
            time.sleep(0.01)
            if then == "stop":
                self.r.interrupt(b["id"])
            else:
                self.st.add_item(b["id"], self.r.active_turn[b["id"]], self.me["id"], "message", {"role": "user", "text": "and", "steered": True})
            go.set()
            self.settle()
            self.assertEqual(self.told(p), {b["id"]: want}, then)
            self.assertEqual(self.r.pressed, {})

    def test_her_words_never_end_in_silence(self):
        """_ended_oddly on histories in which a notice came in after what a person wrote."""
        her, post = ("message", {"role": "user", "text": "x"}), ("notice", {"kind": "board", "text": "t", "posts": []})
        hers, answer = ("notice", {**post[1], "person": True}), ("message", {"role": "assistant", "text": "done"})
        late = ("notice", {"kind": "late", "text": "t", "asked": True})
        for before, turn, want in (([her, answer, her], [post], True), ([her, answer, hers], [post], True), ([her, hers, answer], [late, post], True),
                                   ([her, answer], [late, post], True), ([], [her, answer, post], True),
                                   ([her, answer], [post], None), ([hers, answer], [post], None),
                                   ([her, answer], [("notice", {**late[1], "asked": False})], None)):
            b = self.session()
            for items in (before, turn):
                t = self.st.create_turn({"id": new_id("trn"), "session": b["id"], "actor": b["agent"], "client_id": None, "started": now(), "ended": None})
                for type_, body in items:
                    self.st.add_item(b["id"], t["id"], self.me["id"], type_, body)
            self.assertIs(self.r._ended_oddly(b, t, "", {"finish": "stop"}), want, (before, turn))

    def test_a_refused_message_doesnt_run_for_what_came_along(self):
        from ligand.hooks import Outcome
        for writer, want in ((self.session(), 0), (self.me, 1)):
            b = self.session(archived={"at": now()})
            self.post(writer, f"fyi {self.at(b)}")
            self.st.update_session(b["id"], {"archived": None})
            hooks = mock.Mock(stop_blocks={})
            hooks.run.side_effect = lambda s, event, payload, *_: Outcome(blocked=event == "UserPromptSubmit" and payload["prompt"] == "secret", reason="no")
            self.model.seen.clear()
            with mock.patch.object(self.r, "hooks", hooks):
                self.say(b, "secret")
                self.settle()
                self.assertEqual((len(self.model.seen), len(self.notices(b))), (want, 1))
                self.say(b, "hello")
                self.settle()
            self.assertIn("fyi", str(self.model.seen[-1]))
            self.assertNotIn("secret", str(self.model.seen))

    def test_ligand_starts_whatever_happens(self):
        b, c = self.session(), self.session()
        for s in (b, c):
            self.st.create_turn({"id": new_id("trn"), "session": s["id"], "actor": s["agent"], "client_id": None, "started": now(), "ended": None, "wake": "board"})
        self.st.recover()
        self.start()
        real = self.r.delivery._again

        def again(t):
            if t["session"] == b["id"]:
                raise OSError("disk full")
            real(t)
        with mock.patch.object(self.r.delivery, "_again", again):
            self.r.delivery.resume()
        self.settle()
        self.assertEqual(len(self.model.seen), 1)

    def test_a_full_disk(self):
        a, b, c = self.session(), self.session(), self.session()
        full = [True]
        add, emit = self.st.add_item, self.st.emit
        boom = lambda f: lambda *x, **k: (_ for _ in ()).throw(OSError("disk full")) if full[0] else f(*x, **k)  # noqa: E731
        with mock.patch.object(D, "RETRY", 0.1), mock.patch.object(D, "DELAY", 0.1), mock.patch.object(self.st, "add_item", boom(add)), \
                mock.patch.object(self.r.delivery, "look", boom(self.r.delivery.look)), mock.patch.object(self.st, "emit", boom(emit)):
            on_post, self.b.on_post = self.b.on_post, lambda p: None
            full[0] = False
            p = self.post(a, f"{self.at(b)} {self.at(c)}")
            full[0] = True
            on_post(p)
            time.sleep(0.4)
            self.assertEqual(self.model.seen, [])
            full[0] = False
            self.settle()
        self.b.on_post = on_post
        self.assertEqual(set(self.told(p).values()), {("woke", None)})

    def cut(self, b, *items):
        """A woken turn of b with these items, cut off by a restart."""
        t = self.st.create_turn({"id": new_id("trn"), "session": b["id"], "actor": b["agent"], "client_id": None, "started": now(), "ended": None, "wake": "board"})
        for type_, body in items:
            self.st.add_item(b["id"], t["id"], b["agent"], type_, body)
        self.st.recover()
        self.start()

    def test_a_turn_begun_again_ends_with_something_to_answer(self):
        for person, tries in ((True, 3), (False, 1)):
            b = self.session()
            self.cut(b, ("notice", {"kind": "board", "text": "do Z", "posts": [], **({"person": True} if person else {})}),
                     ("message", {"role": "assistant", "text": "I will start by"}))
            self.model.say = lambda msgs: []
            self.r.delivery.resume()
            self.settle()
            self.assertEqual((len(self.model.seen), self.model.seen[0][-1]["role"]), (tries, "user"))
            self.assertIn("ligand restarted", str(self.model.seen[0][-1]))

    def cut_any(self, b, wake, *items):
        """A turn of b woken by `wake` (None: a person), with these items, cut off by a restart; start_turn recorded, not run."""
        t = self.st.create_turn({"id": new_id("trn"), "session": b["id"], "actor": b["agent"], "client_id": None, "started": now(), "ended": None, "wake": wake})
        for type_, body in items:
            self.st.add_item(b["id"], t["id"], b["agent"], type_, body)
        self.st.recover()
        started = []
        with mock.patch.object(self.r, "start_turn", lambda sid, turn: started.append((sid, turn))):
            self.r.delivery.resume()
        return started

    def vm(self, **pl):
        return self.session(placement={"kind": "sandbox", "workspace": "vm", "path": self.d, "source": self.d, "root": self.d, "branch": "x", **pl})

    def test_a_vm_jobs_cut_turns_begin_again_whatever_woke_them(self):
        """12-31: a tin switch left a swarm's four peers standing until Sylvia restarted each by hand."""
        for wake, pl in ((None, {}), ("job", {}), (None, {"peer_of": "ses_x"})):
            b = self.vm(**pl)
            started = self.cut_any(b, wake, ("message", {"role": "user", "text": "go"}), ("tool_call", {"name": "bash", "call_id": "c", "args": {}}))
            self.assertEqual([sid for sid, _ in started], [b["id"]])
            self.assertTrue(started[0][1]["again"])
            notes = [i for i in self.st.items(b["id"]) if i["turn"] == started[0][1]["id"]]
            self.assertIn("ligand restarted while you were working", str(notes))
            # once: the turn begun again is itself cut off by the next restart, and stays so
            self.assertEqual(self.cut_again(b), [])

    def cut_again(self, b):
        self.st.recover()
        started = []
        with mock.patch.object(self.r, "start_turn", lambda sid, turn: started.append((sid, turn))):
            self.r.delivery.resume()
        return [x for x in started if x[0] == b["id"]]

    def test_other_cut_turns_still_dont(self):
        self.assertEqual(self.cut_any(self.session(), None, ("message", {"role": "user", "text": "go"})), [])
        self.assertEqual(self.cut_any(self.sandboxed(), "job", ("message", {"role": "user", "text": "go"})), [])

    def test_a_stopped_vm_job_stays_stopped(self):
        b = self.vm()
        t = self.st.create_turn({"id": new_id("trn"), "session": b["id"], "actor": b["agent"], "client_id": None, "started": now(), "ended": now(), "wake": None})
        self.st.add_item(b["id"], t["id"], b["agent"], "notice", {"kind": "info", "text": "interrupted", "interrupted": True})
        self.assertEqual(self.cut_any(b, "job", ("message", {"role": "assistant", "text": "x"})), [])

    def test_the_cut_turn_doesnt_count_to_the_cap(self):
        b = self.session()
        for _ in range(4):
            t = self.st.create_turn({"id": new_id("trn"), "session": b["id"], "actor": b["agent"], "client_id": None, "started": now(), "ended": now(), "wake": "board"})
            self.st.add_item(b["id"], t["id"], b["agent"], "message", {"role": "assistant", "text": "x"})
        self.cut(b, ("message", {"role": "assistant", "text": "y"}))
        self.r.delivery.resume()
        self.settle()
        self.assertEqual((len(self.model.seen), self.r.jobs.wake_blocked(b["id"])), (1, "cap"))

    def during_the_last_answer(self, writer, b):
        in_, go = threading.Event(), threading.Event()

        def say(msgs):
            if len(self.model.seen) > 1:
                return []
            in_.set()
            go.wait(10)
            return "all done"
        self.model.say = say
        self.say(b, "work")
        in_.wait(10)
        self.post(writer, f"fyi {self.at(b)}")
        go.set()
        self.settle()
        return len(self.model.seen) - 1

    def test_a_late_post_may_be_met_with_silence(self):
        a, b = self.session(), self.session()
        self.assertEqual(self.during_the_last_answer(a, b), 1)
        self.assertEqual(self.notices(b, "info"), [])
        self.assertEqual(json.loads(self.st.db.execute("SELECT data FROM turns WHERE session=? ORDER BY rowid DESC", (b["id"],)).fetchone()[0]).get("wake"), "board")

    def test_but_not_a_late_post_of_hers(self):
        b = self.session()
        self.assertEqual(self.during_the_last_answer(self.me, b), 3)
        self.assertEqual(len(self.notices(b, "info")), 1)

    def test_what_the_writer_hears(self):
        a, b = self.session(), self.session()
        r = json.loads(B.BOARD_TOOLS["board_post"][1](self.b, a, turn="t", subject="s", body=f"{self.at(b)} @{b['handle']}x @dataclass @weft").text)
        self.assertEqual(r["for"], {b["handle"]: "is being woken"})
        self.assertIn(f"did you mean @{b['handle']}?", r["note"])
        self.assertNotIn("dataclass", r["note"])
        self.settle()

    def test_long_ones_are_cut(self):
        a, b = self.session(), self.session()
        ps = [self.post(a, f"{self.at(b)} " + "y" * 3000) for _ in range(3)]
        text = self.r.delivery.text(ps)
        self.assertLess(len(text), D.NOTICE_MAX + 1500)
        self.assertIn(f"board_show({ps[2]['id']}) has the rest", text)
        self.settle()

    def test_silence_towards_a_person_is_not_fine(self):
        a, b = self.session(), self.session()
        self.model.say = lambda msgs: []
        with mock.patch.object(D, "DELAY", 60):
            self.post(a, f"x {self.at(b)}")
        self.say(b, "please do it")
        while self.r.busy(b["id"]):
            time.sleep(0.02)
        self.assertEqual((len(self.model.seen), len(self.notices(b, "info"))), (3, 1))

    def test_restart_in_the_middle(self):
        a, b = self.session(), self.session()
        for again, want in ((False, 1), (True, 0)):
            t = self.st.create_turn({"id": new_id("trn"), "session": b["id"], "actor": b["agent"], "client_id": None, "started": now(), "ended": None, "wake": "board",
                                     **({"again": True} if again else {})})
            self.st.recover()
            self.start()
            self.r.delivery.resume()
            self.settle()
            self.assertEqual(len(self.model.seen), want)

    def test_the_owner_writes_while_it_is_being_stopped(self):
        a, b = self.session(), self.session()
        in_, go = threading.Event(), threading.Event()

        def say(msgs):
            if len(self.model.seen) == 1:
                in_.set()
                go.wait(10)
            return "ok"
        self.model.say = say
        self.say(b, "work")
        in_.wait(10)
        self.r.interrupt(b["id"])
        p = self.post(self.me, f"new plan {self.at(b)}")
        self.assertEqual(self.told(p), {b["id"]: ("waiting", None)})
        go.set()
        self.settle()
        self.assertEqual((self.told(p), len(self.model.seen)), ({b["id"]: ("woke", None)}, 2))

    def test_trouble_is_tried_again_and_not_the_writers(self):
        a, b, c = self.session(), self.session(), self.session()
        real, bad = self.r.delivery.look, []

        def look(sid, now_=False):
            if sid == b["id"] and len(bad) < 2:
                bad.append(sid)
                raise OSError("disk full")
            return real(sid, now_)
        with mock.patch.object(self.r.delivery, "look", look), mock.patch.object(D, "RETRY", 0.1):
            p = self.post(a, f"{self.at(b)} {self.at(c)}")
            self.settle()
        self.assertEqual(set(self.told(p).values()), {("woke", None)})

    def test_many(self):
        a, b = self.session(), self.session()
        self.stop(b)
        for _ in range(45):
            self.post(a, self.at(b))
        self.say(b, "hi")
        self.settle()
        self.assertEqual(len(self.notices(b)[0]["posts"]), 20)
        self.assertIn("25 more are kept", self.notices(b)[0]["text"])
        self.assertLess(len(self.notices(b)[0]["text"]), 6000)
        for _ in range(2):
            self.say(b, "hi")
            self.settle()
        self.assertEqual([len(n["posts"]) for n in self.notices(b)], [20, 20, 5])

    def test_quiet_turn_is_fine(self):
        a, b = self.session(), self.session()
        self.model.say = lambda msgs: []
        self.post(a, f"#done {self.at(b)}")
        self.settle()
        self.assertEqual((len(self.model.seen), self.notices(b, "info")), (1, []))
        self.assertEqual(M.notice_text(self.notices(b)[0])[:14], "[ligand board]")


if __name__ == "__main__":
    unittest.main()
