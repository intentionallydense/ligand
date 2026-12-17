"""Swarms: start, what its thread reaches, limits, pause, going on, end (swarm.py)."""
from __future__ import annotations

import json
import os
import re
import threading
import time
import unittest
import urllib.request

from ligand import delivery as D
from ligand import sandbox as SB
from ligand import swarm as SW
from ligand.board import BOARD_TOOLS, BoardError
from ligand.loop import Runner
from ligand.server import Api, serve
from tests.test_sandbox import Base, git


class Model:
    """Says "ok" and what it cost; while `gate` is closed its calls hang."""

    def __init__(self):
        self.gate = threading.Event()
        self.gate.set()
        self.usage = {"prompt_tokens": 1000, "completion_tokens": 10, "prompt_tokens_details": {"cached_tokens": 900}}
        self.asked: list = []

    def stream(self, model, messages, tools, session_id=None):
        self.asked.append((session_id, messages))
        while not self.gate.wait(0.02):
            yield ("text", "")
        yield ("text", "ok")
        yield ("done", {"finish": "stop", "usage": self.usage})


class SwarmBase(Base):
    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, D, "DELAY", D.DELAY)
        D.DELAY = 0.05
        self.model = Model()
        self.addCleanup(self.model.gate.set)
        self.runner = Runner(self.store, {"s": self.model}, {"m": "s", "n": "s"}, sandboxes=True, owner="sylvia")
        self.runner.jobs.root = os.path.join(self.tmp, "cache", "sessions")
        self.runner.project.house_path = os.path.join(self.tmp, "no-house-rules.md")
        self.runner.project.state.kick = lambda sid: None
        self.runner.folder.kick = lambda sid: None
        self.api = Api(self.store, self.runner, [{"id": "m", "provider": "s", "label": "m"}, {"id": "n", "provider": "s", "label": "n"}])
        self.sws = self.runner.swarms
        self.src = self.repo()
        self.real_look = self.sws._all_idle
        self.sws._all_idle = lambda sw: None        # only when a test asks: look()

    def look(self):
        """What the watch does every few seconds."""
        self.real_look(self.sws.rows[self.w["id"]])

    def ask(self, **kw):
        return self.api.start_swarm(self.human, {"goal": "Build the thing\n\nWith care.", "path": self.src, "models": ["m", "n", "m"],
                                                 "client_id": "c1", **kw}, {})

    def start(self, **kw):
        code, out = self.ask(**kw)
        self.assertEqual(code, 201, out)
        self.w, self.ids = out["swarm"], [s["id"] for s in out["sessions"]]
        return out

    def settle(self, seconds=15):
        """Until nobody runs or is about to."""
        end = time.time() + seconds
        while time.time() < end:
            if not self.runner.active and not self.runner.delivery.due:
                time.sleep(0.1)
                if not self.runner.active and not self.runner.delivery.due:
                    return
            time.sleep(0.02)
        self.fail("still running")

    def until(self, what, seconds=10):
        end = time.time() + seconds
        while not what():
            self.assertLess(time.time(), end, "never happened")
            time.sleep(0.02)

    def turns(self, sid):
        """Turns in which the model said something."""
        return len({i["turn"] for i in self.store.items(sid) if i["type"] == "message" and i.get("role") == "assistant"})

    def counts(self):
        return [self.turns(s) for s in self.ids]

    def do(self, what, **body):
        return self.api.change_swarm(self.human, body, {}, self.w["id"], what)[1]["swarm"]

    def state(self):
        w = self.api.get_swarm(self.human, {}, {}, self.w["id"])[1]["swarm"]
        return w["state"], w["why"]

    def owner(self, text, n=None):
        return self.api.board_post(self.human, {"body": text, "reply_to": n or self.w["thread"]}, {})[1]["post"]

    def member(self, i, text, reply_to=None):
        return self.runner.board.post(self.runner.board.session_author({"id": self.ids[i]}), text, reply_to=reply_to or self.w["thread"])[0]


