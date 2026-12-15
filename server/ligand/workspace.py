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
Nothing here deletes anything except ws_discard, which only a human can trigger.
"""
from __future__ import annotations

import contextlib
import difflib
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zlib

from . import sandbox as SB
from . import tools as T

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
            "GIT_PROTOCOL_FROM_USER": "0", "GIT_ALLOW_PROTOCOL": "file"}
NO_DRIVERS = ["--no-ext-diff", "--no-textconv"]
SNAP_ID = {"GIT_AUTHOR_NAME": "ligand", "GIT_AUTHOR_EMAIL": "ligand@localhost",
           "GIT_COMMITTER_NAME": "ligand", "GIT_COMMITTER_EMAIL": "ligand@localhost"}
DIFF_MAX = 2_000_000      # chars of unified diff returned by ws_diff
TEXT_MAX = 1_000_000      # overlay files bigger than this are diffed as binary


class WsError(Exception):
    pass


def _ok(obj) -> T.ToolResult:
    # names that aren't UTF-8 (surrogates) must not break the reply
    return T.ToolResult(True, json.dumps(obj, ensure_ascii=False).encode("utf-8", "replace").decode(), "ok")


GIT_TIMEOUT = 120         # seconds for any one git command ligand runs (fetch/merge: 600)


def _git(args: list, cwd: str | None = None, gd: str | None = None, wt: str | None = None, env: dict | None = None,
         check: bool = True, conf: list | None = None, input: bytes | None = None,
         timeout: float = GIT_TIMEOUT, raw: bool = False) -> subprocess.CompletedProcess:
    """git, outside any sandbox (see SAFE_GIT). raw: stdout as bytes."""
    argv = ["git", *SAFE_GIT, *(conf or [])]
    if gd:
        argv += ["--git-dir", gd]
    if wt:
        argv += ["--work-tree", wt]
    e = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}   # nothing inherited steers git
    e.update(SAFE_ENV)
    e.update(env or {})
    try:
        r = subprocess.run(argv + args, cwd=cwd or wt or "/", env=e, capture_output=True, input=input,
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
def ws_create(ctx: T.Ctx, path: str, handle: str, session: str = "") -> T.ToolResult:
    """Make the session's workspace for folder `path`: {"placement": {...}, "status": {...}}."""
    if not HANDLE.fullmatch(handle or ""):
        return T.ToolResult(False, f"bad handle {handle!r}", "bad arguments")
    err = SB.RUNNER.unavailable()
    if err:
        return T.ToolResult(False, err, "no sandbox")
    src = os.path.realpath(os.path.expanduser(path or "~"))
    if not os.path.isdir(src):
        return T.ToolResult(False, f"{src} is not an existing directory", "missing")
    cache = os.path.realpath(os.path.expanduser(SB.CACHE_ROOT))
    try:
        top = _git(["rev-parse", "--show-toplevel"], cwd=src, check=False).stdout.strip()
        if top and _out(["rev-parse", "--is-inside-work-tree"], cwd=src) == "true":
            pl = _create_worktree(src, top, handle, cache, session)
        else:
            err = SB.RUNNER.overlay_unavailable()
            if err:
                return T.ToolResult(False, err, "no sandbox")
            pl = _create_overlay(src, handle, cache)
        return _ok({"placement": pl, "status": status(pl)})
    except (WsError, OSError) as e:
        return T.ToolResult(False, f"couldn't create the sandbox: {e}", "error")


def _create_worktree(src: str, top: str, handle: str, cache: str, session: str = "") -> dict:
    prefix = _out(["rev-parse", "--show-prefix"], cwd=src)
    head = _git(["rev-parse", "--verify", "-q", "HEAD^{commit}"], cwd=top, check=False).stdout.strip()
    if not head:
        raise WsError(f"the git repo {top} has no commits yet; commit something first")
    common = os.path.realpath(_out(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=top))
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
    repo_gd = os.path.realpath(_out(["rev-parse", "--absolute-git-dir"], cwd=top))
    return {"kind": "sandbox", "workspace": "worktree", "path": cwd, "source": src, "repo": top, "root": clone,
            "repo_git_dir": repo_gd, "git_dir": common, "shadow": shadow, "branch": branch, "base_rev": head,
            "target_branch": target, "session": session}


