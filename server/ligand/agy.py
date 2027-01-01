"""The Antigravity (agy) backend: a session whose `backend` is "agy" runs on `antigravity acp` (docs/backends.md).

Like the Claude Code backend (claude_code.py), ligand runs one long-lived `antigravity acp --stdio` process per
session through the worker's background-job stdin FIFO (tools.job_start stdin_fifo + job_write + job_read), speaking
JSON-RPC 2.0 (ACP protocolVersion 1). A model change between turns switches models in-session via
`session/set_config_option`; a dead or idle-reaped process resumes the conversation in a new process via
`session/resume` (with fallback to `session/load`). Every streamed thought, message, tool call and tool result becomes
a ligand item (`backend: "agy"`), and each prompt's `usage` becomes a `turn` usage record (`connection: "agy"`).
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

MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,80}")
DEFAULT_MODELS = [
    {"id": "gemini-4-neon", "label": "Gemini Neon"},
    {"id": "gemini-4-carbon", "label": "Gemini Carbon"},
    {"id": "gemini-helium", "label": "Gemini Helium"},
    {"id": "gemini-4-hydrogen", "label": "Gemini Hydrogen"},
    {"id": "gemini-pro-orchestrator-neon", "label": "Orchestrator (Neon)"},
    {"id": "gemini-pro-orchestrator", "label": "Orchestrator (Carbon)"},
    {"id": "claude-opus-5-5", "label": "Claude Opus 5.5"},
    {"id": "claude-sonnet-5-5", "label": "Claude Sonnet 5.5"},
]
POLL_SECS = 0.2
SETUP_TIMEOUT = 30.0
INTERRUPT_GRACE = 10.0
TEXT_MAX = 20000


def valid_model(m) -> bool:
    return isinstance(m, str) and MODEL_RE.fullmatch(m) is not None


def model_entries(configured: list | None) -> list[dict]:
    """Normalize config `agy.models` (strings or {id, label} dicts) into [{id, label}]."""
    known = {m["id"]: m["label"] for m in DEFAULT_MODELS}
    if not configured:
        return [dict(m) for m in DEFAULT_MODELS]
    out = []
    for m in configured:
        if isinstance(m, str) and valid_model(m):
            out.append({"id": m, "label": known.get(m, m)})
        elif isinstance(m, dict) and valid_model(m.get("id")):
            out.append({"id": m["id"], "label": str(m.get("label") or known.get(m["id"], m["id"]))})
    return out or [dict(m) for m in DEFAULT_MODELS]


def _input_text(it: dict) -> str:
    if it["type"] == "message":
        return it.get("text") or ""
    return f"[ligand {it.get('kind')} notice] {it.get('text') or ''}"


def _block_text(b) -> str:
    if not isinstance(b, dict):
        return ""
    t = b.get("type")
    if t == "text":
        return b.get("text") or ""
    if t == "content" and isinstance(b.get("content"), dict):
        return _block_text(b["content"])
    if t == "diff":
        path = b.get("path") or ""
        patch = b.get("patch")
        if isinstance(patch, dict) and isinstance(patch.get("text"), str):
            return f"{path}\n{patch['text']}".strip()
        new_t = b.get("newText")
        if isinstance(new_t, str):
            return f"edited {path} ({len(new_t)} chars)".strip()
        return f"edited {path}".strip()
    if t == "image":
        return "[image]"
    return ""


def _tool_output_text(upd: dict) -> str:
    content = upd.get("content")
    if isinstance(content, list) and content:
        parts = [t for t in (_block_text(b) for b in content) if t]
        if parts:
            return "\n".join(parts)
    raw = upd.get("rawOutput")
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        for k in ("output", "combinedOutput", "combined_output", "text", "result", "error"):
            if isinstance(raw.get(k), str) and raw[k]:
                return raw[k]
        return json.dumps(raw, ensure_ascii=False)
    return "" if raw is None else str(raw)


def _normalize_usage(raw) -> dict:
    """Map Antigravity ACP prompt usage onto ligand's prompt/completion/cached/reasoning/total fields.
    In Antigravity ACP, `inputTokens` is uncached prompt tokens and `cachedReadTokens` is cached prompt tokens
    (`inputTokens + cachedReadTokens + outputTokens == totalTokens`), whereas ligand's `prompt_tokens` is the
    whole prompt (`cached_tokens <= prompt_tokens`)."""
    if not isinstance(raw, dict) or not raw:
        return {k: None for k in U.FIELDS}
    if any(k in raw for k in ("inputTokens", "outputTokens", "cachedReadTokens", "thoughtTokens", "totalTokens")):
        inp = U._int(raw.get("inputTokens"))
        cached = U._int(raw.get("cachedReadTokens"))
        out = U._int(raw.get("outputTokens"))
        thought = U._int(raw.get("thoughtTokens"))
        tot = U._int(raw.get("totalTokens"))
        prompt = (inp + (cached or 0)) if inp is not None else cached
        if tot is None and prompt is not None and out is not None:
            tot = prompt + out
        return {"prompt_tokens": prompt, "completion_tokens": out, "cached_tokens": cached,
                "reasoning_tokens": thought, "total_tokens": tot}
    return U.normalize(raw)


class Driver:
    def __init__(self, runner, bin: str = "antigravity", extra_args: list | None = None, idle_minutes: float = 30,
                 gemini_dir: str | None = None, app_data_dir: str | None = None, sandbox: bool = False):
        self.runner, self.bin, self.extra = runner, bin, list(extra_args or [])
        self.gemini_dir, self.app_data_dir, self.sandbox = gemini_dir, app_data_dir, bool(sandbox)
        self.idle_secs = idle_minutes * 60
        self._reaper = None

    def _reap_soon(self) -> None:
        if self._reaper and self._reaper.is_alive():
            return

        def loop():
            st = self.runner.store
            while not st.closing.wait(min(60.0, max(1.0, self.idle_secs / 4))):
                live = [s for s in st.sessions() if (s.get("agy") or {}).get("job")]
                for s in live:
                    if not self.runner.busy(s["id"]) and time.time() - (s["agy"].get("last") or 0) > self.idle_secs:
                        try:
                            self.stop(s["id"])
                        except Exception:  # noqa: BLE001
                            pass
                if not live:
                    return
        self._reaper = threading.Thread(target=loop, name="agy-reaper", daemon=True)
        self._reaper.start()

    def pending(self, session: dict, items: list[dict]) -> list[dict]:
        seen = (session.get("agy") or {}).get("seen", 0)
        return [i for i in items if i["seq"] > seen and not i.get("queued") and (
            (i["type"] == "message" and i.get("role") == "user")
            or (i["type"] == "notice" and i.get("kind") in ("job", "board")))]

    def command(self, session: dict) -> str:
        tail: list[str] = ["acp", "--stdio", "--dangerously-skip-permissions", "--disable-telemetry"]
        if self.sandbox:
            tail.append("--sandbox")
        if self.gemini_dir:
            tail += ["--gemini-dir", self.gemini_dir]
        if self.app_data_dir:
            tail += ["--app-data-dir", self.app_data_dir]
        tail += self.extra
        tail_q = " ".join(shlex.quote(a) for a in tail)
        env_prefix = "AGY_ACP_FORCE_FILE_STORAGE=1 AGY_CLI_DISABLE_AUTO_UPDATE=true"
        if (session.get("placement") or {}).get("workspace") == "vm":   # binary and login copied there (vmjob.install_agents)
            from .vmjob import AGY_BIN, AGY_HOME, one_agent
            # tin's gemini_dir / app_data_dir mean nothing there: the login is always at AGY_HOME
            vm_tail = ["acp", "--stdio", "--dangerously-skip-permissions", "--disable-telemetry",
                       "--gemini-dir", AGY_HOME, "--app-data-dir", "antigravity-acp", *self.extra]
            return (one_agent(session["id"], "antigravity") + f"export {env_prefix} GEMINI_HOME={AGY_HOME}\n"
                    f"exec {AGY_BIN} " + " ".join(shlex.quote(a) for a in vm_tail))
        if self.bin != "antigravity":
            return f"{env_prefix} {shlex.quote(self.bin)} {tail_q}"

        # Default `bin="antigravity"`: resolve on the worker at EVERY process start (never at import time in the server,
        # which runs under ProtectHome=true as user `ligand` and cannot see the worker user's ~/.t3, and because T3 Code
        # updates ~/.t3/tools/antigravity-acp/<plat>/active.json in place). Also include per-user Nix profile on PATH so
        # `node` (modules/antigravity-acp) is visible under systemd's minimal worker PATH.
        auto_auth = "" if (self.gemini_dir or self.app_data_dir) else (
            '_gdir=""; _best=0\n'
            'for _d in "$_t3/userdata/providers/antigravity/"*; do\n'
            '  [ -d "$_d/antigravity-acp" ] || continue\n'
            '  _tok="$_d/antigravity-acp/antigravity-oauth-token"\n'
            '  if [ -f "$_tok" ]; then\n'
            '    _mt=$(stat -c %Y "$_tok" 2>/dev/null || stat -f %m "$_tok" 2>/dev/null || echo 1)\n'
            '    if [ "${_mt:-0}" -ge "$_best" ]; then _best="$_mt"; _gdir="$_d"; fi\n'
            '  elif [ -z "$_gdir" ]; then\n'
            '    _gdir="$_d"\n'
            '  fi\n'
            'done\n'
            'if [ -n "$_gdir" ]; then\n'
            '  export GEMINI_HOME="$_gdir"\n'
            '  set -- "$@" --gemini-dir "$_gdir" --app-data-dir antigravity-acp\n'
            'fi\n'
        )
        return (
            f'export {env_prefix} PATH="$HOME/.local/bin:/etc/profiles/per-user/${{USER:-$(id -un 2>/dev/null)}}/bin:$PATH"\n'
            '_t3="${T3CODE_HOME:-$HOME/.t3}"\n'
            '_bin="$(command -v antigravity 2>/dev/null || true)"\n'
            'if [ -z "$_bin" ]; then\n'
            '  for _af in "$_t3/tools/antigravity-acp/"*/active.json; do\n'
            '    [ -f "$_af" ] || continue\n'
            '    _rel=$(sed -n \'s/.*"releaseId"[[:space:]]*:[[:space:]]*"\\([A-Za-z0-9._-]*\\)".*/\\1/p\' "$_af" | head -n 1)\n'
            '    _cand="$(dirname "$_af")/versions/$_rel/antigravity"\n'
            '    if [ -n "$_rel" ] && [ -x "$_cand" ]; then _bin="$_cand"; break; fi\n'
            '  done\n'
            'fi\n'
            'if [ -z "$_bin" ]; then\n'
            '  for _cand in "$_t3/tools/antigravity-acp/"*/versions/*/antigravity; do\n'
            '    [ -x "$_cand" ] && _bin="$_cand"\n'
            '  done\n'
            'fi\n'
            'if [ -z "$_bin" ]; then\n'
            '  echo "antigravity binary not found on PATH or under $_t3/tools/antigravity-acp" >&2\n'
            '  exit 127\n'
            'fi\n'
            f'set -- {tail_q}\n'
            f'{auto_auth}'
            'exec "$_bin" "$@"'
        )

    def _agy(self, sid: str, **patch) -> dict:
        st = self.runner.store
        with st.lock:   # read and write in one step: stop() (another thread) and the turn's poll both patch it
            old = st.session(sid).get("agy") or {}
            agy = {**old, **patch}
            if agy != old:   # the poll gives the same offset 5 times a second while it thinks: no event for that
                st.update_session(sid, {"agy": agy})
        return agy

    def _pending_now(self, sid: str) -> list[dict]:
        """pending() of the session as it is now, reading only the items after the last one given (not the whole history)."""
        s = self.runner.store.session(sid)
        return self.pending(s, self.runner.store.items(sid, after=(s.get("agy") or {}).get("seen", 0)))

    def _next_id(self, sid: str) -> int:
        agy = self.runner.store.session(sid).get("agy") or {}
        nid = int(agy.get("rpc_id") or 0) + 1
        self._agy(sid, rpc_id=nid)
        return nid

    def _alive(self, sid: str) -> bool:
        agy = self.runner.store.session(sid).get("agy") or {}
        if not agy.get("job"):
            return False
        rd = self.runner.executor("job_tail", {"dir": self.runner.jobs.job_dir(sid), "job": agy["job"], "lines": 0},
                                  self.runner.tool_ctx(self.runner.store.session(sid)))
        return rd.ok and json.loads(rd.text).get("state") == "running"

    def stop(self, sid: str) -> None:
        s = self.runner.store.session(sid)
        agy = (s or {}).get("agy") or {}
        if agy.get("job"):
            self.runner.executor("job_kill", {"dir": self.runner.jobs.job_dir(sid), "job": agy["job"]},
                                 self.runner.tool_ctx(s))
            self._agy(sid, job=None, ready=False)
        if getattr(self.runner, "pewter_mcp", None) is not None:
            self.runner.pewter_mcp.revoke_session(sid)

    def _write_line(self, sid: str, jdir: str, jid: str, ctx, payload: dict):
        """Write one JSON-RPC line to the job's stdin pipe; kill the process on ANY failure so a timed-out or partial
        write can never leave half a JSON line in the FIFO for the next turn to glue onto."""
        w = self.runner.executor("job_write", {"dir": jdir, "job": jid, "data": json.dumps(payload) + "\n"}, ctx)
        if not w.ok:
            self.stop(sid)
        return w

    def _reply_server_request(self, sid: str, jdir: str, jid: str, ctx, msg: dict) -> bool:
        """Answer an ACP server->client request so the stdio session never blocks waiting on stdin."""
        req_id, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if method == "session/request_permission":
            tcall = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
            tcid = str(tcall.get("toolCallId") or "")
            opts = [o for o in (params.get("options") or []) if isinstance(o, dict) and o.get("optionId")]
            allow = None if tcid.startswith("interaction_") else (
                next((o for o in opts if o.get("kind") == "allow_once"), None)
                or next((o for o in opts if o.get("kind") == "allow_always"), None))
            outcome = {"outcome": "selected", "optionId": allow["optionId"]} if allow else {"outcome": "cancelled"}
            payload = {"jsonrpc": "2.0", "id": req_id, "result": {"outcome": outcome}}
        else:
            payload = {"jsonrpc": "2.0", "id": req_id,
                       "error": {"code": -32601, "message": f"Method not supported by ligand: {method}"}}
        return self._write_line(sid, jdir, jid, ctx, payload).ok

    def _rpc_setup(self, sid: str, jdir: str, jid: str, ctx, method: str, params: dict,
                   stray: list[str], cancel: threading.Event | None = None) -> tuple[dict | None, str | None]:
        """Send one setup JSON-RPC call (initialize, session/new, session/resume, session/set_config_option) and
        wait for its response."""
        req_id = self._next_id(sid)
        w = self._write_line(sid, jdir, jid, ctx, {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        if not w.ok:
            return None, f"could not write {method}: {w.text}"
        deadline = time.monotonic() + SETUP_TIMEOUT
        while time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                return None, "cancelled"
            off = (self.runner.store.session(sid).get("agy") or {}).get("offset", 0)
            rd = self.runner.executor("job_read", {"dir": jdir, "job": jid, "offset": off}, ctx)
            if not rd.ok:
                return None, rd.text
            got = json.loads(rd.text)
            self._agy(sid, offset=got["next"])
            for line in got["data"].splitlines():
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    stray.append(line)
                    continue
                if not isinstance(ev, dict):
                    continue
                if ev.get("id") == req_id and ("result" in ev or "error" in ev):
                    if "error" in ev and ev["error"]:
                        err = ev["error"]
                        msg = err.get("message") if isinstance(err, dict) else str(err)
                        code = err.get("code") if isinstance(err, dict) else None
                        return None, f"{method} failed ({code}): {msg}"
                    res = ev.get("result")
                    return (res if isinstance(res, dict) else {}), None
                if "id" in ev and "method" in ev:
                    if not self._reply_server_request(sid, jdir, jid, ctx, ev):
                        return None, f"could not answer {ev.get('method')}"
            if got["state"] != "running" and not got.get("more"):
                tail = "\n".join(stray[-10:])[-2000:]
                return None, f"antigravity acp exited ({got.get('exit_code')})" + (f":\n{tail}" if tail else "")
            if not got.get("more"):
                time.sleep(0.05)
        return None, f"timed out waiting for {method}"

    def _ensure(self, session: dict, turn: dict | None = None,
                cancel: threading.Event | None = None) -> tuple[str | None, str | None, str | None]:
        """Ensure a live `antigravity acp` process has an initialized ACP session with `session['model']` selected.
        Returns (job_id, acp_session_id, error_text)."""
        r, st, sid = self.runner, self.runner.store, session["id"]
        jdir, ctx = r.jobs.job_dir(sid), r.tool_ctx(session)
        cwd = ctx.cwd
        stray: list[str] = []
        agy = st.session(sid).get("agy") or {}
        jid = agy.get("job") if self._alive(sid) else None
        if not jid:
            self.stop(sid)
            jid = new_id("job")
            res = r.executor("job_start", {"dir": jdir, "job": jid, "command": self.command(session),
                                           "stdin_fifo": True}, ctx)
            if not res.ok:
                return None, None, res.text
            agy = self._agy(sid, job=jid, offset=0, ready=False, rpc_id=0, active_model=None)
        acp_sid = agy.get("session_id")
        if not agy.get("ready") or not acp_sid:
            _, err = self._rpc_setup(sid, jdir, jid, ctx, "initialize", {
                "protocolVersion": 1, "clientCapabilities": {},
                "clientInfo": {"name": "ligand", "version": "0.1"}}, stray, cancel)
            if err:
                self.stop(sid)
                return None, None, err
            prev_sid = acp_sid
            mcp_servers = r.pewter_mcp.agy_servers(session) if getattr(r, "pewter_mcp", None) is not None else []
            res = None
            if prev_sid:
                res, err = self._rpc_setup(sid, jdir, jid, ctx, "session/resume", {
                    "sessionId": prev_sid, "cwd": cwd, "mcpServers": mcp_servers}, stray, cancel)
                if err and "(-32601)" in err:
                    res, err = self._rpc_setup(sid, jdir, jid, ctx, "session/load", {
                        "sessionId": prev_sid, "cwd": cwd, "mcpServers": mcp_servers}, stray, cancel)
                if err and (err == "cancelled" or not self._alive(sid)):
                    self.stop(sid)
                    return None, None, err
            if res is None:
                res, err = self._rpc_setup(sid, jdir, jid, ctx, "session/new", {
                    "cwd": cwd, "mcpServers": mcp_servers}, stray, cancel)
                if err:
                    self.stop(sid)
                    return None, None, err
                if prev_sid and turn is not None:
                    st.add_item(sid, turn["id"], session["agent"], "notice", {
                        "kind": "info",
                        "text": "Antigravity couldn't resume the earlier session; started a fresh session without prior context.",
                    })
                acp_sid = res.get("sessionId")
            else:
                acp_sid = res.get("sessionId") or prev_sid
            if not isinstance(acp_sid, str) or not acp_sid:
                self.stop(sid)
                return None, None, "session setup returned no sessionId"
            agy = self._agy(sid, session_id=acp_sid, ready=True)
        want_model = session["model"]
        if agy.get("active_model") != want_model:
            _, err = self._rpc_setup(sid, jdir, jid, ctx, "session/set_config_option", {
                "sessionId": acp_sid, "configId": "model", "value": want_model}, stray, cancel)
            if err and "(-32601)" in err:
                _, err = self._rpc_setup(sid, jdir, jid, ctx, "session/set_model", {
                    "sessionId": acp_sid, "modelId": want_model}, stray, cancel)
            if err:
                self.stop(sid)
                return None, None, err
            self._agy(sid, active_model=want_model)
        return jid, acp_sid, None

    def run_turn(self, session: dict, turn: dict, cancel: threading.Event) -> None:
        r, st, sid, agent = self.runner, self.runner.store, session["id"], session["agent"]
        pl = session.get("placement") or {}
        if pl.get("kind") == "sandbox" and pl.get("workspace") != "vm":   # a VM is not bwrap: the agent runs there (Mica 12-31)
            st.add_item(sid, turn["id"], agent, "notice", {"kind": "info", "text":
                        "the Antigravity backend doesn't run in sandboxed sessions yet"})
            r.failed[sid] = "error"
            return
        batch = self._pending_now(sid)
        if not batch:
            return
        jid, acp_sid, err = self._ensure(session, turn, cancel)
        if not jid or not acp_sid:
            if not cancel.is_set():
                st.add_item(sid, turn["id"], agent, "notice", {"kind": "info", "text":
                            f"could not start Antigravity: {err}"})
                r.failed[sid] = "error"
            return
        jdir, ctx = r.jobs.job_dir(sid), r.tool_ctx(session)
        while batch and not cancel.is_set():
            if not self._prompt_once(st.session(sid), turn, jdir, jid, acp_sid, ctx, batch, cancel):
                break
            batch = self._pending_now(sid) if not cancel.is_set() else []
        cur = st.session(sid) or {}
        if (cur.get("agy") or {}).get("job"):
            if cur.get("archived"):
                self.stop(sid)
            else:
                self._agy(sid, last=time.time())
                self._reap_soon()

    def _prompt_once(self, session: dict, turn: dict, jdir: str, jid: str, acp_sid: str, ctx,
                     items: list[dict], cancel: threading.Event) -> bool:
        r, st, sid, agent = self.runner, self.runner.store, session["id"], session["agent"]
        text = "\n\n".join(t for t in (_input_text(i) for i in items) if t.strip())
        if not text:
            self._agy(sid, seen=items[-1]["seq"])
            r.saw[sid] = items[-1]["seq"]
            return True
        if not (session.get("agy") or {}).get("seen"):   # config agent_preamble, once, before the first prompt
            pre = r.agent_preamble()
            if pre:
                text = f"{pre}\n\n---\n\n{text}"
        started = now()
        req_id = self._next_id(sid)
        w = self._write_line(sid, jdir, jid, ctx, {
            "jsonrpc": "2.0", "id": req_id, "method": "session/prompt",
            "params": {"sessionId": acp_sid, "prompt": [{"type": "text", "text": text}]}})
        if not w.ok:
            st.add_item(sid, turn["id"], agent, "notice", {"kind": "info", "text": "could not reach Antigravity"})
            r.failed[sid] = "error"
            return False
        self._agy(sid, seen=items[-1]["seq"])
        r.saw[sid] = items[-1]["seq"]   # see claude_code.send: a later steer isn't stranded
        state = {"calls": {}, "done_calls": set(), "messages": {}, "msg_lead": {}, "thoughts": {}, "stray": [],
                 "model": session["model"], "turn_usage": None, "done": None, "error": None, "write_failed": False}
        interrupted_at, got = None, {}
        while True:
            if cancel.is_set() and interrupted_at is None:
                interrupted_at = time.monotonic()
                if not self._write_line(sid, jdir, jid, ctx, {
                        "jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": acp_sid}}).ok:
                    break
            if interrupted_at is not None and time.monotonic() - interrupted_at > INTERRUPT_GRACE:
                self.stop(sid)
                break
            off = (st.session(sid).get("agy") or {}).get("offset", 0)
            rd = r.executor("job_read", {"dir": jdir, "job": jid, "offset": off}, ctx)
            if not rd.ok:
                raise RuntimeError(f"can't read Antigravity's output: {rd.text}")
            got = json.loads(rd.text)
            for line in got["data"].splitlines():
                self._line(session, turn, jdir, jid, ctx, req_id, line, state)
            self._agy(sid, offset=got["next"])
            if state["done"] is not None or state["error"] is not None or state["write_failed"]:
                break
            if got["state"] != "running" and not got.get("more"):
                break
            if not got.get("more"):
                time.sleep(POLL_SECS)
        for c in state["calls"].values():
            st.update_item(sid, c, patch={"status": "error"})
        if state["write_failed"]:
            if interrupted_at is None:
                st.add_item(sid, turn["id"], agent, "notice", {"kind": "info", "text": "could not reach Antigravity"})
                r.failed[sid] = "error"
            self._usage(sid, turn, state, started, "error")
            return False
        if state["error"] is not None:
            if interrupted_at is None:
                err = state["error"]
                msg = err.get("message") if isinstance(err, dict) else str(err)
                st.add_item(sid, turn["id"], agent, "notice", {"kind": "info", "text": f"Antigravity: {msg[:2000]}"})
                r.failed[sid] = "error"
            self._usage(sid, turn, state, started, "error")
            return False
        if state["done"] is None and interrupted_at is None:
            tail = "\n".join(state["stray"][-15:])[-3000:]
            st.add_item(sid, turn["id"], agent, "notice", {"kind": "info", "text":
                        f"Antigravity ended without finishing the turn (exit {got.get('exit_code')})"
                        + (f":\n{tail}" if tail else "")})
            r.failed[sid] = "error"
            self._agy(sid, job=None, ready=False)
            return False
        res = state["done"] or {}
        self._usage(sid, turn, state, started, res.get("stopReason"))
        return state["done"] is not None

    def _usage(self, sid: str, turn: dict, state: dict, started: str, finish: str | None) -> None:
        res = state["done"] or {}
        raw = res.get("usage") or state["turn_usage"]
        try:
            self.runner.store.record_usage({
                "session": sid, "turn": turn["id"], "kind": "turn", "model": state["model"], "connection": "agy",
                "started": started, "ended": now(), "finish": finish, **_normalize_usage(raw)})
        except Exception as e:  # noqa: BLE001
            print(f"ligand: usage of an Antigravity turn not recorded ({sid}): {type(e).__name__}: {e}", file=sys.stderr, flush=True)

    def _line(self, session: dict, turn: dict, jdir: str, jid: str, ctx, req_id: int,
              line: str, state: dict) -> None:
        if not line.strip():
            return
        try:
            ev = json.loads(line)
        except ValueError:
            state["stray"].append(line)
            return
        if not isinstance(ev, dict):
            return
        if ev.get("id") == req_id and ("result" in ev or "error" in ev):
            if ev.get("error"):
                state["error"] = ev["error"]
            else:
                state["done"] = ev.get("result") if isinstance(ev.get("result"), dict) else {}
            return
        if "id" in ev and "method" in ev:
            if not self._reply_server_request(session["id"], jdir, jid, ctx, ev):
                state["write_failed"] = True
            return
        if ev.get("method") != "session/update":
            return
        params = ev.get("params") if isinstance(ev.get("params"), dict) else {}
        upd = params.get("update") if isinstance(params.get("update"), dict) else {}
        self._update(session, turn, upd, state)

    def _update(self, session: dict, turn: dict, upd: dict, state: dict) -> None:
        st, sid, agent = self.runner.store, session["id"], session["agent"]
        kind, model = upd.get("sessionUpdate"), state["model"]
        if kind == "agent_message_chunk":
            chunk = _block_text(upd.get("content"))
            if not chunk:
                return
            mid = str(upd.get("messageId") or "default")
            if mid in state["messages"]:
                st.update_item(sid, state["messages"][mid], append=("text", chunk))
            else:
                lead = state["msg_lead"].get(mid, "") + chunk
                if not lead.strip():
                    state["msg_lead"][mid] = lead
                    return
                state["msg_lead"].pop(mid, None)
                it = st.add_item(sid, turn["id"], agent, "message", {
                    "role": "assistant", "text": lead, "model": model, "backend": "agy"})
                state["messages"][mid] = it["id"]
        elif kind == "agent_message":
            blocks = upd.get("content") if isinstance(upd.get("content"), list) else []
            text = "".join(_block_text(b) for b in blocks)
            if not text.strip():
                return
            mid = str(upd.get("messageId") or "default")
            if mid in state["messages"]:
                st.update_item(sid, state["messages"][mid], patch={"text": text})
            else:
                it = st.add_item(sid, turn["id"], agent, "message", {
                    "role": "assistant", "text": text, "model": model, "backend": "agy"})
                state["messages"][mid] = it["id"]
        elif kind == "agent_thought_chunk":
            chunk = _block_text(upd.get("content"))
            if not chunk:
                return
            mid = str(upd.get("messageId") or "default")
            if mid in state["thoughts"]:
                st.update_item(sid, state["thoughts"][mid], append=("text", chunk))
            else:
                it = st.add_item(sid, turn["id"], agent, "thinking", {
                    "text": chunk, "redacted": False, "model": model, "backend": "agy"})
                state["thoughts"][mid] = it["id"]
        elif kind == "agent_thought":
            blocks = upd.get("content") if isinstance(upd.get("content"), list) else []
            text = "".join(_block_text(b) for b in blocks)
            if not text:
                return
            mid = str(upd.get("messageId") or "default")
            if mid in state["thoughts"]:
                st.update_item(sid, state["thoughts"][mid], patch={"text": text})
            else:
                it = st.add_item(sid, turn["id"], agent, "thinking", {
                    "text": text, "redacted": False, "model": model, "backend": "agy"})
                state["thoughts"][mid] = it["id"]
        elif kind in ("tool_call", "tool_call_update"):
            cid = str(upd.get("toolCallId") or f"agy_{time.time_ns()}")
            if cid in state["done_calls"]:
                return
            raw_args = upd.get("args") if upd.get("args") is not None else upd.get("rawInput")
            args = raw_args if isinstance(raw_args, dict) else (None if raw_args is None else {"_raw": raw_args})
            status = upd.get("status")
            if cid not in state["calls"]:
                a = args if args is not None else {}
                it = st.add_item(sid, turn["id"], agent, "tool_call", {
                    "call_id": cid, "tool": upd.get("name") or upd.get("title") or "?", "args": a,
                    "args_canonical": json.dumps(a, sort_keys=True, ensure_ascii=False), "risk": [],
                    "status": "running", "backend": "agy"})
                state["calls"][cid] = it["id"]
            elif args:
                patch = {"args": args, "args_canonical": json.dumps(args, sort_keys=True, ensure_ascii=False)}
                if upd.get("name"):
                    patch["tool"] = upd["name"]
                st.update_item(sid, state["calls"][cid], patch=patch)
            if status in ("completed", "failed"):
                state["done_calls"].add(cid)
                ok = status == "completed"
                text = _tool_output_text(upd)
                st.add_item(sid, turn["id"], agent, "tool_result", {
                    "call_id": cid, "ok": ok, "summary": (text.strip().splitlines() or [""])[0][:200],
                    "text": text[:TEXT_MAX] + (f"\n[ligand: cut at {TEXT_MAX} of {len(text)} chars]"
                                               if len(text) > TEXT_MAX else ""),
                    "body_ref": None, "bytes": len(text.encode()), "backend": "agy"})
                if cid in state["calls"]:
                    st.update_item(sid, state["calls"].pop(cid), patch={"status": "done" if ok else "error"})
        elif kind == "usage_update":
            meta = upd.get("_meta") if isinstance(upd.get("_meta"), dict) else {}
            ag = meta.get("antigravity") if isinstance(meta.get("antigravity"), dict) else {}
            if isinstance(ag.get("turnUsage"), dict):
                state["turn_usage"] = ag["turnUsage"]
