"""Rolling memory for long sessions.

Nothing is ever deleted: items stay in the store. Only what is *sent to the model* changes:

    system prompt
    recall exchanges   older history, folded into first-person memories ("what I remember from turns 3-9")
    raw tail           the most recent items, verbatim (old tool outputs elided to a file pointer)
    session notes      the agent's own notes, on the latest user message

Folding happens in small units after a turn ends, never as one cliff: the oldest raw stretch (~CHUNK_CHARS)
becomes a level-1 recall; FANOUT consecutive recalls of one level merge into one of the next level.
Each recall is written by the session's own model, in its own voice (after Connectome's context-manager:
a different model writing as the agent would corrupt the record). If that model is unavailable, folding
waits; it never falls back to another model. session_recall can always reach the original items.
"""
from __future__ import annotations

import json
import re
import threading

RAW_KEEP_CHARS = 100_000   # newest raw history kept verbatim (~25k tokens)
CHUNK_CHARS = 16_000       # raw history folded per level-1 recall (~4k tokens)
FANOUT = 6                 # recalls of one level merged into one of the next
KEEP_FINE = 2              # newest recalls of each level that are never merged
MAX_UNITS = 3              # fold work done per idle period (more when far over budget)
CATCHUP_UNITS = 12         # ... up to this many when the raw tail is over HARD_CHARS
HARD_CHARS = 300_000       # never send more raw history than this: older unfolded turns become a stub
LEDGER_PER_RECALL = 6_000  # verbatim user words carried with each recall (the user's requests never fade)
LEDGER_ITEM = 1_500
RESULT_CAP = 4_000         # a tool output counts (and is shown to the folding model) at most this long
RECALL_WORDS = {1: 350, 2: 500, 3: 600}
IMAGE_CHARS = 4_000        # an image shown to the model counts as this many chars (~1k tokens), never its base64
IMAGE_STUB_CHARS = 40      # ... and as "[image: name]" once elided

L1_PROMPT = (
    "[ligand memory] The part of our conversation above (user turns {a}-{b}) is about to leave your context. "
    "Write what you remember of it, in the first person, as your own memory. This text will stand in for "
    "that passage from now on, so include what you'd need to keep working: what was asked and why, what you "
    "did and found, decisions and their reasons, exact names, paths, numbers, commands and errors that "
    "matter, what the user prefers, and anything left unresolved. Concrete beats general. Don't address "
    "the user and don't use tools. Under {w} words.")
LN_PROMPT = (
    "[ligand memory] Above are {n} of your own memories of this session, oldest first (user turns {a}-{b}). "
    "Merge them into one memory, first person, that will replace them. Keep the concrete details that still "
    "matter (names, paths, numbers, decisions and why, the user's preferences, open problems); drop what "
    "was superseded or finished without consequence. Don't use tools. Under {w} words.")


def _images(it: dict, old: bool = False) -> int:
    return len(it.get("attachments") or []) * (IMAGE_STUB_CHARS if old else IMAGE_CHARS)


def _size(it: dict) -> int:
    if it["type"] == "message":
        return len(it.get("text") or "") + _images(it)
    if it["type"] == "tool_call":
        return len(json.dumps(it.get("args"), ensure_ascii=False)) + 40
    if it["type"] == "tool_result":
        return min(len(it.get("text") or ""), RESULT_CAP) + 40 + _images(it)
    if it["type"] == "notice" and it.get("kind") == "job":   # rendered to the model (background job ended)
        return len(it.get("text") or "")
    return 0


STUB_CHARS = 300          # an elided tool output is sent as a pointer of about this size
TEXT_CAP = 8_000          # message / tool-argument text shown to the folding model (the ledger keeps user words)


