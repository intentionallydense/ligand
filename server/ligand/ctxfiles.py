"""Instruction files, read and written as the session user (worker side; internal tools, never offered to models).

House rules: one file every agent on tin reads (iodide's ~/.claude/CLAUDE.md by default).
Project instructions: AGENTS.md and CLAUDE.md in the session folder and each folder above it up to the git root.
Writes are compare-and-swap on the sha256 of the file's bytes, so two editors never silently overwrite each other.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile



def ToolResult(*a, **k):   # noqa: N802 - tools.py imports this module, so import its ToolResult late
    from .tools import ToolResult as R
    return R(*a, **k)

PROJECT_NAMES = ("AGENTS.md", "CLAUDE.md")
READ_MAX = 256 * 1024     # bytes of one instruction file read back (the prompt caps it further)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _inside(p: str, root: str) -> bool:
    return p == root or p.startswith(root.rstrip("/") + "/")


def _read(path: str, within: str | None = None) -> dict:
    """{path, exists, text, sha} for one file; `path` is shown as given, the real file is read.
    within: the file must really be inside this folder: checked on the opened file itself (/proc/self/fd), so a
    symlink (or a symlink swapped in meanwhile) pointing at e.g. ~/.ssh/id_ed25519 is refused, never read."""
    fp = os.path.expanduser(path)
    try:
        fd = os.open(fp, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            f = os.fdopen(fd, "rb")
        except BaseException:      # a folder: refused, but the descriptor stays open
            os.close(fd)
            raise
    except FileNotFoundError:
        return {"path": path, "exists": False, "text": "", "sha": None}
    except IsADirectoryError:
        return {"path": path, "exists": False, "text": "", "sha": None, "error": "is a directory"}
    except OSError as e:
        return {"path": path, "exists": False, "text": "", "sha": None, "error": e.strerror or str(e)}
    with f:
        import stat as _st
        real = os.readlink(f"/proc/self/fd/{f.fileno()}") if os.path.exists("/proc/self/fd") else os.path.realpath(fp)
        if within is not None and not _inside(real, os.path.realpath(within)):
            return {"path": path, "exists": False, "text": "", "sha": None,
                    "error": f"refused: it resolves to {real}, outside {within}"}
        if _st.S_ISDIR(os.fstat(f.fileno()).st_mode):
            return {"path": path, "exists": False, "text": "", "sha": None, "error": "is a directory"}
        data = f.read(READ_MAX + 1)
        if len(data) > READ_MAX:
            data += f.read()   # the sha must cover the whole file, or CAS would accept a stale base
    out = {"path": path, "exists": True, "text": data[:READ_MAX].decode("utf-8", errors="replace"), "sha": sha(data)}
    if len(data) > READ_MAX:
        out["truncated"] = True
    return out


def git_root(start: str) -> str | None:
    d = os.path.realpath(start)
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return d
        up = os.path.dirname(d)
        if up == d:
            return None
        d = up


def chain(cwd: str) -> list[str]:
    """Folders whose instruction files apply to `cwd`: git root first, down to cwd (just cwd outside git)."""
    cwd = os.path.realpath(os.path.expanduser(cwd))
    root = git_root(cwd)
    if not root:
        return [cwd]
    out, d = [], cwd
    while True:
        out.append(d)
        if d == root:
            break
        d = os.path.dirname(d)
    return out[::-1]


SAFE_GIT = ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]


def fingerprint(cwd: str) -> str | None:
    """A cheap 'did any file change' mark for a git work tree: HEAD + porcelain status. None outside git.
    Never called for sandboxed sessions (context_files(sandboxed=True)): git status runs clean filters and reads
    repo config, so it must never run outside the sandbox on anything a sandbox can write."""
    if not git_root(cwd):
        return None
    env = {**os.environ, "GIT_LITERAL_PATHSPECS": "1"}
    try:
        out = subprocess.run(["git", *SAFE_GIT, "-C", cwd, "status", "--porcelain=v1", "-z",
                              "--untracked-files=normal"], capture_output=True, timeout=20, env=env)
        head = subprocess.run(["git", *SAFE_GIT, "-C", cwd, "rev-parse", "HEAD"], capture_output=True, timeout=20,
                              env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode:
        return None
    # status lists dirty files but not their content: hash the dirty files' mtimes and sizes too
    h = hashlib.sha256(head.stdout + b"\0" + out.stdout)
    for ent in out.stdout.split(b"\0"):
        name = ent[3:].decode(errors="replace") if len(ent) > 3 else ""
        try:
            st = os.stat(os.path.join(cwd, name)) if name else None
        except OSError:
            st = None
        if st:
            h.update(f"{name}:{st.st_mtime_ns}:{st.st_size}".encode())
    return h.hexdigest()[:32]


def context_files(ctx: Ctx, path: str, house: str, with_fingerprint: bool = False,
                  sandboxed: bool = False) -> ToolResult:
    """Internal: house rules + every project instruction candidate (existing or not) for a session folder.
    sandboxed (from the session's placement.kind, never guessed from a path): no fingerprint, ever. The caller
    passes the canonical folder (placement.source), never the agent-writable workspace."""
    cwd = os.path.realpath(os.path.expanduser(path))
    if not os.path.isdir(cwd):
        return ToolResult(False, f"{cwd} is not a directory", "missing")
    dirs = chain(cwd)
    project, seen = [], {}
    for d in dirs:
        for n in PROJECT_NAMES:
            fp = os.path.join(d, n)
            f = {**_read(fp, within=dirs[0]), "name": n, "dir": d}   # never a file outside the project root
            if f["exists"]:
                real = os.path.realpath(fp)
                if real in seen:   # CLAUDE.md -> AGENTS.md symlinks: one file, shown once in the prompt
                    f["same_as"] = seen[real]
                else:
                    seen[real] = fp
            project.append(f)
    out = {"house": _read(house), "root": git_root(cwd), "cwd": cwd, "project": project}
    if with_fingerprint and not sandboxed:
        out["fingerprint"] = fingerprint(cwd)
    return ToolResult(True, json.dumps(out, ensure_ascii=False), "ok")


def read_text(ctx: Ctx, path: str, within: str | None = None) -> ToolResult:
    return ToolResult(True, json.dumps(_read(path, within), ensure_ascii=False), "ok")


NEWS_MAX = 64 * 1024     # bytes of the digest file that are read


def read_news(ctx: Ctx, path: str) -> ToolResult:
    """Internal: the news digest (project.py). Someone else writes that folder, so: only a regular file that really is at
    this path, never a link (its target would go into every prompt), and never more than NEWS_MAX of it. No such file: no
    news, which is an answer, not an error (after an error the prompt keeps the old text)."""
    import stat as _st
    fp, text, why = os.path.abspath(os.path.expanduser(path)), "", None
    try:
        fd = os.open(fp, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            st, at = os.fstat(fd), f"/proc/self/fd/{fd}"
            real = os.readlink(at) if os.path.islink(at) else os.path.realpath(fp)     # of what is open, not of what is there now
            if _st.S_ISREG(st.st_mode) and st.st_nlink == 1 and real == fp:
                with os.fdopen(os.dup(fd), "rb") as f:
                    text = f.read(NEWS_MAX).decode("utf-8", "replace")
            else:
                why = "not a plain file at that path"
        finally:
            os.close(fd)
    except OSError as e:
        why = e.strerror or str(e)
    return ToolResult(True, json.dumps({"text": text, "error": why}), "ok")


def write_text(ctx: Ctx, path: str, content: str | None, base_sha: str | None,
               allow_symlink: bool = False) -> ToolResult:
    """Internal: write `content` only if the file's current sha is `base_sha` (None = must not exist yet);
    content None deletes the file (same check).
    Answers {"ok": true, "sha"} or {"ok": false, "conflict": true, "current": {path, exists, text, sha}}.
    Atomic (temp file + rename in the same folder). A target that is a symlink, or whose real path differs from
    the path given (a symlinked folder on the way), is refused unless allow_symlink (house rules only): otherwise
    a project AGENTS.md linked to ~/.claude/CLAUDE.md would get past the owner-only rule."""
    given = os.path.abspath(os.path.expanduser(path))
    if not allow_symlink and (os.path.islink(given) or os.path.realpath(given) != given):
        return ToolResult(False, f"{path} is a symlink or lies behind one ({os.path.realpath(given)}); ligand only "
                                 "writes instruction files at their real path", "symlink")
    cur = _read(path)
    if cur.get("error"):
        return ToolResult(False, f"{path}: {cur['error']}", "error")
    if cur["sha"] != (base_sha or None):
        return ToolResult(True, json.dumps({"ok": False, "conflict": True, "current": cur}, ensure_ascii=False),
                          "conflict")
    fp = os.path.realpath(os.path.expanduser(path))
    if content is None:
        if cur["exists"]:
            os.unlink(fp)
        return ToolResult(True, json.dumps({"ok": True, "sha": None}), "deleted")
    d = os.path.dirname(fp)
    os.makedirs(d, exist_ok=True)
    data = content.encode("utf-8")
    mode = None
    try:
        mode = os.stat(fp).st_mode & 0o7777
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(prefix=".ligand-", dir=d)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if mode is not None:
            os.chmod(tmp, mode)
        else:
            os.chmod(tmp, 0o644 & ~_umask())
        os.replace(tmp, fp)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return ToolResult(True, json.dumps({"ok": True, "sha": sha(data)}), "written")


def _umask() -> int:
    m = os.umask(0)
    os.umask(m)
    return m


# ---- staleness: paths an instruction file mentions that no longer exist ---------------------------------------
EXTS = ("py", "md", "js", "mjs", "ts", "tsx", "jsx", "json", "toml", "yaml", "yml", "nix", "sh", "txt", "html",
        "css", "cfg", "ini", "lock", "rs", "go", "c", "h", "cpp", "hpp", "sql", "ipynb", "csv", "jsonl", "conf",
        "service", "lua", "rb", "java", "kt", "swift", "zig", "env", "pdf", "png", "svg")
FILE_RE = re.compile(r"^[\w@+.-]*\w\.(%s)$" % "|".join(EXTS))
HTTP_VERBS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
SPAN_RE = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
LINK_RE = re.compile(r"\[[^\]\n]*\]\(([^)\s]+)\)")


def path_refs(text: str) -> list[tuple[int, str]]:
    """(line number, ref) for file-path-looking things: inline `code` tokens with a slash or a known file
    extension, and relative Markdown link targets. URLs, globs, variables, flags, API routes are skipped."""
    out, fenced = [], False
    for n, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        for span in SPAN_RE.findall(line):
            toks = span.split()
            if toks and toks[0].upper() in HTTP_VERBS:
                continue
            for t in toks:
                t = t.strip("'\"(),;")
                if not t or t.startswith(("-", "$", "@")) or "://" in t or ":" in t or "..." in t \
                        or any(c in t for c in "*?<>{}|=[]%`\\"):
                    continue
                if t.startswith("/api/") or t in ("/", "~", ".", ".."):
                    continue
                if "/" in t or FILE_RE.match(os.path.basename(t)):
                    out.append((n, t))
        for target in LINK_RE.findall(line):
            if "://" in target or target.startswith(("#", "mailto:")) or ":" in target:
                continue
            out.append((n, target.split("#", 1)[0]))
    return [(n, r) for n, r in out if r]


def stale_refs(ctx: Ctx, path: str, cwd: str | None = None) -> ToolResult:
    """Internal: refs in the instruction file at `path` that don't exist. Relative refs resolve against the
    file's folder, the git root and the session folder; any hit counts as existing."""
    f = _read(path)
    if not f["exists"]:
        return ToolResult(True, json.dumps({"path": path, "exists": False, "checked": 0, "missing": []}), "ok")
    fp = os.path.realpath(os.path.expanduser(path))
    bases = [os.path.dirname(fp)]
    root = git_root(os.path.dirname(fp))
    if root:
        bases.append(root)
    if cwd:
        bases.append(os.path.realpath(os.path.expanduser(cwd)))
    missing, checked, seen = [], 0, set()
    for line, ref in path_refs(f["text"]):
        if ref in seen:
            continue
        seen.add(ref)
        checked += 1
        r = os.path.expanduser(ref)
        cands = [r] if os.path.isabs(r) else [os.path.join(b, r) for b in bases]
        if not any(os.path.lexists(c) for c in cands):
            missing.append({"ref": ref, "line": line})
    return ToolResult(True, json.dumps({"path": path, "exists": True, "checked": checked, "missing": missing},
                                       ensure_ascii=False), f"{len(missing)} missing")


INTERNAL = {"context_files": context_files, "read_text": read_text, "read_news": read_news, "write_text": write_text,
            "stale_refs": stale_refs}
