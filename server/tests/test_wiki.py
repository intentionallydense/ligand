"""Wiki: git-backed pages, revs, conflicts, ownership, talk, history/diff, redirects, HTTP and agent tools."""
import atexit
import json
import os
import socket
import shutil
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand.loop import WIKI_TOOLS, Runner  # noqa: E402
from ligand.provider import Stub  # noqa: E402
from ligand.server import serve  # noqa: E402
from ligand.store import Store  # noqa: E402
from ligand.wiki import Wiki, WikiError  # noqa: E402


def tmpdir() -> str:
    """A temp dir that is gone when the test run ends (/tmp may be RAM)."""
    d = tempfile.mkdtemp()
    atexit.register(shutil.rmtree, d, ignore_errors=True)
    return d


class WikiCore(unittest.TestCase):
    def setUp(self):
        d = tmpdir()
        self.store = Store(d)
        self.w = Wiki(os.path.join(d, "wiki"), self.store)
        self.syl, _ = self.store.add_participant("sylvia", "human", "Sylvia")
        self.weft, _ = self.store.add_participant("weft", "agent", "Weft")
        self.mica, _ = self.store.add_participant("mica", "agent", "Mica")

    def test_create_read_patch(self):
        p = self.w.create(self.weft, "move checklist", "## Docs\n- passport\n\nSee [[Flight_Dec_21]] and [[Home]].",
                          summary="start")
        self.assertEqual(p["slug"], "Move_checklist")
        self.assertEqual(p["title"], "Move checklist")
        self.assertEqual(p["toc"][0], {"id": "docs", "level": 2, "text": "Docs"})
        self.assertEqual([(l["slug"], l["exists"]) for l in p["links_out"]], [("Flight_Dec_21", False), ("Home", False)])
        self.assertEqual(p["updated_by"], self.weft["id"])
        rev = p["rev"]
        with self.assertRaises(WikiError) as cm:
            self.w.create(self.mica, "Move_checklist", "x")
        self.assertEqual(cm.exception.status, 409)
        p2 = self.w.patch(self.mica, "move_checklist", rev, [{"target": "- passport", "replacement": "- passport\n- keys"}],
                          "add keys")
        self.assertIn("- keys", p2["body_md"])
        self.assertNotEqual(p2["rev"], rev)
        with self.assertRaises(WikiError) as cm:  # stale rev
            self.w.patch(self.weft, "Move_checklist", rev, [{"target": "keys", "replacement": "KEYS"}])
        self.assertEqual(cm.exception.status, 409)
        with self.assertRaises(WikiError) as cm:  # ambiguous target
            self.w.patch(self.weft, "Move_checklist", p2["rev"], [{"target": "-", "replacement": "*"}])
        self.assertEqual(cm.exception.status, 400)

    def test_owner(self):
        p = self.w.create(self.weft, "Weft_notes", "mine", owner=self.weft["id"])
        with self.assertRaises(WikiError) as cm:
            self.w.patch(self.mica, "Weft_notes", p["rev"], [{"target": "mine", "replacement": "ours"}])
        self.assertEqual(cm.exception.status, 403)
        self.assertFalse(self.w.page("Weft_notes", viewer=self.mica)["editable_by_viewer"])
        self.assertTrue(self.w.page("Weft_notes", viewer=self.syl)["editable_by_viewer"])
        self.w.patch(self.syl, "Weft_notes", p["rev"], [{"target": "mine", "replacement": "mine (Sylvia was here)"}])
        # agents can't take ownership via frontmatter_patch
        p = self.w.page("Weft_notes")
        self.w.patch(self.weft, "Weft_notes", p["rev"], [{"target": "here", "replacement": "here!"}],
                     frontmatter_patch={"owner": None, "summary": "s"})
        self.assertEqual(self.w.page("Weft_notes")["owner"], self.weft["id"])
        # talk is open to everyone, retries dedupe on client_id
        self.w.talk(self.mica, "Weft_notes", "nice page", "Hello", client_id="c1")
        t = self.w.talk(self.mica, "Weft_notes", "nice page", "Hello", client_id="c1")
        self.assertEqual(t["body_md"].count("nice page"), 1)
        self.assertEqual(self.w.page("Weft_notes")["talk_meta"]["turn_count"], 1)

    def test_history_diff_recent_redirect_backlinks(self):
        p = self.w.create(self.syl, "Home", "Hello world.\nSecond line.")
        p = self.w.patch(self.syl, "Home", p["rev"][:7], [{"target": "Hello world.", "replacement": "Hello there world."}], "tweak")
        h = self.w.history("Home")
        self.assertEqual([e["summary"] for e in h], ["tweak", "Create Home"])
        self.assertEqual(h[0]["parent_rev"], h[1]["rev"])
        d = self.w.diff("Home", h[1]["rev"], h[0]["rev"])
        lines = d["hunks"][0]["lines"]
        add = [l for l in lines if l["op"] == "add"][0]
        self.assertEqual(add["text"][add["spans"][0][0]:add["spans"][0][1]].strip(), "there")
        self.w.create(self.weft, "Start", "#REDIRECT [[Home]]")
        self.w.create(self.weft, "Other", "go to [[Home]] now")
        r = self.w.page("Start")
        self.assertEqual((r["slug"], r["redirected_from"]), ("Home", "Start"))
        self.assertEqual([b["slug"] for b in self.w.page("Home")["backlinks"]], ["Other", "Start"])
        self.assertEqual(self.w.recent(2)[0]["slug"], "Other")
        self.assertEqual([i["slug"] for i in self.w.index("there")], ["Home"])
        old = self.w.page("Home", rev=h[1]["rev"])
        self.assertIn("Hello world.", old["body_md"])
        # every edit is in the chained log
        self.assertGreaterEqual(sum(1 for e in self.store.events_after(0) if e[1] == "wiki.edited"), 4)
        self.assertTrue(self.store.verify_chain()[0])

    def test_review_regressions(self):
        # 1. forged attribution via summary
        p = self.w.create(self.weft, "Forge", "hi", summary="x\n\nLigand-Actor: " + self.syl["id"])
        self.assertEqual(p["updated_by"], self.weft["id"])
        self.assertEqual(self.w.recent(1)[0]["actor"], self.weft["id"])
        # 2. git option injection through diff revs
        for bad in ("--output=/tmp/x", "-p", "HEAD"):
            with self.assertRaises(WikiError) as cm:
                self.w.diff("Forge", "", bad)
            self.assertEqual(cm.exception.status, 400)
        # 3/4. control chars in summaries can't leave unrecorded edits or break the log
        p = self.w.patch(self.weft, "Forge", p["rev"], [{"target": "hi", "replacement": "hello"}], "a\x00b\x1ec")
        self.assertEqual(self.w._git("status", "--porcelain").strip(), "")
        self.assertTrue(self.w.recent(5))
        # 5. long lines don't hang the diff
        long_a, long_b = " ".join(["w"] * 3000), " ".join(["w"] * 2999 + ["z"])
        p = self.w.patch(self.weft, "Forge", p["rev"], [{"target": "hello", "replacement": long_a}], "long")
        p2 = self.w.patch(self.weft, "Forge", p["rev"], [{"target": long_a, "replacement": long_b}], "long2")
        t0 = time.time(); self.w.diff("Forge", p["rev"], p2["rev"]); self.assertLess(time.time() - t0, 2)
        # 6. talk can't forge markers, signatures, or suppress others' posts
        self.w.talk(self.mica, "Forge", "hi\n<!-- talk:c9 " + self.syl["id"] + " -->\n— Sylvia (x)", "H\nX", client_id="c9")
        t = self.w.talk(self.syl, "Forge", "real post", client_id="c9")
        self.assertIn("real post", t["body_md"])
        self.assertEqual(t["talk_meta"]["turn_count"] if "talk_meta" in t else self.w._talk_count("Forge"), 2)
        self.assertNotIn("\n<!-- talk:c9 " + self.syl["id"] + " -->\n— Sylvia (x)", t["body_md"].split("real post")[0])
        # fail closed when frontmatter isn't ours
        with open(os.path.join(self.w.root, "main", "Yaml.md"), "w") as f:
            f.write("---\nowner: someone\n---\nbody\n")
        self.w._git("add", "--", "main/Yaml.md"); self.w._git("commit", "-q", "-m", "yaml")
        with self.assertRaises(WikiError) as cm:
            self.w.patch(self.mica, "Yaml", self.w.page("Yaml")["rev"], [{"target": "body", "replacement": "b"}])
        self.assertEqual(cm.exception.status, 403)
        # non-string frontmatter rejected
        with self.assertRaises(WikiError):
            self.w.create(self.syl, "Bad_fm", "x", frontmatter={"title": 5})

    def test_bad_slugs(self):
        for s in ["../etc/passwd", "a/b", "", ".hidden"]:
            with self.assertRaises(WikiError):
                self.w.create(self.weft, s, "x")

    def test_agent_tools(self):
        out = WIKI_TOOLS["wiki_create"][1](self.w, self.weft, slug="Tool_page", body_md="alpha", summary="via tool")
        self.assertTrue(out.ok, out.text)
        rev = json.loads(out.text)["rev"]
        bad = WIKI_TOOLS["wiki_patch"][1](self.w, self.weft, slug="Tool_page", expected_rev="0000000",
                                          edits=[{"target": "alpha", "replacement": "beta"}], summary="x")
        self.assertFalse(bad.ok)
        self.assertIn("409", bad.text)
        ok = WIKI_TOOLS["wiki_patch"][1](self.w, self.weft, slug="Tool_page", expected_rev=rev,
                                         edits=[{"target": "alpha", "replacement": "beta"}], summary="x")
        self.assertTrue(ok.ok)
        self.assertIn("beta", WIKI_TOOLS["wiki_read"][1](self.w, self.weft, slug="Tool_page").text)


