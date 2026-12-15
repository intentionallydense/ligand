"""Sandbox workspaces, worker side (internal tools; run as the session user, OUTSIDE any sandbox).

Two kinds (docs/wire.md, Sandboxes):
- worktree (the wire name; it is a private clone): the folder is in a git repo. `git clone --shared --no-checkout`
  of the repo into ~/.cache/ligand/sandboxes/<handle> (the repo's objects via alternates, read-only), branch
  ligand/<handle> checked out at the repo's current HEAD; the session works in the matching subdirectory. The
  sandbox writes only its clone; the canonical .git is mounted read-only, nothing in it writable.
- overlay: any other folder. Tools see the real folder through a kernel overlay that bwrap mounts per call
  (--overlay-src/--overlay); writes land in ~/.cache/ligand/overlays/<handle>/upper. Merge = apply the upper dir
  (files, symlinks, whiteouts, opaque dirs) to the real folder, then empty it.

The clone's .git (config included) is the sandbox's to write, so no git ligand runs ever opens it as a repository:
repo-local config can name code to run (filter/diff/merge drivers, hooks, fsmonitor, include.path, ...) and there
is no way to switch it off wholesale. Instead each sandbox has a ligand-owned "shadow": a bare repo in
~/.cache/ligand/shadows/<handle> (never mounted in any sandbox) with ligand's own config and an index, whose
alternates are the clone's objects and the canonical repo's. Status, diff, snapshots of uncommitted work and trial
merges run there (--git-dir=<shadow> --work-tree=<clone>); the clone's branch tip is read as a plain file (never
through a symlink). Merge = snapshot the clone's files (a commit in the shadow), fetch it from the shadow into the
canonical repo (fsck on, so every object is hash-checked), check it is what was reviewed, `git merge --no-ff`.
Nothing here deletes anything except ws_discard, which only a human can trigger.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile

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
    return T.ToolResult(True, json.dumps(obj, ensure_ascii=False), "ok")


def _git(args: list, cwd: str | None = None, gd: str | None = None, wt: str | None = None, env: dict | None = None,
         check: bool = True, conf: list | None = None) -> subprocess.CompletedProcess:
    argv = ["git", *SAFE_GIT, *(conf or [])]
    if gd:
        argv += ["--git-dir", gd]
    if wt:
        argv += ["--work-tree", wt]
    e = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}   # nothing inherited steers git
    e.update(SAFE_ENV)
    e.update(env or {})
    r = subprocess.run(argv + args, cwd=cwd or wt or "/", env=e, capture_output=True, text=True)
    if check and r.returncode:
        raise WsError((r.stderr.strip() or r.stdout.strip() or f"git {args[0]} failed")[-2000:])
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
    clone = os.path.join(SB.private_dir(os.path.join(cache, "sandboxes")), handle)
    shadow = os.path.join(SB.private_dir(os.path.join(cache, "shadows")), handle)
    branch = f"ligand/{handle}"
    for p in (clone, shadow):
        if os.path.lexists(p):
            raise WsError(f"{p} already exists")
    try:
        # From the common .git itself (it's what the sandbox can see, read-only: the clone's `origin`). No template
        # (no hooks, not even samples); the files ref format, which ligand reads as plain files (_clone_ref).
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
            f.write(os.path.join(clone, ".git", "objects") + "\n" + os.path.join(common, "objects") + "\n")
        _git(["read-tree", head], gd=shadow, wt=clone)   # the shadow's index (stat cache for snapshots)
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


def _open_nf(p: str):
    """Read a file a sandbox may have written: never through a symlink, never a fifo/device."""
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(f"{p} is not a regular file")
    return os.fdopen(fd, "rb")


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
    return {"gd": pl["shadow"], "wt": pl["root"]}


def _clone_file(pl: dict, rel: str) -> str | None:
    """A file in the clone's .git, read as data: every path component opened without following symlinks (the
    sandbox can write all of it). None if it doesn't exist."""
    parts = rel.split("/")
    if any(x in ("", ".", "..") for x in parts):
        raise WsError(f"bad ref path {rel!r}")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(os.path.join(pl["root"], ".git"), flags | os.O_DIRECTORY)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise WsError(f"the sandbox's .git isn't a plain directory ({e.strerror})")
    try:
        for part in parts[:-1]:
            nfd = os.open(part, flags | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = nfd
        ffd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise WsError(f"can't read {rel} in the sandbox ({e.strerror}); refusing to go on")
    finally:
        os.close(fd)
    with os.fdopen(ffd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise WsError(f"{rel} in the sandbox isn't a regular file")
        return f.read(1 << 24).decode(errors="replace")


def _clone_ref(pl: dict, ref: str) -> str | None:
    """The commit id a ref in the clone points at (loose file, else packed-refs), or None."""
    v = _clone_file(pl, ref)
    if v is not None:
        v = v.strip()
        if not SHA.fullmatch(v):
            raise WsError(f"{ref} in the sandbox isn't a plain commit id")
        return v
    for line in (_clone_file(pl, "packed-refs") or "").splitlines():
        sha, _, name = line.partition(" ")
        if name == ref and SHA.fullmatch(sha):
            return sha
    return None


def _tip(pl: dict, S: dict) -> str:
    """The sandbox branch's commit, checked to exist (in the clone's objects or the canonical repo's)."""
    tip = _clone_ref(pl, f"refs/heads/{pl['branch']}")
    if not tip:
        raise WsError(f"the sandbox's branch {pl['branch']} is gone (or isn't in a format ligand reads)")
    if _git(["cat-file", "-e", f"{tip}^{{commit}}"], gd=S["gd"], check=False).returncode:
        raise WsError(f"the sandbox's branch {pl['branch']} points at a commit that doesn't exist")
    return tip


def _snapshot(pl: dict, S: dict, tip: str, msg: str | None = None) -> tuple[str, str]:
    """(tree, commit) of the clone's files as they are now, uncommitted and untracked (not ignored) files
    included: `git add -A` into a copy of the shadow's index (never the clone's). commit == tip when clean.
    The uncommitted-work commit (author: the session) is made in the shadow and reused while tip and files stay
    the same, so a merged snapshot reads as merged. msg: a one-off commit with that message instead."""
    with tempfile.TemporaryDirectory(prefix="snap-", dir=S["gd"]) as td:
        idx = os.path.join(td, "index")
        if os.path.exists(os.path.join(S["gd"], "index")):
            shutil.copyfile(os.path.join(S["gd"], "index"), idx)
        env = {"GIT_INDEX_FILE": idx}
        _git(["read-tree", "--reset", tip], **S, env=env)   # one tree: stat info kept where content matches
        _git(["add", "-A"], **S, env=env)
        tree = _out(["write-tree"], **S, env=env)
        os.replace(idx, os.path.join(S["gd"], "index"))
    if tree == _out(["rev-parse", f"{tip}^{{tree}}"], gd=S["gd"]):
        return tree, tip
    handle = pl["branch"].split("/", 1)[1]
    if msg is None:
        old = _git(["rev-parse", "-q", "--verify", "refs/ligand/snapshot"], gd=S["gd"], check=False).stdout.strip()
        if old and _out(["log", "-1", "--format=%T %P", old], gd=S["gd"]) == f"{tree} {tip}":
            return tree, old
    env, conf = _identity(_canon(pl)["wt"], handle)
    text = msg or (f"ligand: uncommitted work from session {handle}\n\nCommitted by ligand from the files in the "
                   f"sandbox.\n\nLigand-Session: {pl.get('session', '')}")
    commit = _out(["commit-tree", tree, "-p", tip, "-m", text], gd=S["gd"], env=env, conf=conf)
    if msg is None:
        _git(["update-ref", "refs/ligand/snapshot", commit], gd=S["gd"])
    return tree, commit


def _fetch(pl: dict, S: dict, rev: str, ref: str) -> None:
    """Bring `rev` (and what it needs) into the canonical repo as `ref`, from the shadow (ligand's config, never
    the clone's), with every received object checked; refuse if what arrived isn't `rev`."""
    CN = _canon(pl)
    _git(["update-ref", "refs/ligand/out", rev], gd=S["gd"])
    _git(["fetch", "-q", "--no-tags", "--no-write-fetch-head", "--no-auto-gc", "--no-recurse-submodules",
          S["gd"], f"+refs/ligand/out:{ref}"], **CN,
         conf=["-c", "fetch.fsckObjects=true", "-c", "protocol.file.allow=always"])
    got = _out(["rev-parse", "-q", "--verify", ref], **CN)
    if got != rev:
        _git(["update-ref", "-d", ref], **CN, check=False)
        raise WsError(f"fetched {got[:12]} instead of {rev[:12]}; nothing merged")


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


def _worktree_status(pl: dict) -> dict:
    S = _shadow(pl)
    gd, branch = S["gd"], pl["branch"]
    CN = _canon(pl)
    head = _tip(pl, S)
    on_branch = (_clone_file(pl, "HEAD") or "").strip() == f"ref: refs/heads/{branch}"
    tgt_branch = _git(["symbolic-ref", "--short", "-q", "HEAD"], **CN, check=False).stdout.strip() or None
    tgt = _out(["rev-parse", "HEAD"], **CN)
    tree, snap = _snapshot(pl, S, head)
    base = _git(["merge-base", tgt, snap], gd=gd, check=False).stdout.strip() or None
    ahead = int(_out(["rev-list", "--count", f"{tgt}..{head}"], gd=gd))
    behind = int(_out(["rev-list", "--count", f"{snap}..{tgt}"], gd=gd))
    dirty = len([p for p in _git(["diff", *NO_DRIVERS, "--name-only", "--no-renames", "-z", head, tree],
                                 gd=gd).stdout.split("\0") if p])
    files = _numstat(gd, base, tree) if base else []
    pending = int(_out(["rev-list", "--count", f"{tgt}..{snap}"], gd=gd)) > 0   # not yet in the canonical branch
    blocker, code, conflicts = None, None, []
    if not on_branch:
        code, blocker = "not_on_branch", (f"the sandbox isn't on {branch}; ask the agent to check it out")
    elif not tgt_branch:
        code, blocker = "detached", "the canonical checkout isn't on a branch (detached HEAD)"
    elif _git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], **CN, check=False).returncode == 0:
        code, blocker = "canonical_dirty", "the canonical checkout has a merge in progress"
    elif _out(["status", "--porcelain", "--untracked-files=no"], **CN):
        code, blocker = "canonical_dirty", "the canonical checkout has uncommitted changes"
    elif base is None:
        code, blocker = "unrelated", f"{branch} shares no history with {tgt_branch}"
    elif pending:   # a trial merge in the shadow's object store only: nothing checked out changes
        r = _git(["merge-tree", "--write-tree", "--name-only", "--no-messages", tgt, snap], gd=gd, check=False)
        if r.returncode == 1:
            conflicts = [ln for ln in r.stdout.split("\n")[1:] if ln][:200]
            code = "conflict"
            blocker = f"conflicts with {tgt_branch}: " + ", ".join(conflicts[:10]) + \
                      (f" and {len(conflicts) - 10} more" if len(conflicts) > 10 else "") + \
                      " (ask the agent to rebase onto it)"
        elif r.returncode != 0:   # e.g. git < 2.38: unknown; the real merge will tell
            code, blocker = "unknown", f"git merge-tree failed: {r.stderr.strip()[:300]}"
    return {"state": "active", "workspace": "worktree", "branch": branch, "base_rev": base,
            "target_branch": tgt_branch, "target_rev": tgt, "head_rev": head, "ahead": ahead, "behind": behind,
            "dirty_files": dirty, "files": len(files), "insertions": sum(f["insertions"] for f in files),
            "deletions": sum(f["deletions"] for f in files), "pending": pending,
            "mergeable": blocker is None, "merge_blocker": blocker, "merge_blocker_code": code,
            "conflicts": conflicts, "tree": tree, "snapshot_rev": snap,
            # what a review saw: the content a merge would bring, and where it would be measured from
            "fingerprint": hashlib.sha1(f"{base}:{tree}".encode()).hexdigest()}


