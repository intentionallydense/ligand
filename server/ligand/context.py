"""The Context section: what a session sends to its model, measured, and the human controls over it (docs/wire.md).

The breakdown comes from Runner.build(), the function that makes the real request: build() and render() tell a Trace
which section each piece of text they add belongs to. The total is measured on the finished messages, and whatever
nobody claimed (joins, role framing) is `other`, so the sections always add up to the real request.
"""
from __future__ import annotations

import hashlib
import json

from . import memory as M
from .store import now
from .tools import Ctx

SECTIONS = ("base", "house", "project", "tools", "recalls", "messages", "tool_results", "images", "notes", "other")
MSG_OVERHEAD = 16        # chars counted per message for its role and framing
RECALL_TEXT_MAX = 8_000   # chars; memories are sent with every request


# ---- measuring a request ---------------------------------------------------------------------------------------
def content_size(content) -> int:
    """Size of a message's content in chars (memory.text_size); an image counts as memory.IMAGE_CHARS, never its base64."""
    if isinstance(content, list):
        return sum(M.IMAGE_CHARS if p.get("type") == "image_url" else M.text_size(p.get("text") or "") for p in content)
    return M.text_size(content or "")


def call_size(c: dict) -> int:
    return len(c["id"]) + len(c["function"]["name"]) + len(c["function"]["arguments"])


def message_size(m: dict) -> int:
    return MSG_OVERHEAD + content_size(m.get("content")) + sum(call_size(c) for c in m.get("tool_calls") or [])


def tools_size(tools: list) -> int:
    return M.text_size(json.dumps(tools, ensure_ascii=False)) if tools else 0


def digest(messages: list, tools: list, model: str) -> str:
    return hashlib.sha256(json.dumps([model, tools, messages], ensure_ascii=False).encode("utf-8", "replace")).hexdigest()


def measure(messages: list, tools: list, model: str) -> dict:
    """Recorded with a turn call's usage, so its reported prompt_tokens can be compared with later requests. (It was
    `prompt_chars`, in real chars, until 12-15.)"""
    return {"prompt_bytes": sum(map(message_size, messages)) + tools_size(tools), "prompt_msgs": len(messages),
            "prompt_sha": digest(messages, tools, model)}


class Trace:
    """What build() put into a request, piece by piece."""

    def __init__(self):
        self.sections = dict.fromkeys(SECTIONS, 0)
        self.recalls: list[tuple[dict, int]] = []    # (recall, chars)
        self.elided: list[tuple[dict, int, int]] = []   # (tool_result item, chars sent, chars in full)
        self.timeline: list[dict] = []

    def add(self, section: str, content) -> None:
        if isinstance(content, list):
            for p in content:
                self.sections["images" if p.get("type") == "image_url" else section] += content_size([p])
        else:
            self.sections[section] += content_size(content)

    def recall(self, r: dict, msgs: list[dict]) -> None:
        n = sum(content_size(m["content"]) for m in msgs)
        self.sections["recalls"] += n
        self.recalls.append((r, n))
        self.timeline.append({**{k: r[k] for k in ("from_seq", "to_seq", "from_turn", "to_turn")},
                              "fidelity": "recall", "level": r["level"], "recall_id": r["id"]})

    def stretch(self, fidelity: str, items: list[dict], tn: dict) -> None:
        self.timeline.append({"from_seq": items[0]["seq"], "to_seq": items[-1]["seq"],
                              "from_turn": tn[items[0]["seq"]], "to_turn": tn[items[-1]["seq"]],
                              "fidelity": fidelity, "level": 0})

    def aside(self, it: dict, sent: int, full: int) -> None:
        self.elided.append((it, sent, full))


class _Off(Trace):
    """No tracing: the ordinary request."""
    def add(self, *a): pass
    def recall(self, *a): pass
    def stretch(self, *a): pass
    def aside(self, *a): pass


OFF = _Off()


