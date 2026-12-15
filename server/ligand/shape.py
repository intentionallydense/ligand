"""What a long tool output is, in a few lines: the model is shown this and both ends of it, and the whole text is in a
file. From that it can write the script that gets what it needs (docs/wire.md, Long outputs)."""
from __future__ import annotations

import csv
import json
import re

LINE_MAX = 400           # chars shown of one line
SHAPE_MAX = 1000         # chars of a whole description
PARSE_MAX = 8_000_000    # longer texts aren't parsed as JSON
_ADDED = re.compile(r"(?:\n\[(?:exit -?\d+|ligand: [^\]\n]*)\])+\Z")      # what ligand itself put at the end
# "ValueError", "3 errors", "FAILED"; not "0 errors", "no failures"
_TROUBLE = re.compile(r"(?<!\b0 )(?<!\b[Nn]o )(?<!\bwithout )(?:\b(?i:errors?|failed|failures?|fatal|traceback|exceptions?|panic)\b(?!\s*[:=]\s*0\b)|[a-z](?:Error|Exception)\b)")


def short(s, n: int = 40) -> str:
    s = str(s).replace("\n", " ")
    return s if len(s) <= n else s[:n] + "…"


def _fields(v: list) -> str:
    """" objects with a, b" for a list of objects: the field names, so that a first script can use them."""
    some = v[:1000]
    if not all(isinstance(x, dict) for x in v):
        kinds = list(dict.fromkeys({dict: "objects", list: "arrays", str: "strings", bool: "bools", type(None): "nulls"}.get(
            type(x), "numbers") for x in v))
        return f" ({', '.join(kinds)})" if len(kinds) > 1 else f" {kinds[0]}"
    names = list(dict.fromkeys(k for x in some for k in x))
    if not names:
        return " empty objects"
    same = all(len(x) == len(names) for x in some)
    return f" objects {'with' if same else 'with some of'} {', '.join(short(k) for k in names[:10])}{', …' if len(names) > 10 else ''}"


def _type(v) -> str:
    if isinstance(v, dict):
        return f"object of {len(v)}"
    if isinstance(v, list):
        return f"array of {len(v)}" + (_fields(v) if any(isinstance(x, dict) for x in v[:1000]) else "")
    return {str: "string", bool: "bool", type(None): "null"}.get(type(v), "number")


def _keys(d: dict, n: int = 14) -> str:
    more = f", and {len(d) - n} more" if len(d) > n else ""
    return ", ".join(f"{short(k)} ({_type(v)})" for k, v in list(d.items())[:n]) + more


def _json(v) -> str:
    if isinstance(v, dict):
        return f"JSON object with {len(v)} keys: {_keys(v)}" if v else "an empty JSON object"
    first = v[0] if v else None
    what = f"; the first has {_keys(first)}" if isinstance(first, dict) and first else f"; the first is a {_type(first)}" if v else ""
    if isinstance(first, dict) and any(not isinstance(x, dict) or x.keys() != first.keys() for x in v):
        what += "; not all are like it"
    return f"JSON array of {len(v)} items{what}"


def _numbers(at: list[int], n: int = 8) -> str:
    return f"line{'s' * (len(at) > 1)} " + ", ".join(map(str, at[:n])) + (", …" if len(at) > n else "")


def _json_lines(lines: list[str], start: int) -> str | None:
    """Most lines are JSON objects or arrays; which ones aren't is said, since a script would trip over them."""
    rows, bad, first, total = 0, [], None, 0
    for i, l in enumerate(lines, start):
        if not l.strip():
            continue
        total += 1
        try:
            v = json.loads(l) if l.lstrip()[:1] in "{[" else None
        except (ValueError, RecursionError):
            v = None
        if v is None:
            bad.append(i)
            if len(bad) > 20 and len(bad) > rows:
                return None
            continue
        rows, first = rows + 1, v if first is None else first
    if rows < 2 or len(bad) >= rows:
        return None
    return f"JSON Lines, {rows} rows" + (f"; the first has {_keys(first)}" if isinstance(first, dict) else "") + (
        f"; but {len(bad)} of the {total} lines {'are' if len(bad) > 1 else 'is'} something else: {_numbers(bad)}" if bad else "")


