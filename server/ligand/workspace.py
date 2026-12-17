"""Sandbox workspaces, worker side (internal tools; run as the session user, OUTSIDE any sandbox).

Two kinds (docs/wire.md, Sandboxes):
- worktree (the wire name; it is a private clone): the folder is in a git repo. `git clone --shared --no-checkout`
  of the repo into ~/.cache/ligand/sandboxes/<handle> (the repo's objects via alternates, read-only), branch
  ligand/<handle> checked out at the repo's current HEAD; the session works in the matching subdirectory. The
  sandbox writes only its clone; the canonical .git is mounted read-only, nothing in it writable.
- overlay: any other folder (read and written only through fds of the two roots; see _Root). Tools see the real folder through a kernel overlay that bwrap mounts per call
  (--overlay-src/--overlay); writes land in ~/.cache/ligand/overlays/<handle>/upper. Merge = apply the upper dir
  (files, symlinks, whiteouts, opaque dirs) to the real folder, then empty it.

The clone's .git (config included) is the sandbox's to write, so no git ligand runs ever opens it as a repository:
repo-local config can name code to run (filter/diff/merge drivers, hooks, fsmonitor, include.path, ...) and there
is no way to switch it off wholesale; nor are its objects ever read (the sandbox can forge them, or point its
alternates at any repo the user can read). Instead each sandbox has a ligand-owned "shadow": a bare repo in
~/.cache/ligand/shadows/<handle> (never mounted in any sandbox) with ligand's own config and an index, whose only
alternate is the canonical repo. The snapshot is the clone's *files*, read by ligand's own walk (openat with
O_NOFOLLOW; see _snapshot), so git never opens a path in the clone; the agent's commits are never imported. What ligand needs from
the agent's git (HEAD, the fork point, commit subjects) comes from git run inside the sandbox (_probe), as text.
Merge = a squash: one commit with the reviewed result tree and the reviewed target tip as its only parent, made in
the shadow, fetched into the canonical repo (fsck on), checked, fast-forwarded with filters off.
The canonical checkout's untracked and ignored files are never replaced or deleted by it (_would_overwrite).
Nothing here deletes anything except ws_discard, which only a human can trigger.
"""
from __future__ import annotations

import contextlib
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import pwd
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zlib

from . import sandbox as SB
from . import tools as T
from .difftext import unified

HANDLE = re.compile(r"[a-z0-9][a-z0-9-]{0,80}")
# Every git ligand runs here is outside the sandbox, often on trees the sandbox wrote. Only configuration can make
# git run code (hooks, fsmonitor, filter/diff/merge drivers, textconv, credential/ssh helpers), so: no hooks, no
# fsmonitor, no attributes file, no system or global config (env below), and the only config left is that of the
# repo named by --git-dir: a shadow (ligand's own) or the canonical repo (read-only to every sandbox), never a
# sandbox's clone. Checked-in .gitattributes can name a filter driver, but only configured drivers run. Repos are
# always given explicitly (--git-dir/--work-tree from the placement recorded at creation), never discovered.
SAFE_GIT = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "core.attributesFile=/dev/null",
            "-c", "submodule.recurse=false", "-c", "core.sshCommand=false",
            "-c", "credential.helper="]
SAFE_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
            "GIT_EDITOR": "true", "GIT_OPTIONAL_LOCKS": "0", "GIT_ATTR_NOSYSTEM": "1", "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_PROTOCOL_FROM_USER": "0", "GIT_ALLOW_PROTOCOL": "file", "GIT_LITERAL_PATHSPECS": "1"}
NO_DRIVERS = ["--no-ext-diff", "--no-textconv"]
SNAP_ID = {"GIT_AUTHOR_NAME": "ligand", "GIT_AUTHOR_EMAIL": "ligand@localhost",
           "GIT_COMMITTER_NAME": "ligand", "GIT_COMMITTER_EMAIL": "ligand@localhost"}
DIFF_MAX = 2_000_000      # chars of unified diff returned by ws_diff
TEXT_MAX = 1_000_000      # overlay files bigger than this are diffed as binary
DIFF_BYTES = 8_000_000    # text read for one overlay diff; the files beyond it are shown as binary
DIFF_SECONDS = 20         # ... and time spent comparing changed files; those not done by then, the same


class WsError(Exception):
    pass


def _ok(obj) -> T.ToolResult:
    # names that aren't UTF-8 (surrogates) must not break the reply
    return T.ToolResult(True, json.dumps(obj, ensure_ascii=False).encode("utf-8", "replace").decode(), "ok")


GIT_TIMEOUT = 120         # seconds for any one git command ligand runs (fetch/merge: 600)


def _git_cmd(args: list, gd: str | None = None, wt: str | None = None, env: dict | None = None,
             conf: list | None = None) -> tuple[list, dict]:
    argv = ["git", *SAFE_GIT, *(conf or [])]
    if gd:
        argv += ["--git-dir", gd]
    if wt:
        argv += ["--work-tree", wt]
    e = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}   # nothing inherited steers git
    return argv + args, {**e, **SAFE_ENV, **(env or {})}


