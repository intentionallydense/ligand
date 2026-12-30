"""Claude-Code-compatible hooks, so the command hooks in iodide's ~/.claude/settings.json run unchanged in ligand.

Follows https://docs.claude.com/en/docs/claude-code/hooks for the subset ligand has: PreToolUse, PostToolUse,
UserPromptSubmit, SessionStart and Stop, `type: "command"` handlers only. Hooks come from ligand's config
(`"hooks": {...}`, same shape as Claude Code's) and, unless `"claude_settings_hooks": false`, from the session
user's ~/.claude/settings.json (read by the worker; only its `hooks` / `disableAllHooks` keys are returned). Each
hook runs through the executor (the worker, as iodide) with JSON on stdin and a timeout.

Exit 0: JSON stdout (one object) is applied; plain stdout is context on UserPromptSubmit / SessionStart.
Exit 2: blocking; stderr is the reason (PreToolUse: the call is denied and the model sees it as the tool error).
Anything else (other exit codes, timeouts, unparseable JSON): a non-blocking error, logged as a notice.

Sandboxed sessions: hooks run in the sandbox too, with the script files their command line names mounted read-only
(sandbox.hook_mounts). There a PreToolUse hook that fails in any way (doesn't start, times out, an exit code other
than 0 and 2 without JSON) denies the call: the sandbox may be why it failed, and a guard that can't run must not wave
calls through.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import threading
import time
from dataclasses import dataclass, field

from . import tools as T

EVENTS = ("PreToolUse", "PostToolUse", "UserPromptSubmit", "SessionStart", "Stop")
MATCHED = {"PreToolUse", "PostToolUse", "SessionStart"}   # the others ignore `matcher`
DEFAULT_TIMEOUT = 600
EVENT_TIMEOUT = {"UserPromptSubmit": 30}
CONTEXT_MAX = 10_000          # Claude Code caps additionalContext / plain stdout at 10,000 chars
SETTINGS_EVENTS = ("PreToolUse", "PostToolUse")   # default events imported from ~/.claude/settings.json
SETTINGS_TTL = 10             # seconds the merged hook config is cached
STOP_BLOCK_CAP = 8            # consecutive Stop-hook continuations before ligand lets the turn end
PERMISSION_MODE = {"bypass": "bypassPermissions", "default": "default"}


# ---- tool names and inputs ----------------------------------------------------------------------
CC_NAMES = {"bash": "Bash", "read_file": "Read", "write_file": "Write", "edit_file": "Edit", "web_fetch": "WebFetch"}


def cc_name(name: str) -> str:
    return CC_NAMES.get(name, name)


def _abs(path, cwd, home):
    p = str(path or "")
    if p == "~" or p.startswith("~/"):
        p = home + p[1:]
    return os.path.normpath(os.path.join(cwd, p))


def _cd(session: dict) -> str:
    """What a hook sees before a command that runs in another folder than the session's. A guard reads the command's text: were the
    `cd` of an earlier call missing there, `cd <somewhere private>` and then `cat <a name>` would both look harmless."""
    return f"cd {shlex.quote(session['cwd'])} && " if session.get("cwd") else ""


def folder_of(session: dict) -> str:
    """Where the session's next call starts."""
    return session.get("cwd") or session["placement"]["path"]


def _to_cc(name: str, args: dict, cwd: str, home: str, cd: str = "") -> tuple[str, dict]:
    """ligand tool call -> (Claude Code tool_name, tool_input). Unknown tools keep their ligand name and args."""
    a = args or {}
    if name == "bash":
        d = {"command": cd + str(a.get("command", ""))}
        if a.get("timeout") is not None:
            try:
                d["timeout"] = int(float(a["timeout"]) * 1000)   # ligand: seconds; Claude Code: ms
            except (TypeError, ValueError):
                pass
        if a.get("background"):   # a background job (jobs.py) is a Bash call with Claude Code's flag
            d["run_in_background"] = True
        return "Bash", d
    if name == "read_file":
        d = {"file_path": _abs(a.get("path"), cwd, home)}
        d.update({k: a[k] for k in ("offset", "limit") if k in a})
        return "Read", d
    if name == "write_file":
        return "Write", {"file_path": _abs(a.get("path"), cwd, home), "content": a.get("content", "")}
    if name == "edit_file":
        return "Edit", {"file_path": _abs(a.get("path"), cwd, home), "old_string": a.get("old", ""),
                        "new_string": a.get("new", ""), "replace_all": bool(a.get("replace_all", False))}
    if name == "view_image":   # (no Claude Code tool: its own name, but a path that says where)
        return name, {**a, "path": _abs(a.get("path"), cwd, home)}
    if name == "web_fetch":
        return "WebFetch", {"url": a.get("url", ""), "prompt": ""}
    return name, dict(a)


