"""Rolling memory: folding old history into first-person recalls, merging levels, and what the model sees."""
import atexit
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import memory as M  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402


def tmpdir() -> str:
    """A temp dir that is gone when the test run ends (/tmp may be RAM)."""
    d = tempfile.mkdtemp()
    atexit.register(shutil.rmtree, d, ignore_errors=True)
    return d


class Scribe:
    """Fake model: answers memory requests with a recognisable recall; records what it was sent."""
    def __init__(self):
        self.calls = []
        self.fail = False
        self.empty = 0   # number of empty replies to give before answering

    def stream(self, model, messages, tools, session_id=None):
        self.calls.append(messages)
        if self.fail:
            raise RuntimeError("provider down")
        last = messages[-1]["content"]
        if self.empty and "[ligand memory]" in last:
            self.empty -= 1
            yield ("reasoning", "thinking only")
            yield ("done", {"finish": "stop", "usage": None})
            return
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
        self.store = Store(tmpdir())
        self.addCleanup(self.store.close)
        self.human, _ = self.store.add_participant("s", "human", "S")
        self.agent, _ = self.store.add_participant("f", "agent", "F", "m", "ligand")
        self.scribe = Scribe()
        self.runner = Runner(self.store, {"p": self.scribe}, {"m": "p"},
                             house_rules=os.path.join(self.store.dir, "no-house-rules.md"))   # hermetic
        self.sid = new_id("ses")
        self.store.create_session({"id": self.sid, "title": "t", "agent": self.agent["id"], "model": "m",
                                   "placement": {"kind": "tin", "path": "/tmp"}, "mode": "bypass",
                                   "state": "idle", "updated": now(), "created": now()}, self.human["id"])

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(M, k, v)

    def turn(self, i, size=500, tool=False, out=300):
        t = self.store.create_turn({"id": new_id("trn"), "session": self.sid, "actor": self.human["id"],
                                    "client_id": f"c{i}", "started": now(), "ended": None})
        st, ag = self.store, self.agent["id"]
        st.add_item(self.sid, t["id"], self.human["id"], "message", {"role": "user", "text": f"fact {i}: " + "u" * size})
        if tool:
            st.add_item(self.sid, t["id"], ag, "tool_call", {"call_id": f"k{i}", "tool": "bash", "args": {"command": "x"}})
            st.add_item(self.sid, t["id"], ag, "tool_result", {"call_id": f"k{i}", "ok": True, "summary": "s",
                                                               "text": "o" * out})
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

    def long_turn(self, steps, size=600):
        """One user message, then many tool steps (an autonomous agent)."""
        t = self.store.create_turn({"id": new_id("trn"), "session": self.sid, "actor": self.human["id"],
                                    "client_id": "long", "started": now(), "ended": None})
        st, ag = self.store, self.agent["id"]
        st.add_item(self.sid, t["id"], self.human["id"], "message", {"role": "user", "text": "fact L: do the big job"})
        for k in range(steps):
            st.add_item(self.sid, t["id"], ag, "message", {"role": "assistant", "text": f"step {k}"})
            st.add_item(self.sid, t["id"], ag, "tool_call", {"call_id": f"L{k}", "tool": "bash", "args": {"command": "x"}})
            st.add_item(self.sid, t["id"], ag, "tool_result", {"call_id": f"L{k}", "ok": True, "summary": "s",
                                                               "text": "o" * size})
        st.end_turn(t["id"])

    def check_valid(self, msgs):
        roles = [m["role"] for m in msgs]
        self.assertEqual(roles[0], "system")
        for a, b in zip(roles[1:], roles[2:]):
            self.assertFalse(a == b and a in ("user", "assistant"), roles)
        for i, m in enumerate(msgs):
            for j, c in enumerate(m.get("tool_calls") or []):
                self.assertEqual(msgs[i + 1 + j].get("tool_call_id"), c["id"])

    def test_dangling_call_does_not_block_folding(self):
        t = self.store.create_turn({"id": new_id("trn"), "session": self.sid, "actor": self.human["id"],
                                    "client_id": "x", "started": now(), "ended": None})
        self.store.add_item(self.sid, t["id"], self.human["id"], "message", {"role": "user", "text": "fact X"})
        self.store.add_item(self.sid, t["id"], self.agent["id"], "tool_call",
                            {"call_id": "dangle", "tool": "bash", "args": {"command": "sleep 99"}})
        self.store.end_turn(t["id"])   # interrupted: no result ever
        for i in range(20):
            self.turn(i)
        self.assertGreater(self.fold_all(), 1)
        self.check_valid(self.runner.messages(self.store.session(self.sid)))

    def test_long_autonomous_turn_folds_mid_turn(self):
        self.long_turn(30)
        self.assertGreater(self.fold_all(), 0)
        msgs = self.runner.messages(self.store.session(self.sid))
        self.check_valid(msgs)
        flat = json.dumps(msgs)
        self.assertIn("continuing user turn 1", flat)     # the request is restated before the mid-turn tail
        self.assertIn("fact L: do the big job", flat)      # verbatim
        # the fold request itself also starts from the user's words
        self.assertTrue(any("fact L" in json.dumps(c) for c in self.scribe.calls))

    def test_empty_reply_retried_then_error(self):
        for i in range(10):
            self.turn(i)
        self.scribe.empty = 1
        self.assertTrue(self.runner.folder.fold_once(self.sid))   # retried once, then succeeded
        self.scribe.empty = 2
        with self.assertRaises(M.FoldError):
            while self.runner.folder.fold_once(self.sid):
                pass

    def test_ledger_keeps_user_words(self):
        for i in range(12):
            self.turn(i)
        self.fold_all()
        msgs = self.runner.messages(self.store.session(self.sid))
        first_q = msgs[1]["content"]
        self.assertIn("verbatim", first_q)
        self.assertIn("fact 0: ", first_q)
        self.check_valid(msgs)

    def test_elision_stable_across_fold(self):
        from ligand import loop
        for i in range(19):
            self.turn(i, size=100, tool=True, out=1500)
        before = self.runner.messages(self.store.session(self.sid))
        full_before = {m["tool_call_id"] for m in before if m["role"] == "tool" and "elided" not in m["content"]}
        self.runner.folder.fold_once(self.sid)
        after = self.runner.messages(self.store.session(self.sid))
        full_after = {m["tool_call_id"] for m in after if m["role"] == "tool" and "elided" not in m["content"]}
        self.assertTrue(any(m["role"] == "tool" and "elided" in m["content"] for m in before))
        self.assertTrue([it for it in self.store.items(self.sid) if it["type"] == "recall"])
        self.assertTrue(full_after <= full_before, (full_before, full_after))

    def test_hard_cap(self):
        saved = M.HARD_CHARS
        M.HARD_CHARS = 5000
        self.addCleanup(setattr, M, "HARD_CHARS", saved)
        for i in range(30):
            self.turn(i)
        msgs = self.runner.messages(self.store.session(self.sid))   # nothing folded yet
        self.assertIn("aren't folded into memory yet", json.dumps(msgs))
        self.assertLess(sum(len(m.get("content") or "") for m in msgs), 9000)
        self.check_valid(msgs)

    def test_hard_cap_counts_what_is_sent(self):
        saved = M.HARD_CHARS
        M.HARD_CHARS = 20000
        self.addCleanup(setattr, M, "HARD_CHARS", saved)
        self.long_turn(12, size=6000)     # recent, unelided outputs: _size would count each as ~4k
        msgs = self.runner.messages(self.store.session(self.sid))
        self.assertLessEqual(sum(len(m.get("content") or "") for m in msgs), M.HARD_CHARS + 2000)
        self.check_valid(msgs)

    def test_internal_handle_reserved(self):
        with self.assertRaises(ValueError):
            self.store.add_participant("ligand", "human", "Someone")
        p = self.store.internal_agent()
        self.assertTrue(p["internal"])
        self.assertEqual(self.store.internal_agent()["id"], p["id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