def _git(args: list, cwd: str | None = None, gd: str | None = None, wt: str | None = None, env: dict | None = None,
         check: bool = True, conf: list | None = None, input: bytes | None = None,
         timeout: float = GIT_TIMEOUT, raw: bool = False) -> subprocess.CompletedProcess:
    """git, outside any sandbox (see SAFE_GIT). raw: stdout as bytes."""
    argv, e = _git_cmd(args, gd, wt, env, conf)
    try:
        r = subprocess.run(argv, cwd=cwd or wt or "/", env=e, capture_output=True, input=input,
                           timeout=timeout, stdin=None if input is not None else subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise WsError(f"git {args[0]} timed out after {timeout:.0f}s")
    if not raw:
        r.stdout = r.stdout.decode(errors="replace")
    r.stderr = r.stderr.decode(errors="replace")
    if check and r.returncode:
        out = r.stdout if isinstance(r.stdout, str) else r.stdout.decode(errors="replace")
        raise WsError((r.stderr.strip() or out.strip() or f"git {args[0]} failed")[-2000:])
    return r


def _out(*a, **kw) -> str:
    return _git(*a, **kw).stdout.strip()


def _user() -> tuple[str, str] | None:
    """The user's own git identity, from their global config only (read outside any repo)."""
    e = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    e["GIT_CONFIG_NOSYSTEM"] = "1"
    try:
        got = [subprocess.run(["git", "config", "--global", "--get", k], cwd="/", env=e, capture_output=True,
                              text=True, timeout=10).stdout.strip() for k in ("user.name", "user.email")]
    except (OSError, subprocess.SubprocessError):
        return None
    return (got[0], got[1]) if all(got) else None


def _global() -> str:
    """The user's global git config file (the agent's identity comes from it, or from the repo's own)."""
    return os.environ.get("GIT_CONFIG_GLOBAL") or os.path.expanduser("~/.gitconfig")


def _identity(cwd: str, name: str) -> tuple[dict, list]:
    """(env, -c args): author = the session; committer = the user's own git identity (global config, or the
    canonical repo's), else the session's. Global config itself is never loaded by the git commands here."""
    env = {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": f"{name}@ligand.local"}
    u = _user()
    if not u:
        rn = _git(["config", "--get", "user.name"], cwd=cwd, check=False).stdout.strip()
        re_ = _git(["config", "--get", "user.email"], cwd=cwd, check=False).stdout.strip()
        u = (rn, re_) if rn and re_ else (name, f"{name}@ligand.local")
    return env, ["-c", f"user.name={u[0]}", "-c", f"user.email={u[1]}"]


# ---- creating -------------------------------------------------------------------------------------------
@contextlib.contextmanager
def _creating(ctx: T.Ctx, handle: str):
    """One creation at a time per session handle: an earlier one may still be running here although the server that asked
    for it is gone, and picking a name, making the folders and cleaning up after a failure have to be one step.
    Lock files are shared by hash, so there are never many (two handles that share one only wait for each other)."""
    d = SB.private_dir(os.path.join(SB.CACHE_ROOT, "locks"))
    n = int(hashlib.sha1(handle.encode()).hexdigest(), 16) % 64
    fd = os.open(os.path.join(d, f"create-{n}"), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    end = time.monotonic() + ctx.timeout
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if ctx.cancelled() or time.monotonic() > end:
                    raise OSError(errno.EBUSY, "ligand is still making an earlier sandbox for this session; try again in a "
                                               "minute")
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def ws_create(ctx: T.Ctx, path: str, handle: str, session: str = "", nth: int = 0,
              allow_dirty: bool = True) -> T.ToolResult:
    """Make the session's workspace for folder `path`: {"placement": {...}, "status": {...}, "dirty": [...], "dirty_count"}.
    nth (switching a sandbox on in a live session): this is the session's nth sandbox, named <handle> or <handle>-s<n>;
    a name that anything of an earlier one still has is skipped, so kept work is never overwritten.
    dirty: what is uncommitted in the git repo, so not in the clone (only looked at with nth). Without allow_dirty
    nothing is made then, and the answer has no placement."""
    if not HANDLE.fullmatch(handle or ""):
        return T.ToolResult(False, f"bad handle {handle!r}", "bad arguments")
    err = SB.RUNNER.unavailable()
    if err:
        return T.ToolResult(False, err, "no sandbox")
    src = os.path.realpath(os.path.expanduser(path or "~"))
    if not os.path.isdir(src):
        return T.ToolResult(False, f"{src} is not an existing directory", "missing")
    try:
        with _creating(ctx, handle):
            return _ws_create(src, handle, session, nth, allow_dirty)
    except OSError as e:
        return T.ToolResult(False, f"couldn't create the sandbox: {e.strerror or e}",
                            "busy" if e.errno == errno.EBUSY else "error")


def _ws_create(src: str, handle: str, session: str, nth: int, allow_dirty: bool) -> T.ToolResult:
    cache = os.path.realpath(os.path.expanduser(SB.CACHE_ROOT))
    try:
        _not_hidden(src, cache)
        top = _git(["rev-parse", "--show-toplevel"], cwd=src, check=False).stdout.strip()
        if top and _out(["rev-parse", "--is-inside-work-tree"], cwd=src) == "true":
            dirty = _uncommitted(top) if nth else []
            note = {"dirty": dirty[:DIRTY_MAX], "dirty_count": len(dirty)}
            if dirty and not allow_dirty:
                return _ok(note)
            pl = _create_worktree(src, top, _free_name(handle, nth, cache, src) if nth else handle, cache, session)
        else:
            err = SB.RUNNER.overlay_unavailable()
            if err:
                return T.ToolResult(False, err, "no sandbox")
            note = {"dirty": [], "dirty_count": 0}
            pl = _create_overlay(src, _free_name(handle, nth, cache) if nth else handle, cache)
        try:
            return _ok({"placement": pl, "status": status(pl), **note})
        except Exception:   # nobody has worked in it: no session will ever name it
            for p in [pl["root"], pl["shadow"]] if pl["workspace"] == "worktree" else [os.path.dirname(pl["upper"])]:
                _rmtree(p)
            raise
    except (WsError, OSError) as e:
        return T.ToolResult(False, f"couldn't create the sandbox: {e}", "error")


def _free_name(handle: str, nth: int, cache: str, repo: str | None = None) -> str:
    """The name of a session's nth sandbox: its handle, then <handle>-s2, -s3, ... (no session handle looks like that),
    moving on while any folder of a sandbox or a kept ref in the repo has it."""
    for n in range(max(1, nth), max(1, nth) + 1000):
        name = handle if n == 1 else f"{handle}-s{n}"
        if any(os.path.lexists(os.path.join(cache, d, name)) for d in ("sandboxes", "shadows", "overlays", "probes")):
            continue
        if _in_trash(name) or (repo and _git(["rev-parse", "-q", "--verify", f"refs/ligand-discarded/{name}"], cwd=repo,
                                             check=False).returncode == 0):
            continue
        return name
    raise WsError(f"too many sandboxes named after {handle}")


DIRTY_MAX = 200           # uncommitted paths named


def _uncommitted(top: str) -> list[str]:
    """What the repo's checkout has that its last commit doesn't: changed and untracked (not ignored) paths, an
    untracked folder once."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    ign = subprocess.run(["git", "config", "--global", "--type=path", "--get", "core.excludesFile"], cwd="/", env=env,
                         capture_output=True, text=True, timeout=10).stdout.strip()   # what the user's own git ignores
    r = _git(["status", "--porcelain", "-z", "--no-renames", "--untracked-files=normal",
              "--ignore-submodules=none"], cwd=top, raw=True,
             conf=["-c", f"core.excludesFile={ign}"] if ign else None)
    return [os.fsdecode(e[3:]) for e in r.stdout.split(b"\0") if len(e) > 3]


def _not_hidden(path: str, cache: str) -> None:
    """Refuse a folder (or a repo's .git) that is, is inside, or contains a place sandboxes hide: mounting it or
    cloning it would hand the agent what is hidden, and a merge would write there."""
    if cache.startswith(path.rstrip("/") + "/"):
        raise WsError(f"{path} contains ligand's cache ({cache}), where sandboxes live; pick a narrower folder")
    why = SB.hidden_overlap(path, cache)
    if why:
        raise WsError(f"{path} {why}, which sandboxes hide (credentials, sockets, system state); "
                      "pick a narrower or different folder")


SYSTEM_DIRS = ("/", "/bin", "/boot", "/etc", "/home", "/lib", "/media", "/mnt", "/nix", "/nix/store", "/opt", "/root",
               "/run", "/sbin", "/tmp", "/usr", "/var", "/var/tmp")


def _not_broad(path: str, overlay: bool) -> None:
    """Refuse whole home folders (anybody's, whatever $HOME says) and what contains one; for an overlay, which reads
    everything in the folder once, the system's top folders too."""
    homes = {os.path.realpath(os.path.expanduser("~"))}
    homes.update(os.path.realpath(u.pw_dir) for u in pwd.getpwall()
                 if u.pw_dir.startswith("/") and (u.pw_uid in (0, os.getuid()) or 1000 <= u.pw_uid < 60000))
    for h in sorted(homes - {"/", "/var/empty", "/nonexistent"}):
        if SB._under(h, path):
            raise WsError(f"{path} {'is' if h == path else 'contains'} a home folder ({h}); pick a folder inside it")
    if path == "/" or (overlay and path in SYSTEM_DIRS):
        raise WsError(f"{path} is a whole system folder; pick a narrower one")


def _create_worktree(src: str, top: str, handle: str, cache: str, session: str = "") -> dict:
    prefix = _out(["rev-parse", "--show-prefix"], cwd=src)
    head = _git(["rev-parse", "--verify", "-q", "HEAD^{commit}"], cwd=top, check=False).stdout.strip()
    if not head:
        raise WsError(f"the git repo {top} has no commits yet; commit something first")
    common = os.path.realpath(_out(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=top))
    repo_gd = os.path.realpath(_out(["rev-parse", "--absolute-git-dir"], cwd=top))
    for p in (os.path.realpath(top), common, repo_gd):
        _not_hidden(p, cache)
    _not_broad(os.path.realpath(top), overlay=False)
    if _out(["rev-parse", "--show-object-format"], cwd=top) != "sha1":
        raise WsError("sha256 repos aren't supported yet")   # ligand writes blob objects itself
    clone = os.path.join(SB.private_dir(os.path.join(cache, "sandboxes")), handle)
    shadow = os.path.join(SB.private_dir(os.path.join(cache, "shadows")), handle)
    branch = f"ligand/{handle}"
    for p in (clone, shadow):
        if os.path.lexists(p):
            raise WsError(f"{p} already exists")
    try:
        # From the common .git itself (it's what the sandbox can see, read-only: the clone's `origin`). No template
        # (no hooks, not even samples); the files ref format.
        argv = ["clone", "-q", "--shared", "--no-checkout", "--template=", "--ref-format=files", common, clone]
        r = _git(argv, check=False)
        if r.returncode and "ref-format" in r.stderr:   # git < 2.45: files is the only format anyway
            r = _git([a for a in argv if a != "--ref-format=files"], check=False)
        if r.returncode:
            raise WsError(f"git clone failed: {r.stderr.strip()[-500:]}")
        # the only git ever run on the clone itself: right now, before any sandbox has touched it
        cgd = os.path.join(clone, ".git")
        _git(["checkout", "-q", "-b", branch, head], gd=cgd, wt=clone)
        for k in ("user.name", "user.email"):   # the identity the agent commits with, as in the canonical repo
            v = _git(["config", "--get", k], cwd=top, check=False, env={"GIT_CONFIG_GLOBAL": _global()}).stdout.strip()
            if v:
                _git(["config", k, v], gd=cgd)
        os.makedirs(os.path.join(cgd, "info"), exist_ok=True)   # no template, so none; `echo x >> .git/info/exclude` is common
        # Branches the canonical repo only fetched (a colleague's) aren't given refs here: one deleted or force-pushed there
        # and collected later would leave a ref to nothing, and then every fetch fails. sandbox_note says how to get one.
        _git(["init", "-q", "--bare", "--template=", shadow])
        with open(os.path.join(shadow, "objects", "info", "alternates"), "w") as f:
            f.write(os.path.join(common, "objects") + "\n")   # never the clone's: they're the sandbox's to forge
        cwd = os.path.join(clone, prefix).rstrip("/") if prefix else clone
        os.makedirs(cwd, exist_ok=True)   # an untracked subfolder isn't in the clone: it starts empty
    except Exception:
        _rmtree(clone)
        _rmtree(shadow)
        raise
    target = _git(["symbolic-ref", "--short", "-q", "HEAD"], cwd=top, check=False).stdout.strip() or None
    _note_conversions(shadow, clone, head)
    subs = [p for p, v in _tree_entries(shadow, head).items() if v[1] == "commit"]
    return {**({"submodules": subs[:NAMES_MAX]} if subs else {}), "kind": "sandbox", "workspace": "worktree", "path": cwd, "source": src, "repo": top, "root": clone,
            "repo_git_dir": repo_gd, "git_dir": common, "shadow": shadow, "branch": branch, "base_rev": head,
            "target_branch": target, "session": session}


def _note_conversions(shadow: str, clone: str, head: str) -> None:
    """Files whose checked-out bytes aren't the committed blob (`eol=crlf`, `ident`, `working-tree-encoding` in
    .gitattributes): {path: [id of the bytes on disk, the blob]}, right after the checkout, so that a snapshot takes
    a file nobody changed for what it is. Without it every such file would show as changed."""
    with contextlib.suppress(Refused, WsError):   # too big to snapshot: the status says so
        S = {"gd": shadow, "wt": clone}
        was, now_ = _tree_entries(shadow, head), _tree_entries(shadow, _snapshot({}, S, head)[0])
        conv = {p: [v[2], was[p][2]] for p, v in now_.items()
                if v[1] == "blob" and p in was and was[p][1] == "blob" and v[2] != was[p][2]}
        with open(os.path.join(shadow, "ligand-checkout.json"), "w") as f:
            json.dump(conv, f)


def _load(gd: str, name: str, default):
    try:
        with open(os.path.join(gd, name)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _create_overlay(src: str, handle: str, cache: str) -> dict:
    _not_broad(src, overlay=True)
    ov = os.path.join(cache, "overlays", handle)
    if os.path.lexists(ov):
        raise WsError(f"{ov} already exists")
    base = _manifest(src)   # the real folder as it is, for the merge-time conflict check; nothing is made if refused
    os.makedirs(os.path.join(ov, "upper"), mode=0o700)
    os.makedirs(os.path.join(ov, "work"), mode=0o700)
    _write_manifest(ov, base)
    return {"kind": "sandbox", "workspace": "overlay", "path": src, "source": src, "root": src,
            "upper": os.path.join(ov, "upper"), "work": os.path.join(ov, "work")}


# ---- clone internals ------------------------------------------------------------------------------------
SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
SUBJECTS_MAX = 50         # agent commit subjects listed in a squash commit's message


class Refused(Exception):
    """The sandbox's files can't be snapshotted as they are (reason code + a message for the human)."""

    def __init__(self, code: str, msg: str):
        super().__init__(msg)
        self.code = code


def _no_symlinks(p: str) -> None:
    """Refuse a recorded path if any part of it (below $HOME, or all of it outside $HOME) is now a symlink."""
    home, q = os.path.abspath(os.path.expanduser("~")), os.path.abspath(p)
    while q not in ("/", home):
        if os.path.islink(q):
            raise WsError(f"{q} is a symlink now; refusing to run git on it")
        q = os.path.dirname(q)


def _canon(pl: dict) -> dict:
    """The canonical checkout, given explicitly (its own git dir + work tree), never discovered from a cwd."""
    _no_symlinks(pl["repo"])
    return {"gd": pl.get("repo_git_dir") or pl["git_dir"], "wt": pl["repo"]}


def _shadow(pl: dict) -> dict:
    """{gd: the sandbox's shadow repo (ligand's), wt: the clone's files}: how git looks at a sandbox's work."""
    if not pl.get("shadow"):
        raise WsError("this sandbox was made by an older ligand (a git worktree); remove it by hand "
                      "(git worktree remove) and start a new sandboxed session")
    for p in (pl["root"], pl["shadow"]):
        _no_symlinks(p)
    if not os.path.isdir(pl["root"]) or not os.path.isdir(pl["shadow"]):
        raise WsError(f"the sandbox {pl['root']} is gone")
    with open(os.path.join(pl["shadow"], "objects", "info", "alternates")) as f:   # ligand's file; checked anyway
        if [ln for ln in f.read().split("\n") if ln] != [os.path.join(pl["git_dir"], "objects")]:
            raise WsError("the shadow repo's alternates aren't the canonical repo's objects only; refusing")
    return {"gd": pl["shadow"], "wt": pl["root"]}


def _probe(pl: dict, args: list, timeout: float = 120) -> str | None:
    """git on the clone, run INSIDE the sandbox (bwrap, like the agent's own tools): the clone's .git is the
    sandbox's, so only git confined like the agent may open it. Read-only plumbing; its output is only parsed
    as text (commit ids are checked against the canonical repo before use). None if it fails."""
    err = SB.RUNNER.unavailable(net=False)
    if err:
        raise WsError(err)
    if not os.path.isdir(pl["root"]):   # discarded just now: prepare() would leave a folder under its name
        return None
    handle = pl["branch"].split("/", 1)[1]
    sp = SB.prepare({"workspace": "worktree", "root": pl["root"], "repo": pl["repo"], "git_dir": pl["git_dir"], "branch": pl["branch"],
                     "cache": os.path.join(SB.CACHE_ROOT, "probes", handle), "net": "none"})
    argv = SB.RUNNER.argv(sp, ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
                               "--no-replace-objects", *args], chdir=pl["root"])
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.path.expanduser("~"), "LC_ALL": "C",
           "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_LITERAL_PATHSPECS": "1", "GIT_CEILING_DIRECTORIES": os.path.dirname(pl["root"])}
    try:
        r = subprocess.run(argv, cwd=pl["root"], env=env, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.decode(errors="replace") if r.returncode == 0 else None


def _sha(v: str | None) -> str | None:
    v = (v or "").strip()
    return v if SHA.fullmatch(v) else None


def _in_canon(gd: str, rev: str | None, tgt: str) -> bool:
    """rev is a commit of the canonical repo's (the shadow's only alternate) and an ancestor of tgt."""
    return bool(rev) and _git(["merge-base", "--is-ancestor", rev, tgt], gd=gd, check=False).returncode == 0


VIA_FILE = "ligand-via.json"   # {rev, via, tree, differs}: the last merge of another session that had only part of the work
MERGED_KEEP = 5           # merges remembered per sandbox (the newest that is in the target counts)


def _add_merged(gd: str, rec: dict) -> None:
    """Remember a merge: {rev: the commit on the canonical branch, tree: the sandbox's files in it, head: the clone's
    HEAD then, fork: the newest canonical commit the clone had then, via: the handle of the session whose merge it was,
    if it was another's (_went_in)}. Written before the branch moves; a record counts only while rev is in the target's history, so a merge
    that fails, or that the human undoes, changes nothing."""
    p = os.path.join(gd, "ligand-merged.json")
    with open(p + ".tmp", "w") as f:
        json.dump([*_load(gd, "ligand-merged.json", []), rec][-MERGED_KEEP:], f)
    os.replace(p + ".tmp", p)


def _drop_merged(gd: str, rev: str, CN: dict) -> None:
    """Forget a merge that didn't happen (unless the branch did move, whatever the command said)."""
    if _git(["merge-base", "--is-ancestor", rev, "HEAD"], **CN, check=False).returncode:
        recs = [x for x in _load(gd, "ligand-merged.json", []) if x["rev"] != rev]
        with open(os.path.join(gd, "ligand-merged.json"), "w") as f:
            json.dump(recs, f)


def _last_merged(gd: str, tgt: str, fork: str | None) -> dict | None:
    """The sandbox's last merge that is in tgt, unless the clone has since moved onto it (the fork point has it too)."""
    for rec in reversed(_load(gd, "ligand-merged.json", [])):
        if _in_canon(gd, rec["rev"], tgt):
            return None if fork and _in_canon(gd, rec["rev"], fork) else rec
    return None


def _via(gd: str, tgt: str, fork: str | None, pending: bool, tree: str) -> dict:
    """What the status says about work that went in with another session's merge (_went_in): {"merged_via": handle} if
    all of it did, and "via_differs": [path, ...] too if some didn't and is still to be merged. {} if neither, or if
    the sandbox's files (tree) have changed since."""
    last = _last_merged(gd, tgt, fork)
    if not pending:
        return {"merged_via": last["via"]} if last and last.get("via") else {}
    part = _load(gd, VIA_FILE, None)
    if not part or part["tree"] != tree or not _in_canon(gd, part["rev"], tgt) or (fork and _in_canon(gd, part["rev"], fork)) or \
            (last and _in_canon(gd, part["rev"], last["rev"])):   # undone; the clone has it; or a newer merge counts
        return {}
    return {"merged_via": part["via"], "via_differs": part["differs"]}


def _merged_base(gd: str, rec: dict, fork: str | None) -> tuple[str, str | None]:
    """(tree, note): the files the sandbox had at its last merge, plus the canonical commits its clone took in since
    then (older ones than that merge: else the merge itself is the base). Those are the human's: without them here,
    one that the human has reverted since would be offered again as the agent's."""
    old = rec.get("fork")
    if not old or not fork or fork == old or not _in_canon(gd, old, fork):
        return rec["tree"], None
    r = _git(["merge-tree", "--write-tree", "--name-only", "--no-messages", f"--merge-base={old}", rec["tree"], fork],
             gd=gd, check=False)
    tree = _sha(r.stdout.split("\n", 1)[0]) if r.returncode == 0 else None
    return tree or rec["tree"], None if tree else \
        "the agent took in newer commits of the target branch that overlap its merged work, so the diff can also show " \
        "changes from those commits, even ones reverted since"


def _clone_facts(pl: dict, S: dict, tgt: str) -> dict:
    """What the agent's git says (from inside the sandbox): HEAD, where it forked from the canonical branch, the
    commit subjects since. fork is only ever a canonical commit that is an ancestor of tgt.
    from: what the sandbox's changes are measured from (the 3-way merge base): the files it had at its last merge, or
    the fork point if it never merged or has moved onto newer canonical commits since. base: the commit of that.
    note: what the human should know about that choice, or None."""
    lines = (_probe(pl, ["rev-parse", "HEAD", "HEAD^{tree}"]) or "").split("\n")
    head, head_tree = _sha(lines[0] if lines else None), _sha(lines[1] if len(lines) > 1 else None)
    base = _sha(_probe(pl, ["merge-base", "HEAD", tgt])) if head else None
    if not _in_canon(S["gd"], base, tgt):
        base = pl["base_rev"] if _in_canon(S["gd"], pl["base_rev"], tgt) else None
    last, note = _last_merged(S["gd"], tgt, base), None
    recs = _load(S["gd"], "ligand-merged.json", [])
    if last:
        since, note = _merged_base(S["gd"], last, base)
    elif recs and not _in_canon(S["gd"], recs[-1]["rev"], tgt):
        note = "the sandbox's last merge isn't in the target branch's history (undone, amended, or another branch), so " \
               "its changes are offered again"
    subjects = []
    if head:
        log = ["log", "--no-decorate", "--format=%s", "-n", "10000", "HEAD", "--not", tgt]
        out = _probe(pl, [*log, last["head"]]) if last and last["head"] else None   # those of the last merge are in it
        subjects = [ln for ln in (out if out is not None else _probe(pl, log) or "").split("\n") if ln]
    return {"head": head, "head_tree": head_tree, "fork": base, "subjects": subjects,
            "base": last["rev"] if last else base, "from": since if last else base, "note": note}


# ---- snapshot: ligand's own walk of the clone ------------------------------------------------------------
# git never opens a path in the clone: ligand walks it with openat(O_NOFOLLOW) from a directory fd, reads regular
# files through the fd it fstat'd, writes blobs itself, and builds the tree with `update-index --index-info`.
# A FIFO (or socket, device) can't block it; a directory swapped for a symlink mid-walk fails the next openat.
SNAP_MAX_FILES = int(os.environ.get("LIGAND_SNAPSHOT_MAX_FILES", "100000"))       # files in a snapshot
SNAP_MAX_BYTES = int(os.environ.get("LIGAND_SNAPSHOT_MAX_BYTES", str(1 << 30)))   # their total size
SNAP_MAX_SECONDS = 300
GITIGNORE_MAX = 1 << 20
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _bad_name(name: str) -> bool:
    """Names git treats as its own directory on some filesystem (.GIT, .git., git~1): never in a snapshot."""
    n = name.lower().rstrip(". ")
    return n == ".git" or re.fullmatch(r"git~\d+", n) is not None


def _open_dir(rootfd: int, rel: str) -> int:
    fd = os.dup(rootfd)
    try:
        for part in rel.split("/") if rel else []:
            nfd = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nfd
    except OSError as e:
        os.close(fd)
        raise Refused("unstable", f"the sandbox's files changed during the snapshot ({rel}: {e.strerror}); "
                                  "try again when the agent is idle")
    return fd


def _write_blob(objdir: str, size: int, chunks) -> str:
    """A loose blob object, written by ligand (header, then the content as read); returns its id."""
    h = hashlib.sha1(b"blob %d\0" % size)
    z = zlib.compressobj(1)
    fd, tmp = tempfile.mkstemp(prefix="tmp_obj_", dir=objdir)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(z.compress(b"blob %d\0" % size))
            n = 0
            for c in chunks:
                n += len(c)
                h.update(c)
                f.write(z.compress(c))
            f.write(z.flush())
        if n != size:
            raise Refused("unstable", "a file changed size while it was read; try again when the agent is idle")
        sha = h.hexdigest()
        d = os.path.join(objdir, sha[:2])
        os.makedirs(d, exist_ok=True)
        dest = os.path.join(d, sha[2:])
        if os.path.exists(dest):
            os.unlink(tmp)
        else:
            os.chmod(tmp, 0o444)
            os.rename(tmp, dest)
        return sha
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _read_chunks(fd: int, size: int):
    left = size + 1   # one byte more: growth shows up as a size mismatch
    while left > 0:
        c = os.read(fd, min(1 << 20, left))
        if not c:
            return
        left -= len(c)
        yield c


def _tree_entries(gd: str, tree: str) -> dict:
    """{path: (mode, type, id)} of a tree, recursively (trees included, as type "tree")."""
    out = {}
    for e in _git(["ls-tree", "-r", "-t", "-z", "--full-tree", tree], gd=gd, raw=True).stdout.split(b"\0"):
        if b"\t" in e:
            meta, p = e.split(b"\t", 1)
            mode, typ, oid = meta.decode().split(" ")
            out[os.fsdecode(p)] = (mode, typ, oid)
    return out


def _gc(gd: str, base: str) -> None:
    """Delete the shadow's loose objects except those of `base`, of the last snapshot tree (refs/ligand/snapshot) and of
    the merged ones (they are merge bases):
    status refreshes leave no garbage (old file versions, trial-merge trees, old commits)."""
    keep = set()
    cur = _git(["rev-parse", "-q", "--verify", "refs/ligand/snapshot"], gd=gd, check=False).stdout.strip()
    for tree in {cur, base, *(rec["tree"] for rec in _load(gd, "ligand-merged.json", []))} - {""}:
        keep.add(tree)
        keep.update(v[2] for v in _tree_entries(gd, tree).values())
    objs = os.path.join(gd, "objects")
    for d in os.listdir(objs):
        if d.startswith("tmp_obj_"):
            os.unlink(os.path.join(objs, d))
        if len(d) != 2:
            continue
        for n in os.listdir(os.path.join(objs, d)):
            if d + n not in keep:
                os.unlink(os.path.join(objs, d, n))
    for r in ("refs/ligand/out",):
        _git(["update-ref", "-d", r], gd=gd, check=False)


LOCK_SECONDS = 20         # how long to wait for another look at the same sandbox


class _Lock:
    """One snapshot/merge/discard at a time per sandbox (they share the shadow's objects). OSError if another one
    doesn't finish in LOCK_SECONDS."""

    def __init__(self, pl: dict):
        own = pl.get("shadow") or (pl.get("upper") and os.path.dirname(pl["upper"]))
        self.path = os.path.join(own, "ligand.lock") if own else None

    def __enter__(self):
        if self.path and os.path.isdir(os.path.dirname(self.path)):
            self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
            end = time.monotonic() + LOCK_SECONDS
            while True:
                try:
                    fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > end:
                        os.close(self.fd)
                        raise OSError(errno.EBUSY, "ligand is still reading this sandbox from an earlier request; "
                                                   "try again in a minute")
                    time.sleep(0.05)
        else:
            self.fd = None
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)   # releases the flock


def _snapshot(pl: dict, S: dict, base: str, left_out: dict | None = None) -> tuple[str, list]:
    """(tree, skipped) of the clone's files as they are now, on top of `base` (a canonical commit): regular files
    (content and executable bit), symlinks (their target), directories; untracked files ignored by the clone's
    .gitignore files are left out unless `base` tracks them (`git check-ignore --no-index` on the walked paths,
    run against a scratch dir holding only copies of those .gitignore files: ignore rules are data). Anything
    else (FIFOs, sockets, devices) is skipped and listed. Refused: a nested `.git` (nested_repo), names git treats
    as .git (bad_path), more than SNAP_MAX_FILES files or SNAP_MAX_BYTES bytes (too_big), a walk that takes
    longer than SNAP_MAX_SECONDS or files that change under it (unstable). Not one path in the clone is opened by
    git, and no object of the clone's is read. left_out collects what isn't in the tree: "ignored" names (a folder
    once, with a /), and "submodules" with files in them ({path: the commit the base has})."""
    left_out = {} if left_out is None else left_out
    left_out.update(ignored=[], submodules={})
    import time as _time
    gd, root = S["gd"], S["wt"]
    t0 = _time.time()
    _gc(gd, base)
    based = _tree_entries(gd, base)
    tracked = {p for p, v in based.items() if v[1] != "tree"}
    tracked_dirs = {p for p, v in based.items() if v[1] == "tree"}
    gitlinks = {p: v for p, v in based.items() if v[0] == "160000"}
    cache_path = os.path.join(gd, "ligand-stat.json")
    try:
        with open(cache_path) as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {"t": 0, "e": {}}
    new_cache = {}
    converted = _load(gd, "ligand-checkout.json", {})
    objdir = os.path.join(gd, "objects")
    entries, skipped = [], []   # entries: (mode, id, path)
    nfiles, nbytes = 0, 0
    try:
        rootfd = os.open(root, DIR_FLAGS)
    except OSError as e:
        raise WsError(f"can't open the sandbox {root}: {e.strerror}")
    try:
        with tempfile.TemporaryDirectory(prefix="ign-", dir=gd) as mirror:
            level = [""]
            while level:
                items = []   # (rel, kind, lstat)
                for drel in level:
                    if _time.time() - t0 > SNAP_MAX_SECONDS:
                        raise Refused("unstable", f"the snapshot took over {SNAP_MAX_SECONDS}s; refusing")
                    if drel.count("/") >= DEPTH_MAX:
                        raise Refused("bad_path", f"the sandbox has folders nested over {DEPTH_MAX} deep; ask the "
                                                  "agent to remove them")
                    dfd = _open_dir(rootfd, drel)
                    try:
                        with os.scandir(dfd) as it:
                            listing = [(e.name, e.stat(follow_symlinks=False)) for e in it]
                        for name, st in listing:
                            rel = f"{drel}/{name}" if drel else name
                            if not drel and name == ".git":
                                continue
                            if name == ".git":
                                raise Refused("nested_repo", f"the sandbox has a nested git repo at {rel}; ligand "
                                                             "won't snapshot it. Ask the agent to remove it.")
                            if _bad_name(name):
                                raise Refused("bad_path", f"the sandbox has a path git reserves ({rel}); ask the "
                                                          "agent to rename or remove it")
                            if len(items) + nfiles > 4 * SNAP_MAX_FILES:
                                raise Refused("too_big", f"the sandbox has over {4 * SNAP_MAX_FILES} entries to "
                                                         "look at; ask the agent to clean up (or ignore) them")
                            kind = ("dir" if stat.S_ISDIR(st.st_mode) else "file" if stat.S_ISREG(st.st_mode)
                                    else "link" if stat.S_ISLNK(st.st_mode) else "special")
                            if name == ".gitignore" and kind == "file":
                                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                                             dir_fd=dfd)
                                try:
                                    if stat.S_ISREG(os.fstat(fd).st_mode):
                                        data = os.read(fd, GITIGNORE_MAX)
                                        os.makedirs(os.path.join(mirror, drel), exist_ok=True)
                                        with open(os.path.join(mirror, drel, ".gitignore"), "wb") as f:
                                            f.write(data)
                                finally:
                                    os.close(fd)
                            items.append((rel, kind, st))
                    finally:
                        os.close(dfd)
                # "./": a name like `:(glob)x` is a name, not pathspec magic (check-ignore refuses
                # GIT_LITERAL_PATHSPECS, so it is off for this one command)
                ask = [f"./{r}/" if k == "dir" else f"./{r}" for r, k, _ in items
                       if r not in tracked and r not in tracked_dirs and r not in gitlinks]
                ignored = set()
                if ask:
                    r = _git(["-c", "core.excludesFile=/dev/null", "check-ignore", "--stdin", "-z", "--no-index"],
                             gd=gd, wt=mirror, input=b"\0".join(os.fsencode(p) for p in ask) + b"\0", check=False, raw=True,
                             env={"GIT_LITERAL_PATHSPECS": "0"})
                    if r.returncode not in (0, 1):
                        raise WsError(f"git check-ignore failed: {r.stderr.strip()[:300]}")
                    ignored = {os.fsdecode(p)[2:].rstrip("/") for p in r.stdout.split(b"\0") if p}
                level = []
                by_dir: dict = {}
                for rel, kind, st in items:
                    if rel in ignored:
                        left_out["ignored"].append(f"{rel}/" if kind == "dir" else rel)
                        continue
                    if rel in gitlinks:   # an uninitialised submodule: keep the base's entry, don't look inside
                        if kind == "dir":
                            entries.append((gitlinks[rel][0], gitlinks[rel][2], rel))
                            sfd = _open_dir(rootfd, rel)
                            try:
                                if os.listdir(sfd):
                                    left_out["submodules"][rel] = gitlinks[rel][2]
                            finally:
                                os.close(sfd)
                        continue
                    if kind == "dir":
                        level.append(rel)
                    elif kind == "special":
                        skipped.append(rel)
                    else:
                        by_dir.setdefault(rel.rpartition("/")[0], []).append((rel, kind, st))
                for drel, files in by_dir.items():
                    dfd = _open_dir(rootfd, drel)
                    try:
                        for rel, kind, st in files:
                            name = rel.rpartition("/")[2]
                            if kind == "link":
                                try:
                                    target = os.readlink(os.fsencode(name), dir_fd=dfd)
                                except OSError as e:
                                    raise Refused("unstable", f"{rel} changed during the snapshot ({e.strerror})")
                                entries.append(("120000", _write_blob(objdir, len(target), [target]), rel))
                                continue
                            key = [st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns, st.st_mode]
                            hit = cache["e"].get(rel)
                            mode = "100755" if st.st_mode & stat.S_IXUSR else "100644"
                            nfiles, nbytes = nfiles + 1, nbytes + st.st_size
                            if nfiles > SNAP_MAX_FILES or nbytes > SNAP_MAX_BYTES:
                                raise Refused("too_big", f"the sandbox's files are over the snapshot limit "
                                              f"({SNAP_MAX_FILES} files / {SNAP_MAX_BYTES} bytes; "
                                              "LIGAND_SNAPSHOT_MAX_FILES / _BYTES); ask the agent to clean up "
                                              "or ignore what shouldn't be merged")
                            if hit and hit[:5] == key and st.st_ctime_ns < cache["t"] - 2_000_000_000:
                                sha = hit[5]
                            else:
                                try:
                                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                                                 dir_fd=dfd)
                                except OSError as e:
                                    raise Refused("unstable", f"{rel} changed during the snapshot ({e.strerror})")
                                try:
                                    fst = os.fstat(fd)
                                    if not stat.S_ISREG(fst.st_mode):
                                        skipped.append(rel)
                                        continue
                                    mode = "100755" if fst.st_mode & stat.S_IXUSR else "100644"
                                    key = [fst.st_size, fst.st_mtime_ns, fst.st_ino, fst.st_ctime_ns, fst.st_mode]
                                    sha = _write_blob(objdir, fst.st_size, _read_chunks(fd, fst.st_size))
                                finally:
                                    os.close(fd)
                            new_cache[rel] = key + [sha]
                            if sha == converted.get(rel, [None])[0]:
                                sha = converted[rel][1]   # as it was checked out: the committed blob
                            entries.append((mode, sha, rel))
                    finally:
                        os.close(dfd)
    finally:
        os.close(rootfd)
    with tempfile.TemporaryDirectory(prefix="snap-", dir=gd) as td:
        env = {"GIT_INDEX_FILE": os.path.join(td, "index")}
        info = b"".join(f"{m} {sha}\t".encode() + os.fsencode(p) + b"\0" for m, sha, p in entries)
        _git(["update-index", "-z", "--index-info"], gd=gd, wt=td, env=env, input=info)
        tree = _out(["write-tree"], gd=gd, env=env)
    with open(cache_path + ".tmp", "w") as f:
        json.dump({"t": int(_time.time() * 1e9), "e": new_cache}, f)
    os.replace(cache_path + ".tmp", cache_path)
    _git(["update-ref", "refs/ligand/snapshot", tree], gd=gd)
    return tree, sorted(skipped)[:50]


def _fetch(pl: dict, S: dict, rev: str, ref: str) -> None:
    """Bring `rev` (and what it needs) into the canonical repo as `ref`, from the shadow (ligand's config, never
    the clone's), with every received object checked; refuse if what arrived isn't `rev`."""
    CN = _canon(pl)
    _git(["update-ref", "refs/ligand/out", rev], gd=S["gd"])
    _git(["fetch", "-q", "--no-tags", "--no-write-fetch-head", "--no-auto-gc", "--no-recurse-submodules",
          S["gd"], f"+refs/ligand/out:{ref}"], **CN,
         conf=["-c", "fetch.fsckObjects=true", "-c", "transfer.fsckObjects=true", "-c", "protocol.file.allow=always"],
         timeout=600)
    _git(["update-ref", "-d", "refs/ligand/out"], gd=S["gd"], check=False)
    got = _out(["rev-parse", "-q", "--verify", ref], **CN)
    if got != rev:
        _git(["update-ref", "-d", ref], **CN, check=False)
        raise WsError(f"fetched {got[:12]} instead of {rev[:12]}; nothing merged")


def _no_filters(CN: dict) -> list:
    """-c overrides that switch off every filter driver the canonical repo configures (and git-lfs), for a
    checkout of merged files: the files come from a sandbox, and filters are programs."""
    conf = ["-c", "filter.lfs.process=", "-c", "filter.lfs.smudge=", "-c", "filter.lfs.clean=",
            "-c", "filter.lfs.required=false"]
    r = _git(["config", "--get-regexp", r"^filter\."], **CN, check=False)
    for line in r.stdout.splitlines():
        key = line.split(" ", 1)[0]
        name = key[len("filter."):].rsplit(".", 1)[0]
        conf += ["-c", f"{key}=", "-c", f"filter.{name}.required=false"]
    return conf


def _squash(pl: dict, S: dict, st: dict, title: str, subjects: list, msg_head: str) -> str:
    """One new commit (in the shadow): the result tree, parent = the target tip. No agent commit in it."""
    handle = pl["branch"].split("/", 1)[1]
    def text(v):
        return re.sub(r"[\x00-\x1f\x7f\x80-\x9f]", " ", v or "").strip()[:200]
    title, clean = text(title), [text(v) for v in subjects]
    listing = "\n".join(f"- {s}" for s in clean[:SUBJECTS_MAX])
    if len(clean) > SUBJECTS_MAX:
        listing += f"\n- ... and {len(clean) - SUBJECTS_MAX} more"
    msg = (f"{msg_head} {handle}" + (f" ({title})" if title else "")
           + "\n\nSquashed by ligand from the sandbox's files (reviewed as one diff)."
           + (f"\n\nThe agent's commits:\n{listing}" if listing else "")
           + f"\n\nLigand-Session: {pl.get('session', '')}")
    env, conf = _identity(_canon(pl)["wt"], handle)
    return _out(["commit-tree", st["result_tree"], "-p", st["target_rev"], "-m", msg], gd=S["gd"], env=env,
                conf=conf)


def _numstat(gd: str, a: str, b: str) -> list[dict]:
    st = {}
    names = _git(["diff", *NO_DRIVERS, "--name-status", "--no-renames", "-z", a, b], gd=gd).stdout.split("\0")
    for code, p in zip(names[0::2], names[1::2]):
        st[p] = {"A": "added", "D": "deleted", "T": "modified"}.get(code[:1], "modified")
    out = []
    for line in _git(["diff", *NO_DRIVERS, "--numstat", "--no-renames", "-z", a, b], gd=gd).stdout.split("\0"):
        if not line:
            continue
        ins, dels, p = line.split("\t", 2)
        binary = ins == "-"
        out.append({"path": p, "status": st.get(p, "modified"), "insertions": 0 if binary else int(ins),
                    "deletions": 0 if binary else int(dels), "binary": binary})
    return out


def _diff_pair(st: dict) -> tuple[str, str] | None:
    """What a review shows: target tip -> the tree a squash merge would commit (or, on conflict, base -> the
    sandbox's files)."""
    if st.get("result_tree"):
        return st["target_rev"], st["result_tree"]
    if st.get("base_tree") and st.get("tree"):
        return st["base_tree"], st["tree"]
    return None


def _diff_text(gd: str, pair: tuple[str, str] | None) -> str:
    if not pair:
        return ""
    argv, env = _git_cmd(["diff", "--no-renames", "--no-color", *NO_DRIVERS, *pair], gd)
    p = subprocess.Popen(argv, cwd="/", env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL)
    timer = threading.Timer(GIT_TIMEOUT, p.kill)
    timer.start()
    try:
        limit = 4 * (DIFF_MAX + 1)   # bytes: enough to tell that it is over DIFF_MAX characters; never all of it
        out = p.stdout.read(limit)
        full = len(out) == limit
        if full:
            p.kill()
        p.stdout.close()
        if p.wait() and not full:
            raise WsError("git diff failed or timed out")
    finally:
        timer.cancel()
        p.kill()
    return out.decode(errors="replace")


def _dirty(pl: dict, S: dict, facts: dict, tree: str) -> int:
    """Files in the clone that differ from its HEAD commit (HEAD's tree listed by the agent's git, in the sandbox)."""
    if not facts["head_tree"] or facts["head_tree"] == tree:
        return 0
    def entries(text):
        return {e.split("\t", 1)[1]: e.split("\t", 1)[0] for e in text.split("\0") if "\t" in e}
    theirs = entries(_probe(pl, ["ls-tree", "-r", "-z", "--full-tree", "HEAD"]) or "")
    ours = entries(_git(["ls-tree", "-r", "-z", "--full-tree", tree], gd=S["gd"]).stdout)
    return len([p for p in set(theirs) | set(ours) if theirs.get(p) != ours.get(p)])


def _gitdir_like(has) -> bool:
    """A folder git takes for a repo without any `.git` (has(name): it is there)."""
    return has("HEAD") and (has("commondir") or (has("objects") and has("refs")))


def _refuse_new_bare(L: _Root, old: dict, new: dict) -> None:
    """Refuse a result tree that makes a folder of the canonical checkout into a bare repo: its config would run
    commands for whoever uses git in there. One already laid out so in `old` (a test fixture, say) is fine. What
    is on disk there counts too: the missing part may be an ignored or empty folder."""
    seen = {""}   # the top has the checkout's own .git, which git finds first
    for p, v in new.items():
        if old.get(p) == v:
            continue
        while "/" in p:
            p = p.rpartition("/")[0]
            if p in seen:
                break
            seen.add(p)
            if not _gitdir_like(lambda n: f"{p}/{n}" in old) and \
                    _gitdir_like(lambda n: f"{p}/{n}" in new or L.lstat(f"{p}/{n}") is not None):
                raise Refused("nested_repo", f"the sandbox made a bare git repo at {p} (HEAD, objects, refs); its "
                              "config and hooks could run commands in the real folder, so ligand won't merge it. "
                              "Ask the agent to remove it.")


def _would_overwrite(L: _Root, old: dict, new: dict) -> list[str]:
    """Files in the canonical checkout that aren't in its HEAD commit (untracked, ignored ones too) and that
    checking out `new` over `old` would replace or delete. git sees an ignored file as expendable; nobody else does.
    Changed tracked files are the canonical_dirty check's."""
    out = set()
    for p, v in new.items():
        was = old.get(p)
        if v[1] == "tree" or was == v or (was and was[1] == "blob"):
            continue
        try:
            parts = p.split("/")
            for i in range(1, len(parts)):
                q = "/".join(parts[:i])
                if q in old and old[q][1] == "blob":
                    break   # a tracked file becomes a folder
                st = L.lstat(q)
                if st is None or not stat.S_ISDIR(st.st_mode):
                    if st is not None:
                        out.add(q)
                    break
            else:
                st = L.lstat(p)
                if st is not None and stat.S_ISDIR(st.st_mode):
                    out.update(f for f in L.files(p) if f not in old)
                elif st is not None:
                    out.add(p)
        except OSError:
            out.add(p)   # can't tell: don't
    return sorted(out)


IN_PROGRESS = (("rebase-merge", "rebase"), ("rebase-apply", "rebase"), ("MERGE_HEAD", "merge"),
               ("CHERRY_PICK_HEAD", "cherry-pick"), ("REVERT_HEAD", "revert"), ("BISECT_LOG", "bisect"))
NAMES_MAX = 20            # names listed per kind in lost_on_discard
SUBMODULES_MAX = 20       # submodules looked into (two git calls in the sandbox each)
LOST_SECONDS = 10         # for all of _lost's git calls together


def _unfinished(clone: str) -> str | None:
    """What the agent's git is in the middle of ("rebase", "merge", ...): the files are then half of something. Only
    the names of git's own marker files are looked at."""
    with _Root(clone) as R:
        return next((what for name, what in IN_PROGRESS if R.lstat(f".git/{name}") is not None), None)


COMMITS_MAX = 500         # of the agent's commits that aren't in its HEAD, looked at
# reflog messages that replace what HEAD was before: the old version of an amended commit, or of a rebased branch
REPLACES = re.compile(r"commit \(amend\)|(?:rebase|pull)\b[^:]*\((?:start|pick|reword|edit|squash|fixup|continue|exec|reset|"
                      r"merge|label|abort)\)")


def _left_behind(pl: dict, ask, S: dict | None, tree: str | None, stashes: set) -> tuple[list, list]:
    """(commits, replaced): the agent's commits that HEAD doesn't have, so that no snapshot has either; by any ref (other
    branches, tags) or only the reflog (left on a detached HEAD, reset away). ["<id> <subject>", ...], newest first.
    Not counted: commits of the canonical repo, and those whose content is kept anyway: for each line of such commits, the
    files as it left them are compared with the snapshot, with what HEAD's history had, and with what was merged.
    replaced: older versions, by the reflog, of commits that the agent amended or rebased, where that content isn't
    found (an amend that edits the same file again looks like that). Not certain enough to call it unmerged work, and
    too common to ask about each time; it is said, not asked."""
    out = ask(["log", "--topo-order", "-c", "--raw", "--no-abbrev", "--no-renames", "--ignore-missing", "-z",
               "--format=%x01%H %P%x02%s", "-n", str(COMMITS_MAX + 1), "--exclude=refs/stash", "--all", "--reflog", "--not",
               "HEAD", "--remotes", pl["base_rev"]])
    if out is None:
        return ["(couldn't be listed)"], []
    commits: dict[str, dict] = {}
    for part in out.split("\x01")[1:]:
        head, _, rest = part.partition("\0")
        ids, _, subject = head.partition("\x02")
        ids, rest = ids.split(), [x for x in rest.split("\0") if x.strip()]
        files = {}
        for meta, path in zip(rest[::2], rest[1::2]):   # ":<mode> <mode> <id> <id> M", one more of each per parent
            f = meta.split()
            n = meta.strip().count(":") if meta.strip().startswith(":") else 0
            if not n or len(f) != 2 * n + 3:
                return ["(couldn't be read)"], []
            files[path] = (f[n], f[2 * n + 1])
        if not ids or not _sha(ids[0]):
            return ["(couldn't be read)"], []
        if ids[0] not in stashes:
            commits[ids[0]] = {"parents": ids[1:], "files": files,
                               "name": f"{ids[0][:7]} " + re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", subject)[:190]}
    if not commits:
        return [], []
    if S:   # one the canonical repo has (a fetched tag, an upstream branch that moved) is nobody's loss
        known = _git(["cat-file", "--batch-check=%(objectname)"], gd=S["gd"], input="\n".join(commits).encode() + b"\n",
                     check=False).stdout.split("\n")
        for c in known:
            commits.pop(c.strip(), None)
    if len(commits) > COMMITS_MAX:
        return [c["name"] for c in commits.values()], []
    now_ = _tree_entries(S["gd"], tree) if S and tree else {}
    kept = {p: {v[0::2]} for p, v in now_.items()}
    more = False

    def gone(path, mode, oid):
        return path in now_ and ("000000", "") not in kept[path] if mode == "000000" else \
            (mode, oid) not in kept.get(path, ())

    def look_further():
        """The other places content is kept in: HEAD's own history, and what was merged."""
        for part in (ask(["log", "-c", "--raw", "--no-abbrev", "--no-renames", "-z", "--format=%x01", "-n", "2000", "HEAD",
                          "--not", pl["base_rev"]]) or "").split("\x01"):
            toks = [x for x in part.split("\0") if x.strip()]
            for meta, path in zip(toks[::2], toks[1::2]):
                f, n = meta.split(), meta.count(":")
                if n and len(f) == 2 * n + 3:
                    kept.setdefault(path, set()).add((f[n], "" if f[n] == "000000" else f[2 * n + 1]))
        for rec in _load(S["gd"], "ligand-merged.json", []) if S else []:
            for p, v in _tree_entries(S["gd"], rec["tree"]).items():
                kept.setdefault(p, set()).add(v[0::2])
    lines = []
    for top in commits.keys() - {p for c in commits.values() for p in c["parents"]}:   # each line's newest commit
        mine, todo, files = set(), [top], {}
        while todo:
            c = todo.pop()
            if c in commits and c not in mine:
                mine.add(c)
                todo += commits[c]["parents"]
        for c in commits:   # newest first: how the line left each file
            if c in mine:
                for p, v in commits[c]["files"].items():
                    files.setdefault(p, v)
        if any(gone(p, *v) for p, v in files.items()):
            if not more:
                more = True
                look_further()
            if any(gone(p, *v) for p, v in files.items()):
                lines.append((top, mine))
    if not lines:
        return [], []
    named = {x for ln in (ask(["for-each-ref", "--format=%(refname) %(objectname) %(*objectname)"]) or "").split("\n")
             if not ln.startswith(("refs/remotes/", "refs/stash ")) for x in ln.split()[1:]}
    log = [ln.partition(" ") for ln in (ask(["log", "-g", "-n", "5000", "--format=%H %gs", "HEAD"]) or "").split("\n") if ln]
    old = {log[i + 1][0] for i in range(len(log) - 1) if REPLACES.match(log[i][2])}
    lost = {c for top, mine in lines if top in named or top not in old for c in mine}
    was = {c for _, mine in lines for c in mine} - lost
    return [commits[c]["name"] for c in commits if c in lost], [commits[c]["name"] for c in commits if c in was]


def _lost(pl: dict, left_out: dict, S: dict | None = None, tree: str | None = None) -> dict:
    """What neither a merge nor a discard keeps: {"ignored" | "submodules" | "stashes": {"count", "names"}}, and, if there
    are any, "commits" and "replaced" (_left_behind; S, tree: the shadow and the snapshot in it). A folder
    counts once. Submodules: those with commits or edits of their own, and those that couldn't be checked (over
    SUBMODULES_MAX or LOST_SECONDS, or their git fails), which are also listed in "unknown"."""
    end = time.monotonic() + LOST_SECONDS

    def ask(args):
        left = end - time.monotonic()
        return _probe(pl, args, timeout=left) if left > 0 else None
    stashes, stash_ids = [], set()
    with _Root(pl["root"]) as R:
        has = R.lstat(".git/refs/stash") is not None or R.lstat(".git/logs/refs/stash") is not None
    if has:
        out = ask(["stash", "list", "--format=%H %P%x09%gs"])
        for ln in (out or "").split("\n"):
            if ln:
                ids, _, name = ln.partition("\t")
                ids = ids.split()
                stashes.append(name[:200])
                stash_ids.update(ids[:1] + ids[2:])   # itself, its index, its untracked files; not what it was made on
        if out is None:
            stashes = ["(couldn't be listed)"]
    subs, unknown = [], []
    for i, (p, oid) in enumerate(sorted(left_out["submodules"].items())):
        head = ask(["-C", p, "rev-parse", "HEAD"]) if i < SUBMODULES_MAX else None
        edits = ask(["-C", p, "status", "--porcelain"]) if head is not None and _sha(head) == oid else ""
        if head is None or edits is None:
            unknown.append(p)
        if head is None or _sha(head) != oid or edits != "":
            subs.append(p)
    lost = {k: {"count": len(v), "names": v[:NAMES_MAX]} for k, v in (
        ("ignored", sorted(left_out["ignored"])), ("submodules", subs), ("stashes", stashes))}
    lost["submodules"]["unknown"] = unknown[:NAMES_MAX]
    for k, v in zip(("commits", "replaced"), _left_behind(pl, ask, S, tree, stash_ids)):
        if v:
            lost[k] = {"count": len(v), "names": v[:NAMES_MAX]}
    return lost


def _worktree_status(pl: dict) -> dict:
    S = _shadow(pl)
    gd, branch = S["gd"], pl["branch"]
    CN = _canon(pl)
    tgt_branch = _git(["symbolic-ref", "--short", "-q", "HEAD"], **CN, check=False).stdout.strip() or None
    tgt = _out(["rev-parse", "HEAD"], **CN)
    facts = _clone_facts(pl, S, tgt)
    base, since = facts["base"], facts["from"]
    st = {"state": "active", "workspace": "worktree", "branch": branch, "base_rev": base, "target_branch": tgt_branch,
          "target_rev": tgt, "head_rev": facts["head"], "ahead": len(facts["subjects"]), "behind": 0,
          "dirty_files": 0, "files": 0, "insertions": 0, "deletions": 0, "pending": False, "mergeable": False,
          "merge_blocker": None, "merge_blocker_code": None, "conflicts": [], "tree": None, "result_tree": None,
          "fingerprint": None, "would_overwrite": [], "base_tree": since, "in_progress": _unfinished(pl["root"]),
          "lost_on_discard": None, "note": facts["note"]}
    if base is None:
        return {**st, "pending": True, "merge_blocker_code": "unrelated",
                "merge_blocker": f"the sandbox shares no history with {tgt_branch or 'the canonical checkout'}"}
    try:
        left_out: dict = {}
        tree, skipped = _snapshot(pl, S, since, left_out)
    except Refused as e:
        return {**st, "pending": True, "merge_blocker_code": e.code, "merge_blocker": str(e)}
    refused, st = st, {**st, "skipped_files": skipped, "lost_on_discard": _lost(pl, left_out, S, tree)}
    st.update(tree=tree, behind=int(_out(["rev-list", "--count", f"{base}..{tgt}"], gd=gd)),
              dirty_files=_dirty(pl, S, facts, tree))
    if tgt == since:
        result, conflicts, mt_err = tree, [], None
    else:   # 3-way in the shadow's object store only: nothing checked out changes
        r = _git(["merge-tree", "--write-tree", "--name-only", "--no-messages", f"--merge-base={since}", tgt, tree],
                 gd=gd, check=False)
        result = _sha(r.stdout.split("\n", 1)[0]) if r.returncode == 0 else None
        conflicts = [ln for ln in r.stdout.split("\n")[1:] if ln][:200] if r.returncode == 1 else []
        mt_err = None if r.returncode in (0, 1) else r.stderr.strip()[:300]
    st["result_tree"] = result
    with _Root(os.path.realpath(pl["repo"])) as L:
        old, new = _tree_entries(gd, tgt if result else since), _tree_entries(gd, result or tree)
        try:
            _refuse_new_bare(L, old, new)
        except Refused as e:
            return {**refused, "pending": True, "merge_blocker_code": e.code, "merge_blocker": str(e)}
        over = _would_overwrite(L, old, new) if result else []
    st["would_overwrite"] = over[:200]
    pending = result != _out(["rev-parse", f"{tgt}^{{tree}}"], gd=gd) if result else True
    files = _numstat(gd, *_diff_pair(st)) if pending else []
    blocker, code = None, None
    if st["in_progress"]:
        what = st["in_progress"]
        code, blocker = "in_progress", (f"the agent's git is in the middle of a {what}, so its files may be half done; ask "
                                        f"the agent to finish it or to undo it (`git {what} "
                                        f"{'reset' if what == 'bisect' else '--abort'}`)")
    elif not tgt_branch:
        code, blocker = "detached", "the canonical checkout isn't on a branch (detached HEAD)"
    elif _git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], **CN, check=False).returncode == 0:
        code, blocker = "canonical_dirty", "the canonical checkout has a merge in progress"
    elif _out(["status", "--porcelain", "--untracked-files=no"], **CN):
        code, blocker = "canonical_dirty", "the canonical checkout has uncommitted changes"
    elif over:
        code = "would_overwrite"
        blocker = "the merge would replace or delete files in the canonical checkout that aren't in git (untracked or " \
                  "ignored): " + ", ".join(over[:10]) + (f" and {len(over) - 10} more" if len(over) > 10 else "") + \
                  "; move them away, or ask the agent not to touch those paths"
    elif conflicts:
        code = "conflict"
        blocker = f"conflicts with {tgt_branch}: " + ", ".join(conflicts[:10]) + \
                  (f" and {len(conflicts) - 10} more" if len(conflicts) > 10 else "") + \
                  f" (ask the agent to `git fetch origin` and rebase onto origin/{tgt_branch})"
    elif mt_err is not None:
        code, blocker = "unknown", f"git merge-tree failed: {mt_err}"
    return {**st, **_via(gd, tgt, facts["fork"], pending, tree),
            "files": len(files), "insertions": sum(f["insertions"] for f in files),
            "deletions": sum(f["deletions"] for f in files), "pending": pending, "conflicts": conflicts,
            "mergeable": pending and blocker is None, "merge_blocker": blocker, "merge_blocker_code": code,
            # what a review saw: the sandbox's files, where they were measured from, and the exact tree a merge
            # would commit on top of exactly this target tip, on this branch
            "fingerprint": hashlib.sha1(f"{since}:{tree}:{tgt}:{result}:{tgt_branch}".encode()).hexdigest()}


# ---- sessions that work together --------------------------------------------------------------------------
# peers: [{"handle", "placement"}], the other sandboxes of the same project that this one works with (the server says
# which). They pass commits to each other, so one merge can bring in the work of several.
VIA_SECONDS = 60          # for looking at all the peers after a merge
VIA_DIFFERS_MAX = 200


def _own_commits(pl: dict, head: str | None, tgt: str | None) -> set[str]:
    """The commits in `head`'s history here that aren't the target branch's, and didn't go into it with an earlier merge
    of this sandbox (a squash: git itself doesn't know)."""
    if not head or not tgt:
        return set()
    gd = _shadow(pl)["gd"]
    merged = [x["head"] for x in _load(gd, "ligand-merged.json", []) if x["head"] and _in_canon(gd, x["rev"], tgt)]
    # --ignore-missing: a merged head that the agent's git has cleaned away since
    return set((_probe(pl, ["rev-list", "--ignore-missing", "-n", "10000", head, "--not", tgt, *merged]) or "").split())


def _holds(pl: dict, peers: list, head: str | None, tgt: str | None) -> list[str]:
    """Handles of the peers whose newest commit is among _own_commits. It says whose commits are in it, not that their
    work still is."""
    mine = _own_commits(pl, head, tgt)
    out = []
    for p in peers if mine else []:
        with contextlib.suppress(WsError, OSError):   # a peer that is gone
            if (_probe(p["placement"], ["rev-parse", "HEAD"]) or "").strip() in mine:
                out.append(p["handle"])
    return out


def _trial(gd: str, base: str, tgt: str, tree: str) -> tuple[str | None, list]:
    """(tree, conflicting paths) of merging `tree` into tgt; on a conflict it is the tree with the conflicts in it."""
    r = _git(["merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", f"--merge-base={base}", tgt, tree],
             gd=gd, check=False)
    if r.returncode not in (0, 1):
        return None, []
    oid, *names = r.stdout.split("\0")
    return _sha(oid), [n for n in names if n]


def _went_in(peer: dict, via: str, before: str, rev: str, commits: set) -> dict | None:
    """After the merge `rev` (on top of `before`) of the session `via`: did this peer's work go in with it? History
    doesn't prove it (`merge -s ours`, a file deleted after merging), so its files, from ligand's own snapshot, are
    merged into the result once more. Nothing changes: all of it is in, and that is recorded like a merge of its own.
    Else, if its newest commit is among the merge's (commits), what differs is noted for the human and the work stays pending:
    no record, because a discard counts recorded files as kept. {"handle", "session", "differs"} or None (nothing to say).
    The target may have moved on since `rev`, by a merge of the peer's own even: what a newer merge says stands."""
    pl = peer["placement"]
    with _Lock(pl):
        if _unfinished(pl["root"]):
            return None
        S = _shadow(pl)
        gd = S["gd"]
        now_ = _out(["rev-parse", "HEAD"], **_canon(pl))
        part = _load(gd, VIA_FILE, None)

        def overtaken(rec):
            return _in_canon(gd, rec["rev"], now_) and _in_canon(gd, rev, rec["rev"])
        if any(overtaken(x) for x in [*_load(gd, "ligand-merged.json", []), *([part] if part else [])]):
            return None
        facts = _clone_facts(pl, S, rev)
        since = facts["from"]
        if since is None:
            return None
        tree, _ = _snapshot(pl, S, since)

        def files(x):
            return _out(["rev-parse", f"{x}^{{tree}}"], gd=gd)
        if _trial(gd, since, before, tree) == (files(before), []):
            return None   # nothing of its own (an untouched sandbox), or nothing that wasn't there before this merge
        got, conflicts = _trial(gd, since, rev, tree)
        if got is None:
            return None
        if got == files(rev) and not conflicts:
            _add_merged(gd, {"rev": rev, "tree": tree, "head": facts["head"], "fork": facts["fork"], "via": via})
            return {"handle": peer["handle"], "session": peer.get("session"), "differs": []}
        if facts["head"] not in commits:
            return None
        names = _git(["diff-tree", "-r", "--name-only", "--no-renames", "-z", rev, got], gd=gd).stdout.split("\0")
        differs = sorted({*conflicts, *(n for n in names if n)})[:VIA_DIFFERS_MAX]
        with open(os.path.join(gd, VIA_FILE + ".tmp"), "w") as f:
            json.dump({"rev": rev, "via": via, "tree": tree, "differs": differs}, f)
        os.replace(os.path.join(gd, VIA_FILE + ".tmp"), os.path.join(gd, VIA_FILE))
        return {"handle": peer["handle"], "session": peer.get("session"), "differs": differs}


# ---- overlay: every path from a root fd ---------------------------------------------------------------------
# The upper dir is the sandbox's to shape, and a merge writes into the human's real folder. So nothing here uses a
# path below either root: each component is opened with O_NOFOLLOW relative to the one above, and files are read,
# created, renamed and deleted relative to their parent's fd. A symlinked (or swapped) parent is never followed.
PATH_FLAGS = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
DEPTH_MAX = 256           # folders deep
GONE = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)   # missing, or not reachable without following a symlink


