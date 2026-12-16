"""Switching a live session's sandbox on and off (switch.py; docs/wire.md, "Switching a live session"). As in
test_sandbox.py, bwrap is replaced by a marking passthrough: the real code path, git and files, without isolation."""
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import unittest
import urllib.request

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import test_sandbox as TS  # noqa: E402
from ligand import memory as M  # noqa: E402
from ligand import sandbox as SB  # noqa: E402
from ligand import switch as SW  # noqa: E402
from ligand import tools as T  # noqa: E402
from ligand import workspace as W  # noqa: E402
from ligand.hooks import Hooks  # noqa: E402
from ligand.store import new_id, now  # noqa: E402

git = TS.git


class Recording(TS.Scripted):
    def __init__(self):
        self.seen = []

    def stream(self, model, messages, tools, session_id=None):
        self.seen.append(json.loads(json.dumps(messages)))
        last = messages[-1]
        if last["role"] == "user" and isinstance(last["content"], str):   # a notice may come before the message
            messages = messages[:-1] + [{**last, "content": last["content"].split("\n\n")[-1]}]
        yield from super().stream(model, messages, tools, session_id)


class SwitchBase(TS.Base):
    def setUp(self):
        super().setUp()
        self.model = self.runner.providers["s"] = Recording()
        self.runner.auto_title = lambda *a: None

    def plain(self, path):
        code, s = self.api.create_session(self.human, {"model": "m", "placement": {"kind": "tin", "path": path}}, {})
        self.assertEqual(code, 201, s)
        self.assertFalse(s["taint"])
        return s["id"]

    def switch(self, sid, on, me=None, **kw):
        return self.api.post_sandbox(me or self.human, {"on": on, **kw}, {}, sid)

    def ok(self, r):
        self.assertEqual(r[0], 200, r[1])
        return r[1]

    def no(self, r, code, reason):
        self.assertEqual((r[0], r[1].get("reason")), (code, reason), r[1])
        return r[1]

    def notices(self, sid):
        return [i for i in self.store.items(sid) if i["type"] == "notice" and i.get("kind") == "sandbox"]

    def read(self, path):
        with open(path) as f:
            return f.read()

    def idle(self, sid):
        t0 = time.time()
        while self.runner.busy(sid) and time.time() - t0 < 20:
            time.sleep(0.02)

    def put(self, path, text="x\n"):
        with open(path, "w") as f:
            f.write(text)

    def alternates(self, msgs):
        self.assertEqual(msgs[0]["role"], "system")
        roles = [m["role"] for m in msgs[1:] if m["role"] != "tool"]
        self.assertEqual(roles[0], "user")
        for a, b in zip(roles, roles[1:]):
            self.assertFalse(a == b == "user", roles)

    def text(self, msgs):
        return json.dumps(msgs[1:], ensure_ascii=False)


