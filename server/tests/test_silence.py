"""A turn never ends without a word: empty and broken-off replies."""
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand.loop import EMPTY_TRIES, Runner  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402

CALL = ("tool_call", {"id": "c", "name": "bash", "arguments": '{"command": "echo hi"}'})


def done(finish="stop", **kw):
    return ("done", {"finish": finish, "usage": None, **kw})


class Script:
    """Gives these replies, one per request; the last one again and again."""
    model_info = {}

    def __init__(self, *replies):
        self.replies, self.n = replies, 0

    def stream(self, model, messages, tools, session_id=None):
        self.n += 1
        yield from self.replies[min(self.n, len(self.replies)) - 1]


class Silence(unittest.TestCase):
    def go(self, *replies, notice=False, prov=None):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        st = Store(os.path.join(d, "db"))
        self.addCleanup(st.close)
        me, _ = st.add_participant("sylvia", "human", "Sylvia")
        prov = prov or Script(*replies)
        r = self.r = Runner(st, {"s": prov}, {"m": "s"}, house_rules=os.path.join(d, "none.md"))
        r.jobs.root = os.path.join(d, "cache")
        r.project.state.delay = 3600
        s = st.create_session({"id": new_id("ses"), "title": "t", "owner": me["id"], "participants": [me["id"]], "agent": st.internal_agent()["id"],
                               "model": "m", "placement": {"kind": "tin", "path": d}, "mode": "bypass", "grants": [], "state": "idle",
                               "backoff_until": None, "taint": False, "created": now(), "updated": now()}, me["id"])
        t = st.create_turn({"id": new_id("trn"), "session": s["id"], "actor": me["id"], "client_id": None, "started": now(), "ended": None})
        if notice:
            st.add_item(s["id"], t["id"], s["agent"], "notice", {"kind": "job", "text": "job over"})
        else:
            st.add_item(s["id"], t["id"], me["id"], "message", {"role": "user", "text": "go"})
        r.start_turn(s["id"], t)
        end = time.time() + 20
        while r.busy(s["id"]) and time.time() < end:
            time.sleep(0.02)
        self.assertFalse(r.busy(s["id"]))
        self.assertEqual(st.session(s["id"])["state"], "idle")
        items = st.items(s["id"])
        return prov.n, [i["text"] for i in items if i["type"] == "notice" and i["kind"] == "info"], items

    def test_empty_after_a_call_then_it_goes_on(self):
        n, notes, items = self.go([CALL, done("tool_calls")], [done()], [("text", "all done"), done()])
        self.assertEqual((n, notes, items[-1]["text"]), (3, [], "all done"))

    def test_always_empty(self):
        n, notes, _ = self.go([CALL, done("tool_calls")], [done()])
        self.assertEqual((n, len(notes)), (1 + EMPTY_TRIES, 1))
        self.assertIn("empty", notes[0])

    def test_only_thinking(self):
        n, notes, _ = self.go([("reasoning", "hmm"), done("length")])
        self.assertEqual(n, 2)
        self.assertIn("longest reply", notes[0])

    def test_the_filter_is_not_asked_again(self):
        n, notes, _ = self.go([done("content_filter")])
        self.assertEqual(n, 1)
        self.assertIn("content filter", notes[0])

    def test_text_that_breaks_off(self):
        for finish, kw, word in (("length", {}, "longest"), (None, {"broken_off": True}, "connection"), ("content_filter", {}, "filter")):
            n, notes, _ = self.go([("text", "and then"), done(finish, **kw)])
            self.assertEqual((n, len(notes)), (1, 1))
            self.assertIn(word, notes[0])

    def test_blanks_are_no_reply(self):
        n, _, items = self.go([("text", " \n"), done()], [("text", "\n"), ("text", "ok"), done()])
        self.assertEqual((n, [i["text"] for i in items if i["type"] == "message"]), (2, ["go", "\nok"]))

    def test_a_steer_during_a_cut_off_reply_is_answered(self):
        for last, tries in (([("text", "answer"), done()], 2), ([done()], 1 + EMPTY_TRIES)):
            prov = Script([("text", "and then"), done("length")], last)
            stream = prov.stream

            def steer(model, messages, tools, session_id=None, prov=prov, stream=stream):
                if prov.n == 0:
                    s = self.r.store.sessions()[0]
                    self.r.store.add_item(s["id"], self.r.active_turn[s["id"]], s["owner"], "message", {"role": "user", "text": "wait", "steered": True})
                yield from stream(model, messages, tools, session_id)
            prov.stream = steer
            n, notes, items = self.go(prov=prov)
            self.assertEqual(n, tries)
            self.assertIn("isn't complete", notes[0])
            self.assertTrue(items[-1].get("text") == "answer" or "empty" in notes[-1])

    def test_what_is_fine(self):
        self.assertEqual(self.go([("text", "hi"), done()])[:2], (1, []))
        self.assertEqual(self.go([("text", "hi"), done(None)])[:2], (1, []))        # a provider that never says why, but said it was over
        self.assertEqual(self.go([done()], notice=True)[:2], (1, []))               # woken, nothing to say
        self.assertEqual(self.go([CALL, done("tool_calls")], [done()], notice=True)[:2], (2, []))


if __name__ == "__main__":
    unittest.main()