class _Root:
    """A folder tree reached only through its own fd. `path` was symlink-free when it was recorded."""

    def __init__(self, path: str):
        self.path = path
        parts = [p for p in os.path.abspath(path).split("/") if p]
        fd = os.open("/", PATH_FLAGS if parts else DIR_FLAGS)
        try:
            for i, part in enumerate(parts):
                nfd = os.open(part, DIR_FLAGS if i == len(parts) - 1 else PATH_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = nfd
        except OSError as e:
            os.close(fd)
            raise WsError(f"can't open {path} without following symlinks ({e.strerror})")
        self.fd = fd

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        os.close(self.fd)

    def dir(self, rel: str) -> int:
        """An fd of the folder `rel` (the caller closes it); OSError in GONE if it isn't a real folder."""
        fd = os.dup(self.fd)
        try:
            for part in rel.split("/") if rel else []:
                nfd = os.open(part, DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = nfd
        except OSError:
            os.close(fd)
            raise
        return fd

    @contextlib.contextmanager
    def at(self, rel: str):
        """(parent folder's fd, name) of `rel`."""
        parent, _, name = rel.rpartition("/")
        fd = self.dir(parent)
        try:
            yield fd, name
        finally:
            os.close(fd)

    def lstat(self, rel: str) -> os.stat_result | None:
        try:
            with self.at(rel) as (d, n):
                return os.stat(n, dir_fd=d, follow_symlinks=False)
        except OSError as e:
            if e.errno in GONE:
                return None
            raise

    def where(self, rel: str) -> str:
        """The path of rel's folder, for messages only."""
        return os.path.join(self.path, os.path.dirname(rel)).rstrip("/")

    def is_dir(self, rel: str) -> bool:
        st = self.lstat(rel) if rel else os.fstat(self.fd)
        return st is not None and stat.S_ISDIR(st.st_mode)

    def readlink(self, rel: str) -> str:
        with self.at(rel) as (d, n):
            return os.readlink(n, dir_fd=d)

    def open(self, rel: str):
        """A regular file, opened for reading."""
        with self.at(rel) as (d, n):
            fd = os.open(n, FILE_FLAGS, dir_fd=d)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise OSError(errno.EINVAL, "not a regular file any more")
        return os.fdopen(fd, "rb")

    def sha(self, rel: str) -> tuple[str, os.stat_result]:
        h = hashlib.sha256()
        with self.open(rel) as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
            return h.hexdigest(), os.fstat(f.fileno())

    def list(self, rel: str) -> list[tuple[str, os.stat_result]]:
        fd = self.dir(rel)
        try:
            return [(n, os.stat(n, dir_fd=fd, follow_symlinks=False)) for n in sorted(os.listdir(fd))]
        finally:
            os.close(fd)

    def tree(self, rel: str) -> tuple[list[str], list[str]]:
        """(everything below folder `rel` that isn't a folder, the folders, parents first, `rel` included); symlinks
        are never followed."""
        out, dirs, todo = [], [], [rel]
        while todo:
            d = todo.pop()
            dirs.append(d)
            for n, st in self.list(d):
                p = f"{d}/{n}" if d else n
                (todo if stat.S_ISDIR(st.st_mode) else out).append(p)
        return sorted(out), dirs

    def files(self, rel: str) -> list[str]:
        return self.tree(rel)[0]


def _rm_at(dirfd: int, name: str, force: bool = False, depth: int = 0) -> None:
    """Delete dirfd/name, recursively, without following a symlink anywhere. force: also enter folders made
    unreadable (overlayfs leaves work/work with mode 000)."""
    if depth > DEPTH_MAX:
        raise OSError(errno.ENAMETOOLONG, f"folders nested over {DEPTH_MAX} deep")
    try:
        os.unlink(name, dir_fd=dirfd)
        return
    except FileNotFoundError:
        return
    except (IsADirectoryError, PermissionError):
        if not stat.S_ISDIR(os.stat(name, dir_fd=dirfd, follow_symlinks=False).st_mode):
            raise
    if force:
        pfd = os.open(name, PATH_FLAGS, dir_fd=dirfd)
        try:
            os.chmod(f"/proc/self/fd/{pfd}", 0o700)   # exactly the folder that fd is
        finally:
            os.close(pfd)
    fd = os.open(name, DIR_FLAGS, dir_fd=dirfd)
    try:
        for n in os.listdir(fd):
            _rm_at(fd, n, force, depth + 1)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=dirfd)


def _empty(path: str) -> None:
    with _Root(path) as R:
        for n in os.listdir(R.fd):
            _rm_at(R.fd, n, force=True)


# ---- overlay base record (conflict check) ------------------------------------------------------------------
def _state_at(d: int, n: str) -> list | None:
    """[size, mtime_ns, sha256 | link target] of the file or symlink n in folder d; None if missing or a folder."""
    try:
        st = os.stat(n, dir_fd=d, follow_symlinks=False)
        if stat.S_ISDIR(st.st_mode):
            return None
        if stat.S_ISLNK(st.st_mode):
            return [0, 0, "link:" + os.readlink(n, dir_fd=d)]
        if not stat.S_ISREG(st.st_mode):
            return [0, 0, f"special:{stat.S_IFMT(st.st_mode):o}"]
        h, fd = hashlib.sha256(), os.open(n, FILE_FLAGS, dir_fd=d)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
        st = os.fstat(fd)
    return [st.st_size, st.st_mtime_ns, h.hexdigest()]


def _fstate(R: _Root, rel: str) -> list | None:
    """_state_at by path; None too if it's behind a symlinked folder."""
    try:
        with R.at(rel) as (d, n):
            return _state_at(d, n)
    except OSError as e:
        if e.errno in GONE:
            return None
        raise


def _same(a: list | None, b: list | None) -> bool:
    """The same content (the time of change doesn't matter, and proves nothing)."""
    return a is b if a is None or b is None else (a[0], a[2]) == (b[0], b[2])


OVERLAY_MAX_FILES = int(os.environ.get("LIGAND_OVERLAY_MAX_FILES", "100000"))     # in a folder to overlay: entries
OVERLAY_MAX_BYTES = int(os.environ.get("LIGAND_OVERLAY_MAX_BYTES", str(5 << 30)))   # their total size
OVERLAY_MAX_SECONDS = 120                                                           # and the time to read them all


def _manifest(src: str) -> dict:
    """{rel path: [size, mtime_ns, sha]} of every file and symlink under the real folder (symlinks not followed).
    WsError if it's too big: every file is read once, and a wrong pick (a whole home folder) must not read on and on."""
    end, out, files, count, size = time.monotonic() + OVERLAY_MAX_SECONDS, {}, [], 0, 0

    def check():
        what = (f"over {OVERLAY_MAX_FILES} files and folders" if count > OVERLAY_MAX_FILES else
                f"over {OVERLAY_MAX_BYTES / (1 << 30):.1f} GiB of files" if size > OVERLAY_MAX_BYTES else
                f"too much to read in {OVERLAY_MAX_SECONDS} s" if time.monotonic() > end else None)
        if what:
            raise WsError(f"{src} has {what}; a sandbox of a folder outside git reads all of it once. Pick a narrower "
                          "folder, or put it in git (LIGAND_OVERLAY_MAX_FILES / _BYTES raise the limits)")
    with _Root(src) as L:
        todo = [""]
        while todo:   # names and sizes first: too much is refused before anything is read
            d = todo.pop()
            try:
                listing = L.list(d)
            except PermissionError:
                continue
            count += len(listing)
            for n, st in listing:
                p = f"{d}/{n}" if d else n
                if stat.S_ISDIR(st.st_mode):
                    todo.append(p)
                else:
                    files.append(p)
                    size += st.st_size if stat.S_ISREG(st.st_mode) else 0
            check()
        for p in files:
            check()
            st = _fstate(L, p)
            if st is not None:
                out[p] = st
    return out


def _manifest_path(pl: dict) -> str:
    return os.path.join(os.path.dirname(pl["upper"]), "base.json")


def _write_manifest(ov: str, m: dict) -> None:
    tmp = os.path.join(ov, "base.json.tmp")
    with open(tmp, "w") as f:
        json.dump(m, f)
    os.replace(tmp, os.path.join(ov, "base.json"))


def _read_manifest(pl: dict) -> dict:
    try:
        with open(_manifest_path(pl)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}   # no record: every touched file that exists now counts as changed (fail closed)


def _overlay_conflicts(pl: dict, L: _Root, files: list[dict]) -> tuple[list[str], dict]:
    """(touched paths whose real-folder version isn't the one recorded when the overlay was made, {path: what is there
    now}). Every one of them is read: a size and a time can stay the same over an edit."""
    base, out, seen = _read_manifest(pl), [], {}
    for f in files:
        rel = f["path"]
        then, seen[rel] = base.get(rel), _fstate(L, rel)
        # "replaced": a file or link was there that the record may not know (e.g. a folder turned symlink)
        if (f.pop("replaced", False) and then is None) or not _same(then, seen[rel]):
            out.append(rel)
    return out, seen


# ---- overlay internals ----------------------------------------------------------------------------------
def _xattr(f, name: str) -> bytes | None:
    try:
        return os.getxattr(f, name)
    except OSError:
        return None


def _whiteout(fd, st: os.stat_result) -> bool:
    """Kernel overlay whiteout (0/0 char device, or an xattr-marked empty file on newer kernels). Nothing else
    means "deleted": `.wh.<name>` files (another overlay's convention) are ordinary files an agent can make."""
    if stat.S_ISCHR(st.st_mode) and st.st_rdev == 0:
        return True
    return stat.S_ISREG(st.st_mode) and st.st_size == 0 and any(
        _xattr(fd, f"{ns}.overlay.whiteout") is not None for ns in ("user", "trusted"))


def _opaque(fd) -> bool:
    return any(_xattr(fd, f"{ns}.overlay.opaque") == b"y" for ns in ("user", "trusted"))


def _overlay_plan(U: _Root, L: _Root) -> tuple[list[tuple], list[dict], list[str]]:
    """What applying the upper dir to the real folder does: ops in order, (op, rel path, detail), with op "rm" (a
    folder: [the files below it, the folders, deepest first]) |
    "dir" (a new folder: [mode, replaces a file or link]) | "file" ([sha256, mode]) | "link" (target); the per-file change list [{path, status}];
    and the special files skipped. Only names listed from an fd make paths, so none can leave the folder."""
    ops: list[tuple] = []
    files: list[dict] = []
    skipped: list[str] = []
    count = size = 0
    t0 = time.time()

    def deleted(rel):
        st = L.lstat(rel)
        if st is not None and stat.S_ISDIR(st.st_mode):
            below, dirs = L.tree(rel)
            ops.append(("rm", rel, [below, dirs[::-1]]))
            files.extend({"path": f, "status": "deleted"} for f in below or [rel])
        elif st is not None:
            ops.append(("rm", rel, None))
            files.append({"path": rel, "status": "deleted"})

    todo = [("", False)]
    while todo:
        rel, hidden = todo.pop()
        if rel.count("/") >= DEPTH_MAX:
            raise Refused("bad_path", f"the sandbox has folders nested over {DEPTH_MAX} deep; ask the agent to "
                                      "remove them")
        try:
            ufd = U.dir(rel)
        except OSError as e:
            raise Refused("unstable", f"can't read the sandbox's {rel or 'files'} ({e.strerror}); try again when "
                                      "the agent is idle")
        try:
            # overlayfs marks only the topmost replaced folder: everything below it hides the real one's too
            opaque, present = hidden or (bool(rel) and _opaque(ufd)), set()
            for n in sorted(os.listdir(ufd)):
                r = f"{rel}/{n}" if rel else n
                count += 1
                if time.time() - t0 > SNAP_MAX_SECONDS:
                    raise Refused("unstable", f"reading the sandbox took over {SNAP_MAX_SECONDS}s; refusing")
                try:
                    st = os.stat(n, dir_fd=ufd, follow_symlinks=False)
                    present.add(n)
                    if stat.S_ISREG(st.st_mode):
                        size += st.st_size
                    if count > SNAP_MAX_FILES or size > SNAP_MAX_BYTES:
                        raise Refused("too_big", f"the sandbox's changes are over the limit ({SNAP_MAX_FILES} files "
                                      f"/ {SNAP_MAX_BYTES} bytes; LIGAND_SNAPSHOT_MAX_FILES / _BYTES); ask the "
                                      "agent to clean up")
                    lst = L.lstat(r)
                    if stat.S_ISDIR(st.st_mode):
                        ldir = lst is not None and stat.S_ISDIR(lst.st_mode)
                        if lst is not None and not ldir:
                            files.append({"path": r, "status": "deleted", "replaced": True})   # ... by a folder
                        if not ldir:   # an existing folder keeps its mode
                            ops.append(("dir", r, [st.st_mode & 0o755 | 0o700, lst is not None]))
                        todo.append((r, opaque))
                        continue
                    if stat.S_ISLNK(st.st_mode):
                        op, detail = "link", os.readlink(n, dir_fd=ufd)
                        same = lst is not None and stat.S_ISLNK(lst.st_mode) and L.readlink(r) == detail
                    elif stat.S_ISREG(st.st_mode):
                        with U.open(r) as f:
                            white = _whiteout(f.fileno(), os.fstat(f.fileno()))
                        if white:
                            deleted(r)
                            continue
                        sha, st = U.sha(r)
                        op, detail = "file", [sha, st.st_mode & 0o777]
                        same = lst is not None and stat.S_ISREG(lst.st_mode) and lst.st_size == st.st_size \
                            and lst.st_mode & 0o777 == detail[1] and L.sha(r)[0] == sha
                    elif _whiteout(None, st):
                        deleted(r)
                        continue
                    else:
                        skipped.append(r)   # a FIFO, socket or device
                        continue
                except OSError as e:
                    raise Refused("unstable", f"can't read {r} ({e.strerror}); try again when the agent is idle")
                if not same:
                    if lst is not None and stat.S_ISDIR(lst.st_mode):
                        deleted(r)
                    ops.append((op, r, detail))
                    files.append({"path": r, "status": "added" if lst is None else "modified"})
            if opaque and L.is_dir(rel):   # an opaque folder hides everything below it in the real folder
                for n, _ in L.list(rel):
                    if n not in present:
                        deleted(f"{rel}/{n}")
        finally:
            os.close(ufd)
    files.sort(key=lambda f: f["path"])
    return ops, files, sorted(skipped)


def _refuse_git(U: _Root, L: _Root, ops: list[tuple]) -> None:
    """Refuse ops that make or change a git dir: its config and hooks are commands git runs the next time anyone
    uses it in the real folder. That's a `.git` in any case (a dir, a gitdir: file or a link), and a folder laid
    out like a bare repo, which git accepts without the name. A repo of the human's with no op in it is fine."""
    seen = set()
    for _, rel, _ in ops:
        parts = rel.split("/")
        for i, name in enumerate(parts):
            if _bad_name(name):
                at = "/".join(parts[:i + 1])
                if name.lower() != ".git":
                    raise Refused("bad_path", f"the sandbox changes a path git reserves ({at}); ask the agent to "
                                              "undo that")
                raise Refused("nested_repo", f"the sandbox made or changed a git repo at {at}; its config and hooks "
                              "could run commands in the real folder, so ligand won't merge it. Ask the agent to "
                              "remove it, or discard the sandbox.")
            parent = "/".join(parts[:i])
            if parent in seen:
                continue
            seen.add(parent)

            def has(n):
                p = f"{parent}/{n}" if parent else n
                return U.lstat(p) is not None or L.lstat(p) is not None
            if _gitdir_like(has):
                raise Refused("nested_repo", f"the sandbox made or changed a bare git repo at {parent or 'the top'} "
                              "(HEAD, objects, refs); its config and hooks could run commands in the real folder, so "
                              "ligand won't merge it. Ask the agent to remove it, or discard the sandbox.")


def _text(R: _Root, rel: str) -> str | None:
    """A file's text (a symlink: its target); "" if missing; None if binary, too big or unreadable."""
    try:
        st = R.lstat(rel)
        if st is None:
            return ""
        if stat.S_ISLNK(st.st_mode):
            return f"-> {R.readlink(rel)}\n"
        if not stat.S_ISREG(st.st_mode):
            return ""
        with R.open(rel) as f:
            data = f.read(TEXT_MAX + 1)
        if len(data) > TEXT_MAX or b"\0" in data:
            return None
        return data.decode("utf-8")
    except (UnicodeDecodeError, OSError):
        return None


def _mode(st: os.stat_result | None) -> str | None:
    """As in a git diff, but with all the permission bits (they are what a merge applies)."""
    if st is None or not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
        return None
    return "120000" if stat.S_ISLNK(st.st_mode) else f"{st.st_mode & 0o100777:o}"


def _compare(pairs: list[tuple]) -> list[list[str] | None]:
    """difflib's unified diff of each (from name, to name, old, new), None for those not done in DIFF_SECONDS. In
    a child process, smallest first: difflib can't be interrupted, and one shaped file could keep it for hours."""
    order = sorted(range(len(pairs)), key=lambda i: len(pairs[i][2]) + len(pairs[i][3]))
    out: list = [None] * len(pairs)
    if not pairs:
        return out
    p = subprocess.Popen([sys.executable, "-m", "ligand.difftext"], cwd="/", stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         env={**os.environ, "PYTHONPATH": SB.PKG_ROOT, "PYTHONSAFEPATH": "1"})
    try:
        done, _ = p.communicate(json.dumps([pairs[i] for i in order]).encode(), timeout=DIFF_SECONDS)
    except subprocess.TimeoutExpired:
        p.kill()
        done, _ = p.communicate()
    for i, line in zip(order, done.split(b"\n")):
        with contextlib.suppress(ValueError):   # the line it was killed in
            out[i] = json.loads(line)
    return out


def _overlay_diff(U: _Root, L: _Root, files: list[dict]) -> str:
    """The unified diff of the planned changes; adds insertions/deletions/binary to each of `files`. Text beyond
    DIFF_BYTES, or not compared within DIFF_SECONDS, is shown as binary (and says why)."""
    left, parts, pairs = DIFF_BYTES, [], []
    for f in files:
        rel, kind = f["path"], f["status"]
        x, y = (L.lstat(rel) if kind != "added" else None), (U.lstat(rel) if kind != "deleted" else None)
        a, b, why = None, None, ""
        need = sum(st.st_size for st in (x, y) if st and stat.S_ISREG(st.st_mode) and st.st_size <= TEXT_MAX)
        if need > left:
            why = " (not shown: the diff is over its size budget)"
        else:
            left -= need
            a, b = _text(L, rel) if x else "", _text(U, rel) if y else ""
        head, mx, my = f"diff --ligand a/{rel} b/{rel}\n", _mode(x), _mode(y)
        if kind == "added" and my:
            head += f"new file mode {my}\n"
        elif kind == "deleted" and mx:
            head += f"deleted file mode {mx}\n"
        elif mx and my and mx != my:   # a change of mode alone is a change too: show it
            head += f"old mode {mx}\nnew mode {my}\n"
        names = "/dev/null" if kind == "added" else f"a/{rel}", "/dev/null" if kind == "deleted" else f"b/{rel}"
        body = None
        if a is not None and b is not None:
            if a and b and a != b:
                body = len(pairs)   # filled in below
                pairs.append((*names, a, b))
            else:
                body = unified(a, b, *names)   # all added, all deleted or the same: nothing to search for
        parts.append((f, head, body, why))
    done, chunks = _compare(pairs), []
    for f, head, body, why in parts:
        if isinstance(body, int):
            body = done[body]
            why = " (not shown: comparing them took too long)"
        if body is None:
            f.update(insertions=0, deletions=0, binary=True)
            chunks.append(head + f"Binary files a/{f['path']} and b/{f['path']} differ{why}\n")
            continue
        f.update(insertions=sum(1 for ln in body[2:] if ln.startswith("+")),
                 deletions=sum(1 for ln in body[2:] if ln.startswith("-")), binary=False)
        chunks.append(head + "".join(
            ln if ln.endswith("\n") else ln + "\n\\ No newline at end of file\n" for ln in body))
    return "".join(chunks)


def _overlay_look(pl: dict) -> tuple[dict, list[dict], str, list[tuple], dict]:
    """(status, files, diff, ops, {path: the real folder's version it was compared with}): one reading of the overlay. The fingerprint covers the ops, contents and modes
    included, so a merge that applies these ops applies what was reviewed."""
    if not os.path.isdir(pl["upper"]):
        raise WsError(f"the overlay {pl['upper']} is gone")
    st = {"state": "active", "workspace": "overlay", "branch": None, "base_rev": None, "target_branch": None,
          "ahead": 0, "behind": 0, "dirty_files": 0, "files": 0, "insertions": 0, "deletions": 0, "pending": True,
          "mergeable": False, "merge_blocker": None, "merge_blocker_code": None, "conflicts": [],
          "skipped_files": [], "fingerprint": None, "refused": False, "cleanup_error": _cleanup_error(pl)}
    with _Root(pl["upper"]) as U, _Root(pl["root"]) as L:
        try:
            ops, files, skipped = _overlay_plan(U, L)
            _refuse_git(U, L, ops)
            diff = _overlay_diff(U, L, files)
            conflicts, seen_real = _overlay_conflicts(pl, L, files)
        except (Refused, OSError) as e:
            code = e.code if isinstance(e, Refused) else "unstable"
            why = str(e) if isinstance(e, Refused) else \
                f"files changed or couldn't be read while ligand looked at them ({e}); try again"
            return {**st, "merge_blocker_code": code, "merge_blocker": why, "refused": True}, [], "", [], {}
    blocker = None
    if conflicts:
        blocker = "changed in the real folder since the sandbox was made: " + ", ".join(conflicts[:10]) + \
                  (f" and {len(conflicts) - 10} more" if len(conflicts) > 10 else "")
    seen = json.dumps([ops, [[f["path"], f["status"]] for f in files]])
    st.update(dirty_files=len(files), files=len(files), insertions=sum(f["insertions"] for f in files),
              deletions=sum(f["deletions"] for f in files), pending=bool(files), mergeable=not conflicts,
              merge_blocker=blocker, merge_blocker_code="conflict" if conflicts else None, conflicts=conflicts[:200],
              skipped_files=skipped[:50], fingerprint=hashlib.sha1(seen.encode()).hexdigest() if files else None)
    return st, files, diff, ops, seen_real


def _overlay_status(pl: dict) -> dict:
    return _overlay_look(pl)[0]


# The human can save a file at any moment, also between a check and the write after it. So a version is checked after
# it has been moved aside (atomically: renameat2), when no one can open it by its name any more, and put back if it
# isn't the reviewed one.
CHANGED = "it changed in the real folder since the diff was made"
NOREPLACE, EXCHANGE = 1, 2
_libc = ctypes.CDLL(None, use_errno=True)


def _renameat2(d: int, a: str, b: str, flag: int) -> bool:
    """Rename within folder d; False if this system or file system can't do it with that flag."""
    if not hasattr(_libc, "renameat2"):
        return False
    if _libc.renameat2(d, os.fsencode(a), d, os.fsencode(b), ctypes.c_uint(flag)) == 0:
        return True
    e = ctypes.get_errno()
    if e in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
        return False
    raise OSError(e, os.strerror(e))


def _written_to(d: int, n: str) -> bool:
    """Some program has the file open for writing (a read lease is refused then). False if that can't be told."""
    try:
        fd = os.open(n, FILE_FLAGS, dir_fd=d)
    except OSError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)   # ignored by default; the usual SIGIO would end the process
        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)
        return False
    except OSError as e:
        return e.errno == errno.EAGAIN
    finally:
        os.close(fd)


