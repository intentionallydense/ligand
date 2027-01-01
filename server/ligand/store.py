"""Persistence: one SQLite file owned by the `ligand` user.

Every state change is an *event* in a single append-only table whose rows are hash-chained
(BLAKE2b over prev_hash + canonical JSON). Items and sessions are materialised views kept in
their own tables for fast reads; the event table is the record. SSE replays from it.
"""
from __future__ import annotations

import hashlib
import contextlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone

_B32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def new_id(prefix: str) -> str:
    """prefix + 26-char ULID (48-bit ms time + 80 random bits), Crockford base32."""
    n = (int(time.time() * 1000) << 80) | secrets.randbits(80)
    s = "".join(_B32[(n >> (5 * i)) & 31] for i in range(25, -1, -1))
    return f"{prefix}_{s}"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def clean(s: str) -> str:
    """`s` as it can be stored and sent: halves of a surrogate pair (from JSON like "\\ud83d", or a file name that isn't
    UTF-8) are put together if both are there, else become U+FFFD."""
    try:
        s.encode()
        return s
    except UnicodeEncodeError:
        return s.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def canon(obj) -> str:
    return clean(json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False))


def key_hash(key: str) -> str:
    return hashlib.blake2b(key.encode(), digest_size=32).hexdigest()


GENESIS = "0" * 64

# Session handles: "<agent handle>-<adjective>-<noun>", e.g. flash-amber-finch (docs/wire.md, Session).
HANDLE_ADJ = ("amber", "azure", "brisk", "calm", "cedar", "clear", "copper", "coral", "crisp", "dawn", "deft",
              "dusky", "eager", "early", "fern", "frost", "gentle", "gilded", "glad", "golden", "hazel", "honest",
              "ivory", "jade", "keen", "kind", "lilac", "lively", "lucid", "lunar", "mellow", "misty", "mossy",
              "nimble", "noble", "ochre", "olive", "pale", "plucky", "polar", "quiet", "rapid", "rosy", "russet",
              "sage", "silver", "sleek", "solar", "spry", "steady", "stout", "sunny", "swift", "tawny", "tidy",
              "true", "velvet", "vivid", "warm", "wary", "willow", "witty", "young", "zesty")
HANDLE_NOUN = ("badger", "bear", "beetle", "bison", "crane", "crow", "curlew", "deer", "dove", "eagle", "egret",
               "falcon", "ferret", "finch", "fox", "gecko", "gull", "hare", "hawk", "heron", "ibis", "jay",
               "kestrel", "kite", "lark", "lemur", "lynx", "marten", "merlin", "mole", "moth", "newt", "otter",
               "owl", "panda", "pika", "plover", "puffin", "quail", "raven", "robin", "salmon", "seal", "shrew",
               "skink", "sparrow", "stoat", "stork", "swallow", "swan", "swift", "tern", "thrush", "toad", "trout",
               "vole", "wagtail", "weasel", "whale", "wolf", "wren", "yak", "zebra", "osprey")


def _handle_base(handle: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (handle or "").lower()).strip("-")[:40] or "agent"

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY, at TEXT NOT NULL, type TEXT NOT NULL, session TEXT,
  actor TEXT, data TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS events_session ON events(session, seq);
