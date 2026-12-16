"""Model providers. One OpenAI-compatible streaming client (OpenCode Go and friends) and a stub for tests.

A provider's `stream(messages, tools, session_id)` yields tuples:
  ("text", str) | ("reasoning", str) | ("tool_call", {"id","name","arguments"}) | ("done", {"finish", "usage"})
Raises RateLimited(retry_after_seconds) on HTTP 429.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.request

USER_AGENT = "ligand/0.1"


class RateLimited(Exception):
    def __init__(self, retry_after: float):
        super().__init__(f"rate limited, retry after {retry_after}s")
        self.retry_after = retry_after


class ProviderError(Exception):
    pass


def stream_error(error) -> Exception:
    """The exception for an `error` sent as an event of a 200 stream: as if it had been an HTTP error, if that can be told."""
    e = error if isinstance(error, dict) else {"message": error}
    code, text = str(e.get("code") or ""), str(e.get("message") or e)[:500]
    kind = ", ".join(str(v)[:80] for v in (e.get("type"), e.get("code")) if v and str(v) not in text)
    if code == "429" or re.search(r"rate.?limit|too many requests|tokens per (?:minute|day)", f"{e.get('type')} {code} {text}", re.I):
        return RateLimited(60.0)
    return ProviderError(f"HTTP {code}: {text}" if re.fullmatch(r"[45]\d\d", code) else
                         f"error in the stream: {text}" + (f" ({kind})" if kind else ""))


def _read_key(spec: str) -> str:
    """spec: 'env:NAME' | 'file:/path' | 'secret:NAME' (tin's with-secret)."""
    kind, _, name = spec.partition(":")
    if kind == "env":
        return os.environ[name]
    if kind == "file":
        with open(name) as f:
            return f.read().strip()
    if kind == "secret":
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError(f"bad secret name {name!r}")
        out = subprocess.run(["with-secret", name, "--", "printenv", name],
                             capture_output=True, text=True, timeout=20)
        if out.returncode:
            raise ProviderError(f"with-secret {name} failed")
        return out.stdout.rstrip("\n")
    raise ValueError(f"bad key spec {spec!r}")


class OpenAICompat:
    def __init__(self, base_url: str, key_spec: str, timeout: float = 300):
        self.base_url = base_url.rstrip("/")
        self.key_spec = key_spec
        self.timeout = timeout
        self._key: str | None = None
        self.model_info: dict[str, dict] = {}   # id -> the provider's /models entry (modalities, if it says)

    def _headers(self, session_id: str | None) -> dict:
        if self._key is None:
            self._key = _read_key(self.key_spec)
        h = {"Authorization": f"Bearer {self._key}", "Content-Type": "application/json",
             "Accept": "text/event-stream", "User-Agent": USER_AGENT}
        if session_id:
            h["x-opencode-session"] = session_id
        return h

    def list_models(self) -> list[str]:
        req = urllib.request.Request(self.base_url + "/models", headers=self._headers(None))
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.load(r).get("data", [])
        self.model_info = {m["id"]: m for m in data}
        return [m["id"] for m in data]

    def stream(self, model: str, messages: list, tools: list, session_id: str | None = None):
        body = {"model": model, "messages": messages, "stream": True,
                "stream_options": {"include_usage": True}}
        if tools:
            body["tools"] = tools
        req = urllib.request.Request(self.base_url + "/chat/completions", data=json.dumps(body).encode(),
                                     headers=self._headers(session_id), method="POST")
        try:
            resp = urllib.request.urlopen(req, timeout=self.timeout)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                ra = e.headers.get("retry-after")
                raise RateLimited(float(ra) if ra and ra.replace(".", "").isdigit() else 60.0)
            raise ProviderError(f"HTTP {e.code}: {e.read()[:500].decode(errors='replace')}")
        calls: dict[int, dict] = {}
        finish, usage, whole = None, None, False
        with resp:
            for raw in resp:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    whole = True
                    break
                chunk = json.loads(data)
                if chunk.get("error"):
                    raise stream_error(chunk["error"])
                if chunk.get("usage"):
                    usage = chunk["usage"]
                for ch in chunk.get("choices") or []:
                    d = ch.get("delta") or {}
                    if d.get("reasoning_content"):
                        yield ("reasoning", d["reasoning_content"])
                    if d.get("content"):
                        yield ("text", d["content"])
                    for tc in d.get("tool_calls") or []:
                        c = calls.setdefault(tc.get("index", 0), {"id": "", "name": "", "arguments": ""})
                        c["id"] = tc.get("id") or c["id"]
                        fn = tc.get("function") or {}
                        c["name"] += fn.get("name") or ""
                        c["arguments"] += fn.get("arguments") or ""
                    finish = ch.get("finish_reason") or finish
        for i in sorted(calls):
            yield ("tool_call", calls[i])
        # broken_off: the stream ended without saying why, nor that it is over: the connection was lost
        yield ("done", {"finish": finish, "usage": usage, **({"broken_off": True} if not whole and finish is None else {})})


def pretty(model_id: str) -> str:
    out = []
    for part in model_id.replace("_", "-").split("-"):
        if part[:1].isdigit() or part[:1] == "v" and part[1:2].isdigit():
            out.append(part.upper() if part[0] == "v" else part)
        elif part in ("gpt", "glm", "hy4"):
            out.append(part.upper())
        else:
            out.append(part.capitalize())
    s = " ".join(out)
    return re.sub(r"(?<=\d) (?=\d)", ".", s)   # claude-haiku-5-5 -> Claude Haiku 5.5


def text_of(content) -> str:
    """The text of a message's content: a string, or OpenAI-style parts (images are skipped)."""
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if p.get("type") == "text")
    return content or ""


