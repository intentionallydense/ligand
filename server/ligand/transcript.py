"""A session's history as a file the agent can grep and run scripts on: <session cache>/spill/transcript.md ($TRANSCRIPT).

Server side (Writer): before each request and at the end of a turn, what has settled since is rendered and sent to the
worker. Worker side (transcript_write, transcript_state): appends it. The file sits in the spill folder, next to the long
outputs it points to, which sandboxes have read-only; unsandboxed agents run as the same user, so there it is only
write-protected, and a copy: ligand's own records are in its database.

What the worker keeps about the file (transcript.json, outside the spill folder: no sandbox sees it) says how long it is
and which items are in it. A file that is longer was cut off while being written or added to by someone: it is cut back. One
that is shorter or gone (the cache is cleaned after 30 days) is written anew from the start.

Not in it: messages that are still queued, were cancelled, or that a hook blocked or hasn't looked at, and what a hook denied,
with its reasons (a guard may be there to keep a secret out of files); memories (they are about what is in it); and the
outputs of commands that name the transcript: each search would find the results of the ones before it."""
from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import time

from . import memory as M
from . import tools as T

NAME = "transcript.md"
STATE = "transcript.json"
CHUNK = 250_000            # characters per call to the worker: at most 12 bytes each as JSON, and a line to it may have 4 MB
WAIT = 30.0                # seconds for bringing the file up to date, all calls together: the turn waits
HEAD = re.compile(r"^(?=## \d+ · )", re.M)
OWN = re.compile(r"\$\{?TRANSCRIPT\b|[\"']TRANSCRIPT[\"']")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")      # one zero byte, and grep calls the whole file binary
INTRO = ("# Transcript of session {sid}\n\nWritten by ligand, only ever added to. Each entry starts with a line `## <number> · turn "
         "<user turn> · <time, UTC> · <what>`. Long outputs are cut here; their entry names the file in this folder that has all of it.\n")


def path(sid: str, root: str) -> str:
    from .sandbox import cache_dir
    return f"{cache_dir(sid, root)}/spill/{NAME}"


def prompt_note(sid: str, root: str) -> str:
    return (f"<transcript>\n{path(sid, root)} ($TRANSCRIPT in bash) is this whole session up to your current step: every message, "
            "your thinking, tool calls and outputs, also what has left your context. Read-only; `grep -nE '^## [0-9]+ · '` lists its entries. grep it, "
            "or read it with a script when you need to count, compare or collect. Long outputs are files in the same folder.\n"
            "</transcript>")


# ---- server ---------------------------------------------------------------------------------------------------
def unchecked(it: dict) -> bool:
    return it["type"] == "message" and it.get("role") == "user" and not it.get("hooks_checked")


def unguarded_call(it: dict) -> bool:
    """No tool hook let it through: the turn was stopped before or during its hook, or ligand refused it first. Calls from
    before `hooks_passed` was kept: those that worked had passed."""
    return it["type"] == "tool_call" and not it.get("hooks_passed") and it.get("status") != "done"