def _check(d: int, n: str, want: list | None) -> None:
    """OSError unless d/n is what the diff was made from, and nobody is writing to it."""
    if want is not None and _written_to(d, n):
        raise OSError(errno.ETXTBSY, "another program has it open for writing")
    if not _same(_state_at(d, n), want):
        raise OSError(errno.ESTALE, CHANGED)


def _unlink(d: int, n: str, want: list | None, where: str) -> None:
    """Delete the reviewed version of d/n, and no other. where: the path of folder d, for the error."""
    _check(d, n, want)
    aside = f".ligand-merge-{secrets.token_hex(8)}"
    try:
        if not _renameat2(d, n, aside, NOREPLACE):
            return os.unlink(n, dir_fd=d)
    except FileNotFoundError:
        raise OSError(errno.ESTALE, CHANGED)
    try:
        _check(d, aside, want)
    except OSError as e:
        try:
            _renameat2(d, aside, n, NOREPLACE)
        except OSError:   # saved again meanwhile: that one stays, and this one isn't ours to delete
            raise _kept(e, where, aside)
        raise
    os.unlink(aside, dir_fd=d)


def _kept(e: OSError, where: str, name: str) -> OSError:
    return OSError(e.errno, f"{e.strerror or e}; another version of it, saved meanwhile, is kept as "
                            f"{os.path.join(where, name)}")


