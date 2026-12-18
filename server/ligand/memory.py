"""Rolling memory for long sessions.

Nothing is ever deleted: items stay in the store. Only what is *sent to the model* changes:

    system prompt
    recall exchanges   older history, folded into first-person memories ("what I remember from turns 3-9")
    where things stand one note: what is open, what it waits on, what it relies on (session.memory.state)
    raw tail           the most recent items, verbatim
    session notes      the agent's own notes, on the latest user message

When: a token budget B (config fold_budget_tokens, or the model's window if that is smaller; see Limits). Below HIGH * B
nothing is condensed, so the prompt only grows at its end and the provider's cache keeps hitting. A turn that ends at or
above it opens a *pass* (session.memory.pass), which folds in the background, across turns if need be, until LOW * B.
The memories it makes are staged: requests leave them out until the pass is over, so the prompt prefix changes once.

How: the oldest raw stretch (~CHUNK_CHARS) becomes a level-1 recall; FANOUT consecutive recalls of one level merge
into one of the next level. A level-1 stretch ends at a user turn if one is near (see ends()).

What a memory may say (2026-12-18, after an audit of a real session's 26 memories: open items repeated long after they
were done, guesses written as findings, a tool call stored as a memory): memories say what happened and how each thing
is known (read, told, concluded), and list nothing as open, since a memory is written from old history only and can't
know what came later. What is open goes in one note, rewritten at the end of each pass by the session's model with
the whole request in view (Folder._state), sent after the memories.

The rail: no request may be larger than Limits.rail, whatever folding has got to (a long turn, folds that fail, a switch
to a smaller model). Runner.fit() then condenses in steps, the gentlest first: staged memories, old tool outputs set
aside, less of the memories, the oldest raw turns left out with a note. This is the only automatic setting-aside.
What it did is kept in session.memory.rail until the next pass is over, so it too moves in jumps.
Images have a limit in bytes as well (IMAGES_MAX), whatever their tokens: session.memory.images_to.

Each recall is written by the session's own model, in its own voice (after Connectome's context-manager:
a different model writing as the agent would corrupt the record). If that model is unavailable, folding
waits; it never falls back to another model. session_recall can always reach the original items.

People steer it from the Context section (context.py): "Fold now" runs a pass at any size; a pinned
message stays verbatim next to the recall that covers it; an edited recall is marked as edited, also once merged.
"""
from __future__ import annotations

import difflib
import itertools
import json
import re
import threading
from datetime import datetime, timezone

FOLD_BUDGET_TOKENS = 400_000   # default of config fold_budget_tokens
HIGH, LOW = 0.80, 0.65     # a turn that ends at HIGH * budget starts a pass, which folds until LOW * budget
UNKNOWN_LIMIT = 128_000    # tokens: a model's window if its provider doesn't say
LEARN_MIN = 2_000          # tokens: an error that states a smaller window than this is taken to mean something else
GUESS_MIN = 8_000          # tokens: ... and a window that has to be guessed is never taken to be smaller than this
RESERVE_TOKENS = 32_000    # most room kept free in the window for the model's reply (see Limits)
CHARS_PER_TOKEN = 3        # assumed for text the provider hasn't counted yet. Prose has ~4, code and tool output ~3
MAX_CHARS_PER_TOKEN = 8    # a count that comes to more is wrong (some providers leave out what they had cached)
RAIL_GOAL, RAIL_CUT = 0.90, 0.75   # over the rail, a step that gets down to RAIL_GOAL of it is enough; leaving turns
                           # out goes down to RAIL_CUT. The room this makes keeps the prefix still for a while
RAIL_MEMORIES = 0.40       # ... and memories may take this much of it
RAW_KEEP_CHARS = 100_000   # an automatic pass leaves this much raw history, unless it is over a quarter of the budget
CHUNK_CHARS = 16_000       # raw history folded per level-1 recall (~4k tokens; less if the budget is tiny)
FANOUT = 6                 # recalls of one level merged into one of the next
KEEP_FINE = 2              # newest recalls of each level that are never merged
LEDGER_PER_RECALL = 6_000  # verbatim user words carried with each recall (the user's requests never fade)
LEDGER_ITEM = 1_500
RESULT_CAP = 4_000         # a tool output counts (and is shown to the folding model) at most this long
RECALL_WORDS = {1: 350, 2: 500, 3: 600}
TURN_CHUNK_MAX = 4         # a level-1 recall ends at a user turn if one comes within this many chunks; else mid-turn
SHORTENED = (" left out only here, for writing this memory: you saw all of it at the time, and session_recall has it"
             " — don't take this for what you read then")
