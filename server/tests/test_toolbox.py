"""A session's toolbox, and how long outputs are shown (docs/wire.md, Toolbox / Long outputs)."""
import json
import os
import shutil
import tempfile
import time
import unittest

from ligand import sandbox as SB
from ligand import shape as SH
from ligand import toolbox as TB
from ligand import tools as T
from ligand.loop import Runner
from ligand.store import Store, new_id, now


class Shape(unittest.TestCase):
    def test_kinds(self):
        rows = [{"id": i, "name": "x", "tags": [1, 2]} for i in range(50)]
        for text, want in (
                (json.dumps(rows), "JSON array of 50 items; the first has id (number), name (string), tags (array of 2)"),
                (json.dumps({"a": {"b": 1}}) + "\n[exit 1]", "JSON object with 1 keys: a (object of 1)"),
                (json.dumps({"items": rows}), "items (array of 50 objects with id, name, tags)"),
                ("\n".join(map(json.dumps, rows)), "JSON Lines, 50 rows; the first has id"),
                ("date,shop,amount\n" + "2026-12-01,kiosk,3\n" * 40, "CSV, about 40 rows. Columns: date, shop, amount"),
                ("a\tb\tc\n" + "1\t2\t3\n" * 9, "TSV, about 9 rows"),
                ("# One\nx\n## Two\ny\n# Three\n", "headings: One (line 1); Two (line 3); Three (line 5)"),
                ("ok\n" * 9 + "ERROR: no\n", "1 line mentions an error or failure: line 10"),
                ("Well, yes, I think so.\nAnd, no, not that.\nOr, hm, maybe.\nSo, fine, then.\n", "text"),
                ("{" * 5000, "the longest line has 5000"), ("", "text")):
            self.assertIn(want, SH.describe(text))
        self.assertEqual(SH.describe("[" * 100_000)[:4], "text")   # too deep for the parser

    def test_preview_shows_both_ends(self):
        p = SH.preview("\n".join(f"row {i}" for i in range(1, 5001)), "the file /f", 400, 400)
        self.assertIn("5000 lines", p)
        self.assertIn("the file /f", p)
        self.assertIn("\nrow 1\n", p)
        self.assertTrue(p.endswith("row 5000"))
        self.assertLess(len(p), 1500)
        one = SH.preview("x" * 100_000, "the file /f", 400, 400)
        self.assertLess(len(one), 1000)


class About(unittest.TestCase):
    def test_top_comment(self):
        for text, want in (("#!/bin/sh\n# Counts rows.\n# use: rows FILE\n\nwc -l $1\n", "Counts rows.\nuse: rows FILE"),
                           ('#!/usr/bin/env python3\n"""Plots it.\n\nuse: p.py X"""\nimport os\n', "Plots it.\n\nuse: p.py X"),
                           ("// Sorts.\nlet a", "Sorts."), ("/* A\n * B\n */\nx", "A\nB"), ("echo hi\n", ""), ("", "")):
            self.assertEqual(TB.about(text), want)
        self.assertLessEqual(len(TB.about("# " + "x" * 9000)), TB.NOTE_MAX + 1)


class Fake:
    """Runs the commands it is given, one per step, and keeps what it was sent."""
    def __init__(self, *cmds):
        self.cmds, self.seen = list(cmds), []

    def stream(self, model, messages, tools, session_id=None, **kw):
        self.seen.append(json.loads(json.dumps(messages)))
        if self.cmds:
            yield ("tool_call", {"id": f"c{time.time_ns()}", "name": "bash",
                                 "arguments": json.dumps({"command": self.cmds.pop(0)})})
        else:
            yield ("text", "done")
        yield ("done", {"finish": "stop", "usage": None})


