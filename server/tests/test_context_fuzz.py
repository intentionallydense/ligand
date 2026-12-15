"""Random sequences of turns, folds and Context controls, with invariants on every request that gets built.

FUZZ_N seeds from FUZZ_FROM (default 2 from 0); FUZZ_OPS weighs the operations by letter (see ops()); FUZZ_KEEP and
FUZZ_ROOM set the size limits (chars of conversation in the budget; by default odd seeds have roomier ones);
FUZZ_STATS=1 prints what was covered. E.g. FUZZ_N=100 python -m unittest tests.test_context_fuzz
"""
import collections
import faulthandler
import json
import os
import random
import sys
import threading
import time
import traceback
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import context as CX  # noqa: E402
from ligand import memory as M  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.provider import ProviderError, RateLimited  # noqa: E402
from ligand.server import Api  # noqa: E402
from ligand.store import new_id, now  # noqa: E402
from tests import test_context as TC  # noqa: E402
from tests.test_images import png  # noqa: E402

FROM = int(os.environ.get("FUZZ_FROM", 0))
SEEDS = range(FROM, FROM + int(os.environ.get("FUZZ_N", 2)))
STATS = collections.Counter()
LEVELS = 5      # of memories; more than these short histories reach
OPS = os.environ.get("FUZZ_OPS", "TTTTTTTTTTYYAFFPPPPUEERRRXSMMBZ")