def _create_overlay(src: str, handle: str, cache: str) -> dict:
    if src == cache or cache.startswith(src.rstrip("/") + "/"):
        raise WsError(f"{src} contains ligand's cache ({cache}), where the overlay keeps its changes; "
                      "pick a narrower folder")
    ov = os.path.join(cache, "overlays", handle)
    if os.path.lexists(ov):
        raise WsError(f"{ov} already exists")
    os.makedirs(os.path.join(ov, "upper"), mode=0o700)
    os.makedirs(os.path.join(ov, "work"), mode=0o700)
    _write_manifest(ov, _manifest(src))   # the real folder as it was, for the merge-time conflict check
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


def _probe(pl: dict, args: list) -> str | None:
    """git on the clone, run INSIDE the sandbox (bwrap, like the agent's own tools): the clone's .git is the
    sandbox's, so only git confined like the agent may open it. Read-only plumbing; its output is only parsed
    as text (commit ids are checked against the canonical repo before use). None if it fails."""
    err = SB.RUNNER.unavailable()
    if err:
        raise WsError(err)
    handle = pl["branch"].split("/", 1)[1]
    sp = SB.prepare({"workspace": "worktree", "root": pl["root"], "git_dir": pl["git_dir"], "branch": pl["branch"],
                     "cache": os.path.join(SB.CACHE_ROOT, "probes", handle)})
    argv = SB.RUNNER.argv(sp, ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
                               "--no-replace-objects", *args], chdir=pl["root"])
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.path.expanduser("~"), "LC_ALL": "C",
           "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CEILING_DIRECTORIES": os.path.dirname(pl["root"])}
    try:
        r = subprocess.run(argv, cwd=pl["root"], env=env, capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.decode(errors="replace") if r.returncode == 0 else None


def _sha(v: str | None) -> str | None:
    v = (v or "").strip()
    return v if SHA.fullmatch(v) else None


def _in_canon(gd: str, rev: str | None, tgt: str) -> bool:
    """rev is a commit of the canonical repo's (the shadow's only alternate) and an ancestor of tgt."""
    return bool(rev) and _git(["merge-base", "--is-ancestor", rev, tgt], gd=gd, check=False).returncode == 0


def _clone_facts(pl: dict, S: dict, tgt: str) -> dict:
    """What the agent's git says (from inside the sandbox): HEAD, where it forked from the canonical branch, the
    commit subjects since. base is only ever a canonical commit that is an ancestor of tgt."""
    lines = (_probe(pl, ["rev-parse", "HEAD", "HEAD^{tree}"]) or "").split("\n")
    head, head_tree = _sha(lines[0] if lines else None), _sha(lines[1] if len(lines) > 1 else None)
    base = _sha(_probe(pl, ["merge-base", "HEAD", tgt])) if head else None
    if not _in_canon(S["gd"], base, tgt):
        base = pl["base_rev"] if _in_canon(S["gd"], pl["base_rev"], tgt) else None
    subjects = []
    if head:
        out = _probe(pl, ["log", "--no-decorate", "--format=%s", "-n", "10000", "HEAD", "--not", tgt]) or ""
        subjects = [ln for ln in out.split("\n") if ln]
    return {"head": head, "head_tree": head_tree, "base": base, "subjects": subjects}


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


def _gc(gd: str) -> None:
    """Delete the shadow's loose objects except those of the last snapshot tree (refs/ligand/snapshot):
    status refreshes leave no garbage (old file versions, trial-merge trees, old commits)."""
    keep = set()
    cur = _git(["rev-parse", "-q", "--verify", "refs/ligand/snapshot"], gd=gd, check=False).stdout.strip()
    if cur:
        keep.add(cur)
        keep.update(v[2] for v in _tree_entries(gd, cur).values())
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


class _Lock:
    """One snapshot/merge/discard at a time per sandbox (they share the shadow's objects)."""

    def __init__(self, pl: dict):
        own = pl.get("shadow") or (pl.get("upper") and os.path.dirname(pl["upper"]))
        self.path = os.path.join(own, "ligand.lock") if own else None

    def __enter__(self):
        if self.path and os.path.isdir(os.path.dirname(self.path)):
            import fcntl
            self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
            fcntl.flock(self.fd, fcntl.LOCK_EX)
        else:
            self.fd = None
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)   # releases the flock


