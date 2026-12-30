"""Sandboxed sessions: every tool call runs inside bubblewrap (docs/wire.md, Sandboxes).

Server side: `spec(session)` turns a sandbox placement into the spec that rides on `Ctx.sandbox` to the worker.
Worker side: `dispatch()` runs a tool. With a spec, model-facing tools (and hooks, view_image) run in a fresh
`bwrap ... python -m ligand.sandbox` whose only writable places are the workspace (private git clone or overlay upper
dir), the session cache dir and /tmp; secrets are covered with empty tmpfs. Background jobs get the same bwrap
argv as a prefix to their command (tools.job_start), since a job must outlive the call that starts it.

The runner is injectable: `RUNNER` is a Bwrap() in production; tests set a Passthrough(), which runs the same code
path with no isolation (bwrap needs user namespaces, which CI boxes often lack). There is no silent fallback: with
the Bwrap runner and no bwrap on PATH, sandboxed calls and sandbox creation fail with a clear error.

In-sandbox entry point (`python -m ligand.sandbox`): one JSON request line on stdin {tool, args, cwd, timeout, env};
EOF on stdin afterwards = cancel; one JSON result line on stdout {ok, text, summary}.
"""
from __future__ import annotations

import fnmatch
import glob
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time

from . import toolbox as TB
from .net import NETS, NetError
from . import tools as T

PKG_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # the dir holding the ligand package
CACHE_ROOT = "~/.cache/ligand"

# Secret-looking places, covered with an empty tmpfs (dirs) or /dev/null (files) inside the sandbox. Globs allowed.
# From the deploy config: sops secrets (/run/secrets*), systemd credentials (/run/credentials, LoadCredential),
# ligand's own state (/var/lib/ligand); plus the usual per-user credential stores.
HIDE_HOME = (".ssh", ".gnupg", ".config/sops*", ".password-store", ".local/share/keyrings", ".config/gh",
             ".aws", ".kube", ".config/rclone", ".config/age", ".config/hub", ".netrc", ".git-credentials",
             ".config/git/credentials", ".pypirc", ".npmrc", ".docker/config.json", ".claude/.credentials.json",
             ".codex/auth.json", ".local/share/opencode/auth.json", ".config/with-secret",
             # Pewter's and the letters' credentials, T3's and Gemini's state, the nix config's secrets (sops files)
             ".config/pewter*", ".config/agent-letters*", ".t3*", ".gemini*", "nix-config/secrets*",
             # VM jobs (vmjob.py): the worker's ssh key to every job VM, their master sockets (root on each VM)
             ".cache/ligand/vm")
HIDE_SYSTEM = ("/run/secrets", "/run/secrets.d", "/run/secrets-for-users", "/run/credentials", "/run/agenix",
               "/run/agenix.d", "/run/keys", "/var/lib/sops-nix", "/var/lib/ligand", "/srv/app-tray",
               # sockets that would let the sandbox act outside it: the user's session bus, gpg/ssh agents
               # (/run/user/<uid>), system dbus, container daemons, screen/tmux, ligand's own worker
               "/run/user/{uid}", "/run/dbus", "/run/docker.sock", "/run/docker", "/run/podman", "/run/containerd",
               "/run/screen", "/run/tmux", "/run/ligand-worker", "/run/ligand-board", "/run/ligand-pewter", "/var/run/docker.sock")
# $HOME is an empty tmpfs inside the sandbox; only these come back, read-only (shell + git + nix config).
# Secrets below them (e.g. ~/.config/git/credentials) are covered again.
KEEP_HOME = (".gitconfig", ".config/git", ".profile", ".bash_profile", ".bashrc", ".nix-profile",
             ".local/state/nix", ".config/nix", ".nix-defexpr")
# /run is empty, but for these: the sockets in it (tailscale, postgres, systemd) are ways out that no network rule sees
KEEP_RUN = ("/run/current-system", "/run/booted-system", "/run/opengl-driver")
UNSET_ENV = ("SSH_AUTH_SOCK", "SSH_AGENT_PID", "GPG_AGENT_INFO", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
             "CREDENTIALS_DIRECTORY")
# git inside the sandbox can't write the common .git (except objects and refs/heads/ligand): keep gc from trying
GIT_CONF = (("gc.auto", "0"), ("maintenance.auto", "false"))
# instead of receive-pack, which would run what the peer's config says (upload-pack doesn't). "#": before the path git adds
NO_PUSH = "echo 'Teammates fetch from each other, nobody pushes: commit, and tell them in the thread.' >&2; false #"
PEERS_DIR = "/run/peers"       # the swarm's other sandboxes, read-only, each by its handle
SET_ENV = (# uv's Pythons go in $HOME, which is gone after each call: the .venv made with one would point at nothing in the
           # next, and uv deletes such a .venv and starts over. /tmp is the session's own and stays.
           ("UV_PYTHON_INSTALL_DIR", "/tmp/uv-python"),)
