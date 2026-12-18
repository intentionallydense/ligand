"""Rolling memory: folding old history into first-person recalls, merging levels, and what the model sees."""
import atexit
import json
import os
import re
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
        self.markup = 0  # ... and of tool calls written instead of a memory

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
        if self.markup and "[ligand memory]" in last:
            self.markup -= 1
            yield ("text", '<tool_call>{"name": "bash", "arguments": {"command": "ls"}}</tool_call>')
            yield ("done", {"finish": "stop", "usage": None})
            return
        if "where things stand now" in last:
            facts = [int(n) for m in messages if m["role"] == "user" and isinstance(m["content"], str)
                     for n in re.findall(r"^fact (\d+):", m["content"], re.M)]
            yield ("text", f"Open, mine: none\nWaiting on the user: none\nClosed: none\nRelied on: newest fact {max(facts, default='-')} (read)")
            yield ("done", {"finish": "stop", "usage": None})
            return
        if "[ligand memory]" in last:
            seen = [m["content"] for m in messages if m["role"] == "user" and m["content"].split("]\n")[-1].startswith("fact ")]
            yield ("text", f"I remember: {'; '.join(seen) or 'merged'} ({last[:40]})")
        else:
            yield ("text", "ok")
        yield ("done", {"finish": "stop", "usage": None})


def due_at(runner, sid, chars):
    """Set the budget so that folding starts once the conversation takes `chars` more than an empty one."""
    base = runner.chars([runner.system_message(runner.store.session(sid))]) + len(json.dumps(runner.tool_schemas(), ensure_ascii=False))
    runner.fold_budget = round((base + chars) / M.CHARS_PER_TOKEN / M.HIGH)


class Memory(unittest.TestCase):
    def setUp(self):
        self.saved = {k: getattr(M, k) for k in ("RAW_KEEP_CHARS", "CHUNK_CHARS", "FANOUT", "KEEP_FINE", "LEDGER_ITEM")}
        M.LEDGER_ITEM = 60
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
        due_at(self.runner, self.sid, 3000)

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
        self.assertIn("From ligand, not the user", msgs[1]["content"])
        self.assertNotIn("?", msgs[1]["content"].split("\n")[0])      # told, not asked: it isn't a question to answer
        self.assertTrue(msgs[2]["content"].startswith("I remember"))
        # recent turns stay verbatim; the folded ones are gone from what the model sees
        flat = json.dumps(msgs)
        self.assertIn("fact 9", flat)
        self.assertNotIn('"fact 0: ', flat)
        # raw tail stays at or above the keep budget
        _, raw = M.split([it for it in self.store.items(self.sid)])
        self.assertGreater(sum(M._size(it) for it in raw), M.CHUNK_CHARS)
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

    def tokens(self, msgs):
        return self.runner.limits(self.store.session(self.sid)).tokens(
            self.runner.chars(msgs) + len(json.dumps(self.runner.tool_schemas(), ensure_ascii=False)))

    def test_rail(self):
        due_at(self.runner, self.sid, 4000)
        for i in range(30):
            self.turn(i)
        msgs = self.runner.messages(self.store.session(self.sid))   # nothing folded yet
        self.assertIn("aren't folded into memory yet", json.dumps(msgs))
        self.assertIn("fact 29", json.dumps(msgs))
        self.assertLessEqual(self.tokens(msgs), self.runner.fold_budget)
        self.check_valid(msgs)

    def test_rail_counts_what_is_sent(self):
        due_at(self.runner, self.sid, 15_000)
        self.long_turn(12, size=6000)     # recent outputs in full: _size would count each as ~4k
        msgs = self.runner.messages(self.store.session(self.sid))
        self.assertLessEqual(self.tokens(msgs), self.runner.fold_budget)
        self.check_valid(msgs)

    def test_internal_handle_reserved(self):
        with self.assertRaises(ValueError):
            self.store.add_participant("ligand", "human", "Someone")
        p = self.store.internal_agent()
        self.assertTrue(p["internal"])
        self.assertEqual(self.store.internal_agent()["id"], p["id"])


