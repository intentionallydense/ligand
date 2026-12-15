"""Search across sessions (search.py, GET /api/search): matching, snippets, following updates, backfill, recovery,
visibility, hostile queries, paging, the wiki group."""
import json
import os
import random
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import search as S  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.provider import Stub  # noqa: E402
from ligand.server import serve  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402
from ligand.wiki import Wiki  # noqa: E402


def marked(r):
    """The substrings that spans point at, cut the way a browser would (UTF-16)."""
    u = r["snippet"].encode("utf-16-le")
    return [u[a * 2:b * 2].decode("utf-16-le") for a, b in r["spans"]]


class Text(unittest.TestCase):
    def test_fold_keeps_length(self):
        s = "İstanbul ß ẞ ΣΑΣ ς Ünï x\ty\n\0 😀 " + "".join(map(chr, range(0x250)))
        self.assertEqual(len(S.fold(s)), len(s))
        self.assertEqual(S.fold("ΣΑΣ"), S.fold("σας"))

    def test_parse(self):
        for q, want in {'Foo bar': ["foo", "bar"], '"Foo bar" baz': ["foo bar", "baz"], 'print("hi there")': ['print("hi', 'there")'],
                        '"open phra': ["open phra"], '“smart quotes” x': ["smart quotes", "x"], 'foo foobar': ["foobar"],
                        '"" " ': [], "": [], "é": ["é"], '"a\nb"': ["a b"]}.items():
            self.assertEqual(S.parse(q), want, q)

    def test_snippet(self):
        text = "😀" * 300 + " Needle " + "x" * 500 + " needle"
        s, spans = S.snippet(text, ["needle"])
        self.assertEqual(marked({"snippet": s, "spans": spans}), ["Needle"])
        self.assertTrue(s.startswith("…") and s.endswith("…") and len(s) < 260)
        s, spans = S.snippet("a foo " + "." * 900 + " foo bar", ["foo", "bar"])   # the place with both words
        self.assertEqual(marked({"snippet": s, "spans": spans}), ["foo", "bar"])
        self.assertEqual(S.snippet("abcde", ["abc", "bcd"])[1], [[0, 4]])


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.store = Store(self.tmp)
        self.addCleanup(lambda: self.store.close())

    def session(self, title="t", participants=(), agent="ptc_x", handle=None):
        t, self.n = now(), getattr(self, "n", 0) + 1   # a fixed handle: a random one can contain what a test looks for
        return self.store.create_session({"id": new_id("ses"), "handle": handle or f"handle-{self.n}", "title": title, "participants": list(participants), "agent": agent,
                                          "state": "idle", "created": t, "updated": t,
                                          "placement": {"kind": "tin", "path": "/"}}, "ptc_x")["id"]

    def msg(self, sid, text, role="user", **kw):
        return self.store.add_item(sid, "trn_1", "ptc_x", "message", {"role": role, "text": text, **kw})["id"]

    def item(self, sid, type_, **body):
        return self.store.add_item(sid, "trn_1", "ptc_x", type_, body)["id"]

    def index(self, **kw):
        ix = S.Index(self.store, **kw)
        self.addCleanup(ix._close)
        return ix

    def find(self, ix, q, **kw):
        return ix.search(S.parse(q), {s["id"]: s for s in self.store.sessions()}, **kw)

    def ids(self, ix, q, **kw):
        return [r["item_id"] for r in self.find(ix, q, **kw)["results"]]


