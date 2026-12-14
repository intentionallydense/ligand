"""Rolling memory: folding old history into first-person recalls, merging levels, and what the model sees."""
import json
import os
import sys
import tempfile
import time
import unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import memory as M  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402


class Scribe:
    """Fake model: answers memory requests with a recognisable recall; records what it was sent."""
    def __init__(self):
        self.calls = []
        self.fail = False

    def stream(self, model, messages, tools, session_id=None):
        self.calls.append(messages)
        if self.fail:
            raise RuntimeError("provider down")
        last = messages[-1]["content"]
        if "[ligand memory]" in last:
            seen = [m["content"] for m in messages if m["role"] == "user" and m["content"].startswith("fact ")]
            yield ("text", f"I remember: {'; '.join(seen) or 'merged'} ({last[:40]})")
        else:
            yield ("text", "ok")
        yield ("done", {"finish": "stop", "usage": None})


class Memory(unittest.TestCase):
    def setUp(self):
        self.saved = {k: getattr(M, k) for k in ("RAW_KEEP_CHARS", "CHUNK_CHARS", "FANOUT", "KEEP_FINE")}
        M.RAW_KEEP_CHARS, M.CHUNK_CHARS, M.FANOUT, M.KEEP_FINE = 2000, 1000, 3, 1
        self.store = Store(tempfile.mkdtemp())
        self.human, _ = self.store.add_participant("s", "human", "S")
        self.agent, _ = self.store.add_participant("f", "agent", "F", "m", "ligand")
        self.scribe = Scribe()
        self.runner = Runner(self.store, {"p": self.scribe}, {"m": "p"})
        self.sid = new_id("ses")
        self.store.create_session({"id": self.sid, "title": "t", "agent": self.agent["id"], "model": "m",
                                   "placement": {"kind": "tin", "path": "/tmp"}, "mode": "bypass",
                                   "state": "idle", "updated": now(), "created": now()}, self.human["id"])

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(M, k, v)

    def turn(self, i, size=500, tool=False):
        t = self.store.create_turn({"id": new_id("trn"), "session": self.sid, "actor": self.human["id"],
                                    "client_id": f"c{i}", "started": now(), "ended": None})
        st, ag = self.store, self.agent["id"]
        st.add_item(self.sid, t["id"], self.human["id"], "message", {"role": "user", "text": f"fact {i}: " + "u" * size})
        if tool:
            st.add_item(self.sid, t["id"], ag, "tool_call", {"call_id": f"k{i}", "tool": "bash", "args": {"command": "x"}})
            st.add_item(self.sid, t["id"], ag, "tool_result", {"call_id": f"k{i}", "ok": True, "summary": "s",
                                                               "text": "o" * 300})
        st.add_item(self.sid, t["id"], ag, "message", {"role": "assistant", "text": f"answer {i}"})
        st.end_turn(t["id"])

    def fold_all(self):
        n = 0
        while self.runner.folder.fold_once(self.sid):
            n += 1
        return n

    def test_folds_oldest_into_first_person_recall(self):
        for i in range(10):
            self.turn(i, tool=(i % 2 == 0))
        self.assertGreater(self.fold_all(), 0)
        recalls = [it for it in self.store.items(self.sid) if it["type"] == "recall"]
        self.assertTrue(recalls)
        self.assertEqual(recalls[0]["from_turn"], 1)
        self.assertIn("fact 0", recalls[0]["text"])
        # the memory call used the session's own model and saw no tools
        self.assertTrue(all(c[0]["role"] == "system" for c in self.scribe.calls))
        msgs = self.runner.messages(self.store.session(self.sid))
        self.assertEqual(msgs[1]["role"], "user")
        self.assertIn("What do you remember", msgs[1]["content"])
        self.assertTrue(msgs[2]["content"].startswith("I remember"))
        # recent turns stay verbatim; the folded ones are gone from what the model sees
        flat = json.dumps(msgs)
        self.assertIn("fact 9", flat)
        self.assertNotIn('"fact 0: ', flat)
        # raw tail stays at or above the keep budget
        _, raw = M.split([it for it in self.store.items(self.sid)])
        self.assertGreaterEqual(sum(M._size(it) for it in raw), M.RAW_KEEP_CHARS)
        # every tool call still has its result right after it
        for i, m in enumerate(msgs):
            for c in m.get("tool_calls") or []:
                self.assertIn(c["id"], [x.get("tool_call_id") for x in msgs[i + 1:i + 1 + len(m["tool_calls"])]])

    def test_levels_merge_and_tile(self):
        for i in range(40):
            self.turn(i)
        self.fold_all()
        items = self.store.items(self.sid)
        recalls = [it for it in items if it["type"] == "recall"]
        self.assertTrue(any(r["level"] == 2 for r in recalls), [r["level"] for r in recalls])
        sel = M.select(recalls)
        for a, b in zip(sel, sel[1:]):   # selected recalls tile without overlap, oldest first
            self.assertLess(a["to_seq"], b["from_seq"])
        self.assertEqual(sel[0]["from_turn"], 1)
        msgs = self.runner.messages(self.store.session(self.sid))
        roles = [m["role"] for m in msgs[1:]]
        for a, b in zip(roles, roles[1:]):
            self.assertFalse(a == b == "assistant")

    def test_provider_failure_waits_no_fallback(self):
        for i in range(10):
            self.turn(i)
        self.scribe.fail = True
        with self.assertRaises(RuntimeError):
            self.runner.folder.fold_once(self.sid)
        self.assertFalse([it for it in self.store.items(self.sid) if it["type"] == "recall"])
        self.scribe.fail = False
        self.assertTrue(self.runner.folder.fold_once(self.sid))

    def test_small_session_untouched(self):
        for i in range(2):
            self.turn(i)
        self.assertEqual(self.fold_all(), 0)

    def test_kick_runs_in_background(self):
        for i in range(10):
            self.turn(i)
        self.runner.folder.kick(self.sid)
        t0 = time.time()
        while time.time() - t0 < 5 and not [it for it in self.store.items(self.sid) if it["type"] == "recall"]:
            time.sleep(0.05)
        self.assertTrue([it for it in self.store.items(self.sid) if it["type"] == "recall"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