# what runs inside the sandbox (internal tools not listed here are ligand's own bookkeeping and never are). The pewter_* tools aren't
# in T.TOOLS and never come here: they run in the server process, as the sandbox's network refuses the tailnet that Pewter is on (pewter.py)
SANDBOXED = set(T.TOOLS) | {"read_image", "run_hook"}


def cache_dir(sid: str, root: str = CACHE_ROOT + "/sessions") -> str:
    """The session's cache dir (spill files, job logs); same naming as loop._safe."""
    return f"{root}/{re.sub(r'[^A-Za-z0-9_.-]', '_', sid or '')[:80] or 'x'}"


def git_env(peers=()) -> list[tuple[str, str]]:
    """git's config for a sandbox, as environment variables: in .git/config it would be the agent's to keep in step. Each
    peer is a remote with its handle, so `git fetch <handle> && git merge <handle>` is all there is to know (the
    second refspec makes <handle> mean what that peer has checked out)."""
    conf = list(GIT_CONF)
    for p in peers:
        h = p["handle"]
        conf += [(f"remote.{h}.url", f"{PEERS_DIR}/{h}"), (f"remote.{h}.fetch", f"+refs/heads/*:refs/remotes/{h}/*"),
                 (f"remote.{h}.fetch", f"+HEAD:refs/remotes/{h}/HEAD"),
                 (f"remote.{h}.receivepack", NO_PUSH)]
    return [("GIT_CONFIG_COUNT", str(len(conf)))] + [x for i, (k, v) in enumerate(conf) for x in (
        (f"GIT_CONFIG_KEY_{i}", k), (f"GIT_CONFIG_VALUE_{i}", v))]


def spec(session: dict, cache_root: str | None = None, ro_paths=(), peers=()) -> dict | None:
    """Server side: the sandbox spec for a session's tool calls, or None for unsandboxed placements. ro_paths: config
    `sandbox_ro_paths`, shown read-only in every sandbox. peers: what peers() gives, shown read-only to this one."""
    pl = session.get("placement") or {}
    if pl.get("kind") != "sandbox":
        return None
    if cache_root is None:
        from .loop import SPILL_DIR
        cache_root = SPILL_DIR
    keys = ("workspace", "root", "upper", "work", "repo", "git_dir", "branch", "vm")
    return {**{k: pl[k] for k in keys if k in pl}, "cache": cache_dir(session["id"], cache_root),
            "toolbox": TB.folder(session["id"]),
            **({"ro_paths": list(ro_paths)} if ro_paths else {}),
            **({"peers": [{"handle": p["handle"], "root": p["placement"]["root"]} for p in peers]} if peers else {})}


def private_dir(path: str) -> str:
    """Worker side: make a ligand-owned dir (0700) and refuse it if any part of it is a symlink, so files ligand
    writes outside the sandbox can't be redirected. Returns the absolute path."""
    p = os.path.abspath(os.path.expanduser(path))
    os.makedirs(p, mode=0o700, exist_ok=True)
    home, q = os.path.abspath(os.path.expanduser("~")), p
    while q not in ("/", home):   # symlinks above $HOME (e.g. /home -> /data/home) are the admin's, not a sandbox's
        if os.path.islink(q):
            raise OSError(f"{q} is a symlink; refusing to write ligand files through it")
        q = os.path.dirname(q)
    return p


def secret_paths(home: str, uid: int | None = None, exists=os.path.lexists) -> list[tuple[str, bool]]:
    """[(path, is_dir)] of the secret places that exist (as real paths, so a symlinked ~/.ssh is covered too)."""
    uid = os.getuid() if uid is None else uid
    pats = [os.path.join(home, p) for p in HIDE_HOME] + [p.format(uid=uid) for p in HIDE_SYSTEM]
    out, seen = [], set()
    for pat in pats:
        for p in (glob.glob(pat) if any(c in pat for c in "*?[") else [pat]):
            if not exists(p):
                continue
            rp = os.path.realpath(p)
            if rp not in seen:
                seen.add(rp)
                out.append((rp, os.path.isdir(rp)))
    return out


def hidden_overlap(path: str, cache: str, home: str | None = None, uid: int | None = None) -> str | None:
    """How `path` (a real path) overlaps a place sandboxes hide, or None: "is ...", "is inside ..." or
    "contains ...". By name, so places that don't exist (yet) count; ligand's cache and /proc, /sys, /dev too."""
    home = os.path.realpath(os.path.expanduser("~")) if home is None else home
    uid = os.getuid() if uid is None else uid
    places = [os.path.join(glob.escape(home), p) for p in HIDE_HOME] + [p.format(uid=uid) for p in HIDE_SYSTEM]
    places += [glob.escape(p) for p, _ in secret_paths(home, uid)] + [glob.escape(cache), "/proc", "/sys", "/dev"]
    places.append(os.path.join(glob.escape(home), ".local/share/ligand"))   # every session's toolbox (toolbox.py)
    mine = [x for x in path.split("/") if x]
    for place in places:
        theirs = [x for x in place.split("/") if x]
        if all(fnmatch.fnmatchcase(a, b) for a, b in zip(mine, theirs)):
            name = re.sub(r"\[([*?[])\]", r"\1", place)
            return f"{'contains' if len(mine) < len(theirs) else 'is' if len(mine) == len(theirs) else 'is inside'} {name}"
    return None


