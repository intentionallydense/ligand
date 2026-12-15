"""Tools available to sessions. v0: placement "tin" only (runs as the session user in the session folder).

Each tool: name -> (schema, fn(ctx, **args) -> ToolResult). `ctx` has cwd, env, and a `taint()` callback.
Risk flags are computed per call for the log and, later, approvals.
"""
from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
import urllib.request
from dataclasses import dataclass, field

from .htmlmd import html_to_markdown

INLINE_LIMIT = 64 * 1024


@dataclass
class ToolResult:
    ok: bool
    text: str
    summary: str = ""
    taints: bool = False
    attachments: list = field(default_factory=list)   # images for the model (view_image); not sent by the worker


@dataclass
class Ctx:
    cwd: str
    env: dict = field(default_factory=dict)
    timeout: float = 600
    cancelled: callable = lambda: False


def _path(ctx: Ctx, p: str) -> str:
    return os.path.normpath(os.path.join(ctx.cwd, os.path.expanduser(p)))


def bash(ctx: Ctx, command: str, timeout: float | None = None) -> ToolResult:
    t = min(float(timeout or ctx.timeout), ctx.timeout)
    env = {**os.environ, **ctx.env}
    p = subprocess.Popen(["bash", "-lc", command], cwd=ctx.cwd, env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
    deadline = time.monotonic() + t
    chunks: list[bytes] = []
    reader = threading.Thread(target=lambda: chunks.append(p.stdout.read()), daemon=True)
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
    reader.join(5)
    p.stdout.close()
    out = b"".join(chunks) + note.encode()
    code = p.returncode
    text = out.decode("utf-8", errors="replace")
    return ToolResult(ok=code == 0, text=text + (f"\n[exit {code}]" if code else ""),
                      summary=f"exit {code}, {len(text.splitlines())} lines")


def read_file(ctx: Ctx, path: str, offset: int = 1, limit: int = 2000) -> ToolResult:
    fp = _path(ctx, path)
    try:
        with open(fp, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError as e:
        return ToolResult(False, str(e), "error")
    sel = lines[max(offset, 1) - 1: max(offset, 1) - 1 + limit]
    body = "".join(f"{i}\t{l}" for i, l in enumerate(sel, start=max(offset, 1)))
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


def web_fetch(ctx: Ctx, url: str) -> ToolResult:
    if not re.match(r"^https?://", url):
        return ToolResult(False, "only http(s) URLs", "error")
    req = urllib.request.Request(url, headers={"User-Agent": "ligand/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read(2_000_000)
            ctype = r.headers.get("content-type", "")
    except Exception as e:  # noqa: BLE001 - report any fetch failure to the model
        return ToolResult(False, f"fetch failed: {e}", "error", taints=True)
    text = data.decode("utf-8", errors="replace")
    if "html" in ctype:
        # full markdown, no truncation here: loop.py caps inline output and spills the rest to a file
        text = html_to_markdown(text, url)
    return ToolResult(True, text, f"{len(data)} bytes, {ctype}", taints=True)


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


def read_image(ctx: Ctx, path: str, max_bytes: int = 5 * 1024 * 1024) -> ToolResult:
    """Internal: an image file's bytes (base64), read as the session user for the view_image tool.
    The server checks what it is; this only refuses what is plainly too big to bother sending."""
    import base64
    import json as _json
    fp = _path(ctx, path)
    try:
        size = os.stat(fp).st_size
        if not os.path.isfile(fp):
            return ToolResult(False, f"{fp} is not a file", "not a file")
        if size > max_bytes:
            return ToolResult(False, f"{fp} is {size / 1e6:.1f} MB; view_image takes at most {max_bytes / 1e6:.0f} MB. "
                                     "ligand can't resize images itself: make a smaller copy first (e.g. `magick in.png "
                                     "-resize 2000x2000 small.png`, or Python PIL if installed) and view that.",
                              "too large")
        with open(fp, "rb") as f:
            data = f.read(max_bytes + 1)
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
        p = subprocess.Popen(argv, cwd=ctx.cwd, env={**os.environ, **ctx.env, **(env or {})}, stdin=subprocess.PIPE,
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


INTERNAL = {"check_dir": check_dir, "list_dirs": list_dirs, "find_projects": find_projects, "read_image": read_image,
            "run_hook": run_hook, "hook_settings": hook_settings}


def _schema(name, desc, props, required):
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": {
        "type": "object", "properties": props, "required": required}}}


TOOLS = {
    "bash": (_schema("bash", "Run a shell command in the session folder. Returns combined stdout/stderr.",
                     {"command": {"type": "string"}, "timeout": {"type": "number", "description": "seconds"}},
                     ["command"]), bash),
    "read_file": (_schema("read_file", "Read a text file with line numbers.",
                          {"path": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}},
                          ["path"]), read_file),
    "write_file": (_schema("write_file", "Create or overwrite a file.",
                           {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
                   write_file),
    "edit_file": (_schema("edit_file", "Replace exact text in a file. `old` must be unique unless replace_all.",
                          {"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"},
                           "replace_all": {"type": "boolean"}}, ["path", "old", "new"]), edit_file),
    "web_fetch": (_schema("web_fetch", "Fetch a URL and return its text (HTML pages as Markdown of the main content). Marks the session as tainted.",
                          {"url": {"type": "string"}}, ["url"]), web_fetch),
}

OUTWARD = re.compile(r"\b(git\s+push|gh\s+(pr|issue|release|repo)\s+(create|comment|edit|delete)|curl\b.*-X\s*(POST|PUT|DELETE)"
                     r"|letters\s+send|ssh\b|scp\b|rsync\b)")
SPEND = re.compile(r"\b(vastai|vast\s+create|fal\b|with-secret\s+\S*(vast|fal|openai|anthropic|gemini|openrouter))", re.I)


def risk_flags(name: str, args: dict) -> list[str]:
    flags = []
    if name == "web_fetch":
        flags.append("untrusted_input")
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
