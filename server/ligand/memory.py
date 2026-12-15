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

People steer it from the Context section (context.py): "Fold now" runs the whole pass below the thresholds; a pinned
message stays verbatim next to the recall that covers it; an edited recall is marked as edited, also once merged.
"""
from __future__ import annotations

import difflib
import itertools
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
PIN_MAX_CHARS = 40_000     # all pinned messages of a session together (they count toward HARD_CHARS too)
CHANGES_MAX = 1_200        # what people changed in a recall is spelled out to the model up to this many chars
PIN_OVERHEAD = 250         # framing sent with one pinned message
NOW_MIN_CHARS = CHUNK_CHARS // 4   # "Fold now" leaves less raw history than this alone (a recall would be no smaller)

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


def is_user(it: dict) -> bool:
    return it["type"] == "message" and it.get("role") == "user"


def notice_text(it: dict) -> str | None:
    """What the model is told by a notice (as a message from ligand), or None: most are for people only."""
    if it["type"] == "notice" and it.get("kind") == "job":   # a background job ended
        return f"[ligand job notice] {it.get('text') or ''}"
    if it["type"] == "notice" and it.get("kind") == "sandbox":   # a person switched the sandbox on or off (switch.py)
        return f"[ligand sandbox notice] {it.get('model_text') or it.get('text') or ''}"
    if it["type"] == "notice" and it.get("kind") == "late":   # something came in during the last answer (loop._run)
        return f"[ligand] {it.get('text') or ''}"
    return None


def _images(it: dict, old: bool = False) -> int:
    return len(it.get("attachments") or []) * (IMAGE_STUB_CHARS if old else IMAGE_CHARS)


def _size(it: dict) -> int:
    if it["type"] == "message":
        return len(it.get("text") or "") + _images(it)
    if it["type"] == "tool_call":
        return len(json.dumps(it.get("args"), ensure_ascii=False)) + 40
    if it["type"] == "tool_result":
        return min(len(it.get("text") or ""), RESULT_CAP) + 40 + _images(it)
    return len(notice_text(it) or "")


STUB_CHARS = 300          # an elided tool output is sent as a pointer of about this size
TEXT_CAP = 8_000          # message / tool-argument text shown to the folding model (the ledger keeps user words)


def sent_sizes(raw: list[dict], cut: int, offset: int, elide_min: int) -> list[int]:
    """Size of each raw item as it is actually sent: recent tool outputs in full, elided ones as a pointer.
    Mirrors Runner.render(); used for the hard cap so it bounds the real prompt."""
    out, seen = [], offset
    for it in raw:
        if it["type"] == "message" and it.get("role") == "user":
            seen += 1
        old = bool(cut and seen <= cut) and not it.get("restored")
        if it["type"] == "tool_result":
            n = len(it.get("text") or it.get("summary") or "")
            out.append((STUB_CHARS if old and n > elide_min else n) + 40 + _images(it, old))
        elif it["type"] == "message":
            out.append(len(it.get("text") or "") + _images(it, old))
        else:
            out.append(_size(it))
    return out


def load(items: list[dict], raw: list[dict], cut: int, offset: int, elide_min: int) -> tuple[list[int], int]:
    """(size of each raw item as sent, size of every pinned message). Pinned messages are sent wherever the raw tail
    starts, so their text counts in the second number only."""
    sizes = [max(0, n - len(it["text"])) if it.get("pinned") and it["type"] == "message" else n
             for it, n in zip(raw, sent_sizes(raw, cut, offset, elide_min))]
    return sizes, sum(map(pin_size, pinned(items)))


def hard_cut(raw: list[dict], sizes: list[int], pins: int = 0) -> int | None:
    """Where to start the raw tail when it exceeds HARD_CHARS. The cut snaps to a grid of CHUNK_CHARS of
    cumulative size and aims at 3/4 of the cap, so it moves in jumps and the prompt prefix stays cacheable.
    `pins`: what the pinned messages take of the cap."""
    total = sum(sizes) + pins
    if total <= HARD_CHARS:
        return None
    target = total - int(HARD_CHARS * 0.75)
    grid = max(CHUNK_CHARS, HARD_CHARS // 4)
    snapped = -(-target // grid) * grid
    acc, pos = 0, []
    for s in sizes:
        pos.append(acc)
        acc += s
    bounds = boundaries(raw)
    for b in bounds:
        if pos[b] >= snapped:
            return b
    return bounds[-1] if bounds else None   # the newest step alone is over the target: send just that


def select(recalls: list[dict]) -> list[dict]:
    """The coarsest recalls that tile the folded prefix: drop any recall inside a higher-level one."""
    keep = [r for r in recalls
            if not any(o is not r and o["level"] > r["level"] and o["from_seq"] <= r["from_seq"]
                       and r["to_seq"] <= o["to_seq"] for o in recalls)]
    return sorted(keep, key=lambda r: r["from_seq"])


def exchange(r: dict, items: list[dict] | None = None) -> list[dict]:
    q = f"[ligand memory] What do you remember from earlier in this session (user turns {r['from_turn']}-{r['to_turn']})?"
    own = [e for e in edits(r) if e["recall_id"] == r.get("id")]
    if own:
        q += (f"\n(Note: {names(own)} edited this memory, last on {own[-1]['at'][:10]}. {changes(r)} Those words are theirs, "
              "not yours: take them as something they told you, and say so if asked where you know it from.)")
    merged = [e for e in edits(r) if e not in own]
    if merged:
        q += f"\n(Note: merged from memories that {names(merged)} had edited.)"
    said = ledger(r, items) if items and not r.get("no_ledger") else ""
    if said:
        q += "\n(What the user wrote in those turns, verbatim, for reference:)\n" + said
    return [{"role": "user", "content": q}, {"role": "assistant", "content": r["text"]}]


def changes(r: dict) -> str:
    """What people changed in an edited recall, in words. Without it the model takes their lines for its own."""
    old, new = (((r.get("edited") or {}).get("original_text") or "").split(), r["text"].split())
    if old == new:
        return "They changed only its spacing."
    said = []
    for op, a, b, c, d in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        was, now_ = " ".join(old[a:b]), " ".join(new[c:d])
        if op == "insert":
            said.append(f'they added "{now_}"')
        elif op == "delete":
            said.append(f'they removed "{was}"')
        elif op == "replace":
            said.append(f'they changed "{was}" to "{now_}"')
    out = "; ".join(said)
    if len(out) > CHANGES_MAX:
        return "They rewrote much of it."
    return out[0].upper() + out[1:] + "."


def edits(r: dict) -> list[dict]:
    """Every human edit a recall carries, oldest first: its own (each person's latest; the last one is `edited`) and
    those of the memories it was merged from."""
    own = r.get("edited")
    return (r.get("edits") or []) + ([{**{k: own.get(k) for k in ("by", "handle", "at")}, "recall_id": r["id"]}] if own else [])


def names(marks: list[dict]) -> str:
    return ", ".join(dict.fromkeys(e.get("handle") or "a person" for e in marks))


def pinned(items: list[dict]) -> list[dict]:
    return [it for it in items if it.get("pinned") and it["type"] == "message"]


def _pin_text(it: dict) -> str:
    return " ".join([it["text"]] + [f"[image: {a.get('name')}]" for a in it.get("attachments") or []])


def pin_size(it: dict) -> int:
    return len(_pin_text(it)) + PIN_OVERHEAD


def pin_exchange(it: dict, turn: int) -> list[dict]:
    """A pinned message whose stretch is no longer sent verbatim, in its own role and with its turn number."""
    if it["role"] == "user":
        return [{"role": "user", "content": f"[ligand memory] (Pinned message from user turn {turn}, verbatim:)\n"
                                            + _pin_text(it)},
                {"role": "assistant", "content": "(noted)"}]
    return [{"role": "user", "content": f"[ligand memory] (Pinned: what you wrote in user turn {turn}, verbatim, "
                                        "follows.)"},
            {"role": "assistant", "content": it["text"]}]


def remembered(recalls: list[dict], items: list[dict], trace=None) -> list[dict]:
    """The recalls as the model sees them, each followed by the pinned messages from its range."""
    tn, pins, out = turn_numbers(items), pinned(items), []
    for r in recalls:
        ex = exchange(r, items)
        out += ex
        if trace:
            trace.recall(r, ex)
        out += pin_messages([p for p in pins if r["from_seq"] <= p["seq"] <= r["to_seq"]], tn, trace)
    return out


def pin_messages(pins: list[dict], tn: dict, trace=None) -> list[dict]:
    out = [m for p in pins for m in pin_exchange(p, tn[p["seq"]])]
    if trace:
        for m in out:
            trace.add("messages", m["content"])
    return out


def ledger(r: dict, items: list[dict]) -> str:
    """The user's own words in a recall's range, verbatim but capped: first and latest kept, middle elided."""
    tn = turn_numbers(items)
    us = [it for it in items if it["type"] == "message" and it.get("role") == "user"
          and r["from_seq"] <= it["seq"] <= r["to_seq"]]
    lines = []
    for it in us:
        if it.get("pinned"):
            lines.append(f"- (turn {tn[it['seq']]}) [pinned: in full below]")
            continue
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


def continuing(items: list[dict], first: dict, tn: dict, before: list[dict]) -> dict | None:
    """When a stretch starts mid-turn, the user message it continues (as a synthetic, verbatim reminder). `before`:
    the messages ahead of it in this request; if they hold that message as a pin, it isn't repeated."""
    if is_user(first) or notice_text(first):   # a user-side message either way
        return None
    u = last_user_before(items, first["seq"])
    if u and u.get("pinned") and pin_exchange(u, tn[u["seq"]])[0] in before:
        return {"role": "user", "content": f"[ligand memory] (continuing user turn {tn.get(first['seq'], '?')}; the "
                                           f"request was the pinned message from user turn {tn[u['seq']]}, above.)"}
    text = (u or {}).get("text", "")
    if len(text) > LEDGER_ITEM * 2:
        text = text[:LEDGER_ITEM * 2] + " [...]"
    return {"role": "user", "content": f"[ligand memory] (continuing user turn {tn.get(first['seq'], '?')}; "
                                       f"the request was, verbatim:)\n{text}"}


def split(items: list[dict]) -> tuple[list[dict], list[dict]]:
    """(selected recalls, raw items after them). `items` excludes queued/cancelled."""
    recalls = [it for it in items if it["type"] == "recall"]
    sel = select(recalls)
    end = covered(sel)
    raw = [it for it in items if it["seq"] > end and it["type"] != "recall"]
    return sel, raw


def turn_numbers(items: list[dict]) -> dict:
    n, out = 0, {}
    for it in items:
        if it["type"] == "message" and it.get("role") == "user":
            n += 1
        out[it["seq"]] = max(n, 1)
    return out


def covered(sel: list[dict]) -> int:
    return max((r["to_seq"] for r in sel), default=0)


def raw_keep(items: list[dict], sel: list[dict]) -> int:
    """Raw history automatic folding leaves verbatim; pinned messages from folded stretches use up part of it."""
    end = covered(sel)
    held = sum(pin_size(p) for p in pinned(items) if p["seq"] <= end)
    return max(RAW_KEEP_CHARS // 2, RAW_KEEP_CHARS - held)


def fold_headroom(items: list[dict]) -> int:
    """Chars of raw history that still fit before automatic folding starts (0 or less: it is due). See Folder.plan."""
    sel, raw = split(items)
    sizes = [_size(it) for it in raw]
    first = next((n for n in (sum(sizes[:b]) for b in boundaries(raw)) if n >= CHUNK_CHARS), CHUNK_CHARS)
    return raw_keep(items, sel) + first - sum(sizes)


def changed(store, sid: str, actor: str | None = None) -> None:
    """SSE: GET /context would answer differently now."""
    store.emit("context.updated", {"session_id": sid}, session=sid, actor=actor)


def safe_error(e: Exception) -> str:
    """Why a fold failed, for session.memory.last_fold_error: never the provider's own words (they may quote anything)."""
    if isinstance(e, FoldError):
        return str(e)
    if type(e).__name__ == "RateLimited":
        return "the provider is rate limiting this session"
    code = re.match(r"HTTP (\d{3})\b", str(e)) if type(e).__name__ == "ProviderError" else None
    return f"the provider answered with an error (HTTP {code.group(1)})" if code else \
        f"the model call failed ({type(e).__name__})"


class FoldError(Exception):
    pass


class Folder:
    def __init__(self, runner):
        self.runner = runner
        self.busy: set[str] = set()      # sessions with a folding thread (it may only be checking)
        self.working: set[str] = set()   # ... that is writing a memory now
        self.manual: set[str] = set()    # sessions whose "Fold now" isn't finished (a turn may interrupt it)
        self.lock = threading.RLock()    # taken after the runner's lock and before the store's

    def folding(self, sid: str) -> bool:
        with self.lock:
            return sid in self.working or (sid in self.manual and sid in self.busy)

    def start_manual(self, sid: str) -> None:
        """Run the whole pass now. If a turn cuts in, it carries on when the session is idle again."""
        with self.lock:
            self.manual.add(sid)
        self.kick(sid)   # if a thread is just checking for work, it sees `manual` before it goes

    def kick(self, sid: str) -> None:
        """Fold this session in the background: a few units, more when far over budget. One folder per session."""
        with self.lock:
            if sid in self.busy:
                return
            self.busy.add(sid)
        st = self.runner.store

        def run():
            asked = False
            try:
                for i in itertools.count():   # every unit leaves less raw history or fewer memories, so it ends
                    if self._blocked(sid):
                        break
                    manual = sid in self.manual
                    asked = asked or manual
                    if not manual and i >= MAX_UNITS and (i >= CATCHUP_UNITS or not self.over_hard(sid)):
                        break
                    if not self.fold_once(sid, manual):
                        if manual:
                            self.manual.discard(sid)
                        break
            except Exception as e:  # noqa: BLE001 - folding is best-effort; the raw history is still there
                self.manual.discard(sid)
                if st.closing.is_set():
                    return   # shutting down, not a failed fold
                st.update_memory(sid, {"last_fold_error": safe_error(e)})
                st.emit("memory.error", {"session": sid, "error": str(e)[:300]}, session=sid)
            finally:
                with self.lock:
                    self.busy.discard(sid)
                    worked = asked or sid in self.working
                    self.working.discard(sid)
                    again = sid in self.manual
                if not st.closing.is_set():
                    if worked:   # `folding` is false again
                        changed(st, sid)
                    if again and not self._blocked(sid):
                        self.kick(sid)
                    elif again:
                        self.runner.jobs.ensure_watcher()   # see parked()
        st.spawn(run, name=f"fold-{sid}")

    def parked(self) -> list[str]:
        """Sessions whose "Fold now" was cut short and which nothing is working on: a turn that ended in a rate limit
        doesn't kick(). The jobs watcher calls resume() on them."""
        return [sid for sid in list(self.manual) if sid not in self.busy and sid not in self.runner.active]

    def resume(self, sid: str) -> None:
        """Carry on a parked pass, once the backoff is over."""
        if self.runner.store.session(sid).get("state") == "ended":
            self.manual.discard(sid)
        elif not self._blocked(sid):
            self.kick(sid)

    def _blocked(self, sid: str) -> bool:
        r = self.runner
        s = r.store.session(sid)
        return r.busy(sid) or r.store.closing.is_set() or s.get("state") == "ended" or r.jobs._backing_off(s)

    def over_hard(self, sid: str) -> bool:
        items = live(self.runner.store.items(sid))
        sel, raw = split(items)
        cut, offset = self.runner.elision(items, raw, self.runner.store.session(sid))
        sizes, pins = load(items, raw, cut, offset, self.runner.ELIDE_MIN)
        recalls = sum(len(m["content"]) for r in sel for m in exchange(r, items))
        return sum(sizes) + pins + recalls > HARD_CHARS

    def plan(self, sid: str, manual: bool = False) -> dict | None:
        """The next unit of work: merge the oldest run of same-level recalls if there are enough, else fold the oldest
        raw stretch. Merging goes first, so a long backlog never puts more than FANOUT + KEEP_FINE recalls of a level
        into a request (nothing else limits what they take).
        manual ("Fold now"): don't wait for the thresholds, but leave the last KEEP_TURNS user turns alone."""
        items = live(self.runner.store.items(sid))
        sel, raw = split(items)
        unit = {"items": items, "sel": sel}
        group = self._mergeable(sel, FANOUT)
        if group:
            return {**unit, "group": group}
        sizes = [_size(it) for it in raw]
        total, pos, acc = sum(sizes), [], 0
        for s in sizes:
            pos.append(acc)
            acc += s
        bounds = boundaries(raw)
        if manual:
            users = [i for i, it in enumerate(raw) if is_user(it)]
            stop = users[-self.runner.KEEP_TURNS] if len(users) >= self.runner.KEEP_TURNS else 0
            usable = [b for b in bounds if b <= stop]
            if usable and pos[usable[-1]] >= NOW_MIN_CHARS:
                last = usable[-1]
                end = next((b for b in usable if pos[b] >= CHUNK_CHARS), last)
                if pos[last] - pos[end] < NOW_MIN_CHARS:   # don't leave a crumb
                    end = last
                return {**unit, "chunk": raw[:end]}
        keep = raw_keep(items, sel)
        if total > keep + CHUNK_CHARS:
            end = next((b for b in bounds if pos[b] >= CHUNK_CHARS), None)   # so chunks stay bounded
            if end is not None and total - pos[end] >= keep:
                return {**unit, "chunk": raw[:end]}
        group = self._mergeable(sel, min(FANOUT, max(2, FANOUT // 2))) if manual else None
        return {**unit, "group": group} if group else None

    @staticmethod
    def _mergeable(sel: list[dict], fewest: int) -> list[dict] | None:
        for level in sorted({r["level"] for r in sel}):
            run: list[dict] = []
            for r in sel:   # oldest consecutive run of this level
                if r["level"] == level:
                    run.append(r)
                elif run:
                    break
            if len(run) >= fewest + KEEP_FINE:
                return run[:min(FANOUT, len(run) - KEEP_FINE)]
        return None

    def fold_once(self, sid: str, manual: bool = False) -> bool:
        with self.lock:   # picked and marked in one step: no memory is edited while it is being merged
            unit = self.plan(sid, manual)
            if not unit:
                return False
            fresh = sid not in self.working
            self.working.add(sid)
        try:
            if fresh:
                changed(self.runner.store, sid)
            return self._fold(sid, unit)
        finally:
            with self.lock:
                if sid not in self.busy:   # called directly, not by kick()
                    self.working.discard(sid)

    def _fold(self, sid: str, unit: dict) -> bool:
        session, items, sel = self.runner.store.session(sid), unit["items"], unit["sel"]
        tn = turn_numbers(items)
        if "chunk" in unit:
            chunk = unit["chunk"]
            a, b = tn[chunk[0]["seq"]], tn[chunk[-1]["seq"]]
            lead = continuing(items, chunk[0], tn, remembered(sel, items))   # what _call() puts before it
            msgs = ([lead] if lead else []) \
                + self.runner.render(chunk, cut=None, result_cap=RESULT_CAP, text_cap=TEXT_CAP)
            prompt = L1_PROMPT.format(a=a, b=b, w=RECALL_WORDS[1])
            pins = [f"{'the user' if is_user(p) else 'you'} wrote in turn {tn[p['seq']]}" for p in pinned(chunk)]
            if pins:
                prompt += (" Pinned messages stay in your context verbatim, so don't quote them at length: what "
                           + "; what ".join(pins) + ".")
            text = self._call(session, sel, items, msgs, prompt)
            return self._store(sid, 1, chunk[0]["seq"], chunk[-1]["seq"], a, b, text, expect_first=chunk[0]["seq"])
        group = unit["group"]
        level = group[0]["level"] + 1
        a, b = group[0]["from_turn"], group[-1]["to_turn"]
        before = [r for r in sel if r["to_seq"] < group[0]["from_seq"]]
        msgs = [m for r in group for m in exchange(r)]
        prompt = LN_PROMPT.format(n=len(group), a=a, b=b, w=RECALL_WORDS.get(level, 600))
        who = names([e for r in group for e in edits(r)])
        if who:
            prompt += (f" Some of them were edited by {who} (marked above): those corrections are deliberate. Keep what "
                       "they say, and say in the merged memory which part was corrected by whom.")
        text = self._call(session, before, items, msgs, prompt)
        return self._store(sid, level, group[0]["from_seq"], group[-1]["to_seq"], a, b, text, expect_group=group)

    def _call(self, session, before, items, msgs, prompt) -> str:
        """The session's own model, its own system prompt and earlier memories, then the passage + request.
        (No session notes here: they describe the present and would leak later facts into an older memory.)"""
        r = self.runner
        convo = [r.system_message(session)] + remembered(before, items) + msgs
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
        with st.lock:
            items = live(st.items(sid))
            sel, raw = split(items)
            if expect_first is not None and (not raw or raw[0]["seq"] != expect_first):
                return False
            now = {r["id"]: r["text"] for r in sel}
            if any(now.get(r["id"]) != r["text"] for r in expect_group or []):
                return False
            ended = [it for it in items if it["type"] != "recall"]
            kept = [e for r in expect_group or [] for e in edits(r)]
            st.add_item(sid, ended[-1]["turn"], st.session(sid)["agent"], "recall",
                        {"level": level, "from_seq": from_seq, "to_seq": to_seq, "from_turn": a, "to_turn": b,
                         "text": text, "model": st.session(sid)["model"], **({"edits": kept} if kept else {})})
            if (st.session(sid).get("memory") or {}).get("last_fold_error"):
                st.update_memory(sid, {"last_fold_error": None})
            changed(st, sid)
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