def _snapshot(pl: dict, S: dict, base: str) -> tuple[str, list]:
    """(tree, skipped) of the clone's files as they are now, on top of `base` (a canonical commit): regular files
    (content and executable bit), symlinks (their target), directories; untracked files ignored by the clone's
    .gitignore files are left out unless `base` tracks them (`git check-ignore --no-index` on the walked paths,
    run against a scratch dir holding only copies of those .gitignore files: ignore rules are data). Anything
    else (FIFOs, sockets, devices) is skipped and listed. Refused: a nested `.git` (nested_repo), names git treats
    as .git (bad_path), more than SNAP_MAX_FILES files or SNAP_MAX_BYTES bytes (too_big), a walk that takes
    longer than SNAP_MAX_SECONDS or files that change under it (unstable). Not one path in the clone is opened by
    git, and no object of the clone's is read."""
    import time as _time
    gd, root = S["gd"], S["wt"]
    t0 = _time.time()
    _gc(gd)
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
                ask = [f"{r}/" if k == "dir" else r for r, k, _ in items
                       if r not in tracked and r not in tracked_dirs and r not in gitlinks]
                ignored = set()
                if ask:
                    r = _git(["-c", "core.excludesFile=/dev/null", "check-ignore", "--stdin", "-z", "--no-index"],
                             gd=gd, wt=mirror, input=b"\0".join(os.fsencode(p) for p in ask) + b"\0", check=False, raw=True)
                    if r.returncode not in (0, 1):
                        raise WsError(f"git check-ignore failed: {r.stderr.strip()[:300]}")
                    ignored = {os.fsdecode(p).rstrip("/") for p in r.stdout.split(b"\0") if p}
                level = []
                by_dir: dict = {}
                for rel, kind, st in items:
                    if rel in ignored:
                        continue
                    if rel in gitlinks:   # an uninitialised submodule: keep the base's entry, don't look inside
                        if kind == "dir":
                            entries.append((gitlinks[rel][0], gitlinks[rel][2], rel))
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
    if st.get("base_rev") and st.get("tree"):
        return st["base_rev"], st["tree"]
    return None


def _diff_text(gd: str, pair: tuple[str, str] | None) -> str:
    if not pair:
        return ""
    return _git(["diff", "--no-renames", "--no-color", *NO_DRIVERS, *pair], gd=gd).stdout


def _dirty(pl: dict, S: dict, facts: dict, tree: str) -> int:
    """Files in the clone that differ from its HEAD commit (HEAD's tree listed by the agent's git, in the sandbox)."""
    if not facts["head_tree"] or facts["head_tree"] == tree:
        return 0
    def entries(text):
        return {e.split("\t", 1)[1]: e.split("\t", 1)[0] for e in text.split("\0") if "\t" in e}
    theirs = entries(_probe(pl, ["ls-tree", "-r", "-z", "--full-tree", "HEAD"]) or "")
    ours = entries(_git(["ls-tree", "-r", "-z", "--full-tree", tree], gd=S["gd"]).stdout)
    return len([p for p in set(theirs) | set(ours) if theirs.get(p) != ours.get(p)])