class InSession(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(setattr, TB, "ROOT", TB.ROOT)
        TB.ROOT = os.path.join(self.tmp, "boxes")
        self.store = Store(os.path.join(self.tmp, "db"))
        self.addCleanup(self.store.close)
        self.human, _ = self.store.add_participant("sylvia", "human", "S")
        self.sid = new_id("ses")
        ag = self.store.internal_agent()
        self.store.create_session({"id": self.sid, "title": "t", "agent": ag["id"], "model": "m", "mode": "bypass",
                                   "participants": [self.human["id"], ag["id"]], "state": "idle", "updated": now(),
                                   "created": now(), "placement": {"kind": "tin", "path": self.tmp}}, self.human["id"])

    def say(self, text, *cmds):
        self.model = Fake(*cmds)
        r = Runner(self.store, {"p": self.model}, {"m": "p"}, house_rules=os.path.join(self.tmp, "none"))
        r.jobs.root = os.path.join(self.tmp, "cache")
        r.project.state.kick = lambda sid: None
        r.folder.kick = lambda *a, **k: None
        t = self.store.create_turn({"id": new_id("trn"), "session": self.sid, "actor": self.human["id"],
                                    "client_id": new_id("cli"), "started": now(), "ended": None})
        self.store.add_item(self.sid, t["id"], self.human["id"], "message", {"role": "user", "text": text})
        self.assertTrue(r.start_turn(self.sid, t))
        end = time.time() + 20
        while r.busy(self.sid) and time.time() < end:
            time.sleep(0.02)
        self.assertFalse(r.busy(self.sid))
        return [i for i in self.store.items(self.sid) if i["turn"] == t["id"]]

    def test_scripts_are_shown_from_the_next_turn_on(self):
        self.say("go", "printf '# Counts rows.\\nwc -l $1\\n' > $TOOLBOX/rows.sh", "echo again")
        for msgs in self.model.seen:   # not during the turn: it would cost the provider's cache
            self.assertNotIn("Counts rows", json.dumps([m for m in msgs if m["role"] == "user"]))
        self.assertIn(TB.folder(self.sid), self.model.seen[0][0]["content"])
        self.say("more")
        last = self.model.seen[0][-1]["content"]
        self.assertIn("- rows.sh: Counts rows.", last)
        self.assertTrue(last.endswith("more"), last)
        self.store.update_session(self.sid, {"notes": "my note"})
        os.remove(os.path.join(TB.folder(self.sid), "rows.sh"))
        self.say("and now")
        last = self.model.seen[0][-1]["content"]
        self.assertIn("my note", last)
        self.assertNotIn("rows.sh", last)

    def test_it_is_looked_at_again_when_history_is_condensed_during_a_turn(self):
        r = Runner(self.store, {"p": Fake()}, {"m": "p"})
        s = self.store.session(self.sid)
        r.see_toolbox(s, [])
        os.makedirs(TB.folder(self.sid))
        with open(os.path.join(TB.folder(self.sid), "a.py"), "w") as f:
            f.write("# New.\n")
        r.see_toolbox(s, [])
        self.assertFalse(s.get("toolbox"))
        r.see_toolbox(s, [{"type": "recall", "seq": 7}])
        self.assertEqual(s["toolbox"], [{"name": "a.py", "about": "New."}])

    def test_look_follows_nothing(self):
        d = os.path.join(self.tmp, "d")
        os.makedirs(os.path.join(d, "sub"))
        with open(os.path.join(self.tmp, "secret"), "w") as f:
            f.write("# secret\n")
        os.symlink(os.path.join(self.tmp, "secret"), os.path.join(d, "link"))
        os.mkfifo(os.path.join(d, "pipe"))
        with open(os.path.join(d, "bin"), "wb") as f:
            f.write(b"\0\1\2")
        self.assertEqual(TB.look(d), [{"name": "bin", "about": ""}])
        os.symlink(d, os.path.join(self.tmp, "d2"))
        self.assertEqual(TB.look(os.path.join(self.tmp, "d2")), [])
        self.assertEqual(TB.look(os.path.join(self.tmp, "nope")), [])

    def test_long_bash_output_is_described_and_kept_whole(self):
        items = self.say("go", "seq 1 20000")
        r = next(i for i in items if i["type"] == "tool_result")
        self.assertLess(len(r["text"]), 10_000)
        self.assertIn("20000 lines", r["text"])
        self.assertTrue(r["text"].rstrip().endswith("20000"))
        self.assertIn(r["spill"], r["text"])
        with open(r["spill"]) as f:
            self.assertEqual(len(f.read().splitlines()), 20000)
        short = next(i for i in self.say("go", "seq 1 2000") if i["type"] == "tool_result")
        self.assertEqual(len(short["text"].splitlines()), 2000)   # under the limit: whole
        self.assertEqual(short["shape"], "text")

    def test_sandbox_gets_its_own_toolbox_writable(self):
        sp = SB.spec({"id": self.sid, "placement": {"kind": "sandbox", "workspace": "overlay", "root": "/w", "upper": "/u",
                                                    "work": "/k"}}, os.path.join(self.tmp, "cache"))
        a = SB.bwrap_argv(SB.prepare(sp), [], home="/home/u")
        box = os.path.abspath(TB.folder(self.sid))
        i = a.index(box)
        self.assertEqual(a[i - 1:i + 2], ["--bind", box, box])
        self.assertGreater(i, a.index("/home/u"))
        self.assertIn("TOOLBOX", a)
        self.assertTrue(os.path.isdir(box))


if __name__ == "__main__":
    unittest.main()