class Git(SwitchBase):
    def test_round_trip(self):
        """On, work, merge, off, work: tools, hooks, prompt, project files, taint, events and status follow."""
        repo = self.repo()
        log = os.path.join(self.tmp, "hook.log")
        self.runner.hooks = Hooks(self.runner.executor, {"PreToolUse": [{"hooks": [
            {"type": "command", "command": f"cat >> {log}; echo \" $CLAUDE_PROJECT_DIR ${{IN_LIGAND_SANDBOX:-none}}\" >> {log}"}]}]}, False)
        self.runner.hooks.cache_root = self.runner.jobs.root
        self.put(os.path.join(repo, "AGENTS.md"), "canonical facts\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "agents")
        src = os.path.realpath(os.path.join(repo, "sub"))
        sid = self.plain(src)
        spill = self.result(self.say(sid, "fg: seq 1 2000"))["spill"]
        seq = self.store.last_seq
        s = self.ok(self.switch(sid, True))["session"]
        pl, h = s["placement"], s["handle"]
        self.assertEqual((pl["kind"], pl["workspace"], pl["source"], pl["branch"]), ("sandbox", "worktree", src, f"ligand/{h}"))
        self.assertEqual(s, self.api._with_status(self.store.session(sid)))
        self.assertEqual((s["taint"], s["taint_reasons"]), (True, ["sandbox"]))
        self.assertEqual((s["workspace_status"]["state"], s["workspace_status"]["pending"]), ("active", False))
        evs = [(t, d) for _, t, _, d in self.store.events_after(seq, session=sid)]
        self.assertEqual([t for t, _ in evs], ["turn.started", "item.created", "turn.ended", "session.updated", "context.updated"])
        self.assertEqual(evs[3][1]["patch"]["placement"], pl)
        n = self.notices(sid)[-1]
        self.assertEqual((n["on"], n["actor"], n["uncommitted"]), (True, self.human["id"], None))
        self.no(self.switch(sid, True), 409, "already")
        out = self.result(self.say(sid, f"fg: echo $IN_LIGAND_SANDBOX; pwd; wc -l < {spill}; echo hi > b.txt"))["text"]
        self.assertEqual(out.split()[:3], ["worktree", pl["path"], "2000"])
        self.assertIn(f" {pl['path']} worktree", self.read(log))
        self.assertFalse(os.path.exists(os.path.join(src, "b.txt")))
        # the model: the new folder in the system prompt, told once, canonical AGENTS.md, roles alternate
        last = self.model.seen[-1]
        self.alternates(last)
        self.assertIn(pl["path"], last[0]["content"])
        self.assertIn("<sandbox>", last[0]["content"])
        self.assertIn("canonical facts", last[0]["content"])
        self.assertEqual(self.text(last).count("[ligand sandbox notice]"), 1)
        self.assertIn(f"under {pl['root']}/", self.text(last))
        self.assertEqual([p["session"] for p in self.api.pending_merges(self.human, {}, {})[1]["pending"]], [sid])
        self.assertTrue(self.store.session(sid)["workspace_status"]["pending"])
        # merged: nothing to lose, so off needs no discard
        self.assertEqual(self.merge(sid)[0], 200)
        r = self.ok(self.switch(sid, False))
        s = r["session"]
        self.assertEqual((s["placement"], s["workspace_status"], s["sandbox_switch"]), ({"kind": "tin", "path": src}, None, None))
        self.assertEqual((s["taint"], s["taint_reasons"]), (True, ["sandbox"]))
        self.assertFalse(os.path.exists(pl["root"]) or os.path.exists(pl["shadow"]))
        self.assertIn("nothing that still had to be merged", self.notices(sid)[-1]["model_text"])
        self.no(self.switch(sid, False), 409, "already")
        self.assertEqual(self.api.pending_merges(self.human, {}, {})[1]["count"], 0)
        out = self.result(self.say(sid, f"fg: echo ${{IN_LIGAND_SANDBOX:-none}}; pwd; cat b.txt; wc -l < {spill}; echo r > real.txt"))["text"]
        self.assertEqual(out.split()[:4], ["none", src, "hi", "2000"])
        self.assertTrue(os.path.exists(os.path.join(src, "real.txt")))
        self.assertIn(f" {src} none", self.read(log))
        last = self.model.seen[-1]
        self.alternates(last)
        self.assertNotIn("<sandbox>", last[0]["content"])
        self.assertIn(f"Your session folder is {src},", last[0]["content"])
        self.assertEqual(self.text(last).count("[ligand sandbox notice]"), 2)
        self.assertIsNone(self.store.session(sid)["workspace_status"])
        self.assertEqual(self.api.get_diff(self.human, {}, {}, sid)[0], 400)
        self.assertTrue(self.store.verify_chain()[0])

    def test_the_prompt_prefix_stays_put(self):
        sid = self.plain(self.repo())
        self.say(sid, "one")
        self.ok(self.switch(sid, True))
        self.say(sid, "two")
        a = self.model.seen[-1]
        self.say(sid, "three")
        b = self.model.seen[-1]
        self.assertEqual(b[:len(a)], a)

    def test_uncommitted_changes(self):
        r = self.repo()
        sid = self.plain(r)
        self.put(os.path.join(r, "README"), "edited\n")
        os.makedirs(os.path.join(r, "new"))
        self.put(os.path.join(r, "new", "evil\nname"))
        before = self.store.session(sid), self.store.items(sid), self.store.last_seq
        d = self.no(self.switch(sid, True), 409, "canonical_dirty")
        self.assertEqual((sorted(d["files"]), d["count"]), (["README", "new/"], 2))
        self.assertEqual((self.store.session(sid), self.store.items(sid), self.store.last_seq), before)
        self.assertEqual(os.listdir(os.path.join(self.tmp, "cache", "sandboxes"))
                         if os.path.isdir(os.path.join(self.tmp, "cache", "sandboxes")) else [], [])
        self.no(self.switch(sid, True, allow_dirty="yes"), 409, "canonical_dirty")
        s = self.ok(self.switch(sid, True, allow_dirty=True))["session"]
        with open(os.path.join(s["placement"]["root"], "README")) as f:
            self.assertEqual(f.read(), "hi\n")
        n = self.notices(sid)[-1]
        self.assertEqual(n["uncommitted"]["count"], 2)
        self.assertIn("NOT in your copy", n["model_text"])
        self.assertIn("README", n["model_text"])
        # the human's edits are still there after going back
        self.ok(self.switch(sid, False))
        with open(os.path.join(r, "README")) as f:
            self.assertEqual(f.read(), "edited\n")

    def test_ignored_files_arent_dirty(self):
        r = self.repo()
        self.put(os.path.join(r, ".gitignore"), "*.o\n")
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "i")
        self.put(os.path.join(r, "x.o"))
        self.ok(self.switch(self.plain(r), True))

    def test_off_with_unmerged_work(self):
        """Refused from a fresh look, kept with discard, and the session is fully alive afterwards. Again and again:
        each time under a name of its own."""
        r = self.repo()
        sid = self.plain(r)
        refs, h = [], self.store.session(sid)["handle"]
        for n in (1, 2, 3):
            pl = self.ok(self.switch(sid, True))["session"]["placement"]
            name = h if n == 1 else f"{h}-s{n}"
            self.assertEqual((pl["branch"], os.path.basename(pl["root"])), (f"ligand/{name}", name))
            self.put(os.path.join(pl["root"], "work.txt"), f"{n}\n")   # behind the stored status's back
            self.assertFalse(self.store.session(sid)["workspace_status"]["pending"])
            d = self.no(self.switch(sid, False), 409, "unmerged")
            self.assertTrue(d["workspace_status"]["pending"])
            self.assertEqual(self.store.session(sid)["placement"], pl)
            out = self.ok(self.switch(sid, False, discard=True))
            got = out["receipt"]
            refs.append((got["kept_ref"], n))
            self.assertEqual(set(got), {"branch_rev", "kept_ref", "kept_rev", "trash", "kept_error", "cleanup_error", "lost"})
            self.assertEqual(got["kept_ref"], f"refs/ligand-discarded/{name}")
            notice = self.notices(sid)[-1]
            self.assertEqual(notice["receipt"], got)
            self.assertIn(got["kept_ref"], notice["model_text"])
            self.assertIsNone(out["session"]["workspace_status"])
            # alive: input, Context writes, project files, background jobs
            code, d = self.api.post_input(self.human, {"text": f"fg: pwd; echo m{n}", "client_id": f"c{n}"}, {}, sid)
            self.assertEqual(code, 202, d)
            self.idle(sid)
            self.assertIn(os.path.realpath(r), [i for i in self.store.items(sid) if i["type"] == "tool_result"][-1]["text"])
            msg = next(i for i in self.store.items(sid) if i["type"] == "message")
            self.assertEqual(self.api.post_pin(self.human, {}, {}, sid, msg["id"])[0], 200)
            self.assertNotIn(self.api.post_fold(self.human, {}, {}, sid)[1].get("reason"), ("discarded", "ended"))
            self.assertIsNone(self.runner.jobs.wake_blocked(sid))
        for ref, n in refs:
            self.assertEqual(git(r, "show", f"{ref}:work.txt"), str(n))

    def test_what_a_discard_would_lose_counts_too(self):
        r = self.repo()
        self.put(os.path.join(r, ".gitignore"), ".env\n")
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "i")
        sid = self.plain(r)
        c = self.ok(self.switch(sid, True))["session"]["placement"]["root"]
        self.put(os.path.join(c, ".env"))
        d = self.no(self.switch(sid, False), 409, "unmerged")
        self.assertIn("1 ignored file", d["error"])
        self.assertFalse(d["workspace_status"]["pending"])
        os.unlink(os.path.join(c, ".env"))
        # commits on a branch that isn't checked out are in no file of the clone
        git(c, "checkout", "-q", "-b", "idea")
        self.put(os.path.join(c, "idea.txt"))
        git(c, "add", "-A")
        git(c, "commit", "-q", "-m", "an idea")
        git(c, "checkout", "-q", "-")
        d = self.no(self.switch(sid, False), 409, "unmerged")
        self.assertIn("an idea", d["workspace_status"]["lost_on_discard"]["commits"]["names"][0])
        git(c, "branch", "-q", "-D", "idea")   # it is in the reflog still
        self.assertIn("doesn't have", self.no(self.switch(sid, False), 409, "unmerged")["error"])
        n = self.ok(self.switch(sid, False, discard=True))["session"] and self.notices(sid)[-1]
        self.assertIn("Not kept anywhere: 1 commit(s)", n["model_text"])
        self.assertIn("Not kept: 1 commit(s)", n["text"])

    def lost(self, c_cmds):
        """(lost_on_discard, clone, sid) after running git commands (lists) and file writes (pairs) in a fresh sandbox."""
        shutil.rmtree(os.path.join(self.tmp, "repo"), True)
        r = self.repo()
        git(r, "tag", "v0")
        git(r, "commit", "-q", "--allow-empty", "-m", "second")
        sid = self.plain(r)
        c = self.ok(self.switch(sid, True))["session"]["placement"]["root"]
        for x in c_cmds:
            if isinstance(x, tuple):
                self.put(os.path.join(c, x[0]), x[1])
                git(c, "add", "-A")
            else:
                git(c, *x)
        return SB.refresh(self.runner, sid)["lost_on_discard"], c, sid

    def test_commits_no_file_shows(self):
        """Whatever still names them, or only the reflog does: work that isn't in the files is never dropped unasked."""
        commit, back = ["commit", "-q", "-m", "an idea"], ["checkout", "-q", "-"]
        idea = ("idea.txt", "x\n")
        for name, cmds in {
                "tag": [["checkout", "-q", "--detach"], idea, commit, ["tag", "t"], back],
                "annotated tag": [["checkout", "-q", "--detach"], idea, commit, ["tag", "-a", "-m", "m", "t"], back],
                "other ref": [["checkout", "-q", "--detach"], idea, commit, ["update-ref", "refs/x/y", "HEAD"], back],
                "detached": [["checkout", "-q", "--detach"], idea, commit, back],
                "reset away": [idea, commit, ["reset", "-q", "--hard", "HEAD~1"]],
                "amended, but tagged": [idea, commit, ["tag", "t"], ("idea.txt", "y\n"), ["commit", "-q", "--amend", "-m", "b"]],
        }.items():
            with self.subTest(name):
                lost, _, sid = self.lost(cmds)
                self.assertEqual(lost["commits"]["count"], 1, lost)
                self.assertIn("an idea", lost["commits"]["names"][0])
                self.no(self.switch(sid, False), 409, "unmerged")

    def test_commits_whose_content_is_kept_dont_nag(self):
        commit, idea, more = ["commit", "-q", "-m", "an idea"], ("idea.txt", "x\n"), ("more.txt", "m\n")
        for name, cmds in {
                "nothing": [],
                "ordinary": [idea, commit, ("idea.txt", "y\n"), commit],
                "amended with another file": [idea, commit, more, ["commit", "-q", "--amend", "-m", "b"]],
                "squashed by a soft reset": [idea, commit, ("idea.txt", "y\n"), commit, ["reset", "-q", "--soft", "HEAD~2"], commit],
                "uncommitted again": [idea, commit, ["reset", "-q", "HEAD~1"]],
                "cherry-picked, then edited": [["checkout", "-q", "-b", "side"], idea, commit, ["checkout", "-q", "-"], more, commit,
                                               ["cherry-pick", "side"], ("idea.txt", "z\n"), commit],
                "stashed": [idea, commit, ("idea.txt", "y\n"), ["stash", "-q"]],
                "deletion": [["rm", "-q", "README"], commit, more, ["commit", "-q", "--amend", "-m", "b"]],
        }.items():
            with self.subTest(name):
                lost, _, _ = self.lost(cmds)
                self.assertNotIn("commits", lost)
                self.assertNotIn("replaced", lost)
                self.assertEqual(lost["stashes"]["count"], int(name == "stashed"))

    def test_replaced_versions_are_said_not_asked(self):
        commit, idea = ["commit", "-q", "-m", "an idea"], ("idea.txt", "x\n")
        for name, cmds in {
                "amend": [idea, commit, ("idea.txt", "y\n"), ["commit", "-q", "--amend", "-m", "b"]],
                "rebase that drops one": [idea, commit, ("more.txt", "m\n"), ["commit", "-q", "-m", "more"],
                                          ["-c", "sequence.editor=sed -i 1d", "rebase", "-q", "-i", "HEAD~2"]],
        }.items():
            with self.subTest(name):
                lost, _, sid = self.lost(cmds)
                self.assertNotIn("commits", lost, lost)
                self.assertIn("replaced", lost)
                self.assertTrue(self.store.session(sid)["workspace_status"]["pending"])
                self.assertEqual(self.merge(sid)[0], 200)
                self.ok(self.switch(sid, False))
                for k in ("text", "model_text"):
                    self.assertIn("older version(s) of commits", self.notices(sid)[-1][k])

    def test_processes_left_outside(self):
        sid = self.plain(self.repo())
        other = self.api.create_session(self.human, {"model": "m", "placement": {"kind": "tin", "path": self.tmp}}, {})[1]["id"]
        self.say(other, "fg: setsid sleep 61 > /dev/null 2>&1 & echo $! > other.pid")
        script = os.path.join(self.tmp, "server.py")
        self.put(script, "import time\ntime.sleep(60)\n")
        pids = []
        self.addCleanup(lambda: [os.kill(p, 9) for p in pids])
        self.say(sid, f"fg: API_KEY=s3cret setsid {sys.executable} {script} --token=s3cret > /dev/null 2>&1 & "
                      f"echo $! > {self.tmp}/pid")
        pids += [int(self.read(os.path.join(self.tmp, f))) for f in ("pid", "other.pid")]
        d = self.no(self.switch(sid, True), 409, "processes")
        self.assertEqual([p["pid"] for p in d["processes"]], pids[:1])
        self.assertTrue(d["processes"][0]["cmd"].endswith(" server.py"), d)
        self.assertNotIn("s3cret", json.dumps(d))
        self.assertEqual(self.store.session(sid)["placement"]["kind"], "tin")
        self.ok(self.switch(sid, True, allow_processes=True))
        os.kill(pids[0], 0)   # nothing was stopped
        n = self.notices(sid)[-1]
        self.assertEqual(n["processes"], d["processes"])
        for k in ("text", "model_text"):
            self.assertIn(f"(pid {pids[0]})", n[k])
        # what runs in the sandbox isn't marked
        self.assertIn("unmarked", self.result(self.say(sid, "fg: echo ${LIGAND_SESSION:-unmarked}"))["text"])

    def test_process_labels(self):
        for argv, want in ((["/usr/bin/node", "/x/vite.js", "--key", "k"], "node vite.js"), (["npm run dev"], "npm run dev"),
                           (["python3", "-m", "http.server", "80"], "python3 -m http.server"), (["mysql", "-phunter2"], "mysql"),
                           (["bash", "-lc", "curl -H secret"], "bash"), (["login", "hunter2"], "login"),
                           (["KEY=abc def"], "comm"), ([], "comm")):
            self.assertEqual(T._proc_label(b"\0".join(a.encode() for a in argv), "comm"), want)

    def test_submodules(self):
        r = self.repo()
        sub = os.path.join(self.tmp, "subrepo")
        os.makedirs(sub)
        git(sub, "init", "-q")
        git(sub, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "s")
        git(r, "-c", "protocol.file.allow=always", "submodule", "add", "-q", sub, "vendor/lib")
        git(r, "config", "-f", ".gitmodules", "submodule.vendor/lib.ignore", "all")
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "sub")
        sid = self.plain(r)
        self.put(os.path.join(r, "vendor", "lib", "edit.txt"))
        self.assertEqual(self.no(self.switch(sid, True), 409, "canonical_dirty")["files"], ["vendor/lib"])
        s = self.ok(self.switch(sid, True, allow_dirty=True))["session"]
        self.assertIn("Submodules are empty folders in it (vendor/lib)", self.notices(sid)[-1]["model_text"])
        self.assertIn("Submodules are empty", self.runner.build(s)[0]["content"])

    def test_what_is_said_about_tmp(self):
        sid = self.plain(self.repo())
        self.ok(self.switch(sid, True))
        self.say(sid, "hi")
        tmp = os.path.join(self.tmp, "cache", "sessions", sid, "tmp")
        self.assertIn("It doesn't have what was put in the real /tmp", self.notices(sid)[-1]["model_text"])
        os.makedirs(tmp, exist_ok=True)
        self.put(os.path.join(tmp, "f"))
        self.ok(self.switch(sid, False))
        self.ok(self.switch(sid, True))
        self.assertTrue(os.path.exists(os.path.join(tmp, "f")))
        self.assertIn("still has what your earlier sandbox left", self.notices(sid)[-1]["model_text"])

    def test_one_creation_at_a_time(self):
        """The server died while the worker was making the sandbox; the next "on" comes before that is done."""
        r = self.repo()
        sid = self.plain(r)
        real, inside, go, first = W._create_worktree, threading.Event(), threading.Event(), []

        def slow(*a, **k):
            if not inside.is_set():
                inside.set()
                go.wait(20)
            return real(*a, **k)
        W._create_worktree = slow
        self.addCleanup(setattr, W, "_create_worktree", real)
        h = self.store.session(sid)["handle"]
        a = threading.Thread(target=lambda: first.append(W.ws_create(T.Ctx(cwd="/"), r, h, sid, 1)))
        a.start()
        self.assertTrue(inside.wait(10))
        out = []
        b = threading.Thread(target=lambda: out.append(self.switch(sid, True)))
        b.start()
        time.sleep(0.5)
        go.set()
        a.join(30)
        b.join(30)
        one, two = json.loads(first[0].text)["placement"], self.ok(out[0])["session"]["placement"]
        self.assertEqual([one["branch"], two["branch"]], [f"ligand/{h}", f"ligand/{h}-s2"])
        self.assertTrue(os.path.isdir(one["root"]) and os.path.isdir(two["root"]))

    def test_off_after_a_discard(self):
        r = self.repo()
        sid = self.create(r)[1]["id"]   # sandboxed at creation
        c = self.store.session(sid)["placement"]["root"]
        self.put(os.path.join(c, "w.txt"))
        self.assertEqual(self.api.post_discard(self.human, {}, {}, sid)[0], 200)
        self.no(self.switch(sid, True), 409, "already")
        out = self.ok(self.switch(sid, False))
        self.assertEqual(out["receipt"]["kept_ref"], f"refs/ligand-discarded/{out['session']['handle']}")
        self.assertIsNone(out["session"]["workspace_status"])
        self.say(sid, "fg: touch here")
        self.assertTrue(os.path.exists(os.path.join(r, "here")))
        self.assertTrue(self.ok(self.switch(sid, True, allow_dirty=True))["session"]["placement"]["branch"].endswith("-s2"))

    def test_who_and_when(self):
        r = self.repo()
        sid = self.plain(r)
        self.assertEqual(self.switch(sid, True, me=self.mica)[0], 404)
        s = self.store.session(sid)
        self.store.update_session(sid, {"participants": s["participants"] + [self.mica["id"]]})
        self.assertEqual(self.switch(sid, True, me=self.mica)[0], 403)
        for body in ({}, {"on": 1}, {"on": "true"}):
            self.assertEqual(self.api.post_sandbox(self.human, body, {}, sid)[0], 400)
        self.no(self.switch(sid, False), 409, "already")
        self.runner.sandboxes = False
        self.no(self.switch(sid, True), 503, "sandboxes_disabled")
        self.runner.sandboxes = True
        self.ok(self.switch(sid, True))
        self.runner.sandboxes = False   # going back is allowed
        self.ok(self.switch(sid, False))
        self.assertEqual(self.api.post_input(self.human, {"text": "hi", "client_id": "c"}, {}, sid)[0], 202)
        self.idle(sid)
        self.runner.sandboxes = True
        self.store.update_session(sid, {"state": "ended"})
        self.no(self.switch(sid, True), 409, "ended")

    def test_failed_creation_changes_nothing(self):
        r = self.repo()
        sid = self.plain(r)
        before = self.store.session(sid), self.store.items(sid), self.store.last_seq
        real = W.status

        def broken(pl):
            raise W.WsError("no luck")
        W.status = broken
        self.addCleanup(setattr, W, "status", real)
        code, d = self.switch(sid, True)
        self.assertEqual(code, 400, d)
        W.status = real
        self.assertEqual((self.store.session(sid), self.store.items(sid), self.store.last_seq), before)
        for d in ("sandboxes", "shadows"):
            self.assertEqual(os.listdir(os.path.join(self.tmp, "cache", d)), [])
        run, self.runner.executor = self.runner.executor, lambda n, a, c: T.ToolResult(False, "down", "worker unavailable")
        self.assertEqual(self.switch(sid, True)[0], 502)
        self.runner.executor = run
        SB.RUNNER, old = SB.Bwrap(path=None), SB.RUNNER
        path, os.environ["PATH"] = os.environ["PATH"], self.tmp
        try:
            self.no(self.switch(sid, True), 503, "no_sandbox")
        finally:
            os.environ["PATH"], SB.RUNNER = path, old
        self.assertEqual((self.store.session(sid), self.store.last_seq), (before[0], before[2]))
        self.assertEqual(self.runner.held, {})
        self.ok(self.switch(sid, True))

    def during(self, tool, call, then):
        real, inside, go, out = self.runner.executor, threading.Event(), threading.Event(), []

        def slow(name, args, ctx):
            if name == tool:
                inside.set()
                go.wait(20)
            return real(name, args, ctx)
        self.runner.executor = slow
        t = threading.Thread(target=lambda: out.append(call()), daemon=True)
        t.start()
        self.assertTrue(inside.wait(10))
        try:
            then()
        finally:
            go.set()
            t.join(30)
            self.runner.executor = real
        return out[0]

    def test_nothing_starts_meanwhile(self):
        r = self.repo()
        sid = self.plain(r)
        self.say(sid, "hello")
        for tool, want in (("ws_create", True), ("ws_status", False), ("ws_discard", False)):
            with self.subTest(tool):
                if not want and self.store.session(sid)["placement"]["kind"] == "tin":
                    self.ok(self.switch(sid, True))

                def then():
                    n = len(self.store.items(sid))
                    got = self.api.post_input(self.human, {"text": "hi", "client_id": tool}, {}, sid)
                    self.no(got, 409, "busy")
                    self.assertEqual(len(self.store.items(sid)), n)
                    for on in (True, False):
                        self.no(self.switch(sid, on), 409, "busy")
                    t = self.store.create_turn({"id": new_id("trn"), "session": sid, "actor": self.human["id"],
                                                "client_id": None, "started": now(), "ended": None})
                    self.assertFalse(self.runner.start_turn(sid, t))
                    self.runner.jobs.deliver(sid, "Background job job_1 exited", {"id": "job_1"})
                    time.sleep(0.2)
                    self.assertFalse(self.runner.busy(sid))
                calls = len(self.model.seen)
                self.ok(self.during(tool, lambda: self.switch(sid, want), then))
                t0 = time.time()   # the job's wake was put off, and runs in the new place
                while (len(self.model.seen) == calls or self.runner.busy(sid)) and time.time() - t0 < 10:
                    time.sleep(0.02)
                self.assertIn(self.store.session(sid)["placement"]["path"], self.model.seen[-1][0]["content"])
                self.alternates(self.model.seen[-1])

    def test_busy_session(self):
        sid = self.plain(self.repo())
        self.say(sid, "bg: sleep 30")
        self.no(self.switch(sid, True), 409, "busy")
        self.runner.jobs.kill(self.store.session(sid), self.store.session(sid)["jobs"][0]["id"])
        self.ok(self.switch(sid, True))
        with self.runner.lock:
            self.runner.active[sid] = threading.Event()
        self.no(self.switch(sid, False), 409, "running")
        self.runner.active.pop(sid)

    def test_a_late_status_never_lands_on_the_new_placement(self):
        """GET /pending-merges?refresh=1 (not held) was still looking when the sandbox went away."""
        r = self.repo()
        sid = self.plain(r)
        self.ok(self.switch(sid, True))
        st = self.store.session(sid)["workspace_status"]
        raw = {k: v for k, v in st.items() if k not in ("created_at", "updated_at")}
        self.assertEqual(self.during("ws_status", lambda: (200, SB.refresh(self.runner, sid)), lambda: self._swap(sid))[1], None)
        self.assertIsNone(self.store.session(sid)["workspace_status"])
        self.assertIsNone(SB.refresh(self.runner, sid, raw))

    def _swap(self, sid):
        self.store.switch_sandbox(sid, {"placement": {"kind": "tin", "path": "/"}, "workspace_status": None},
                                  {"kind": "sandbox", "on": False, "text": "off"}, self.human["id"])

    # ---- crashes
    class Crash(BaseException):
        pass

    def crash(self, sid, at, after=True):
        """Switch off with discard, and die (no cleanup code runs) right after or before step `at`."""
        real = self.runner.executor
        sw = self.store.switch_sandbox
        if at == "commit":
            self.store.switch_sandbox = lambda *a, **k: (_ for _ in ()).throw(self.Crash())

        def ex(name, args, ctx):
            if name == at and not after:
                raise self.Crash()
            r = real(name, args, ctx)
            if name == at:
                raise self.Crash()
            return r
        self.runner.executor = ex
        try:
            with self.assertRaises(self.Crash):
                self.switch(sid, False, discard=True)
        finally:
            self.runner.executor, self.store.switch_sandbox = real, sw
        self.assertIsNotNone(self.store.session(sid)["sandbox_switch"])

    def settled(self, sid):
        t0 = time.time()
        while self.runner.held and time.time() - t0 < 20:
            time.sleep(0.02)
        self.assertEqual(self.runner.held, {})
        return self.store.session(sid)

    def test_server_dies_while_switching_off(self):
        self.addCleanup(setattr, SW, "RESUME_WAIT", SW.RESUME_WAIT)
        SW.RESUME_WAIT = 0.05
        r = self.repo()
        for at, after in (("ws_discard", False), ("ws_discard", True), ("commit", None)):
            with self.subTest(at=at, after=after):
                sid = self.plain(r)
                pl = self.ok(self.switch(sid, True))["session"]["placement"]
                self.put(os.path.join(pl["root"], "w.txt"), "precious\n")
                self.crash(sid, at, after)
                # the new process: the worker isn't up yet, and the session is held from the first request on
                real = self.runner.executor
                self.runner.executor = lambda n, a, c: T.ToolResult(False, "down", "worker unavailable")
                self.assertEqual(SW.resume(self.runner), [sid])
                time.sleep(0.15)
                self.no(self.api.post_input(self.human, {"text": "hi", "client_id": "c"}, {}, sid), 409, "busy")
                self.runner.executor = real
                s = self.settled(sid)
                self.assertEqual((s["placement"]["kind"], s["workspace_status"], s["sandbox_switch"]), ("tin", None, None))
                ref = self.notices(sid)[-1]["receipt"]["kept_ref"]
                self.assertEqual(git(r, "show", f"{ref}:w.txt"), "precious")
                self.assertEqual(SW.resume(self.runner), [])

    def test_the_real_server_finishes_it_at_startup(self):
        """`ligand serve` on a database that says a switch was under way (no bwrap: the clone goes to the trash whole)."""
        r = self.repo()
        sid = self.plain(r)
        pl = self.ok(self.switch(sid, True))["session"]["placement"]
        self.put(os.path.join(pl["root"], "w.txt"), "precious\n")
        self.crash(sid, "ws_discard", False)
        _, key = self.store.add_participant("h2", "human", "H")
        with socket.socket() as k:
            k.bind(("127.0.0.1", 0))
            port = k.getsockname()[1]
        self.put(os.path.join(self.tmp, "db", "config.json"), json.dumps({
            "host": "127.0.0.1", "port": port, "providers": {"stub": {"type": "stub"}},
            "models": [{"id": "stub", "provider": "stub", "label": "S"}]}))
        home = os.path.join(self.tmp, "home")
        os.makedirs(home)
        p = subprocess.Popen([sys.executable, "-m", "ligand", "serve", self.store.dir], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, env={**os.environ, "HOME": home},
                             cwd=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
        try:
            for line in p.stdout:
                if line.startswith("ligand on"):
                    break
            t0, s = time.time(), None
            while time.time() - t0 < 20 and (s is None or s["sandbox_switch"]):
                time.sleep(0.05)
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/sessions/{sid}",
                                             headers={"Authorization": f"Bearer {key}"})
                with urllib.request.urlopen(req, timeout=10) as f:
                    d = json.load(f)
                s = d["session"]
        finally:
            p.terminate()
            p.communicate(timeout=20)
        self.assertEqual((s["placement"], s["workspace_status"]), ({"kind": "tin", "path": os.path.realpath(r)}, None))
        self.assertEqual(self.read(os.path.join(d["items"][-1]["receipt"]["trash"], "w.txt")), "precious\n")

    def test_worker_dies_after_moving_the_clone(self):
        """The clone is in the trash, half deleted, and the answer never came: the next try says where things are."""
        r = self.repo()
        sid = self.plain(r)
        pl = self.ok(self.switch(sid, True))["session"]["placement"]
        self.put(os.path.join(pl["root"], "w.txt"), "precious\n")
        real, rm = self.runner.executor, W._rmtree

        def die(p, *a):
            raise KeyboardInterrupt
        W._rmtree = die

        def ex(name, args, ctx):
            try:
                return real(name, args, ctx)
            except KeyboardInterrupt:
                return T.ToolResult(False, "ligand-worker closed the connection", "worker error")
        self.runner.executor = ex
        code, d = self.switch(sid, False, discard=True)
        W._rmtree, self.runner.executor = rm, real
        self.assertEqual(code, 502, d)
        self.assertIn("is gone", d["workspace_status"]["error"])
        s = self.store.session(sid)
        self.assertEqual((s["placement"], s["sandbox_switch"]), (pl, None))   # nothing claims it went through
        d = self.no(self.switch(sid, False), 409, "unmerged")
        self.assertIn("couldn't be checked", d["error"])
        got = self.ok(self.switch(sid, False, discard=True))["receipt"]
        self.assertEqual(git(r, "show", f"{got['kept_ref']}:w.txt"), "precious")
        self.assertTrue(os.path.isdir(got["trash"]))
        self.assertFalse(os.path.exists(os.path.join(got["trash"], ".git")))   # made inert this time
        self.assertIn("cut short", got["kept_error"])

    def test_gives_up_truthfully(self):
        self.addCleanup(setattr, SW, "RESUME_WAIT", SW.RESUME_WAIT)
        SW.RESUME_WAIT = 0.01
        sid = self.plain(self.repo())
        pl = self.ok(self.switch(sid, True))["session"]["placement"]
        self.put(os.path.join(pl["root"], "w.txt"))
        self.crash(sid, "ws_discard", False)
        real = self.runner.executor
        self.runner.executor = lambda n, a, c: T.ToolResult(False, "no", "error") if n == "ws_discard" else real(n, a, c)
        SW.resume(self.runner)
        s = self.settled(sid)
        self.runner.executor = real
        self.assertEqual((s["placement"], s["sandbox_switch"]), (pl, None))
        self.assertTrue(s["workspace_status"]["pending"])
        self.assertIn(sid, [p["session"] for p in self.api.pending_merges(self.human, {}, {})[1]["pending"]])

    def test_server_dies_while_switching_on(self):
        r = self.repo()
        sid = self.plain(r)
        sw = self.store.switch_sandbox
        self.store.switch_sandbox = lambda *a, **k: (_ for _ in ()).throw(self.Crash())
        with self.assertRaises(self.Crash):
            self.switch(sid, True)
        self.store.switch_sandbox = sw
        self.assertEqual(self.store.session(sid)["placement"]["kind"], "tin")
        self.assertEqual(SW.resume(self.runner), [])
        self.assertTrue(self.ok(self.switch(sid, True))["session"]["placement"]["branch"].endswith("-s2"))

    def test_gone_real_folder(self):
        r = self.repo()
        sid = self.plain(os.path.join(r, "sub"))
        c = self.ok(self.switch(sid, True))["session"]["placement"]["root"]
        os.rename(r, r + "-elsewhere")   # e.g. its disk isn't mounted
        self.no(self.switch(sid, False, discard=True), 409, "source_missing")
        self.assertTrue(os.path.isdir(c))
        self.assertIsNone(self.store.session(sid).get("sandbox_switch"))

    def test_subfolder_merged_away(self):
        for how in ("renamed", "a link"):
            with self.subTest(how):
                shutil.rmtree(os.path.join(self.tmp, "repo"), True)
                r = os.path.realpath(self.repo())
                os.makedirs(os.path.join(r, "pkg", "deep"))
                self.put(os.path.join(r, "pkg", "deep", "f"))
                self.put(os.path.join(r, "pkg", "stays"))
                git(r, "add", "-A")
                git(r, "commit", "-q", "-m", "p")
                sid = self.plain(os.path.join(r, "pkg", "deep"))
                c = self.ok(self.switch(sid, True))["session"]["placement"]["root"]
                os.rename(os.path.join(c, "pkg", "deep"), os.path.join(c, "pkg", "other"))
                if how == "a link":
                    os.symlink("/etc", os.path.join(c, "pkg", "deep"))
                self.assertEqual(self.merge(sid)[0], 200)
                s = self.ok(self.switch(sid, False))["session"]
                self.assertEqual(s["placement"], {"kind": "tin", "path": os.path.join(r, "pkg")})
                n = self.notices(sid)[-1]
                self.assertEqual((n["path"], n["source"]), (os.path.join(r, "pkg"), os.path.join(r, "pkg", "deep")))
                for k in ("text", "model_text"):
                    self.assertIn("doesn't exist any more", n[k])

    def test_source_of_an_older_placement(self):
        pl = dict(self.create(self.repo())[1]["placement"])
        del pl["repo_git_dir"]
        self.assertEqual(W.ws_source(T.Ctx(cwd="/"), pl).text, pl["source"])

    def test_resume_without_the_real_folder(self):
        self.addCleanup(setattr, SW, "RESUME_WAIT", SW.RESUME_WAIT)
        r = self.repo()
        for at in ("ws_discard", "commit"):   # died before / after the sandbox was removed
            with self.subTest(at):
                SW.RESUME_WAIT = 0.01
                sid = self.plain(r)
                pl = self.ok(self.switch(sid, True))["session"]["placement"]
                self.put(os.path.join(pl["root"], "w.txt"))
                self.crash(sid, at, False)
                os.rename(r, r + "-elsewhere")
                SW.resume(self.runner)
                s = self.settled(sid)
                self.assertEqual((s["placement"], s["sandbox_switch"]), (pl, None))
                self.assertEqual(s["workspace_status"]["state"], "active" if at == "ws_discard" else "discarded")
                os.rename(r + "-elsewhere", r)
                self.assertEqual(self.ok(self.switch(sid, False, discard=True))["session"]["placement"]["path"],
                                 os.path.realpath(r))
                self.assertTrue(self.notices(sid)[-1]["receipt"]["kept_ref"])

    # ---- memory and the project pass
    def test_folding(self):
        sid = self.plain(self.repo())
        self.ok(self.switch(sid, True))   # before any message: the notice comes first
        self.say(sid, "first")
        self.alternates(self.model.seen[-1])
        self.assertNotIn("continuing user turn", self.text(self.model.seen[-1]))
        for i in range(5):
            self.say(sid, f"m{i} " + "x" * 5000)
        self.model.seen.clear()
        self.runner.folder.kick = lambda s: None
        while self.runner.folder.fold_once(sid, manual=True):
            pass
        self.assertIn("[ligand sandbox notice]", self.text(self.model.seen[0]))   # the memory is written knowing it
        self.alternates(self.model.seen[0])
        self.say(sid, "after")
        last = self.model.seen[-1]
        self.alternates(last)
        self.assertNotIn("[ligand sandbox notice]", self.text(last))
        self.assertIn("<sandbox>", last[0]["content"])

    def test_notice_size_is_counted(self):
        it = {"type": "notice", "kind": "sandbox", "text": "t", "model_text": "x" * 100}
        self.assertGreater(M._size(it), 100)
        self.assertEqual(M._size({"type": "notice", "kind": "info", "text": "t"}), 0)

    def test_project_pass_ignores_sandboxed_work(self):
        r = self.repo()
        self.put(os.path.join(r, "AGENTS.md"), "facts\n")
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "a")
        sid = self.plain(r)
        state = self.runner.project.state
        self.say(sid, "fg: touch t; rm t")
        self.ok(self.switch(sid, True))
        self.assertNotIn(sid, state.start_fp)
        self.assertIsNone(state.run_once(sid, force=True))
        self.say(sid, "fg: echo gone > discarded.txt")
        self.ok(self.switch(sid, False, discard=True))
        self.assertNotIn(sid, state.start_fp)
        self.assertEqual(self.store.session(sid)["project_state_seq"], self.store.items(sid)[-1]["seq"])
        calls = len(self.model.seen)
        self.assertIsNone(state.run_once(sid, force=True))   # nothing since: discarded work isn't news
        self.assertEqual(len(self.model.seen), calls)


