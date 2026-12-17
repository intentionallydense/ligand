"""Sandboxes that work together: `holds`, and what a merge says about the peers whose work was in it (real git)."""
from __future__ import annotations

import json
import os
import unittest

from ligand import sandbox as SB
from ligand import tools as T
from ligand import workspace as W
from tests import test_sandbox as TS
from tests.test_net import works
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

    def test_newer_work_ends_the_note(self):
        self.commit(self.b, b="bee\n", c="sea\n")
        self.take(self.a, self.b)
        git(self.root(self.a), "rm", "-q", "c.txt")
        git(self.root(self.a), "commit", "-q", "-m", "without c")
        self.partly(["c.txt"])
        self.commit(self.b, d="new\n")
        st = self.status(self.b)
        self.assertTrue(st["pending"])
        self.assertNotIn("via_differs", st)
        self.assertNotIn("merged_via", st)

    def test_holds_ends_with_the_merge(self):
        self.commit(self.b, b="bee\n")
        self.take(self.a, self.b)
        self.assertNotIn("holds", self.merged(self.a)["workspace_status"])
        self.assertNotIn("holds", self.status(self.a))
        git(self.root(self.a), "fetch", "-q", self.src, "main")   # the old commits stay in a's history
        git(self.root(self.a), "merge", "-q", "--no-edit", "FETCH_HEAD")
        self.assertNotIn("holds", self.status(self.a))
        # b's old commit isn't news in a's next merge, whatever b has lying around
        self.write(self.b, "scratch.txt", "x\n")
        self.commit(self.a, later="y\n")
        self.nothing_said(self.merged(self.a), self.b)
        self.commit(self.b, b="bee\nbuzz\n")
        self.take(self.a, self.b)
        self.assertEqual(self.status(self.a)["holds"], [self.b["handle"]])

    def late(self, act, seen_by):
        """a's merge, with `act(rev)` happening before ligand gets to look at the peer (it waits for its lock)."""
        real, revs = W._went_in, []

        def slow(peer, via, before, rev, commits):
            if not revs:
                revs.append(rev)
                act()
            return real(peer, via, before, rev, commits)
        W._went_in = slow
        self.addCleanup(setattr, W, "_went_in", real)
        out = self.merged(self.a)
        self.assertEqual([x for x in out["went_in"] if x["handle"] == seen_by["handle"]], [])

    def test_peer_merged_itself_meanwhile(self):
        self.commit(self.b, b="bee\n")
        self.take(self.a, self.b)

        def act():
            self.commit(self.b, d="dee\n")
            self.merged(self.b)
            git(self.root(self.b), "rm", "-q", "d.txt")
            git(self.root(self.b), "commit", "-q", "-m", "no d after all")
        self.late(act, self.b)
        st = self.status(self.b)
        self.assertEqual((st["pending"], st["deletions"], st["insertions"]), (True, 1, 0))   # d.txt is to go
        self.assertNotIn("merged_via", st)

    def test_another_merge_had_more_meanwhile(self):
        c = self.member()
        self.join(c)
        self.commit(self.b, b="bee\n", c="sea\n", d="dee\n")
        self.take(self.a, self.b)
        git(self.root(self.a), "rm", "-q", "c.txt", "d.txt")
        git(self.root(self.a), "commit", "-q", "-m", "without c, d")
        self.take(c, self.b)
        git(self.root(c), "rm", "-q", "d.txt")
        git(self.root(c), "commit", "-q", "-m", "without d")
        self.late(lambda: self.merged(c), self.b)
        st = self.status(self.b)
        self.assertEqual((st["merged_via"], st["via_differs"]), (c["handle"], ["d.txt"]))

    def test_commit_between_looks(self):
        """What counts is b's HEAD when its files are read: a commit that a doesn't have makes it b's own work again."""
        self.commit(self.b, b="bee\n")
        self.take(self.a, self.b)
        self.late(lambda: self.commit(self.b, d="dee\n"), self.b)
        self.assertNotIn("merged_via", self.status(self.b))

    def test_no_folder_for_a_peer_that_is_gone(self):
        self.commit(self.b, b="bee\n")
        self.take(self.a, self.b)
        peers = SB.peers(self.runner, self.store.session(self.a["id"]))["peers"]
        self.api.post_discard(self.human, {}, {}, self.b["id"])
        self.assertTrue(W.ws_status(T.Ctx(cwd="/"), self.a["placement"], peers=peers).ok)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "cache", "probes", self.b["handle"])))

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

    def test_spec(self):
        c = self.member()
        sp = lambda s: self.runner.tool_ctx(self.store.session(s["id"])).sandbox  # noqa: E731
        self.assertEqual(sp(self.a)["peers"], [{"handle": self.b["handle"], "root": self.root(self.b)}])
        self.assertNotIn("peers", sp(c))
        for k, v in (("workspace", "overlay"), ("repo", "/elsewhere"), ("git_dir", "/elsewhere/.git")):
            self.store.update_session(c["id"], {"swarm": {"id": "swm_1"}, "placement": {**c["placement"], k: v}})
            self.assertEqual([p["handle"] for p in sp(self.a)["peers"]], [self.b["handle"]])
            self.assertNotIn("peers", sp(c))
        self.api.post_discard(self.human, {}, {}, self.b["id"])
        self.assertNotIn("peers", sp(self.a))


