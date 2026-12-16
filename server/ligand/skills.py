"""Skills: folders of instructions, and often scripts, for one kind of work (docs/wire.md, Skills).

The format is the one other agents use too: <folder>/SKILL.md starts with `name` and `description` between `---` lines. Every
request carries one line per skill; the agent reads the rest when the work calls for it. Skills are in ~/.agents/skills (for
every session) and in .agents/skills or .claude/skills of the project, from the git root down to the session's folder.

A skill's line is in the system prompt of other sessions, and its scripts are run on its word, while any session that isn't
sandboxed, or a `git pull`, can write such a folder. So a skill is left out until the owner approved it, as it is now: the
approval holds the hash of every file in it, and is kept in ligand's database, where sessions can't reach. This decides what
ligand recommends. It doesn't keep an agent from reading any file it finds.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata

from . import tools as T
from .ctxfiles import _inside, _read, chain, sha

HOME = "~/.agents/skills"
PROJECT = (".agents/skills", ".claude/skills")
KEY = "skills_approved"
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
ABOUT_MAX = 500                  # chars of a description in the prompt
PROMPT_MAX = 8_000               # chars of all the lines together
SKILLS_MAX, FILES_MAX, BYTES_MAX = 100, 300, 10_000_000


class SkillError(Exception):
    pass


# ---- worker side ------------------------------------------------------------------------------------------------
def frontmatter(text: str) -> dict[str, str]:
    """The top-level `key: value` pairs between the `---` lines: plain, quoted, or a block (`>-`, `|`). Not all of YAML."""
    lines = text.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        raise SkillError("SKILL.md doesn't start with a `---` line")
    end = next((i for i, l in enumerate(lines[1:], 1) if l.strip() == "---"), None)
    if end is None:
        raise SkillError("SKILL.md has no second `---` line")
    out, key = {}, None
    for line in lines[1:end]:
        m = re.match(r"([A-Za-z][\w-]*):(?:\s+(.*))?$", line)
        if m:
            key, val = m[1], (m[2] or "").strip()
            out[key] = "" if re.fullmatch(r"[>|][+-]?\d*", val) else val
        elif key and line[:1] in (" ", "\t") and line.strip():      # a block, or a value that goes on
            out[key] = f"{out[key]} {line.strip()}".strip()
    for k, v in out.items():
        if len(v) > 1 and v[0] == v[-1] and v[0] in "\"'":
            out[k] = v[1:-1].replace("''", "'") if v[0] == "'" else v[1:-1].replace('\\"', '"')
    return out


# Unicode's Default_Ignorable_Code_Point, which Python doesn't know, and the blank braille pattern
IGNORABLE = [(0xAD, 0xAD), (0x34F, 0x34F), (0x61C, 0x61C), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F), (0x200B, 0x200F),
             (0x202A, 0x202E), (0x2060, 0x206F), (0x2800, 0x2800), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF), (0xFFA0, 0xFFA0),
             (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF)]


def unseen(c: str) -> bool:
    """A character that a person reading the text wouldn't see, or that breaks its lines."""
    return unicodedata.category(c) in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp") or any(a <= ord(c) <= b for a, b in IGNORABLE)


def _plain(text: str, what: str) -> None:
    odd = next((c for c in text if unseen(c)), None)
    if odd:
        raise SkillError(f"{what} has an invisible character (U+{ord(odd):04X}) in it")


def _files(real: str) -> list[dict]:
    """[{path, size, sha, exec}] of every file of a skill, in order, without exception: Python runs what is in a __pycache__."""
    out, total, seen = [], 0, 0
    for d, dirs, names in os.walk(real, onerror=_raise):
        dirs.sort()
        seen += len(dirs) + len(names)
        if seen > FILES_MAX:
            raise SkillError(f"it is too large to check (over {FILES_MAX} files and folders)")
        for n in sorted(dirs + names):
            p = os.path.join(d, n)
            rel = os.path.relpath(p, real)
            _plain(rel, "a file name")
            if os.path.islink(p) or n in names and not os.path.isfile(p):
                raise SkillError(f"{rel} is a symlink or not a regular file: what it holds can change unseen")
            if n in dirs:
                continue
            fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            with os.fdopen(fd, "rb") as f:
                data, ex = f.read(BYTES_MAX + 1 - total), bool(os.fstat(f.fileno()).st_mode & 0o111)
            total += len(data)
            out.append({"path": rel, "size": len(data), "sha": sha(data), "exec": ex})
            if total > BYTES_MAX:
                raise SkillError(f"it is too large to check (over {BYTES_MAX // 1_000_000} MB)")
    return out


def _raise(e):
    raise e


def tree_sha(files: list[dict]) -> str:
    return hashlib.sha256(json.dumps([[f["path"], f["sha"], f["exec"]] for f in files], ensure_ascii=True).encode()).hexdigest()


