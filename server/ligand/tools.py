"""Tools available to sessions. v0: placement "tin" only (runs as the session user in the session folder).

Each tool: name -> (schema, fn(ctx, **args) -> ToolResult). `ctx` has cwd and env.
Risk flags are computed per call for the log and, later, approvals.
"""
from __future__ import annotations

import contextlib
import os
import re
import secrets
import shlex
import signal
import stat
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from . import pdf
from .htmlmd import html_to_markdown

INLINE_LIMIT = 64 * 1024      # longer outputs are shown as their shape and both ends (shape.py); the rest is in a file
BASH_INLINE = 16 * 1024       # the same for bash: logs and dumps, where the middle is seldom what was asked for


@dataclass
class ToolResult:
    ok: bool
    text: str
    summary: str = ""
    attachments: list = field(default_factory=list)   # images for the model (view_image); not sent by the worker
    cwd: str | None = None   # bash: the folder it ended in, if another one; "": ctx.cwd is gone, so the call wasn't run
    unsure: bool = False     # bash: a `cd` in it probably didn't happen, so what was written along with this call may be meant for elsewhere
    egress: dict | None = None   # web_fetch: where the fetch really went (redirects, status, bytes); the worker logs it host-side


@dataclass
class Ctx:
    cwd: str
    env: dict = field(default_factory=dict)
    timeout: float = 600
    cancelled: callable = lambda: False
    sandbox: dict | None = None   # sandboxed session: where tools may write (sandbox.py); None = unsandboxed
    session: str = ""             # whose call this is: marks what it starts outside a sandbox (session_processes)


MARK = "LIGAND_SESSION"
IN_SANDBOX = False   # True in the process that runs a call inside bwrap (sandbox.main)


def _env(ctx: Ctx, more: dict | None = None) -> dict:
    from .toolbox import folder
    mine = {}
    if ctx.session and not ctx.sandbox:
        from .sandbox import cache_dir
        mine = {MARK: ctx.session, "TOOLBOX": os.path.expanduser(folder(ctx.session)), **_own_tmp(ctx.session),
                "TRANSCRIPT": os.path.expanduser(cache_dir(ctx.session)) + "/spill/transcript.md"}
    return {**os.environ, **ctx.env, **(more or {}), **mine}   # in a sandbox, bwrap sets TOOLBOX


def _shell_env(ctx: Ctx) -> dict:
    """For the agent's own commands: Python's caches go to its temporary folder, because next to an approved skill's scripts they
    would change the skill (skills.py). Never for hooks or ligand itself: they would run bytecode that the agent can write."""
    env = _env(ctx)
    return {**env, "PYTHONPYCACHEPREFIX": ("/tmp" if IN_SANDBOX or ctx.sandbox else env.get("TMPDIR") or "/tmp") + "/pycache"}


def _own_tmp(sid: str) -> dict:
    """{TMPDIR: a folder only this session uses}, so that two sessions' temporary files don't meet. (A sandbox has a /tmp of
    its own.) Short, because sockets go in there and their paths may have 107 characters. If it can't be had, one in ~/.cache. Never
    unset: `rm -rf "$TMPDIR"/*` would then mean /*."""
    name = "ligand-" + re.sub(r"[^A-Za-z0-9_-]", "_", sid)[:40]
    for parent in (tempfile.gettempdir, lambda: os.path.expanduser("~/.cache/ligand-tmp")):
        try:
            d = os.path.join(parent(), name)   # gettempdir() itself fails when no folder can be written to (a full disk)
            os.makedirs(d, mode=0o700, exist_ok=True)
            st = os.lstat(d)      # /tmp is for everyone: someone else may have put something there under that name
            if stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077:
                return {"TMPDIR": d}
        except OSError:
            pass
    return {"TMPDIR": "/nonexistent/" + name}   # commands that need it say so; the others run


def _toolbox_ready(ctx: Ctx, command: str, env: dict) -> None:
    """Make the session's toolbox before a command that mentions it (by $TOOLBOX or by its path), so that the first
    `cat > $TOOLBOX/x` works. In a sandbox it is always there."""
    box = env.get("TOOLBOX")
    if box and ctx.session and not ctx.sandbox and ("TOOLBOX" in command or os.path.basename(box) in command):
        try:
            os.makedirs(box, mode=0o700, exist_ok=True)
        except OSError:
            pass   # a file is in its place, say: the command will tell


class FolderGone(Exception):
    """The folder that relative paths start from can't be used. Nothing is run or written: what was meant for that folder must not
    happen in another one, or make it anew."""

    def __init__(self, cwd: str):
        why = "can't be entered (its permissions?)" if os.path.isdir(cwd) else "isn't there any more"
        super().__init__(f"the current folder, {folder_name(cwd)}, {why}, so this wasn't done")


def plain_name(path: str) -> bool:
    return bool(re.fullmatch(r"[\w./~+@,=:-]{1,250}", path))


def folder_name(path: str) -> str:
    """A folder for a line of ligand's own. Anyone can name a folder (a cloned repo), and a name can read like a sentence: odd ones are
    quoted, so that they can't end ligand's line and start one of theirs."""
    import json as _json
    return path if plain_name(path) else _json.dumps(path if len(path) <= 250 else path[:250] + "...", ensure_ascii=False)


def gone(e: FolderGone) -> ToolResult:
    return ToolResult(False, str(e), "folder gone", cwd="")


def _here(ctx: Ctx) -> str:
    if not os.path.isdir(ctx.cwd) or not os.access(ctx.cwd, os.X_OK):   # (no x after a `chmod -R 644 .`: nothing could start there)
        raise FolderGone(ctx.cwd)
    return ctx.cwd


def _path(ctx: Ctx, p: str) -> str:
    p = os.path.expanduser(p)
    return os.path.normpath(p if os.path.isabs(p) else os.path.join(_here(ctx), p))


CWD_MAX = 4096
# a `cd` of the shell itself: where a command can start, and not right after a parenthesis (a subshell's doesn't last)
CD = re.compile(r"(?:^|[;&|{\n])\s*(?:(?:if|while|until|then|do|else|elif|!|time|builtin|command)\s+)*(?:cd|pushd|popd)(?=$|[\s;&|])")
CD_FAILED = re.compile(r"^bash: line \d+: (?:cd|pushd|popd): ", re.M)   # whatever the exit code: `cd build; ls` ends well