def _from_cc(name: str, inp: dict, cd: str = "") -> dict:
    """A PreToolUse hook's updatedInput (Claude Code shape) -> ligand args. It replaces the whole input."""
    if name == "bash":
        d = {"command": str(inp.get("command", "")).removeprefix(cd)}
        if isinstance(inp.get("timeout"), (int, float)):
            d["timeout"] = inp["timeout"] / 1000
        if inp.get("run_in_background"):
            d["background"] = True
        return d
    if name == "read_file":
        return {"path": inp.get("file_path", ""), **{k: inp[k] for k in ("offset", "limit") if k in inp}}
    if name == "write_file":
        return {"path": inp.get("file_path", ""), "content": inp.get("content", "")}
    if name == "edit_file":
        return {"path": inp.get("file_path", ""), "old": inp.get("old_string", ""), "new": inp.get("new_string", ""),
                "replace_all": bool(inp.get("replace_all", False))}
    if name == "web_fetch":
        return {"url": inp.get("url", "")}
    return dict(inp)


def _tool_response(cc_name: str, tool_input: dict, res: T.ToolResult):
    """Approximate Claude Code's tool_response shapes for PostToolUse."""
    if cc_name == "Bash":
        return {"stdout": res.text, "stderr": "", "interrupted": False, "isImage": False}
    if cc_name == "Read":
        return {"type": "text", "file": {"filePath": tool_input["file_path"], "content": res.text}}
    if cc_name == "Write":
        return {"type": "create", "filePath": tool_input["file_path"], "content": tool_input.get("content", "")}
    if cc_name == "Edit":
        return {"filePath": tool_input["file_path"], "oldString": tool_input.get("old_string", ""),
                "newString": tool_input.get("new_string", ""), "replaceAll": tool_input.get("replace_all", False)}
    return {"ok": res.ok, "summary": res.summary, "text": res.text}


def matches(matcher, value: str) -> bool:
    """Claude Code matcher rules: ""/"*"/absent = all; only [letters digits _ - space , |] = exact names separated
    by | or ,; anything else = an unanchored regular expression."""
    if matcher is None or matcher in ("", "*"):
        return True
    m = str(matcher)
    if re.fullmatch(r"[\w\s,|-]+", m):
        return value in {p.strip() for p in re.split(r"[|,]", m)}
    try:
        return re.search(m, value) is not None
    except re.error:
        return False


# ---- one event's combined outcome ---------------------------------------------------------------
@dataclass
class Outcome:
    blocked: bool = False            # PreToolUse deny / UserPromptSubmit block / Stop "keep going"
    reason: str = ""
    context: list = field(default_factory=list)    # strings for the model (additionalContext / plain stdout)
    feedback: list = field(default_factory=list)   # PostToolUse exit-2 stderr / decision:block reasons, for the model
    notices: list = field(default_factory=list)    # strings for the session log (failures, systemMessage)
    updated_input: dict | None = None
    stop: bool = False               # continue:false
    stop_reason: str = ""
    ran: int = 0


def _label(event: str, target: str | None) -> str:
    return f"{event}:{target}" if target and event in ("PreToolUse", "PostToolUse") else event


def _short(cmd: str) -> str:
    return cmd if len(cmd) <= 160 else cmd[:157] + "..."


def _cap(s: str) -> str:
    return s if len(s) <= CONTEXT_MAX else s[:CONTEXT_MAX] + f"\n[... {len(s) - CONTEXT_MAX} more chars]"


def parse_stdout(stdout: str):
    """(json_object | None, plain_text | None, parse_error | None) per Claude Code's 'one JSON object' rule."""
    s = stdout.strip()
    if not s:
        return None, None, None
    if not (s.startswith("{") and s.endswith("}")):
        return None, stdout, None
    try:
        obj = json.loads(s)
    except ValueError as e:
        return None, None, f"invalid JSON output: {e}"
    if not isinstance(obj, dict):
        return None, None, "JSON output is not an object"
    return obj, None, None


