"""Search across all sessions, for the UI (docs/wire.md, Search).

The index is a separate file, <data dir>/search.db, derived entirely from ligand.db: deleting it only costs a rebuild.
It follows the event log: each step reads the events after its cursor, re-reads the items they name as they are now, and commits the new text together with the new cursor. So backfilling an existing database, resuming after a
stop or crash, and following live updates are one mechanism, and nothing in store.py's write path knows about it. It
reads ligand.db over its own read-only connection and never takes the store's lock.

Text is folded one character to one character (so offsets in the folded text are offsets in the original) and stored in
`body`; `fts` is a trigram index over it without positions (detail=none, about 1/7 the size of one with positions), used
to find candidates that instr() then confirms. Without FTS5/trigram, and for words under 3 characters, instr() scans
every body: same answers, slower.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
from datetime import datetime, timezone
from urllib.parse import quote

from .wiki import NAMESPACES, split_doc, title_of

VERSION = 2                    # bump when the schema, fold() or doc_text() changes: the index is rebuilt
OUTPUT_HEAD, OUTPUT_TAIL = 24_000, 8_000   # chars of a tool output that are searchable
TEXT_HEAD, TEXT_TAIL = 150_000, 50_000     # the same for messages and tool arguments
BATCH_EVENTS, BATCH_CHARS = 1000, 500_000  # one step: how long a search may have to wait for the indexer
DEBOUNCE = 3.0                 # s between background steps while text streams (a search catches up by itself)
CATCH_UP = 0.4                 # s a search spends on bringing the index up to date before it answers partial: true
TIME_LIMIT = 10.0              # s for one query
PER_SESSION = 3                # hits listed per session when searching across sessions
Q_MAX = 1000
SNIPPET, LEAD = 240, 60        # chars; LEAD = how many of them come before the match
GROUP_MAX = 10                 # titles, and wiki pages
ROLES = ("user", "assistant", "tool")

SCHEMA = """
CREATE TABLE cursor (seq INTEGER NOT NULL, hash TEXT NOT NULL);
INSERT INTO cursor VALUES (0, '');
CREATE TABLE docs (id INTEGER PRIMARY KEY, key TEXT UNIQUE NOT NULL, session TEXT NOT NULL, role TEXT NOT NULL, at TEXT NOT NULL);
CREATE INDEX docs_session ON docs(session);
CREATE TABLE body (id INTEGER PRIMARY KEY, text TEXT NOT NULL);
"""
FTS = ("CREATE VIRTUAL TABLE fts USING fts5(text, content='body', content_rowid='id', detail=none, "
       "tokenize='trigram case_sensitive 1')")


class Unavailable(Exception):
    """The index can't answer now (shutting down, disk trouble, a query over TIME_LIMIT)."""


# ---- text and queries ------------------------------------------------------------------------
class _Fold(dict):
    def __missing__(self, o):
        c = chr(o)
        if c.isspace():
            r = " "
        elif o == 0 or 0xD800 <= o < 0xE000:
            r = "�"   # SQLite can't hold these in text
        else:
            r = next((f for f in (c.casefold(), c.lower()) if len(f) == 1), c)
        self[o] = r
        return r


_FOLD = _Fold()


def fold(s: str) -> str:
    """Case-folded, every kind of whitespace a space; always the same length as s."""
    return s.translate(_FOLD)


def parse(q: str) -> list[str]:
    """Folded terms that must all occur. A quote opens a phrase only at the start of a word and closes it only at
    the end of one, so code like print("x") is a plain word; an unclosed phrase runs to the end."""
    q = fold(unicodedata.normalize("NFC", q)).strip()
    terms = [m[1] if m[1] is not None else m[2]
             for m in re.finditer(r'["“”](.*?)(?:["“”](?= |$)|$)|([^ ]+)', q)]
    terms = list(dict.fromkeys(t for t in terms if t.strip()))
    return [t for t in terms if not any(t != o and t in o for o in terms)]


