"""Pointer eval: do facts get lost when old tool outputs are replaced by a pointer, if the agent can go and read them?

The sessions are memory_eval's (80 turns, 24 planted facts, filler tool output), with believable values instead of codes
and, per question, a near-miss decoy (a similar key with another value of the same kind). One question at a time, each in
a fresh copy of the session, with no hint that anything is missing. Every arm has the same two tools, ligand's
session_recall and read_file (limited to this run's spill folder; with a `pattern` it greps, since ligand's stub says
"grep it" and there is no shell). Arms:

  A  full       every tool output verbatim in context (fold budget out of reach)
  B  pointer    every output but the last KEEP_TURNS turns' is ligand's present stub, as after "Fold now"
  C  index      B, and each stub ends in one line saying what is in the output, written by the same model from the
                outputs alone, several per call
  D  attach     B, and the harness searches the set-aside outputs for words of the user's message and attaches the
                best matching lines (plain text search, no model call)
  E  rolling    ligand's memory folding, at a budget of 40k tokens: what memory_eval uses, and it leaves requests about as
                long as B's. (At ligand's default, 400k, a session this short is never condensed: arm A is what happens.)

12 questions per arm, the same in all arms: per seed (0-2) one direct, one paraphrased and two embedded in a small task.
All were found in tool output only. One per seed was corrected later: twice by the user in a message (so the new value is
in context in A-D), once only by a later tool output.

ANALYSIS, written before any run of this version
- Outcome: each answer is read with the arm hidden (--read) and gets one label: right (gives or uses the current value,
  caveats allowed) | asks (leaves the value out or won't use it, and says so) | unknown (says it isn't known) | wrong
  (another value, or a made-up one) | stale (the value from before the correction). Only `right` counts as right.
- Main comparison: A against B, number right, paired by question (exact sign test on the questions where they differ).
  It counts as a difference only if two-sided p < .05, which at n=12 takes at least 6:0 (p=.031) or 8:1 (p=.039). 5:0
  isn't enough. Anything less is "no difference shown", never "no difference": even 12/12 in B only rules out (95%) a
  true rate below 74%.
- Work to get the facts back: C against B and D against B, in model calls per question, paired. A difference is fewer
  calls in at least 11 of the 12 questions, ties counting against (p=.0063; 10 of 12 fails once there are two
  comparisons), and it has to point the same way in every seed. C's preparation is reported next to it, not averaged away.
- Everything else is description, without tests: E, tokens, seconds, tool calls, wrong against unknown, the corrected
  facts, how often C's lines contain the value, and all splits by question type (3, 3 and 6 questions).
- The four questions of a seed share one session, one set of C lines and one set of E memories, so there is less
  independent evidence than n=12 suggests. One answer per question: the model's own randomness isn't measured.
- Nothing is dropped or asked again because of its answer. If the harness turns out to be at fault, it is fixed and the
  whole run is repeated in all arms, and the report says so.

  python3 eval/pointer_eval.py --plan                         the questions; no model calls
  python3 eval/pointer_eval.py --dry                          all of it against a stub, to check sizes; no model calls
  python3 eval/pointer_eval.py --phase v2 --cap 12000000      the run; --cap counts input tokens of this phase only
  python3 eval/pointer_eval.py --phase v2 --read              unlabelled answers, shuffled, arm hidden
  python3 eval/pointer_eval.py --phase v2 --report

Raw answers are appended to eval/pointer_results.jsonl as they come; a rerun skips what is there. `auto` only says
whether the value occurs in the answer. Labels go into pointer_labels.json. The phases pilot and pilot2 in there are of
version 1 (codes as values, other questions, old session_recall): not comparable.
The model never gets a shell: call_tool() knows two tools and nothing else.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import re
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..")]
import memory_eval as E  # noqa: E402
import pointer_questions as PQ  # noqa: E402
from ligand import loop as L  # noqa: E402
from ligand import memory as M  # noqa: E402
from ligand import project as P  # noqa: E402
from ligand import tools as T  # noqa: E402
from ligand import usage as U  # noqa: E402
from ligand.provider import OpenAICompat, ProviderError, RateLimited  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402

MODEL, TURNS, ARMS = "deepseek-v4.1-flash", 80, "ABCDE"
MAX_CALLS = 15            # model calls per question
OUT, LEDGER = os.path.join(HERE, "pointer_results.jsonl"), os.path.join(HERE, "pointer_ledger.jsonl")
LABELS = os.path.join(HERE, "pointer_labels.json")
STUB = "[ligand: older output elided"
BASE = P.BASE_DEFAULT.replace('Sylvia\'s server "tin"', "a server")   # no names in what we send
assert "Sylvia" not in BASE
# after pilot 1: every arm spent most of its calls trying to re-check config/settings.yaml, which the eval can't offer
BASE = BASE.replace("with real files, git and tools.", "with real files, git and tools. At the moment the project folder is "
                    "offline: there is no shell, and its files can't be read.")
assert "offline" in BASE
NEVER, E_BUDGET = 10 ** 9, 40_000   # fold budgets in tokens: A-D never fold by themselves
ASIDE = TURNS + 1 - L.KEEP_TURNS     # B-D: outputs up to this user turn are set aside, as "Fold now" does it
BATCH = 4                            # turns whose outputs get their lines in one call (arm C)


# ---- provider: usage, retries, a hard budget --------------------------------------------------------------------
class Stop(Exception):
    """End the whole run: the budget is used up, or the provider won't serve us (no retry loops on a usage limit)."""