class WhereThingsStand(unittest.TestCase):
    """Memories say what happened and how it is known; what is open lives in one note, rewritten at each pass with the
    newest history in view (a real session's memories kept listing as owed what it had long done: 2026-12-18 audit)."""
    setUp, tearDown, turn, long_turn, fold_all, check_valid = (
        Memory.setUp, Memory.tearDown, Memory.turn, Memory.long_turn, Memory.fold_all, Memory.check_valid)

    def test_the_prompts(self):
        for p in (M.L1_PROMPT, M.LN_PROMPT):
            self.assertNotIn("unresolved", p)
            self.assertNotIn("open problems", p)
            self.assertIn("Don't list open, pending or owed items", p)
        self.assertIn("guess", M.L1_PROMPT)
        self.assertIn("only if your own message above says it", M.L1_PROMPT)
        self.assertIn("what the user said stays theirs", M.LN_PROMPT)
        for h in ("Open, mine:", "Waiting on the user:", "Closed:", "Relied on:", "(my inference)"):
            self.assertIn(h, M.STATE_PROMPT)

    def test_a_note_at_the_end_of_each_pass(self):
        for i in range(10):
            self.turn(i)
        self.fold_all()
        mem = self.store.session(self.sid)["memory"]
        self.assertIsNone(mem.get("pass"))
        state = mem["state"]
        self.assertEqual(state["turn"], 10)
        self.assertIn("newest fact 9", state["text"])   # written with the newest raw turn in view, not only the old stretch
        asked = [c for c in self.scribe.calls if "where things stand now" in c[-1]["content"]]
        self.assertEqual(len(asked), 1)
        self.assertNotIn("replaces your previous note (", asked[0][-1]["content"])
        msgs = self.runner.messages(self.store.session(self.sid))
        self.check_valid(msgs)
        at = next(i for i, m in enumerate(msgs) if m["content"] == state["text"])
        self.assertIn("where things stood at user turn 10 (", msgs[at - 1]["content"])
        self.assertRegex(msgs[at - 1]["content"], r"The history below starts at user turn \d+, so turns \d+-10 in it were already in view")
        self.assertIn("the newer wins", msgs[at - 1]["content"])
        last_memory = max(i for i, m in enumerate(msgs) if str(m["content"]).startswith("I remember"))
        first_raw = next(i for i, m in enumerate(msgs) if m["role"] == "user" and "\nfact " in str(m["content"])
                         and not str(m["content"]).startswith("[ligand memory]"))
        self.assertLess(last_memory, at)
        self.assertLess(at, first_raw)
        # the next pass rewrites it, and is told about the one it replaces
        for i in range(10, 20):
            self.turn(i)
        self.fold_all()
        state2 = self.store.session(self.sid)["memory"]["state"]
        self.assertEqual(state2["turn"], 20)
        self.assertIn("newest fact 19", state2["text"])
        asked = [c for c in self.scribe.calls if "where things stand now" in c[-1]["content"]][-1]
        self.assertIn("(from turn 10, below)", asked[-1]["content"])
        self.assertIn("Your previous note, from user turn 10:\n" + state["text"], asked[-1]["content"])
        # ... and not where it goes in a request, under memories newer than it
        self.assertNotIn("where things stood at user turn", json.dumps(asked[:-1]))
        flat = json.dumps(self.runner.messages(self.store.session(self.sid)))
        self.assertEqual(flat.count("where things stood at user turn"), 1)
        self.assertNotIn("newest fact 9 ", flat)
        # the fold calls themselves never see the note: it is newer than what they write about
        folds = [c for c in self.scribe.calls if "is about to leave your context" in c[-1]["content"]]
        self.assertTrue(folds)
        self.assertFalse([c for c in folds if "where things stood" in json.dumps(c)])

    def test_no_new_memories_no_new_note(self):
        for i in range(10):
            self.turn(i)
        self.fold_all()
        n = len(self.scribe.calls)
        self.assertFalse(self.runner.folder.fold_once(self.sid))
        self.assertEqual(len(self.scribe.calls), n)

    def test_a_failed_note_keeps_the_memories_and_the_old_note(self):
        for i in range(10):
            self.turn(i)
        self.fold_all()
        old = self.store.session(self.sid)["memory"]["state"]
        for i in range(10, 20):
            self.turn(i)
        good = self.scribe.stream

        def stream(model, messages, tools, session_id=None):
            if "where things stand now" in messages[-1]["content"]:
                raise RuntimeError("provider down")
            yield from good(model, messages, tools, session_id)
        self.scribe.stream = stream
        self.fold_all()
        mem = self.store.session(self.sid)["memory"]
        self.assertIsNone(mem.get("pass"))              # the pass still ended
        self.assertEqual(mem["state"], old)
        self.assertTrue(mem.get("last_fold_error"))
        self.assertIn("I remember", json.dumps(self.runner.messages(self.store.session(self.sid))))
        # the memories outran the note, so the next look writes one, though nothing is due for folding
        self.scribe.stream = good
        self.assertFalse(self.runner.folder.fold_once(self.sid))
        mem = self.store.session(self.sid)["memory"]
        self.assertEqual(mem["state"]["turn"], 20)
        self.assertFalse(M.Folder.outran(mem, self.store.items(self.sid)))
        n = len(self.scribe.calls)
        self.runner.folder.fold_once(self.sid)
        self.assertEqual(len(self.scribe.calls), n)      # ... once

    def test_sessions_from_before_get_a_note(self):
        for i in range(10):
            self.turn(i)
        self.fold_all()
        self.store.update_memory(self.sid, {"state": None})   # memories made before notes existed
        self.runner.folder.fold_once(self.sid)
        self.assertEqual(self.store.session(self.sid)["memory"]["state"]["turn"], 10)

    def test_a_tool_call_is_no_memory(self):
        for i in range(10):
            self.turn(i)
        self.scribe.markup = 1
        self.assertTrue(self.runner.folder.fold_once(self.sid))   # asked again, as plain text
        self.assertTrue(self.scribe.calls[-1][-1]["content"].endswith("not a tool call."))
        recalls = [it for it in self.store.items(self.sid) if it["type"] == "recall"]
        self.assertFalse([r for r in recalls if "<tool_call>" in r["text"]])
        self.scribe.markup = 2
        with self.assertRaisesRegex(M.FoldError, "tool call"):
            while self.runner.folder.fold_once(self.sid):
                pass
        for text in ('{"name": "read", "arguments": {}}', '```json\n{"tool": "bash"}\n```', '<invoke name="x">',
                     '[TOOL_CALLS] [{"name": "x"}]', 'functions.bash({"cmd": 1})',
                     'Let me check git status first.\n<tool_call>{"name": "bash"}</tool_call>',
                     'First I need the file.\n<function=bash>\n<parameter=command>ls</parameter>\n</function>',
                     '\n\n<\uff5cDSML\uff5c calls>\n<\uff5cDSML\uff5c invoke name="bash">'):   # DeepSeek's, seen 2026-12-18
            self.assertTrue(M.tool_markup(text), text)
        for text in ("I read the file and the user asked for <function> tags.", "I remember the user's JSON {\"name\": 1}.",
                     'I fixed `<parameter name="cmd">` handling in the parser (read: tests pass).',
                     "I wrote functions.bash(x) in the docs, as the user asked."):
            self.assertFalse(M.tool_markup(text), text)

    def test_shortened_outputs_are_labelled_as_shortened_only_here(self):
        due_at(self.runner, self.sid, 3000)
        for i in range(10):
            self.turn(i, tool=True, out=9000)
        self.fold_all()
        folds = [c for c in self.scribe.calls if "is about to leave your context" in c[-1]["content"]]
        flat = json.dumps(folds[0])
        self.assertIn("more chars left out only here, for writing this memory: you saw all of it at the time", flat)

    def test_a_memory_ends_at_a_user_turn_when_one_is_near(self):
        raw = []
        for t in range(3):
            raw.append({"type": "message", "role": "user", "text": "u"})
            for k in range(6):
                raw += [{"type": "message", "role": "assistant", "text": "a"},
                        {"type": "tool_call", "call_id": f"{t}{k}", "tool": "bash", "args": {}},
                        {"type": "tool_result", "call_id": f"{t}{k}", "text": "o"}]
        bounds = M.boundaries([{**it, "seq": i} for i, it in enumerate(raw)])
        pos = [100 * i for i in range(len(raw))]      # every item 100 chars
        took = pos
        users = [i for i, it in enumerate(raw) if M.is_user(it)]
        # a chunk of 500: the first big-enough step is mid-turn (item 5), the next user turn starts at item 19
        e = M.ends(raw, bounds, pos, took, 500)
        self.assertEqual(e[0], users[1])
        self.assertEqual(e[1], next(b for b in bounds if pos[b] >= 500))
        # a user turn further than TURN_CHUNK_MAX chunks away: cut mid-turn
        self.assertEqual(M.ends(raw, bounds, pos, took, 300)[0], next(b for b in bounds if pos[b] >= 300))
        self.assertNotIn(users[1], M.ends(raw, bounds, pos, took, 300))

    def test_one_long_turn_and_short_turns_after_it(self):
        self.long_turn(6, size=300)
        for i in range(12):
            self.turn(i)
        self.fold_all()
        items = self.store.items(self.sid)
        users = {it["seq"] for it in items if M.is_user(it)}
        firsts = [r["from_seq"] for r in items if r["type"] == "recall" and r["level"] == 1]
        self.assertTrue(firsts)
        self.assertTrue(all(f in users for f in firsts), "every level-1 memory starts at a user message")


if __name__ == "__main__":
    unittest.main(verbosity=2)