class OverlaySwitch(SwitchBase):
    def test_round_trip(self):
        d = os.path.realpath(os.path.join(self.tmp, "notes"))
        os.makedirs(d)
        self.put(os.path.join(d, "a.txt"), "one\n")
        sid = self.plain(d)
        trash = []
        for n in (1, 2):
            s = self.ok(self.switch(sid, True))["session"]
            pl = s["placement"]
            self.assertEqual((pl["workspace"], pl["path"], pl["source"]), ("overlay", d, d))
            self.assertIn("paths stay the same", self.notices(sid)[-1]["model_text"])
            self.assertIn(f"overlay of {d}", self.runner.build(s)[0]["content"])
            self.put(os.path.join(pl["upper"], "new.txt"), f"{n}\n")
            self.no(self.switch(sid, False), 409, "unmerged")
            out = self.ok(self.switch(sid, False, discard=True))
            trash.append(out["receipt"]["trash"])
            self.assertEqual(out["session"]["placement"], {"kind": "tin", "path": d})
        self.assertEqual(len(set(trash)), 2)
        for n, t in enumerate(trash, 1):
            with open(os.path.join(t, "upper", "new.txt")) as f:
                self.assertEqual(f.read(), f"{n}\n")
        self.ok(self.switch(sid, True))   # nothing changed: no discard needed
        self.ok(self.switch(sid, False))

    def test_cut_short(self):
        d = os.path.join(self.tmp, "notes")
        os.makedirs(d)
        sid = self.plain(d)
        pl = self.ok(self.switch(sid, True))["session"]["placement"]
        self.put(os.path.join(pl["upper"], "w.txt"), "precious\n")
        ctx = T.Ctx(cwd="/")
        a = json.loads(W.ws_discard(ctx, pl).text)
        b = json.loads(W.ws_discard(ctx, pl).text)   # the first answer got lost
        self.assertEqual((b["trash"], b["kept_error"]), (a["trash"], None))
        self.assertTrue(os.path.exists(os.path.join(b["trash"], "upper", "w.txt")))


if __name__ == "__main__":
    unittest.main()