def home_keep(home: str) -> list[str]:
    """The KEEP_HOME entries that exist (bound back read-only at their own path, symlinks resolved)."""
    return [os.path.join(home, p) for p in KEEP_HOME if os.path.exists(os.path.join(home, p))]


def _under(p: str, d: str) -> bool:
    return p == d or p.startswith(d.rstrip("/") + "/")


# ---- read-only extras: config `sandbox_ro_paths` (every call) and the scripts a hook names (that hook's call only) ------
def _at_home(p: str, home: str) -> str:
    """p as an absolute path whose $HOME part is `home` (the real path: what the sandbox mounts)."""
    h = os.path.abspath(os.path.expanduser("~"))
    p = os.path.normpath(os.path.expanduser(p))
    return home + p[len(h):] if _under(p, h) else p


def _hidden(p: str, home: str) -> str | None:
    """hidden_overlap of p or of what it links to."""
    cache = os.path.realpath(os.path.expanduser(CACHE_ROOT))
    return hidden_overlap(p, cache, home) or hidden_overlap(os.path.realpath(p), cache, home)


def _not_shown(p: str, sp: dict, home: str) -> bool:
    """p is in $HOME or in the covered canonical checkout: not in the sandbox unless it is bound back."""
    return _under(p, home) or bool(sp.get("covered")) and _under(p, sp["covered"])


def ro_mounts(paths, sp: dict, home: str) -> list[tuple[str, str]]:
    """[(real path, path in the sandbox)] for `sandbox_ro_paths`. Missing ones, and those that show anyway (outside
    $HOME, or in the sandboxed folder), are left out. RuntimeError for one that must not be shown: then no
    sandboxed call runs until the config is fixed."""
    out = []
    for raw in paths:
        p = _at_home(str(raw), home)
        if not os.path.isabs(p):
            raise RuntimeError(f"config sandbox_ro_paths: {raw!r} isn't an absolute or ~/ path")
        why = _hidden(p, home) or ("is inside /tmp, which is the sandbox's own" if _under(p, "/tmp") else None)
        if why:
            raise RuntimeError(f"config sandbox_ro_paths: {p} can't be shown in sandboxes: it {why}")
        if os.path.exists(p) and _not_shown(p, sp, home) and not _under(p, sp["root"]):
            out.append((os.path.realpath(p), p))
    return sorted(out, key=lambda m: m[1])   # a folder before what is in it


def named_paths(command: str, args: list | None, project: str, home: str) -> list[str]:
    """The absolute and ~/ paths a hook's command line names ($HOME and $CLAUDE_PROJECT_DIR filled in), also inside a
    quoted `bash -c` script; not what it redirects output to."""
    out: list[str] = []

    def word(w: str, depth: int):
        for c in (w, w.partition("=")[2]):   # also --config=/path and VAR=/path
            for var, val in (("CLAUDE_PROJECT_DIR", project), ("HOME", home)):
                c = re.sub(r"\$(?:%s\b|\{%s\})" % (var, var), lambda m: val, c)
            if c.startswith(("/", "~/")):
                out.append(_at_home(c, home))
        if re.search(r"\s", w) and depth < 3:
            shell(w, depth + 1)

    def shell(text: str, depth: int):
        lex = shlex.shlex(text, posix=True, punctuation_chars=True)
        lex.whitespace_split, lex.commenters = True, ""
        try:
            words = list(lex)
        except ValueError:   # unbalanced quotes
            words = text.split()
        for prev, w in zip(["", *words], words):
            if not (">" in prev and set(prev) <= set("<>&|")):
                word(w, depth)
    if args is None:
        shell(command, 0)
    else:
        for w in (command, *args):
            word(str(w), 0)
    return list(dict.fromkeys(out))