# ---- overlay base record (conflict check) ------------------------------------------------------------------
def _fstate(p: str, with_sha: bool = True) -> list | None:
    """[size, mtime_ns, sha256 | link target] of a file or symlink; None if missing or a directory."""
    import hashlib
    try:
        st = os.lstat(p)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):
        return [0, 0, "link:" + os.readlink(p)]
    if not stat.S_ISREG(st.st_mode):
        return None
    h = None
    if with_sha:
        d = hashlib.sha256()
        with _open_nf(p) as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                d.update(chunk)
        h = d.hexdigest()
    return [st.st_size, st.st_mtime_ns, h]


def _manifest(src: str) -> dict:
    """{rel path: [size, mtime_ns, sha]} of every file and symlink under the real folder (dir symlinks not followed)."""
    out = {}
    for dp, dns, fns in os.walk(src):
        links = [d for d in dns if os.path.islink(os.path.join(dp, d))]
        dns[:] = [d for d in dns if d not in links]
        for n in fns + links:
            p = os.path.join(dp, n)
            st = _fstate(p)
            if st is not None:
                out[os.path.relpath(p, src)] = st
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


def _overlay_conflicts(pl: dict, files: list[dict]) -> list[str]:
    """Touched paths whose real-folder version differs from the one recorded when the overlay was made."""
    base, out = _read_manifest(pl), []
    for f in files:
        rel = f["path"]
        then, now_ = base.get(rel), _fstate(os.path.join(pl["root"], rel), with_sha=False)
        if then is None and now_ is None:
            continue
        if then is None or now_ is None or then[0] != now_[0]:
            out.append(rel)
        elif then[1] != now_[1]:   # same size, new mtime: the content decides
            if _fstate(os.path.join(pl["root"], rel))[2] != then[2]:
                out.append(rel)
        elif str(then[2]).startswith("link:") and _fstate(os.path.join(pl["root"], rel))[2] != then[2]:
            out.append(rel)
    return out