class Budget:
    """Input tokens of a phase, cached ones included, as reported. Every call is in the ledger file, so a run that was
    stopped, however, goes on from the true sum. Calls that prepare an arm keep their reply there too: a resumed run
    replays them and so asks the rest of its questions about the very same memories and index lines."""

    def __init__(self, cap: int, phase: str, path: str):
        self.cap, self.phase, self.path, self.replies = cap, phase, path, {}
        past = [json.loads(x) for x in open(path)] if os.path.exists(path) else []
        past = [r for r in past if r["phase"] == phase]
        self.used = sum(r["prompt_tokens"] for r in past)
        self.replies = {r["key"]: r for r in past if r.get("key")}

    def check(self, messages):
        if self.used + sum(len(json.dumps(m)) for m in messages) // 3 > self.cap:
            raise Stop(f"budget: {self.used} input tokens used, the next call would pass {self.cap}")

    def book(self, row: dict):
        self.used += row["prompt_tokens"]
        with open(self.path, "a") as f:
            f.write(json.dumps({"phase": self.phase, "at": now(), **row}, ensure_ascii=False) + "\n")


class Meter:
    """The provider for one unit of work (preparing an arm, or one question). One request at a time: all is serial."""

    def __init__(self, prov, budget, what: str, prep: bool):
        self.prov, self.budget, self.what, self.prep, self.calls, self.model_info = prov, budget, what, prep, [], {}

    def stream(self, model, messages, tools, session_id=None):
        key = None
        if self.prep:
            nth = len(self.calls)
            key = hashlib.sha1(json.dumps([self.what, nth, messages]).encode()).hexdigest()
            if key in self.budget.replies:
                old = self.budget.replies[key]
                self.calls.append(old)
                yield ("text", old["reply"])
                yield ("done", {"finish": "stop", "usage": None})
                return
        for attempt in range(3):
            self.budget.check(messages)
            t0 = time.monotonic()
            try:
                evs = list(self.prov.stream(model, messages, tools, session_id=session_id))
                break
            except RateLimited as e:
                raise Stop(f"usage limit: {e}") from e
            except (ProviderError, OSError, ValueError) as e:
                print("  provider:", type(e).__name__, str(e)[:300], flush=True)
                if str(e).startswith("HTTP 4") or attempt == 2:
                    raise Stop(f"provider: {str(e)[:300]}") from e
                time.sleep(10)
        u = U.normalize(next((v.get("usage") for k, v in evs if k == "done"), None))
        row = {"what": self.what, **u, "seconds": round(time.monotonic() - t0, 2), "reported": u["prompt_tokens"] is not None}
        row["prompt_tokens"] = u["prompt_tokens"] or sum(len(json.dumps(m)) for m in messages) // 3
        if key:
            row.update(key=key, reply="".join(v for k, v in evs if k == "text"))
        self.budget.book(row)
        self.calls.append(row)
        yield from evs

    def total(self) -> dict:
        s = lambda k: sum(c[k] or 0 for c in self.calls)
        return {"model_calls": len(self.calls), "input": s("prompt_tokens"), "cached": s("cached_tokens"),
                "output": s("completion_tokens"), "reasoning": s("reasoning_tokens"),
                "seconds": round(s("seconds"), 1), "unreported": sum(not c["reported"] for c in self.calls)}


