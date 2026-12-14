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
import threading

RAW_KEEP_CHARS = 100_000   # newest raw history kept verbatim (~25k tokens)
CHUNK_CHARS = 16_000       # raw history folded per level-1 recall (~4k tokens)
FANOUT = 6                 # recalls of one level merged into one of the next
KEEP_FINE = 2              # newest recalls of each level that are never merged
MAX_UNITS = 3              # fold work done per idle period
RESULT_CAP = 4_000         # a tool output counts (and is shown to the folding model) at most this long
RECALL_WORDS = {1: 350, 2: 500, 3: 600}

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


def _size(it: dict) -> int:
    if it["type"] == "message":
        return len(it.get("text") or "")
    if it["type"] == "tool_call":
        return len(json.dumps(it.get("args"), ensure_ascii=False)) + 40
    if it["type"] == "tool_result":
        return min(len(it.get("text") or ""), RESULT_CAP) + 40
    return 0


def select(recalls: list[dict]) -> list[dict]:
    """The coarsest recalls that tile the folded prefix: drop any recall inside a higher-level one."""
    keep = [r for r in recalls
            if not any(o is not r and o["level"] > r["level"] and o["from_seq"] <= r["from_seq"]
                       and r["to_seq"] <= o["to_seq"] for o in recalls)]
    return sorted(keep, key=lambda r: r["from_seq"])


def exchange(r: dict) -> list[dict]:
    return [{"role": "user", "content": f"[ligand memory] What do you remember from earlier in this session "
                                        f"(user turns {r['from_turn']}-{r['to_turn']})?"},
            {"role": "assistant", "content": r["text"]}]


def boundaries(items: list[dict]) -> list[int]:
    """Indexes of user messages where history can be cut: every earlier tool call already has its result."""
    out, pending = [], set()
    for i, it in enumerate(items):
        if it["type"] == "message" and it.get("role") == "user" and not pending and i > 0:
            out.append(i)
        if it["type"] == "tool_call":
            pending.add(it["call_id"])
        elif it["type"] == "tool_result":
            pending.discard(it["call_id"])
    return out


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


class Folder:
    def __init__(self, runner):
        self.runner = runner
        self.busy: set[str] = set()
        self.lock = threading.Lock()

    def kick(self, sid: str) -> None:
        """Run up to MAX_UNITS of folding for this session in the background (one folder per session)."""
        with self.lock:
            if sid in self.busy:
                return
            self.busy.add(sid)

        def run():
            try:
                for _ in range(MAX_UNITS):
                    if self.runner.busy(sid) or not self.fold_once(sid):
                        break
            except Exception as e:  # noqa: BLE001 - folding is best-effort; the raw history is still there
                self.runner.store.emit("memory.error", {"session": sid, "error": str(e)[:300]}, session=sid)
            finally:
                with self.lock:
                    self.busy.discard(sid)
        threading.Thread(target=run, daemon=True, name=f"fold-{sid}").start()

    # one unit of work: fold the oldest raw chunk, else merge the oldest run of same-level recalls
    def fold_once(self, sid: str) -> bool:
        st = self.runner.store
        session = st.session(sid)
        items = [it for it in st.items(sid) if not (it.get("queued") or it.get("cancelled"))]
        sel, raw = split(items)
        tn = turn_numbers(items)
        if sum(_size(it) for it in raw) > RAW_KEEP_CHARS + CHUNK_CHARS:
            cuts, acc, end = boundaries(raw), 0, None
            sizes = [_size(it) for it in raw]
            for b in cuts:
                acc = sum(sizes[:b])
                if acc >= CHUNK_CHARS:
                    end = b
                    break
            if end is not None and sum(sizes[end:]) >= RAW_KEEP_CHARS:
                chunk = raw[:end]
                a, b = tn[chunk[0]["seq"]], tn[chunk[-1]["seq"]]
                text = self._write(session, sel, chunk, L1_PROMPT.format(a=a, b=b, w=RECALL_WORDS[1]))
                if text:
                    self._store(session, 1, chunk[0]["seq"], chunk[-1]["seq"], a, b, text)
                    return True
                return False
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
                text = self._call(session, before, msgs, prompt)
                if text:
                    self._store(session, level + 1, group[0]["from_seq"], group[-1]["to_seq"], a, b, text)
                    return True
                return False
        return False

    def _write(self, session, before, chunk, prompt) -> str:
        msgs = self.runner.render(chunk, cut=None, result_cap=RESULT_CAP)
        return self._call(session, before, msgs, prompt)

    def _call(self, session, before, msgs, prompt) -> str:
        """The session's own model, its own system prompt and earlier memories, then the passage + request."""
        r = self.runner
        convo = [r.system_message(session)] + [m for x in before for m in exchange(x)] + msgs
        notes = (session.get("notes") or "").strip()
        if notes:
            prompt = f"(Your current session notes, for reference:\n{notes}\n)\n\n" + prompt
        if convo[-1]["role"] == "user":   # keep roles alternating for strict chat templates
            convo.append({"role": "assistant", "content": "(continuing)"})
        convo.append({"role": "user", "content": prompt})
        prov = r.providers[r.models[session["model"]]]
        out = ""
        for kind, val in prov.stream(session["model"], convo, [], session_id=session["id"] + "-memory"):
            if kind == "text":
                out += val
        return out.strip()

    def _store(self, session, level, from_seq, to_seq, a, b, text):
        st = self.runner.store
        turn = st.items(session["id"])[-1]["turn"]
        st.add_item(session["id"], turn, session["agent"], "recall",
                    {"level": level, "from_seq": from_seq, "to_seq": to_seq, "from_turn": a, "to_turn": b,
                     "text": text, "model": session["model"]})
