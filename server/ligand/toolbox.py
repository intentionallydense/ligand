"""A session's toolbox: a folder of scripts the agent wrote for itself (docs/wire.md, Toolbox).

The note at the top of each script is shown to the agent every turn, next to its session notes, so it still knows its
tools after older history was folded into memories. The folder lasts as long as the session: it isn't in the cache, and
not in the project. A sandboxed session can write to its own one and sees nobody else's. Nothing here runs anything."""
from __future__ import annotations

import json
import os
import re

ROOT = "~/.local/share/ligand/toolboxes"
FILES_MAX, NOTE_MAX, TOTAL_MAX, READ_MAX = 40, 500, 5000, 8192


def folder(sid: str) -> str:
    return f"{ROOT}/{re.sub(r'[^A-Za-z0-9_.-]', '_', sid or '')[:80] or 'x'}"


def prompt_note(sid: str) -> str:
    return (f"<toolbox>\n{folder(sid)} ($TOOLBOX in bash) is this session's own toolbox. When a task needs the same kind of "
            "look or step more than once, write a script for it there, in any language, shaped to the question you have, and "
            "improve it as you go. Start each script with a comment: what it does and how to call it. You are shown those "
            "comments every turn, also after older history is condensed.\n</toolbox>")


def about(text: str) -> str:
    """The comment a script starts with (or its docstring), without comment marks."""
    text = re.sub(r"^# /// \w+\n(?:#.*\n)*?# ///[ \t]*(?:\n|\Z)", "", text.lstrip("\ufeff"), flags=re.M)   # uv's dependencies
    lines = text.splitlines()
    while lines and (not lines[0].strip() or lines[0].startswith("#!") or re.match(r"#\s*(?:-\*-|vim?:|coding[:=])", lines[0])):
        lines.pop(0)
    body = "\n".join(lines)
    m = re.match(r'[rRuU]?("""|\'\'\')(.*?)(?:\1|\Z)', body, re.S) or re.match(r"(/\*)(.*?)(?:\*/|\Z)", body, re.S)
    if m:
        got = [re.sub(r"^\s*\*\s?", "", l) if m.group(1) == "/*" else l for l in m.group(2).splitlines()]
    else:
        got = []
        for l in lines:
            c = re.match(r"\s*(?:#|//|--|;|%)+\s?(.*)", l)
            if not c:
                break
            got.append(c.group(1))
    out = "\n".join(l.rstrip() for l in got).strip()
    return out if len(out) <= NOTE_MAX else out[:NOTE_MAX] + "…"


def look(dir: str) -> list[dict]:
    """Worker side: [{name, about}] of the regular files in a toolbox. Follows no symlinks; no folder: []."""
    from .tools import _open_ro
    d = os.path.abspath(os.path.expanduser(dir))
    if os.path.islink(d) or not os.path.isdir(d):
        return []
    out = []
    for name in sorted(os.listdir(d)):
        if name.startswith(".") or name.endswith(("~", ".pyc")):
            continue
        try:
            with _open_ro(os.path.join(d, name)) as f:
                raw = f.read(READ_MAX)
        except OSError:   # a folder, a symlink, a pipe, or gone
            continue
        # the name in this list is for reading: one that isn't UTF-8 couldn't be stored, a line break would look like text
        name = re.sub(r"[\x00-\x1f\x7f\u2028\u2029]", "?", os.fsencode(name).decode("utf-8", "replace"))
        out.append({"name": name, "about": "" if b"\0" in raw else about(raw.decode("utf-8", "replace"))})
        if len(out) >= FILES_MAX:
            break
    return out


def toolbox_look(ctx, dir: str):
    """Internal tool (worker): look(), as JSON."""
    from .tools import ToolResult
    return ToolResult(True, json.dumps(look(dir), ensure_ascii=False), "toolbox")


def _plain(s: str) -> str:
    """Scripts can be copied from anywhere: their text can't close this block or open one of ligand's. `<file>` stays."""
    return re.sub(r"<(?=\s*/|\s*(?:session|system|project|house|toolbox|ligand)\b)", "\u2039", s, flags=re.I)


def shown(session: dict) -> str:
    """The block for the model, or "" if the toolbox was empty when last looked at."""
    files, out, room = session.get("toolbox") or [], [], TOTAL_MAX
    for i, f in enumerate(files):
        s = f"- {_plain(f['name'])}: " + (_plain(f["about"]).replace("\n", "\n  ") if f.get("about") else "(no comment at its top yet)")
        room -= len(s)
        if room < 0:
            out.append(f"- and {len(files) - i} more: ls $TOOLBOX")
            break
        out.append(s)
    else:
        if len(files) >= FILES_MAX:
            out.append(f"- (only {FILES_MAX} are listed: ls $TOOLBOX)")
    return ("<session-toolbox>\n" + "\n".join(out) + "\n</session-toolbox>\n(Scripts you wrote in "
            f"{folder(session['id'])}, $TOOLBOX in bash.)") if out else ""
