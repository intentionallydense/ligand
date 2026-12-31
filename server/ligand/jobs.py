"""Background jobs: `bash` with background=true, plus job_status / job_kill / job_list (docs/wire.md, Jobs).

The worker starts each job in its own process group as the session user and keeps nothing in memory: pid,
log and exit code live in files under ~/.cache/ligand/sessions/<sid>/jobs/ (tools.job_*). The server keeps
the session's job list on `session.jobs` and polls running jobs. When one ends it appends a `notice` item
(kind "job") that the model sees as a user-side message, and wakes the session the way queue/steer do:
- a turn is running: the notice joins it and the model sees it at its next step (like a steer);
- idle: a new turn starts so the agent can react;
- rate-limited: the turn starts once `backoff_until` has passed;
- its sandbox is being merged or discarded: the turn starts afterwards (never, if discarded);
- ended: the notice is recorded, nothing wakes.
Never more than WAKE_CAP job-woken turns in a row without a human message, and none after the user interrupted
until they write again (wake_blocked); the notices are still recorded and seen with the next human message.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone

from . import tools as T
from .store import new_id, now

POLL_SECS = 2.0
MAX_RUNNING = 8          # per session
KEEP_FINISHED = 20       # finished jobs kept on session.jobs (their logs stay on disk)
NOTICE_LINES = 20        # output lines quoted in the exit notice
# each call mounts the overlay anew, and the kernel keeps what a mount has looked up (found 12-17, with a dev server)
OVERLAY_NOTE = ("\nThis folder isn't a git project, so its sandbox is an overlay: a running job doesn't see files that are changed after it started. "
                "Restart a server or a watcher after an edit.")
WAKE_CAP = 5             # job-woken turns in a row without a human message; past that, notices don't wake


def _dur(secs: float) -> str:
    secs = max(0, int(secs))
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m {secs % 60}s"
    return f"{secs // 3600}h {secs % 3600 // 60}m"


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _epoch(iso: str | None) -> float | None:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() if iso else None


class Jobs:
    def __init__(self, runner, spill_dir: str):
        self.runner = runner
        self.root = spill_dir           # same cache root as spill files
        self.interval = POLL_SECS
        self.lock = threading.RLock()    # read-modify-write of session.jobs
        self.deferred: set[str] = set()  # sessions to wake once their rate-limit backoff ends
        self.killing: set[str] = set()   # job ids being stopped by job_kill (no wake-up notice for those)
        self._thread: threading.Thread | None = None

    def job_dir(self, sid: str) -> str:
        from .loop import _safe
        return f"{self.root}/{_safe(sid)}/jobs"

    # ---- session.jobs ---------------------------------------------------------------------------------
    def _jobs(self, sid: str) -> list[dict]:
        return list((self.runner.store.session(sid) or {}).get("jobs") or [])

    def _save(self, sid: str, jobs: list[dict]) -> None:
        done = [j for j in jobs if j["state"] != "running"]
        drop = {j["id"] for j in done[:-KEEP_FINISHED]} if len(done) > KEEP_FINISHED else set()
        self.runner.store.update_session(sid, {"jobs": [j for j in jobs if j["id"] not in drop]})

    def _update(self, sid: str, jid: str, patch: dict) -> dict | None:
        with self.lock:
            jobs = self._jobs(sid)
            for j in jobs:
                if j["id"] == jid:
                    if j["state"] != "running":   # someone else finished it first
                        return None
                    j.update(patch)
                    self._save(sid, jobs)
                    return j
        return None

    def _find(self, session: dict, job: str) -> dict | None:
        return next((j for j in self._jobs(session["id"]) if j["id"] == job), None)

    # ---- tools ------------------------------------------------------------------------------------
    def start(self, session: dict, command: str, call_id: str = "") -> T.ToolResult:
        sid = session["id"]
        if not isinstance(command, str) or not command.strip():
            return T.ToolResult(False, "give a command", "bad arguments")
        with self.lock:
            running = [j for j in self._jobs(sid) if j["state"] == "running"]
            if len(running) >= MAX_RUNNING:
                return T.ToolResult(False, f"{len(running)} jobs are already running in this session (max "
                                           f"{MAX_RUNNING}); wait for one or job_kill it", "too many jobs")
            jid = new_id("job")
            r = self.runner.executor("job_start", {"dir": self.job_dir(sid), "job": jid, "command": command},
                                     self.runner.tool_ctx(session))   # sandboxed sessions: the job runs in bwrap
            if not r.ok:
                return T.ToolResult(False, f"could not start the job: {r.text}", "error", cwd=r.cwd)
            info = json.loads(r.text)
            job = {"id": jid, "command": command[:500], "call_id": call_id, "state": "running", "exit_code": None,
                   "pid": info["pid"], "log": info["log"], "started": now(), "ended": None}
            self._save(sid, self._jobs(sid) + [job])
        self.ensure_watcher()
        return T.ToolResult(True, f"started background job {jid} (pid {info['pid']}).\nOutput: {info['log']}\n"
                                  "You'll get a notice when it exits (and be woken if idle). job_status shows its "
                                  "output so far; job_kill stops it." + (OVERLAY_NOTE if (session.get("placement") or {}).get("workspace") == "overlay" else ""), f"job {jid} started")

    def status(self, session: dict, job: str, lines: int = 40) -> T.ToolResult:
        j = self._find(session, job)
        if not j:
            return T.ToolResult(False, f"no job {job!r} in this session (job_list shows them)", "not found")
        r = self.runner.executor("job_tail", {"dir": self.job_dir(session["id"]), "job": job, "lines": lines},
                                 T.Ctx(cwd=session["placement"]["path"]))
        if not r.ok:
            return T.ToolResult(False, r.text, "error")
        st = json.loads(r.text)
        if j["state"] == "running" and st["state"] != "running":
            self._finish(session["id"], j, st)   # noticed here before the watcher: same notice, same wake
            j = self._find(session, job) or j
        state = j["state"] if j["state"] != "running" else st["state"]
        head = f"job {job}: {state}" + (f", exit {j['exit_code']}" if j.get("exit_code") is not None else "") \
            + f", started {j['started']}" + (f", ended {j['ended']}" if j.get("ended") else "") \
            + f"\ncommand: {j['command']}\nlog: {j['log']} ({st.get('bytes', 0)} bytes)"
        return T.ToolResult(True, head + f"\n--- last {lines} lines ---\n" + (st.get("tail") or "(no output yet)"),
                            f"{state}")

    def kill(self, session: dict, job: str) -> T.ToolResult:
        sid = session["id"]
        j = self._find(session, job)
        if not j:
            return T.ToolResult(False, f"no job {job!r} in this session", "not found")
        if j["state"] != "running":
            return T.ToolResult(True, f"job {job} already {j['state']}", j["state"])
        self.killing.add(job)
        try:
            r = self.runner.executor("job_kill", {"dir": self.job_dir(sid), "job": job},
                                     T.Ctx(cwd=session["placement"]["path"], timeout=30))
        finally:
            self.killing.discard(job)
        if not r.ok:
            return T.ToolResult(False, r.text, "error")
        st = json.loads(r.text)
        # whoever asked for the kill knows: record it without a wake-up notice
        self._update(sid, job, {"state": st["state"], "exit_code": st.get("exit_code"),
                                "ended": _iso(st.get("ended")) or now()})
        return T.ToolResult(True, f"job {job}: {st['state']}\n--- last lines ---\n{st.get('tail') or ''}",
                            st["state"])

    def listing(self, session: dict) -> T.ToolResult:
        jobs = self._jobs(session["id"])
        if not jobs:
            return T.ToolResult(True, "no background jobs in this session", "0 jobs")
        lines = [f"{j['id']}  {j['state']}" + (f" (exit {j['exit_code']})" if j.get("exit_code") is not None else "")
                 + f"  started {j['started']}  {j['command'][:120]}" for j in jobs]
        return T.ToolResult(True, "\n".join(lines), f"{len(jobs)} jobs")

    # ---- watching -------------------------------------------------------------------------------------
    def resume(self) -> int:
        """At server start: watch jobs left running by an earlier process (the worker re-adopts them)."""
        n = sum(1 for s in self.runner.store.sessions() for j in s.get("jobs") or [] if j["state"] == "running")
        if n:
            self.ensure_watcher()
        return n

    def ensure_watcher(self) -> None:
        with self.lock:
            if self._thread and self._thread.is_alive():
                return
            self._thread = self.runner.store.spawn(self._watch, name="jobs")

    def _watch(self) -> None:
        st = self.runner.store
        while not st.closing.is_set():
            try:
                if not self.poll_once():
                    with self.lock:
                        if not self.deferred and not self.runner.folder.parked() and not any(
                                j["state"] == "running" for s in self.runner.store.sessions()
                                for j in s.get("jobs") or []):
                            self._thread = None
                            return
            except Exception as e:  # noqa: BLE001 - keep watching; the error is on the record
                if st.closing.is_set():
                    return
                st.emit("jobs.error", {"error": str(e)[:300]})
            st.closing.wait(self.interval)

    def poll_once(self) -> bool:
        """One look at every running job and deferred wake. True if anything is still pending."""
        pending = False
        for s in self.runner.store.sessions():
            running = [j for j in s.get("jobs") or [] if j["state"] == "running" and j["id"] not in self.killing]
            if not running:
                continue
            r = self.runner.executor("job_poll", {"jobs": [{"dir": self.job_dir(s["id"]), "job": j["id"]}
                                                           for j in running], "lines": NOTICE_LINES},
                                     T.Ctx(cwd="/"))
            if not r.ok:   # worker down: try again next time
                pending = True
                continue
            states = json.loads(r.text)
            for j in running:
                st = states.get(j["id"]) or {}
                if st.get("state", "running") == "running":
                    pending = True
                else:
                    self._finish(s["id"], j, st)
        for sid in list(self.deferred):
            if not self._try_deferred(sid):
                pending = True
        for sid in self.runner.folder.parked():   # a "Fold now" waiting out a rate limit
            self.runner.folder.resume(sid)
            pending = True
        return pending

    def _finish(self, sid: str, job: dict, st: dict) -> None:
        ended = _iso(st.get("ended")) or now()
        j = self._update(sid, job["id"], {"state": st["state"], "exit_code": st.get("exit_code"), "ended": ended})
        if j is None:
            return
        took = _dur((_epoch(ended) or time.time()) - (_epoch(j["started"]) or time.time()))
        what = {"exited": f"exited {j['exit_code']}", "lost": "was lost (its process is gone and left no exit "
                "code: the machine or worker may have restarted)", "killed": "was killed"}.get(j["state"], j["state"])
        # indented, every line: a log must not be able to end the quote and go on as "[sent ...]", a person's message
        tail = "\n".join("    " + x for x in (st.get("tail") or "").rstrip().splitlines())
        text = f"Background job {j['id']} (`{' '.join(j['command'].split())[:200]}`) {what} after {took}." \
            + (f"\nLast lines of {j['log']}:\n\n{tail}" if tail else f"\nNo output (log: {j['log']}).")
        self.deliver(sid, text, j)

    def deliver(self, sid: str, text: str, job: dict) -> None:
        """Append the notice and wake the session, reusing the queue/steer paths (see the module docstring)."""
        r, st = self.runner, self.runner.store
        body = {"kind": "job", "text": text, "job": job}
        with r.lock:   # atomic against a turn ending (Runner._run's finally takes the same lock)
            s = st.session(sid)
            running = r.active_turn.get(sid)
            if running:
                st.add_item(sid, running, s["agent"], "notice", body)
                return
            why = self.wake_blocked(sid)
            t = st.create_turn({"id": new_id("trn"), "session": sid, "actor": s["agent"], "client_id": None,
                                "started": now(), "ended": None, "wake": None if why else "job"})
            st.add_item(sid, t["id"], s["agent"], "notice", body)
            if s["state"] == "ended" or why:
                if why:
                    self.note_not_woken(sid, t["id"], why)
                if why == "paused":
                    r.swarms.kept(sid)
                st.end_turn(t["id"])
                return
            if self._backing_off(s) or sid in r.held:   # or its sandbox is being merged or discarded
                st.end_turn(t["id"])
                self.deferred.add(sid)
                self.ensure_watcher()
                return
            r.start_turn(sid, t)

    def wake_blocked(self, sid: str, but: str | None = None) -> str | None:
        """Why a job notice must not start a turn now (None = it may). Worked out from the session's items, so it
        holds across restarts: since the last human message, the user interrupted the session, or the agent has
        already been woken cap() times (an agent looping on short jobs must not run forever unattended).
        `but`: a turn that doesn't count."""
        st = self.runner.store
        s = st.session(sid)
        if self.runner.sandbox_off(s):
            return "sandboxes_disabled"
        if ((s or {}).get("workspace_status") or {}).get("state") == "discarded":
            return "discarded"
        sw = self.runner.swarms.of(s) if self.runner.swarms else None
        if sw and sw["state"] == "paused":
            return "paused"
        items = [i for i in st.items(sid) if not (i.get("queued") or i.get("cancelled"))]
        humans = {p["id"] for p in st.participants() if p["kind"] == "human"}
        last = max((n for n, i in enumerate(items) if self._from_person(i, humans)), default=-1)
        since = items[last + 1:]
        if any(i["type"] == "notice" and i.get("interrupted") for i in since):
            return "interrupted"
        own = items[last]["turn"] if last >= 0 else None
        woken = {i["turn"] for i in since if i["turn"] not in (own, but) and (
            i["type"] == "tool_call" or (i["type"] == "message" and i.get("role") == "assistant"))}
        if len(woken) >= self.cap(s):
            return "cap"
        return None if s else "gone"

    def cap(self, s: dict | None) -> int:
        """More for a member of a swarm: they are meant to go back and forth, and the swarm has limits of its own."""
        from .swarm import WAKE_CAP as more
        if isinstance((s or {}).get("crew"), dict):   # a #jobs crew (pewter_wake, docs/job-peers.md): also meant to go back and forth
            return more
        return more if self.runner.swarms and self.runner.swarms.of(s) else WAKE_CAP

    def person_after(self, sid: str, at: str, why: str) -> bool:
        """Was `at` after what `why` ("interrupted", "cap") goes by: the last Stop, or the last thing a person wrote? Only then a post of
        theirs, which may have been kept for days, is a new word that lifts it."""
        st = self.runner.store
        humans = {p["id"] for p in st.participants() if p["kind"] == "human"}
        return all(at >= (i.get("pressed") or i["at"]) for i in st.items(sid) if not (i.get("queued") or i.get("cancelled"))
                   and (i["type"] == "notice" and i.get("interrupted") if why == "interrupted" else self._from_person(i, humans)))

    @staticmethod
    def _from_person(i: dict, humans: set[str]) -> bool:
        """Something a person wrote, here or on the board: the count of wakes starts again."""
        return i["type"] == "message" and i.get("role") == "user" and (i.get("actor") in humans or i.get("person") is True) \
            and not i.get("hook_feedback") \
            or i["type"] == "notice" and i.get("kind") in ("board", "late") and bool(i.get("person"))

    def note_not_woken(self, sid: str, turn: str, why: str) -> None:
        """Say once (per human message) why a job notice didn't wake the agent."""
        st = self.runner.store
        humans = {p["id"] for p in st.participants() if p["kind"] == "human"}
        for i in reversed(st.items(sid)):
            if not (i.get("queued") or i.get("cancelled")) and self._from_person(i, humans):
                break
            if i["type"] == "notice" and i.get("kind") == "job_wake_paused":
                return
        text = {"sandboxes_disabled": "Background job notices won't wake the agent: sandboxed sessions are turned "
                                      "off on this server.",
                "discarded": "Background job notices won't wake the agent: the session's sandbox was discarded.",
                "interrupted": "Background job notices won't wake the agent: the session was interrupted. "
                               "They will be seen with your next message.",
                "paused": "Background job notices won't wake the agent: its swarm is paused. They will be seen when it goes on.",
                "cap": f"Background job notices won't wake the agent: it has been woken {self.cap(st.session(sid))} times in a "
                       "row without a message from you. They will be seen with your next message."}.get(why, why)
        st.add_item(sid, turn, st.session(sid)["agent"], "notice", {"kind": "job_wake_paused", "reason": why,
                                                                    "text": text})

    @staticmethod
    def _backing_off(s: dict) -> bool:
        return s["state"] == "rate_limited" and (_epoch(s.get("backoff_until")) or 0) > time.time()

    def _try_deferred(self, sid: str) -> bool:
        """Wake a session whose job notice arrived during a rate-limit backoff. True when settled."""
        r, st = self.runner, self.runner.store
        with r.lock:
            s = st.session(sid)
            if not s or s["state"] == "ended" or r.active_turn.get(sid):
                self.deferred.discard(sid)   # a running turn sees the notice in its history
                return True
            if self._backing_off(s) or sid in r.held:
                return False
            self.deferred.discard(sid)
            why = self.wake_blocked(sid)
            if why:
                return True
            t = st.create_turn({"id": new_id("trn"), "session": sid, "actor": s["agent"], "client_id": None,
                                "started": now(), "ended": None, "wake": "job"})
            r.start_turn(sid, t)
            return True


def tools() -> dict:
    """Model-facing job tools, in SESSION_TOOLS form: name -> (schema, fn(runner, session, **args))."""
    return {
        "job_status": (T._schema("job_status", "State of a background job (running / exited / killed / lost), its "
                                               "exit code and the last lines of its output.",
                                 {"job": {"type": "string"}, "lines": {"type": "integer",
                                                                      "description": "default 40, max 500"}},
                                 ["job"]),
                       lambda rn, s, job, lines=40: rn.jobs.status(s, job, lines)),
        "job_kill": (T._schema("job_kill", "Stop a background job: TERM, then KILL after 3 s, to its whole "
                                           "process group.", {"job": {"type": "string"}}, ["job"]),
                     lambda rn, s, job: rn.jobs.kill(s, job)),
        "job_list": (T._schema("job_list", "This session's background jobs, running and recently finished.", {}, []),
                     lambda rn, s: rn.jobs.listing(s)),
    }
