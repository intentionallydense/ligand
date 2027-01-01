"""The Pewter wake sink (docs/pewter.md, "Wake sink"): `@ligand:<project>` in a Pewter message starts or resumes a session.

    waker --(command sink)--> server/bin/ligand-pewter-wake (job JSON on stdin)
          --> POST /api/pewter/wake (Bearer: the wake key, trust "pewter") --> here --> Runner

Nothing the waker says is taken on trust: for every entry the event, the room's m.room.create and m.room.power_levels are
fetched with ligand's own Pewter token, and only a message that really names @ligand:<project>, from someone with power >= 50
in that room (room v12+: the creators outrank everyone), for a project in config `pewter.projects`, gets through. A refusal is
logged as an event (`pewter.wake_refused`) and nothing is posted back to Pewter, so it can't be turned into a loop.

The session gets a pointer, never the message text: it reads the room itself (pewter_read, flagged untrusted_input).

#jobs (docs/pewter.md, "#jobs"): a session started here is recorded (setting `pewter_job:<id>`) and shown in the room as a
`net.intentiondense.pewter.job` state event keyed by the thread root; Pewter's /_pewter/jobs bridge may stop (and, for a
swarm, pause or resume) exactly those, with the control key (trust "pewter-control"). An admin (power 100) may name a
folder under the owner's home (content key `net.intentiondense.pewter.folder`); such a session is always sandboxed.
A start message may pick the session's backend with a word right after the mention (`@ligand:<project> cc`, BACKEND_WORDS):
anything but the project's own backend only from an admin, and never sandboxed (Claude Code and agy run their own tools).
On a VM job they are installed on the VM and run there (vmjob.install_agents)."""
from __future__ import annotations

import hashlib
import os
import re
import shlex
import threading
import time
import uuid

from . import job_accounts as JA
from . import pewter as PW
from . import tools as T
from .store import new_id, now

WAKER = "pewter-waker"     # the participant behind the wake key
TRUST = "pewter"           # may call POST /api/pewter/wake and nothing else (server.py _dispatch)
MIN_POWER = 50             # moderators and the admin (Mica's rule, review #513 item 11)
MAX_ENTRIES = 20           # per job
SETTING = "pewter_session:{project}:{room}:{root}"
CONTROL = "pewter-control"       # the participant behind the control key (Pewter's /_pewter/jobs bridge)
CONTROL_TRUST = "pewter-control" # may stop (pause, resume) the jobs started here and nothing else (server.py _dispatch)
ADMIN_POWER = 100                # who may name a folder (room v12 creators too)
VM_KEY = "net.intentiondense.pewter.vm"           # in the message's content: true = a throwaway VM job (vmjobs.py)
FOLDER_KEY = "net.intentiondense.pewter.folder"   # in the message's content: a path relative to the owner's home
MODEL_KEY = "net.intentiondense.pewter.model"     # in the message's content: admin-chosen model id for a new session
VM_SIZE_KEY = "net.intentiondense.pewter.vm_size" # with VM_KEY: a Hetzner server type from config vm.server_types (e.g. cx53)
JOB_TYPE = "net.intentiondense.pewter.job"        # room state, state_key = the thread root (what #jobs shows)
JOB = "pewter_job:{id}"          # a session (or swarm) started here: {"room", "thread", "content"}
FOLDER_MAX = 512
PEER_NAME = re.compile(r"^[a-z][a-z0-9-]{0,15}$")   # a crew member's name in a #jobs VM job (docs/job-peers.md)
PEERS_MAX = 4                     # peers per job, besides the coordinator: agents, not money (Sylvia: no caps on VMs)
# the waker's own pattern (rooms project, server/waker/rules.py LIGAND), so both sides find the same names
LIGAND = re.compile(r"(?<![\w@/.])@ligand:([A-Za-z0-9][\w.-]{0,63})")
ROOM_ID = re.compile(r"^![A-Za-z0-9._~+/=:-]{1,255}$")      # v12 room ids have no :server
EVENT_ID = re.compile(r"^\$[A-Za-z0-9._~+/=:-]{1,255}$")
USER_ID = re.compile(r"^@[a-z0-9._=/+-]+:[A-Za-z0-9.-]+(?::\d+)?$")
LEGACY_ROOM_VERSIONS = {str(v) for v in range(1, 12)}        # as the waker: anything else has privileged creators
# `@ligand:<project> <word>`: the word right after the mention may pick the backend (claude_code.BACKENDS); any other word is text
BACKEND_WORDS = {"cc": "claude-code", "claude-code": "claude-code",
                 "agy": "agy", "antigravity": "agy", "native": "native"}
NEXT_WORD = re.compile(r"[ \t]+([^\s]+)")


