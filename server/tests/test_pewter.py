"""Pewter tools against a fake Matrix homeserver on loopback: read, post, inbox, search, errors, where they run, risk flags."""
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import pewter as PW, sandbox as SB, tools as T  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402

TOKEN = "syt_test_token_do_not_show"
ME = "@ligand:pewter.test"
GENERAL, QUIET, DM = "!gen:pewter.test", "!quiet:pewter.test", "!dm:pewter.test"


class Fake:
    """Just enough of the Client-Server API, kept in memory."""

    def __init__(self):
        self.token = TOKEN
        self.lock = threading.Lock()
        self.rooms = {
            GENERAL: {"alias": "#general:pewter.test", "members": [ME, "@mica:pewter.test", "@sylvia:pewter.test", "@weft:pewter.test"], "events": []},
            QUIET: {"alias": "#quiet:pewter.test", "members": [ME, "@weft:pewter.test"], "events": []},
            DM: {"alias": None, "members": [ME, "@sylvia:pewter.test"], "events": []},
        }
        self.aliases = {r["alias"]: rid for rid, r in self.rooms.items() if r["alias"]}
        self.account = {"m.direct": {"@sylvia:pewter.test": [DM]}}
        self.room_account = {QUIET: {PW.SETTINGS_TYPE: {"follow": False}}}
        self.invites = {"!new:pewter.test": {"invite_state": {"events": [
            {"type": "m.room.member", "state_key": ME, "sender": "@sylvia:pewter.test", "content": {"membership": "invite"}}]}}}
        self.forbidden = set()
        self.sent = []
        self.uploads = []
        self.downloads = []     # who fetched media (user_id)
        self.n = 0

    def add(self, room, sender, body, **content):
        with self.lock:
            self.n += 1
            ev = {"type": "m.room.message", "event_id": f"$e{self.n}", "sender": sender, "room_id": room,
                  "origin_server_ts": 1766640000000 + self.n * 60000, "content": {"msgtype": "m.text", "body": body, **content}}
            self.rooms[room]["events"].append(ev)
            return ev["event_id"]

    def index(self, room, eid):
        return next(i for i, e in enumerate(self.rooms[room]["events"]) if e["event_id"] == eid)

    def handle(self, method, path, query, body):
        ad = re.fullmatch(r"/user/([^/]+)(?:/rooms/([^/]+))?/account_data/([^/]+)", path)
        if path == "/account/whoami":
            return 200, {"user_id": ME}
        if m := re.fullmatch(r"/directory/room/(.+)", path):
            rid = self.aliases.get(m[1])
            return (200, {"room_id": rid}) if rid else (404, {"errcode": "M_NOT_FOUND", "error": "no alias"})
        if path == "/joined_rooms":
            return 200, {"joined_rooms": list(self.rooms)}
        if path == "/sync":
            json.loads(query["filter"])
            return 200, {"rooms": {"invite": self.invites}}
        if path == "/search":
            crit = body["search_categories"]["room_events"]
            rooms = crit.get("filter", {}).get("rooms") or list(self.rooms)
            hits = [{"result": e} for r in rooms for e in self.rooms[r]["events"] if crit["search_term"].lower() in e["content"].get("body", "").lower()]
            return 200, {"search_categories": {"room_events": {"results": hits[::-1], "count": len(hits)}}}
        if ad:
            user, room, etype = ad[1], ad[2], ad[3]
            if user != ME:
                return 403, {"errcode": "M_FORBIDDEN", "error": "not you"}
            store = self.room_account.setdefault(room, {}) if room else self.account
            if method == "PUT":
                store[etype] = body
                return 200, {}
            return (200, store[etype]) if etype in store else (404, {"errcode": "M_NOT_FOUND", "error": "none"})
        m = re.fullmatch(r"/rooms/([^/]+)/(.+)", path)
        if not m or m[1] not in self.rooms:
            return 404, {"errcode": "M_NOT_FOUND", "error": "no room"}
        room, rest, r = m[1], m[2], self.rooms[m[1]]
        if room in self.forbidden:
            return 403, {"errcode": "M_FORBIDDEN", "error": "you are not in this room"}
        if rest == "messages":
            evs, limit = r["events"], int(query.get("limit", 10))
            if query.get("dir") == "f":
                start = int(query["from"][1:])
                chunk = evs[start:start + limit]
            else:
                chunk = evs[::-1][:limit]
            return 200, {"chunk": chunk, "start": "t", "end": "t"}
        if c := re.fullmatch(r"context/(.+)", rest):
            try:
                return 200, {"end": f"i{self.index(room, c[1]) + 1}", "event": {}}
            except StopIteration:
                return 404, {"errcode": "M_NOT_FOUND", "error": "no event"}
        if rest == "read_markers":
            self.room_account.setdefault(room, {})["m.fully_read"] = {"event_id": body["m.fully_read"]}
            return 200, {}
        if rest == "joined_members":
            return 200, {"joined": {u: {} for u in r["members"]}}
        if s := re.fullmatch(r"state/([^/]+)/", rest):
            if s[1] == "m.room.canonical_alias" and r["alias"]:
                return 200, {"alias": r["alias"]}
            return 404, {"errcode": "M_NOT_FOUND", "error": "no state"}
        if s := re.fullmatch(r"send/m\.room\.message/([^/]+)", rest):
            eid = self.add(room, ME, body["body"])
            ev = r["events"][-1]
            ev["content"] = body
            self.sent.append((room, s[1], body))
            return 200, {"event_id": eid}
        return 404, {"errcode": "M_UNRECOGNIZED", "error": path}