IMAGE_CHARS = 4_000        # an image shown to the model counts as this many chars (~1k tokens), never its base64
IMAGES_MAX = 24_000_000    # bytes of images (base64) in one request: providers refuse bodies over ~32 MB
IMAGES_KEEP = 12_000_000   # ... over that, the oldest become a note until this is left, so it happens rarely
IMAGE_STUB_CHARS = 40      # ... and as "[image: name]" once elided
PIN_MAX_CHARS = 40_000     # all pinned messages of a session together (a tenth of the budget if that is less)
CHANGES_MAX = 1_200        # what people changed in a recall is spelled out to the model up to this many chars
PIN_OVERHEAD = 250         # framing sent with one pinned message
NOW_MIN_CHARS = CHUNK_CHARS // 4   # "Fold now" leaves less raw history than this alone (a recall would be no smaller)

L1_PROMPT = (
    "[ligand memory] The part of our conversation above (user turns {a}-{b}) is about to leave your context. "
    "Write what happened in it, in the first person, as your own memory. This text will stand in for that passage "
    "from now on, so include what you'd need to keep working: what was asked and why, what you did and found, "
    "what you promised and what you asked the user (each with its turn), "
    "decisions and their reasons, exact names, paths, numbers, commands and errors that matter, what the user "
    "prefers. Say how you know each thing that matters: what you read or ran and saw, what the user told you, and "
    "what you concluded or guessed yourself (say it was yours, and keep a guess a guess). Say you told the user "
    "something only if your own message above says it. Leave out what your earlier memories already say. Don't "
    "list open, pending or owed items: a separate note keeps track of what is still open, from what came later. "
    "Concrete beats general. Don't address the user and don't use tools. Under {w} words.")
LN_PROMPT = (
    "[ligand memory] Above are {n} of your own memories of this session, oldest first (user turns {a}-{b}). "
    "Merge them into one memory, first person, that will replace them. Keep the concrete details that still "
    "matter (names, paths, numbers, decisions and why, the user's preferences, what you promised and asked the "
    "user, with their turns); drop what was superseded and "
    "what they repeat. Keep how each thing is known: a conclusion or guess of yours stays one, and what the user "
    "said stays theirs. Don't list open, pending or owed items. Don't use tools. Under {w} words.")
STATE_PROMPT = (
    "[ligand memory] Your memories above now stand in for the older part of this session. Write a short note on "
    "where things stand now, at user turn {t}. It goes after your memories and replaces your previous note"
    "{prev}. Use these headings, and write \"none\" under one that is empty:\n"
    "Open, mine: what I still have to do, each with the turn it was asked in.\n"
    "Waiting on the user: what I asked or need from them.\n"
    "Closed: items that were open in an earlier note or memory and are done now, each with the turn it was done.\n"
    "Relied on: the conclusions I'm working from, each marked (read), (user said) or (my inference).\n"
    "Go through every request the user made, every promise you made and every question you asked, in your "
    "memories, your previous note and the history, one by one, the oldest too: each belongs under one heading, "
    "or is left out only if it was settled before your previous note. Check each against the whole history, "
    "the newest part too: if it was done or answered, it goes under Closed, not Open. Don't address the user and don't use tools. Under {w} words.")
STATE_WORDS = 300
# a memory that is really a tool call the model tried to make (some models do that when tools are listed in the
# system prompt but none are offered): never stored, it would stand in for a stretch of history
# Tags that open a tool call are unmistakable at the start of any line (a model may say a sentence first); bare JSON or
# a python-style call only at the very start, since a memory may well quote such a thing.
_TOOL_MARKUP = re.compile(r"(?:^|\n)\s*(?:```\w*\s*)?(?:<\|?(?:tool_call|tool_calls_begin|python_tag)|"
                          r"<(?:antml:)?(?:invoke|tool_use|tool_call)\b|<function[= >]|\[TOOL_CALLS\]|<[|\uff5c]DSML[|\uff5c])"
                          r"|\A\s*(?:```\w*\s*)?(?:\{\s*\"(?:name|tool|function|tool_name)\"\s*:|functions\.\w+\s*\()")


def tool_markup(text: str) -> bool:
    """Whether a memory the model wrote is a tool call instead (see _TOOL_MARKUP)."""
    return bool(_TOOL_MARKUP.search(text))


# Errors of providers whose window or body limit a request went over. Their rate limits can mention tokens, too.
_RATE = re.compile(r"http 429|\bper[ -](?:second|minute|hour|day|month)|\b[tr]p[mhd]\b|rate.?limit|quota|daily|too many requests")
_CONTEXT = re.compile(
    r"context_length_exceeded|(?:maximum|max|model'?s?) context (?:length|window|size)|maximum (?:prompt|input) length"
    r"|(?:prompt|input|conversation|messages?) (?:is|are) too long|too many (?:input |prompt )?tokens"
    r"|context (?:window|length|size) exceed|exceed\w* .{0,40}(?:context|token limit)|token count.{0,40}exceed|input length should be|inputs\W{0,2} tokens \+")
