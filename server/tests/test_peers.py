"""Sandboxes that work together: `holds`, and what a merge says about the peers whose work was in it (real git)."""
from __future__ import annotations

import json
import os
import unittest

from ligand import sandbox as SB
from ligand import tools as T
from ligand import workspace as W
from tests.test_sandbox import Base, git


class Peers(Base):
    """a puts together, b's work goes into it. The agents' git runs on the host here; ligand's own is the real thing."""

    def setUp(self):
        super().setUp()
        self.src = self.repo()
        self.a, self.b = (self.member() for _ in range(2))
        self.join(self.a, self.b)

    def member(self):
        code, s = self.create(self.src)
        self.assertEqual(code, 201, s)
        root = s["placement"]["root"]
        git(root, "config", "user.name", "agent")
        git(root, "config", "user.email", "agent@example.org")
        return s

    def join(self, *sessions, swarm="swm_1"):
        for s in sessions:
            self.store.update_session(s["id"], {"swarm": {"id": swarm, "thread": 1}})

    def root(self, s):
        return s["placement"]["root"]

    def write(self, s, path, text):
        p = os.path.join(self.root(s), path)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)

    def commit(self, s, msg="work", **files):
        for name, text in files.items():
            self.write(s, name.replace("__", "/") + ".txt", text)
        git(self.root(s), "add", "-A")
        git(self.root(s), "commit", "-q", "-m", msg)

    def take(self, into, frm, *how):
        git(self.root(into), "fetch", "-q", self.root(frm), "HEAD")
        git(self.root(into), "merge", "-q", "--no-edit", *how, "FETCH_HEAD")

    def status(self, s):
        return SB.refresh(self.runner, s["id"])

    def stored(self, s):
        return self.store.session(s["id"])["workspace_status"]

    def pending(self):
        return {p["handle"] for p in self.api.pending_merges(self.human, {}, {"refresh": "1"})[1]["pending"]}

    def merged(self, s):
        code, out = self.merge(s["id"])
        self.assertEqual(code, 200, out)
        self.assertTrue(out["merged"])
        return out

    def nothing_said(self, out, s):
        self.assertEqual(out.get("went_in", []), [])
        self.assertNotIn("merged_via", self.status(s))
        self.assertNotIn("via_differs", self.status(s))

    def test_holds(self):
        self.commit(self.b, b="bee\n")
        self.assertNotIn("holds", self.status(self.a))
        self.take(self.a, self.b)
        self.assertEqual(self.status(self.a)["holds"], [self.b["handle"]])
        # the review has it too, and looking at the diff doesn't lose it
        out = self.api.get_diff(self.human, {}, {}, self.a["id"])[1]
        self.assertEqual(out["workspace_status"]["holds"], [self.b["handle"]])
        self.assertEqual(self.stored(self.a)["holds"], [self.b["handle"]])
        # a newer commit of b's isn't in a
        self.commit(self.b, more="x\n")
        self.assertNotIn("holds", self.status(self.a))

    def test_untouched_peer_is_not_held(self):
        self.commit(self.a, a="ay\n")   # b's HEAD is in a's history: it is main's
        self.assertNotIn("holds", self.status(self.a))
        self.nothing_said(self.merged(self.a), self.b)
        self.assertEqual(W._load(self.b["placement"]["shadow"], "ligand-merged.json", []), [])

    def test_all_in(self):
        self.commit(self.b, b="bee\n")
        self.commit(self.a, a="ay\n")
        self.take(self.a, self.b)
        self.status(self.b)
        self.assertEqual(self.pending(), {self.a["handle"], self.b["handle"]})
        out = self.merged(self.a)
        self.assertEqual(out["went_in"], [{"handle": self.b["handle"], "differs": [], "session": self.b["id"]}])
        st = self.stored(self.b)   # already up to date, without another look
        self.assertEqual((st["pending"], st["merged_via"]), (False, self.a["handle"]))
        self.assertNotIn("via_differs", st)
        self.assertEqual(self.pending(), set())
        self.assertNotIn("merged_via", self.stored(self.a))
        # what b does next is measured from there, and is b's own
        self.commit(self.b, b="bee\nbuzz\n")
        st = self.status(self.b)
        self.assertEqual((st["pending"], st["insertions"], st["deletions"]), (True, 1, 0))
        self.assertNotIn("merged_via", st)
        self.merged(self.b)
        self.assertEqual(git(self.src, "show", "HEAD:b.txt"), "bee\nbuzz")
        self.assertNotIn("merged_via", self.status(self.b))

    def test_uncommitted_work_is_not_in(self):
        self.commit(self.b, b="bee\n")
        self.take(self.a, self.b)
        self.write(self.b, "later.txt", "not committed\n")
        out = self.merged(self.a)
        self.assertEqual(out["went_in"][0]["differs"], ["later.txt"])
        self.assertTrue(self.stored(self.b)["pending"])

    def partly(self, differs):
        """After a merge whose history has b's commits, but not all of b's work."""
        out = self.merged(self.a)
        self.assertEqual(out["went_in"], [{"handle": self.b["handle"], "differs": differs, "session": self.b["id"]}])
        st = self.stored(self.b)
        self.assertEqual((st["pending"], st["merged_via"], st["via_differs"]), (True, self.a["handle"], differs))
        self.assertEqual(self.pending(), {self.b["handle"]})
        self.assertEqual(W._load(self.b["placement"]["shadow"], "ligand-merged.json", []), [])   # nothing counts as kept

    def test_merge_that_took_nothing(self):
        self.commit(self.b, b="bee\n", c="sea\n")
        self.commit(self.a, a="ay\n")
        self.take(self.a, self.b, "-s", "ours")
        self.assertEqual(self.status(self.a)["holds"], [self.b["handle"]])
        self.partly(["b.txt", "c.txt"])

    def test_file_dropped_after_the_merge(self):
        self.commit(self.b, b="bee\n", c="sea\n")
        self.take(self.a, self.b)
        git(self.root(self.a), "rm", "-q", "c.txt")
        git(self.root(self.a), "commit", "-q", "-m", "without c")
        self.partly(["c.txt"])

    def test_edited_on_the_way(self):
        self.commit(self.b, b="bee\n", c="sea\n")
        self.take(self.a, self.b)
        self.commit(self.a, b="wasp\n")
        self.partly(["b.txt"])

    def test_conflict_and_a_dropped_file(self):
        self.commit(self.b, b="bee\n", c="sea\n")   # the conflict's names alone would miss c.txt
        self.take(self.a, self.b)
        git(self.root(self.a), "rm", "-q", "c.txt")
        self.commit(self.a, b="wasp\n")
        self.partly(["b.txt", "c.txt"])

    def test_deleted_by_one_and_edited_by_the_other(self):
        """git keeps the edited file then, so the trial merge changes nothing: only its conflict says so."""
        git(self.root(self.b), "rm", "-q", "README")
        git(self.root(self.b), "commit", "-q", "-m", "no README")
        self.take(self.a, self.b, "-s", "ours")
        self.write(self.a, "README", "hi, longer\n")
        self.commit(self.a)
        self.partly(["README"])

    def test_note_ends_when_the_peer_takes_in_the_merge(self):
        self.commit(self.b, b="bee\n", c="sea\n")
        self.take(self.a, self.b)
        git(self.root(self.a), "rm", "-q", "c.txt")
        git(self.root(self.a), "commit", "-q", "-m", "without c")
        self.partly(["c.txt"])
        git(self.root(self.b), "fetch", "-q", self.src, "main")
        git(self.root(self.b), "merge", "-q", "--no-edit", "FETCH_HEAD")
        st = self.status(self.b)
        self.assertTrue(st["pending"])   # c.txt, now simply b's own change
        self.assertNotIn("merged_via", st)

    def test_the_rest_goes_in_later(self):
        self.commit(self.b, b="bee\n", c="sea\n")
        self.take(self.a, self.b)
        git(self.root(self.a), "rm", "-q", "c.txt")
        git(self.root(self.a), "commit", "-q", "-m", "without c")
        self.partly(["c.txt"])
        self.commit(self.a, c="sea\n")
        self.assertEqual(self.merged(self.a)["went_in"][0]["differs"], [])
        st = self.stored(self.b)
        self.assertEqual((st["pending"], st["merged_via"]), (False, self.a["handle"]))
        self.assertNotIn("via_differs", st)

    def test_own_merge_ends_the_note(self):
        self.commit(self.b, b="bee\n", c="sea\n")
        self.take(self.a, self.b)
        git(self.root(self.a), "rm", "-q", "c.txt")
        git(self.root(self.a), "commit", "-q", "-m", "without c")
        self.partly(["c.txt"])
        self.merged(self.b)
        self.commit(self.b, d="new\n")
        st = self.status(self.b)
        self.assertTrue(st["pending"])
        self.assertNotIn("merged_via", st)

    def test_merge_undone(self):
        for drop in (False, True):
            with self.subTest(drop=drop):
                a, b = self.member(), self.member()
                self.join(a, b, swarm=f"swm_{drop}")
                before = git(self.src, "rev-parse", "HEAD")
                self.commit(b, b="bee\n", c="sea\n")
                self.take(a, b)
                if drop:
                    git(self.root(a), "rm", "-q", "c.txt")
                    git(self.root(a), "commit", "-q", "-m", "without c")
                self.assertEqual(self.merged(a)["went_in"][0]["differs"], ["c.txt"] if drop else [])
                git(self.src, "reset", "-q", "--hard", before)
                st = self.status(b)
                self.assertTrue(st["pending"])
                self.assertNotIn("merged_via", st)

    def test_cherry_picked(self):
        self.commit(self.b, b="bee\n")
        self.commit(self.a, a="ay\n")
        git(self.root(self.a), "fetch", "-q", self.root(self.b), "HEAD")
        git(self.root(self.a), "cherry-pick", "FETCH_HEAD")
        self.assertNotIn("holds", self.status(self.a))   # another commit, the same work
        self.assertEqual(self.merged(self.a)["went_in"][0]["differs"], [])
        self.assertEqual(self.stored(self.b)["merged_via"], self.a["handle"])

    def test_own_work_that_only_conflicts(self):
        self.commit(self.b, README="b's\n", b="bee\n")
        self.commit(self.a, README="a's\n")
        self.nothing_said(self.merged(self.a), self.b)
        self.assertTrue(self.status(self.b)["pending"])

    def test_already_in_before(self):
        self.commit(self.b, b="bee\n")
        with open(os.path.join(self.src, "b.txt"), "w") as f:
            f.write("bee\n")
        git(self.src, "add", "-A")
        git(self.src, "commit", "-q", "-m", "the owner's own b")
        self.commit(self.a, a="ay\n")
        self.nothing_said(self.merged(self.a), self.b)

    def test_half_done_peer(self):
        self.commit(self.b, b="bee\n")
        self.take(self.a, self.b)
        with open(os.path.join(self.root(self.b), ".git", "MERGE_HEAD"), "w") as f:
            f.write(git(self.root(self.b), "rev-parse", "HEAD") + "\n")
        self.assertEqual(self.merged(self.a)["went_in"], [])

    def test_other_sessions_are_left_alone(self):
        c = self.member()
        self.commit(c, b="bee\n")
        self.take(self.a, c)
        self.assertNotIn("holds", self.status(self.a))
        out = self.merged(self.a)
        self.assertNotIn("went_in", {k: v for k, v in out.items() if v})
        self.assertNotIn("merged_via", self.status(c))

    def test_another_project_is_not_a_peer(self):
        self.commit(self.b, b="bee\n")
        self.take(self.a, self.b)
        pl = {**self.b["placement"], "repo": "/elsewhere"}
        st = json.loads(W.ws_status(T.Ctx(cwd="/"), self.a["placement"], peers=[{"handle": "b", "placement": pl}]).text)
        self.assertNotIn("holds", st)

    def test_a_peer_that_is_gone_or_locked_changes_nothing(self):
        c = self.member()
        self.join(c)
        self.commit(self.b, b="bee\n")
        self.commit(c, c="sea\n")
        self.take(self.a, self.b)
        self.take(self.a, c)
        os.rename(self.root(c), self.root(c) + ".gone")
        self.assertEqual(self.status(self.a)["holds"], [self.b["handle"]])
        old, W.LOCK_SECONDS = W.LOCK_SECONDS, 0.1
        self.addCleanup(setattr, W, "LOCK_SECONDS", old)
        with W._Lock(self.b["placement"]):
            r = json.loads(W.ws_merge(T.Ctx(cwd="/"), self.a["placement"], handle="a", session="s",
                                      peers=SB.peers(self.runner, self.store.session(self.a["id"]))["peers"]).text)
        self.assertTrue(r["merged"])
        self.assertEqual(r["went_in"], [])

    def test_discard_after_all_in_and_after_partly(self):
        """What was merged by way of a isn't called lost; what wasn't, is still pending when b is discarded."""
        self.commit(self.b, b="bee\n", c="sea\n")
        self.take(self.a, self.b)
        git(self.root(self.a), "rm", "-q", "c.txt")
        git(self.root(self.a), "commit", "-q", "-m", "without c")
        self.partly(["c.txt"])
        code, out = self.api.post_discard(self.human, {}, {}, self.b["id"])
        self.assertEqual(code, 200, out)
        self.assertEqual(git(self.src, "show", f"{out['kept_ref']}:c.txt"), "sea")
        self.assertEqual(SB.peers(self.runner, self.store.session(self.a["id"])), {})   # no longer a peer


del Base

if __name__ == "__main__":
    unittest.main()