class IndexTests(Base):
    def test_matching_with_and_without_fts(self):
        sid = self.session("Plan the Trip")
        a = self.msg(sid, "see `server/ligand/loop.py` and foo_bar( x )\nnext line")
        b = self.msg(sid, "Grüße aus KÖLN 東京 100% \"quoted\"", "assistant")
        c = self.item(sid, "tool_call", call_id="c1", tool="bash", args={"command": "echo \"a\\b\"\nls *.py", "deep": [{"n": 41712}]})
        d = self.item(sid, "tool_result", call_id="c1", ok=True, text="out* put AND (NOT near)")
        self.item(sid, "thinking", text="secret loop.py thought")
        self.item(sid, "recall", text="I remember loop.py", level=1)
        self.item(sid, "notice", kind="info", text="loop.py notice")
        for ix in (self.index(), self.index(fts=False)):
            for q, want in {"LOOP.PY": [a], "server/ligand/loop.py": [a], "foo_bar(": [a], "x line": [a], '"x ) next"': [a],
                            '"line next"': [], "köln": [b], "東京": [b], "東": [b], "GRÜSSE": [], "100%": [b], '"quoted"': [b, ],
                            'echo "a\\b"': [c], "*.py": [c], "41712": [c], "command": [], "out*": [d], "and (not": [d],
                            "x": [a], "zz": [], "nowhere": [], "loop.py nowhere": [], "trip": []}.items():
                self.assertEqual(self.ids(ix, q), want, (ix.fts, q))
            for r in self.find(ix, "a")["results"]:
                self.assertTrue(all(m.lower() == "a" for m in marked(r)) and r["spans"], r)
            r = self.find(ix, "out*")["results"][0]
            self.assertEqual((r["type"], r["role"], r["tool"], r["turn"], r["seq"]), ("tool_result", "tool", "bash", "trn_1", 4))
            self.assertEqual(self.ids(ix, "a", role="assistant"), [b])
            ix._close()

    def test_updates_after_indexing(self):
        sid, ix = self.session("old name"), self.index()
        m = self.msg(sid, "stream", "assistant")
        q = self.msg(sid, "queued words", queued=True)
        self.assertEqual(self.ids(ix, "stream"), [m])
        self.store.update_item(sid, m, append=("text", "ing zebra"))
        self.assertEqual(self.ids(ix, "streaming zebra"), [m])
        self.store.update_item(sid, m, patch={"text": "replaced"})
        self.assertEqual((self.ids(ix, "zebra"), self.ids(ix, "replaced")), ([], [m]))
        self.assertEqual(self.ids(ix, "queued"), [q])
        self.store.update_item(sid, q, patch={"cancelled": True, "queued": False})
        self.assertEqual(self.ids(ix, "queued"), [])
        ix.db.execute("INSERT INTO fts(fts, rank) VALUES('integrity-check', 1)")   # raises if fts and body disagree

    def test_deltas_are_batched_and_status_changes_cost_nothing(self):
        sid, ix = self.session(), self.index()
        m = self.msg(sid, "", "assistant")
        c = self.item(sid, "tool_call", call_id="c", tool="bash", args={"command": "sleep"}, status="pending")
        for i in range(300):
            self.store.update_item(sid, m, append=("text", f"w{i} "))
        ix._open()
        writes = []
        ix.db.set_trace_callback(lambda q: writes.append(q) if q.startswith(("INSERT INTO body", "UPDATE body")) else None)
        self.assertFalse(ix.step())
        self.assertEqual(len(writes), 2)   # the message once, the call
        self.store.update_item(sid, c, patch={"status": "done"})
        self.store.update_memory(sid, {"elide_to": 3})
        ix.step()
        self.assertEqual(len(writes), 2)

    def test_backfill_partial_resume_and_lock(self):
        sid = self.session()
        ids = [self.msg(sid, f"word number{i}") for i in range(60)]
        with mock.patch.multiple(S, BATCH_EVENTS=10, CATCH_UP=-1):
            ix = self.index()
            r = self.find(ix, "word", one_session=True)
            self.assertTrue(r["partial"])
            self.assertTrue(0 < len(r["results"]) < 60)
            done = ix.db.execute("SELECT count(*) FROM docs").fetchone()[0]
            ix._close()   # stopped midway
            ix = self.index()
            ix.step()
            self.assertGreater(ix.db.execute("SELECT count(*) FROM docs").fetchone()[0], done)   # went on, not back to 0
        r = self.find(ix, "word", one_session=True, limit=100)
        self.assertFalse(r["partial"])
        self.assertEqual([x["item_id"] for x in r["results"]], ids[::-1])
        with mock.patch.object(S, "BATCH_CHARS", 1):   # the text limit ends a step too
            ix._close()
            ix._delete()
            self.assertTrue(ix.step())
            self.assertEqual(ix.db.execute("SELECT count(*) FROM docs").fetchone()[0], 1)

    def test_failed_step_changes_nothing(self):
        sid, ix = self.session(), self.index()
        self.msg(sid, "first")
        ix.step()
        before = ix.db.execute("SELECT * FROM cursor").fetchall()
        self.msg(sid, "second")
        self.msg(sid, "third")
        real, n = ix._put, []

        def put(*a):
            n.append(1)
            if len(n) == 2:
                raise RuntimeError("killed")
            return real(*a)
        with mock.patch.object(ix, "_put", put), self.assertRaises(RuntimeError):
            ix.step()
        self.assertEqual(ix.db.execute("SELECT count(*) FROM docs").fetchone()[0], 1)
        self.assertEqual(ix.db.execute("SELECT * FROM cursor").fetchall(), before)
        self.assertEqual(len(self.ids(ix, "second")) + len(self.ids(ix, "third")), 2)

    def test_damaged_outdated_or_foreign_index_is_rebuilt(self):
        sid = self.session()
        m = self.msg(sid, "findable")
        ix = self.index()
        self.assertEqual(self.ids(ix, "findable"), [m])

        def garbage():
            with open(ix.path, "wb") as f:
                f.write(b"not a database at all" * 500)

        def sql(q):
            db = sqlite3.connect(ix.path)
            db.executescript(q)
            db.close()
        for damage in (garbage, lambda: sql("PRAGMA user_version=999"), lambda: sql("UPDATE cursor SET hash='other log'"),
                       lambda: sql("UPDATE cursor SET seq=99999")):
            ix._close()
            damage()
            sql("DELETE FROM body") if damage is not garbage else None
            ix = self.index()
            self.assertEqual(self.ids(ix, "findable"), [m])
        ix._close()
        self.assertEqual(self.ids(self.index(fts=False), "findable"), [m])   # an index made with fts, used without

    def test_output_cap(self):
        sid, ix = self.session(), self.index()
        self.item(sid, "tool_result", call_id="c", ok=True, text="HEADWORD" + "x" * 30_000 + "MIDWORD" + "y" * 30_000 + "TAILWORD")
        self.assertEqual([len(self.ids(ix, w)) for w in ("headword", "midword", "tailword")], [1, 0, 1])
        self.assertEqual(marked(self.find(ix, "tailword")["results"][0]), ["TAILWORD"])

    def test_paging_and_per_session(self):
        a, b = self.session("a"), self.session("b")
        old = [self.msg(b, "hit early") for _ in range(2)]
        for _ in range(20):
            self.msg(a, "hit many")
        ix = self.index()
        r = self.find(ix, "hit")
        self.assertEqual([(x["session"], x["more_in_session"]) for x in r["results"]], [(a, 17)] * 3 + [(b, 0)] * 2)
        seen, before = [], None
        while True:
            r = self.find(ix, "hit", limit=2, before=before)
            seen += r["results"]
            if not r["next"]:
                break
            at, n = r["next"].split("~")
            before = (at, int(n))
        self.assertEqual([x["session"] for x in seen], [a] * 3 + [b] * 2)
        self.assertEqual([x["item_id"] for x in seen[3:]], old[::-1])
        one = ix.search(["hit"], {a: self.store.session(a)}, one_session=True, limit=100)
        self.assertEqual((len(one["results"]), {x["more_in_session"] for x in one["results"]}), (20, {0}))

    def test_random_queries_agree_with_python(self):
        rnd = random.Random(5)
        sid, alphabet = self.session("zz"), 'aAbB"(*)- \néÉ東😀:^'
        texts = {}
        for _ in range(150):
            t = "".join(rnd.choice(alphabet) for _ in range(rnd.randrange(1, 40)))
            texts[self.msg(sid, t)] = S.fold(t)
        ix = self.index()
        for _ in range(300):
            q = "".join(rnd.choice(alphabet) for _ in range(rnd.randrange(1, 8)))
            terms = S.parse(q)
            want = {i for i, t in texts.items() if terms and all(x in t for x in terms)}
            got = self.find(ix, q, one_session=True, role="user", limit=1000)["results"]
            self.assertEqual({r["item_id"] for r in got}, want, (q, terms))
            for r in got:
                self.assertTrue(all(any(x in S.fold(m) for x in terms) for m in marked(r)) and r["spans"])