def _worktree_status(pl: dict) -> dict:
    S = _shadow(pl)
    gd, branch = S["gd"], pl["branch"]
    CN = _canon(pl)
    tgt_branch = _git(["symbolic-ref", "--short", "-q", "HEAD"], **CN, check=False).stdout.strip() or None
    tgt = _out(["rev-parse", "HEAD"], **CN)
    facts = _clone_facts(pl, S, tgt)
    base = facts["base"]
    st = {"state": "active", "workspace": "worktree", "branch": branch, "base_rev": base, "target_branch": tgt_branch,
          "target_rev": tgt, "head_rev": facts["head"], "ahead": len(facts["subjects"]), "behind": 0,
          "dirty_files": 0, "files": 0, "insertions": 0, "deletions": 0, "pending": False, "mergeable": False,
          "merge_blocker": None, "merge_blocker_code": None, "conflicts": [], "tree": None, "result_tree": None,
          "fingerprint": None}
    if base is None:
        return {**st, "pending": True, "merge_blocker_code": "unrelated",
                "merge_blocker": f"the sandbox shares no history with {tgt_branch or 'the canonical checkout'}"}
    try:
        tree, skipped = _snapshot(pl, S, base)
    except Refused as e:
        return {**st, "pending": True, "merge_blocker_code": e.code, "merge_blocker": str(e)}
    st["skipped_files"] = skipped
    st.update(tree=tree, behind=int(_out(["rev-list", "--count", f"{base}..{tgt}"], gd=gd)),
              dirty_files=_dirty(pl, S, facts, tree))
    if tgt == base:
        result, conflicts, mt_err = tree, [], None
    else:   # 3-way in the shadow's object store only: nothing checked out changes
        r = _git(["merge-tree", "--write-tree", "--name-only", "--no-messages", f"--merge-base={base}", tgt, tree],
                 gd=gd, check=False)
        result = _sha(r.stdout.split("\n", 1)[0]) if r.returncode == 0 else None
        conflicts = [ln for ln in r.stdout.split("\n")[1:] if ln][:200] if r.returncode == 1 else []
        mt_err = None if r.returncode in (0, 1) else r.stderr.strip()[:300]
    st["result_tree"] = result
    pending = result != _out(["rev-parse", f"{tgt}^{{tree}}"], gd=gd) if result else True
    files = _numstat(gd, *_diff_pair(st)) if pending else []
    blocker, code = None, None
    if not tgt_branch:
        code, blocker = "detached", "the canonical checkout isn't on a branch (detached HEAD)"
    elif _git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], **CN, check=False).returncode == 0:
        code, blocker = "canonical_dirty", "the canonical checkout has a merge in progress"
    elif _out(["status", "--porcelain", "--untracked-files=no"], **CN):
        code, blocker = "canonical_dirty", "the canonical checkout has uncommitted changes"
    elif conflicts:
        code = "conflict"
        blocker = f"conflicts with {tgt_branch}: " + ", ".join(conflicts[:10]) + \
                  (f" and {len(conflicts) - 10} more" if len(conflicts) > 10 else "") + \
                  f" (ask the agent to `git fetch origin` and rebase onto origin/{tgt_branch})"
    elif mt_err is not None:
        code, blocker = "unknown", f"git merge-tree failed: {mt_err}"
    return {**st, "files": len(files), "insertions": sum(f["insertions"] for f in files),
            "deletions": sum(f["deletions"] for f in files), "pending": pending, "conflicts": conflicts,
            "mergeable": pending and blocker is None, "merge_blocker": blocker, "merge_blocker_code": code,
            # what a review saw: the sandbox's files, where they were measured from, and the exact tree a merge
            # would commit on top of exactly this target tip
            "fingerprint": hashlib.sha1(f"{base}:{tree}:{tgt}:{result}".encode()).hexdigest()}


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

    def files(self, rel: str, skip_unreadable: bool = False) -> list[str]:
        """Everything below folder `rel` that isn't a folder (symlinks included, never followed)."""
        out, todo = [], [rel]
        while todo:
            d = todo.pop()
            try:
                listing = self.list(d)
            except PermissionError:
                if not skip_unreadable:
                    raise
                continue
            for n, st in listing:
                p = f"{d}/{n}" if d else n
                (todo if stat.S_ISDIR(st.st_mode) else out).append(p)
        return sorted(out)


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
def _fstate(R: _Root, rel: str, with_sha: bool = True) -> list | None:
    """[size, mtime_ns, sha256 | link target] of a file or symlink; None if missing (or behind a symlinked
    folder), or not a file."""
    st = R.lstat(rel)
    if st is None:
        return None
    if stat.S_ISLNK(st.st_mode):
        return [0, 0, "link:" + R.readlink(rel)]
    if not stat.S_ISREG(st.st_mode):
        return None
    return [st.st_size, st.st_mtime_ns, R.sha(rel)[0] if with_sha else None]


