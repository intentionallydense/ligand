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
import threading
import time

from . import usage as U
from .store import new_id, now

BACKENDS = ("native", "claude-code")
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,80}")
DEFAULT_MODELS = ["opus", "sonnet", "fable", "haiku"]   # Claude Code's own aliases; any full model id works too
POLL_SECS = 0.25
TEXT_MAX = 20000          # a tool result's text kept in the item (the full one stays in Claude Code's own transcript)


def valid_model(m) -> bool:
    return isinstance(m, str) and MODEL_RE.fullmatch(m) is not None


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


class Driver:
    def __init__(self, runner, bin: str = "claude", extra_args: list | None = None):
        self.runner, self.bin, self.extra = runner, bin, list(extra_args or [])

    # -- what to send ------------------------------------------------------------------------------------------
    def pending(self, session: dict, items: list[dict]) -> list[dict]:
        """Input items Claude Code hasn't been given yet: people's messages, job and board notices."""
        seen = (session.get("cc") or {}).get("seen", 0)
        return [i for i in items if i["seq"] > seen and not i.get("queued") and (
            (i["type"] == "message" and i.get("role") == "user")
            or (i["type"] == "notice" and i.get("kind") in ("job", "board")))]

    def command(self, session: dict, prompt: str) -> str:
        cc = session.get("cc") or {}
        argv = [self.bin, "-p", prompt, "--output-format", "stream-json", "--verbose",
                "--model", session["model"], "--permission-mode", "bypassPermissions", *self.extra]
        if cc.get("session_id"):
            argv += ["--resume", cc["session_id"]]
        return " ".join(shlex.quote(a) for a in argv)

    # -- one turn ----------------------------------------------------------------------------------------------
    def run_turn(self, session: dict, turn: dict, cancel: threading.Event) -> None:
        r, st, sid, agent = self.runner, self.runner.store, session["id"], session["agent"]
        if (session.get("placement") or {}).get("kind") == "sandbox":
            st.add_item(sid, turn["id"], agent, "notice", {"kind": "info", "text":
                        "the Claude Code backend doesn't run in sandboxed sessions yet"})
            r.failed[sid] = "error"
            return
        new = self.pending(session, st.items(sid))
        if not new:
            return
        prompt = "\n\n".join(t for t in (_input_text(i) for i in new) if t.strip())
        st.update_session(sid, {"cc": {**(session.get("cc") or {}), "seen": new[-1]["seq"]}})
        jid, jdir = new_id("job"), r.jobs.job_dir(sid)
        started = now()
        res = r.executor("job_start", {"dir": jdir, "job": jid, "command": self.command(session, prompt)},
                         r.tool_ctx(session))
        if not res.ok:
            st.add_item(sid, turn["id"], agent, "notice", {"kind": "info", "text": f"could not start Claude Code: {res.text}"})
            r.failed[sid] = "error"
            return
        ctx = r.tool_ctx(session)
        state = {"offset": 0, "calls": {}, "result": None, "stray": [], "model": session["model"]}
        killed = False
        while True:
            if cancel.is_set() and not killed:
                r.executor("job_kill", {"dir": jdir, "job": jid}, ctx)
                killed = True
            rd = r.executor("job_read", {"dir": jdir, "job": jid, "offset": state["offset"]}, ctx)
            if not rd.ok:
                raise RuntimeError(f"can't read Claude Code's output: {rd.text}")
            got = json.loads(rd.text)
            state["offset"] = got["next"]
            for line in got["data"].splitlines():
                self._line(session, turn, line, state)
            if got["state"] != "running" and not got.get("more"):
                break
            if not got.get("more"):
                time.sleep(POLL_SECS)
        for c in state["calls"].values():      # cut off mid-call (Stop, or it died)
            st.update_item(sid, c, patch={"status": "error"})
        res = state["result"]
        if res is None and not killed:
            tail = "\n".join(state["stray"][-15:])[-3000:]
            st.add_item(sid, turn["id"], agent, "notice", {"kind": "info", "text":
                        f"Claude Code ended without a result (exit {got.get('exit_code')})" + (f":\n{tail}" if tail else "")})
            r.failed[sid] = "error"
        elif res is not None:
            if res.get("is_error"):
                st.add_item(sid, turn["id"], agent, "notice", {"kind": "info", "text":
                            f"Claude Code: {res.get('subtype')}: {str(res.get('result') or '')[:2000]}"})
                r.failed[sid] = "error"
            try:   # accounting must never break a turn
                st.record_usage({"session": sid, "turn": turn["id"], "kind": "turn", "model": state["model"],
                                 "connection": "claude-code", "started": started, "ended": now(),
                                 "finish": res.get("subtype"), **U.normalize(res.get("usage")),
                                 "cost_usd": res.get("total_cost_usd"), "num_turns": res.get("num_turns")})
            except Exception:  # noqa: BLE001
                pass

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