def _strings(v):
    if isinstance(v, dict):
        for x in v.values():
            yield from _strings(x)
    elif isinstance(v, list):
        for x in v:
            yield from _strings(x)
    elif v is not None:
        yield v if isinstance(v, str) else json.dumps(v)


def doc_text(it: dict) -> tuple[str | None, str] | None:
    """(role, searchable text) of an item, or None if it isn't searched."""
    head, tail = TEXT_HEAD, TEXT_TAIL
    if it["type"] == "message" and not it.get("cancelled"):
        role, text = it.get("role"), it.get("text") or ""
    elif it["type"] == "tool_call":   # the argument values as they are, not as JSON (no \n or \" in the way)
        role, text = "tool", "\n".join(_strings([it.get("args"), it.get("hook_args")]))
    elif it["type"] == "tool_result":
        role, text, head, tail = "tool", it.get("text") or "", OUTPUT_HEAD, OUTPUT_TAIL
    else:
        return None
    if len(text) > head + tail:
        text = text[:head] + "\n…\n" + text[-tail:]
    return (role, text) if text else None


def _u16(s: str) -> int:
    return len(s.encode("utf-16-le", "surrogatepass")) // 2


def snippet(text: str, terms: list[str]) -> tuple[str, list[list[int]]]:
    """The stretch of text around the longest term that shows most of the terms, and where they are in it."""
    f, main = fold(text), max(terms, key=len)
    best, score, p = 0, 0, f.find(main)
    for _ in range(50):
        if p < 0 or score == len(terms):
            break
        near = f[max(0, p - LEAD):p + max(len(main), SNIPPET - LEAD)]
        n = sum(t in near for t in terms)
        if n > score:
            best, score = p, n
        p = f.find(main, p + len(main))
    a = max(0, best - LEAD)
    b = max(a + SNIPPET, best + len(main))
    part, fpart = text[a:b], f[a:b]
    marks = []
    for t in terms:
        p = fpart.find(t)
        while p >= 0:
            marks.append([p, p + len(t)])
            p = fpart.find(t, p + len(t))
    merged: list[list[int]] = []
    for s, e in sorted(marks):
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    pre = "…" if a else ""
    return (pre + part + ("…" if b < len(text) else ""),
            [[len(pre) + _u16(part[:s]), len(pre) + _u16(part[:e])] for s, e in merged])


def title_hits(sessions, terms: list[str], since: str | None = None, until: str | None = None) -> list[dict]:
    """Sessions whose title and handle together contain every term, most recently used first."""
    out = []
    for s in sorted(sessions if terms else (), key=lambda s: s["updated"], reverse=True):
        if (since and s["updated"] < since) or (until and s["updated"] >= until):
            continue
        title, handle = s.get("title") or "", s.get("handle") or ""
        ftitle, fhandle = fold(title), fold(handle)
        if all(t in ftitle or t in fhandle for t in terms):
            inside = [t for t in terms if t in ftitle]
            text, spans = snippet(title if inside else handle, inside or terms)
            out.append({"session": s["id"], "handle": s.get("handle"), "title": s.get("title"), "state": s.get("state"),
                        "archived": s.get("archived"), "at": s["updated"], "snippet": text, "spans": spans})
            if len(out) == GROUP_MAX:
                break
    return out