# ---- overlay internals ----------------------------------------------------------------------------------
def _xattr(p: str, name: str) -> bytes | None:
    try:
        return os.getxattr(p, name, follow_symlinks=False)
    except (OSError, AttributeError):
        return None


def _whiteout(p: str, st: os.stat_result) -> bool:
    """Kernel overlay whiteout (0/0 char device, or an xattr-marked file on newer kernels)."""
    if stat.S_ISCHR(st.st_mode) and st.st_rdev == 0:
        return True
    return stat.S_ISREG(st.st_mode) and st.st_size == 0 and any(
        _xattr(p, f"{ns}.overlay.whiteout") is not None for ns in ("user", "trusted"))


def _opaque(d: str) -> bool:
    return os.path.lexists(os.path.join(d, ".wh..wh..opq")) or any(
        _xattr(d, f"{ns}.overlay.opaque") == b"y" for ns in ("user", "trusted"))


def _real_dir(p: str) -> bool:
    return os.path.isdir(p) and not os.path.islink(p)


def _same(up: str, lp: str, st: os.stat_result) -> bool:
    try:
        lst = os.lstat(lp)
    except OSError:
        return False
    if stat.S_IFMT(st.st_mode) != stat.S_IFMT(lst.st_mode):
        return False
    if stat.S_ISLNK(st.st_mode):
        return os.readlink(up) == os.readlink(lp)
    if stat.S_ISREG(st.st_mode):
        if st.st_size != lst.st_size or stat.S_IMODE(st.st_mode) != stat.S_IMODE(lst.st_mode):
            return False
        with _open_nf(up) as a, _open_nf(lp) as b:
            while True:
                x, y = a.read(1 << 20), b.read(1 << 20)
                if x != y:
                    return False
                if not x:
                    return True
    return True