def _mark(d: int, n: str) -> tuple | None:
    """Which file d/n is, and that nobody wrote to it since: (inode, size, mtime)."""
    try:
        st = os.stat(n, dir_fd=d, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return st.st_ino, st.st_size, st.st_mtime_ns


def _remove(L: _Root, rel: str, detail, seen: dict) -> None:
    """Delete exactly what was reviewed: each file as it was then, each folder only once that has emptied it."""
    if detail is None:
        with L.at(rel) as (d, n):
            return _unlink(d, n, seen.get(rel), L.where(rel))
    files, dirs = detail
    now_, now_dirs = L.tree(rel)
    if set(now_) != set(files) or set(now_dirs) != set(dirs):   # nothing is touched then
        raise OSError(errno.ESTALE, "files were added to it or removed from it in the real folder since the diff was made")
    for f in files:
        with L.at(f) as (d, n):
            _unlink(d, n, seen.get(f), L.where(f))
    for p in dirs:
        with L.at(p) as (d, n):
            os.rmdir(n, dir_fd=d)   # never more: a file that appeared meanwhile stops it


def _put(d: int, tmp: str, n: str, want: list | None, where: str) -> None:
    """Move the finished tmp to its name, over the reviewed version only. If that fails, tmp is deleted only if it is
    still the file ligand made; after a swap it can be the human's, and is then kept and named in the error."""
    ours = _mark(d, tmp)
    try:
        _swap_in(d, tmp, n, want, ours)
    except OSError as e:
        now_ = _mark(d, tmp)
        if now_ == ours:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=d)
        elif now_:
            raise _kept(e, where, tmp)
        raise


