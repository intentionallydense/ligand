"""The Claude Code backend: a session whose `backend` is "claude-code" runs each turn as `claude -p` (docs/backends.md).

Sylvia 12-28 04:26: drive Claude Code the way T3 does: its own loop and its own tools, stream-json out, one Claude Code
session per ligand session (`--resume` from the second turn on). Ligand keeps the record: every text, thinking block,
tool call and tool result Claude Code reports becomes a ligand item, and its usage a `turn` usage record, so the session
view, the transcript, the board and Pewter threads look the same whatever the backend.

How it runs: the worker starts `claude` as a background job (tools.job_start, as the session user, in the session's
folder) and the server follows its log with tools.job_read, the same way it reads any job (the server can't see
/home). Stop = job_kill. Claude Code reads its own settings, hooks and CLAUDE.md files; ligand's hooks don't run again.

Not yet (docs/backends.md): ligand's MCP server (memory, board, Pewter as tools), the fold-and-reseed, approvals
(sessions are bypass-only today), and sandboxed sessions: the sandbox hides ~/.claude, so those are refused for now.
Open for Mica's security review: Claude Code's own Bash can read ~/.claude (its login) in an unsandboxed session.
"""
from __future__ import annotations

import json
import re
import shlex
import sys
import threading
import time

from . import usage as U
from .store import new_id, now

BACKENDS = ("native", "claude-code", "agy")
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,80}")
DEFAULT_MODELS = ["opus", "sonnet", "fable", "haiku",   # Claude Code's own aliases (the newest of each); any full model id works too
                  # and named versions, older ones included (Sylvia 12-31: "beyond the most recent (incl opus 5.5)")
                  "claude-opus-5-6", "claude-opus-5-5", "claude-sonnet-5-6", "claude-sonnet-5-5",
                  "claude-fable-5-2", "claude-fable-5-1", "claude-fable-5", "claude-opus-5", "claude-sonnet-5",
                  "claude-haiku-5-5", "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6", "claude-opus-4-5",
                  "claude-sonnet-4-6", "claude-haiku-4-5"]   # the older ids: what Mica found `claude` accepts (12-31)
MODEL_LABELS = {
    "opus": "Claude Opus",
    "sonnet": "Claude Sonnet",
    "fable": "Claude Fable",
    "haiku": "Claude Haiku",
    "claude-opus-5-6": "Opus 5.6",
    "claude-opus-5-5": "Opus 5.5",
    "claude-sonnet-5-6": "Sonnet 5.6",
    "claude-sonnet-5-5": "Sonnet 5.5",
    "claude-fable-5-2": "Fable 5.2",
    "claude-fable-5-1": "Fable 5.1",
    "claude-haiku-5-5": "Haiku 5.5",
    "claude-fable-5": "Fable 5",
    "claude-opus-5": "Opus 5",
    "claude-sonnet-5": "Sonnet 5",
    "claude-opus-4-8": "Opus 4.8",
    "claude-opus-4-7": "Opus 4.7",
    "claude-opus-4-6": "Opus 4.6",
    "claude-opus-4-5": "Opus 4.5",
    "claude-sonnet-4-6": "Sonnet 4.6",
    "claude-haiku-4-5": "Haiku 4.5",
}
POLL_SECS = 0.25
SETTLE_SECS = 1.0         # after a result, how long to wait for output from a message that went in just before it
INTERRUPT_GRACE = 10.0    # s after an interrupt request before the process is killed instead
TEXT_MAX = 20000          # a tool result's text kept in the item (the full one stays in Claude Code's own transcript)


def valid_model(m) -> bool:
    return isinstance(m, str) and MODEL_RE.fullmatch(m) is not None


def model_entries(configured: list | None) -> list[dict]:
    """Normalize config `claude_code.models` (strings or {id, label} dicts) into [{id, label}]."""
    src = configured or DEFAULT_MODELS
    out = []
    for m in src:
        if isinstance(m, str) and valid_model(m):
            out.append({"id": m, "label": MODEL_LABELS.get(m, m)})
        elif isinstance(m, dict) and valid_model(m.get("id")):
            out.append({"id": m["id"], "label": str(m.get("label") or MODEL_LABELS.get(m["id"], m["id"]))})
    return out or [{"id": m, "label": MODEL_LABELS.get(m, m)} for m in DEFAULT_MODELS]