def serve(fake):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def go(self, method):
            u = urllib.parse.urlsplit(self.path)
            prefix = "/_matrix/client/v3"
            media_path = "/_matrix/media/v3/upload"
            as_token = getattr(fake, "as_token", None)      # an appservice's (test_job_accounts)
            is_as = bool(as_token) and self.headers.get("Authorization") == f"Bearer {as_token}"
            who = urllib.parse.parse_qs(u.query).get("user_id", [None])[0]
            if self.headers.get("Authorization") != f"Bearer {fake.token}" and not is_as:
                code, out = 401, {"errcode": "M_UNKNOWN_TOKEN", "error": "Unknown access token"}
            elif method == "POST" and u.path == media_path:
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                with fake.lock:
                    idx = len(fake.uploads) + 1
                    uri = f"mxc://pewter.test/media{idx}"
                    fake.uploads.append({
                        "uri": uri,
                        "filename": q.get("filename", ""),
                        "content_type": self.headers.get("Content-Type", ""),
                        "data": raw,
                        "user": who,
                    })
                code, out = 200, {"content_uri": uri}
            elif method == "GET" and u.path.startswith("/_matrix/client/v1/media/download/"):
                fake.downloads.append(who)
                uri = "mxc://" + urllib.parse.unquote(u.path[len("/_matrix/client/v1/media/download/"):])
                hit = next((x for x in fake.uploads if x["uri"] == uri), None)
                if hit is None:
                    code, out = 404, {"errcode": "M_NOT_FOUND", "error": "no such media"}
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", hit["content_type"] or "application/octet-stream")
                    self.send_header("Content-Length", str(len(hit["data"])))
                    self.end_headers()
                    self.wfile.write(hit["data"])
                    return
            elif not u.path.startswith(prefix):
                code, out = 404, {"errcode": "M_UNRECOGNIZED", "error": "?"}
            else:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                if is_as:
                    q["_as"] = True
                code, out = fake.handle(method, urllib.parse.unquote(u.path[len(prefix):]), q, body)
            data = json.dumps(out).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self.go("GET")

        def do_POST(self):
            self.go("POST")

        def do_PUT(self):
            self.go("PUT")

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.fake = Fake()
        self.httpd = serve(self.fake)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.token_file = os.path.join(self.tmp, "pewter_token")
        with open(self.token_file, "w") as f:
            f.write(TOKEN + "\n")
        self.conf = {"homeserver": f"http://127.0.0.1:{self.httpd.server_address[1]}", "token": "file:" + self.token_file}
        self.pw = PW.Pewter(self.conf)

    def call(self, name, **args):
        res = PW.PEWTER_TOOLS[name][1](self.pw, {"id": "ses_x"}, **args)
        self.assertNotIn(TOKEN, res.text + res.summary)
        return res


