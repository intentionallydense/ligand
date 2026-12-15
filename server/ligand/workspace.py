"""Sandbox workspaces, worker side (internal tools; run as the session user, OUTSIDE any sandbox).

Two kinds (docs/wire.md, Sandboxes):
- worktree: the folder is in a git repo. `git worktree add -b ligand/<handle>` from the repo's current HEAD into
  ~/.cache/ligand/worktrees/<handle>; the session works in the matching subdirectory. Merge = commit leftovers in
  the worktree, then `git merge --no-ff` into the branch the canonical checkout is on.
- overlay: any other folder. Tools see the real folder through a kernel overlay that bwrap mounts per call
  (--overlay-src/--overlay); writes land in ~/.cache/ligand/overlays/<handle>/upper. Merge = apply the upper dir
  (files, symlinks, whiteouts, opaque dirs) to the real folder, then empty it.

Every git command here runs with hooks and fsmonitor off and, for the worktree, explicit --git-dir/--work-tree from
the stored placement (never the worktree's own .git file), after checking the worktree's gitdir still points at the
repo: the sandbox can write the worktree, and nothing in it may get to run code out here.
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
# fsmonitor, no attributes file, no system or global config (env below), and the only config left is the repo's
# own ($GIT_COMMON_DIR/config, and config.worktree), which the sandbox can't write (read-only binds). Checked-in
# .gitattributes can name a filter driver, but only configured drivers run. Repos are always given explicitly
# (--git-dir/--work-tree from the placement recorded at creation), never discovered from a path.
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
    if os.path.isfile(os.path.join(common, "reftable")) or os.path.isdir(os.path.join(common, "reftable")):
        raise WsError("repos with the reftable ref format aren't supported yet")
    wt = os.path.join(cache, "worktrees", handle)
    branch = f"ligand/{handle}"
    if os.path.lexists(wt):
        raise WsError(f"{wt} already exists")
    if _git(["show-ref", "--verify", "-q", f"refs/heads/{branch}"], cwd=top, check=False).returncode == 0:
        raise WsError(f"branch {branch} already exists")
    os.makedirs(os.path.dirname(wt), mode=0o700, exist_ok=True)
    _git(["worktree", "add", "-q", "-b", branch, wt, head], cwd=top)
    gitdirs = os.path.join(cache, "gitdirs")
    wgd = os.path.join(gitdirs, handle)
    try:
        reg = os.path.realpath(_out(["rev-parse", "--absolute-git-dir"], cwd=wt))   # common/worktrees/<id>
        for d in ("refs/heads/ligand", "logs/refs/heads/ligand", "objects"):
            os.makedirs(os.path.join(common, d), exist_ok=True)
        # The worktree's own git dir (HEAD, index, logs: what commits and rebases write) lives in ligand's cache,
        # not in the repo's .git, so the whole .git stays read-only to the sandbox except objects/ and
        # refs/heads/ligand/ (git replaces index/HEAD by renaming lock files, so single files can't be bound
        # writable). The registration in .git/worktrees/<id> stays, pinning the branch to this worktree.
        os.makedirs(gitdirs, mode=0o700, exist_ok=True)
        shutil.copytree(reg, wgd, symlinks=True)
        with open(os.path.join(wgd, "commondir"), "w") as f:
            f.write(common + "\n")
        with open(os.path.join(wgd, "gitdir"), "w") as f:
            f.write(os.path.join(wt, ".git") + "\n")
        open(os.path.join(wgd, "config.worktree"), "a").close()   # pointer + config files: read-only inside
        with open(os.path.join(wt, ".git"), "w") as f:
            f.write(f"gitdir: {wgd}\n")
        cwd = os.path.join(wt, prefix).rstrip("/") if prefix else wt
        os.makedirs(cwd, exist_ok=True)   # an untracked subfolder isn't in the worktree: it starts empty
        # who made this branch, from where: in the common .git, which no sandbox can write (checked at merge)
        os.makedirs(os.path.join(common, "ligand", "branches"), exist_ok=True)
        with open(os.path.join(common, "ligand", "branches", handle), "w") as f:
            json.dump({"branch": branch, "session": session, "base_rev": head}, f)
    except Exception:
        _git(["worktree", "remove", "--force", wt], cwd=top, check=False)
        _git(["branch", "-D", branch], cwd=top, check=False)
        _rmtree(wgd)
        raise
    target = _git(["symbolic-ref", "--short", "-q", "HEAD"], cwd=top, check=False).stdout.strip() or None
    repo_gd = os.path.realpath(_out(["rev-parse", "--absolute-git-dir"], cwd=top))
    return {"kind": "sandbox", "workspace": "worktree", "path": cwd, "source": src, "repo": top, "root": wt,
            "repo_git_dir": repo_gd,
            "git_dir": common, "wt_git_dir": wgd, "branch": branch, "base_rev": head, "target_branch": target}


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


# ---- worktree internals ---------------------------------------------------------------------------------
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


def _wt(pl: dict) -> tuple[str, str]:
    """(git dir, work tree) for git run on the worktree, after checking its metadata wasn't redirected."""
    gd, wt = pl["wt_git_dir"], pl["root"]
    for p in (wt, gd, pl["git_dir"]):
        _no_symlinks(p)
    if not os.path.isdir(wt) or not os.path.isdir(gd):
        raise WsError(f"the worktree {wt} is gone")
    with _open_nf(os.path.join(gd, "commondir")) as f:
        common = os.path.realpath(os.path.join(gd, f.read(4096).decode(errors="replace").strip()))
    if common != os.path.realpath(pl["git_dir"]):
        raise WsError(f"the worktree's commondir points at {common}, not {pl['git_dir']}; refusing to touch it")
    return gd, wt


