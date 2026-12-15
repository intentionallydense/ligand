"""Token usage: per-call records, session totals, the live session.updated patch, and GET /api/usage."""
import json
import os
import shutil
import socket
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import usage as U  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.provider import Stub  # noqa: E402
from ligand.server import serve  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Normalize(unittest.TestCase):
    def test_openai(self):
        self.assertEqual(U.normalize({"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
                                      "prompt_tokens_details": {"cached_tokens": 64},
                                      "completion_tokens_details": {"reasoning_tokens": 7}}),
                         {"prompt_tokens": 100, "completion_tokens": 20, "cached_tokens": 64,
                          "reasoning_tokens": 7, "total_tokens": 120})

    def test_deepseek_and_anthropic_style(self):
        d = U.normalize({"prompt_tokens": 50, "completion_tokens": 5, "prompt_cache_hit_tokens": 40})
        self.assertEqual((d["cached_tokens"], d["reasoning_tokens"], d["total_tokens"]), (40, None, 55))
        a = U.normalize({"input_tokens": 9, "output_tokens": 3, "cache_read_input_tokens": 8})
        self.assertEqual((a["prompt_tokens"], a["completion_tokens"], a["cached_tokens"]), (9, 3, 8))

    def test_missing_is_null_not_zero(self):
        for raw in (None, {}, "junk", {"prompt_tokens": None, "completion_tokens": "x"}):
            self.assertEqual(U.normalize(raw), {k: None for k in U.FIELDS})
        tot = U.add(U.empty(), {k: None for k in U.FIELDS})
        self.assertEqual(tot, {"calls": 1, "unreported": 1, **{k: None for k in U.FIELDS}})
        tot = U.add(tot, {**{k: None for k in U.FIELDS}, "prompt_tokens": 5})
        self.assertEqual((tot["prompt_tokens"], tot["completion_tokens"], tot["unreported"]), (5, None, 1))