def _manifest(src: str) -> dict:
    """{rel path: [size, mtime_ns, sha]} of every file and symlink under the real folder (symlinks not followed)."""
    with _Root(src) as L:
        return {p: st for p in L.files("", skip_unreadable=True) if (st := _fstate(L, p)) is not None}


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


def _overlay_conflicts(pl: dict, L: _Root, files: list[dict]) -> list[str]:
    """Touched paths whose real-folder version differs from the one recorded when the overlay was made."""
    base, out = _read_manifest(pl), []
    for f in files:
        rel = f["path"]
        then, now_ = base.get(rel), _fstate(L, rel, with_sha=False)
        if f.pop("replaced", False) and then is None:
            out.append(rel)   # a file or link was there that the record doesn't know (e.g. a folder turned symlink)
            continue
        if then is None and now_ is None:
            continue
        if then is None or now_ is None or then[0] != now_[0]:
            out.append(rel)
        elif then[1] != now_[1] or str(then[2]).startswith("link:"):   # same size: the content decides
            if (_fstate(L, rel) or [None] * 3)[2] != then[2]:
                out.append(rel)
    return out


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
    """What applying the upper dir to the real folder does: ops in order, (op, rel path, detail), with op "rm" |
    "dir" ([mode, replaces a file or link]) | "file" ([sha256, mode]) | "link" (target); the per-file change list [{path, status}];
    and the special files skipped. Only names listed from an fd make paths, so none can leave the folder."""
    ops: list[tuple] = []
    files: list[dict] = []
    skipped: list[str] = []
    count = size = 0
    t0 = time.time()

    def deleted(rel):
        st = L.lstat(rel)
        if st is not None:
            ops.append(("rm", rel, None))
            below = L.files(rel) if stat.S_ISDIR(st.st_mode) else []
            files.extend({"path": f, "status": "deleted"} for f in below or [rel])

    todo = [""]
    while todo:
        rel = todo.pop()
        if rel.count("/") >= DEPTH_MAX:
            raise Refused("bad_path", f"the sandbox has folders nested over {DEPTH_MAX} deep; ask the agent to "
                                      "remove them")
        try:
            ufd = U.dir(rel)
        except OSError as e:
            raise Refused("unstable", f"can't read the sandbox's {rel or 'files'} ({e.strerror}); try again when "
                                      "the agent is idle")
        try:
            opaque, present = bool(rel) and _opaque(ufd), set()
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
                        mode = st.st_mode & 0o777
                        if not ldir or mode != lst.st_mode & 0o777:
                            ops.append(("dir", r, [mode, lst is not None and not ldir]))
                        todo.append(r)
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
            if has("HEAD") and (has("commondir") or (has("objects") and has("refs"))):
                raise Refused("nested_repo", f"the sandbox made or changed a bare git repo at {parent or 'the top'} "
                              "(HEAD, objects, refs); its config and hooks could run commands in the real folder, so "
                              "ligand won't merge it. Ask the agent to remove it, or discard the sandbox.")


def _text(R: _Root, rel: str) -> list[str] | None:
    """Lines of a file (a symlink: its target); [] if missing; None if binary, too big or unreadable."""
    try:
        st = R.lstat(rel)
        if st is None:
            return []
        if stat.S_ISLNK(st.st_mode):
            return [f"-> {R.readlink(rel)}\n"]
        if not stat.S_ISREG(st.st_mode):
            return []
        with R.open(rel) as f:
            data = f.read(TEXT_MAX + 1)
        if len(data) > TEXT_MAX or b"\0" in data:
            return None
        return data.decode("utf-8").splitlines(keepends=True)
    except (UnicodeDecodeError, OSError):
        return None