class Argv(unittest.TestCase):
    def argv(self, **extra):
        return SB.bwrap_argv({**TS.BwrapArgv.WT, **extra}, [("/run/user/1000", True)], bwrap="bwrap", home="/home/u")

    def env(self, a):
        return {a[i + 1]: a[i + 2] for i, x in enumerate(a) if x == "--setenv"}

    def test_alone(self):
        e = self.env(self.argv())
        self.assertEqual([e[k] for k in ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0")], ["2", "gc.auto", "0"])
        self.assertNotIn("/run/peers", " ".join(self.argv()))

    def test_peers(self):
        a = self.argv(peers=[{"handle": "quiet-lark", "root": "/home/u/.cache/ligand/sandboxes/quiet-lark"}])
        i = a.index("/run/peers/quiet-lark")
        self.assertEqual(a[i - 2:i], ["--ro-bind-try", "/home/u/.cache/ligand/sandboxes/quiet-lark"])
        self.assertGreater(i, next(j for j in range(len(a)) if a[j:j + 2] == ["--tmpfs", "/run"]))
        self.assertEqual([a[j + 1] for j, x in enumerate(a) if x == "--bind"],   # nothing more is writable
                         [TS.BwrapArgv.WT["tmp"], TS.BwrapArgv.WT["root"]])
        e = self.env(a)
        conf = [(e[f"GIT_CONFIG_KEY_{j}"], e[f"GIT_CONFIG_VALUE_{j}"]) for j in range(int(e["GIT_CONFIG_COUNT"]))]
        self.assertIn(("gc.auto", "0"), conf)
        self.assertEqual(conf[2:], [("remote.quiet-lark.url", "/run/peers/quiet-lark"),
                                    ("remote.quiet-lark.fetch", "+refs/heads/*:refs/remotes/quiet-lark/*"),
                                    ("remote.quiet-lark.fetch", "+HEAD:refs/remotes/quiet-lark/HEAD"),
                                    ("remote.quiet-lark.receivepack", SB.NO_PUSH)])


@unittest.skipUnless(works(), "needs bwrap, pasta and user namespaces")
class Real(Peers):
    """The same again with ligand's git in real sandboxes, and the agents' commands in theirs."""
    runner_cls = SB.Bwrap

    def sh(self, s, command, ok=True):
        r = self.runner.executor("bash", {"command": command}, self.runner.tool_ctx(self.store.session(s["id"]), timeout=60))
        if ok is not None:
            self.assertEqual(r.ok, ok, r.text)
        return r.text

    def test_fetch_and_merge_by_name(self):
        b = self.b["handle"]
        self.sh(self.b, "echo bee > b.txt; git add -A; git commit -qm bee; git gc -q")
        self.sh(self.a, "echo ay > a.txt; git add -A; git commit -qm ay")
        self.assertIn(b, self.sh(self.a, "git remote"))
        self.sh(self.a, f"git fetch {b} && git merge --no-edit {b}")
        self.assertIn("bee", self.sh(self.a, "cat b.txt"))
        self.assertEqual(self.status(self.a)["holds"], [b])
        # what it has checked out, whatever it calls the branch
        self.sh(self.b, "git checkout -qb other; echo more > more.txt; git add -A; git commit -qm more")
        self.sh(self.a, f"git fetch -q {b} && git merge -q --no-edit {b} && cat more.txt && git log -1 --format=%s {b}/other")
        out = self.merged(self.a)
        self.assertEqual(out["went_in"][0]["differs"], [])
        self.assertEqual(self.pending(), set())

    def test_read_only(self):
        d = f"/run/peers/{self.a['handle']}"
        self.commit(self.a, a="ay\n")
        out = self.sh(self.b, f"cat {d}/a.txt; echo x > {d}/a.txt; rm -rf {d}/.git; git -C {d} commit --allow-empty -m no; "
                              f"git push {self.a['handle']} HEAD:refs/heads/planted; mount -o remount,rw {d}", ok=None)
        self.assertIn("ay", out)
        self.assertGreaterEqual(out.count("Read-only file system"), 2, out)
        self.assertEqual(git(self.root(self.a), "log", "-1", "--format=%s"), "work")
        self.assertEqual(git(self.root(self.a), "branch", "--list", "planted"), "")
        with open(os.path.join(self.root(self.a), "a.txt")) as f:
            self.assertEqual(f.read(), "ay\n")

    def test_push_runs_nothing(self):
        self.sh(self.b, "git config core.alternateRefsCommand 'touch /tmp/ran;'")
        self.sh(self.a, "echo ay > a.txt; git add -A; git commit -qm ay")
        self.assertIn("Teammates fetch", self.sh(self.a, f"git push {self.b['handle']} HEAD:refs/heads/x", ok=False))
        self.assertNotIn("ran", self.sh(self.a, "ls /tmp").split())

    def test_links_lead_nowhere(self):
        """One agent can't get another shown what neither may see, by what it makes of its own files."""
        secret = os.path.join(os.path.realpath(os.path.expanduser("~")), f".ligand-test-{os.getpid()}")
        os.makedirs(secret)
        self.addCleanup(os.rmdir, secret)
        with open(os.path.join(secret, "key"), "w") as f:
            f.write("TOPSECRET\n")
        self.addCleanup(os.unlink, os.path.join(secret, "key"))
        self.sh(self.b, f"mv .git .was; ln -s {secret} .git; ln -s {secret} there")
        out = self.sh(self.a, f"cd /run/peers/{self.b['handle']}; cat key .git/key there/key; ls -la; echo still runs", ok=None)
        self.assertIn("still runs", out)
        self.assertNotIn("TOPSECRET", out)
        self.sh(self.a, f"git fetch {self.b['handle']}", ok=False)

    def test_peers_config_and_hooks_do_not_run(self):
        self.sh(self.b, "echo bee > b.txt; git add -A; git commit -qm bee; "
                        "for h in pre-upload post-checkout reference-transaction post-merge; do "
                        "printf '#!/bin/sh\\ntouch /tmp/ran' > .git/hooks/$h; chmod +x .git/hooks/$h; done; "
                        "git config uploadpack.packObjectsHook 'touch /tmp/ran;'; git config core.fsmonitor 'touch /tmp/ran'")
        out = self.sh(self.a, f"git fetch {self.b['handle']} && git merge {self.b['handle']} && cat b.txt; ls /tmp")
        self.assertIn("bee", out)
        self.assertNotIn("ran", out.split())

    def test_peer_gone_in_mid_turn(self):
        """The spec was made before the peer was discarded: the call runs all the same."""
        ctx = self.runner.tool_ctx(self.store.session(self.a["id"]), timeout=60)
        self.api.post_discard(self.human, {}, {}, self.b["id"])
        r = self.runner.executor("bash", {"command": "echo fine"}, ctx)
        self.assertTrue(r.ok, r.text)
        self.assertIn("fine", r.text)


del Base

if __name__ == "__main__":
    unittest.main()