def _cd_lost(command: str, start: str, out: str, ok: bool) -> bool:
    """The shell is where it started. Was it meant to go elsewhere?"""
    if CD_FAILED.search(out):
        return True
    if ok or not CD.search(command):
        return False
    m = re.match(r"""\s*cd\s+("[^"$`\\]*"|'[^']*'|[^\s;&|"'$`\\]+)\s*&&""", command)   # `cd <where it is already> && grep ...`, out of habit
    return not (m and len(CD.findall(command)) == 1
                and os.path.realpath(os.path.join(start, os.path.expanduser(m[1].strip("\"'")))) == os.path.realpath(start))


def _ends_in(env: dict) -> tuple[str, str]:
    """(shell code to put before a command, file): when the shell ends, also by `exit` or an error, it leaves its folder in
    the file. A file, not a pipe: what the command left running would hold that open. On the command's own first line, so that
    the line numbers in error messages stay right. A command with an EXIT trap of its own just isn't followed."""
    out = os.path.join(env.get("TMPDIR") or ("/tmp" if IN_SANDBOX else tempfile.gettempdir()), f".cwd-{secrets.token_hex(8)}")
    # no `exit` in it: bash keeps the command's status by itself, and in a login shell `exit` runs the logout scripts (NixOS's prints)
    end = '{ set +xeu; builtin printf %s "$(builtin pwd -P)" >|' + shlex.quote(out) + '; } 2>/dev/null'
    return f"trap {shlex.quote(end)} EXIT; ", out