class Hooks:
    def __init__(self, executor, config: dict | None = None, claude_settings: bool | str = True,
                 claude_settings_events=SETTINGS_EVENTS, ro_paths=()):
        """executor: the Runner's executor (worker). config: ligand's own {"PreToolUse": [...], ...} (all events).
        claude_settings: True = the session user's ~/.claude/settings.json, a path = that file, False = off.
        claude_settings_events: which events are imported from that file (default the tool events only, so e.g. a
        SessionStart hook that feeds Claude Code sessions news doesn't leak into ligand sessions)."""
        self.settings_events = set(SETTINGS_EVENTS if claude_settings_events is None else claude_settings_events)
        self.executor = executor
        self.config = config or {}
        self.claude_settings = "~/.claude/settings.json" if claude_settings is True else (claude_settings or None)
        self._cache: tuple[float, dict] | None = None
        self._lock = threading.Lock()
        self.stop_blocks: dict[str, int] = {}   # session -> consecutive Stop continuations
        self.ro_paths = ro_paths                 # config sandbox_ro_paths, for sandbox specs
        self.cache_root: str | None = None       # sessions' cache root for sandbox specs (None = loop.SPILL_DIR)

    # ---- config ----
    def load(self) -> dict:
        """{"home": ..., "groups": {event: [group, ...]}, "error": str|None}; ligand's config first, then the user's."""
        with self._lock:
            if self._cache and time.monotonic() - self._cache[0] < SETTINGS_TTL:
                return self._cache[1]
        info = {"home": os.path.expanduser("~"), "hooks": {}, "disableAllHooks": False, "error": None}
        try:
            r = self.executor("hook_settings", {"path": self.claude_settings}, T.Ctx(cwd="/", timeout=15))
            if r.ok:
                info.update(json.loads(r.text))
            else:
                info["error"] = r.summary or "hook settings unavailable"
        except Exception as e:  # noqa: BLE001 - no settings = only ligand's own hooks
            info["error"] = f"{type(e).__name__}"
        groups: dict = {ev: [] for ev in EVENTS}
        user = {} if info.get("disableAllHooks") else (info.get("hooks") or {})
        for src, events in ((self.config, EVENTS), (user, [e for e in EVENTS if e in self.settings_events])):
            for ev in events:
                for g in (src.get(ev) or []) if isinstance(src, dict) else []:
                    if isinstance(g, dict) and isinstance(g.get("hooks"), list):
                        groups[ev].append(g)
        out = {"home": info.get("home") or "~", "groups": groups, "error": info.get("error")}
        with self._lock:
            self._cache = (time.monotonic(), out)
        return out

    def handlers(self, event: str, target: str | None) -> list[dict]:
        seen, out = set(), []
        for g in self.load()["groups"].get(event, []):
            if event in MATCHED and not matches(g.get("matcher"), target or ""):
                continue
            for h in g["hooks"]:
                if not isinstance(h, dict) or h.get("type", "command") != "command" or not h.get("command"):
                    continue   # http / prompt / agent / mcp_tool hooks aren't supported
                key = (h["command"], json.dumps(h.get("args")))
                if key not in seen:   # identical handlers run once, as in Claude Code
                    seen.add(key)
                    out.append(h)
        return out

    def home(self) -> str:
        return self.load()["home"]

    # ---- running ----
    def _common(self, session: dict, event: str) -> dict:
        return {"session_id": session["id"], "transcript_path": "", "cwd": folder_of(session),
                "permission_mode": PERMISSION_MODE.get(session.get("mode"), "default"), "hook_event_name": event}

    def _run_one(self, h: dict, payload: dict, cwd: str, event: str, cancelled, sandbox: dict | None = None) -> dict:
        t = h.get("timeout")
        timeout = float(t) if isinstance(t, (int, float)) and t > 0 else EVENT_TIMEOUT.get(event, DEFAULT_TIMEOUT)
        args = None
        if isinstance(h.get("args"), list):   # exec form: placeholders are substituted, no shell
            args = [str(a).replace("${CLAUDE_PROJECT_DIR}", cwd) for a in h["args"]]
        cmd = h["command"] if args is None else h["command"].replace("${CLAUDE_PROJECT_DIR}", cwd)
        try:
            r = self.executor("run_hook", {"command": cmd, "stdin": json.dumps(payload, ensure_ascii=False),
                                           "args": args, "env": {"CLAUDE_PROJECT_DIR": cwd},
                                           **({"guard": event == "PreToolUse"} if sandbox else {})},
                              T.Ctx(cwd=cwd, timeout=timeout, cancelled=cancelled, sandbox=sandbox,
                                    session=payload["session_id"]))
            if not r.ok and not r.text.startswith("{"):
                return {"code": None, "stdout": "", "stderr": "", "error": r.text}
            return json.loads(r.text)
        except Exception as e:  # noqa: BLE001 - a broken hook never breaks the session
            return {"code": None, "stdout": "", "stderr": "", "error": f"{type(e).__name__}: {e}"}

    def run(self, session: dict, event: str, payload: dict, target: str | None = None,
            cancelled=lambda: False) -> Outcome:
        out = Outcome()
        hs = self.handlers(event, target)
        if not hs:
            return out
        if (session.get("placement") or {}).get("workspace") == "vm":
            # a VM job: tin's hook scripts aren't on the VM, and running them on tin unsandboxed would be worse. None run
            # (documented in docs/wire.md, VM jobs). Mica 12-30
            return out
        payload = {**self._common(session, event), **payload}
        cwd = session["placement"]["path"]
        from . import sandbox as SB
        sandbox = SB.spec(session, self.cache_root, self.ro_paths)   # a sandboxed session's hooks run in its sandbox too
        results: list = [None] * len(hs)

        def go(i):
            results[i] = self._run_one(hs[i], payload, cwd, event, cancelled, sandbox)
        threads = [threading.Thread(target=go, args=(i,), daemon=True) for i in range(len(hs))]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        label = _label(event, target)
        decisions = []
        for h, r in zip(hs, results):
            out.ran += 1
            self._apply(out, event, label, h["command"], r or {}, decisions,
                        strict=bool(sandbox) and event == "PreToolUse" and not cancelled())
        if event == "PreToolUse" and not out.blocked:
            # precedence deny > defer > ask > allow; ligand has no approval prompt for hooks, so ask/defer deny
            for want in ("deny", "defer", "ask"):
                hit = [x for x in decisions if x[0] == want]
                if hit:
                    out.blocked = True
                    why = hit[0][1] or "no reason given"
                    out.reason = (f"{label} hook denied this tool call: {why}" if want == "deny" else
                                  f"{label} hook returned permissionDecision {want!r} ({why}); ligand has no "
                                  "approval prompt for hooks, so the call was denied")
                    break
        return out

    def _apply(self, out: Outcome, event: str, label: str, cmd: str, r: dict, decisions: list,
               strict: bool = False):
        code, stdout, stderr = r.get("code"), r.get("stdout") or "", (r.get("stderr") or "").strip()
        unseen = "; ".join(r.get("unseen") or [])
        obj, plain, perr = parse_stdout(stdout)
        if strict and (code is None or (code not in (0, 2) and obj is None)):
            why = "; ".join(x for x in (unseen, stderr, r.get("error") or (f"exit {code}" if code is not None else "")) if x)
            if not out.blocked:
                out.blocked = True
                out.reason = (f"{label} hook error: [{_short(cmd)}]: {why} (in a sandboxed session a hook that fails "
                              "denies the call)")
            return
        if code is None:
            why = r.get("error") or "failed"
            out.notices.append(f"{label} hook failed: [{_short(cmd)}]: {why}" + (f"\n{stderr}" if stderr else ""))
            return
        if code == 2:
            reason = stderr
            if obj:
                hso = obj.get("hookSpecificOutput") if isinstance(obj.get("hookSpecificOutput"), dict) else {}
                reason = hso.get("permissionDecisionReason") or obj.get("reason") or stderr
                self._common_fields(out, label, obj)
            reason = "; ".join(x for x in (unseen, reason) if x)
            msg = f"{label} hook error: [{_short(cmd)}]" + (f": {reason}" if reason else "")
            if event == "PreToolUse":
                if not out.blocked:
                    out.blocked, out.reason = True, msg
            elif event == "PostToolUse":
                out.feedback.append(msg)
            elif event == "UserPromptSubmit":
                if not out.blocked:
                    out.blocked, out.reason = True, reason or "blocked by a UserPromptSubmit hook"
            elif event == "Stop":
                out.blocked = True
                out.feedback.append(reason or "a Stop hook asked you to continue")
            else:   # SessionStart: can't block; the user sees stderr
                out.notices.append(f"{label} hook failed: [{_short(cmd)}]: {stderr}")
            return
        if perr:
            out.notices.append(f"{label} hook failed: [{_short(cmd)}]: {perr}")
            return
        if obj is None:
            if code != 0:
                out.notices.append(f"{label} hook failed: [{_short(cmd)}]: exit {code}" + (f"\n{stderr}" if stderr else ""))
            elif plain and event in ("UserPromptSubmit", "SessionStart"):
                out.context.append(_cap(plain.strip()))
            return
        # one JSON object (exit 0, or another non-2 code: the fields alone decide)
        self._common_fields(out, label, obj)
        hso = obj.get("hookSpecificOutput") if isinstance(obj.get("hookSpecificOutput"), dict) else {}
        if isinstance(hso.get("additionalContext"), str) and hso["additionalContext"].strip():
            out.context.append(_cap(hso["additionalContext"].strip()))
        if event == "PreToolUse":
            dec = hso.get("permissionDecision")
            why = hso.get("permissionDecisionReason") or ""
            if dec is None and obj.get("decision") in ("approve", "block"):   # deprecated top-level form
                dec, why = {"approve": "allow", "block": "deny"}[obj["decision"]], obj.get("reason") or ""
            if dec in ("allow", "deny", "ask", "defer"):
                decisions.append((dec, why))
            if isinstance(hso.get("updatedInput"), dict):
                out.updated_input = hso["updatedInput"]
        elif obj.get("decision") == "block":
            why = obj.get("reason") or ""
            if event == "PostToolUse":
                out.feedback.append(f"{label} hook feedback: {why or 'blocked'}")
            elif event == "UserPromptSubmit":
                if not out.blocked:
                    out.blocked, out.reason = True, why or "blocked by a UserPromptSubmit hook"
            elif event == "Stop":
                out.blocked = True
                out.feedback.append(why or "a Stop hook asked you to continue")

    @staticmethod
    def _common_fields(out: Outcome, label: str, obj: dict):
        if isinstance(obj.get("systemMessage"), str) and obj["systemMessage"].strip():
            out.notices.append(f"{label} hook: {obj['systemMessage'].strip()}")
        if obj.get("continue") is False:
            out.stop = True
            out.stop_reason = obj.get("stopReason") or f"{label} hook stopped the turn"

    # ---- event helpers used by the loop ----
    def pre_tool(self, session, name, args, call_id, cancelled=lambda: False) -> tuple[Outcome, dict | None]:
        """-> (outcome, new ligand args if a hook returned updatedInput)."""
        cc, inp = _to_cc(name, args, folder_of(session), self.home(), _cd(session))
        if not self.handlers("PreToolUse", cc):
            return Outcome(), None
        o = self.run(session, "PreToolUse", {"tool_name": cc, "tool_input": inp, "tool_use_id": call_id}, cc,
                     cancelled)
        return o, (_from_cc(name, o.updated_input, _cd(session)) if o.updated_input is not None and not o.blocked else None)

    def post_tool(self, session, name, args, call_id, res: T.ToolResult, duration_ms: int,
                  cancelled=lambda: False) -> Outcome:
        cc, inp = _to_cc(name, args, folder_of(session), self.home(), _cd(session))
        if not self.handlers("PostToolUse", cc):
            return Outcome()
        return self.run(session, "PostToolUse", {"tool_name": cc, "tool_input": inp,
                                                 "tool_response": _tool_response(cc, inp, res),
                                                 "tool_use_id": call_id, "duration_ms": duration_ms}, cc, cancelled)


def reminder(label: str, text: str) -> str:
    """How hook context reaches the model (Claude Code wraps it in a system reminder too)."""
    text = text.replace("<system-reminder>", "&lt;system-reminder>").replace("</system-reminder>", "&lt;/system-reminder>")
    return f"<system-reminder>\n{label} hook additional context: {text}\n</system-reminder>"