class Tools(Base):
    def test_read_latest_by_bare_alias_and_marks_read(self):
        self.fake.add(GENERAL, "@mica:pewter.test", "hello\u202e there\u200b")
        last = self.fake.add(GENERAL, "@sylvia:pewter.test", "second")
        r = self.call("pewter_read", room="general")
        self.assertTrue(r.ok, r.text)
        self.assertIn("2 message(s) in #general:pewter.test", r.text)
        self.assertLess(r.text.index("hello there"), r.text.index("second"))    # oldest first, invisible characters gone
        self.assertIn("from @mica:pewter.test", r.text)
        self.assertEqual(self.fake.room_account[GENERAL]["m.fully_read"], {"event_id": last})

    def test_read_since(self):
        first = self.fake.add(GENERAL, "@mica:pewter.test", "old one")
        self.fake.add(GENERAL, "@mica:pewter.test", "new one")
        r = self.call("pewter_read", room="#general:pewter.test", since=first)
        self.assertIn("new one", r.text)
        self.assertNotIn("old one", r.text)
        r = self.call("pewter_read", room=GENERAL, since=self.fake.rooms[GENERAL]["events"][-1]["event_id"])
        self.assertTrue(r.ok)
        self.assertEqual(r.summary, "nothing new")

    def test_post_with_mentions_and_thread(self):
        root = self.fake.add(GENERAL, "@sylvia:pewter.test", "a thread")
        r = self.call("pewter_post", room="general", text="@mica and @sylvia:pewter.test, @nobody: done", thread=root)
        self.assertTrue(r.ok, r.text)
        room, txn, body = self.fake.sent[-1]
        self.assertEqual(room, GENERAL)
        self.assertEqual(body["m.mentions"], {"user_ids": ["@mica:pewter.test", "@sylvia:pewter.test"]})
        self.assertEqual(body["m.relates_to"]["rel_type"], "m.thread")
        self.assertEqual(body["m.relates_to"]["event_id"], root)
        self.assertIn(f"in thread {root}", r.text)
        self.assertIn("session", body["net.intentiondense.ligand"])   # which session wrote it, under the shared account
        self.call("pewter_post", room="general", text="again")
        self.assertNotEqual(self.fake.sent[-1][1], txn)    # each post its own txn id
        self.assertEqual(self.fake.room_account[GENERAL]["m.fully_read"]["event_id"], self.fake.rooms[GENERAL]["events"][-1]["event_id"])

    def test_post_refusals(self):
        for args, why in (({"room": "general", "text": "  "}, "empty"), ({"room": "a b", "text": "x"}, "bad room"),
                          ({"room": "general", "text": "x" * (PW.POST_MAX + 1)}, "too long"),
                          ({"room": "general", "text": "x", "thread": "not-an-event"}, "bad thread"),
                          ({"room": "general", "file": "/etc/passwd"}, "bad file"),
                          ({"room": "general", "_file_data": ("empty.png", b"")}, "empty file")):
            r = self.call("pewter_post", **args)
            self.assertFalse(r.ok)
            self.assertEqual(r.summary, why)
        self.assertEqual(self.fake.sent, [])
        self.assertEqual(self.fake.uploads, [])

    def test_post_image_and_svg_and_read_media_line(self):
        import struct
        png_32x16 = (
            b"\x89PNG\r\n\x1a\n"
            + struct.pack(">I4sIIBBBBB", 13, b"IHDR", 32, 16, 8, 2, 0, 0, 0)
            + b"\x00\x00\x00\x00"
        )
        root = self.fake.add(GENERAL, "@sylvia:pewter.test", "draw it")
        r = self.call("pewter_post", room="general", text="@sylvia walking vs stacking", thread=root,
                      _file_data=("/tmp/diagram.png", png_32x16))
        self.assertTrue(r.ok, r.text)
        self.assertIn("[image: diagram.png", r.text)
        self.assertIn("32x16 mxc://pewter.test/media1]", r.text)
        self.assertEqual(len(self.fake.uploads), 1)
        self.assertEqual(self.fake.uploads[0]["filename"], "diagram.png")
        self.assertEqual(self.fake.uploads[0]["content_type"], "image/png")
        self.assertEqual(self.fake.uploads[0]["data"], png_32x16)
        _, _, body = self.fake.sent[-1]
        self.assertEqual(body["msgtype"], "m.image")
        self.assertEqual(body["filename"], "diagram.png")
        self.assertEqual(body["body"], "@sylvia walking vs stacking")
        self.assertEqual(body["url"], "mxc://pewter.test/media1")
        self.assertEqual(body["info"], {"mimetype": "image/png", "size": len(png_32x16), "w": 32, "h": 16})
        self.assertIs(type(body["info"]["w"]), int)
        self.assertIs(type(body["info"]["h"]), int)
        self.assertEqual(body["m.mentions"], {"user_ids": ["@sylvia:pewter.test"]})

        # Uncaptioned SVG attachment: msgtype m.image, body defaults to filename, not duplicated in pewter_read.
        svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 50"><rect width="100" height="50"/></svg>'
        r2 = self.call("pewter_post", room="general", _file_data=("copying.svg", svg_bytes))
        self.assertTrue(r2.ok, r2.text)
        _, _, body2 = self.fake.sent[-1]
        self.assertEqual(body2["msgtype"], "m.image")
        self.assertEqual(body2["info"]["mimetype"], "image/svg+xml")
        self.assertEqual(body2["body"], "copying.svg")

        rd = self.call("pewter_read", room="general", since=root)
        self.assertTrue(rd.ok, rd.text)
        self.assertIn("[image: diagram.png", rd.text)
        self.assertIn("32x16 mxc://pewter.test/media1]\n@sylvia walking vs stacking", rd.text)
        self.assertIn("[image: copying.svg", rd.text)
        self.assertNotIn("mxc://pewter.test/media2]\ncopying.svg", rd.text)

    def test_inbox(self):
        seen = self.fake.add(GENERAL, "@mica:pewter.test", "already read")
        self.fake.room_account.setdefault(GENERAL, {})["m.fully_read"] = {"event_id": seen}
        self.fake.add(GENERAL, "@mica:pewter.test", "unread in general")
        self.fake.add(GENERAL, ME, "my own reply")
        self.fake.add(QUIET, "@weft:pewter.test", "in a room not followed")
        self.fake.add(DM, "@sylvia:pewter.test", "a direct message")
        r = self.call("pewter_inbox")
        self.assertTrue(r.ok, r.text)
        self.assertIn("invite to !new:pewter.test from @sylvia:pewter.test", r.text)
        self.assertIn("unread in general", r.text)
        self.assertIn("1 unread in #general:pewter.test", r.text)
        self.assertIn("(direct message)", r.text)
        self.assertIn("a direct message", r.text)
        for absent in ("already read", "my own reply", "not followed"):
            self.assertNotIn(absent, r.text)
        self.fake.invites = {}
        self.assertEqual(self.call("pewter_inbox").summary, "nothing unread")    # marked read

    def test_search(self):
        self.fake.add(GENERAL, "@mica:pewter.test", "the waker debounce is 4 s")
        self.fake.add(QUIET, "@weft:pewter.test", "debounce elsewhere")
        r = self.call("pewter_search", query="debounce")
        self.assertIn("2 message(s)", r.text)
        r = self.call("pewter_search", query="debounce", room="general")
        self.assertIn("1 message(s)", r.text)
        self.assertNotIn("elsewhere", r.text)
        self.assertEqual(self.call("pewter_search", query="zebra").summary, "no results")


