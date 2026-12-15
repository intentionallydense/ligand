"""Unified diffs in a child process (workspace.py, overlays): difflib can take hours on text an agent shaped for
it, and only a process can be stopped. stdin: a JSON list of [from name, to name, old text, new text]; stdout: one
JSON line per pair, in order, flushed as it is done, so whoever stops it keeps what is finished."""
import difflib
import json
import sys


def unified(a: str, b: str, na: str, nb: str) -> list[str]:
    return list(difflib.unified_diff(a.splitlines(keepends=True), b.splitlines(keepends=True), na, nb))


if __name__ == "__main__":
    for na, nb, a, b in json.load(sys.stdin):
        print(json.dumps(unified(a, b, na, nb)), flush=True)