def render(it: dict, turn: int, who: str, own: set, hooks: bool = False) -> str:
    """One entry, or "" for what doesn't belong in it. `own`: ids of the calls whose output is left out; grows."""
    kind, text = it["type"], it.get("text") or ""
    if it.get("cancelled") or it.get("hook_blocked"):
        return ""
    if kind == "message":
        what = "assistant" if it.get("role") == "assistant" else "Stop hook" if it.get("hook_feedback") else f"user ({who})"
        if hooks and unchecked(it):   # from before there were hooks, say; the model has it, but no guard has seen it
            text = "[no hook has checked this message, so it is left out here; session_recall finds it]"
        text = "\n".join([text] * bool(text) + [f"[image: {a.get('name')}]" for a in it.get("attachments") or []])
    elif kind == "thinking":
        what = "thinking"
    elif kind == "notice":
        what = "ligand"
        if it.get("kind") == "hook":   # may quote what the hook refused
            text = f"[a {it.get('event') or ''} hook had something to say; left out here]"
    elif kind == "tool_call":
        what = f"call {it.get('tool')} ({it.get('call_id')})"
        args = it["hook_args"] if isinstance(it.get("hook_args"), dict) else it.get("args") or {}
        text = args["command"] if set(args) == {"command"} and isinstance(args["command"], str) else \
            json.dumps(args, ensure_ascii=False, indent=1)
        if it.get("status") == "denied":
            text = "[denied; left out here]"
            own.add(it.get("call_id"))
        elif hooks and unguarded_call(it):
            text = "[no record that a hook checked this call, so it is left out here]"
            own.add(it.get("call_id"))
        elif it.get("tool") == "session_recall" or OWN.search(text) or f"/{it['session']}/spill/{NAME}" in text:
            own.add(it.get("call_id"))
    elif kind == "tool_result":
        what = f"output ({it.get('call_id')}){'' if it.get('ok') else ' · failed'}"
        if it.get("call_id") in own:
            text = f"[{it.get('bytes') or len(text.encode())} bytes, left out here; session_recall(call_id={it.get('call_id')!r}) has them]"
        elif it.get("body_ref") or it.get("spill"):
            more = f"all of it: {os.path.basename(it['spill']) + ' or ' if it.get('spill') else ''}session_recall(call_id={it.get('call_id')!r})"
            text = f"[{it.get('bytes')} bytes; {more}]\n{text}"
    else:
        return ""
    at = str(it.get("sent_at") or it.get("at") or "")[:19].replace("T", " ")
    what = re.sub(r"\s+", " ", CONTROL.sub(" ", what))[:300]   # a tool name is whatever the model wrote
    text = HEAD.sub(" ", CONTROL.sub("\N{REPLACEMENT CHARACTER}", re.sub(r"\r\n?", "\n", text))).rstrip("\n")   # what looks like an entry's first line isn't one
    return f"\n## {it['seq']} · turn {turn} · {at} · {what}\n{text}\n"


class Writer:
    """One per Runner. `at[sid]`: what the worker said is in the file; only there while this process knows it."""

    def __init__(self, runner):
        self.runner = runner
        self.at: dict[str, dict] = {}

    def _call(self, name: str, sid: str, end: float, **args) -> dict | None:
        from .sandbox import cache_dir
        r = self.runner.executor(name, {"dir": cache_dir(sid, self.runner.jobs.root), **args},
                                 T.Ctx(cwd="/", timeout=WAIT, cancelled=lambda: time.monotonic() > end))
        return json.loads(r.text) if r.ok else None

    def sync(self, session: dict) -> None:
        """Bring the file up to date. Never raises: the turn goes on without it."""
        sid = session["id"]
        try:
            if not self._sync(sid):
                self.at.pop(sid, None)   # ask the worker next time
        except Exception:  # noqa: BLE001
            self.at.pop(sid, None)

    def _sync(self, sid: str) -> bool:
        end = time.monotonic() + WAIT
        have = self.at.get(sid) or self._call("transcript_state", sid, end)
        if have is None:
            return False
        runner, items = self.runner, self.runner.store.items(sid)
        # the prompt hooks look at messages from here on; none will look at an older one any more
        floor = runner.hook_floor.get(sid, 0)
        for again in (False, True):
            seq, waiting, own = have["seq"], set(have["waiting"]), set(have["own"])
            parts, turn, names, still = [], 0, {}, []
            if not seq:
                parts.append(INTRO.format(sid=sid))
            new = []
            for it in items:
                if it["type"] == "message" and it.get("role") == "user" and M.live([it]):
                    turn += 1
                if it["seq"] <= seq and it["seq"] not in waiting:
                    continue
                if not it.get("cancelled") and (it.get("queued") or (runner.hooks and unchecked(it) and it["seq"] >= floor)):
                    still.append(it["seq"])
                    continue
                new.append((it.get("live_from") or it["seq"], turn, it))
            for _, n, it in sorted(new, key=lambda x: x[0]):
                who = it.get("actor")
                if who not in names:
                    names[who] = (runner.store.participant(who) or {}).get("handle") or "someone"
                parts.append(render(it, n, names[who], own, bool(runner.hooks)))
            text, last = "".join(parts), items[-1]["seq"] if items else 0
            if not new and have["size"] and still == have["waiting"]:
                self.at[sid] = have
                return True
            pieces = [text[i:i + CHUNK] for i in range(0, len(text), CHUNK)] or [""]
            size, got = have["size"], None
            for n, piece in enumerate(pieces):
                # only with the last piece is it all there: until then the file counts as what it was, and is cut back to that
                done = n == len(pieces) - 1
                got = self._call("transcript_write", sid, end, content=piece, base=have["size"], offset=size,
                                 state={"seq": last, "waiting": still, "own": sorted(x for x in own if x)} if done else None)
                if got is None:
                    return False
                if got.get("lost"):
                    break
                size = got["size"]
            if not got.get("lost"):
                self.at[sid] = {"size": size, "seq": last, "waiting": still, "own": sorted(x for x in own if x)}
                return True
            if again:
                return False
            have = {"size": 0, "seq": 0, "waiting": [], "own": []}
        return False