def hook_mounts(sp: dict, command: str, args: list | None, project: str, home: str):
    """(mounts, unseen, unsafe) for one hook run. The command line is the trusted config's (ligand's, or the user's
    settings.json read outside the sandbox). mounts: [(real path, path)] of the regular files it names that the
    sandbox doesn't show, and nothing else next to them. unseen / unsafe: a sentence for each thing it names that
    isn't in the sandbox, and for each file that the agent can write (a guard there guards nothing)."""
    mounts, unseen, unsafe = [], [], []
    shown = [*home_keep(home), *[d for _, d in sp.get("ro") or []], sp["spill"], PKG_ROOT,
             *([sp["git_dir"]] if sp.get("git_dir") else [])]
    for p in named_paths(command, args, project, home):
        if os.path.isdir(p):
            if _not_shown(p, sp, home) and not any(_under(p, d) for d in (*shown, sp["root"])):
                unseen.append(f"{p} isn't visible in the sandbox (it's a folder: only files that the hook's command "
                              "names are shown; config sandbox_ro_paths adds folders)")
        elif _under(p, sp["root"]) or _under(p, "/tmp") or sp.get("toolbox") and _under(p, sp["toolbox"]):
            unsafe.append(f"the hook script {p} is where the sandboxed agent can change it, so it wasn't run")
        elif not os.path.exists(p):
            unseen.append(f"{p} isn't visible in the sandbox (there is no such file)")
        elif os.path.isfile(p):
            why = _hidden(p, home)
            if why:
                unseen.append(f"{p} isn't visible in the sandbox (it {why}, which sandboxes hide)")
            elif _not_shown(p, sp, home) and not any(_under(p, d) for d in shown):
                mounts.append((os.path.realpath(p), p))
    return mounts, unseen, unsafe


def _via_links(hide: list[tuple[str, bool]], keep: list[str]) -> list[tuple[str, bool]]:
    """hide, plus the same places as seen through a kept path that is a symlink: with ~/.config/git ->
    ~/dotfiles/git, the secret is ~/dotfiles/git/credentials but is bound back as ~/.config/git/credentials."""
    out = list(hide)
    for k in keep:
        real = os.path.realpath(k)
        if real != k:
            out += [(k + p[len(real):], d) for p, d in hide if _under(p, real)]
    return out


def bwrap_argv(sp: dict, hide: list[tuple[str, bool]], chdir: str = "/", bwrap: str = "bwrap",
               home: str | None = None, keep: list[str] = (), pkg: str | None = None) -> list[str]:
    """The bwrap prefix (ending in "--") for a prepared sandbox spec (absolute paths). Pure: unit-tested.

    Read-only root; fresh /dev and /proc (own pid namespace, so /proc/<pid>/root of unsandboxed processes is out
    of reach); own IPC namespace; no capabilities. sp["net"]: "own" (entered through net.py: the internet, but nothing of this
    machine or its private networks) or "none". /run is empty but for KEEP_RUN. $HOME is an empty tmpfs with only `keep`
    (read-only), the session's spill dir (read-only) and the workspace bound back. /tmp is the session's own
    tmp dir (persists between calls; never the host's /tmp, never read by ligand). Secrets and sockets covered last.
    sp["covered"]: the canonical checkout (unless it is in /tmp): an empty, read-only tmpfs.
    Worktree (a private clone, ~/.cache/ligand/sandboxes/<handle>): the clone, its .git included, is writable;
    the canonical repo's .git (its objects are the clone's alternates, and it's the clone's `origin`) is bound
    read-only with nothing writable in it, so a sandbox can neither corrupt the canonical repo nor touch another
    sandbox. ligand never runs git on the clone's .git (workspace.py: shadow repos), so its config is harmless.
    Overlay: the real folder is mounted at its own path as a kernel overlay whose upper dir records every change.
    sp["peers"]: [{handle, root}]: the whole clone of each, read-only, in PEERS_DIR, and as a git remote (git_env). Its root
    and not its .git: that is the other agent's to replace, by a link to ~/.ssh say, and bwrap would follow it out here.
    A link inside the mount leads nowhere but into this sandbox. One that was discarded meanwhile is left out (-try).
    sp["ro"]: [(real path, path)] of read-only extras (ro_mounts, hook_mounts).
    Not mounted at all: the session's job files, anything else of other sessions, ligand's cache."""
    a = [bwrap, "--die-with-parent", "--unshare-pid", "--unshare-ipc", "--new-session",
         "--unshare-user", "--uid", str(os.getuid()), "--gid", str(os.getgid()), "--cap-drop", "ALL",      # or it would be root of its network
         *(["--unshare-net"] if sp.get("net") != "own" else []),
         "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/run", "--tmpfs", "/var/tmp"]
    for p in KEEP_RUN:
        a += ["--ro-bind-try", p, p]
    for p in sp.get("peers") or []:
        a += ["--ro-bind-try", p["root"], f"{PEERS_DIR}/{p['handle']}"]
    if sp.get("resolv"):
        a += ["--ro-bind", sp["resolv"], os.path.realpath("/etc/resolv.conf")]
    if home:
        a += ["--tmpfs", home]
    back_ro = [(os.path.realpath(p), p) for p in keep] + list(sp.get("ro") or []) if home else []
    cov = sp.get("covered")
    around = [m for m in back_ro if cov and _under(cov, m[1])]     # a kept folder with the canonical checkout in it: first
    for src, dst in around:
        a += ["--ro-bind", src, dst]
    if cov:   # before every other bind, so those win; made read-only below, once their mount points exist
        a += ["--tmpfs", cov]
    for src, dst in back_ro:
        if (src, dst) not in around:
            a += ["--ro-bind", src, dst]
    a += ["--bind", sp["tmp"], "/tmp", "--ro-bind", sp["spill"], sp["spill"],
          "--setenv", "TRANSCRIPT", sp["spill"] + "/transcript.md"]   # transcript.py
    if sp.get("toolbox"):   # the session's own scripts (toolbox.py): writable, and only its own
        a += ["--bind", sp["toolbox"], sp["toolbox"], "--setenv", "TOOLBOX", sp["toolbox"]]
    if pkg:   # ligand's own code (the in-sandbox runner), read-only, wherever it lives (/nix/store in production)
        a += ["--ro-bind", pkg, pkg]
    if sp["workspace"] == "worktree":
        root, gd = sp["root"], sp["git_dir"]
        a += ["--ro-bind", gd, gd, "--bind", root, root]
    elif sp["workspace"] == "overlay":
        src = sp["root"]
        a += ["--overlay-src", src, "--overlay", sp["upper"], sp["work"], src]
    else:
        raise ValueError(f"unknown sandbox workspace {sp['workspace']!r}")
    # Last, after every mount above, so these win over whatever was bound back. Only those that the $HOME tmpfs took
    # away and that no mount touches are left out: they don't exist in there (a cover would show up as an
    # unreadable ~/.npmrc, say, which some tools fail on).
    back = [*keep, *[d for _, d in sp.get("ro") or []], *[sp[k] for k in ("root", "git_dir", "spill", "toolbox") if sp.get(k)], *([pkg] if pkg else [])]
    for p, is_dir in hide:
        if home and _under(p, home) and p != home and not any(_under(p, m) or _under(m, p) for m in back):
            continue
        a += ["--tmpfs", p] if is_dir else ["--ro-bind", "/dev/null", p]
    if sp.get("covered"):   # this one mount, not what is bound in it
        a += ["--remount-ro", sp["covered"]]
    for v in UNSET_ENV:
        a += ["--unsetenv", v]
    if sp["workspace"] == "overlay":   # `git status` rewrites .git/index otherwise, and a changed .git can't merge
        a += ["--setenv", "GIT_OPTIONAL_LOCKS", "0"]
    for k, v in tuple(git_env(sp.get("peers") or [])) + SET_ENV + (("LIGAND_SANDBOX", sp["workspace"]), ("TMPDIR", "/tmp")):
        a += ["--setenv", k, v]
    return a + ["--chdir", chdir, "--"]


