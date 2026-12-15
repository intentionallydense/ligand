"""Archiving a session: a human's marker for where the UI lists it."""
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand.loop import Runner  # noqa: E402
from ligand.server import Api  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402
from tests.test_context import Scribe  # noqa: E402


class Archive(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.store = Store(os.path.join(self.tmp, "db"))
        self.addCleanup(self.store.close)
        self.human, _ = self.store.add_participant("sylvia", "human", "S")
        self.agent = self.store.internal_agent()
        self.runner = Runner(self.store, {"p": Scribe()}, {"m": "p"})
        self.runner.start_turn = lambda *a, **k: None
        self.api = Api(self.store, self.runner, [{"id": "m"}])
        self.sid = new_id("ses")
        self.store.create_session({
            "id": self.sid, "title": "t", "owner": self.human["id"], "participants": [self.human["id"], self.agent["id"]],
            "agent": self.agent["id"], "model": "m", "placement": {"kind": "tin", "path": self.tmp}, "mode": "bypass",
            "grants": [], "state": "idle", "backoff_until": None, "taint": False, "created": now(), "updated": now()},
            self.human["id"])

    def patch(self, body, me=None):
        return self.api.patch_session(me or self.human, body, {}, self.sid)

    def say(self, me):
        return self.api.post_input(me, {"text": "hi", "client_id": new_id("c")}, {}, self.sid)

    def test_archive_and_back(self):
        code, s = self.patch({"archived": True})
        self.assertEqual((code, s["archived"]["by"]), (200, self.human["id"]))
        self.assertTrue(self.api.list_sessions(self.human, {}, {})[1]["sessions"][0]["archived"])
        again = self.patch({"archived": True})[1]   # repeating it changes nothing, not even `updated`
        self.assertEqual((again["archived"], again["updated"]), (s["archived"], s["updated"]))
        self.assertIsNone(self.patch({"archived": False})[1]["archived"])

    def test_refusals(self):
        self.assertEqual(self.patch({"archived": True}, self.agent)[0], 403)
        self.assertEqual(self.patch({"archived": "yes"})[0], 400)
        self.assertFalse(self.store.session(self.sid).get("archived"))

    def test_while_running_but_nothing_else(self):
        self.runner.active[self.sid] = object()
        self.assertEqual(self.patch({"archived": True})[0], 200)
        self.assertEqual(self.patch({"archived": False, "title": "x"})[0], 409)
        self.assertTrue(self.store.session(self.sid)["archived"])

    def test_only_a_human_message_brings_it_back(self):
        self.patch({"archived": True})
        self.assertEqual(self.say(self.agent)[0], 202)
        self.assertTrue(self.store.session(self.sid)["archived"])
        self.assertEqual(self.say(self.human)[0], 202)
        self.assertIsNone(self.store.session(self.sid)["archived"])


if __name__ == "__main__":
    unittest.main()
