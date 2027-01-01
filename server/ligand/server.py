"""HTTP API + SSE (docs/wire.md, sessions subset). Stdlib only, like personal-app.

Auth: `Authorization: Bearer lgk_...` -> participant; `actor` is always the caller, never taken from the body.
State-changing requests also need `X-Ligand: 1` (cheap CSRF guard for browser clients).
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from urllib.parse import unquote

from . import agy as AGY
from . import claude_code as CC
from . import context as CX
from . import media
from . import memory as M
from . import switch as SW
from . import vmjobs as VJS
from . import search as S
from .loop import Runner
from .wiki import WikiError
from .board import BoardError
from .swarm import SwarmError
from . import skills as SK
from .previews import Previews, cookies
from .project import ProjectError
from .loop import NOTES_MAX
from .store import Store, clean, new_id, now

SSE_PAGE = 500
WEB_DIR = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "..", "web"))
COOKIE = "ligand_login"      # over https "__Host-ligand_login", which no other name under the domain can set
OLD_COOKIE = "ligand_key"      # held the key itself; only cleared now
UNTITLED = "New session"
SANDBOXES_OFF = SW.SANDBOXES_OFF
HEARTBEAT = 15.0


class Api:
    def __init__(self, store: Store, runner: Runner, models: list[dict]):
        self.store, self.runner, self.models = store, runner, models
        self.search = S.Index(store)
        self.previews: Previews | None = None      # config `previews`
        from .pewter_wake import Wake
        self.wake = Wake(self)
        if runner.pewter:
            runner.idle_hooks.append(self.wake.turn_ended)
            runner.vm_hooks = [*getattr(runner, "vm_hooks", []), self.wake.vm_finished]
            runner.vm_resize_hooks = [*getattr(runner, "vm_resize_hooks", []), self.wake.vm_resized]
            runner.pewter.on_post, runner.pewter.spawn = self.wake.member_posted, self.wake.spawn_peer   # #jobs crews
            runner.pewter.end = self.wake.end_peer
            runner.pewter.create_repo = self.wake.create_repo
            runner.vm_gone_hooks = [*getattr(runner, "vm_gone_hooks", []), self.wake.crew_leaves]      # job accounts
            runner.vm_peer_hooks = [*getattr(runner, "vm_peer_hooks", []), self.wake.accounts.leave]
            runner.pewter.on_account_failed, runner.pewter.on_account_use = self.wake.accounts.failed, self.wake.accounts.ready
            self.wake.accounts.sweep()
        self.routes = [
            ("GET", r"/api/models", self.get_models),
            ("GET", r"/api/connections", self.get_connections),
            ("GET", r"/api/participants", self.get_participants),
            ("GET", r"/api/me", self.get_me),
            ("GET", r"/api/sessions", self.list_sessions),
            ("POST", r"/api/sessions", self.create_session),
            ("GET", r"/api/sessions/(ses_\w+)", self.get_session),
            ("PATCH", r"/api/sessions/(ses_\w+)", self.patch_session),
            ("GET", r"/api/sessions/(ses_\w+)/items", self.get_items),
            ("POST", r"/api/sessions/(ses_\w+)/input", self.post_input),
            ("POST", r"/api/sessions/(ses_\w+)/interrupt", self.post_interrupt),
            ("GET", r"/api/sessions/(ses_\w+)/context", self.get_context),
            ("POST", r"/api/sessions/(ses_\w+)/fold", self.post_fold),
            ("PATCH", r"/api/sessions/(ses_\w+)/recalls/(itm_\w+)", self.patch_recall),
            ("POST", r"/api/sessions/(ses_\w+)/pins/(itm_\w+)", self.post_pin),
            ("DELETE", r"/api/sessions/(ses_\w+)/pins/(itm_\w+)", self.delete_pin),
            ("POST", r"/api/sessions/(ses_\w+)/elided/([^/]+)/restore", self.post_restore),
            ("DELETE", r"/api/sessions/(ses_\w+)/elided/([^/]+)/restore", self.delete_restore),
            ("DELETE", r"/api/sessions/(ses_\w+)/queued/(itm_\w+)", self.delete_queued),
            ("GET", r"/api/usage", self.get_usage),
            ("GET", r"/api/search", self.get_search),
            ("GET", r"/api/sessions/(ses_\w+)/jobs/(job_\w+)", self.get_job),
            ("GET", r"/api/sessions/(ses_\w+)/diff", self.get_diff),
            ("POST", r"/api/sessions/(ses_\w+)/merge", self.post_merge),
            ("POST", r"/api/sessions/(ses_\w+)/discard", self.post_discard),
            ("POST", r"/api/sessions/(ses_\w+)/sandbox", self.post_sandbox),
            ("POST", r"/api/sessions/(ses_\w+)/vm/finish", self.post_vm_finish),
            ("POST", r"/api/sessions/(ses_\w+)/vm/resize", self.post_vm_resize),
            ("GET", r"/api/vm/hosts-key", self.get_vm_hosts_key),
            ("POST", r"/api/sessions/(ses_\w+)/previews/(\d{1,5})/ticket", self.preview_ticket),
            ("GET", r"/api/pending-merges", self.pending_merges),
            ("POST", r"/api/sessions/(ses_\w+)/jobs/(job_\w+)/kill", self.kill_job),
            ("GET", r"/api/fs/dirs", self.fs_dirs),
            ("GET", r"/api/projects", self.projects),
            ("GET", r"/api/wiki/index", self.wiki_index),
            ("GET", r"/api/wiki/recent", self.wiki_recent),
            ("POST", r"/api/wiki/pages", self.wiki_create),
            ("GET", r"/api/wiki/pages/([^/]+)/history", self.wiki_history),
            ("GET", r"/api/wiki/pages/([^/]+)/diff", self.wiki_diff),
            ("GET", r"/api/wiki/pages/([^/]+)", self.wiki_page),
            ("PATCH", r"/api/wiki/pages/([^/]+)", self.wiki_patch),
            ("POST", r"/api/wiki/pages/([^/]+)/move", self.wiki_move),
            ("POST", r"/api/wiki/talk/([^/]+)", self.wiki_talk),
            ("GET", r"/api/board/threads", self.board_threads),
            ("GET", r"/api/board/threads/(\d{1,15})", self.board_thread),
            ("POST", r"/api/board/threads/(\d{1,15})/seen", self.board_seen),
            ("GET", r"/api/board/search", self.board_search),
            ("GET", r"/api/board/posts", self.board_posts),
            ("POST", r"/api/board/posts", self.board_post),
            ("GET", r"/api/swarms", self.list_swarms),
            ("POST", r"/api/swarms", self.start_swarm),
            ("POST", r"/api/pewter/wake", self.pewter_wake),
            ("GET", r"/api/pewter/projects", self.pewter_projects),
            ("GET", r"/api/pewter/dirs", self.pewter_dirs),
            ("GET", r"/api/swarms/(swm_\w+)", self.get_swarm),
            ("POST", r"/api/swarms/(swm_\w+)/(pause|resume|end)", self.change_swarm),
            # system prompt: base text (DB), house rules + project instructions (real files, via the worker)
            ("GET", r"/api/prompt/base", self.get_base_prompt),
            ("PUT", r"/api/prompt/base", self.put_base_prompt),
            ("GET", r"/api/prompt/house", self.get_house_rules),
            ("PUT", r"/api/prompt/house", self.put_house_rules),
            ("GET", r"/api/skills", self.get_skills),
            ("GET", r"/api/skills/file", self.get_skill_file),
            ("POST", r"/api/skills/approve", self.approve_skill),
            ("POST", r"/api/skills/revoke", self.revoke_skill),
            ("GET", r"/api/sessions/(ses_\w+)/prompt", self.get_assembled),
            ("GET", r"/api/sessions/(ses_\w+)/project-files", self.get_project_files),
            ("PUT", r"/api/sessions/(ses_\w+)/project-files", self.put_project_file),
            ("GET", r"/api/sessions/(ses_\w+)/project-stale", self.get_stale),
            ("GET", r"/api/sessions/(ses_\w+)/project-proposals", self.list_session_proposals),
            ("POST", r"/api/sessions/(ses_\w+)/project-state", self.run_state_pass),
            ("GET", r"/api/project-proposals", self.list_proposals),
            ("GET", r"/api/project-proposals/(prp_\w+)", self.get_proposal),
            ("POST", r"/api/project-proposals/(prp_\w+)/(accept|dismiss|revert)", self.decide_proposal),
        ]

    def pewter_wake(self, me, body, q):
        """The Pewter waker: start or resume a session for `@ligand:<project>` (pewter_wake.py, docs/pewter.md)."""
        return self.wake.handle(me, body)

    def _pewter_picker(self, me):
        """The #jobs folder picker: Pewter's bridge (control key) or the owner. Power (>= 100 for dirs) is the bridge's to
        check: ligand doesn't know who clicked."""
        if me.get("trust") != "pewter-control" and not self._is_owner(me):
            return 403, {"error": "only Pewter's #jobs bridge or the owner"}
        if self.runner.pewter is None or not self.runner.pewter.projects:
            return 503, {"error": "Pewter wakes aren't set up here (config pewter.projects)"}
        return None

    def pewter_projects(self, me, body, q):
        no = self._pewter_picker(me)
        if no:
            return no
        _, m = self.get_models(me, body, q)
        from .vmjobs import sizes as vm_sizes
        conf = getattr(getattr(self.runner, "vmjobs", None), "conf", None)
        return 200, {"projects": self.wake.projects(), "backends": m["backends"],
                     **({"vm_sizes": vm_sizes(conf)} if isinstance(conf, dict) else {})}

    def pewter_dirs(self, me, body, q):
        from .pewter_wake import Refused
        no = self._pewter_picker(me)
        if no:
            return no
        try:
            return 200, self.wake.dirs(self._q(q, "path", "") or "")
        except Refused as e:
            return 400, {"error": str(e)}

    def get_me(self, me, body, q):
        return 200, {"participant": me, "features": {"sandboxes": self.runner.sandboxes}}

    # ---- prompt files & project state (docs/wire.md "System prompt") -----------------------------------------
    @property
    def project(self):
        return self.runner.project

    def _is_owner(self, me) -> bool:
        o = self.project.owner()
        return bool(o and me["kind"] == "human" and me["id"] == o["id"])

    def _session_for(self, me, sid):
        s = self.store.session(sid)
        return s if s and self._visible(me, s) else None

    def get_base_prompt(self, me, body, q):
        return 200, {**self.project.base(), "editable_by_viewer": self._is_owner(me)}

    def put_base_prompt(self, me, body, q):
        """{text, base_sha}: text null resets to the default. Owner only; 409 if base_sha isn't current."""
        if not self._is_owner(me):
            return 403, {"error": "only the owner of this ligand can edit the base prompt"}
        text = body.get("text")
        if not (text is None or isinstance(text, str) and len(text) <= 100_000):
            return 400, {"error": "text must be a string (at most 100000 chars) or null"}
        from .project import BASE_KEY
        with self.store.lock:   # read-compare-write as one step
            cur = self.project.base()
            if body.get("base_sha") != cur["sha"]:
                return 409, {"error": "the base prompt changed; reload and retry", "current": cur}
            self.store.set_setting(BASE_KEY, None if text is None else {"text": text}, actor=me["id"],
                                   event={"kind": "base"}, event_type="prompt.updated")
        return 200, {**self.project.base(), "editable_by_viewer": True}

    def get_house_rules(self, me, body, q):
        f = self.project.call("read_text", {"path": self.project.house_path})
        return 200, {**f, "editable_by_viewer": self._is_owner(me)}

    def _cas_write(self, path, body, house=False):
        text = body.get("text")
        if not isinstance(text, str) or len(text.encode()) > 1_000_000:
            return None, (400, {"error": "text must be a string of at most 1 MB"})
        r = self.project.call("write_text", {"path": path, "content": text, "base_sha": body.get("base_sha"),
                                             "allow_symlink": house})   # house rules may live in a dotfiles repo
        if not r["ok"]:
            return None, (409, {"error": "the file changed since you loaded it; reload and retry",
                                "current": r["current"]})
        return r["sha"], None

    def put_house_rules(self, me, body, q):
        """{text, base_sha (null = file must not exist yet)}. Owner only."""
        if not self._is_owner(me):
            return 403, {"error": "only the owner of this ligand can edit the house rules"}
        sha, err = self._cas_write(self.project.house_path, body, house=True)
        if err:
            return err
        self.store.emit("prompt.updated", {"kind": "house", "path": self.project.house_path, "sha": sha}, actor=me["id"])
        return 200, {**self.project.call("read_text", {"path": self.project.house_path}), "editable_by_viewer": True}

    def _skills_for(self, me, sid):
        """(session or None, error): the skills of a session's project are for those who can see the session."""
        s = self._session_for(me, sid) if sid else None
        return s, (404, {"error": "no such session"}) if sid and not s else None

    def get_skills(self, me, body, q):
        s, err = self._skills_for(me, self._q(q, "session"))
        if err:
            return err
        packs = [{"name": p.name, "about": p.about, "tools": [{"name": n, "description": t[0]["function"]["description"]}
                                                                for n, t in p.tools.items()]} for p in self.runner.packs.values()]
        return 200, {"skills": self.project.skills(s), "packs": packs, "home": SK.HOME, "editable_by_viewer": self._is_owner(me)}

    def get_skill_file(self, me, body, q):
        s, err = self._skills_for(me, self._q(q, "session"))
        if err:
            return err
        d, path = self._q(q, "dir"), self._q(q, "path")
        k = next((x for x in self.project.skills(s) if x["dir"] == d), None)
        if not k or path not in {f["path"] for f in k["files"]}:
            return 404, {"error": "no such file in a skill"}
        f = self.project.call("skill_file", {"dir": d, "path": path})
        want = self._q(q, "sha")
        if want and f["sha"] != want:      # else someone could look at one file and approve another
            return 409, {"error": "the file changed since the list was read; load it again"}
        return 200, {**f, "path": path}

    def approve_skill(self, me, body, q):
        """{dir, sha, session?}: the skill may be in prompts, as it is now. Owner only; 409 if it is no longer as `sha` says."""
        if not self._is_owner(me):
            return 403, {"error": "only the owner of this ligand can approve skills"}
        s, err = self._skills_for(me, body.get("session"))
        return err or self.project.approve_skill(s, body.get("dir"), body.get("sha"), me)

    def revoke_skill(self, me, body, q):
        if not self._is_owner(me):
            return 403, {"error": "only the owner of this ligand can revoke skills"}
        return self.project.revoke_skill(body.get("dir"), me)

    def get_assembled(self, me, body, q, sid):
        """Exactly what the model sees: during a turn, that turn's snapshot; between turns, a fresh read
        (what the next turn will see)."""
        s = self._session_for(me, sid)
        if not s:
            return 404, {"error": "no such session"}
        live = self.runner.busy(sid)
        snap = self.project.snapshot(s) if live else self.project.load(s)
        msgs = self.runner.messages(s)
        return 200, {"session": sid, "live_turn": live, "system": msgs[0]["content"], "messages": msgs,
                     "tools": self.runner.tool_schemas(), "context": self.project.describe(snap)}

    def get_project_files(self, me, body, q, sid):
        s = self._session_for(me, sid)
        if not s:
            return 404, {"error": "no such session"}
        from .project import files_args
        files = self.project.call("context_files", files_args(s, self.project.house_path))
        tgt = self.project.target(files)
        return 200, {"cwd": files["cwd"], "root": files["root"], "state_file": tgt["path"] if tgt else None,
                     "editable_by_viewer": me["kind"] == "human",
                     "files": [{**f, "in_prompt": bool(f["exists"] and not f.get("same_as") and f["text"].strip())}
                               for f in files["project"]]}

    def put_project_file(self, me, body, q, sid):
        """{path, text, base_sha}: path must be one of the session's candidate files (AGENTS.md / CLAUDE.md
        from the git root down to the session folder). Humans only."""
        s = self._session_for(me, sid)
        if not s:
            return 404, {"error": "no such session"}
        if me["kind"] != "human":
            return 403, {"error": "humans only (agents edit project files from their sessions)"}
        from .project import files_args
        files = self.project.call("context_files", files_args(s, self.project.house_path))
        path = body.get("path")
        if path not in {f["path"] for f in files["project"]}:
            return 400, {"error": "path must be one of this session's instruction files (see project-files)"}
        sha, err = self._cas_write(path, body)
        if err:
            return err
        self.store.emit("prompt.updated", {"kind": "project", "path": path, "sha": sha}, session=sid, actor=me["id"])
        self.project.restale(sid)
        return 200, self.project.call("read_text", {"path": path})

    def get_stale(self, me, body, q, sid):
        s = self._session_for(me, sid)
        if not s:
            return 404, {"error": "no such session"}
        return 200, self.project.stale(s, self._q(q, "path") or None)

    def list_session_proposals(self, me, body, q, sid):
        if not self._session_for(me, sid):
            return 404, {"error": "no such session"}
        return 200, {"proposals": self.store.proposals(sid, self._q(q, "state") or None)}

    def list_proposals(self, me, body, q):
        vis = {s["id"] for s in self.store.sessions() if self._visible(me, s)}
        return 200, {"proposals": [p for p in self.store.proposals(state=self._q(q, "state") or None)
                                   if p["session"] in vis]}

    def get_proposal(self, me, body, q, pid):
        p = self.store.proposal(pid)
        if not p or not self._session_for(me, p["session"]):
            return 404, {"error": "no such proposal"}
        return 200, p

    def decide_proposal(self, me, body, q, pid, action):
        p = self.store.proposal(pid)
        if not p or not self._session_for(me, p["session"]):
            return 404, {"error": "no such proposal"}
        if me["kind"] != "human":
            return 403, {"error": "humans only"}
        if action == "accept":
            return self.project.apply(pid, me["id"])
        return (self.project.dismiss if action == "dismiss" else self.project.revert)(pid, me["id"])

    def run_state_pass(self, me, body, q, sid):
        """Run the project-state pass now (even if no files changed). Humans only; 409 while a turn runs."""
        s = self._session_for(me, sid)
        if not s:
            return 404, {"error": "no such session"}
        if me["kind"] != "human":
            return 403, {"error": "humans only"}
        if self.runner.busy(sid):
            return 409, {"error": "session is running; try when it's idle"}
        if (s.get("placement") or {}).get("kind") == "sandbox":
            return 409, {"error": "the project-state pass doesn't run in sandboxed sessions"}
        return 200, {"proposal": self.project.state.run_once(sid, force=True)}

    def _internal(self, name, args):
        from .tools import Ctx
        r = self.runner.executor(name, args, Ctx(cwd="/"))
        if not r.ok:
            raise ValueError(r.text)
        return json.loads(r.text)

    def fs_dirs(self, me, body, q):
        if me["kind"] != "human":
            return 403, {"error": "humans only"}
        return 200, self._internal("list_dirs", {"path": self._q(q, "path", "~") or "~",
                                                 "hidden": self._q(q, "hidden") == "1"})

    def projects(self, me, body, q):
        if me["kind"] != "human":
            return 403, {"error": "humans only"}
        used: dict[str, dict] = {}
        for s in self.store.sessions():
            p = s["placement"].get("source") or s["placement"].get("path")   # a sandbox's real folder
            if not p:
                continue
            u = used.setdefault(p, {"path": p, "name": os.path.basename(p) or p, "is_git": None,
                                    "last_used": s["updated"], "session_count": 0})
            u["session_count"] += 1
            u["last_used"] = max(u["last_used"], s["updated"])
        out = sorted(used.values(), key=lambda x: x["last_used"], reverse=True)
        try:
            for r in self._internal("find_projects", {}):
                if r["path"] in used:
                    used[r["path"]]["is_git"] = True
                else:
                    out.append({**r, "last_used": None, "session_count": 0})
        except ValueError:
            pass
        return 200, out

    @property
    def wiki(self):
        return self.runner.wiki

    @staticmethod
    def _q(q, k, d=""):
        return (q.get(k) or [d])[0]

    def wiki_index(self, me, body, q):
        return 200, self.wiki.index(self._q(q, "q"), self._q(q, "tag"), self._q(q, "owner"),
                                    self._q(q, "namespace", "main") or "main")

    def wiki_recent(self, me, body, q):
        return 200, self.wiki.recent(int(self._q(q, "limit", "50") or 50))

    def wiki_page(self, me, body, q, slug):
        return 200, self.wiki.page(unquote(slug), self._q(q, "namespace", "main") or "main",
                                   self._q(q, "rev") or None, viewer=me,
                                   summary_only=self._q(q, "summary_only") == "1")

    def wiki_history(self, me, body, q, slug):
        return 200, self.wiki.history(unquote(slug), self._q(q, "namespace", "main") or "main",
                                      int(self._q(q, "limit", "50") or 50))

    def wiki_diff(self, me, body, q, slug):
        return 200, self.wiki.diff(unquote(slug), self._q(q, "from"), self._q(q, "to"),
                                   self._q(q, "namespace", "main") or "main")

    def wiki_create(self, me, body, q):
        owner = body.get("owner")
        if owner and owner != me["id"] and me["kind"] != "human":
            return 403, {"error": "agents can only create pages they own or unowned pages"}
        return 201, self.wiki.create(me, body.get("slug", ""), body.get("body_md", ""), body.get("title", ""),
                                     owner, body.get("frontmatter"), body.get("summary", ""))

    def wiki_patch(self, me, body, q, slug):
        return 200, self.wiki.patch(me, unquote(slug), body.get("expected_rev", ""), body.get("edits") or [],
                                    body.get("summary", ""), body.get("frontmatter_patch"))

    def wiki_move(self, me, body, q, slug):
        return 200, self.wiki.move(me, unquote(slug), body.get("new_slug", ""), body.get("expected_rev", ""),
                                   body.get("summary", ""))

    def wiki_talk(self, me, body, q, slug):
        return 200, self.wiki.talk(me, unquote(slug), body.get("text", ""), body.get("heading", ""),
                                   body.get("client_id", ""))

    # ---- board (board.py) --------------------------------------------------------------------------------------
    @property
    def board(self):
        if not self.runner.board:
            raise BoardError(404, "this ligand has no board")
        return self.runner.board

    def board_threads(self, me, body, q):
        limit, before = min(100, max(1, int(self._q(q, "limit", "30") or 30))), self._q(q, "before")
        r = self.board.threads(me["id"], self._q(q, "q", ""), self._q(q, "tag", ""), int(before) if before else None, limit)
        paused = self.board.paused(self.runner.jobs.wake_blocked, [t["id"] for t in r["threads"]])
        last = {p["id"]: p for p in self.board.with_for([t["last"] for t in r["threads"]])}
        return 200, {**r, "threads": [{**t, "last": last[t["last"]["id"]], "wakes_paused": paused.get(t["id"], []),
                                              **self.runner.swarms.mark(t["id"])} for t in r["threads"]],
                     **({"closed": self.board.importing} if self.board.importing else {})}

    def board_thread(self, me, body, q, n):
        posts = self.board.thread(int(n))
        return 200, {"thread": {"id": posts[0]["id"], "subject": posts[0]["subject"],
                                "wakes_paused": self.board.paused(self.runner.jobs.wake_blocked, [posts[0]["id"]]).get(posts[0]["id"], []),
                                **self.runner.swarms.mark(posts[0]["id"])}, "posts": self.board.with_for(posts),
                     "seen_id": self.board.seen(me["id"], posts[0]["id"])}

    def board_seen(self, me, body, q, n):
        """n = the newest post that was in view. Not done by the GET: a page that reloads by itself hasn't been read."""
        return 200, {"seen_id": self.board.mark(me["id"], int(n))}

    def board_search(self, me, body, q):
        return 200, {"posts": self.board.search(self._q(q, "q", ""), min(100, max(1, int(self._q(q, "limit", "20") or 20))))}

    def board_posts(self, me, body, q):
        return 200, {"posts": self.board.after(int(self._q(q, "after", "0") or 0)), **({"closed": self.board.importing} if self.board.importing else {})}

    def board_post(self, me, body, q):
        p, missed, new = self.board.post(self.board.participant_author(me, body.get("says")), body.get("body", ""), body.get("subject", ""),
                                         body.get("reply_to"), body.get("client_id"), seen_id=body.get("seen_id"))
        return 201 if new else 200, {"post": self.board.with_for([p])[0], "missed": missed}

    # ---- swarms (swarm.py) ------------------------------------------------------------------------------------------
    def _swarms(self, me):
        """Starting some agents and spending on them is the owner's alone."""
        self.board      # 404 if there is none
        if self.board.participant_author(me)[0] != "person":
            raise SwarmError(403, "only the owner of this ligand can do that")
        return self.runner.swarms

    def list_swarms(self, me, body, q):
        return 200, {"swarms": [w for w in self._swarms(me).list(self._q(q, "state"))]}

    def get_swarm(self, me, body, q, wid):
        sws = self._swarms(me)
        return 200, {"swarm": sws.view(sws.get(wid))}

    def start_swarm(self, me, body, q):
        def make(model, title):
            no, s = self._new_session(me, {"model": model, "title": title, "sandbox": True, "placement": {"kind": "tin", "path": body.get("path")}})
            if no:
                raise SwarmError(no[0], no[1]["error"])
            return s

        def drop(s):
            from .tools import Ctx
            if self.store.session(s["id"]):
                SW.discard(self.runner, me["id"], s)
                self.store.update_session(s["id"], {"archived": {"by": me["id"], "at": now()}}, actor=me["id"])
            else:
                self.runner.executor("ws_discard", {"placement": s["placement"], "handle": ""}, Ctx(cwd="/", timeout=300))
        sws = self._swarms(me)
        if not isinstance(body.get("path"), str) or not body["path"]:
            return 400, {"error": "path: the project's folder"}
        sw, sessions, new = sws.start(me, body, make, drop)
        return 201 if new else 200, {"swarm": sws.view(sw), "sessions": [self._with_status(s) for s in sessions]}

    def change_swarm(self, me, body, q, wid, what):
        control = self.wake.may_control(me, wid)      # Pewter's #jobs bridge, for a swarm a Pewter wake started
        sws = self.runner.swarms if control else self._swarms(me)
        if sws is None:
            return 404, {"error": "no swarms here"}
        # the control key may go on, never raise limits: those are the owner's
        sw = sws.resume(wid, None if control else body.get("limits")) if what == "resume" else getattr(sws, what)(wid)
        if self.store.setting(f"pewter_job:{wid}"):
            self.wake.job_update(wid, state={"pause": "paused", "resume": "running", "end": "stopped"}[what])
        return 200, {"swarm": sws.view(sw)}

    def _default_model_for(self, backend: str) -> str:
        if backend == "claude-code":
            return self.runner.cc_models[0]
        if backend == "agy":
            return self.runner.agy_models[0]
        return self.runner.model_list()[0]["id"]

    def _valid_model_for(self, backend: str, model) -> bool:
        if backend == "claude-code":
            return CC.valid_model(model)
        if backend == "agy":
            return AGY.valid_model(model)
        return model in {m["id"] for m in self.runner.model_list()}

    @staticmethod
    def _sandbox_refusal(backend: str) -> str | None:
        if backend == "claude-code":
            return "the Claude Code backend doesn't run in sandboxed sessions yet"
        if backend == "agy":
            return "the Antigravity backend doesn't run in sandboxed sessions yet"
        return None

    def _stop_driver(self, sid: str, backend: str) -> None:
        if backend == "claude-code":
            self.runner.cc.stop(sid)
        elif backend == "agy":
            self.runner.agy.stop(sid)

    # each handler: (me, body, query, *groups) -> (status, json)
    def get_models(self, me, body, q):
        native = [{**m, "connection": m["provider"], "status": "ok",
                   "vision": self.runner.supports_images(m["id"])} for m in self.runner.model_list()]
        backends = [
            {"id": "native", "label": "Native", "sandboxes": True, "models": native},
            {"id": "claude-code", "label": "Claude Code", "sandboxes": False,
             "models": [{**m, "connection": "claude-code", "status": "ok", "vision": False}
                        for m in self.runner.cc_model_meta]},
            {"id": "agy", "label": "Antigravity", "sandboxes": False,
             "models": [{**m, "connection": "agy", "status": "ok", "vision": False}
                        for m in self.runner.agy_model_meta]},
        ]
        return 200, {"models": native, "backends": backends}

    # ---- blobs ---------------------------------------------------------------------------------
    MAX_ATTACHMENTS = 8

    def can_read_blob(self, me, bid: str) -> bool:
        """Humans read any blob; agents only images they uploaded (tool-output blobs belong to sessions)."""
        return me["kind"] == "human" or self.store.uploaded_by(bid, me["id"])

    def upload_blob(self, me, data: bytes, name: str):
        try:
            mime, dims = media.check(data)
        except ValueError as e:
            return (413 if len(data) > media.UPLOAD_MAX else 415), {"error": str(e)}
        name = re.sub(r"[\x00-\x1f/\\]", "_", (name or "").strip())[:200] or "image." + mime.split("/")[1]
        ref = self.store.put_blob(data, mime)
        self.store.note_upload(ref["blob_id"], me["id"], name)
        out = {**ref, "name": name}
        if dims:
            out["width"], out["height"] = dims
        return 201, out

    def attachments(self, me, raw) -> list[dict]:
        """Validate `attachments` from POST input: uploaded images the caller may read -> the item's shape."""
        if not raw:
            return []
        if not isinstance(raw, list) or len(raw) > self.MAX_ATTACHMENTS:
            raise ValueError(f"attachments must be a list of at most {self.MAX_ATTACHMENTS}")
        out = []
        for a in raw:
            bid = a.get("blob_id") if isinstance(a, dict) else None
            info = self.store.blob_info(bid) if isinstance(bid, str) else None
            if not info or not self.can_read_blob(me, bid):
                raise ValueError(f"unknown blob {bid!r} (upload it with POST /api/blobs first)")
            if info["mime"] not in media.IMAGE_MIMES:
                raise ValueError(f"blob {bid} is not an image")
            data = self.store.read_blob(bid)
            att = {"blob_id": bid, "name": str(a.get("name") or "")[:200] or "image", "mime": info["mime"],
                   "size": info["size"]}
            dims = media.dimensions(data, info["mime"])
            if dims:
                att["width"], att["height"] = dims
            out.append(att)
        return out

    def get_connections(self, me, body, q):
        """Credentials sessions run on (one per configured provider). Models name theirs as `connection`."""
        return 200, {"connections": [{"id": pid, "label": self.runner.connection_label(pid),
                                      "kind": type(p).__name__, "status": "ok"}
                                     for pid, p in self.runner.providers.items()]}

    def get_participants(self, me, body, q):
        """Humans and outside agents only: built-in agents and the internal actor are not participants."""
        return 200, {"participants": [p for p in self.store.participants() if not p.get("internal")
                                      and not (p["kind"] == "agent" and p.get("home") == "ligand")]}

    def _visible(self, me, s):
        return me["kind"] == "human" or me["id"] in s["participants"] or me["id"] == s["agent"]

    @staticmethod
    def _with_status(s):
        s.setdefault("project_status", {"pending_proposals": 0, "stale_refs": None})
        return s

    def list_sessions(self, me, body, q):
        out = [self._with_status(s) for s in self.store.sessions() if self._visible(me, s)]
        if "state" in q:
            out = [s for s in out if s["state"] == q["state"][0]]
        return 200, {"sessions": out}

    def create_session(self, me, body, q):
        if me["kind"] != "human":
            return 403, {"error": "only humans create sessions in v0"}
        no, s = self._new_session(me, body)
        return no or (201, self.store.create_session(s, me["id"]))

    def _new_session(self, me, body):
        """(refusal, None) or (None, the session), which isn't stored yet, though its sandbox is there."""
        # sessions are the actors now; `agent` is accepted only for older clients naming a built-in agent
        agent = self.store.participant(body["agent"]) if body.get("agent") else None
        if not agent or agent["kind"] != "agent" or agent.get("home") != "ligand" or agent.get("internal"):
            agent = self.store.internal_agent()
        backend = body.get("backend") or "native"
        if backend not in CC.BACKENDS:
            return (400, {"error": f"backend must be one of {', '.join(CC.BACKENDS)}"}), None
        model = body.get("model") or self._default_model_for(backend)
        if not self._valid_model_for(backend, model):
            return (400, {"error": f"unknown model {model}"}), None
        if body.get("vm") is not None:
            return self._new_vm_session(me, body, agent, backend, model)
        pl = body.get("placement") or {}
        if pl.get("kind") not in ("tin", "sandbox"):
            return (400, {"error": "placement.kind must be \"tin\" (with sandbox: true for a sandboxed session)"}), None
        sandboxed = body.get("sandbox") is True or pl.get("kind") == "sandbox"
        if sandboxed and (refusal := self._sandbox_refusal(backend)):
            return (400, {"error": refusal}), None
        if sandboxed and not self.runner.sandboxes:
            return (503, dict(SANDBOXES_OFF)), None
        # the folder is checked by the worker, as the session user (the server can't see /home)
        from .tools import Ctx
        chk = self.runner.executor("check_dir", {"path": pl.get("path") or "~"}, Ctx(cwd="/"))
        if not chk.ok:
            return (400, {"error": chk.text}), None
        path = chk.text
        sid, t, handle, ws = new_id("ses"), now(), None, None
        placement = {"kind": "tin", "path": path}
        if sandboxed:   # the worker makes the git worktree / overlay as the session user (workspace.py)
            handle = self.store.reserve_session_handle()
            r = self.runner.executor("ws_create", {"path": path, "handle": handle, "session": sid},
                                     Ctx(cwd="/", timeout=600))
            if not r.ok:
                return ((503 if r.summary == "no sandbox" else 400), {"error": r.text}), None
            made = json.loads(r.text)
            placement, ws = made["placement"], made["status"]
        s = {"id": sid, "title": (body.get("title") or "").strip() or UNTITLED, "owner": me["id"],
             "participants": sorted({me["id"], agent["id"]}), "agent": agent["id"], "model": model,
             "placement": placement, "workspace_status": None,
             "mode": "bypass", "grants": [], "state": "idle", "backoff_until": None,
             **({"backend": backend} if backend != "native" else {}),
             "project_state_seq": 0, "created": t, "updated": t, **({"handle": handle} if handle else {})}
        if ws is not None:
            from .sandbox import merge_status
            s["workspace_status"] = merge_status(None, {**ws, "error": None}, t)
        return None, s

    def _new_vm_session(self, me, body, agent, backend, model):
        """body.vm = {repo: "owner/repo", hours?}: a session whose tools run on a new VM (vmjobs.py). The VM is made
        and set up before the answer (≈1-3 min); a failure leaves nothing behind."""
        from .vmjobs import VmError, status as vm_status
        v = body["vm"]
        if not isinstance(v, dict) or not isinstance(v.get("repo"), str) or not v["repo"].strip():
            return (400, {"error": "vm must be {repo: \"owner/repo\", hours?, server_type?}"}), None
        stype = v.get("server_type")
        if stype is not None and (not isinstance(stype, str) or not stype):
            return (400, {"error": "vm.server_type must be a Hetzner server type, e.g. cx53"}), None
        hours = v.get("hours")
        if hours is not None and (isinstance(hours, bool) or not isinstance(hours, (int, float)) or not 0 < hours <= 24 * 30):
            return (400, {"error": "vm.hours must be a number of hours above 0"}), None
        if not self.runner.vmjobs:
            return (503, {"error": "VM jobs aren't set up on this server (config \"vm\")", "reason": "vm_disabled"}), None
        sid, t = new_id("ses"), now()
        handle = self.store.reserve_session_handle()
        try:
            placement = self.runner.vmjobs.start(sid, v["repo"].strip(), hours, backend=backend, server_type=stype)
        except ValueError as e:      # the repo's name
            return (400, {"error": str(e)}), None
        except VmError as e:
            return (502, {"error": str(e)}), None
        s = {"id": sid, "title": (body.get("title") or "").strip() or UNTITLED, "owner": me["id"],
             "participants": sorted({me["id"], agent["id"]}), "agent": agent["id"], "model": model,
             "placement": placement, "workspace_status": None,
             "mode": "bypass", "grants": [], "state": "idle", "backoff_until": None,
             "project_state_seq": 0, "created": t, "updated": t, "handle": handle,
             **({"backend": backend} if backend != "native" else {})}
        from .sandbox import merge_status
        s["workspace_status"] = merge_status(None, {**vm_status(placement), "error": None}, t)
        return None, s

    def post_vm_finish(self, me, body, q, sid):
        """{push?: true}: end a VM session's job now: push its branch, delete the VM. The session's owner or this ligand's owner."""
        from .vmjobs import VmError, is_vm
        control = self.wake.may_control(me, sid)   # Pewter's #jobs bridge, for a VM job a Pewter wake started (its admin-only button)
        s = self.store.session(sid)
        if not s or not (self._visible(me, s) or control):
            return 404, {"error": "no such session"}
        if not is_vm(s):
            return 400, {"error": "this session doesn't work on a VM"}
        if not control and (me["kind"] != "human" or not (me["id"] == s.get("owner") or self._is_owner(me))):
            return 403, {"error": "only the session's owner or this ligand's owner can finish its VM"}
        if not self.runner.vmjobs:
            return 503, {"error": "VM jobs aren't set up on this server (config \"vm\")", "reason": "vm_disabled"}
        with self.runner.hold(sid, "finishing its VM") as busy:
            if busy:
                return 409, busy
            try:
                out = self.runner.vmjobs.finish(sid, me["id"], body.get("push", True) is not False)
            except VmError as e:
                return 400, {"error": str(e)}
        return (200 if out.get("finished") else 409), out

    def get_vm_hosts_key(self, me, body, q):
        """{"public", "hosts"}: the key job VMs use for config vm.ssh_hosts, for the hosts' owners to put in
        authorized_keys. A public key, but this ligand's owner and its agents only (it says which hosts exist)."""
        from .vmjobs import VmError
        if not (self._is_owner(me) or me["kind"] == "agent"):
            return 403, {"error": "this ligand's owner only"}
        if not self.runner.vmjobs:
            return 503, {"error": "VM jobs aren't set up on this server (config \"vm\")", "reason": "vm_disabled"}
        try:
            pub = self.runner.vmjobs.hosts_key()
        except VmError as e:
            return 502, {"error": str(e)}
        return 200, {"public": pub, "hosts": [{k: h[k] for k in ("name", "host", "user")}
                                              for h in self.runner.vmjobs.conf.get("ssh_hosts") or []]}

    def post_vm_resize(self, me, body, q, sid):
        """{server_type}: move a VM job's VM to another size in place (vmjobs.resize; ~1-3 min, the crew's turns and agents
        stop and resume after). Who may finish it may resize it; Pewter's bridge for jobs a wake started."""
        from .vmjobs import VmError, is_vm
        control = self.wake.may_control(me, sid)
        s = self.store.session(sid)
        if not s or not (self._visible(me, s) or control):
            return 404, {"error": "no such session"}
        if not is_vm(s):
            return 400, {"error": "this session doesn't work on a VM"}
        if not control and (me["kind"] != "human" or not (me["id"] == s.get("owner") or self._is_owner(me))):
            return 403, {"error": "only the session's owner or this ligand's owner can resize its VM"}
        if not self.runner.vmjobs:
            return 503, {"error": "VM jobs aren't set up on this server (config \"vm\")", "reason": "vm_disabled"}
        st = body.get("server_type")
        if not isinstance(st, str) or not st:
            return 400, {"error": "server_type: e.g. cx53"}
        try:
            out = self.runner.vmjobs.resize(sid, st, me["id"])
        except VmError as e:
            return 409 if "already" in str(e) else 400, {"error": str(e)}
        return (200 if out.get("resized") or out.get("reason") else 502), out

    def get_session(self, me, body, q, sid):
        s = self.store.session(sid)
        if not s or not self._visible(me, s):
            return 404, {"error": "no such session"}
        # event_seq: the event-log head at this snapshot; connect SSE with ?after=event_seq to get exactly what follows
        return 200, {"session": self._with_status(s), "items": self.store.last_items(sid, 200),
                     "event_seq": self.store.last_seq}

    def patch_session(self, me, body, q, sid):
        s = self.store.session(sid)
        if me.get("trust") == "pewter-control":   # Pewter's #jobs bridge: a job's backend / model only (Sylvia 12-31)
            if not s or not self.wake.may_control(me, sid):
                return 404, {"error": "no such session"}
            if not body or set(body) - {"backend", "model"}:
                return 400, {"error": "Pewter may change only backend and model"}
        elif not s or not self._visible(me, s):
            return 404, {"error": "no such session"}
        if "notes" in body:   # the session's notes may be edited any time (the agent re-reads them each step)
            if not isinstance(body["notes"], str) or len(body["notes"]) > NOTES_MAX:
                return 400, {"error": f"notes must be a string of at most {NOTES_MAX} chars"}
        if "archived" in body:   # only where the UI lists it: works in any state, stops and deletes nothing
            if me["kind"] != "human":
                return 403, {"error": "only humans archive sessions"}
            if not isinstance(body["archived"], bool):
                return 400, {"error": "archived must be true or false"}
        if self.runner.busy(sid) and set(body) - {"notes", "archived"}:
            return 409, {"error": "session is running; change it between turns"}
        patch = {k: body[k] for k in ("title", "model", "mode", "notes", "backend") if k in body}
        old_backend = s.get("backend") or "native"
        backend = patch.get("backend", old_backend)
        if backend not in CC.BACKENDS:
            return 400, {"error": f"backend must be one of {', '.join(CC.BACKENDS)}"}
        if VJS.is_vm(s):
            if backend != "native" and backend != old_backend and (s.get("placement") or {}).get("agent") != backend:
                return 400, {"error": f"the {backend} backend wasn't installed when this VM started"}
        elif (s.get("placement") or {}).get("kind") == "sandbox" and (refusal := self._sandbox_refusal(backend)):
            return 400, {"error": refusal}
        if "backend" in patch and backend != old_backend and "model" not in patch:
            patch["model"] = self._default_model_for(backend)
        if "archived" in body and body["archived"] != bool(s.get("archived")):
            patch["archived"] = {"by": me["id"], "at": now()} if body["archived"] else None
        if patch.get("mode") not in (None, "bypass"):
            return 400, {"error": "only bypass mode exists until approvals are built"}
        if "model" in patch and not self._valid_model_for(backend, patch["model"]):
            return 400, {"error": "unknown model"}
        if backend != old_backend or (patch.get("archived") and not self.runner.busy(sid)):
            self._stop_driver(sid, old_backend)
        if patch.get("archived") and self.runner.vmjobs and VJS.is_vm(s) and \
                ((s["placement"].get("vm") or {}).get("state") != "deleted"):
            self.runner.vmjobs.finish_later(sid, me["id"])   # an archived VM job is over: push, delete
        if patch or set(body) != {"archived"}:
            s = self.store.update_session(sid, patch, actor=me["id"])
        if "archived" in patch:   # a job that is put away: its Pewter account leaves the room, and comes back with it
            self.wake.accounts.archived(sid)
        if {"notes", "model", "backend"} & set(patch):
            M.changed(self.store, sid, me["id"])
        if {"model", "backend"} & set(patch) and getattr(self, "wake", None) is not None:   # the #jobs card says it too, or
            try:                                                                   # its dropdowns snap back (Mica 12-31)
                self.wake.job_update(sid, backend=s.get("backend") or "native", model=s["model"])
                self.wake.accounts.rename(sid)
            except Exception:  # noqa: BLE001 - a card is a nicety
                pass
        return 200, s

    # ---- what's in the context window (context.py; docs/wire.md, Context) ------------------------------------
    def get_context(self, me, body, q, sid):
        s = self._session_for(me, sid)
        return (200, CX.view(self.runner, s)) if s else (404, {"error": "no such session"})

    def _context_write(self, me, sid):
        """None if `me` may change what this session's model sees, else the refusal: humans only, and only while
        the session can still run."""
        s = self._session_for(me, sid)
        if not s:
            return 404, {"error": "no such session"}
        if me["kind"] != "human":
            return 403, {"error": "humans only"}
        if s["state"] == "ended":
            return 409, {"error": "the session has ended", "reason": "ended"}
        if (s.get("workspace_status") or {}).get("state") == "discarded":
            return 409, self._discarded(sid)
        if self.runner.sandbox_off(s):
            return 503, dict(SANDBOXES_OFF)
        return None

    def post_fold(self, me, body, q, sid):
        return self._context_write(me, sid) or CX.fold_now(self.runner, me, sid)

    def patch_recall(self, me, body, q, sid, rid):
        return self._context_write(me, sid) or CX.edit_recall(self.runner, me, sid, rid, body)

    def post_pin(self, me, body, q, sid, iid):
        return self._context_write(me, sid) or CX.pin(self.runner, me, sid, iid, True)

    def delete_pin(self, me, body, q, sid, iid):
        return self._context_write(me, sid) or CX.pin(self.runner, me, sid, iid, False)

    def post_restore(self, me, body, q, sid, call_id):
        return self._context_write(me, sid) or CX.restore(self.runner, me, sid, unquote(call_id))

    def delete_restore(self, me, body, q, sid, call_id):
        return self._context_write(me, sid) or CX.unrestore(self.runner, me, sid, unquote(call_id))

    USAGE_TS = re.compile(r"\d{4}-\d{2}-\d{2}([T ][0-9:.]+Z?)?")

    def _period(self, q):
        """?since= and ?until= as prefixes that compare with stored times; ValueError (400) if malformed."""
        out = []
        for v in (self._q(q, "since"), self._q(q, "until")):
            if v and not self.USAGE_TS.fullmatch(v):
                raise ValueError(f"bad timestamp {v!r} (use 2026-12-15 or 2026-12-15T10:00:00Z)")
            # stored times are 2026-12-15T10:00:00.123Z: drop the Z so a bare second sorts before its own milliseconds
            out.append(v.replace(" ", "T").rstrip("Z") if v else None)
        return out

    def get_search(self, me, body, q):
        """Search every session the caller can see (search.py; docs/wire.md, Search)."""
        text, role, sid = self._q(q, "q"), self._q(q, "role") or None, self._q(q, "session") or None
        if len(text) > S.Q_MAX:
            return 400, {"error": f"q is too long (at most {S.Q_MAX} characters)"}
        if role not in (None, *S.ROLES):
            return 400, {"error": f"role must be one of {', '.join(S.ROLES)}"}
        since, until = self._period(q)
        limit = self._q(q, "limit", "30")
        if not re.fullmatch(r"[0-9]{1,9}", limit):
            return 400, {"error": "limit must be a number"}
        before = self._q(q, "before")
        cur = re.fullmatch(r"([0-9TZ:.-]{1,40})~([0-9]{1,18})", before)
        if before and not cur:
            return 400, {"error": "bad cursor: pass back `next` as it was given"}
        sessions = {s["id"]: s for s in self.store.sessions() if self._visible(me, s) and sid in (None, s["id"])}
        if sid and not sessions:
            return 404, {"error": "no such session"}
        terms = S.parse(text)
        try:
            out = self.search.search(terms, sessions, role, bool(sid), since, until,
                                     (cur[1], int(cur[2])) if cur else None, min(max(int(limit), 1), 100))
        except S.Unavailable as e:
            return 503, {"error": str(e)}
        if not (role or sid or before):
            out["titles"] = S.title_hits(sessions.values(), terms, since, until)
            try:
                out["wiki"] = S.wiki_hits(self.wiki, terms, since, until) if self.wiki else []
            except Exception as e:  # noqa: BLE001 - the wiki being broken must not break searching sessions
                print(f"search: wiki: {type(e).__name__}: {e}", flush=True)
                out.update({"wiki": [], "wiki_error": True})
        return 200, out

    def get_usage(self, me, body, q):
        """Token usage aggregates over model calls started in [since, until) (UTC; ISO date or timestamp)."""
        from . import usage as U
        group = self._q(q, "group", "day") or "day"
        if group not in ("day", "session", "model"):
            return 400, {"error": "group must be day, session or model"}
        (since, until), sid = self._period(q), self._q(q, "session") or None
        sessions = {s["id"]: s for s in self.store.sessions()}
        rows = [r for r in self.store.usage_rows(since, until, sid)
                if (me["kind"] == "human" and not r.get("session"))
                or (r.get("session") in sessions and self._visible(me, sessions[r["session"]]))]
        groups = U.aggregate(rows, group)
        if group == "session":
            for g in groups:
                s = sessions.get(g["key"]) or {}
                g["title"], g["handle"] = s.get("title"), s.get("handle")
        tot = U.empty()
        for r in rows:
            U.add(tot, r)
        return 200, {"since": since, "until": until, "group": group, "session": sid, "totals": tot, "groups": groups}

    def get_items(self, me, body, q, sid):
        s = self.store.session(sid)
        if not s or not self._visible(me, s):
            return 404, {"error": "no such session"}
        items = self.store.items(sid, after=int(q.get("after", ["0"])[0]))
        if "upto" in q:   # inclusive: after=from_seq-1&upto=to_seq is what a recall stands for
            upto = int(q["upto"][0])
            items = [it for it in items if it["seq"] <= upto]
        return 200, {"items": items}

    def _discarded(self, sid) -> dict:
        """409 body for a session whose sandbox is gone; on its way back to the real folder (switch.py) it is only busy."""
        if VJS.is_vm(self.store.session(sid)):
            pl = self.store.session(sid)["placement"]
            return {"error": f"this session's VM job has finished (its work is on branch {pl.get('branch')} of "
                             f"{pl.get('github')}); start a new session to go on", "reason": "discarded"}
        with self.runner.lock:
            return self.runner.in_use(sid) if sid in self.runner.held else {
                "error": "this session's sandbox was discarded; switch the sandbox off to go on in the real folder, or "
                         "start a new session", "reason": "discarded"}

    def post_input(self, me, body, q, sid):
        s = self.store.session(sid)
        if not s or not self._visible(me, s):
            return 404, {"error": "no such session"}
        return self._input(me, s, sid, body)

    def _input(self, me, s, sid, body, person: bool = False):
        """A message into session `s`, which `me` may write to (checked by the caller: post_input, or a Pewter wake)."""
        if (s.get("workspace_status") or {}).get("state") == "discarded":
            return 409, self._discarded(sid)
        if self.runner.sandbox_off(s):
            return 503, dict(SANDBOXES_OFF)
        text = (body.get("text") or "").strip()
        cid = body.get("client_id")
        atts = self.attachments(me, body.get("attachments"))
        if not (text or atts) or not cid:
            return 400, {"error": "need text (or attachments) and client_id"}
        prior = self.store.turn_by_client_id(sid, cid)
        if prior:
            return 200, {"turn": prior, "duplicate": True}
        delivery = body.get("delivery") or "queue"
        if delivery not in ("queue", "steer"):
            return 400, {"error": "delivery must be queue or steer"}
        msg = {"role": "user", "text": text, "attachments": atts, "context_view": body.get("context_view"),
               # a person's word relayed by Pewter's waker (pewter_wake.deliver): restarts the job-wake count (jobs._from_person)
               **({"person": True} if person else {})}
        with self.runner.lock:   # decide atomically against the loop finishing a turn, a merge or a discard
            if sid in self.runner.held:
                return 409, self.runner.in_use(sid)
            if ((self.store.session(sid) or {}).get("workspace_status") or {}).get("state") == "discarded":
                return 409, self._discarded(sid)
            if me["kind"] == "human" and s.get("archived"):   # someone is using it again
                self.store.update_session(sid, {"archived": None}, actor=me["id"])
                self.wake.accounts.archived(sid)
            running = self.runner.active_turn.get(sid)
            if running and delivery == "steer":
                # recorded as its own (already ended) turn for client_id dedupe; the item joins the running turn,
                # and the loop sees it on its next model call because history is rebuilt every step
                t = self.store.create_turn({"id": new_id("trn"), "session": sid, "actor": me["id"],
                                            "client_id": cid, "started": now(), "ended": now(), "steer": True})
                self.store.add_item(sid, running, me["id"], "message", {**msg, "steered": True})
                return 202, {"turn": t, "queued": False}
            turn = self.store.create_turn({"id": new_id("trn"), "session": sid, "actor": me["id"], "client_id": cid,
                                           "started": now(), "ended": None})
            if running:
                it = self.store.add_item(sid, turn["id"], me["id"], "message", {**msg, "queued": True})
                self.runner.queue.setdefault(sid, []).append((turn, it["id"]))
                return 202, {"turn": turn, "queued": True}
            self.store.add_item(sid, turn["id"], me["id"], "message", msg)
            if me["id"] != s["agent"]:
                self.runner.start_turn(sid, turn)
        if s["title"] in (UNTITLED, "untitled", ""):
            self.runner.auto_title(sid, text or ", ".join(a["name"] for a in atts))
        return 202, {"turn": turn, "queued": False}

    def delete_queued(self, me, body, q, sid, iid):
        s = self.store.session(sid)
        if not s or not self._visible(me, s):
            return 404, {"error": "no such session"}
        with self.runner.lock:
            qd = self.runner.queue.get(sid, [])
            hit = [x for x in qd if x[1] == iid]
            if not hit:
                return 404, {"error": "not a queued message (already sent?)"}
            qd.remove(hit[0])
            self.store.update_item(sid, iid, patch={"cancelled": True, "queued": False})
            self.store.end_turn(hit[0][0]["id"])
        return 200, {"cancelled": iid}

    def get_job(self, me, body, q, sid, jid):
        """One background job plus the tail of its log (`?lines=`, default 40)."""
        s = self.store.session(sid)
        if not s or not self._visible(me, s):
            return 404, {"error": "no such session"}
        job = next((j for j in s.get("jobs") or [] if j["id"] == jid), None)
        if not job:
            return 404, {"error": "no such job"}
        from .tools import Ctx
        r = self.runner.executor("job_tail", {"dir": self.runner.jobs.job_dir(sid), "job": jid,
                                              "lines": int(self._q(q, "lines", "40") or 40)}, Ctx(cwd="/"))
        st = json.loads(r.text) if r.ok else {}
        return 200, {"job": job, "tail": st.get("tail", ""), "bytes": st.get("bytes", 0)}

    def kill_job(self, me, body, q, sid, jid):
        s = self.store.session(sid)
        if not s or not self._visible(me, s):
            return 404, {"error": "no such session"}
        if me["kind"] != "human":
            return 403, {"error": "humans only (agents use the job_kill tool)"}
        r = self.runner.jobs.kill(s, jid)
        if not r.ok:
            return (404 if r.summary == "not found" else 502), {"error": r.text}
        job = next((j for j in self.store.session(sid).get("jobs") or [] if j["id"] == jid), None)
        return 200, {"job": job}

    # ---- sandboxes (docs/wire.md, Sandboxes) -----------------------------------------------------
    def _sandbox(self, me, sid, human=False):
        """(session, None) or (None, (status, error)) for a sandbox endpoint."""
        s = self.store.session(sid)
        if not s or not self._visible(me, s):
            return None, (404, {"error": "no such session"})
        if (s.get("placement") or {}).get("kind") != "sandbox":
            return None, (400, {"error": "this session isn't sandboxed"})
        if human and me["kind"] != "human":
            return None, (403, {"error": "humans only"})
        if human and (s.get("workspace_status") or {}).get("state") == "discarded":
            return None, (409, {"error": "the sandbox was already discarded", "reason": "discarded"})
        return s, None

    def get_diff(self, me, body, q, sid):
        s, err = self._sandbox(me, sid, human=True)   # snapshot content: humans only (it's for review)
        if err:
            return err
        if VJS.is_vm(s):
            return 409, {**VJS.refusal(s["placement"]), "workspace_status": s.get("workspace_status")}
        busy = self.runner.in_use(sid)
        if busy:   # the agent may be writing: the last status, not a diff of a moving target
            return 409, {**busy, "workspace_status": {**(s.get("workspace_status") or {}), "stale": True}}
        from .tools import Ctx
        from . import sandbox as SB
        r = self.runner.executor("ws_diff", {"placement": s["placement"], **SB.peers(self.runner, s)},
                                 Ctx(cwd="/", timeout=300))
        if not r.ok:
            return 502, {"error": r.text}
        d = json.loads(r.text)
        st = SB.refresh(self.runner, sid, d.pop("status"))
        if d.get("refused"):
            return 409, {**d["refused"], "workspace_status": st}
        return 200, {"workspace": s["placement"]["workspace"], **d, "workspace_status": st}

    def post_merge(self, me, body, q, sid):
        s, err = self._sandbox(me, sid, human=True)
        if err:
            return err
        if VJS.is_vm(s):
            return 409, {**VJS.refusal(s["placement"]), "workspace_status": s.get("workspace_status")}
        if not self.runner.sandboxes:
            return 503, dict(SANDBOXES_OFF)
        fp = body.get("fingerprint")
        if not isinstance(fp, str) or not fp:
            return 400, {"error": "pass the fingerprint from GET /diff: merge only what was reviewed"}
        with self.runner.hold(sid, "merged") as busy:
            if busy:
                return 409, busy
            s, err = self._sandbox(me, sid, human=True)   # as it is now that nothing else can change it
            return err or self._merge(me, sid, s, fp, body)

    def _merge(self, me, sid, s, fp, body):
        from .tools import Ctx
        from . import sandbox as SB
        r = self.runner.executor("ws_merge", {"placement": s["placement"], "handle": s.get("handle") or sid,
                                              "session": sid, "title": s.get("title") or "", "expect": fp,
                                              "force_truncated": body.get("force_truncated") is True,
                                              **SB.peers(self.runner, s)},
                                 Ctx(cwd="/", timeout=600))
        if not r.ok:
            return 502, {"error": r.text}
        d = json.loads(r.text)
        st = SB.refresh(self.runner, sid, d.pop("status", None)) if d.get("status") else SB.refresh(self.runner, sid)
        self.store.emit("session.merge", {"id": sid, "by": me["id"], **{k: d.get(k) for k in (
            "merged", "reason", "merge_rev", "commit_rev", "target_branch")}}, session=sid, actor=me["id"])
        if not d.get("merged"):
            return 409, {**d, "workspace_status": st}
        for x in d.get("went_in") or []:   # sessions whose work this merge had too
            SB.refresh(self.runner, x["session"])
        return 200, {**d, "workspace_status": st}

    def post_discard(self, me, body, q, sid):
        s, err = self._sandbox(me, sid, human=True)
        if err:
            return err
        with self.runner.hold(sid, "discarded") as busy:
            if busy:
                return 409, busy
            s, err = self._sandbox(me, sid, human=True)
            if not err and VJS.is_vm(s):   # discarding a VM job = finishing it: the branch is pushed, the VM deleted
                if not self.runner.vmjobs:
                    return 503, {"error": "VM jobs aren't set up on this server (config \"vm\")", "reason": "vm_disabled"}
                out = self.runner.vmjobs.finish(s["id"], me["id"])
                return (200, {"discarded": True, **out}) if out.get("finished") else (409, out)
            res = err or SW.discard(self.runner, me["id"], s)
        if res[0] == 200:
            self.wake.accounts.leave(sid)
        return res

    def post_sandbox(self, me, body, q, sid):
        """{on: true, allow_dirty?, allow_processes?} / {on: false, discard?}: start or stop sandboxing a live session (switch.py)."""
        s = self._session_for(me, sid)
        if not s:
            return 404, {"error": "no such session"}
        if me["kind"] != "human":
            return 403, {"error": "humans only"}
        on = body.get("on")
        if not isinstance(on, bool):
            return 400, {"error": "`on` must be true or false"}
        if on and (refusal := self._sandbox_refusal(s.get("backend") or "native")):
            return 400, {"error": refusal}
        if VJS.is_vm(s):
            return 409, VJS.refusal(s["placement"])
        code, out = SW.on(self.runner, me, sid, body.get("allow_dirty") is True,
                          body.get("allow_processes") is True) if on else \
            SW.off(self.runner, me, sid, body.get("discard") is True)
        if "session" in out:
            self._with_status(out["session"])
        return code, out

    def pending_merges(self, me, body, q):
        """Every sandboxed session with work not yet in its canonical copy, oldest first (nothing is ever
        cleaned up on its own). ?refresh=1 recomputes idle sessions' status first."""
        from datetime import datetime, timezone
        from . import sandbox as SB
        refresh = self._q(q, "refresh") == "1"
        t = datetime.now(timezone.utc)
        out = []
        for s in self.store.sessions():
            pl = s.get("placement") or {}
            if pl.get("kind") != "sandbox" or not self._visible(me, s):
                continue
            st = s.get("workspace_status") or {}
            if refresh and st.get("state") != "discarded" and not self.runner.in_use(s["id"]):
                st = SB.refresh(self.runner, s["id"]) or st
            if st.get("state") == "discarded" or not st.get("pending"):
                continue
            since = st.get("pending_since") or st.get("created_at") or s["created"]
            secs = max(0, int((t - datetime.fromisoformat(since.replace("Z", "+00:00"))).total_seconds()))
            out.append({"session": s["id"], "handle": s.get("handle"), "title": s["title"], "state": s["state"],
                        "workspace": pl.get("workspace"), "source": pl.get("source"), "branch": st.get("branch"),
                        "pending_since": since, "age_seconds": secs, "age": _age(secs), "workspace_status": st})
        out.sort(key=lambda x: -x["age_seconds"])
        return 200, {"pending": out, "count": len(out)}

    def preview_ticket(self, me, body, q, sid, port):
        s = self._session_for(me, sid)
        if not s:
            return 404, {"error": "no such session"}
        if not self._is_owner(me):
            return 403, {"error": "only the owner of this ligand can open previews"}
        url = self.previews.ticket(s, int(port)) if self.previews else None
        return (200, {"url": url}) if url else (404, {"error": f"nothing is listening on port {port}" if self.previews else "previews aren't set up here"})

    def post_interrupt(self, me, body, q, sid):
        s = self.store.session(sid)
        if not s or not (self._visible(me, s) or self.wake.may_control(me, sid)):
            return 404, {"error": "no such session"}
        done = self.runner.interrupt(sid)
        if not done and self.wake.may_control(me, sid):   # nothing running: the header still says what was asked
            self.wake.job_update(sid, state="stopped", waiting_for_human=False)
        return 200, {"interrupted": done}