def _swap_in(d: int, tmp: str, n: str, want: list | None, ours: tuple) -> None:
    if want is None:
        try:   # atomic: fails if anything is there, whenever it came
            os.link(tmp, n, src_dir_fd=d, dst_dir_fd=d, follow_symlinks=False)
            return os.unlink(tmp, dir_fd=d)
        except FileExistsError:
            raise OSError(errno.ESTALE, CHANGED)
        except OSError as e:
            if e.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS, errno.EMLINK):   # no hard links here
                raise
    _check(d, n, want)
    try:
        if want is None or not _renameat2(d, tmp, n, EXCHANGE):
            return os.rename(tmp, n, src_dir_fd=d, dst_dir_fd=d)   # replaces a symlink at n, never follows it
    except FileNotFoundError:
        raise OSError(errno.ESTALE, CHANGED)
    try:
        _check(d, tmp, want)   # what was at n
    except OSError:
        try:
            _renameat2(d, tmp, n, EXCHANGE)
            if _mark(d, tmp) != ours:   # saved again meanwhile: that one stays
                _renameat2(d, tmp, n, EXCHANGE)
        except FileNotFoundError:   # n was deleted meanwhile
            _renameat2(d, tmp, n, NOREPLACE)
        raise
    os.unlink(tmp, dir_fd=d)