class Bwrap:
    """Production runner: real bubblewrap, found on PATH (the worker unit's path)."""

    def __init__(self, path: str | None = None):
        self.path = path
        self._overlay: bool | None = None

    def bwrap(self) -> str | None:
        return self.path or shutil.which("bwrap")

    def unavailable(self, net: bool = True) -> str | None:
        if not self.bwrap():
            return ("bubblewrap (bwrap) isn't installed for the ligand worker, so sandboxed sessions are unavailable "
                    "(add pkgs.bubblewrap to the worker's path). Nothing was run outside a sandbox.")
        return NETS.unavailable() if net else None

    def overlay_unavailable(self) -> str | None:
        err = self.unavailable()
        if err:
            return err
        if self._overlay is None:
            try:
                h = subprocess.run([self.bwrap(), "--help"], capture_output=True, text=True, timeout=10)
                self._overlay = "--overlay-src" in (h.stdout + h.stderr)
            except (OSError, subprocess.SubprocessError):
                self._overlay = False
        return None if self._overlay else ("this bwrap has no --overlay support (needs bubblewrap >= 0.8), so "
                                           "folders outside git can't be sandboxed")

    def argv(self, sp: dict, inner: list[str], chdir: str = "/") -> list[str]:
        """Raises NetError when the sandbox can't have its network: it never runs on the machine's own."""
        home = os.path.realpath(os.path.expanduser("~"))
        keep = home_keep(home)
        enter = []
        if sp.get("net") != "none":
            enter = NETS.enter(sp["cache"])
            sp = {**sp, "net": "own", "resolv": NETS.resolv(sp["cache"])}
        return enter + bwrap_argv(sp, _via_links(secret_paths(home), keep), chdir, self.bwrap(), home, keep, PKG_ROOT) + inner


class Passthrough:
    """Tests only: the same code path with no isolation at all. Never used in production."""

    def unavailable(self, net=True):
        return None

    def overlay_unavailable(self):
        return None

    def argv(self, sp: dict, inner: list[str], chdir: str = "/") -> list[str]:
        return list(inner)