def _lower_files(lp: str, rel: str) -> list[str]:
    """The files (and symlinks) a deletion of `rel` removes from the real folder, for the per-file list."""
    if not _real_dir(lp):
        return [rel]
    out = []
    for dp, dns, fns in os.walk(lp):
        links = [d for d in dns if os.path.islink(os.path.join(dp, d))]
        dns[:] = [d for d in dns if d not in links]
        out += [os.path.join(rel, os.path.relpath(os.path.join(dp, f), lp)) for f in sorted(fns + links)]
    return out or [rel]


def _overlay_plan(upper: str, lower: str) -> tuple[list[tuple[str, str]], list[dict]]:
    """Ops to apply the upper dir to the real folder, in order: ("rm" | "dir" | "file" | "link", rel path),
    and the per-file change list [{path, status}]."""
    ops: list[tuple[str, str]] = []
    files: list[dict] = []

    def deleted(rel):
        lp = os.path.join(lower, rel)
        if os.path.lexists(lp):
            ops.append(("rm", rel))
            files.extend({"path": f, "status": "deleted"} for f in _lower_files(lp, rel))

    def walk(rel):
        ud, ld = os.path.join(upper, rel), os.path.join(lower, rel)
        names = sorted(os.listdir(ud))
        present, whited = set(), set()
        for n in names:
            if n == ".wh..wh..opq":
                continue
            if n.startswith(".wh."):
                whited.add(n[4:])
                deleted(os.path.join(rel, n[4:]))
                continue
            up, r = os.path.join(ud, n), os.path.join(rel, n)
            st = os.lstat(up)
            if _whiteout(up, st):
                whited.add(n)
                deleted(r)
                continue
            present.add(n)
            lp = os.path.join(ld, n)
            if stat.S_ISDIR(st.st_mode):
                if os.path.lexists(lp) and not _real_dir(lp):
                    files.append({"path": r, "status": "deleted"})   # a file or link replaced by a directory
                if not _real_dir(lp) or stat.S_IMODE(st.st_mode) != stat.S_IMODE(os.lstat(lp).st_mode):
                    ops.append(("dir", r))
                walk(r)
            elif stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
                if not _same(up, lp, st):
                    if _real_dir(lp):
                        deleted(r)
                    ops.append(("link" if stat.S_ISLNK(st.st_mode) else "file", r))
                    files.append({"path": r, "status": "modified" if os.path.lexists(lp) else "added"})
        if rel and _opaque(ud) and _real_dir(ld):   # an opaque dir hides everything below it in the real folder
            for n in sorted(os.listdir(ld)):
                if n not in present and n not in whited:
                    deleted(os.path.join(rel, n))
    walk("")
    return ops, files


