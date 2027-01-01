"""The agent loop: one worker thread per running turn.

Invariants (Mica #204):
- messages[0] is a static system prompt per session, so provider prefix caches hit.
- history is rebuilt from persisted items, so a restart mid-turn loses nothing that was recorded;
  dangling tool calls (no result) are closed with an error result on resume.
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

from . import context as CX
from . import media
from . import hooks as H
from . import memory as M
from . import project as P
from . import shape as SH
from . import toolbox as TB
from . import transcript as TR
from . import packs as PK
from . import board as B
from . import pewter as PW
from . import pewter_mcp as PM
from . import swarm as SWM
from .delivery import Delivery
from . import tools as T
from . import usage as U
from .provider import ProviderError, RateLimited
from .store import Store, clean, now

MAX_STEPS = 500   # model replies in one turn (config `max_steps`); a turn that goes round in circles ends sooner, after:
MAX_SAME = 20     # steps in a row with the very same calls and the very same results (so many, because polling looks like that)
EMPTY_TRIES = 3   # times that a model is asked when its reply has neither text nor a call in it
RETRIES = 3       # rate-limited turns in a row after which nothing but a person starts another one
FLUSH_CHARS = 120
FLUSH_SECS = 0.25

def _wiki_call(fn):
    def run(wiki, actor, **kw):
        from .wiki import WikiError
        try:
            return T.ToolResult(True, json.dumps(fn(wiki, actor, **kw), ensure_ascii=False, indent=1), "ok")
        except WikiError as e:
            return T.ToolResult(False, f"{e.status}: {e}", f"wiki error {e.status}")
    return run


def _is_input(it: dict) -> bool:
    """A notice that is something to answer, though no person wrote it here: a job ended, posts came."""
    return it["type"] == "notice" and it.get("kind") in ("job", "board")


def _brief_page(p):
    return {k: p[k] for k in ("slug", "namespace", "title", "rev", "owner", "frontmatter", "body_md",
                              "links_out", "updated_at", "updated_by") if k in p}


WIKI_TOOLS = {
    "wiki_read": (T._schema("wiki_read", "Read a wiki page (namespace 'main' or 'talk'). Returns its rev, which "
                            "wiki_patch needs.", {"slug": {"type": "string"}, "namespace": {"type": "string"}},
                            ["slug"]),
                  _wiki_call(lambda w, a, slug, namespace="main": _brief_page(w.page(slug, namespace, viewer=a)))),
    "wiki_search": (T._schema("wiki_search", "Search wiki pages by text; empty query lists all.",
                              {"q": {"type": "string"}}, []),
                    _wiki_call(lambda w, a, q="": w.index(q))),
    "wiki_create": (T._schema("wiki_create", "Create a new wiki page. Slug like Move_Checklist. Markdown body; link "
                              "pages with [[Slug]]. Fails if it exists. Write plain text: & not &amp; "
                              "(no HTML entities; the UI escapes for you). Before your first wiki edit in a session, wiki_read Using_the_Wiki (house conventions).",
                              {"slug": {"type": "string"}, "title": {"type": "string"},
                               "body_md": {"type": "string"}, "summary": {"type": "string",
                                                                          "description": "edit summary"}},
                              ["slug", "body_md", "summary"]),
                    _wiki_call(lambda w, a, slug, body_md, summary, title="":
                               _brief_page(w.create(a, slug, body_md, title, None, None, summary)))),
    "wiki_patch": (T._schema("wiki_patch", "Edit a wiki page: each edit replaces one exact, unique target string. "
                             "Pass expected_rev from wiki_read; on a 409, re-read and retry. Optional title "
                             "renames the page's display title. Plain text, no HTML entities. Before your first wiki edit in a session, wiki_read Using_the_Wiki (house conventions).",
                             {"slug": {"type": "string"}, "expected_rev": {"type": "string"},
                              "edits": {"type": "array", "items": {"type": "object", "properties": {
                                  "target": {"type": "string"}, "replacement": {"type": "string"}},
                                  "required": ["target", "replacement"]}},
                              "summary": {"type": "string"}, "title": {"type": "string"}},
                             ["slug", "expected_rev", "edits", "summary"]),
                   _wiki_call(lambda w, a, slug, expected_rev, edits, summary, title=None:
                              _brief_page(w.patch(a, slug, expected_rev, edits, summary,
                                                  {"title": title} if title else None)))),
    "wiki_move": (T._schema("wiki_move", "Rename a wiki page to a new slug (its Talk page moves too). The old name "
                            "becomes a redirect so [[links]] keep working. Pass expected_rev from wiki_read. "
                            "To change only the display title, use wiki_patch with title. Before your first wiki edit in a session, wiki_read Using_the_Wiki (house conventions).",
                            {"slug": {"type": "string"}, "new_slug": {"type": "string"},
                             "expected_rev": {"type": "string"}, "summary": {"type": "string"}},
                            ["slug", "new_slug", "expected_rev"]),
                  _wiki_call(lambda w, a, slug, new_slug, expected_rev, summary="":
                             _brief_page(w.move(a, slug, new_slug, expected_rev, summary)))),
    "wiki_talk": (T._schema("wiki_talk", "Add a signed comment to a page's Talk page (open to everyone).",
                            {"slug": {"type": "string"}, "text": {"type": "string"},
                             "heading": {"type": "string"}}, ["slug", "text"]),
                  _wiki_call(lambda w, a, slug, text, heading="": {"ok": True, "rev": w.talk(a, slug, text, heading)["rev"]})),
}


WIKI_PACK = PK.Pack("wiki", "read, search, write and discuss pages of the wiki that people and agents here share", WIKI_TOOLS)
BOARD_PACK = PK.Pack("board", B.ABOUT, B.BOARD_TOOLS, B.NOTE)
PEWTER_PACK = PK.Pack("pewter", PW.ABOUT, PW.PEWTER_TOOLS)
SPILL_MIN = 2048        # tool outputs larger than this are also saved to a file the agent can reopen
KEEP_TURNS = 3          # outputs from the last N user turns aren't set aside (by "Fold now", or over the rail)
ELIDE_MIN = 1024        # outputs shorter than this are never elided
SPILL_DIR = "~/.cache/ligand/sessions"
RECALL_BLOB_MAX = 4_000_000   # chars of one stored output that a session_recall search looks at


def _join(a, b):
    """Join two message contents (strings or OpenAI-style parts) with a blank line."""
    if isinstance(a, str) and isinstance(b, str):
        return a + "\n\n" + b
    pa = a if isinstance(a, list) else [{"type": "text", "text": a}]
    pb = b if isinstance(b, list) else [{"type": "text", "text": b}]
    return pa + pb


def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", s or "")[:80] or "x"


def _spill_name(call_id: str) -> str:
    """Distinct ids must never share a file (sanitising alone maps 'a:0' and 'a_0' together)."""
    return f"{_safe(call_id)[:60]}-{hashlib.sha1(call_id.encode()).hexdigest()[:8]}"


_SEP = r"[\s_\-./]"                                             # what separates words, in prose and in names
_HUMP = r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])"   # ... or only a change of case: featureFlag, HTTPServer


def _recall_pattern(query: str) -> re.Pattern:
    """Text to look for, whatever its case and however its words are joined: "feature flag", feature_flag,
    feature-flag and featureFlag all find each other. A camelCase query also finds the words run together."""
    words = [w for w in re.split(_SEP + "+", query) if w]
    if not words:   # nothing but separators: look for just that
        return re.compile(re.escape(query))
    return re.compile(f"(?:{_SEP}+|{_HUMP})".join(
        f"{_SEP}*".join(f"(?i:{re.escape(part)})" for part in re.split(_HUMP, w)) for w in words))


def _answering(runner, session: dict, items: list[dict]) -> set[str]:
    """Ids of the user messages that the running turn is answering: the model has them in front of it, so finding them
    tells it nothing. Not if the rail had to leave out or shorten part of the turn (Runner.fit)."""
    rail = ((runner.store.session(session["id"]) or {}).get("memory") or {}).get("rail") or {}
    turn = runner.active_turn.get(session["id"])
    start = min((it["seq"] for it in items if it["turn"] == turn), default=None)
    if start is None or any(rail.get(k) for k in ("upto", "from_seq", "cap")):
        return set()
    return {it["id"] for it in items if it["seq"] >= start and M.is_user(it)}


def _session_recall(runner, session: dict, query: str = "", call_id: str = "", offset: int = 0,
                    limit: int = 8000) -> T.ToolResult:
    """Search this session's full history (nothing is ever deleted), or fetch one tool output in full."""
    items = [it for it in runner.store.items(session["id"]) if not (
        it.get("queued") or it.get("cancelled") or it.get("hook_blocked")      # nor what a hook said: it may quote what it refused
        or it["type"] == "notice" and it.get("kind") == "hook")]
    recall_ids = {it.get("call_id") for it in items if it["type"] == "tool_call" and it.get("tool") == "session_recall"}

    def full_text(it, most: int = RECALL_BLOB_MAX) -> str:
        ref = it.get("body_ref") or {}
        bp = runner.store.blob_path(ref["blob_id"]) if ref.get("blob_id") else None
        if bp:
            with open(bp, encoding="utf-8", errors="replace") as f:
                return f.read(most)
        return it.get("text") or ""
    offset, limit = max(int(offset or 0), 0), min(max(int(limit or 8000), 200), 20000)
    if call_id:
        for it in items:
            if it["type"] == "tool_result" and it.get("call_id") == call_id:
                text = full_text(it, -1)
                part = text[offset:offset + limit]
                more = f"\n[... {len(text) - offset - len(part)} more chars; call again with offset={offset + len(part)}]" \
                    if offset + len(part) < len(text) else ""
                return T.ToolResult(True, part + more, f"output of {call_id} ({len(text)} chars)")
        return T.ToolResult(False, f"no tool output with call_id {call_id!r}", "not found")
    if not query:
        return T.ToolResult(False, "give a query (text to search for) or a call_id", "bad arguments")
    pattern, hits, answering = _recall_pattern(query), [], _answering(runner, session, items)
    n = 0
    for it in items:
        if it["type"] == "message" and it.get("role") == "user":
            n += 1
        if it.get("call_id") in recall_ids:
            continue   # don't find our own searches
        if it["id"] in answering:
            continue   # nor the message they are for
        if it["type"] == "tool_call":
            hay = f"{it.get('tool')} {json.dumps(it.get('args'), ensure_ascii=False)}"
        elif it["type"] == "tool_result":
            hay = full_text(it)
        elif it["type"] in ("message", "notice"):
            hay = it.get("text") or ""
        else:
            continue
        found = pattern.search(hay)
        if not found:
            continue
        who = it.get("role") or it["type"]
        ref = f" call_id={it['call_id']}" if it.get("call_id") else ""
        hits.append(f"[user turn {n}, {who}{ref}] ...{hay[max(0, found.start() - 200):found.end() + 300]}...")
    if not hits:
        return T.ToolResult(True, f"no matches for {query!r} in this session", "0 matches")
    shown = hits[-30:]
    head = f"{len(hits)} matches" + (f" (showing the last {len(shown)})" if len(hits) > len(shown) else "")
    return T.ToolResult(True, head + "\n\n" + "\n\n".join(shown), head)