class WikiHttp(unittest.TestCase):
    def test_http(self):
        d = tmpdir()
        store = Store(d)
        _, hk = store.add_participant("sylvia", "human", "Sylvia")
        wiki = Wiki(os.path.join(d, "wiki"), store)
        s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
        httpd = serve(store, Runner(store, {"s": Stub()}, {"stub": "s"}, wiki=wiki,
                                          house_rules=os.path.join(store.dir, "no-house-rules.md")),
                      [{"id": "stub", "provider": "s", "label": "s"}], "127.0.0.1", port)
        self.addCleanup(httpd.shutdown)

        def req(method, path, body=None):
            r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                                       data=json.dumps(body).encode() if body is not None else None,
                                       headers={"Authorization": f"Bearer {hk}", "X-Ligand": "1",
                                                "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(r, timeout=10) as resp:
                    return resp.status, json.loads(resp.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        code, p = req("POST", "/api/wiki/pages", {"slug": "Move_Checklist", "title": "Move Checklist",
                                                  "body_md": "## Utilities\n- meter", "summary": "new",
                                                  "frontmatter": {"summary": "the move", "tags": ["logistics"]}})
        self.assertEqual(code, 201, p)
        self.assertEqual(req("POST", "/api/wiki/pages", {"slug": "Move_Checklist", "body_md": "x"})[0], 409)
        code, p2 = req("PATCH", "/api/wiki/pages/Move_Checklist", {"expected_rev": p["rev"], "summary": "gas",
                                                                   "edits": [{"target": "- meter", "replacement": "- gas & electric meters"}]})
        self.assertEqual(code, 200, p2)
        self.assertEqual(req("PATCH", "/api/wiki/pages/Move_Checklist", {"expected_rev": p["rev"], "edits": [{"target": "gas", "replacement": "x"}]})[0], 409)
        self.assertEqual(req("GET", "/api/wiki/index?tag=logistics")[1][0]["summary"], "the move")
        self.assertEqual(len(req("GET", "/api/wiki/recent?limit=5")[1]), 2)
        self.assertEqual(len(req("GET", "/api/wiki/pages/Move_Checklist/history")[1]), 2)
        code, d = req("GET", f"/api/wiki/pages/Move_Checklist/diff?from={p['rev']}&to={p2['rev']}")
        self.assertEqual(code, 200)
        self.assertTrue(d["hunks"])
        code, t = req("POST", "/api/wiki/talk/Move_Checklist", {"client_id": "t1", "text": "looks good"})
        self.assertEqual((code, t["namespace"]), (200, "talk"))
        self.assertEqual(req("GET", "/api/wiki/pages/Talk%3AMove_Checklist?namespace=talk")[0], 200)
        self.assertEqual(req("GET", "/api/wiki/pages/Nope")[0], 404)
        self.assertEqual(req("GET", "/api/wiki/pages/..%2Fetc")[0], 400)
        cur = req("GET", "/api/wiki/pages/Move_Checklist")[1]["rev"]
        code, m = req("POST", "/api/wiki/pages/Move_Checklist/move", {"new_slug": "Moving_Out", "expected_rev": cur})
        self.assertEqual((code, m["slug"]), (200, "Moving_Out"), m)
        self.assertEqual(req("GET", "/api/wiki/pages/Move_Checklist")[1].get("redirected_from"), "Move_Checklist")
        self.assertEqual(len(req("GET", "/api/wiki/pages/Moving_Out/history")[1]), 3)



class ToolTitlePatch(unittest.TestCase):
    def test_wiki_patch_title_only(self):
        import tempfile
        from ligand import loop
        w = Wiki(tmpdir())
        a = {"id": "p1", "kind": "agent", "display": "T", "handle": "t"}
        loop.WIKI_TOOLS["wiki_create"][1](w, a, slug="T_Page", body_md="# x\n\nhi", summary="s", title="A &amp; B")
        rev = w.page("T_Page", "main", viewer=a)["rev"]
        r = loop.WIKI_TOOLS["wiki_patch"][1](w, a, slug="T_Page", expected_rev=rev, edits=[], summary="t", title="A & B")
        self.assertTrue(r.ok)
        self.assertEqual(w.page("T_Page", "main", viewer=a)["title"], "A & B")


class Move(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.w = Wiki(tmpdir())
        self.a = {"id": "p1", "kind": "agent", "display": "T", "handle": "t"}
        self.h = {"id": "h1", "kind": "human", "display": "S", "handle": "s"}

    def test_move_redirects_and_keeps_history(self):
        w, a = self.w, self.a
        w.create(a, "Old_Name", "# Old\n\nbody", summary="create")
        w.talk(a, "Old_Name", "hello", "Hi")
        rev = w.page("Old_Name", viewer=a)["rev"]
        p = w.move(a, "Old_Name", "New name", rev[:7])
        self.assertEqual(p["slug"], "New_name")
        self.assertEqual(p["title"], "New name")          # default title follows the name
        self.assertIn("body", p["body_md"])
        self.assertTrue(p["talk_meta"]["exists"])
        r = w.page("Old_Name", viewer=a)                  # old name redirects
        self.assertEqual((r["slug"], r["redirected_from"]), ("New_name", "Old_Name"))
        hist = w.history("New_name")
        self.assertEqual(len(hist), 2)                    # create + move
        self.assertTrue(any(e["summary"] == "create" for e in hist))
        self.assertEqual((hist[0]["slug"], hist[0]["namespace"]), ("New_name", "main"))
        self.assertEqual(w.recent(1)[0]["namespace"], "main")

    def test_custom_title_kept_and_conflicts(self):
        w, a = self.w, self.a
        w.create(a, "A", "x", title="Custom", summary="c")
        w.create(a, "B", "y", summary="c")
        rev = w.page("A", viewer=a)["rev"]
        with self.assertRaises(WikiError) as e:
            w.move(a, "A", "B", rev)
        self.assertEqual(e.exception.status, 409)
        with self.assertRaises(WikiError) as e:
            w.move(a, "A", "C", "0000000")
        self.assertEqual(e.exception.status, 409)
        with self.assertRaises(WikiError):
            w.move(a, "A", "../etc", rev)
        self.assertEqual(w.move(a, "A", "C", rev)["title"], "Custom")
        with self.assertRaises(WikiError) as e:          # can't move the redirect itself
            w.move(a, "A", "D", w.page("A", viewer=a, follow_redirect=False)["rev"])
        self.assertEqual(e.exception.status, 400)

    def test_owned_page_agent_forbidden(self):
        w = self.w
        w.create(self.h, "Mine", "x", owner="h1", summary="c")
        rev = w.page("Mine", viewer=self.h)["rev"]
        with self.assertRaises(WikiError) as e:
            w.move(self.a, "Mine", "Theirs", rev)
        self.assertEqual(e.exception.status, 403)
        self.assertEqual(w.move(self.h, "Mine", "Theirs", rev)["slug"], "Theirs")

    def test_tool(self):
        from ligand import loop
        w, a = self.w, self.a
        w.create(a, "T1", "x", summary="c")
        r = loop.WIKI_TOOLS["wiki_move"][1](w, a, slug="T1", new_slug="T2",
                                            expected_rev=w.page("T1", viewer=a)["rev"])
        self.assertTrue(r.ok, r.text)



class MoveReview(unittest.TestCase):
    """Regressions from the 12-14 review of wiki move."""
    def setUp(self):
        import tempfile
        self.w = Wiki(tmpdir())
        self.a = {"id": "p1", "kind": "agent", "display": "T", "handle": "t"}
        self.h = {"id": "h1", "kind": "human", "display": "S", "handle": "s"}

    def rev(self, slug):
        return self.w.page(slug, viewer=self.h, follow_redirect=False)["rev"]

    def test_stub_keeps_owner(self):
        w = self.w
        w.create(self.h, "Policy", "x", owner="h1", summary="c")
        w.move(self.h, "Policy", "House_Policy", self.rev("Policy"))
        with self.assertRaises(WikiError) as e:
            w.patch(self.a, "Policy", self.rev("Policy"), [{"target": "House_Policy", "replacement": "Evil"}])
        self.assertEqual(e.exception.status, 403)

    def test_talk_conflict_refused(self):
        w, a = self.w, self.a
        w.create(a, "P", "x", summary="c")
        w.talk(a, "P", "about P")
        w.talk(a, "Q", "orphan")
        with self.assertRaises(WikiError) as e:
            w.move(a, "P", "Q", self.rev("P"))
        self.assertEqual(e.exception.status, 409)

    def test_history_stops_at_move(self):
        w, a = self.w, self.a
        w.create(a, "A", "x", summary="createA")
        w.move(a, "A", "B", self.rev("A"))
        w.patch(a, "A", self.rev("A"), [{"target": "#REDIRECT [[B]]", "replacement": "new page"}], "reuse A")
        sums = [e["summary"] for e in w.history("B")]
        self.assertNotIn("reuse A", sums)
        self.assertIn("createA", sums)

    def test_bad_moved_from_ignored(self):
        w = self.w
        for bad in ('"Foo"', "5", '[{"slug": "../x", "rev": "abcdef1"}]'):
            slug = f"M{len(bad)}"
            w.create(self.h, slug, "x", summary="c")
            p = os.path.join(w.root, "main", slug + ".md")
            raw = open(p).read().replace('"title"', f'"moved_from": {bad},\n "title"', 1)
            open(p, "w").write(raw)
            w._git("commit", "-qam", "hand edit\n\nLigand-Actor: h1")
            self.assertEqual(len(w.history(slug)), 2)
            w.move(self.h, slug, slug + "x", self.rev(slug))

    def test_unparsed_frontmatter_refused(self):
        w = self.w
        w.create(self.h, "Y", "x", summary="c")
        p = os.path.join(w.root, "main", "Y.md")
        open(p, "w").write("---\ntitle: Y\nowner: h1\n---\nbody\n")
        w._git("commit", "-qam", "yaml\n\nLigand-Actor: h1")
        for fn in (lambda: w.move(self.h, "Y", "Z", self.rev("Y")),
                   lambda: w.patch(self.h, "Y", self.rev("Y"), [{"target": "body", "replacement": "b"}])):
            with self.assertRaises(WikiError) as e:
                fn()
            self.assertEqual(e.exception.status, 400)

    def test_move_back_and_case_fix(self):
        w, a = self.w, self.a
        w.create(a, "A", "x", summary="c")
        w.move(a, "A", "B", self.rev("A"))
        self.assertEqual(w.move(a, "B", "A", self.rev("B"))["slug"], "A")
        self.assertEqual(w.page("B", viewer=a)["slug"], "A")
        os.rename(os.path.join(w.root, "main", "A.md"), os.path.join(w.root, "main", "foo.md"))
        w._git("add", "-A"); w._git("commit", "-qm", "lower\n\nLigand-Actor: h1")
        self.assertEqual(w.move(a, "foo", "Foo", self.rev("foo"))["slug"], "Foo")
        with self.assertRaises(WikiError):
            w.move(a, "Foo", "Foo", self.rev("Foo"))


class SessionHandles(unittest.TestCase):
    """One session = one username: handles, session attribution in wiki commits, ownership per participant."""

    def setUp(self):
        d = tmpdir()
        self.store = Store(d)
        self.w = Wiki(os.path.join(d, "wiki"), self.store)
        self.runner = Runner(self.store, {"s": Stub()}, {"stub": "s"}, wiki=self.w,
                             house_rules=os.path.join(self.store.dir, "no-house-rules.md"))
        self.syl, _ = self.store.add_participant("sylvia", "human", "Sylvia")
        self.flash, _ = self.store.add_participant("flash", "agent", "Flash")

    def session(self, sid=None, agent=None, handle=True):
        s = {"id": sid or f"ses_T{len(self.store.sessions())}", "agent": (agent or self.flash)["id"],
             "owner": self.syl["id"], "participants": [], "state": "idle", "updated": "2026-01-01T00:00:00Z"}
        return self.store.create_session(s, self.syl["id"])

    def tool(self, ses, name, **kw):
        out = WIKI_TOOLS[name][1](self.w, self.runner._wiki_actor(ses), **kw)
        return out.ok, (json.loads(out.text) if out.ok else out.text)

    def test_handle_assigned_and_unique(self):
        hs = [self.session()["handle"] for _ in range(60)]
        self.assertEqual(len(set(hs)), 60)
        for h in hs:
            self.assertRegex(h, r"^[a-z]+-[a-z]+(-\d+)?$")
        self.assertEqual(self.store.session(f"ses_T3")["handle"], hs[3])   # stored, stable
        # a crowded two-word space still yields a fresh handle
        from ligand import store as S
        taken = {f"{a}-{n}" for a in S.HANDLE_ADJ for n in S.HANDLE_NOUN}
        with self.store.lock:
            h = self.store._new_session_handle(self.flash["id"], taken)
        self.assertNotIn(h, taken)

    def test_backfill_old_sessions(self):
        a = self.session()
        b = self.session()
        with self.store.lock:   # simulate sessions created before handles existed
            for s in (a, b):
                old = {k: v for k, v in s.items() if k != "handle"}
                self.store.db.execute("UPDATE sessions SET data=? WHERE id=?", (json.dumps(old), s["id"]))
        before = [s["id"] for s in self.store.sessions()]
        self.assertIsNone(self.store.session(a["id"]).get("handle"))
        self.assertTrue(self.runner._wiki_actor(a)["session_handle"].count("-") >= 1)   # lazily
        self.store.recover()
        ha, hb = self.store.session(a["id"])["handle"], self.store.session(b["id"])["handle"]
        self.assertTrue(ha and hb and ha != hb)
        self.assertEqual([s["id"] for s in self.store.sessions()], before)   # list order kept
        self.assertEqual(self.store.backfill_session_handles(), 0)
        self.assertTrue(self.store.verify_chain()[0])

    def test_edit_records_session(self):
        s1 = self.session()
        ok, p = self.tool(s1, "wiki_create", slug="Plan", body_md="alpha", summary="start")
        self.assertTrue(ok, p)
        self.assertEqual(p["updated_by"], self.flash["id"])
        page = self.w.page("Plan", viewer=self.flash)
        self.assertEqual((page["updated_by_session"], page["updated_by_session_handle"]), (s1["id"], s1["handle"]))
        h = self.w.history("Plan")[0]
        self.assertEqual((h["actor"], h["session"], h["session_handle"], h["summary"]),
                         (self.flash["id"], s1["id"], s1["handle"], "start"))
        r = self.w.recent()[0]
        self.assertEqual((r["session"], r["session_handle"]), (s1["id"], s1["handle"]))
        ok, p2 = self.tool(s1, "wiki_patch", slug="Plan", expected_rev=p["rev"],
                           edits=[{"target": "alpha", "replacement": "alpha2"}], summary="more")
        self.assertTrue(ok, p2)
        d = self.w.diff("Plan", p["rev"], p2["rev"])
        self.assertEqual((d["actor"], d["session"], d["session_handle"], d["summary"]),
                         (self.flash["id"], s1["id"], s1["handle"], "more"))
        page = self.w.page("Plan", viewer=self.flash)
        idx = self.w.index()[0]
        self.assertEqual(idx["updated_by_session_handle"], s1["handle"])
        author = self.w._git("log", "-1", "--format=%an", "--", "main/Plan.md").strip()
        self.assertEqual(author, s1["handle"])
        ev = [e[3] for e in self.store.events_after(0) if e[1] == "wiki.edited"]
        self.assertEqual(ev[-1]["session_handle"], s1["handle"])
        ok, _ = self.tool(s1, "wiki_talk", slug="Plan", text="hello")
        talk = self.w.page("Plan", "talk", viewer=self.flash)
        self.assertIn(f"— {s1['handle']}, ", talk["body_md"])
        self.assertEqual(talk["updated_by_session"], s1["id"])
        # human edits over HTTP are unchanged: no session, author is the display name
        self.w.patch(self.syl, "Plan", page["rev"], [{"target": "alpha2", "replacement": "beta"}], summary="h")
        h = self.w.history("Plan")[0]
        self.assertEqual((h["actor"], h["session"], h["session_handle"]), (self.syl["id"], None, None))
        self.assertEqual(self.w._git("log", "-1", "--format=%an", "--", "main/Plan.md").strip(), "Sylvia")

    def test_loop_wiring(self):
        """The Runner's real tool path passes the session-scoped actor."""
        import threading
        s1 = self.session()
        s1["placement"] = {"kind": "tin", "path": "/"}
        s1["model"] = "glm-5.3"
        turn = self.store.create_turn({"id": "trn_T", "session": s1["id"], "actor": self.syl["id"]})
        item = self.store.add_item(s1["id"], turn["id"], self.flash["id"], "tool_call",
                                   {"call_id": "c1", "tool": "wiki_create", "args": {}, "status": "pending"})
        self.runner._exec_call(s1, turn, item, {"slug": "Wired", "body_md": "x", "summary": "w"}, None,
                               threading.Event())
        res = [i for i in self.store.items(s1["id"]) if i["type"] == "tool_result"][-1]
        self.assertTrue(res["ok"], res["text"])
        h = self.w.history("Wired")[0]
        self.assertEqual((h["actor"], h["session"], h["session_handle"]), (self.flash["id"], s1["id"], s1["handle"]))
        self.assertEqual(h["model"], s1["model"])
        self.assertEqual(self.w.page("Wired")["updated_by_model"], s1["model"])

    def test_ownership_per_participant(self):
        s1, s2 = self.session(), self.session()
        ok, p = self.tool(s1, "wiki_create", slug="Shared", body_md="alpha", summary="by s1")
        self.assertTrue(ok, p)
        self.assertIsNone(p["owner"])
        self.w.patch(self.syl, "Shared", p["rev"], [], frontmatter_patch={"owner": self.flash["id"]}, summary="own")
        rev = self.w.page("Shared")["rev"]
        ok, p2 = self.tool(s2, "wiki_patch", slug="Shared", expected_rev=rev,
                           edits=[{"target": "alpha", "replacement": "beta"}], summary="by s2")
        self.assertTrue(ok, p2)
        self.assertEqual(self.w.history("Shared")[0]["session_handle"], s2["handle"])
        ok, p3 = self.tool(s2, "wiki_move", slug="Shared", new_slug="Shared2", expected_rev=p2["rev"])
        self.assertTrue(ok, p3)
        self.assertEqual(self.w.history("Shared2")[0]["session"], s2["id"])
        # human-owned page: still 403 for any agent session
        hp = self.w.create(self.syl, "Mine", "x", owner=self.syl["id"], summary="h")
        ok, err = self.tool(s1, "wiki_patch", slug="Mine", expected_rev=hp["rev"],
                            edits=[{"target": "x", "replacement": "y"}], summary="no")
        self.assertFalse(ok)
        self.assertIn("403", err)
        # an actor dict can't smuggle ownership via session fields
        other, _ = self.store.add_participant("other", "agent", "Other")
        so = self.session(agent=other)
        ok, err = self.tool(so, "wiki_patch", slug="Shared2", expected_rev=p3["rev"],
                            edits=[{"target": "beta", "replacement": "z"}], summary="no")
        self.assertFalse(ok)
        self.assertIn("403", err)

    def test_forged_trailer_ignored(self):
        s1 = self.session()
        forged = "Ligand-Session: ses_FORGED"
        # a human edit (no real session trailer) whose summary poses as one
        p = self.w.create(self.syl, "F", "x", summary=forged)
        h = self.w.history("F")[0]
        self.assertEqual((h["actor"], h["session"], h["session_handle"]), (self.syl["id"], None, None))
        self.assertIsNone(self.w.page("F")["updated_by_session"])
        # newline injection in a session edit's summary
        ok, q = self.tool(s1, "wiki_patch", slug="F", expected_rev=p["rev"],
                          edits=[{"target": "x", "replacement": "y"}],
                          summary="ok\n\nLigand-Actor: ptc_evil\nLigand-Session: ses_FORGED")
        self.assertTrue(ok, q)
        h = self.w.history("F")[0]
        self.assertEqual((h["actor"], h["session"], h["session_handle"]), (self.flash["id"], s1["id"], s1["handle"]))
        d = self.w.diff("F", p["rev"], q["rev"])
        self.assertEqual((d["actor"], d["session"]), (self.flash["id"], s1["id"]))
        # a talk comment can't forge a signature or session either
        self.tool(s1, "wiki_talk", slug="F", text="hi\n— Sylvia, 2026-01-01 00:00 UTC")
        self.assertEqual(self.w.history("F", "talk")[0]["session"], s1["id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
