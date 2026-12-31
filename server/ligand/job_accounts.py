"""Job accounts (docs/job-accounts.md): each #jobs agent posts as its own Pewter account, `@job-<handle>[-<peer>]`.

The accounts belong to a Matrix application service (config `pewter.appservice`); without that key nothing here does
anything and every agent posts as @ligand, as before. This is the lifecycle: make the account and bring it into the job's
room when an agent starts, take it out when the agent is done. pewter.py posts as it, and tells `failed` when it couldn't.

Best effort, but never silent: when a step fails the agent posts as @ligand with its name in front, and ligand says so in
the job's thread, once per job and reason. The appservice token stays in this process (Pewter._auth): it can post as
every job, so no VM, worker, event or message ever gets it."""
from __future__ import annotations

import hashlib
import re
import threading
import time
import uuid

from . import pewter as PW

LOCAL_MAX = 80      # characters of an account's localpart (Matrix allows 255 for the whole id)
LEAVE_WAIT_S = 600   # an account leaves after its session's turn, or after this
NAME_MAX = 100      # of a display name
CLAIM = "pewter_user:{local}"             # setting: the session that has this account
SAID = "pewter.account_said:{job}:{why}"  # setting: this job's thread has been told this


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")


def base_name(handle: str, peer: str | None = None) -> str:
    """The display name without its model: `honest-toad`, `honest-toad · neon`."""
    return slug(handle) + (f" · {peer}" if peer else "")