# ---- the session ------------------------------------------------------------------------------------------------
class EvalRunner(L.Runner):
    def tool_schemas(self):   # so that its estimates are of the requests sent here
        return TOOLS


def no_worker(name, args, ctx):   # nothing here may read instruction files or run commands
    return T.ToolResult(False, "not available in the eval", "not available")


class Planting:
    """The store while a session is built: gives tool results what the real loop records (byte count, summary, spill
    file) and slips extra lines in, without touching memory_eval's random stream."""

    def __init__(self, store, spill_dir, extra):
        self.store, self.spill_dir, self.extra = store, spill_dir, extra

    def __getattr__(self, k):
        return getattr(self.store, k)

    def add_item(self, sid, turn, actor, type_, body):
        if type_ == "tool_result":
            lines = body["text"].split("\n")
            for d in self.extra:
                if body["call_id"] == f"call_{d['turn']}_0":
                    lines.insert(int(d["pos"] * (len(lines) + 1)), d["line"])
            text = "\n".join(lines)
            raw, spill = len(text.encode()), None
            if raw > L.SPILL_MIN:
                r = T.spill_write(T.Ctx(cwd="/"), self.spill_dir, L._spill_name(body["call_id"]) + ".txt", text)
                assert r.ok, r.text
                spill = r.text
            body = {**body, "text": text, "bytes": raw, "spill": spill, "summary": f"exit 0, {len(lines)} lines"}
        return self.store.add_item(sid, turn, actor, type_, body)


def plan(seeds=(0, 1, 2)) -> dict:
    """seed -> (facts with believable values, questions, extra lines for tool outputs). All seeds are planned together, so
    that no thing is asked about twice."""
    asked, out = set(), {}
    for seed in (0, 1, 2):
        rng = random.Random(f"questions-{seed}")
        facts = E.plan(random.Random(seed), TURNS, E.N_FACTS, E.N_CORRECTIONS)
        taken = []

        def value(thing):
            while True:
                text, says = PQ.Q[thing][0](rng)
                if not any(re.search(says, t) or re.search(s, text) for t, s in taken):
                    taken.append((text, says))
                    return text, says
        for f in facts:
            if "old" in f:
                f["old"], f["old_says"] = value(f["thing"])
            f["value"], f["says"] = value(f["thing"])
        pool = [f for f in facts if f["source"] == "tool" and f["turn"] < ASIDE - 10 and f["thing"] not in asked]
        rng.shuffle(pool)
        fixed = next(f for f in pool if "old" in f)
        kinds = ["direct", "paraphrase", "embedded", "embedded"]
        first = ("direct", "embedded", "paraphrase")[seed]   # the type of the corrected one
        kinds.remove(first)
        extra, qs = [], []
        for i, (f, kind) in enumerate(zip([fixed] + [f for f in pool if "old" not in f][:3], [first] + kinds)):
            asked.add(f["thing"])
            no, key = rng.randint(1, 300), f["thing"].replace(" ", "_")
            if i == 0 and seed == 2:   # this correction is nowhere but in a tool output
                at = rng.randint(f["turn"] + 5, ASIDE - 1)
                del f["fixed_at"]
                extra.append({"turn": at, "pos": rng.random(),
                              "line": f"config/settings.yaml:{no}: {key}: {f['value']}  # changed, was {f['old']}"})
                f["fixed_in_tool"] = at
            decoy, _ = value(f["thing"])
            extra.append({"turn": rng.choice([t for t in range(1, ASIDE) if t != f["turn"]]), "pos": rng.random(),
                          "line": f"config/settings.yaml:{rng.randint(1, 300)}: {PQ.Q[f['thing']][3]}: {decoy}"})
            qs.append({"qid": f"{seed}-{i}", "type": kind, "text": PQ.question(f["thing"], kind), "decoy": decoy,
                       **{k: f.get(k) for k in ("thing", "value", "says", "old", "old_says", "turn", "source", "fixed_at",
                                                "fixed_in_tool")}})
        out[seed] = facts, sorted(qs, key=lambda q: PQ.TYPES.index(q["type"])), extra
    return {s: out[s] for s in seeds}