class Failures(Base):
    def test_errors_go_back_to_the_model(self):
        r = self.call("pewter_read", room="nowhere")
        self.assertFalse(r.ok)
        self.assertIn("M_NOT_FOUND", r.text)
        self.fake.forbidden.add(GENERAL)
        r = self.call("pewter_post", room="general", text="hi")
        self.assertFalse(r.ok)
        self.assertIn("not a member", r.text)
        self.fake.token = "rotated"
        r = self.call("pewter_inbox")
        self.assertEqual(r.summary, "Pewter 401 M_UNKNOWN_TOKEN")
        with open(self.token_file, "w") as f:      # the token is read at each call: rotating it needs no restart
            f.write("rotated")
        self.fake.forbidden.clear()
        self.assertTrue(PW.PEWTER_TOOLS["pewter_read"][1](self.pw, {}, room="general").ok)

    def test_unreachable_and_not_set_up(self):
        pw = PW.Pewter({"homeserver": "http://127.0.0.1:9", "token": "file:" + self.token_file})
        r = PW.PEWTER_TOOLS["pewter_inbox"][1](pw, {})
        self.assertEqual((r.ok, r.summary), (False, "Pewter unreachable"))
        r = PW.PEWTER_TOOLS["pewter_inbox"][1](None, {})
        self.assertEqual((r.ok, r.summary), (False, "not set up"))

    def test_config_checked(self):
        for bad in (None, {}, {"homeserver": "pewter.test", "token": "file:/x"},
                    {"homeserver": "https://pewter.test", "token": TOKEN},            # a bare token: never in config
                    {"homeserver": "https://pewter.test/path", "token": "file:/x"}):
            with self.assertRaises(ValueError):
                PW.Pewter(bad)
        PW.Pewter({"homeserver": "https://pewter.intentiondense.net", "token": "env:PEWTER_TOKEN"})