def _input_text(it: dict) -> str:
    """What one input item says, as Claude Code will read it."""
    if it["type"] == "message":
        return it.get("text") or ""
    return f"[ligand {it.get('kind')} notice] {it.get('text') or ''}"


def _result_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                out.append(b.get("text") or "")
            elif isinstance(b, dict) and b.get("type") == "image":
                out.append("[image]")
        return "\n".join(out)
    return "" if content is None else json.dumps(content)


def _cc_usage(u):
    """Claude Code's usage is the Messages API's: input_tokens leaves out the cache reads and writes, so the prompt is all
    three (else the sidebar's cache share read "8809063%", Mica 12-31). Other providers' input counts include them."""
    if not isinstance(u, dict):
        return u
    extra = sum(v for v in (u.get("cache_read_input_tokens"), u.get("cache_creation_input_tokens"))
                if isinstance(v, int) and not isinstance(v, bool))
    if extra and isinstance(u.get("input_tokens"), int) and "prompt_tokens" not in u:
        return {**u, "input_tokens": u["input_tokens"] + extra}
    return u


class Driver:
    def __init__(self, runner, bin: str = "claude", extra_args: list | None = None, idle_minutes: float = 30):
        self.runner, self.bin, self.extra = runner, bin, list(extra_args or [])
        self.idle_secs = idle_minutes * 60
        self._reaper = None

    def _reap_soon(self) -> None:
        """Idle processes end after idle_minutes (the next turn resumes the session in a new one)."""
        if self._reaper and self._reaper.is_alive():
            return

        def loop():
            st = self.runner.store
            while not st.closing.wait(min(60.0, max(1.0, self.idle_secs / 4))):
                live = [s for s in st.sessions() if (s.get("cc") or {}).get("job")]
                for s in live:
                    if not self.runner.busy(s["id"]) and time.time() - (s["cc"].get("last") or 0) > self.idle_secs:
                        try:
                            self.stop(s["id"])
                        except Exception:  # noqa: BLE001 - try again next round
                            pass
                if not live:
                    return
        self._reaper = threading.Thread(target=loop, name="cc-reaper", daemon=True)
        self._reaper.start()

    # -- what to send ------------------------------------------------------------------------------------------
    def pending(self, session: dict, items: list[dict]) -> list[dict]:
        """Input items Claude Code hasn't been given yet: people's messages, job and board notices."""
        seen = (session.get("cc") or {}).get("seen", 0)
        return [i for i in items if i["seq"] > seen and not i.get("queued") and (
            (i["type"] == "message" and i.get("role") == "user")
            or (i["type"] == "notice" and i.get("kind") in ("job", "board")))]

    def command(self, session: dict, mcp_config: str | None = None) -> str:
        """The long-lived process: stream-json in and out, like the Agent SDK / T3 (Sylvia 12-30 01:06: one
        process per thread, not `claude -p` per turn). Messages go in through the job's stdin pipe."""
        cc = session.get("cc") or {}
        on_vm = (session.get("placement") or {}).get("workspace") == "vm"   # installed there by vmjob.install_agents
        from .vmjob import CLAUDE_BIN
        argv = [CLAUDE_BIN if on_vm else self.bin, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                "--model", session["model"], "--permission-mode", "bypassPermissions", *self.extra]
        if mcp_config:
            argv += ["--mcp-config", mcp_config]
        pre = self.runner.agent_preamble()   # config agent_preamble: in the system prompt, so compaction never drops it
        if pre:
            argv += ["--append-system-prompt", pre]
        if cc.get("session_id"):
            argv += ["--resume", cc["session_id"]]
        if on_vm:
            from .vmjob import one_agent
            return one_agent(session["id"], "claude") + "exec " + " ".join(shlex.quote(a) for a in argv)
        return " ".join(shlex.quote(a) for a in argv)

    @staticmethod
    def user_line(text: str) -> str:
        return json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"

    def _cc(self, sid: str, **patch) -> dict:
        st = self.runner.store
        with st.lock:   # read and write in one step: stop() (another thread) and the turn's poll both patch it
            old = st.session(sid).get("cc") or {}
            cc = {**old, **patch}
            if cc != old:   # the poll gives the same offset 4 times a second while Claude Code thinks: no event for that
                st.update_session(sid, {"cc": cc})
        return cc

    def _pending_now(self, sid: str) -> list[dict]:
        """pending() of the session as it is now, reading only the items after the last one given (not the whole history)."""
        s = self.runner.store.session(sid)
        return self.pending(s, self.runner.store.items(sid, after=(s.get("cc") or {}).get("seen", 0)))

    def _alive(self, sid: str) -> bool:
        cc = self.runner.store.session(sid).get("cc") or {}
        if not cc.get("job"):
            return False
        rd = self.runner.executor("job_tail", {"dir": self.runner.jobs.job_dir(sid), "job": cc["job"], "lines": 0},
                                  self.runner.tool_ctx(self.runner.store.session(sid)))
        return rd.ok and json.loads(rd.text).get("state") == "running"

    def stop(self, sid: str) -> None:
        """End the session's process (a model change, backend switch, or the session ending); revokes its MCP grant."""
        cc = (self.runner.store.session(sid) or {}).get("cc") or {}
        if cc.get("job"):
            self.runner.executor("job_kill", {"dir": self.runner.jobs.job_dir(sid), "job": cc["job"]},
                                 self.runner.tool_ctx(self.runner.store.session(sid)))
            self._cc(sid, job=None)
        if getattr(self.runner, "pewter_mcp", None) is not None:
            self.runner.pewter_mcp.revoke_session(sid)

    def _ensure(self, session: dict) -> tuple[str | None, str | None]:
        """The session's running process (started if there is none, or if the model changed): its job id, or the
        error text."""
        r, sid = self.runner, session["id"]
        cc = session.get("cc") or {}
        if self._alive(sid) and cc.get("model") == session["model"]:
            return cc["job"], None
        self.stop(sid)
        jdir, ctx = r.jobs.job_dir(sid), r.tool_ctx(session)
        mcp_path = None
        mcp = getattr(r, "pewter_mcp", None)
        cfg = mcp.cc_config(session) if mcp is not None else None
        if cfg is not None:
            safe_sid = re.sub(r"[^A-Za-z0-9_.-]", "_", sid)[:80] or "s"
            staged = r.executor("mcp_stage", {"dir": jdir, "name": f"mcp-{safe_sid}.json",
                                              "content": json.dumps(cfg)}, ctx)
            if not staged.ok:
                return None, staged.text
            mcp_path = staged.text
        jid = new_id("job")
        res = r.executor("job_start", {"dir": jdir, "job": jid, "command": self.command(session, mcp_config=mcp_path),
                                       "stdin_fifo": True}, ctx)
        if not res.ok:
            return None, res.text
        self._cc(sid, job=jid, offset=0, model=session["model"])
        return jid, None

    # -- one turn ----------------------------------------------------------------------------------------------
    def run_turn(self, session: dict, turn: dict, cancel: threading.Event) -> None:
        r, st, sid, agent = self.runner, self.runner.store, session["id"], session["agent"]
        pl = session.get("placement") or {}
        if pl.get("kind") == "sandbox" and pl.get("workspace") != "vm":   # a VM is not bwrap: the agent runs there (Mica 12-31)
            st.add_item(sid, turn["id"], agent, "notice", {"kind": "info", "text":
                        "the Claude Code backend doesn't run in sandboxed sessions yet"})
            r.failed[sid] = "error"
            return
        new = self._pending_now(sid)
        if not new:
            return
        jid, err = self._ensure(session)
        if not jid:
            st.add_item(sid, turn["id"], agent, "notice", {"kind": "info", "text": f"could not start Claude Code: {err}"})
            r.failed[sid] = "error"
            return
        jdir, ctx, started = r.jobs.job_dir(sid), r.tool_ctx(session), now()
        state = {"calls": {}, "result": None, "stray": [], "model": session["model"], "sent": 0}

        def send(items) -> bool:
            text = "\n\n".join(t for t in (_input_text(i) for i in items) if t.strip())
            if text:
                w = r.executor("job_write", {"dir": jdir, "job": jid, "data": self.user_line(text)}, ctx)
                if not w.ok:      # a write that timed out may have left half a line in the pipe: never write after it
                    self.stop(sid)
                    return False
                state["sent"] += 1
            self._cc(sid, seen=items[-1]["seq"])
            r.saw[sid] = items[-1]["seq"]   # loop.py's turn end: a steer after this and not given to it starts a turn (Mica 01-01)
            return True

        if not send(new):
            st.add_item(sid, turn["id"], agent, "notice", {"kind": "info", "text": "could not reach Claude Code"})
            r.failed[sid] = "error"
            return
        interrupted_at, got, done_at = None, {}, None
        while True:
            if cancel.is_set() and interrupted_at is None:      # Stop: ask it to stop, as the SDK does
                interrupted_at = time.monotonic()
                if not r.executor("job_write", {"dir": jdir, "job": jid, "data": json.dumps({
                        "type": "control_request", "request_id": new_id("req"),
                        "request": {"subtype": "interrupt"}}) + "\n"}, ctx).ok:
                    self.stop(sid)
                    break
            if interrupted_at is not None and time.monotonic() - interrupted_at > INTERRUPT_GRACE:
                self.stop(sid)      # it didn't stop: kill it; the next turn resumes the session in a new process
                break
            off = (st.session(sid).get("cc") or {}).get("offset", 0)
            rd = r.executor("job_read", {"dir": jdir, "job": jid, "offset": off}, ctx)
            if not rd.ok:
                raise RuntimeError(f"can't read Claude Code's output: {rd.text}")
            got = json.loads(rd.text)
            for line in got["data"].splitlines():
                if state["result"] is not None and line.strip():
                    # more after a result: a message written just before it ended started another round; count the
                    # one that ended and follow this one too
                    self._usage(sid, turn, state, started)
                    state["result"], started, done_at = None, now(), None
                self._line(session, turn, line, state)
            self._cc(sid, offset=got["next"])
            if state["result"] is not None:
                if interrupted_at is not None:
                    break
                # messages written while it worked are answered in the same round (one result), so a result ends the
                # turn, after a short wait in case one went in just as it finished
                done_at = done_at or time.monotonic()
                if time.monotonic() - done_at >= SETTLE_SECS:
                    break
            if got["state"] != "running" and not got.get("more"):
                break
            if not cancel.is_set() and state["result"] is None:   # people wrote while it worked: give it to Claude Code now, it reads them in order
                late = self._pending_now(sid)
                if late and not send(late):
                    st.add_item(sid, turn["id"], agent, "notice", {"kind": "info", "text":
                                "could not pass a new message to Claude Code; it was stopped and resumes next turn"})
                    r.failed[sid] = "error"
                    break
            if not got.get("more"):
                time.sleep(POLL_SECS)
        cur = st.session(sid) or {}
        if (cur.get("cc") or {}).get("job"):
            if cur.get("archived"):
                self.stop(sid)
            else:
                self._cc(sid, last=time.time())
                self._reap_soon()
        for c in state["calls"].values():      # cut off mid-call (Stop, or it died)
            st.update_item(sid, c, patch={"status": "error"})
        res = state["result"]
        if res is None and interrupted_at is None:
            tail = "\n".join(state["stray"][-15:])[-3000:]
            st.add_item(sid, turn["id"], agent, "notice", {"kind": "info", "text":
                        f"Claude Code ended without a result (exit {got.get('exit_code')})" + (f":\n{tail}" if tail else "")})
            r.failed[sid] = "error"
            self._cc(sid, job=None)
        elif res is not None:
            if res.get("is_error") and interrupted_at is None:
                st.add_item(sid, turn["id"], agent, "notice", {"kind": "info", "text":
                            f"Claude Code: {res.get('subtype')}: {str(res.get('result') or '')[:2000]}"})
                r.failed[sid] = "error"
            self._usage(sid, turn, state, started)

    def _usage(self, sid, turn, state, started):
        res = state["result"] or {}
        try:   # accounting must never break a turn
            self.runner.store.record_usage({
                "session": sid, "turn": turn["id"], "kind": "turn", "model": state["model"], "connection": "claude-code",
                "started": started, "ended": now(), "finish": res.get("subtype"), **U.normalize(_cc_usage(res.get("usage"))),
                "cost_usd": res.get("total_cost_usd"), "num_turns": res.get("num_turns")})
        except Exception as e:  # noqa: BLE001
            print(f"ligand: usage of a Claude Code turn not recorded ({sid}): {type(e).__name__}: {e}", file=sys.stderr, flush=True)

    def _line(self, session: dict, turn: dict, line: str, state: dict) -> None:
        st, sid, agent = self.runner.store, session["id"], session["agent"]
        try:
            ev = json.loads(line)
        except ValueError:
            if line.strip():
                state["stray"].append(line)      # stderr, a shell message: shown if it ends badly
            return
        if not isinstance(ev, dict):
            return
        kind = ev.get("type")
        if ev.get("session_id") and ev["session_id"] != (st.session(sid).get("cc") or {}).get("session_id"):
            st.update_session(sid, {"cc": {**(st.session(sid).get("cc") or {}), "session_id": ev["session_id"]}})
        if kind == "system" and ev.get("subtype") == "init" and ev.get("model"):
            state["model"] = ev["model"]
        elif kind == "assistant":
            msg = ev.get("message") or {}
            model = msg.get("model") or state["model"]
            for b in msg.get("content") or []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and (b.get("text") or "").strip():
                    st.add_item(sid, turn["id"], agent, "message", {"role": "assistant", "text": b["text"], "model": model,
                                                                    "backend": "claude-code"})
                elif b.get("type") == "thinking" and b.get("thinking"):
                    st.add_item(sid, turn["id"], agent, "thinking", {"text": b["thinking"], "redacted": False,
                                                                     "model": model, "backend": "claude-code"})
                elif b.get("type") == "redacted_thinking":
                    st.add_item(sid, turn["id"], agent, "thinking", {"text": "", "redacted": True, "model": model,
                                                                     "backend": "claude-code"})
                elif b.get("type") == "tool_use":
                    args = b.get("input") if isinstance(b.get("input"), dict) else {"_raw": b.get("input")}
                    it = st.add_item(sid, turn["id"], agent, "tool_call", {
                        "call_id": b.get("id") or f"cc_{time.time_ns()}", "tool": b.get("name") or "?", "args": args,
                        "args_canonical": json.dumps(args, sort_keys=True, ensure_ascii=False), "risk": [],
                        "status": "running", "backend": "claude-code"})
                    state["calls"][it["call_id"]] = it["id"]
        elif kind == "user":
            for b in (ev.get("message") or {}).get("content") or []:
                if not isinstance(b, dict) or b.get("type") != "tool_result":
                    continue
                cid, text = b.get("tool_use_id"), _result_text(b.get("content"))
                ok = not b.get("is_error")
                st.add_item(sid, turn["id"], agent, "tool_result", {
                    "call_id": cid, "ok": ok, "summary": (text.strip().splitlines() or [""])[0][:200],
                    "text": text[:TEXT_MAX] + (f"\n[ligand: cut at {TEXT_MAX} of {len(text)} chars]" if len(text) > TEXT_MAX else ""),
                    "body_ref": None, "bytes": len(text.encode()), "backend": "claude-code"})
                if cid in state["calls"]:
                    st.update_item(sid, state["calls"].pop(cid), patch={"status": "done" if ok else "error"})
        elif kind == "result":
            state["result"] = ev
