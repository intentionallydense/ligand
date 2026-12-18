"""When history is folded: the token budget, its marks, the rail, and how often the request prefix changes."""
import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import context as CX  # noqa: E402
from ligand import memory as M  # noqa: E402
from ligand import tools as T  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.provider import ProviderError  # noqa: E402
from ligand.server import Api  # noqa: E402
from ligand.store import new_id, now  # noqa: E402
from tests import test_context as TC  # noqa: E402
from tests.test_images import png  # noqa: E402


class Budget(TC.Context):
    SMALL = {**TC.Context.SMALL, "LEDGER_ITEM": 60}

    def setUp(self):
        super().setUp()
        self.steps, self.out, self.k, self.rate = 0, 1500, 0, lambda n: 3     # what the model does next, and tokens
        self.sent, self.over, self.prefix_changes, self.fold_calls, self.folds_fail = [], [], 0, 0, False
        good = self.model.stream

        def stream(model, messages, tools, session_id=None):
            lim = self.runner.limits({**self.store.session(self.sid), "model": model})
            n = sum(map(CX.message_size, messages)) + CX.tools_size(tools)
            if lim.tokens(n) > lim.rail:
                self.over.append((lim.tokens(n), lim.rail, bool(tools)))
            if not tools:
                self.fold_calls += 1
                if self.folds_fail:
                    raise ProviderError("HTTP 500: x")
                yield from good(model, messages, tools, session_id)
                return
            if self.sent and messages[:len(self.sent[-1])] != self.sent[-1]:
                self.prefix_changes += 1
            self.sent.append(json.loads(json.dumps(messages)))
            if self.steps:
                self.steps -= 1
                self.k += 1
                yield ("tool_call", {"id": f"functions.bash:{self.k}", "name": "bash", "arguments": "{}"})
            else:
                yield ("text", "fine " * 20)
            yield ("done", {"finish": "stop", "usage": {"prompt_tokens": round(n / self.rate(len(self.sent)))}})
        self.model.stream = stream
        real = self.runner.executor
        self.runner.executor = lambda name, args, ctx: T.ToolResult(True, f"<out {self.k}>" + "o" * self.out, "ran") \
            if name == "bash" else T.ToolResult(False, "no", "no") if name == "spill_write" else real(name, args, ctx)

    def go(self, text="ask", steps=0):
        self.steps = steps
        self.say(text)
        self.settle()

    def restart(self):
        self.runner = Runner(self.store, {"p": self.model}, self.runner.models, house_rules=self.house,
                             executor=self.runner.executor, model_meta=self.runner.model_meta,
                             fold_budget_tokens=self.runner.fold_budget)
        self.api = Api(self.store, self.runner, [])

    def unrailed(self):
        return self.runner.unrailed(self.store.session(self.sid), M.live(self.store.items(self.sid)))

    def memory(self):
        return self.store.session(self.sid).get("memory") or {}

    def covered(self):
        """Every item is in the next request's account exactly once: verbatim, in a memory, or behind a note."""
        tl = self.ctx()["timeline"]
        for it in self.store.items(self.sid):
            if it["type"] != "recall":
                self.assertEqual(sum(t["from_seq"] <= it["seq"] <= t["to_seq"] for t in tl), 1, it)
        return [t["fidelity"] for t in tl]

    # ---- the marks
    def test_nothing_is_condensed_below_the_high_mark(self):
        self.due_at(60_000)
        for i in range(14):
            self.go(f"ask {i}", steps=2)
        v = self.ctx()
        self.assertGreater(v["used_tokens"], v["fold_at_tokens"] * .7)
        self.assertLess(v["used_tokens"], v["fold_at_tokens"])
        self.assertEqual((self.prefix_changes, self.fold_calls, v["elided"], self.covered()), (0, 0, [], ["raw"]))
        flat = json.dumps(self.msgs())
        for k in range(1, 29):
            self.assertIn(f"<out {k}>" + "o" * 1500, flat)

    def test_a_pass_goes_from_high_to_low(self):
        self.due_at(30_000)
        lim = self.runner.limits(self.store.session(self.sid))
        while not self.recalls():
            before = self.unrailed()
            self.go(steps=2)
        self.assertLess(before, lim.high)
        used = self.ctx()["used_tokens"]
        self.assertLessEqual(used, lim.low)
        self.assertGreater(used, lim.low * .7)      # and no further
        self.assertEqual((self.prefix_changes, self.memory()["pass"]), (0, None))
        calls = self.fold_calls
        self.assertGreater(calls, 1)
        self.go()
        self.assertEqual((self.prefix_changes, self.fold_calls), (1, calls))     # once for the whole pass
        self.covered()

    def test_messages_between_chunks_dont_move_the_prefix(self):
        self.due_at(30_000)
        while self.unrailed() < self.runner.limits(self.store.session(self.sid)).high:
            self.turn(tool=True)
        self.runner.folder.kick = lambda sid: self.runner.folder.fold_once(sid)      # one chunk, then the next message
        for i in range(30):
            self.go()
            if not self.memory().get("pass"):
                break
            self.assertEqual(self.prefix_changes, 0)
            self.assertTrue(any(r["pending"] for r in self.ctx()["recalls"]))
            self.assertEqual(self.covered(), ["raw"])      # what they cover is still sent
        self.assertGreater(len(self.recalls()), 2)
        self.go()
        self.assertEqual(self.prefix_changes, 1)
        self.assertEqual(self.over, [])

    def test_a_pass_is_finished_after_a_restart(self):
        self.due_at(13_000)
        while self.unrailed() < self.runner.limits(self.store.session(self.sid)).high:
            self.turn(tool=True)
        self.assertTrue(self.runner.folder.fold_once(self.sid))
        self.assertTrue(self.memory()["pass"]["auto"])
        self.assertEqual(self.covered(), ["raw"])
        self.restart()
        runner = self.runner
        self.assertLess(self.unrailed(), runner.limits(self.store.session(self.sid)).high)
        self.assertGreater(self.unrailed(), runner.limits(self.store.session(self.sid)).low)
        self.go()
        self.assertIsNone(self.memory()["pass"])
        self.assertLessEqual(self.ctx()["used_tokens"], self.ctx()["fold_to_tokens"])
        self.assertIn("recall", self.covered())

    def test_a_failed_fold_is_tried_once_a_turn(self):
        self.due_at(12_000)
        while self.unrailed() < self.runner.limits(self.store.session(self.sid)).high:
            self.turn(tool=True)
        self.folds_fail = True
        for i in range(1, 16):
            self.go(steps=1)
            self.assertEqual(self.fold_calls, i)
        self.assertEqual(self.recalls(), [])
        self.assertEqual(self.store.items(self.sid)[-1]["text"], "fine " * 20)      # the session works on
        self.assertTrue(self.memory()["rail"])      # by now over it: old outputs are pointers
        self.assertTrue(self.ctx()["elided"])
        self.assertTrue(self.ctx()["last_fold_error"])
        self.folds_fail = False
        self.go()
        self.assertTrue(self.recalls())
        self.assertIsNone(self.memory()["rail"])
        self.go()
        self.assertEqual((self.over, self.ctx()["elided"]), ([], []))
        self.covered()

    # ---- the rail
    def test_one_long_turn_crosses_both_marks(self):
        self.due_at(30_000)
        for i in range(4):
            self.go(f"early {i}", steps=1)
        # the provider's counts wobble, which must not move what is sent back and forth
        self.rate = lambda n: 3 + .25 * (n % 3 - 1)
        self.go("the big job", steps=50)
        self.assertEqual((self.over, self.fold_calls > 0), ([], True))
        self.assertIn("the big job", json.dumps(self.sent[-1]))
        self.assertGreater(len(self.sent), 50)
        self.assertLess(self.prefix_changes, 8)
        self.assertGreater(self.prefix_changes, 0)
        self.assertNotIn("cut", self.covered())      # folded since
        self.assertIn(f"<out {self.k}>", json.dumps(self.msgs()))

    def test_staged_memories_are_used_before_anything_is_left_out(self):
        self.due_at(14_000)
        while self.unrailed() < self.runner.limits(self.store.session(self.sid)).high:
            self.turn(tool=True)
        for _ in range(2):
            self.assertTrue(self.runner.folder.fold_once(self.sid))
        self.assertEqual(self.covered(), ["raw"])
        self.runner.folder.kick = lambda sid: None
        self.go(steps=3)      # over the rail without the two memories
        self.assertEqual(self.covered(), ["recall", "recall", "raw"])
        self.assertEqual((self.over, self.prefix_changes), ([], 1))

    def test_old_outputs_go_before_turns(self):
        self.due_at(14_000)
        self.runner.folder.kick = lambda sid: None
        while self.unrailed() < self.runner.fold_budget:
            self.turn(tool=True)
        self.go()
        v = self.ctx()
        self.assertEqual([t["fidelity"] for t in v["timeline"]], ["raw"])
        self.assertTrue(v["elided"])
        self.assertLessEqual(v["used_tokens"], self.runner.fold_budget)

    def test_a_single_step_larger_than_the_window(self):
        self.addCleanup(setattr, T, "BASH_INLINE", T.BASH_INLINE)
        T.BASH_INLINE = T.INLINE_LIMIT   # as a tool whose outputs are shown whole up to there
        self.due_at(20_000)
        self.out = 60_000
        self.go(steps=2)
        self.assertEqual(self.over, [])
        last = json.dumps(self.sent[-1])
        self.assertIn("<out 2>", last)
        self.assertIn("session_recall has them", last)
        self.assertEqual([len(i["text"]) for i in self.store.items(self.sid) if i["type"] == "tool_result"], [60_007] * 2)

    def test_switch_to_a_smaller_window(self):
        self.due_at(90_000)
        for i in range(38):
            self.turn(tool=True)
        self.go()
        self.assertEqual(self.covered(), ["raw"])
        self.runner.models["small"] = "p"
        self.model.model_info["small"] = {"limit": {"context": self.runner.fold_budget // 3, "output": 800}}
        self.store.update_session(self.sid, {"model": "small"})
        self.go("on the small one")
        lim = self.runner.limits(self.store.session(self.sid))
        self.assertLess(lim.rail, self.runner.fold_budget // 3)
        self.assertEqual(self.over, [])      # fold calls included
        self.assertGreater(self.fold_calls, 3)
        self.assertIn("on the small one", json.dumps(self.sent[-1]))
        self.assertLessEqual(self.ctx()["used_tokens"], lim.low)
        self.assertNotIn("cut", self.covered())
        # and the same when the config is lowered
        self.store.update_session(self.sid, {"model": "m"})
        self.runner.fold_budget //= 4
        self.go()
        self.assertEqual(self.over, [])
        self.covered()

    def test_back_to_a_large_window_before_folding(self):
        """What the rail left out for one budget comes back under another."""
        self.due_at(60_000)
        for i in range(20):
            self.turn(tool=True)
        big, self.folds_fail = self.runner.fold_budget, True
        self.runner.fold_budget = big // 3
        self.go()
        self.assertIn("cut", self.covered())
        self.runner.fold_budget = big
        self.assertEqual(self.covered(), ["raw"])
        self.go()
        self.assertEqual((self.covered(), self.fold_calls), (["raw"], 1))

    def test_what_cant_be_shortened_isnt_sent(self):
        self.due_at(60_000)
        self.go()
        self.sent.clear()
        u, _ = self.turn(size=1500)
        self.assertEqual(self.api.post_pin(self.human, {}, {}, self.sid, u["id"])[0], 200)
        big = self.runner.fold_budget
        with open(os.path.join(self.work, "AGENTS.md"), "w") as f:
            f.write("Project fact. " * 2000)
        self.model.model_info["m"] = {"limit": {"context": 8000, "output": 1000}}
        self.go("what now?")
        self.assertEqual((self.sent, self.fold_calls), ([], 0))
        said = self.store.items(self.sid)[-1]
        self.assertEqual(said["type"], "notice")
        for part in ("not sent", "project instructions (AGENTS.md) ~9", "pinned messages ~", "8000", "unpin", "shorten"):
            self.assertIn(part, said["text"])
        self.assertLess(said["text"].index("project instructions"), said["text"].index("pinned"))      # the largest first
        self.assertEqual(self.store.session(self.sid)["state"], "idle")
        self.assertFalse(self.memory().get("rail"))
        self.ctx()
        # the same message is answered once there's room
        self.model.model_info["m"] = {"limit": {"context": big, "output": 1000}}
        self.go("and now?")
        self.assertIn("what now?", json.dumps(self.sent[-1]))

    def test_what_was_never_counted_is_sent(self):
        """3 chars a token is a guess: only the provider knows yet."""
        self.rate = lambda n: 6
        self.turn()
        self.runner.fold_budget = round(self.tokens(self.msgs()) * .6)
        self.go()
        self.assertEqual((self.said(), len(self.sent)), ("fine " * 20, 1))

    # ---- images
    def shots(self, n, size=30_000):
        """n more view_image calls, each with an image of its own. Returns their call ids."""
        out = []
        for _ in range(n):
            self.k += 1
            ref = self.store.put_blob(png(8, 8) + os.urandom(size), "image/png")
            att = {"blob_id": ref["blob_id"], "name": f"s{self.k}.png", "width": 8, "height": 8, "size": size,
                   "path": f"/shots/s{self.k}.png"}
            self.turn(size=5, tool=True, out=5, attachments=[att])
            out.append(f"functions.bash:{self.n}")
        return out

    def shown(self, msgs=None):
        return [len(p["image_url"]["url"]) for m in msgs or self.msgs() if isinstance(m["content"], list)
                for p in m["content"] if p["type"] == "image_url"]

    def test_image_bytes_are_capped(self):
        for k, v in (("IMAGES_MAX", 400_000), ("IMAGES_KEEP", 200_000)):
            self.addCleanup(setattr, M, k, getattr(M, k))
            setattr(M, k, v)
        self.go()
        for i in range(40):
            ids = self.shots(1)
            self.go()
            self.assertLessEqual(sum(self.shown(self.sent[-1])), 400_000)
            self.assertEqual(self.ctx()["elided"] != [], i >= 9)      # 9 of them fit
        self.assertEqual((self.prefix_changes, self.fold_calls), (6, 0))      # 5 or 6 go at a time, not one a turn
        flat = json.dumps(self.sent[-1])
        self.assertIn("[image: s1.png, 8x8 px, 30 KB: no longer sent (too much for one request, or the "
                      "model refused an image). view_image(path=\"/shots/s1.png\") sends it again; if it was refused, make a "
                      "smaller or converted copy first]", flat.replace("\\", ""))
        # what is set aside is listed, and can be restored while there's room; the cut takes it again later
        v = self.ctx()
        self.assertIsNone(self.memory().get("rail"))
        first = v["elided"][0]
        self.assertGreater(first["saved_tokens"], 1000)
        n = len(self.shown())
        self.assertEqual(self.api.post_restore(self.human, {}, {}, self.sid, first["call_id"])[0], 200)
        self.assertEqual(len(self.shown()), n + 1)
        while len(self.shown()) < 9:
            self.shots(1)
        self.assertEqual(self.api.post_restore(self.human, {}, {}, self.sid, v["elided"][1]["call_id"])[1]["reason"], "no_room")
        self.shots(1)
        self.go()
        self.assertEqual(len(self.shown()), 4)
        # the newest always stays, whatever its size
        ids = self.shots(1, size=350_000)
        self.go()
        self.assertEqual(len(self.shown()), 1)
        self.assertNotIn(ids[0], [e["call_id"] for e in self.ctx()["elided"]])

    def test_the_image_cut_never_moves_back(self):
        for k, v in (("IMAGES_MAX", 400_000), ("IMAGES_KEEP", 330_000)):
            self.addCleanup(setattr, M, k, getattr(M, k))
            setattr(M, k, v)
        ids = self.shots(10)
        self.go()
        old = self.memory()["images_to"]
        self.assertEqual(self.api.post_restore(self.human, {}, {}, self.sid, ids[0])[0], 200)
        while sum(self.shown()) + 41_000 < 400_000:
            self.shots(1)
            self.msgs()
        self.assertEqual(len(self.shown()), 9)
        self.shots(1)
        self.go()
        self.assertLessEqual(sum(self.shown(self.sent[-1])), 400_000)
        self.assertGreater(self.memory()["images_to"], old)
        # again, with one large one
        self.assertEqual(self.api.post_restore(self.human, {}, {}, self.sid, ids[1])[0], 200)
        self.shots(1, size=100_000)
        self.go()
        self.assertEqual([len(self.shown()) > 1, sum(self.shown(self.sent[-1])) <= 400_000], [True, True])

    def test_images_of_one_message_are_dropped_one_by_one(self):
        self.addCleanup(setattr, M, "IMAGES_MAX", M.IMAGES_MAX)
        self.addCleanup(setattr, M, "IMAGES_KEEP", M.IMAGES_KEEP)
        M.IMAGES_MAX, M.IMAGES_KEEP = 200_000, 100_000
        u, _ = self.turn()
        self.store.update_item(self.sid, u["id"], patch={"attachments": [
            {"blob_id": self.store.put_blob(png(8, 8) + os.urandom(30_000), "image/png")["blob_id"], "name": f"u{i}.png"}
            for i in range(8)]})
        self.assertEqual(len(self.shown()), 2)
        self.assertIn("[image: u5.png: no longer sent (too much for one request, or the model refused an image). If you need "
                      "it, ask for it again]",
                      json.dumps(self.msgs()))

    # ---- the provider says no
    def window(self, tokens, error="HTTP 400: This model's maximum context length is {n} tokens. However, you requested {got} "
                                   "tokens ({got} in the messages, 0 in the completion).", rate=3):
        """A provider that refuses requests over `tokens`, counting `rate` bytes a token. Returns what it was asked for."""
        good, asked = self.model.stream, []

        def stream(model, messages, tools, session_id=None):
            got = round((sum(map(CX.message_size, messages)) + CX.tools_size(tools)) / rate)
            asked.append((got, bool(tools)))
            if got > tokens:
                raise ProviderError(error.format(n=tokens, got=got))
            self.rate = lambda n: rate
            yield from good(model, messages, tools, session_id)
        self.model.stream = stream
        return asked

    def said(self):
        return [i for i in self.store.items(self.sid) if i["type"] != "recall"][-1].get("text")

    def grow(self, tokens):
        while self.unrailed() < tokens:
            self.turn(size=1000, tool=True, out=3000)

    def turns(self, asked):
        return [n for n, turn in asked if turn]

    def flaky(self, *errors):
        """The provider answers the next requests with these errors. Returns every turn request."""
        good, asked, errors = self.model.stream, [], list(errors)

        def stream(model, messages, tools, session_id=None):
            if tools:
                asked.append(json.loads(json.dumps(messages)))
                if errors:
                    raise ProviderError(errors.pop(0))
            yield from good(model, messages, tools, session_id)
        self.model.stream = stream
        return asked

    def test_one_transient_error_changes_nothing(self):
        asked = self.flaky()
        self.go()
        self.grow(294_000)      # 1M window, budget 400k
        self.go("one")
        self.flaky("HTTP 400: context_length_exceeded")
        before = self.memory()
        self.go("two")
        self.assertEqual((self.said(), self.fold_calls, self.recalls()), ("fine " * 20, 0, []))
        self.go("three")
        self.assertEqual((asked[-2][:len(asked[-3])], asked[-1][:len(asked[-2])]), (asked[-3], asked[-2]))
        self.assertEqual((self.memory(), self.ctx()["budget"], self.covered()), (before, 400_000, ["raw"]))
        self.assertEqual((self.prefix_changes, [i for i in self.store.items(self.sid) if i["type"] == "notice"]), (0, []))

    def test_a_smaller_number_from_one_backend_shortens_one_request(self):
        said = "HTTP 400: This model's maximum context length is 131072 tokens; the prompt has 294000 tokens"
        self.go()
        self.grow(290_000)
        self.go()
        asked = self.flaky(said, said)
        self.go("two")
        self.assertEqual(self.said(), "fine " * 20)
        self.assertEqual((len(asked), asked[0]), (3, asked[1]))
        self.assertLess(self.tokens(asked[2]), 131_072)
        self.assertIn("two", json.dumps(asked[2][-1]))
        self.go("three")
        self.assertEqual(asked[3][:len(asked[0])], asked[0])      # in full again
        self.assertEqual((self.fold_calls, self.ctx()["budget"], self.covered()), (0, 400_000, ["raw"]))
        self.assertFalse([k for k in ("rail", "images_to", "learned", "pass") if self.memory().get(k)])

    def test_at_most_three_sends(self):
        self.go()
        self.grow(100_000)
        asked = self.flaky(*["HTTP 400: prompt is too long"] * 9)
        self.go()
        self.assertEqual(len(asked), 3)
        self.assertIn("provider error: HTTP 400: prompt is too long", self.said())
        self.assertFalse([v for v in self.memory().values() if v])

    def test_a_crash_during_the_retry_leaves_nothing(self):
        self.go()
        self.grow(100_000)
        seen, good = [], self.model.stream

        def stream(model, messages, tools, session_id=None):
            if tools:
                seen.append({k: v for k, v in self.memory().items() if v})
                if len(seen) < 3:
                    raise ProviderError("HTTP 400: prompt is too long")
            yield from good(model, messages, tools, session_id)
        self.model.stream = stream
        self.go()
        self.assertEqual(seen, [{}, {}, {}])

    def test_the_count_of_the_shorter_request_corrects_the_estimate(self):
        for error in ("HTTP 400: prompt is too long: {got} tokens > {n} maximum", "HTTP 400: context_length_exceeded"):
            with self.subTest(error):
                self.sid = self.session()
                self.model.model_info = {"m": {"limit": {"context": 40_000, "output": 4000}}}
                good = self.model.stream
                asked = self.window(40_000, error, rate=2)      # dense text, of which nothing was counted yet
                self.grow(33_000)
                self.go()
                self.assertEqual(self.said(), "fine " * 20)
                self.assertEqual([n > 40_000 for n in self.turns(asked)], [True, True, False])
                self.assertFalse(self.memory().get("learned"))
                self.assertEqual(self.ctx()["budget"], 40_000)
                self.assertTrue(self.recalls())      # it was really over 80%, by the provider's own count
                self.go()
                self.assertEqual(len(self.turns(asked)), 4)
                self.model.stream = good

    def test_a_stated_limit_is_learned(self):
        self.model.model_info = {}
        asked = self.window(20_000)
        self.go()
        self.grow(40_000)
        self.go()
        self.assertEqual(self.said(), "fine " * 20)      # within the same turn
        self.assertEqual([n > 20_000 for n in self.turns(asked)], [False, True, True, False])
        self.assertEqual(self.memory()["learned"], {"model": "m", "context": 20_000})
        self.assertEqual(self.ctx()["budget"], 20_000)
        self.assertTrue(any("20000 tokens" in str(i.get("text")) for i in self.store.items(self.sid) if i["type"] == "notice"))
        n = len(asked)
        for _ in range(5):
            self.go(steps=2)
        self.assertLess(max(asked[n:])[0], 20_000)
        self.restart()
        self.assertEqual(self.ctx()["budget"], 20_000)
        # it was for this model in this session, and what's known of the window wins
        self.assertEqual(self.runner.limits(self.store.session(self.session())).budget, 128_000)
        self.runner.models["other"] = "p"
        self.store.update_session(self.sid, {"model": "other"})
        self.assertEqual(self.ctx()["budget"], 128_000)
        self.store.update_session(self.sid, {"model": "m"})
        self.runner.model_meta[0]["limit"] = {"context": 50_000}
        self.assertEqual(self.ctx()["budget"], 50_000)
        self.go()
        self.assertIsNone(self.memory()["learned"])      # dropped for good

    def test_a_guessed_limit_goes_down_until_it_works(self):
        self.model.model_info = {}
        asked = self.window(30_000, "HTTP 400: context_length_exceeded")
        self.go()
        self.grow(33_000)
        self.go()
        self.assertEqual(self.said(), "fine " * 20)
        self.assertTrue(20_000 < self.memory()["learned"]["context"] < 30_000, self.memory())
        self.assertTrue(self.memory()["learned"]["guess"])
        # a large paste into a model with a window far below the 128k assumed
        self.sid = self.session()
        self.grow(100_000)
        asked = self.window(10_000, "HTTP 400: context_length_exceeded")
        guesses = []
        for _ in range(4):
            self.go()
            guesses.append(self.memory()["learned"]["context"])
        self.assertEqual(self.said(), "fine " * 20)
        self.assertLess(guesses[1], guesses[0])
        self.assertLess(len(self.turns(asked)), 10)
        self.assertEqual(guesses[-1], guesses[-2])      # it works, so it stays
        self.model.model_info = {"m": {"limit": {"context": 300_000}}}      # the provider says now
        self.assertEqual(self.ctx()["budget"], 300_000)

    def test_a_guess_has_a_floor(self):
        self.model.model_info = {}
        self.window(1, "HTTP 400: prompt is too long")
        self.grow(40_000)
        for _ in range(9):
            self.go()
        self.assertEqual(self.memory()["learned"]["context"], 8000)

    def test_a_body_too_large_drops_images(self):
        self.model.model_info = {}
        good, asked = self.model.stream, []

        def stream(model, messages, tools, session_id=None):
            asked.append(sum(self.shown(messages)))
            if asked[-1] > 300_000:
                raise ProviderError("HTTP 413: Request Entity Too Large")
            yield from good(model, messages, tools, session_id)
        self.model.stream = stream
        self.shots(10)
        self.go()
        self.assertEqual((self.said(), len(asked)), ("fine " * 20, 3))
        self.assertEqual(self.ctx()["budget"], 128_000)
        self.assertTrue(self.ctx()["elided"])
        self.shots(1)
        self.go()
        self.assertEqual(len(asked), 4)      # refused twice, so those images stay out

    REFUSED = ["HTTP 400: Upstream request failed: " + t for t in (      # from the real providers, 2026-12-15
        "[invalid_request_error] messages.0.content.1.image.source.base64: image exceeds 10 MB maximum: 19368912 bytes > "
        "10485760 bytes",
        "[invalid_request_error] Could not process image",
        "[bad_request_error] media exceeds size limit: max 10485760 bytes (2013)",
        "[bad_request_error] invalid params, 400 (2013)",
        "[invalid_parameter_error] The image length and width do not meet the model restrictions. [height:2 or width:2 must be "
        "larger than 10]",
        "[invalid_request] Unable to process input image. Please retry or report in ...",
        "[400] Native multimodal prefill failed")] + [
        "error in the stream: Upstream request failed: [invalid_request_error] input_image image_url could not parse image: "
        "unexpected end of file (server_error, upstream_error)"]

    def picky(self, error, bad=lambda shown: shown > 0):
        """A provider that refuses requests with images like that. Returns how many each turn request had."""
        good, asked = self.model.stream, []

        def stream(model, messages, tools, session_id=None):
            if tools:
                asked.append(len(self.shown(messages)))
                if bad(asked[-1]):
                    raise ProviderError(error)
            yield from good(model, messages, tools, session_id)
        self.model.stream = stream
        return asked

    def test_an_image_the_model_refuses_doesnt_lock_the_session(self):
        good = self.model.stream
        for error in self.REFUSED:
            for n in (1, 3):
                with self.subTest(error, images=n):
                    self.model.stream, self.sid = good, self.session()
                    self.go()
                    self.shots(n)
                    asked = self.picky(error)
                    self.go()
                    self.assertEqual(self.said(), "fine " * 20)
                    self.assertEqual((asked[0], asked[-1]), (n, 0))
                    self.assertLessEqual(len(asked), 4)
                    self.assertTrue(any("refused an image" in str(i.get("text")) for i in self.store.items(self.sid)
                                        if i["type"] == "notice"))
                    asked.clear()
                    self.go()      # nor does it come back
                    self.assertEqual((asked, self.said(), self.fold_calls), ([0], "fine " * 20, 0))
                    self.model.stream = good
                    self.shots(1)      # a later one is sent
                    self.go()
                    self.assertEqual(len(self.shown(self.sent[-1])), 1)

    def test_an_image_in_the_queue_isnt_dropped_with_a_refused_one(self):
        self.go()
        self.shots(1)
        good, late = self.model.stream, []

        def stream(model, messages, tools, session_id=None):
            if tools and not late:      # someone writes while this request runs, with an image
                att = next(i for i in self.store.items(self.sid) if i.get("attachments"))["attachments"]
                turn = self.store.create_turn({"id": new_id("trn"), "session": self.sid, "actor": self.human["id"],
                                               "client_id": new_id("cli"), "started": now(), "ended": None})
                it = self.store.add_item(self.sid, turn["id"], self.human["id"], "message",
                                         {"role": "user", "text": "late", "attachments": att, "queued": True})
                self.runner.queue.setdefault(self.sid, []).append((turn, it["id"]))
                late.append(it["id"])
            if tools and self.shown(messages) and "late" not in json.dumps(messages):
                raise ProviderError(self.REFUSED[1])
            yield from good(model, messages, tools, session_id)
        self.model.stream = stream
        self.go(steps=1)
        self.assertEqual((self.said(), self.memory()["images_refused"]["model"]), ("fine " * 20, "m"))
        self.assertEqual(len(self.shown(self.sent[-1])), 1)
        self.assertIn("The same file may well be refused again", json.dumps(self.sent[-1]))

    def queue(self, n, size=30_000):
        for _ in range(n):
            ref = self.store.put_blob(png(8, 8) + os.urandom(size), "image/png")
            turn = self.store.create_turn({"id": new_id("trn"), "session": self.sid, "actor": self.human["id"],
                                           "client_id": new_id("cli"), "started": now(), "ended": None})
            it = self.store.add_item(self.sid, turn["id"], self.human["id"], "message", {
                "role": "user", "text": "late", "queued": True,
                "attachments": [{"blob_id": ref["blob_id"], "name": "q.png", "width": 8, "height": 8, "size": size}]})
            self.runner.queue.setdefault(self.sid, []).append((turn, it["id"]))

    def test_a_refused_image_in_a_queued_message(self):
        self.go()
        good, asked = self.model.stream, []

        def stream(model, messages, tools, session_id=None):
            if tools:
                asked.append(len(self.shown(messages)))
                if asked[-1]:
                    raise ProviderError(self.REFUSED[1])
            if tools and len(asked) == 1:      # it comes in while the answer is being written: it's the newest item then
                yield ("text", "so ")
                while [i for i in self.store.items(self.sid)][-1].get("text", "")[:2] != "so":
                    time.sleep(.05)
                    yield ("text", "so ")
                self.queue(1)
            yield from good(model, messages, tools, session_id)
        self.model.stream = stream
        self.go()
        self.assertEqual(asked[-1], 0, asked)
        self.assertNotIn("provider error", self.said())

    def test_queued_images_are_dropped_one_by_one(self):
        for k, v in (("IMAGES_MAX", 700_000), ("IMAGES_KEEP", 350_000)):
            self.addCleanup(setattr, M, k, getattr(M, k))
            setattr(M, k, v)
        self.go()
        good, asked, did = self.model.stream, [], []

        def stream(model, messages, tools, session_id=None):
            if tools and not did:
                did.append(1)
                self.queue(4, 200_000)
            asked.append(self.shown(messages))
            yield from good(model, messages, tools, session_id)
        self.model.stream = stream
        self.go()
        self.assertIn(len(asked[-1]), (1, 2, 3))
        self.assertLessEqual(sum(asked[-1]), M.IMAGES_MAX)

    def test_another_model_gets_the_images_again(self):
        self.go()
        self.shots(2)
        good = self.model.stream
        self.picky(self.REFUSED[1])
        self.go()
        self.model.stream = good
        self.runner._other_model(self.sid, "m")
        self.assertTrue(self.memory()["images_to"])
        self.runner._other_model(self.sid, "another")
        self.assertEqual((self.memory()["images_to"], self.memory()["images_refused"]), (None, None))

    def test_a_context_error_that_is_really_the_images(self):
        self.go()
        self.shots(2)
        asked = self.picky("HTTP 400: prompt is too long")
        self.go()
        self.assertEqual((self.said(), asked[-1]), ("fine " * 20, 0))
        self.assertLessEqual(len(asked), 4)

    def test_the_error_of_a_stream_that_broke_off_is_its_own(self):
        self.go()
        n = []

        def stream(*a, **k):
            n.append(1)
            if len(n) == 1:
                raise ProviderError("HTTP 400: prompt is too long")
            yield ("text", "half")
            raise ProviderError("error in the stream: overloaded")
        self.model.stream = stream
        self.go()
        self.assertEqual(len(n), 2)
        self.assertIn("overloaded", self.said())

    def test_a_servers_trouble_isnt_an_image(self):
        for text, want in (
                ("error in the stream: The server had an error while processing your request (server_error)", False),
                ("error in the stream: An error occurred while processing your request", False),
                ("error in the stream: Upstream request failed (upstream_error)", False),
                ("error in the stream: Please try again later (overloaded_error)", False),
                ("error in the stream: no (authentication_error)", False), ("HTTP 500: no", False),
                ("HTTP 400: Your credit balance is too low", False), ("HTTP 429: image", False),
                ("error in the stream: Internal error: failed to decode image", True), ("HTTP 422: no", True),
                ("error in the stream: invalid params, 400 (2013)", True), ("error in the stream: no (BadRequestError)", True),
                ("HTTP 500: upstream of llama-3.2-90b-vision-instruct", False), ("HTTP 504: <style>@media print</style>", False),
                ("HTTP 404: No endpoints found that support image input", True), *((t, True) for t in self.REFUSED)):
            self.assertEqual(M.may_be_an_image(text), want, text)

    def test_an_error_that_wasnt_about_the_images(self):
        self.go()
        self.shots(3)
        before, good = self.memory(), self.model.stream
        errors = [f"HTTP 400: Upstream request failed: number {i}" for i in range(9)]
        asked = self.flaky(*errors)
        self.go()
        self.assertEqual([len(self.shown(m)) for m in asked], [3, 3, 0])
        self.assertIn("number 0", self.said())      # the original one
        self.assertEqual((self.memory(), len(self.shown())), (before, 3))
        for text in ("HTTP 401: no", "HTTP 403: no", "HTTP 503: no", "HTTP 400: quota exceeded", "error in the stream: overloaded"):
            self.model.stream = good
            asked = self.flaky(text)
            self.go()
            self.assertEqual(len(asked), 1, text)
        self.model.stream = good
        self.flaky(self.REFUSED[1])      # once: a hiccup
        self.go()
        self.assertEqual((self.said(), len(self.shown())), ("fine " * 20, 3))

    def test_a_shortened_request_doesnt_decide_about_folding(self):
        self.rate = lambda n: 5
        self.go()
        while self.unrailed() < 285_000:
            self.grow(295_000)
            self.go()
        asked = self.flaky(*["HTTP 400: context_length_exceeded"] * 2)
        self.go()
        self.assertEqual((len(asked), self.said(), self.fold_calls), (3, "fine " * 20, 0))

    def test_errors_that_teach_nothing(self):
        self.model.model_info = {}
        self.grow(30_000)
        n = []
        for text in ("HTTP 413: Request too large for model `m` on tokens per minute (TPM): Limit 6000, Requested 30000",
                     "HTTP 400: You have exceeded your token quota per day: limit 100000 tokens",
                     "HTTP 413: Request Entity Too Large",      # (no images to drop)
                     "HTTP 400: max_tokens must be at most 8192", "HTTP 500: overloaded"):
            def stream(*a, **k):
                n.append(1)
                raise ProviderError(text)
                yield
            self.model.stream = stream
            self.go()
            self.assertIn(text, self.said())
            self.assertEqual((len(n), self.memory().get("learned"), self.ctx()["budget"]), (1, None, 128_000), text)
            n.clear()

    def test_what_an_error_says(self):
        for text, want in (
                ("This model's maximum context length is 65536 tokens. However, you requested 71000 tokens (70000 in the "
                 "messages, 1000 in the completion)", ("context", 65536, 70000)),
                ("prompt is too long: 210000 tokens > 200000 maximum", ("context", 200000, 210000)),
                ("input length and `max_tokens` exceed context limit: 188240 + 21333 > 200000", ("context", 200000, 188240)),
                ("The input token count (1,200,000) exceeds the maximum number of tokens allowed (1,048,576).",
                 ("context", 1048576, 1200000)),
                ("Invalid request: Your request exceeded model token limit: 262144 (requested: 270000)",
                 ("context", 262144, 270000)),
                ("Range of input length should be [1, 129024]", ("context", 129024, None)),
                ("This model's maximum prompt length is 131072 but the request contains 537812 tokens.",
                 ("context", 131072, 537812)),
                ("Input is too long for requested model.", ("context", None, None)),
                ("the request exceeds the available context size (8192 tokens)", ("context", 8192, None)),
                ("Please reduce the length of the messages. code: context_length_exceeded", ("context", None, None)),
                ("rate_limit_exceeded: context window tokens per minute 30000", (None, None, None)),
                ("messages: text content blocks must be non-empty", (None, None, None)),
                ("image exceeds 5 MB maximum", ("body", None, None)),
                ("request_too_large: Request exceeds the maximum size", ("body", None, None))):
            self.assertEqual(M.too_long(f"HTTP 400: {text}"), want, text)

    def test_errors_captured_from_opencode_go(self):      # 2026-12-15, sent by the real provider (bodies shortened)
        for text, want in (
            ("Your request resulted in more tokens than this model's maximum context length allows. Please reduce the length "
             "of the messages or run compaction.\",\"code\":\"context_length_exceeded", ("context", None, None)),       # DeepSeek, Qwen
            ("[context_length_exceeded] This model's maximum context length is 1048576 tokens; the prompt has 1280013 tokens "
             "(max_model_len)", ("context", 1048576, 1280013)),                                                        # GLM
            ("[400] This model's maximum context length is 1048576 tokens. However, your messages resulted in 1280035 "
             "tokens. Please reduce the length of the messages.", ("context", 1048576, 1280035)),                      # Kimi
            ("[bad_request_error] invalid params, context window exceeds limit (2013)", ("context", None, None)),      # MiniMax
            ("Request is missing x-opencode-session and cannot be routed efficiently.", (None, None, None)),
            ("Model does not support this protocol.", (None, None, None))):
            self.assertEqual(M.too_long(f"HTTP 400: {text}"), want, text)

    # ---- sessions from before the budget
    def test_session_folded_at_the_old_thresholds(self):
        for i in range(30):
            self.turn(tool=True, out=1200)
        items = self.store.items(self.sid)
        users = [it["seq"] for it in items if M.is_user(it)]
        for a in range(0, 20, 2):
            self.assertTrue(self.runner.folder._store(self.sid, 1, users[a], users[a + 2] - 1, a + 1, a + 2,
                                                      f"memory {a}", expect_first=users[a]))
        self.store.update_memory(self.sid, {"elide_to": 23, "last_fold_error": None})      # an old "Fold now"
        v = self.ctx()
        self.assertEqual([t["fidelity"] for t in v["timeline"]], ["recall"] * 10 + ["raw"])
        self.assertEqual([e["call_id"] for e in v["elided"]], [f"functions.bash:{i}" for i in (21, 22, 23)])
        flat = json.dumps(self.msgs())
        for i in range(24, 31):      # (21-28 were pointers when the cut moved by itself)
            self.assertIn(f"OUT{i} " + "o" * 1200, flat)
        self.go()
        # more than a level holds: waits. The one call is the note on where things stand, which these memories lacked
        self.assertEqual((self.over, self.fold_calls, len(self.recalls())), ([], 1, 10))
        self.assertTrue(self.store.session(self.sid)["memory"].get("state"))
        # the same session where that doesn't fit
        self.runner.fold_budget = round(self.ctx()["used_tokens"] * .95)
        self.go()
        self.assertEqual(self.over, [])
        self.assertGreater(self.fold_calls, 0)
        self.covered()

    # ---- the estimate and the sizes
    def test_limits(self):
        def lim(budget=400_000, context=None, output=None, **last):
            return M.Limits(budget, context, output, last or None, "m")
        big = lim(context=1_000_000, output=384_000)
        self.assertEqual((big.budget, big.high, big.low, big.rail), (400_000, 320_000, 260_000, 400_000))
        self.assertEqual((lim().budget, lim().rail), (128_000, 112_000))
        self.assertEqual(lim(context=262_144, output=262_144).rail, 262_144 - 32_000)
        self.assertEqual(lim(context=200_000, output=1000).rail, 190_000)       # 5% for a wrong estimate
        for c in (1000, 32_000, 128_000, 200_000, 450_000):
            self.assertGreater(lim(context=c, output=c).rail, lim(context=c).high)
        self.assertEqual(lim().tokens(3000), 1000)       # nothing counted: 3 chars a token
        prose = lim(prompt_tokens=1000, prompt_bytes=5000, model="m")
        self.assertEqual((prose.tokens(5000), prose.tokens(2500), prose.tokens(8000)), (1000, 500, 2000))     # what's new: 3
        dense = lim(prompt_tokens=1000, prompt_bytes=2000, model="m")
        self.assertEqual((dense.tokens(2000), dense.tokens(3000)), (1000, 1500))
        self.assertEqual(lim(prompt_tokens=1000, prompt_bytes=5000, model="other").tokens(6000), 2000)
        self.assertEqual(lim(prompt_tokens=777, model="m").tokens(6000), 2000)      # of how many chars isn't known
        for x in (prose, dense, big):
            for t in (10, 999, 1000, 5000):
                self.assertAlmostEqual(x.tokens(x.chars(t)), t, delta=1)

    def test_text_that_isnt_latin(self):
        """A Chinese char is about a token: counted as a third of one, a paste went out at three times the window."""
        self.model.model_info["m"] = {"limit": {"context": 60_000, "output": 8000}}
        self.go()      # (counted: plain English)
        self.go("\u4e2d\u6587" * 60_000)
        real = [sum(len(m["content"]) for m in msgs if m["content"]) for msgs in self.sent]
        self.assertLess(real[-1], 60_000)
        self.assertIn("\u4e2d", self.sent[-1][-1]["content"])
        self.assertEqual([M.text_size(t) for t in ("abc", "\u4e2d\u6587", "\u043f\u0440", "\ud800")], [3, 6, 4, 1])

    def test_a_provider_that_counts_only_what_wasnt_cached(self):
        low = M.Limits(400_000, None, None, {"prompt_tokens": 50, "prompt_bytes": 400_000, "model": "m"}, "m")
        self.assertEqual(low.tokens(400_000), 50_000)
        self.assertAlmostEqual(low.tokens(low.chars(70_000)), 70_000, delta=1)

    def test_window_outlives_the_model_list(self):
        self.go()
        self.model.model_info = {}      # a restart while the provider is down
        s = self.store.session(self.sid)
        self.assertIsNone(self.ctx()["limit"])
        self.assertEqual(self.runner.limits(s).budget, 400_000)
        self.assertEqual(self.runner.limits({**s, "model": "other"}).budget, 128_000)
        for other in ("other", "m", "m"):      # later requests, while it is still down: none of them knows the window
            self.store.update_session(self.sid, {"model": other})
            self.runner.models["other"] = "p"
            self.go()
        s = self.store.session(self.sid)
        self.assertEqual(self.runner.limits(s).budget, 400_000)
        self.assertEqual(self.runner.limits({**s, "model": "other"}).budget, 128_000)
        self.restart()
        self.assertEqual(self.runner.limits(s).budget, 400_000)
        self.assertEqual(self.runner.limits({**s, "id": self.session()}).budget, 400_000)      # a new session, too
        self.runner.model_meta[0]["limit"] = {"context": 50_000}      # the config wins
        self.assertEqual((self.runner.limits(s).budget, self.ctx()["limit"]), (50_000, 50_000))

    def test_config(self):
        for bad in (0, -1, "400000", True, 1.5):
            with self.assertRaises(ValueError):
                Runner(self.store, {}, {}, fold_budget_tokens=bad)
        self.assertEqual(Runner(self.store, {}, {}).fold_budget, 400_000)

    def test_pins_fit_a_small_budget(self):
        M.PIN_MAX_CHARS = 40_000
        self.runner.fold_budget = 10_000
        u, _ = self.turn(size=3000)
        code, r = self.api.post_pin(self.human, {}, {}, self.sid, u["id"])
        self.assertEqual((code, r["reason"], r["limit_chars"]), (413, "pins_full", 3000))


for _n in [n for n in dir(TC.Context) if n.startswith("test_")]:     # only the helpers are wanted here
    setattr(Budget, _n, None)

if __name__ == "__main__":
    unittest.main()
