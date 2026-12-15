"""OpenAICompat against a local fake OpenAI-style streaming server (no network, no real key)."""
import json
import os
import socket
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand.provider import OpenAICompat, ProviderError, RateLimited  # noqa: E402

SEEN = {}
MODE = {"m": "ok"}


def chunk(delta=None, finish=None, usage=None):
    c = {"choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}]}
    if usage:
        c = {"choices": [], "usage": usage}
    return f"data: {json.dumps(c)}\n\n".encode()


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        SEEN["headers"] = {k.lower(): v for k, v in self.headers.items()}
        SEEN["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if MODE["m"] == "429":
            self.send_response(429)
            self.send_header("Retry-After", "7")
            self.end_headers()
            return
        if MODE["m"] == "500":
            self.send_response(500)
            self.send_header("Content-Length", "4")
            self.end_headers()
            self.wfile.write(b"boom")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for c in [chunk({"reasoning_content": "think "}), chunk({"reasoning_content": "more"}),
                  chunk({"content": "Hi "}), chunk({"content": "there"}),
                  chunk({"tool_calls": [{"index": 0, "id": "call_a", "function": {"name": "bash", "arguments": '{"comm'}}]}),
                  chunk({"tool_calls": [{"index": 1, "id": "call_b", "function": {"name": "read_file", "arguments": '{"path":'}}]}),
                  chunk({"tool_calls": [{"index": 0, "function": {"arguments": 'and":"ls"}'}}]}),
                  chunk({"tool_calls": [{"index": 1, "function": {"arguments": '"x"}'}}]}),
                  chunk(finish="tool_calls"), chunk(usage={"prompt_tokens": 10, "completion_tokens": 5}),
                  b"data: [DONE]\n\n"]:
            self.wfile.write(c)
            self.wfile.flush()


class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        s = socket.socket(); s.bind(("127.0.0.1", 0)); cls.port = s.getsockname()[1]; s.close()
        cls.srv = HTTPServer(("127.0.0.1", cls.port), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        os.environ["FAKE_KEY"] = "sk-test"
        cls.p = OpenAICompat(f"http://127.0.0.1:{cls.port}/v1", "env:FAKE_KEY")

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_stream(self):
        MODE["m"] = "ok"
        out = list(self.p.stream("m1", [{"role": "user", "content": "hi"}], [{"type": "function"}], session_id="ses_X"))
        self.assertEqual("".join(v for k, v in out if k == "reasoning"), "think more")
        self.assertEqual("".join(v for k, v in out if k == "text"), "Hi there")
        calls = [v for k, v in out if k == "tool_call"]
        self.assertEqual(calls, [{"id": "call_a", "name": "bash", "arguments": '{"command":"ls"}'},
                                 {"id": "call_b", "name": "read_file", "arguments": '{"path":"x"}'}])
        self.assertEqual(out[-1], ("done", {"finish": "tool_calls", "usage": {"prompt_tokens": 10, "completion_tokens": 5}}))
        h = SEEN["headers"]
        self.assertEqual(h["user-agent"], "ligand/0.1")
        self.assertEqual(h["x-opencode-session"], "ses_X")
        self.assertEqual(h["authorization"], "Bearer sk-test")
        self.assertTrue(SEEN["body"]["stream"])
        self.assertEqual(SEEN["body"]["stream_options"], {"include_usage": True})   # else streams carry no usage

    def test_429(self):
        MODE["m"] = "429"
        with self.assertRaises(RateLimited) as cm:
            list(self.p.stream("m1", [], []))
        self.assertEqual(cm.exception.retry_after, 7.0)

    def test_500(self):
        MODE["m"] = "500"
        with self.assertRaises(ProviderError):
            list(self.p.stream("m1", [], []))


if __name__ == "__main__":
    unittest.main(verbosity=2)
