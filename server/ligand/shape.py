"""What a long tool output is, in a few lines: the model is shown this and both ends of it, and the whole text is in a
file. From that it can write the script that gets what it needs (docs/wire.md, Long outputs)."""
from __future__ import annotations

import csv
import json
import re

LINE_MAX = 400           # chars shown of one line
PARSE_MAX = 8_000_000    # longer texts aren't parsed as JSON
_EXIT = re.compile(r"\n\[(?:exit -?\d+|ligand: [^\]\n]*)\]")
_TROUBLE = re.compile(r"\b(?:error|errors|failed|failure|fatal|traceback|exception|panic)\b", re.I)


def _type(v) -> str:
    if isinstance(v, dict):
        return f"object of {len(v)}"
    if isinstance(v, list):
        inner = f" objects with {', '.join(_short(k) for k in list(v[0])[:10])}{', …' if len(v[0]) > 10 else ''}" \
            if v and isinstance(v[0], dict) and v[0] else ""   # the field names, so that a first script can use them
        return f"array of {len(v)}{inner}"
    return {str: "string", bool: "bool", type(None): "null"}.get(type(v), "number")


def _short(s, n: int = 40) -> str:
    s = str(s).replace("\n", " ")
    return s if len(s) <= n else s[:n] + "…"


def _keys(d: dict, n: int = 14) -> str:
    more = f", and {len(d) - n} more" if len(d) > n else ""
    return ", ".join(f"{_short(k)} ({_type(v)})" for k, v in list(d.items())[:n]) + more


def _json(v) -> str:
    if isinstance(v, dict):
        return f"JSON object with {len(v)} keys: {_keys(v)}" if v else "an empty JSON object"
    first = v[0] if v else None
    what = f"; the first has {_keys(first)}" if isinstance(first, dict) and first else f"; the first is a {_type(first)}" if v else ""
    return f"JSON array of {len(v)} items{what}"


def _table(lines: list[str]) -> str | None:
    """CSV or TSV: the first lines all split into the same number (3+) of fields, and the first looks like names."""
    head = [l for l in lines[:20] if l.strip()]
    if len(head) < 4:
        return None
    for sep, name in (("\t", "TSV"), (",", "CSV"), (";", "CSV with ;")):
        try:
            rows = list(csv.reader(head, delimiter=sep))
        except csv.Error:
            continue
        if len(rows[0]) >= 3 and len({len(r) for r in rows}) == 1 and all(
                0 < len(c.strip()) <= 60 and not re.fullmatch(r"[-+\d.\s]+", c) for c in rows[0]) \
                and (sep != "," or not all(c.startswith(" ") for c in rows[0][1:])):   # ", " is prose
            cols = ", ".join(_short(c.strip()) for c in rows[0][:20]) + (f", and {len(rows[0]) - 20} more" if len(rows[0]) > 20 else "")
            return f"{name}, about {len([l for l in lines if l.strip()]) - 1} rows. Columns: {cols}"
    return None


def describe(text: str) -> str:
    """One line on what `text` is. Never raises: a description is a help, not a need."""
    try:
        return _describe(text)
    except Exception:  # noqa: BLE001
        return "text"


def _describe(text: str) -> str:
    body = text
    while (m := _EXIT.search(body, max(0, len(body) - 200))) and m.end() == len(body):   # what ligand itself added
        body = body[:m.start()]
    lines = body.splitlines()
    s = body.strip()
    if s[:1] in "{[" and len(s) <= PARSE_MAX:
        try:
            return _json(json.loads(s))
        except (ValueError, RecursionError):
            pass
        rows = [l for l in lines if l.strip()]
        if len(rows) > 1:
            try:
                first = json.loads(rows[0])
                json.loads(rows[len(rows) // 2]), json.loads(rows[-1])
                return f"JSON Lines, {len(rows)} rows" + (f"; the first has {_keys(first)}" if isinstance(first, dict) else "")
            except (ValueError, RecursionError):
                pass
    t = _table(lines)
    if t:
        return t
    out = ["text"]
    heads = [(i, l) for i, l in enumerate(lines, 1) if re.match(r"#{1,3} \S", l)]
    if len(heads) >= 3:
        out.append("headings: " + "; ".join(f"{_short(l.lstrip('# '), 60)} (line {i})" for i, l in heads[:12])
                   + (f"; and {len(heads) - 12} more" if len(heads) > 12 else ""))
    else:
        bad = [i for i, l in enumerate(lines, 1) if _TROUBLE.search(l)]
        if bad:
            out.append(f"{len(bad)} line{'s' * (len(bad) > 1)} mention{'s' * (len(bad) == 1)} an error or failure: "
                       f"line{'s' * (len(bad) > 1)} " + ", ".join(map(str, bad[:8])) + (", …" if len(bad) > 8 else ""))
    longest = max(map(len, lines), default=0)
    if longest > 2000:
        out.append(f"the longest line has {longest} characters")
    return "; ".join(out)


def _ends(lines: list[str], head: int, tail: int) -> tuple[list[str], list[str]]:
    widest = LINE_MAX if len(lines) > 20 else max(LINE_MAX, head // 2)   # a few very long lines: more of each

    def take(ls, room):
        got = []
        for l in ls:
            l = l if len(l) <= widest else l[:widest] + f" […{len(l) - widest} more characters in this line]"
            room -= len(l) + 1
            if room < 0 and got:
                break
            got.append(l)
        return got
    first = take(lines, head)
    last = take(reversed(lines[len(first):]), tail)[::-1]
    return first, last


def preview(text: str, where: str, head: int, tail: int) -> str:
    """What the model sees instead of `text`: where it is, what it is, and its first and last lines."""
    lines = text.splitlines()
    first, last = _ends(lines, head, tail)
    a, b = len(first), len(lines) - len(last)
    gap = f"[... lines {a + 1}-{b} left out ...]" if b > a else "[...]"
    return "\n".join([
        f"[ligand: too long to show here ({len(text.encode('utf-8', 'replace'))} bytes, {len(lines)} lines). All of it is in {where}. "
        "Read the part you need, or write a script for what you want to know.",
        f"What it is: {describe(text)}.", f"Its first {a} and last {len(last)} lines:]", *first, gap, *last])
