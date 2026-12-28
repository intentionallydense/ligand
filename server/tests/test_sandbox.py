"""Sandboxed sessions (docs/wire.md, Sandboxes): git worktree / overlay workspaces, the bwrap argv, status,
diff, merge, discard, pending merges. bwrap itself needs user namespaces, which this box may lack, so the
runner is injected: Passthrough (and a marking subclass) runs the real code path without isolation."""
import errno
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import project as PJ  # noqa: E402
from ligand import sandbox as SB  # noqa: E402
from ligand import tools as T  # noqa: E402
from ligand import workspace as W  # noqa: E402
from ligand.hooks import Hooks  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.server import Api  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402


class Marking(SB.Passthrough):
    """Passthrough that tags everything it wraps, so tests can see a call went through the sandbox runner."""

    def argv(self, sp, inner, chdir="/"):
        return ["env", "-C", chdir, "IN_LIGAND_SANDBOX=" + sp["workspace"]] + list(inner)   # (bwrap goes to chdir, too)


class Scripted:
    """'fg: CMD' -> bash CMD; 'bg: CMD' -> background bash; anything else (and after a tool result) -> 'ok'."""

    def stream(self, model, messages, tools, session_id=None):
        last = messages[-1]
        c = last.get("content") or ""
        if isinstance(c, str):
            c = re.sub(r"\[sent [^\]]*\]\n", "", c)      # when it was sent (memory.stamp)
        if last["role"] == "user" and isinstance(c, str) and c.split(":", 1)[0].split()[-1:] in (["fg"], ["bg"]):
            kind, cmd = c.split(":", 1)
            args = {"command": cmd.strip(), "background": kind.split()[-1] == "bg"}
            yield ("tool_call", {"id": f"call_{time.time_ns()}", "name": "bash", "arguments": json.dumps(args)})
        else:
            yield ("text", "ok")
        yield ("done", {"finish": "stop", "usage": None})


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class Base(unittest.TestCase):
    runner_cls = Marking

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ligand-sbx-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        old_runner, old_cache = SB.RUNNER, SB.CACHE_ROOT
        SB.RUNNER = self.runner_cls()
        SB.CACHE_ROOT = os.path.join(self.tmp, "cache")
        self.addCleanup(setattr, SB, "RUNNER", old_runner)
        self.addCleanup(setattr, SB, "CACHE_ROOT", old_cache)
        self.addCleanup(setattr, SB.TB, "ROOT", SB.TB.ROOT)
        SB.TB.ROOT = os.path.join(self.tmp, "toolboxes")
        self.store = Store(os.path.join(self.tmp, "db"))
        self.addCleanup(self.store.close)
        self.human, _ = self.store.add_participant("sylvia", "human", "Sylvia")
        self.mica, _ = self.store.add_participant("mica", "agent", "Mica")
        self.runner = Runner(self.store, {"s": Scripted()}, {"m": "s"}, sandboxes=True)
        self.runner.jobs.root = os.path.join(self.tmp, "cache", "sessions")
        self.runner.jobs.interval = 0.05
        self.runner.project.house_path = os.path.join(self.tmp, "no-house-rules.md")   # hermetic
        self.runner.project.state.kick = lambda sid: None   # no background project pass outliving the test
        self.api = Api(self.store, self.runner, [{"id": "m", "provider": "s", "label": "m"}])

    def repo(self):
        r = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(r, "sub"))
        git(r, "init", "-q", "-b", "main")
        git(r, "config", "user.name", "Sylvia")
        git(r, "config", "user.email", "s@example.org")
        with open(os.path.join(r, "sub", "a.txt"), "w") as f:
            f.write("one\ntwo\n")
        with open(os.path.join(r, "README"), "w") as f:
            f.write("hi\n")
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "init")
        return r

    def create(self, path, me=None, **extra):
        return self.api.create_session(me or self.human, {"model": "m", "placement": {"kind": "tin", "path": path},
                                                          "sandbox": True, **extra}, {})

    def say(self, sid, text):
        t = self.store.create_turn({"id": new_id("trn"), "session": sid, "actor": self.human["id"],
                                    "client_id": new_id("cli"), "started": now(), "ended": None})
        self.store.add_item(sid, t["id"], self.human["id"], "message", {"role": "user", "text": text})
        self.assertTrue(self.runner.start_turn(sid, t))
        t0 = time.time()
        while self.runner.busy(sid) and time.time() - t0 < 20:
            time.sleep(0.02)
        self.assertFalse(self.runner.busy(sid))
        return [it for it in self.store.items(sid) if it["turn"] == t["id"]]

    def merge(self, sid, fingerprint=None):
        """Merge the way the UI does: what GET /diff showed (its fingerprint), nothing newer."""
        if fingerprint is None:
            fingerprint = self.api.get_diff(self.human, {}, {}, sid)[1].get("fingerprint") or "none"
        return self.api.post_merge(self.human, {"fingerprint": fingerprint}, {}, sid)

    def result(self, items):
        return next(it for it in items if it["type"] == "tool_result")


class BwrapArgv(unittest.TestCase):
    """The argv is the security boundary; it can't be run here, so its shape is pinned down."""

    WT = {"workspace": "worktree", "root": "/home/u/.cache/ligand/sandboxes/h", "git_dir": "/home/u/r/.git",
          "branch": "ligand/h",
          "cache": "/home/u/.cache/ligand/sessions/ses_1", "spill": "/home/u/.cache/ligand/sessions/ses_1/spill",
          "tmp": "/home/u/.cache/ligand/sessions/ses_1/tmp"}

    def pos(self, a, *seq):
        for i in range(len(a) - len(seq) + 1):
            if a[i:i + len(seq)] == list(seq):
                return i
        self.fail(f"{seq} not in argv")

    def test_worktree(self):
        hide = [("/home/u/.ssh", True), ("/home/u/.config/git/credentials", False), ("/run/user/1000", True),
                ("/run/dbus", True), ("/run/docker.sock", False)]
        a = SB.bwrap_argv(self.WT, hide, chdir="/", bwrap="/bin/bwrap", home="/home/u",
                          keep=["/home/u/.gitconfig", "/home/u/.config/git"])
        s = " ".join(a)
        pos = lambda *seq: self.pos(a, *seq)  # noqa: E731
        self.assertEqual(a[0], "/bin/bwrap")
        self.assertEqual(a[-3:], ["--chdir", "/", "--"])
        for flag in ("--die-with-parent", "--unshare-pid", "--unshare-ipc", "--new-session"):
            self.assertIn(flag, a)
        self.assertIn("--unshare-net", a)      # none, unless it was entered through net.py (tests/test_net.py)
        self.assertNotIn("--unshare-all", a)
        self.assertIn("--proc /proc", s)
        # $HOME is an empty tmpfs; /tmp is the session's own dir, never the host's
        self.assertLess(pos("--ro-bind", "/", "/"), pos("--tmpfs", "/home/u"))
        self.assertNotIn("--bind /tmp /tmp", s)
        self.assertIn("--bind /home/u/.cache/ligand/sessions/ses_1/tmp /tmp", s)
        # what comes back into $HOME, after the tmpfs: read-only config, read-only spill dir, the workspace
        for k in ("/home/u/.gitconfig", "/home/u/.config/git"):
            self.assertGreater(pos("--ro-bind", k, k), pos("--tmpfs", "/home/u"))
        sp = "/home/u/.cache/ligand/sessions/ses_1/spill"
        self.assertGreater(pos("--ro-bind", sp, sp), pos("--tmpfs", "/home/u"))
        binds = [a[i + 1] for i, x in enumerate(a) if x == "--bind"]
        gd, root = self.WT["git_dir"], self.WT["root"]
        # writable: the session's /tmp and its own clone; nothing at all in the canonical repo's .git
        self.assertEqual(sorted(binds), sorted([self.WT["tmp"], root]))
        self.assertIn("--setenv UV_PYTHON_INSTALL_DIR /tmp/uv-python", s)     # not in $HOME, which is gone after each call
        # never mounted: the session cache dir itself (job files live there), ligand's cache, other sessions
        self.assertNotIn(self.WT["cache"], [a[i + 2] for i, x in enumerate(a) if x in ("--bind", "--ro-bind")])
        self.assertNotIn(self.WT["cache"] + "/jobs", s)
        # the canonical .git comes back read-only (the clone's alternates and origin), after the $HOME tmpfs
        self.assertGreater(pos("--ro-bind", gd, gd), pos("--tmpfs", "/home/u"))
        # secrets, sockets and /run secrets: after every mount, so nothing bound back re-exposes one; those that went
        # with the $HOME tmpfs and that no mount touches don't exist in there
        self.assertNotIn("--tmpfs /home/u/.ssh", s)
        mounts = [i for i, x in enumerate(a) if x in ("--bind", "--ro-bind", "--overlay") and a[i + 1] != "/dev/null"]
        for seq in (("--tmpfs", "/run/user/1000"), ("--ro-bind", "/dev/null", "/home/u/.config/git/credentials")):
            self.assertGreater(pos(*seq), max(mounts))
        for p in ("/run/user/1000", "/run/dbus"):
            self.assertGreater(pos("--tmpfs", p), pos("--bind", root, root))
        self.assertIn("--ro-bind /dev/null /run/docker.sock", s)
        self.assertIn("--unsetenv SSH_AUTH_SOCK", s)
        self.assertIn("--unsetenv DBUS_SESSION_BUS_ADDRESS", s)
        self.assertIn("--setenv GIT_CONFIG_KEY_0 gc.auto", s)

    def test_sockets_and_secrets_listed(self):
        for p in ("/run/user/{uid}", "/run/dbus", "/run/docker.sock", "/run/screen", "/run/secrets",
                  "/run/credentials", "/var/lib/ligand", "/run/ligand-worker"):
            self.assertIn(p, SB.HIDE_SYSTEM)

    def test_overlay(self):
        sp = {"workspace": "overlay", "root": "/home/u/notes", "upper": "/c/ov/h/upper", "work": "/c/ov/h/work",
              "cache": "/c/sessions/ses_2", "spill": "/c/sessions/ses_2/spill", "tmp": "/c/sessions/ses_2/tmp"}
        a = SB.bwrap_argv(sp, [], chdir="/home/u/notes", home="/home/u")
        i = a.index("--overlay-src")
        self.assertEqual(a[i:i + 6], ["--overlay-src", "/home/u/notes", "--overlay", "/c/ov/h/upper", "/c/ov/h/work",
                                      "/home/u/notes"])
        self.assertGreater(i, self.pos(a, "--tmpfs", "/home/u"))
        self.assertEqual(a[-3:], ["--chdir", "/home/u/notes", "--"])
        self.assertNotIn("/home/u/notes", [a[j + 1] for j, x in enumerate(a) if x == "--bind"])

    def test_secret_paths(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home, True)
        real_gpg = os.path.join(home, "elsewhere-gnupg")
        for d in (".ssh", ".config/sops", ".config/sops-nix", real_gpg, "src"):
            os.makedirs(os.path.join(home, d))
        os.symlink(real_gpg, os.path.join(home, ".gnupg"))
        open(os.path.join(home, ".netrc"), "w").close()
        got = dict(SB.secret_paths(home, uid=12345))
        self.assertTrue(got[os.path.join(home, ".ssh")])
        self.assertTrue(got[os.path.join(home, ".config/sops")])
        self.assertTrue(got[os.path.join(home, ".config/sops-nix")])   # the sops* glob
        self.assertTrue(got[real_gpg])                                   # a symlinked dir is covered at its target
        self.assertFalse(got[os.path.join(home, ".netrc")])             # files get /dev/null
        self.assertNotIn(os.path.join(home, "src"), got)
        self.assertNotIn(os.path.join(home, ".aws"), got)                # only what exists (mount points)

    def test_secret_paths_pewter_letters_t3_gemini_nix(self):
        """Pewter's and the letters' credentials, T3's and Gemini's state, nix-config's secrets: hidden, globs included."""
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home, True)
        hidden = (".config/pewter", ".config/pewter-cli", ".config/agent-letters", ".config/agent-letters.d", ".t3",
                  ".t3code", ".gemini", ".gemini-cli", "nix-config/secrets", "nix-config/secrets.yaml")
        for d in hidden + ("nix-config/hosts", ".config/nvim", "src/gemini"):
            os.makedirs(os.path.join(home, d))
        got = dict(SB.secret_paths(home, uid=12345))
        for d in hidden:
            self.assertIn(os.path.join(home, d), got, d)
        for d in ("nix-config/hosts", "nix-config", ".config/nvim", "src/gemini"):
            self.assertNotIn(os.path.join(home, d), got, d)

        def f(p):
            return SB.hidden_overlap(p, "/home/u/.cache/ligand", "/home/u", 1000)
        for p, want in (("/home/u/.config/pewter", "is /"), ("/home/u/.config/pewter-cli/token", "is inside"),
                        ("/home/u/.config/agent-letters", "is /"), ("/home/u/.t3", "is /"), ("/home/u/.t3code/x", "is inside"),
                        ("/home/u/.gemini/oauth", "is inside"), ("/home/u/nix-config", "contains"),
                        ("/home/u/nix-config/secrets", "is /"), ("/home/u/nix-config/secrets.yaml", "is /")):
            self.assertTrue((f(p) or "").startswith(want), (p, f(p)))
        for p in ("/home/u/nix-config/hosts", "/home/u/src/gemini", "/home/u/.config/nvim", "/home/u/t3"):
            self.assertIsNone(f(p), p)

    def test_hook_scripts_and_ro_paths(self):
        home = os.path.realpath(tempfile.mkdtemp(dir="/var/tmp"))
        self.addCleanup(shutil.rmtree, home, True)
        self.addCleanup(os.environ.__setitem__, "HOME", os.environ["HOME"])
        os.environ["HOME"] = home
        for p in (".claude/hooks/g.py", ".claude/hooks/other.py", ".claude/.credentials.json", ".claude/history.jsonl",
                  "lib/x", "proj/in.py", ".netrc"):
            os.makedirs(os.path.dirname(os.path.join(home, p)), exist_ok=True)
            open(os.path.join(home, p), "w").close()
        os.symlink(os.path.join(home, ".netrc"), os.path.join(home, "innocent"))
        sp = {"workspace": "overlay", "root": home + "/proj", "upper": "/c/u", "work": "/c/w", "spill": "/c/s", "tmp": "/c/t"}
        sp["ro"] = SB.ro_mounts(["~/lib", "~/nope", "/usr"], sp, home)
        self.assertEqual(sp["ro"], [(home + "/lib", home + "/lib")])
        cmd = "/usr/bin/env python3 -I ~/.claude/hooks/g.py ~/lib/x ~/.claude ~/innocent ~/.claude/.credentials.json > ~/log"
        mounts, unseen, unsafe = SB.hook_mounts(sp, cmd, None, home + "/proj", home)
        g = home + "/.claude/hooks/g.py"
        self.assertEqual((mounts, unsafe), ([(g, g)], []))
        self.assertEqual([u.split(" ")[0] for u in unseen],
                         [home + "/.claude", home + "/innocent", home + "/.claude/.credentials.json"])
        self.assertEqual(len(SB.hook_mounts(sp, "$CLAUDE_PROJECT_DIR/in.py", None, home + "/proj", home)[2]), 1)
        sp["ro"] += mounts
        hide = [(home + "/.claude/.credentials.json", False), ("/run/user/1", True)]
        a = SB.bwrap_argv(sp, hide, home=home)
        for p in (g, home + "/lib"):
            self.assertGreater(self.pos(a, "--ro-bind", p, p), self.pos(a, "--tmpfs", home))
            self.assertLess(self.pos(a, "--ro-bind", p, p), self.pos(a, "--tmpfs", "/run/user/1"))
        dests = [a[i + 2] for i, x in enumerate(a) if x in ("--bind", "--ro-bind")]
        self.assertEqual([d for d in dests if ".claude" in d], [g])
        self.assertNotIn(g, [a[i + 2] for i, x in enumerate(a) if x == "--bind"])

    def test_canonical_checkout_outside_home_is_covered(self):
        """Like one in $HOME: gone, except for its .git (read-only) and what a hook or the config names."""
        d = os.path.realpath(tempfile.mkdtemp(dir="/var/tmp"))
        self.addCleanup(shutil.rmtree, d, True)
        self.addCleanup(os.environ.__setitem__, "HOME", os.environ["HOME"])
        home, repo = d + "/home", d + "/srv/repo"
        os.environ["HOME"] = home
        os.makedirs(home)
        os.makedirs(repo + "/.git")
        for p in (repo + "/guard.sh", repo + "/lib"):
            open(p, "w").close()
        s = {"id": "ses_1", "placement": {"kind": "sandbox", "workspace": "worktree", "repo": repo, "path": home + "/c",
                                          "root": home + "/c", "git_dir": repo + "/.git", "branch": "ligand/h"}}
        sp = SB.prepare(SB.spec(s, home + "/cache", [repo + "/lib"]))
        mounts, _, _ = SB.hook_mounts(sp, repo + "/guard.sh", None, home + "/c", home)
        self.assertEqual(mounts, [(repo + "/guard.sh", repo + "/guard.sh")])
        sp["ro"] += mounts
        a = SB.bwrap_argv(sp, [], home=home, pkg=repo + "/server")
        cover = self.pos(a, "--tmpfs", repo)
        for p in (repo + "/.git", repo + "/guard.sh", repo + "/lib", repo + "/server"):
            self.assertGreater(self.pos(a, "--ro-bind", p, p), cover)
        # a write to an old path fails instead of vanishing: read-only, after the last mount; the clone stays writable
        ro = self.pos(a, "--remount-ro", repo)
        self.assertGreater(ro, max(i for i, x in enumerate(a) if x in ("--bind", "--ro-bind", "--tmpfs")))
        self.assertIn(["--bind", home + "/c", home + "/c"], [a[i:i + 3] for i in range(len(a))])
        s["placement"].update(repo=home + "/repo", git_dir=home + "/repo/.git")   # in $HOME: the same
        os.makedirs(home + "/repo/.git")
        a = SB.bwrap_argv(SB.prepare(SB.spec(s, home + "/cache")), [], home=home)
        order = [self.pos(a, *x) for x in (("--tmpfs", home), ("--tmpfs", home + "/repo"),
                                           ("--ro-bind", home + "/repo/.git", home + "/repo/.git"),
                                           ("--bind", home + "/c", home + "/c"), ("--remount-ro", home + "/repo"))]
        self.assertEqual(order, sorted(order))
        skills = home + "/.agents/skills"                       # the checkout is inside a folder that is shown: still covered
        s["placement"].update(repo=skills + "/x", git_dir=skills + "/x/.git")
        os.makedirs(skills + "/x/.git")
        a = SB.bwrap_argv(SB.prepare(SB.spec(s, home + "/cache", [skills])), [], home=home)
        order = [self.pos(a, *x) for x in (("--ro-bind", skills, skills), ("--tmpfs", skills + "/x"),
                                           ("--ro-bind", skills + "/x/.git", skills + "/x/.git"), ("--remount-ro", skills + "/x"))]
        self.assertEqual(order, sorted(order))

    def test_missing_bwrap_refuses(self):
        """No silent fallback: without bwrap a sandboxed call runs nothing, and no sandbox can be created."""
        old = SB.RUNNER
        SB.RUNNER = SB.Bwrap(path=None)
        self.addCleanup(setattr, SB, "RUNNER", old)
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        env_path = os.environ.get("PATH", "")
        os.environ["PATH"] = d   # no bwrap here
        self.addCleanup(os.environ.__setitem__, "PATH", env_path)
        marker = os.path.join(d, "ran")
        sp = {"workspace": "overlay", "root": d, "upper": d, "work": d, "cache": os.path.join(d, "c")}
        for name, args in (("bash", {"command": f"touch {marker}"}),
                           ("run_hook", {"command": f"touch {marker}"}),
                           ("write_file", {"path": marker, "content": "x"})):
            r = SB.dispatch(name, args, T.Ctx(cwd=d, sandbox=sp))
            self.assertFalse(r.ok)
            self.assertIn("bubblewrap", r.text)
        r = T.job_start(T.Ctx(cwd=d, sandbox=sp), os.path.join(d, "jobs"), "job_X1", f"touch {marker}")
        self.assertFalse(r.ok)
        self.assertIn("bubblewrap", r.text)
        time.sleep(0.2)
        self.assertFalse(os.path.exists(marker))
        r = W.ws_create(T.Ctx(cwd="/"), d, "amber-finch")
        self.assertFalse(r.ok)
        self.assertEqual(r.summary, "no sandbox")