class Start(SwarmBase):
    def test_start(self):
        out = self.start()
        w = out["swarm"]
        self.assertEqual((w["state"], w["why"], w["ended"], w["limits"]), ("running", None, None, SW.LIMITS))
        self.assertEqual([m["model"] for m in w["members"]], ["m", "n", "m"])
        self.assertEqual(w["source"], os.path.realpath(self.src))
        post = self.runner.board.by_id[w["thread"]]
        self.assertEqual((post["origin"], post["subject"], post["body"]), ("person", "Build the thing", "Build the thing\n\nWith care."))
        for s in out["sessions"]:
            self.assertEqual(s["swarm"], {"id": w["id"], "thread": w["thread"]})
            self.assertEqual(s["title"], "Build the thing")
        self.settle()
        self.assertEqual(self.counts(), [1, 1, 1])       # the goal woke each once
        seen = {sid: msgs for sid, msgs in self.model.asked}
        for i, sid in enumerate(self.ids):
            system = seen[sid][0]["content"]
            self.assertIn("<swarm>", system)
            others = [m["handle"] for j, m in enumerate(w["members"]) if j != i]
            for h in others:
                self.assertIn("@" + h, system)
            self.assertIn(f"You are @{w['members'][i]['handle']}, working on one goal together with @{others[0]}, @{others[1]}.", system)
            block = system[system.index("<swarm>"):system.index("</swarm>")]      # it names tools that exist
            self.assertEqual(set(re.findall(r"board_\w+", block)) - set(BOARD_TOOLS), set())
            self.assertIn("board_reply", block)
            self.assertIn("With care.", json.dumps(seen[sid][1:]))
        self.assertEqual(self.api.get_swarm(self.human, {}, {}, w["id"])[1]["swarm"]["used"]["tokens"], 3 * 110)
        # on the board and in the list
        mark = {"id": w["id"], "state": "running", "why": None, "members": 3}
        self.assertEqual(self.api.board_threads(self.human, {}, {})[1]["threads"][0]["swarm"], mark)
        self.assertEqual(self.api.board_thread(self.human, {}, {}, str(w["thread"]))[1]["thread"]["swarm"], mark)
        self.assertEqual([x["id"] for x in self.api.list_swarms(self.human, {}, {"state": ["running"]})[1]["swarms"]], [w["id"]])
        self.assertEqual(self.api.list_swarms(self.human, {}, {"state": ["ended"]})[1]["swarms"], [])
        made = [e for e in self.store.events_after(0, limit=5000) if "swarm.created" in json.dumps(e)]
        self.assertEqual(len(made), 1)

    def test_the_page_hears_of_it(self):
        guest = self.store.add_participant("guest", "human", "Guest")[1]
        owner = self.store.add_participant("second", "human", "x")[1]
        self.runner.project.owner = lambda: next(p for p in self.store.participants() if p["handle"] == "second")
        self.human = self.runner.project.owner()
        srv = serve(self.store, self.runner, [{"id": "m", "provider": "s", "label": "m"}], "127.0.0.1", 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        self.start(models=["m", "m"])
        self.settle()
        for key, hears in ((owner, True), (guest, False)):
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/events?after=0", headers={"Authorization": "Bearer " + key})
            text, end = "", time.time() + 3
            with urllib.request.urlopen(req, timeout=1) as r:
                try:
                    while time.time() < end:
                        text += r.readline().decode()
                except OSError:
                    pass
            self.assertIn("event: board.posted", text)
            for name in ("swarm.created", "swarm.updated"):
                self.assertEqual(f"event: {name}" in text, hears, name)

    def test_same_again(self):
        a = self.start()
        code, b = self.ask()
        self.assertEqual((code, b["swarm"]["id"]), (200, a["swarm"]["id"]))
        self.assertEqual(len(self.store.sessions()), 3)
        self.settle()

    def test_refusals(self):
        for kw in ({"goal": " "}, {"goal": 3}, {"subject": 0}, {"models": ["m", ""]}, {"models": ["m"]}, {"models": ["m"] * 6}, {"models": ["m", "zzz"]}, {"models": "mm"}, {"path": None},
                   {"path": "/no/such"}, {"client_id": None}, {"limits": {"tokens": 0}}, {"limits": {"tokens": True}}, {"limits": {"hours": "4"}},
                   {"limits": {"cents": 4}}, {"limits": {"tokens": 1.5}}, {"subject": "x" * 161}, {"goal": "x" * 16001}):
            with self.subTest(kw=kw):
                try:
                    code = self.ask(**kw)[0]
                except SW.SwarmError as e:
                    code = e.status
                self.assertEqual(code, 400)
        self.assertEqual((self.store.sessions(), self.sws.rows, self.runner.board.posts), ([], {}, []))
        self.assertEqual(os.listdir(os.path.join(self.tmp, "cache", "sandboxes")) if os.path.isdir(os.path.join(self.tmp, "cache", "sandboxes")) else [], [])

    def test_only_the_owner(self):
        self.start()
        other, _ = self.store.add_participant("guest", "human", "Guest")
        for me in (other, self.mica):
            for call in (lambda: self.api.start_swarm(me, {}, {}), lambda: self.api.list_swarms(me, {}, {}),
                         lambda: self.api.get_swarm(me, {}, {}, self.w["id"]), lambda: self.api.change_swarm(me, {}, {}, self.w["id"], "end")):
                with self.assertRaises(SW.SwarmError) as e:
                    call()
                self.assertEqual(e.exception.status, 403)
        self.settle()

    def test_no_git(self):
        d = os.path.join(self.tmp, "plain")
        os.makedirs(d)
        with self.assertRaises(SW.SwarmError) as e:
            self.ask(path=d)
        self.assertEqual(e.exception.status, 400)
        self.assertEqual(self.store.sessions(), [])

    def test_all_or_none(self):
        real, n = self.runner.executor, []

        def third_fails(name, args, ctx):
            if name == "ws_create":
                n.append(args["handle"])
                if len(n) == 3:
                    from ligand.tools import ToolResult
                    return ToolResult(False, "disk full", "error")
            return real(name, args, ctx)
        self.runner.executor = third_fails
        with self.assertRaises(SW.SwarmError) as e:
            self.ask()
        self.assertIn("disk full", str(e.exception))
        self.assertEqual((self.store.sessions(), self.sws.rows, self.runner.board.posts), ([], {}, []))
        self.assertEqual(os.listdir(os.path.join(self.tmp, "cache", "sandboxes")), [])
        self.runner.executor = real
        self.start()     # the same request, now that it can be done
        self.settle()

    def test_one_that_cannot_be_undone(self):
        real = self.runner.executor

        def bad(name, args, ctx):
            if name == "ws_discard" and not gone:
                gone.append(1)
                raise RuntimeError("busy")
            return real(name, args, ctx)
        gone, post = [], self.runner.board.post

        def no(*a, **kw):
            raise BoardError(503, "no")
        self.runner.board.post, self.runner.executor = no, bad
        with self.assertRaises(BoardError):
            self.ask()
        self.runner.board.post = post
        self.assertEqual(sum(bool(s.get("archived")) for s in self.store.sessions()), 2)

    def test_goal_after_empty_lines(self):
        self.start(goal="\n  \n  Real goal \n\nmore")
        self.assertEqual(self.runner.board.by_id[self.w["thread"]]["subject"], "Real goal")
        self.settle()

    def test_goal_that_cannot_be_posted(self):
        real = self.runner.board.post

        def no(*a, **kw):
            raise BoardError(503, "no")
        self.runner.board.post = no
        with self.assertRaises(BoardError):
            self.ask()
        self.runner.board.post = real
        self.assertEqual(self.sws.rows, {})
        self.assertTrue(all(s["archived"] and s["workspace_status"]["state"] == "discarded" for s in self.store.sessions()))


class Talk(SwarmBase):
    def test_all(self):
        self.start()
        self.settle()
        self.member(0, "I take the parser. @all")
        self.settle()
        self.assertEqual(self.counts(), [1, 2, 2])
        self.member(0, "done")          # names nobody: news, read when somebody looks
        self.settle()
        self.assertEqual(self.counts(), [1, 2, 2])
        self.owner("how far are you?")
        self.settle()
        self.assertEqual(self.counts(), [2, 3, 3])

    def test_all_is_only_for_members_and_only_in_their_thread(self):
        self.start()
        self.settle()
        code, s = self.create(self.src)
        outsider = self.runner.board.session_author(s)
        self.runner.board.post(outsider, "@all hello", reply_to=self.w["thread"])
        self.runner.board.post(self.runner.board.session_author({"id": self.ids[0]}), "@all hello", "elsewhere")
        self.settle()
        self.assertEqual(self.counts(), [1, 1, 1])

    def test_wake_limit(self):
        self.start()
        self.settle()
        for _ in range(8):      # past the 5 of other sessions
            self.member(0, f"@{self.w['members'][1]['handle']} more")
            self.settle()
        self.assertEqual(self.counts(), [1, 9, 1])
        self.addCleanup(setattr, SW, "WAKE_CAP", SW.WAKE_CAP)
        SW.WAKE_CAP = 8
        self.member(0, f"@{self.w['members'][1]['handle']} more")
        self.settle()
        self.assertEqual(self.counts(), [1, 9, 1])
        self.owner("go on")
        self.settle()
        self.assertEqual(self.counts(), [2, 10, 2])
        self.do("end")
        self.assertEqual(self.runner.jobs.cap(self.store.session(self.ids[1])), 5)

    def test_peers_see_each_other(self):
        self.start()
        self.settle()
        sp = self.runner.tool_ctx(self.store.session(self.ids[0])).sandbox
        self.assertEqual({p["handle"] for p in sp["peers"]}, {m["handle"] for m in self.w["members"][1:]})
        self.do("end")          # their work is still to be merged
        self.assertEqual(len(self.runner.tool_ctx(self.store.session(self.ids[0])).sandbox["peers"]), 2)
        self.assertNotIn("<swarm>", self.runner.system_message(self.store.session(self.ids[0]))["content"])


class Pause(SwarmBase):
    def running(self, **kw):
        """A swarm whose members are all in the middle of a call."""
        self.model.gate.clear()
        self.start(**kw)
        self.until(lambda: len(self.runner.active) == 3 and len(self.model.asked) == 3)

    def test_pause_and_resume(self):
        self.running()
        self.assertEqual(self.do("pause")["state"], "paused")
        self.settle()
        self.assertEqual(self.counts(), [0, 0, 0])
        self.member(0, "@all x")        # kept
        job = {"id": "job_1", "state": "exited", "log": "x"}
        self.runner.jobs.deliver(self.ids[1], "a job ended", job)
        self.settle()
        self.assertEqual(self.counts(), [0, 0, 0])
        told = {f["session"]: (f["state"], f["why"]) for f in self.runner.board.with_for([self.runner.board.posts[-1]])[0]["for"]}
        self.assertEqual(told[self.ids[1]], ("recorded", "paused"))
        self.model.gate.set()
        self.assertEqual(self.do("resume")["state"], "running")
        self.settle()
        self.assertEqual(self.counts(), [1, 1, 1])
        last = {sid: json.dumps(m[-3:]) for sid, m in self.model.asked}
        self.assertIn("pick up where you stopped", last[self.ids[0]])
        self.assertIn("@all x", json.dumps([m for sid, m in self.model.asked if sid == self.ids[1]][-1]))

    def test_resume_at_once(self):
        """Before the stopped turns have ended."""
        self.running()
        self.do("pause")
        self.do("resume")
        self.model.gate.set()
        self.until(lambda: self.counts() == [1, 1, 1])
        self.settle()
        self.assertEqual(self.counts(), [1, 1, 1])
        self.assertEqual((self.runner.pausing, self.runner.after_pause), (set(), {}))

    def test_owners_post_ends_it(self):
        self.running()
        self.do("pause")
        self.settle()
        self.model.gate.set()
        self.owner(f"@{self.w['members'][0]['handle']} use tabs")      # the others had been stopped, too
        self.settle()
        self.assertEqual(self.state(), ("running", None))
        self.assertEqual(self.counts(), [1, 1, 1])

    def test_message_to_one_member_does_not_end_it(self):
        self.start()
        self.settle()
        self.do("pause")
        self.say(self.ids[0], "how is it going?")
        self.assertEqual(self.state()[0], "paused")
        self.assertEqual(self.counts(), [2, 1, 1])

    def test_a_stop_of_one_member_stands(self):
        self.running()
        self.runner.interrupt(self.ids[0])
        self.until(lambda: self.ids[0] not in self.runner.active)
        self.do("pause")
        self.settle()
        self.model.gate.set()
        self.do("resume")
        self.settle()
        self.assertEqual(self.counts(), [0, 1, 1])

    def test_a_stop_during_the_pause_stands(self):
        self.running()
        self.do("pause")
        self.runner.interrupt(self.ids[0])
        self.settle()
        self.model.gate.set()
        self.do("resume")
        self.settle()
        self.assertEqual(self.counts(), [0, 1, 1])

    def test_resume_counts_as_the_owners_word(self):
        """For those that had been woken too often as well."""
        self.start()
        self.settle()
        self.addCleanup(setattr, SW, "WAKE_CAP", SW.WAKE_CAP)
        SW.WAKE_CAP = 2
        name = "@" + self.w["members"][1]["handle"]
        for _ in range(3):
            self.member(0, name)
            self.settle()
        self.assertEqual(self.counts(), [1, 3, 1])
        self.do("pause")
        self.do("resume")
        self.settle()
        self.assertEqual(self.counts(), [1, 4, 1])
        self.member(0, name)
        self.settle()
        self.assertEqual(self.counts(), [1, 5, 1])

    def test_a_word_while_the_stopped_turn_is_on_its_way_out(self):
        """Paused and gone on already, when the owner ends the swarm or stops the member: that stands."""
        real = SB.refresh
        self.addCleanup(setattr, SB, "refresh", real)
        for k, last in enumerate((lambda: self.do("end"), lambda: self.runner.interrupt(self.ids[0]))):
            with self.subTest(k):
                self.model.asked.clear()
                self.running(client_id=f"c{k}")
                first, there, go = self.ids[0], threading.Event(), threading.Event()

                def slow(runner, sid, *a, **kw):
                    if sid == first:
                        there.set()
                        go.wait(10)
                    return real(runner, sid, *a, **kw)
                SB.refresh = slow
                self.do("pause")
                self.assertTrue(there.wait(10))
                self.do("resume")
                last()
                go.set()
                SB.refresh = real
                self.model.gate.set()
                self.settle()
                self.assertEqual(self.counts(), [0, 0, 0] if k == 0 else [0, 1, 1])
                self.assertEqual(self.runner.jobs.wake_blocked(first), "interrupted")

    def test_a_job_that_ended_meanwhile(self):
        self.start()
        self.settle()
        self.do("pause")
        self.runner.jobs.deliver(self.ids[2], "a job ended", {"id": "job_1", "state": "exited", "log": "x"})
        self.do("resume")
        self.settle()
        self.assertEqual(self.counts(), [1, 1, 2])

    def test_a_higher_limit_that_comes_just_then(self):
        self.start()
        self.settle()
        row = self.sws.rows[self.w["id"]]
        real = self.sws.pause

        def slow(*a):       # another thread raises the limit between the look and the pause
            threading.Thread(target=self.sws.resume, args=(row["id"], {"tokens": 10_000})).start()
            time.sleep(0.2)
            return real(*a)
        self.sws._change(row, limits={"tokens": 100, "hours": 4})
        self.sws.pause = slow
        self.sws._limits(row)
        self.until(lambda: self.state() == ("running", None))
        self.assertEqual(row["limits"]["tokens"], 10_000)
        self.settle()

    def test_resume_skips_who_cannot(self):
        self.start()
        self.settle()
        self.do("pause")
        self.store.update_session(self.ids[0], {"archived": {"by": "x", "at": "x"}})
        self.api.post_discard(self.human, {}, {}, self.ids[1])
        self.do("resume")
        self.settle()
        self.assertEqual(self.counts(), [1, 1, 2])

    def test_resume_with_nothing_left(self):
        self.start()
        self.settle()
        self.do("pause")
        self.do("resume")
        self.settle()
        self.assertEqual(self.counts(), [2, 1, 1])

    def test_tokens(self):
        self.start(limits={"tokens": 400})
        self.settle()
        self.assertEqual(self.state(), ("running", None))
        self.owner("more")
        self.settle()
        self.assertEqual(self.state(), ("paused", "tokens"))
        n = self.counts()
        self.owner("and more")           # that isn't a higher limit
        self.settle()
        self.assertEqual((self.state(), self.counts()), (("paused", "tokens"), n))
        with self.assertRaises(SW.SwarmError) as e:
            self.do("resume")
        self.assertEqual(e.exception.status, 409)
        with self.assertRaises(SW.SwarmError):
            self.do("resume", limits={"tokens": -1})
        self.assertEqual(self.do("resume", limits={"tokens": 100_000})["limits"], {"tokens": 100_000, "hours": 4})
        self.settle()
        self.assertEqual(self.state(), ("running", None))
        self.assertGreater(sum(self.counts()), sum(n))      # the kept post came

    def test_hours(self):
        self.addCleanup(setattr, SW, "LOOK", SW.LOOK)
        SW.LOOK = 0.05
        self.start(limits={"hours": 0.0005})        # 1.8 s
        self.until(lambda: self.state() == ("paused", "hours"))
        used = self.sws._used(self.sws.rows[self.w["id"]])["hours"]
        time.sleep(0.3)
        row = self.sws.rows[self.w["id"]]
        self.assertGreaterEqual(row["ran"], 1.8)
        self.assertLess(row["ran"], 10)
        self.assertEqual(used, self.sws._used(row)["hours"])      # time doesn't pass for a paused one
        self.settle()

    def test_end(self):
        self.running()
        w = self.do("end")
        self.assertEqual((w["state"], w["why"]), ("ended", None))
        self.assertTrue(w["ended"])
        self.settle()
        self.model.gate.set()
        self.member(0, "@all still there?")
        self.settle()
        self.assertEqual(self.counts(), [0, 0, 0])
        for what in ("pause", "resume"):
            with self.assertRaises(SW.SwarmError) as e:
                self.do(what)
            self.assertEqual(e.exception.status, 409)
        self.assertEqual(self.do("end")["state"], "ended")
        self.say(self.ids[0], "hello")          # an ordinary session
        self.assertEqual(self.counts(), [1, 0, 0])
        self.assertEqual(self.state(), ("ended", None))

    def test_after_a_restart(self):
        self.start()
        self.settle()
        self.do("pause")
        again = Runner(self.store, {"s": self.model}, {"m": "s", "n": "s"}, sandboxes=True, owner="sylvia")
        self.assertEqual(again.swarms.view(again.swarms.get(self.w["id"])), self.sws.view(self.sws.get(self.w["id"])))
        self.assertEqual(again.jobs.wake_blocked(self.ids[0]), "paused")

    def test_merge_counts_the_others_work(self):
        self.start(models=["m", "m"])
        self.settle()
        roots = [self.store.session(s)["placement"]["root"] for s in self.ids]
        for r in roots:
            git(r, "config", "user.name", "a")
            git(r, "config", "user.email", "a@example.org")
        with open(os.path.join(roots[1], "b.txt"), "w") as f:
            f.write("bee\n")
        git(roots[1], "add", "-A")
        git(roots[1], "commit", "-qm", "b")
        git(roots[0], "fetch", "-q", roots[1], "HEAD")
        git(roots[0], "merge", "-q", "--no-edit", "FETCH_HEAD")
        self.do("end")
        code, out = self.merge(self.ids[0])
        self.assertEqual(code, 200, out)
        self.assertEqual([x["session"] for x in out["went_in"]], [self.ids[1]])


class Idle(SwarmBase):
    """ligand's line for who ended without a word, waking one when all are idle, and resting."""

    def setUp(self):
        super().setUp()
        self.start()
        self.settle()
        self.names = [m["handle"] for m in self.w["members"]]

    def posts(self, origin="ligand"):
        return [p for p in self.runner.board.posts if p["origin"] == origin]

    def works(self, i, name, commit=True):
        """Member i makes something in the turn that it is in."""
        root = self.store.session(self.ids[i])["placement"]["root"]
        with open(os.path.join(root, name), "w") as f:
            f.write(name + "\n")
        if commit:
            git(root, "add", "-A")
            git(root, "-c", "user.name=a", "-c", "user.email=a@example.org", "commit", "-qm", name)

    def turn(self, i, act):
        self.model.gate.clear()
        n = len(self.model.asked)
        self.member((i + 1) % 3, "@" + self.names[i] + " go")
        self.until(lambda: len(self.model.asked) > n)
        act()
        self.model.gate.set()
        self.settle()

    def test_a_turn_that_only_looked_is_no_news(self):
        self.assertEqual(self.posts(), [])
        self.turn(0, lambda: None)
        self.assertEqual(self.posts(), [])

    def test_work_without_a_word(self):
        n = self.counts()
        self.turn(0, lambda: (self.works(0, "a.txt"), self.works(0, "b.txt", commit=False)))
        p, = self.posts()
        head = git(self.store.session(self.ids[0])["placement"]["root"], "rev-parse", "HEAD")[:7]
        self.assertEqual(p["body"], f'{self.names[0]} ended its turn without a post: 1 commit of its own, the newest {head}, 1 file not committed. Its last words: "ok"')
        self.assertEqual((p["thread"], p["author"], p["mentions"]), (self.w["thread"], {"name": "ligand"}, []))
        self.assertEqual(self.runner.board.sessions_for(p["id"]), [])
        self.assertEqual(self.counts(), [n[0] + 1, n[1], n[2]])     # it woke nobody
        self.turn(0, lambda: None)      # said once
        self.assertEqual(len(self.posts()), 1)

    def test_work_with_a_post(self):
        def act():
            self.works(0, "a.txt")
            self.runner.board.post(self.runner.board.session_author({"id": self.ids[0]}), "a.txt is there", reply_to=self.w["thread"],
                                   turn=self.runner.active_turn[self.ids[0]])
        self.turn(0, act)
        self.turn(0, lambda: None)
        self.assertEqual(self.posts(), [])

    def test_last_words_name_nobody(self):
        real = self.model.stream

        def shouting(*a, **kw):
            for ev in real(*a, **kw):
                yield ("text", f"@{self.names[1]} @all #done") if ev == ("text", "ok") else ev
        self.model.stream = shouting
        n = self.counts()
        self.turn(0, lambda: self.works(0, "a.txt"))
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.counts(), [n[0] + 1, n[1], n[2]])
        self.look()         # nor does ligand's line count as the swarm's "done"
        self.assertEqual(self.state(), ("running", None))
        self.settle()

    def test_trouble_is_told(self):
        def broken(*a, **kw):
            raise RuntimeError("the model is gone")
            yield
        real, self.model.stream = self.model.stream, broken
        self.member(1, "@" + self.names[0])
        self.settle()
        self.model.stream = real
        self.assertIn("the model is gone", self.posts()[0]["body"])

    def test_one_looks_then_they_rest(self):
        n = self.counts()
        self.look()
        self.settle()
        self.assertEqual(self.counts(), [n[0] + 1, n[1], n[2]])     # the first, as nobody puts it together yet
        self.assertIn("Everybody in the swarm is idle", json.dumps(self.model.asked[-1][1][-1]))
        self.assertEqual(self.state(), ("running", None))
        self.look()         # nothing has come of it
        self.assertEqual(self.state(), ("paused", "quiet"))
        self.look()
        self.settle()
        self.assertEqual(self.counts(), [n[0] + 1, n[1], n[2]])
        self.owner("and the tests?")
        self.settle()
        self.assertEqual((self.state(), self.counts()), (("running", None), [n[0] + 2, n[1] + 1, n[2] + 1]))
        self.look()         # her post is news
        self.assertEqual(self.state(), ("running", None))
        self.settle()

    def test_who_integrates_looks(self):
        self.member(1, "I put it together #integrate")
        n = self.counts()
        self.look()
        self.settle()
        self.assertEqual(self.counts(), [n[0], n[1] + 1, n[2]])
        self.turn(2, lambda: self.works(2, "c.txt"))     # new work: again
        self.look()
        self.settle()
        self.assertEqual(self.counts(), [n[0], n[1] + 2, n[2] + 1])

    def test_who_integrates_is_gone(self):
        self.member(1, "I put it together #integrate")
        self.api.post_discard(self.human, {}, {}, self.ids[1])
        n = self.counts()
        self.look()
        self.settle()
        self.assertEqual(self.counts(), [n[0] + 1, n[1], n[2]])

    def test_done(self):
        self.member(1, "All of it works. #done")
        n = self.counts()
        self.look()
        self.settle()
        self.assertEqual((self.state(), self.counts()), (("paused", "quiet"), n))

    def test_done_but_somebody_went_on(self):
        self.member(1, "All of it works. #done")
        self.turn(2, lambda: self.works(2, "late.txt"))     # (turn() posts as well)
        self.runner.board.post(self.runner.board.session_author({"id": self.ids[1]}), "#done", reply_to=self.w["thread"])
        self.model.gate.clear()
        self.member(1, "@" + self.names[2])
        self.until(lambda: self.ids[2] in self.runner.active)
        self.works(2, "later.txt")
        self.member(1, "#done")
        self.model.gate.set()
        self.settle()
        n = self.counts()
        self.look()
        self.settle()
        self.assertEqual((self.state()[0], sum(self.counts())), ("running", sum(n) + 1))

    def test_a_look_that_fails_is_the_last(self):
        def broken(*a, **kw):
            self.model.asked.append(None)
            raise RuntimeError("the model is gone #foo")
            yield
        self.model.stream = broken
        n = len(self.model.asked)
        for _ in range(6):
            self.look()
            self.settle()
        self.assertEqual(self.state(), ("paused", "quiet"))
        self.assertEqual(len(self.model.asked), n + 1)
        self.assertEqual([p["tags"] for p in self.posts()], [[]])

    def test_not_while_the_provider_says_wait(self):
        self.store.update_session(self.ids[1], {"state": "rate_limited", "backoff_until": "2100-01-01T00:00:00.000Z"})
        n = self.counts()
        self.look()
        self.settle()
        self.assertEqual((self.state(), self.counts()), (("running", None), n))

    def test_no_look_between_a_turns_end_and_its_news(self):
        real = self.sws.went_idle

        def slow(sid, turn):
            self.assertEqual(self.runner.active, {})
            self.member(1, "#done")         # what would let them rest
            self.look()
            seen.append(self.state())
            real(sid, turn)
        seen, self.sws.went_idle = [], slow
        self.turn(0, lambda: self.works(0, "a.txt"))
        self.assertEqual(seen, [("running", None)])
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.runner.finishing, set())

    def test_not_while_somebody_works_or_waits(self):
        n = self.counts()
        self.model.gate.clear()
        asked = len(self.model.asked)
        self.member(0, "@" + self.names[1])
        self.look()         # on its way
        self.until(lambda: len(self.model.asked) > asked)
        self.look()         # working
        self.model.gate.set()
        self.settle()
        job = {"id": "job_1", "state": "running", "started": "2026-01-01T00:00:00.000Z", "command": "x", "log": "x"}
        from ligand.store import now
        self.store.update_session(self.ids[2], {"jobs": [{**job, "started": now()}]})
        self.look()         # its tests run
        self.settle()
        self.assertEqual(self.counts(), [n[0], n[1] + 1, n[2]])
        self.store.update_session(self.ids[2], {"jobs": [job]})      # a server
        self.look()
        self.settle()
        self.assertEqual(self.counts(), [n[0] + 1, n[1] + 1, n[2]])

    def test_looking_is_not_the_owners_word(self):
        """ligand's own waking counts towards the limit, so that it ends."""
        self.addCleanup(setattr, SW, "WAKE_CAP", SW.WAKE_CAP)
        SW.WAKE_CAP = 2
        for i in range(12):
            self.member(0, f"news {i}")
            self.look()
            self.settle()
            if self.state()[0] == "paused":
                break
        self.assertEqual(self.state(), ("paused", "quiet"))
        self.assertLessEqual(max(self.counts()), 3)

    def test_the_watch_does_it(self):
        self.sws._all_idle = self.real_look
        self.addCleanup(setattr, SW, "LOOK", SW.LOOK)
        SW.LOOK = 0.05
        self.until(lambda: self.state() == ("paused", "quiet"), 15)


del Base

if __name__ == "__main__":
    unittest.main()