def _overlay_diff(U: _Root, L: _Root, files: list[dict]) -> str:
    """The unified diff of the planned changes; adds insertions/deletions/binary to each of `files`."""
    chunks = []
    for f in files:
        rel = f["path"]
        a = _text(L, rel) if f["status"] != "added" else []
        b = _text(U, rel) if f["status"] != "deleted" else []
        head = f"diff --ligand a/{rel} b/{rel}\n"
        if f["status"] == "modified":   # a change of mode alone is a change too: show it
            x, y = L.lstat(rel), U.lstat(rel)
            if x and y and stat.S_ISREG(x.st_mode) and stat.S_ISREG(y.st_mode) and (x.st_mode ^ y.st_mode) & 0o777:
                head += f"old mode {x.st_mode & 0o100777:o}\nnew mode {y.st_mode & 0o100777:o}\n"
        if a is None or b is None:
            f.update(insertions=0, deletions=0, binary=True)
            chunks.append(head + f"Binary files a/{rel} and b/{rel} differ\n")
            continue
        lines = list(difflib.unified_diff(a, b, "/dev/null" if f["status"] == "added" else f"a/{rel}",
                                          "/dev/null" if f["status"] == "deleted" else f"b/{rel}"))
        f.update(insertions=sum(1 for ln in lines[2:] if ln.startswith("+")),
                 deletions=sum(1 for ln in lines[2:] if ln.startswith("-")), binary=False)
        chunks.append(head + "".join(
            ln if ln.endswith("\n") else ln + "\n\\ No newline at end of file\n" for ln in lines))
    return "".join(chunks)


def _overlay_look(pl: dict) -> tuple[dict, list[dict], str, list[tuple]]:
    """(status, files, diff, ops): one reading of the overlay. The fingerprint covers the ops, contents and modes
    included, so a merge that applies these ops applies what was reviewed."""
    if not os.path.isdir(pl["upper"]):
        raise WsError(f"the overlay {pl['upper']} is gone")
    st = {"state": "active", "workspace": "overlay", "branch": None, "base_rev": None, "target_branch": None,
          "ahead": 0, "behind": 0, "dirty_files": 0, "files": 0, "insertions": 0, "deletions": 0, "pending": True,
          "mergeable": False, "merge_blocker": None, "merge_blocker_code": None, "conflicts": [],
          "skipped_files": [], "fingerprint": None, "refused": False}
    with _Root(pl["upper"]) as U, _Root(pl["root"]) as L:
        try:
            ops, files, skipped = _overlay_plan(U, L)
            _refuse_git(U, L, ops)
            diff = _overlay_diff(U, L, files)
            conflicts = _overlay_conflicts(pl, L, files)
        except (Refused, OSError) as e:
            code = e.code if isinstance(e, Refused) else "unstable"
            why = str(e) if isinstance(e, Refused) else \
                f"files changed or couldn't be read while ligand looked at them ({e}); try again"
            return {**st, "merge_blocker_code": code, "merge_blocker": why, "refused": True}, [], "", []
    blocker = None
    if conflicts:
        blocker = "changed in the real folder since the sandbox was made: " + ", ".join(conflicts[:10]) + \
                  (f" and {len(conflicts) - 10} more" if len(conflicts) > 10 else "")
    seen = json.dumps([ops, [[f["path"], f["status"]] for f in files]])
    st.update(dirty_files=len(files), files=len(files), insertions=sum(f["insertions"] for f in files),
              deletions=sum(f["deletions"] for f in files), pending=bool(files), mergeable=not conflicts,
              merge_blocker=blocker, merge_blocker_code="conflict" if conflicts else None, conflicts=conflicts[:200],
              skipped_files=skipped[:50], fingerprint=hashlib.sha1(seen.encode()).hexdigest() if files else None)
    return st, files, diff, ops


def _overlay_status(pl: dict) -> dict:
    return _overlay_look(pl)[0]