_BODY = re.compile(r"http 413|(?:entity|payload|body|request)(?: is)?[ _]too[ _]large|maximum (?:allowed )?(?:request |body |payload )?size"
                   r"|images? (?:exceeds?|is too large|are too large)|too many images")
_N = r"\(?(\d[\d,]*)"
_LIMIT = [re.compile(p.replace("N", _N)) for p in (
    r"maximum (?:context|prompt|input) length (?:is|of) N", r"tokens allowed(?: is)? N", r"\d[^>]{0,30}> N", r"\[\d+, ?N\]",
    r"<= ?N", r"token limit\D{0,10}N", r"context (?:length|window|size|limit)\D{0,30}N")]
_SENT = [re.compile(p.replace("N", _N)) for p in (
    r"N in the messages", r"requested:? N", r"(?:resulted in|contains|(?:prompt|input) has|too long:|context limit:|token count(?: of)?) N")]


def too_long(error: str) -> tuple[str | None, int | None, int | None]:
    """What a provider's error says about the size of the request: ("context", the model's window, the tokens of the
    request), each number only if it's stated; ("body", None, None) if its bytes were too many; else (None, None, None)."""
    text = error.lower()
    if _RATE.search(text):
        return None, None, None
    if not _CONTEXT.search(text):
        return ("body" if _BODY.search(text) else None), None, None

    text = re.sub(r"exceeds limit \(\d+\)", "", text)      # MiniMax's error code, not a size

    def first(patterns):
        found = next((m for m in (p.search(text) for p in patterns) if m), None)
        return int(found.group(1).replace(",", "")) if found else None
    return "context", first(_LIMIT), first(_SENT)


_IMAGE = re.compile(r"(?<![a-z-])images?(?![a-z-])|image_url|multimodal|(?<![a-z@-])media (?:exceeds|type|is|could)")


def may_be_an_image(error: str) -> bool:
    """Whether a request may have been refused for an image in it. Any plain refusal may be (the words vary too much:
    "invalid params, 400"); a server's trouble only if it speaks of images, since being wrong costs the session its images."""
    text = error.lower()
    if _RATE.search(text) or re.match(r"http (?:401|402|403|503|529)\b", text) or re.search(
            r"overload|unavailable|billing|authentication|permission|credit balance", text):
        return False
    return bool(re.match(r"http (?:400|413|415|422)\b", text) or _IMAGE.search(text) or (
        text.startswith("error in the stream:") and re.search(r"invalid[_ ]?(?:api )?(?:request|param|argument)|bad_?request|\[400\]", text)))


def text_size(s: str) -> int:
    """How long a text is for every estimate here ("chars"): its UTF-8 bytes, so plain English counts as its length. Other
    scripts take more tokens a char (Chinese about one), and more bytes too (Chinese three)."""
    return len(s) if s.isascii() else len(s.encode("utf-8", "replace"))