def _text(p: str) -> list[str] | None:
    try:
        if os.path.islink(p):
            return [f"-> {os.readlink(p)}\n"]
        if not os.path.isfile(p):
            return []
        if os.path.getsize(p) > TEXT_MAX:
            return None
        with _open_nf(p) as f:
            data = f.read()
        if b"\0" in data:
            return None
        return data.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return None
    except OSError:
        return []


def _overlay_diff(pl: dict) -> tuple[list[dict], str]:
    _, files = _overlay_plan(pl["upper"], pl["root"])
    chunks = []
    for f in files:
        rel = f["path"]
        a = _text(os.path.join(pl["root"], rel)) if f["status"] != "added" else []
        b = _text(os.path.join(pl["upper"], rel)) if f["status"] != "deleted" else []
        if a is None or b is None:
            f.update(insertions=0, deletions=0, binary=True)
            chunks.append(f"Binary files a/{rel} and b/{rel} differ\n")
            continue
        lines = list(difflib.unified_diff(a, b, "/dev/null" if f["status"] == "added" else f"a/{rel}",
                                          "/dev/null" if f["status"] == "deleted" else f"b/{rel}"))
        f.update(insertions=sum(1 for ln in lines[2:] if ln.startswith("+")),
                 deletions=sum(1 for ln in lines[2:] if ln.startswith("-")), binary=False)
        chunks.append(f"diff --ligand a/{rel} b/{rel}\n" + "".join(
            ln if ln.endswith("\n") else ln + "\n\\ No newline at end of file\n" for ln in lines))
    return files, "".join(chunks)