def _snapshot(gd: str, wt: str, head: str, msg: str = "ligand snapshot") -> tuple[str, str]:
    """(tree, commit) of the worktree as it is now, uncommitted and untracked (not ignored) files included,
    without touching its index: a copy of the index takes the `git add -A`. commit == head when clean."""
    with tempfile.TemporaryDirectory(prefix="ligand-ws-") as td:
        idx = os.path.join(td, "index")
        env = {"GIT_INDEX_FILE": idx}
        if os.path.exists(os.path.join(gd, "index")):
            shutil.copyfile(os.path.join(gd, "index"), idx)
        else:
            _git(["read-tree", head], gd=gd, wt=wt, env=env)
        _git(["add", "-A"], gd=gd, wt=wt, env=env)
        tree = _out(["write-tree"], gd=gd, wt=wt, env=env)
    if tree == _out(["rev-parse", f"{head}^{{tree}}"], gd=gd):
        return tree, head
    return tree, _out(["commit-tree", tree, "-p", head, "-m", msg], gd=gd, env=SNAP_ID)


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
    gd, wt = _wt(pl)
    top, branch = pl["repo"], pl["branch"]
    CN = _canon(pl)
    head = _out(["rev-parse", "HEAD"], gd=gd)
    head_ref = _git(["symbolic-ref", "-q", "HEAD"], gd=gd, check=False).stdout.strip()
    tgt_branch = _git(["symbolic-ref", "--short", "-q", "HEAD"], **CN, check=False).stdout.strip() or None
    tgt = _out(["rev-parse", "HEAD"], **CN)
    base = _git(["merge-base", tgt, head], **CN, check=False).stdout.strip() or None
    ahead = int(_out(["rev-list", "--count", f"{tgt}..{head}"], **CN))
    behind = int(_out(["rev-list", "--count", f"{head}..{tgt}"], **CN))
    tree, snap = _snapshot(gd, wt, head)
    dirty = len([p for p in _git(["diff", *NO_DRIVERS, "--name-only", "--no-renames", "-z", head, tree],
                                 gd=gd).stdout.split("\0")
                 if p])
    files = _numstat(gd, base, tree) if base else []
    pending = ahead > 0 or dirty > 0
    blocker, code, conflicts = None, None, []
    if head_ref != f"refs/heads/{branch}":
        code, blocker = "not_on_branch", (f"the worktree isn't on {branch} (HEAD is {head_ref or 'detached'}); "
                                          "ask the agent to check it out")
    elif not tgt_branch:
        code, blocker = "detached", "the canonical checkout isn't on a branch (detached HEAD)"
    elif _git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], **CN, check=False).returncode == 0:
        code, blocker = "canonical_dirty", "the canonical checkout has a merge in progress"
    elif _out(["status", "--porcelain", "--untracked-files=no"], **CN):
        code, blocker = "canonical_dirty", "the canonical checkout has uncommitted changes"
    elif base is None:
        code, blocker = "unrelated", f"{branch} shares no history with {tgt_branch}"
    elif pending:   # a trial merge in the object store only: nothing checked out changes
        r = _git(["merge-tree", "--write-tree", "--name-only", "--no-messages", tgt, snap], **CN, check=False)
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
            "conflicts": conflicts, "tree": tree,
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
    try:
        os.chmod(os.path.dirname(p), 0o700)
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
            gd, wt = _wt(pl)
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