class Placement(Base):
    def test_not_sandboxed_and_flags(self):
        for name in PW.PEWTER_TOOLS:
            self.assertNotIn(name, T.TOOLS)
            self.assertNotIn(name, SB.SANDBOXED)
        self.assertIn("outward", T.risk_flags("pewter_post", {"room": "general", "text": "x"}))
        for name in ("pewter_read", "pewter_inbox", "pewter_search"):
            self.assertEqual(T.risk_flags(name, {}), ["untrusted_input"])
        self.assertIn("100.64.0.0/10", __import__("ligand.net", fromlist=["REFUSED"]).REFUSED)   # why: Pewter is on the tailnet

    def test_offered_only_when_configured(self):
        store = Store(os.path.join(self.tmp, "db0"))
        self.addCleanup(store.close)
        names = lambda r: {s["function"]["name"] for s in r.tool_schemas()}   # noqa: E731
        plain = Runner(store, {}, {}, house_rules=os.path.join(self.tmp, "none.md"), board=False)
        self.assertNotIn("pewter", plain.packs)
        full = Runner(store, {}, {}, house_rules=os.path.join(self.tmp, "none.md"), board=False, tool_packs=False, pewter=self.conf)
        self.assertTrue(set(PW.PEWTER_TOOLS) <= names(full))
        packed = Runner(store, {}, {}, house_rules=os.path.join(self.tmp, "none.md"), board=False, pewter=self.conf)
        self.assertIn("pewter", packed.packs)
        self.assertNotIn("pewter_post", names(packed))


class Scripted:
    """Fake model: first a pack_call to pewter_post, then 'ok'."""

    def stream(self, model, messages, tools, session_id=None):
        if messages[-1]["role"] == "user":
            yield ("tool_call", {"id": "call_p1", "name": "pack_call", "arguments": json.dumps(
                {"pack": "pewter", "tool": "post", "args": {"room": "general", "text": "hello from a session"}})})
        else:
            yield ("text", "ok")
        yield ("done", {"finish": "stop", "usage": None})