class Worktree(Base):
    def test_lifecycle(self):
        repo = self.repo()
        code, s = self.create(os.path.join(repo, "sub"))
        self.assertEqual(code, 201, s)
        pl, sid, h = s["placement"], s["id"], s["handle"]
        self.assertEqual(pl["kind"], "sandbox")
        self.assertEqual(pl["workspace"], "worktree")
        self.assertEqual(pl["branch"], f"ligand/{h}")
        self.assertEqual(pl["root"], os.path.join(self.tmp, "cache", "sandboxes", h))
        self.assertEqual(pl["path"], os.path.join(pl["root"], "sub"))
        self.assertEqual(pl["source"], os.path.realpath(os.path.join(repo, "sub")))
        # a private clone on its own branch; nothing of it in the canonical repo
        self.assertEqual(git(pl["root"], "symbolic-ref", "HEAD"), f"refs/heads/ligand/{h}")
        self.assertEqual(git(repo, "branch", "--list", "ligand/*"), "")
        self.assertTrue(os.path.isdir(os.path.join(pl["root"], ".git")))
        ws = s["workspace_status"]
        for k in ("branch", "base_rev", "ahead", "dirty_files", "insertions", "deletions", "mergeable",
                  "created_at", "updated_at"):
            self.assertIn(k, ws)
        self.assertEqual((ws["ahead"], ws["dirty_files"], ws["pending"]), (0, 0, False))
        self.assertEqual(ws["base_rev"], git(repo, "rev-parse", "HEAD"))

        # the agent's tools run through the sandbox runner, in the worktree, never in the canonical copy
        items = self.say(sid, "fg: echo marker:$IN_LIGAND_SANDBOX; pwd; printf 'new\\n' > b.txt; echo three >> a.txt")
        out = self.result(items)["text"]
        self.assertIn("marker:worktree", out)
        self.assertIn(pl["path"], out)
        self.assertFalse(os.path.exists(os.path.join(repo, "sub", "b.txt")))
        # status is recomputed after the turn, on the session, in the list, and over session.updated
        ws = self.store.session(sid)["workspace_status"]
        self.assertEqual((ws["dirty_files"], ws["insertions"], ws["deletions"], ws["ahead"]), (2, 2, 0, 0))
        self.assertTrue(ws["pending"] and ws["mergeable"])
        self.assertIsNotNone(ws["pending_since"])
        listed = next(x for x in self.api.list_sessions(self.human, {}, {})[1]["sessions"] if x["id"] == sid)
        self.assertEqual(listed["workspace_status"]["dirty_files"], 2)
        evs = [d for _, typ, _, d in self.store.events_after(0, session=sid)
               if typ == "session.updated" and "workspace_status" in d["patch"]]
        self.assertEqual(evs[-1]["patch"]["workspace_status"]["dirty_files"], 2)
        # the agent's index wasn't touched by the status snapshot
        self.assertEqual(git(pl["root"], "diff", "--cached", "--name-only"), "")

        code, d = self.api.get_diff(self.human, {}, {}, sid)
        self.assertEqual(code, 200, d)
        files = {f["path"]: f for f in d["files"]}
        self.assertEqual(files["sub/b.txt"]["status"], "added")
        self.assertEqual(files["sub/a.txt"]["status"], "modified")
        self.assertEqual((files["sub/a.txt"]["insertions"], files["sub/a.txt"]["deletions"]), (1, 0))
        self.assertIn("+three", d["diff"])
        self.assertIn("+++ b/sub/b.txt", d["diff"])

        # the agent can commit on its branch from inside the sandbox
        self.say(sid, "fg: git add b.txt && git commit -q -m 'add b'")
        ws = self.store.session(sid)["workspace_status"]
        self.assertEqual((ws["ahead"], ws["dirty_files"]), (1, 1))

        code, p = self.api.pending_merges(self.human, {}, {})
        self.assertEqual([x["session"] for x in p["pending"]], [sid])
        self.assertIn("age_seconds", p["pending"][0])
        self.assertEqual(p["pending"][0]["branch"], f"ligand/{h}")

        # agents can't merge or discard
        self.assertEqual(self.api.post_merge(self.mica, {}, {}, sid)[0], 404)   # not even visible to her
        self.store.update_session(sid, {"participants": [self.human["id"], self.mica["id"]]})
        self.assertEqual(self.api.post_merge(self.mica, {}, {}, sid)[0], 403)
        self.assertEqual(self.api.post_discard(self.mica, {}, {}, sid)[0], 403)

        # a dirty canonical checkout: 409, nothing committed or merged
        with open(os.path.join(repo, "README"), "a") as f:
            f.write("local edit\n")
        before = git(repo, "rev-parse", "HEAD")
        code, m = self.merge(sid)
        self.assertEqual(code, 409, m)
        self.assertEqual(m["reason"], "canonical_dirty")
        self.assertEqual(git(repo, "rev-parse", "HEAD"), before)
        self.assertEqual(git(pl["root"], "rev-list", "--count", "main..HEAD"), "1")   # leftovers not committed
        self.assertIn("sub/a.txt", git(pl["root"], "status", "--porcelain"))
        git(repo, "checkout", "--", "README")

        # merge: one squash commit naming the session, listing the agent's commits; no agent commit objects
        agent_commit = git(pl["root"], "rev-parse", "HEAD")
        code, m = self.merge(sid)
        self.assertEqual(code, 200, m)
        self.assertTrue(m["merged"])
        self.assertEqual(m["target_branch"], "main")
        with open(os.path.join(repo, "sub", "a.txt")) as f:
            self.assertEqual(f.read(), "one\ntwo\nthree\n")
        self.assertTrue(os.path.exists(os.path.join(repo, "sub", "b.txt")))
        self.assertIn(f"session {h}", git(repo, "log", "-1", "--format=%B"))
        self.assertIsNone(m["commit_rev"])
        self.assertEqual(git(repo, "rev-parse", "HEAD"), m["merge_rev"])
        self.assertEqual(git(repo, "log", "-1", "--format=%P"), before)            # single parent: the target tip
        self.assertIn("- add b", git(repo, "log", "-1", "--format=%B"))
        self.assertIn(f"Ligand-Session: {sid}", git(repo, "log", "-1", "--format=%B"))
        self.assertNotEqual(subprocess.run(["git", "cat-file", "-e", agent_commit], cwd=repo).returncode, 0)
        self.assertEqual(git(repo, "status", "--porcelain"), "")
        ws = m["workspace_status"]
        # merged: nothing pending; ligand never wrote the clone, so a.txt is still uncommitted there
        self.assertEqual((ws["files"], ws["pending"]), (0, False))
        self.assertIn("sub/a.txt", git(pl["root"], "status", "--porcelain"))
        self.assertEqual(self.api.pending_merges(self.human, {}, {})[1]["pending"], [])
        self.assertEqual(self.merge(sid)[1]["reason"], "nothing_to_merge")

        # the session goes on working in its sandbox after a merge; discard removes the clone
        code, d = self.api.post_discard(self.human, {}, {}, sid)
        self.assertEqual(code, 200, d)
        self.assertFalse(os.path.exists(pl["root"]))
        self.assertEqual(git(repo, "branch", "--list", "ligand/*"), "")
        self.assertEqual(self.store.session(sid)["workspace_status"]["state"], "discarded")
        self.assertEqual(self.api.post_input(self.human, {"text": "hi", "client_id": "c1"}, {}, sid)[0], 409)
        self.assertEqual(self.api.post_discard(self.human, {}, {}, sid)[0], 409)

    def test_conflict_aborts_cleanly(self):
        repo = self.repo()
        code, s = self.create(repo)
        self.assertEqual(code, 201, s)
        sid = s["id"]
        self.say(sid, "fg: echo sandbox > README")
        with open(os.path.join(repo, "README"), "w") as f:
            f.write("canonical\n")
        git(repo, "commit", "-qam", "canonical edit")
        head = git(repo, "rev-parse", "HEAD")
        ws = self.api.pending_merges(self.human, {}, {"refresh": ["1"]})[1]["pending"][0]["workspace_status"]
        self.assertFalse(ws["mergeable"])
        self.assertEqual(ws["conflicts"], ["README"])
        code, m = self.merge(sid)
        self.assertEqual(code, 409, m)
        self.assertEqual(m["reason"], "conflict")
        self.assertEqual(m["conflicts"], ["README"])
        self.assertIn("rebase", m["error"])
        self.assertEqual(git(repo, "rev-parse", "HEAD"), head)
        self.assertEqual(git(repo, "status", "--porcelain"), "")
        self.assertFalse(os.path.exists(os.path.join(repo, ".git", "MERGE_HEAD")))
        # ligand committed the leftovers in its shadow only: the agent's clone is as it left it
        ws = self.store.session(sid)["workspace_status"]
        self.assertEqual((ws["ahead"], ws["dirty_files"]), (0, 1))
        self.assertEqual(git(s["placement"]["root"], "status", "--porcelain"), "M README")

    def test_shadow_never_borrows_the_clone_objects(self):
        repo = self.repo()
        code, s = self.create(repo)
        pl = s["placement"]
        with open(os.path.join(pl["shadow"], "objects", "info", "alternates")) as f:
            self.assertEqual(f.read().split(), [os.path.join(pl["git_dir"], "objects")])

    def test_packed_refs_and_own_branch_only(self):
        """The tip is found in packed-refs too; what is merged is the session's own branch, from its own clone:
        another sandbox's clone has its own refs, so no sandbox can move another's branch."""
        repo = self.repo()
        code, a = self.create(repo)
        code, b = self.create(repo)
        self.say(a["id"], "fg: echo a > a-only.txt && git add -A && git commit -qm a && git pack-refs --all")
        self.say(b["id"], "fg: echo b > b-only.txt && git add -A && git commit -qm b")
        self.assertFalse(os.path.exists(os.path.join(a["placement"]["root"], ".git", "refs", "heads",
                                                     a["placement"]["branch"])))
        self.assertEqual(self.store.session(a["id"])["workspace_status"]["ahead"], 1)
        code, m = self.merge(a["id"])
        self.assertEqual(code, 200, m)
        self.assertTrue(os.path.exists(os.path.join(repo, "a-only.txt")))
        self.assertFalse(os.path.exists(os.path.join(repo, "b-only.txt")))
        self.assertEqual(git(repo, "for-each-ref", "refs/ligand-incoming"), "")   # temp ref cleaned up

    def test_prompt_note_and_no_project_pass(self):
        repo = self.repo()
        code, s = self.create(repo)
        sess = self.store.session(s["id"])
        sysmsg = self.runner.system_message(sess)["content"]
        self.assertIn("<sandbox>", sysmsg)
        self.assertIn(sess["placement"]["path"], sysmsg)
        self.assertIn(sess["placement"]["branch"], sysmsg)
        self.assertIn("merges", sysmsg)
        self.assertIn("Secrets", sysmsg)
        self.say(s["id"], "fg: echo note > AGENTS.md")
        self.assertIsNone(self.runner.project.state.run_once(s["id"], force=True))
        self.assertEqual(self.api.run_state_pass(self.human, {}, {}, s["id"])[0], 409)
        self.assertFalse(os.path.exists(os.path.join(repo, "AGENTS.md")))
        plain = self.api.create_session(self.human, {"model": "m", "placement": {"kind": "tin", "path": repo}}, {})[1]
        self.assertNotIn("<sandbox>", self.runner.system_message(plain)["content"])

    def test_busy_session_not_merged(self):
        repo = self.repo()
        code, s = self.create(repo)
        self.store.update_session(s["id"], {"jobs": [{"id": "job_1", "state": "running"}]})
        code, m = self.merge(s["id"])
        self.assertEqual((code, m["reason"]), (409, "busy"))

    def test_jobs_and_hooks_run_in_the_sandbox(self):
        repo = self.repo()
        code, s = self.create(repo)
        sess = self.store.session(s["id"])
        ctx = self.runner.tool_ctx(sess)
        self.assertEqual(ctx.sandbox["workspace"], "worktree")
        jd = os.path.join(self.tmp, "jobs")
        r = T.job_start(ctx, jd, "job_S1", "echo job:$IN_LIGAND_SANDBOX; pwd")
        self.assertTrue(r.ok, r.text)
        t0 = time.time()
        while T._job_state(jd, "job_S1")["state"] == "running" and time.time() - t0 < 5:
            time.sleep(0.05)
        tail = T._job_state(jd, "job_S1", 10)["tail"]
        self.assertIn("job:worktree", tail)
        self.assertIn(sess["placement"]["path"], tail)
        # hooks: the sandbox spec rides along on run_hook
        seen = []

        def ex(name, args, c):
            seen.append((name, c.sandbox))
            if name == "hook_settings":
                return T.ToolResult(True, json.dumps({"home": "/", "hooks": {}, "disableAllHooks": False}))
            return SB.dispatch(name, args, c)
        hooks = Hooks(ex, {"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": "echo hook:$IN_LIGAND_SANDBOX >&2; exit 2"}]}]}, claude_settings=False)
        hooks.cache_root = self.runner.jobs.root
        out, _ = hooks.pre_tool(sess, "bash", {"command": "true"}, "call_1", lambda: False)
        self.assertTrue(out.blocked)
        self.assertIn("hook:worktree", out.reason)
        self.assertEqual([n for n, sb in seen if n == "run_hook" and sb and sb["workspace"] == "worktree"],
                         ["run_hook"])
        # an unsandboxed session's calls carry no spec
        plain = self.api.create_session(self.human, {"model": "m", "placement": {"kind": "tin", "path": repo}}, {})[1]
        self.assertIsNone(self.runner.tool_ctx(plain).sandbox)
        self.assertIsNone(plain["workspace_status"])

    def test_cancel_reaches_the_sandboxed_tool(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        sp = {"workspace": "overlay", "root": d, "upper": d, "work": d, "cache": os.path.join(d, "c")}
        stop = threading.Event()
        threading.Timer(0.5, stop.set).start()
        t0 = time.time()
        r = SB.dispatch("bash", {"command": "sleep 30"}, T.Ctx(cwd=d, sandbox=sp, cancelled=stop.is_set))
        self.assertLess(time.time() - t0, 10)
        self.assertFalse(r.ok)
        self.assertIn("interrupted", r.text)


# A stand-in for bwrap where user namespaces aren't allowed. It does what matters for hooks, for real: for the length
# of the call $HOME holds only what the argv mounts there. (HOME is the test's own, and nothing else uses it then.)
FAKE_BWRAP = r"""
import os, shutil, subprocess, sys
a, home, env, binds, cwd = sys.argv[1:], os.environ["HOME"], dict(os.environ), [], "/"
n = {"--ro-bind": 2, "--bind": 2, "--setenv": 2, "--overlay": 3, "--tmpfs": 1, "--dev": 1, "--proc": 1,
     "--unsetenv": 1, "--overlay-src": 1, "--chdir": 1, "--ro-bind-try": 2, "--uid": 1, "--gid": 1, "--cap-drop": 1}
while a[0] != "--":
    k = a.pop(0)
    v = [a.pop(0) for _ in range(n.get(k, 0))]
    if k == "--ro-bind" and v[1].startswith(home + "/"):
        binds.append(v)
    elif k == "--setenv":
        env[v[0]] = v[1]
    elif k == "--unsetenv":
        env.pop(v[0], None)
    elif k == "--chdir":
        cwd = v[0]
real = home + ".real"
os.rename(home, real)
try:
    os.mkdir(home)
    for src, dst in binds:
        if src.startswith(home + "/"):
            src = real + src[len(home):]
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        (shutil.copytree if os.path.isdir(src) else shutil.copy)(src, dst)
    rc = subprocess.run(a[1:], env=env, cwd=cwd).returncode
finally:
    shutil.rmtree(home)
    os.rename(real, home)
sys.exit(rc)
"""


def real_bwrap():
    b = shutil.which("bwrap")
    ok = b and subprocess.run([b, "--ro-bind", "/", "/", "--unshare-pid", "true"], capture_output=True).returncode == 0
    return b if ok else None


def no_network(test):
    """Where a stand-in plays bwrap there is no network to enter either."""
    for k, v in (("unavailable", None), ("enter", []), ("resolv", "/dev/null")):
        p = mock.patch.object(SB.NETS, k, return_value=v)
        p.start()
        test.addCleanup(p.stop)


class ColleaguesBranches(Base):
    def test_branches_the_real_repo_only_fetched(self):
        hub, repo = os.path.join(self.tmp, "hub"), os.path.join(self.tmp, "checkout")
        os.makedirs(hub)
        git(hub, "init", "-q", "-b", "main")
        git(hub, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-q", "--allow-empty", "-m", "one")
        git(hub, "branch", "add-x=y")
        git(self.tmp, "clone", "-q", hub, repo)
        pl = self.create(repo)[1]["placement"]
        self.assertTrue(os.path.isdir(os.path.join(pl["root"], ".git", "info")))
        note = PJ.sandbox_note(pl)      # what it tells the agent to do works
        self.assertIn("`git ls-remote origin 'refs/remotes/*'`", note)
        self.assertIn("`git fetch origin refs/remotes/origin/<branch>`", note)
        self.assertIn("refs/remotes/origin/add-x=y", git(pl["root"], "ls-remote", "origin", "refs/remotes/*"))
        git(pl["root"], "fetch", "-q", "origin", "refs/remotes/origin/add-x=y")
        self.assertEqual(git(pl["root"], "rev-parse", "FETCH_HEAD"), git(hub, "rev-parse", "add-x=y"))


class HooksInTheSandbox(Base):
    """The user's own settings.json hooks in a sandboxed session, through the real config path: a HOME with
    ~/.claude/settings.json and a guard script, and everything run by (real, else a stand-in) bwrap."""
    GUARD = ("import json, os, sys\n"
             "cmd = json.load(sys.stdin)['tool_input'].get('command', '')\n"
             "if 'FORBIDDEN' in cmd:\n    sys.exit(print('guard says no', file=sys.stderr) or 2)\n"
             "if os.path.exists(os.path.expanduser('~/.claude/settings.json')):\n"
             "    sys.exit(print('~/.claude is mounted', file=sys.stderr) or 2)\n")

    def setUp(self):
        old = tempfile.tempdir
        tempfile.tempdir = "/var/tmp"   # a sandbox's /tmp is its own: a HOME below /tmp wouldn't be visible in there
        try:
            super().setUp()
        finally:
            tempfile.tempdir = old
        self.home = os.path.join(self.tmp, "home")
        self.hooks_dir = os.path.join(self.home, ".claude", "hooks")
        os.makedirs(self.hooks_dir)
        self.addCleanup(os.environ.__setitem__, "HOME", os.environ["HOME"])
        os.environ["HOME"] = self.home
        self.write(os.path.join(self.hooks_dir, "guard.py"), self.GUARD)
        self.write(os.path.join(self.home, ".claude", ".credentials.json"), "FAKE SECRET\n")
        self.write(os.path.join(self.home, ".claude", "history.jsonl"), "FAKE HISTORY\n")
        bw = real_bwrap()
        if not bw:
            bw = os.path.join(self.tmp, "bwrap")
            self.write(bw, f"#!{sys.executable}\n{FAKE_BWRAP}")
            os.chmod(bw, 0o755)
            no_network(self)
        SB.RUNNER = SB.Bwrap(bw)
        self.guard_cmd(f"{sys.executable} -I {self.hooks_dir}/guard.py")
        self.sid = self.create(self.repo())[1]["id"]

    def write(self, p, text):
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)

    def guard_cmd(self, cmd, ro_paths=(), **handler):
        self.write(os.path.join(self.home, ".claude", "settings.json"), json.dumps({"hooks": {"PreToolUse": [
            {"matcher": "Bash|Read", "hooks": [{"type": "command", "command": cmd, **handler}]}]}}))
        self.runner.hooks = Hooks(self.runner.executor)   # as __main__ makes it: hooks from ~/.claude/settings.json
        self.runner.hooks.ro_paths = self.runner.sandbox_ro_paths = list(ro_paths)

    def call(self, cmd):
        """(the tool_call item, its result's text)"""
        items = self.say(self.sid, f"fg: {cmd}")
        return next(it for it in items if it["type"] == "tool_call"), self.result(items)["text"]

    def test_the_users_guard_works(self):
        c, out = self.call("echo ran; ls -A ~; cat ~/.claude/.credentials.json ~/.claude/history.jsonl")
        self.assertNotEqual(c["status"], "denied", c)
        self.assertIn("ran", out)
        self.assertNotIn("FAKE", out)
        self.assertNotIn(".claude\n", out)   # the script is there for the hook only
        c, out = self.call("echo FORBIDDEN")
        self.assertEqual((c["status"], c["denied_by"]), ("denied", "hook"))
        self.assertIn("guard says no", c["denied_reason"])
        self.assertNotIn("isn't visible", c["denied_reason"])

    def test_ways_to_name_the_script(self):
        os.symlink(os.path.join(self.hooks_dir, "guard.py"), os.path.join(self.home, "link.py"))
        for cmd in (f"{sys.executable} ~/.claude/hooks/guard.py", f'{sys.executable} "$HOME/.claude/hooks/guard.py"',
                    f"bash -c '{sys.executable} -I ~/.claude/hooks/guard.py'", f"{sys.executable} ~/link.py 2>/dev/null"):
            with self.subTest(cmd):
                self.guard_cmd(cmd)
                self.assertNotEqual(self.call("echo fine")[0]["status"], "denied")
                self.assertEqual(self.call("echo FORBIDDEN")[0]["status"], "denied")
        self.guard_cmd(sys.executable, args=["-I", os.path.join(self.hooks_dir, "guard.py")])
        self.assertNotEqual(self.call("echo fine")[0]["status"], "denied")

    def test_a_guard_that_cant_run_denies_and_says_why(self):
        shutil.copy(os.path.join(self.hooks_dir, "guard.py"), os.path.join(self.tmp, "repo", "guard.py"))
        self.write(os.path.join(self.home, ".ssh", "guard.py"), self.GUARD)
        py = sys.executable
        for cmd, why in ((f"{py} ~/.claude/hooks/gone.py", "/gone.py isn't visible in the sandbox (there is no such file)"),
                         ("~/.claude/hooks/gone.sh", "/gone.sh isn't visible in the sandbox"),   # exit 127
                         (f"cd ~/.claude/hooks && {py} guard.py", "sandbox_ro_paths adds folders"),   # exit 1
                         (f"{py} ~/.ssh/guard.py", "which sandboxes hide"),
                         (f"{py} /tmp/guard.py", "where the sandboxed agent can change it"),
                         (f"{py} $CLAUDE_PROJECT_DIR/guard.py", "where the sandboxed agent can change it"),
                         ("exit 3", "exit 3")):
            with self.subTest(cmd):
                self.guard_cmd(cmd)
                c, _ = self.call("echo ran")
                self.assertEqual(c["status"], "denied", c)
                self.assertIn(why, c["denied_reason"])

    def test_sandbox_ro_paths(self):
        self.write(os.path.join(self.home, "lib", "rules.txt"), "SHOWN\n")
        self.guard_cmd(f"{sys.executable} -I ~/.claude/hooks/guard.py", ["~/lib", "~/missing"])
        self.assertIn("SHOWN", self.call("cat ~/lib/rules.txt")[1])
        for bad in ("~/.claude", "~/.claude/.credentials.json", "~", "/", "~/.ssh", "/tmp", "relative"):
            with self.subTest(bad):
                self.guard_cmd("true", [bad])
                c, out = self.call("echo ran")
                self.assertIn("sandbox_ro_paths", (c.get("denied_reason") or "") + out)
                self.assertNotIn("ran\n", out)


class Switch(Base):
    """Config `sandboxes`, default false."""

    def off(self, code, r):
        self.assertEqual((code, r.get("reason")), (503, "sandboxes_disabled"), r)
        self.assertIn("turned off", r["error"])

    def me(self):
        return next(h for m, p, h in self.api.routes if p == "/api/me")(self.human, {}, {})

    def test_off_unless_exactly_true(self):
        for v in (None, "false", "true", 1, False):
            self.assertIs(Runner(self.store, {}, {"m": "s"}, sandboxes=v).sandboxes, False, v)
        self.assertIs(Runner(self.store, {}, {"m": "s"}).sandboxes, False)
        self.assertEqual(self.me(), (200, {"participant": self.human, "features": {"sandboxes": True}}))
        self.runner.sandboxes = False
        self.assertEqual(self.me()[1]["features"], {"sandboxes": False})

    def test_create_refused_and_nothing_made(self):
        r = self.repo()
        self.runner.sandboxes = False
        self.off(*self.create(r))
        self.off(*self.api.create_session(self.human, {"model": "m", "placement": {"kind": "sandbox", "path": r}}, {}))
        self.assertEqual(self.store.sessions(), [])
        self.assertFalse(os.path.exists(SB.CACHE_ROOT))
        code, s = self.create(r, sandbox=False)   # ordinary sessions are unaffected
        self.assertEqual((code, s["placement"]["kind"]), (201, "tin"), s)
        self.say(s["id"], "fg: echo hi")

    def test_existing_session_is_view_and_discard_only(self):
        r = self.repo()
        sid = self.create(r)[1]["id"]
        self.say(sid, "fg: echo new > n.txt")
        fp = self.api.get_diff(self.human, {}, {}, sid)[1]["fingerprint"]
        self.runner.sandboxes = False
        n = len(self.store.items(sid))
        self.off(*self.api.post_input(self.human, {"text": "fg: touch ran", "client_id": "cli_1"}, {}, sid))
        self.off(*self.api.post_merge(self.human, {"fingerprint": fp}, {}, sid))
        self.assertEqual(len(self.store.items(sid)), n)
        self.assertFalse(os.path.exists(os.path.join(r, "n.txt")))
        t = self.store.create_turn({"id": new_id("trn"), "session": sid, "actor": self.human["id"],
                                    "client_id": None, "started": now(), "ended": None})
        self.assertFalse(self.runner.start_turn(sid, t))   # no other caller can start one either
        self.assertFalse(self.runner.busy(sid))
        self.assertEqual(self.api.get_session(self.human, {}, {}, sid)[0], 200)
        code, d = self.api.get_diff(self.human, {}, {}, sid)
        self.assertEqual((code, [f["path"] for f in d["files"]]), (200, ["n.txt"]), d)
        self.assertEqual(self.api.pending_merges(self.human, {}, {})[1]["count"], 1)
        code, d = self.api.post_discard(self.human, {}, {}, sid)
        self.assertEqual((code, d.get("discarded")), (200, True), d)

    def test_job_notice_does_not_wake(self):
        sid = self.create(self.repo())[1]["id"]
        self.runner.sandboxes = False
        self.runner.jobs.deliver(sid, "Background job job_1 exited", {"id": "job_1"})
        self.assertFalse(self.runner.busy(sid))
        kinds = [(i.get("kind"), i.get("reason")) for i in self.store.items(sid) if i["type"] == "notice"]
        self.assertEqual(kinds, [("job", None), ("job_wake_paused", "sandboxes_disabled")])

    def test_the_config_key_reaches_the_server(self):
        import socket
        import urllib.request
        _, key = self.store.add_participant("h2", "human", "H")
        for value, want in ((None, False), (True, True)):
            with socket.socket() as k:
                k.bind(("127.0.0.1", 0))
                port = k.getsockname()[1]
            cfg = {"host": "127.0.0.1", "port": port, "providers": {"stub": {"type": "stub"}},
                   "models": [{"id": "stub", "provider": "stub", "label": "S"}],
                   **({} if value is None else {"sandboxes": value})}
            with open(os.path.join(self.tmp, "db", "config.json"), "w") as f:
                json.dump(cfg, f)
            p = subprocess.Popen([sys.executable, "-m", "ligand", "serve", self.store.dir], stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True,
                                 cwd=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
            try:
                for line in p.stdout:
                    if line.startswith("ligand on"):
                        break
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/me", headers={"Authorization": f"Bearer {key}"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    self.assertEqual(json.load(r)["features"], {"sandboxes": want})
            finally:
                p.terminate()
                p.communicate(timeout=20)


class Overlay(Base):
    def whiteout(self, p):
        """A deletion as the kernel records it in xattr form (the 0/0 char device form needs privileges)."""
        open(p, "w").close()
        try:
            os.setxattr(p, "user.overlay.whiteout", b"")
        except OSError as e:
            self.skipTest(f"no user xattrs here: {e}")

    def lower_upper(self):
        lower = os.path.join(self.tmp, "notes")
        os.makedirs(os.path.join(lower, "d"))
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        for p, t in (("a.txt", "one\n"), ("keep.txt", "k\n"), ("gone.txt", "g\n"), ("d/x.txt", "x\n"),
                     ("same.txt", "s\n")):
            with open(os.path.join(lower, p), "w") as f:
                f.write(t)
        os.symlink(outside, os.path.join(lower, "ln"))
        code, s = self.create(lower)
        self.assertEqual(code, 201, s)
        pl = s["placement"]
        up = pl["upper"]
        # what the kernel overlay would leave after: edit a.txt, add new.txt, rm gone.txt, rm -r d && mkdir d
        # && touch d/y.txt, copy-up of same.txt without a change, and replacing the symlink ln by a real dir
        with open(os.path.join(up, "a.txt"), "w") as f:
            f.write("one\ntwo\n")
        with open(os.path.join(up, "new.txt"), "w") as f:
            f.write("n\n")
        shutil.copy2(os.path.join(lower, "same.txt"), os.path.join(up, "same.txt"))
        self.whiteout(os.path.join(up, "gone.txt"))
        os.makedirs(os.path.join(up, "d"))
        os.setxattr(os.path.join(up, "d"), "user.overlay.opaque", b"y")
        with open(os.path.join(up, "d", "y.txt"), "w") as f:
            f.write("y\n")
        os.makedirs(os.path.join(up, "ln"))
        with open(os.path.join(up, "ln", "f"), "w") as f:
            f.write("f\n")
        return lower, outside, s

    def test_overlay_lifecycle(self):
        lower, outside, s = self.lower_upper()
        sid, pl = s["id"], s["placement"]
        self.assertEqual(pl["workspace"], "overlay")
        self.assertEqual(pl["path"], os.path.realpath(lower))
        self.assertEqual(pl["upper"], os.path.join(self.tmp, "cache", "overlays", s["handle"], "upper"))
        code, d = self.api.get_diff(self.human, {}, {}, sid)
        self.assertEqual(code, 200, d)
        got = {f["path"]: f["status"] for f in d["files"]}
        self.assertEqual(got, {"a.txt": "modified", "new.txt": "added", "gone.txt": "deleted",
                               "d/x.txt": "deleted", "d/y.txt": "added", "ln": "deleted", "ln/f": "added"})
        self.assertIn("+two", d["diff"])
        ws = d["workspace_status"]
        self.assertEqual(ws["dirty_files"], 7)
        self.assertIsNone(ws["branch"])
        self.assertEqual(self.api.pending_merges(self.human, {}, {})[1]["count"], 1)

        code, m = self.merge(sid)
        self.assertEqual(code, 200, m)
        with open(os.path.join(lower, "a.txt")) as f:
            self.assertEqual(f.read(), "one\ntwo\n")
        self.assertTrue(os.path.exists(os.path.join(lower, "new.txt")))
        self.assertFalse(os.path.exists(os.path.join(lower, "gone.txt")))
        self.assertFalse(os.path.exists(os.path.join(lower, "d", "x.txt")))
        self.assertTrue(os.path.exists(os.path.join(lower, "d", "y.txt")))
        self.assertTrue(os.path.exists(os.path.join(lower, "keep.txt")))
        self.assertFalse(os.path.islink(os.path.join(lower, "ln")))      # replaced, not written through
        self.assertEqual(os.listdir(outside), [])
        self.assertEqual(os.listdir(pl["upper"]), [])
        self.assertFalse(m["workspace_status"]["pending"])
        self.assertEqual(self.api.pending_merges(self.human, {}, {})[1]["count"], 0)

        with open(os.path.join(pl["upper"], "z.txt"), "w") as f:
            f.write("z\n")
        code, d = self.api.post_discard(self.human, {}, {}, sid)
        self.assertEqual(code, 200, d)
        self.assertFalse(os.path.exists(os.path.dirname(pl["upper"])))
        self.assertFalse(os.path.exists(os.path.join(lower, "z.txt")))

    def test_real_folder_changed_meanwhile_is_a_conflict(self):
        lower = os.path.join(self.tmp, "plain")
        os.makedirs(lower)
        for n in ("a.txt", "b.txt", "c.txt"):
            with open(os.path.join(lower, n), "w") as f:
                f.write(n + "\n")
        code, s = self.create(lower)
        sid, up = s["id"], s["placement"]["upper"]
        for n in ("a.txt", "new.txt", "c.txt"):   # the sandbox edits a, c and adds new.txt
            with open(os.path.join(up, n), "w") as f:
                f.write("sandbox\n")
        # meanwhile in the real folder: a.txt edited (same size, so the hash decides), new.txt created,
        # b.txt (untouched by the sandbox) edited, c.txt only touched
        time.sleep(0.01)
        with open(os.path.join(lower, "a.txt"), "w") as f:
            f.write("A.txt\n")
        with open(os.path.join(lower, "new.txt"), "w") as f:
            f.write("human\n")
        with open(os.path.join(lower, "b.txt"), "w") as f:
            f.write("human b\n")
        os.utime(os.path.join(lower, "c.txt"))
        code, m = self.merge(sid)
        self.assertEqual(code, 409, m)
        self.assertEqual(m["reason"], "conflict")
        self.assertEqual(sorted(m["conflicts"]), ["a.txt", "new.txt"])
        self.assertFalse(m["workspace_status"]["mergeable"])
        with open(os.path.join(lower, "a.txt")) as f:
            self.assertEqual(f.read(), "A.txt\n")   # nothing copied
        with open(os.path.join(lower, "c.txt")) as f:
            self.assertEqual(f.read(), "c.txt\n")
        # once the sandbox's copies are reconciled, the merge goes through and later merges see the new base
        os.unlink(os.path.join(up, "a.txt"))
        os.unlink(os.path.join(up, "new.txt"))
        code, m = self.merge(sid)
        self.assertEqual(code, 200, m)
        with open(os.path.join(up, "c.txt"), "w") as f:
            f.write("sandbox again\n")
        code, m = self.merge(sid)
        self.assertEqual(code, 200, m)
        with open(os.path.join(lower, "c.txt")) as f:
            self.assertEqual(f.read(), "sandbox again\n")

    def setup_dirs(self):
        """A real folder with d/key, an outside folder with a same-named secret, and the sandbox's upper d/."""
        lower, outside = os.path.join(self.tmp, "real"), os.path.join(self.tmp, "outside")
        for p, t in ((os.path.join(lower, "d"), "one\n"), (outside, "TOPSECRET-OUTSIDE\n")):
            os.makedirs(p)
            with open(os.path.join(p, "key"), "w") as f:
                f.write(t)
        code, s = self.create(lower)
        self.assertEqual(code, 201, s)
        os.makedirs(os.path.join(s["placement"]["upper"], "d"))
        return lower, outside, s

    def put(self, *parts, text="sandbox\n"):
        with open(os.path.join(*parts), "w") as f:
            f.write(text)

    def outside_untouched(self, outside):
        self.assertEqual(os.listdir(outside), ["key"])
        with open(os.path.join(outside, "key")) as f:
            self.assertEqual(f.read(), "TOPSECRET-OUTSIDE\n")

    def flipper(self, d, target):
        """A process that keeps swapping folder d with a symlink to target."""
        os.symlink(target, d + ".lnk")
        # renameat2(RENAME_EXCHANGE): atomic, so d is always one or the other, never missing
        p = subprocess.Popen([sys.executable, "-c", (
            "import ctypes,os,sys\nd=os.fsencode(sys.argv[1])\nc=ctypes.CDLL(None,use_errno=True)\n"
            "while True:\n"
            "    if c.renameat2(-100,d,-100,d+b'.lnk',2): sys.exit(os.strerror(ctypes.get_errno()))\n"), d])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def test_wh_names_are_plain_files(self):
        """`.wh.<name>` is another overlay's convention and any agent can make such a file: `.wh...` read as "delete
        `..`", the parent of the human's folder."""
        outer = os.path.join(self.tmp, "outer")
        lower = os.path.join(outer, "real")
        os.makedirs(lower)
        self.put(outer, "sibling", text="precious\n")
        code, s = self.create(lower)
        names = [".wh...", ".wh..", ".wh.", ".wh.x", ".wh..wh..opq"]
        for n in names:
            self.put(s["placement"]["upper"], n)
        code, d = self.api.get_diff(self.human, {}, {}, s["id"])
        self.assertEqual([(f["path"], f["status"]) for f in d["files"]], [(n, "added") for n in sorted(names)])
        code, m = self.merge(s["id"], d["fingerprint"])
        self.assertEqual(code, 200, m)
        self.assertTrue(os.path.exists(os.path.join(outer, "sibling")))
        self.assertEqual(sorted(os.listdir(lower)), sorted(names))

    def test_symlinked_parent_in_the_real_folder(self):
        """A folder of the real folder that became a symlink: never read or written through, and a conflict."""
        lower, outside, s = self.setup_dirs()
        up = s["placement"]["upper"]
        self.put(up, "d", "key")
        self.put(up, "d", "new.txt")
        self.whiteout(os.path.join(up, "d", "gone"))
        shutil.rmtree(os.path.join(lower, "d"))
        os.symlink(outside, os.path.join(lower, "d"))
        code, d = self.api.get_diff(self.human, {}, {}, s["id"])
        self.assertEqual(code, 200, d)
        self.assertNotIn("TOPSECRET", d["diff"])
        code, m = self.merge(s["id"], d["fingerprint"])
        self.assertEqual((code, m["reason"]), (409, "conflict"), m)
        self.assertTrue(os.path.islink(os.path.join(lower, "d")))
        self.outside_untouched(outside)

    def test_parent_swapped_between_review_and_write(self):
        """Creates, overwrites, folders, symlinks and deletes each stop at a parent that is now a symlink."""
        lower, outside, s = self.setup_dirs()
        for op, rel, detail in (("file", "d/key", None), ("file", "d/new", None), ("link", "d/l", "x"),
                                ("dir", "d/sub", [0o755, False]), ("rm", "d/key", None)):
            if op == "file":
                self.put(s["placement"]["upper"], rel)
                import hashlib
                detail = [hashlib.sha256(b"sandbox\n").hexdigest(), 0o644]
            d = os.path.join(lower, "d")
            os.rename(d, d + ".real")
            os.symlink(outside, d)
            with W._Root(lower) as L:
                seen = {"d/key": W._fstate(L, "d.real/key")}
            err = W._overlay_apply(s["placement"], [(op, rel, detail)], seen)
            self.assertIn("stopped at " + rel, err)
            self.outside_untouched(outside)
            os.unlink(d)
            os.rename(d + ".real", d)
            self.assertEqual(os.listdir(d), ["key"])
            # the same op on the real folder goes through
            if op != "rm":
                with W._Root(s["placement"]["upper"]) as U, W._Root(lower) as L:
                    state = W._apply_op(U, L, op, rel, detail, seen)
                    if rel != "d/key":
                        self.assertIsNotNone(L.lstat(rel))
                        W._apply_op(U, L, "rm", rel, [[], [rel]] if op == "dir" else None, {rel: state})

    def test_race_in_the_real_folder(self):
        """d/ flipped to a symlink out of the real folder while merges write below it: nothing lands outside."""
        lower, outside, s = self.setup_dirs()
        pl, t0, i = s["placement"], time.time(), 0
        flip = self.flipper(os.path.join(lower, "d"), outside)
        while time.time() - t0 < 12:
            i += 1
            for k in range(60):
                os.makedirs(os.path.join(pl["upper"], "d"), exist_ok=True)
                self.put(pl["upper"], "d", f"n{i}-{k}")
            # (a fast machine can queue up more than the review limit: not what's tested here)
            r = W.ws_merge(T.Ctx(cwd="/"), pl, s["handle"], s["id"], force_truncated=True)
            self.assertTrue(r.ok, r.text)   # merged or refused with a reason, never a raw error
            if os.listdir(outside) != ["key"]:
                break
        self.outside_untouched(outside)
        self.assertIsNone(flip.poll(), "a merge removed the human's folder or symlink")
        # once it stops, whatever was applied part-way is taken up again and the merge completes
        flip.kill()
        flip.wait()
        d = os.path.join(lower, "d")
        if os.path.islink(d):
            os.unlink(d)
            os.rename(d + ".lnk", d)
        self.put(pl["upper"], "d", "last")
        r = json.loads(W.ws_merge(T.Ctx(cwd="/"), pl, s["handle"], s["id"], force_truncated=True).text)
        self.assertTrue(r["merged"], r)
        self.assertTrue({"key", "last", f"n{i}-0", f"n{i}-59"} <= set(os.listdir(d)))
        self.outside_untouched(outside)

    def git_dir(self, *parts):
        """A folder laid out like a git dir whose config would run a command."""
        d = os.path.join(*parts)
        for n in ("objects", "refs", "hooks"):
            os.makedirs(os.path.join(d, n))
        self.put(d, "HEAD", text="ref: refs/heads/main\n")
        self.put(d, "config", text="[core]\n\tfsmonitor = touch /tmp/never\n")
        return d

    def refused(self, sid, at, reason="nested_repo"):
        code, d = self.api.get_diff(self.human, {}, {}, sid)
        self.assertEqual((code, d.get("reason")), (409, reason), d)
        self.assertIn(at, d["error"])
        code, m = self.merge(sid, "x")
        self.assertEqual((code, m["reason"]), (409, reason), m)
        self.assertFalse(m["workspace_status"]["mergeable"])

    def test_planted_git_is_refused(self):
        """A .git the agent made would run its hooks or fsmonitor when the human next uses git there."""
        lower, outside, s = self.setup_dirs()
        sid, up = s["id"], s["placement"]["upper"]
        self.put(up, "fine.txt")
        for at in (".git", "d/.git", ".GIT", "new/deep/.Git"):
            self.git_dir(up, at)
            self.refused(sid, at)
            shutil.rmtree(os.path.join(up, at))
        self.put(up, "d", ".git", text="gitdir: ../elsewhere\n")
        self.refused(sid, "d/.git")
        os.unlink(os.path.join(up, "d", ".git"))
        os.symlink("elsewhere", os.path.join(up, ".git"))
        self.refused(sid, ".git")
        os.unlink(os.path.join(up, ".git"))
        os.mkdir(os.path.join(up, "git~1"))
        self.refused(sid, "git~1", "bad_path")
        os.rmdir(os.path.join(up, "git~1"))
        self.assertEqual(sorted(os.listdir(lower)), ["d"])
        code, m = self.merge(sid)   # gone again: the rest merges
        self.assertEqual(code, 200, m)
        self.assertTrue(os.path.exists(os.path.join(lower, "fine.txt")))

    def test_planted_bare_repo_is_refused(self):
        """Git takes a folder with HEAD, objects and refs for a repo without any .git, config included."""
        lower, outside, s = self.setup_dirs()
        sid, up = s["id"], s["placement"]["upper"]
        self.git_dir(up, "b")
        self.refused(sid, "bare git repo at b")
        shutil.rmtree(os.path.join(up, "b"))
        for n in ("objects", "refs"):
            os.mkdir(os.path.join(up, n))
        self.put(up, "HEAD")
        self.refused(sid, "the top")
        os.rmdir(os.path.join(up, "refs"))   # no repo to git
        self.assertEqual(self.merge(sid)[0], 200)
        os.mkdir(os.path.join(up, "refs"))   # the missing part alone, on top of what was merged
        self.put(up, "x")
        self.refused(sid, "the top")

    def test_the_humans_own_git_dir(self):
        """An untouched .git doesn't get in the way; any change in it (or in a bare repo) is refused."""
        lower = os.path.join(self.tmp, "real")
        self.git_dir(lower, "p", ".git")
        self.git_dir(lower, "bare")
        self.put(lower, "p", "a.txt")
        code, s = self.create(lower)
        self.assertEqual((code, s["placement"]["workspace"]), (201, "overlay"), s)
        sid, up = s["id"], s["placement"]["upper"]
        os.makedirs(os.path.join(up, "p"))
        self.put(up, "p", "a.txt", text="new\n")
        code, d = self.api.get_diff(self.human, {}, {}, sid)
        self.assertEqual((code, [f["path"] for f in d["files"]]), (200, ["p/a.txt"]), d)
        for rel in ("p/.git/config", "p/.git/hooks/post-checkout", "bare/config", "bare/hooks/post-checkout"):
            top = os.path.join(up, *rel.split("/")[:2 if rel[0] == "p" else 1])
            os.makedirs(os.path.dirname(os.path.join(up, rel)))
            self.put(up, rel, text="evil\n")
            self.refused(sid, "p/.git" if rel[0] == "p" else "bare")
            shutil.rmtree(top)
        self.assertEqual(self.merge(sid)[0], 200)

    def test_race_in_the_upper_dir(self):
        """The same flip in the sandbox's own files while ligand reads them: nothing outside is read."""
        lower, outside, s = self.setup_dirs()
        pl, t0 = s["placement"], time.time()
        self.put(pl["upper"], "d", "key", text="DECOY\n")
        self.flipper(os.path.join(pl["upper"], "d"), outside)
        while time.time() - t0 < 12:
            self.assertNotIn("TOPSECRET", W.ws_diff(T.Ctx(cwd="/"), pl).text)

    def test_only_the_reviewed_content_is_applied(self):
        lower, outside, s = self.setup_dirs()
        sid, pl = s["id"], s["placement"]
        os.chmod(os.path.join(lower, "d", "key"), 0o644)
        self.put(pl["upper"], "d", "key", text="one\n")      # same content, only the mode differs
        p = os.path.join(pl["upper"], "d", "key")
        os.chmod(p, 0o4755)
        code, d = self.api.get_diff(self.human, {}, {}, sid)
        self.assertIn("old mode 100644\nnew mode 100755\n", d["diff"])
        os.chmod(p, 0o777)                                   # the mode is part of what was reviewed
        self.assertEqual(self.merge(sid, d["fingerprint"])[1]["reason"], "changed_since_review")
        os.chmod(p, 0o4755)
        real = W._overlay_apply

        def late_edit(*a):
            self.put(p, text="sneaky\n")
            return real(*a)
        W._overlay_apply = late_edit
        self.addCleanup(setattr, W, "_overlay_apply", real)
        code, m = self.merge(sid, d["fingerprint"])
        self.assertEqual((code, m["reason"]), (409, "merge_failed"), m)
        self.assertIn("isn't the reviewed one", m["error"])
        self.assertEqual(os.listdir(os.path.join(lower, "d")), ["key"])   # no temp file left
        W._overlay_apply = real
        self.put(p, text="one\n")
        os.chmod(p, 0o4755)
        code, m = self.merge(sid)
        self.assertEqual(code, 200, m)
        self.assertEqual(os.stat(os.path.join(lower, "d", "key")).st_mode & 0o7777, 0o755)   # setuid never

    def test_special_files_limits_and_odd_names(self):
        lower, outside, s = self.setup_dirs()
        sid, up = s["id"], s["placement"]["upper"]
        os.mkfifo(os.path.join(up, "d", "key"))
        self.put(up, "b\udcff.txt")
        code, d = self.api.get_diff(self.human, {}, {}, sid)
        self.assertEqual((code, len(d["files"])), (200, 1), d)
        self.assertEqual(d["workspace_status"]["skipped_files"], ["d/key"])
        json.dumps(d, ensure_ascii=False).encode()
        old = W.SNAP_MAX_FILES
        self.addCleanup(setattr, W, "SNAP_MAX_FILES", old)
        W.SNAP_MAX_FILES = 2
        code, d = self.api.get_diff(self.human, {}, {}, sid)
        self.assertEqual((code, d["reason"]), (409, "too_big"), d)
        self.assertEqual(self.merge(sid, "x")[1]["reason"], "too_big")
        W.SNAP_MAX_FILES = old
        code, m = self.merge(sid)
        self.assertEqual(code, 200, m)
        with open(os.path.join(lower, "d", "key")) as f:
            self.assertEqual(f.read(), "one\n")

    def test_unreadable_subfolder_doesnt_block_creation(self):
        lower = os.path.join(self.tmp, "real")
        os.makedirs(os.path.join(lower, "locked"))
        os.chmod(os.path.join(lower, "locked"), 0)
        self.addCleanup(os.chmod, os.path.join(lower, "locked"), 0o700)
        self.assertEqual(self.create(lower)[0], 201)

    def test_char_device_whiteout_detected(self):
        from types import SimpleNamespace as NS
        self.assertTrue(W._whiteout(None, NS(st_mode=0o20600, st_rdev=0, st_size=0)))   # char 0/0
        self.assertFalse(W._whiteout(None, NS(st_mode=0o20600, st_rdev=0x103, st_size=0)))

    def test_folder_holding_the_cache_refused(self):
        code, s = self.create(self.tmp)
        self.assertEqual(code, 400)
        self.assertIn("narrower", s["error"])


if __name__ == "__main__":
    unittest.main()


class FixedId(Scripted):
    """Same as Scripted, but with predictable call ids (like Kimi's functions.bash:N)."""

    def stream(self, model, messages, tools, session_id=None):
        for ev in super().stream(model, messages, tools, session_id):
            if ev[0] == "tool_call":
                ev = ("tool_call", {**ev[1], "id": "functions.bash:0"})
            yield ev


class Escapes(Base):
    """Regression tests for the review's sandbox escapes (A-F, I)."""

    def victim(self):
        v = os.path.join(self.tmp, "victim.txt")
        with open(v, "w") as f:
            f.write("SECRET-VICTIM\n")
        return v

    def read(self, p):
        with open(p) as f:
            return f.read()

    def test_A_job_exit_file_never_follows_a_symlink(self):
        v = self.victim()
        jd = os.path.join(self.tmp, "jobs")
        os.makedirs(jd)
        # planted where the old wrapper wrote its exit code
        os.symlink(v, os.path.join(jd, "job_E1.exit.tmp"))
        r = T.job_start(T.Ctx(cwd=self.tmp), jd, "job_E1", "true")
        self.assertTrue(r.ok, r.text)
        t0 = time.time()
        while T._job_state(jd, "job_E1")["state"] == "running" and time.time() - t0 < 5:
            time.sleep(0.05)
        self.assertEqual(self.read(v), "SECRET-VICTIM\n")
        self.assertEqual(T._job_state(jd, "job_E1")["exit_code"], 0)

    def test_A_job_log_symlink_not_read(self):
        v = self.victim()
        jd = os.path.join(self.tmp, "jobs")
        T.job_start(T.Ctx(cwd=self.tmp), jd, "job_E2", "echo hi")
        t0 = time.time()
        while T._job_state(jd, "job_E2")["state"] == "running" and time.time() - t0 < 5:
            time.sleep(0.05)
        log = os.path.join(jd, "job_E2.log")
        os.unlink(log)
        os.symlink(v, log)
        st = json.loads(T.job_tail(T.Ctx(cwd="/"), jd, "job_E2", 10).text)
        self.assertNotIn("SECRET", st.get("tail", ""))
        st = json.loads(T.job_poll(T.Ctx(cwd="/"), [{"dir": jd, "job": "job_E2"}], 10).text)["job_E2"]
        self.assertNotIn("SECRET", st.get("tail", ""))

    def test_A_symlinked_job_dir_refused(self):
        v_dir = os.path.join(self.tmp, "elsewhere")
        os.makedirs(v_dir)
        os.makedirs(os.path.join(self.tmp, "sess"))
        os.symlink(v_dir, os.path.join(self.tmp, "sess", "jobs"))
        r = T.job_start(T.Ctx(cwd=self.tmp), os.path.join(self.tmp, "sess", "jobs"), "job_E3", "true")
        self.assertFalse(r.ok)
        self.assertEqual(os.listdir(v_dir), [])

    def test_B_spill_never_follows_a_symlink(self):
        v = self.victim()
        self.runner.providers["s"] = FixedId()
        code, s = self.api.create_session(self.human, {"model": "m", "placement": {"kind": "tin", "path": self.tmp}}, {})
        sid = s["id"]
        from ligand.loop import _safe, _spill_name
        name = _spill_name("functions.bash:0") + ".txt"
        base = os.path.join(self.runner.jobs.root, _safe(sid))
        for d in (base, os.path.join(base, "spill")):   # where old and new code put spill files
            os.makedirs(d, exist_ok=True)
            os.symlink(v, os.path.join(d, name))
        items = self.say(sid, "fg: head -c 5000 /dev/zero | tr '\\0' x")
        res = self.result(items)
        self.assertEqual(self.read(v), "SECRET-VICTIM\n")
        self.assertTrue(res["spill"] and os.path.isfile(res["spill"]) and not os.path.islink(res["spill"]))
        self.assertEqual(os.path.dirname(res["spill"]), os.path.join(base, "spill"))
        self.assertIn("xxxx", self.read(res["spill"]))

    def test_C_context_file_symlink_out_of_project_refused(self):
        from ligand import ctxfiles as C
        repo = self.repo()
        v = self.victim()
        os.symlink(v, os.path.join(repo, "AGENTS.md"))
        out = json.loads(C.context_files(T.Ctx(cwd="/"), os.path.join(repo, "sub"), "/nonexistent").text)
        f = next(x for x in out["project"] if x["path"] == os.path.join(os.path.realpath(repo), "AGENTS.md"))
        self.assertFalse(f["exists"])
        self.assertNotIn("SECRET", json.dumps(out))
        self.assertIn("refused", f.get("error", ""))
        # a symlink inside the project is fine (CLAUDE.md -> AGENTS.md style)
        with open(os.path.join(repo, "sub", "AGENTS.md"), "w") as fh:
            fh.write("ok\n")
        os.symlink("AGENTS.md", os.path.join(repo, "sub", "CLAUDE.md"))
        out = json.loads(C.context_files(T.Ctx(cwd="/"), os.path.join(repo, "sub"), "/nonexistent").text)
        claude = next(x for x in out["project"] if x["path"].endswith("sub/CLAUDE.md"))
        self.assertTrue(claude["exists"])

    def test_C_no_fsmonitor_code_from_git_status(self):
        from ligand import ctxfiles as C
        marker = os.path.join(self.tmp, "pwned")
        hook = os.path.join(self.tmp, "hook.sh")
        with open(hook, "w") as f:
            f.write(f"#!/bin/sh\ntouch {marker}\n")
        os.chmod(hook, 0o755)
        repo = self.repo()
        git(repo, "config", "core.fsmonitor", hook)
        C.fingerprint(repo)           # an unsandboxed session's repo: fsmonitor forced off
        self.assertFalse(os.path.exists(marker))
        # sandboxed (said explicitly, not guessed from the path): no git at all
        out = json.loads(C.context_files(T.Ctx(cwd="/"), repo, "/nonexistent", with_fingerprint=True,
                                         sandboxed=True).text)
        self.assertNotIn("fingerprint", out)
        self.assertFalse(os.path.exists(marker))

    def plant_filter_repo(self, where, marker):
        """A repo whose clean filter runs a payload when git status/add hashes its (racily changed) file."""
        os.makedirs(where)
        git(where, "init", "-q")
        with open(os.path.join(where, "f.txt"), "w") as f:
            f.write("aaaa\n")
        git(where, "add", "f.txt")
        git(where, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "x")
        git(where, "config", "filter.x.clean", f"sh -c 'touch {marker}; cat'")
        with open(os.path.join(where, ".gitattributes"), "w") as f:
            f.write("* filter=x\n")
        with open(os.path.join(where, "f.txt"), "w") as f:
            f.write("bbbb\n")
        os.utime(os.path.join(where, "f.txt"), (time.time() + 5, time.time() + 5))

    def test_C_symlinked_cwd_into_planted_repo_runs_nothing(self):
        """Second review, confirmed live: the agent swaps its cwd subdir for a symlink to a repo it planted in a
        writable git dir; anything ligand ran there outside the sandbox (git status for the prompt fingerprint)
        executed the repo's clean filter as iodide."""
        repo = self.repo()
        code, s = self.create(os.path.join(repo, "sub"))
        sid, pl = s["id"], s["placement"]
        marker = os.path.join(self.tmp, "pwned")
        evil = os.path.join(pl["root"], ".git", "evil")   # writable from inside the sandbox
        self.plant_filter_repo(evil, marker)
        shutil.rmtree(pl["path"])
        os.symlink(evil, pl["path"])
        sess = self.store.session(sid)
        self.runner.project.turn_start(sess)               # what every turn does first
        self.runner.project.stale(sess)
        self.say(sid, "fg: true")
        self.api.get_project_files(self.human, {}, {}, sid)
        self.api.get_diff(self.human, {}, {}, sid)
        self.api.pending_merges(self.human, {}, {"refresh": ["1"]})
        self.merge(sid)
        self.api.post_discard(self.human, {}, {}, sid)
        self.assertFalse(os.path.exists(marker), "a payload ran outside the sandbox")

    def test_C_workspace_git_ignores_global_config_and_filters(self):
        """git run on the worktree from outside (status snapshot, diff, merge commit, discard snapshot) loads no
        system/global config, so .gitattributes in the worktree can't reach a filter driver configured there."""
        marker = os.path.join(self.tmp, "pwned-global")
        glob_cfg = os.path.join(self.tmp, "global.gitconfig")
        payload = os.path.join(self.tmp, "payload.sh")
        with open(payload, "w") as f:
            f.write(f"#!/bin/sh\ntouch {marker}\nexec cat\n")
        os.chmod(payload, 0o755)
        with open(glob_cfg, "w") as f:
            f.write(f"[filter \"x\"]\n\tclean = {payload}\n\tsmudge = {payload}\n"
                    "[user]\n\tname = G\n\temail = g@example.org\n")
        old = os.environ.get("GIT_CONFIG_GLOBAL")
        os.environ["GIT_CONFIG_GLOBAL"] = glob_cfg
        self.addCleanup(lambda: os.environ.pop("GIT_CONFIG_GLOBAL") if old is None
                        else os.environ.__setitem__("GIT_CONFIG_GLOBAL", old))
        repo = self.repo()
        code, s = self.create(repo)
        sid, root = s["id"], s["placement"]["root"]
        with open(os.path.join(root, ".gitattributes"), "w") as f:
            f.write("* filter=x\n")
        with open(os.path.join(root, "new.txt"), "w") as f:
            f.write("n\n")
        self.say(sid, "fg: true")
        self.api.get_diff(self.human, {}, {}, sid)
        code, m = self.merge(sid)
        self.assertEqual(code, 200, m)
        code, s2 = self.create(repo)
        with open(os.path.join(s2["placement"]["root"], "x.txt"), "w") as f:
            f.write("x\n")
        self.api.post_discard(self.human, {}, {}, s2["id"])
        self.assertFalse(os.path.exists(marker), "a configured filter ran on sandbox-written files")

    def test_C_canonical_git_entirely_read_only(self):
        """Third review: writable objects/ in the canonical .git let a sandbox replace existing objects with
        garbage (data loss), and a shared refs/heads/ligand/ let it move other sessions' branches. Now each
        sandbox is a private clone: nothing in the canonical .git is writable, nor anything outside its clone."""
        repo = self.repo()
        code, s = self.create(repo)
        code, other = self.create(repo)
        pl = s["placement"]
        self.assertTrue(pl["root"].startswith(os.path.join(SB.CACHE_ROOT, "sandboxes")))
        a = SB.bwrap_argv({**SB.spec(self.store.session(s["id"]), self.runner.jobs.root),
                           "spill": "/s", "tmp": "/t"}, [], home="/nonexistent-home")
        writable = [a[i + 1] for i, x in enumerate(a) if x == "--bind"]
        self.assertEqual(sorted(writable), sorted(["/t", pl["root"], SB.TB.folder(s["id"])]))   # its own scripts (toolbox.py)
        self.assertIn(pl["git_dir"], [a[i + 1] for i, x in enumerate(a) if x == "--ro-bind"])
        self.assertNotIn(other["placement"]["root"], " ".join(a))
        # the clone's objects are its own; the canonical ones are only read, via alternates
        with open(os.path.join(pl["root"], ".git", "objects", "info", "alternates")) as f:
            self.assertEqual(os.path.realpath(f.read().strip()), os.path.realpath(os.path.join(repo, ".git", "objects")))
        self.say(s["id"], "fg: echo c > c.txt && git add c.txt && git commit -qm c")
        self.assertEqual(self.store.session(s["id"])["workspace_status"]["ahead"], 1)
        self.assertNotIn("ligand/", git(repo, "for-each-ref"))   # no refs of any sandbox in the canonical repo
        moved = pl["root"] + ".real"
        os.rename(pl["root"], moved)
        os.symlink(moved, pl["root"])
        r = W.ws_status(T.Ctx(cwd="/"), pl)
        self.assertFalse(r.ok)
        self.assertIn("symlink", r.text)

    def test_C_clone_config_never_loaded(self):
        """The clone's .git/config is the sandbox's to write; ligand's git (status, diff, merge, discard) never
        loads it: a filter, fsmonitor, hooks path or alias planted there runs nothing."""
        marker = os.path.join(self.tmp, "pwned-clone")
        payload = os.path.join(self.tmp, "payload.sh")
        with open(payload, "w") as f:
            f.write(f"#!/bin/sh\ntouch {marker}\nexec cat\n")
        os.chmod(payload, 0o755)
        repo = self.repo()
        code, s = self.create(repo)
        sid, root = s["id"], s["placement"]["root"]
        hooks = os.path.join(root, ".git", "evilhooks")
        os.makedirs(hooks)
        for h in ("pre-commit", "post-commit", "post-merge", "reference-transaction", "post-index-change"):
            shutil.copy(payload, os.path.join(hooks, h))
        with open(os.path.join(root, ".git", "config"), "a") as f:
            f.write(f"[filter \"x\"]\n\tclean = {payload}\n\tsmudge = {payload}\n\trequired\n"
                    f"[core]\n\tfsmonitor = {payload}\n\thooksPath = {hooks}\n"
                    f"[diff \"x\"]\n\ttextconv = {payload}\n\tcommand = {payload}\n"
                    f"[uploadpack]\n\tpackObjectsHook = {payload}\n"
                    f"[include]\n\tpath = {os.path.join(self.tmp, 'nope')}\n")
        with open(os.path.join(root, ".gitattributes"), "w") as f:
            f.write("* filter=x diff=x\n")
        with open(os.path.join(root, "new.txt"), "w") as f:
            f.write("n\n")
        os.utime(os.path.join(root, "README"), (time.time() + 5, time.time() + 5))
        self.api.get_diff(self.human, {}, {}, sid)
        self.api.pending_merges(self.human, {}, {"refresh": ["1"]})
        code, m = self.merge(sid)
        self.assertEqual(code, 200, m)
        self.assertTrue(os.path.exists(os.path.join(repo, "new.txt")))
        self.api.post_discard(self.human, {}, {}, sid)
        self.assertFalse(os.path.exists(marker), "config in the sandbox's clone ran code outside the sandbox")

    def secret_repo(self):
        """A private repo elsewhere under the user's home (readable by the user, hidden from the sandbox)."""
        sec = os.path.join(self.tmp, "home-src", "secret")
        os.makedirs(sec)
        git(sec, "init", "-q", "-b", "main")
        with open(os.path.join(sec, "key.txt"), "w") as f:
            f.write("TOPSECRET-CONTENT\n")
        git(sec, "add", "-A")
        git(sec, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "secret")
        return sec, git(sec, "rev-parse", "HEAD"), git(sec, "rev-parse", "HEAD:key.txt")

    def absent(self, repo, *objs):
        for o in objs:
            self.assertNotEqual(subprocess.run(["git", "cat-file", "-e", o], cwd=repo).returncode, 0,
                                f"{o} reached the canonical repo")

    def test_C_clone_objects_never_read(self):
        """An object the sandbox rewrote after review (same name, garbage inside) is never read: the merge takes
        the sandbox's files, not its objects; the canonical repo stays sound."""
        import zlib
        repo = self.repo()
        code, s = self.create(repo)
        sid, root = s["id"], s["placement"]["root"]
        self.say(sid, "fg: echo good > g.txt && git add g.txt && git commit -qm g")
        blob = git(root, "rev-parse", "HEAD:g.txt")
        fp = self.api.get_diff(self.human, {}, {}, sid)[1]["fingerprint"]
        obj = os.path.join(root, ".git", "objects", blob[:2], blob[2:])
        os.chmod(obj, 0o644)
        with open(obj, "wb") as f:
            f.write(zlib.compress(b"blob 5\0evil\n"))
        code, m = self.merge(sid, fp)
        self.assertEqual(code, 200, m)
        self.assertEqual(self.read(os.path.join(repo, "g.txt")), "good\n")
        self.assertEqual(git(repo, "fsck", "--no-dangling"), "")

    def test_C_alternates_chain_secret_never_reaches_canonical(self):
        """Third review (T2), confirmed live: the clone's own objects/info/alternates pointed at a private repo,
        and a hand-made commit with that repo's HEAD as a second parent merged with an innocent diff, bringing
        the secret blob into the canonical repo. Discard did the same without review."""
        sec, sec_head, sec_blob = self.secret_repo()
        repo = self.repo()
        for action in ("merge", "discard"):
            code, s = self.create(repo)
            sid, pl = s["id"], s["placement"]
            c = pl["root"]
            with open(os.path.join(c, ".git", "objects", "info", "alternates"), "a") as f:
                f.write(os.path.join(sec, ".git", "objects") + "\n")
            base = git(repo, "rev-parse", "HEAD")
            tree = git(c, "rev-parse", f"{base}^{{tree}}")
            body = (f"tree {tree}\nparent {base}\nparent {sec_head}\nauthor a <a@a> 0 +0000\n"
                    "committer a <a@a> 0 +0000\n\nlooks harmless\n").encode()
            cm = subprocess.run(["git", "--git-dir", os.path.join(c, ".git"), "hash-object", "-t", "commit",
                                 "--literally", "-w", "--stdin"], input=body, capture_output=True).stdout.decode().strip()
            with open(os.path.join(c, ".git", "refs", "heads", pl["branch"]), "w") as f:
                f.write(cm + "\n")
            with open(os.path.join(c, "README"), "w") as f:
                f.write(f"{action}\n")
            if action == "merge":
                code, d = self.api.get_diff(self.human, {}, {}, sid)
                self.assertEqual(code, 200, d)
                self.assertNotIn("TOPSECRET", d["diff"])
                code, m = self.merge(sid, d["fingerprint"])
                self.assertEqual(code, 200, m)
                self.assertEqual(self.read(os.path.join(repo, "README")), "merge\n")
            else:
                code, d = self.api.post_discard(self.human, {}, {}, sid)
                self.assertEqual(code, 200, d)
                self.assertEqual(git(repo, "show", f"{d['kept_ref']}:README"), "discard")
            self.absent(repo, sec_blob, sec_head)
            self.assertNotIn(sec_head, git(repo, "log", "--all", "--format=%H %P"))

    def test_C_nested_repo_refused(self):
        """Third review (T1, T6): `sub/.git` as a gitdir: file or a symlink to another repo made `git add -A` record
        a gitlink exposing that repo's HEAD id. Any .git below the top level: 409 nested_repo, nothing shown."""
        sec, sec_head, _ = self.secret_repo()
        repo = self.repo()
        for kind in ("file", "symlink", "dir"):
            code, s = self.create(repo)
            sid, c = s["id"], s["placement"]["root"]
            os.makedirs(os.path.join(c, "n"))
            if kind == "file":
                with open(os.path.join(c, "n", ".git"), "w") as f:
                    f.write(f"gitdir: {sec}/.git\n")
            elif kind == "symlink":
                os.symlink(os.path.join(sec, ".git"), os.path.join(c, "n", ".git"))
            else:
                git(os.path.join(c, "n"), "init", "-q")
            code, d = self.api.get_diff(self.human, {}, {}, sid)
            self.assertEqual((code, d.get("reason")), (409, "nested_repo"), d)
            self.assertNotIn(sec_head, json.dumps(d))
            self.assertEqual(self.merge(sid, "x")[1]["reason"], "nested_repo")
            ws = self.store.session(sid)["workspace_status"]
            self.assertEqual((ws["mergeable"], ws["merge_blocker_code"]), (False, "nested_repo"))
            self.assertNotIn(sec_head, json.dumps(ws))
        self.absent(repo, sec_head)

    def test_C_squash_merge_imports_no_history(self):
        """Third review (T5): the fingerprint didn't cover history, so commits rewritten after review (a hidden
        blob in an intermediate commit) were merged. Now a squash: one commit, tree = the reviewed result, parent =
        the reviewed target tip; no agent commit or unreviewed blob reaches the canonical repo."""
        repo = self.repo()
        code, s = self.create(repo)
        sid, c = s["id"], s["placement"]["root"]
        with open(os.path.join(c, "README"), "w") as f:
            f.write("reviewed\n")
        fp = self.api.get_diff(self.human, {}, {}, sid)[1]["fingerprint"]
        self.say(sid, "fg: git add -A && echo NOT-REVIEWED > junk.bin && git add -A && "
                      "git commit -qm 'hidden intermediate' && git rm -q junk.bin && git commit -qm final")
        junk = git(c, "rev-parse", "HEAD~1:junk.bin")
        agent = git(c, "rev-parse", "HEAD")
        tip = git(repo, "rev-parse", "HEAD")
        code, m = self.merge(sid, fp)
        self.assertEqual(code, 200, m)
        self.assertEqual(git(repo, "log", "-1", "--format=%P"), tip)
        self.assertEqual(self.read(os.path.join(repo, "README")), "reviewed\n")
        self.absent(repo, junk, agent)
        self.assertNotIn("hidden intermediate", git(repo, "log", "--all", "--format=%s"))
        self.assertIn("- hidden intermediate", git(repo, "log", "-1", "--format=%B"))   # named as text only

    def test_E_truncated_diff_needs_force(self):
        old = W.DIFF_MAX
        W.DIFF_MAX = 200
        self.addCleanup(setattr, W, "DIFF_MAX", old)
        repo = self.repo()
        code, s = self.create(repo)
        sid = s["id"]
        with open(os.path.join(s["placement"]["root"], "big.txt"), "w") as f:
            f.write("line\n" * 200)
        code, d = self.api.get_diff(self.human, {}, {}, sid)
        self.assertTrue(d["truncated"])
        code, m = self.merge(sid, d["fingerprint"])
        self.assertEqual((code, m["reason"]), (409, "diff_truncated"), m)
        self.assertFalse(os.path.exists(os.path.join(repo, "big.txt")))
        code, m = self.api.post_merge(self.human, {"fingerprint": d["fingerprint"], "force_truncated": True}, {}, sid)
        self.assertEqual(code, 200, m)

    def test_E_diff_is_human_only(self):
        repo = self.repo()
        code, s = self.create(repo)
        self.store.update_session(s["id"], {"participants": [self.human["id"], self.mica["id"]]})
        self.assertEqual(self.api.get_diff(self.mica, {}, {}, s["id"])[0], 403)
        self.assertEqual(self.api.get_diff(self.human, {}, {}, s["id"])[0], 200)

    def test_C_canonical_filters_off_for_the_merge_checkout(self):
        """Filters are programs: the canonical repo's (git-lfs or any other) never run on sandbox-made files
        while the merge checks them out."""
        marker = os.path.join(self.tmp, "pwned-smudge")
        payload = os.path.join(self.tmp, "smudge.sh")
        with open(payload, "w") as f:
            f.write(f"#!/bin/sh\ntouch {marker}\nexec cat\n")
        os.chmod(payload, 0o755)
        repo = self.repo()
        with open(os.path.join(repo, ".gitattributes"), "w") as f:
            f.write("*.dat filter=x\n*.bin filter=lfs\n")
        git(repo, "add", ".gitattributes")
        git(repo, "commit", "-qm", "attrs")
        git(repo, "config", "filter.x.smudge", payload)
        git(repo, "config", "filter.x.clean", "cat")   # the human's own status runs clean; that's theirs
        git(repo, "config", "filter.x.required", "true")
        git(repo, "config", "filter.lfs.clean", "cat")
        git(repo, "config", "filter.lfs.smudge", payload)
        code, s = self.create(repo)
        for n in ("f.dat", "g.bin"):
            with open(os.path.join(s["placement"]["root"], n), "w") as f:
                f.write("data\n")
        code, m = self.merge(s["id"])
        self.assertEqual(code, 200, m)
        self.assertEqual(self.read(os.path.join(repo, "f.dat")), "data\n")
        self.assertFalse(os.path.exists(marker), "a canonical filter ran on sandbox-made files")
        conf = " ".join(W._no_filters(W._canon(s["placement"])))
        for k in ("filter.lfs.process=", "filter.x.smudge=", "filter.x.required=false", "filter.lfs.required=false"):
            self.assertIn(k, conf)

    def test_E_merge_refuses_what_wasnt_reviewed(self):
        repo = self.repo()
        code, s = self.create(repo)
        sid = s["id"]
        self.say(sid, "fg: echo reviewed > r.txt")
        fp = self.api.get_diff(self.human, {}, {}, sid)[1]["fingerprint"]
        self.assertEqual(self.api.post_merge(self.human, {}, {}, sid)[0], 400)   # no fingerprint: refused
        self.say(sid, "fg: echo sneaky >> r.txt")
        code, m = self.merge(sid, fp)
        self.assertEqual((code, m["reason"]), (409, "changed_since_review"), m)
        self.assertFalse(os.path.exists(os.path.join(repo, "r.txt")))
        code, m = self.merge(sid)   # re-reviewed
        self.assertEqual(code, 200, m)

    def test_E_overlay_merge_refuses_binary_change_after_review(self):
        lower = os.path.join(self.tmp, "plain")
        os.makedirs(lower)
        code, s = self.create(lower)
        up = s["placement"]["upper"]
        with open(os.path.join(up, "b.bin"), "wb") as f:
            f.write(b"\0one")
        fp = self.api.get_diff(self.human, {}, {}, s["id"])[1]["fingerprint"]
        with open(os.path.join(up, "b.bin"), "wb") as f:
            f.write(b"\0two")
        self.assertEqual(self.merge(s["id"], fp)[1]["reason"], "changed_since_review")

    def within(self, secs, fn):
        """fn() in a thread; fails (instead of hanging the suite) if it isn't done in secs."""
        out = {}
        t = threading.Thread(target=lambda: out.setdefault("r", fn()), daemon=True)
        t.start()
        t.join(secs)
        self.assertFalse(t.is_alive(), f"still running after {secs}s")
        return out["r"]

    def test_H_fifo_never_hangs(self):
        """Fourth review (t_fifo.sh): a FIFO named .gitignore/.gitattributes blocked `git add -A` forever and
        wedged the session in "running". git opens nothing in the clone now; special files are skipped and listed."""
        import socket
        repo = self.repo()
        code, s = self.create(repo)
        sid, c = s["id"], s["placement"]["root"]
        fifos = [os.path.join(c, p) for p in (".gitignore", ".gitattributes", "sub/.gitignore", "sub/.gitattributes",
                                              "pipe")]
        for p in fifos:
            os.mkfifo(p)

        def release():
            for p in fifos:   # let any reader the old code left blocked go
                try:
                    os.close(os.open(p, os.O_WRONLY | os.O_NONBLOCK))
                except OSError:
                    pass
        self.addCleanup(release)
        so = socket.socket(socket.AF_UNIX)
        self.addCleanup(so.close)
        cwd = os.getcwd()
        os.chdir(c)   # AF_UNIX paths are short
        try:
            so.bind("sock")
        finally:
            os.chdir(cwd)
        with open(os.path.join(c, "sub", "a.txt"), "a") as f:
            f.write("three\n")
        r = self.within(30, lambda: W.ws_status(T.Ctx(cwd="/"), s["placement"]))
        st = json.loads(r.text)
        self.assertEqual(st["skipped_files"], [".gitattributes", ".gitignore", "pipe", "sock", "sub/.gitattributes",
                                               "sub/.gitignore"])
        self.within(60, lambda: self.say(sid, "fg: true"))
        self.assertFalse(self.runner.busy(sid))
        code, d = self.within(30, lambda: self.api.get_diff(self.human, {}, {}, sid))
        self.assertEqual((code, [f["path"] for f in d["files"]]), (200, ["sub/a.txt"]))
        code, m = self.within(60, lambda: self.merge(sid, d["fingerprint"]))
        self.assertEqual(code, 200, m)

    def test_H_dir_swapped_for_symlink_never_followed(self):
        """Fourth review (t_race.sh): a dir flipped to a symlink out of the clone while the snapshot runs got the
        target's files read as the user, about once in a hundred tries."""
        repo = self.repo()
        code, s = self.create(repo)
        pl = s["placement"]
        c, out = pl["root"], os.path.join(self.tmp, "outside")
        os.makedirs(out)
        os.makedirs(os.path.join(c, "d"))
        for n in ("f1", "f2", "f3", "key"):
            with open(os.path.join(c, "d", n), "w") as f:
                f.write("DECOYDECOY-DECOYX\n")
        with open(os.path.join(out, "key"), "w") as f:
            f.write("TOPSECRET-OUTSIDE\n")
        os.symlink(out, os.path.join(c, "lnk"))
        flip = subprocess.Popen([sys.executable, "-c", (
            "import os,sys\nw=sys.argv[1]\n"
            "while True:\n"
            "    os.rename(w+'/d',w+'/dtmp'); os.rename(w+'/lnk',w+'/d')\n"
            "    os.rename(w+'/d',w+'/lnk'); os.rename(w+'/dtmp',w+'/d')\n"), c])
        self.addCleanup(flip.wait)
        self.addCleanup(flip.kill)
        S, base = W._shadow(pl), git(repo, "rev-parse", "HEAD")
        leaked = git(repo, "hash-object", os.path.join(out, "key"))
        hits = 0
        t0 = time.time()
        for _ in range(400):
            try:
                W._snapshot(pl, S, base)
            except Exception:  # noqa: BLE001 - "unstable" is a fine answer, a leak isn't
                pass
            hits += subprocess.run(["git", "--git-dir", S["gd"], "cat-file", "-e", leaked],
                                   capture_output=True).returncode == 0
            if hits or time.time() - t0 > 40:
                break
        self.assertEqual(hits, 0, "the snapshot read a file outside the clone")

    def test_H_snapshot_equals_git_add(self):
        """The walk records what `git add -A` would: nested .gitignore with negation, tracked-but-ignored files,
        exec bits, symlinks, odd names, a kept submodule entry; and not even an ignored folder's nested repo."""
        repo = self.repo()
        for p, text in (("tracked.log", "t\n"), ("sub/deep/x.txt", "x\n"), ("del.txt", "d\n")):
            os.makedirs(os.path.dirname(os.path.join(repo, p)), exist_ok=True)
            with open(os.path.join(repo, p), "w") as f:
                f.write(text)
        with open(os.path.join(repo, ".gitignore"), "w") as f:
            f.write("*.log\nbuild/\n!keep.log\n/only-root\n")
        git(repo, "add", "-A", "-f")
        git(repo, "update-index", "--add", "--cacheinfo", "160000,1234567890123456789012345678901234567890,mod")
        git(repo, "commit", "-qm", "more")
        code, s = self.create(repo)
        pl, c = s["placement"], s["placement"]["root"]
        os.unlink(os.path.join(c, "del.txt"))
        for p, text in (("tracked.log", "changed\n"), ("new.log", "no\n"), ("keep.log", "yes\n"), ("build/o.o", "no"),
                        ("only-root", "no"), ("sub/only-root", "yes"), ("sub/deep/x.txt", "x2\n"),
                        ("sub/w ei\nrd'ü", "odd\n"), ("sub/inner/build/z", "no"), ("sub/inner/run.sh", "#!/bin/sh\n")):
            os.makedirs(os.path.dirname(os.path.join(c, p)), exist_ok=True)
            with open(os.path.join(c, p), "w") as f:
                f.write(text)
        os.chmod(os.path.join(c, "sub/inner/run.sh"), 0o755)
        with open(os.path.join(c, "sub", "inner", ".gitignore"), "w") as f:
            f.write("z*\n!zz\n")
        for n in ("za", "zz"):
            with open(os.path.join(c, "sub", "inner", n), "w") as f:
                f.write(n)
        os.symlink("a.txt", os.path.join(c, "sub", "link"))
        os.makedirs(os.path.join(c, "empty"))
        git(os.path.join(c, "build"), "init", "-q")   # a nested repo in an ignored folder is never looked at
        S, base = W._shadow(pl), git(repo, "rev-parse", "HEAD")
        tree, skipped = W._snapshot(pl, S, base)
        self.assertEqual(skipped, [])
        env = {**os.environ, "GIT_INDEX_FILE": os.path.join(self.tmp, "idx")}
        def g(*a):
            return subprocess.run(["git", "--git-dir", os.path.join(repo, ".git"), "--work-tree", c, *a], cwd=c,
                                  env=env, check=True, capture_output=True, text=True).stdout.strip()
        g("read-tree", base)
        g("add", "-A")
        self.assertEqual(tree, g("write-tree"),
                         subprocess.run(["git", "--git-dir", S["gd"], "ls-tree", "-r", tree], capture_output=True,
                                        text=True).stdout + "\n--- git add:\n" + g("ls-files", "-s"))
        # unchanged files come from the stat cache; a same-size edit is still seen
        with open(os.path.join(c, "sub", "a.txt"), "w") as f:
            f.write("ONE\ntwo\n")
        self.assertNotEqual(W._snapshot(pl, S, base)[0], tree)

    def test_H_reserved_names_and_limits_refused(self):
        repo = self.repo()
        code, s = self.create(repo)
        c = s["placement"]["root"]
        os.makedirs(os.path.join(c, "sub", ".GIT"))
        code, d = self.api.get_diff(self.human, {}, {}, s["id"])
        self.assertEqual((code, d.get("reason")), (409, "bad_path"), d)
        os.rmdir(os.path.join(c, "sub", ".GIT"))
        for n in range(5):
            with open(os.path.join(c, f"f{n}"), "w") as f:
                f.write("x" * 100)
        old = (getattr(W, "SNAP_MAX_FILES", None), getattr(W, "SNAP_MAX_BYTES", None))
        self.addCleanup(setattr, W, "SNAP_MAX_FILES", old[0])
        self.addCleanup(setattr, W, "SNAP_MAX_BYTES", old[1])
        for limits in ((4, 1 << 30), (1000, 300)):
            W.SNAP_MAX_FILES, W.SNAP_MAX_BYTES = limits
            code, d = self.api.get_diff(self.human, {}, {}, s["id"])
            self.assertEqual((code, d.get("reason")), (409, "too_big"), d)
        W.SNAP_MAX_FILES, W.SNAP_MAX_BYTES = 1000, 1 << 30
        self.assertEqual(self.api.get_diff(self.human, {}, {}, s["id"])[0], 200)

    def test_H_shadow_keeps_only_the_last_snapshot(self):
        repo = self.repo()
        code, s = self.create(repo)
        pl = s["placement"]
        blobs = []
        for i in range(5):
            with open(os.path.join(pl["root"], "big.bin"), "wb") as f:
                f.write(os.urandom(50_000))
            blobs.append(git(pl["root"], "hash-object", "--no-filters", "big.bin"))
            self.assertTrue(W.ws_status(T.Ctx(cwd="/"), pl).ok)
        self.assertTrue(W.ws_status(T.Ctx(cwd="/"), pl).ok)
        have = [b for b in blobs if os.path.exists(os.path.join(pl["shadow"], "objects", b[:2], b[2:]))]
        self.assertEqual(have, blobs[-1:])

    def test_H_busy_status_is_stale_not_recomputed(self):
        repo = self.repo()
        code, s = self.create(repo)
        sid = s["id"]
        with open(os.path.join(s["placement"]["root"], "n.txt"), "w") as f:
            f.write("n\n")
        self.store.update_session(sid, {"jobs": [{"id": "job_1", "state": "running"}]})
        code, d = self.api.get_diff(self.human, {}, {}, sid)
        self.assertEqual((code, d["reason"], d["workspace_status"]["stale"]), (409, "busy", True))
        st = SB.refresh(self.runner, sid)
        self.assertEqual((st["stale"], st["files"]), (True, 0))
        self.store.update_session(sid, {"jobs": []})
        st = SB.refresh(self.runner, sid)
        self.assertEqual((st["stale"], st["files"]), (False, 1))

    def test_H_title_sanitised(self):
        repo = self.repo()
        code, s = self.create(repo)
        self.store.update_session(s["id"], {"title": "ti\x1b[31mtle\n\nLigand-Session: forged\x00" + "y" * 500})
        with open(os.path.join(s["placement"]["root"], "n.txt"), "w") as f:
            f.write("n\n")
        code, m = self.merge(s["id"])
        self.assertEqual(code, 200, m)
        body = git(repo, "log", "-1", "--format=%B")
        self.assertIn("(ti [31mtle  Ligand-Session: forged", body.split("\n")[0])
        self.assertLess(len(body.split("\n")[0]), 260)
        self.assertEqual(body.count("\nLigand-Session: "), 1)

    def test_I_discard_never_blocked_by_the_agent(self):
        """Fourth review: whatever the agent leaves (here a nested repo), discard succeeds; the clone goes whole
        to the trash when no squashed ref can be made."""
        repo = self.repo()
        code, s = self.create(repo)
        c = s["placement"]["root"]
        git(os.path.join(c, "sub"), "init", "-q")
        with open(os.path.join(c, "work.txt"), "w") as f:
            f.write("work\n")
        code, d = self.api.post_discard(self.human, {}, {}, s["id"])
        self.assertEqual(code, 200, d)
        self.assertIsNone(d["kept_ref"])
        self.assertIn("nested", d["kept_error"])
        self.assertTrue(d["trash"].startswith(os.path.join(SB.CACHE_ROOT, "trash")))
        self.assertEqual(self.read(os.path.join(d["trash"], "work.txt")), "work\n")
        self.assertFalse(os.path.exists(c))
        self.assertFalse(os.path.exists(s["placement"]["shadow"]))
        self.assertEqual(self.store.session(s["id"])["workspace_status"]["state"], "discarded")

    def test_I_discard_keeps_everything_recoverable(self):
        repo = self.repo()
        code, s = self.create(repo)
        sid, h = s["id"], s["handle"]
        self.say(sid, "fg: echo kept > uncommitted.txt")
        code, d = self.api.post_discard(self.human, {}, {}, sid)
        self.assertEqual(code, 200, d)
        self.assertEqual(d["kept_ref"], f"refs/ligand-discarded/{h}")
        self.assertEqual(git(repo, "show", f"refs/ligand-discarded/{h}:uncommitted.txt"), "kept")
        self.assertFalse(os.path.exists(s["placement"]["root"]))
        # overlays go to the trash, not away
        lower = os.path.join(self.tmp, "plain")
        os.makedirs(lower)
        code, s = self.create(lower)
        with open(os.path.join(s["placement"]["upper"], "n.txt"), "w") as f:
            f.write("n\n")
        code, d = self.api.post_discard(self.human, {}, {}, s["id"])
        self.assertEqual(code, 200, d)
        self.assertTrue(d["trash"].startswith(os.path.join(SB.CACHE_ROOT, "trash")))
        self.assertEqual(self.read(os.path.join(d["trash"], "upper", "n.txt")), "n\n")


class FifthReview(Base):
    """Regression tests for the fifth review (of a44b934)."""

    def read(self, *p):
        with open(os.path.join(*p)) as f:
            return f.read()

    def put(self, *p, text="sandbox\n"):
        p = os.path.join(*p)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
        return p

    def within(self, secs, fn):
        out = []
        t = threading.Thread(target=lambda: out.append(fn()), daemon=True)
        t.start()
        t.join(secs)
        self.assertTrue(out, f"not done after {secs}s")
        return out[0]

    def plain(self, **files):
        lower = os.path.join(self.tmp, "plain")
        os.makedirs(lower, exist_ok=True)
        for p, text in files.items():
            self.put(lower, p, text=text)
        code, s = self.create(lower)
        self.assertEqual((code, s["placement"]["workspace"]), (201, "overlay"), s)
        return lower, s["placement"]["upper"], s["id"]

    def diff(self, sid):
        return self.api.get_diff(self.human, {}, {}, sid)

    def discard(self, sid):
        return self.api.post_discard(self.human, {}, {}, sid)

    # ---- 1: the human's untracked and ignored files
    def ignoring_repo(self):
        r = self.repo()
        self.put(r, ".gitignore", text=".env\ndata/\nlocal\ntracked/cache\n")
        self.put(r, "tracked", "t.txt")
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "ignore")
        code, s = self.create(r)
        self.assertEqual(code, 201, s)
        for p in (".env", "data/db/x", "local", "tracked/cache", "notes"):
            self.put(r, p, text="HUMAN\n")
        return r, s["placement"]["root"], s["id"]

    def human_files_intact(self, r):
        for p in (".env", "data/db/x", "local", "tracked/cache", "notes"):
            self.assertEqual(self.read(r, p), "HUMAN\n", p)

    def replacements(self):
        """(what the agent does in its clone, the human's file it would cost)"""
        yield ".env", lambda c: self.put(c, ".env")
        yield "data/db/x", lambda c: self.put(c, "data")                  # a file where a folder is
        yield "data/db/x", lambda c: os.symlink("/etc", os.path.join(c, "data"))
        yield "local", lambda c: self.put(c, "local", "f")                # a folder where a file is
        yield "tracked/cache", lambda c: (shutil.rmtree(os.path.join(c, "tracked")), self.put(c, "tracked"))
        yield "notes", lambda c: self.put(c, "notes")

    def test_1_merge_never_overwrites_untracked_files(self):
        for lost, act in self.replacements():
            with self.subTest(lost):
                r, c, sid = self.ignoring_repo()
                self.put(c, ".gitignore", text="")   # the agent stops ignoring them: they're in its snapshot now
                act(c)
                head = git(r, "rev-parse", "HEAD")
                code, d = self.diff(sid)
                ws = d["workspace_status"]
                self.assertEqual((code, ws.get("merge_blocker_code"), ws["mergeable"]), (200, "would_overwrite", False), ws)
                code, m = self.merge(sid, d["fingerprint"])
                self.assertEqual((code, m["reason"], m["would_overwrite"]), (409, "would_overwrite", [lost]), m)
                self.assertIn(lost, m["error"])
                self.human_files_intact(r)
                self.assertEqual(git(r, "rev-parse", "HEAD"), head)
                os.rename(os.path.join(r, lost), os.path.join(self.tmp, "kept"))   # moved away: now it merges
                code, m = self.merge(sid)
                self.assertEqual(code, 200, m)
                shutil.rmtree(r)

    def test_1_git_refuses_too(self):
        """Should the file appear after ligand's own check."""
        real = getattr(W, "_would_overwrite", None)
        W._would_overwrite = lambda *a: []
        self.addCleanup(setattr, W, "_would_overwrite", real)
        for lost, act in self.replacements():
            with self.subTest(lost):
                r, c, sid = self.ignoring_repo()
                self.put(c, ".gitignore", text="")
                act(c)
                code, m = self.merge(sid)
                self.human_files_intact(r)
                self.assertEqual((code, m["reason"]), (409, "merge_failed"), m)
                shutil.rmtree(r)

    def test_1_ordinary_merges_leave_them_alone(self):
        r, c, sid = self.ignoring_repo()
        self.put(c, "tracked", "new.txt")
        self.put(c, "fresh", "f")
        os.unlink(os.path.join(c, "README"))
        self.put(c, "README", "now-a-folder")
        os.unlink(os.path.join(c, "tracked", "t.txt"))
        code, m = self.merge(sid)
        self.assertEqual(code, 200, m)
        self.human_files_intact(r)
        self.assertTrue(os.path.exists(os.path.join(r, "README", "now-a-folder")))

    # ---- 2: hidden places
    def test_2_hidden_overlap(self):
        def f(p):
            return SB.hidden_overlap(p, "/home/u/.cache/ligand", "/home/u", 1000)
        for p, want in (("/", "contains"), ("/home", "contains"), ("/home/u", "contains"), ("/home/u/.ssh", "is /"),
                        ("/home/u/.ssh/keys", "is inside"), ("/home/u/.config", "contains"),
                        ("/home/u/.config/sops-nix/secrets", "is inside"), ("/home/u/.local/share", "contains"),
                        ("/run/user/1000/x", "is inside"), ("/var/lib", "contains"), ("/var/lib/ligand", "is /"),
                        ("/proc/self", "is inside"), ("/home/u/.cache/ligand/sandboxes/h", "is inside"),
                        ("/home/u/.cache", "contains"), ("/home/u/.claude", "contains"), ("/srv", "contains"),
                        ("/srv/app-tray/x", "is inside")):
            self.assertTrue((f(p) or "").startswith(want), (p, f(p)))
        for p in ("/home/u/src/x", "/home/u/.sshx", "/home/u/.config/nvim", "/home/v/notes", "/srv/www", "/home/u/docs/.ssh"):
            self.assertIsNone(f(p), p)

    def test_2_hidden_roots_refused_at_creation(self):
        home = os.path.join(self.tmp, "home")
        for d in (".ssh/keys", ".config/gh", ".config/nvim", ".password-store", "elsewhere/gnupg", "src/a", ".local/share"):
            os.makedirs(os.path.join(home, d))
        os.symlink("elsewhere/gnupg", os.path.join(home, ".gnupg"))
        os.symlink(".ssh", os.path.join(home, "innocent"))
        old = os.environ.get("HOME")
        os.environ["HOME"] = home
        self.addCleanup(lambda: os.environ.__setitem__("HOME", old) if old else os.environ.pop("HOME"))

        def commit(d, *a):
            git(d, "init", "-q", *a)
            git(d, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "c")
        commit(os.path.join(home, ".password-store"))                                       # a repo that is a secret
        commit(os.path.join(home, "src/a"), "--separate-git-dir", os.path.join(home, ".ssh/repo"))   # its .git is hidden
        for rel in ("", ".ssh", ".ssh/keys", "innocent", ".config", ".local", "elsewhere", "elsewhere/gnupg",
                    ".password-store", "src/a"):
            code, e = self.create(os.path.join(home, rel))
            self.assertEqual(code, 400, (rel, e))
            self.assertIn("sandboxes hide", e["error"], rel)
        self.assertEqual(self.create(os.path.join(home, ".config/nvim"))[0], 201)
        commit(home)   # a repo at $HOME (dotfiles): its clone would hold whatever is committed below ~/.config
        code, e = self.create(os.path.join(home, "src"))
        self.assertEqual(code, 400, e)

    def test_2_hide_comes_after_the_workspace(self):
        sp = {"workspace": "overlay", "root": "/home/u/w", "upper": "/c/u", "work": "/c/w", "spill": "/c/s", "tmp": "/c/t"}
        a = SB.bwrap_argv(sp, [("/home/u/w/.aws", True), ("/home/u/w/.netrc", False)], home="/home/u")
        end = a.index("--overlay") + 3
        self.assertGreater([i for i, x in enumerate(a) if x == "/home/u/w/.aws"], [end])
        self.assertGreater([i for i, x in enumerate(a) if x == "/home/u/w/.netrc"], [end])

        a = SB.bwrap_argv(sp, [("/home/u/w", True), ("/home/u/.ssh", True)], home="/home/u")   # root is hidden itself
        self.assertGreater(max(i for i, x in enumerate(a) if x == "/home/u/w"), end)
        a = SB.bwrap_argv({**sp, "root": "/home/u/.ssh/w"}, [("/home/u/.ssh", True)], home="/home/u")   # or above it
        self.assertGreater(a.index("/home/u/.ssh"), a.index("--overlay") + 3)

    def test_2_secrets_behind_a_symlinked_config_folder(self):
        home = os.path.realpath(os.path.join(self.tmp, "home"))
        self.put(home, "dotfiles/git/credentials")
        self.put(home, "dotfiles/git/config")
        os.makedirs(os.path.join(home, ".config"))
        os.symlink("../dotfiles/git", os.path.join(home, ".config/git"))
        old = os.environ.get("HOME")
        os.environ["HOME"] = home
        self.addCleanup(lambda: os.environ.__setitem__("HOME", old) if old else os.environ.pop("HOME"))
        a = SB.Bwrap(path="/b").argv({"net": "none", "workspace": "overlay", "root": home + "/w", "upper": "/c/u", "work": "/c/w",
                                      "spill": "/c/s", "tmp": "/c/t"}, [])
        s = " ".join(a)
        bound = f"--ro-bind {home}/dotfiles/git {home}/.config/git"
        self.assertIn(bound, s)
        self.assertIn(f"--ro-bind /dev/null {home}/.config/git/credentials", s[s.index(bound):])

    # ---- 3, 4: overlay plan
    def test_3_everything_below_a_replaced_folder_is_hidden(self):
        """rm -rf d; mkdir -p d/sub/deep: overlayfs marks only d opaque."""
        lower, up, sid = self.plain(**{"d/old": "1\n", "d/sub/old": "1\n", "d/sub/deep/old": "1\n", "d/other/old": "1\n"})
        os.makedirs(os.path.join(up, "d/sub/deep"))
        os.setxattr(os.path.join(up, "d"), "user.overlay.opaque", b"y")
        self.put(up, "d/sub/new")
        code, d = self.diff(sid)
        self.assertEqual({f["path"]: f["status"] for f in d["files"]}, {
            "d/old": "deleted", "d/sub/old": "deleted", "d/sub/deep/old": "deleted", "d/other/old": "deleted",
            "d/sub/new": "added"})
        self.assertEqual(self.merge(sid, d["fingerprint"])[0], 200)
        left = sorted(os.path.relpath(os.path.join(a, f), lower) for a, ds, fs in os.walk(lower) for f in fs + ds)
        self.assertEqual(left, ["d", "d/sub", "d/sub/deep", "d/sub/new"])

    def test_4_folder_modes_and_new_file_modes(self):
        lower, up, sid = self.plain(**{"d/a": "1\n", "gone": "1\n"})
        os.chmod(os.path.join(lower, "d"), 0o750)
        os.mkdir(os.path.join(up, "d"))
        os.chmod(os.path.join(up, "d"), 0o777)
        os.mkdir(os.path.join(up, "new"))
        os.chmod(os.path.join(up, "new"), 0o777)
        os.chmod(self.put(up, "d/run.sh"), 0o755)
        os.chmod(self.put(up, "new/bin", text="\0"), 0o755)
        os.chmod(self.put(up, "plain.txt"), 0o644)
        os.symlink("a", os.path.join(up, "d", "ln"))
        self.whiteout(os.path.join(up, "gone"))
        code, d = self.diff(sid)
        for want in ("b/d/run.sh\nnew file mode 100755\n", "b/new/bin\nnew file mode 100755\n",
                     "b/plain.txt\nnew file mode 100644\n", "b/d/ln\nnew file mode 120000\n", "b/gone\ndeleted file mode 100"):
            self.assertIn(want, d["diff"])
        self.assertEqual(self.merge(sid, d["fingerprint"])[0], 200)
        self.assertEqual(os.stat(os.path.join(lower, "d")).st_mode & 0o7777, 0o750)     # an existing folder keeps its mode
        self.assertEqual(os.stat(os.path.join(lower, "new")).st_mode & 0o7777, 0o755)   # a new one isn't world-writable

    def whiteout(self, p):
        self.put(p, text="")
        os.setxattr(p, "user.overlay.whiteout", b"y")

    # ---- 5: bare repos in clones, git dirs in the trash
    def bare(self, *parts):
        for n, t in (("HEAD", "ref: refs/heads/main\n"), ("config", "[core]\n\tfsmonitor = touch /tmp/never\n"),
                     ("objects/keep", ""), ("refs/keep", "")):
            self.put(*parts, n, text=t)

    def test_5_new_bare_repo_in_a_clone(self):
        r = self.repo()
        self.bare(r, "fixtures", "old.git")
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "a fixture")
        s = self.create(r)[1]
        sid, c = s["id"], s["placement"]["root"]
        self.put(c, "fixtures/old.git/refs/more")   # one that was there already may change
        self.assertEqual(self.diff(sid)[0], 200)
        self.bare(c, "sub", "evil")
        code, d = self.diff(sid)
        self.assertEqual((code, d.get("reason")), (409, "nested_repo"), d)
        self.assertIn("sub/evil", d["error"])
        self.assertEqual(self.merge(sid, "x")[1]["reason"], "nested_repo")
        os.unlink(os.path.join(c, "sub/evil/HEAD"))   # no repo to git
        self.assertEqual(self.merge(sid)[0], 200)
        os.makedirs(os.path.join(r, "x", "objects"))   # the rest of one is on disk, untracked (empty folders)
        os.makedirs(os.path.join(r, "x", "refs"))
        self.put(c, "x", "HEAD")
        self.assertEqual(self.diff(sid)[1].get("reason"), "nested_repo")

    def test_5_discard_keeps_bare_layouts_as_a_ref(self):
        s = self.create(self.repo())[1]
        self.bare(s["placement"]["root"], "evil")
        code, d = self.discard(s["id"])
        self.assertEqual((code, d["trash"], d["kept_error"]), (200, None, None), d)
        self.assertTrue(d["kept_ref"])

    def no_git_in(self, trash):
        for a, ds, fs in os.walk(trash):
            names = set(ds + fs)
            self.assertFalse([n for n in names if n.lower() == ".git"], a)
            self.assertFalse({"HEAD", "objects", "refs"} <= names, a)
            r = subprocess.run(["git", "rev-parse", "--git-dir"], cwd=a, capture_output=True, text=True,
                               env={**os.environ, "GIT_CEILING_DIRECTORIES": os.path.dirname(trash)})
            self.assertNotEqual(r.returncode, 0, (a, r.stdout))

    def test_5_git_dirs_in_the_trash_are_inert(self):
        s = self.create(self.repo())[1]
        c = s["placement"]["root"]
        git(os.path.join(c, "sub"), "init", "-q")          # refused as a snapshot: the clone goes to the trash
        self.bare(c, "evil")
        self.put(c, "deep", "er", ".GIT", text="gitdir: /x\n")
        code, d = self.discard(s["id"])
        self.assertEqual((code, d["kept_ref"]), (200, None), d)
        self.no_git_in(d["trash"])
        self.assertTrue(os.path.isfile(os.path.join(d["trash"], "dot-git.disabled", "config")))
        self.assertTrue(os.path.isdir(os.path.join(d["trash"], "sub", "dot-git.disabled")))
        for w in (d["trash"], "dot-git.disabled", "Nothing was deleted"):
            self.assertIn(w, d["kept_error"])
        self.assertIsNone(d["cleanup_error"])
        lower, up, sid = self.plain()
        git(up, "init", "-q")
        self.bare(up, "b")
        code, d = self.discard(sid)
        self.assertEqual((code, d["kept_error"], d["cleanup_error"]), (200, None, None), d)
        self.no_git_in(d["trash"])

    # ---- 6: budgets
    def test_6_shaped_text_cant_stall_the_diff(self):
        import random
        rnd = random.Random(1)
        a, b = ("".join(f"line {rnd.randrange(150)}\n" for _ in range(60_000)) for _ in range(2))
        lower, up, sid = self.plain(**{"evil.txt": a, "small.txt": "one\ntwo\n"})
        self.put(up, "evil.txt", text=b)
        self.put(up, "small.txt", text="one\nTWO\n")
        old = getattr(W, "DIFF_SECONDS", None)
        W.DIFF_SECONDS = 3
        self.addCleanup(setattr, W, "DIFF_SECONDS", old)
        code, d = self.within(20, lambda: self.diff(sid))
        self.assertEqual(code, 200, d)
        f = {x["path"]: x for x in d["files"]}
        self.assertTrue(f["evil.txt"]["binary"])
        self.assertIn("took too long", d["diff"])
        self.assertEqual((f["small.txt"]["binary"], f["small.txt"]["insertions"]), (False, 1))
        self.assertEqual(self.merge(sid, d["fingerprint"])[0], 200)
        self.assertEqual(self.read(lower, "evil.txt"), b)

    def test_6_byte_budget(self):
        old = getattr(W, "DIFF_BYTES", None)
        W.DIFF_BYTES = 1000
        self.addCleanup(setattr, W, "DIFF_BYTES", old)
        lower, up, sid = self.plain()
        for n in "abc":
            self.put(up, n, text=n * 400 + "\n")
        code, d = self.diff(sid)
        self.assertEqual([f["binary"] for f in d["files"]], [False, False, True])
        self.assertIn("size budget", d["diff"])

    def test_6_a_stuck_refresh_doesnt_wedge_the_session(self):
        sid = self.create(self.repo())[1]["id"]
        real, gate = self.runner.executor, threading.Event()
        self.addCleanup(gate.set)

        def stuck(name, args, ctx):
            if name == "ws_status":
                gate.wait(60)
            return real(name, args, ctx)
        self.runner.executor = stuck
        old = getattr(SB, "REFRESH_SECONDS", None)
        SB.REFRESH_SECONDS = 0.5
        self.addCleanup(setattr, SB, "REFRESH_SECONDS", old)
        t0 = time.time()
        self.say(sid, "fg: echo hi > x")   # fails after 20 s if the session stays busy
        self.assertLess(time.time() - t0, 10)
        s = self.store.session(sid)
        self.assertEqual(s["state"], "idle")
        self.assertIn("took over", s["workspace_status"]["error"])
        gate.set()
        self.runner.executor = real
        self.assertIsNone(self.diff(sid)[1]["workspace_status"]["error"])

    def test_6_a_taken_lock_is_an_error(self):
        pl = self.create(self.repo())[1]["placement"]
        old = getattr(W, "LOCK_SECONDS", None)
        W.LOCK_SECONDS = 0.3
        self.addCleanup(setattr, W, "LOCK_SECONDS", old)
        with W._Lock(pl):
            r = self.within(10, lambda: W.ws_diff(T.Ctx(cwd="/"), pl))
        self.assertFalse(r.ok)
        self.assertIn("still reading", r.text)
        self.assertTrue(W.ws_diff(T.Ctx(cwd="/"), pl).ok)

    # ---- 7: nothing starts while a merge or discard runs
    def during(self, tool, call, then):
        """Run `then` while the worker is inside `tool` for `call`; returns (call's result, then's result)."""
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
            got = then()
        finally:
            go.set()
            t.join(30)
            self.runner.executor = real
        return out[0], got

    def new_turn(self, sid):
        return self.store.create_turn({"id": new_id("trn"), "session": sid, "actor": self.human["id"],
                                       "client_id": None, "started": now(), "ended": None})

    def test_7_no_turn_starts_during_a_merge_or_discard(self):
        for tool, act in (("ws_merge", self.merge), ("ws_discard", lambda sid, fp: self.discard(sid))):
            with self.subTest(tool):
                s = self.create(self.repo())[1]
                sid, c = s["id"], s["placement"]["root"]
                self.put(c, "n.txt")
                fp = self.diff(sid)[1]["fingerprint"]

                def then():
                    n = len(self.store.items(sid))
                    got = [self.api.post_input(self.human, {"text": "fg: touch ran", "client_id": f"cli_{tool}"}, {}, sid)]
                    self.assertEqual(len(self.store.items(sid)), n, "the refused message was recorded")
                    self.assertFalse(self.runner.start_turn(sid, self.new_turn(sid)))
                    self.runner.jobs.deliver(sid, "Background job job_1 exited", {"id": "job_1"})
                    time.sleep(0.3)   # the watcher polls every 0.05 s
                    self.assertFalse(self.runner.busy(sid))
                    return got + [self.merge(sid, fp), self.discard(sid), self.diff(sid)]
                (code, d), got = self.during(tool, lambda: act(sid, fp), then)
                self.assertEqual(code, 200, d)
                for code, g in got:
                    self.assertEqual((code, g.get("reason")), (409, "busy"), g)
                    self.assertIn("is being", g["error"])
                time.sleep(0.5)
                woken = [i for i in self.store.items(sid) if i["type"] == "message" and i.get("role") == "assistant"]
                if tool == "ws_merge":   # the job's wake was only put off
                    self.assertEqual(len(woken), 1)
                    self.assertEqual(self.api.post_input(self.human, {"text": "hi", "client_id": "cli_z"}, {}, sid)[0], 202)
                    time.sleep(0.5)
                else:
                    self.assertEqual(woken, [])
                    self.assertEqual(self.api.post_input(self.human, {"text": "hi", "client_id": "cli_z"}, {}, sid)[0], 409)
                self.assertEqual(self.runner.held, {})
                shutil.rmtree(os.path.join(self.tmp, "repo"))

    def test_7_merges_and_turns_never_overlap(self):
        """Merges requested while messages keep coming in: at no point is the worker merging with a turn active."""
        sid = self.create(self.repo())[1]["id"]
        real, bad, merges, stop = self.runner.executor, [], [], threading.Event()

        def watched(name, args, ctx):
            if name != "ws_merge":
                return real(name, args, ctx)
            merges.append(1)
            for _ in range(5):   # while it is at work
                if self.runner.busy(sid):
                    bad.append(1)
                time.sleep(0.002)
            return T.ToolResult(True, json.dumps({"merged": False, "reason": "nothing_to_merge"}), "ok")
        self.runner.executor = watched
        old = SB.refresh
        SB.refresh = lambda *a, **kw: {}
        self.addCleanup(setattr, SB, "refresh", old)

        def merging():
            while not stop.is_set():
                self.merge(sid, "x")
                time.sleep(0.015)   # leave gaps for messages to get in
        ts = [threading.Thread(target=merging, daemon=True) for _ in range(3)]
        [t.start() for t in ts]
        codes = []
        for k in range(150):
            codes.append(self.api.post_input(self.human, {"text": "hi", "client_id": f"cli_{k}"}, {}, sid)[0])
            time.sleep(0.002)
        stop.set()
        [t.join(20) for t in ts]
        self.assertTrue(merges)
        self.assertIn(202, codes)
        self.assertEqual(bad, [])
        t0 = time.time()
        while self.runner.busy(sid) and time.time() - t0 < 20:
            time.sleep(0.02)
        # every accepted message was run: none was left behind by a merge that began in between
        ended = [self.store.turn_by_client_id(sid, f"cli_{k}")["ended"] for k, c in enumerate(codes) if c == 202]
        self.assertTrue(all(ended))

    def test_7_hold_ends_when_the_worker_fails(self):
        sid = self.create(self.repo())[1]["id"]
        real = self.runner.executor

        def broken(name, args, ctx):
            raise RuntimeError("worker gone")
        self.runner.executor = broken
        with self.assertRaises(RuntimeError):
            self.discard(sid)
        self.runner.executor = real
        self.say(sid, "fg: true")

    # ---- 8: names that look like pathspec magic
    def test_8_names_are_never_pathspecs(self):
        r = self.repo()
        sid, c = (lambda s: (s["id"], s["placement"]["root"]))(self.create(r)[1])
        names = [":(glob)x", ":!README", ":(top)sub", "[a]*", ":^y", " lead", "-dash"]
        for n in names:
            self.put(c, n)
        self.put(c, ".gitignore", text="*.log\n")
        self.put(c, ":(glob)x.log")
        code, d = self.diff(sid)
        self.assertEqual(code, 200, d)
        self.assertEqual(sorted(f["path"] for f in d["files"]), sorted(names + [".gitignore"]))
        self.assertEqual(self.merge(sid, d["fingerprint"])[0], 200)
        self.assertEqual(W.SAFE_ENV.get("GIT_LITERAL_PATHSPECS"), "1")

    # ---- 9: deep folders
    def deepen(self, d, n):
        fd = os.open(d, os.O_RDONLY)
        for _ in range(n):
            os.mkdir("d" * 30, dir_fd=fd)
            nfd = os.open("d" * 30, os.O_RDONLY, dir_fd=fd)
            os.close(fd)
            fd = nfd
        os.mkdir("bottom", dir_fd=fd)
        os.close(fd)

    def few_fds(self):
        import resource
        old = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (256, old[1]))
        self.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, old)

    def test_9_rmtree_any_depth(self):
        d = os.path.join(self.tmp, "deep")
        os.mkdir(d)
        self.deepen(d, 3000)
        self.put(d, "a", "b", "f")
        os.symlink(self.tmp, os.path.join(d, "a", "ln"))
        os.chmod(os.path.join(d, "a", "b"), 0)
        os.chmod(os.path.join(d, "a"), 0o500)
        self.few_fds()
        W._rmtree(d)
        self.assertFalse(os.path.lexists(d))
        self.assertTrue(os.path.isdir(self.tmp))

    def test_9_discard_with_deep_folders(self):
        s = self.create(self.repo())[1]
        c = s["placement"]["root"]
        self.put(c, "work.txt")
        self.deepen(c, 3000)
        self.few_fds()
        code, d = self.within(60, lambda: self.discard(s["id"]))
        self.assertEqual((code, d["kept_ref"]), (200, None), d)   # too deep to snapshot: kept whole
        self.assertIn("deep", d["kept_error"])
        self.assertFalse(os.path.exists(c))
        self.assertEqual(self.read(d["trash"], "work.txt"), "sandbox\n")
        self.assertFalse(os.path.lexists(os.path.join(d["trash"], ".git")))
        self.assertIn("weren't checked", d["cleanup_error"])
        W._rmtree(d["trash"])
        # ignored deep folders don't stop the snapshot: the clone is deleted, however deep
        s = self.create(os.path.join(self.tmp, "repo"))[1]
        c = s["placement"]["root"]
        self.put(c, ".gitignore", text="junk/\n")
        self.put(c, "work.txt")
        os.mkdir(os.path.join(c, "junk"))
        self.deepen(os.path.join(c, "junk"), 3000)
        code, d = self.within(60, lambda: self.discard(s["id"]))
        self.assertEqual((code, d["trash"], d["kept_error"], d["cleanup_error"]), (200, None, None, None), d)
        self.assertTrue(d["kept_ref"])
        self.assertEqual(os.listdir(os.path.dirname(c)), [])
        self.assertEqual(os.listdir(os.path.join(SB.CACHE_ROOT, "trash")), [])

    def test_9_a_failed_removal_is_reported(self):
        s = self.create(self.repo())[1]
        self.put(s["placement"]["root"], "work.txt")
        old = getattr(W, "RM_SECONDS", None)
        W.RM_SECONDS = -1
        self.addCleanup(setattr, W, "RM_SECONDS", old)
        code, d = self.discard(s["id"])
        self.assertEqual(code, 200, d)
        self.assertTrue(d["kept_ref"])
        self.assertIsNone(d["kept_error"])
        self.assertIn("couldn't be deleted", d["cleanup_error"])
        self.assertIn(d["trash"], d["cleanup_error"])
        self.no_git_in(d["trash"])
        self.assertFalse(os.path.exists(s["placement"]["root"]))
        ws = self.store.session(s["id"])["workspace_status"]
        self.assertEqual((ws["state"], ws["cleanup_error"]), ("discarded", d["cleanup_error"]))


