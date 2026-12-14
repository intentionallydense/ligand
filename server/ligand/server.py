"""HTTP API + SSE (docs/wire.md, sessions subset). Stdlib only, like personal-app.

Auth: `Authorization: Bearer lgk_...` -> participant; `actor` is always the caller, never taken from the body.
State-changing requests also need `X-Ligand: 1` (cheap CSRF guard for browser clients).
"""
from __future__ import annotations

import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .loop import Runner
from .store import Store, new_id, now

SSE_PAGE = 500
HEARTBEAT = 15.0


class Api:
    def __init__(self, store: Store, runner: Runner, models: list[dict]):
        self.store, self.runner, self.models = store, runner, models
        self.routes = [
            ("GET", r"/api/models", self.get_models),
            ("GET", r"/api/participants", self.get_participants),
            ("GET", r"/api/sessions", self.list_sessions),
            ("POST", r"/api/sessions", self.create_session),
            ("GET", r"/api/sessions/(ses_\w+)", self.get_session),
            ("PATCH", r"/api/sessions/(ses_\w+)", self.patch_session),
            ("GET", r"/api/sessions/(ses_\w+)/items", self.get_items),
            ("POST", r"/api/sessions/(ses_\w+)/input", self.post_input),
            ("POST", r"/api/sessions/(ses_\w+)/interrupt", self.post_interrupt),
        ]

    # each handler: (me, body, query, *groups) -> (status, json)
    def get_models(self, me, body, q):
        return 200, {"models": self.models}

    def get_participants(self, me, body, q):
        return 200, {"participants": self.store.participants()}

    def _visible(self, me, s):
        return me["kind"] == "human" or me["id"] in s["participants"] or me["id"] == s["agent"]

    def list_sessions(self, me, body, q):
        out = [s for s in self.store.sessions() if self._visible(me, s)]
        if "state" in q:
            out = [s for s in out if s["state"] == q["state"][0]]
        return 200, {"sessions": out}

    def create_session(self, me, body, q):
        if me["kind"] != "human":
            return 403, {"error": "only humans create sessions in v0"}
        agent = self.store.participant(body.get("agent", ""))
        if not agent or agent["kind"] != "agent":
            return 400, {"error": "agent must name an agent participant"}
        model = body.get("model") or self.models[0]["id"]
        if model not in {m["id"] for m in self.models}:
            return 400, {"error": f"unknown model {model}"}
        pl = body.get("placement") or {}
        path = os.path.realpath(os.path.expanduser(pl.get("path", "")))
        if pl.get("kind") != "tin" or not os.path.isdir(path):
            return 400, {"error": "v0 supports placement {kind:'tin', path:<existing dir>} only"}
        t = now()
        s = {"id": new_id("ses"), "title": body.get("title") or "untitled", "owner": me["id"],
             "participants": sorted({me["id"], agent["id"]}), "agent": agent["id"], "model": model,
             "placement": {"kind": "tin", "path": path}, "workspace_status": None,
             "mode": "bypass", "grants": [], "state": "idle", "backoff_until": None, "taint": False,
             "created": t, "updated": t}
        return 201, self.store.create_session(s, me["id"])

    def get_session(self, me, body, q, sid):
        s = self.store.session(sid)
        if not s or not self._visible(me, s):
            return 404, {"error": "no such session"}
        return 200, {"session": s, "items": self.store.items(sid)[-200:]}

    def patch_session(self, me, body, q, sid):
        s = self.store.session(sid)
        if not s or not self._visible(me, s):
            return 404, {"error": "no such session"}
        if self.runner.busy(sid):
            return 409, {"error": "session is running; change it between turns"}
        patch = {k: body[k] for k in ("title", "model") if k in body}
        if "model" in patch and patch["model"] not in {m["id"] for m in self.models}:
            return 400, {"error": "unknown model"}
        return 200, self.store.update_session(sid, patch, actor=me["id"])

    def get_items(self, me, body, q, sid):
        s = self.store.session(sid)
        if not s or not self._visible(me, s):
            return 404, {"error": "no such session"}
        return 200, {"items": self.store.items(sid, after=int(q.get("after", ["0"])[0]))}

    def post_input(self, me, body, q, sid):
        s = self.store.session(sid)
        if not s or not self._visible(me, s):
            return 404, {"error": "no such session"}
        text = (body.get("text") or "").strip()
        cid = body.get("client_id")
        if not text or not cid:
            return 400, {"error": "need text and client_id"}
        prior = self.store.turn_by_client_id(sid, cid)
        if prior:
            return 200, {"turn": prior, "duplicate": True}
        if self.runner.busy(sid):
            return 409, {"error": "a turn is already running"}
        turn = self.store.create_turn({"id": new_id("trn"), "session": sid, "actor": me["id"], "client_id": cid,
                                       "started": now(), "ended": None})
        self.store.add_item(sid, turn["id"], me["id"], "message",
                            {"role": "user", "text": text, "attachments": [],
                             "context_view": body.get("context_view")})
        if me["id"] != s["agent"]:
            self.runner.start_turn(sid, turn)
        return 202, {"turn": turn}

    def post_interrupt(self, me, body, q, sid):
        s = self.store.session(sid)
        if not s or not self._visible(me, s):
            return 404, {"error": "no such session"}
        return 200, {"interrupted": self.runner.interrupt(sid)}