def _apply_op(U: _Root, L: _Root, op: str, rel: str, detail, seen: dict) -> list | None:
    """One op on the real folder, relative to the fd of the destination's parent. OSError if any folder on the way
    is (now) a symlink or missing, the sandbox's file isn't the reviewed one, or the real folder's isn't the one it was
    compared with (`seen`), checked right before the write. Returns the state written (None: no file there)."""
    if op == "rm":
        return _remove(L, rel, detail, seen)
    with L.at(rel) as (d, n):
        if op == "dir":
            with contextlib.suppress(FileNotFoundError):
                st = os.stat(n, dir_fd=d, follow_symlinks=False)
                if stat.S_ISDIR(st.st_mode):
                    return None   # made there meanwhile: it isn't ours to change
                if not detail[1]:
                    raise OSError(errno.ENOTDIR, "it wasn't there when the diff was made")
                _unlink(d, n, seen.get(rel), L.where(rel))   # a file or symlink replaced by a folder: never written through
            os.mkdir(n, 0o700, dir_fd=d)
            fd = os.open(n, DIR_FLAGS, dir_fd=d)
            try:
                os.fchmod(fd, (os.fstat(fd).st_mode & 0o7000) | detail[0])
            finally:
                os.close(fd)
            return None
        tmp = f".ligand-merge-{secrets.token_hex(8)}"
        try:
            if op == "link":
                os.symlink(detail, tmp, dir_fd=d)
                state = [0, 0, "link:" + detail]
            else:
                h = hashlib.sha256()
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=d)
                with os.fdopen(fd, "wb") as out, U.open(rel) as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        h.update(chunk)
                        out.write(chunk)
                    out.flush()
                    if h.hexdigest() != detail[0]:
                        raise OSError(errno.ESTALE, "the sandbox's file isn't the reviewed one any more")
                    st = os.fstat(f.fileno())
                    os.fchmod(out.fileno(), detail[1])
                    os.utime(out.fileno(), ns=(st.st_atime_ns, st.st_mtime_ns))
                    state = [os.fstat(out.fileno()).st_size, st.st_mtime_ns, detail[0]]
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=d)
            raise
        _put(d, tmp, n, seen.get(rel), L.where(rel))   # from here on, tmp can be the human's file
        return state


MERGING = "ligand-merging.json"   # in the overlay dir: the real folders a merge may have left a .ligand-merge-* file in
MERGE_TMP = re.compile(r"\.ligand-merge-[0-9a-f]{16}")


def _leftovers(pl: dict) -> list[str]:
    """The .ligand-merge-* files a merge left in the real folder (it crashed mid-swap, or kept a version saved
    meanwhile). One may be the only copy of the human's, so they are only ever reported, never deleted."""
    ov = os.path.dirname(pl["upper"])
    dirs, found = _load(ov, MERGING, []), []
    if not dirs:
        return []
    with _Root(pl["root"]) as L:
        for rel in dirs:
            try:
                found += [os.path.join(L.path, rel, n) for n, _ in L.list(rel) if MERGE_TMP.fullmatch(n)]
            except OSError as e:
                if e.errno not in GONE:
                    found.append(f"{os.path.join(L.path, rel)} (couldn't be looked into: {e.strerror})")
    if not found:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(os.path.join(ov, MERGING))
    return sorted(found)


def ws_source(ctx: T.Ctx, placement: dict) -> T.ToolResult:
    """The folder a session goes back to when its sandbox is switched off: the one it came from. If that is gone from a git
    repo that is still there (a merge renamed or removed it), the nearest folder above it in the repo."""
    pl, src = placement, placement["source"]
    if pl["workspace"] == "overlay":
        return T.ToolResult(True, src, "ok") if os.path.isdir(src) else \
            T.ToolResult(False, f"{src} is not an existing directory", "missing")
    top = pl["repo"]
    if not os.path.isdir(top) or not os.path.isdir(pl.get("repo_git_dir") or pl["git_dir"]):   # e.g. its disk isn't mounted
        return T.ToolResult(False, f"the git repo {top} isn't there", "missing")
    rel = os.path.relpath(src, top)
    while rel not in (".", "") and not rel.startswith(".."):
        # not through a symlink either: a merge may have put one in its place, and it could lead anywhere
        if os.path.isdir(os.path.join(top, rel)) and \
                os.path.realpath(os.path.join(top, rel)) == os.path.join(os.path.realpath(top), rel):
            return T.ToolResult(True, os.path.join(top, rel), "ok")
        rel = os.path.dirname(rel)
    return T.ToolResult(True, top, "ok")


def ws_interrupted(ctx: T.Ctx, placement: dict) -> T.ToolResult:
    """"true" if a merge of this overlay never came to its end (its record of folders is still there)."""
    there = os.path.exists(os.path.join(os.path.dirname(placement["upper"]), MERGING))
    return T.ToolResult(True, json.dumps(there), "ok")


def _cleanup_error(pl: dict) -> str | None:
    left = _leftovers(pl)
    return None if not left else (
        "a merge was cut short and left files in the real folder; each may be the only copy of a version of a file "
        "next to it, so look at them before you delete them: " + ", ".join(left[:NAMES_MAX]) +
        (f" and {len(left) - NAMES_MAX} more" if len(left) > NAMES_MAX else ""))