def _branch_tampered(pl: dict, handle: str, session: str) -> str | None:
    """Sandboxes share refs/heads/ligand/ (git renames ref lock files into place, so one ref can't be bound alone).
    Before merging, check the branch is this session's: the record written at creation (in the common .git, which
    no sandbox can write) names the session, and the tip descends from the base it was created at."""
    top, branch = pl["repo"], pl["branch"]
    CN = _canon(pl)
    try:
        with open(os.path.join(pl["git_dir"], "ligand", "branches", handle)) as f:
            rec = json.load(f)
    except (OSError, ValueError):
        return f"no creation record for {branch}; refusing to merge it"
    if rec.get("branch") != branch or (session and rec.get("session") not in (session, "")):
        return f"{branch} was created by another session ({rec.get('session')}); refusing to merge it"
    base = rec.get("base_rev") or pl.get("base_rev")
    if _git(["merge-base", "--is-ancestor", base, f"refs/heads/{branch}"], **CN, check=False).returncode:
        return (f"{branch} no longer descends from {base[:12]}, where this session started: something rewrote or "
                "moved it; refusing to merge it")
    return None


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
        gd, wt = _wt(pl)
        top, branch = pl["repo"], pl["branch"]
        CN = _canon(pl)
        if not st["pending"]:
            return _ok({"merged": False, "reason": "nothing_to_merge", "error": "no changes to merge"})
        if _moved(st, expect):
            return _ok(_moved(st, expect))
        bad = _branch_tampered(pl, handle, session)
        if bad:
            return _ok({"merged": False, "reason": "branch_tampered", "error": bad, "conflicts": []})
        if st["merge_blocker_code"] not in (None, "conflict", "unknown"):   # refuse before committing anything
            return _ok({"merged": False, "reason": st["merge_blocker_code"], "error": st["merge_blocker"],
                        "conflicts": []})
        commit = None
        ident = _identity(top, handle)
        if st["dirty_files"]:
            _git(["add", "-A"], gd=gd, wt=wt)
            _git(["commit", "-q", "--no-verify", "-m", f"ligand: uncommitted work from session {handle}\n\n"
                  f"Committed by ligand when the session was merged.\n\nLigand-Session: {session}"],
                 gd=gd, wt=wt, env=ident[0], conf=ident[1])
            commit = _out(["rev-parse", "HEAD"], gd=gd)
        msg = f"ligand: merge session {handle}" + (f" ({title})" if title else "") + \
              f"\n\nLigand-Session: {session}"
        r = _git(["merge", "--no-ff", "--no-edit", "-m", msg, f"refs/heads/{branch}"], **CN, conf=ident[1],
                 check=False)
        if r.returncode:
            conflicts = [p for p in _git(["diff", *NO_DRIVERS, "--name-only", "--diff-filter=U"], **CN,
                                         check=False).stdout.splitlines() if p]
            if _git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], **CN, check=False).returncode == 0:
                _git(["merge", "--abort"], **CN, check=False)
            detail = (r.stdout + r.stderr).strip()[-1500:]
            return _ok({"merged": False, "reason": "conflict" if conflicts else "merge_failed",
                        "error": (f"merging {branch} into {st['target_branch']} conflicts in " + ", ".join(conflicts[:20])
                                  if conflicts else f"git merge failed: {detail}")
                        + "; the canonical checkout was left as it was. Ask the agent to rebase onto "
                          f"{st['target_branch']} in its sandbox.",
                        "conflicts": conflicts, "commit_rev": commit, "status": _worktree_status(pl)})
        return _ok({"merged": True, "merge_rev": _out(["rev-parse", "HEAD"], **CN), "commit_rev": commit,
                    "target_branch": st["target_branch"], "status": _worktree_status(pl)})
    except (WsError, OSError, ValueError) as e:
        return T.ToolResult(False, str(e), "error")


def ws_discard(ctx: T.Ctx, placement: dict, handle: str = "") -> T.ToolResult:
    """Remove the session's workspace, keeping everything recoverable (nothing in ligand deletes work):
    worktree: the work, uncommitted files included, is committed (a snapshot commit, not on any branch) and kept
    as refs/ligand-discarded/<handle>; then the worktree and the branch are removed. Recover with
    `git branch <name> refs/ligand-discarded/<handle>`.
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
        top, branch, wt = pl["repo"], pl["branch"], pl["root"]
        CN = _canon(pl)
        handle = handle or branch.split("/", 1)[1]
        rev = _git(["rev-parse", "-q", "--verify", f"refs/heads/{branch}"], **CN, check=False).stdout.strip()
        keep = rev or None
        if os.path.isdir(wt):
            try:
                gd, wt = _wt(pl)
                head = _out(["rev-parse", "HEAD"], gd=gd)
                _, keep = _snapshot(gd, wt, head, f"ligand: work of session {handle} when it was discarded "
                                                  "(uncommitted files included)")
            except (WsError, OSError) as e:   # tampered/broken worktree: keep the branch tip at least
                if not keep:
                    raise WsError(f"couldn't snapshot the worktree before discarding it ({e}); nothing removed")
        kept_ref = f"refs/ligand-discarded/{handle}"
        if keep:
            _git(["update-ref", "-m", "ligand discard", kept_ref, keep], **CN)
        if os.path.isdir(wt):
            r = _git(["worktree", "remove", "--force", "--force", wt], **CN, check=False)
            if r.returncode and os.path.isdir(wt):
                _rmtree(wt)
        _git(["worktree", "prune"], **CN, check=False)
        if os.path.isdir(pl["wt_git_dir"]) and not pl["wt_git_dir"].startswith(pl["git_dir"].rstrip("/") + "/"):
            _rmtree(pl["wt_git_dir"])   # ligand's copy (the snapshot ref above keeps the work)
        if rev:
            _git(["branch", "-D", branch], **CN)
        rec = os.path.join(pl["git_dir"], "ligand", "branches", os.path.basename(branch))
        if os.path.exists(rec):
            os.unlink(rec)
        return _ok({"discarded": True, "branch_rev": rev or None, "kept_ref": kept_ref if keep else None,
                    "kept_rev": keep, "trash": None})
    except (WsError, OSError, ValueError) as e:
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