def make_handler(api: Api):
    store = api.store

    class H(BaseHTTPRequestHandler):
        server_version = "ligand/0.1"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # quiet; the event log is the record
            pass

        def _send(self, code: int, obj) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _me(self):
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                return None
            return store.participant_by_key(auth[7:].strip())

        def _dispatch(self, method: str):
            u = urlparse(self.path)
            me = self._me()
            if not me:
                return self._send(401, {"error": "unauthorized"})
            if method != "GET" and self.headers.get("X-Ligand") != "1":
                return self._send(403, {"error": "missing X-Ligand: 1"})
            q = parse_qs(u.query)
            if method == "GET" and u.path == "/api/events":
                return self._sse(me, q)
            body = {}
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                if n > 2_000_000:
                    return self._send(413, {"error": "body too large"})
                try:
                    body = json.loads(self.rfile.read(n))
                except ValueError:
                    return self._send(400, {"error": "invalid JSON"})
            for m, pat, fn in api.routes:
                mt = re.fullmatch(pat, u.path)
                if m == method and mt:
                    code, obj = fn(me, body, q, *mt.groups())
                    return self._send(code, obj)
            return self._send(404, {"error": "not found"})

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def do_PATCH(self):
            self._dispatch("PATCH")

        def _sse(self, me, q):
            sid = (q.get("session") or [None])[0]
            if sid:
                s = store.session(sid)
                if not s or not api._visible(me, s):
                    return self._send(404, {"error": "no such session"})
            last = self.headers.get("Last-Event-ID") or (q.get("after") or ["0"])[0]
            try:
                cursor = int(last)
            except ValueError:
                cursor = 0
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True
            visible: dict[str, bool] = {}
            try:
                while True:
                    top = store.last_seq  # everything <= top is committed, so the query below sees it
                    evs = store.events_after(cursor, session=sid, limit=SSE_PAGE)
                    for seq, typ, ses, data in evs:
                        cursor = seq
                        if ses and not sid:
                            if ses not in visible:
                                s = store.session(ses)
                                visible[ses] = bool(s and api._visible(me, s))
                            if not visible[ses]:
                                continue
                        if not ses and typ != "participant.created":
                            continue
                        self.wfile.write(f"id: {seq}\nevent: {typ}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                                         .encode())
                    self.wfile.flush()
                    if len(evs) == SSE_PAGE:
                        continue
                    cursor = max(cursor, top)
                    if not store.wait_for(cursor, HEARTBEAT):
                        self.wfile.write(b": hb\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                return

    return H


def serve(store: Store, runner: Runner, models: list[dict], host: str, port: int) -> ThreadingHTTPServer:
    api = Api(store, runner, models)
    httpd = ThreadingHTTPServer((host, port), make_handler(api))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True, name="http").start()
    return httpd