class Stub:
    """Deterministic fake model for tests: on a user message, runs one bash command taken from the text after
    'run:' (if any), then answers with the tool output; 'view:' calls view_image with the path after it.
    Otherwise echoes (and says how many images it was shown). The last request is kept in `last_messages`.
    Reports OpenAI-style usage (prompt = characters sent // 4, completion = characters produced // 4, plus
    details) unless usage=False."""

    last_messages: list = []

    def __init__(self, usage: bool = True):
        self.usage = usage

    def _usage(self, messages: list, produced: str):
        if not self.usage:
            return None
        p = sum(len(json.dumps(m)) for m in messages) // 4
        c = max(1, len(produced) // 4)
        return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c,
                "prompt_tokens_details": {"cached_tokens": p // 2},
                "completion_tokens_details": {"reasoning_tokens": 0}}

    def stream(self, model: str, messages: list, tools: list, session_id: str | None = None):
        self.last_messages = messages
        last = messages[-1]
        if messages[0]["role"] == "system" and messages[0]["content"].startswith("[ligand project-state]"):
            # the current file, minus lines naming a missing path, plus the last user request from the transcript
            body = text_of(last.get("content"))
            cur = body.split("\n", 1)[1].split("\n</current-file>", 1)[0]
            if cur == "(the file does not exist yet)":
                cur = "# Project state"
            missing = re.findall(r"^- `([^`]+)`", body.split("<missing-paths>", 1)[1].split("</missing-paths>")[0], re.M)
            keep = [ln for ln in cur.splitlines() if not any(m in ln for m in missing)]
            asks = re.findall(r"^USER: (.*)$", body, re.M)
            yield ("text", "\n".join(keep + ([f"- Recent: {asks[-1][:80]}"] if asks else [])))
            yield ("done", {"finish": "stop", "usage": None})
            return
        text = text_of(last.get("content"))
        if last["role"] == "user" and "view:" in text and "[ligand: image" not in text:
            yield ("tool_call", {"id": "call_v", "name": "view_image",
                                 "arguments": json.dumps({"path": text.split("view:", 1)[1].strip()})})
            yield ("done", {"finish": "tool_calls", "usage": self._usage(messages, "view_image")})
        elif last["role"] == "user" and "run:" in text:
            cmd = text.split("run:", 1)[1].strip()
            yield ("reasoning", "The user wants a command run.")
            yield ("text", "Running it.")
            yield ("tool_call", {"id": "call_1", "name": "bash", "arguments": json.dumps({"command": cmd})})
            yield ("done", {"finish": "tool_calls", "usage": self._usage(messages, "Running it." + cmd)})
        elif last["role"] == "tool":
            out = "Output: " + last["content"].strip()[:200]
            for part in ["Output: ", last["content"].strip()[:200]]:
                yield ("text", part)
            yield ("done", {"finish": "stop", "usage": self._usage(messages, out)})
        else:
            n = sum(1 for p in last.get("content") or [] if isinstance(p, dict) and p.get("type") == "image_url")
            for w in ("You ", "said: ", text) + ((f" [saw {n} image(s)]",) if n else ()):
                yield ("text", w)
            yield ("done", {"finish": "stop", "usage": self._usage(messages, "You said: " + text)})