def wiki_hits(wiki, terms: list[str], since: str | None = None, until: str | None = None) -> list[dict]:
    """Wiki pages (both namespaces, as /api/wiki serves them to every participant) whose title, slug, summary and body
    together contain every term; newest edit first. Read from the files: a wiki is small."""
    found = []
    for ns in NAMESPACES if terms else ():
        for slug in wiki._all(ns):
            try:
                fm, body = split_doc(wiki._read(ns, slug))
            except (OSError, ValueError):   # one unreadable file doesn't hide the others
                continue
            title = str(fm.get("title") or title_of(slug))
            head = f"{title}\n{slug}\n{fm.get('summary') or ''}".strip()
            fhead, fbody = fold(head), fold(body)
            if all(t in fbody or t in fhead for t in terms):
                inside = [t for t in terms if t in fbody]
                found.append((ns, slug, title, body if inside else head, inside or terms))
    if not found:
        return []
    edited: dict[str, str] = {}   # path -> time of its last commit, from one walk of the log
    for rec in wiki._git("log", "--format=%x1e%aI", "--name-only", "--no-renames", "--", *NAMESPACES).split("\x1e")[1:]:
        at, *paths = rec.split("\n")
        for p in paths:
            edited.setdefault(p, at)
    out = []
    for ns, slug, title, text, inside in found:
        at = edited.get(f"{ns}/{slug}.md")
        utc = datetime.fromisoformat(at).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") if at else ""
        if (not since or utc >= since) and (not until or utc < until):
            out.append((utc, {"namespace": ns, "slug": slug, "title": title, "updated_at": at}, text, inside))
    out.sort(key=lambda x: x[0], reverse=True)
    return [{**page, **dict(zip(("snippet", "spans"), snippet(text, inside)))} for _, page, text, inside in out[:GROUP_MAX]]