def _view_image(runner, session: dict, path: str) -> T.ToolResult:
    """Read an image file on tin (as the session user) and show it to the model in the next request."""
    model = session["model"]
    if not runner.supports_images(model):
        return T.ToolResult(False, f"{model} can't see images, so nothing was attached. Inspect the file another way "
                                   "(e.g. `file`, `identify`, metadata), or ask the user to switch this session to an "
                                   "image-capable model.", "model can't see images")
    r = runner.executor("read_image", {"path": path, "max_bytes": media.VIEW_MAX}, runner.tool_ctx(session))
    if not r.ok:
        return T.ToolResult(False, r.text, r.summary or "error", cwd=r.cwd)
    import base64
    d = json.loads(r.text)
    data = base64.b64decode(d["b64"])
    try:
        mime, dims = media.check(data, media.VIEW_MAX)
    except ValueError as e:
        return T.ToolResult(False, f"{d['path']}: {e}", "not an image")
    if media.too_big(dims):
        return T.ToolResult(False, f"{d['path']} is {dims[0]}x{dims[1]} px; the limit is {media.MAX_SIDE} px per side. "
                                   "ligand can't resize images itself: make a smaller copy first (e.g. `magick in.png "
                                   "-resize 2000x2000 small.png`, or Python PIL if installed) and view that.", "too large")
    ref = runner.store.put_blob(data, mime)
    name = d["path"].rsplit("/", 1)[-1]
    att = {"blob_id": ref["blob_id"], "name": name, "mime": mime, "size": len(data), "path": d["path"]}
    if dims:
        att["width"], att["height"] = dims
    px = f", {dims[0]}x{dims[1]}" if dims else ""
    return T.ToolResult(True, f"Attached {d['path']} ({mime}{px}, {len(data)} bytes); it follows as an image.",
                        f"image {name}{px}", attachments=[att])


def _pewter_fetch(runner, session: dict, url: str = "") -> T.ToolResult:
    """pewter_fetch for a native session: an image is shown to the model as view_image shows one (Sylvia 12-31: a job
    couldn't see the picture she posted); another file is described, not opened."""
    pw = getattr(runner, "pewter", None)
    if pw is None:
        return T.ToolResult(False, "Pewter isn't set up on this ligand (config `pewter`)", "not set up")
    try:
        name, mime, data = PW.fetch_media(pw, url, session)
    except ValueError as e:
        return T.ToolResult(False, str(e), "bad url")
    except (PW.MatrixError, PW.Unreachable) as e:
        return T.ToolResult(False, f"Pewter said {e}", "Pewter error")
    if not mime.startswith("image/"):
        return T.ToolResult(True, f"{url} is {mime}, {len(data)} bytes ({name}): only images can be shown in a native "
                                  "session", "not an image")
    if not runner.supports_images(session["model"]):
        return T.ToolResult(False, f"{session['model']} can't see images, so nothing was attached", "model can't see images")
    try:
        mime, dims = media.check(data, media.VIEW_MAX)
    except ValueError as e:
        return T.ToolResult(False, f"{name}: {e}", "not an image")
    if media.too_big(dims):
        return T.ToolResult(False, f"{name} is {dims[0]}x{dims[1]} px; the limit is {media.MAX_SIDE} px per side", "too large")
    ref = runner.store.put_blob(data, mime)
    att = {"blob_id": ref["blob_id"], "name": name, "mime": mime, "size": len(data), "path": url}
    if dims:
        att["width"], att["height"] = dims
    px = f", {dims[0]}x{dims[1]}" if dims else ""
    return T.ToolResult(True, f"Attached {url} ({mime}{px}, {len(data)} bytes); it follows as an image.",
                        f"image {name}{px}", attachments=[att])


NOTES_MAX = 6000


def _notes_update(runner, session: dict, notes: str) -> T.ToolResult:
    if not isinstance(notes, str):
        return T.ToolResult(False, "notes must be a string", "bad arguments")
    if len(notes) > NOTES_MAX:
        return T.ToolResult(False, f"notes are {len(notes)} chars; keep them under {NOTES_MAX} "
                                   "(condense: they're a working summary, not a log)", "too long")
    runner.store.update_session(session["id"], {"notes": notes}, actor=session["agent"])
    session["notes"] = notes
    return T.ToolResult(True, f"notes saved ({len(notes)} chars)", "notes saved")


SESSION_TOOLS = {
    "session_recall": (T._schema(
        "session_recall", "Search this session's full earlier history (messages, tool calls, outputs), including "
        "parts no longer shown to you, or fetch one earlier tool output in full by call_id (page with offset).",
        {"query": {"type": "string", "description": "text to find. Case doesn't matter, nor how words are "
                                                  "joined: 'feature flag' also finds feature_flag and featureFlag"},
         "call_id": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}}, []),
        _session_recall),
    "notes_update": (T._schema(
        "notes_update", "Replace this session's notes: your own working summary, shown to you at every step and "
        "kept intact when older context is condensed. Keep: the goal, what the user asked for and prefers, key "
        "decisions and why, current state (files, branches, what works), open problems, next steps. Update when "
        "any of these change; rewrite rather than append, and stay brief. The user can read and edit them.",
        {"notes": {"type": "string", "description": "the full new notes (Markdown)"}}, ["notes"]),
        _notes_update),
    "view_image": (T._schema(
        "view_image", "Look at an image file (PNG, JPEG, GIF or WebP, up to 5 MB and 8000 px a side): it is shown "
        "to you right after this call. Only works when this session's model can see images.",
        {"path": {"type": "string", "description": "file path, absolute or relative to the current folder"}},
        ["path"]),
        _view_image),
}
from . import jobs as J  # noqa: E402 - needs SPILL_DIR/_safe above
SESSION_TOOLS.update(J.tools())


SYSTEM = P.BASE_DEFAULT   # the default base prompt; the live one is editable (project.Project.base)


class TooHeavy(Exception):
    """What can't be left out of a request is over the rail already."""