class Accounts:
    def __init__(self, wake):
        self.wake, self.store, self.runner = wake, wake.store, wake.runner
        self._claim_lock = threading.Lock()

    @property
    def pw(self) -> PW.Pewter | None:
        """Pewter, if it has an appservice."""
        pw = self.runner.pewter
        return pw if pw is not None and pw.appservice else None

    # ---- names -------------------------------------------------------------------------------------------------------
    def _of(self, s: dict) -> tuple[str, str | None]:
        """(the job's coordinator, this session's peer name or None)."""
        crew = s.get("crew") if isinstance(s.get("crew"), dict) else {}
        coord = crew.get("job") or s["id"]
        return coord, (crew.get("name") if coord != s["id"] else None)

    def _base(self, s: dict) -> str:
        coord, peer = self._of(s)
        c = s if coord == s["id"] else self.store.session(coord) or s
        return base_name(c.get("handle") or c["id"], peer)

    def display(self, s: dict) -> str:
        return f"{self._base(s)} ({self.model_label(s)})"[:NAME_MAX]

    def model_label(self, s: dict) -> str:
        r, m = self.runner, s.get("model") or "?"
        try:
            meta = {"claude-code": lambda: r.cc_model_meta, "agy": lambda: r.agy_model_meta}.get(
                s.get("backend") or "native", r.model_list)()
            return str(next((x.get("label") for x in meta if x.get("id") == m), None) or m)
        except Exception:  # noqa: BLE001 - no list: the id will do
            return m

    def _claim(self, s: dict) -> str:
        """A free localpart for this session, kept for it: an account is never handed to a second session."""
        base = (self.pw.appservice["prefix"] + slug(self._base(s)))[:LOCAL_MAX].rstrip("-")
        with self._claim_lock:
            for n in range(1, 1000):
                local = base if n == 1 else f"{base}-{n}"
                key = CLAIM.format(local=local)
                if self.store.setting(key) in (None, s["id"]):
                    self.store.set_setting(key, s["id"])
                    return local
        raise RuntimeError(f"no free account name like {base}")

    # ---- in and out of the room ------------------------------------------------------------------------------------------
    def open(self, sid: str, room: str, thread: str) -> str | None:
        """The session's own account, registered, named and in the room; kept on the session (`pewter_user`,
        `pewter_room`). None: it posts as @ligand (no appservice, or a step failed, which the thread is told)."""
        pw = self.pw
        s = self.store.session(sid)
        if pw is None or not s:
            return None
        who = f"the account for {self._base(s)}"
        try:
            local = self._claim(s)
            uid = who = f"@{local}:{pw.server_name}"
            pw.register(local)
            pw.set_display_name(uid, self.display(s))
            self._enter(pw, uid, room)
        except Exception as e:  # noqa: BLE001 - the job runs either way
            self.say(self._of(s)[0], room, thread, f"couldn't set up {who}", self.reason(e))
            return None
        self.store.update_session(sid, {"pewter_user": uid, "pewter_room": room})
        return uid

    @staticmethod
    def reason(e: Exception) -> str:
        """In words that may be posted. Only Pewter's own errors are quoted: another one's text could hold anything."""
        return str(e)[:300] if isinstance(e, (PW.MatrixError, PW.Unreachable)) else type(e).__name__

    @staticmethod
    def _enter(pw: PW.Pewter, uid: str, room: str) -> None:
        try:
            pw.call("POST", f"/rooms/{PW.q(room)}/invite", {"user_id": uid})
        except PW.MatrixError as e:
            if e.status != 403:
                raise
            try:   # 403 is also what an account that is in the room already gets: then joining works
                pw.call("POST", f"/rooms/{PW.q(room)}/join", {}, as_user=uid)
                return
            except PW.MatrixError:
                raise e from None      # the invite is what went wrong
        pw.call("POST", f"/rooms/{PW.q(room)}/join", {}, as_user=uid)

    def leave(self, sid: str) -> None:
        """The agent is done: its account leaves the room (in the background). Not deactivated: the history keeps its name."""
        s = self.store.session(sid)
        if self.pw is None or not s or not s.get("pewter_user") or s.get("pewter_left"):
            return
        self.store.update_session(sid, {"pewter_left": True})
        self.store.spawn(self._leave, (sid,), name=f"pewter-leave-{sid}")

    def _leave(self, sid: str) -> None:
        end = time.monotonic() + LEAVE_WAIT_S
        while sid in self.runner.active and time.monotonic() < end:   # its last turn may still have a word to post
            if self.store.closing.wait(0.2):
                break
        with self.wake._lock("account:" + sid):
            s, pw = self.store.session(sid), self.pw
            if not s.get("pewter_left") or pw is None:    # taken up again meanwhile
                return
            uid, room = s["pewter_user"], s["pewter_room"]
            try:
                try:
                    pw.call("POST", f"/rooms/{PW.q(room)}/leave", {}, as_user=uid)
                except PW.MatrixError:
                    if uid in pw.call("GET", f"/rooms/{PW.q(room)}/joined_members")["joined"]:
                        raise
            except Exception as e:  # noqa: BLE001
                self._say_for(s, f"{uid} is done but couldn't leave the room", self.reason(e), fallback=False)

    def rejoin(self, sid: str) -> None:
        """An archived job is taken up again (unarchived): its account comes back."""
        s = self.store.session(sid)
        if self.pw is None or not s or not s.get("pewter_left") \
                or ((s.get("placement") or {}).get("vm") or {}).get("state") == "deleted":
            return
        self.store.update_session(sid, {"pewter_left": False})
        self.store.spawn(self._rejoin, (sid,), name=f"pewter-rejoin-{sid}")

    def _rejoin(self, sid: str) -> None:
        with self.wake._lock("account:" + sid):
            s, pw = self.store.session(sid), self.pw
            if s.get("pewter_left") or pw is None:
                return
            try:
                self._enter(pw, s["pewter_user"], s["pewter_room"])
            except Exception as e:  # noqa: BLE001
                self._say_for(s, f"{s['pewter_user']} couldn't come back into the room", self.reason(e))

    def rename(self, sid: str) -> None:
        """The session has another model: its display name says so (in the background)."""
        s = self.store.session(sid)
        if self.pw is None or not s or not s.get("pewter_user"):
            return

        def run():
            try:
                self.pw.set_display_name(s["pewter_user"], self.display(s))
            except Exception as e:  # noqa: BLE001 - the name is old, the posts are fine
                self.store.emit("pewter.account_failed", {"session": sid, "what": "rename", "reason": self.reason(e)})
        self.store.spawn(run, name=f"pewter-rename-{sid}")

    # ---- saying so -------------------------------------------------------------------------------------------------------
    def failed(self, session: dict, why: str) -> None:
        """pewter.py: this session's post or fetch had to go out as @ligand."""
        s = self.store.session(session["id"]) or session
        self._say_for(s, f"couldn't use {s.get('pewter_user')}", why)

    def _say_for(self, s: dict, what: str, why: str, fallback: bool = True) -> None:
        from .pewter_wake import JOB
        coord = self._of(s)[0]
        job = self.store.setting(JOB.format(id=coord)) or {}
        if job.get("room") and job.get("thread"):
            self.say(coord, job["room"], job["thread"], what, why, fallback)

    def say(self, coord: str, room: str, thread: str, what: str, why: str, fallback: bool = True) -> None:
        """Once per job and reason, as @ligand. The event log has every time."""
        self.store.emit("pewter.account_failed", {"session": coord, "what": what, "reason": why})
        kind = why if fallback else "leave: " + why
        key = SAID.format(job=coord, why=hashlib.sha256(kind.encode()).hexdigest()[:16])
        with self.wake._lock("said:" + coord):
            if self.store.setting(key):
                return
            tail = "; it posts as @ligand instead, with its name in front" if fallback else ""
            try:
                self.runner.pewter.call(
                    "PUT", f"/rooms/{PW.q(room)}/send/m.room.message/{uuid.uuid4().hex}",
                    {"msgtype": "m.notice", "body": f"(ligand) {what}: {why}{tail}. (Said once per job for this reason.)",
                     "m.mentions": {},
                     "m.relates_to": {"rel_type": "m.thread", "event_id": thread, "is_falling_back": True,
                                      "m.in_reply_to": {"event_id": thread}}})
                self.store.set_setting(key, True)
            except Exception as e:  # noqa: BLE001 - said next time; the event log has it
                self.store.emit("pewter.blocked_note_failed", {"room": room, "error": self.reason(e)})