def _apply_op(U: _Root, L: _Root, op: str, rel: str, detail) -> None:
    """One op on the real folder, relative to the fd of the destination's parent. OSError if any folder on the way
    is (now) a symlink or missing, or the sandbox's file isn't the reviewed one; nothing is written then."""
    with L.at(rel) as (d, n):
        if op == "rm":
            return _rm_at(d, n)
        if op == "dir":
            try:
                st = os.stat(n, dir_fd=d, follow_symlinks=False)
                if not stat.S_ISDIR(st.st_mode):
                    if not detail[1]:
                        raise OSError(errno.ENOTDIR, "it was a folder when the diff was made")
                    os.unlink(n, dir_fd=d)   # a file or symlink replaced by a folder: never written through
                    os.mkdir(n, 0o700, dir_fd=d)
            except FileNotFoundError:
                os.mkdir(n, 0o700, dir_fd=d)
            fd = os.open(n, DIR_FLAGS, dir_fd=d)
            try:
                os.fchmod(fd, (os.fstat(fd).st_mode & 0o7000) | detail[0])
            finally:
                os.close(fd)
            return
        tmp = f".ligand-merge-{secrets.token_hex(8)}"
        try:
            if op == "link":
                os.symlink(detail, tmp, dir_fd=d)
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
            os.rename(tmp, n, src_dir_fd=d, dst_dir_fd=d)   # replaces a symlink at n rather than following it
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=d)
            raise


def _overlay_apply(pl: dict, ops: list[tuple], files: list[dict]) -> str | None:
    """Apply the reviewed ops to the real folder, then empty the upper dir. If one fails, stop there and say so:
    the sandbox keeps everything, and what was already applied no longer shows as a change."""
    err, done = None, []
    with _Root(pl["upper"]) as U, _Root(pl["root"]) as L:
        for op, rel, detail in ops:
            try:
                _apply_op(U, L, op, rel, detail)
                done.append(rel)
            except OSError as e:
                err = f"stopped at {rel}: {e.strerror or e} ({len(done)} of {len(ops)} steps were applied)"
                break
        base, applied = _read_manifest(pl), set(done)   # the real folder holds these versions now: the new base
        for f in files:
            parts = f["path"].split("/")
            if not any("/".join(parts[:i]) in applied for i in range(1, len(parts) + 1)):
                continue
            if err and f["path"] not in applied and f["status"] != "deleted":
                continue
            try:
                st = _fstate(L, f["path"])
            except OSError:
                st = None   # no record: a later change there counts as a conflict (fail closed)
            if st is None:
                base.pop(f["path"], None)
            else:
                base[f["path"]] = st
    _write_manifest(os.path.dirname(pl["upper"]), base)
    if not err:
        _empty(pl["upper"])
        _empty(pl["work"])
    return err


def _rm_onexc(fn, p, exc):
    """overlayfs leaves work/work with mode 000: make it removable and retry."""
    try:   # never through a symlink (a sandbox's clone is removed with this too)
        if not os.path.islink(os.path.dirname(p)):
            os.chmod(os.path.dirname(p), 0o700)
        if not os.path.islink(p):
            os.chmod(p, 0o700)
    except OSError:
        pass
    if os.path.isdir(p) and not os.path.islink(p):
        shutil.rmtree(p, ignore_errors=True)
    else:
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass


def _rmtree(p: str) -> None:
    if os.path.lexists(p):
        if sys.version_info >= (3, 12):
            shutil.rmtree(p, onexc=_rm_onexc)
        else:
            shutil.rmtree(p, onerror=_rm_onexc)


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
            st, files, diff, _ = _overlay_look(pl)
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
            st, files, diff, ops = _overlay_look(pl)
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
            err = _overlay_apply(pl, ops, files)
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
                        "conflicts": st["conflicts"], "status": st})
        tr = _truncated(len(_diff_text(S["gd"], _diff_pair(st))), force_truncated)
        if tr:
            return _ok({**tr, "status": st})
        facts = _clone_facts(pl, S, st["target_rev"])
        commit = _squash(pl, S, st, title, facts["subjects"], "ligand: merge session")
        incoming = f"refs/ligand-incoming/{handle}"
        _fetch(pl, S, commit, incoming)
        try:   # a fast-forward of the reviewed tip only; filters off for the checkout of sandbox-made files
            r = _git(["merge", "--ff-only", "-q", commit], **CN, conf=_no_filters(CN), check=False, timeout=600)
        finally:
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