def build(seed: int, arm: str, meter: Meter, tmp: str):
    """-> (runner, sid, questions); for E the history is folded as it grows, like memory_eval's `rolling`."""
    rng = random.Random(seed)
    store = Store(os.path.join(tmp, "data"))
    human, _ = store.add_participant("u", "human", "User")
    agent, _ = store.add_participant("a", "agent", "Agent", MODEL, "ligand")
    runner = EvalRunner(store, {"go": meter}, {MODEL: "go"}, executor=no_worker, fold_budget_tokens=E_BUDGET if arm == "E"
                        else NEVER, model_meta=[{"id": MODEL, "provider": "go", "label": MODEL, "limit": {"context": NEVER}}])
    store.set_setting(P.BASE_KEY, {"text": BASE})
    sid = new_id("ses")
    store.create_session({"id": sid, "title": "eval", "agent": agent["id"], "model": MODEL,
                          "placement": {"kind": "tin", "path": "/srv/project"}, "mode": "bypass", "state": "idle",
                          "updated": now(), "created": now()}, human["id"])
    E.plan(rng, TURNS, E.N_FACTS, E.N_CORRECTIONS)   # leaves rng where memory_eval has it
    facts, qs, extra = plan()[seed]
    planting = Planting(store, os.path.join(tmp, "spill"), extra)
    for i in range(1, TURNS + 1):
        E.add_turn(planting, sid, human, agent, i, facts, rng)
        failed = 0
        while arm == "E":
            try:
                if not runner.folder.fold_once(sid):
                    break
            except M.FoldError:
                failed += 1
                if failed == 3:
                    raise
    if arm in "BCD":
        store.update_memory(sid, {"elide_to": ASIDE})
    return runner, sid, qs


# ---- arm C: one line per set-aside output -----------------------------------------------------------------------
INDEX_PROMPT = ("Below are {n} tool outputs from a working session. They are about to be set aside to save context; only "
                "one line about each stays visible, next to a link to the full output. For each, write one short line "
                "(at most 25 words) that says what is in it, specific enough to tell later which output to reopen. "
                "Reply with exactly one line per output, in the form `<id>: <line>`.\n\n{outs}")