class Fuzz(TC.Context):
    SMALL = {**TC.Context.SMALL, "PIN_MAX_CHARS": 3000, "LEDGER_PER_RECALL": 600, "LEDGER_ITEM": 300}

    def mark(self):
        """A text prefix no other item has, so each can be found in a request."""
        self.k += 1
        return f"<{self.k}>"

    def big_turn(self, R):
        st, sid, ag = self.store, self.sid, self.agent["id"]
        self.n += 1
        t = st.create_turn({"id": new_id("trn"), "session": sid, "actor": self.human["id"], "client_id": f"t{self.n}",
                            "started": now(), "ended": None})
        att = [{"blob_id": self.blob, "name": f"i{self.n}.png"}] if R.random() < .15 else []
        st.add_item(sid, t["id"], self.human["id"], "message", {"role": "user", "attachments": att,
                    "text": self.mark() + "u" * R.choice([5, 200, 900]),
                    **({"hook_context": ["hc"]} if R.random() < .1 else {})})
        for step in range(R.choice([0, 0, 1, 1, 2, 6])):
            if R.random() < .5:
                st.add_item(sid, t["id"], ag, "message", {"role": "assistant", "text": self.mark() + "a" * R.choice([3, 300])})
            ids = []
            for c in range(R.choice([1, 1, 2, 3])):
                self.k += 1
                ids.append(f"functions.bash:{self.k}")
                st.add_item(sid, t["id"], ag, "tool_call", {"call_id": ids[-1], "tool": "bash", "args": {}})
            for c in ids:
                if R.random() < .08:
                    continue    # interrupted
                a = {"attachments": [{"blob_id": self.blob, "name": f"v{c}.png"}]} if R.random() < .1 else {}
                st.add_item(sid, t["id"], ag, "tool_result", {"call_id": c, "ok": True, "summary": "s",
                            "text": self.mark() + "o" * R.choice([10, 1100, 2500]), **a})
                if R.random() < .05:
                    st.add_item(sid, t["id"], self.human["id"], "message",
                                {"role": "user", "text": self.mark() + "steer", "steered": True})
        r = R.random()
        if r < .8:
            st.add_item(sid, t["id"], ag, "message", {"role": "assistant", "text": self.mark() + "a" * R.choice([5, 200, 900])})
        if r > .9:
            st.add_item(sid, t["id"], ag, "notice", {"kind": "job", "text": self.mark() + " job done"})
        st.end_turn(t["id"])

    def settle(self):
        calm, t0 = 0, time.time()
        while calm < (6 if self.real else 1):
            self.assertLess(time.time() - t0, 20)
            f = self.runner.folder
            calm = 0 if self.runner.busy(self.sid) or self.sid in f.busy or f.parked() else calm + 1
            if calm == 0 or self.real:
                time.sleep(.02)

    def check(self):
        sid, s = self.sid, self.store.session(self.sid)
        seq = self.store.last_seq
        v = self.ctx()
        self.assertEqual(seq, self.store.last_seq, "GET wrote something")
        tr = CX.Trace()
        msgs = self.runner.build(s, tr)
        self.assertEqual(msgs, self.msgs())      # alternation, tool pairing
        flat = [m["content"] if isinstance(m["content"], str) else " ".join(p.get("text", "") for p in m["content"] or [])
                for m in msgs]
        items = M.live(self.store.items(sid))
        _, rail, mem = self.runner._fitted(s)
        self.unforced(s, items, v, rail, mem)
        n = collections.Counter()
        for t in v["timeline"]:
            for it in items:
                if it["type"] != "recall" and t["from_seq"] <= it["seq"] <= t["to_seq"]:
                    n[it["id"]] += 1
        for t in v["timeline"]:
            STATS[t["fidelity"] + str(t["level"])] += 1
        STATS["lead"] += any("continuing user turn" in f for f in flat)
        STATS["checks"] += 1
        STATS["pins"] += len(v["pins"])
        STATS["restored"] += sum(e["restored"] for e in v["elided"])
        STATS["edited"] += sum(bool(r["edited"] or r["edits"]) for r in v["recalls"] if r["active"])
        raw = next((t for t in v["timeline"] if t["fidelity"] == "raw"), None)
        for it in items:
            if it["type"] == "recall":
                continue
            self.assertEqual(n[it["id"]], 1, it)
            mark = (it.get("text") or "").split(">")[0] + ">"
            if it["type"] not in ("message", "tool_result", "notice") or not mark.startswith("<"):
                continue
            if rail.get("cap") and len(it["text"]) > rail["cap"]:
                STATS["shortened"] += 1
                continue
            hits = sum(f.count(it["text"]) for f in flat)
            if raw and raw["from_seq"] <= it["seq"]:
                if it["type"] == "tool_result":
                    el = next((e for e in v["elided"] if e["call_id"] == it["call_id"]), None)
                    self.assertEqual(hits, 0 if el and not el["restored"] and len(it["text"]) > 1024 else 1, (it, el))
                else:
                    self.assertGreaterEqual(hits, 1, it)
            if it.get("pinned"):
                said = sum(f.count(it["text"]) for f, m in zip(flat, msgs) if m["role"] != "tool")   # session_recall quotes
                self.assertEqual(said, 1, it)     # there, and only once
        flatsum = sum(map(CX.message_size, msgs))
        self.assertLessEqual(sum(tr.sections.values()), flatsum + 2)
        for e in v["elided"]:
            self.assertGreaterEqual(e["tokens"], 0)
        self.assertLess(flatsum - sum(tr.sections.values()), 300 * len(msgs))
        for level, many in collections.Counter(r["level"] for r, _ in tr.recalls).items():
            self.assertLessEqual(many, M.FANOUT + M.KEEP_FINE, f"level {level}")
        self.bounded(msgs, self.runner.tool_schemas())

    def unforced(self, s, items, v, rail, mem):
        """Nothing is condensed except by a person, by a pass (opened at fold_at_tokens) or for the rail."""
        lim, was = self.runner.limits(s), mem.get("rail") or {}
        self.assertLessEqual(v["used_tokens"], lim.rail + 2, (rail, v["timeline"]))
        if was.get("budget") != lim.budget and not mem.get("pass") and self.runner.unrailed(s, items) <= lim.rail:
            STATS["unforced"] += 1
            self.assertEqual(rail, {})
            self.assertNotIn("cut", [t["fidelity"] for t in v["timeline"]])
            tn = M.turn_numbers(items)
            self.assertTrue(all(tn[e["seq"]] <= (mem.get("elide_to") or 0) for e in v["elided"]))
        for k in rail:
            STATS["rail " + k] += 1
        STATS["staged"] += any(r["pending"] for r in v["recalls"])

    def bounded(self, msgs, tools, **kw):
        """No request, a fold's included, is over the rail that holds when it's made."""
        size = (sum(map(CX.message_size, msgs)) + CX.tools_size(tools)) // self.model.rate
        rail = self.runner.limits({**self.store.session(self.sid), **kw}).rail
        self.fullest = max(self.fullest, size / rail)
        if size > rail + 2:
            self.oversize.append((size, rail, "turn" if tools else "fold"))
        self.assertEqual(self.oversize, [])

    def ops(self, R):
        """One operation: T turn, A automatic folding, F Fold now, P/U pin/unpin, E edit a memory, R restore an output or
        undo it, S notes, M model (`small` has a smaller window), B sandbox notice, X server restart, Y a real turn, Z folds
        start or stop failing."""
        items = self.store.items(self.sid)
        op = R.choice(OPS)
        if op == "T":
            self.big_turn(R)
        elif op == "A":
            self.runner.folder.kick(self.sid)
        elif op == "F":
            self.api.post_fold(self.human, {}, {}, self.sid)
        elif op in "PU":
            ms = [i for i in items if i["type"] == "message"]
            if ms:
                (self.api.post_pin if op == "P" else self.api.delete_pin)(self.human, {}, {}, self.sid, R.choice(ms)["id"])
        elif op == "E":
            rs = [i for i in items if i["type"] == "recall"]
            if rs:
                r = R.choice(rs)
                self.edit(r, R.choice([None, "edit" * R.choice([1, 50])]))
        elif op == "R":
            cs = [i["call_id"] for i in items if i["type"] == "tool_result"]
            if cs:
                f = R.choice([self.api.post_restore, self.api.post_restore, self.api.delete_restore])
                f(self.human, {}, {}, self.sid, R.choice(cs))
        elif op == "S":
            self.store.update_session(self.sid, {"notes": R.choice(["", "n" * 50])})
        elif op == "M":
            self.store.update_session(self.sid, {"model": R.choice(["m", "blind", "small"])})
        elif op == "Y":
            self.say(self.mark() + "y" * R.choice([5, 900]))
        elif op == "Z":
            self.broken = not self.broken
        elif op == "B":     # what switch.py leaves in the conversation
            with self.runner.hold(self.sid, "switched") as busy:
                if not busy:
                    self.store.switch_sandbox(self.sid, {}, {"kind": "sandbox", "on": R.random() < .5, "text":
                                                             f"{self.mark()} sandbox switched"}, self.human["id"])
        return op

    def prep(self, seed):
        self.setUp()
        self.k, self.fullest, self.oversize, self.broken = 0, 0, [], False
        self.blob = self.store.put_blob(png(8, 8), "image/png")["blob_id"]
        self.runner.models["blind"] = "p"
        self.runner.model_meta.append({"id": "blind", "provider": "p", "label": "b", "vision": False})
        self.real = False
        self.runner.jobs.interval = .05
        M.RAW_KEEP_CHARS = int(os.environ.get("FUZZ_KEEP", 4000))
        self.due_at(int(os.environ.get("FUZZ_ROOM", 40_000 if seed % 2 else 16_000)))
        self.runner.models["small"] = "p"
        self.runner.model_meta.append({"id": "small", "provider": "p", "label": "s", "vision": True, "limit": {
            "context": self.runner.fold_budget * 3 // 4, "output": 1000}})
        good, flaky = self.model.stream, random.Random(seed)

        def stream(model, messages, tools, session_id=None):
            if self.broken and not tools and flaky.random() < .5:
                raise ProviderError("HTTP 500: x")
            try:
                self.bounded(messages, tools, model=model)
            except AssertionError:
                pass     # kept in self.oversize
            return good(model, messages, tools, session_id)
        self.model.stream = stream

    def requests_bounded(self):
        self.assertEqual(self.oversize, [])
        STATS["fullest request, % of the rail"] = max(STATS["fullest request, % of the rail"], round(self.fullest * 100))

    def due(self, s):
        mem = s.get("memory") or {}
        return bool(mem.get("pass") or mem.get("rail")
                    or self.runner.unrailed(s, M.live(self.store.items(self.sid))) >= self.runner.limits(s).high)

    def test_sequential(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                self.prep(seed)
                R, log = random.Random(seed), []
                try:
                    for _ in range(120):
                        s = self.store.session(self.sid)
                        before = len(self.recalls()), self.due(s)
                        log.append(self.ops(R))
                        self.settle()
                        if log[-1] not in "FXY" and not before[1]:
                            self.assertEqual(len(self.recalls()), before[0], "folded below 80% of the budget")
                        if log[-1] == "X":
                            self.runner = Runner(self.store, {"p": self.model}, self.runner.models,
                                                 house_rules=self.house, model_meta=self.runner.model_meta,
                                                 fold_budget_tokens=self.runner.fold_budget)
                            self.api = Api(self.store, self.runner, [])
                        self.check()
                        if log[-1] == "F" and not self.broken:
                            self.assertIsNone(self.runner.folder.plan(self.sid, manual=True))
                    self.requests_bounded()
                except AssertionError as e:
                    raise AssertionError(f"seed {seed} after {''.join(log)}: {str(e)[:900]}") from None
                finally:
                    self.doCleanups()
        if os.environ.get("FUZZ_STATS"):
            print(dict(STATS))

    def test_concurrent(self):
        """Real turns, controls and folds from several threads; provider errors and rate limits now and then."""
        for seed in SEEDS:
            with self.subTest(seed=seed):
                self.prep(seed)
                self.real = True
                R = random.Random(seed)
                good, errs, bad = self.model.stream, [], []

                def stream(model, messages, tools, session_id=None):
                    roles = [m["role"] for m in messages]
                    for a, b in zip(roles[1:], roles[2:]):
                        if a == b and a != "tool":
                            bad.append(roles)
                    time.sleep(R.random() * .01)
                    if R.random() < .05:
                        raise R.choice([ProviderError("HTTP 500: x"), RateLimited(R.choice([0, 1]))])
                    if tools and R.random() < .4:
                        yield ("tool_call", {"id": "functions.session_recall:0", "name": "session_recall",
                                             "arguments": json.dumps({"query": R.choice(["u", "zzz"])})})
                        yield ("done", {"finish": "tool_calls", "usage": None})
                        return
                    yield from good(model, messages, tools, session_id)
                self.model.stream = stream
                for _ in range(25):
                    self.big_turn(R)

                def worker(k):
                    r = random.Random(seed * 100 + k)
                    try:
                        for i in range(40):
                            if r.random() < .25:
                                self.api.post_input(self.human, {
                                    "text": f"<{k}.{i}.{seed}>" + "u" * r.choice([9, 700]), "client_id": new_id("c"),
                                    "delivery": r.choice(["queue", "steer"])}, {}, self.sid)
                            else:
                                self.ops_threadsafe(r)
                            if r.random() < .3:
                                self.ctx()
                            time.sleep(r.random() * .01)
                    except Exception:  # noqa: BLE001
                        errs.append(traceback.format_exc())
                ts = [threading.Thread(target=worker, args=(k,), daemon=True) for k in range(4)]
                try:
                    for t in ts:
                        t.start()
                    for t in ts:
                        t.join(30)
                    if any(t.is_alive() for t in ts):
                        faulthandler.dump_traceback()
                        self.fail("deadlock?")
                    self.settle()
                    time.sleep(.1)   # trailing context.updated events
                    self.assertEqual(errs, [])
                    self.assertEqual(bad, [])
                    self.check()
                    self.requests_bounded()
                    self.assertIn(self.store.session(self.sid)["state"], ("idle", "rate_limited"))
                finally:
                    self.doCleanups()

    def ops_threadsafe(self, r):
        class RR:     # never a synthetic turn while real ones run
            choice = staticmethod(lambda xs: r.choice([x for x in xs if x not in "TXYZ"] if isinstance(xs, str) else xs))
            random = r.random
        return self.ops(RR)


for _n in [n for n in dir(TC.Context) if n.startswith("test_")]:     # only the helpers are wanted here
    setattr(Fuzz, _n, None)

if __name__ == "__main__":
    unittest.main()