class Limits:
    """The sizes that decide about folding, in tokens, for one session and its model; and the one estimate of what a
    request takes, used by the trigger, the rail and GET /context alike.

    `last`: the session's latest counted request (store.last_prompt). A request is taken to have the tokens per char
    that one had; what has been added since counts at CHARS_PER_TOKEN if that is more, as does everything while nothing
    was counted or another model's tokenizer did the counting. So the estimate errs on the high side, and is exact for
    the request that was counted."""

    def __init__(self, budget: int, context: int | None, output: int | None, last: dict | None, model: str):
        context = context or UNKNOWN_LIMIT
        self.budget = min(budget, context)
        self.images = IMAGES_MAX   # bytes
        self.high, self.low = int(self.budget * HIGH), int(self.budget * LOW)
        # room for the reply, and at least 5% for what the estimate gets wrong; but the rail stays clear of HIGH
        reserve = max(context // 20, min(output or RESERVE_TOKENS, RESERVE_TOKENS, context // 8))
        self.rail = min(self.budget, context - reserve)
        last = last or {}
        self.counted, self.counted_chars = last.get("prompt_tokens") or 0, last.get("prompt_bytes") or 0
        self.counted = max(self.counted, round(self.counted_chars / MAX_CHARS_PER_TOKEN))
        if not self.counted or not self.counted_chars or last.get("model") != model:
            rate = self.counted / self.counted_chars if self.counted and self.counted_chars else 0
            self.counted = self.counted_chars = 0
            self.rate = self.more = max(rate, 1 / CHARS_PER_TOKEN)
        else:
            self.rate = self.counted / self.counted_chars
            # (after a request that was shortened, the rest isn't new text: it is like what was counted)
            self.more = self.rate if last.get("shortened") else max(self.rate, 1 / CHARS_PER_TOKEN)

    def tokens(self, chars: int) -> int:
        """What a whole request of so many chars takes."""
        return round(min(chars, self.counted_chars) * self.rate + max(0, chars - self.counted_chars) * self.more)

    def chars(self, tokens: float) -> int:
        """The other way round: how long a request of so many tokens is."""
        return int(min(tokens, self.counted) / self.rate + max(0, tokens - self.counted) / self.more)


def is_user(it: dict) -> bool:
    return it["type"] == "message" and it.get("role") == "user"


def notice_text(it: dict) -> str | None:
    """What the model is told by a notice (as a message from ligand), or None: most are for people only."""
    if it["type"] == "notice" and it.get("kind") == "job":   # a background job ended
        return f"[ligand job notice] {it.get('text') or ''}"
    if it["type"] == "notice" and it.get("kind") == "board":   # posts for this session (delivery.py)
        return f"[ligand board] {it.get('text') or ''}"
    if it["type"] == "notice" and it.get("kind") == "sandbox":   # a person switched the sandbox on or off (switch.py)
        return f"[ligand sandbox notice] {it.get('model_text') or it.get('text') or ''}"
    if it["type"] == "notice" and it.get("kind") == "late":   # something came in during the last answer (loop._run)
        return f"[ligand] {it.get('text') or ''}"
    return None


def _images(it: dict, old: bool = False) -> int:
    return len(it.get("attachments") or []) * (IMAGE_STUB_CHARS if old else IMAGE_CHARS)


def _size(it: dict) -> int:
    if it["type"] == "message":
        return text_size(it.get("text") or "") + _images(it) + (STAMP_CHARS if is_user(it) and not it.get("hook_feedback") else 0)
    if it["type"] == "tool_call":
        return text_size(json.dumps(it.get("args"), ensure_ascii=False)) + 40
    if it["type"] == "tool_result":
        return text_size((it.get("text") or "")[:RESULT_CAP]) + 40 + _images(it)
    return text_size(notice_text(it) or "")


STAMP_CHARS = 32          # stamp()
STUB_CHARS = 300          # an elided tool output is sent as a pointer of about this size
STUB_SHAPE = 400          # ... and at most this much of the description of what it was
TEXT_CAP = 8_000          # message / tool-argument text shown to the folding model (the ledger keeps user words)


def sent_sizes(raw: list[dict], cut: int, offset: int, elide_min: int) -> list[int]:
    """Size of each raw item as it is actually sent: recent tool outputs in full, elided ones as a pointer.
    Mirrors Runner.render()."""
    out, seen = [], offset
    for it in raw:
        if it["type"] == "message" and it.get("role") == "user":
            seen += 1
        old = bool(cut and seen <= cut) and not it.get("restored")
        if it["type"] == "tool_result":
            text = it.get("text") or it.get("summary") or ""
            stub = STUB_CHARS + min(len(it.get("shape") or ""), STUB_SHAPE)
            out.append((stub if old and len(text) > elide_min else text_size(text)) + 40 + _images(it, old))
        elif it["type"] == "message":
            out.append(text_size(it.get("text") or "") + _images(it, old) + (STAMP_CHARS if is_user(it) and not it.get("hook_feedback") else 0))
        else:
            out.append(_size(it))
    return out


def load(items: list[dict], raw: list[dict], cut: int, offset: int, elide_min: int) -> tuple[list[int], int]:
    """(size of each raw item as sent, size of every pinned message). Pinned messages are sent wherever the raw tail
    starts, so their text counts in the second number only."""
    sizes = [max(0, n - text_size(it["text"])) if it.get("pinned") and it["type"] == "message" else n
             for it, n in zip(raw, sent_sizes(raw, cut, offset, elide_min))]
    return sizes, sum(map(pin_size, pinned(items)))


def select(recalls: list[dict]) -> list[dict]:
    """The coarsest recalls that tile the folded prefix: drop any recall inside a higher-level one."""
    keep = [r for r in recalls
            if not any(o is not r and o["level"] > r["level"] and o["from_seq"] <= r["from_seq"]
                       and r["to_seq"] <= o["to_seq"] for o in recalls)]
    return sorted(keep, key=lambda r: r["from_seq"])


def turns(a: int, b: int) -> str:
    return f"Part or all of user turn {a}" if a == b else f"User turns {a}-{b}"


def stamp(it: dict) -> str:
    """When a person's message was sent, put before it. It never changes, so it costs the provider's cache nothing.
    Not on a Stop hook's feedback: no person sent that. `sent_at`: it waited in the queue over a restart."""
    if it.get("hook_feedback"):
        return ""
    try:
        at = datetime.fromisoformat(str(it.get("sent_at") or it.get("at")).replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return ""
    return f"[sent {at:%a %Y-%m-%d %H:%M} UTC]\n"


def exchange(r: dict, items: list[dict] | None = None, where: str | None = None) -> list[dict]:
    # said, not asked: put as a question, a model takes it for the user's, and the memory for an answer it gave just now
    q = (f"[ligand memory] (From ligand, not the user; nobody is asking you anything here. {turns(r['from_turn'], r['to_turn'])} "
         "left your context. What follows as your message are your own notes on that part, written when it left.)")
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
    if where:
        from . import tools as T
        # an odd name could read as ligand's own words here, in a message the model is told to trust
        q += f"\n(At the end of them your current folder was {where if T.plain_name(where) else 'one with an unusual name; `pwd` shows where you are now'}.)"
    return [{"role": "user", "content": q}, {"role": "assistant", "content": r["text"]}]


def state_exchange(state: dict, first_raw_turn: int | None = None) -> list[dict]:
    """The note on where things stand (session.memory.state), as the model sees it: after the memories, before the raw
    history. It was written at the end of the last pass with all of the session up to then in view, so part of the
    history below it is older than it: the turn numbers and the time say which (raw messages carry times, see stamp())."""
    try:
        at = f" ({datetime.fromisoformat(state['at']).astimezone(timezone.utc):%a %Y-%m-%d %H:%M} UTC)"
    except (KeyError, TypeError, ValueError):
        at = ""
    below = (f" The history below starts at user turn {first_raw_turn}, so turns {first_raw_turn}-{state['turn']} in it "
             "were already in view when it was written." if first_raw_turn and first_raw_turn <= state["turn"] else "")
    return [{"role": "user", "content": f"[ligand memory] (From ligand, not the user; nobody is asking you anything here. "
                                        f"Your note on where things stood at user turn {state['turn']}{at}, written then "
                                        f"with everything up to it in view.{below} Only what came after user turn "
                                        f"{state['turn']} is newer than the note: where that differs from it, the newer wins.)"},
            {"role": "assistant", "content": state["text"]}]


def folder_after(r: dict, items: list[dict]) -> str | None:
    """The folder the agent had gone to when the stretch of a recall ended, if it had moved (a sandbox switch moves it back)."""
    at = None
    for it in items:
        if it["seq"] > r["to_seq"]:
            break
        if it["type"] == "tool_result" and it.get("cwd_after"):
            at = it["cwd_after"]
        elif it["type"] == "notice" and it.get("kind") == "sandbox":
            at = None
    return at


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


def remembered(recalls: list[dict], items: list[dict], trace=None, words: bool = True, since: int = 0) -> list[dict]:
    """The recalls as the model sees them, each followed by the pinned messages from its range. When there's no room
    (see trim()): words=False leaves out the user's words quoted with them, `since` the recalls that end before it."""
    tn, pins, out = turn_numbers(items), pinned(items), []
    gone = [r for r in recalls if r["to_seq"] < since]
    if gone:
        end = gone[-1]["to_seq"]
        out += [{"role": "user", "content": f"[ligand memory] (Your memories of user turns {gone[0]['from_turn']}-"
                                            f"{gone[-1]['to_turn']} are left out: there is no room for them now. "
                                            "session_recall can search those turns.)"},
                {"role": "assistant", "content": "(noted)"}] + pin_messages([p for p in pins if p["seq"] <= end], tn, trace)
        if trace:
            trace.stretch("cut", [it for it in items if it["seq"] <= end and it["type"] != "recall"], tn)
    for r in recalls[len(gone):]:
        ex = exchange(r, items if words else None, folder_after(r, items))
        out += ex
        if trace:
            trace.recall(r, ex)
        out += pin_messages([p for p in pins if r["from_seq"] <= p["seq"] <= r["to_seq"]], tn, trace)
    return out


def trim(recalls: list[dict], items: list[dict], room: int) -> tuple[bool, int]:
    """(words, since) for remembered(), so that the recalls take at most `room` chars (pinned messages aside)."""
    if sum(text_size(m["content"]) for r in recalls for m in exchange(r, items)) <= room:
        return True, 0
    sizes = [sum(text_size(m["content"]) for m in exchange(r)) for r in recalls]
    n = 0
    while n < len(recalls) and sum(sizes[n:]) > room:
        n += 1
    return False, recalls[n - 1]["to_seq"] + 1 if n else 0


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
        lines.append(f"- (turn {tn[it['seq']]}) " + "(a Stop hook, not the user:) " * bool(it.get("hook_feedback")) + (t if len(t) <= LEDGER_ITEM else t[:LEDGER_ITEM] + " [...]"))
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


def ends(raw: list[dict], bounds: list[int], pos: list[int], took: list[int], chunk: int) -> list[int]:
    """Where an automatic level-1 recall may end, best first. Big enough: by what the folding model is shown (`pos`),
    or by what is sent (`took`) if that is mostly long outputs. Best at a user message, if one comes within
    TURN_CHUNK_MAX chunks: one long turn cut into several memories makes each repeat the others, and each look
    unfinished. Else the first step boundary that is big enough."""
    big = [b for b in bounds if pos[b] >= chunk or took[b] >= 4 * chunk]
    turn = next((b for b in big if is_user(raw[b]) and pos[b] - pos[big[0]] <= (TURN_CHUNK_MAX - 1) * chunk), None)
    return ([turn] if turn is not None else []) + big[:1]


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
        return {"role": "user", "content": f"[ligand memory] (From ligand: you are continuing user turn {tn.get(first['seq'], '?')}; the "
                                           f"request was the pinned message from user turn {tn[u['seq']]}, above.)"}
    text = (u or {}).get("text", "")
    if len(text) > LEDGER_ITEM * 2:
        text = text[:LEDGER_ITEM * 2] + " [...]"
    text = " ".join([text] * bool(text) + [f"[image: {a.get('name')}]" for a in (u or {}).get("attachments") or []])
    whose = "what a Stop hook said, not the user" if (u or {}).get("hook_feedback") else "the user's message from its start"
    return {"role": "user", "content": f"[ligand memory] (From ligand: you are continuing user turn {tn.get(first['seq'], '?')}. "
                                       f"This is {whose}, repeated, not a new one:)\n{text}"}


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
        self.again: set[str] = set()     # sessions kicked while their thread was busy: it may have looked already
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
        """Fold this session in the background if it's due, to the end of the pass or until a turn starts; the kick after
        that turn carries on. One thread per session. A failed unit ends it: the next turn's kick tries again."""
        with self.lock:
            if sid in self.busy:
                self.again.add(sid)
                return
            self.busy.add(sid)
        st = self.runner.store

        def run():
            asked = False
            try:
                while not self._blocked(sid):   # every unit leaves less raw history or fewer memories, so it ends
                    with self.lock:
                        self.again.discard(sid)
                    manual = sid in self.manual
                    asked = asked or manual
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
                if not ((st.session(sid).get("memory") or {}).get("pass") or {}).get("auto"):
                    self.end_pass(sid)   # "Fold now" is over; what it did counts
            finally:
                with self.lock:
                    self.busy.discard(sid)
                    worked = asked or sid in self.working
                    self.working.discard(sid)
                    again = sid in self.manual
                    due = sid in self.again
                    self.again.discard(sid)
                if not st.closing.is_set():
                    if worked:   # `folding` is false again
                        changed(st, sid)
                    if (again or due) and not self._blocked(sid):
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

    def end_pass(self, sid: str, state: dict | None = None) -> None:
        """The pass is over: from the next request on, its memories stand in for what they cover, and what the rail left
        out is sent again (unless folding couldn't get the session below the rail). Never during a turn. `state`: the new
        note on where things stand, which comes into use with the memories (see _state)."""
        r = self.runner
        with r.lock, self.lock:
            s = r.store.session(sid)
            mem = s.get("memory") or {}
            if r.busy(sid):
                return
            if state and not mem.get("pass"):   # a note that was due after the pass (see outran)
                r.store.update_memory(sid, {"state": state})
                changed(r.store, sid)
            if not (mem.get("pass") or mem.get("rail")):
                return
            patch = {"pass": None, **({"state": state} if state else {})} if mem.get("pass") else {}
            if mem.get("rail") and r.unrailed(s, live(r.store.items(sid))) <= r.limits(s).rail:
                patch["rail"] = None
            if patch:
                r.store.update_memory(sid, patch)
                changed(r.store, sid)

    def plan(self, sid: str, manual: bool = False) -> dict | None:
        """The next unit of work: merge the oldest run of same-level recalls if a level is full, else fold the oldest raw
        stretch. Merging goes first, so a long backlog never puts more than FANOUT + KEEP_FINE recalls of a level into a
        request. None: nothing to do, or not due: automatic folding starts at Limits.high (or when the rail had to
        condense a request) and goes on until Limits.low.
        manual ("Fold now"): don't wait for that, but leave the last KEEP_TURNS user turns alone."""
        r = self.runner
        s = r.store.session(sid)
        items, mem, lim = live(r.store.items(sid)), s.get("memory") or {}, r.limits(s)
        total = r.unrailed(s, items)
        auto = total > lim.low and (total >= lim.high or bool((mem.get("pass") or {}).get("auto"))
                                    or (mem.get("rail") or {}).get("budget") == lim.budget)
        if not (auto or manual):
            return None
        if self._room(s) < 2 * min(NOW_MIN_CHARS, CHUNK_CHARS):
            return None   # what every request carries leaves no room for a fold call either (Runner._too_heavy)
        sel, raw = split(items)
        unit = {"items": items, "sel": sel, "auto": auto}
        group = self._mergeable(sel, FANOUT)
        if group:
            return {**unit, "group": group}
        chunk = min(CHUNK_CHARS, lim.chars(lim.budget) // 16)
        pos, acc = [], 0
        for it in raw:
            pos.append(acc)
            acc += _size(it)
        bounds = boundaries(raw)
        if manual:
            users = [i for i, it in enumerate(raw) if is_user(it)]
            stop = users[-r.KEEP_TURNS] if len(users) >= r.KEEP_TURNS else 0
            usable = [b for b in bounds if b <= stop]
            if usable and pos[usable[-1]] >= NOW_MIN_CHARS:
                last = usable[-1]
                end = (ends(raw, usable, pos, pos, chunk) or [last])[0]
                if pos[last] - pos[end] < NOW_MIN_CHARS:   # don't leave a crumb
                    end = last
                return {**unit, "chunk": raw[:end]}
        if auto:
            sent, _ = load(items, raw, *r.elision(items, raw, mem.get("elide_to")), r.ELIDE_MIN)
            took = list(itertools.accumulate(sent, initial=0))
            quarter = lim.chars(lim.budget / 4)
            for end in ends(raw, bounds, pos, took, chunk):
                if took[-1] > quarter or took[-1] - took[end] >= RAW_KEEP_CHARS:
                    return {**unit, "chunk": raw[:end]}
        group = self._mergeable(sel, min(FANOUT, max(2, FANOUT // 2)))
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
        """One unit of the pass, opening it if need be. False: nothing (more) to do, and the pass is over."""
        st = self.runner.store
        self.runner.warm(st.session(sid))
        with self.lock:   # picked and marked in one step: no memory is edited while it is being merged
            unit = self.plan(sid, manual)
            if unit:
                fresh = sid not in self.working
                self.working.add(sid)
                # before the memory is stored: no request may see it earlier than the pass that stages it
                now_ = (st.session(sid).get("memory") or {}).get("pass")
                new = {"after": now_["after"] if now_ else unit["items"][-1]["seq"],
                       "auto": unit["auto"] or bool(now_ and now_["auto"])}
                if new != now_:
                    st.update_memory(sid, {"pass": new})
        if not unit:
            self.end_pass(sid, self._state(sid))
            return False
        try:
            if fresh:
                changed(st, sid)
            return self._fold(sid, unit)
        finally:
            with self.lock:
                if sid not in self.busy:   # called directly, not by kick()
                    self.working.discard(sid)

    def _fold(self, sid: str, unit: dict) -> bool:
        r = self.runner
        session, items, sel = r.store.session(sid), unit["items"], unit["sel"]
        tn = turn_numbers(items)
        most = int(self._room(session) * 0.6)   # for the passage; the earlier memories get what is left
        if "chunk" in unit:
            chunk = unit["chunk"]
            a, b = tn[chunk[0]["seq"]], tn[chunk[-1]["seq"]]
            lead = continuing(items, chunk[0], tn, remembered(sel, items))   # what _call() puts before it
            result_cap, text_cap = RESULT_CAP, TEXT_CAP
            while True:
                msgs = ([lead] if lead else []) + r.render(chunk, cut=None, result_cap=result_cap, text_cap=text_cap,
                                                           more=SHORTENED)
                if r.chars(msgs) <= most or result_cap < 200:
                    break
                result_cap, text_cap = result_cap // 2, text_cap // 2
            prompt = L1_PROMPT.format(a=a, b=b, w=RECALL_WORDS[1])
            pins = [f"{'the user' if is_user(p) else 'you'} wrote in turn {tn[p['seq']]}" for p in pinned(chunk)]
            if pins:
                prompt += (" Pinned messages stay in your context verbatim, so don't quote them at length: what "
                           + "; what ".join(pins) + ".")
            text = self._call(session, sel, items, msgs, prompt)
            return self._store(sid, 1, chunk[0]["seq"], chunk[-1]["seq"], a, b, text, expect_first=chunk[0]["seq"])
        group = unit["group"]
        while len(group) > 2 and r.chars([m for g in group for m in exchange(g)]) > most:
            group = group[:-1]
        level = group[0]["level"] + 1
        a, b = group[0]["from_turn"], group[-1]["to_turn"]
        before = [x for x in sel if x["to_seq"] < group[0]["from_seq"]]
        msgs = [m for x in group for m in exchange(x)]
        prompt = LN_PROMPT.format(n=len(group), a=a, b=b, w=RECALL_WORDS.get(level, 600))
        who = names([e for x in group for e in edits(x)])
        if who:
            prompt += (f" Some of them were edited by {who} (marked above): those corrections are deliberate. Keep what "
                       "they say, and say in the merged memory which part was corrected by whom.")
        text = self._call(session, before, items, msgs, prompt)
        return self._store(sid, level, group[0]["from_seq"], group[-1]["to_seq"], a, b, text, expect_group=group)

    def _state(self, sid: str) -> dict | None:
        """At the end of a pass that made memories: the note on where things stand, written by the session's model with
        the request it will now get in view (new memories, previous note, raw history). Memories leave out what is
        open, because whatever was open then may be done in what came later; this note is the one place for it, and
        it is rewritten each pass. None if there is nothing new or the model failed (the old note stays; the error is
        kept like a fold's, and the memories still come into use)."""
        r, st = self.runner, self.runner.store
        s = st.session(sid)
        mem = s.get("memory") or {}
        items = live(st.items(sid))
        if r.busy(sid) or not self.outran(mem, items):
            return None
        try:
            # the old note isn't put where it goes in a request: the new memories above it would be newer than it
            _, msgs, _ = r.fit(s, items, {**mem, "pass": None, "state": None}, False)
            if msgs[-1]["role"] == "user":
                msgs = msgs + [{"role": "assistant", "content": "(continuing)"}]
            old = mem.get("state")
            t = turn_numbers(items)[items[-1]["seq"]]
            ask = STATE_PROMPT.format(t=t, w=STATE_WORDS, prev=f" (from turn {old['turn']}, below)" if old else "")
            if old:
                ask += f"\n\nYour previous note, from user turn {old['turn']}:\n{old['text']}"
            for attempt in range(2):
                text = complete(r, "fold", s, s["model"], msgs + [{"role": "user", "content": ask}], sid + "-memory")
                if text and not tool_markup(text):
                    return {"text": text, "turn": t, "upto_seq": items[-1]["seq"], "at": datetime.now(timezone.utc).isoformat()}
                ask += " Reply with the note as plain text only, not a tool call."
            raise FoldError("the model wrote no usable note on where things stand")
        except Exception as e:  # noqa: BLE001 - the memories matter more than the note
            if st.closing.is_set():
                raise
            st.update_memory(sid, {"last_fold_error": safe_error(e)})
            return None

    @staticmethod
    def outran(mem: dict, items: list[dict]) -> bool:
        """Whether memories were made after the note on where things stand: then it is due. Mostly at the end of a pass;
        also after a pass whose note failed, or a "Fold now" that stopped on an error (they end without one)."""
        upto = (mem.get("state") or {}).get("upto_seq") or 0
        return any(it["type"] == "recall" and it["seq"] > upto for it in items)

    def _room(self, session: dict) -> int:
        """Chars a fold call has for its messages: under the same rail as any request."""
        lim = self.runner.limits(session)
        return max(0, lim.chars(lim.rail) - self.runner.chars([self.runner.system_message(session)]) - 2 * len(L1_PROMPT))

    def _call(self, session, before, items, msgs, prompt) -> str:
        """The session's own model, its own system prompt and earlier memories, then the passage + request.
        (No session notes here: they describe the present and would leak later facts into an older memory.)"""
        r = self.runner
        pins = sum(pin_size(p) for p in pinned(items) if p["seq"] <= covered(before))
        words, since = trim(before, items, self._room(session) - r.chars(msgs) - pins)
        convo = [r.system_message(session)] + remembered(before, items, words=words, since=since) + msgs
        if convo[-1]["role"] == "user":   # keep roles alternating for strict chat templates
            convo.append({"role": "assistant", "content": "(continuing)"})
        bad = False
        for attempt in range(2):
            ask = prompt if attempt == 0 else prompt + " Reply with the memory as plain text only, not a tool call."
            out = complete(r, "fold", session, session["model"], convo + [{"role": "user", "content": ask}],
                           session["id"] + "-memory")
            if out and not tool_markup(out):
                return out
            bad = bad or bool(out)
        raise FoldError("the model wrote a tool call instead of a memory twice" if bad else
                        "the model returned an empty memory twice")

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