class InASession(Base):
    def test_turn_posts_in_the_server_process(self):
        store = Store(os.path.join(self.tmp, "db"))
        self.addCleanup(store.close)
        human, _ = store.add_participant("sylvia", "human", "Sylvia")

        from ligand.worker import local_executor
        seen = []

        def worker(name, args, ctx):    # a pewter call must never reach the worker (or a sandbox)
            seen.append(name)
            return local_executor(name, args, ctx)
        runner = Runner(store, {"s": Scripted()}, {"m": "s"}, executor=worker, board=False,
                        house_rules=os.path.join(self.tmp, "none.md"), pewter=self.conf)
        work = os.path.join(self.tmp, "work")
        os.makedirs(work)
        t0 = now()
        s = store.create_session({"id": new_id("ses"), "title": "t", "owner": human["id"], "participants": [human["id"]],
                                  "agent": store.internal_agent()["id"], "model": "m", "placement": {"kind": "tin", "path": work},
                                  "workspace_status": None, "mode": "bypass", "grants": [], "state": "idle", "backoff_until": None,
                                  "created": t0, "updated": t0}, human["id"])
        t = store.create_turn({"id": new_id("trn"), "session": s["id"], "actor": human["id"], "client_id": new_id("cli"),
                               "started": now(), "ended": None})
        store.add_item(s["id"], t["id"], human["id"], "message", {"role": "user", "text": "say hello on pewter"})
        self.assertTrue(runner.start_turn(s["id"], t))
        deadline = time.time() + 10
        while time.time() < deadline and not any(it["type"] == "tool_result" for it in store.items(s["id"])):
            time.sleep(0.05)
        items = store.items(s["id"])
        call = next(it for it in items if it["type"] == "tool_call")
        res = next(it for it in items if it["type"] == "tool_result")
        self.assertIn("outward", call["risk"])
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.fake.sent[-1][2]["body"], "hello from a session")
        self.assertNotIn(TOKEN, json.dumps(items))
        self.assertFalse([n for n in seen if n.startswith("pewter")], seen)

    def test_turn_posts_file_via_session_executor(self):
        import struct

        class FileScripted:
            def stream(self, model, messages, tools, session_id=None):
                if messages[-1]["role"] == "user":
                    yield ("tool_call", {"id": "call_pf1", "name": "pack_call", "arguments": json.dumps(
                        {"pack": "pewter", "tool": "post",
                         "args": {"room": "general", "file": "diagram.png", "text": "for @sylvia"}})})
                else:
                    yield ("text", "attached")
                yield ("done", {"finish": "stop", "usage": None})

        store = Store(os.path.join(self.tmp, "db_file"))
        self.addCleanup(store.close)
        human, _ = store.add_participant("sylvia", "human", "Sylvia")
        from ligand.worker import local_executor
        seen = []

        def worker(name, args, ctx):
            seen.append(name)
            return local_executor(name, args, ctx)

        runner = Runner(store, {"s": FileScripted()}, {"m": "s"}, executor=worker, board=False,
                        house_rules=os.path.join(self.tmp, "none.md"), pewter=self.conf)
        work = os.path.join(self.tmp, "work_file")
        os.makedirs(work)
        png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sIIBBBBB", 13, b"IHDR", 24, 12, 8, 2, 0, 0, 0) + b"\x00\x00\x00\x00"
        with open(os.path.join(work, "diagram.png"), "wb") as f:
            f.write(png)
        t0 = now()
        s = store.create_session({"id": new_id("ses"), "title": "t", "owner": human["id"], "participants": [human["id"]],
                                  "agent": store.internal_agent()["id"], "model": "m", "placement": {"kind": "tin", "path": work},
                                  "workspace_status": None, "mode": "bypass", "grants": [], "state": "idle", "backoff_until": None,
                                  "created": t0, "updated": t0}, human["id"])
        t = store.create_turn({"id": new_id("trn"), "session": s["id"], "actor": human["id"], "client_id": new_id("cli"),
                               "started": now(), "ended": None})
        store.add_item(s["id"], t["id"], human["id"], "message", {"role": "user", "text": "post diagram"})
        self.assertTrue(runner.start_turn(s["id"], t))
        deadline = time.time() + 10
        while time.time() < deadline and not any(it["type"] == "tool_result" for it in store.items(s["id"])):
            time.sleep(0.05)
        items = store.items(s["id"])
        res = next(it for it in items if it["type"] == "tool_result")
        self.assertTrue(res["ok"], res)
        self.assertIn("read_image", seen)   # file bytes read as the session user, never directly by the server
        self.assertEqual(self.fake.sent[-1][2]["msgtype"], "m.image")
        self.assertEqual(self.fake.sent[-1][2]["info"]["w"], 24)
        self.assertNotIn("_file_b64", json.dumps(items))


if __name__ == "__main__":
    unittest.main()
