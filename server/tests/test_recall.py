"""session_recall's search: words match however they are joined, and the message being answered is left out."""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
from ligand import loop  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402
from test_e2e import tmpdir  # noqa: E402


class Pattern(unittest.TestCase):
    def finds(self, query, text):
        return bool(loop._recall_pattern(query).search(text))

    def test_joins_are_alike_in_both_directions(self):
        forms = ["feature flag", "feature_flag", "feature-flag", "feature.flag", "feature/flag", "featureFlag", "FeatureFlag",
                 "FEATURE_FLAG", "feature  flag", "feature\nflag"]
        for q in forms:
            for text in forms:
                self.assertTrue(self.finds(q, f"x: {text}=1"), (q, text))

    def test_acronyms_and_digits(self):
        self.assertTrue(self.finds("http server", "class HTTPServer:"))
        self.assertTrue(self.finds("HTTPServer", "http_server"))
        self.assertTrue(self.finds("s3 prefix", "invoice_S3_prefix"))
        self.assertTrue(self.finds("v2 host", "v2Host"))

    def test_everything_found_literally_is_still_found(self):
        for q, text in [("settings.yaml", "config/settings.yaml:28"), ("/var/journal", "ls /var/journal"), ("QX-5260", "qx-5260"),
                        ("FooBar", "foobar"), ("foobar", "FooBar"), ("s3://acme", "cp s3://acme/x"), ("a(b)*", "a(b)*c"),
                        ("--", "git --help"), ("_", "a_b"), ("eature", "Feature"), ("def f(self", "def f(self, x)"),
                        ("Übersicht", "die übersicht"), ("a -", "a - b"), ("$x.y", "$x.y")]:
            self.assertIn(q.lower(), text.lower())
            self.assertTrue(self.finds(q, text), (q, text))

    def test_words_are_not_glued_or_reordered(self):
        for q, text in [("feature flag", "featureflag"), ("feature flag", "flag feature"), ("feature flag", "feature x flag"),
                        ("a.b", "acb"), ("--", "a b")]:
            self.assertFalse(self.finds(q, text), (q, text))

    def test_fast_on_a_big_output(self):
        t0 = time.time()
        self.assertFalse(self.finds("a b-c_dEf", "a_-. /" * 200_000 + "aB" * 200_000))
        self.assertLess(time.time() - t0, 5)


class Recall(unittest.TestCase):
    def setUp(self):
        self.store = Store(tmpdir())
        self.addCleanup(self.store.close)
        self.human, _ = self.store.add_participant("u", "human", "U")
        self.agent, _ = self.store.add_participant("a", "agent", "A", "stub", "ligand")
        self.runner = loop.Runner(self.store, {"stub": None}, {"stub": "stub"})
        self.sid = new_id("ses")
        self.store.create_session({"id": self.sid, "title": "t", "agent": self.agent["id"], "model": "stub",
                                   "placement": {"kind": "tin", "path": "/tmp"}, "mode": "bypass", "state": "idle",
                                   "updated": now(), "created": now()}, self.human["id"])

    def turn(self, text, output=None):
        t = self.store.create_turn({"id": new_id("trn"), "session": self.sid, "actor": self.human["id"],
                                    "client_id": new_id("c"), "started": now(), "ended": None})
        self.add(t, "message", role="user", text=text)
        if output:
            cid = new_id("call")
            self.add(t, "tool_call", call_id=cid, tool="bash", args={"command": "x"})
            self.add(t, "tool_result", call_id=cid, ok=True, summary="exit 0", text=output)
        return t

    def add(self, t, type_, **body):
        return self.store.add_item(self.sid, t["id"], self.agent["id"], type_, body)

    def recall(self, query):
        return loop.SESSION_TOOLS["session_recall"][1](self.runner, self.store.session(self.sid), query=query).text

    def test_key_found_by_its_words_and_the_question_left_out(self):
        self.add(self.turn("Please tidy up.", "a.yaml:1: feature_flag_for_the_new_UI: on"), "message", role="assistant", text="Done.")
        t = self.turn("What is the feature flag for the new UI?")
        self.assertIn("2 matches", self.recall("feature flag"))   # no turn is running: it is history like the rest
        self.runner.active_turn[self.sid] = t["id"]
        got = self.recall("feature flag")
        self.assertIn("1 matches", got)
        self.assertIn("feature_flag_for_the_new_UI: on", got)
        self.assertIn("no matches", self.recall("What is the"))

    def test_steered_and_queued_messages_of_the_turn_too_but_no_earlier_ones(self):
        self.turn("earlier zebra")
        t = self.turn("zebra now")
        self.turn("queued zebra, answered together with it")
        self.add(t, "message", role="user", text="steered zebra", steered=True)
        self.add(t, "message", role="assistant", text="the zebra, I see")
        self.runner.active_turn[self.sid] = t["id"]
        got = self.recall("zebra")
        self.assertIn("2 matches", got)
        self.assertIn("earlier zebra", got)
        self.assertIn("the zebra, I see", got)

    def test_a_turn_without_a_message_hides_nothing(self):   # woken by a background job
        self.turn("earlier zebra")
        t = self.store.create_turn({"id": new_id("trn"), "session": self.sid, "actor": self.agent["id"], "client_id": None,
                                    "started": now(), "ended": None})
        self.runner.active_turn[self.sid] = t["id"]
        self.assertIn("earlier zebra", self.recall("zebra"))
        self.add(t, "tool_call", call_id="c9", tool="bash", args={"command": "x"})
        self.assertIn("earlier zebra", self.recall("zebra"))

    def test_searched_after_all_when_the_rail_shortened_it(self):   # its stub says "session_recall has them"
        t = self.turn("a long paste, zebra")
        self.runner.active_turn[self.sid] = t["id"]
        self.assertIn("no matches", self.recall("zebra"))
        for rail in ({"cap": 1000}, {"from_seq": 5}, {"upto": 5}):
            self.store.update_memory(self.sid, {"rail": {**rail, "budget": 1}})
            self.assertIn("a long paste, zebra", self.recall("zebra"))


if __name__ == "__main__":
    unittest.main()