RUNNER = Bwrap()


def runner_for(sp: dict | None):
    """The runner for a spec: a VM session's own VM (vm.VmRunner), else RUNNER."""
    if sp and ("vm" in sp or sp.get("workspace") == "vm"):   # {} too: a VM not there yet must never fall back to bwrap
        from .vm import VmRunner
        return VmRunner(sp["vm"] if isinstance(sp.get("vm"), dict) else {})
    return RUNNER


def prepare(sp: dict) -> dict:
    """Worker side: absolute paths; the session's spill dir (read-only inside) and its private /tmp exist.
    The session cache dir itself, and its jobs/ dir, are never mounted into the sandbox."""
    sp = dict(sp)
    sp["cache"] = private_dir(sp["cache"])
    sp["spill"] = private_dir(os.path.join(sp["cache"], "spill"))
    sp["tmp"] = private_dir(os.path.join(sp["cache"], "tmp"))
    if sp.get("toolbox"):
        sp["toolbox"] = private_dir(sp["toolbox"])
    home, repo = os.path.realpath(os.path.expanduser("~")), sp.pop("repo", None)
    # the canonical checkout: an empty folder that can't be written, so that a write to an old path fails instead of
    # vanishing. Its .git is bound back on top. (One in /tmp is under the private /tmp.)
    if repo and os.path.isdir(repo) and not _under(repo, "/tmp"):
        sp["covered"] = repo
    sp["ro"] = ro_mounts(sp.pop("ro_paths", ()), sp, home)
    return sp


def job_prefix(ctx: T.Ctx) -> list[str]:
    """argv prefix for a background job's command (empty when unsandboxed). Raises if the sandbox is unavailable."""
    if not ctx.sandbox:
        return []
    runner = runner_for(ctx.sandbox)
    err = runner.unavailable()
    if err:
        raise RuntimeError(err)
    return runner.argv(prepare(ctx.sandbox), [], chdir=ctx.cwd)


def dispatch(name: str, args: dict, ctx: T.Ctx) -> T.ToolResult:
    """Worker side: run one tool, inside the sandbox when ctx.sandbox says so."""
    fn = T.TOOLS[name][1] if name in T.TOOLS else T.INTERNAL[name]
    res = run_sandboxed(name, args, ctx) if ctx.sandbox and name in SANDBOXED else fn(ctx, **args)
    if res.egress and ctx.session:
        log_egress(ctx.session, res.egress)
    return res


def log_egress(sid: str, trail: dict) -> None:
    """Host-side forensic record of where web_fetch really went (Mica #510): one line per fetch in the session's cache dir, which
    no sandbox mounts. Never shown in the UI. Best effort: a failed write must not fail the call."""
    try:
        d = os.path.expanduser(cache_dir(sid))
        os.makedirs(d, mode=0o700, exist_ok=True)
        keep = {k: trail.get(k) for k in ("url", "redirects", "final", "status", "bytes")}
        with open(os.path.join(d, "egress.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **keep}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def run_sandboxed(name: str, args: dict, ctx: T.Ctx, tries: int = 5) -> T.ToolResult:
    asked = args
    runner = runner_for(ctx.sandbox)
    err = runner.unavailable()
    if err:
        return T.ToolResult(False, err, "no sandbox")
    unseen: list[str] = []
    try:
        sp = prepare(ctx.sandbox)
    except RuntimeError as e:
        return T.ToolResult(False, str(e), "no sandbox")
    if name == "run_hook":
        args = dict(args)
        guard = args.pop("guard", False)
        mounts, unseen, unsafe = hook_mounts(sp, args["command"], args.get("args"), ctx.cwd,
                                             os.path.realpath(os.path.expanduser("~")))
        if guard and unsafe:
            return T.ToolResult(False, json.dumps({"code": None, "error": None, "unseen": unsafe}), "hook not run")
        sp["ro"] = sp["ro"] + mounts
    inner = [sys.executable, *(["-P"] if sys.version_info >= (3, 11) else []), "-m", "ligand.sandbox"]
    try:
        argv = runner.argv(sp, inner, chdir="/")
    except NetError as e:
        return T.ToolResult(False, str(e), "no sandbox")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in (PKG_ROOT, os.environ.get("PYTHONPATH")) if p)}
    try:
        p = subprocess.Popen(argv, cwd="/", env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, start_new_session=True)
    except OSError as e:
        return T.ToolResult(False, f"couldn't start the sandbox: {e}", "sandbox error")
    bufs: dict[str, bytes] = {}
    readers = [threading.Thread(target=lambda n=n, f=f: bufs.__setitem__(n, f.read()), daemon=True)
               for n, f in (("o", p.stdout), ("e", p.stderr))]
    for r in readers:
        r.start()
    try:
        p.stdin.write((json.dumps({"tool": name, "args": args, "cwd": ctx.cwd, "timeout": ctx.timeout,
                                   "env": ctx.env}, ensure_ascii=False) + "\n").encode())
        p.stdin.flush()
    except OSError:
        pass
    deadline, closed_at = time.monotonic() + ctx.timeout + 30, None
    while p.poll() is None:
        if closed_at is None and (ctx.cancelled() or time.monotonic() > deadline):
            closed_at = time.monotonic()
            with _quiet():
                p.stdin.close()   # EOF = cancel: the tool stops its own process group and answers
        if closed_at is not None and time.monotonic() - closed_at > 5:
            with _quiet():
                os.killpg(p.pid, signal.SIGKILL)   # bwrap's group, by pgid; --die-with-parent takes the rest
            p.wait()
            break
        time.sleep(0.02)
    if closed_at is None:
        with _quiet():
            p.stdin.close()
    for r in readers:
        r.join(5)
    if not any(r.is_alive() for r in readers):
        p.stdout.close()
        p.stderr.close()
    out = bufs.get("o", b"").decode("utf-8", errors="replace").strip().splitlines()
    try:
        d = json.loads(out[-1])
        if unseen and d["text"].startswith("{"):   # for the message, should the hook fail
            d["text"] = json.dumps({**json.loads(d["text"]), "unseen": unseen})
        return T.ToolResult(d["ok"], d["text"], d["summary"], cwd=d.get("cwd"), unsure=bool(d.get("unsure")),
                            egress=d.get("egress") if isinstance(d.get("egress"), dict) else None)
    except (IndexError, ValueError, KeyError, TypeError):
        if ctx.cancelled():
            return T.ToolResult(False, "[ligand: interrupted]", "interrupted")
        err = bufs.get("e", b"").decode("utf-8", errors="replace").strip()[-2000:]
        # two calls that mount the same overlay at the same moment (a job and the next command, hooks side by side): one can
        # lose that race. bwrap says so before it runs anything, so the call can simply be made again. The same for a network that ended
        # just before the call entered it
        if tries > 1 and p.returncode and not out and err.startswith(("bwrap: Can't make overlay mount", "nsenter:")):
            time.sleep(0.05 * (6 - tries))
            return run_sandboxed(name, asked, ctx, tries - 1)
        return T.ToolResult(False, f"the sandbox failed (exit {p.returncode}): {err or 'no output'}", "sandbox error")