def _overlay_apply(pl: dict, ops: list[tuple], seen: dict) -> str | None:
    """Apply the reviewed ops to the real folder, then empty the upper dir. If one fails, stop there and say so:
    the sandbox keeps everything, and what was already applied no longer shows as a change."""
    err, done, base = None, 0, _read_manifest(pl)
    ov = os.path.dirname(pl["upper"])
    dirs = {os.path.dirname(p) for op, rel, detail in ops for p in (rel, *(detail[0] if op == "rm" and detail else ()))}
    with open(os.path.join(ov, MERGING + ".tmp"), "w") as f:   # _leftovers removes it once nothing is left
        json.dump(sorted(dirs.union(_load(ov, MERGING, []))), f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(os.path.join(ov, MERGING + ".tmp"), os.path.join(ov, MERGING))
    with _Root(pl["upper"]) as U, _Root(pl["root"]) as L:
        for op, rel, detail in ops:
            try:
                state = _apply_op(U, L, op, rel, detail, seen)
            except OSError as e:
                err = f"stopped at {rel}: {e.strerror or e} ({done} of {len(ops)} steps were applied)"
                break
            done += 1
            # the new base is what was written, not what is there by now: that may be an edit of the human's already
            for p in [rel, *(detail[0] if op == "rm" and detail else ())]:
                base.pop(p, None)
            if state is not None:
                base[rel] = state
    _write_manifest(os.path.dirname(pl["upper"]), base)
    if not err:
        _empty(pl["upper"])
        _empty(pl["work"])
    return err


def _enter(dirfd: int, name: str) -> int:
    """An fd of folder dirfd/name (never through a symlink), made readable and writable for its owner first."""
    pfd = os.open(name, PATH_FLAGS, dir_fd=dirfd)
    try:
        if os.fstat(pfd).st_mode & 0o700 != 0o700:
            os.chmod(f"/proc/self/fd/{pfd}", 0o700)   # exactly the folder that fd is
        return os.open(".", DIR_FLAGS, dir_fd=pfd)
    finally:
        os.close(pfd)


RM_SECONDS = 120


def _rmtree(p: str, seconds: float | None = None) -> None:
    """Delete p, whatever its shape: folders inside folders are first moved up next to each other, so neither depth
    nor path length matters, and only a few fds are open at a time. OSError if it can't be finished."""
    if not os.path.lexists(p):
        return
    end, n_moved = time.monotonic() + (RM_SECONDS if seconds is None else seconds), 0
    with _Root(os.path.realpath(os.path.dirname(p))) as R:
        name = os.path.basename(p)
        if not stat.S_ISDIR(os.stat(name, dir_fd=R.fd, follow_symlinks=False).st_mode):
            return os.unlink(name, dir_fd=R.fd)
        top = _enter(R.fd, name)
        try:
            while True:
                names = os.listdir(top)
                if not names:
                    break
                for n in names:
                    if time.monotonic() > end:
                        raise OSError(errno.ETIMEDOUT, "deleting it took too long")
                    if not stat.S_ISDIR(os.stat(n, dir_fd=top, follow_symlinks=False).st_mode):
                        os.unlink(n, dir_fd=top)
                        continue
                    fd = _enter(top, n)
                    try:
                        for c in os.listdir(fd):
                            if not stat.S_ISDIR(os.stat(c, dir_fd=fd, follow_symlinks=False).st_mode):
                                os.unlink(c, dir_fd=fd)
                                continue
                            os.close(_enter(fd, c))   # moving a folder needs write access to it
                            n_moved += 1
                            os.rename(c, f".ligand-rm-{n_moved}-{secrets.token_hex(6)}", src_dir_fd=fd, dst_dir_fd=top)
                    finally:
                        os.close(fd)
                    os.rmdir(n, dir_fd=top)
        finally:
            os.close(top)
        os.rmdir(name, dir_fd=R.fd)


DISARMED = "dot-git.disabled"
DISARM_SECONDS = 30


def _disarm(path: str) -> str | None:
    """Make the git dirs in a trashed sandbox inert: `.git` (any case; folder, file or link, anywhere) is renamed to
    dot-git.disabled, and HEAD in a folder laid out like a git dir to HEAD.disabled, so git finds no repo there and
    runs nothing the agent configured. Nothing is deleted. Returns what couldn't be checked, or None."""
    end, missed, todo = time.monotonic() + DISARM_SECONDS, [], [""]
    with _Root(path) as R:
        while todo:
            rel = todo.pop()
            if time.monotonic() > end:
                missed.append("it has too many folders to check them all")
                break
            if rel.count("/") >= DEPTH_MAX:
                missed.append(f"folders nested over {DEPTH_MAX} deep weren't checked")
                continue
            try:
                if rel:
                    with R.at(rel) as (d, n):
                        fd = _enter(d, n)
                else:
                    fd = os.open(".", DIR_FLAGS, dir_fd=R.fd)
            except OSError as e:
                missed.append(f"{rel} couldn't be opened ({e.strerror})")
                continue
            try:
                names = set(os.listdir(fd))

                def rename(n, to):
                    while to in names:
                        to += "_"
                    os.rename(n, to, src_dir_fd=fd, dst_dir_fd=fd)
                    names.discard(n)
                    names.add(to)
                for n in [n for n in names if _bad_name(n)]:
                    rename(n, DISARMED)
                if _gitdir_like(names.__contains__):
                    rename("HEAD", "HEAD.disabled")
                todo += [f"{rel}/{n}" if rel else n for n in names
                         if stat.S_ISDIR(os.stat(n, dir_fd=fd, follow_symlinks=False).st_mode)]
            except OSError as e:
                missed.append(f"{rel or 'its top folder'}: {e.strerror}")
            finally:
                os.close(fd)
    return "; ".join(dict.fromkeys(missed))[:500] or None


# ---- internal tools -------------------------------------------------------------------------------------
def status(pl: dict) -> dict:
    return _worktree_status(pl) if pl["workspace"] == "worktree" else _overlay_status(pl)


def ws_status(ctx: T.Ctx, placement: dict) -> T.ToolResult:
    try:
        with _Lock(placement):
            return _ok(status(placement))
    except (WsError, OSError, ValueError) as e:
        return T.ToolResult(False, str(e), "error")


def _ws_diff(ctx: T.Ctx, placement: dict) -> T.ToolResult:
    """{"files": [{path, status, insertions, deletions, binary}], "diff": unified text, "truncated", "base_rev"}:
    worktree: exactly what a merge would commit (target tip -> the squashed result tree), uncommitted work
    included; {"refused": {reason, error}} when the sandbox can't be snapshotted (nested_repo, unrelated)."""
    pl = placement
    try:
        if pl["workspace"] == "worktree":
            st = _worktree_status(pl)
            if st["tree"] is None:
                return _ok({"refused": {"reason": st["merge_blocker_code"], "error": st["merge_blocker"]},
                            "status": st})
            gd = _shadow(pl)["gd"]
            pair = _diff_pair(st) if st["pending"] else None
            files = _numstat(gd, *pair) if pair else []
            diff = _diff_text(gd, pair)
        else:
            st, files, diff, *_ = _overlay_look(pl)
            if st["refused"]:
                return _ok({"refused": {"reason": st["merge_blocker_code"], "error": st["merge_blocker"]},
                            "status": st})
    except (WsError, OSError, ValueError) as e:
        return T.ToolResult(False, str(e), "error")
    return _ok({"base_rev": st["base_rev"], "target_branch": st["target_branch"], "head_rev": st.get("head_rev"),
                "target_rev": st.get("target_rev"), "fingerprint": st["fingerprint"], "files": files,
                "diff": diff[:DIFF_MAX], "truncated": len(diff) > DIFF_MAX, "status": st})


def _moved(st: dict, expect: str | None) -> dict | None:
    if expect is not None and st["fingerprint"] != expect:
        return {"merged": False, "reason": "changed_since_review", "conflicts": [], "status": st,
                "error": "the sandbox (or the canonical branch) changed since that diff was loaded; review the new "
                         "diff, then merge"}
    return None


def _truncated(diff_len: int, force: bool) -> dict | None:
    if diff_len > DIFF_MAX and not force:
        return {"merged": False, "reason": "diff_truncated", "conflicts": [],
                "error": f"the diff is over {DIFF_MAX // 1_000_000} MB and was cut short, so it wasn't reviewed in "
                         "full; inspect the sandbox, then merge with force_truncated"}
    return None


def _ws_merge(ctx: T.Ctx, placement: dict, handle: str, session: str, title: str = "",
             expect: str | None = None, force_truncated: bool = False) -> T.ToolResult:
    """Merge the session's work into the canonical copy. {"merged": true, ...} or {"merged": false, "reason",
    "error", "conflicts"} (the server answers 409); a ToolResult error means something broke.
    expect: the fingerprint the reviewed diff had; anything else is refused (changed_since_review).
    Worktree: a squash: one new commit on the canonical branch whose tree is exactly the reviewed result and
    whose only parent is the reviewed target tip; none of the agent's commit objects reach the canonical repo."""
    pl = placement
    try:
        if pl["workspace"] == "overlay":
            st, files, diff, ops, seen = _overlay_look(pl)
            if st["refused"]:
                return _ok({"merged": False, "reason": st["merge_blocker_code"], "error": st["merge_blocker"],
                            "conflicts": [], "status": st})
            if not st["pending"]:
                return _ok({"merged": False, "reason": "nothing_to_merge", "error": "no changes to merge"})
            if _moved(st, expect):
                return _ok(_moved(st, expect))
            tr = _truncated(len(diff), force_truncated)
            if tr:
                return _ok({**tr, "status": st})
            if st["conflicts"]:   # never let the sandbox's version silently overwrite a newer real file
                return _ok({"merged": False, "reason": "conflict", "conflicts": st["conflicts"], "status": st,
                            "error": st["merge_blocker"] + ". Nothing was copied; reconcile those files (or ask "
                                     "the agent to redo them on top of the new versions), then merge again."})
            err = _overlay_apply(pl, ops, seen)
            if err:
                return _ok({"merged": False, "reason": "merge_failed", "conflicts": [], "status": _overlay_status(pl),
                            "error": f"the merge {err}; the sandbox still has all its changes. Look at the real "
                                     "folder, review the new diff, then merge again"})
            return _ok({"merged": True, "files": len(files), "status": _overlay_status(pl)})
        st = _worktree_status(pl)
        S, CN, branch = _shadow(pl), _canon(pl), pl["branch"]
        handle = handle or branch.split("/", 1)[1]
        if st["tree"] is None:
            return _ok({"merged": False, "reason": st["merge_blocker_code"], "error": st["merge_blocker"],
                        "conflicts": [], "status": st})
        if not st["pending"]:
            return _ok({"merged": False, "reason": "nothing_to_merge", "error": "no changes to merge"})
        if _moved(st, expect):
            return _ok(_moved(st, expect))
        if st["merge_blocker_code"]:
            return _ok({"merged": False, "reason": st["merge_blocker_code"], "error": st["merge_blocker"],
                        "conflicts": st["conflicts"], "would_overwrite": st["would_overwrite"], "status": st})
        tr = _truncated(len(_diff_text(S["gd"], _diff_pair(st))), force_truncated)
        if tr:
            return _ok({**tr, "status": st})
        facts = _clone_facts(pl, S, st["target_rev"])
        commit = _squash(pl, S, st, title, facts["subjects"], "ligand: merge session")
        incoming = f"refs/ligand-incoming/{handle}"
        _fetch(pl, S, commit, incoming)
        _add_merged(S["gd"], {"rev": commit, "tree": st["tree"], "head": facts["head"], "fork": facts["fork"]})
        r = None
        try:
            at = _git(["symbolic-ref", "--short", "-q", "HEAD"], **CN, check=False).stdout.strip()
            if at != st["target_branch"]:   # switched since the look above: a fast-forward would move the wrong branch
                return _ok(_moved(_worktree_status(pl), "another branch"))
            # a fast-forward of the reviewed tip only; filters off for the checkout of sandbox-made files
            # --no-overwrite-ignore: git's own refusal, should an ignored file appear after the check above
            r = _git(["merge", "--ff-only", "--no-overwrite-ignore", "-q", commit], **CN, conf=_no_filters(CN),
                     check=False, timeout=600)
        finally:
            if r is None or r.returncode:
                _drop_merged(S["gd"], commit, CN)
            _git(["update-ref", "-d", incoming], **CN, check=False)
        if r.returncode:
            return _ok({"merged": False, "reason": "merge_failed", "conflicts": [],
                        "error": "the canonical checkout couldn't be moved to the merge commit (did it change "
                                 f"just now?): {(r.stdout + r.stderr).strip()[-500:]}; it was left as it was",
                        "status": _worktree_status(pl)})
        return _ok({"merged": True, "merge_rev": commit, "commit_rev": None,
                    "target_branch": st["target_branch"], "status": _worktree_status(pl)})
    except (WsError, OSError, ValueError) as e:
        return T.ToolResult(False, str(e), "error")


def _to_trash(path: str, name: str) -> str:
    """Move a folder into ~/.cache/ligand/trash; returns where it went."""
    trash = os.path.realpath(SB.private_dir(os.path.join(SB.CACHE_ROOT, "trash")))
    dest = os.path.join(trash, f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{name}")
    if os.path.lexists(dest):
        dest += f"-{secrets.token_hex(3)}"
    with _Root(os.path.realpath(os.path.dirname(path))) as R:
        os.close(_enter(R.fd, os.path.basename(path)))   # moving a folder needs write access to it
    os.rename(path, dest)
    return dest


def _in_trash(name: str) -> list[str]:
    """What is in the trash of the sandbox called `name`, oldest first (_to_trash's names)."""
    trash = os.path.realpath(os.path.expanduser(os.path.join(SB.CACHE_ROOT, "trash")))
    try:
        names = os.listdir(trash)
    except OSError:
        return []
    mine = re.compile(r"\d{8}-\d{6}-" + re.escape(name) + r"(-[0-9a-f]{6})?")
    return [os.path.join(trash, n) for n in sorted(names) if mine.fullmatch(n)]


def _ws_discard(ctx: T.Ctx, placement: dict, handle: str = "") -> T.ToolResult:
    """Remove the session's workspace, keeping what can be kept:
    worktree: the clone's files (uncommitted ones included, ignored ones not) are kept as one squashed commit on
    top of the base it forked from, fetched into the canonical repo as refs/ligand-discarded/<handle> (never the
    agent's commits); then the clone and its shadow are deleted. Recover with
    `git branch <name> refs/ligand-discarded/<handle>`. If that commit can't be made (a refused or timed-out
    snapshot: nothing an agent leaves there can block a discard), the whole clone is moved to
    ~/.cache/ligand/trash/<time>-<handle> instead and `kept_error` says why.
    overlay: the overlay dir (upper = the changes, base.json) moves to ~/.cache/ligand/trash/<time>-<handle>.
    If the workspace is gone already (a discard that was cut short), the answer says what that one kept.
    In the trash, git dirs are made inert (_disarm). `cleanup_error`: what couldn't be deleted or checked."""
    pl, problems = placement, []

    def disarm(path):
        try:
            missed = _disarm(path)
        except (WsError, OSError) as e:
            missed = str(e)
        if missed:
            problems.append(f"don't run git in {path}: not every git dir in it could be switched off ({missed})")
    try:
        if pl["workspace"] == "overlay":
            ov, trash = os.path.dirname(pl["upper"]), None
            if os.path.isdir(ov):
                with contextlib.suppress(WsError, OSError):
                    _empty(pl["work"])   # overlayfs's scratch space: nothing of the agent's
                try:
                    problems += [e for e in (_cleanup_error(pl),) if e]
                except OSError as e:
                    problems.append(f"{pl['root']} couldn't be checked for files of an interrupted merge ({e.strerror})")
                trash = _to_trash(ov, handle or os.path.basename(ov))
                disarm(trash)
            else:
                for trash in _in_trash(handle or os.path.basename(ov)):
                    disarm(trash)
            return _ok({"discarded": True, "branch_rev": None, "kept_ref": None, "kept_rev": None, "trash": trash,
                        "kept_error": None if trash else f"the overlay {ov} was already gone; there was nothing to keep",
                        "cleanup_error": "; ".join(problems) or None})
        handle = handle or pl["branch"].split("/", 1)[1]
        kept_ref, head, keep, why, trash = f"refs/ligand-discarded/{handle}", None, None, None, None
        lost = None
        if os.path.lexists(pl["root"]):
            try:
                S = _shadow(pl)
                tgt = _out(["rev-parse", "HEAD"], **_canon(pl))
                facts = _clone_facts(pl, S, tgt)
                head, base, left_out = facts["head"], facts["fork"] or pl["base_rev"], {}
                tree, _ = _snapshot(pl, S, facts["from"] or base, left_out)
                lost = _lost(pl, left_out, S, tree)
                keep = _squash(pl, S, {"result_tree": tree, "target_rev": base}, "", facts["subjects"],
                               "ligand: discarded work of session")
                _fetch(pl, S, keep, kept_ref)
            except (WsError, OSError, Refused, ValueError) as e:
                keep, why = None, str(e)[:500]
            # the human's decision stands whatever the agent left there: first out of the way, in one step
            trash = _to_trash(pl["root"], handle)
            if why:
                disarm(trash)
                why = (f"the sandbox's files couldn't be saved as a git ref ({why}). Nothing was deleted: the whole "
                       f"folder is now {trash}, with its .git renamed to {DISARMED}, because its config and hooks are "
                       "the agent's. Copy files out of it; don't rename it back and run git there")
            else:
                try:
                    _rmtree(trash)
                    trash = None
                except (WsError, OSError) as e:
                    problems.append(f"the work is kept as {kept_ref}, but the sandbox's folder couldn't be deleted "
                                    f"completely ({getattr(e, 'strerror', None) or e}); what is left of it is in {trash}")
                    disarm(trash)
        else:
            why = f"the sandbox's folder {pl['root']} was already gone"
            with contextlib.suppress(WsError, OSError):
                keep = _sha(_out(["rev-parse", "-q", "--verify", kept_ref], **_canon(pl), check=False))
            for trash in _in_trash(handle):
                disarm(trash)
            where = [kept_ref] * bool(keep) + [trash] * bool(trash)
            why += f"; an earlier discard that was cut short kept its files in {' and '.join(where)}" if where else \
                "; there was nothing to keep"
        for p in (pl["shadow"], os.path.join(os.path.expanduser(SB.CACHE_ROOT), "probes", handle)):
            try:
                _rmtree(p)
            except (WsError, OSError) as e:
                problems.append(f"{p} couldn't be deleted ({getattr(e, 'strerror', None) or e})")
        return _ok({"discarded": True, "branch_rev": head, "kept_ref": kept_ref if keep else None,
                    "kept_rev": keep, "trash": trash, "kept_error": why, "cleanup_error": "; ".join(problems) or None,
                    "lost": None if why else lost})
    except (WsError, OSError, ValueError, KeyError) as e:
        return T.ToolResult(False, str(e), "error")


def _locked(fn):
    """One worktree operation at a time per sandbox; a lock that can't be taken is an error, never a hang."""
    def run(ctx, placement, *a, **kw):
        try:
            with _Lock(placement):
                return fn(ctx, placement, *a, **kw)
        except OSError as e:
            return T.ToolResult(False, f"couldn't lock the sandbox: {e.strerror or e}", "error")
    run.__doc__ = fn.__doc__
    return run


def _with_peers(fn):
    """`peers` for an internal tool: the status in its answer gets `holds` (_holds), and after a merge every peer is
    looked at (_went_in): `went_in` in the answer. Outside this sandbox's lock: two merges that each wait for the
    other's sandbox would never end. Nothing that fails here changes the answer: the merge has happened."""
    def run(ctx, placement, *a, peers=None, **kw):
        r = fn(ctx, placement, *a, **kw)
        if not r.ok or not peers or placement["workspace"] != "worktree":
            return r
        peers = [p for p in peers if (p.get("placement") or {}).get("workspace") == "worktree" and
                 p["placement"]["repo"] == placement["repo"] and p["placement"]["root"] != placement["root"]]
        if not peers:
            return r
        d = json.loads(r.text)
        st = d if fn is ws_status_alone else d.get("status")
        if d.get("merged"):
            with contextlib.suppress(WsError, OSError):
                d["went_in"] = _look_at_peers(placement, peers, d["merge_rev"], kw.get("handle") or
                                              placement["branch"].split("/", 1)[1])
        if st:
            with contextlib.suppress(WsError, OSError):
                holds = _holds(placement, peers, st.get("head_rev"), st.get("target_rev"))
                if holds:
                    st["holds"] = holds
        return _ok(d)
    run.__doc__ = fn.__doc__
    return run


def _look_at_peers(pl: dict, peers: list, rev: str, handle: str) -> list[dict]:
    S, end, out = _shadow(pl), time.monotonic() + VIA_SECONDS, []
    before = _out(["rev-parse", f"{rev}^"], gd=S["gd"])
    head = next((x["head"] for x in _load(S["gd"], "ligand-merged.json", []) if x["rev"] == rev), None)
    commits = _own_commits(pl, head, before)
    for p in peers:
        if time.monotonic() > end:   # the rest stay pending, as if nothing were known
            break
        with contextlib.suppress(WsError, OSError, ValueError, Refused):
            got = _went_in(p, handle, before, rev, commits)
            if got:
                out.append(got)
    return out


ws_status_alone = ws_status
ws_status = _with_peers(ws_status)
ws_diff, ws_merge, ws_discard = _with_peers(_locked(_ws_diff)), _with_peers(_locked(_ws_merge)), _locked(_ws_discard)


T.INTERNAL.update(ws_create=ws_create, ws_status=ws_status, ws_diff=ws_diff, ws_merge=ws_merge,
                  ws_discard=ws_discard, ws_source=ws_source, ws_interrupted=ws_interrupted)