def look(folder: str, scope: str, within: str | None) -> dict:
    """One skill folder. With `error`, it can't be approved."""
    out = {"dir": folder, "path": os.path.join(folder, "SKILL.md"), "scope": scope, "name": os.path.basename(folder),
           "description": "", "sha": None, "files": [], "text": ""}
    try:
        _plain(folder, "the folder's path")       # it is in the prompt, too
        real = os.path.realpath(folder)
        if within is not None and not _inside(real, os.path.realpath(within)):
            raise SkillError(f"it resolves to {real}, outside the project")
        out["files"] = _files(real)
        out["sha"] = tree_sha(out["files"])
        md = _read(os.path.join(real, "SKILL.md"), within=real)
        if not md["exists"] or md["sha"] not in {f["sha"] for f in out["files"] if f["path"] == "SKILL.md"}:
            raise SkillError("SKILL.md couldn't be read, or changed meanwhile")
        if md.get("truncated"):
            raise SkillError("SKILL.md is over 256 KB: too long to show in full")
        out["text"] = md["text"]
        meta = frontmatter(md["text"])
        out["name"] = meta.get("name") or out["name"]
        out["description"] = " ".join(meta.get("description", "").split())
        if not NAME.fullmatch(out["name"]):
            raise SkillError("its name must be lowercase letters, digits, - and _ (at most 64)")
        _plain(out["description"], "its description")
        if not out["description"]:
            raise SkillError("it has no description")
    except (SkillError, OSError, UnicodeError) as e:
        out["error"] = (str(e) if isinstance(e, SkillError) else getattr(e, "strerror", None) or str(e))[:300]
    return out


def places(cwd: str, home: str = HOME) -> list[tuple[str, str, str | None]]:
    """[(folder of skills, scope, the folder it must really be inside)]"""
    dirs = chain(cwd)
    return [(os.path.expanduser(home), "home", None)] + [(os.path.join(d, p), "project", dirs[0]) for d in dirs for p in PROJECT]


def skills_scan(ctx: T.Ctx, path: str, home: str = HOME, clone: list | None = None) -> T.ToolResult:
    """Internal: every skill a session in `path` could have, approved or not. clone = [repo, root]: the session works in a
    clone of the repo. It reads the project's skills there, so `differs` says that they aren't the same there."""
    out, seen = [], set()
    for folder, scope, within in places(path, home):
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            continue
        for n in names:
            d = os.path.join(folder, n)
            if n.startswith(".") or not os.path.lexists(os.path.join(d, "SKILL.md")) or os.path.realpath(d) in seen:
                continue
            seen.add(os.path.realpath(d))
            if len(out) < SKILLS_MAX:
                out.append(s := look(d, scope, within))
                if clone and scope == "project" and _inside(d, clone[0]):
                    s["differs"] = look(os.path.join(clone[1], os.path.relpath(d, clone[0])), scope, clone[1])["sha"] != s["sha"]
    return T.ToolResult(True, json.dumps(out, ensure_ascii=True), "ok")


def skill_file(ctx: T.Ctx, dir: str, path: str) -> T.ToolResult:
    """Internal: one file of a skill, to look at before approving it. The server only asks for what a scan listed."""
    real = os.path.realpath(dir)
    return T.ToolResult(True, json.dumps(_read(os.path.join(real, path), within=real), ensure_ascii=True), "ok")


T.INTERNAL.update(skills_scan=skills_scan, skill_file=skill_file)


# ---- server side ------------------------------------------------------------------------------------------------
def with_status(found: list[dict], approved: dict) -> list[dict]:
    """Each skill with status: approved | changed (since it was approved) | new | invalid."""
    out = []
    for s in found:
        a = approved.get(s["dir"])
        status = "invalid" if s.get("error") else "new" if not a else "approved" if a["sha"] == s["sha"] else "changed"
        out.append({**s, "status": status, "approved": a})
    return out


def in_prompt(skills: list[dict] | None) -> list[dict]:
    return sorted((s for s in skills or [] if s["status"] == "approved" and not s.get("differs")), key=lambda s: (s["name"], s["dir"]))


def _path(s: dict, pl: dict) -> str:
    """Where the session sees the file: in a worktree sandbox the project is a clone, at another path."""
    if pl.get("kind") == "sandbox" and pl.get("workspace") == "worktree" and s["scope"] == "project" and _inside(s["path"], pl["repo"]):
        return os.path.join(pl["root"], os.path.relpath(s["path"], pl["repo"]))
    return s["path"]


def prompt_note(skills: list[dict] | None, placement: dict) -> str:
    use = in_prompt(skills)
    if not use:
        return ""
    lines, left = [], PROMPT_MAX
    for s in use:
        about = s["description"]
        line = f"- {s['name']}: {about[:ABOUT_MAX]}{'…' if len(about) > ABOUT_MAX else ''} ({_path(s, placement)})"
        left -= len(line) + 1
        if left < 0:
            lines.append(f"- and {len(use) - len(lines)} more, in the same folders")
            break
        lines.append(line)
    return ("<skills>\nInstructions, often with scripts, for particular kinds of work. When one fits what you're doing, read its file "
            "first. Paths in it are relative to its own folder.\n" + "\n".join(lines) + "\n</skills>")


def approval(s: dict, by: str, at: str) -> dict:
    """What is kept of an approved skill: enough to show later what changed."""
    return {"sha": s["sha"], "by": by, "at": at, "name": s["name"], "description": s["description"], "text": s["text"],
            "files": {f["path"]: [f["sha"], f["exec"]] for f in s["files"]}}