class _quiet:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return exc[0] is not None and issubclass(exc[0], OSError)


def main() -> None:
    """Inside the sandbox: run one tool call (see the module docstring)."""
    out = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)   # anything a tool prints goes to stderr, never into the result line
    T.IN_SANDBOX = True
    req = json.loads(sys.stdin.buffer.readline())
    cancelled = threading.Event()

    def watch():
        try:
            sys.stdin.buffer.read()
        finally:
            cancelled.set()
    threading.Thread(target=watch, daemon=True).start()
    name = req["tool"]
    ctx = T.Ctx(cwd=req["cwd"], env=req.get("env") or {}, timeout=float(req.get("timeout") or 600),
                cancelled=cancelled.is_set)
    try:
        fn = T.TOOLS[name][1] if name in T.TOOLS else T.INTERNAL[name]
        res = fn(ctx, **(req.get("args") or {}))
    except T.FolderGone as e:
        res = T.gone(e)
    except TypeError as e:
        res = T.ToolResult(False, f"bad arguments: {e}", "bad arguments")
    except Exception as e:  # noqa: BLE001
        res = T.ToolResult(False, f"{type(e).__name__}: {e}", "error")
    out.write(json.dumps({"ok": res.ok, "text": res.text, "summary": res.summary, "cwd": res.cwd, "unsure": res.unsure,
                          "egress": res.egress}) + "\n")
    out.flush()


if __name__ == "__main__":
    main()


# ---- server side: workspace_status bookkeeping ----------------------------------------------------------
def merge_status(prev: dict | None, raw: dict, created: str) -> dict:
    """A fresh worker status plus the server's timestamps: created_at (the workspace's), updated_at (this
    recompute), changed_at (last time the workspace content changed), pending_since (when it last went from
    nothing-to-merge to something-to-merge; null when there's nothing)."""
    from .store import now
    prev, t = prev or {}, now()
    st = {**raw, "created_at": prev.get("created_at") or created, "updated_at": t}
    if prev.get("updated_at") and raw.get("fingerprint") == prev.get("fingerprint"):
        st["changed_at"] = prev.get("changed_at") or st["created_at"]
    else:
        st["changed_at"] = t if prev.get("updated_at") else st["created_at"]
    st["pending_since"] = (prev.get("pending_since") or st["changed_at"]) if st.get("pending") else None
    return st


REFRESH_SECONDS = 60