def _age(secs: int) -> str:
    d, h, m = secs // 86400, secs % 86400 // 3600, secs % 3600 // 60
    return f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m"


def make_handler(api: Api):
    store = api.store

    class H(BaseHTTPRequestHandler):
        server_version = "ligand/0.1"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # quiet; the event log is the record
            pass

        def _send(self, code: int, obj) -> None:
            data = clean(json.dumps(obj, ensure_ascii=False)).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def send_response(self, code, message=None, csp="frame-ancestors 'self'"):
            super().send_response(code, message)
            # A preview (previews.py) is a page an agent wrote, under the same domain, so the browser sends it ligand's cookie along:
            # it must not put ligand in a frame or load anything from it.
            self.send_header("Content-Security-Policy", csp)
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")

        def _https(self):
            return self.headers.get("X-Forwarded-Proto") == "https"

        def _cookies(self):
            return cookies("; ".join(self.headers.get_all("Cookie") or []))

        def _login(self):
            return self._cookies().get(("__Host-" if self._https() else "") + COOKIE)

        def _set_login(self, value, age):
            secure = "; Secure" if self._https() else ""
            self.send_header("Set-Cookie", f"{'__Host-' if secure else ''}{COOKIE}={value}; Path=/; HttpOnly; SameSite=Strict; Max-Age={age}{secure}")
            if OLD_COOKIE in self._cookies():
                self.send_header("Set-Cookie", f"{OLD_COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0{secure}")

        def _me(self):
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                return store.participant_by_key(auth[7:].strip())
            c = self._login()  # EventSource can't send headers
            return store.participant_by_login(c) if c else None

        def _static(self, path):
            rel = "index.html" if path in ("", "/") else path.lstrip("/")
            fp = os.path.realpath(os.path.join(WEB_DIR, rel))
            if not fp.startswith(WEB_DIR + os.sep) or not os.path.isfile(fp):
                return self._send(404, {"error": "not found"})
            with open(fp, "rb") as f:
                data = f.read()
            ctype = mimetypes.guess_type(fp)[0] or "application/octet-stream"
            if fp.endswith((".js", ".mjs")):
                ctype = "text/javascript"
            self.send_response(200)
            self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text/") else ""))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def _session_cookie(self, method):
            """POST: Bearer key -> HttpOnly cookie for EventSource. DELETE: clear it."""
            c = self._login()
            if method == "DELETE":
                if self.headers.get("X-Ligand") != "1":
                    return self._send(403, {"error": "missing X-Ligand: 1"})
                if c:
                    store.logout(c)
                self.send_response(204)
                self._set_login("", 0)
                self.end_headers()
                return
            auth = self.headers.get("Authorization", "")
            me = store.participant_by_key(auth[7:].strip()) if auth.startswith("Bearer ") else None
            if not me or self.headers.get("X-Ligand") != "1":
                return self._send(401, {"error": "need Bearer key and X-Ligand: 1"})
            if me.get("trust") == "door":
                return self._send(403, {"error": "this key is only for the board"})
            if me.get("trust") in ("pewter", "pewter-control"):
                return self._send(403, {"error": "this key is only for Pewter"})
            data = json.dumps({"participant": me}).encode()
            if not c or (store.participant_by_login(c) or {}).get("id") != me["id"]:      # every page load comes by here
                if c:
                    store.logout(c)
                c = store.login(me["id"])
            self.send_response(200)
            self._set_login(c, 31536000)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _handle_mcp(self, method: str):
            from . import cred_proxy as CP
            from . import pewter_mcp as PM
            self.close_connection = True
            self.unread = 0
            mcp = getattr(api.runner, "pewter_mcp", None)
            peer = self.client_address[0] if self.client_address else ""
            if (mcp is None
                    or peer not in ("127.0.0.1", "::1", "::ffff:127.0.0.1")
                    or "X-Forwarded-For" in self.headers
                    or "X-Real-IP" in self.headers):
                return PM.PewterMcpBridge._reply_json(self, 404, {"error": "not found"})
            if method != "POST":
                return PM.PewterMcpBridge._reply_json(self, 405, {"ok": False, "error": "POST only"})
            try:
                raw = CP._read_http_body(self.headers, self.rfile, mcp.max_body_bytes)
            except CP._HttpError as err:
                return PM.PewterMcpBridge._reply_json(self, err.status, {"ok": False, "error": err.message})
            code, obj = mcp.handle_call(self.headers, raw)
            return PM.PewterMcpBridge._reply_json(self, code, obj)

        def _dispatch(self, method: str):
            u = urlparse(self.path)
            if method == "GET" and not u.path.startswith("/api/"):
                return self._static(u.path)
            if u.path == "/api/auth/session" and method in ("POST", "DELETE"):
                return self._session_cookie(method)
            me = self._me()
            if not me:
                return self._send(401, {"error": "unauthorized"})
            if me.get("trust") == "door" and (method, u.path) not in (("GET", "/api/board/posts"), ("POST", "/api/board/posts")):
                return self._send(403, {"error": "this key is only for the board"})     # every user of the machine has it
            if me.get("trust") == "pewter" and (method, u.path) != ("POST", "/api/pewter/wake"):
                return self._send(403, {"error": "this key is only for Pewter wakes"})  # the waker's (pewter_wake.py)
            if me.get("trust") == "pewter-control":   # Pewter's #jobs bridge: stop/pause/resume what a Pewter wake started
                ctl = re.fullmatch(r"/api/sessions/(ses_\w+)/(?:interrupt|vm/finish|vm/resize)|/api/swarms/(swm_\w+)/(?:pause|resume|end)", u.path)
                switch = method == "PATCH" and re.fullmatch(r"/api/sessions/(ses_\w+)", u.path)   # backend/model (patch_session)
                picker = method == "GET" and u.path in ("/api/pewter/projects", "/api/pewter/dirs")
                if switch:
                    if not api.wake.may_control(me, switch.group(1)):
                        return self._send(403, {"error": "this key only changes jobs that Pewter started"})
                elif not picker and (method != "POST" or not ctl or not api.wake.may_control(me, ctl.group(1) or ctl.group(2))):
                    return self._send(403, {"error": "this key only stops jobs that Pewter started"})
            if method != "GET" and self.headers.get("X-Ligand") != "1":
                return self._send(403, {"error": "missing X-Ligand: 1"})
            q = parse_qs(u.query)
            if method == "GET" and u.path == "/api/events":
                return self._sse(me, q)
            if method == "POST" and u.path == "/api/blobs":
                return self._upload(me, q)
            mt = re.fullmatch(r"/api/blobs/(blob_[0-9a-f]+)", u.path)
            if method == "GET" and mt:
                return self._blob(me, mt.group(1))
            body = {}
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                if n > 2_000_000:
                    return self._send(413, {"error": "body too large"})
                try:
                    self.unread = 0
                    body = json.loads(self.rfile.read(n))
                except ValueError:
                    return self._send(400, {"error": "invalid JSON"})
            for m, pat, fn in api.routes:
                mt = re.fullmatch(pat, u.path)
                if m == method and mt:
                    try:
                        code, obj = fn(me, body, q, *mt.groups())
                    except (WikiError, BoardError, SwarmError) as e:
                        code, obj = e.status, {"error": str(e)}
                    except ProjectError as e:   # the worker couldn't read/write the file
                        code, obj = 502, {"error": str(e)}
                    except (ValueError, TypeError) as e:
                        code, obj = 400, {"error": str(e)}
                    except Exception as e:  # noqa: BLE001 - never drop the connection without an answer
                        code, obj = 500, {"error": f"{type(e).__name__}: {e}"}
                    return self._send(code, obj)
            return self._send(404, {"error": "not found"})

        def _upload(self, me, q):
            """POST /api/blobs: multipart/form-data (field `file`) or the raw bytes (name in ?name=)."""
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return self._send(411, {"error": "need a Content-Length"})
            if n > media.UPLOAD_MAX + 64 * 1024:
                self.close_connection = True   # don't read 100s of MB just to refuse them
                return self._send(413, {"error": f"too large: the limit is {media.UPLOAD_MAX // 2**20} MB"})
            self.unread = 0
            raw = self.rfile.read(n)
            ctype = self.headers.get("Content-Type", "")
            name = (q.get("name") or [""])[0]
            if ctype.lower().startswith("multipart/form-data"):
                from email.parser import BytesParser
                from email.policy import HTTP
                msg = BytesParser(policy=HTTP).parsebytes(
                    f"Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n".encode() + raw)
                parts = [p for p in (msg.iter_parts() if msg.is_multipart() else [])
                         if p.get_param("name", header="content-disposition") == "file"] or \
                        [p for p in (msg.iter_parts() if msg.is_multipart() else []) if p.get_filename()]
                if not parts:
                    return self._send(400, {"error": "multipart upload needs a `file` field"})
                raw, name = parts[0].get_payload(decode=True) or b"", parts[0].get_filename() or name
            code, obj = api.upload_blob(me, raw, name)
            return self._send(code, obj)

        def _blob(self, me, bid):
            info = store.blob_info(bid)
            if not info or not api.can_read_blob(me, bid):
                return self._send(404, {"error": "no such blob"})
            data = store.read_blob(bid)
            image = info["mime"] in media.IMAGE_MIMES and media.sniff(data) == info["mime"]
            self.send_response(200, csp="sandbox; default-src 'none'; frame-ancestors 'self'")
            self.send_header("Content-Type", info["mime"] if image else "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Disposition", f'{"inline" if image else "attachment"}; filename="{bid}"')
            self.send_header("Cache-Control", "private, max-age=31536000, immutable")   # content-addressed
            self.end_headers()
            self.wfile.write(data)

        def _handle(self, method):
            """_dispatch, and nothing of this request is left for the next one on the same connection to be read as a request."""
            if urlparse(self.path).path == "/mcp/pewter":
                return self._handle_mcp(method)
            n = self.headers.get("Content-Length") or "0"
            if "Transfer-Encoding" in self.headers or not (n.isascii() and n.isdigit()) or len(self.headers.get_all("Content-Length") or []) > 1:
                self.close_connection = True
                return self._send(411, {"error": "need a plain Content-Length"})
            self.unread = int(n)
            preview = api.previews and api.previews.name(self.headers.get("Host"))
            try:
                if preview:
                    api.previews.serve(self, method, *preview)
                elif method in ("HEAD", "OPTIONS"):
                    self.send_error(501)
                else:
                    self._dispatch(method)
            finally:
                if 0 < self.unread <= 2_000_000 and not self.close_connection:      # it was refused before its body was read
                    self.rfile.read(self.unread)
                elif self.unread:
                    self.close_connection = True

        def do_GET(self):
            self._handle("GET")

        def do_HEAD(self):
            self._handle("HEAD")

        def do_OPTIONS(self):
            self._handle("OPTIONS")

        def do_POST(self):
            self._handle("POST")

        def do_PATCH(self):
            self._handle("PATCH")

        def do_PUT(self):
            self._handle("PUT")

        def do_DELETE(self):
            self._handle("DELETE")

        def _sse(self, me, q):
            sid = (q.get("session") or [None])[0]
            if sid:
                s = store.session(sid)
                if not s or not api._visible(me, s):
                    return self._send(404, {"error": "no such session"})
            # no cursor = live only (a client loads state with GETs, then resumes from their event_seq);
            # replaying the whole history on every page load got slower as the log grew
            last = self.headers.get("Last-Event-ID") or (q.get("after") or [None])[0]
            try:
                cursor = int(last) if last is not None else store.last_seq
            except ValueError:
                cursor = store.last_seq
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True
            visible: dict[str, bool] = {}
            owner = bool(api.runner.board) and api.runner.board.participant_author(me, "x")[0] == "person"
            try:
                while not store.closing.is_set():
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
                        if not ses and typ not in ("participant.created", "wiki.edited", "prompt.updated", "board.posted", "board.delivered", "board.imported") \
                                and not (typ in ("swarm.created", "swarm.updated") and owner):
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


def serve(store: Store, runner: Runner, models: list[dict], host: str, port: int, previews: str | None = None) -> ThreadingHTTPServer:
    api = Api(store, runner, models)
    store.spawn(api.search.run, name="search-index")
    if previews:
        api.previews = Previews(runner, previews)
        store.spawn(api.previews.watch, name="previews")
    httpd = ThreadingHTTPServer((host, port), make_handler(api))
    httpd.daemon_threads = True
    norm_host = (host or "").strip().lower()
    if getattr(runner, "pewter_mcp", None) is not None and norm_host in ("127.0.0.1", "localhost", "::1", "0.0.0.0", "::", ""):
        addr_port = int(httpd.server_address[1])
        loop_h = "[::1]" if norm_host in ("::1", "::") else "127.0.0.1"
        runner.pewter_mcp.set_server_url(f"http://{loop_h}:{addr_port}/mcp/pewter")
        store.spawn(lambda: (store.closing.wait(), runner.pewter_mcp.set_server_url(None)), name="pewter-mcp-url")
    threading.Thread(target=httpd.serve_forever, daemon=True, name="http").start()
    return httpd