def _ended_in(out: str) -> str | None:
    """The folder the shell wrote to that file, if it is one to start from."""
    try:
        fd = os.open(out, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(out)   # there, but closed to us (`umask 777`)
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        p = os.read(fd, CWD_MAX + 1).decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(out)
    # control characters: the folder's name is shown to the model in a line of ligand's own
    return p if os.path.isabs(p) and len(p) <= CWD_MAX and p.isprintable() and os.path.isdir(p) and os.access(p, os.X_OK) else None


def bash(ctx: Ctx, command: str, timeout: float | None = None, background: bool = False) -> ToolResult:
    if background:   # the server turns these into jobs (loop.py -> jobs.py); a bare worker can't track them
        return ToolResult(False, "background jobs are started by the ligand server", "error")
    t = min(float(timeout or ctx.timeout), ctx.timeout)
    env = _shell_env(ctx)
    _toolbox_ready(ctx, command, env)
    start = _here(ctx)
    before, ended = _ends_in(env)
    p = subprocess.Popen(["bash", "-lc", before + command], cwd=start, env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
    deadline = time.monotonic() + t
    chunks: list[bytes] = []

    def read():   # bit by bit, and closing is up to this thread: what the command left running may hold the pipe open
        with p.stdout:
            while b := os.read(p.stdout.fileno(), 65536):
                if done.is_set():
                    continue   # (still read, so that it isn't stopped by a full pipe)
                chunks.append(b)
    done = threading.Event()
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    note = ""
    while p.poll() is None:
        if ctx.cancelled():
            note = "\n[ligand: interrupted]"
        elif time.monotonic() > deadline:
            note = f"\n[ligand: killed after {t:.0f}s]"
        if note:
            os.killpg(p.pid, signal.SIGKILL)  # the whole group, by pgid; never by pattern
            p.wait()
            break
        time.sleep(0.1)
    stopped = bool(note)
    reader.join(2)
    done.set()
    if reader.is_alive() and not note:
        note = "\n[ligand: something this command started was still running" + (
            ", and is stopped now: in this sandbox nothing outlives its call" if IN_SANDBOX else "; its later output isn't shown"
            ) + ". For servers and the like use background=true]"
    out = b"".join(chunks) + note.encode()
    code = p.returncode
    text = out.decode("utf-8", errors="replace").replace(before, "")   # bash quotes the line of a syntax error
    now_in = _ended_in(ended)   # (removes the file in any case)
    unsure = stopped or now_in is None
    if unsure or now_in == os.path.realpath(start):
        now_in = None
    unsure = unsure and bool(CD.search(command))
    lost = unsure or (now_in is None and _cd_lost(command, start, text, code == 0))
    still = f"\n[ligand: no telling which folder this ended in; still in {folder_name(start)}]" if unsure else ""
    return ToolResult(ok=code == 0, text=text + (f"\n[exit {code}]" if code else "") + still,
                      summary=f"exit {code}, {len(text.splitlines())} lines", cwd=now_in, unsure=lost)


def read_file(ctx: Ctx, path: str, offset: int = 1, limit: int = 2000) -> ToolResult:
    fp = _path(ctx, path)
    try:
        with open(fp, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError as e:
        return ToolResult(False, str(e), "error")
    sel = lines[max(offset, 1) - 1: max(offset, 1) - 1 + limit]
    body = "".join(f"{i}\t{l}" for i, l in enumerate(sel, start=max(offset, 1)))
    end = max(offset, 1) - 1 + len(sel)
    if sel and end < len(lines):
        body += f"[ligand: lines {end - len(sel) + 1}-{end} of {len(lines)}; offset={end + 1} reads on]"
    return ToolResult(True, body, f"{len(sel)} of {len(lines)} lines")


def write_file(ctx: Ctx, path: str, content: str) -> ToolResult:
    fp = _path(ctx, path)
    os.makedirs(os.path.dirname(fp) or ".", exist_ok=True)
    with open(fp, "w", encoding="utf-8") as f:
        f.write(content)
    return ToolResult(True, f"wrote {len(content)} chars to {fp}", "written")


def edit_file(ctx: Ctx, path: str, old: str, new: str, replace_all: bool = False) -> ToolResult:
    fp = _path(ctx, path)
    try:
        with open(fp, encoding="utf-8") as f:
            s = f.read()
    except OSError as e:
        return ToolResult(False, str(e), "error")
    n = s.count(old)
    if n == 0:
        return ToolResult(False, "old text not found", "not found")
    if n > 1 and not replace_all:
        return ToolResult(False, f"old text occurs {n} times; add context or set replace_all", "ambiguous")
    s = s.replace(old, new) if replace_all else s.replace(old, new, 1)
    with open(fp, "w", encoding="utf-8") as f:
        f.write(s)
    return ToolResult(True, f"replaced {n if replace_all else 1} occurrence(s) in {fp}", "edited")


FETCH_MAX = 2_000_000     # bytes
PDF_MAX = 50_000_000      # of a PDF, which is no use in part


ARXIV_PDF = re.compile(r"^https?://(?:www\.|export\.)?arxiv\.org/pdf/(\d{4}\.\d{4,5}(?:v\d+)?|[a-z.-]+/\d{7}(?:v\d+)?)(?:\.pdf)?/?(?:[?#].*)?$", re.I)


def _bare(url: str) -> str:
    """A URL without user:pass@, for the egress log."""
    u = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit(u._replace(netloc=u.hostname + (f":{u.port}" if u.port else ""))) if u.username or u.password else url


class _Hops(urllib.request.HTTPRedirectHandler):
    def __init__(self):
        self.hops: list[str] = []

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.hops.append(_bare(newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _get(url: str, trail: dict | None = None) -> tuple[bytes, str]:
    """trail, if given, gets where the fetch went: {url, redirects, final, status, bytes} (Mica #510)."""
    hops = _Hops()
    req = urllib.request.Request(url, headers={"User-Agent": "ligand/0.1"})
    if trail is not None:
        trail.update(url=_bare(url), redirects=hops.hops, final=_bare(url), status=None, bytes=0)
    with urllib.request.build_opener(hops).open(req, timeout=30) as r:
        data = r.read(FETCH_MAX + 1)
        ctype = r.headers.get("content-type", "")
        if pdf.is_pdf(data, ctype):
            data += r.read(PDF_MAX + 1 - len(data))
        if trail is not None:
            trail.update(final=_bare(r.geturl()), status=r.status, bytes=len(data))
        return data, ctype


def _arxiv_html(url: str) -> ToolResult | None:
    """The web version of an arXiv paper, which has its equations as TeX and its figures as images. Not every paper has one."""
    m = ARXIV_PDF.match(url)
    if not m:
        return None
    page = f"https://arxiv.org/html/{m[1]}"
    try:
        data, ctype = _get(page)
    except Exception:  # noqa: BLE001 - then it's the PDF
        return None
    if "html" not in ctype or b"ltx_document" not in data or len(data) > FETCH_MAX:
        return None
    text = html_to_markdown(data.decode("utf-8", errors="replace"), page)
    return ToolResult(True, f"[ligand: this is arXiv's web version of the PDF, {page}. Figures are image links: to see one, get it "
                            f"with curl and open it with view_image.]\n\n{text}", f"arXiv web version, {len(data)} bytes")


def web_fetch(ctx: Ctx, url: str) -> ToolResult:
    if not re.match(r"^https?://", url):
        return ToolResult(False, "only http(s) URLs", "error")
    paper = _arxiv_html(url)
    if paper:
        return paper
    trail: dict = {}
    try:
        res = _fetched(url, trail)
    except Exception as e:  # noqa: BLE001 - report any fetch failure to the model
        if trail and trail["redirects"]:
            trail["final"] = trail["redirects"][-1]   # sent there, whether or not it got an answer
        if trail and isinstance(e, urllib.error.HTTPError):
            trail.update(final=_bare(e.url or trail["final"]), status=e.code)
        res = ToolResult(False, f"fetch failed: {e}", "error")
    if trail:
        res.egress = trail
        to, frm = urllib.parse.urlsplit(trail["final"]).hostname, urllib.parse.urlsplit(trail["url"]).hostname
        if to and to != frm:
            res.summary = f"{res.summary} -> {to}"
    return res


def _fetched(url: str, trail: dict) -> ToolResult:
    data, ctype = _get(url, trail)
    if pdf.is_pdf(data, ctype):
        if len(data) > PDF_MAX:
            return ToolResult(False, f"this PDF is over {PDF_MAX // 1_000_000} MB; get it with curl and read it with pdftotext", "too large")
        try:
            text, pages = pdf.to_text(data, IN_SANDBOX)
        except pdf.PdfError as e:
            return ToolResult(False, f"this is a PDF ({len(data)} bytes), and its text can't be read: {e}. curl gets the file itself.",
                              "unreadable PDF")
        return ToolResult(True, f"[ligand: the text of a PDF. Figures are missing, equations and tables may be jumbled. To see page N: get the "
                                f"file with curl, `pdftoppm -png -r 100 -f N -l N file.pdf page`, then view_image.]\n\n{text}",
                          f"PDF, {pages} page{'s' * (pages != 1)}, {len(data)} bytes")
    if b"\0" in data[:8192] and not re.search(r"utf-?(16|32)", ctype, re.I):
        return ToolResult(False, f"this is not text ({ctype or 'no content type'}); curl gets the file itself", "not text")
    cut, data = len(data) > FETCH_MAX, data[:FETCH_MAX]
    text = data.decode("utf-8", errors="replace")
    if "html" in ctype:
        # full markdown, no truncation here: loop.py caps inline output and spills the rest to a file
        text = html_to_markdown(text, url)
    if cut:
        text += f"\n[ligand: only the first {FETCH_MAX} bytes of this page were fetched; curl gets all of it]"
    return ToolResult(True, text, f"{len(data)} bytes, {ctype}")


def check_dir(ctx: Ctx, path: str) -> ToolResult:
    """Internal (not offered to models): resolve a session folder as the session user.
    The server runs as `ligand` and can't see /home, so the worker answers this."""
    rp = os.path.realpath(os.path.expanduser(path))
    if os.path.isdir(rp):
        return ToolResult(True, rp, "dir")
    return ToolResult(False, f"{rp} is not an existing directory (as {os.environ.get('USER', '?')})", "missing")


def list_dirs(ctx: Ctx, path: str = "~", hidden: bool = False) -> ToolResult:
    """Internal: directories in `path`, as the session user (for the folder picker)."""
    import json as _json
    rp = os.path.realpath(os.path.expanduser(path or "~"))
    try:
        names = sorted(os.listdir(rp), key=str.lower)
    except FileNotFoundError:
        return ToolResult(False, f"No folder at {rp}", "error")
    except PermissionError:
        return ToolResult(False, f"No permission to open {rp}", "error")
    except OSError as e:
        return ToolResult(False, f"Can't open {rp}: {e.strerror}", "error")
    entries = []
    for n in names:
        if n.startswith(".") and not hidden:
            continue
        fp = os.path.join(rp, n)
        if os.path.isdir(fp) and not os.path.islink(fp):
            entries.append({"name": n, "path": fp, "is_git": os.path.isdir(os.path.join(fp, ".git"))})
        if len(entries) >= 500:
            break
    parent = os.path.dirname(rp) if rp != "/" else None
    return ToolResult(True, _json.dumps({"path": rp, "parent": parent, "entries": entries}), "ok")


def find_projects(ctx: Ctx, depth: int = 2) -> ToolResult:
    """Internal: git repos up to `depth` levels under the home directory."""
    import json as _json
    home = os.path.expanduser("~")
    out = []
    def walk(d, level):
        if level > depth or len(out) >= 200:
            return
        try:
            names = sorted(os.listdir(d), key=str.lower)
        except OSError:
            return
        for n in names:
            fp = os.path.join(d, n)
            if n.startswith(".") or n in ("node_modules", "nix", "go") or os.path.islink(fp) or not os.path.isdir(fp):
                continue
            if os.path.isdir(os.path.join(fp, ".git")):
                out.append({"path": fp, "name": n, "is_git": True})
            else:
                walk(fp, level + 1)
    walk(home, 1)
    return ToolResult(True, _json.dumps(out), "ok")


def read_image(ctx: Ctx, path: str, max_bytes: int = 5 * 1024 * 1024, who: str = "view_image") -> ToolResult:
    """Internal: a file's bytes (base64), read as the session user for view_image or pewter_post(file=...).
    The server checks what it is; this only refuses what is plainly too big to bother sending."""
    import base64
    import json as _json
    fp = _path(ctx, path)
    try:
        size = os.stat(fp).st_size
        if not os.path.isfile(fp):
            return ToolResult(False, f"{fp} is not a file", "not a file")
        if size > max_bytes:
            if who == "view_image":
                return ToolResult(False, f"{fp} is {size / 1e6:.1f} MB; view_image takes at most {max_bytes / 1e6:.0f} MB. "
                                         "ligand can't resize images itself: make a smaller copy first (e.g. `magick in.png "
                                         "-resize 2000x2000 small.png`, or Python PIL if installed) and view that.",
                                  "too large")
            return ToolResult(False, f"{fp} is {size / (1024 * 1024):.1f} MiB; {who} takes at most {max_bytes // (1024 * 1024)} MiB",
                              "too large")
        with open(fp, "rb") as f:
            data = f.read(max_bytes + 1)
        if len(data) > max_bytes:
            return ToolResult(False, f"{fp} grew past {max_bytes // (1024 * 1024)} MiB while being read", "too large")
    except OSError as e:
        return ToolResult(False, f"can't read {fp}: {e.strerror or e}", "error")
    return ToolResult(True, _json.dumps({"path": fp, "b64": base64.b64encode(data).decode()}), f"{len(data)} bytes")


HOOK_OUTPUT_MAX = 1_000_000   # bytes of stdout / stderr kept from one hook run


def run_hook(ctx: Ctx, command: str, stdin: str = "", args: list | None = None, env: dict | None = None) -> ToolResult:
    """Internal: run one Claude-Code-style command hook as the session user. Shell form (`bash -c command`) unless
    `args` is given (exec form: [command, *args], no shell). JSON text: {code, stdout, stderr, timed_out, error}.
    code is null when the hook didn't start, timed out or was cancelled."""
    import json as _json
    argv = [command, *[str(a) for a in args]] if args is not None else ["bash", "-c", command]
    out = {"code": None, "stdout": "", "stderr": "", "timed_out": False, "error": None}
    try:
        p = subprocess.Popen(argv, cwd=ctx.cwd, env=_env(ctx, env), stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    except OSError as e:
        out["error"] = f"failed to start: {e.strerror or e}"
        return ToolResult(False, _json.dumps(out), "hook failed to start")
    bufs: dict[str, bytes] = {}

    def pump(name, f):
        bufs[name] = f.read(HOOK_OUTPUT_MAX)
        f.read()   # drain the rest so the hook never blocks on a full pipe

    readers = [threading.Thread(target=pump, args=(n, f), daemon=True) for n, f in (("o", p.stdout), ("e", p.stderr))]
    for r in readers:
        r.start()
    try:
        p.stdin.write(stdin.encode())
        p.stdin.close()
    except OSError:   # the hook didn't read its input (exited early): fine
        pass
    deadline = time.monotonic() + ctx.timeout
    while p.poll() is None:
        if ctx.cancelled() or time.monotonic() > deadline:
            out["timed_out"] = not ctx.cancelled()
            out["error"] = "timed out" if out["timed_out"] else "cancelled"
            os.killpg(p.pid, signal.SIGKILL)  # the whole group, by pgid
            p.wait()
            break
        time.sleep(0.02)
    for r in readers:
        r.join(5)   # a background child that kept the pipes open is not waited for
    for f in (p.stdout, p.stderr):
        if not any(r.is_alive() for r in readers):
            f.close()
    out["stdout"] = bufs.get("o", b"").decode("utf-8", errors="replace")
    out["stderr"] = bufs.get("e", b"").decode("utf-8", errors="replace")
    if out["error"] is None:
        out["code"] = p.returncode
    return ToolResult(True, _json.dumps(out), f"hook exit {out['code']}")


PROCESSES_MAX = 50
_SAFE_WORDS = {"run", "dev", "start", "serve", "server", "watch", "build", "test", "exec", "-m"}
_SCRIPT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,40}\.(?:py|js|mjs|cjs|ts|sh|rb|pl|jar)|http\.server")


def _proc_label(cmdline: bytes, comm: str) -> str:
    """A process for people to recognise: the program's name, then at most three words of its arguments that can't be a
    secret (npm run dev, python server.py). It stops at the first one that could."""
    words = [w.decode("utf-8", "replace") for w in cmdline.split(b"\0") if w]
    words = words[0].split()[:8] + words[1:] if words else []   # setproctitle: the whole title is argv[0]
    name = os.path.basename(words[0]) if words else ""
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,40}:?", name):
        name = re.sub(r"[^A-Za-z0-9_.+-]", "?", comm)[:40] or "?"
    out = [name.rstrip(":")]
    for w in words[1:4]:
        w = os.path.basename(w) if _SCRIPT.fullmatch(os.path.basename(w)) else w
        if w not in _SAFE_WORDS and not _SCRIPT.fullmatch(w):
            break
        out.append(w)
    return " ".join(out)


def session_processes(ctx: Ctx, session: str) -> ToolResult:
    """Internal: what tool calls of this session started outside a sandbox that still runs: [{pid, cmd}]. Best effort: it
    goes by the mark in their environment (_env), which a program can drop (a service manager, `env -i`, a tmux server
    that was there before). Nothing else of any environment leaves this function, and nothing is stopped."""
    import json as _json
    mark, out = f"{MARK}={session}".encode(), []
    for pid in sorted(int(n) for n in os.listdir("/proc") if n.isdigit()):
        try:
            if pid == os.getpid() or os.stat(f"/proc/{pid}").st_uid != os.getuid():
                continue
            with open(f"/proc/{pid}/environ", "rb") as f:
                if mark not in f.read().split(b"\0"):
                    continue
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmdline = f.read(4096)
            with open(f"/proc/{pid}/comm") as f:
                comm = f.read().strip()
        except (OSError, ValueError):   # gone, or not ours to look at
            continue
        if _proc_start(pid) is not None:
            out.append({"pid": pid, "cmd": _proc_label(cmdline, comm)})
    return ToolResult(True, _json.dumps(out[:PROCESSES_MAX]), f"{len(out)} processes")


def hook_settings(ctx: Ctx, path: str | None = None) -> ToolResult:
    """Internal: the session user's home, plus only the `hooks` and `disableAllHooks` keys of their Claude Code
    settings (default ~/.claude/settings.json; nothing else in that file, e.g. `env`, ever leaves the worker)."""
    import json as _json
    home = os.path.expanduser("~")
    out = {"home": home, "hooks": {}, "disableAllHooks": False, "error": None}
    if path:
        fp = os.path.expanduser(path)
        try:
            with open(fp, encoding="utf-8") as f:
                s = _json.load(f)
            if isinstance(s, dict):
                out["hooks"] = s.get("hooks") if isinstance(s.get("hooks"), dict) else {}
                out["disableAllHooks"] = bool(s.get("disableAllHooks"))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            out["error"] = f"can't read {fp}: {type(e).__name__}"
    return ToolResult(True, _json.dumps(out), "ok")



# ---- background jobs (internal; the server's jobs.py drives them) --------------------------------------
# A job is `bash -lc <command>` in its own session/process group, started by the worker as the session user.
# Files in `dir` (~/.cache/ligand/sessions/<sid>/jobs): <job>.json (pid, start time), <job>.log (stdout+stderr),
# <job>.exit (exit code written by the wrapper shell, or "killed"). The worker keeps no state, so a restarted
# worker (or server) re-adopts running jobs from these files; a job whose process is gone with no exit file
# is "lost" (e.g. the machine rebooted).
# Arguments after $3 are a sandbox prefix (bwrap ... --) for the command itself; the wrapper stays outside it.
# The exit file is written with noclobber (O_EXCL: never through a planted symlink) and renamed into place.
# Two sandboxes of a session that mount its overlay at the same moment (a job and the next command): one can lose that race. bwrap says so
# before it runs anything, so it is started again (sandbox.run_sandboxed does the same).
JOB_WRAP = r"""for n in 1 2 3 4 5; do
"${@:4}" bash -lc "$1" >>"$2" 2>&1 </dev/null; c=$?
[[ $# -gt 3 && $c -ne 0 && $n -lt 5 ]] || break
mapfile -n 2 l < <(head -c 4096 "$2")
[[ ${#l[@]} = 1 && ${l[0]} = "bwrap: Can't make overlay mount"* ]] || break
sleep 0.$n; : >"$2"
done
set -C; echo $c >"$3.$$"; mv -f "$3.$$" "$3"
"""
JOB_ID = re.compile(r"job_[A-Za-z0-9]{1,40}")
TAIL_BYTES = 64 * 1024

# Where systemd is available (tin: iodide has a lingering user manager), each job runs in its own transient
# user scope `ligand-job-<job>.scope`. That takes it out of the worker's cgroup, so the worker unit can keep
# KillMode=control-group: `systemctl stop ligand-worker` still kills every foreground tool and hook, while jobs
# survive worker restarts. Emergency stop for all jobs (as the session user):
#   systemctl --user stop 'ligand-job-*'
# Without systemd (tests, local mode) jobs are plain process groups, as before. LIGAND_JOB_SYSTEMD=0 forces that.
_systemd_ok: bool | None = None


def _user_bus_env() -> dict:
    run = f"/run/user/{os.getuid()}"
    return {"XDG_RUNTIME_DIR": run, "DBUS_SESSION_BUS_ADDRESS": f"unix:path={run}/bus"}


def job_systemd() -> bool:
    """Can we put jobs in user scopes? Probed once (a no-op scope) and cached."""
    global _systemd_ok
    if os.environ.get("LIGAND_JOB_SYSTEMD") == "0":
        return False
    if _systemd_ok is None:
        import shutil
        env = {**os.environ, **_user_bus_env()}
        try:
            _systemd_ok = bool(shutil.which("systemd-run")) and os.path.exists(f"/run/user/{os.getuid()}/bus") and \
                subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "--collect", "--expand-environment=no", "true"], env=env,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=15).returncode == 0
        except (OSError, subprocess.SubprocessError):
            _systemd_ok = False
    return _systemd_ok


def _job_unit(job: str) -> str:
    return f"ligand-job-{job}.scope"


def _systemctl(*args: str) -> bool:
    try:
        return subprocess.run(["systemctl", "--user", *args], env={**os.environ, **_user_bus_env()},
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _job_files(dir: str, job: str) -> tuple[str, str, str, str]:
    if not JOB_ID.fullmatch(job or ""):
        raise ValueError(f"bad job id {job!r}")
    d = os.path.expanduser(dir)
    b = os.path.join(d, job)
    return d, b + ".json", b + ".log", b + ".exit"


def _proc_start(pid: int) -> int | None:
    """Kernel start time of a live (non-zombie) pid, which tells a reused pid apart from ours."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            fields = f.read().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return None
    return None if fields[0] in ("Z", "X") else int(fields[19])


def _open_ro(path: str):
    """Open a job/spill file for reading without following a symlink, and only if it's a regular file."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        import stat as _st
        if not _st.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path} is not a regular file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _write_new(path: str, data: bytes, mode: int = 0o600) -> None:
    """Create `path` exclusively (O_EXCL | O_NOFOLLOW): never overwrites, never follows a symlink."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    with os.fdopen(fd, "wb") as f:
        os.fchmod(fd, mode)
        f.write(data)


def _tail(path: str, lines: int) -> str:
    try:
        with _open_ro(path) as f:
            f.seek(0, 2)
            n = f.tell()
            f.seek(max(0, n - TAIL_BYTES))
            data = f.read()
    except OSError:
        return ""
    out = data.decode("utf-8", errors="replace").splitlines()[-max(0, lines):] if lines > 0 else []
    return "\n".join(out)[-8000:]


def _job_state(dir: str, job: str, lines: int = 0) -> dict:
    import json as _json
    _, meta_p, log, exit_p = _job_files(dir, job)
    try:
        with _open_ro(meta_p) as f:
            meta = _json.load(f)
    except (OSError, ValueError):
        return {"job": job, "state": "lost", "exit_code": None, "ended": None, "log": log,
                "error": "no record of this job"}

    def ended():
        code = None
        try:
            with _open_ro(exit_p) as f:
                code = f.read(64).decode(errors="replace").strip()
                return code, os.fstat(f.fileno()).st_mtime
        except OSError:
            return None, None
    code, at = ended()
    if code is None and _proc_start(meta["pid"]) == meta.get("start_ticks") and meta.get("start_ticks") is not None:
        st = {"state": "running", "exit_code": None, "ended": None}
    else:
        if code is None:
            code, at = ended()   # it may have finished between the two looks
        if code is None:
            st = {"state": "lost", "exit_code": None, "ended": time.time()}
        elif code == "killed":
            st = {"state": "killed", "exit_code": None, "ended": at}
        else:
            st = {"state": "exited", "exit_code": int(code) if code.lstrip("-").isdigit() else None, "ended": at}
    out = {"job": job, "pid": meta["pid"], "log": log, **st}
    try:
        out["bytes"] = os.lstat(log).st_size
    except OSError:
        out["bytes"] = 0
    if lines:
        out["tail"] = _tail(log, lines)
    return out


def job_start(ctx: Ctx, dir: str, job: str, command: str, stdin_fifo: bool = False) -> ToolResult:
    """`stdin_fifo`: the job reads its stdin from a FIFO next to its log (<job>.in), which job_write writes to; the
    job holds it open read-write itself, so it never sees end-of-input between writes (a long-lived Claude Code)."""
    import json as _json
    d, meta_p, log, exit_p = _job_files(dir, job)
    if not ctx.sandbox:
        _here(ctx)
    from .sandbox import job_prefix
    try:
        prefix = job_prefix(ctx)   # sandboxed session: the job runs in bwrap too (never outside it)
    except RuntimeError as e:
        return ToolResult(False, str(e), "no sandbox")
    from .sandbox import private_dir
    try:
        private_dir(d)   # never mounted into a sandbox; refused if anything in it was replaced by a symlink
        _write_new(log, b"")   # ours, a regular file: the wrapper only appends to it
    except OSError as e:
        return ToolResult(False, f"can't use the job dir: {e}", "error")
    if stdin_fifo:
        on_vm = bool(prefix) and "vm" in (ctx.sandbox or {})
        if prefix and not on_vm:
            return ToolResult(False, "a job with a stdin pipe can't run in a sandbox yet", "error")
        import shlex as _shlex
        fifo = os.path.join(d, job + ".in")
        try:
            os.mkfifo(fifo, 0o600)
        except OSError as e:
            return ToolResult(False, f"can't make the job's input pipe: {e}", "error")
        if on_vm:   # the FIFO is here, the process on the VM: ssh's stdin is the FIFO, and ssh carries it over
            prefix = ["bash", "-c", 'exec 0<>"$0"; exec "$@"', fifo, *prefix]
        else:
            command = f"exec 0<>{_shlex.quote(fifo)}\n{command}"
    env = _shell_env(ctx)
    _toolbox_ready(ctx, command, env)
    argv = ["bash", "-c", JOB_WRAP, "ligand-job", command, log, exit_p, *prefix]
    unit = None
    if job_systemd():   # systemd-run --scope execs argv itself, so the pid below is still the wrapper's
        unit = _job_unit(job)
        env.update(_user_bus_env())
        argv = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--expand-environment=no", f"--unit={unit}", "--", *argv]      # (or systemd fills in ${...} itself)
    p = subprocess.Popen(argv, cwd="/" if prefix else ctx.cwd, env=env,   # bwrap goes to ctx.cwd itself: what has that name outside may be another folder
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)   # own session + process group (pgid = pid): outlives the call
    meta = {"job": job, "pid": p.pid, "start_ticks": _proc_start(p.pid), "command": command, "cwd": ctx.cwd,
            "started": time.time(), "unit": unit}
    threading.Thread(target=p.wait, daemon=True).start()   # reap it while we live; init reaps it after a restart
    if unit:   # systemd-run joins the scope before it execs the job: wait, so a worker stop now can't take it along
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and p.poll() is None:
            try:
                with open(f"/proc/{p.pid}/cgroup") as f:
                    if unit in f.read():
                        break
            except OSError:
                break
            time.sleep(0.01)
    tmp = f"{meta_p}.{os.getpid()}.{threading.get_ident()}.tmp"
    _write_new(tmp, _json.dumps(meta).encode())
    os.replace(tmp, meta_p)
    return ToolResult(True, _json.dumps({**meta, "log": log}), "started")


def job_poll(ctx: Ctx, jobs: list, lines: int = 20) -> ToolResult:
    """States of several jobs at once ([{dir, job}]); finished ones carry the last `lines` lines of output."""
    import json as _json
    out = {}
    for j in jobs:
        try:
            s = _job_state(j["dir"], j["job"])
            if s["state"] != "running":
                s["tail"] = _tail(s["log"], lines)
        except (ValueError, KeyError) as e:
            s = {"job": j.get("job"), "state": "lost", "exit_code": None, "ended": None, "error": str(e)}
        out[j.get("job")] = s
    return ToolResult(True, _json.dumps(out), "ok")


def job_tail(ctx: Ctx, dir: str, job: str, lines: int = 40) -> ToolResult:
    import json as _json
    return ToolResult(True, _json.dumps(_job_state(dir, job, max(1, min(int(lines or 40), 500)))), "ok")


JOB_LINE_MAX = 48 << 20   # job_read: the longest single line it reads on for (bytes)


def job_read(ctx: Ctx, dir: str, job: str, offset: int = 0, most: int = 262144) -> ToolResult:
    """The job's state plus its log from byte `offset` on (at most `most` bytes, cut at the last whole line while it
    runs), for a reader that follows the output as it comes: the Claude Code backend (claude_code.py)."""
    import json as _json
    st = _job_state(dir, job)
    off, most = max(0, int(offset or 0)), max(1, min(int(most or 262144), 4 << 20))
    try:
        with _open_ro(st["log"]) as f:
            f.seek(off)
            data = f.read(most)
            # one line longer than `most` (Claude Code's Read of an image is a single multi-MB JSON line): read on to its
            # end, or the reader would get nothing forever and the turn hang (Sylvia 12-31). Past LINE_MAX it's cut.
            while len(data) >= most and b"\n" not in data and len(data) < JOB_LINE_MAX:
                more = f.read(min(4 << 20, JOB_LINE_MAX - len(data)))
                if not more:
                    break
                data += more
                if b"\n" in more:
                    data = data[:data.index(b"\n") + 1]
                    break
    except OSError:
        data = b""
    if b"\n" not in data and len(data) >= JOB_LINE_MAX:   # a monster line: pass it on cut, so the reader moves past it
        pass
    elif st["state"] == "running" or len(data) >= most:
        cut = data.rfind(b"\n") + 1      # only whole lines; the rest comes with the next read
        data = data[:cut]
    st["data"], st["next"] = data.decode("utf-8", errors="replace"), off + len(data)
    st["more"] = len(data) > 0 and st["next"] < st.get("bytes", 0)
    return ToolResult(True, _json.dumps(st), "ok")


def job_write(ctx: Ctx, dir: str, job: str, data: str) -> ToolResult:
    """Write `data` to a running job's stdin pipe (job_start stdin_fifo): Claude Code's stream-json input."""
    import stat as _st
    d, _, _, _ = _job_files(dir, job)
    if _job_state(dir, job)["state"] != "running":
        return ToolResult(False, "the job isn't running", "not running")
    path = os.path.join(d, job + ".in")
    import errno as _errno
    deadline = time.monotonic() + 10
    while True:   # a job that has only just started may not have opened its end yet (ENXIO until it does)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
            break
        except OSError as e:
            if e.errno != _errno.ENXIO or time.monotonic() > deadline or _job_state(dir, job)["state"] != "running":
                return ToolResult(False, f"can't open the job's input pipe: {e}", "error")
            time.sleep(0.05)
    try:
        if not _st.S_ISFIFO(os.fstat(fd).st_mode):
            return ToolResult(False, "the job's input isn't a pipe", "error")
        buf = data.encode()
        deadline = time.monotonic() + 10      # its own 10 s, apart from the wait for the pipe to open
        while buf:
            try:
                buf = buf[os.write(fd, buf):]
            except BlockingIOError:
                if time.monotonic() > deadline or _job_state(dir, job)["state"] != "running":
                    return ToolResult(False, "timed out writing to the job's input pipe", "error")
                time.sleep(0.02)
    except OSError as e:
        return ToolResult(False, f"can't write to the job: {e}", "error")
    finally:
        os.close(fd)
    return ToolResult(True, "written", "ok")


def job_kill(ctx: Ctx, dir: str, job: str, grace: float = 3.0) -> ToolResult:
    """SIGTERM the job, SIGKILL it after `grace` s: its whole systemd scope when it has one (that also catches
    children that left the process group), and its process group by the recorded pid (checked against its start
    time so a reused pid is never hit). Never by pattern."""
    import json as _json
    d, meta_p, log, exit_p = _job_files(dir, job)
    s = _job_state(dir, job)
    if s["state"] != "running":
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(d, job + ".in"))
        return ToolResult(True, _json.dumps(s), s["state"])
    with _open_ro(meta_p) as f:
        meta = _json.load(f)
    pgid = meta["pid"]
    # mark it first, so a poll during the grace period never mistakes the dying job for a lost one
    tmp = f"{exit_p}.{os.getpid()}.kill"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    _write_new(tmp, b"killed\n")
    os.replace(tmp, exit_p)
    unit = meta.get("unit")
    if unit:
        _systemctl("kill", "--signal=TERM", unit)
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and _proc_start(pgid) == meta.get("start_ticks"):
        time.sleep(0.05)
    if unit:   # stop also SIGKILLs whatever is left in the scope (after its stop timeout) and removes it
        _systemctl("kill", "--signal=KILL", unit)
        _systemctl("stop", unit)
    try:   # stragglers that ignored TERM (a pgid can't be reused while its group still has members)
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    with contextlib.suppress(OSError):
        os.unlink(os.path.join(d, job + ".in"))
    return ToolResult(True, _json.dumps(_job_state(dir, job, 20)), "killed")


def spill_write(ctx: Ctx, dir: str, name: str, content: str) -> ToolResult:
    """Internal: save a large tool output for the agent to reopen. In the session's spill dir (read-only inside a
    sandbox), created exclusively and never through a symlink; a taken name gets a -N suffix. Text = the path."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", name or "") or name.startswith("."):
        return ToolResult(False, f"bad spill name {name!r}", "bad arguments")
    from .sandbox import private_dir
    d = private_dir(dir)
    stem, ext = os.path.splitext(name)
    for i in range(100):
        fp = os.path.join(d, name if i == 0 else f"{stem}-{i}{ext}")
        try:
            _write_new(fp, content.encode("utf-8"))
            return ToolResult(True, fp, "spilled")
        except FileExistsError:
            continue
    return ToolResult(False, "no free spill name", "error")


