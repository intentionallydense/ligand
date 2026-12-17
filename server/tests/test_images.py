"""Image input: blob upload (sniffed, capped, auth'd), image attachments sent as OpenAI-style content parts only to
models that can see images, the view_image tool, and memory folding that never inlines base64."""
import base64
import json
import os
import shutil
import struct
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import media  # noqa: E402
from ligand import memory as M  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.provider import Stub  # noqa: E402
from ligand.server import serve  # noqa: E402
from ligand.store import Store  # noqa: E402


def free_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def png(w=3, h=2, ihdr_only=False):
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    raw = b"" if ihdr_only else b"".join(b"\x00" + b"\x10\x20\x30" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def jpeg(w, h):
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, h, w, 1) + b"\x01\x11\x00"
    return b"\xff\xd8\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00" + b"\x00" * 9 + sof + b"\xff\xd9"


class Media(unittest.TestCase):
    def test_sniff_and_dimensions(self):
        self.assertEqual(media.sniff(png()), "image/png")
        self.assertEqual(media.dimensions(png(), "image/png"), (3, 2))
        self.assertEqual(media.dimensions(jpeg(640, 480), media.sniff(jpeg(640, 480))), (640, 480))
        gif = b"GIF89a" + struct.pack("<HH", 17, 9) + b"\x00" * 10
        self.assertEqual((media.sniff(gif), media.dimensions(gif, "image/gif")), ("image/gif", (17, 9)))
        webp = b"RIFF\x00\x00\x00\x00WEBPVP8X" + b"\x00" * 8 + (99).to_bytes(3, "little") + (49).to_bytes(3, "little")
        self.assertEqual((media.sniff(webp), media.dimensions(webp, "image/webp")), ("image/webp", (100, 50)))
        self.assertIsNone(media.sniff(b"<svg xmlns='http://www.w3.org/2000/svg'/>"))
        with self.assertRaises(ValueError):
            media.check(b"%PDF-1.7 not an image")

    def test_vision_precedence(self):
        tmp = tempfile.mkdtemp()
        try:
            stub = Stub()
            stub.model_info = {"says-yes": {"id": "says-yes", "modalities": {"input": ["text", "image"]}},
                               "gpt-5-but-text": {"id": "gpt-5-but-text", "modalities": {"input": ["text"]}},
                               "go-mimes": {"id": "go-mimes", "modalities": {"input": ["text", "image/png"]}},   # Go's shape
                               "go-video": {"id": "go-video", "modalities": {"input": ["text", "video/mp4"]}}}
            r = Runner(Store(tmp), {"s": stub}, {}, model_meta=[
                {"id": "says-yes", "provider": "s"}, {"id": "gpt-5-but-text", "provider": "s"},
                {"id": "go-mimes", "provider": "s"}, {"id": "go-video", "provider": "s"},
                {"id": "kimi-k2.5", "provider": "s"}, {"id": "deepseek-v4.1-flash", "provider": "s"},
                {"id": "deepseek-v4.1-flash-override", "provider": "s", "vision": True},
                {"id": "claude-x", "provider": "s", "vision": False}], house_rules=os.path.join(tmp, "no-house-rules.md"))
            got = {m["id"]: r.supports_images(m["id"]) for m in r.model_list()}
            self.assertEqual(got, {"says-yes": True, "gpt-5-but-text": False, "go-mimes": True,
                                   "go-video": False, "kimi-k2.5": True,
                                   "deepseek-v4.1-flash": False, "deepseek-v4.1-flash-override": True,
                                   "claude-x": False})
        finally:
            shutil.rmtree(tmp)