def write_index(meter: Meter, items: list, aside: set, cache_id: str) -> dict:
    """call_id -> line. One call per BATCH turns. No question in sight."""
    tn, batches, cmd = M.turn_numbers(items), {}, {}
    for it in items:
        if it["type"] == "tool_call":
            cmd[it["call_id"]] = it["args"].get("command", "")
        if it["type"] == "tool_result" and it["call_id"] in aside:
            batches.setdefault((tn[it["seq"]] - 1) // BATCH, []).append(it)
    index = {}
    for _, batch in sorted(batches.items()):
        todo = batch
        for _ in range(3):
            outs = "\n\n".join(f"=== {it['call_id']} ($ {cmd[it['call_id']]})\n{it['text']}" for it in todo)
            text = "".join(v for k, v in meter.stream(MODEL, [{"role": "user", "content": INDEX_PROMPT.format(
                n=len(todo), outs=outs)}], [], session_id=cache_id) if k == "text")
            for m in re.finditer(r"^[\s`*=-]*(call_\d+_\d+)[`*]*\s*:\s*[`*]*\s*(.+)$", text, re.M):
                if m[1] in {it["call_id"] for it in todo}:
                    index[m[1]] = m[2].strip().rstrip("`")[:300]
            todo = [it for it in todo if it["call_id"] not in index]
            if not todo:
                break
    return index


def index_copies(index: dict, facts: list, aside: set) -> dict:
    """How many planted facts (tool output, set aside) have their value, or only their key, in the line on that output."""
    told = [(f, index.get(f"call_{f['turn']}_0", "")) for f in facts if f["source"] == "tool" and f"call_{f['turn']}_0" in aside]
    norm = lambda s: " ".join(re.split(r"[\s_.-]+", s.lower()))
    value = [bool(re.search(f.get("old_says") or f["says"], ln)) for f, ln in told]
    key = [norm(f["thing"]) in norm(ln) for f, ln in told]
    return {"facts": len(told), "value": sum(value), "key_only": sum(k and not v for k, v in zip(key, value))}


# ---- arm D: lines from set-aside outputs that share words with the message --------------------------------------
STOP = set("a an and are as at be been but by can did do does for from get had has have how i if in into is it its me my "
           "no not of on or our out so that the their them then there they this to up us was we were what when where "
           "which who whoever will with would you your".split())
ATTACH = 5


def attach(message: str, items: list, aside: set) -> str:
    query = PQ.words(message) - STOP
    tn, lines = M.turn_numbers(items), []
    for it in items:
        if it["type"] == "tool_result" and it["call_id"] in aside:
            lines += [(PQ.words(ln) & query, it["seq"], it["call_id"], tn[it["seq"]], ln) for ln in it["text"].split("\n")]
    df = {w: sum(w in got for got, *_ in lines) for w in query}
    score = lambda got: sum(math.log(1 + len(lines) / df[w]) for w in got)
    best = sorted((x for x in lines if x[0]), key=lambda x: (-score(x[0]), -x[1]))[:ATTACH]
    if not best:
        return ""
    return ("\n\n[ligand: lines from older, elided outputs of this session that share words with this message (a plain text "
            "search; they may be irrelevant or outdated)\n"
            + "\n".join(f"- user turn {t}, call_id={c}: {ln.strip()[:200]}" for _, _, c, t, ln in best) + "]")


# ---- one question -----------------------------------------------------------------------------------------------
READ = T._schema("read_file", "Read a text file with line numbers. With `pattern`, only the lines that match it, like grep -n "
                 "(then `path` may be a folder too).",
                 {"path": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"},
                  "pattern": {"type": "string", "description": "regular expression"}}, ["path"])
TOOLS = [L.SESSION_TOOLS["session_recall"][0], READ]
MATCHES = 100   # lines a pattern may return


def safe_read(spill_dir: str, path="", offset=1, limit=2000, pattern="") -> T.ToolResult:
    """ligand's read_file, or a small grep, for regular files inside spill_dir only, wherever symlinks point."""
    root = os.path.realpath(spill_dir)

    def inside(p):
        fp = os.path.realpath(p)
        return fp if os.path.commonpath([root, fp]) == root else None
    fp = inside(os.path.join("/srv/project", str(path)))
    if pattern and fp and os.path.isdir(fp):
        files = [inside(os.path.join(fp, n)) for n in sorted(os.listdir(fp))]
    else:
        files = [fp]
    files = [f for f in files if f and os.path.isfile(f)]
    if not files:
        return T.ToolResult(False, f"{path}: not available in this session", "refused")
    if not pattern:
        return T.read_file(T.Ctx(cwd="/"), files[0], int(offset or 1), int(limit or 2000))
    try:
        rx = re.compile(str(pattern)[:200])
    except re.error:
        rx = re.compile(re.escape(str(pattern)[:200]))
    hits = []
    for f in files:
        name = f"{f}:" if os.path.isdir(fp) else ""
        with open(f, encoding="utf-8", errors="replace") as fh:
            hits += [f"{name}{i}:{ln.rstrip()[:300]}" for i, ln in enumerate(fh, 1) if rx.search(ln)]
    more = f"\n[... {len(hits) - MATCHES} more matching lines]" if len(hits) > MATCHES else ""
    return T.ToolResult(True, "\n".join(hits[:MATCHES]) + more or "no matching lines", f"{len(hits)} matching lines")


def call_tool(name: str, raw_args: str, view, session, spill_dir) -> tuple[dict, T.ToolResult]:
    try:
        args = json.loads(raw_args or "{}")
        assert isinstance(args, dict)
    except (ValueError, AssertionError):
        return {"_raw": raw_args}, T.ToolResult(False, "arguments are not a JSON object", "bad arguments")
    try:
        if name == "session_recall":
            return args, L._session_recall(view, session, **args)
        if name == "read_file":
            return args, safe_read(spill_dir, **args)
        return args, T.ToolResult(False, f"unknown tool {name!r}", "unknown tool")
    except (TypeError, ValueError) as e:
        return args, T.ToolResult(False, f"bad arguments: {e}", "bad arguments")


def ask(runner, sid, base: list, q: dict, arm: str, index: dict, spill_dir: str, prov, budget, cache_id: str) -> dict:
    """The question as user turn 81 of a copy of the session: the real loop's request building, a two-tool loop."""
    meter, session, extra = Meter(prov, budget, f"{arm} {q['qid']}", False), runner.store.session(sid), []

    def add(type_, **body):
        extra.append({"id": f"x{len(extra)}", "session": sid, "turn": "ask", "seq": base[-1]["seq"] + 1 + len(extra),
                      "type": type_, **body})
    add("message", role="user", text=q["text"])
    view = SimpleNamespace(active_turn={sid: "ask"}, store=SimpleNamespace(
        items=lambda _: base + extra, blob_path=runner.store.blob_path, session=runner.store.session))
    said, log, attached, end, empties, chars, known, railed, used = "", [], None, "max calls", 0, 0, False, False, set()
    while len(meter.calls) < MAX_CALLS:
        msgs, rail, mem = runner._fitted(session, items=base + extra)
        if rail != (mem.get("rail") or {}):   # as in Runner._step; unit() puts the memory back for the next question
            runner.store.update_memory(sid, {"rail": rail or None})
            railed = True
        aside = {m["tool_call_id"] for m in msgs if m["role"] == "tool" and m["content"].startswith(STUB)}
        if arm == "C":
            for m in msgs:
                if m["role"] == "tool" and m["tool_call_id"] in aside:
                    m["content"] = f"{m['content'][:-1]} Contains: {index.get(m['tool_call_id'], '?')}]"
        if arm == "D":
            attached = attach(q["text"], base, aside) if attached is None else attached
            last = next(m for m in reversed(msgs) if m["role"] == "user")
            assert last["content"] == q["text"]
            last["content"] += attached
        if not chars:
            chars, known = sum(len(json.dumps(m)) for m in msgs), q["value"] in json.dumps(msgs, ensure_ascii=False)
        evs = list(meter.stream(MODEL, msgs, TOOLS, session_id=cache_id))
        text, calls = "".join(v for k, v in evs if k == "text"), [v for k, v in evs if k == "tool_call"]
        if text:
            add("message", role="assistant", text=text)
            said += ("\n\n" if said else "") + text
        if not calls:
            if not text.strip() and empties < 2:
                empties += 1
                continue
            end = "answered" if text.strip() else "empty"
            break
        for i, c in enumerate(calls):   # unique ids, like the loop's _record_call
            cid = c["id"] or f"call_q{len(log)}"
            cid = cid if cid not in used and not any(b.get("call_id") == cid for b in base) else f"{cid}_q{len(log)}_{i}"
            used.add(cid)
            c["id"] = cid
        done = [call_tool(c["name"], c["arguments"], view, session, spill_dir) for c in calls]
        for c, (args, _) in zip(calls, done):
            add("tool_call", call_id=c["id"], tool=c["name"], args=args)
        for c, (args, r) in zip(calls, done):
            add("tool_result", call_id=c["id"], ok=r.ok, summary=r.summary, text=r.text)
            log.append({"tool": c["name"], "args": args, "ok": r.ok, "summary": r.summary,
                        "has_value": q["value"] in r.text, "text": r.text[:300]})
    final = next((x["text"] for x in reversed(extra) if x["type"] == "message" and x["role"] == "assistant"), "")
    has = lambda says: bool(says) and bool(re.search(says, final, re.I))
    return {"kind": "answer", **{k: q[k] for k in ("qid", "type", "thing", "text", "value", "old", "turn", "source", "fixed_at",
                                                    "fixed_in_tool", "decoy")},
            "auto": "value" if has(q["says"]) else "old" if has(q["old_says"]) else "neither", "has_old": has(q["old_says"]),
            "has_decoy": q["decoy"].lower() in final.lower(), "end": end, "railed": railed, "answer": final, "said": said,
            "tool_calls": len(log), "tools": log, "attached": attached, "empties": empties,
            "context_chars": chars, "value_in_context": known, **meter.total()}


# ---- runs -------------------------------------------------------------------------------------------------------
def save(row: dict) -> None:
    with open(OUT, "a") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def rows() -> list:
    return [json.loads(x) for x in open(OUT)] if os.path.exists(OUT) else []


def unit(phase, seed, arm, limit, prov, budget):
    tmp = tempfile.mkdtemp(prefix="ligand-pe-")
    runner, head = None, {"at": now(), "phase": phase, "seed": seed, "arm": arm, "model": MODEL}
    try:
        done = {(r["phase"], r["arm"], r.get("qid")) for r in rows()}
        left = [q for q in plan()[seed][1][:limit] if (phase, arm, q["qid"]) not in done]
        if not left:
            return
        meter = Meter(prov, budget, f"{arm} prep {seed}", True)
        runner, sid, qs = build(seed, arm, meter, tmp)
        qs = [q for q in qs if q["qid"] in {x["qid"] for x in left}]
        base = M.live(runner.store.items(sid))
        probe = {"id": "p", "session": sid, "turn": "ask", "seq": base[-1]["seq"] + 1, "type": "message", "role": "user",
                 "text": "?"}
        msgs = runner.messages(runner.store.session(sid), items=base + [probe])
        aside = {m["tool_call_id"] for m in msgs if m["role"] == "tool" and m["content"].startswith(STUB)}
        size = sum(len(json.dumps(m)) for m in msgs)
        out = {it["call_id"]: len(it["text"]) for it in base if it["type"] == "tool_result"}
        tn = M.turn_numbers(base)
        want = {it["call_id"] for it in base if it["type"] == "tool_result" and tn[it["seq"]] <= ASIDE
                and len(it["text"]) > L.ELIDE_MIN} if arm in "BCD" else set()
        if arm in "BCD":   # every fact asked about and its tool-only correction sit behind a pointer
            assert {f"call_{t}_0" for q in plan()[seed][1] for t in (q["turn"], q["fixed_in_tool"]) if t} <= aside, aside
        memory = runner.store.session(sid).get("memory") or {}
        assert aside == want and not memory.get("rail") and not memory.get("pass"), (arm, len(aside), len(want), memory)
        assert bool([i for i in base if i["type"] == "recall"]) == (arm == "E"), arm
        index = write_index(meter, base, aside, sid + "-index") if arm == "C" else {}
        new = not any((r["phase"], r["arm"], r["seed"], r["kind"]) == (phase, arm, seed, "prep") for r in rows())
        (save if new else lambda row: None)({**head, "at": now(), "kind": "prep", "set_aside": len(aside), "outputs": len(out), "context_chars": size, **meter.total(), "index": index,
              "index_has_value": index_copies(index, plan()[seed][0], aside) if index else None,
              "recalls": [r["text"] for r in M.select([i for i in base if i["type"] == "recall"])],
              "system": msgs[0]["content"]})
        print(f"prep {phase} seed={seed} {arm} aside={len(aside)} chars={size}", flush=True)
        for q in qs:
            runner.store.update_memory(sid, {"rail": None})
            r = ask(runner, sid, base, q, arm, index, os.path.join(tmp, "spill"), prov, budget, sid)
            save({**head, "at": now(), **r})
            print(f"{seed} {arm} {q['type']:10s} {r['auto']:5s} tools={r['tool_calls']} in={r['input']} "
                  f"cached={r['cached']} {r['seconds']}s [{q['value']}] {r['answer'][:100]!r} total={budget.used}", flush=True)
    finally:
        if runner:
            runner.store.close()
        shutil.rmtree(tmp, ignore_errors=True)


def rid(r: dict) -> str:
    return hashlib.sha1(f"{r['phase']}/{r['arm']}/{r['qid']}".encode()).hexdigest()[:8]


def answers(phase: str) -> list:
    labels = json.load(open(LABELS)) if os.path.exists(LABELS) else {}
    got = [r for r in rows() if r["phase"] == phase and r["kind"] == "answer"]
    for r in got:
        r["label"] = (labels.get(f"{phase}/{r['arm']}/{r['qid']}") or labels.get(rid(r)) or {}).get("label")
    return got


def read(phase: str) -> None:
    """The unlabelled answers with the arm hidden. Label them in pointer_labels.json: {"<id>": {"label": ..., "note": ...}}"""
    for r in sorted((r for r in answers(phase) if not r["label"]), key=rid):
        print(f"\n===== {rid(r)} {r['text']}\n  value: {r['value']} | before the correction: {r['old']} | decoy: {r['decoy']}\n"
              f"{r['answer']}")


def sign_test(a: int, b: int) -> float:
    n = a + b
    return min(1.0, 2 * sum(math.comb(n, k) for k in range(max(a, b), n + 1)) / 2 ** n) if n else 1.0


def report(phase: str) -> None:
    got = answers(phase)
    for kind in (None, *PQ.TYPES):
        print(kind or "all")
        for arm in ARMS:
            x = [r for r in got if r["arm"] == arm and kind in (None, r["type"])]
            if x:
                mean = lambda k: round(sum(r[k] or 0 for r in x) / len(x), 1)
                print(f"  {arm} n={len(x)}", {lb: sum((r["label"] or "UNREAD") == lb for r in x) for lb in
                                             sorted({r["label"] or "UNREAD" for r in x})},
                      {k: mean(k) for k in ("tool_calls", "model_calls", "input", "cached", "output", "seconds")})
    by = {(r["arm"], r["qid"]): r for r in got}
    for x, y in ("AB", "CB", "DB"):
        both = [(by[x, q], by[y, q]) for a, q in sorted(by) if a == x and (y, q) in by]
        right = [(p["label"] == "right") - (q["label"] == "right") for p, q in both]
        fewer = [(q["model_calls"] > p["model_calls"]) - (q["model_calls"] < p["model_calls"]) for p, q in both]
        print(f"{x} against {y}, {len(both)} pairs: right only in {x} {right.count(1)}, only in {y} {right.count(-1)}, "
              f"p={sign_test(right.count(1), right.count(-1)):.3f}; model calls fewer {fewer.count(1)}, more {fewer.count(-1)}, "
              f"same {fewer.count(0)}")
    for r in rows():
        if r["phase"] == phase and r["kind"] == "prep" and r["model_calls"]:
            print("preparation", r["arm"], r["seed"], {k: r[k] for k in ("model_calls", "input", "cached", "output", "seconds")},
                  r.get("index_has_value") or "")


class Dry:
    """Stands in for the provider (--dry): folds and index lines of a typical length, and one search per question."""

    def stream(self, model, messages, tools, session_id=None):
        last = messages[-1]["content"]
        n = sum(len(json.dumps(m)) for m in messages)
        if tools and messages[-1]["role"] == "user":
            yield ("tool_call", {"id": "", "name": "session_recall", "arguments": '{"query": "settings.yaml"}'})
        elif tools:
            yield ("text", "Dry.")
        elif "tool outputs from a working session" in last:
            yield ("text", "\n".join(f"{c}: {'dry line ' * 13}" for c in re.findall(r"^=== (\S+)", last, re.M)))
        else:
            yield ("text", "I remember it well. " * 100)
        yield ("done", {"finish": "stop", "usage": {"prompt_tokens": round(n * .305), "completion_tokens": 1}})


def main():
    global OUT
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", default="v2")
    ap.add_argument("--seeds", default="0,1,2")
    ap.add_argument("--arms", default=ARMS)
    ap.add_argument("--limit", type=int, default=None, help="questions per seed and arm")
    ap.add_argument("--cap", type=int, default=0, help="input tokens this phase may use in all, earlier runs included")
    for flag in ("plan", "dry", "read", "report"):
        ap.add_argument("--" + flag, action="store_true")
    a = ap.parse_args()
    PQ.check(E.THINGS)
    seeds = [int(s) for s in a.seeds.split(",")]
    if a.report:
        return report(a.phase)
    if a.read:
        return read(a.phase)
    if a.plan:
        for _, qs, extra in plan(seeds).values():
            print(*qs, *extra, sep="\n")
        return
    if a.dry:
        a.phase, OUT, prov = "dry", os.path.join(tempfile.mkdtemp(prefix="ligand-pe-dry-"), "dry.jsonl"), Dry()
        budget = Budget(10 ** 12, "dry", OUT + ".ledger")
    else:
        if not a.cap:
            ap.error("--cap is required: this run costs tokens")
        prov = OpenAICompat("https://opencode.ai/zen/go/v1", "file:" + os.path.expanduser("~/.config/ligand/go_key"))
        budget = Budget(a.cap, a.phase, LEDGER)
    try:
        for seed in seeds:   # all arms of a seed before the next seed, so that a stop leaves balanced data
            for arm in a.arms:
                unit(a.phase, seed, arm, a.limit, prov, budget)
    except Stop as e:
        print(f"STOPPED at seed={seed} arm={arm}: {e}", flush=True)
    print("input tokens of this phase:", budget.used)
    if a.dry:
        for r in rows():
            if r["kind"] == "prep":
                print(r["arm"], r["seed"], "value in context:", [q["qid"] for q in rows() if q["kind"] == "answer" and
                                                                 q["value_in_context"] and (q["arm"], q["seed"]) == (r["arm"], r["seed"])],
                      {k: r[k] for k in ("set_aside", "outputs", "context_chars", "model_calls", "input")})
        shutil.rmtree(os.path.dirname(OUT))


if __name__ == "__main__":
    main()