def _overlay_status(pl: dict) -> dict:
    if not os.path.isdir(pl["upper"]):
        raise WsError(f"the overlay {pl['upper']} is gone")
    files, diff = _overlay_diff(pl)
    import hashlib
    conflicts = _overlay_conflicts(pl, files)
    blocker = None
    if conflicts:
        blocker = "changed in the real folder since the sandbox was made: " + ", ".join(conflicts[:10]) + \
                  (f" and {len(conflicts) - 10} more" if len(conflicts) > 10 else "")
    return {"state": "active", "workspace": "overlay", "branch": None, "base_rev": None, "target_branch": None,
            "ahead": 0, "behind": 0, "dirty_files": len(files), "files": len(files),
            "insertions": sum(f["insertions"] for f in files), "deletions": sum(f["deletions"] for f in files),
            "pending": bool(files), "mergeable": not conflicts, "merge_blocker": blocker,
            "merge_blocker_code": "conflict" if conflicts else None, "conflicts": conflicts[:200],
            "fingerprint": _overlay_fingerprint(pl, files) if files else None}


def _overlay_apply(pl: dict) -> int:
    upper, lower = pl["upper"], pl["root"]
    ops, files = _overlay_plan(upper, lower)
    for op, rel in ops:
        up, t = os.path.join(upper, rel), os.path.join(lower, rel)
        if op == "rm":
            if _real_dir(t):
                shutil.rmtree(t)
            elif os.path.lexists(t):
                os.unlink(t)
        elif op == "dir":
            if os.path.lexists(t) and not _real_dir(t):
                os.unlink(t)   # a file or symlink replaced by a directory: never write through the link
            os.makedirs(t, exist_ok=True)
            os.chmod(t, stat.S_IMODE(os.lstat(up).st_mode))
        else:
            if _real_dir(t):
                shutil.rmtree(t)
            tmp = os.path.join(os.path.dirname(t), f".ligand-merge-{os.getpid()}-{os.path.basename(t)}"[:250])
            if os.path.lexists(tmp):
                os.unlink(tmp)
            if op == "link":
                os.symlink(os.readlink(up), tmp)
            else:
                shutil.copy2(up, tmp, follow_symlinks=False)
            os.replace(tmp, t)   # replaces a symlink at t rather than following it
    base = _read_manifest(pl)   # the real folder now holds these versions: they are the new base
    for f in files:
        st = _fstate(os.path.join(lower, f["path"]))
        if st is None:
            base.pop(f["path"], None)
        else:
            base[f["path"]] = st
    _write_manifest(os.path.dirname(upper), base)
    _empty(upper)
    _empty(pl["work"])
    return len(files)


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


def _empty(d: str) -> None:
    for n in os.listdir(d) if os.path.isdir(d) else []:
        p = os.path.join(d, n)
        if _real_dir(p):
            _rmtree(p)
        else:
            os.unlink(p)