def _share(parts: dict, total: int) -> dict:
    """Split `total` tokens in proportion to `parts`, in whole tokens that add up exactly (largest remainder)."""
    whole = sum(parts.values())
    if not whole:
        return dict.fromkeys(parts, 0)
    out = {k: v * total // whole for k, v in parts.items()}
    for k in sorted(parts, key=lambda k: -(parts[k] * total % whole))[:total - sum(out.values())]:
        out[k] += 1
    return out


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def recall_json(r: dict) -> dict:
    return {**{k: r.get(k) for k in ("id", "level", "from_seq", "to_seq", "from_turn", "to_turn", "text", "model")},
            "sha": sha(r["text"]), "edited": r.get("edited") or None, "edits": r.get("edits") or []}


def view(runner, session: dict) -> dict:
    """GET /context. Builds the request the model would get now (no model call) and sizes it."""
    st, sid, model = runner.store, session["id"], session["model"]
    tr = Trace()
    msgs, tools = runner.build(session, tr), runner.tool_schemas()
    tr.sections["tools"] = tools_size(tools)
    total = sum(map(message_size, msgs)) + tools_size(tools)
    last, lim = st.last_prompt(sid) or {}, runner.limits(session)
    reported, then, n = last.get("prompt_tokens"), last.get("prompt_bytes"), last.get("prompt_msgs") or 0
    tail = msgs[n:]
    # the request the provider counted, plus at most the model's own answer to it (not in that count): exact
    exact = bool(reported and then and len(tail) <= 1 and all(m["role"] == "assistant" and not m.get("tool_calls")
                                                              for m in tail)
                 and digest(msgs[:n], tools, model) == last.get("prompt_sha"))
    if exact:
        for m in tail:
            tr.sections["messages"] -= content_size(m["content"])
        total = then
    tr.sections["other"] += max(0, total - sum(tr.sections.values()))
    used = reported if exact else lim.tokens(total)
    ratio = used / total
    items = M.live(st.items(sid))
    after = ((session.get("memory") or {}).get("pass") or {}).get("after")
    standing = {r["id"] for r in M.split(items)[0]}
    tn = M.turn_numbers(items)
    cached = last.get("cached_tokens")
    sent = {r["id"]: n for r, n in tr.recalls}
    return {
        "used_tokens": used, "estimated": not exact, "limit": runner.context_limit(model),
        "budget": lim.budget, "fold_at_tokens": lim.high, "fold_to_tokens": lim.low,
        "sections": [{"key": k, "tokens": v} for k, v in _share(tr.sections, used).items()],
        "recalls": [{**recall_json(r), "active": r["id"] in sent,
                     "pending": bool(after is not None and r["seq"] > after and r["id"] in standing and r["id"] not in sent),
                     "tokens": round(sent.get(r["id"], sum(content_size(m["content"]) for m in M.exchange(r, items))) * ratio)}
                    for r in sorted((i for i in items if i["type"] == "recall"), key=lambda r: (r["from_seq"], r["level"]))],
        "timeline": tr.timeline,
        "elided": [{"call_id": it["call_id"], "seq": it["seq"], "tool": tool_of(items, it["call_id"]), "summary": it.get("summary") or "",
                    "bytes": it.get("bytes") or len((it.get("text") or "").encode()),
                    "path": None if it.get("spill_missing") else it.get("spill"), "restored": bool(it.get("restored")),
                    "tokens": round(now_ * ratio), "saved_tokens": round(max(0, full - now_) * ratio)}
                   for it, now_, full in tr.elided],
        "pins": [{"item_id": it["id"], "seq": it["seq"], "turn": tn[it["seq"]], "role": it["role"],
                  "tokens": round(M.text_size(it["text"]) * ratio)} for it in M.pinned(items)],
        "cache": {"hit_rate": round(cached / reported, 4), "cached_tokens": cached, "prompt_tokens": reported}
        if reported and cached is not None else None,
        "state": {k: v for k, v in ((session.get("memory") or {}).get("state") or {}).items() if k in ("text", "turn", "at")} or None,
        "folding": runner.folder.folding(sid), "last_fold_error": (session.get("memory") or {}).get("last_fold_error")}


def tool_of(items: list[dict], call_id: str) -> str | None:
    return next((i.get("tool") for i in reversed(items) if i["type"] == "tool_call" and i["call_id"] == call_id), None)


def _mark(me: dict) -> dict:
    return {"by": me["id"], "handle": me["handle"], "at": now()}


# ---- controls (the caller has checked that `me` is a human who can see a usable session) -----------------------------
def fold_now(runner, me: dict, sid: str) -> tuple[int, dict]:
    """The whole memory pass, on request: set old tool outputs aside, then fold and merge in the background. Decided
    under the runner's lock, which everything that starts a turn holds too."""
    st, folder = runner.store, runner.folder
    s0 = st.session(sid)
    if (s0.get("backend") or "native") != "native":
        return 409, {"error": "this backend keeps its own context window (fold-and-reseed isn't wired yet)",
                     "reason": "external_backend"}
    runner.warm(s0)
    with runner.lock:
        s = st.session(sid)
        if sid in runner.active:
            return 409, {"error": "the session is running; fold between turns", "reason": "running"}
        if sid in runner.held:
            return 409, runner.in_use(sid)
        if runner.jobs._backing_off(s):
            return 409, {"error": "the provider is rate limiting this session; try again later",
                         "reason": "rate_limited", "backoff_until": s.get("backoff_until")}
        if folder.folding(sid):
            return 409, {"error": "folding is already in progress", "reason": "folding"}
        items = M.live(st.items(sid))
        _, raw = M.split(items)
        cut, seen = runner.elision(items, raw, (s.get("memory") or {}).get("elide_to"))
        to = max(cut, sum(1 for i in items if M.is_user(i)) - runner.KEEP_TURNS)
        aside = []
        for it in raw:
            seen += M.is_user(it)
            if it["type"] == "tool_result" and seen <= to and (it.get("restored") or (
                    seen > cut and (len(it.get("text") or "") > runner.ELIDE_MIN or it.get("attachments")))):
                aside.append(it)
            elif M.is_user(it) and it.get("attachments") and cut < seen <= to:
                aside.append(it)   # its images
        work = folder.plan(sid, manual=True) is not None
        if not aside and not work:
            return 409, {"error": "nothing to fold: everything older than the last few turns is already folded",
                         "reason": "nothing_to_fold"}
        for it in items:
            if it.get("restored"):
                st.update_item(sid, it["id"], patch={"restored": None})
        if to > cut:
            st.update_memory(sid, {"elide_to": to})
        if work:
            folder.start_manual(sid)
        M.changed(st, sid, me["id"])
    return 202, {"folding": work, "set_aside": len(aside)}


def edit_recall(runner, me: dict, sid: str, rid: str, body: dict) -> tuple[int, dict]:
    """{text, base_sha}: replace a memory's text (null = the original again), keeping the original on the item."""
    st, text = runner.store, body.get("text")
    if "text" not in body or not (text is None or isinstance(text, str) and text.strip()):
        return 400, {"error": "text must be a non-empty string, or null for the original"}
    with runner.folder.lock, st.lock:   # a fold picks its work under the folder's lock, so none can start meanwhile
        if runner.folder.folding(sid):
            return 409, {"error": "memories are being folded; try again when that's done", "reason": "folding"}
        r = st.item(sid, rid)
        if not r or r["type"] != "recall":
            return 404, {"error": "no such memory"}
        if rid not in {x["id"] for x in M.split(M.live(st.items(sid)))[0]}:
            return 409, {"error": "this memory has been merged into a later one; edit that instead", "reason": "merged"}
        if body.get("base_sha") != sha(r["text"]):
            return 409, {"error": "the memory changed since you loaded it; reload and retry", "reason": "conflict",
                         "current": {"text": r["text"], "sha": sha(r["text"])}, "current_sha": sha(r["text"])}
        original = (r.get("edited") or {}).get("original_text", r["text"])
        new = original if text is None else text
        most = max(RECALL_TEXT_MAX, len(r["text"]), len(original))   # one that is longer already can still be edited
        if len(new) > most:
            return 400, {"error": f"text must be at most {most} chars", "reason": "too_long", "limit_chars": most}
        if new != r["text"]:
            if new == original:
                patch = {"text": new, "edited": None, "edits": [e for e in r.get("edits") or [] if e["recall_id"] != rid]}
            else:   # earlier editors stay on record, each with their latest edit
                patch = {"text": new, "edited": {**_mark(me), "original_text": original},
                         "edits": [e for e in M.edits(r) if e["recall_id"] != rid or e["by"] != me["id"]]}
            r = st.update_item(sid, rid, patch=patch)
            M.changed(st, sid, me["id"])
    return 200, {"recall": recall_json(r)}


def pin(runner, me: dict, sid: str, iid: str, on: bool) -> tuple[int, dict]:
    st = runner.store
    with st.lock:   # the size check and the write are one step
        it = st.item(sid, iid)
        if not it:
            return 404, {"error": "no such item"}
        if not on:
            if it.get("pinned"):
                st.update_item(sid, iid, patch={"pinned": None})
                M.changed(st, sid, me["id"])
            return 200, {"item_id": iid, "pinned": False}
        if it["type"] != "message" or it.get("role") not in ("user", "assistant"):
            return 400, {"error": "only user and assistant messages can be pinned", "reason": "not_a_message"}
        if not (it.get("text") or "").strip():
            return 400, {"error": "the message has no text to pin", "reason": "no_text"}
        if not M.live([it]):
            return 409, {"error": "this message isn't in the conversation (queued, cancelled or blocked)",
                         "reason": "not_sent"}
        if it["role"] == "assistant" and it["turn"] == runner.active_turn.get(sid):
            return 409, {"error": "this message may still be growing; pin it when the turn ends", "reason": "running"}
        if not it.get("pinned"):
            used, size = sum(map(M.pin_size, M.pinned(M.live(st.items(sid))))), M.pin_size(it)
            lim = runner.limits(st.session(sid))
            most = min(M.PIN_MAX_CHARS, lim.chars(lim.budget / 10))
            if used + size > most:
                return 413, {"error": f"pinned messages may take {most} chars in total: {used} are used and "
                                      f"this one needs {size}", "reason": "pins_full", "limit_chars": most,
                             "used_chars": used, "item_chars": size}
            st.update_item(sid, iid, patch={"pinned": _mark(me)})
            M.changed(st, sid, me["id"])
    return 200, {"item_id": iid, "pinned": True}


def restore(runner, me: dict, sid: str, call_id: str) -> tuple[int, dict]:
    """Send a set-aside tool output in full again, from the copy in the store. Its spill file isn't needed for that,
    but if it is gone the model must stop being pointed at it."""
    st = runner.store
    results = [i for i in st.items(sid) if i["type"] == "tool_result" and i.get("call_id") == call_id]
    if not results:
        return 404, {"error": "no such tool output"}
    missing = False
    if results[-1].get("spill"):   # the file is in the session user's home: only the worker can look
        r = runner.executor("spill_exists", {"path": results[-1]["spill"]}, Ctx(cwd="/"))
        missing = r.ok and r.text == "no"
    runner.warm(st.session(sid))
    with runner.folder.lock, st.lock:
        if runner.folder.folding(sid):
            return 409, {"error": "memories are being folded; try again when that's done", "reason": "folding"}
        s, tr = st.session(sid), Trace()
        runner.build(s, tr)   # what is set aside right now, by the code that does it
        it = next((i for i, *_ in tr.elided if i["call_id"] == call_id), None)
        items = M.live(st.items(sid))
        sel, raw = M.split(items)
        if not it:
            if sel and results[-1]["seq"] <= sel[-1]["to_seq"]:
                return 409, {"error": "this output has been folded into a memory, so it can't be put back; the agent can "
                                      "fetch it with session_recall", "reason": "folded"}
            return 409, {"error": "this output isn't set aside", "reason": "not_set_aside"}
        if missing and not it.get("spill_missing"):
            it = st.update_item(sid, it["id"], patch={"spill_missing": True})
        if not it.get("restored"):
            mark, lim = _mark(me), runner.limits(s)
            mem, images = s.get("memory") or {}, runner.supports_images(s["model"], refresh=False)
            rail, _, mem = runner.fit(s, items, mem, images)
            if mem.get("images_to"):
                mark["images_to"] = mem["images_to"]   # its images come back too, until the next cut
            for i in raw:
                if i["id"] == it["id"]:
                    i["restored"] = mark
            pics: list = []
            msgs = runner.compose(s, items, mem, rail, images, pics=pics)
            if sum(n for _, n in pics) > lim.images or lim.tokens(runner.chars(msgs) + tools_size(runner.tool_schemas())) > lim.rail:
                return 413, {"error": "there's no room for this output in full; fold first, then restore it",
                             "reason": "no_room", "limit_chars": lim.chars(lim.rail)}
            it = st.update_item(sid, it["id"], patch={"restored": mark})
        M.changed(st, sid, me["id"])
    return 200, {"call_id": call_id, "restored": True, "path": None if missing else it.get("spill"),
                 "path_missing": missing, "truncated": bool(it.get("body_ref"))}


def unrestore(runner, me: dict, sid: str, call_id: str) -> tuple[int, dict]:
    """Undo restore(): the output is set aside again. Fine to repeat."""
    st = runner.store
    with st.lock:
        results = [i for i in st.items(sid) if i["type"] == "tool_result" and i.get("call_id") == call_id]
        if not results:
            return 404, {"error": "no such tool output"}
        back = [i for i in results if i.get("restored")]
        for i in back:
            st.update_item(sid, i["id"], patch={"restored": None})
        if back:
            M.changed(st, sid, me["id"])
    return 200, {"call_id": call_id, "restored": False}