# ---- the index -------------------------------------------------------------------------------
class Index:
    def __init__(self, store, fts: bool | None = None):
        self.store = store
        self.path = os.path.join(store.dir, "search.db")
        self.lock = threading.RLock()   # both connections; never held while taking store.lock
        self.db: sqlite3.Connection | None = None    # search.db
        self.src: sqlite3.Connection | None = None   # ligand.db, read-only
        self.fts = self._has_trigram() if fts is None else fts
        self.closed = False

    @staticmethod
    def _has_trigram() -> bool:
        db = sqlite3.connect(":memory:")
        try:
            db.execute(FTS)
            return True
        except sqlite3.Error:
            return False
        finally:
            db.close()

    def _open(self) -> None:
        """Caller holds self.lock. Opened on first use, so that trouble here can't keep the server from starting."""
        if self.closed or self.store.closing.is_set():
            raise Unavailable("shutting down")
        if self.db:
            return
        for fresh in (False, True):
            try:
                self.src = sqlite3.connect(f"file:{quote(os.path.abspath(self.store.dir))}/ligand.db?mode=ro", uri=True,
                                           check_same_thread=False, isolation_level=None)
                return self._load(fresh)
            except BaseException as e:
                self._close()
                if fresh or type(e) is not sqlite3.DatabaseError:   # that one: not a database / malformed, start over
                    raise

    def _load(self, fresh: bool) -> None:
        if fresh:
            self._delete()
        self.db = self._connect()
        version = VERSION * 2 + self.fts
        if self.db.execute("PRAGMA user_version").fetchone()[0] == version:
            seq, h = self.db.execute("SELECT seq, hash FROM cursor").fetchone()
            if not seq or self.src.execute("SELECT hash FROM events WHERE seq=?", (seq,)).fetchone() == (h,):
                return   # else ligand.db was replaced (e.g. restored from a backup)
        self.db.close()
        self._delete()
        self.db = self._connect()
        self.db.executescript(f"BEGIN;{SCHEMA}{FTS + ';' if self.fts else ''}PRAGMA user_version={version};COMMIT;")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA cache_size=-16000")
        return db

    def _delete(self) -> None:
        for end in ("", "-wal", "-shm", "-journal"):
            try:
                os.unlink(self.path + end)
            except FileNotFoundError:
                pass

    def _close(self) -> None:
        for c in (self.db, self.src):
            if c:
                c.close()
        self.db = self.src = None

    def step(self) -> bool:
        """Index one batch of events. True if there may be more."""
        with self.lock:
            self._open()
            try:
                return self._step()
            except sqlite3.DatabaseError as e:
                if type(e) is sqlite3.DatabaseError:   # malformed: rebuilt from nothing at the next use
                    self._close()
                    self._delete()
                raise

    def _step(self) -> bool:
        cursor = self.db.execute("SELECT seq FROM cursor").fetchone()[0]
        evs = self.src.execute("SELECT seq, hash, session, CASE WHEN type IN ('item.created', "
                               "'item.updated') THEN json_extract(data, '$.id') END FROM events WHERE seq>? ORDER BY seq LIMIT ?",
                               (cursor, BATCH_EVENTS)).fetchall()
        if not evs:
            return False
        seen, chars, more = set(), 0, len(evs) == BATCH_EVENTS
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for seq, h, sid, key in evs:
                if key and key not in seen:   # read as it is now: one read covers all its events so far
                    seen.add(key)
                    chars += self._put(key, sid)
                if chars > BATCH_CHARS:
                    more = True
                    break
            self.db.execute("UPDATE cursor SET seq=?, hash=?", (seq, h))
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        return more

    def _put(self, key: str, sid: str) -> int:
        """Bring one doc up to date; returns the chars looked at."""
        row = self.src.execute("SELECT data FROM items WHERE id=?", (key,)).fetchone()
        x = json.loads(row[0]) if row else None
        doc = doc_text(x) if x else None
        text = fold(doc[1]) if doc else None
        old = self.db.execute("SELECT id, text FROM docs JOIN body USING (id) WHERE key=?", (key,)).fetchone()
        if (old[1] if old else None) == text:   # e.g. only a tool call's status changed
            return len(text or "")
        if old:
            if self.fts:
                self.db.execute("INSERT INTO fts(fts, rowid, text) VALUES('delete', ?, ?)", old)
            if text is None:
                self.db.execute("DELETE FROM body WHERE id=?", (old[0],))
                self.db.execute("DELETE FROM docs WHERE id=?", (old[0],))
                return 0
            did = old[0]
            self.db.execute("UPDATE body SET text=? WHERE id=?", (text, did))
        else:
            did = self.db.execute("INSERT INTO docs(key, session, role, at) VALUES(?,?,?,?)",
                                  (key, sid, doc[0], x["at"])).lastrowid
            self.db.execute("INSERT INTO body VALUES(?,?)", (did, text))
        if self.fts:
            self.db.execute("INSERT INTO fts(rowid, text) VALUES(?,?)", (did, text))
        return len(text)

    def run(self) -> None:
        """The background thread (store.spawn): backfill, then follow the log until the store closes."""
        closing = self.store.closing
        try:
            while not closing.is_set():
                try:
                    seq = self.store.last_seq
                    if self.step():
                        closing.wait(0.005)   # let a waiting search have the lock
                    elif self.store.wait_for(seq, 60):
                        closing.wait(DEBOUNCE)
                except Unavailable:
                    return
                except Exception as e:  # noqa: BLE001 - e.g. disk full: searches say partial meanwhile
                    print(f"search index: {type(e).__name__}: {e}; trying again in 30 s", flush=True)
                    closing.wait(30)
        finally:
            with self.lock:
                self.closed = True
                self._close()

    def _catch_up(self) -> bool:
        end = time.monotonic() + CATCH_UP
        try:
            while self.step():
                if time.monotonic() > end:
                    return False
            return True
        except sqlite3.Error:
            return False

    def search(self, terms: list[str], sessions: dict[str, dict], role: str | None = None, one_session: bool = False,
               since: str | None = None, until: str | None = None, before: tuple[str, int] | None = None,
               limit: int = 30) -> dict:
        """Hits in `sessions` (id -> session: exactly those the caller may see), newest first."""
        if not terms or not sessions:
            return {"results": [], "next": None, "partial": False}
        with self.lock:
            try:
                whole = self._catch_up()
                self._open()
                end = time.monotonic() + TIME_LIMIT
                self.db.set_progress_handler(lambda: time.monotonic() > end, 10_000)
                try:
                    rows = self._query(terms, list(sessions), role, one_session, since, until, before, limit + 1)
                finally:
                    self.db.set_progress_handler(None, 0)
                results = [r for r in (self._result(row, terms, sessions) for row in rows[:limit]) if r]
            except sqlite3.Error as e:
                if "interrupted" in str(e):
                    raise Unavailable("the search took too long; try a longer or rarer word") from e
                raise Unavailable(f"search index: {e}") from e
        last = rows[limit - 1] if len(rows) > limit else None
        return {"results": results, "next": f"{last[3]}~{last[0]}" if last else None, "partial": not whole}

    def _query(self, terms, sids, role, one_session, since, until, before, n) -> list[tuple]:
        where, args = ["d.session IN (SELECT value FROM json_each(?))"], [json.dumps(sids)]
        tris = list(dict.fromkeys(t[i:i + 3] for t in terms if len(t) > 2
                                  for i in [*range(0, len(t) - 2, 3), len(t) - 3]))[:32] if self.fts else []
        if tris:   # quoted strings only: nothing in them is FTS syntax
            where.append("d.id IN (SELECT rowid FROM fts WHERE fts MATCH ?)")
            args.append(" AND ".join('"' + t.replace('"', '""') + '"' for t in tris))
        rest = sorted((t for t in terms if t not in tris), key=len, reverse=True)
        for cond, v in [("d.role=?", role), ("d.at>=?", since), ("d.at<?", until),
                        *(("instr(b.text, ?)", t) for t in rest)]:
            if v is not None:
                where.append(cond)
                args.append(v)
        sql = (f"SELECT d.id, d.session, d.at FROM docs d {'JOIN body b ON b.id=d.id' if rest else ''} "
               f"WHERE {' AND '.join(where)}")
        if one_session:
            if before:
                sql += " AND (d.at, d.id)<(?, ?)"
                args += before
            hits = self.db.execute(sql + " ORDER BY d.at DESC, d.id DESC LIMIT ?", (*args, n)).fetchall()
            total: dict[str, int] = {}
        else:   # each session's newest few, and how many it has (faster than window functions)
            hits, total = [], {}
            for did, sid, at in self.db.execute(sql + " ORDER BY d.at DESC, d.id DESC", args):
                total[sid] = total.get(sid, 0) + 1
                if total[sid] <= PER_SESSION and len(hits) < n and (not before or (at, did) < before):
                    hits.append((did, sid, at))
        return [(did, self.db.execute("SELECT key FROM docs WHERE id=?", (did,)).fetchone()[0], sid, at,
                 max(total.get(sid, 0) - PER_SESSION, 0)) for did, sid, at in hits]

    def _result(self, row, terms, sessions) -> dict | None:
        _, key, sid, at, more = row
        s = sessions[sid]
        r = self.src.execute("SELECT data FROM items WHERE id=?", (key,)).fetchone()
        it = json.loads(r[0]) if r else {}
        doc, tool = doc_text(it) if it else None, it.get("tool")
        if doc and it["type"] == "tool_result":   # its call is the nearest one before it with that id
            r = self.src.execute("SELECT json_extract(data, '$.tool') FROM items WHERE session=? AND seq<? AND "
                                 "json_extract(data, '$.type')='tool_call' AND json_extract(data, '$.call_id')=? "
                                 "ORDER BY seq DESC LIMIT 1", (sid, it["seq"], it.get("call_id"))).fetchone()
            tool = r[0] if r else None
        if not doc:   # cancelled since the index was brought up to date
            return None
        text, spans = snippet(doc[1], terms)
        return {"session": sid, "handle": s.get("handle"), "title": s.get("title"), "state": s.get("state"),
                "archived": s.get("archived"), "item_id": key, "seq": it["seq"], "turn": it.get("turn"), "type": it["type"],
                "role": doc[0], "tool": tool, "at": at, "snippet": text, "spans": spans, "more_in_session": more}