# ---- internal tools -------------------------------------------------------------------------------------
def status(pl: dict) -> dict:
    return _worktree_status(pl) if pl["workspace"] == "worktree" else _overlay_status(pl)


def ws_status(ctx: T.Ctx, placement: dict) -> T.ToolResult:
    try:
        return _ok(status(placement))
    except (WsError, OSError, ValueError) as e:
        return T.ToolResult(False, str(e), "error")


def ws_diff(ctx: T.Ctx, placement: dict) -> T.ToolResult:
    """{"files": [{path, status, insertions, deletions, binary}], "diff": unified text, "truncated", "base_rev"}:
    everything a merge would bring, uncommitted work included, against the merge base with the canonical branch."""
    pl = placement
    try:
        if pl["workspace"] == "worktree":
            st = _worktree_status(pl)
            gd = _shadow(pl)["gd"]
            files, diff = [], ""
            if st["base_rev"]:
                files = _numstat(gd, st["base_rev"], st["tree"])
                diff = _git(["diff", "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv", st["base_rev"],
                             st["tree"]], gd=gd).stdout
        else:
            st = _overlay_status(pl)
            files, diff = _overlay_diff(pl)
    except (WsError, OSError, ValueError) as e:
        return T.ToolResult(False, str(e), "error")
    return _ok({"base_rev": st["base_rev"], "target_branch": st["target_branch"], "head_rev": st.get("head_rev"),
                "fingerprint": st["fingerprint"], "files": files,
                "diff": diff[:DIFF_MAX], "truncated": len(diff) > DIFF_MAX, "status": st})


def _moved(st: dict, expect: str | None) -> dict | None:
    if expect is not None and st["fingerprint"] != expect:
        return {"merged": False, "reason": "changed_since_review", "conflicts": [], "status": st,
                "error": "the sandbox changed since that diff was loaded; review the new diff, then merge"}
    return None


def ws_merge(ctx: T.Ctx, placement: dict, handle: str, session: str, title: str = "",
             expect: str | None = None) -> T.ToolResult:
    """Merge the session's work into the canonical copy. {"merged": true, ...} or {"merged": false, "reason",
    "error", "conflicts"} (the server answers 409); a ToolResult error means something broke.
    expect: the fingerprint the reviewed diff had; anything else is refused (changed_since_review)."""
    pl = placement
    try:
        if pl["workspace"] == "overlay":
            st = _overlay_status(pl)
            if not st["pending"]:
                return _ok({"merged": False, "reason": "nothing_to_merge", "error": "no changes to merge"})
            if _moved(st, expect):
                return _ok(_moved(st, expect))
            if st["conflicts"]:   # never let the sandbox's version silently overwrite a newer real file
                return _ok({"merged": False, "reason": "conflict", "conflicts": st["conflicts"], "status": st,
                            "error": st["merge_blocker"] + ". Nothing was copied; reconcile those files (or ask "
                                     "the agent to redo them on top of the new versions), then merge again."})
            n = _overlay_apply(pl)
            return _ok({"merged": True, "files": n, "status": _overlay_status(pl)})
        st = _worktree_status(pl)
        S, CN, branch = _shadow(pl), _canon(pl), pl["branch"]
        handle = handle or branch.split("/", 1)[1]
        if not st["pending"]:
            return _ok({"merged": False, "reason": "nothing_to_merge", "error": "no changes to merge"})
        if _moved(st, expect):
            return _ok(_moved(st, expect))
        if st["merge_blocker_code"] not in (None, "conflict", "unknown"):
            return _ok({"merged": False, "reason": st["merge_blocker_code"], "error": st["merge_blocker"],
                        "conflicts": []})
        snap = st["snapshot_rev"]   # exactly what was reviewed: its tree is the fingerprinted one
        commit = snap if snap != st["head_rev"] else None
        incoming = f"refs/ligand-incoming/{handle}"
        _fetch(pl, S, snap, incoming)
        try:
            ident = _identity(pl["repo"], handle)
            msg = f"ligand: merge session {handle}" + (f" ({title})" if title else "") + \
                  f"\n\nLigand-Session: {session}"
            r = _git(["merge", "--no-ff", "--no-edit", "-m", msg, snap], **CN, conf=ident[1], check=False)
            if r.returncode:
                conflicts = [p for p in _git(["diff", *NO_DRIVERS, "--name-only", "--diff-filter=U"], **CN,
                                             check=False).stdout.splitlines() if p]
                if _git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], **CN, check=False).returncode == 0:
                    _git(["merge", "--abort"], **CN, check=False)
                detail = (r.stdout + r.stderr).strip()[-1500:]
                return _ok({"merged": False, "reason": "conflict" if conflicts else "merge_failed",
                            "error": (f"merging {branch} into {st['target_branch']} conflicts in "
                                      + ", ".join(conflicts[:20]) if conflicts else f"git merge failed: {detail}")
                            + "; the canonical checkout was left as it was. Ask the agent to rebase onto "
                              f"{st['target_branch']} in its sandbox (`git fetch origin`, then rebase onto "
                              f"origin/{st['target_branch']}).",
                            "conflicts": conflicts, "commit_rev": commit, "status": _worktree_status(pl)})
        finally:
            _git(["update-ref", "-d", incoming], **CN, check=False)
        return _ok({"merged": True, "merge_rev": _out(["rev-parse", "HEAD"], **CN), "commit_rev": commit,
                    "target_branch": st["target_branch"], "status": _worktree_status(pl)})
    except (WsError, OSError, ValueError) as e:
        return T.ToolResult(False, str(e), "error")