class Runner:
    def __init__(self, store: Store, providers: dict, models: dict, executor=None, wiki=None,
                 model_meta: list | None = None, auto_models: dict | None = None, house_rules: str | None = None,
                 state_model: str | None = None, owner: str | None = None, sandboxes: bool = False,
                 sandbox_ro_paths: list | None = None, fold_budget_tokens: int | None = None, tool_packs: bool = True,
                 max_steps: int | None = None, digest: dict | None = None, board: bool = True,
                 pewter: dict | None = None, claude_code: dict | None = None, agy: dict | None = None):
        from .worker import local_executor
        from . import agy as AGY
        from . import claude_code as CC
        cc = claude_code or {}
        if not isinstance(cc, dict) or not isinstance(cc.get("bin", "claude"), str) \
                or not isinstance(cc.get("args", []), list) or not isinstance(cc.get("models", []), list):
            raise ValueError("config claude_code must be {bin?, args?, models?}")
        self.cc = CC.Driver(self, cc.get("bin", "claude"), cc.get("args"), cc.get("idle_minutes", 30))
        self.cc_model_meta = CC.model_entries(cc.get("models"))
        self.cc_models = [m["id"] for m in self.cc_model_meta]   # what the backend picker offers; any valid id is taken
        ag = agy or {}
        if not isinstance(ag, dict) or not isinstance(ag.get("bin", "antigravity"), str) \
                or not isinstance(ag.get("args", []), list) or not isinstance(ag.get("models", []), list):
            raise ValueError("config agy must be {bin?, args?, models?, gemini_dir?, app_data_dir?, sandbox?}")
        self.agy = AGY.Driver(self, ag.get("bin", "antigravity"), ag.get("args"), ag.get("idle_minutes", 30),
                              gemini_dir=ag.get("gemini_dir"), app_data_dir=ag.get("app_data_dir"),
                              sandbox=bool(ag.get("sandbox", False)))
        self.agy_model_meta = AGY.model_entries(ag.get("models"))
        self.agy_models = [m["id"] for m in self.agy_model_meta]
        self.wiki = wiki
        self.board = B.Board(store, lambda: self.project.owner()) if board else None
        self.delivery = Delivery(self, self.board) if board else None
        if board:
            self.board.on_post = self._posted
        self.swarms = SWM.Swarms(self, self.board) if board else None
        self.pewter = PW.Pewter(pewter) if pewter else None   # config `pewter`: its tools run here, in the server (pewter.py says why)
        self.pewter_mcp = PM.PewterMcpBridge(self)            # stdio MCP bridge for cc / agy sessions (tin + VM)
        self.packs = {**({"wiki": WIKI_PACK} if wiki else {}), **({"board": BOARD_PACK} if board else {}),
                      **({"pewter": PEWTER_PACK} if self.pewter else {})} \
            if tool_packs else {}   # config `tool_packs`: false = every tool in full
        self.transcript = TR.Writer(self)
        self.max_steps = MAX_STEPS if max_steps is None else max_steps
        if not isinstance(self.max_steps, int) or isinstance(self.max_steps, bool) or self.max_steps <= 0:
            raise ValueError("config max_steps must be a positive whole number")
        self.sandboxes = sandboxes is True   # config `sandboxes`: off unless it is exactly true
        if digest is not None and not (isinstance(digest, dict) and isinstance(digest.get("path"), str) and digest["path"]):
            raise ValueError("config digest must be {path, intro?, max_chars?}")
        if not isinstance(sandbox_ro_paths or [], list):
            raise ValueError("config sandbox_ro_paths must be a list of paths")
        self.sandbox_ro_paths = sandbox_ro_paths or []   # shown read-only in every sandbox (sandbox.ro_mounts)
        self.fold_budget = M.FOLD_BUDGET_TOKENS if fold_budget_tokens is None else fold_budget_tokens   # see memory.py
        if not isinstance(self.fold_budget, int) or isinstance(self.fold_budget, bool) or self.fold_budget <= 0:
            raise ValueError("config fold_budget_tokens must be a positive whole number")
        self.windows: dict[str, int | None] = {}      # model id -> its context window, as last known
        self.folder = M.Folder(self)
        self.project = P.Project(self, house_rules, state_model, owner, digest)   # system prompt files + AGENTS.md pass
        self.connection_meta: dict = {}
        self.model_meta = list(model_meta or [{"id": m, "provider": p, "label": m} for m, p in models.items()])
        self.auto_models = auto_models   # {"provider": "go", "exclude": [...]} -> list live from the provider
        self._models_at = 0.0
        self.toolbox_seen: dict[str, str] = {}   # session -> how condensed its history was when its toolbox was read
        self.folder_lost: set[str] = set()   # sessions sent back to their own folder during the calls of one reply (_moved)
        self.executor = executor or local_executor   # RemoteExecutor(socket) in production
        self.vmjobs = None                            # config `vm` (vmjobs.VmJobs; __main__ sets it up)
        self.hooks: H.Hooks | None = None             # Claude-Code-compatible hooks (__main__ sets them up)
        self.hook_started: set[str] = set()           # sessions whose SessionStart hooks ran in this process
        self.finishing: set[str] = set()              # sessions whose turn has ended, while what follows from it is worked out
        self.pausing: set[str] = set()                # sessions whose turn is being stopped because their swarm is paused
        self.after_pause: dict[str, str] = {}         # session -> what to tell it when that turn has ended, as the swarm goes on already
        self.pressed: dict[str, str] = {}            # session -> when a person pressed Stop, until that turn has ended
        self.saw: dict[str, int] = {}                 # session -> last item seq in the running turn's latest request
        self.empty: dict[str, int] = {}               # session -> empty replies in a row in the running turn
        self.failed: dict[str, str] = {}              # session -> why the running turn's last model call failed
        self.idle_hooks: list = []                     # f(sid, turn id, failed) after a turn, once idle, in a thread of its own
        self.fails: dict[str, int] = {}               # session -> failed turns in a row since a person started one
        self.hook_floor: dict[str, int] = {}          # session -> first item seq of the running turn
        self.store = store
        self.providers = providers          # name -> provider object
        self.models = models                # model id -> provider name
        self.active: dict[str, threading.Event] = {}  # session id -> cancel flag
        self.active_turn: dict[str, str] = {}         # session id -> running turn id
        self.queue: dict[str, list] = {}              # session id -> [(turn, item id)] waiting for the turn to end
        self.held: dict[str, str] = {}                # session id -> what is being done to its sandbox (hold)
        self.lock = threading.RLock()
        self.jobs = J.Jobs(self, SPILL_DIR)   # background jobs (bash background=true); jobs.py

    # ---- models ------------------------------------------------------------------------------
    CONNECTION_LABELS = {"go": "OpenCode Go", "stub": "Stub (tests)"}

    def connection_label(self, pid: str) -> str:
        return (self.connection_meta or {}).get(pid, {}).get("label") or self.CONNECTION_LABELS.get(pid, pid)

    def model_list(self) -> list[dict]:
        """Configured models first, then (if auto_models) every chat model the provider offers; cached 10 min."""
        if self.auto_models and time.time() - self._models_at > 600:
            from .provider import pretty
            pname = self.auto_models["provider"]
            excl = [x.lower() for x in self.auto_models.get("exclude", ["embedding", "contributor", "decision", "-free"])]
            try:
                ids = self.providers[pname].list_models()
                known = {m["id"] for m in self.model_meta}
                extra = [{"id": i, "provider": pname, "label": pretty(i)} for i in sorted(ids)
                         if i not in known and not any(x in i.lower() for x in excl)]
                self.model_meta = [m for m in self.model_meta if m["provider"] != pname or m["id"] in ids
                                   or not ids] + extra
                for m in self.model_meta:
                    self.models[m["id"]] = m["provider"]
                self._models_at = time.time()
            except Exception:  # noqa: BLE001 - keep the last good list if the provider is down
                self._models_at = time.time() - 540  # retry in a minute
        return self.model_meta

    # ---- model calls -----------------------------------------------------------------------
    def stream(self, kind: str, sid: str, turn: str | None, model: str, messages: list, tools: list,
               session_id: str | None = None, shortened: bool = False):
        """prov.stream, plus one usage record per call (kind: turn | fold | title). Counts the provider didn't
        report are None. A call that fails before the provider answers (429, HTTP error) isn't recorded."""
        conn = self.models[model]
        prov = self.providers[conn]
        started, answered, raw, finish = now(), False, None, None
        # what the reported prompt_tokens measure; and the window, for when the provider's model list can't be read (known)
        size = {**CX.measure(messages, tools, model), "context_limit": self.context_limit(model)} if kind == "turn" else {}
        if shortened:
            size["shortened"] = True
        try:
            for ev in prov.stream(model, messages, tools, session_id=session_id):
                answered = True
                if kind != "turn" and self.store.closing.is_set():
                    raise ProviderError("the server is shutting down")   # background work; it's redone later
                if ev[0] == "done" and isinstance(ev[1], dict):
                    raw, finish = ev[1].get("usage"), ev[1].get("finish")
                yield ev
        finally:
            if answered:
                try:
                    self.store.record_usage({"session": sid, "turn": turn, "kind": kind, "model": model,
                                             "connection": conn, "started": started, "ended": now(),
                                             "finish": finish, **U.normalize(raw), **size})
                    if self.swarms and sid:
                        self.swarms.spent(sid)
                    if kind == "turn":
                        M.changed(self.store, sid)
                except Exception as e:  # noqa: BLE001 - accounting must never break a turn; but a swarm's budget counts on it
                    print(f"ligand: usage of a {kind} call not recorded ({sid}): {type(e).__name__}: {e}", file=sys.stderr, flush=True)

    preamble_path: str | None = None   # config agent_preamble: a file put before the first message of every cc/agy session

    def agent_preamble(self) -> str:
        """The text of config `agent_preamble` (Sylvia 12-31: a .md every Claude Code / Antigravity session starts with),
        read now so edits apply to the next new session. Read on tin as the session user, as the news digest is: only a
        plain file at that path, at most 64 KB. Unset, missing or unreadable: "" (a session never fails over it)."""
        if not self.preamble_path:
            return ""
        try:
            r = self.executor("read_news", {"path": self.preamble_path}, T.Ctx(cwd="/"))
            return (json.loads(r.text).get("text") or "").strip() if r.ok else ""
        except Exception as e:   # noqa: BLE001
            print(f"ligand: agent_preamble: {e}", file=sys.stderr, flush=True)
            return ""

    def tool_ctx(self, session: dict, **kw) -> T.Ctx:
        """Ctx for a call the session's agent makes: its folder, and its sandbox if it has one (sandbox.py)."""
        from . import sandbox as SB
        return T.Ctx(cwd=H.folder_of(session), sandbox=SB.spec(session, self.jobs.root, self.sandbox_ro_paths,
                                                                     **SB.peers(self, session)),
                     session=session["id"], **kw)

    def see_toolbox(self, session: dict, items: list[dict]) -> None:
        """Read the notes at the top of the session's own scripts (toolbox.py): at the start of a turn, and when history
        was condensed during one. Not at every step: what is shown sits before the turn's steps, so a change there costs
        the provider's cache, and the agent knows what it has just written."""
        sid = session["id"]
        mem = session.get("memory") or {}
        upto = (mem.get("pass") or {}).get("after", float("inf"))   # later memories aren't in the requests yet
        key = repr((mem.get("rail"), mem.get("elide_to"), [it["seq"] for it in items if it["type"] == "recall" and it["seq"] <= upto][-1:]))
        if self.toolbox_seen.get(sid) == key:
            return
        self.toolbox_seen[sid] = key
        try:
            r = self.executor("toolbox_look", {"dir": TB.folder(sid)}, T.Ctx(cwd="/", timeout=15))
            files = json.loads(r.text) if r.ok else None
        except Exception:  # noqa: BLE001 - the list as it was will do
            files = None
        if files is not None and files != (session.get("toolbox") or []):
            session["toolbox"] = self.store.update_session(sid, {"toolbox": files})["toolbox"]

    def _window(self, model_id: str) -> tuple[int | None, int | None]:
        """(context window, longest reply) of a model, if known. Config `limit: {context, output}` of the model wins;
        then the provider's /models (as last read): OpenCode Go and models.dev use that shape too, OpenRouter has
        context_length."""
        meta = next((m for m in self.model_meta if m["id"] == model_id), None) or {}
        info = getattr(self.providers.get(self.models.get(model_id)), "model_info", {}).get(model_id) or {}
        own, lim = (x.get("limit") if isinstance(x.get("limit"), dict) else {} for x in (meta, info))

        def first(*vals):
            return next((v for v in vals if isinstance(v, int) and not isinstance(v, bool) and v > 0), None)
        return first(own.get("context"), lim.get("context"), info.get("context_length")), \
            first(own.get("output"), lim.get("output"))

    def context_limit(self, model_id: str) -> int | None:
        return self._window(model_id)[0]

    def limits(self, session: dict) -> M.Limits:
        """When this session folds, and how large its requests may be (memory.Limits)."""
        model = session["model"]
        window, last = self.known_window(model), self.store.last_prompt(session["id"])
        if not window:   # learned from the provider's refusals (shorter)
            learned = (session.get("memory") or {}).get("learned") or {}
            window = learned.get("context") if learned.get("model") == model else None
        return M.Limits(self.fold_budget, window, self._window(model)[1], last, model)

    def shorter(self, session: dict, items: list[dict], error: Exception, msgs: list, tools: list,
                images_to: list | None = None) -> tuple[list, dict] | None:
        """For a request that the provider refused twice as too long: (its messages with less of the history, what to keep
        in session.memory if that goes through). None if there's nothing to leave out. Only this one request is shortened:
        one error, or one backend with a smaller window, is no reason to fold. Its token count then corrects the estimate.
        Only if the model's window isn't known is one kept, as session.memory.learned {model, context, guess?}: what the
        error states, else a guess that goes down with each refusal, whether or not the shorter request works."""
        kind, limit, sent = M.too_long(str(error))
        lim = self.limits(session)
        short, keep = copy.copy(lim), {}
        if kind == "body":
            short.images = sum(self.image_sizes(msgs)) * 3 // 4
        else:
            took = lim.tokens(self.chars(msgs) + CX.tools_size(tools))
            if limit and (limit < M.LEARN_MIN or sent and sent <= limit):
                limit = sent = None      # misread
            # in our tokens, which the provider's may outnumber; with some room for the reply
            short.budget = short.rail = int(min(took * 0.8, limit * 0.9 * min(1, took / (sent or took)) if limit else took))
            if not self.known_window(session["model"]):
                if limit:
                    keep["learned"] = {"model": session["model"], "context": limit}
                else:
                    self.store.update_memory(session["id"], {"learned": {
                        "model": session["model"], "context": max(M.GUESS_MIN, int(took * 0.8)), "guess": True}})
        new, _, mem = self._fitted(session, items=items, lim=short, images_to=images_to)
        if kind == "body":
            keep["images_to"] = mem.get("images_to")      # (what was refused for its bytes would be again)
        return (new, keep) if self.chars(new) < self.chars(msgs) else None

    @staticmethod
    def image_sizes(msgs: list) -> list[int]:
        return [len(p["image_url"]["url"]) for m in msgs if isinstance(m["content"], list)
                for p in m["content"] if p.get("type") == "image_url"]

    def known_window(self, model: str) -> int | None:
        """context_limit(), or if it isn't known now, what it last was, in any session: a model list that can't be read
        must not make ligand fold for a small window."""
        now_ = self.context_limit(model)
        if now_ or model not in self.windows:
            self.windows[model] = now_ or self.store.last_context_limit(model)
        return self.windows[model]

    def supports_images(self, model_id: str, refresh: bool = True) -> bool:
        """Config `vision: true|false` wins; then what the provider's /models says; then media's table; else False.
        refresh=False: go by the model list as last read (never wait for the provider, unless it was never read)."""
        models = self.model_list() if refresh or not self._models_at else self.model_meta
        meta = next((m for m in models if m["id"] == model_id), None) or {}
        if isinstance(meta.get("vision"), bool):
            return meta["vision"]
        prov = self.providers.get(self.models.get(model_id) or meta.get("provider"))
        said = media.provider_says(getattr(prov, "model_info", {}).get(model_id))
        return said if said is not None else media.table_says(model_id)

    # ---- public ----------------------------------------------------------------------------
    def sandbox_off(self, session: dict | None) -> bool:
        """A sandboxed session while the `sandboxes` config key is off: it can be viewed and discarded, not run."""
        pl = (session or {}).get("placement") or {}
        return not self.sandboxes and pl.get("kind") == "sandbox" and pl.get("workspace") != "vm"   # a VM isn't bwrap

    def in_use(self, sid: str) -> dict | None:
        """409 body if the session's sandbox is in use (merge, discard, turn, background job), else None."""
        with self.lock:
            if sid in self.held:
                return {"error": f"the sandbox is being {self.held[sid]}; try again when that's done", "reason": "busy"}
            if sid in self.active:
                return {"error": "the session is running; merge or discard between turns", "reason": "busy"}
            if any(j["state"] == "running" for j in (self.store.session(sid) or {}).get("jobs") or []):
                return {"error": "background jobs are still running in the sandbox; wait for them or kill them",
                        "reason": "busy"}
        return None

    @contextlib.contextmanager
    def hold(self, sid: str, what: str):
        """Keep the session's sandbox still: no turn starts in it (a message, the queue, a job wake) until this ends.
        Yields None, or the 409 body if it is in use already. Checked and taken in one step under the runner's lock,
        which everything that starts a turn holds too."""
        with self.lock:
            busy = self.in_use(sid)
            if not busy:
                self.held[sid] = what
        try:
            yield busy
        finally:
            if not busy:
                with self.lock:
                    self.held.pop(sid, None)

    def start_turn(self, sid: str, turn: dict) -> bool:
        with self.lock:
            s = self.store.session(sid)
            if sid in self.held or self.sandbox_off(s) or ((s or {}).get("workspace_status") or {}).get("state") == "discarded":
                self.store.end_turn(turn["id"])   # the last resort: post_input and job wakes check first and say why
                return False
            if sid in self.active:
                return False
            cancel = threading.Event()
            self.active[sid] = cancel
            self.jobs.deferred.discard(sid)   # this turn sees what that was for
            if turn.get("client_id"):
                self.fails.pop(sid, None)
            self.active_turn[sid] = turn["id"]
        self.store.spawn(self._run, (sid, turn, cancel), name=f"turn-{sid}")   # not started while closing: recover() ends it
        return True

    def interrupt(self, sid: str) -> bool:
        with self.lock:
            ev = self.active.get(sid)
            self.after_pause.pop(sid, None)
            if ev:
                self.pressed[sid] = now()      # a second Stop counts, too: it is their last word
                ev.set()
        return bool(ev)

    def pause(self, sid: str) -> None:
        """Stop the session's turn as its swarm is paused. Not the owner's Stop: it may be woken again once the swarm goes on."""
        with self.lock:
            self.after_pause.pop(sid, None)
            ev = self.active.get(sid)
            if ev and not ev.is_set():
                self.pausing.add(sid)
                ev.set()

    def _posted(self, p: dict) -> None:
        """After every post on the board, with no lock held."""
        try:
            self.swarms.posted(p)
        except Exception as e:  # noqa: BLE001 - the post is stored and has to reach whom it is for
            self.store.emit("swarm.error", {"thread": p["thread"], "error": f"{type(e).__name__}: {e}"[:300]})
        self.delivery.posted(p)

    def busy(self, sid: str) -> bool:
        with self.lock:
            return sid in self.active

    def auto_title(self, sid: str, first_text: str) -> None:
        """Name an untitled session from its first message: one small model call, else the first words."""
        def run():
            words = first_text.split()
            title = " ".join(words[:6]) + ("…" if len(words) > 6 else "")
            s = self.store.session(sid)
            try:
                t_model = s["model"] if s["model"] in self.models else (
                    self.project.state_model if self.project.state_model in self.models else None)
                out = ""
                if t_model:
                    for kind, val in self.stream("title", sid, None, t_model, [
                            {"role": "system", "content": "You name chat sessions. Reply with only a 2-6 word title, "
                                                          "no quotes, no trailing punctuation."},
                            {"role": "user", "content": first_text[:2000]}], [], session_id=sid + "-title"):
                        if kind == "text":
                            out += val
                out = out.strip().strip('"\'').splitlines()[0].strip() if out.strip() else ""
                if 0 < len(out) <= 80:
                    title = out
            except Exception:  # noqa: BLE001 - the fallback title is fine
                pass
            self.store.update_session(sid, {"title": title})
        self.store.spawn(run, name=f"title-{sid}")

    # ---- history -> provider messages -------------------------------------------------------
    def system_message(self, session: dict, trace=CX.OFF) -> dict:
        """Base prompt + house rules + project instructions, as read at the start of the current/last turn."""
        return {"role": "system", "content": self.project.assemble(session, trace=trace)}

    def warm(self, session: dict) -> None:
        """Read what building a request needs from outside (prompt files, the model list), if nothing has yet. Call it
        before taking a lock to build one under: these reads can be slow."""
        self.system_message(session)
        self.supports_images(session["model"], refresh=False)

    def tool_schemas(self) -> list:
        return [s for s, _ in T.TOOLS.values()] + [s for s, _ in SESSION_TOOLS.values()] \
            + (PK.schemas(self.packs) if self.packs else [s for s, _ in [*(WIKI_TOOLS.values() if self.wiki else ()),
                                                                         *(B.BOARD_TOOLS.values() if self.board else ()),
                                                                         *(PW.PEWTER_TOOLS.values() if self.pewter else ())]])

    ELIDE_MIN, KEEP_TURNS = ELIDE_MIN, KEEP_TURNS

    @staticmethod
    def elision(items: list[dict], raw: list[dict], to: int | None) -> tuple[int, int]:
        """(cut, offset): outputs up to absolute user turn `cut` are elided; `offset` = user turns already folded.
        `to` is where "Fold now" put the cut (session.memory.elide_to), or the rail (fit); nothing else moves it."""
        return to or 0, sum(map(M.is_user, items)) - sum(map(M.is_user, raw))

    REFUSED = 99   # more than a message has images

    def image_parts(self, it: dict, images: bool | None, old: bool, images_to: list | None = None,
                    pics: list | None = None) -> tuple[list, str]:
        """(image_url parts, placeholder text) for an item's attachments. images=None: stubs only (memory folding);
        False: the model can't see images; old: elided like old tool outputs, so they aren't resent forever.
        images_to: [seq, n], the newest image dropped for the size of the request (fit), unless it was restored since; n is
        REFUSED if the model refused one of them. A message that waited in the queue counts from when it was sent (`live_from`).
        Each image sent is added to `pics` as ([seq, n], its size in bytes)."""
        parts, notes = [], []
        gone = images_to if images_to and ((it.get("restored") or {}).get("images_to") or [0, 0]) < images_to else [0, 0]
        seq = it.get("live_from") or it["seq"]
        for i, a in enumerate(it.get("attachments") or []):
            name = a.get("name") or a.get("blob_id")
            if images is None or old:
                notes.append(f"[image: {name}]")
            elif images and [seq, i] <= gone:
                what = "".join([f", {a['width']}x{a['height']} px" if a.get("width") else "",
                                f", {max(1, round(a['size'] / 1000))} KB" if a.get("size") else ""])
                refused = gone[1] >= self.REFUSED
                again = f"view_image(path={json.dumps(a['path'], ensure_ascii=False)}) sends it again; if it was refused, " \
                        "make a smaller or converted copy first" if a.get("path") \
                    else "If you need it, ask for it again"
                if refused:   # don't invite it to try the same thing again
                    again = "The same file may well be refused again. If you need it, " + (
                        f"make a smaller or converted copy (the original: {a['path']}) and view_image that"
                        if a.get("path") else "ask for a smaller or converted copy")
                notes.append(f"[image: {name}{what}: no longer sent (" + (
                    "you were sent it, but the model's provider refused it or another image" if refused else
                    "too much for one request, or the model refused an image") + f"). {again}]")
            elif not images:
                notes.append(f"[image: {name} — this model can't see images]")
            elif media.too_big((a.get("width"), a.get("height")) if a.get("width") else None):
                notes.append(f"[image: {name} — {a['width']}x{a['height']} px is too large to send]")
            else:
                data = self.store.read_blob(a.get("blob_id") or "")
                mime = media.sniff(data or b"")
                if not mime:
                    notes.append(f"[image: {name} — missing from storage]")
                else:
                    parts.append({"type": "image_url", "image_url": {"url": media.data_url(data, mime)}})
                    if pics is not None:
                        pics.append(([seq, i], len(parts[-1]["image_url"]["url"])))
        return parts, " ".join(notes)

    def render(self, items: list[dict], cut: int | None, result_cap: int | None = None, offset: int = 0,
               text_cap: int | None = None, images: bool | None = None, trace=CX.OFF, more: str = "",
               images_to: list | None = None, pics: list | None = None) -> list:
        """Items -> provider messages. Outputs from user turns <= `cut` (counted within `items`) are elided to a
        pointer; `result_cap` truncates every output instead, saying how much is missing (and `more`). Each assistant
        message is followed directly by its tool results; calls without one are closed as interrupted. Image attachments become OpenAI-style
        image_url parts when `images` is True (view_image results as a user message after the tool results);
        otherwise, and in turns <= `cut`, a text stub (`images_to`, `pics`: see image_parts). `trace` is told which section each piece belongs to."""
        msgs: list = []
        open_asst = None   # assistant message that tool calls of the current step attach to
        tool_msgs: dict[str, dict] = {}
        tool_imgs: dict[str, list] = {}   # call_id -> image parts to show after the step's tool results
        tool_src: dict[str, tuple] = {}   # call_id -> (item, set aside or restored?, its parts, full size), for `trace`
        seen_user = offset   # user turns before `items` (already folded), so `cut` stays absolute
        for it in items:
            if it["type"] == "message" and it.get("role") == "user":
                seen_user += 1
                text = it["text"] if not text_cap or len(it["text"]) <= text_cap else \
                    it["text"][:text_cap] + f"\n[... {len(it['text']) - text_cap} more chars{more}]"
                text = M.stamp(it) + text
                trace.add("messages", text)
                if it.get("hook_context"):   # SessionStart / UserPromptSubmit hook output, persisted at send time
                    trace.add("other", "\n".join(it["hook_context"]))
                    text = "\n".join(it["hook_context"]) + "\n\n" + text
                parts, stub = self.image_parts(it, images, bool(cut and seen_user <= cut), images_to, pics)
                trace.add("images", stub)
                trace.add("images", parts)
                text = (text + "\n" + stub).strip() if stub else text
                content = ([{"type": "text", "text": text}] if text else []) + parts if parts else text
                if msgs and msgs[-1]["role"] == "user":   # several queued messages, or a turn that errored
                    msgs[-1]["content"] = _join(msgs[-1]["content"], content)
                else:
                    msgs.append({"role": "user", "content": content})
                open_asst = None
            elif M.notice_text(it):   # a background job ended, the sandbox was switched: a message from ligand
                text = M.notice_text(it)
                trace.add("other", text)
                if msgs and msgs[-1]["role"] == "user":   # content may be image parts (a list): _join handles both
                    msgs[-1]["content"] = _join(msgs[-1]["content"], text)
                else:
                    msgs.append({"role": "user", "content": text})
                open_asst = None
            elif it["type"] == "message":
                trace.add("messages", it["text"])
                if msgs and msgs[-1]["role"] == "assistant" and not msgs[-1].get("tool_calls"):
                    msgs[-1]["content"] = ((msgs[-1]["content"] or "") + "\n\n" + it["text"]).strip()
                    open_asst = msgs[-1]
                else:
                    open_asst = {"role": "assistant", "content": it["text"]}
                    msgs.append(open_asst)
            elif it["type"] == "tool_call":
                if open_asst is None or any(c["id"] in tool_msgs for c in open_asst.get("tool_calls", [])):
                    open_asst = {"role": "assistant", "content": None}
                    msgs.append(open_asst)
                open_asst.setdefault("tool_calls", []).append(
                    {"id": it["call_id"], "type": "function",
                     "function": {"name": it["tool"], "arguments": json.dumps(it["args"]) if not text_cap or
                                  len(json.dumps(it["args"])) <= text_cap else
                                  json.dumps({"_truncated": json.dumps(it["args"])[:text_cap]})}})
                c = open_asst["tool_calls"][-1]
                trace.add("messages", c["id"] + c["function"]["name"] + c["function"]["arguments"])
            elif it["type"] == "tool_result":
                content = it.get("text") or it.get("summary") or ""
                past = bool(cut and seen_user <= cut)
                old = past and not it.get("restored")   # a person may have asked for it in full again (context.py)
                big = len(content) > ELIDE_MIN
                full = M.text_size(content) + M._images(it)
                if old and big:
                    where = f"full output in {it['spill']} (read_file / grep it) or " \
                        if it.get("spill") and not it.get("spill_missing") else ""
                    content = (f"[ligand: older output elided to save context: {it.get('summary') or 'output'}, "
                               f"{it.get('bytes') or len(content)} bytes{', ' + SH.short(it['shape'], M.STUB_SHAPE) if it.get('shape') else ''}. {where}session_recall(call_id={it['call_id']!r})]")
                elif result_cap and len(content) > result_cap:
                    content = content[:result_cap] + f"\n[... {len(content) - result_cap} more chars{more}]"
                elif it.get("restored") and it.get("spill_missing") and it.get("body_ref"):
                    content += (f"\n[ligand: the file {it['spill']} is gone; session_recall(call_id={it['call_id']!r}, "
                                "offset=...) has the full output]")
                parts, stub = self.image_parts(it, images, old, images_to, pics)
                aside = past and (big or bool(it.get("attachments"))) or bool(
                    images and images_to and it.get("attachments") and [it["seq"], 0] <= images_to)
                tool_src[it["call_id"]] = (it, aside, content, stub, parts, full)
                if stub:
                    content += " " + stub
                if parts:
                    tool_imgs[it["call_id"]] = parts
                tool_msgs[it["call_id"]] = {"role": "tool", "tool_call_id": it["call_id"], "content": content}
        out: list = []
        for m in msgs:
            if out and m["role"] == "user" and out[-1]["role"] == "user":   # after an injected image message
                out[-1]["content"] = _join(out[-1]["content"], m["content"])
                continue
            out.append(m)
            shown: list = []
            for c in m.get("tool_calls") or []:
                out.append(tool_msgs.get(c["id"]) or {"role": "tool", "tool_call_id": c["id"],
                           "content": "[ligand: this call was interrupted before it finished]"})
                if c["id"] in tool_msgs:
                    it, past, text, stub, parts, full = tool_src[c["id"]]
                    trace.add("tool_results", text)
                    trace.add("images", stub)
                    trace.add("images", parts)
                    if past:
                        trace.aside(it, CX.content_size(text) + CX.content_size(stub) + CX.content_size(parts), full)
                if c["id"] in tool_imgs:
                    shown.append({"type": "text", "text": f"[ligand: image from {c['function']['name']} "
                                                          f"(call_id={c['id']})]"})
                    shown += tool_imgs[c["id"]]
            if shown:   # most providers only take images in user messages, so they follow the tool results
                out.append({"role": "user", "content": shown})
        return out

    def messages(self, session: dict, items: list | None = None) -> list:
        return self.build(session, items=items)

    def build(self, session: dict, trace=CX.OFF, items: list | None = None) -> list:
        """The messages of the session's next request. `trace` (context.Trace) is told what each piece is."""
        return self._fitted(session, trace, items)[0]

    def _fitted(self, session: dict, trace=CX.OFF, items: list | None = None,
                lim: M.Limits | None = None, images_to: list | None = None) -> tuple[list, dict, dict]:
        """(messages, what the rail does to them, session.memory: with `images_to` as this request needs it). `lim`,
        `images_to`: instead of the session's own."""
        images = self.supports_images(session["model"], refresh=trace is CX.OFF)   # may read the model list: limits next
        items = M.live(self.store.items(session["id"]) if items is None else items)
        # read after the items: a memory among them was staged (memory.pass) before it was stored
        mem = self.store.session(session["id"]).get("memory") or {}
        if images_to:
            mem = {**mem, "images_to": images_to}
        rail, msgs, mem = self.fit(session, items, mem, images, lim)
        return (msgs if trace is CX.OFF else self.compose(session, items, mem, rail, images, trace)), rail, mem

    @staticmethod
    def chars(msgs: list) -> int:
        return sum(map(CX.message_size, msgs))

    def unrailed(self, session: dict, items: list[dict]) -> int:
        """Tokens of the next request if the pass were over and there were no rail: what folding goes by."""
        mem = session.get("memory") or {}
        msgs = self.compose(session, items, {**mem, "pass": None}, {}, self.supports_images(session["model"], refresh=False))
        return self.limits(session).tokens(self.chars(msgs) + CX.tools_size(self.tool_schemas()))

    def fit(self, session: dict, items: list[dict], mem: dict, images: bool,
            lim: M.Limits | None = None) -> tuple[dict, list, dict]:
        """(what has to be condensed for the next request to stay under the rail, its messages, `mem`). {} if nothing has: the
        usual case. Starts from what the last request needed (session.memory.rail, unless the budget has changed), so it
        stays put until that isn't enough, then goes through the steps again. Keys, all optional: `upto` staged memories
        up to this seq are used; `elide_to` as for "Fold now"; `words: false` and `recalls_from` as in
        memory.remembered; `from_seq` where the raw history starts; `cap` the longest output or message, in chars.
        Before that, images: over IMAGES_MAX bytes, the oldest are dropped until IMAGES_KEEP is left (the newest always
        stays). `mem` comes back with the new `images_to`: that cut only moves when there are too many again."""
        lim = lim or self.limits(session)
        rail = dict(mem.get("rail") or {}) if (mem.get("rail") or {}).get("budget") == lim.budget else {}
        fixed = CX.tools_size(self.tool_schemas())

        def size():
            return fixed + self.chars(msgs)

        def enough(goal: float, **kw) -> bool:
            nonlocal msgs
            rail.update(kw, budget=lim.budget)
            msgs = self.compose(session, items, mem, rail, images)
            return lim.tokens(size()) <= goal
        pics: list = []
        msgs = self.compose(session, items, mem, rail, images, pics=pics)
        old, newest = mem.get("images_to") or [0, 0], max((at for at, _ in pics), default=[0, 0])
        if sum(n for _, n in pics) > lim.images and newest > old:
            # the cut only moves on. Just past the old one: that takes the images restored since (see image_parts)
            for at in [[old[0], old[1] + .5]] + sorted(at for at, _ in pics if old < at < newest):
                mem = {**mem, "images_to": at}
                if sum(n for a, n in pics if a > at) <= min(M.IMAGES_KEEP, lim.images // 2):
                    break
            msgs = self.compose(session, items, mem, rail, images)
        if lim.tokens(size()) <= lim.rail or not items:
            return rail, msgs, mem
        goal = lim.rail * M.RAIL_GOAL
        staged = [it["seq"] for it in items if it["type"] == "recall" and it["seq"] > (rail.get("upto") or 0)
                  and it["seq"] > (mem.get("pass") or {}).get("after", it["seq"])]
        if staged and enough(goal, upto=staged[-1]):
            return rail, msgs, mem
        to = sum(map(M.is_user, items)) - self.KEEP_TURNS
        if to > max(rail.get("elide_to") or 0, mem.get("elide_to") or 0) and enough(goal, elide_to=to):
            return rail, msgs, mem
        shown = self.unstaged(items, mem, rail)
        sel, raw = M.split(shown)
        words, since = M.trim([r for r in sel if r["to_seq"] >= (rail.get("recalls_from") or 0)], items,
                              lim.chars(lim.rail * M.RAIL_MEMORIES))
        if not words and (rail.get("words", True) or since) and enough(
                goal, words=False, recalls_from=max(since, rail.get("recalls_from") or 0)):
            return rail, msgs, mem
        sizes, _ = M.load(shown, raw, *self.elision(shown, raw, max(rail.get("elide_to") or 0, mem.get("elide_to") or 0)),
                          ELIDE_MIN)
        h = next((i for i, it in enumerate(raw) if it["seq"] >= (rail.get("from_seq") or 0)), 0)
        bounds = [b for b in M.boundaries(raw) if b > h]
        rail.pop("cap", None)   # it was for a step that can go now
        while bounds:
            drop = size() - lim.chars(lim.rail * M.RAIL_CUT)
            b = next((b for b in bounds if sum(sizes[h:b]) >= drop), bounds[-1])
            if enough(lim.rail, from_seq=raw[b]["seq"]):
                return rail, msgs, mem
            h, bounds = b, [x for x in bounds if x > b]
        # the newest step alone is too long: shorten what's in it. Nothing is lost: session_recall has it in full
        cap = T.INLINE_LIMIT
        while not enough(lim.rail, cap=cap) and cap > 250:
            cap //= 2
        return rail, msgs, mem

    def _too_heavy(self, session: dict, items: list[dict], msgs: list, tools: list) -> str | None:
        """If a fitted request is still over the rail: what to tell people, the largest of its fixed parts first. Not while
        nothing was counted for this model: the provider knows better than a guess."""
        lim = self.limits(session)
        if not lim.counted:
            return None
        total = lim.tokens(self.chars(msgs) + CX.tools_size(tools))
        if total <= lim.rail:
            return None
        tr = CX.Trace()
        self.system_message(session, tr)
        pins = M.pin_messages(M.pinned(M.live(items)), M.turn_numbers(items))
        parts = {"ligand's own prompt": tr.sections["base"], "the house rules": tr.sections["house"],
                 "the project instructions (AGENTS.md)": tr.sections["project"], "the tools": CX.tools_size(tools),
                 "the pinned messages": self.chars(pins), "the session notes": M.text_size(session.get("notes") or ""),
                 "the list of its toolbox": len(TB.shown(session))}
        rate = total / (self.chars(msgs) + CX.tools_size(tools))
        sizes = ", ".join(f"{k} ~{round(n * rate)}" for k, n in sorted(parts.items(), key=lambda p: -p[1]) if n)
        return (f"not sent: the parts that every request carries leave no room for the conversation. It would be ~{total} "
                f"tokens, and at most {lim.rail} fit a budget of {lim.budget}. In tokens: {sizes}. To go on, unpin messages, "
                "shorten the instructions or the notes, or choose a model with a larger window (or a larger "
                "fold_budget_tokens).")

    @staticmethod
    def unstaged(items: list[dict], mem: dict, rail: dict) -> list[dict]:
        """The items without the memories of a pass that isn't over: a request gets them all at once, so its prefix
        changes once. (Unless the rail needed them: those up to rail.upto.)"""
        p = mem.get("pass")
        if not p:
            return items
        seen = max(p["after"], rail.get("upto") or 0)
        return [it for it in items if it["type"] != "recall" or it["seq"] <= seen]

    def compose(self, session: dict, items: list[dict], mem: dict, rail: dict, images: bool, trace=CX.OFF,
                pics: list | None = None) -> list:
        """The messages of a request made of `items`, condensed as `mem` (session.memory) and `rail` (see fit) say."""
        items = self.unstaged(items, mem, rail)
        recalls, raw = M.split(items)
        tn = M.turn_numbers(items)
        cut, folded_users = self.elision(items, raw, max(mem.get("elide_to") or 0, rail.get("elide_to") or 0))
        out = [self.system_message(session, trace)] + M.remembered(
            recalls, items, trace, rail.get("words", True), rail.get("recalls_from") or 0)
        if recalls and mem.get("state"):   # where things stand, as of the last pass
            note = M.state_exchange(mem["state"], tn[raw[0]["seq"]] if raw else None)
            for m in note:
                trace.add("recalls", m["content"])
            out += note
        if raw:
            h = next((i for i, it in enumerate(raw) if it["seq"] >= (rail.get("from_seq") or 0)), 0)
            if h:   # folding fell behind
                skipped, raw = raw[:h], raw[h:]
                folded_users += sum(map(M.is_user, skipped))
                out += [{"role": "user", "content": f"[ligand memory] (User turns {tn[skipped[0]['seq']]}-"
                                                    f"{tn[skipped[-1]['seq']]} aren't folded into memory yet. "
                                                    "session_recall can search them.)"},
                        {"role": "assistant", "content": "(noted)"}] + M.pin_messages(M.pinned(skipped), tn, trace)
                trace.stretch("cut", skipped, tn)
            trace.stretch("raw", raw, tn)
            lead = M.continuing(items, raw[0], tn, out)
            if lead:   # raw starts mid-turn (assistant or tool call), so a user message goes first
                out.append(lead)
                trace.add("messages", lead["content"])
            out += self.render(raw, cut, rail.get("cap"), folded_users, rail.get("cap"), images, trace,
                               " left out for lack of room; session_recall has them", mem.get("images_to"), pics)
        notes = (session.get("notes") or "").strip()
        box = TB.shown(session)
        if notes or box:   # carried on the latest user message, so earlier history (and the provider's cache) is untouched
            for m in reversed(out):
                if m["role"] == "user":
                    said = "\n\n".join(x for x in (
                        f"<session-notes>\n{notes}\n</session-notes>\n"
                        "(Your notes for this session, kept by you with notes_update.)" if notes else "", box) if x)
                    trace.add("notes", said)
                    m["content"] = _join(said, m["content"])
                    break
        return out

    # ---- the loop ----------------------------------------------------------------------------
    def _run(self, sid: str, turn: dict, cancel: threading.Event):
        st, paused = self.store, False
        try:
            st.update_session(sid, {"state": "running", "backoff_until": None})
            if self.delivery:
                self.delivery.turn_starts(sid, turn)
            items = st.items(sid)   # prompt hooks look at user messages from here on (queued and steered too)
            self.hook_floor[sid] = min((it["seq"] for it in items if it.get("turn") == turn["id"]), default=None) \
                or max((it["seq"] for it in items if it["type"] == "message" and it.get("role") == "user"), default=0)
            self.hook_floor[sid] = min([self.hook_floor[sid]] + [   # and at any that a restart had held up
                it["seq"] for it in items if (it.get("recovered") or it.get("unguarded")) and not it.get("hooks_checked")])
            self.toolbox_seen.pop(sid, None)
            self.project.turn_start(st.session(sid))   # re-read prompt files now; fixed for the rest of the turn
            last, same, seq = None, 0, max((it["seq"] for it in items), default=0)
            backend = st.session(sid).get("backend") or "native"
            ensure = getattr(self.vmjobs, "ensure_attached", None)
            if ensure is not None:   # a VM job this process hasn't connected to yet (restarted): connect first
                why = ensure(sid)
                if why:   # in the session, where the job and everyone it's visible to can read it (not only the owner's events)
                    st.add_item(sid, turn["id"], st.session(sid)["agent"], "notice", {"kind": "info", "text": why})
            if backend == "claude-code":
                # its own loop and tools (claude_code.py): one `claude -p` run is the whole turn
                self.cc.run_turn(st.session(sid), turn, cancel)
                steps = range(0)
            elif backend == "agy":
                # its own loop and tools (agy.py): ACP JSON-RPC 2.0 over stdio
                self.agy.run_turn(st.session(sid), turn, cancel)
                steps = range(0)
            else:
                steps = range(self.max_steps)
            for _ in steps:
                if cancel.is_set():
                    break
                session = st.session(sid)
                more = self._step(session, turn, cancel)
                if not more:
                    break
                new = st.items(sid, after=seq)
                seq = new[-1]["seq"] if new else seq
                did = [(it.get("tool"), it.get("args_canonical")) if it["type"] == "tool_call"
                       else (it.get("body_ref") or {}).get("blob_id") or it.get("text")   # a long one's text names its own file
                       for it in new if it["type"] in ("tool_call", "tool_result")]
                same = same + 1 if did and did == last else 1
                last = did
                if same >= MAX_SAME and not cancel.is_set():
                    st.add_item(sid, turn["id"], session["agent"], "notice", {
                        "kind": "info", "text": f"stopped: the same call with the same result {same} times in a row"})
                    break
            else:
                if steps:      # not after a Claude Code turn, which has no steps here
                    st.add_item(sid, turn["id"], session["agent"], "notice",
                                {"kind": "info", "text": f"stopped after {self.max_steps} steps (the limit for one turn); send a "
                                                          "message to go on"})
            paused = sid in self.pausing and sid not in self.pressed
            if cancel.is_set():   # `interrupted` also tells jobs.py not to wake the session until a human writes
                st.add_item(sid, turn["id"], st.session(sid)["agent"], "notice",
                            {"kind": "info", "text": "paused with the swarm", "paused": True} if paused else
                            {"kind": "info", "text": "interrupted", "interrupted": True,
                             **({"pressed": self.pressed[sid]} if sid in self.pressed else {})})      # what she writes after that counts
        except Exception as e:  # noqa: BLE001 - surface every loop failure in the session
            self.failed[sid] = "error"
            st.add_item(sid, turn["id"], st.session(sid)["agent"], "notice", {"kind": "info", "text": f"error: {e}"})
        finally:
            self._mark_unguarded(sid)   # before the turn counts as ended: a restart from here on looks at open turns only
            st.end_turn(turn["id"])
            self.transcript.sync({"id": sid})
            if (st.session(sid).get("placement") or {}).get("kind") == "sandbox":
                try:   # sandboxed: recompute workspace_status after every turn (docs/wire.md, Sandboxes)
                    from . import sandbox as SB
                    SB.refresh(self, sid, ending_turn=True)
                except Exception:  # noqa: BLE001 - a status hiccup must not wedge the session
                    pass
            s = st.session(sid)
            if s["state"] != "rate_limited":
                st.update_session(sid, {"state": "idle"})
            if self.swarms:
                self.swarms.turn_ended(sid)
            nxt = None
            if self.hooks:
                self.hooks.stop_blocks.pop(sid, None)
            with self.lock:
                self.finishing.add(sid)
                self.active.pop(sid, None)
                self.active_turn.pop(sid, None)
                if self.pressed.pop(sid, None) and paused:      # a Stop after that was written: it is their last word
                    st.add_item(sid, turn["id"], st.session(sid)["agent"], "notice", {"kind": "info", "text": "interrupted", "interrupted": True})
                self.pausing.discard(sid)
                go_on = self.after_pause.pop(sid, None)
                queued = self.queue.pop(sid, [])
                failed = self.failed.pop(sid, None)
                self.empty.pop(sid, None)
                self.fails[sid] = self.fails.get(sid, 0) + 1 if failed else 0

                def history():   # what the next request is made of, for its end
                    return [i for i in M.live(st.items(sid)) if i["type"] in ("message", "tool_call", "tool_result")
                            or _is_input(i)]

                def say_late(tid, asked=True):   # the next request has to end with something new to answer, not with its own answer
                    st.add_item(sid, tid, st.session(sid)["agent"], "notice", {
                        "kind": "late", "asked": asked, "text": "Something came in while you were working on your last answer, so it is "
                                                "above that answer: deal with what you haven't yet."})
                self._mark_unguarded(sid)   # and what came in meanwhile
                self.hook_floor.pop(sid, None)
                if queued:
                    # all queued messages go to the model together, as one turn (the first one's)
                    nxt, last = queued[0][0], st.items(sid)[-1]["seq"]
                    for k, (t, iid) in enumerate(queued, 1):
                        # after everything so far, in their order: an image in it wasn't among those dropped or refused meanwhile
                        st.update_item(sid, iid, patch={"queued": False, "live_from": last + k / (len(queued) + 1)})
                        if t["id"] != nxt["id"]:
                            st.end_turn(t["id"])
                    live = history()
                    if live and live[-1]["type"] == "message" and live[-1].get("role") == "assistant":
                        say_late(nxt["id"])
                    self.start_turn(sid, nxt)
                elif go_on and self.swarms._go_on(sid, go_on):
                    pass
                else:
                    # a steer or a job's exit notice that came after the model's last call, or during it (its answer is
                    # recorded after it then), would go unanswered: answer it now. Never again and again: only if the
                    # model hasn't seen it or said something this turn, and not after a provider failure. Then it stays
                    # in the history for the next turn; after a rate limit that is started when the backoff ends, unless
                    # RETRIES turns in a row have failed
                    live = history()
                    saw = self.saw.get(sid)
                    late = [i for i in live if saw is not None and i["seq"] > saw and (
                        _is_input(i) or i.get("steered"))]
                    new = late[-1] if late else live[-1] if live and (_is_input(live[-1]) or live[-1].get("steered")) \
                        else None
                    asked = any(i["type"] == "message" or i.get("person") for i in late)      # by a person, not only a job or an agent
                    above = bool(late) and live[-1] not in late
                    ran = any(i["turn"] == turn["id"] and (i["type"] == "tool_call" or i.get("role") == "assistant")
                              for i in live)
                    retry = failed == "rate_limited" and self.fails[sid] < RETRIES
                    if new and not cancel.is_set() and (retry or (not failed and (ran or late))):
                        why = self.jobs.wake_blocked(sid) if _is_input(new) else None
                        if why:
                            self.jobs.note_not_woken(sid, turn["id"], why)
                        elif failed:
                            if above:
                                say_late(turn["id"], asked)
                            self.jobs.deferred.add(sid)
                            self.jobs.ensure_watcher()
                        else:
                            from .store import new_id, now as _now
                            t = st.create_turn({"id": new_id("trn"), "session": sid, "actor": new["actor"],
                                                "client_id": None, "started": _now(), "ended": None,
                                                **({"wake": "board"} if new.get("kind") == "board" else {})})
                            if above:
                                say_late(t["id"], asked)
                            self.start_turn(sid, t)
                    if sid not in self.active and st.session(sid).get("state") != "rate_limited":
                        if (st.session(sid).get("backend") or "native") == "native":   # Claude Code keeps its own context
                            self.folder.kick(sid)   # idle: fold older history into memories, if it's due
                        self.project.state.kick(sid)   # and, if files changed, revise the project's AGENTS.md
                    elif sid in self.folder.manual:
                        self.jobs.ensure_watcher()   # resumes the interrupted "Fold now" after the backoff
                if sid not in self.active:
                    self.saw.pop(sid, None)
                idle = sid not in self.active
            if idle and self.swarms:
                self.swarms.went_idle(sid, turn["id"])
            if idle:
                for f in self.idle_hooks:   # e.g. Pewter's #jobs header (pewter_wake.Wake.turn_ended): network, so not here
                    self.store.spawn(f, (sid, turn["id"], failed), name=f"idle-{sid}")
            self.finishing.discard(sid)
            M.changed(self.store, sid)

    def _mark_unguarded(self, sid: str) -> None:
        """Messages that no step looked at (a steer, or the turn was stopped): the next turn's prompt hooks start there."""
        if self.hooks:
            for i in M.live(self.store.items(sid)):
                if TR.unchecked(i) and i["seq"] >= self.hook_floor.get(sid, 0) and not i.get("unguarded"):
                    self.store.update_item(sid, i["id"], patch={"unguarded": True})

    def _step(self, session: dict, turn: dict, cancel: threading.Event) -> bool:
        st, sid, agent = self.store, session["id"], session["agent"]
        model = session["model"]
        schemas = self.tool_schemas()
        if self.hooks and not self._prompt_hooks(session, turn, cancel):
            return False
        self.transcript.sync(session)   # after the hooks: a message one of them blocked isn't written anywhere
        msg_item = think_item = None
        said = []   # this step's assistant text, for Stop hooks
        buf = {"text": "", "thinking": ""}
        last_flush = time.monotonic()
        calls = []
        done: dict = {}

        def flush(force=False):
            nonlocal msg_item, think_item, last_flush
            if not force and time.monotonic() - last_flush < FLUSH_SECS and \
                    len(buf["text"]) + len(buf["thinking"]) < FLUSH_CHARS:
                return
            if buf["thinking"]:
                if think_item is None:
                    think_item = st.add_item(sid, turn["id"], agent, "thinking", {"text": buf["thinking"], "redacted": False,
                                                                                   "model": model})
                else:
                    st.update_item(sid, think_item["id"], append=("text", buf["thinking"]))
                buf["thinking"] = ""
            if buf["text"] and (msg_item or buf["text"].strip()):      # a reply of nothing but blanks isn't one
                if msg_item is None:
                    msg_item = st.add_item(sid, turn["id"], agent, "message", {"role": "assistant", "text": buf["text"],
                                                                                 "model": model})
                else:
                    st.update_item(sid, msg_item["id"], append=("text", buf["text"]))
                buf["text"] = ""
            last_flush = time.monotonic()

        items = st.items(sid)
        self.saw[sid] = items[-1]["seq"] if items else 0
        if self.hooks:   # a steer that came in since the hooks ran waits for the next step, and its hooks
            late = {i["id"]: i["seq"] for i in items if TR.unchecked(i) and not i.get("queued")
                    and i["seq"] >= self.hook_floor.get(sid, 0)}
            if late:
                items = [i for i in items if i["id"] not in late]
                self.saw[sid] = min(late.values()) - 1
        self.see_toolbox(session, items)
        self._other_model(sid, model)
        try:
            msgs, rail, mem = self._fitted(session, items=items)
            heavy = self._too_heavy(session, items, msgs, schemas)
            if heavy:
                raise TooHeavy(heavy)
            # the next requests start from what this one needed, so the prefix stays put
            was = st.session(sid).get("memory") or {}
            new = {k: v for k, v in (("rail", rail or None), ("images_to", mem.get("images_to"))) if v != was.get(k)}
            if was.get("learned") and (was["learned"]["model"] != model or self.known_window(model)):
                new["learned"] = None
            if new:
                st.update_memory(sid, new)
            answered, less, tried, first = False, None, "", None      # less: (shorter messages, what to keep if they work)
            while True:
                try:
                    with contextlib.closing(self.stream("turn", sid, turn["id"], model, msgs, schemas, session_id=sid,
                                                        shortened=bool(less))) as events:
                        for kind, val in events:
                            if less and not answered:
                                self._sent_less(sid, turn, model, less[1], tried == "no images")
                            answered = True
                            if cancel.is_set():
                                break
                            if kind == "text":
                                buf["text"] += val
                                said.append(val)
                            elif kind == "reasoning":
                                buf["thinking"] += val
                            elif kind == "tool_call":
                                calls.append(val)
                            elif kind == "done" and isinstance(val, dict):
                                done = val
                            flush()
                    break
                except ProviderError as e:
                    # refused for its size, or for an image? The same again (it may be a hiccup), then with less of the
                    # history or fewer images, then with no images at all: each at most once
                    if answered:      # that one went through, then broke off: its own error
                        raise
                    first = first or e
                    why, pics = M.too_long(str(e))[0], len(self.image_sizes(msgs))
                    if cancel.is_set() or why != "context" and not (pics and M.may_be_an_image(str(e))):
                        raise first
                    if not tried:
                        tried = "same"
                        continue
                    short = self.shorter(session, items, e, msgs, schemas) if why == "context" or (
                        why == "body" and pics > 1 and tried == "same") else None
                    if short and tried == "same":
                        tried, less = "less", short
                    elif pics and tried != "no images":
                        cut = [max(i.get("live_from") or i["seq"] for i in items), self.REFUSED]      # past every image there is
                        short = self.shorter(session, items, e, msgs, schemas, cut) if why == "context" else (
                            self._fitted(session, items=items, images_to=cut)[0], {})
                        if not short:
                            raise first
                        now_ = st.session(sid).get("memory") or {}
                        no, before = now_.get("images_refused"), now_.get("images_to")
                        if no and no["to"] == before:      # the second one refused: back to before the first
                            before = no["before"]
                        tried, less = "no images", (short[0], {**short[1], "images_to": cut, "images_refused": {
                            "model": model, "to": cut, "before": before}})
                    else:
                        raise first
                    msgs = less[0]
        except TooHeavy as e:
            self.failed[sid] = "error"
            st.add_item(sid, turn["id"], agent, "notice", {"kind": "info", "text": str(e)})
            return False
        except RateLimited as e:
            self.failed[sid] = "rate_limited"
            flush(force=True)
            until = (datetime.now(timezone.utc) + timedelta(seconds=e.retry_after)).isoformat(timespec="seconds")
            st.update_session(sid, {"state": "rate_limited", "backoff_until": until.replace("+00:00", "Z")})
            st.add_item(sid, turn["id"], agent, "notice", {"kind": "rate_limit", "text": str(e)})
            return False
        except ProviderError as e:
            self.failed[sid] = "error"
            flush(force=True)
            st.add_item(sid, turn["id"], agent, "notice", {"kind": "info", "text": f"provider error: {e}"})
            return False
        flush(force=True)
        if cancel.is_set():
            return False
        if not calls:
            again = self._ended_oddly(session, turn, "".join(said), done)
            if again is not None:
                return again
            return bool(self.hooks) and self._stop_hooks(session, turn, "".join(said), cancel)
        self.empty.pop(sid, None)
        if self.hooks:
            self.hooks.stop_blocks.pop(sid, None)   # Claude Code resets the continuation count on a tool call
        used = {it.get("call_id") for it in st.items(sid) if it["type"] == "tool_call"}
        recorded = [self._record_call(session, turn, c, used) for c in calls]
        self.folder_lost.discard(sid)   # from here on the model has read where it is
        for item, args, bad in recorded:
            if cancel.is_set():
                break
            if self._exec_call(session, turn, item, args, bad, cancel):
                return False   # a hook returned continue: false
        return True

    def _ended_oddly(self, session: dict, turn: dict, said: str, done: dict) -> bool | None:
        """A reply without a call ends the turn. If it ended for another reason than that the model was finished, or is empty, the
        user must hear about it, or the session just stops. None: all is well; True: ask again; False: the turn ends, and why is said."""
        sid, finish = session["id"], done.get("finish")
        why = "the provider's content filter stopped it" if finish == "content_filter" else \
            "it reached the longest reply that the model can give" if finish == "length" else \
            "the connection to the provider was lost" if done.get("broken_off") else None
        if said.strip():
            self.empty.pop(sid, None)
            if why:
                self._say(session, turn, f"The reply above isn't complete: {why}. Send a message to go on.")
                return False      # not `failed`: what came in meanwhile still gets its answer
            return None
        # did a person's words want an answer, or only a job's notice or an agent's post? Theirs may be in this turn, or have come in after the
        # last answer of the turn before; that a notice came in after them changes nothing
        live = M.live(self.store.items(sid))
        answered = max((n for n, i in enumerate(live) if i["type"] == "message" and i.get("role") == "assistant"), default=-1)
        asked = not any(i["type"] == "message" and i.get("role") == "user" or _is_input(i) or i.get("kind") == "late" for i in live) or any(
            (n > answered or i["turn"] == turn["id"]) and (i["type"] == "message" and i.get("role") == "user" or i["type"] == "notice"
                                                           and (i.get("person") or i.get("asked"))) for n, i in enumerate(live))
        if not why and not asked:      # woken by a notice, with nothing to say about it
            return None
        n = self.empty[sid] = self.empty.get(sid, 0) + 1
        if finish != "content_filter" and n < (2 if finish == "length" else EMPTY_TRIES):      # (that one costs a whole long reply each time)
            return True
        self.empty.pop(sid, None)
        self._say(session, turn, f"The model's reply was empty{f': {why}' if why else ''}{f' ({n} times in a row)' if n > 1 else ''}, so the turn "
                                 "ended here. Send a message to go on.")
        self.failed[sid] = "error"
        return False

    def _say(self, session: dict, turn: dict, text: str) -> None:
        self.store.add_item(session["id"], turn["id"], session["agent"], "notice", {"kind": "info", "text": text})

    def _other_model(self, sid: str, model: str) -> None:
        """Images that one model refused are sent to the next one again (those dropped for their size before that aren't)."""
        mem = self.store.session(sid).get("memory") or {}
        no = mem.get("images_refused")
        if no and no["model"] != model:
            self.store.update_memory(sid, {"images_refused": None, **(
                {"images_to": no["before"]} if mem.get("images_to") == no["to"] else {})})

    def _sent_less(self, sid: str, turn: dict, model: str, keep: dict, no_images: bool) -> None:
        """A request that was shortened after two refusals went through: say so, and keep what goes for the next ones."""
        if no_images:
            self.store.update_memory(sid, keep)
            self.store.add_item(sid, turn["id"], self.store.session(sid)["agent"], "notice", {
                "kind": "info", "text": f"{model} refused an image in this conversation, so the images so far are no longer "
                                        "sent. A smaller or converted copy may work."})
            return
        if keep:
            self.store.update_memory(sid, keep)
        new = (self.store.session(sid).get("memory") or {}).get("learned")
        self.store.add_item(sid, turn["id"], self.store.session(sid)["agent"], "notice", {
            "kind": "info", "text": f"{model} refused a request as too large, so it was sent with less of the history"
                                    + (" and fewer images" if keep.get("images_to") else "")
                                    + (f". Its context window counts as {new['context']} tokens in this session from now on"
                                       + (" (a guess)" if new.get("guess") else "") if new else "")})

    # ---- hooks (hooks.py) -------------------------------------------------------------------
    def _hook_notices(self, session, turn, event: str, o: H.Outcome):
        for t in o.notices:
            self.store.add_item(session["id"], turn["id"], session["agent"], "notice",
                                {"kind": "hook", "event": event, "text": t})
        if o.stop:
            self.store.add_item(session["id"], turn["id"], session["agent"], "notice",
                                {"kind": "hook", "event": event, "text": o.stop_reason})

    def _prompt_hooks(self, session: dict, turn: dict, cancel) -> bool:
        """SessionStart (first prompt this process sees for the session) and UserPromptSubmit, once per user
        message. Context is persisted on the message (hook_context); a blocked message gets hook_blocked and
        leaves the model's view. False = nothing left to answer (or continue: false)."""
        st, sid = self.store, session["id"]
        floor = self.hook_floor.get(sid, 0)
        items = M.live(st.items(sid))
        todo = [it for it in items if it["type"] == "message" and it.get("role") == "user" and it["seq"] >= floor
                and not it.get("hooks_checked")]
        for it in todo:
            ctx, first = [], sid not in self.hook_started
            if first:
                self.hook_started.add(sid)
                src = "resume" if any(i["type"] == "message" and i.get("role") == "assistant" for i in items) \
                    else "startup"
                o = self.hooks.run(session, "SessionStart", {"source": src, "model": session["model"]}, src,
                                   cancel.is_set)
                o.stop = False   # SessionStart can't stop anything
                self._hook_notices(session, turn, "SessionStart", o)
                ctx += [H.reminder("SessionStart", c) for c in o.context]
            o = self.hooks.run(session, "UserPromptSubmit", {"prompt": it["text"]}, None, cancel.is_set)
            if cancel.is_set() and not o.blocked:   # the hook may have been cut off: the next turn asks it again
                if first:
                    self.hook_started.discard(sid)
                return False
            self._hook_notices(session, turn, "UserPromptSubmit", o)
            patch: dict = {"hooks_checked": True}
            if o.blocked:
                patch["hook_blocked"] = o.reason
                st.add_item(sid, turn["id"], session["agent"], "notice",
                            {"kind": "hook", "event": "UserPromptSubmit",
                             "text": f"UserPromptSubmit hook blocked this message: {o.reason}"})
            else:
                ctx += [H.reminder("UserPromptSubmit", c) for c in o.context]
            if ctx:
                patch["hook_context"] = ctx
            st.update_item(sid, it["id"], patch=patch)
            if o.stop or cancel.is_set():
                return False
        if not todo:
            return True
        # live() drops blocked messages: is there anything left in this turn for the model to answer?
        left = [it for it in M.live(st.items(sid)) if it["seq"] >= floor]
        if any((it["type"] in ("message", "tool_call", "tool_result") and it["turn"] == turn["id"]) or _is_input(it) and (not it.get("along") or it.get("person"))
               or (it["type"] == "message" and it.get("role") == "user") for it in left):
            return True
        for it in left:   # what it points at was blocked, so it goes too
            if it["type"] == "notice" and it.get("kind") == "late" and it["turn"] == turn["id"]:
                st.update_item(sid, it["id"], patch={"hook_blocked": "the message was blocked"})
        return False

    def _stop_hooks(self, session: dict, turn: dict, said: str, cancel) -> bool:
        """Stop hooks when the model ends its turn. True = a hook sent it back to work (its reason becomes a
        user-role message marked hook_feedback: "Stop")."""
        sid = session["id"]
        n = self.hooks.stop_blocks.get(sid, 0)
        o = self.hooks.run(session, "Stop", {"stop_hook_active": n > 0, "last_assistant_message": said}, None,
                           cancel.is_set)
        self._hook_notices(session, turn, "Stop", o)
        if o.stop or cancel.is_set() or not (o.blocked or o.context):
            return False
        if n >= H.STOP_BLOCK_CAP:
            self.store.add_item(sid, turn["id"], session["agent"], "notice", {
                "kind": "hook", "event": "Stop", "text": f"Stop hooks continued the turn {n} times in a row; ending it"})
            return False
        self.hooks.stop_blocks[sid] = n + 1
        parts = (["Stop hook feedback:\n" + "\n".join(o.feedback)] if o.blocked else []) + \
            [H.reminder("Stop", c) for c in o.context]
        self.store.add_item(sid, turn["id"], session["agent"], "message", {
            "role": "user", "text": "\n\n".join(parts), "attachments": [], "context_view": None,
            "hook_feedback": "Stop", "hooks_checked": True})
        return True

    def _record_call(self, session: dict, turn: dict, c: dict, used: set | None = None):
        st, sid, agent = self.store, session["id"], session["agent"]
        name = c["name"]
        try:
            args = json.loads(c["arguments"] or "{}")
            if not isinstance(args, dict):
                raise ValueError("arguments must be an object")
        except ValueError as e:
            args, bad = {"_raw": c["arguments"]}, f"invalid JSON arguments: {e}"
        else:
            bad = None if name in T.TOOLS or name in SESSION_TOOLS or (self.wiki and name in WIKI_TOOLS) \
                or (self.board and name in B.BOARD_TOOLS) \
                or (self.pewter and name in PW.PEWTER_TOOLS) \
                or (self.packs and name in ("open_pack", "pack_call")) \
                else f"unknown tool {name!r}"
        # some providers reuse ids across turns (call_0, functions.x:0); history pairs results by id, so keep ours unique
        call_id = c["id"] or f"call_{time.time_ns()}"
        if used is None:
            used = {it.get("call_id") for it in st.items(sid) if it["type"] == "tool_call"}
        if call_id in used:   # renumber in the provider's own format (Kimi expects functions.<name>:<n>)
            m = re.fullmatch(r"(.*?)(\d+)", call_id)
            stem, k = (m.group(1), int(m.group(2)) + 1) if m else (call_id + "x", 2)
            while f"{stem}{k}" in used:
                k += 1
            call_id = f"{stem}{k}"
        used.add(call_id)
        c["id"] = call_id
        item = st.add_item(sid, turn["id"], agent, "tool_call", {
            "call_id": call_id, "tool": name, "args": args,
            "args_canonical": json.dumps(args, sort_keys=True, ensure_ascii=False),
            "risk": T.risk_flags(*PK.resolve(self.packs, name, args)[:2]), "status": "pending"})
        return item, args, bad

    def _wiki_actor(self, session) -> dict | None:
        """The agent participant (its id/kind decide ownership), plus this session for attribution."""
        p = self.store.participant(session["agent"])
        if not p:
            return None
        return {**p, "session": session["id"], "session_handle": self.store.session_handle(session["id"]),
                "model": session.get("model")}

    def _moved(self, session: dict, to: str) -> tuple[dict, dict, str, str]:
        """The session's next call starts in the folder `to` ("" = sent back to the session's own). -> (for the result item, for the session:
        to be stored together; for the summary, which stays when the output is elided; the line that tells the model)"""
        home = session["placement"]["path"]
        if not to:   # the model didn't ask for this: what else it has already written was meant for the other folder
            self.folder_lost.add(session["id"])
        to = to or home
        session["cwd"] = None if to == home else to
        name = T.folder_name(to)
        return ({"cwd_after": to}, {"cwd": session["cwd"]}, f"; now in {name}",
                f"[ligand: now in {name}{' (the session folder)' if to == home else ''}; the next commands and relative paths start here]")

    @staticmethod
    def _starts_here(name: str, args: dict) -> bool:
        """Does it matter to this call which folder is the current one?"""
        if name == "bash":
            c = str(args.get("command") or "")   # `cd <absolute> && ...` goes there or does nothing, if nothing in it runs regardless
            return not (re.match(r"""\s*cd\s+["']?(?:/|~/)[^;&|\n]*&&""", c)
                        and not re.search(r"[;\n]|\|\||(?<!&)&(?!&)|\bcd\s+-|OLDPWD|~-", re.sub(r"\d?>&\d|&>", "", c)))
        path = str(args.get("path") or "")
        return name in ("read_file", "write_file", "edit_file", "view_image") and not (path == "~" or path.startswith(("/", "~/")))

    def _exec_call(self, session, turn, item, args, bad, cancel) -> bool:
        """Run one recorded call. True = a hook asked to end the turn (continue: false)."""
        st, sid, agent = self.store, session["id"], session["agent"]
        call_id, name = item["call_id"], item["tool"]
        via = args if name == "pack_call" else None   # what the model sent; from here on it is the call it stands for
        if not bad:
            name, args, bad = PK.resolve(self.packs, name, args)
        if bad:
            if name == "bash":   # nobody knows whether it would have gone somewhere
                self.folder_lost.add(sid)
            st.update_item(sid, item["id"], patch={"status": "error"})
            st.add_item(sid, turn["id"], agent, "tool_result", {"call_id": call_id, "ok": False, "summary": bad.split("\n")[0],
                                                                "text": bad, "body_ref": None})
            return False
        if sid in self.folder_lost and self._starts_here(name, args):
            st.update_item(sid, item["id"], patch={"status": "error"})
            st.add_item(sid, turn["id"], agent, "tool_result", {
                "call_id": call_id, "ok": False, "summary": "not done: the folder may not be the one you expected", "body_ref": None,
                "text": "not done: you wrote this call before you could see that the current folder may not be the one you expected (see the "
                        "results above). If you still want it, make it again."})
            return False
        session["cwd"] = st.session(sid).get("cwd")   # an earlier call of this turn may have moved it
        ran_in = {"cwd": H.folder_of(session)}
        pre = None
        if self.hooks:
            pre, new_args = self.hooks.pre_tool(session, name, args, call_id, cancel.is_set)
            self._hook_notices(session, turn, "PreToolUse", pre)
            if pre.blocked:   # exit 2 / deny: the model gets the reason as the tool's error
                st.update_item(sid, item["id"], patch={"status": "denied", "denied_by": "hook",
                                                       "denied_reason": pre.reason, **ran_in})
                text = "\n\n".join([pre.reason] + [H.reminder(f"PreToolUse:{H.cc_name(name)}", c) for c in pre.context])
                moved, patch, where = {}, None, ""
                if name == "bash" and not args.get("background") and T.CD.search(str(args.get("command") or "")):
                    self.folder_lost.add(sid)
                if session["cwd"]:   # the folder may be why, and then `cd` out of it would be refused as well
                    moved, patch, where, line = self._moved(session, "")
                    text += "\n" + line
                st.add_item(sid, turn["id"], agent, "tool_result", {"call_id": call_id, "ok": False,
                                                                    "summary": pre.reason[:300] + where, "text": text,
                                                                    "body_ref": None, **moved}, patch)
                return pre.stop
            if cancel.is_set():   # Stop may have cut the hook off before it could say no: the call isn't run
                return pre.stop
            if new_args is not None:   # updatedInput: run with the hook's args; the model's own stay in `args`
                args = new_args
                st.update_item(sid, item["id"], patch={"hook_args": {"pack": via.get("pack"), "tool": name, "args": args} if via else args})
        st.update_item(sid, item["id"], patch={"status": "running", "hooks_passed": True, **ran_in})
        t0 = time.monotonic()
        ctx = self.tool_ctx(session, cancelled=cancel.is_set)
        try:
            if name == "bash" and args.get("background"):
                res = self.jobs.start(session, args.get("command"), call_id)
            elif name in SESSION_TOOLS:
                res = SESSION_TOOLS[name][1](self, session, **args)
            elif name == "open_pack":
                res = PK.open_pack(self.packs, **args)
            elif name in WIKI_TOOLS:
                res = WIKI_TOOLS[name][1](self.wiki, self._wiki_actor(session), **args)
            elif name in B.BOARD_TOOLS:
                res = B.BOARD_TOOLS[name][1](self.board, session, turn=turn["id"], **args)
            elif name in PW.PEWTER_TOOLS:   # not the worker, not a sandbox: the token stays with this process
                pw_args = dict(args)
                file_data = None
                file_err = None
                if name == "pewter_post" and "file" in pw_args:
                    raw_path = pw_args.pop("file")
                    if raw_path is not None:
                        if not isinstance(raw_path, str) or not raw_path.strip():
                            file_err = T.ToolResult(False, "file must be a non-empty path", "bad file")
                        else:
                            # Read bytes via the session executor (worker uid + bwrap sandbox / VM), never as the ligand server user.
                            rf = self.executor("read_image", {"path": raw_path.strip(), "max_bytes": PW.UPLOAD_MAX,
                                                              "who": "pewter_post"}, ctx)
                            if not rf.ok:
                                file_err = T.ToolResult(False, rf.text, rf.summary or "bad file", cwd=rf.cwd)
                            else:
                                import base64 as _b64
                                d = json.loads(rf.text)
                                raw_bytes = _b64.b64decode(d["b64"])
                                if not raw_bytes:
                                    file_err = T.ToolResult(False, f"{d['path']} is empty", "empty file")
                                else:
                                    file_data = (PW.safe_filename(d["path"]), raw_bytes)
                if file_err is not None:
                    res = file_err
                elif name == "pewter_fetch":
                    res = _pewter_fetch(self, session, **pw_args)
                elif name == "pewter_post":
                    res = PW.PEWTER_TOOLS[name][1](self.pewter, session, _file_data=file_data, **pw_args)
                else:
                    res = PW.PEWTER_TOOLS[name][1](self.pewter, session, **pw_args)
            else:
                res = self.executor(name, args, ctx)
        except T.FolderGone as e:   # (from a worker in this process)
            res = T.gone(e)
        except TypeError as e:
            res = T.ToolResult(False, f"bad arguments: {e}", "bad arguments")
        except Exception as e:  # noqa: BLE001 - every tool failure goes back to the model
            res = T.ToolResult(False, f"{type(e).__name__}: {e}", "error")
        res.text, res.summary = clean(res.text), clean(res.summary)
        body_ref, text, spill = None, res.text, None
        raw = res.text.encode()
        no_file = {*SESSION_TOOLS, *WIKI_TOOLS, *B.BOARD_TOOLS, *PW.PEWTER_TOOLS, "open_pack"}
        if SPILL_MIN < len(raw) < 3_500_000 and name not in no_file:  # worker line cap 4 MB
            try:   # in the session's spill dir: ligand's own, read-only inside a sandbox (tools.spill_write)
                w = self.executor("spill_write", {"dir": f"{self.jobs.root}/{_safe(sid)}/spill",
                                                  "name": f"{_spill_name(call_id)}.txt", "content": res.text},
                                  T.Ctx(cwd="/"))
                spill = w.text if w.ok else None
            except Exception:  # noqa: BLE001 - a failed spill only costs the file pointer
                spill = None
        numbered = name == "read_file" and res.ok
        shape = SH.describe(res.text, numbered) if len(raw) > SPILL_MIN and name not in no_file else None
        limit = T.BASH_INLINE if name == "bash" else T.INLINE_LIMIT
        if len(raw) > limit:
            where = f"the file {spill}" if spill else f"session_recall(call_id={call_id!r}, offset=...)"
            # more of the start than of the end, but always both: test summaries and tracebacks end at the bottom
            short = SH.preview(res.text, where, *((4000, 4000) if name == "bash" else (limit * 3 // 8, limit // 8)), numbered)
            if len(short.encode()) < len(raw):
                text, body_ref = short, st.put_blob(raw)
        extra, stop = [], bool(pre and pre.stop)
        if pre:
            extra += [H.reminder(f"PreToolUse:{H.cc_name(name)}", c) for c in pre.context]
        if self.hooks and res.ok and not cancel.is_set():   # Claude Code runs PostToolUse after successful calls
            post = self.hooks.post_tool(session, name, args, call_id, res, int((time.monotonic() - t0) * 1000),
                                        cancel.is_set)
            self._hook_notices(session, turn, "PostToolUse", post)
            extra += post.feedback + [H.reminder(f"PostToolUse:{H.cc_name(name)}", c) for c in post.context]
            stop = stop or post.stop
        if extra:   # hook output rides along with the result the model sees
            text = "\n\n".join([text] + extra)
        moved, patch = {}, None
        if res.cwd is not None and (res.cwd or session["cwd"]):
            moved, patch, where, line = self._moved(session, res.cwd)
            text = f"{text.rstrip()}\n{line}".lstrip()
            res.summary += where
        elif res.unsure or (name == "bash" and res.summary == "bad arguments"):   # still in the old folder: an `rm -rf *` in the same reply was written for the new one
            self.folder_lost.add(sid)
        st.update_item(sid, item["id"], patch={"status": "done" if res.ok else "error"})
        st.add_item(sid, turn["id"], agent, "tool_result", {"call_id": call_id, "ok": res.ok, "summary": res.summary,
                                                            "text": text, "body_ref": body_ref, "spill": spill,
                                                            "bytes": len(raw), **moved, **({"shape": shape} if shape else {}),
                                                            **({"attachments": res.attachments} if res.attachments else {})}, patch)
        return stop