def sent_sizes(raw: list[dict], cut: int, offset: int, elide_min: int) -> list[int]:
    """Size of each raw item as it is actually sent: recent tool outputs in full, elided ones as a pointer.
    Mirrors Runner.render(); used for the hard cap so it bounds the real prompt."""
    out, seen = [], offset
    for it in raw:
        if it["type"] == "message" and it.get("role") == "user":
            seen += 1
        old = bool(cut and seen <= cut)
        if it["type"] == "tool_result":
            n = len(it.get("text") or it.get("summary") or "")
            out.append((STUB_CHARS if old and n > elide_min else n) + 40 + _images(it, old))
        elif it["type"] == "message":
            out.append(len(it.get("text") or "") + _images(it, old))
        else:
            out.append(_size(it))
    return out


def hard_cut(raw: list[dict], sizes: list[int]) -> int | None:
    """Where to start the raw tail when it exceeds HARD_CHARS. The cut snaps to a grid of CHUNK_CHARS of
    cumulative size and aims at 3/4 of the cap, so it moves in jumps and the prompt prefix stays cacheable."""
    total = sum(sizes)
    if total <= HARD_CHARS:
        return None
    target = total - int(HARD_CHARS * 0.75)
    grid = max(CHUNK_CHARS, HARD_CHARS // 4)
    snapped = -(-target // grid) * grid
    acc, pos = 0, []
    for s in sizes:
        pos.append(acc)
        acc += s
    for b in boundaries(raw):
        if pos[b] >= snapped:
            return b
    return None


def select(recalls: list[dict]) -> list[dict]:
    """The coarsest recalls that tile the folded prefix: drop any recall inside a higher-level one."""
    keep = [r for r in recalls
            if not any(o is not r and o["level"] > r["level"] and o["from_seq"] <= r["from_seq"]
                       and r["to_seq"] <= o["to_seq"] for o in recalls)]
    return sorted(keep, key=lambda r: r["from_seq"])


def exchange(r: dict, items: list[dict] | None = None) -> list[dict]:
    q = f"[ligand memory] What do you remember from earlier in this session (user turns {r['from_turn']}-{r['to_turn']})?"
    said = ledger(r, items) if items and not r.get("no_ledger") else ""
    if said:
        q += "\n(What the user wrote in those turns, verbatim, for reference:)\n" + said
    return [{"role": "user", "content": q}, {"role": "assistant", "content": r["text"]}]


def ledger(r: dict, items: list[dict]) -> str:
    """The user's own words in a recall's range, verbatim but capped: first and latest kept, middle elided."""
    tn = turn_numbers(items)
    us = [it for it in items if it["type"] == "message" and it.get("role") == "user"
          and r["from_seq"] <= it["seq"] <= r["to_seq"]]
    lines = []
    for it in us:
        t = " ".join([it.get("text") or ""] + [f"[image: {a.get('name')}]" for a in it.get("attachments") or []]).strip()
        lines.append(f"- (turn {tn[it['seq']]}) " + (t if len(t) <= LEDGER_ITEM else t[:LEDGER_ITEM] + " [...]"))
    out = "\n".join(lines)
    if len(out) <= LEDGER_PER_RECALL:
        return out
    head, tail, size = [lines[0]], [], len(lines[0])
    for ln in reversed(lines[1:]):
        if size + len(ln) > LEDGER_PER_RECALL:
            break
        tail.insert(0, ln)
        size += len(ln)
    return "\n".join(head + [f"- [... {len(lines) - 1 - len(tail)} more messages; session_recall finds them]"] + tail)


def boundaries(items: list[dict]) -> list[int]:
    """Indexes where history can be cut: before a user message, or between steps of a long turn (before an
    assistant message or a new tool call), wherever every earlier tool call already has its result. A call
    that never got a result (interrupted, crashed) counts as closed: render() closes it the same way."""
    answered = {it["call_id"] for it in items if it["type"] == "tool_result"}
    out, pending = [], set()
    for i, it in enumerate(items):
        if i > 0 and not pending and (it["type"] == "message" or
                                      (it["type"] == "tool_call" and items[i - 1]["type"] != "tool_call")):
            out.append(i)
        if it["type"] == "tool_call" and it["call_id"] in answered:
            pending.add(it["call_id"])
        elif it["type"] == "tool_result":
            pending.discard(it["call_id"])
    return out


def last_user_before(items: list[dict], seq: int) -> dict | None:
    u = None
    for it in items:
        if it["seq"] >= seq:
            break
        if it["type"] == "message" and it.get("role") == "user":
            u = it
    return u


def continuing(items: list[dict], first: dict, tn: dict) -> dict | None:
    """When a stretch starts mid-turn, the user message it continues (as a synthetic, verbatim reminder)."""
    if first["type"] == "message" and first.get("role") == "user":
        return None
    u = last_user_before(items, first["seq"])
    text = (u or {}).get("text", "")
    if len(text) > LEDGER_ITEM * 2:
        text = text[:LEDGER_ITEM * 2] + " [...]"
    return {"role": "user", "content": f"[ligand memory] (continuing user turn {tn.get(first['seq'], '?')}; "
                                       f"the request was, verbatim:)\n{text}"}


def split(items: list[dict]) -> tuple[list[dict], list[dict]]:
    """(selected recalls, raw items after them). `items` excludes queued/cancelled."""
    recalls = [it for it in items if it["type"] == "recall"]
    sel = select(recalls)
    covered = max((r["to_seq"] for r in sel), default=0)
    raw = [it for it in items if it["seq"] > covered and it["type"] != "recall"]
    return sel, raw


def turn_numbers(items: list[dict]) -> dict:
    n, out = 0, {}
    for it in items:
        if it["type"] == "message" and it.get("role") == "user":
            n += 1
        out[it["seq"]] = max(n, 1)
    return out


class FoldError(Exception):
    pass


class Folder:
    def __init__(self, runner):
        self.runner = runner
        self.busy: set[str] = set()
        self.lock = threading.Lock()

    def kick(self, sid: str) -> None:
        """Fold this session in the background: a few units, more when far over budget. One folder per session."""
        with self.lock:
            if sid in self.busy:
                return
            self.busy.add(sid)

        def run():
            try:
                for i in range(CATCHUP_UNITS):
                    if self.runner.busy(sid) or self.runner.store.closing.is_set():
                        break
                    if i >= MAX_UNITS and not self.over_hard(sid):
                        break
                    if not self.fold_once(sid):
                        break
            except Exception as e:  # noqa: BLE001 - folding is best-effort; the raw history is still there
                if self.runner.store.closing.is_set():
                    return   # shutting down, not a failed fold
                self.runner.store.emit("memory.error", {"session": sid, "error": str(e)[:300]}, session=sid)
            finally:
                with self.lock:
                    self.busy.discard(sid)
        self.runner.store.spawn(run, name=f"fold-{sid}")

    def over_hard(self, sid: str) -> bool:
        items = live(self.runner.store.items(sid))
        _, raw = split(items)
        cut, offset = self.runner.elision(items, raw)
        return sum(sent_sizes(raw, cut, offset, self.runner.ELIDE_MIN)) > HARD_CHARS

    # one unit of work: fold the oldest raw stretch, else merge the oldest run of same-level recalls
    def fold_once(self, sid: str) -> bool:
        st = self.runner.store
        session = st.session(sid)
        items = live(st.items(sid))
        sel, raw = split(items)
        tn = turn_numbers(items)
        sizes = [_size(it) for it in raw]
        if sum(sizes) > RAW_KEEP_CHARS + CHUNK_CHARS:
            end, acc = None, 0
            for b in boundaries(raw):   # the first cut past CHUNK_CHARS, so chunks stay bounded
                acc = sum(sizes[:b])
                if acc >= CHUNK_CHARS:
                    end = b
                    break
            if end is not None and sum(sizes[end:]) >= RAW_KEEP_CHARS:
                chunk = raw[:end]
                a, b = tn[chunk[0]["seq"]], tn[chunk[-1]["seq"]]
                lead = continuing(items, chunk[0], tn)
                msgs = ([lead] if lead else []) \
                    + self.runner.render(chunk, cut=None, result_cap=RESULT_CAP, text_cap=TEXT_CAP)
                text = self._call(session, sel, items, msgs, L1_PROMPT.format(a=a, b=b, w=RECALL_WORDS[1]))
                return self._store(sid, 1, chunk[0]["seq"], chunk[-1]["seq"], a, b, text, expect_first=chunk[0]["seq"])
        for level in sorted({r["level"] for r in sel}):
            run: list[dict] = []
            for r in sel:   # oldest consecutive run of this level
                if r["level"] == level:
                    run.append(r)
                elif run:
                    break
            if len(run) >= FANOUT + KEEP_FINE:
                group = run[:FANOUT]
                a, b = group[0]["from_turn"], group[-1]["to_turn"]
                before = [r for r in sel if r["to_seq"] < group[0]["from_seq"]]
                msgs = [m for r in group for m in exchange(r)]
                prompt = LN_PROMPT.format(n=len(group), a=a, b=b, w=RECALL_WORDS.get(level + 1, 600))
                text = self._call(session, before, items, msgs, prompt)
                return self._store(sid, level + 1, group[0]["from_seq"], group[-1]["to_seq"], a, b, text,
                                   expect_group=[r["id"] for r in group])
        return False

    def _call(self, session, before, items, msgs, prompt) -> str:
        """The session's own model, its own system prompt and earlier memories, then the passage + request.
        (No session notes here: they describe the present and would leak later facts into an older memory.)"""
        r = self.runner
        convo = [r.system_message(session)] + [m for x in before for m in exchange(x, items)] + msgs
        if convo[-1]["role"] == "user":   # keep roles alternating for strict chat templates
            convo.append({"role": "assistant", "content": "(continuing)"})
        for attempt in range(2):
            ask = prompt if attempt == 0 else prompt + " Reply with the memory as plain text only."
            out = complete(r, "fold", session, session["model"], convo + [{"role": "user", "content": ask}],
                           session["id"] + "-memory")
            if out:
                return out
        raise FoldError("the model returned an empty memory twice")

    def _store(self, sid, level, from_seq, to_seq, a, b, text, expect_first=None, expect_group=None) -> bool:
        """Store a recall if the history it was made from is still the current one (no double folds)."""
        st = self.runner.store
        items = live(st.items(sid))
        sel, raw = split(items)
        if expect_first is not None and (not raw or raw[0]["seq"] != expect_first):
            return False
        if expect_group is not None and not set(expect_group) <= {r["id"] for r in sel}:
            return False
        ended = [it for it in items if it["type"] != "recall"]
        st.add_item(sid, ended[-1]["turn"], st.session(sid)["agent"], "recall",
                    {"level": level, "from_seq": from_seq, "to_seq": to_seq, "from_turn": a, "to_turn": b,
                     "text": text, "model": st.session(sid)["model"]})
        return True


def complete(runner, kind: str, session: dict, model: str, msgs: list, session_id: str) -> str:
    """One tool-less model call through runner.stream (usage is recorded under `kind`); the reply text with
    any <think> reasoning removed."""
    out = ""
    for ev, val in runner.stream(kind, session["id"], None, model, msgs, [], session_id=session_id):
        if ev == "text":
            out += val
    out = re.sub(r"<think>.*?</think>", "", out, flags=re.S)
    if "</think>" in out:          # reasoning with only a closing tag (some served reasoning models)
        out = out.rsplit("</think>", 1)[1]
    return re.sub(r"<think>.*\Z", "", out, flags=re.S).strip()   # unclosed: cut off mid-thought


def live(items: list[dict]) -> list[dict]:
    return [it for it in items if not (it.get("queued") or it.get("cancelled") or it.get("hook_blocked"))]
