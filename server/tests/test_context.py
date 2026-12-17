"""The Context section: the breakdown against the real request, Fold now, pins, edited recalls, restored outputs."""
import contextlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import context as CX  # noqa: E402
from ligand import memory as M  # noqa: E402
from ligand import usage as U  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.provider import ProviderError, RateLimited  # noqa: E402
from ligand.server import Api, serve  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402
from tests.test_images import png  # noqa: E402
from tests.test_memory import due_at  # noqa: E402


REAL = {k: getattr(M, k) for k in ("RAW_KEEP_CHARS", "CHUNK_CHARS", "FANOUT", "KEEP_FINE", "NOW_MIN_CHARS")}


class Scribe:
    """Fake model: writes memories, else answers "ok". Reports a fixed chars-per-token rate. Can be held mid-call."""
    rate = 3

    def __init__(self):
        self.calls, self.model_info = [], {"m": {"limit": {"context": 1_000_000, "output": 9}}}
        self.gate = threading.Event()
        self.gate.set()
        self.entered = threading.Event()
        self.list_calls = 0

    def list_models(self):
        self.list_calls += 1
        return ["m"]

    def stream(self, model, messages, tools, session_id=None):
        self.calls.append((messages, tools))
        last = messages[-1]["content"]
        fold = isinstance(last, str) and "Don't use tools." in last or "don't use tools" in str(last)
        if fold:
            self.entered.set()
            self.gate.wait(10)
        n = sum(map(CX.message_size, messages)) + CX.tools_size(tools)
        yield ("text", f"I remember #{len(self.calls)}" if fold else "ok")
        yield ("done", {"finish": "stop", "usage": {"prompt_tokens": n // self.rate, "completion_tokens": 1,
                                                    "prompt_tokens_details": {"cached_tokens": n // self.rate // 2}}})


class Context(unittest.TestCase):
    SMALL = {"RAW_KEEP_CHARS": 4000, "CHUNK_CHARS": 1000, "FANOUT": 4, "KEEP_FINE": 1, "NOW_MIN_CHARS": 250,
             "PIN_MAX_CHARS": 2000}

    def setUp(self):
        for k, v in self.SMALL.items():
            self.addCleanup(setattr, M, k, getattr(M, k))
            setattr(M, k, v)
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.work = os.path.join(self.tmp, "work")
        os.mkdir(self.work)
        self.house = os.path.join(self.tmp, "house.md")
        with open(self.house, "w") as f:
            f.write("House rule: be kind. " * 20)
        with open(os.path.join(self.work, "AGENTS.md"), "w") as f:
            f.write("Project fact. " * 30)
        self.store = Store(os.path.join(self.tmp, "db"))
        self.addCleanup(self.store.close)
        self.human, _ = self.store.add_participant("sylvia", "human", "S")
        self.agent = self.store.internal_agent()
        self.other, _ = self.store.add_participant("mica", "agent", "Mica")
        self.model = Scribe()
        self.runner = Runner(self.store, {"p": self.model}, {"m": "p"}, house_rules=self.house,
                             model_meta=[{"id": "m", "provider": "p", "label": "m", "vision": True}])
        self.api = Api(self.store, self.runner, [])
        self.sid = self.session()
        self.n = 0

    def session(self, **kw):
        sid = new_id("ses")
        self.store.create_session({"id": sid, "title": "t", "agent": self.agent["id"], "model": "m",
                                   "participants": [self.human["id"], self.agent["id"]],
                                   "placement": {"kind": "tin", "path": self.work}, "mode": "bypass", "state": "idle",
                                   "updated": now(), "created": now(), **kw}, self.human["id"])
        return sid

    # ---- helpers
    def due_at(self, chars):
        due_at(self.runner, self.sid, chars)

    def tokens(self, msgs):
        """What the server takes a request to be, in tokens."""
        return self.runner.limits(self.store.session(self.sid)).tokens(
            sum(map(CX.message_size, msgs)) + CX.tools_size(self.runner.tool_schemas()))

    def turn(self, size=300, tool=False, out=1500, spill=None, **result):
        """One stored turn (no model call). Returns (user item, assistant item)."""
        self.n += 1
        i, st, sid, ag = self.n, self.store, self.sid, self.agent["id"]
        t = st.create_turn({"id": new_id("trn"), "session": sid, "actor": self.human["id"], "client_id": f"t{i}",
                            "started": now(), "ended": None})
        u = st.add_item(sid, t["id"], self.human["id"], "message",
                        {"role": "user", "text": f"ask {i}. " + "u" * size, "attachments": []})
        if tool:
            st.add_item(sid, t["id"], ag, "tool_call", {"call_id": f"functions.bash:{i}", "tool": "bash", "args": {"command": f"c{i}"}})
            st.add_item(sid, t["id"], ag, "tool_result", {"call_id": f"functions.bash:{i}", "ok": True, "summary": f"sum {i}", "text": f"OUT{i} " + "o" * out,
                         "bytes": out, "spill": spill, "body_ref": None, **result})
        a = st.add_item(sid, t["id"], ag, "message", {"role": "assistant", "text": f"answer {i}. " + "a" * size})
        st.end_turn(t["id"])
        return u, a

    def ctx(self, sid=None, me=None):
        code, v = self.api.get_context(me or self.human, {}, {}, sid or self.sid)
        self.assertEqual(code, 200, v)
        self.assertEqual(sum(s["tokens"] for s in v["sections"]), v["used_tokens"])
        self.assertEqual([s["key"] for s in v["sections"]], list(CX.SECTIONS))
        json.dumps(v)
        return v

    def sec(self, v):
        return {s["key"]: s["tokens"] for s in v["sections"]}

    def fold(self):
        code, r = self.api.post_fold(self.human, {}, {}, self.sid)
        if code == 202:
            self.settle()
        return code, r

    def settle(self):
        t0 = time.time()
        while self.runner.busy(self.sid) or self.sid in self.runner.folder.busy:     # in this order: a turn ends in a fold
            self.assertLess(time.time() - t0, 10)
            time.sleep(0.01)

    def say(self, text="hello there"):
        code, r = self.api.post_input(self.human, {"text": text, "client_id": new_id("c")}, {}, self.sid)
        self.assertEqual(code, 202, r)
        return r

    def msgs(self):
        msgs = self.runner.messages(self.store.session(self.sid))
        roles = [m["role"] for m in msgs]
        self.assertEqual(roles[0], "system")
        for a, b in zip(roles[1:], roles[2:]):
            self.assertFalse(a == b and a in ("user", "assistant"), roles)
        asked = []
        for i, m in enumerate(msgs):
            for j, c in enumerate(m.get("tool_calls") or []):
                asked.append(c["id"])
                self.assertEqual(msgs[i + 1 + j].get("tool_call_id"), c["id"])
        self.assertEqual(asked, [m["tool_call_id"] for m in msgs if m["role"] == "tool"])
        return msgs

    def recalls(self):
        return [i for i in self.store.items(self.sid) if i["type"] == "recall"]

    def events(self, kind="context.updated"):
        return [d for _, t, _, d in self.store.events_after(0, session=self.sid, limit=100000) if t == kind]

    @contextlib.contextmanager
    def folding(self):
        """Fold now, held inside its first model call."""
        self.model.gate.clear()
        self.model.entered.clear()
        try:
            self.assertEqual(self.api.post_fold(self.human, {}, {}, self.sid)[0], 202)
            self.assertTrue(self.model.entered.wait(5))
            yield
        finally:
            self.model.gate.set()
            self.settle()

    # ---- the breakdown
    def test_sections_match_the_real_request(self):
        self.store.update_session(self.sid, {"notes": "note " * 40})
        self.turn()
        ref = self.store.put_blob(png(8, 8), "image/png")
        u, _ = self.turn()
        self.store.update_item(self.sid, u["id"], patch={
            "attachments": [{"blob_id": ref["blob_id"], "name": "a.png"}]})
        for i in range(8):
            self.turn(tool=True)
        u, _ = self.turn()   # recent: its image is sent
        self.store.update_item(self.sid, u["id"], patch={"attachments": [{"blob_id": ref["blob_id"], "name": "b.png"}],
                                                       "hook_context": ["hook says " * 10]})
        self.fold()
        pinned = self.store.items(self.sid)[0]["id"]
        self.assertEqual(self.api.post_pin(self.human, {}, {}, self.sid, pinned)[0], 200)
        s = self.store.session(self.sid)
        tr = CX.Trace()
        traced = self.runner.build(s, tr)
        self.assertEqual(traced, self.msgs())   # tracing never changes the request
        flat = sum(map(CX.message_size, traced))
        claimed = sum(tr.sections.values())
        self.assertLessEqual(claimed, flat)
        # what nobody claimed is only framing: per-message overhead, joins, the odd placeholder
        self.assertLess(flat - claimed, (CX.MSG_OVERHEAD + 100) * len(traced))
        for k in CX.SECTIONS:
            self.assertEqual(tr.sections[k] > 0, k != "tools", (k, tr.sections))
        items = self.store.items(self.sid)
        _, raw = M.split(items)
        self.assertEqual(tr.sections["messages"],
                         sum(len(i["text"]) + (len(M.stamp(i)) if M.is_user(i) else 0) for i in raw if i["type"] == "message")
                         + sum(CX.call_size(c) for m in traced for c in m.get("tool_calls") or [])
                         + sum(CX.content_size(m["content"]) for m in M.pin_exchange(items[0], 1)))
        results = [m for m in traced if m["role"] == "tool"]
        self.assertEqual(tr.sections["tool_results"], sum(len(m["content"]) for m in results))
        self.assertEqual(tr.sections["base"] + tr.sections["house"] + tr.sections["project"] + 10,   # joins
                         CX.content_size(traced[0]["content"]))
        self.ctx()

    def test_totals_follow_the_provider(self):
        v = self.ctx()
        self.assertTrue(v["estimated"])       # nothing reported yet
        self.assertIsNone(v["cache"])
        self.assertEqual(v["limit"], 1_000_000)
        self.say("hello " * 100)
        self.settle()
        v = self.ctx()
        msgs, tools = self.model.calls[-1]
        real = (sum(map(CX.message_size, msgs)) + CX.tools_size(tools)) // 3
        self.assertEqual((v["used_tokens"], v["estimated"]), (real, False))
        self.assertEqual(v["used_tokens"], self.store.session(self.sid)["usage"]["context_tokens"])
        self.assertAlmostEqual(self.sec(v)["tools"], CX.tools_size(tools) / 3, delta=2)
        self.assertAlmostEqual(self.sec(v)["messages"], 200 + M.STAMP_CHARS / 3, delta=3)
        self.assertEqual(v["cache"], {"hit_rate": round((real // 2) / real, 4), "cached_tokens": real // 2,
                                      "prompt_tokens": real})
        calls = len(self.model.calls)
        self.api.patch_session(self.human, {"notes": "n" * 3000}, {}, self.sid)
        v2 = self.ctx()
        self.assertTrue(v2["estimated"])      # things changed since, and the total follows them
        self.assertAlmostEqual(v2["used_tokens"] - v["used_tokens"], 1000, delta=50)
        self.assertEqual(len(self.model.calls), calls)   # the GET never calls a model
        self.assertTrue(self.store.verify_chain()[0])

    def test_session_from_before_this_feature(self):
        for i in range(3):
            self.turn()
        self.store.record_usage({"session": self.sid, "turn": None, "kind": "turn", "model": "m", "connection": "p",
                                 "started": now(), "ended": now(), **U.normalize({"prompt_tokens": 777})})
        v = self.ctx()
        self.assertTrue(v["estimated"])      # 777 of how many chars isn't known
        self.assertIsNone(v["cache"])
        self.assertEqual(v["timeline"], [{"from_seq": 1, "to_seq": 6, "from_turn": 1, "to_turn": 3, "fidelity": "raw",
                                          "level": 0}])

    def test_fold_at_is_where_folding_starts(self):
        self.due_at(6000)   # (with less, the tool descriptions fill most of the budget, and too little is left to fold)
        while True:
            v = self.ctx()
            will = self.runner.folder.plan(self.sid) is not None
            self.assertEqual(v["fold_at_tokens"] <= v["used_tokens"], will, v)
            self.assertEqual((v["budget"], v["fold_at_tokens"], v["fold_to_tokens"]),
                             (self.runner.fold_budget, int(v["budget"] * .8), int(v["budget"] * .65)))
            if will:
                break
            self.turn(size=100)

    def test_get_does_not_wait_for_the_provider(self):
        self.runner.auto_models = {"provider": "p"}
        self.turn()
        self.ctx()
        self.assertEqual(self.model.list_calls, 1)     # never read before: read once
        self.runner._models_at = 1                     # long stale
        self.ctx()
        self.assertEqual(self.model.list_calls, 1)

    def test_hidden_stretch_is_reported(self):
        self.due_at(6000)
        for i in range(20):
            self.turn()
        kinds = [t["fidelity"] for t in self.ctx()["timeline"]]
        self.assertEqual(kinds, ["cut", "raw"])

    # ---- fold now
    def test_fold_now_below_the_threshold(self):
        for i in range(6):
            self.turn(tool=i == 4, out=900)
        self.assertIsNone(self.runner.folder.plan(self.sid))   # automatic folding has nothing to do
        before = self.ctx()
        seen = len(self.events())
        code, r = self.fold()
        self.assertEqual((code, r["folding"]), (202, True))
        after = self.ctx()
        self.assertLess(self.sec(after)["messages"], self.sec(before)["messages"])
        self.assertFalse(after["folding"])
        self.assertGreater(len(self.events()), seen + 1)
        flat = json.dumps(self.msgs())
        for i in (4, 5, 6):      # the last three turns are verbatim
            self.assertIn(f'ask {i}. {"u" * 300}', flat)
            self.assertIn(f'answer {i}. {"a" * 300}', flat)
        self.assertIn("OUT5", flat)
        self.assertNotIn("answer 1.", flat)
        tl = after["timeline"]
        self.assertEqual((tl[0]["fidelity"], tl[0]["from_turn"], tl[-1]["fidelity"], tl[-1]["from_turn"]), ("recall", 1, "raw", 4))
        self.assertEqual(tl[0]["recall_id"], after["recalls"][0]["id"])
        code, r = self.fold()
        self.assertEqual((code, r["reason"]), (409, "nothing_to_fold"))
        self.assertTrue(self.store.verify_chain()[0])

    def test_fold_now_reads_the_prompt_files_before_it_takes_the_lock(self):
        """Reading them may take as long as the worker does; every turn start and input waits for that lock."""
        for i in range(6):
            self.turn()
        read, real, list_models = [], self.runner.executor, self.model.list_models

        def free():
            got = []
            t = threading.Thread(target=lambda: got.append(self.runner.lock.acquire(timeout=.3)) or
                                 (got[0] and self.runner.lock.release()))
            t.start()
            t.join()
            return got[0]
        self.runner.executor = lambda *a: read.append(free()) or real(*a)
        self.runner.auto_models = {"provider": "p"}
        self.model.list_models = lambda: read.append(free()) or list_models()
        self.assertEqual(self.fold()[0], 202)
        self.assertGreater(len(read), 1)
        self.assertNotIn(False, read)

    def test_fold_now_runs_the_whole_pass_and_merges(self):
        for i in range(25):
            self.turn()
        self.assertEqual(self.fold()[0], 202)
        levels = [r["level"] for r in self.ctx()["recalls"]]
        self.assertGreater(max(levels), 1)
        self.assertEqual(self.ctx()["timeline"][-1]["from_turn"], 23)
        self.msgs()

    def test_fold_now_nothing_in_short_or_empty_session(self):
        self.assertEqual(self.fold()[0], 409)
        for i in range(3):
            self.turn(size=300, tool=True, out=800)
        self.assertEqual(self.fold()[1]["reason"], "nothing_to_fold")

    def real_sizes(self):
        for k, v in REAL.items():
            setattr(M, k, v)      # setUp's cleanups put them back too

    def limit(self, most):
        """A provider that refuses requests over `most` chars. Returns the list of every request's size."""
        good, sizes = self.model.stream, []
        self.model.model_info["m"] = {"limit": {"context": most // self.model.rate, "output": 8000}}

        def stream(model, messages, tools, session_id=None):
            sizes.append(sum(map(CX.message_size, messages)) + CX.tools_size(tools))
            if sizes[-1] > most:
                raise ProviderError("HTTP 400: prompt is too long")
            for ev, val in good(model, messages, tools, session_id):
                yield ev, val + " m" * 1100 if ev == "text" and val.startswith("I remember") else val
        self.model.stream = stream
        return sizes

    def test_long_backlog_never_outgrows_the_window(self):
        """Merging goes first: folding the whole backlog before any merge left 100 memories in every request."""
        self.real_sizes()
        sizes = self.limit(512_000)
        for i in range(420):
            self.turn(size=2000)
        self.assertEqual(self.fold()[0], 202)
        self.assertIsNone(self.ctx()["last_fold_error"])
        self.assertFalse(self.runner.folder.plan(self.sid, manual=True))      # the whole pass, however long
        self.say()
        self.settle()
        self.assertGreater(len(sizes), 100)
        self.assertLess(max(sizes), 400_000)
        self.assertGreater(max(r["level"] for r in self.ctx()["recalls"]), 2)

    def stuck(self):
        """A session as the old order left it: every stretch a level-1 recall, the request far over the window."""
        self.real_sizes()
        for i in range(90):
            first = self.turn(size=1400)[0]
            for _ in range(3):
                last = self.turn(size=1400)[1]
            self.assertTrue(self.runner.folder._store(self.sid, 1, first["seq"], last["seq"], 4 * i + 1, 4 * i + 4,
                                                      "I remember " + "m" * 2200, expect_first=first["seq"]))
        sizes = self.limit(512_000)
        s = self.store.session(self.sid)
        self.assertGreater(self.runner.unrailed(s, M.live(self.store.items(self.sid))), self.runner.context_limit("m"))
        return sizes

    def test_stuck_session_gets_out_by_fold_now(self):
        sizes = self.stuck()
        self.assertEqual(self.fold()[0], 202)
        self.say()
        self.settle()
        self.assertLess(max(sizes), 400_000)
        self.assertEqual([i["text"] for i in self.store.items(self.sid) if i["type"] == "message"][-1], "ok")

    def test_stuck_session_gets_out_by_itself(self):
        sizes = self.stuck()
        self.say()      # the first request fits already: the oldest memories are left out of it
        self.settle()
        self.assertEqual([i["text"] for i in self.store.items(self.sid) if i["type"] == "message"][-1], "ok")
        self.assertLess(max(sizes), 512_000)
        self.assertLess(self.ctx()["used_tokens"], self.ctx()["fold_to_tokens"])
        self.assertGreater(max(r["level"] for r in self.ctx()["recalls"]), 1)

    def test_fold_now_resumes_after_a_rate_limit(self):
        self.runner.jobs.interval = 0.02
        for i in range(14):
            self.turn()
        good = self.model.stream

        def limited(model, messages, tools, session_id=None):
            if tools:
                raise RateLimited(4)      # time enough to look before it goes on, on a busy machine, too
            yield from good(model, messages, tools, session_id)
        self.model.stream = limited
        with self.folding():
            self.say("in the middle")
            t0 = time.time()
            while self.runner.busy(self.sid):
                self.assertLess(time.time() - t0, 5)
                time.sleep(0.01)
        self.assertEqual(len(self.recalls()), 1)
        self.assertEqual(self.store.session(self.sid)["state"], "rate_limited")
        t0 = time.time()
        while self.runner.folder.manual or self.sid in self.runner.folder.busy:     # nobody writes anything
            self.assertLess(time.time() - t0, 15)
            time.sleep(0.02)
        self.assertIsNone(self.runner.folder.plan(self.sid, manual=True))

    def test_old_images_are_work_for_fold_now(self):
        M.NOW_MIN_CHARS = 10**9
        ref = self.store.put_blob(png(8, 8), "image/png")
        u, _ = self.turn()
        self.store.update_item(self.sid, u["id"], patch={"attachments": [{"blob_id": ref["blob_id"], "name": "a.png"}]})
        for i in range(3):
            self.turn()
        self.assertIn("image_url", json.dumps(self.msgs()))
        self.assertEqual(self.fold(), (202, {"folding": False, "set_aside": 1}))
        self.assertNotIn("image_url", json.dumps(self.msgs()))
        self.assertEqual(self.fold()[1]["reason"], "nothing_to_fold")

    def test_pinned_request_is_not_repeated(self):
        """Raw history starting mid-turn restates the request, unless that is in the same request as a pin."""
        self.n += 1
        t = self.store.create_turn({"id": new_id("trn"), "session": self.sid, "actor": self.human["id"],
                                    "client_id": "long", "started": now(), "ended": now()})
        u = self.store.add_item(self.sid, t["id"], self.human["id"], "message", {"role": "user", "text": "THE JOB " * 40})
        for i in range(40):
            self.store.add_item(self.sid, t["id"], self.agent["id"], "message", {"role": "assistant", "text": f"s{i} " + "a" * 300})
        self.assertEqual(self.api.post_pin(self.human, {}, {}, self.sid, u["id"])[0], 200)
        self.due_at(5000)
        while self.runner.folder.fold_once(self.sid):
            pass
        later = [c[0] for c in self.model.calls if "continuing user turn" in json.dumps(c[0])]
        self.assertTrue(later)
        for msgs in later + [self.msgs()]:      # fold calls and the real request
            self.assertEqual(json.dumps(msgs).count(u["text"].strip()), 1)
            self.assertIn("the pinned message from user turn 1, above", json.dumps(msgs))
        self.api.delete_pin(self.human, {}, {}, self.sid, u["id"])
        self.assertIn("This is the user's message from its start, repeated", json.dumps(self.msgs()))
        # pinned, but the request it's in doesn't hold the pin: restated
        items = M.live(self.store.items(self.sid))
        items[0]["pinned"] = {"by": "x"}
        self.assertIn("THE JOB", M.continuing(items, items[5], M.turn_numbers(items), [])["content"])

    def test_fold_now_vs_turn_start(self):
        for i in range(12):
            self.turn()
        with self.folding():
            self.assertTrue(self.ctx()["folding"])
            self.assertEqual(self.api.post_fold(self.human, {}, {}, self.sid)[1]["reason"], "folding")
            self.say("in the middle")      # a message doesn't wait for the fold
            t0 = time.time()
            while self.runner.busy(self.sid):
                self.assertLess(time.time() - t0, 5)
                time.sleep(0.01)
        self.settle()
        # the interrupted pass carried on after the turn, and the memories tile without overlap
        self.assertIsNone(self.runner.folder.plan(self.sid, manual=True))
        self.assertNotIn(self.sid, self.runner.folder.manual)
        tl = self.ctx()["timeline"]
        for a, b in zip(tl, tl[1:]):
            self.assertLess(a["to_seq"], b["from_seq"])
        self.assertIn("in the middle", json.dumps(self.msgs()))

    def test_recall_made_during_a_turn_waits_for_the_next(self):
        for i in range(12):
            self.turn()
        turn = None
        with self.folding():
            t = self.store.create_turn({"id": new_id("trn"), "session": self.sid, "actor": self.human["id"],
                                        "client_id": "live", "started": now(), "ended": None})
            self.store.add_item(self.sid, t["id"], self.human["id"], "message", {"role": "user", "text": "live one"})
            with self.runner.lock:
                self.runner.active[self.sid], self.runner.active_turn[self.sid] = threading.Event(), t["id"]
            before = self.msgs()
            self.assertEqual(self.api.post_fold(self.human, {}, {}, self.sid)[1]["reason"], "running")
            self.model.gate.set()
            t0 = time.time()
            while self.sid in self.runner.folder.busy:
                self.assertLess(time.time() - t0, 5)
                time.sleep(0.01)
            self.assertEqual(len(self.recalls()), 1)      # stopped after the unit it was in
            self.assertEqual(self.msgs(), before)         # the running turn's prefix didn't move
            with self.runner.lock:
                turn = self.runner.active.pop(self.sid)
                self.runner.active_turn.pop(self.sid)
        self.assertIsNotNone(turn)
        self.assertEqual(self.msgs(), before)     # nor between units: the prefix moves once, when the pass is over
        self.assertEqual([(r["active"], r["pending"]) for r in self.ctx()["recalls"]], [(False, True)])
        self.runner.folder.kick(self.sid)         # as the end of a turn does
        self.settle()
        self.assertNotEqual(self.msgs(), before)
        self.assertEqual({r["pending"] for r in self.ctx()["recalls"]}, {False})

    def test_fold_now_refused_when_rate_limited(self):
        for i in range(8):
            self.turn()
        self.store.update_session(self.sid, {"state": "rate_limited", "backoff_until": "2999-01-01T00:00:00Z"})
        code, r = self.fold()
        self.assertEqual((code, r["reason"]), (409, "rate_limited"))
        self.store.update_session(self.sid, {"backoff_until": "2001-01-01T00:00:00Z"})
        self.assertEqual(self.fold()[0], 202)

    def test_failed_fold_is_over_and_reported(self):
        for i in range(8):
            self.turn()
        good = self.model.stream
        before = self.store.session(self.sid)["updated"]

        def bad(*a, **k):
            raise ProviderError("HTTP 400: {secret body}")
            yield
        self.model.stream = bad
        self.assertEqual(self.fold()[0], 202)
        self.assertTrue(self.events("memory.error"))
        self.assertEqual(self.ctx()["last_fold_error"], "the provider answered with an error (HTTP 400)")
        self.assertEqual(self.store.session(self.sid)["updated"], before)
        self.assertFalse(self.ctx()["folding"])
        self.model.stream = good
        self.assertEqual(self.fold()[0], 202)
        self.assertTrue(self.recalls())
        self.assertIsNone(self.ctx()["last_fold_error"])
        self.assertTrue(all(e == {"session_id": self.sid} for e in self.events()))

    def test_items_upto(self):
        for i in range(6):
            self.turn()
        self.fold()
        r = self.ctx()["recalls"][0]
        get = lambda me, **q: self.api.get_items(me, {}, {k: [str(v)] for k, v in q.items()}, self.sid)   # noqa: E731
        code, out = get(self.human, after=r["from_seq"] - 1, upto=r["to_seq"])
        self.assertEqual((code, [i["seq"] for i in out["items"]]), (200, list(range(r["from_seq"], r["to_seq"] + 1))))
        self.assertEqual(get(self.other, upto=3)[0], 404)

    # ---- pins
    def test_pinned_message_stays_in_its_place(self):
        M.PIN_MAX_CHARS = 4000
        pairs = [self.turn() for i in range(25)]
        for it in (pairs[1][0], pairs[1][1], pairs[12][1]):    # before folding
            self.assertEqual(self.api.post_pin(self.human, {}, {}, self.sid, it["id"])[0], 200)
        self.fold()
        late = pairs[6][1]                                     # already folded: comes back verbatim
        self.assertNotIn(late["text"], json.dumps(self.msgs()))
        self.assertEqual(self.api.post_pin(self.human, {}, {}, self.sid, late["id"])[0], 200)
        sel = [r for r in self.ctx()["recalls"] if r["active"]]
        self.assertTrue(any(r["level"] >= 2 and r["from_seq"] <= late["seq"] <= r["to_seq"] for r in sel), sel)
        msgs = self.msgs()
        where = []
        for it, role in ((pairs[1][0], "user"), (pairs[1][1], "assistant"), (late, "assistant"), (pairs[12][1], "assistant")):
            hits = [i for i, m in enumerate(msgs) if it["text"] in str(m["content"])]
            self.assertEqual(len(hits), 1, "sent once, not repeated in the user-words list")
            self.assertEqual(msgs[hits[0]]["role"], role)
            where.append(hits[0])
        self.assertEqual(where, sorted(where))
        self.assertIn("user turn 2", msgs[where[0]]["content"])
        self.assertIn("user turn 7", msgs[where[2] - 1]["content"])
        for r in sel:     # each pin comes after the recall that covers it and before the next one
            at = next(i for i, m in enumerate(msgs) if m["content"] == r["text"])
            for it, w in zip((pairs[1][0], pairs[1][1], late, pairs[12][1]), where):
                if it["seq"] > r["to_seq"]:
                    self.assertGreater(w, at)
                elif it["seq"] < r["from_seq"]:
                    self.assertLess(w, at)
        v = self.ctx()
        self.assertEqual([p["turn"] for p in v["pins"]], [2, 2, 7, 13])
        self.assertEqual(self.msgs(), msgs)      # nothing drifts between requests
        prompts = [c[0][-1]["content"] for c in self.model.calls]
        self.assertTrue(any("what the user wrote in turn 2; what you wrote in turn 2" in p for p in prompts))
        self.assertEqual(self.api.delete_pin(self.human, {}, {}, self.sid, late["id"])[1], {"item_id": late["id"], "pinned": False})
        self.assertNotIn(late["text"], json.dumps(self.msgs()))

    def test_pin_limits_and_kinds(self):
        u, a = self.turn(size=1500, tool=True)
        big, _ = self.turn(size=1500)
        pin = lambda i, sid=self.sid: self.api.post_pin(self.human, {}, {}, sid, i)   # noqa: E731
        self.assertEqual(pin(u["id"])[0], 200)
        self.assertEqual(pin(u["id"])[0], 200)          # again: no change, not counted twice
        code, r = pin(big["id"])
        self.assertEqual((code, r["reason"], r["limit_chars"]), (413, "pins_full", 2000))
        for it in self.store.items(self.sid):
            if it["type"] in ("tool_call", "tool_result"):
                self.assertEqual(pin(it["id"])[0], 400)
        self.assertEqual(pin("itm_nope")[0], 404)
        self.assertEqual(pin(u["id"], self.session())[0], 404)      # an item of another session
        queued = self.store.add_item(self.sid, u["turn"], self.human["id"], "message", {"role": "user", "text": "q", "queued": True})
        self.assertEqual(pin(queued["id"])[0], 409)
        self.runner.active_turn[self.sid] = a["turn"]
        self.assertEqual(pin(a["id"])[1]["reason"], "running")
        self.runner.active_turn.clear()

    def test_rail_holds_with_pins(self):
        self.due_at(9000)
        first = [self.turn(size=600)[1] for i in range(2)]
        for it in first:
            self.assertEqual(self.api.post_pin(self.human, {}, {}, self.sid, it["id"])[0], 200)
        for i in range(30):
            self.turn(tool=True, out=800)
            msgs = self.msgs()
            self.assertLessEqual(self.tokens(msgs), self.runner.fold_budget)
            for it in first:
                self.assertEqual(json.dumps(msgs).count(it["text"]), 1)

    # ---- edited recalls
    def edit(self, r, text, sha=None, me=None):
        return self.api.patch_recall(me or self.human, {"text": text, "base_sha": sha or CX.sha(r["text"])}, {}, self.sid, r["id"])

    def test_edit_then_merge(self):
        for i in range(6):
            self.turn()
        self.fold()
        r = self.ctx()["recalls"][0]
        self.assertEqual(r["sha"], CX.sha(r["text"]))
        code, c = self.edit(r, "x", sha="0" * 64)
        self.assertEqual((code, c["reason"], c["current"], c["current_sha"]),
                         (409, "conflict", {"text": r["text"], "sha": r["sha"]}, r["sha"]))
        self.assertEqual(self.edit(r, "  ")[0], 400)
        self.assertEqual(self.api.patch_recall(self.human, {"base_sha": r["sha"]}, {}, self.sid, r["id"])[0], 400)
        code, out = self.edit(r, "The door code is 4417.")
        self.assertEqual(code, 200, out)
        e = out["recall"]["edited"]
        self.assertEqual((e["by"], e["handle"], e["original_text"]), (self.human["id"], "sylvia", r["text"]))
        msgs = self.msgs()
        at = next(i for i, m in enumerate(msgs) if m["content"] == "The door code is 4417.")
        self.assertIn("sylvia edited this memory", msgs[at - 1]["content"])
        # a second edit keeps the first original; null brings it back
        self.assertEqual(self.edit(out["recall"], "v3")[1]["recall"]["edited"]["original_text"], r["text"])
        back = self.edit({**r, "text": "v3"}, None)[1]["recall"]
        self.assertEqual((back["text"], back["edited"]), (r["text"], None))
        self.assertNotIn("edited this memory", json.dumps(self.msgs()))
        self.edit(r, "The door code is 4417.")
        # merging: the prompt carries the edit, its mark and what to do with it; the result stays marked
        n = len(self.model.calls)
        for i in range(12):
            self.turn()
        self.fold()
        merges = [c[0] for c in self.model.calls[n:] if "Merge them into one memory" in c[0][-1]["content"]]
        with_edit = [m for m in merges if "The door code is 4417." in json.dumps(m)]
        self.assertTrue(with_edit)
        self.assertIn("sylvia edited this memory", json.dumps(with_edit[0]))
        self.assertIn("edited by sylvia", with_edit[0][-1]["content"])
        every = self.ctx()["recalls"]
        self.assertEqual({x["id"] for x in every}, {x["id"] for x in self.recalls()})    # merged ones stay listed
        self.assertEqual([x["id"] for x in every if x["active"]], [x["id"] for x in M.select(self.recalls())])
        self.assertFalse(next(x for x in every if x["id"] == r["id"])["active"])
        top = next(x for x in every if x["active"])
        self.assertGreaterEqual(top["level"], 2)
        self.assertEqual([(x["handle"], x["recall_id"]) for x in top["edits"]], [("sylvia", r["id"])])
        self.assertIn("memories that sylvia had edited", json.dumps(self.msgs()))
        self.assertEqual(self.edit({**r, "text": "The door code is 4417."}, "late")[1]["reason"], "merged")
        self.assertEqual(self.store.item(self.sid, r["id"])["edited"]["original_text"], r["text"])
        self.assertTrue(self.store.verify_chain()[0])

    def test_every_editor_stays_on_record(self):
        for i in range(6):
            self.turn()
        self.fold()
        mo, _ = self.store.add_participant("mo", "human", "Mo")
        r = self.ctx()["recalls"][0]
        one = self.edit(r, "A wrote this")[1]["recall"]
        two = self.edit(one, "A wrote this.", me=mo)[1]["recall"]
        self.assertEqual((two["edited"]["handle"], [e["handle"] for e in two["edits"]]), ("mo", ["sylvia"]))
        self.assertEqual(two["edited"]["original_text"], r["text"])
        self.assertIn("sylvia, mo edited this memory", json.dumps(self.msgs()))
        three = self.edit(two, "A again")[1]["recall"]      # each person once, with their latest
        self.assertEqual((three["edited"]["handle"], [e["handle"] for e in three["edits"]]), ("sylvia", ["mo"]))
        for i in range(12):
            self.turn()
        self.fold()
        self.assertEqual([e["handle"] for e in next(x for x in self.ctx()["recalls"] if x["active"])["edits"]], ["mo", "sylvia"])
        self.assertIn("merged from memories that mo, sylvia had edited", json.dumps(self.msgs()))
        self.assertIn("edited by mo, sylvia", json.dumps([c[0][-1] for c in self.model.calls]))

    def test_the_model_is_told_what_an_editor_changed(self):
        """A real model called a line that a person had added its own, when told only that the memory was edited."""
        def said(old, new):
            return M.changes({"text": new, "edited": {"original_text": old}})
        self.assertEqual(said("I ran it.", "I ran it. The box is numbat."), 'They added "The box is numbat.".')
        self.assertEqual(said("port 80 is used", "port 81 is used"), 'They changed "80" to "81".')
        self.assertEqual(said("a bad idea", "a idea"), 'They removed "bad".')
        self.assertEqual(said("a b", "a\n\nb"), "They changed only its spacing.")
        self.assertEqual(said("x " * 900, "y " * 900), "They rewrote much of it.")
        r = {"id": "itm_1", "from_turn": 1, "to_turn": 2, "text": "I ran it. The box is numbat.",
             "edited": {"original_text": "I ran it.", "by": "ptc_1", "handle": "sylvia", "at": "2026-12-15T10:00:00Z"}}
        self.assertIn('sylvia edited this memory, last on 2026-12-15. They added "The box is numbat."', M.exchange(r)[0]["content"])

    def test_restoring_the_original_clears_its_editors(self):
        for i in range(6):
            self.turn()
        self.fold()
        mo, _ = self.store.add_participant("mo", "human", "Mo")
        r = self.ctx()["recalls"][0]
        b = self.edit(self.edit(r, "one")[1]["recall"], "two", me=mo)[1]["recall"]
        back = self.edit(b, None)[1]["recall"]
        self.assertEqual((back["text"], back["edited"], back["edits"]), (r["text"], None, []))
        self.assertNotIn("edited this memory", json.dumps(self.msgs()))

    def test_recall_length_limit(self):
        for i in range(6):
            self.turn()
        self.fold()
        r = self.ctx()["recalls"][0]
        self.assertEqual(self.edit(r, "x" * 8001)[1]["reason"], "too_long")
        self.store.update_item(self.sid, r["id"], patch={"text": "y" * 9000})      # longer already
        self.assertEqual(self.edit({**r, "text": "y" * 9000}, "x" * 9001)[0], 400)
        self.assertEqual(self.edit({**r, "text": "y" * 9000}, "x" * 9000)[0], 200)

    def test_no_edit_while_folding(self):
        for i in range(8):
            self.turn()
        self.fold()
        r = self.ctx()["recalls"][0]
        for i in range(8):
            self.turn()
        with self.folding():
            self.assertEqual(self.edit(r, "new")[1]["reason"], "folding")
        self.assertNotIn("new", [x["text"] for x in self.recalls()])
        self.assertEqual(self.edit({"id": self.store.items(self.sid)[0]["id"], "text": "x"}, "y")[0], 404)

    # ---- set-aside outputs
    def test_restore_until_the_next_fold(self):
        spill = os.path.join(self.tmp, "spill.txt")
        with open(spill, "w") as f:
            f.write("x")
        for i in range(8):
            self.turn(tool=True, spill=spill)
        self.assertEqual(self.ctx()["elided"], [])      # nothing is set aside by itself
        M.NOW_MIN_CHARS = 10**9      # setting aside alone, so the outputs aren't folded away
        self.store.update_memory(self.sid, {"elide_to": 4})
        v = self.ctx()
        self.assertEqual([e["call_id"] for e in v["elided"]], [f"functions.bash:{i}" for i in (1, 2, 3, 4)])
        e = v["elided"][0]
        self.assertEqual(self.store.items(self.sid)[e.pop("seq") - 1]["text"][:5], "OUT1 ")
        self.assertAlmostEqual(e.pop("tokens") + e.pop("saved_tokens"), 1505 / 3, delta=2)
        self.assertEqual(e, {"call_id": "functions.bash:1", "tool": "bash", "summary": "sum 1", "bytes": 1500,
                                          "path": spill, "restored": False})
        restore = lambda c: self.api.post_restore(self.human, {}, {}, self.sid, c)   # noqa: E731
        code, r = restore("functions.bash%3A2")
        self.assertEqual((code, r["path"], r["path_missing"]), (200, spill, False))
        msgs = self.msgs()
        self.assertIn("OUT2 " + "o" * 1500, json.dumps(msgs))
        self.assertNotIn("OUT1 ", json.dumps(msgs))
        self.assertEqual([e["restored"] for e in self.ctx()["elided"]], [False, True, False, False])
        e = self.ctx()["elided"][1]
        self.assertEqual((e["saved_tokens"], e["tokens"]), (0, round(1505 / 3)))
        for _ in range(2):      # undo, and again
            self.assertEqual(self.api.delete_restore(self.human, {}, {}, self.sid, "functions.bash%3A2"),
                             (200, {"call_id": "functions.bash:2", "restored": False}))
        self.assertNotIn("OUT2 ", json.dumps(self.msgs()))
        self.assertEqual(self.api.delete_restore(self.human, {}, {}, self.sid, "nope")[0], 404)
        self.assertEqual(restore("functions.bash:2")[0], 200)
        self.assertEqual(restore("functions.bash:7")[1]["reason"], "not_set_aside")
        self.assertEqual(restore("nope")[0], 404)
        # the file is gone: the text still comes back, and nothing points at the file any more
        os.unlink(spill)
        self.assertEqual(restore("functions.bash:1")[1], {"call_id": "functions.bash:1", "restored": True, "path": None, "path_missing": True,
                                             "truncated": False})
        self.assertIsNone(self.ctx()["elided"][0]["path"])
        self.assertIn("OUT1 ", json.dumps(self.msgs()))
        code, r = self.fold()
        self.assertEqual((code, r), (202, {"folding": False, "set_aside": 3}))      # 1, 2 and turn 5's
        v = self.ctx()
        self.assertEqual([e["restored"] for e in v["elided"]], [False] * 5)
        one = next(m for m in self.msgs() if m.get("tool_call_id") == "functions.bash:1")["content"]
        self.assertIn("older output elided", one)
        self.assertNotIn(spill, one)
        M.NOW_MIN_CHARS = 250
        self.assertEqual(self.fold()[0], 202)
        self.assertEqual(restore("functions.bash:1")[1]["reason"], "folded")

    def test_restore_refused_without_room(self):
        for i in range(8):
            self.turn(size=10, tool=True, out=3000)
        self.store.update_memory(self.sid, {"elide_to": 4})
        used = self.ctx()["used_tokens"]
        self.runner.fold_budget = used + 500
        self.assertEqual(self.api.post_restore(self.human, {}, {}, self.sid, "functions.bash:4")[1]["reason"], "no_room")
        self.assertFalse(any(i.get("restored") for i in self.store.items(self.sid)))
        self.runner.fold_budget = used + 1100
        self.assertEqual(self.api.post_restore(self.human, {}, {}, self.sid, "functions.bash:4")[0], 200)

    # ---- stable prefix, auth, unusable sessions
    def test_controls_leave_a_stable_prefix(self):
        pairs = [self.turn(tool=True) for i in range(9)]
        self.fold()
        for i in range(2):
            self.turn(tool=True)
        self.api.post_pin(self.human, {}, {}, self.sid, pairs[2][1]["id"])
        self.edit(self.ctx()["recalls"][0], "edited")
        prev = self.msgs()
        self.turn(tool=True)
        cur = self.msgs()
        self.assertEqual(cur[:len(prev)], prev)

    def test_who_may_do_what(self):
        u, _ = self.turn()
        writes = [lambda me, sid: self.api.post_fold(me, {}, {}, sid),
                  lambda me, sid: self.api.patch_recall(me, {"text": "x"}, {}, sid, "itm_x"),
                  lambda me, sid: self.api.post_pin(me, {}, {}, sid, u["id"]),
                  lambda me, sid: self.api.delete_pin(me, {}, {}, sid, u["id"]),
                  lambda me, sid: self.api.post_restore(me, {}, {}, sid, "k"),
                  lambda me, sid: self.api.delete_restore(me, {}, {}, sid, "k")]
        self.assertEqual(self.api.get_context(self.other, {}, {}, self.sid)[0], 404)
        self.store.update_session(self.sid, {"participants": [self.human["id"], self.other["id"]]})
        self.ctx(me=self.other)
        gone = {"kind": "sandbox", "workspace": "overlay", "path": "/nonexistent", "source": self.work}
        for me, sid, want in ((self.other, self.sid, 403), (self.other, self.session(), 404),
                              (self.human, self.session(state="ended"), 409),
                              (self.human, self.session(placement=gone, workspace_status={"state": "discarded"}), 409),
                              (self.human, self.session(placement=gone, workspace_status={"state": "clean"}), 503)):
            for w in writes:
                self.assertEqual(w(me, sid)[0], want)
            if me is self.human:
                self.ctx(sid)      # still readable
        self.assertEqual(self.model.calls, [])

    def test_over_http(self):
        from urllib.request import Request, urlopen
        from urllib.error import HTTPError
        pairs = [self.turn(tool=True) for i in range(8)]
        self.store.update_memory(self.sid, {"elide_to": 4})
        _, key = self.store.add_participant("w", "human", "W")
        httpd = serve(self.store, self.runner, [], "127.0.0.1", 0)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

        def req(method, path, body=None):
            r = Request(f"http://127.0.0.1:{httpd.server_address[1]}/api/sessions/{self.sid}/{path}", method=method,
                        data=json.dumps(body).encode() if body else None,
                        headers={"Authorization": f"Bearer {key}", "X-Ligand": "1"})
            try:
                with urlopen(r, timeout=10) as resp:
                    return resp.status, json.load(resp)
            except HTTPError as e:
                with e:
                    return e.code, json.load(e)
        self.assertTrue(req("POST", "elided/functions.bash%3A1/restore")[1]["restored"])
        self.assertFalse(req("DELETE", "elided/functions.bash%3A1/restore")[1]["restored"])
        self.assertTrue(req("POST", f"pins/{pairs[0][0]['id']}")[1]["pinned"])
        self.assertFalse(req("DELETE", f"pins/{pairs[0][0]['id']}")[1]["pinned"])
        self.assertEqual(req("POST", "fold")[0], 202)
        self.settle()
        r = next(x for x in req("GET", "context")[1]["recalls"] if x["active"])
        self.assertEqual(req("PATCH", f"recalls/{r['id']}", {"text": "t", "base_sha": r["sha"]})[0], 200)
        self.assertEqual(len(req("GET", "items?after=1&upto=3")[1]["items"]), 2)


if __name__ == "__main__":
    unittest.main()