class Images(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.work = tempfile.mkdtemp()
        cls.store = Store(cls.tmp)
        cls.human, cls.hkey = cls.store.add_participant("sylvia", "human", "Sylvia")
        cls.mica, cls.mkey = cls.store.add_participant("mica", "agent", "Mica")
        cls.other, cls.okey = cls.store.add_participant("other", "agent", "Other")
        cls.stub = Stub()
        meta = [{"id": "stub-eyes", "provider": "stub", "label": "Eyes", "vision": True},
                {"id": "stub", "provider": "stub", "label": "Stub"}]
        cls.runner = Runner(cls.store, {"stub": cls.stub}, {"stub-eyes": "stub", "stub": "stub"}, model_meta=meta, house_rules=os.path.join(cls.store.dir, "no-house-rules.md"))
        cls.port = free_port()
        cls.httpd = serve(cls.store, cls.runner, meta, "127.0.0.1", cls.port)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.store.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)
        shutil.rmtree(cls.work, ignore_errors=True)

    def raw(self, method, path, data=None, ctype=None, key=None):
        h = {"Authorization": f"Bearer {key or self.hkey}", "X-Ligand": "1"}
        if ctype:
            h["Content-Type"] = ctype
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method, headers=h, data=data)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def req(self, method, path, body=None, key=None):
        code, _, data = self.raw(method, path, json.dumps(body).encode() if body is not None else None,
                                 "application/json", key)
        return code, json.loads(data)

    def upload(self, data, filename="cat.png", declared="image/png", key=None):
        b = "XyZbOuNdArY"
        body = (f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
                f"Content-Type: {declared}\r\n\r\n").encode() + data + f"\r\n--{b}--\r\n".encode()
        code, _, out = self.raw("POST", "/api/blobs", body, f"multipart/form-data; boundary={b}", key)
        return code, json.loads(out)

    def session(self, model):
        code, s = self.req("POST", "/api/sessions", {"title": "t", "model": model,   # titled: no auto-title call in last_messages
                                                     "placement": {"kind": "tin", "path": self.work}})
        self.assertEqual(code, 201, s)
        return s

    def turn(self, sid, body):
        code, r = self.req("POST", f"/api/sessions/{sid}/input", body)
        self.assertEqual(code, 202, r)
        t0 = time.time()
        while self.runner.busy(sid) and time.time() - t0 < 10:
            time.sleep(0.05)
        self.assertFalse(self.runner.busy(sid))
        return self.store.items(sid)

    # ---- upload / serve ------------------------------------------------------------------------
    def test_upload_sniffs_content_not_declared_type(self):
        code, b = self.upload(png(), "cat.png", declared="text/plain")
        self.assertEqual(code, 201, b)
        self.assertEqual((b["mime"], b["name"], b["size"], b["width"], b["height"]), ("image/png", "cat.png", len(png()), 3, 2))
        self.assertTrue(b["blob_id"].startswith("blob_"))
        code, err = self.upload(b"<html><script>alert(1)</script></html>", "evil.png", declared="image/png")
        self.assertEqual(code, 415, err)
        # raw body works too
        code, _, out = self.raw("POST", "/api/blobs?name=raw.jpg", jpeg(10, 20), "image/jpeg")
        out = json.loads(out)
        self.assertEqual((code, out["mime"], out["width"], out["name"]), (201, "image/jpeg", 10, "raw.jpg"))
        # raw body bigger than the 2 MB JSON cap is fine on this route; a lying Content-Type is ignored
        code, _, out = self.raw("POST", "/api/blobs?name=big.png", png() + b"\0" * 3_000_000, "text/plain")
        self.assertEqual((code, json.loads(out)["mime"]), (201, "image/png"))
        code, _, out = self.raw("POST", "/api/blobs?name=x.png", b"GIF8 nope", "image/png")
        self.assertEqual(code, 415)

    def test_upload_size_cap(self):
        big = png() + b"\x00" * (media.UPLOAD_MAX + 1)
        code, err = self.upload(big)
        self.assertEqual(code, 413, err)

    def test_get_blob_auth(self):
        code, b = self.upload(png(5, 5), "m.png", key=self.mkey)
        self.assertEqual(code, 201)
        code, h, data = self.raw("GET", f"/api/blobs/{b['blob_id']}")
        self.assertEqual((code, data, h["Content-Type"]), (200, png(5, 5), "image/png"))
        self.assertIn("sandbox", ", ".join(h.get_all("Content-Security-Policy")))
        self.assertEqual(h["X-Content-Type-Options"], "nosniff")
        self.assertEqual(self.raw("GET", f"/api/blobs/{b['blob_id']}", key=self.mkey)[0], 200)   # uploader
        self.assertEqual(self.raw("GET", f"/api/blobs/{b['blob_id']}", key=self.okey)[0], 404)   # someone else
        self.assertEqual(self.raw("GET", f"/api/blobs/{b['blob_id']}", key="lgk_nope")[0], 401)
        # tool-output blobs (text) are never served as anything a browser would render
        ref = self.store.put_blob(b"<script>x</script>")
        code, h, _ = self.raw("GET", f"/api/blobs/{ref['blob_id']}")
        self.assertEqual((code, h["Content-Type"]), (200, "application/octet-stream"))
        self.assertTrue(h["Content-Disposition"].startswith("attachment"))
        # another agent can't attach an image it didn't upload
        from ligand.server import Api
        api = Api(self.store, self.runner, [])
        with self.assertRaises(ValueError):
            api.attachments(self.other, [{"blob_id": b["blob_id"]}])
        self.assertEqual(api.attachments(self.mica, [{"blob_id": b["blob_id"]}])[0]["mime"], "image/png")

    # ---- attachments -> provider ---------------------------------------------------------------
    def test_multimodal_model_gets_image_parts(self):
        _, b = self.upload(png(), "cat.png")
        s = self.session("stub-eyes")
        items = self.turn(s["id"], {"client_id": "c1", "text": "what is this?",
                                    "attachments": [{"blob_id": b["blob_id"], "name": "cat.png"}]})
        self.assertEqual(items[0]["attachments"], [{"blob_id": b["blob_id"], "name": "cat.png", "mime": "image/png",
                                                    "size": len(png()), "width": 3, "height": 2}])
        user = self.stub.last_messages[-1]
        self.assertEqual(user["role"], "user")
        self.assertEqual(user["content"], [
            {"type": "text", "text": M.stamp(self.store.items(s["id"])[0]) + "what is this?"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png()).decode()}}])
        self.assertIn("[saw 1 image(s)]", items[-1]["text"])
        # attachment-only message is allowed; unknown blobs are not
        items = self.turn(s["id"], {"client_id": "c2", "attachments": [{"blob_id": b["blob_id"], "name": "again.png"}]})
        self.assertEqual(self.stub.last_messages[-1]["content"][-1]["type"], "image_url")
        code, err = self.req("POST", f"/api/sessions/{s['id']}/input",
                             {"client_id": "c3", "text": "x", "attachments": [{"blob_id": "blob_" + "0" * 32}]})
        self.assertEqual(code, 400, err)

    def test_text_model_gets_placeholder_and_models_say_so(self):
        _, b = self.upload(png(), "cat.png")
        s = self.session("stub")
        self.turn(s["id"], {"client_id": "c1", "text": "look",
                            "attachments": [{"blob_id": b["blob_id"], "name": "cat.png"}]})
        self.assertEqual(self.stub.last_messages[-1]["content"], M.stamp(self.store.items(s["id"])[0]) + "look\n[image: cat.png — this model can't see images]")
        code, ms = self.req("GET", "/api/models")
        self.assertEqual({m["id"]: m["vision"] for m in ms["models"]}, {"stub-eyes": True, "stub": False})

    # ---- view_image ----------------------------------------------------------------------------
    def test_view_image(self):
        with open(os.path.join(self.work, "shot.png"), "wb") as f:
            f.write(png(4, 4))
        s = self.session("stub-eyes")
        items = self.turn(s["id"], {"client_id": "v1", "text": "view: shot.png"})
        res = next(i for i in items if i["type"] == "tool_result")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["attachments"][0]["mime"], "image/png")
        self.assertNotIn("base64", json.dumps(res))     # bytes live in the blob store, not in the item
        msgs = self.stub.last_messages
        roles = [m["role"] for m in msgs]
        self.assertEqual(roles[-3:], ["assistant", "tool", "user"])
        self.assertEqual(msgs[-1]["content"][1], {"type": "image_url", "image_url": {
            "url": "data:image/png;base64," + base64.b64encode(png(4, 4)).decode()}})
        self.assertIn("[saw 1 image(s)]", items[-1]["text"])
        # a follow-up message joins the injected image message instead of making two user messages in a row
        self.turn(s["id"], {"client_id": "v2", "text": "thanks"})
        roles = [m["role"] for m in self.stub.last_messages]
        self.assertFalse(any(a == b == "user" for a, b in zip(roles, roles[1:])), roles)

    def test_view_image_refusals(self):
        with open(os.path.join(self.work, "huge.png"), "wb") as f:
            f.write(png(9000, 10, ihdr_only=True))
        with open(os.path.join(self.work, "notes.txt"), "w") as f:
            f.write("not an image")
        s = self.session("stub-eyes")
        for name, want in (("huge.png", "9000x10 px"), ("notes.txt", "not a PNG"), ("nope.png", "can't read")):
            items = self.turn(s["id"], {"client_id": "r" + name, "text": f"view: {name}"})
            res = [i for i in items if i["type"] == "tool_result"][-1]
            self.assertFalse(res["ok"])
            self.assertIn(want, res["text"])
        s = self.session("stub")
        items = self.turn(s["id"], {"client_id": "t1", "text": "view: huge.png"})
        res = next(i for i in items if i["type"] == "tool_result")
        self.assertFalse(res["ok"])
        self.assertIn("can't see images", res["text"])

    # ---- memory --------------------------------------------------------------------------------
    def test_folding_and_old_turns_use_stubs(self):
        _, b = self.upload(png(), "cat.png")
        with open(os.path.join(self.work, "shot.png"), "wb") as f:
            f.write(png(4, 4))
        s = self.session("stub-eyes")
        self.turn(s["id"], {"client_id": "f1", "text": "see", "attachments": [{"blob_id": b["blob_id"],
                                                                              "name": "cat.png"}]})
        self.turn(s["id"], {"client_id": "f2", "text": "view: shot.png"})
        items = M.live(self.store.items(s["id"]))
        folded = self.runner.render(items, cut=None, result_cap=M.RESULT_CAP, text_cap=M.TEXT_CAP)
        dump = json.dumps(folded)
        self.assertNotIn("base64", dump)
        self.assertIn("see\\n[image: cat.png]", dump)
        self.assertIn("[image: shot.png]", dump)
        self.assertLess(sum(M._size(i) for i in items), 4 * M.IMAGE_CHARS)
        # once the turns are past the elision cut, the live prompt stubs them too
        live = self.runner.render(items, cut=2, images=True)
        self.assertNotIn("base64", json.dumps(live))
        self.assertLess(sum(M.sent_sizes(items, 2, 0, Runner.ELIDE_MIN)), sum(M.sent_sizes(items, 0, 0, Runner.ELIDE_MIN)))


if __name__ == "__main__":
    unittest.main()