# ---- worker ---------------------------------------------------------------------------------------------------
EMPTY = {"size": 0, "seq": 0, "waiting": [], "own": []}


def _load(d: str) -> dict:
    try:
        with T._open_ro(os.path.join(d, STATE)) as f:
            s = json.loads(f.read())
        return {k: s[k] for k in EMPTY}
    except (OSError, ValueError, KeyError, TypeError):
        return dict(EMPTY)


def _open_rw(p: str) -> int:
    """The transcript for writing: a regular file with one name, never through a link."""
    if os.path.lexists(p) and stat.S_ISREG(os.lstat(p).st_mode):
        os.chmod(p, 0o600)   # it is kept read-only between writes
    fd = os.open(p, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        os.close(fd)
        raise OSError(f"{p} isn't a plain file")
    return fd


def _locked(d: str) -> int:
    """One writer at a time: a call that the server gave up on may still be at it. Closing the fd lets go."""
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    for _ in range(50):
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            time.sleep(0.1)
    os.close(fd)
    raise OSError("another write to the transcript is going on")


def transcript_state(ctx: T.Ctx, dir: str) -> T.ToolResult:
    """Internal: what is in the session's transcript. Text = {size, seq, waiting, own}."""
    from .sandbox import private_dir
    d = private_dir(dir)
    lock = _locked(d)
    try:
        return T.ToolResult(True, json.dumps(_load(d)), "ok")
    finally:
        os.close(lock)


def transcript_write(ctx: T.Ctx, dir: str, content: str, base: int, offset: int, state: dict | None = None) -> T.ToolResult:
    """Internal: put `content` at byte `offset`, and drop what is after it. `base`: the file's size when it was last
    complete; with `state` it is complete again. Text = {size} | {lost: true} if it doesn't have what comes before."""
    from .sandbox import private_dir
    d = private_dir(dir)
    lock = _locked(d)
    try:
        if ctx and ctx.cancelled():   # given up on while it waited: a newer one may have been here
            return T.ToolResult(False, "", "interrupted")
        return _write(d, content, base, offset, state)
    finally:
        os.close(lock)


def _write(d: str, content: str, base: int, offset: int, state: dict | None) -> T.ToolResult:
    from .sandbox import private_dir
    p = os.path.join(private_dir(os.path.join(d, "spill")), NAME)
    if offset and not (os.path.lexists(p) and stat.S_ISREG(os.lstat(p).st_mode) and os.lstat(p).st_nlink == 1):
        return T.ToolResult(True, '{"lost": true}', "lost")
    if not base and not offset:   # from the start: a new file, whatever is in its place
        if os.path.isdir(p) and not os.path.islink(p):
            return T.ToolResult(False, f"{p} is a folder", "error")
        for q in (p, os.path.join(d, STATE)):
            if os.path.lexists(q):
                os.unlink(q)
    fd = _open_rw(p)
    try:
        if os.fstat(fd).st_size < offset:
            return T.ToolResult(True, '{"lost": true}', "lost")
        os.ftruncate(fd, offset)
        data = content.encode("utf-8", "replace")
        os.lseek(fd, offset, os.SEEK_SET)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fchmod(fd, 0o400)
    finally:
        os.close(fd)
    size = offset + len(data)
    if state is not None:
        tmp = os.path.join(d, STATE + ".new")
        if os.path.lexists(tmp):
            os.unlink(tmp)
        T._write_new(tmp, json.dumps({**state, "size": size}).encode())
        os.replace(tmp, os.path.join(d, STATE))
    return T.ToolResult(True, json.dumps({"size": size}), "ok")


T.INTERNAL.update(transcript_state=transcript_state, transcript_write=transcript_write)