def _ws_discard(ctx: T.Ctx, placement: dict, handle: str = "") -> T.ToolResult:
    """Remove the session's workspace, keeping everything recoverable (nothing in ligand deletes work):
    worktree: the clone's files (uncommitted ones included) are kept as one squashed commit on top of the base
    it forked from, fetched into the canonical repo as refs/ligand-discarded/<handle> (never the agent's
    commits); then the clone and its shadow are removed. Recover with
    `git branch <name> refs/ligand-discarded/<handle>`. If that can't be made (a refused or timed-out snapshot:
    nothing an agent leaves there can block a discard), the clone itself is moved to
    ~/.cache/ligand/trash/<time>-<handle> instead and `kept_error` says why.
    overlay: the overlay dir (upper = the changes, base.json) moves to ~/.cache/ligand/trash/<time>-<handle>."""
    import time as _time
    pl = placement
    stamp = _time.strftime("%Y%m%d-%H%M%S", _time.gmtime())
    try:
        if pl["workspace"] == "overlay":
            ov = os.path.dirname(pl["upper"])
            trash = os.path.join(SB.private_dir(os.path.join(SB.CACHE_ROOT, "trash")),
                                 f"{stamp}-{handle or os.path.basename(ov)}")
            if os.path.isdir(ov):
                os.rename(ov, trash)
            return _ok({"discarded": True, "branch_rev": None, "kept_ref": None, "kept_rev": None, "trash": trash})
        branch = pl["branch"]
        handle = handle or branch.split("/", 1)[1]
        kept_ref, head, keep, why, trash = f"refs/ligand-discarded/{handle}", None, None, None, None
        if os.path.lexists(pl["root"]):
            try:
                S = _shadow(pl)
                tgt = _out(["rev-parse", "HEAD"], **_canon(pl))
                facts = _clone_facts(pl, S, tgt)
                head, base = facts["head"], facts["base"] or pl["base_rev"]
                tree, _ = _snapshot(pl, S, base)
                keep = _squash(pl, S, {"result_tree": tree, "target_rev": base}, "", facts["subjects"],
                               "ligand: discarded work of session")
                _fetch(pl, S, keep, kept_ref)
            except (WsError, OSError, Refused, ValueError) as e:
                keep, why = None, str(e)[:500]
            if why:   # the human's decision stands whatever the agent left there: the clone goes to the trash whole
                trash = os.path.join(SB.private_dir(os.path.join(SB.CACHE_ROOT, "trash")), f"{stamp}-{handle}")
                os.rename(pl["root"], trash)
            else:
                _rmtree(pl["root"])
        _rmtree(pl["shadow"])
        _rmtree(os.path.join(os.path.expanduser(SB.CACHE_ROOT), "probes", handle))
        return _ok({"discarded": True, "branch_rev": head, "kept_ref": kept_ref if keep else None,
                    "kept_rev": keep, "trash": trash,
                    "kept_error": why and f"no squashed ref was kept ({why}); the clone is in {trash}"})
    except (WsError, OSError, ValueError, KeyError) as e:
        return T.ToolResult(False, str(e), "error")


def _locked(fn):
    """One worktree operation at a time per sandbox; a lock that can't be taken is an error, never a hang."""
    def run(ctx, placement, *a, **kw):
        try:
            with _Lock(placement):
                return fn(ctx, placement, *a, **kw)
        except OSError as e:
            return T.ToolResult(False, f"couldn't lock the sandbox: {e}", "error")
    run.__doc__ = fn.__doc__
    return run


ws_diff, ws_merge, ws_discard = _locked(_ws_diff), _locked(_ws_merge), _locked(_ws_discard)


INTERNAL = {"ws_create": ws_create, "ws_status": ws_status, "ws_diff": ws_diff, "ws_merge": ws_merge,
            "ws_discard": ws_discard}