class Http(Base):
    def setUp(self):
        super().setUp()
        _, self.hkey = self.store.add_participant("sylvia", "human", "Sylvia")
        self.mica, self.okey = self.store.add_participant("mica", "agent", "Mica")
        self.weft, _ = self.store.add_participant("weft", "agent", "Weft")
        self.wiki = Wiki(os.path.join(self.tmp, "wiki"), self.store)
        self.runner = Runner(self.store, {"stub": Stub()}, {"stub": "stub"}, None, self.wiki)
        self.httpd = serve(self.store, self.runner, [], "127.0.0.1", 0)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def get(self, key=None, path="/api/search", **q):
        r = urllib.request.Request(f"http://127.0.0.1:{self.httpd.server_port}{path}?{urllib.parse.urlencode(q)}",
                                   headers={"Authorization": f"Bearer {key or self.hkey}"})
        try:
            with urllib.request.urlopen(r, timeout=20) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_visibility(self):
        mine, other = self.session("shared plan", [self.mica["id"]]), self.session("private plan", [self.weft["id"]])
        for _ in range(5):
            self.msg(other, "plan secret")
        self.msg(mine, "plan older")
        m = self.msg(mine, "plan open")
        code, r = self.get(self.okey, q="plan", limit=1)
        self.assertEqual((code, r["results"][0]["item_id"], r["results"][0]["more_in_session"]), (200, m, 0))
        _, r = self.get(self.okey, q="plan", limit=1, before=r["next"])
        self.assertEqual([x["session"] for x in r["results"]], [mine])
        self.assertIsNone(r["next"])   # nothing says that there is more elsewhere
        self.assertEqual(self.get(self.okey, q="secret")[1]["results"], [])
        self.assertEqual(self.get(self.okey, q="secret", session=other)[0], 404)
        self.assertEqual(self.get(self.okey, q="secret", session="ses_none")[0], 404)
        self.assertEqual(len(self.get(q="secret", session=other)[1]["results"]), 5)
        self.assertEqual(len(self.get(q="secret")[1]["results"]), 3)
        self.assertEqual(self.get("lgk_bad", q="plan")[0], 401)

    def test_hostile_input(self):
        sid = self.session()
        self.msg(sid, "plain text")
        for q in ['"', '""', '"""', "'", "*", "NEAR(", "a AND", "OR", "NOT x", "text:plain", "-text", "^plain", "{a b}: c", "(((((",
                  "\0", "pla\0in", "\ud800".encode("utf-8", "surrogatepass"), b"\xff\xfe", "%", "_", "\\", "'; DROP TABLE docs;--", "😀", " ",
                  "".join(chr(0x4e00 + i) + " " for i in range(500)), " ".join(f"a{i:03}" for i in range(200)), "x" * 1000, '"' * 999]:
            code, r = self.get(q=q)
            self.assertEqual((code, r.get("results")), (200, []), q)
        self.assertEqual(self.get()[0], 200)
        self.assertEqual(len(self.get(q="plain")[1]["results"]), 1)
        for bad in ({"q": "x" * 1001}, {"role": "system"}, {"limit": "many"}, {"limit": "-1"}, {"before": "junk"}, {"before": "1~" + "9" * 30},
                    {"since": "yesterday"}, {"until": "'"}):
            code, r = self.get(**{"q": "plain", **bad})
            self.assertEqual(code, 400, (bad, r))
        for ok in ({"limit": 0}, {"limit": 999999}, {"before": "9~1"}, {"since": "2000-01-01", "until": "2999-01-01T00:00:00Z"}):
            self.assertEqual(len(self.get(q="plain", **ok)[1]["results"]), 1, ok)
        self.assertEqual(self.get(q="plain", since="2999-01-01")[1]["results"], [])
        self.assertEqual(self.get(q="plain", until="2000-01-01")[1]["results"], [])

    def test_titles_group(self):
        a = self.session("Plan the Trip", [self.mica["id"]], handle="amber-finch")
        b = self.session("trip costs", [self.weft["id"]])
        self.msg(b, "trip trip")
        time.sleep(0.005)
        self.store.update_session(a, {"archived": {"by": "ptc_x", "at": now()}})   # the older one, used last
        _, r = self.get(q="TRIP")
        self.assertEqual([(t["session"], marked(t)) for t in r["titles"]], [(a, ["Trip"]), (b, ["trip"])])
        s = self.store.session(a)
        t = r["titles"][0]
        self.assertEqual((t["snippet"], t["at"], t["archived"], t["handle"], t["state"]),
                         ("Plan the Trip", s["updated"], s["archived"], "amber-finch", "idle"))
        self.assertIsNone(r["titles"][1]["archived"])
        self.assertEqual([(x["type"], x["more_in_session"], x["archived"]) for x in r["results"]], [("message", 0, None)])
        self.msg(a, "packing")
        self.assertEqual(self.get(q="packing")[1]["results"][0]["archived"], s["archived"])
        self.assertEqual([t["session"] for t in self.get(self.okey, q="trip")[1]["titles"]], [a])   # only visible ones
        for q, want in {"amber": "amber-finch", "finch plan": "Plan the Trip", '"trip amber"': None, "": None}.items():
            self.assertEqual([t["snippet"] for t in self.get(q=q)[1]["titles"]], [want] if want else [], q)
        self.store.update_session(a, {"title": "Renamed"})
        self.assertEqual([t["session"] for t in self.get(q="trip")[1]["titles"]], [b])
        self.assertEqual(self.get(q="trip", since="2999-01-01")[1]["titles"], [])
        self.assertEqual(self.get(q="trip", until="2000-01-01")[1]["titles"], [])
        for kw in ({"role": "user"}, {"session": b}, {"before": "9~1"}):
            self.assertNotIn("titles", self.get(q="trip", **kw)[1])
        for i in range(12):
            self.session(f"many {i}")
        self.assertEqual(len(self.get(q="many")[1]["titles"]), 10)

    def test_wiki_group(self):
        syl = self.store.participant("sylvia")
        self.wiki.create(syl, "Move_Checklist", "😀 Pack the kettle.\nThen the lamp.", title="Moving house", frontmatter={"summary": "boxes"})
        self.wiki.talk(syl, "Move_Checklist", "which kettle?", "Q")
        for i in range(12):
            self.wiki.create(syl, f"Filler_{i}", "common words")
        sid = self.session(participants=[self.mica["id"]])
        self.msg(sid, "kettle")
        _, r = self.get(self.okey, q="KETTLE")   # agents can read the wiki, as through /api/wiki
        self.assertEqual(len(r["results"]), 1)
        self.assertEqual({(w["namespace"], w["slug"]) for w in r["wiki"]}, {("main", "Move_Checklist"), ("talk", "Move_Checklist")})
        self.assertEqual({len(marked(w)) and marked(w)[0] for w in r["wiki"]}, {"kettle"})
        page = next(w for w in r["wiki"] if w["namespace"] == "main")
        self.assertEqual(set(page), {"namespace", "slug", "title", "updated_at", "snippet", "spans"})
        _, p = self.get(path="/api/wiki/pages/Move_Checklist")
        self.assertEqual((page["title"], page["updated_at"]), (p["title"], p["updated_at"]))
        for q, n in {'"the kettle" house': 1, "move_checklist": 2, "boxes": 1, "common": 10, "nowhere": 0, "": 0, '"kettle house"': 0}.items():
            self.assertEqual(len(self.get(q=q)[1]["wiki"]), n, q)
        self.assertEqual(marked(self.get(q="boxes")[1]["wiki"][0]), ["boxes"])
        self.assertEqual(self.get(q="kettle", since="2999-01-01")[1]["wiki"], [])
        self.assertEqual(self.get(q="kettle", until="2000-01-01")[1]["wiki"], [])
        for kw in ({"role": "user"}, {"session": sid}, {"before": "9~1"}):
            self.assertNotIn("wiki", self.get(q="kettle", **kw)[1])
        with open(os.path.join(self.tmp, "wiki", "main", "Bad.md"), "wb") as f:
            f.write(b"\xff kettle")
        self.assertEqual(len(self.get(q="kettle")[1]["wiki"]), 2)
        with mock.patch.object(self.wiki, "_git", side_effect=OSError("no git")):
            code, r = self.get(q="kettle")
        self.assertEqual((code, len(r["results"]), r["wiki"], r["wiki_error"]), (200, 1, [], True))

    def test_background_thread_indexes_and_stops(self):
        self.msg(self.session(), "hello")
        db = os.path.join(self.tmp, "search.db")
        deadline = time.time() + 10
        n = 0
        while n < 1 and time.time() < deadline:
            time.sleep(0.1)
            try:
                c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                n = c.execute("SELECT count(*) FROM docs").fetchone()[0]
                c.close()
            except sqlite3.Error:
                pass
        self.assertEqual(n, 1)
        self.assertEqual(self.store.close(), [])   # the thread ended
        self.store = Store(self.tmp)   # for the cleanup


if __name__ == "__main__":
    unittest.main()