CREATE TABLE IF NOT EXISTS participants (
  id TEXT PRIMARY KEY, handle TEXT UNIQUE NOT NULL, data TEXT NOT NULL, key_hash TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, data TEXT NOT NULL, updated TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS turns (
  id TEXT PRIMARY KEY, session TEXT NOT NULL, client_id TEXT, data TEXT NOT NULL,
  UNIQUE(session, client_id));
CREATE TABLE IF NOT EXISTS items (
  id TEXT PRIMARY KEY, session TEXT NOT NULL, seq INTEGER NOT NULL, data TEXT NOT NULL,
  UNIQUE(session, seq));
CREATE TABLE IF NOT EXISTS blobs (id TEXT PRIMARY KEY, sha256 TEXT NOT NULL, size INTEGER, mime TEXT);
CREATE TABLE IF NOT EXISTS usage (
  id TEXT PRIMARY KEY, session TEXT, turn TEXT, kind TEXT NOT NULL, model TEXT, connection TEXT,
  started TEXT NOT NULL, ended TEXT, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS usage_started ON usage(started);
CREATE INDEX IF NOT EXISTS usage_session ON usage(session, started);
CREATE TABLE IF NOT EXISTS blob_uploads (
  blob_id TEXT NOT NULL, actor TEXT NOT NULL, name TEXT, at TEXT NOT NULL, PRIMARY KEY(blob_id, actor));
CREATE TABLE IF NOT EXISTS logins (hash TEXT PRIMARY KEY, participant TEXT NOT NULL, key_hash TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS proposals (id TEXT PRIMARY KEY, session TEXT NOT NULL, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS proposals_session ON proposals(session);
"""


INTERNAL_HANDLE = "ligand"


class Store:
    def __init__(self, data_dir: str):
        self.dir = data_dir
        os.makedirs(os.path.join(data_dir, "blobs"), exist_ok=True)
        self.db = sqlite3.connect(os.path.join(data_dir, "ligand.db"), check_same_thread=False,
                                  isolation_level=None)
        self.db.executescript(SCHEMA)
        self.lock = threading.RLock()
        self.cv = threading.Condition(self.lock)
        self.closing = threading.Event()   # set by close(): background threads stop at their next step
        self._threads: set[threading.Thread] = set()   # started by spawn(), still running
        self._reserved: set[str] = set()   # session handles handed out by reserve_session_handle, not yet used
        row = self.db.execute("SELECT seq, hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
        self.last_seq, self.last_hash = (row if row else (0, GENESIS))
        self.migrate_project_state()

    # ---- background threads and shutdown ---------------------------------------------------
    def spawn(self, target, args: tuple = (), name: str | None = None) -> threading.Thread | None:
        """Start a daemon thread that uses this store. close() waits for it; None (not started) once closing."""
        def run():
            try:
                target(*args)
            except Exception:  # noqa: BLE001
                if not self.closing.is_set():   # while closing, the database going away is expected
                    raise
            finally:
                with self.lock:
                    self._threads.discard(t)
        t = threading.Thread(target=run, daemon=True, name=name)
        with self.lock:
            if self.closing.is_set():
                return None
            self._threads.add(t)
            try:
                t.start()
            except BaseException:
                self._threads.discard(t)
                raise
        return t

    def close(self, timeout: float = 5) -> list[str]:
        """Stop the background threads, then close the database. Every thread shares one SQLite connection, and
        closing it while another thread is inside a query crashes the process, so it is closed holding the lock
        all queries hold. A thread still busy after `timeout` s (a model call, a tool) is left: its next query
        raises sqlite3.ProgrammingError. Returns those threads' names. Don't call it holding self.lock."""
        with self.lock:
            self.closing.set()
            self.cv.notify_all()
            waiting = [t for t in self._threads if t is not threading.current_thread()]
        end = time.monotonic() + timeout
        for t in waiting:
            t.join(max(0, end - time.monotonic()))
        with self.lock:
            self.db.close()
        return [t.name for t in waiting if t.is_alive()]

    def migrate_project_state(self) -> int:
        """Sessions from before the project-state pass get project_state_seq = their last item seq, so the pass
        looks only at activity from now on (not their whole history). The marks for outside text that sessions had until 2026-12-17 go.
        Sessions created since carry the field (0). Idempotent; returns how many sessions changed."""
        n = 0
        with self.lock:
            rows = [json.loads(r[0]) for r in self.db.execute("SELECT data FROM sessions")]
            todo = [s for s in rows if "project_state_seq" not in s or "taint" in s or "taint_reasons" in s]
            if not todo:
                return 0
            with self._tx():
                for s in todo:
                    patch = {}
                    if "project_state_seq" not in s:
                        r = self.db.execute("SELECT COALESCE(MAX(seq),0) FROM items WHERE session=?", (s["id"],)).fetchone()
                        patch["project_state_seq"] = r[0]
                    for k in ("taint", "taint_reasons"):
                        if s.pop(k, None) is not None:
                            patch[k] = None
                    s.update({k: v for k, v in patch.items() if v is not None})
                    self.db.execute("UPDATE sessions SET data=? WHERE id=?", (canon(s), s["id"]))
                    self._append("session.updated", {"id": s["id"], "patch": patch}, session=s["id"])
                    n += 1
            self.cv.notify_all()
        return n

    # ---- event log -------------------------------------------------------------------------
    def _append(self, type_: str, data: dict, session: str | None = None, actor: str | None = None) -> int:
        """Caller holds self.lock and is inside a transaction."""
        at = now()
        body = canon({"at": at, "type": type_, "session": session, "actor": actor, "data": data})
        h = hashlib.blake2b((self.last_hash + body).encode(), digest_size=32).hexdigest()
        cur = self.db.execute(
            "INSERT INTO events(at,type,session,actor,data,prev_hash,hash) VALUES(?,?,?,?,?,?,?)",
            (at, type_, session, actor, canon(data), self.last_hash, h))
        self.last_seq, self.last_hash = cur.lastrowid, h
        return cur.lastrowid

    @contextlib.contextmanager
    def _tx(self):
        """One write transaction (caller holds self.lock). On any error: roll back and restore the in-memory
        chain head, so a failed write can neither leave a transaction open nor fork the hash chain."""
        head = (self.last_seq, self.last_hash)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:   # SQLite may already have rolled back (e.g. I/O error on COMMIT)
                self.db.execute("ROLLBACK")
            self.last_seq, self.last_hash = head
            raise

    def emit(self, type_: str, data: dict, session: str | None = None, actor: str | None = None) -> int:
        with self.lock:
            head = (self.last_seq, self.last_hash)
            self.db.execute("BEGIN IMMEDIATE")
            try:
                seq = self._append(type_, data, session, actor)
                self.db.execute("COMMIT")
            except BaseException:
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK")
                self.last_seq, self.last_hash = head   # keep the in-memory chain head in step with the DB
                raise
            self.cv.notify_all()
            return seq

    def events_after(self, seq: int, session: str | None = None, limit: int = 500):
        q = "SELECT seq, type, session, data FROM events WHERE seq > ?"
        args: list = [seq]
        if session:
            q += " AND session = ?"
            args.append(session)
        q += " ORDER BY seq LIMIT ?"
        args.append(limit)
        with self.lock:
            return [(s, t, ses, json.loads(d)) for s, t, ses, d in self.db.execute(q, args)]

    def wait_for(self, seq: int, timeout: float) -> bool:
        with self.cv:
            return self.cv.wait_for(lambda: self.last_seq > seq or self.closing.is_set(), timeout)

    def verify_chain(self) -> tuple[bool, int, str]:
        prev = GENESIS
        n = 0
        with self.lock:
            rows = self.db.execute(
                "SELECT seq, at, type, session, actor, data, prev_hash, hash FROM events ORDER BY seq").fetchall()
        for seq, at, t, ses, actor, data, ph, h in rows:
            body = canon({"at": at, "type": t, "session": ses, "actor": actor, "data": json.loads(data)})
            want = hashlib.blake2b((prev + body).encode(), digest_size=32).hexdigest()
            if ph != prev or h != want:
                return False, seq, f"chain broken at seq {seq}"
            prev, n = h, n + 1
        return True, n, prev

    # ---- participants ----------------------------------------------------------------------
    def add_participant(self, handle: str, kind: str, display: str, model: str | None = None,
                        home: str = "external", trust: str = "trusted", internal: bool = False) -> tuple[dict, str]:
        if handle == INTERNAL_HANDLE and not internal:
            raise ValueError(f"the handle {INTERNAL_HANDLE!r} is reserved for ligand's internal actor")
        key = "lgk_" + secrets.token_urlsafe(32)
        p = {"id": new_id("ptc"), "kind": kind, "handle": handle, "display": display, "model": model,
             "home": home, "trust": trust}
        if internal:
            p["internal"] = True
        with self.lock:
            with self._tx():
                self.db.execute("INSERT INTO participants VALUES(?,?,?,?)", (p["id"], handle, canon(p), key_hash(key)))
                self._append("participant.created", p, actor=None)
            self.cv.notify_all()
        return p, key

    def door_key(self, handle: str, trust: str = "door", display: str = "the board command") -> str:
        """A fresh key for the board's door (board.py), or the Pewter waker's (trust "pewter", pewter_wake.py); the one before
        it stops working. Only for a participant made here, with that trust."""
        with self.lock:
            p = self.participant(handle)
            if p is None:
                return self.add_participant(handle, "agent", display, None, "ligand", trust=trust, internal=True)[1]
            if not (p.get("internal") and p.get("trust") == trust):
                raise RuntimeError(f"participant {handle!r} exists and isn't {display!r} (trust {trust}); rename it")
            key = "lgk_" + secrets.token_urlsafe(32)
            with self._tx():
                self.db.execute("UPDATE participants SET key_hash=? WHERE id=?", (key_hash(key), p["id"]))
                self._append("participant.updated", {"id": p["id"], "new_key": True}, actor=None)
            return key

    def participant_by_key(self, key: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT data FROM participants WHERE key_hash=?", (key_hash(key),)).fetchone()
        return json.loads(r[0]) if r else None

    # A browser's login: a secret of its own in the cookie, not the key. It ends with the key, or when the browser logs out.
    def login(self, pid: str) -> str:
        secret = secrets.token_urlsafe(32)
        with self.lock:
            with self._tx():
                self.db.execute("INSERT INTO logins SELECT ?, id, key_hash, ? FROM participants WHERE id=?", (key_hash(secret), now(), pid))
        return secret

    def participant_by_login(self, secret: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT p.data FROM logins l JOIN participants p ON p.id=l.participant AND p.key_hash=l.key_hash WHERE l.hash=?",
                                (key_hash(secret),)).fetchone()
        return json.loads(r[0]) if r else None

    def logout(self, secret: str) -> None:
        with self.lock:
            with self._tx():
                self.db.execute("DELETE FROM logins WHERE hash=?", (key_hash(secret),))

    def participant(self, pid: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT data FROM participants WHERE id=? OR handle=?", (pid, pid)).fetchone()
        return json.loads(r[0]) if r else None

    def internal_agent(self) -> dict:
        """The hidden actor for built-in sessions (sessions are the real actors; see session handles).
        Refuses to adopt a real participant who happens to have the handle."""
        with self.lock:
            p = self.participant(INTERNAL_HANDLE)
            if p is None:
                p, _ = self.add_participant(INTERNAL_HANDLE, "agent", "ligand", None, "ligand", internal=True)
                return p
            if p["kind"] != "agent" or p.get("home") != "ligand" or p.get("model"):
                raise RuntimeError(f"participant {INTERNAL_HANDLE!r} exists and isn't ligand's internal actor; "
                                   "rename it before starting ligand")
            if not p.get("internal"):   # repair (e.g. created by an older version)
                p["internal"] = True
                with self._tx():
                    self.db.execute("UPDATE participants SET data=? WHERE id=?", (canon(p), p["id"]))
                    self._append("participant.updated", {"id": p["id"], "internal": True}, actor=None)
            return p

    def participants(self) -> list[dict]:
        with self.lock:
            return [json.loads(r[0]) for r in self.db.execute("SELECT data FROM participants ORDER BY handle")]

    # ---- sessions --------------------------------------------------------------------------
    def _session_handles(self) -> set[str]:
        """Names a new session handle must not equal: other sessions' handles, and participant handles and
        display names (so a session can't read as a different participant)."""
        taken = {json.loads(r[0]).get("handle") for r in self.db.execute("SELECT data FROM sessions")}
        for p in self.participants():
            taken |= {_handle_base(p.get("handle")), _handle_base(p.get("display"))}
        return taken

    def _new_session_handle(self, agent: str | None, taken: set[str]) -> str:
        """A readable handle unique across all sessions. Caller holds self.lock."""
        for i in range(200):   # two words, no model/agent prefix: the handle names the session itself
            h = f"{secrets.choice(HANDLE_ADJ)}-{secrets.choice(HANDLE_NOUN)}"
            if i >= 100:   # the two-word space is crowded: add a number
                h += f"-{secrets.randbelow(10000)}"
            if h not in taken:
                return h
        raise RuntimeError("could not find a free session handle")

    def reserve_session_handle(self) -> str:
        """A fresh handle for a session about to be created with it (sandboxes name their branch / worktree
        after the handle before the session row exists). create_session(s) keeps s["handle"] if it's free."""
        with self.lock:
            h = self._new_session_handle(None, self._session_handles() | self._reserved)
            self._reserved.add(h)
            return h

    def create_session(self, s: dict, actor: str) -> dict:
        s = {"project_state_seq": 0, **s}   # the project-state pass looks at items after this seq
        with self.lock:
            taken = self._session_handles()
            want = s.get("handle")
            if want and want in taken:
                raise ValueError(f"session handle {want!r} is taken")
            self._reserved.discard(want)
            s = {**s, "handle": want or self._new_session_handle(s.get("agent"), taken | self._reserved)}
            with self._tx():
                self.db.execute("INSERT INTO sessions VALUES(?,?,?)", (s["id"], canon(s), s["updated"]))
                self._append("session.created", s, session=s["id"], actor=actor)
            self.cv.notify_all()
        return s

    def set_workspace_status(self, sid: str, status: dict | None) -> dict:
        """Store a sandbox session's recomputed workspace_status (docs/wire.md, Sandboxes) and emit
        session.updated {workspace_status}. Like usage, `updated` is left alone so refreshes don't reorder lists."""
        with self.lock:
            s = self.session(sid)
            s["workspace_status"] = status
            with self._tx():
                self.db.execute("UPDATE sessions SET data=? WHERE id=?", (canon(s), sid))
                self._append("session.updated", {"id": sid, "patch": {"workspace_status": status}}, session=sid)
            self.cv.notify_all()
        return s

    def switch_sandbox(self, sid: str, patch: dict, notice: dict, actor: str, skip_state: bool = False) -> dict:
        """A session's new placement and the notice that says so, in one transaction (switch.py): a crash leaves both
        or neither. skip_state: the project-state pass won't look at items up to here."""
        t = now()
        turn = {"id": new_id("trn"), "session": sid, "actor": actor, "client_id": None, "started": t, "ended": t}
        with self.lock:
            s = self.session(sid)
            r = self.db.execute("SELECT COALESCE(MAX(seq),0) FROM items WHERE session=?", (sid,)).fetchone()
            it = {"id": new_id("itm"), "session": sid, "turn": turn["id"], "seq": r[0] + 1, "actor": actor, "at": t,
                  "type": "notice", **notice}
            if skip_state:
                patch = {**patch, "project_state_seq": it["seq"]}
            s = {**s, **patch, "updated": t}
            with self._tx():
                self.db.execute("INSERT INTO turns VALUES(?,?,?,?)", (turn["id"], sid, None, canon(turn)))
                self._append("turn.started", turn, session=sid, actor=actor)
                self.db.execute("INSERT INTO items VALUES(?,?,?,?)", (it["id"], sid, it["seq"], canon(it)))
                self._append("item.created", it, session=sid, actor=actor)
                self._append("turn.ended", {"id": turn["id"], "ended": t}, session=sid)
                self.db.execute("UPDATE sessions SET data=?, updated=? WHERE id=?", (canon(s), t, sid))
                self._append("session.updated", {"id": sid, "patch": patch}, session=sid, actor=actor)
            self.cv.notify_all()
        return s

    def update_memory(self, sid: str, patch: dict) -> dict:
        """Merge `patch` into session.memory ({elide_to, last_fold_error}: how the session's context is condensed).
        `updated` is left alone, as for usage."""
        with self.lock:
            s = self.session(sid)
            s["memory"] = {**(s.get("memory") or {}), **patch}
            with self._tx():
                self.db.execute("UPDATE sessions SET data=? WHERE id=?", (canon(s), sid))
                self._append("session.updated", {"id": sid, "patch": {"memory": s["memory"]}}, session=sid)
            self.cv.notify_all()
        return s

    def session(self, sid: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT data FROM sessions WHERE id=?", (sid,)).fetchone()
        return json.loads(r[0]) if r else None

    def sessions(self) -> list[dict]:
        with self.lock:
            return [json.loads(r[0]) for r in
                    self.db.execute("SELECT data FROM sessions ORDER BY updated DESC")]

    def update_session(self, sid: str, patch: dict, actor: str | None = None) -> dict:
        with self.lock:
            s = self.session(sid)
            s.update(patch)
            s["updated"] = now()
            with self._tx():
                self.db.execute("UPDATE sessions SET data=?, updated=? WHERE id=?", (canon(s), s["updated"], sid))
                self._append("session.updated", {"id": sid, "patch": patch}, session=sid, actor=actor)
            self.cv.notify_all()
        return s

    # ---- turns & items ---------------------------------------------------------------------
    def turn_by_client_id(self, sid: str, client_id: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT data FROM turns WHERE session=? AND client_id=?", (sid, client_id)).fetchone()
        return json.loads(r[0]) if r else None

    def create_turn(self, t: dict) -> dict:
        with self.lock:
            with self._tx():
                self.db.execute("INSERT INTO turns VALUES(?,?,?,?)", (t["id"], t["session"], t.get("client_id"), canon(t)))
                self._append("turn.started", t, session=t["session"], actor=t["actor"])
            self.cv.notify_all()
        return t

    def end_turn(self, tid: str) -> None:
        with self.lock:
            r = self.db.execute("SELECT data FROM turns WHERE id=?", (tid,)).fetchone()
            t = json.loads(r[0])
            t["ended"] = now()
            with self._tx():
                self.db.execute("UPDATE turns SET data=? WHERE id=?", (canon(t), tid))
                self._append("turn.ended", {"id": tid, "ended": t["ended"]}, session=t["session"])
            self.cv.notify_all()

    def add_item(self, sid: str, turn: str, actor: str, type_: str, body: dict, patch: dict | None = None, also=None) -> dict:
        """patch: a change of the session that the item tells about, in the same transaction, so that a crash leaves both or neither.
        also(): the same for something that isn't in the session."""
        with self.lock:
            r = self.db.execute("SELECT COALESCE(MAX(seq),0) FROM items WHERE session=?", (sid,)).fetchone()
            it = {"id": new_id("itm"), "session": sid, "turn": turn, "seq": r[0] + 1, "actor": actor, "at": now(), "type": type_,
                  **body}
            with self._tx():
                self.db.execute("INSERT INTO items VALUES(?,?,?,?)", (it["id"], sid, it["seq"], canon(it)))
                self._append("item.created", it, session=sid, actor=actor)
                if patch:
                    s = {**self.session(sid), **patch, "updated": it["at"]}
                    self.db.execute("UPDATE sessions SET data=?, updated=? WHERE id=?", (canon(s), s["updated"], sid))
                    self._append("session.updated", {"id": sid, "patch": patch}, session=sid, actor=actor)
                if also:
                    also()
            self.cv.notify_all()
        return it

    def update_item(self, sid: str, iid: str, patch: dict | None = None, append: tuple[str, str] | None = None) -> dict:
        """patch: replace fields. append: (field, text) appended; event carries offset so replays never double."""
        with self.lock:
            it = json.loads(self.db.execute("SELECT data FROM items WHERE id=?", (iid,)).fetchone()[0])
            ev: dict = {"id": iid}
            if append:
                field, text = append
                # offset in UTF-8 bytes (wire.md; matches web/api.js applyTextAppend default)
                ev.update({"field": field, "offset": len(it.get(field, "").encode()), "append": text})
                it[field] = it.get(field, "") + text
            if patch:
                it.update(patch)
                ev["patch"] = patch
            with self._tx():
                self.db.execute("UPDATE items SET data=? WHERE id=?", (canon(it), iid))
                self._append("item.updated", ev, session=sid)
            self.cv.notify_all()
        return it

    def items(self, sid: str, after: int = 0, limit: int = -1) -> list[dict]:
        """All items after `after` in order; limit -1 = no limit (the loop needs the full history)."""
        with self.lock:
            return [json.loads(r[0]) for r in self.db.execute(
                "SELECT data FROM items WHERE session=? AND seq>? ORDER BY seq LIMIT ?", (sid, after, limit))]

    def last_items(self, sid: str, n: int) -> list[dict]:
        """The session's last `n` items, in order, without reading the ones before them."""
        with self.lock:
            rows = self.db.execute("SELECT data FROM items WHERE session=? ORDER BY seq DESC LIMIT ?", (sid, n)).fetchall()
        return [json.loads(r[0]) for r in reversed(rows)]

    def item(self, sid: str, iid: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT data FROM items WHERE id=? AND session=?", (iid, sid)).fetchone()
        return json.loads(r[0]) if r else None

    def backfill_session_handles(self) -> int:
        """Give sessions created before handles existed one. `updated` is left alone so list order holds."""
        n = 0
        with self.lock:
            rows = [json.loads(r[0]) for r in self.db.execute("SELECT data FROM sessions")]
            taken = self._session_handles()
            todo = [s for s in rows if not s.get("handle")]
            if not todo:
                return 0
            head = (self.last_seq, self.last_hash)
            self.db.execute("BEGIN IMMEDIATE")
            try:
                for s in todo:
                    s["handle"] = self._new_session_handle(s.get("agent"), taken)
                    taken.add(s["handle"])
                    self.db.execute("UPDATE sessions SET data=? WHERE id=?", (canon(s), s["id"]))
                    self._append("session.updated", {"id": s["id"], "patch": {"handle": s["handle"]}},
                                 session=s["id"])
                    n += 1
                self.db.execute("COMMIT")
            except BaseException:
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK")
                self.last_seq, self.last_hash = head
                raise
            self.cv.notify_all()
        return n

    def session_handle(self, sid: str) -> str | None:
        """The session's handle, assigning one first if it predates handles."""
        s = self.session(sid)
        if s and not s.get("handle"):
            self.backfill_session_handles()
            s = self.session(sid)
        return s.get("handle") if s else None

    def recover(self) -> int:
        """After a restart nothing is running: close open turns, set running sessions idle. Returns count.
        Also gives older sessions a handle, and puts messages that were still queued into the conversation."""
        self.backfill_session_handles()
        self._recover_queued()
        with self.lock:
            open_turns = [json.loads(r[0]) for r in self.db.execute("SELECT data FROM turns")]
            open_turns = [t for t in open_turns if not t.get("ended")]
        self.cut_off = open_turns      # for delivery.py, which begins again what a post had begun
        for t in open_turns:
            for it in self.items(t["session"]):   # the next turn's prompt hooks look at what this one's hadn't yet
                if it["turn"] == t["id"] and it["type"] == "message" and it.get("role") == "user" \
                        and not it.get("hooks_checked") and not it.get("cancelled"):
                    self.update_item(t["session"], it["id"], patch={"unguarded": True})
            self.add_item(t["session"], t["id"], t["actor"], "notice",
                          {"kind": "info", "text": "ligand restarted; this turn was cut off"})
            self.end_turn(t["id"])
        n = 0
        for s in self.sessions():
            if s["state"] in ("running", "awaiting_approval"):
                self.update_session(s["id"], {"state": "idle"})
                n += 1
        return n

    def _recover_queued(self) -> None:
        """The queue is in memory, so after a restart nothing would ever send a queued message. Starting a turn for it
        now could surprise whoever wrote it long ago; instead it joins the conversation unanswered, and the next turn
        includes it. It goes in as a new item at the end (the old one is cancelled, with `moved_to`): at its old place
        it could be in a stretch that has been folded or answered since."""
        with self.lock:
            rows = [json.loads(r[0]) for r in self.db.execute(
                "SELECT data FROM items WHERE data LIKE '%\"queued\":true%' ORDER BY session, seq")]
        for it in rows:
            if not it.get("queued") or it.get("cancelled"):
                continue
            sid, t = it["session"], now()
            with self.lock:
                top = self.db.execute("SELECT MAX(seq) FROM items WHERE session=?", (sid,)).fetchone()[0]
                new = {**it, "id": new_id("itm"), "seq": top + 1, "at": t, "sent_at": it.get("sent_at") or it["at"],
                       "queued": False, "recovered": True}
                note = {"id": new_id("itm"), "session": sid, "turn": it["turn"], "seq": top + 2, "actor": it["actor"],
                        "at": t, "type": "notice", "kind": "info",
                        "text": "ligand restarted while this message was queued, so it wasn't answered. The agent will "
                                "read it with the next message."}
                patch = {"queued": False, "cancelled": True, "moved_to": new["id"]}
                with self._tx():   # all or nothing: a crash here must neither lose the message nor double it
                    for i in (new, note):
                        self.db.execute("INSERT INTO items VALUES(?,?,?,?)", (i["id"], sid, i["seq"], canon(i)))
                        self._append("item.created", i, session=sid, actor=i["actor"])
                    self.db.execute("UPDATE items SET data=? WHERE id=?", (canon({**it, **patch}), it["id"]))
                    self._append("item.updated", {"id": it["id"], "patch": patch}, session=sid)
                self.cv.notify_all()
            r = self.db.execute("SELECT data FROM turns WHERE id=?", (it["turn"],)).fetchone()
            if r and not json.loads(r[0]).get("ended"):
                self.end_turn(it["turn"])

    def instance_owner(self, handle: str | None = None) -> dict | None:
        """The human who owns this ligand: the configured handle if given, else the first human ever added
        (insertion order: ULIDs minted in the same millisecond don't sort by creation)."""
        if handle:
            p = self.participant(handle)
            return p if p and p["kind"] == "human" else None
        with self.lock:
            rows = [json.loads(r[0]) for r in self.db.execute("SELECT data FROM participants ORDER BY rowid")]
        return next((p for p in rows if p["kind"] == "human" and not p.get("internal")), None)

    # ---- settings (small JSON values, e.g. the editable base prompt) -------------------------
    def setting(self, key: str, default=None):
        with self.lock:
            r = self.db.execute("SELECT data FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def set_setting(self, key: str, value, actor: str | None = None, event: dict | None = None,
                    event_type: str = "setting.updated") -> None:
        """value None deletes the key. Emits `event_type` with `event` (default {key})."""
        with self.lock:
            with self._tx():
                if value is None:
                    self.db.execute("DELETE FROM settings WHERE key=?", (key,))
                else:
                    self.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, canon(value)))
                self._append(event_type, event or {"key": key}, actor=actor)
            self.cv.notify_all()

    # ---- project-state proposals --------------------------------------------------------------
    def add_proposal(self, p: dict, actor: str | None = None) -> dict:
        with self.lock:
            with self._tx():
                self.db.execute("INSERT INTO proposals VALUES(?,?,?)", (p["id"], p["session"], canon(p)))
                self._append("project.proposal", p, session=p["session"], actor=actor)
            self.cv.notify_all()
        return p

    def proposal(self, pid: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT data FROM proposals WHERE id=?", (pid,)).fetchone()
        return json.loads(r[0]) if r else None

    def proposals(self, session: str | None = None, state: str | None = None) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT data FROM proposals WHERE session=? ORDER BY id DESC", (session,)) \
                if session else self.db.execute("SELECT data FROM proposals ORDER BY id DESC")
            out = [json.loads(r[0]) for r in rows]
        return [p for p in out if not state or p["state"] == state]

    def update_proposal(self, pid: str, patch: dict, actor: str | None = None, expect_state: str | None = None) -> dict | None:
        """Patch a proposal; with expect_state, only if it is still in that state (else None)."""
        with self.lock:
            p = self.proposal(pid)
            if not p or (expect_state and p["state"] != expect_state):
                return None
            p.update(patch)
            with self._tx():
                self.db.execute("UPDATE proposals SET data=? WHERE id=?", (canon(p), pid))
                self._append("project.proposal.updated", {"id": pid, "patch": patch}, session=p["session"], actor=actor)
            self.cv.notify_all()
        return p

    # ---- token usage (one row per model call; ligand/usage.py) --------------------------------
    def record_usage(self, rec: dict) -> dict:
        """Store one model call's usage and fold it into its session's `usage` totals. The session.updated event
        (patch: {usage}) is the live signal; it also carries the call record as `call`. `updated` is left alone so
        background calls (memory folding) don't reorder the session list."""
        from . import usage as U
        rec = {"id": new_id("use"), **rec}
        with self.lock:
            s = self.session(rec["session"]) if rec.get("session") else None
            with self._tx():
                self.db.execute("INSERT INTO usage VALUES(?,?,?,?,?,?,?,?,?)",
                                (rec["id"], rec.get("session"), rec.get("turn"), rec["kind"], rec.get("model"),
                                 rec.get("connection"), rec["started"], rec.get("ended"), canon(rec)))
                if s is not None:
                    s["usage"] = U.session_totals(s.get("usage"), rec)
                    self.db.execute("UPDATE sessions SET data=? WHERE id=?", (canon(s), s["id"]))
                    self._append("session.updated", {"id": s["id"], "patch": {"usage": s["usage"]}, "call": rec},
                                 session=s["id"])
            self.cv.notify_all()
        return rec

    def last_prompt(self, sid: str) -> dict | None:
        """The session's latest turn call whose prompt size the provider reported (looking at the last 50 calls)."""
        with self.lock:
            for (d,) in self.db.execute("SELECT data FROM usage WHERE session=? AND kind='turn' "
                                        "ORDER BY started DESC, rowid DESC LIMIT 50", (sid,)):
                rec = json.loads(d)
                if rec.get("prompt_tokens"):
                    return rec
        return None

    def last_context_limit(self, model: str) -> int | None:
        """The model's window as of the latest turn call, in any session, that knew it."""
        with self.lock:
            r = self.db.execute("SELECT json_extract(data, '$.context_limit') FROM usage WHERE model=? AND kind='turn' AND "
                                "json_extract(data, '$.context_limit') IS NOT NULL ORDER BY started DESC, rowid DESC "
                                "LIMIT 1", (model,)).fetchone()
        return r[0] if r else None

    def usage_rows(self, since: str | None = None, until: str | None = None,
                   session: str | None = None) -> list[dict]:
        q, args = "SELECT data FROM usage WHERE 1=1", []
        if since:
            q += " AND started >= ?"
            args.append(since)
        if until:
            q += " AND started < ?"
            args.append(until)
        if session:
            q += " AND session = ?"
            args.append(session)
        with self.lock:
            return [json.loads(r[0]) for r in self.db.execute(q + " ORDER BY started", args)]

    # ---- blobs (tool outputs > 64 KB, uploaded images, view_image) -------------------------
    def put_blob(self, data: bytes, mime: str = "text/plain") -> dict:
        """Content-addressed; the same bytes stored as a different mime get their own id, so a sniffed image
        type can never be shadowed by an earlier text/plain row (or the reverse)."""
        sha = hashlib.sha256(data).hexdigest()
        bid = "blob_" + (sha[:32] if mime == "text/plain" else hashlib.sha256(f"{mime}\0{sha}".encode()).hexdigest()[:32])
        path = os.path.join(self.dir, "blobs", bid)
        if not os.path.exists(path):
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO blobs VALUES(?,?,?,?)", (bid, sha, len(data), mime))
        return {"blob_id": bid, "sha256": sha, "size": len(data), "mime": mime}

    def blob_info(self, bid: str) -> dict | None:
        with self.lock:
            row = self.db.execute("SELECT id, sha256, size, mime FROM blobs WHERE id=?", (bid,)).fetchone()
        return dict(zip(("blob_id", "sha256", "size", "mime"), row)) if row and self.blob_path(bid) else None

    def note_upload(self, bid: str, actor: str, name: str) -> None:
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO blob_uploads VALUES(?,?,?,?)", (bid, actor, name, now()))

    def uploaded_by(self, bid: str, actor: str) -> bool:
        with self.lock:
            return bool(self.db.execute("SELECT 1 FROM blob_uploads WHERE blob_id=? AND actor=?",
                                        (bid, actor)).fetchone())

    def read_blob(self, bid: str) -> bytes | None:
        p = self.blob_path(bid)
        if not p:
            return None
        with open(p, "rb") as f:
            return f.read()

    def blob_path(self, bid: str) -> str | None:
        if not re.fullmatch(r"blob_[0-9a-f]{1,64}", bid or ""):
            return None
        p = os.path.join(self.dir, "blobs", bid)
        return p if os.path.exists(p) else None