def _table(lines: list[str]) -> str | None:
    """CSV or TSV: the first lines all split into the same number (3+) of fields, and the first could be names. Whether it is
    can't be told, so it's called the first line."""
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
            cols = ", ".join(short(c.strip()) for c in rows[0][:20]) + (f", and {len(rows[0]) - 20} more" if len(rows[0]) > 20 else "")
            return f"{name}, {len([l for l in lines if l.strip()])} lines. The first (column names, if it has them): {cols}"
    return None


def _lines(text: str, numbered: bool = False) -> tuple[list[str], int]:
    """(lines, number of the first one), as sed and wc count them. `numbered`: read_file's "12\\t" is taken off."""
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    if numbered:
        m = re.match(r"(\d+)\t", text)
        return [re.sub(r"^\d+\t", "", l) for l in lines], int(m.group(1)) if m else 1
    return lines, 1


def describe(text: str, numbered: bool = False) -> str:
    """One line on what `text` is. Never raises: a description is a help, not a need."""
    try:
        said = _describe(text, numbered).encode("utf-8", "replace").decode()      # (a key in JSON can be half an emoji)
        return short(said, SHAPE_MAX)
    except Exception:  # noqa: BLE001
        return "text"


def _describe(text: str, numbered: bool) -> str:
    end = _ADDED.search(text, max(0, len(text) - 600))
    body = text[:end.start()] if end else text
    lines, start = _lines(body, numbered)
    s = ("\n".join(lines) if numbered else body).strip()
    if s and len(s) <= PARSE_MAX:
        if s[0] in "{[":
            try:
                return _json(json.loads(s))
            except (ValueError, RecursionError):
                pass
        if rows := _json_lines(lines, start):
            return rows
    t = _table(lines)
    if t:
        return t
    out = ["text"]
    heads = [(i, l) for i, l in enumerate(lines, start) if re.match(r"#{1,3} \S", l)]
    if len(heads) >= 3:
        out.append("headings: " + "; ".join(f"{short(l.lstrip('# '), 60)} (line {i})" for i, l in heads[:12])
                   + (f"; and {len(heads) - 12} more" if len(heads) > 12 else ""))
    bad = [i for i, l in enumerate(lines, start) if _TROUBLE.search(l)]
    if bad:
        out.append(f"{len(bad)} line{'s' * (len(bad) > 1)} mention{'s' * (len(bad) == 1)} an error or failure: {_numbers(bad)}")
    longest = max(map(len, lines), default=0)
    if longest > 2000:
        out.append(f"the longest line has {longest} characters")
    return "; ".join(out)


def _size(s: str) -> int:
    return len(s) if s.isascii() else len(s.encode("utf-8", "replace"))


def _ends(lines: list[str], head: int, tail: int) -> tuple[list[str], list[str]]:
    widest = LINE_MAX if len(lines) > 20 else max(LINE_MAX, head // 2)   # a few very long lines: more of each

    def take(ls, room):
        got = []
        for l in ls:
            if len(l) > widest:      # both ends of a long line, too
                a, b = widest * 2 // 3, widest // 3
                l = f"{l[:a]} […{len(l) - a - b} characters of this line left out…] {l[-b:]}"
            room -= _size(l) + 1
            if room < 0 and got:
                break
            got.append(l)
        return got
    first = take(lines, head)
    last = take(reversed(lines[len(first):]), tail)[::-1]
    return first, last


def preview(text: str, where: str, head: int, tail: int, numbered: bool = False) -> str:
    """What the model sees instead of `text`: where it is, what it is, and its first and last lines. `numbered`: it is
    read_file's, so lines go by their number in that file."""
    lines, start = _lines(text)[0], _lines(text[:30], True)[1] if numbered else 1
    first, last = _ends(lines, head, tail)
    a, b = len(first), len(lines) - len(last)
    gap = [f"[... lines {start + a}-{start + b - 1} left out ...]"] if b > a else []
    return "\n".join([
        f"[ligand: too long to show here ({len(text.encode('utf-8', 'replace'))} bytes, {len(lines)} lines). This output is whole in "
        f"{where}. Read the part you need, or write a script for what you want to know.",
        f"What it is: {describe(text, numbered)}.", f"Its first {a} and last {len(last)} lines:]", *first, *gap, *last])
