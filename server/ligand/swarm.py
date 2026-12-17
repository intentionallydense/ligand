"""Swarms: sessions that work on one goal together, each in its own sandbox (docs/wire.md, "Swarms").

A swarm is a row here, a thread on the board and `swarm: {id, thread}` on its sessions. Its members are ordinary sessions: what
makes them a swarm is that the goal's thread reaches all of them, that they can read each other's clones (sandbox.peers), and that
limits count for them together.

running -> paused (why: person | tokens | hours | quiet) -> running ... -> ended. A paused swarm's members aren't woken by anything but a
message of the owner's own (Jobs.wake_blocked); posts are kept. Those that were in the middle of something go on when it does."""
from __future__ import annotations

import json
import threading
import time

from . import sandbox as SB
from . import tools as T
from .board import BODY_MAX, SUBJECT_MAX, BoardError
from .store import canon, clean, new_id, now
from .jobs import _epoch

MEMBERS = (2, 5)
LIMITS = {"tokens": 5_000_000, "hours": 4}       # a guess, until some swarms have been measured
MOST = {"tokens": 1_000_000_000, "hours": 24 * 14}
WAKE_CAP = 20            # turns in a row that a member may be woken for without a word of the owner's (elsewhere jobs.WAKE_CAP)
LOOK = 5.0               # seconds between looks at the clock
SUBJECT = 72             # characters of the goal's first line that name the thread when no subject is given
TABLE = "CREATE TABLE IF NOT EXISTS swarms (id TEXT PRIMARY KEY, data TEXT NOT NULL)"
KEPT = "The swarm was paused. It goes on now, and what was posted meanwhile is here."
LOOK_AGAIN = ("Everybody in the swarm is idle, and something has changed since the last time that was so. Look at the thread and at what the others have "
              "committed: is the goal reached? If it is, post that in the thread with #done, what was done and what is open. If not, do what is missing, or "
              "name in the thread who should do what.")
JOB_FRESH = 900          # seconds for which a running background job (tests, a build) means that its session waits for it; after that it is a server
GO_ON = "The swarm was paused. It goes on now: pick up where you stopped, and see what came in meanwhile."