def _put(runner, sid: str, pl: dict, st: dict) -> dict | None:
    """Store a recomputed status, unless that sandbox was discarded, switched off or replaced while it was worked out.
    Returns the status the session has now."""
    with runner.store.lock:
        s = runner.store.session(sid)
        if s.get("placement") != pl or (s.get("workspace_status") or {}).get("state") == "discarded":
            return s.get("workspace_status")
        runner.store.set_workspace_status(sid, st)
    return st


def _bounded(runner, name: str, args: dict, seconds: float) -> T.ToolResult:
    """An internal tool call that gives up after `seconds`, whatever the worker does: a turn ends with one of these,
    and the session can't go on until it returns. (The worker may still finish the work; the result is dropped.)"""
    end, box = time.monotonic() + seconds, []
    ctx = T.Ctx(cwd="/", timeout=seconds, cancelled=lambda: time.monotonic() > end)

    def run():
        try:
            box.append(runner.executor(name, args, ctx))
        except Exception as e:  # noqa: BLE001
            box.append(T.ToolResult(False, f"{type(e).__name__}: {e}", "error"))
    t = threading.Thread(target=run, daemon=True, name=name)
    t.start()
    t.join(seconds + 1)
    if not box or (not box[0].ok and time.monotonic() > end):
        return T.ToolResult(False, f"looking at the sandbox's files took over {seconds:.0f}s; open the diff to try "
                                   "again", "timeout")
    return box[0]


def peers(runner, s: dict) -> dict:
    """{"peers": [{handle, session, placement}]} for ws_status, ws_diff and ws_merge: the other sandboxes of the session's
    swarm that are clones of the same repo. {} if there are none."""
    swarm, pl = (s.get("swarm") or {}).get("id"), s.get("placement") or {}

    def same(other):
        return all(other.get(k) == pl.get(k) for k in ("kind", "workspace", "repo", "git_dir"))
    if (pl.get("kind"), pl.get("workspace")) != ("sandbox", "worktree"):
        return {}
    out = [{"handle": x["handle"], "session": x["id"], "placement": x["placement"]} for x in runner.store.sessions()
           if x["id"] != s["id"] and (x.get("swarm") or {}).get("id") == swarm and
           same(x.get("placement") or {}) and
           (x.get("workspace_status") or {}).get("state") != "discarded"] if swarm else []
    return {"peers": out} if out else {}


def refresh(runner, sid: str, raw: dict | None = None, ending_turn: bool = False) -> dict | None:
    """Recompute (or take `raw` from a merge/diff) and store a sandbox session's workspace_status; emits
    session.updated. None for unsandboxed sessions. A failed recompute keeps the last counts and sets `error`.
    While a turn (other than the one ending) or a background job runs, nothing is recomputed: the last status,
    marked `stale`."""
    s = runner.store.session(sid)
    pl = (s or {}).get("placement") or {}
    if pl.get("kind") != "sandbox":
        return None
    prev = s.get("workspace_status") or {}
    if prev.get("state") == "discarded":
        return prev
    if pl.get("workspace") == "vm":   # nothing on this machine to look at: the work is a branch (vmjobs.py)
        from .vmjobs import status as vm_status
        return _put(runner, sid, pl, {**merge_status(prev, vm_status(pl), s["created"]), "stale": False, "error": None})
    running = any(j.get("state") == "running" for j in s.get("jobs") or [])
    if raw is None and (running or (runner.busy(sid) and not ending_turn)):
        st = {**prev, "stale": True}
        return _put(runner, sid, pl, st) if prev and not prev.get("stale") else st
    if raw is None:
        r = _bounded(runner, "ws_status", {"placement": pl, **peers(runner, s)}, REFRESH_SECONDS)
        if r.ok:
            raw = {**json.loads(r.text), "error": None}
        else:
            raw = {**{k: v for k, v in prev.items() if k not in ("created_at", "updated_at")},
                   "state": prev.get("state", "active"), "error": r.text[:500]}
    else:
        raw = {**raw, "error": None}
    return _put(runner, sid, pl, {**merge_status(prev, raw, s["created"]), "stale": False})


def check_interrupted(runner) -> list[str]:
    """At startup: recompute the status of every overlay whose last merge was cut short by a crash, so that what it left
    in the real folder shows (`cleanup_error`) without anyone opening the diff. Returns their session ids."""
    out = []
    for s in runner.store.sessions():
        pl = s.get("placement") or {}
        if pl.get("kind") == "sandbox" and pl.get("workspace") == "overlay" and \
                (s.get("workspace_status") or {}).get("state") != "discarded":
            r = runner.executor("ws_interrupted", {"placement": pl}, T.Ctx(cwd="/", timeout=15))
            if not r.ok or r.text != "true":   # asked of the worker: the server's user can't look in there
                continue
            with runner.hold(s["id"], "checked") as busy:
                if not busy:
                    refresh(runner, s["id"])
                    out.append(s["id"])
    return out