def spill_exists(ctx: Ctx, path: str) -> ToolResult:
    """Internal: is this saved output still there (a regular file)? Text = yes | no."""
    try:
        _open_ro(path).close()
        return ToolResult(True, "yes", "exists")
    except FileNotFoundError:
        return ToolResult(True, "no", "missing")
    except OSError as e:
        return ToolResult(False, str(e), "error")


def mcp_stage(ctx: Ctx, dir: str, name: str, content: str) -> ToolResult:
    """Internal: stage a 0600 MCP config JSON for Claude Code, either in the session's private job dir on tin
    or on /run (tmpfs, outside the git checkout) on a throwaway VM, over stdin so secrets never appear in argv."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", name or "") or name.startswith("."):
        return ToolResult(False, f"bad mcp config name {name!r}", "bad arguments")
    sp = ctx.sandbox or {}
    if "vm" in sp or sp.get("workspace") == "vm":
        from . import vmjob as VJ
        vm = sp.get("vm") if isinstance(sp.get("vm"), dict) else {}
        if not vm.get("host") and not vm.get("ssh"):
            return ToolResult(False, "this VM session has no VM yet", "no sandbox")
        if vm.get("ssh"):   # local fake-ssh transport in tests: next to the VM workspace root, outside the repo
            parent = os.path.dirname((sp.get("root") or "/tmp/ws").rstrip("/")) or "/tmp"
            dest = os.path.join(parent, "." + name)
        else:
            dest = f"/run/ligand-{name}"
        tag = f"LIGAND_MCP_{secrets.token_hex(8)}"
        body = content if content.endswith("\n") else content + "\n"
        try:
            VJ.ssh_run(vm, f"mkdir -p {shlex.quote(os.path.dirname(dest))} && umask 077 && "
                           f"cat > {shlex.quote(dest)} <<'{tag}'\n{body}{tag}\n"
                           f"chmod 600 {shlex.quote(dest)}")
        except (OSError, subprocess.SubprocessError) as e:
            return ToolResult(False, f"couldn't stage MCP config on VM: {e}", "error")
        return ToolResult(True, dest, "staged")
    from .sandbox import private_dir
    try:
        d = private_dir(os.path.expanduser(dir))
        fp = os.path.join(d, name)
        tmp = f"{fp}.{os.getpid()}.{threading.get_ident()}.tmp"
        _write_new(tmp, content.encode("utf-8"), 0o600)
        os.replace(tmp, fp)
        return ToolResult(True, fp, "staged")
    except OSError as e:
        return ToolResult(False, f"couldn't stage MCP config: {e}", "error")


INTERNAL = {"spill_write": spill_write, "spill_exists": spill_exists, "mcp_stage": mcp_stage, "check_dir": check_dir, "list_dirs": list_dirs, "find_projects": find_projects, "read_image": read_image,
            "session_processes": session_processes, "run_hook": run_hook, "hook_settings": hook_settings,
            "job_start": job_start, "job_poll": job_poll, "job_tail": job_tail, "job_kill": job_kill, "job_read": job_read, "job_write": job_write}


def _schema(name, desc, props, required):
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": {
        "type": "object", "properties": props, "required": required}}}


TOOLS = {
    "bash": (_schema("bash", "Run a shell command. The current folder is kept between calls: after `cd` you stay there, so there's "
                             "no need to repeat it, and later calls of the same reply start there too. Returns combined stdout/stderr. Foreground "
                             "commands are killed after 10 minutes: for builds, training or anything long, set "
                             "background=true to get a job id at once (output goes to a log file); you get a notice "
                             "when it exits, and are woken if idle. See job_status / job_kill / job_list.",
                     {"command": {"type": "string"}, "timeout": {"type": "number", "description": "seconds"},
                      "background": {"type": "boolean", "description": "run as a background job"}},
                     ["command"]), bash),
    "read_file": (_schema("read_file", "Read a text file with line numbers; `offset` (first line) and `limit` (number of lines) for a part of it. "
                                       "Relative paths start in the current folder, as in bash.",
                          {"path": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}},
                          ["path"]), read_file),
    "write_file": (_schema("write_file", "Create or overwrite a file.",
                           {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
                   write_file),
    "edit_file": (_schema("edit_file", "Replace exact text in a file. `old` must be unique unless replace_all.",
                          {"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"},
                           "replace_all": {"type": "boolean"}}, ["path", "old", "new"]), edit_file),
    "web_fetch": (_schema("web_fetch", "Fetch a URL and return its text (HTML pages as Markdown of the main content, PDFs as plain text by page).",
                          {"url": {"type": "string"}}, ["url"]), web_fetch),
}

OUTWARD = re.compile(r"\b(git\s+push|gh\s+(pr|issue|release|repo)\s+(create|comment|edit|delete)|curl\b.*-X\s*(POST|PUT|DELETE)"
                     r"|letters\s+send|ssh\b|scp\b|rsync\b)")
SPEND = re.compile(r"\b(vastai|vast\s+create|fal\b|with-secret\s+\S*(vast|fal|openai|anthropic|gemini|openrouter))", re.I)


def risk_flags(name: str, args: dict) -> list[str]:
    flags = []
    if name in ("web_fetch", "pewter_read", "pewter_inbox", "pewter_search"):   # others' words
        flags.append("untrusted_input")
    if name == "pewter_post":   # seen by people and agents outside ligand, and may wake them (pewter.py)
        flags.append("outward")
    if name == "bash":
        c = args.get("command", "")
        if OUTWARD.search(c):
            flags.append("outward")
        if SPEND.search(c):
            flags.append("spend")
        if re.search(r"\brm\s+-[a-zA-Z]*r", c):
            flags.append("delete")
    if name in ("write_file", "edit_file"):
        flags.append("write")
    return flags


from . import ctxfiles as _ctxfiles  # noqa: E402 - instruction-file internals (it imports ToolResult/Ctx from here)

INTERNAL.update(_ctxfiles.INTERNAL)

from . import toolbox as _toolbox  # noqa: E402
INTERNAL["toolbox_look"] = _toolbox.toolbox_look

from . import transcript as _transcript  # noqa: E402,F401 - adds its own to INTERNAL, so that either may be imported first

from . import skills as _skills  # noqa: E402,F401 - the same

from . import board as _board  # noqa: E402,F401 - the same

from . import workspace as _ws  # noqa: E402,F401 - sandbox workspaces (git worktree / overlay); imports this module

from . import vmjob as _vmjob  # noqa: E402,F401 - vm_key / vm_attach / vm_detach: the worker half of a VM job