class SwarmError(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status = status


def tokens(session: dict | None) -> int:
    """What a session's calls took, without the input that came from the provider's cache: that is most of it, and costs little."""
    u = (session or {}).get("usage") or {}
    return max((u.get("prompt_tokens") or 0) - (u.get("cached_tokens") or 0), 0) + (u.get("completion_tokens") or 0)


def _rounded(used: dict) -> dict:
    return {**used, "hours": round(used["hours"], 2)}


def _work(s: dict) -> list:
    """What a member has made, as two ids: they are the same as long as nothing has changed."""
    ws = s.get("workspace_status") or {}
    return [ws.get("head_rev"), ws.get("tree")]


def check_limits(raw, old: dict) -> dict:
    if raw is None:
        return dict(old)
    if not isinstance(raw, dict) or set(raw) - set(LIMITS):
        raise SwarmError(400, "limits: {tokens, hours}")
    out = {**old, **raw}
    for k, v in out.items():
        if isinstance(v, bool) or not isinstance(v, (int, float) if k == "hours" else int) or not 0 < v <= MOST[k]:
            raise SwarmError(400, f"limits.{k} must be a {'number' if k == 'hours' else 'whole number'} above 0, at most {MOST[k]}")
    return out


class Swarms:
    def __init__(self, runner, board):
        self.runner, self.board, self.store = runner, board, board.store
        self.starting = threading.Lock()     # one start at a time: the same one sent twice finds the first
        self.lock = threading.Lock()         # `thread`
        self.thread: threading.Thread | None = None
        with self.store.lock:
            self.store.db.execute(TABLE)
            self.rows = {x["id"]: x for x in (json.loads(r[0]) for r in self.store.db.execute("SELECT data FROM swarms"))}
        board.members = self.members

    # ---- looking -------------------------------------------------------------------------------------------------
    def of(self, session: dict | None) -> dict | None:
        """The swarm a session is in, if it hasn't ended."""
        sw = self.rows.get(((session or {}).get("swarm") or {}).get("id"))
        return sw if sw and sw["state"] != "ended" else None

    def in_thread(self, thread: int) -> dict | None:
        return next((sw for sw in list(self.rows.values()) if sw["thread"] == thread), None)

    def members(self, thread: int) -> list[str]:
        """Sessions that a thread belongs to though they may not have posted in it (board.targets)."""
        sw = self.in_thread(thread)
        return list(sw["sessions"]) if sw and sw["state"] != "ended" else []

    def _used(self, sw: dict) -> dict:
        if sw["state"] == "ended":
            return sw["used"]
        ran = sw["ran"] + (time.time() - sw["since"] if sw["state"] == "running" else 0)
        return {"tokens": sum(tokens(self.store.session(s)) for s in sw["sessions"]), "hours": max(ran, 0) / 3600}

    def view(self, sw: dict) -> dict:
        """The swarm as on the wire."""
        with self.store.lock:
            members = [{"session": s["id"], "handle": s.get("handle"), "model": s["model"]}
                       for s in map(self.store.session, sw["sessions"]) if s]
            return {**{k: sw[k] for k in ("id", "goal", "thread", "source", "created", "ended", "state", "why", "limits")},
                    "members": members, "used": _rounded(self._used(sw))}

    def mark(self, thread: int) -> dict:
        """{"swarm": ...} for a thread of the board, or {}."""
        sw = self.in_thread(thread)
        return {"swarm": {"id": sw["id"], "state": sw["state"], "why": sw["why"], "members": len(sw["sessions"])}} if sw else {}

    def list(self, state: str = "") -> list[dict]:
        with self.store.lock:
            rows = sorted(self.rows.values(), key=lambda x: x["created"], reverse=True)
        return [self.view(sw) for sw in rows if not state or sw["state"] == state]

    def get(self, wid: str) -> dict:
        sw = self.rows.get(wid)
        if not sw:
            raise SwarmError(404, "no such swarm")
        return sw

    # ---- changing ------------------------------------------------------------------------------------------------
    def _change(self, sw: dict, **patch) -> None:
        """Store it, then have it: a write that fails leaves what was."""
        with self.store.lock:
            new = {**sw, **patch}
            seen = {k: patch[k] for k in ("state", "why", "ended", "limits") if k in patch}
            with self.store._tx():
                self.store.db.execute("UPDATE swarms SET data=? WHERE id=?", (canon(new), sw["id"]))
                self.store._append("swarm.updated", {"id": sw["id"], "patch": {**seen, "used": _rounded(self._used(new))}})
            sw.update(patch)
            self.store.cv.notify_all()

    def start(self, me: dict, body: dict, make, drop) -> tuple[dict, list[dict], bool]:
        """(swarm, sessions, whether it is new). make(model, title) -> a session that isn't stored yet (or SwarmError), drop(session):
        undo that, stored or not. All members or none."""
        goal, subject = body.get("goal"), body.get("subject", "")
        if not isinstance(goal, str) or not goal.strip():
            raise SwarmError(400, "goal: what they are to do together")
        if not isinstance(subject, (str, type(None))):
            raise SwarmError(400, "subject must be text")
        goal = clean(goal).strip("\n").rstrip()
        first = " ".join(goal.strip().split("\n", 1)[0].split())
        if not first:
            raise SwarmError(400, "goal: what they are to do together")
        subject = " ".join(clean(subject or "").split()) or (first if len(first) <= SUBJECT else first[:SUBJECT - 1].rstrip() + "…")
        if len(goal) > BODY_MAX or len(subject) > SUBJECT_MAX:
            raise SwarmError(400, f"at most {BODY_MAX} characters for the goal and {SUBJECT_MAX} for the subject")
        models, client_id = body.get("models"), body.get("client_id")
        if not isinstance(models, list) or not MEMBERS[0] <= len(models) <= MEMBERS[1] or not all(isinstance(m, str) for m in models):
            raise SwarmError(400, f"models: a list of {MEMBERS[0]} to {MEMBERS[1]} model ids, one for each member")
        unknown = [m for m in models if m not in {x["id"] for x in self.runner.model_list()}]
        if unknown:         # before any sandbox is made
            raise SwarmError(400, f"unknown model {unknown[0]!r}")
        if not isinstance(client_id, str) or not 0 < len(client_id) <= 100:
            raise SwarmError(400, "client_id: text of at most 100 characters, the same when you send the same again")
        limits = check_limits(body.get("limits"), LIMITS)
        with self.starting:
            old = next((sw for sw in self.rows.values() if sw["client_id"] == client_id), None)
            if old:
                return old, [s for s in map(self.store.session, old["sessions"]) if s], False
            if self.board.importing:
                raise SwarmError(503, f"nobody can post yet: {self.board.importing}")
            made: list[dict] = []
            try:
                for m in models:
                    made.append(make(m, subject))
                    if made[-1]["placement"].get("workspace") != "worktree":
                        raise SwarmError(400, "a swarm needs a git project: its members pass commits to each other")
                wid, t = new_id("swm"), now()
                sw = {"id": wid, "goal": goal, "thread": None, "source": made[0]["placement"].get("source"), "created": t, "ended": None,
                      "state": "running", "why": None, "limits": limits, "used": None, "client_id": client_id, "by": me["id"],
                      "sessions": [s["id"] for s in made], "stopped": [], "ran": 0, "since": time.time(),
                      "told": {s["id"]: _work(s) for s in made}, "looked": None}

                def also(p):
                    """With the post, in one step: the swarm, and its mark on the members."""
                    sw["thread"] = p["id"]
                    self.store.db.execute("INSERT INTO swarms VALUES(?,?)", (wid, canon(sw)))
                    for s in made:
                        mark = {"swarm": {"id": wid, "thread": p["id"]}}
                        self.store.db.execute("UPDATE sessions SET data=? WHERE id=?", (canon({**self.store.session(s["id"]), **mark}), s["id"]))
                        self.store._append("session.updated", {"id": s["id"], "patch": mark}, session=s["id"], actor=me["id"])
                    self.store._append("swarm.created", {"swarm": {**self.view(sw), "thread": p["id"]}}, actor=me["id"])
                for s in made:
                    self.store.create_session(s, me["id"])
                self.board.post(self.board.participant_author(me), goal, subject, to=sw["sessions"], also=also,
                                then=lambda: self.rows.__setitem__(wid, sw))
            except BaseException:
                for s in made:
                    try:
                        drop(s)
                    except Exception as e:  # noqa: BLE001 - the others have to go, too
                        self.store.emit("swarm.error", {"session": s["id"], "error": f"{type(e).__name__}: {e}"[:300]})
                raise
        self.watch()
        return sw, [self.store.session(s) for s in sw["sessions"]], True

    def pause(self, wid: str, why: str = "person") -> dict:
        r = self.runner
        with r.lock:     # nothing starts between the mark and the stops
            sw = self.get(wid)
            if sw["state"] == "ended":
                raise SwarmError(409, "the swarm has ended")
            if sw["state"] == "paused":
                if why == "person" and sw["why"] == "quiet":
                    self._change(sw, why=why)
                return sw
            busy = [s for s in sw["sessions"] if s in r.active or s in r.jobs.deferred]
            self._change(sw, state="paused", why=why, stopped=busy, ran=sw["ran"] + max(time.time() - sw["since"], 0))
            for s in busy:
                r.pause(s)
        return sw

    def resume(self, wid: str, limits=None, posted_to: list[str] | None = None) -> dict:
        """posted_to: it was a post of the owner's, for these members: delivery.py brings it to them right after this."""
        r = self.runner
        with r.lock:
            sw = self.get(wid)
            if sw["state"] == "ended":
                raise SwarmError(409, "the swarm has ended")
            limits = check_limits(limits, sw["limits"])
            used = self._used(sw)
            for k in LIMITS:
                if used[k] >= limits[k]:
                    raise SwarmError(409, f"the swarm has used {_rounded(used)[k]:,} {k} of {limits[k]:,}: give it a higher limit to go on")
            if sw["state"] == "running":
                if limits != sw["limits"]:
                    self._change(sw, limits=limits)
                return sw
            stopped = sw["stopped"]
            self._change(sw, state="running", why=None, limits=limits, stopped=[], since=time.time())
            woken = [s for s in stopped if self._go_on(s)]
            for s in sw["sessions"]:       # what was posted meanwhile
                if s not in woken and s not in (posted_to or []) and self.board.pending(s) and self._go_on(s, KEPT):
                    woken.append(s)
            if not woken and posted_to is None:       # nobody had anything left: the owner wants it to go on all the same
                any(self._go_on(s, "The person you work for has told the swarm to go on, and nobody had anything left to do. Look at the "
                                   "thread and the goal: what is missing?") for s in sw["sessions"])
        self.watch()
        return sw

    def _go_on(self, sid: str, text: str = GO_ON, person: bool = True) -> bool:
        """A turn for a member, at the owner's word (person) or ligand's. The caller holds the runner's lock."""
        r, st = self.runner, self.store
        s = st.session(sid)
        sw = self.of(s)
        if not sw or sw["state"] != "running" or s["state"] == "ended" or s.get("archived") or sid in r.held or sid in r.pressed or r.jobs.wake_blocked(sid) not in (None, *(["cap"] if person else [])):
            return False
        if sid in r.active:
            # it is still on its way out of the turn that was stopped: the stop is over, so that turn's end starts this one
            r.after_pause[sid] = text
            return True
        t = st.create_turn({"id": new_id("trn"), "session": sid, "actor": s["agent"], "client_id": None, "started": now(), "ended": None, "wake": "board"})
        st.add_item(sid, t["id"], s["agent"], "notice", {"kind": "late", "asked": True, "person": person, "text": text})
        return r.start_turn(sid, t)

    def end(self, wid: str) -> dict:
        r = self.runner
        with r.lock:
            sw = self.get(wid)
            if sw["state"] == "ended":
                return sw
            self._change(sw, state="ended", why=None, ended=now(), used=self._used(sw), stopped=[])
            for s in sw["sessions"]:
                r.interrupt(s)
        return sw

    # ---- by itself -----------------------------------------------------------------------------------------------
    def posted(self, p: dict) -> None:
        """After every post: a word of the owner's in the thread ends a pause."""
        sw = self.in_thread(p["thread"])
        if sw and p["origin"] == "person" and sw["state"] == "paused":
            try:
                self.resume(sw["id"], posted_to=self.board.sessions_for(p["id"]))
            except SwarmError:       # a limit was reached: that takes a higher one
                pass

    def kept(self, sid: str) -> None:
        """Something came for a member while the swarm is paused, and only its history has it: it has a reason to go on. Under the runner's lock."""
        sw = self.of(self.store.session(sid))
        if sw and sw["state"] == "paused" and sid not in sw["stopped"]:
            self._change(sw, stopped=[*sw["stopped"], sid])

    def spent(self, sid: str) -> None:
        """After a model call of a session's."""
        sw = self.of(self.store.session(sid))
        if sw and sw["state"] == "running":
            self._limits(sw)

    def _limits(self, sw: dict) -> None:
        with self.runner.lock:      # or a higher limit that comes just now would be answered with a pause
            used = self._used(sw)
            over = next((k for k in LIMITS if used[k] >= sw["limits"][k]), None)
            if over and sw["state"] == "running":
                self.pause(sw["id"], over)

    def turn_ended(self, sid: str) -> None:
        """The page's numbers move with the turns, not with every call."""
        sw = self.of(self.store.session(sid))
        if sw:
            self._change(sw)

    def went_idle(self, sid: str, turn: str) -> None:
        """A member's turn has ended and no other begins. If it did something and has said nothing, ligand says so in the thread: nobody should
        wait for a teammate that thinks it is done. A turn that only looked is no news."""
        try:
            st = self.store
            s = st.session(sid)
            sw = self.of(s)
            if not sw or sw["state"] != "running" or sid in self.runner.jobs.deferred:
                return
            items = [i for i in st.items(sid) if i["turn"] == turn]
            last = items[-1] if items else {}
            trouble = " ".join((last.get("text") or "").split())[:200] if last.get("type") == "notice" and last.get("kind") in ("info", "rate_limit") else ""
            work = _work(s)
            posted = any(p.get("turn") == turn and p["thread"] == sw["thread"] for p in self.board.posts[-500:])
            with st.lock:       # two may end at once
                before = sw["told"].get(sid)
                if work != before:
                    self._change(sw, told={**sw["told"], sid: work})
            if posted or work == before and not trouble:
                return
            ws, said = s.get("workspace_status") or {}, next((i for i in reversed(items) if i["type"] == "message" and i.get("role") == "assistant"), None)
            what = [f"{ws['ahead']} commit{'s' * (ws['ahead'] != 1)} of its own, the newest {ws['head_rev'][:7]}"] if ws.get("ahead") and ws.get("head_rev") else []
            if ws.get("dirty_files"):
                what.append(f"{ws['dirty_files']} file{'s' * (ws['dirty_files'] != 1)} not committed")
            words = " ".join((said or {}).get("text", "").split())
            line = f"{s.get('handle')} ended its turn without a post" + (f" ({trouble})" if trouble else "") + (f": {', '.join(what)}." if what else ".")
            if words:
                line += " Its last words: " + json.dumps(words if len(words) <= 300 else words[:299] + "…", ensure_ascii=False)
            self.board.post(("ligand", {"name": "ligand"}), line, reply_to=sw["thread"])
        except Exception as e:  # noqa: BLE001 - the turn is over, whatever becomes of the news of it
            if not self.store.closing.is_set():
                self.store.emit("swarm.error", {"session": sid, "error": f"{type(e).__name__}: {e}"[:300]})

    def _all_idle(self, sw: dict) -> None:
        """Nobody works, and nothing is on its way to wake anybody. Then one looks whether the goal is reached: who wrote #integrate last, or the first.
        If one has said #done, or nothing has changed since the last such look, it is the owner's turn: paused, `quiet`."""
        r, st = self.runner, self.store
        with r.lock:
            if sw["state"] != "running":
                return
            members = [s for s in map(st.session, sw["sessions"]) if s]
            ids = {s["id"] for s in members}
            with r.delivery.lock:
                due = set(r.delivery.due)
            if ids & (set(r.active) | r.finishing | set(r.held) | r.jobs.deferred | due | set(self.board.waiting())) or any(map(r.jobs._backing_off, members)):
                return
            if any(j["state"] == "running" and time.time() - (_epoch(j["started"]) or 0) < JOB_FRESH for s in members for j in s.get("jobs") or []):
                return
            posts = self.board.thread(sw["thread"])
            last = posts[-1]
            # ligand's lines don't count as news here: one about a failed look would be the reason for the next, for ever
            now_ = [next(p["id"] for p in reversed(posts) if p["origin"] != "ligand"), *([s["id"], *_work(s)] for s in members)]
            # ligand's own line after a #done means that somebody has gone on working since
            done = last["author"].get("session") in ids and "done" in last["tags"]
            if not done and now_ != sw["looked"]:
                self._change(sw, looked=now_)
                chosen = next((p["author"]["session"] for p in reversed(posts) if "integrate" in p["tags"] and p["author"].get("session") in ids), None)
                if any(self._go_on(sid, LOOK_AGAIN, person=False) for sid in dict.fromkeys([*([chosen] if chosen else []), *sw["sessions"]])):
                    return
            self.pause(sw["id"], "quiet")

    def watch(self) -> None:
        with self.lock:
            if not (self.thread and self.thread.is_alive()) and any(sw["state"] == "running" for sw in list(self.rows.values())):
                self.thread = self.store.spawn(self._watch, name="swarms")

    def _watch(self) -> None:
        while not self.store.closing.wait(LOOK):
            with self.lock:
                running = [sw for sw in list(self.rows.values()) if sw["state"] == "running"]
                if not running:
                    self.thread = None
                    return
            for sw in running:
                try:
                    self._limits(sw)
                    self._all_idle(sw)
                except Exception as e:  # noqa: BLE001 - one swarm's trouble mustn't leave the others without limits
                    if not self.store.closing.is_set():
                        self.store.emit("swarm.error", {"id": sw["id"], "error": f"{type(e).__name__}: {e}"[:300]})


def note(session: dict, swarms: Swarms | None, handle=lambda s: s) -> str | None:
    """The part of a member's system prompt about its swarm. Fixed as long as the swarm is."""
    sw = swarms.of(session) if swarms else None
    if not sw:
        return None
    others = [h for h in map(handle, sw["sessions"]) if h and h != session.get("handle")]
    names = ", ".join("@" + h for h in others)
    one = others[0] if others else "name"
    return f"""<swarm>
You are @{session.get('handle')}, working on one goal together with {names}. You are equals: nobody is in charge, and each of you has your own copy of the project. The goal is post
#{sw['thread']} on the board, and that thread is where you talk: board_show({sw['thread']}) has all of it, and a post reaches a teammate who is named in it
(@{one}), or everybody with @all.

What works well:
- You all start at the same moment. So look at the code briefly first, then say @all what you propose to take on. board_reply returns the posts that came in just
  ahead of yours: if two want the same thing, the earlier post has it, and you take something else.
- `git fetch {one} && git merge {one}` brings in what @{one} has committed. Only commits travel that way, so commit before you say that something is ready. Merge
  rather than cherry-pick or rebase a teammate's work, so that it stays visible whose is in it. /run/peers/{one} is their folder, to read.
- Agree on one of you who puts everything together and tests it; that one writes #integrate in a post. The person you work for reviews that one's changes, so it should end up with all the work.
- Read each other's commits and question them plainly. A mistake or a simpler way that one of you finds before the person you work for reviews it is half the reason
  there are several of you.
- Post what the others need to know: a result, a problem, a decision. You needn't confirm what you have read; a post wakes those it names and the one it
  replies to. A reply to #{sw['thread']} itself that names nobody wakes nobody: that is the way to write to the person you work for, with a question or a decision
  that is theirs.
- When the goal is reached, the one who put it together says so in the thread with #done, what was done and what is still open, naming nobody. The swarm
  rests then, until the person you work for answers.
</swarm>"""