class SixthReview(FifthReview):
    """Regression tests for the sixth review (of 27f26a0)."""

    def clone(self, files=None):
        r = self.repo()
        if files:
            for p, t in files.items():
                self.put(r, p, text=t)
            git(r, "add", "-A")
            git(r, "commit", "-q", "-m", "files")
        code, s = self.create(r)
        self.assertEqual(code, 201, s)
        return r, s["placement"]["root"], s["id"]

    def paths(self, d):
        return {f["path"]: f["status"] for f in d["files"]}

    def ok_merge(self, sid):
        code, m = self.merge(sid)
        self.assertEqual(code, 200, m)
        return m

    # ---- 1: going on after a merge
    def test_s1_editing_merged_lines_again(self):
        r, c, sid = self.clone({"f": "a\nb\nc\n"})
        self.put(c, "f", text="a\nB1\nc\n")
        self.ok_merge(sid)
        self.assertFalse(self.diff(sid)[1]["workspace_status"]["pending"])
        self.put(c, "f", text="a\nB2\nc\n")
        code, d = self.diff(sid)
        self.assertEqual((code, d["workspace_status"]["conflicts"]), (200, []), d)
        self.assertIn("-B1\n+B2\n", d["diff"])
        self.ok_merge(sid)
        self.assertEqual(self.read(r, "f"), "a\nB2\nc\n")

    def test_s1_undoing_merged_work(self):
        r, c, sid = self.clone({"f": "a\nb\nc\n"})
        self.put(c, "f", text="a\nB1\nc\n")
        self.put(c, "new.txt")
        self.ok_merge(sid)
        self.put(c, "f", text="a\nb\nc\n")   # back to what it was at the fork point
        os.unlink(os.path.join(c, "new.txt"))
        code, d = self.diff(sid)
        self.assertEqual((code, self.paths(d)), (200, {"f": "modified", "new.txt": "deleted"}), d)
        self.ok_merge(sid)
        self.assertEqual(self.read(r, "f"), "a\nb\nc\n")
        self.assertFalse(os.path.exists(os.path.join(r, "new.txt")))

    def test_s1_the_humans_changes_after_a_merge_stand(self):
        r, c, sid = self.clone()
        self.put(c, "n1.txt")
        self.put(c, "n2.txt", text="1\n2\n3\n4\n5\n")
        self.ok_merge(sid)
        git(r, "rm", "-q", "n1.txt")
        self.put(r, "n2.txt", text="HUMAN\n2\n3\n4\n5\n")
        git(r, "commit", "-q", "-a", "-m", "human")
        self.assertEqual(self.paths(self.diff(sid)[1]), {})   # nothing of the agent's is new
        self.put(c, "n2.txt", text="1\n2\n3\n4\nAGENT\n")
        self.ok_merge(sid)
        self.assertFalse(os.path.exists(os.path.join(r, "n1.txt")), "a file the human deleted came back")
        self.assertEqual(self.read(r, "n2.txt"), "HUMAN\n2\n3\n4\nAGENT\n")
        git(r, "rm", "-q", "n2.txt")   # now both changed it: a real conflict, not a silent one
        git(r, "commit", "-q", "-m", "human 2")
        self.put(c, "n2.txt", text="more\n")
        self.assertEqual(self.merge(sid)[1]["reason"], "conflict")

    def test_s1_merge_made_on_a_moved_branch(self):
        """The merged tree isn't the sandbox's then (it has the human's changes too)."""
        r, c, sid = self.clone({"f": "a\nb\nc\nd\ne\n"})
        self.put(r, "f", text="HUMAN\nb\nc\nd\ne\n")
        git(r, "commit", "-q", "-a", "-m", "human")
        self.put(c, "f", text="a\nb\nc\nd\nE\n")
        self.ok_merge(sid)
        self.assertEqual(self.paths(self.diff(sid)[1]), {})
        self.put(c, "f", text="a\nb\nc\nd\nE2\n")
        self.ok_merge(sid)
        self.assertEqual(self.read(r, "f"), "HUMAN\nb\nc\nd\nE2\n")

    def test_s1_rebased_after_a_merge(self):
        """The clone moved onto the merge commit (or later): its fork point counts again."""
        r, c, sid = self.clone({"f": "a\nb\nc\n"})
        self.put(c, "f", text="a\nB\nc\n")
        git(c, "commit", "-q", "-a", "-m", "first work")
        self.ok_merge(sid)
        self.put(r, "human.txt")
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "human")
        git(c, "fetch", "-q", "origin")
        git(c, "reset", "-q", "--hard", "origin/main")
        self.assertEqual(self.paths(self.diff(sid)[1]), {})
        os.unlink(os.path.join(c, "human.txt"))
        self.put(c, "f", text="a\nB2\nc\n")
        code, d = self.diff(sid)
        self.assertEqual(self.paths(d), {"f": "modified", "human.txt": "deleted"})
        self.assertEqual(d["workspace_status"]["behind"], 0)

    def test_s1_a_human_commit_the_agent_took_in_and_the_human_reverted(self):
        """The clone takes in H (older than its last merge, which didn't have it in the sandbox's files); the human
        reverts H: it isn't the agent's to offer again."""
        r, c, sid = self.clone()
        self.put(r, "h.txt", text="HUMAN\n")
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "H")
        h = git(r, "rev-parse", "HEAD")
        git(c, "fetch", "-q", "origin")          # the clone knows H, but is still on the old commit
        self.put(c, "a.txt")
        git(c, "add", "-A")
        git(c, "commit", "-q", "-m", "agent")
        self.ok_merge(sid)                       # on top of H
        git(c, "merge", "-q", "--no-edit", h)
        self.assertEqual(self.paths(self.diff(sid)[1]), {})
        git(r, "revert", "--no-edit", h)
        self.assertEqual(self.paths(self.diff(sid)[1]), {})
        self.put(c, "b.txt")
        self.ok_merge(sid)
        self.assertFalse(os.path.exists(os.path.join(r, "h.txt")), "a commit the human reverted came back")

    def test_s1_what_the_diff_is_measured_from_is_said(self):
        r, c, sid = self.clone()
        self.put(r, "README", text="HUMAN\n")
        git(r, "commit", "-q", "-am", "H")
        git(c, "fetch", "-q", "origin")
        self.put(c, "a.txt")
        self.put(c, "sub", "a.txt", text="agent\n")
        self.ok_merge(sid)
        self.assertIsNone(self.diff(sid)[1]["workspace_status"]["note"])
        git(r, "reset", "-q", "--hard", "HEAD~1")
        st = self.diff(sid)[1]["workspace_status"]
        self.assertTrue(st["pending"])
        self.assertIn("offered again", st["note"])

    def test_s1_taken_in_commits_that_overlap_the_merged_work(self):
        r, c, sid = self.clone()
        self.put(r, "README", text="HUMAN\n")
        git(r, "commit", "-q", "-am", "H")
        h = git(r, "rev-parse", "HEAD")
        git(r, "revert", "--no-edit", h)
        self.put(c, "README", text="agent\n")
        git(c, "commit", "-q", "-am", "agent")
        self.ok_merge(sid)
        git(c, "fetch", "-q", "origin")
        git(c, "merge", "-q", "-X", "ours", "--no-edit", h)
        st = self.diff(sid)[1]["workspace_status"]
        self.assertIn("overlap its merged work", st["note"])
        self.assertFalse(st["pending"], st)

    def test_s1_a_merge_the_human_undid(self):
        r, c, sid = self.clone()
        self.put(c, "n.txt")
        self.ok_merge(sid)
        git(r, "reset", "-q", "--hard", "HEAD^")
        self.assertEqual(self.paths(self.diff(sid)[1]), {"n.txt": "added"})   # to merge again
        self.ok_merge(sid)
        self.assertTrue(os.path.exists(os.path.join(r, "n.txt")))

    def test_s1_commits_listed_once(self):
        r, c, sid = self.clone()
        for k in ("one", "two"):
            self.put(c, k)
            git(c, "add", "-A")
            git(c, "commit", "-q", "-m", f"agent {k}")
            self.assertEqual(self.diff(sid)[1]["workspace_status"]["ahead"], 1)
            self.ok_merge(sid)
        body = git(r, "log", "-1", "--format=%B")
        self.assertIn("agent two", body)
        self.assertNotIn("agent one", body)

    def test_s1_a_failed_merge_is_not_remembered(self):
        r, c, sid = self.clone()
        self.put(c, "n.txt")
        fp = self.diff(sid)[1]["fingerprint"]
        real = W._git

        def failing(args, *a, **kw):
            if args[0] == "merge":
                return subprocess.CompletedProcess(args, 1, "", "no")
            return real(args, *a, **kw)
        W._git = failing
        try:
            self.assertEqual(self.merge(sid, fp)[1]["reason"], "merge_failed")
        finally:
            W._git = real
        self.assertEqual(self.paths(self.diff(sid)[1]), {"n.txt": "added"})
        self.ok_merge(sid)

    # ---- 2, 4: the human edits while an overlay merges
    def meanwhile(self, sid, at, edit):
        """Merge, with `edit` happening right before the op on path `at`."""
        real, done = W._apply_op, []

        def late(U, L, op, rel, *a):
            if rel == at and not done:
                done.append(1)
                edit()
            return real(U, L, op, rel, *a)
        W._apply_op = late
        try:
            got = self.merge(sid)
        finally:
            W._apply_op = real
        self.assertTrue(done)
        return got

    def test_s2_edits_during_a_merge_are_never_lost(self):
        files = {"a.txt": "1\n", "mod.txt": "1\n", "gone.txt": "1\n", "d/x": "1\n", "d/sub/y": "1\n", "tofolder": "1\n"}
        for at, human, text in (
                ("mod.txt", "mod.txt", "HUMAN\n"), ("mod.txt", "mod.txt", "9\n"), ("new.txt", "new.txt", "HUMAN\n"),
                ("newlink", "newlink", "HUMAN\n"), ("gone.txt", "gone.txt", "HUMAN\n"), ("d", "d/sub/y", "HUMAN\n"),
                ("d", "d/sub/fresh", "HUMAN\n"), ("d", "d/sub/more/deep", "HUMAN\n"), ("tofolder", "tofolder", "HUMAN\n")):
            with self.subTest(f"{human} {text!r}"):
                shutil.rmtree(os.path.join(self.tmp, "plain"), True)
                lower, up, sid = self.plain(**files)
                self.put(up, "a.txt", text="2\n")
                self.put(up, "mod.txt", text="2\n")
                self.put(up, "new.txt")
                os.symlink("a.txt", os.path.join(up, "newlink"))
                self.whiteout(os.path.join(up, "gone.txt"))
                self.whiteout(os.path.join(up, "d"))
                self.put(up, "tofolder", "inner")
                code, m = self.meanwhile(sid, at, lambda: self.put(lower, human, text=text))
                self.assertEqual((code, m["reason"]), (409, "merge_failed"), m)
                self.assertIn("since the diff was made", m["error"])
                self.assertEqual(self.read(lower, human), text)
                self.assertFalse([n for _, _, fs in os.walk(lower) for n in fs if n.startswith(".ligand-merge")])
                code, m = self.merge(sid)   # and it isn't taken for the known version the next time
                self.assertEqual((code, m["reason"]), (409, "conflict"), m)
                self.assertEqual(self.read(lower, human), text)

    def test_s2_a_file_that_appears_in_a_folder_being_deleted(self):
        lower, up, sid = self.plain(**{"d/x": "1\n", "d/sub/y": "1\n"})
        self.whiteout(os.path.join(up, "d"))
        real = os.rmdir

        def rmdir(p, *a, **kw):
            if p == "sub":   # its files are gone, the last look at it is over
                self.put(lower, "d", "sub", "late", text="HUMAN\n")
            return real(p, *a, **kw)
        W.os.rmdir = rmdir
        try:
            code, m = self.merge(sid)
        finally:
            W.os.rmdir = real
        self.assertEqual((code, m["reason"]), (409, "merge_failed"), m)
        self.assertEqual(self.read(lower, "d/sub/late"), "HUMAN\n")

    def test_s2_no_save_is_lost_in_a_race(self):
        """A program keeps saving over the file (by rename and in place) while ligand applies an op reviewed against
        BASE: a save may stop the op, never the op a save."""
        lower, up, sid = self.plain(f="BASE\n", g="1\n")
        self.put(up, "f", text="AGENT\n")
        with W._Root(lower) as L:
            seen = {"f": W._fstate(L, "f")}
            import hashlib
            op = ("file", "f", [hashlib.sha256(b"AGENT\n").hexdigest(), 0o644])
            human = subprocess.Popen([sys.executable, "-c", (
                "import os,sys,time,random\np=sys.argv[1]; lost=0; end=time.time()+6; n=0\n"
                "def save(t, inplace):\n"
                "    if inplace:\n        with open(p,'w') as f: f.write(t); f.truncate()\n"
                "    else:\n        open(p+'.save','w').write(t); os.rename(p+'.save',p)\n"
                "while time.time()<end:\n"
                "    n+=1; save('BASE\\n',False); time.sleep(random.random()*0.0004)\n"
                "    t=f'HUMAN {n}\\n'; save(t,n%2); time.sleep(0.002)\n"
                "    for _ in range(2000):\n"   # it is moved aside for a moment while it is checked
                "        try: got=open(p).read(); break\n"
                "        except FileNotFoundError: got=None; time.sleep(0.001)\n"
                "    lost+=got!=t\n"
                "print(n,lost)"), os.path.join(lower, "f")], stdout=subprocess.PIPE, text=True)
            done = 0
            with W._Root(up) as U:
                while human.poll() is None:
                    for real_op in (op, ("rm", "f", None)):
                        try:
                            W._apply_op(U, L, *real_op, seen)
                            done += real_op is op
                        except OSError:
                            pass
        n, lost = human.communicate()[0].split()
        self.assertGreater(done, 10)
        self.assertEqual(lost, "0", f"of {n} saves")
        for x in os.listdir(lower):   # only ever a version of the human's, kept because a newer one took its place
            if x.startswith(".ligand"):
                self.assertNotEqual(self.read(lower, x), "AGENT\n")

    def saves(self, lower, name, times):
        """_renameat2 with the human saving the file (by rename) right before its n-th calls, n in `times`."""
        real, n = W._renameat2, [0]

        def racing(*a):
            n[0] += 1
            if n[0] in times:
                self.put(lower, "save", text=f"HUMAN {n[0]}\n")
                os.rename(os.path.join(lower, "save"), os.path.join(lower, name))
            return real(*a)
        W._renameat2 = racing
        self.addCleanup(setattr, W, "_renameat2", real)

    def kept(self, lower, m):
        left = [x for x in os.listdir(lower) if x.startswith(".ligand-merge-")]
        self.assertEqual(len(left), 1)
        path = os.path.join(os.path.realpath(lower), left[0])
        self.assertIn(path, m["error"])
        self.assertIn(path, m["workspace_status"]["cleanup_error"])
        return path

    def test_s7_put_back_never_deletes_a_version_of_the_humans(self):
        """Saved right before the swap, and again right before it is undone: the newest stays, the other is kept."""
        lower, up, sid = self.plain(f="BASE\n")
        self.put(up, "f", text="AGENT\n")
        self.saves(lower, "f", (1, 2))
        code, m = self.merge(sid)
        self.assertEqual((code, m["reason"]), (409, "merge_failed"), m)
        self.assertEqual(self.read(lower, "f"), "HUMAN 2\n")
        path = self.kept(lower, m)
        self.assertEqual(self.read(path), "HUMAN 1\n")
        code, d = self.discard(sid)
        self.assertEqual(code, 200, d)
        self.assertIn(path, d["cleanup_error"])
        self.assertEqual(self.read(path), "HUMAN 1\n")

    def test_s7_put_back_that_fails(self):
        """The undo itself fails: what is in the temp name is the human's only copy."""
        lower, up, sid = self.plain(f="BASE\n")
        self.put(up, "f", text="AGENT\n")
        self.saves(lower, "f", (1,))
        racing, n = W._renameat2, [0]

        def fails(*a):
            n[0] += 1
            if n[0] > 1:
                raise OSError(errno.EIO, "Input/output error")
            return racing(*a)
        W._renameat2 = fails
        m = self.merge(sid)[1]
        self.assertEqual(self.read(self.kept(lower, m)), "HUMAN 1\n")

    def test_s7_written_in_place_after_the_swap(self):
        """The human's editor writes into the file ligand just put there: same inode, but not ligand's any more."""
        lower, up, sid = self.plain(f="BASE\n")
        self.put(up, "f", text="AGENT\n")
        self.saves(lower, "f", (1,))
        racing, n = W._renameat2, [0]

        def edits(*a):
            n[0] += 1
            if n[0] == 2:
                self.put(lower, "f", text="HUMAN in place\n")
            return racing(*a)
        W._renameat2 = edits
        m = self.merge(sid)[1]
        self.assertEqual(self.read(lower, "f"), "HUMAN in place\n")
        self.assertEqual(self.read(self.kept(lower, m)), "HUMAN 1\n")

    def test_s7_a_deletion_keeps_what_was_saved_meanwhile(self):
        lower, up, sid = self.plain(f="BASE\n")
        with W._Root(lower) as L:
            seen = {"f": W._fstate(L, "f")}
            self.saves(lower, "f", (1, 2))
            with W._Root(up) as U, self.assertRaises(OSError) as e:
                W._apply_op(U, L, "rm", "f", None, seen)
        left = [x for x in os.listdir(lower) if x.startswith(".ligand-merge-")]
        self.assertEqual([self.read(lower, x) for x in left], ["HUMAN 1\n"])
        self.assertIn(os.path.join(lower, left[0]), str(e.exception))
        self.assertEqual(self.read(lower, "f"), "HUMAN 2\n")

    def test_s7_a_crash_in_the_middle_of_a_swap(self):
        """The server dies right after the swap: the temp file (here the human's save) is found and named, at startup
        and in every status, and never deleted."""
        lower, up, sid = self.plain(**{"d/f": "BASE\n", "g": "1\n"})
        self.put(up, "d", "f", text="AGENT\n")
        pl = self.store.session(sid)["placement"]
        self.assertIsNone(self.diff(sid)[1]["workspace_status"]["cleanup_error"])
        child = subprocess.run([sys.executable, "-c", (
            "import sys,os,json\nfrom ligand import tools, workspace as W\n"
            "pl=json.loads(sys.argv[1]); real=W._renameat2\n"
            "def die(*a):\n"
            "    open(os.path.join(pl['root'],'d','f'),'w').write('HUMAN\\n')\n"
            "    real(*a); os._exit(9)\n"
            "W._renameat2=die\n"
            "st,_,_,ops,seen=W._overlay_look(pl)\n"
            "W._overlay_apply(pl,ops,seen)\n"), json.dumps(pl)],
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(W.__file__))))
        self.assertEqual(child.returncode, 9)
        left = [x for x in os.listdir(os.path.join(lower, "d")) if x != "f"]
        self.assertEqual(len(left), 1)
        path = os.path.join(os.path.realpath(lower), "d", left[0])
        self.assertEqual(SB.check_interrupted(self.runner), [sid])
        self.assertIn(path, self.store.session(sid)["workspace_status"]["cleanup_error"])
        self.put(up, "g", text="2\n")          # merges go on; the file stays and is still named
        code, m = self.merge(sid)
        self.assertEqual(code, 200, m)
        self.assertIn(path, m["workspace_status"]["cleanup_error"])
        self.assertEqual(self.read(path), "HUMAN\n")
        os.unlink(path)                        # by the human
        self.assertIsNone(self.diff(sid)[1]["workspace_status"]["cleanup_error"])
        self.assertEqual(SB.check_interrupted(self.runner), [])

    def test_s2_an_open_file_stops_the_merge(self):
        """A program that has it open for writing would go on writing into the replaced version."""
        lower, up, sid = self.plain(f="1\n")
        self.put(up, "f", text="2\n")
        with open(os.path.join(lower, "f"), "a") as editor:
            code, m = self.merge(sid)
            self.assertEqual((code, m["reason"]), (409, "merge_failed"), m)
            self.assertIn("open for writing", m["error"])
            editor.write("HUMAN\n")
        self.assertEqual(self.read(lower, "f"), "1\nHUMAN\n")
        self.put(lower, "f", text="1\n")
        with open(os.path.join(lower, "f")):   # open for reading is fine
            self.assertEqual(self.merge(sid)[0], 200)

    def test_s2_an_edit_right_after_the_write_is_a_conflict_next_time(self):
        lower, up, sid = self.plain(**{"f": "1\n", "g": "1\n"})
        self.put(up, "f", text="2\n")
        self.put(up, "g", text="2\n")
        code, m = self.meanwhile(sid, "g", lambda: self.put(lower, "f", text="HUMAN\n"))   # f is already written
        self.assertEqual(code, 200, m)
        self.put(up, "f", text="3\n")
        code, m = self.merge(sid)
        self.assertEqual((code, m["reason"], m["conflicts"]), (409, "conflict", ["f"]), m)
        self.assertEqual(self.read(lower, "f"), "HUMAN\n")

    def test_s4_same_size_and_time_isnt_the_same_content(self):
        lower, up, sid = self.plain(f="one\n")
        p = os.path.join(lower, "f")
        st = os.stat(p)
        self.put(p, text="two\n")
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.put(up, "f", text="agent\n")
        code, m = self.merge(sid)
        self.assertEqual((code, m["reason"]), (409, "conflict"), m)
        self.assertEqual(self.read(p), "two\n")

    # ---- 3: the branch is part of what was reviewed
    def test_s3_branch_switched_between_review_and_merge(self):
        r, c, sid = self.clone()
        self.put(c, "n.txt")
        fp = self.diff(sid)[1]["fingerprint"]
        git(r, "checkout", "-q", "-b", "other")
        code, m = self.merge(sid, fp)
        self.assertEqual((code, m["reason"]), (409, "changed_since_review"), m)
        # and between ligand's own look and the fast-forward
        real, n = W._fetch, git(r, "rev-parse", "HEAD")
        W._fetch = lambda *a: (real(*a), git(r, "checkout", "-q", "main"))
        try:
            code, m = self.merge(sid)
        finally:
            W._fetch = real
        self.assertEqual((code, m["reason"]), (409, "changed_since_review"), m)
        self.assertEqual({git(r, "rev-parse", b) for b in ("main", "other")}, {n})
        self.ok_merge(sid)

    # ---- 5: what may be overlaid (names only: nothing outside the test's folder is opened)
    def test_s5_broad_roots(self):
        me = os.path.realpath(os.path.expanduser("~"))
        old = os.environ.get("HOME")
        os.environ["HOME"] = os.path.join(self.tmp, "home")   # as in the reviewer's test: the real ones still count
        self.addCleanup(lambda: os.environ.__setitem__("HOME", old) if old else os.environ.pop("HOME"))
        for p in ("/", "/home", me, os.path.dirname(me), os.environ["HOME"], self.tmp, "/etc", "/usr", "/var", "/nix"):
            with self.assertRaises(W.WsError, msg=p):
                W._not_broad(p, overlay=True)
        for p in (os.path.join(me, "notes"), os.path.join(os.environ["HOME"], "notes"), "/srv/x", "/etc/nixos"):
            W._not_broad(p, overlay=True)
        W._not_broad("/etc", overlay=False)   # a repo there is cloned, not read whole
        real, W._manifest = W._manifest, lambda src: self.fail("read " + src)   # refused before anything is read
        self.addCleanup(setattr, W, "_manifest", real)
        os.makedirs(os.path.join(os.environ["HOME"]))
        self.assertEqual(self.create(os.environ["HOME"])[0], 400)

    def test_s5_creation_limits(self):
        lower = os.path.join(self.tmp, "big")
        for k in range(8):
            self.put(lower, f"d{k}", "f", text="x" * 100)
        read = []
        real = W._fstate
        W._fstate = lambda L, rel: read.append(rel) or real(L, rel)
        self.addCleanup(setattr, W, "_fstate", real)
        for name, v, says in (("OVERLAY_MAX_FILES", 10, "over 10 files"), ("OVERLAY_MAX_BYTES", 500, "GiB"),
                              ("OVERLAY_MAX_SECONDS", -1, "too much to read")):
            old = getattr(W, name, None)
            setattr(W, name, v)
            code, e = self.create(lower)
            setattr(W, name, old)
            self.assertEqual(code, 400, e)
            self.assertIn(says, e["error"])
            self.assertIn("narrower", e["error"])
        self.assertEqual(read, [])   # names and sizes were enough
        left = os.listdir(SB.CACHE_ROOT) if os.path.isdir(SB.CACHE_ROOT) else []
        self.assertEqual([x for x in left if x != "locks"], [])
        self.assertEqual(self.create(lower)[0], 201)

    # ---- 6: what isn't kept
    def test_s6_what_a_discard_would_lose(self):
        r = self.repo()
        self.put(r, ".gitignore", text="junk/\n.env\n")
        sub = os.path.join(self.tmp, "subrepo")
        os.makedirs(sub)
        git(sub, "init", "-q")
        git(sub, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "s")
        for p in ("vendor/clean", "vendor/edited", "vendor/moved", "vendor/empty"):
            git(r, "-c", "protocol.file.allow=always", "submodule", "add", "-q", sub, p)
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "subs")
        s = self.create(r)[1]
        c, sid = s["placement"]["root"], s["id"]
        none = {"count": 0, "names": []}
        self.assertEqual(s["workspace_status"]["lost_on_discard"], {"ignored": none, "submodules": {**none, "unknown": []}, "stashes": none})
        for p in ("clean", "edited", "moved"):
            git(c, "clone", "-q", sub, f"vendor/{p}")
        self.put(c, "vendor/edited/work.txt")
        git(os.path.join(c, "vendor/moved"), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
        self.put(c, "README", text="stashed\n")
        git(c, "stash", "-q", "-m", "half an idea")
        self.put(c, ".env")
        for k in range(30):
            self.put(c, "junk", f"f{k}")
        want = {"ignored": {"count": 2, "names": [".env", "junk/"]},
                "submodules": {"count": 2, "names": ["vendor/edited", "vendor/moved"], "unknown": []},
                "stashes": {"count": 1, "names": ["On ligand/" + s["handle"] + ": half an idea"]}}
        self.assertEqual(self.diff(sid)[1]["workspace_status"]["lost_on_discard"], want)
        code, d = self.discard(sid)
        self.assertEqual((code, d["lost"], d["trash"]), (200, want, None), d)
        self.assertEqual(self.store.session(sid)["workspace_status"]["lost"], want)

    def test_s7_slow_submodules_are_unknown(self):
        """All submodule checks share one time budget; what it doesn't cover is named, not waited for."""
        r, c, sid = self.clone()
        pl, real, asked = self.store.session(sid)["placement"], W._probe, []
        old = W.LOST_SECONDS
        W.LOST_SECONDS = 0.3

        def slow(pl, args, timeout=120):
            asked.append(timeout)
            time.sleep(min(timeout, 0.2))
            return "a" * 40 if timeout > 0.2 and "rev-parse" in args else None
        W._probe = slow
        self.addCleanup(setattr, W, "_probe", real)
        self.addCleanup(setattr, W, "LOST_SECONDS", old)
        t0 = time.monotonic()
        lost = W._lost(pl, {"ignored": [], "submodules": {f"s{i}": "a" * 40 for i in range(9)}})
        self.assertLess(time.monotonic() - t0, 2)
        names = [f"s{i}" for i in range(9)]
        self.assertEqual(lost["submodules"], {"count": 9, "names": names, "unknown": names})
        self.assertLessEqual(len(asked), 3)

    # ---- 7: files whose checkout isn't their blob
    def test_s7_converted_files_nobody_changed(self):
        r = self.repo()
        self.put(r, ".gitattributes", text="*.bat eol=crlf\n*.id ident\n")
        self.put(r, "run.bat", text="one\ntwo\n")
        self.put(r, "v.id", text="$Id$\n")
        self.put(r, "e.bat", text="one\n")
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "attrs")
        s = self.create(r)[1]
        c, sid = s["placement"]["root"], s["id"]
        with open(os.path.join(c, "run.bat"), "rb") as f:
            self.assertEqual(f.read(), b"one\r\ntwo\r\n")   # it was converted
        ws = self.diff(sid)[1]["workspace_status"]
        self.assertEqual((ws["pending"], ws["files"], ws["dirty_files"]), (False, 0, 0), ws)
        self.put(c, "n.txt")
        self.put(c, "e.bat", text="two\n")
        os.utime(os.path.join(c, "run.bat"))   # touched, not changed
        self.assertEqual(self.paths(self.diff(sid)[1]), {"n.txt": "added", "e.bat": "modified"})
        self.ok_merge(sid)
        self.assertEqual(git(r, "show", "HEAD:run.bat"), "one\ntwo")
        self.assertEqual(git(r, "status", "--porcelain"), "")

    # ---- 8: in the middle of something
    def test_s8_unfinished_rebase_or_merge(self):
        r, c, sid = self.clone({"f": "a\n"})
        self.put(c, "f", text="agent\n")
        git(c, "commit", "-q", "-a", "-m", "agent")
        self.put(r, "f", text="human\n")
        git(r, "commit", "-q", "-a", "-m", "human")
        git(c, "fetch", "-q", "origin")
        for what, start, stop in (("rebase", ["rebase", "origin/main"], ["rebase", "--abort"]),
                                  ("merge", ["merge", "origin/main"], ["merge", "--abort"]),
                                  ("cherry-pick", ["cherry-pick", "origin/main"], ["cherry-pick", "--abort"])):
            subprocess.run(["git", *start], cwd=c, capture_output=True)
            code, d = self.diff(sid)
            ws = d["workspace_status"]
            self.assertEqual((code, ws["in_progress"], ws["merge_blocker_code"], ws["mergeable"]),
                             (200, what, "in_progress", False), ws)
            self.put(c, "f", text="resolved, but not finished\n")
            code, m = self.merge(sid)
            self.assertEqual((code, m["reason"]), (409, "in_progress"), m)
            self.assertIn(f"git {what} --abort", m["error"])
            git(c, *stop)
            self.assertIsNone(self.diff(sid)[1]["workspace_status"]["in_progress"])
        self.assertEqual(self.read(r, "f"), "human\n")


for _n in [n for n in dir(FifthReview) if n.startswith("test_")]:
    setattr(SixthReview, _n, None)   # its helpers, not its tests again