def ws_discard(ctx: T.Ctx, placement: dict, handle: str = "") -> T.ToolResult:
    """Remove the session's workspace, keeping everything recoverable (nothing in ligand deletes work):
    worktree: the work, uncommitted files included, is committed (a snapshot commit, not on any branch), fetched
    into the canonical repo as refs/ligand-discarded/<handle>; then the clone and its shadow are removed. Recover
    with `git branch <name> refs/ligand-discarded/<handle>`.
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
        kept_ref, rev, keep = f"refs/ligand-discarded/{handle}", None, None
        if os.path.lexists(pl["root"]):
            S = _shadow(pl)
            try:
                rev = _tip(pl, S)
                _, keep = _snapshot(pl, S, rev, f"ligand: work of session {handle} when it was discarded "
                                                "(uncommitted files included)")
                _fetch(pl, S, keep, kept_ref)
            except (WsError, OSError) as e:   # broken clone: keep the branch tip at least
                try:
                    if not rev:
                        raise
                    _fetch(pl, S, rev, kept_ref)
                    keep = rev
                except (WsError, OSError):
                    raise WsError(f"couldn't keep the sandbox's work before discarding it ({e}); nothing removed")
        _rmtree(pl["root"])
        _rmtree(pl["shadow"])
        return _ok({"discarded": True, "branch_rev": rev, "kept_ref": kept_ref if keep else None,
                    "kept_rev": keep, "trash": None})
    except (WsError, OSError, ValueError, KeyError) as e:
        return T.ToolResult(False, str(e), "error")


def _overlay_fingerprint(pl: dict, files: list[dict]) -> str:
    """Hash of every change's path, kind and upper-dir content (binary files included)."""
    import hashlib
    h = hashlib.sha1()
    for f in files:
        st = _fstate(os.path.join(pl["upper"], f["path"])) if f["status"] != "deleted" else None
        h.update(f"{f['path']}\0{f['status']}\0{st[2] if st else ''}\n".encode())
    return h.hexdigest()


INTERNAL = {"ws_create": ws_create, "ws_status": ws_status, "ws_diff": ws_diff, "ws_merge": ws_merge,
            "ws_discard": ws_discard}