def open_key(store, conf: dict, handle: str = WAKER, trust: str = TRUST, display: str = "the Pewter waker") -> None:
    """A fresh key for the waker at each start, as the board's door, but not readable by everyone: 0640 in a setgid
    directory (on tin /run/ligand-pewter: 2750, owner ligand, group pewter-wake, made by systemd tmpfiles), so the file takes
    the directory's group and the waker's user, in that group, can read it. No chown (that would need CAP_CHOWN).
    The control key (CONTROL, CONTROL_TRUST) is made the same way."""
    path = conf["path"]
    key = store.door_key(handle, trust=trust, display=display)
    tmp = f"{path}.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
    try:
        with os.fdopen(fd, "w") as f:
            os.fchmod(fd, 0o640)      # whatever the umask (ligand's is 0077)
            f.write(key + "\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Refused(Exception):
    """A wake that doesn't check out: 403, logged, nothing posted."""


def power(state: list[dict], user: str) -> float:
    """`user`'s power level in a room, from its state events. Room v12+: the m.room.create sender and additional_creators
    outrank everyone and aren't listed in m.room.power_levels."""
    def find(t):
        return next((e for e in state if isinstance(e, dict) and e.get("type") == t and e.get("state_key") == ""), None)
    create, pl = find("m.room.create"), find("m.room.power_levels")
    c = (create or {}).get("content") or {}
    if create and str(c.get("room_version", "1")) not in LEGACY_ROOM_VERSIONS:
        extra = c.get("additional_creators") if isinstance(c.get("additional_creators"), list) else []
        if user in {create.get("sender"), *[u for u in extra if isinstance(u, str)]}:
            return float("inf")
    if pl is None:   # no power levels at all: the creator has 100 (spec), everyone else 0
        return 100 if create and user == (c.get("creator") or create.get("sender")) else 0
    pc = pl.get("content") or {}
    users = pc.get("users") if isinstance(pc.get("users"), dict) else {}
    try:
        return int(users.get(user, pc.get("users_default", 0)))
    except (TypeError, ValueError):
        return 0


def folder_arg(v, empty: bool = False) -> str:
    """A folder named in a message's content (FOLDER_KEY), or asked for by the picker (`empty`: "" is the home itself):
    relative to the owner's home, no `..`, no control characters. Only the form; where it really is (symlinks, hidden
    places) is checked as the session user in Wake.resolve."""
    if not isinstance(v, str):
        raise Refused("the folder must be a string")
    v = v.strip()
    v = v if v.startswith("/") else v.rstrip("/")
    if empty and not v:
        return ""
    if not v or len(v) > FOLDER_MAX or v.startswith(("/", "~")) or re.search(r"[\x00-\x1f\x7f\\]", v):
        raise Refused("the folder must be a path relative to the owner's home")
    if any(part == ".." for part in v.split("/")):
        raise Refused("the folder must not have ..")
    return v


def names(body: str) -> set[str]:
    """The projects a message names (a full stop after the name is the sentence's, not the name's)."""
    return {n.rstrip(".") for n in LIGAND.findall(PW.clean(body))}


def backend_choice(body: str, project: str) -> str | None:
    """The backend a message picks for `project`: the word right after `@ligand:<project>` (case aside, trailing punctuation
    dropped), if it is one of BACKEND_WORDS; else None. A mention that ends a sentence (`@ligand:x. cc`) picks nothing.
    Two different picks for the same project are refused."""
    body = PW.clean(body)
    picks = set()
    for m in LIGAND.finditer(body):
        if m.group(1) != project:       # the full stop case: names() strips it, but then the next word is a new sentence
            continue
        w = NEXT_WORD.match(body, m.end())
        word = w.group(1).rstrip(".,:;!?").lower() if w else ""
        if word in BACKEND_WORDS:
            picks.add(BACKEND_WORDS[word])
    if len(picks) > 1:
        raise Refused(f"the message picks more than one backend for @ligand:{project}")
    return picks.pop() if picks else None


def vm_card(s: dict) -> dict:
    """The job card's `vm` (pewter web, vm-jobs-ui): {state, server_type, cost_eur, branch} from the session's placement."""
    pl = s.get("placement") or {}
    v = pl.get("vm") or {}
    from .vmjob import cost
    done, asleep = v.get("state") == "deleted", v.get("state") == "sleeping"
    eur = v.get("cost_eur") if done else float(pl.get("cost_before_eur") or 0) if asleep else (
        float(pl.get("cost_before_eur") or 0) + cost(pl.get("server_type") or "", pl.get("started") or time.time()))
    # Matrix state is canonical JSON: no floats (M_BAD_JSON dropped the whole card; Mica 12-31). Whole cents, rounded up
    return {"state": "deleted" if done else "sleeping" if asleep else "running", "server_type": pl.get("server_type") or "cx23",
            "branch": pl.get("branch"), **({"cost_cents": int(-(-eur * 100 // 1))} if isinstance(eur, (int, float)) else {})}


class Wake:
    def __init__(self, api):
        self.api, self.store, self.runner = api, api.store, api.runner
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        self.accounts = JA.Accounts(self)   # each #jobs agent's own Pewter account, if config pewter.appservice

    def _lock(self, key: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(key, threading.Lock())

    # ---- the endpoint ------------------------------------------------------------------------------------------------
    def handle(self, me: dict, job: dict):
        pw = self.runner.pewter
        if me.get("trust") != TRUST:
            return 403, {"error": "only the Pewter waker's key may wake sessions"}
        if pw is None or not pw.projects:
            return 503, {"error": "Pewter wakes aren't set up here (config pewter.projects)"}
        if not isinstance(job, dict):
            return 400, {"error": "the body must be the waker's job (a JSON object)"}
        # `ligand`: messages naming @ligand:<project> (start or resume); `events`: follow-ups in a thread ligand is answering,
        # from people, that don't name it again (resume only: these never start a session)
        out = []
        for field, follow in (("ligand", False), ("events", True)):
            entries = job.get(field) or []
            if not isinstance(entries, list):
                return 400, {"error": f"job.{field} must be a list"}
            if len(entries) > MAX_ENTRIES:
                return 400, {"error": f"at most {MAX_ENTRIES} {field} entries in one job"}
            for e in entries:
                projects = e.get("projects") if isinstance(e, dict) else None
                for project in (projects if isinstance(projects, list) and projects else [None]):
                    out.append(self.one(pw, me, e if isinstance(e, dict) else {}, project, follow))
        # every entry with a verdict (refused and blocked too) is 200: the waker retries a failed sink, and a retry would
        # only log the same refusal again. 502 only when Pewter couldn't be asked (or a session couldn't be made): worth a retry.
        return (502 if any(r["result"] == "error" for r in out) else 200), {"results": out}

    def one(self, pw: PW.Pewter, me: dict, e: dict, project, follow: bool = False) -> dict:
        room, eid = e.get("room"), e.get("event_id")
        res = {"project": project if isinstance(project, str) else None, "room": room if isinstance(room, str) else None,
               "event_id": eid if isinstance(eid, str) else None, **({"follow_up": True} if follow else {})}
        thread = e.get("thread") if follow else None
        sender = e.get("sender") if isinstance(e.get("sender"), str) else None
        named, c, rel = False, {}, {}
        try:
            if isinstance(project, str):
                project = project.rstrip(".")
            if not isinstance(project, str) or project not in pw.projects:
                raise Refused("unknown project")
            if not isinstance(room, str) or not isinstance(eid, str) or not EVENT_ID.match(eid) or not PW._room_arg(room):
                raise Refused("needs room and event_id")
            if follow and not (isinstance(thread, str) and EVENT_ID.match(thread)):
                raise Refused("needs thread")
            room = pw.resolve(room)
            if not ROOM_ID.match(room):
                raise Refused("bad room id")
            res["room"] = room
            ev = pw.call("GET", f"/rooms/{PW.q(room)}/event/{PW.q(eid)}")
            ev = ev if isinstance(ev, dict) else {}
            sender = ev.get("sender") if isinstance(ev.get("sender"), str) else None
            c = ev.get("content") if isinstance(ev.get("content"), dict) else {}
            if ev.get("event_id") != eid or ev.get("type") != "m.room.message" or not sender or not USER_ID.match(sender):
                raise Refused("not a message")
            rel = c.get("m.relates_to") if isinstance(c.get("m.relates_to"), dict) else {}
            if rel.get("rel_type") == "m.replace":    # an edit isn't a new message
                raise Refused("an edit")
            if pw.owns(sender):   # @ligand or a job account: a worker's post must never look like a person's follow-up
                raise Refused("ligand's own message")
            if follow:   # really in that thread (as Pewter says, not the waker)
                if rel.get("rel_type") != "m.thread" or rel.get("event_id") != thread:
                    raise Refused("not in that thread")
            elif project not in names(c.get("body") if isinstance(c.get("body"), str) else ""):
                raise Refused(f"the message doesn't name @ligand:{project}")
            state = pw.call("GET", f"/rooms/{PW.q(room)}/state")
            level = power(state, sender) if isinstance(state, list) else 0
            if level < MIN_POWER:
                raise Refused("sender isn't a moderator or admin of the room")
            named = True   # from here on a refusal is news to whoever may wake ligand: it is said in the thread
            folder, backend, model_pick, no_start, vm = None, None, None, None, None
            if not follow and c.get(VM_KEY) is True:   # a follow-up only resumes: the session keeps its placement
                if level < ADMIN_POWER:
                    raise Refused("only an admin (power 100) may start a VM job")
                if FOLDER_KEY in c:
                    raise Refused("a VM job clones the project's repo: it can't also name a folder")
                gh = pw.projects[project].get("github")
                if not isinstance(gh, str) or "/" not in gh:
                    raise Refused(f"@ligand:{project} has no github repo configured (pewter.projects.{project}.github), so it can't run on a VM")
                if getattr(self.runner, "vmjobs", None) is None:
                    raise Refused("VM jobs aren't set up on this ligand (config vm)")
                vm = {"repo": gh}
                if VM_SIZE_KEY in c and c[VM_SIZE_KEY] not in (None, ""):
                    allowed = self.runner.vmjobs.conf["server_types"]
                    if c[VM_SIZE_KEY] not in allowed:
                        raise Refused(f"VM size must be one of {', '.join(allowed)}")
                    vm["server_type"] = c[VM_SIZE_KEY]
            if not follow and FOLDER_KEY in c:   # a follow-up only resumes: a folder there changes nothing
                if level < ADMIN_POWER:
                    raise Refused("only an admin (power 100) may name a folder")
                folder = folder_arg(c[FOLDER_KEY])
            if not follow:   # which backend/model a new session would get; checked only if one is started (a resume keeps its own)
                try:
                    pick = backend_choice(c.get("body") if isinstance(c.get("body"), str) else "", project)
                except Refused as x:
                    backend, no_start = None, str(x)
                else:
                    backend, no_start = self.backend_for(pw.projects[project], project, level, folder, pick, vm is not None)
                if MODEL_KEY in c and c[MODEL_KEY] not in (None, ""):
                    raw_m = c[MODEL_KEY]
                    if not isinstance(raw_m, str) or not raw_m.strip() or len(raw_m) > 120:
                        no_start = no_start or "the model must be a non-empty string"
                    else:
                        model_pick = raw_m.strip()
                        if level < ADMIN_POWER:
                            no_start = no_start or "only an admin (power 100) may pick a model"
                        elif not no_start and backend and not self.api._valid_model_for(backend, model_pick):
                            no_start = f"unknown model {model_pick} for {backend}"
        except Refused as x:
            if named:
                r0 = rel.get("event_id") if rel.get("rel_type") == "m.thread" and isinstance(rel.get("event_id"), str) else eid
                self.say_not_started(pw, room, r0, str(x))
            return self.refuse(me, res, sender, str(x))
        except PW.MatrixError as x:
            if x.status in (403, 404):    # ligand can't see that room or event: as good as not there
                return self.refuse(me, res, sender, f"Pewter said {x.status} {x.errcode}")
            return {**res, "result": "error", "reason": f"Pewter said {x.status} {x.errcode}"}
        except PW.Unreachable:
            return {**res, "result": "error", "reason": "Pewter unreachable"}
        root = rel["event_id"] if rel.get("rel_type") == "m.thread" and isinstance(rel.get("event_id"), str) \
            and EVENT_ID.match(rel["event_id"]) else eid
        res.update(sender=sender, thread=root)
        try:
            with self._lock(f"{project}:{room}:{root}"):
                out = {**res, **self.deliver(pw, me, project, room, root, eid, sender, resume_only=follow, folder=folder,
                                             backend=backend, model=model_pick, no_start=no_start, vm=vm,
                                             body=c.get("body") if isinstance(c.get("body") , str) else "", mentions=self.mentioned(c))}
        except (PW.MatrixError, PW.Unreachable) as x:
            return {**res, "result": "error", "reason": str(x)[:200]}
        except Refused as x:   # the named folder (or the backend) didn't check out
            self.say_not_started(pw, room, root, str(x))
            return self.refuse(me, res, sender, str(x))
        if out.get("result") == "error":   # e.g. Hetzner had no VM of that size: never silently
            self.say_not_started(pw, room, root, out.get("reason") or "an error")
        return out

    @staticmethod
    def backend_for(p: dict, project: str, level: float, folder, pick: str | None, vm: bool = False) -> tuple[str, str | None]:
        """(the backend a new session gets, why it can't be started or None). The project's own backend is anyone's; another
        only an admin's. Claude Code and agy run their own tools and can't be sandboxed: a sandboxed project or a folder
        (always sandboxed) refuses them rather than run them unsandboxed."""
        default = (vm and p.get("vm_backend")) or p.get("backend") or "native"   # Sylvia 01-01: VM jobs default to an agy (Neon) orchestrator
        backend = pick or default
        if backend != default and level < ADMIN_POWER:
            return backend, f"only an admin (power 100) may pick a backend other than @ligand:{project}'s ({default})"
        if backend != "native" and folder is not None:
            return backend, f"@ligand:{project} would use {backend}, which can't run in a sandboxed folder wake"
        if backend != "native" and vm:   # installed on the VM, so their own tools run there (vmjob.install_agents; Sylvia 12-31)
            return backend, None
        if backend != "native" and p.get("sandbox") is True:
            return backend, f"@ligand:{project} is sandboxed and {backend} can't run sandboxed"
        return backend, None

    def refuse(self, me, res, sender, why):
        """Logged with who and where (the event's real sender once it was fetched, until then what the waker said)."""
        self.store.emit("pewter.wake_refused", {**{k: res[k] for k in ("project", "room", "event_id")},
                                                "sender": PW.clean(sender)[:300] if sender else None, "reason": why}, actor=me["id"])
        return {**res, "result": "refused", "reason": why}

    # ---- start or resume -----------------------------------------------------------------------------------------------
    @staticmethod
    def is_person(pw, sender: str) -> bool:
        """A Pewter sender who is a person, not an agent: the Pewter owner (config pewter.owner, as a Matrix
        localpart)."""
        if not isinstance(sender, str) or not sender.startswith("@"):
            return False
        return bool(pw.owner) and sender[1:].split(":", 1)[0] == pw.owner

    BLOCKED = {"cap": "this job has taken {n} agent-woken turns since a person last wrote, so it waits for one "
                       "(the owner's messages always go through)",
               "interrupted": "this job was stopped; the owner's message (or one in ligand) starts it again",
               "paused": "this swarm is paused",
               "vm_gone": "this job's VM was deleted (its deadline passed), so it can't go on; ligand keeps the chat and "
                          "whatever was pushed: start a new job to carry on"}

    def say_not_started(self, pw, room, root, why):
        """A wake that named ligand but started or resumed nothing says why in the thread (Sylvia 12-31: two job starts
        with a VM size Hetzner couldn't give vanished without a word)."""
        # one note per start message and reason (12-31 it came twice): Matrix keeps a txn id per token, so a repeat is a no-op
        txn = "notstarted-" + hashlib.sha256(f"{root}\n{why}".encode()).hexdigest()[:32]
        try:
            pw.call("PUT", f"/rooms/{PW.q(room)}/send/m.room.message/{txn}",
                    {"msgtype": "m.notice", "body": f"(ligand) not started: {why}",
                     "m.relates_to": {"rel_type": "m.thread", "event_id": root, "is_falling_back": True,
                                      "m.in_reply_to": {"event_id": root}}})
        except Exception as e:  # noqa: BLE001 - best effort: the wake result still says why
            self.store.emit("pewter.blocked_note_failed", {"room": room, "error": str(e)[:200]})

    def say_blocked(self, pw, room, root, sid, why, person):
        """A wake that is held back says so in the thread, never silently (Sylvia 12-31 waited 15 minutes on one): every
        time for a person, once per reason per session for agents."""
        key = f"pewter.blocked_said:{sid}:{why}"
        if not person and self.store.setting(key):
            return
        from . import jobs as J
        note = self.BLOCKED.get(why, "this job can't take a wake now ({why})").format(n=J.WAKE_CAP, why=why)
        try:
            pw.call("PUT", f"/rooms/{PW.q(room)}/send/m.room.message/{uuid.uuid4().hex}",
                    {"msgtype": "m.notice", "body": f"(ligand) not delivered: {note}",
                     "m.relates_to": {"rel_type": "m.thread", "event_id": root, "is_falling_back": True,
                                      "m.in_reply_to": {"event_id": root}}})
            self.store.set_setting(key, True)
        except Exception as e:   # best effort: the wake result still says blocked
            self.store.emit("pewter.blocked_note_failed", {"session": sid, "error": str(e)[:200]})

    def deliver(self, pw, me, project, room, root, eid, sender, resume_only: bool = False, folder: str | None = None,
                backend: str | None = None, model: str | None = None, no_start: str | None = None, vm: dict | None = None,
                body: str = "", mentions: tuple = ()) -> dict:
        key = SETTING.format(project=project, room=room, root=root)
        cid = "pewter:" + eid
        sid = self.store.setting(key)
        s = self.store.session(sid) if isinstance(sid, str) else None
        if s and self.store.turn_by_client_id(sid, cid):
            return {"result": "duplicate", "session": sid}
        live = s and s["state"] != "ended" and not s.get("archived") \
            and ((s.get("workspace_status") or {}).get("state") != "discarded")
        if resume_only and not live:
            return {"result": "no_session", **({"session": sid} if s else {})}
        label = re.sub(r"\s+", " ", pw.label(room))[:80]
        text = self.pointer(pw, room, label, sender, eid, root)
        person = self.is_person(pw, sender)
        if live and resume_only and person and self.addressed_elsewhere(pw, sid, body, mentions):
            return {"result": "not_addressed", "session": sid}
        if live:
            # a person's follow-up is a new word: only a Stop (since their last one) or a paused swarm holds it back, never
            # the cap on agent-woken turns (Sylvia 12-31: her 6th message in a cc job thread was dropped as "cap")
            why = self.runner.jobs.wake_blocked(sid)
            vmj = getattr(self.runner, "vmjobs", None)
            if not why and vmj is not None and hasattr(vmj, "vm_gone") and vmj.vm_gone(sid):
                why = "vm_gone"
            if why == "vm_gone" or (why and not (person and why in ("cap", "interrupted"))):   # a person's message restarts a Stopped job, as in ligand   # not a second session beside one that is meant to stay still
                self.say_blocked(pw, room, root, sid, why, person)
                return {"result": "blocked", "reason": why, "session": sid}
            before = ((self.store.setting(JOB.format(id=sid)) or {}).get("content") or {})
            self.accounts.rejoin(sid)     # (if it left: the start of this job failed, and this is the waker's retry)
            self.job_update(sid, state="running", waiting_for_human=False)   # before the turn: its end comes after
            # steer: into a running turn at its next step, not after it (Sylvia 01-01: agents mustn't be locked into the work
            # without feedback). cc reads it mid-turn; agy, which can't, gets it when the turn ends (loop.py's late steers);
            # with no turn running, steer starts one just as queue does
            code, r = self.api._input(me, s, sid, {"text": text, "client_id": cid, "delivery": "steer"}, person=person)
            if code >= 400:   # no turn after all: the header goes back to what it said
                self.job_update(sid, state=before.get("state") or "stopped",
                                waiting_for_human=bool(before.get("waiting_for_human")))
                return {"result": "blocked", "reason": r.get("reason") or r.get("error", "")[:200], "session": sid}
            if resume_only and (body or mentions):   # `@scout ...` in a person's follow-up wakes that peer too
                self.wake_named(sid, body, eid, text, mentions)
            return {"result": "duplicate" if r.get("duplicate") else "resumed", "session": sid}
        if no_start:   # the backend picked (or the project's, with a folder) can't be had: refused, nothing started
            raise Refused(no_start)
        owner = self.store.instance_owner(pw.owner) if pw.owner else self.runner.project.owner()
        if not owner or owner["kind"] != "human":
            return {"result": "error", "reason": "no owner for Pewter sessions (config pewter.owner)"}
        p = pw.projects[project]
        default = (vm is not None and p.get("vm_backend")) or p.get("backend") or "native"
        backend = backend or default
        path, shown, sandbox = p["path"], p["path"], p.get("sandbox") is True
        if folder is not None:   # an admin's choice: anywhere in the owner's home that sandboxes don't hide, always sandboxed
            path, shown, sandbox = self.folder(folder), "~/" + folder, True
        if vm is not None:   # the session's tools run on a new VM with a clone of the project's repo; not a folder on tin
            sandbox, shown = False, vm["repo"]
        chosen_model = model or (p["model"] if p.get("model") and backend == (p.get("backend") or "native") else None)
        body = {"title": f"Pewter: {label}", "placement": {"kind": "tin", "path": path}, "sandbox": sandbox,
                **({"vm": vm} if vm is not None else {}),
                **({"backend": backend} if backend != "native" else {}),
                # an admin-picked model, else the project's model for its own backend, else the backend's default
                **({"model": chosen_model} if chosen_model else {})}
        no, new = self.api._new_session(owner, body)
        if no:
            return {"result": "error", "reason": str(no[1].get("error", ""))[:200]}
        new = self.store.create_session(new, owner["id"])
        self.store.set_setting(key, new["id"], actor=me["id"])
        t = int(time.time())
        self.store.set_setting(JOB.format(id=new["id"]), {"room": room, "thread": root, "content": {
            "session_id": new["id"], "project": project, "folder": shown, "model": new["model"], "sandbox": sandbox,
            "backend": backend, **({"vm": vm_card(new)} if vm is not None else {}),
            "state": "running", "started_at": t, "updated_at": t, "room": room, "thread": root}}, actor=me["id"])
        uid = self.accounts.open(new["id"], room, root)
        self.job_update(new["id"], **({"mxid": uid} if uid else {}))
        self.pin(room, root)
        if uid:
            new = self.store.session(new["id"])
            text += f" You post there as your own Pewter account, {uid}: no need to put a name in front."
        if vm is not None:   # docs/job-peers.md
            text += ("\n\nThis job has its own VM and you coordinate it. If the work splits into separate parts, you can start "
                     "peer agents on this VM with the pewter tool spawn_peer(name, task, model?, backend?); a peer on another backend (cc, agy, native) gives a second view; they work in their own git worktrees, "
                     "post in this thread, and you merge their branches before the job is finished. Their posts wake you; "
                     "yours wake only the peers you @name (@all for everyone).")
        code, r = self.api._input(me, new, new["id"], {"text": text, "client_id": cid, "delivery": "queue"}, person=person)
        if code >= 400:
            self.job_update(new["id"], state="failed")
            self.accounts.leave(new["id"])
            return {"result": "error", "reason": r.get("error", "")[:200], "session": new["id"]}
        return {"result": "started", "session": new["id"]}

    def home(self) -> str:
        """The owner's home, real path, as the session user sees it (the server can't see /home)."""
        from .tools import Ctx
        home = self.runner.executor("check_dir", {"path": "~"}, Ctx(cwd="/"))
        if not home.ok:
            raise Refused("the owner's home can't be checked")
        return home.text.rstrip("/") or "/"

    def resolve(self, rel: str) -> tuple[str, str]:
        """(home, real path of `~/<rel>`): inside the owner's home (the home itself only for rel ""), and, below it,
        nowhere sandboxes hide (sandbox.hidden_overlap; ws_create checks that again)."""
        from .tools import Ctx
        h = self.home()
        if not rel:
            return h, h
        got = self.runner.executor("check_dir", {"path": "~/" + rel}, Ctx(cwd="/"))
        if not got.ok:
            raise Refused("no such folder in the owner's home")
        rp = got.text
        if not rp.startswith(h + "/"):
            raise Refused("the folder isn't inside the owner's home")
        why = self.hidden(rp, h)
        if why:
            raise Refused(f"the folder {re.sub(r' /.*', '', why)} a place sandboxes hide")   # which one stays here
        return h, rp

    @staticmethod
    def hidden(rp: str, home: str) -> str | None:
        from . import sandbox as SB
        return SB.hidden_overlap(rp, os.path.join(home, ".cache/ligand"), home)

    def folder(self, rel: str) -> str:
        """The real path of an admin's folder: strictly inside the owner's home, not hidden (resolve)."""
        return self.resolve(rel)[1]

    # ---- the folder picker (GET /api/pewter/projects, /api/pewter/dirs; server.py) -----------------------------------------
    def projects(self) -> list[dict]:
        """The allowlist, folders shown as ~/... when they are under the owner's home."""
        pw = self.runner.pewter
        try:
            h = self.home()
        except Refused:
            h = None
        has_vm_cfg = getattr(self.runner, "vmjobs", None) is not None
        out = []
        for name, p in sorted(pw.projects.items()):
            f = p["path"]
            if h and h != "/" and (f == h or f.startswith(h + "/")):
                f = "~" + f[len(h):]
            gh = p.get("github")
            has_vm = bool(has_vm_cfg and isinstance(gh, str) and "/" in gh)
            out.append({
                "name": name,
                "folder": f,
                **({"sandbox": True} if p.get("sandbox") is True else {}),
                **({"backend": p["backend"]} if p.get("backend") else {}),
                **({"model": p["model"]} if p.get("model") else {}),
                **({"has_vm": True} if has_vm else {}),
            })
        return out

    def dirs(self, rel) -> dict:
        """The subfolders of ~/<rel> one may pick: listed by the worker as the session user (tools.list_dirs: no symlinks,
        no dot-folders, at most 500), then nothing that overlaps a place sandboxes hide."""
        import json
        from .tools import Ctx
        rel = folder_arg(rel, empty=True)
        h, rp = self.resolve(rel)
        r = self.runner.executor("list_dirs", {"path": rp}, Ctx(cwd="/"))
        if not r.ok:
            raise Refused("that folder can't be listed")
        got = json.loads(r.text)
        if got.get("path") != rp:   # changed under us (a symlink swapped in): list nothing rather than elsewhere
            raise Refused("the folder moved while it was listed")
        dirs = []
        for e in got.get("entries") or []:
            n = e.get("name")
            if not isinstance(n, str) or n.startswith(".") or e.get("path") != os.path.join(rp, n) or self.hidden(e["path"], h):
                continue
            dirs.append({"name": n, "path": f"{rel}/{n}" if rel else n})
        return {"path": rel, "dirs": sorted(dirs, key=lambda d: d["name"].lower())[:500]}

    # ---- #jobs: the job's state in the room, and what the control key may touch ------------------------------------------
    def may_control(self, me: dict, target: str) -> bool:
        """The control key may touch a session or swarm only if a Pewter wake started it."""
        return me.get("trust") == CONTROL_TRUST and isinstance(target, str) and bool(self.store.setting(JOB.format(id=target)))

    def vm_finished(self, sid: str) -> None:
        """A VM job's VM is gone (vmjobs.finish): the card says so, with what it cost."""
        s = self.store.session(sid)
        if s and isinstance(self.store.setting(JOB.format(id=sid)), dict):
            members = [{**m, "state": "done"} for m in (self.store.setting(JOB.format(id=sid)) or {}).get("content", {}).get("members") or []
                       if isinstance(m, dict)]
            self.job_update(sid, vm=vm_card(s), state="done", waiting_for_human=False, **({"members": members} if members else {}))
            self.crew_leaves(sid)

    def crew_leaves(self, sid: str) -> None:
        """The job is over (its VM finished, or found deleted): its agents' accounts leave the room."""
        for m in self.members(sid):
            self.accounts.leave(m)

    def vm_resized(self, sid: str) -> None:
        """A VM job's VM has a new size (vmjobs.resize): the card shows it."""
        s = self.store.session(sid)
        if s and isinstance(self.store.setting(JOB.format(id=sid)), dict):
            self.job_update(sid, vm=vm_card(s))

    def pin(self, room: str, root: str) -> None:
        """Pin a new job's root in the room (m.room.pinned_events), however it was launched: web and `pewter post --vm` pin
        on their side, other launches didn't (Sylvia 12-31: a job that doesn't show up top looks like it never started).
        Best effort, like the card: ligand has power 50 in #jobs, which pinning needs."""
        pw = self.runner.pewter
        if pw is None:
            return
        try:
            with self._lock("pins:" + room):
                cur = list((pw.state(room, "m.room.pinned_events") or {}).get("pinned") or [])
                if root not in cur:
                    pw.call("PUT", f"/rooms/{PW.q(room)}/state/m.room.pinned_events/", {"pinned": cur + [root]})
        except Exception as x:  # noqa: BLE001 - an unpinned job still runs
            self.store.emit("pewter.pin_failed", {"room": room, "thread": root, "reason": f"{type(x).__name__}: {x}"[:200]})

    def job_update(self, target: str, **patch) -> None:
        """Merge `patch` into the job's state event and PUT it into the room, with ligand's own token. Best effort: Pewter
        refusing (ligand needs power 50 in the room for state events) or being away never touches the session."""
        key = JOB.format(id=target)
        with self._lock("job:" + target):   # in order: a turn that ends at once mustn't be overtaken by its "running"
            job = self.store.setting(key)
            pw = self.runner.pewter
            if not isinstance(job, dict) or pw is None:
                return
            content = {**job["content"], **patch, "updated_at": int(time.time())}
            s = self.store.session(target) if target.startswith("ses_") else None
            if s:
                from .swarm import tokens
                content["tokens_used"] = tokens(s)
                if "vm" in content:   # the cost goes on ticking while the VM is up (Mica 12-30)
                    content["vm"] = vm_card(s)
                sw = (s.get("swarm") or {}).get("id")
                if sw:
                    content["swarm_id"] = sw
            self.store.set_setting(key, {**job, "content": content})
            try:
                pw.call("PUT", f"/rooms/{PW.q(job['room'])}/state/{PW.q(JOB_TYPE)}/{PW.q(job['thread'])}", content)
            except Exception as x:  # noqa: BLE001 - the room's header is a nicety; the session goes on
                self.store.emit("pewter.job_state_failed", {"session": target, "room": job["room"],
                                                            "reason": str(x)[:200]})

    def turn_ended(self, sid: str, turn: str, failed: str | None) -> None:
        """After a turn of a Pewter job (loop.py, when the session went idle): waiting for a person, stopped, or failed."""
        if not self.store.setting(JOB.format(id=sid)):
            if self.crew_of(self.store.session(sid)):   # a peer: its line on the coordinator's card
                self.member_state(sid, "failed" if failed == "error" else "idle")
            return
        mine = [i for i in self.store.items(sid) if i["turn"] == turn and i["type"] == "notice"]
        state = "stopped" if any(i.get("interrupted") for i in mine) else "paused" if any(i.get("paused") for i in mine) \
            else "failed" if failed == "error" else "running" if failed == "rate_limited" else "waiting"
        self.job_update(sid, state=state, waiting_for_human=state == "waiting")

    @staticmethod
    def pointer(pw, room, label, sender, eid, root) -> str:
        """Where to look, never what was said."""
        since = None
        try:   # the event before the mention, so that pewter_read(since=...) starts with it
            before = pw.call("GET", f"/rooms/{PW.q(room)}/context/{PW.q(eid)}", params={"limit": 2}).get("events_before") or []
            since = next((b["event_id"] for b in before if isinstance(b, dict) and isinstance(b.get("event_id"), str)
                          and EVENT_ID.match(b["event_id"])), None)
        except (PW.MatrixError, PW.Unreachable, ValueError, AttributeError):
            pass
        read = f'pewter_read(room="{room}", since="{since}")' if since else f'pewter_read(room="{room}")'
        where = f"{label} [{room}]" if label != room else room
        return (f"[pewter] new message in {where} from {sender} (event {eid}, thread {root}). "
                f"Read it with {read} and answer with pewter_post(room=\"{room}\", text=..., thread=\"{root}\").")

    # ---- peers in a #jobs VM job (docs/job-peers.md; Sylvia 12-31) -------------------------------------------------------
    def crew_of(self, s: dict | None) -> tuple[str, dict] | None:
        """(the coordinator's session id, its job record) for a session of a job's crew, else None."""
        crew = (s or {}).get("crew")
        if not isinstance(crew, dict) or not isinstance(crew.get("job"), str):
            return None
        job = self.store.setting(JOB.format(id=crew["job"]))
        return (crew["job"], job) if isinstance(job, dict) else None

    def members(self, coord: str) -> list[str]:
        job = self.store.setting(JOB.format(id=coord)) or {}
        return [coord] + [m["session"] for m in (job.get("content") or {}).get("members") or [] if isinstance(m, dict)
                          and isinstance(m.get("session"), str)]

    def create_repo(self, session: dict, name: str = "", description: str = "") -> T.ToolResult:
        """create_repo for any member of a VM job's crew: the repo goes with the job (its coordinator's grant and placement)."""
        s = self.store.session(session["id"]) or session
        crew = s.get("crew")
        coord = crew["job"] if isinstance(crew, dict) and isinstance(crew.get("job"), str) else s["id"]
        vmj = getattr(self.runner, "vmjobs", None)
        if vmj is None:
            return T.ToolResult(False, "VM jobs aren't set up on this ligand", "not set up")
        job = self.store.setting(JOB.format(id=coord))
        if not isinstance(job, dict) or not job.get("room") or not job.get("thread"):   # (Mica 01-01) only #jobs jobs: the
            return T.ToolResult(False, "create_repo works only in a #jobs VM job", "not a #jobs job")   # thread sees it
        ok, text = vmj.create_repo(coord, name, description or "")
        pw = getattr(self.runner, "pewter", None)
        if ok and pw is not None and job.get("room") and job.get("thread"):   # the people in the thread see it, whatever the agent says
            repo = ((self.store.session(coord) or {}).get("placement") or {}).get("repos", [""])[-1]
            try:
                pw.call("PUT", f"/rooms/{PW.q(job['room'])}/send/m.room.message/{uuid.uuid4().hex}",
                        {"msgtype": "m.notice", "body": f"(ligand) made the private repo {repo} for this job: https://github.com/{repo}",
                         "m.relates_to": {"rel_type": "m.thread", "event_id": job["thread"], "is_falling_back": True,
                                          "m.in_reply_to": {"event_id": job["thread"]}}})
            except Exception:  # noqa: BLE001 - the repo exists either way
                pass
        return T.ToolResult(ok, text, "repo made" if ok else "no repo")

    PEER_BACKENDS = {"cc": "claude-code", "claude-code": "claude-code", "agy": "agy", "antigravity": "agy", "native": "native"}

    def spawn_peer(self, session: dict, name: str = "", task: str = "", model: str = "", backend: str = "") -> T.ToolResult:
        sid = session["id"]
        s = self.store.session(sid) or session
        crew = s.get("crew")
        if isinstance(crew, dict) and crew.get("job") != sid:
            return T.ToolResult(False, "only the job's coordinator can start peers; ask it in the thread", "not the coordinator")
        job = self.store.setting(JOB.format(id=sid))
        pl = s.get("placement") or {}
        if not isinstance(job, dict) or "vm" not in (job.get("content") or {}) or pl.get("workspace") != "vm":
            return T.ToolResult(False, "spawn_peer works only in a #jobs VM job, for the session the job started", "not a VM job")
        if (pl.get("vm") or {}).get("state") == "deleted":
            return T.ToolResult(False, "this job's VM is gone", "VM gone")
        if not isinstance(name, str) or not PEER_NAME.match(name) or name == "coordinator":
            return T.ToolResult(False, "name: 1-16 lowercase letters, digits or -, starting with a letter (not 'coordinator')", "bad name")
        if not isinstance(task, str) or not task.strip():
            return T.ToolResult(False, "task: what this peer should do", "no task")
        peer_backend = s.get("backend") or "native"
        if backend:   # Sylvia 12-31: a crew of more than one lineage (a cc coordinator with an agy or native peer)
            if not isinstance(backend, str) or backend.strip().lower() not in self.PEER_BACKENDS:
                return T.ToolResult(False, "backend: cc, agy or native (default: yours)", "bad backend")
            peer_backend = self.PEER_BACKENDS[backend.strip().lower()]
        if model is None:
            model = ""
        if not isinstance(model, str) or len(model) > 120:
            return T.ToolResult(False, "model: optional model id string", "bad model")
        same = peer_backend == (s.get("backend") or "native")
        peer_model = model.strip() or (s["model"] if same else self.api._default_model_for(peer_backend))
        if model.strip() or not same:   # one its backend lists (ligand 12-31: cc took gemini-4-neon, said "started", died)
            listed = self.listed_models(peer_backend)
            if not self.api._valid_model_for(peer_backend, peer_model) or (listed and peer_model not in listed):
                hint = {"claude-code": "Claude models", "agy": "Gemini (and some Claude) models",
                        "native": "DeepSeek, Qwen, GLM and the like"}[peer_backend]
                return T.ToolResult(False, f"{peer_model!r} isn't a {peer_backend} model ({hint}): one of "
                                           f"{', '.join(listed[:12]) if listed else '?'}; for another family pick its backend",
                                    "bad model")
        if not same:   # its agent on the VM, once (vmjobs.add_agent)
            why = self.runner.vmjobs.add_agent(sid, peer_backend)
            if why:
                return T.ToolResult(False, f"couldn't put {peer_backend} on the VM: {why}", "no agent")
        with self._lock("crew:" + sid):
            members = list((self.store.setting(JOB.format(id=sid)) or {}).get("content", {}).get("members") or [])
            if any(m.get("name") == name and m.get("state") != "ended" for m in members):
                return T.ToolResult(False, f"there is a peer called {name} already", "name taken")
            if len([m for m in members if m.get("state") != "ended"]) >= PEERS_MAX:
                return T.ToolResult(False, f"this job has {PEERS_MAX} peers already (the most for now)", "too many")
            root, branch = f"{pl['root']}-{name}", f"{pl['branch']}-{name}"
            r = self.runner.executor("bash", {"command": f"git -C {shlex.quote(pl['root'])} worktree add -q -b {shlex.quote(branch)} "
                                                         f"{shlex.quote(root)} HEAD"}, self.runner.tool_ctx(s, timeout=120))
            if not r.ok:
                return T.ToolResult(False, f"couldn't make the peer's checkout: {r.text[:500]}", "worktree failed")
            from .sandbox import merge_status
            from .vmjobs import status as vm_status
            placement = {k: v for k, v in pl.items() if k not in ("server_id", "started", "hours")}
            placement.update(path=root, root=root, branch=branch, peer_of=sid)
            t = now()
            peer = {"id": new_id("ses"), "title": f"{s.get('title') or 'job'} · {name}", "owner": s["owner"],
                    "participants": list(s.get("participants") or [s["owner"], s["agent"]]), "agent": s["agent"],
                    "model": peer_model, "placement": placement, "mode": s.get("mode", "bypass"), "grants": [],
                    "state": "idle", "backoff_until": None, "created": t, "updated": t,
                    "crew": {"job": sid, "name": name}, "workspace_status": None,
                    # its backend: the coordinator's unless asked (then installed on the VM above)
                    **({"backend": peer_backend} if peer_backend != "native" else {})}
            peer["workspace_status"] = merge_status(None, {**vm_status(placement), "error": None}, t)
            peer = self.store.create_session(peer, s["owner"])
            if not isinstance(crew, dict):
                self.store.update_session(sid, {"crew": {"job": sid, "name": "coordinator"}})
            members.append({"name": name, "session": peer["id"], "state": "working", "model": peer_model})
            self.job_update(sid, members=members)
        room, thread = job["room"], job["thread"]
        uid = self.accounts.open(peer["id"], room, thread)      # Pewter may be slow: not under the crew's lock
        if uid:
            with self._lock("crew:" + sid):
                members = list((self.store.setting(JOB.format(id=sid)) or {}).get("content", {}).get("members") or [])
                self.job_update(sid, members=[{**m, "mxid": uid} if m.get("session") == peer["id"] else m for m in members])
                over = self.accounts.over(self.store.session(peer["id"])) or any(
                    m.get("session") == peer["id"] and m.get("state") in ("ended", "done") for m in members)
            if over:       # ended, or the VM went, while it was being let in
                self.accounts.leave(peer["id"])
                return T.ToolResult(False, f"peer {name} was ended, or the job's VM went, before it started", "not started")
        prefix = "" if uid else f"{name}: "
        own = f" You post as your own Pewter account, {uid}: no need to put your name in front." if uid else ""
        text = (f"You are '{name}', a peer in a #jobs VM job. The coordinator (session {sid}) started you with this task:\n\n"
                f"{task.strip()}\n\nYou work on the job's VM in {root}, on local branch {branch}: commit there and never push; the "
                f"coordinator merges your branch. The team talks in a Pewter thread: read it with pewter_read(room=\"{room}\") "
                f"and post with pewter_post(room=\"{room}\", thread=\"{thread}\", text=\"{prefix}...\").{own} A post there by anyone "
                f"on the team wakes the others, so post when you have something they need: progress, a question, done. When your "
                f"part is done, commit, post a short summary there, and stop. Your posts wake the coordinator; to wake another peer "
                f"too, write @its-name in the post (@all for everyone).")
        res = self._wake_member(peer["id"], text, f"peer:{peer['id']}")
        if res:
            return T.ToolResult(False, f"made peer {name} (session {peer['id']}) but couldn't start it: {res}", "not started")
        return T.ToolResult(True, f"started peer {name} (session {peer['id']}) in {root} on branch {branch}. It posts in the "
                                  f"thread{' as ' + uid if uid else ''}; merge its work with `git merge {branch}` in your checkout.", f"started peer {name}")

    def listed_models(self, backend: str) -> list:
        r = self.runner
        try:
            if backend == "claude-code":
                return [m["id"] if isinstance(m, dict) else m for m in r.cc_models]
            if backend == "agy":
                return [m["id"] if isinstance(m, dict) else m for m in r.agy_models]
            return [m["id"] for m in r.model_list()]
        except Exception:  # noqa: BLE001 - no list: the backend's own check decides
            return []

    def end_peer(self, session: dict, name: str = "") -> T.ToolResult:
        """The coordinator ends one of its peers (ligand 12-31: a dead peer stayed registered, its process idle on the VM,
        counting towards the limit). Its unmerged branch stays in the coordinator's repo; its process is stopped."""
        sid = session["id"]
        s = self.store.session(sid) or session
        crew = s.get("crew")
        if isinstance(crew, dict) and crew.get("job") != sid:
            return T.ToolResult(False, "only the job's coordinator can end peers", "not the coordinator")
        with self._lock("crew:" + sid):
            members = list((self.store.setting(JOB.format(id=sid)) or {}).get("content", {}).get("members") or [])
            m = next((m for m in members if m.get("name") == name and m.get("state") != "ended"), None)
            if m is None:
                return T.ToolResult(False, f"no running peer called {name!r}", "no such peer")
            p = self.store.session(m["session"]) or {}
            try:
                self.api._stop_driver(p["id"], p.get("backend") or "native")
            except Exception:  # noqa: BLE001 - best effort: the turn is stopped below either way
                pass
            vmj = getattr(self.runner, "vmjobs", None)
            if vmj is not None and hasattr(vmj, "_end_peer") and p.get("placement"):
                vmj._end_peer(p, None)
            else:
                self.runner.interrupt(p["id"])
            members = [{**x, "state": "ended"} if x is m else x for x in members]
            self.job_update(sid, members=members)
            self.accounts.leave(m["session"])
        return T.ToolResult(True, f"ended peer {name}; its branch {(p.get('placement') or {}).get('branch')} is still there to merge "
                                  f"or drop", f"ended peer {name}")

    def _wake_member(self, sid: str, text: str, cid: str) -> str | None:
        """A turn for a crew member, as the waker would give it (None = queued or started; else why not)."""
        me = self.store.participant(WAKER)
        s = self.store.session(sid)
        if not me or not s or s["state"] == "ended" or s.get("archived"):
            return "gone"
        why = self.runner.jobs.wake_blocked(sid)
        if why:
            return why
        code, r = self.api._input(me, s, sid, {"text": text, "client_id": cid, "delivery": "steer"})   # a person naming a busy peer: it hears at its next step too
        if code >= 400:
            return str(r.get("reason") or r.get("error", ""))[:200]
        self.member_state(sid, "working")
        return None

    def member_posted(self, session: dict, room: str, thread: str | None, eid: str, text: str = "") -> None:
        """A crew member posted (pewter.pewter_post) in its job's thread: the coordinator is woken, and the peers it names
        (`@scout`), or all of them for `@all`. Not every peer on every post: 4 peers would fan out N² turns (Mica 12-31)."""
        s = self.store.session(session["id"]) or session
        c = self.crew_of(s)
        if not c or not thread:
            return
        coord, job = c
        if job.get("room") != room or job.get("thread") != thread:
            return
        name = (s.get("crew") or {}).get("name") or s["id"]
        named, everyone = self.named(coord, job, text)
        others = [coord] + [m["session"] for m in (self.peers(job) if everyone else named)]
        others = [m for m in dict.fromkeys(others) if m != s["id"]]

        def run():
            pw = self.runner.pewter
            label = re.sub(r"\s+", " ", pw.label(room))[:80] if pw else room
            text = self.pointer(pw, room, label, f"{name} (a member of this job's crew)", eid, thread) if pw else ""
            for m in others:
                self._wake_member(m, text, f"crew:{eid}")
        self.store.spawn(run, name=f"crew-{eid[:12]}")

    def addressed_elsewhere(self, pw, coord: str, body: str, mentions: tuple = ()) -> bool:
        """A person's message in a job's thread that @mentions someone (a pill, or a full @user:server) but none of the job:
        not ligand or any job account, no peer by name, no @all. Sylvia 01-01: `@weft can you check this` in gecko's thread
        was steered into gecko's turn. Unmentioned messages still go to the job, as they always did."""
        ids = {*mentions, *(u.rstrip(".") for u in PW.MXID.findall(PW.clean(body or "")))}
        if not ids or any(pw.owns(u) for u in ids):
            return False
        peers, everyone = self.named(coord, self.store.setting(JOB.format(id=coord)) or {}, body, mentions)
        return not peers and not everyone

    def wake_named(self, coord: str, body: str, eid: str, text: str, mentions: tuple = ()) -> None:
        """A person's follow-up that names peers (`@scout`, or their accounts) wakes those peers too."""
        for m in self.named(coord, self.store.setting(JOB.format(id=coord)) or {}, body, mentions)[0]:
            self._wake_member(m["session"], text, f"pewter:{eid}")

    @staticmethod
    def peers(job: dict) -> list[dict]:
        return [m for m in (job.get("content") or {}).get("members") or [] if isinstance(m, dict)
                and isinstance(m.get("session"), str) and m.get("state") != "ended"]

    @staticmethod
    def mentioned(content: dict) -> tuple:
        """The user ids in a message's m.mentions."""
        m = content.get("m.mentions")
        ids = m.get("user_ids") if isinstance(m, dict) else None
        return tuple(u for u in ids if isinstance(u, str)) if isinstance(ids, list) else ()

    def named(self, coord: str, job: dict, body: str, mentions: tuple = ()) -> tuple[list[dict], bool]:
        """(the peers a message names, does it say @all). By `@<peer name>`; and one with its own account also by that
        account: in m.mentions, by its id (with or without the server), or by its display name (what a pill leaves)."""
        body = body or ""
        short = set(re.findall(r"(?<![\w@])@([a-z][a-z0-9-]{0,15})\b", body))
        text = PW.clean(body)
        ids = {*mentions, *(u.rstrip(".") for u in PW.MXID.findall(text))}
        # an account without its server, also as `@job-x-neon: look` (PW.SHORT takes no colon after a name)
        local = {u.rstrip(".") for u in re.findall(r"(?<![\w@])@([a-z0-9._=/+-]+)(?![\w-])(?!:[A-Za-z0-9])", text)}
        handle = (self.store.session(coord) or {}).get("handle") or ""

        def by_account(m: dict) -> bool:
            uid = m.get("mxid")
            return bool(uid) and (uid in ids or uid[1:].split(":")[0] in local or bool(
                re.search(rf"(?<![\w-]){re.escape(JA.base_name(handle, m.get('name')))}(?![\w-])", text)))
        return [m for m in self.peers(job) if m.get("name") in short or by_account(m)], "all" in short

    def member_state(self, sid: str, state: str) -> None:
        s = self.store.session(sid)
        c = self.crew_of(s)
        if not c or c[0] == sid:
            return
        coord, _ = c
        with self._lock("crew:" + coord):
            content = (self.store.setting(JOB.format(id=coord)) or {}).get("content", {})
            if content.get("state") == "done":   # the VM is gone: a stopped peer's turn end mustn't undo "done" (Mica)
                return
            members = list(content.get("members") or [])
            changed = False
            for m in members:
                if isinstance(m, dict) and m.get("session") == sid and m.get("state") not in (state, "ended"):   # an ended peer stays ended
                    m["state"], changed = state, True
            if changed:
                self.job_update(coord, members=members)