class Usage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.work = tempfile.mkdtemp()
        self.store = Store(self.tmp)
        self.human, self.hkey = self.store.add_participant("sylvia", "human", "Sylvia")
        self.outsider, self.okey = self.store.add_participant("mica", "agent", "Mica")
        self.runner = Runner(self.store, {"stub": Stub(), "quiet": Stub(usage=False)},
                             {"stub": "stub", "quiet": "quiet"}, house_rules=os.path.join(self.tmp, "no-house-rules.md"))
        self.runner.folder.kick = lambda sid: None   # no background folding in these tests
        self.port = free_port()
        self.httpd = serve(self.store, self.runner, [], "127.0.0.1", self.port)

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.store.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)
        shutil.rmtree(self.work, ignore_errors=True)

    def req(self, method, path, body=None, key=None):
        h = {"Authorization": f"Bearer {key or self.hkey}", "Content-Type": "application/json", "X-Ligand": "1"}
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method, headers=h,
                                   data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def session(self, model="stub"):
        code, s = self.req("POST", "/api/sessions", {"title": "t", "model": model,
                                                     "placement": {"kind": "tin", "path": self.work}})
        self.assertEqual(code, 201, s)
        return s

    def run_turn(self, sid, text, cid):
        code, _ = self.req("POST", f"/api/sessions/{sid}/input", {"client_id": cid, "text": text})
        self.assertEqual(code, 202)
        t0 = time.time()
        while self.runner.busy(sid):
            self.assertLess(time.time() - t0, 10, "turn did not finish")
            time.sleep(0.05)

    def test_turn_calls_recorded_and_totalled(self):
        s = self.session()
        self.run_turn(s["id"], "run: echo hi", "c1")   # two model calls: the tool call, then the answer
        rows = [r for r in self.store.usage_rows(session=s["id"]) if r["kind"] == "turn"]
        self.assertEqual(len(rows), 2)
        turn = self.store.turn_by_client_id(s["id"], "c1")
        for r in rows:
            self.assertEqual((r["turn"], r["model"], r["connection"]), (turn["id"], "stub", "stub"))
            self.assertTrue(r["started"] <= r["ended"])
            self.assertGreater(r["prompt_tokens"], 0)
            self.assertEqual(r["total_tokens"], r["prompt_tokens"] + r["completion_tokens"])
            self.assertEqual(r["reasoning_tokens"], 0)
        self.assertEqual([r["finish"] for r in rows], ["tool_calls", "stop"])
        u = self.req("GET", f"/api/sessions/{s['id']}")[1]["session"]["usage"]
        self.assertEqual(u["by_kind"]["turn"]["calls"], 2)
        self.assertEqual(u["by_kind"]["turn"]["prompt_tokens"], sum(r["prompt_tokens"] for r in rows))
        self.assertEqual(u["by_kind"]["turn"]["cached_tokens"], sum(r["cached_tokens"] for r in rows))
        self.assertEqual(u["context_tokens"], rows[-1]["prompt_tokens"])
        self.assertEqual(u["unreported"], 0)
        # live: each call is a session.updated whose patch carries the new totals (and the call record)
        evs = [d for _, t, _, d in self.store.events_after(0, session=s["id"])
               if t == "session.updated" and "usage" in d["patch"]]
        self.assertGreaterEqual(len(evs), 2)
        self.assertEqual(evs[-1]["patch"]["usage"], u)
        self.assertIn(evs[-1]["call"]["id"], {r["id"] for r in self.store.usage_rows()})
        ok, _, _ = self.store.verify_chain()
        self.assertTrue(ok)

    def test_usage_does_not_reorder_sessions(self):
        s = self.session()
        before = self.store.session(s["id"])["updated"]
        self.store.record_usage({"session": s["id"], "turn": None, "kind": "fold", "model": "stub",
                                 "connection": "stub", "started": now(), "ended": now(), **U.normalize(None)})
        self.assertEqual(self.store.session(s["id"])["updated"], before)

    def test_missing_usage_is_null(self):
        s = self.session("quiet")
        self.run_turn(s["id"], "hello", "c1")
        rows = self.store.usage_rows(session=s["id"])
        turn_rows = [r for r in rows if r["kind"] == "turn"]
        self.assertEqual(len(turn_rows), 1)
        for k in U.FIELDS:
            self.assertIsNone(turn_rows[0][k])
        u = self.store.session(s["id"])["usage"]["by_kind"]["turn"]
        self.assertEqual((u["calls"], u["unreported"], u["prompt_tokens"]), (1, 1, None))
        self.assertIsNone(self.store.session(s["id"])["usage"]["context_tokens"])

    def test_fold_calls_tagged(self):
        s = self.session()
        self.run_turn(s["id"], "hello", "c1")
        sess = self.store.session(s["id"])
        text = self.runner.folder._call(sess, [], self.store.items(s["id"]), [], "[ligand memory] remember this")
        self.assertTrue(text)
        folds = [r for r in self.store.usage_rows(session=s["id"]) if r["kind"] == "fold"]
        self.assertEqual(len(folds), 1)
        self.assertIsNone(folds[0]["turn"])
        self.assertGreater(folds[0]["prompt_tokens"], 0)
        self.assertEqual(self.store.session(s["id"])["usage"]["by_kind"]["fold"]["calls"], 1)

    def test_failed_and_cut_off_calls(self):
        s = self.session()

        class Down:
            def stream(self, *a, **k):
                raise RuntimeError("down")
                yield
        self.runner.providers["stub"] = Down()
        with self.assertRaises(RuntimeError):
            list(self.runner.stream("turn", s["id"], None, "stub", [{"role": "user", "content": "x"}], []))
        self.assertEqual(self.store.usage_rows(session=s["id"]), [])   # never answered: nothing spent, no row
        self.runner.providers["stub"] = Stub()
        g = self.runner.stream("turn", s["id"], None, "stub", [{"role": "user", "content": "hi"}], [])
        next(g)
        g.close()   # interrupted mid-stream: a row with unknown (null) counts
        rows = self.store.usage_rows(session=s["id"])
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["prompt_tokens"])

    def test_api_usage_groups_and_filters(self):
        a, b = self.session(), self.session("quiet")
        self.run_turn(a["id"], "hello", "c1")
        self.run_turn(b["id"], "hello", "c2")
        # an old call on another day
        self.store.record_usage({"session": a["id"], "turn": None, "kind": "turn", "model": "stub",
                                 "connection": "stub", "started": "2026-01-02T03:04:05.000Z",
                                 "ended": "2026-01-02T03:04:06.000Z", **U.normalize({"prompt_tokens": 7,
                                                                                    "completion_tokens": 1})})
        code, r = self.req("GET", "/api/usage?group=model")
        self.assertEqual(code, 200, r)
        by = {g["key"]: g for g in r["groups"]}
        self.assertEqual(set(by), {"stub", "quiet"})
        self.assertEqual(by["quiet"]["connection"], "quiet")
        self.assertIsNone(by["quiet"]["prompt_tokens"])
        self.assertEqual(by["quiet"]["unreported"], by["quiet"]["calls"])
        self.assertEqual(r["totals"]["calls"], sum(g["calls"] for g in r["groups"]))
        code, r = self.req("GET", "/api/usage?group=day")
        self.assertEqual([g["key"] for g in r["groups"]][0], "2026-01-02")
        code, r = self.req("GET", "/api/usage?group=day&since=2026-01-01&until=2026-01-03")
        self.assertEqual([(g["key"], g["prompt_tokens"]) for g in r["groups"]], [("2026-01-02", 7)])
        code, r = self.req("GET", "/api/usage?group=session&since=2026-01-02T03:04:05Z&until=2026-01-02T03:04:06Z")
        self.assertEqual([(g["key"], g["handle"]) for g in r["groups"]], [(a["id"], a["handle"])])
        code, r = self.req("GET", f"/api/usage?group=session&session={b['id']}")
        self.assertEqual([g["key"] for g in r["groups"]], [b["id"]])
        self.assertEqual(self.req("GET", "/api/usage?group=week")[0], 400)
        self.assertEqual(self.req("GET", "/api/usage?since=yesterday")[0], 400)
        # an outside agent sees only sessions it is in
        code, r = self.req("GET", "/api/usage?group=session", key=self.okey)
        self.assertEqual((code, r["groups"], r["totals"]["calls"]), (200, [], 0))


if __name__ == "__main__":
    unittest.main()
