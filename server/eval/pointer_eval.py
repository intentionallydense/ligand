"""Pointer eval: do facts get lost when old tool outputs are replaced by a pointer, if the agent can go and read them?

The sessions are memory_eval's (80 turns, 24 planted facts, filler tool output, four facts corrected later), plus three
near-miss decoys per session (a similar key with another value). One question at a time, each in a fresh copy of the
session, with no hint that anything is missing. Every arm has the same two tools, ligand's session_recall and read_file
(limited to this run's spill folder). Arms:

  A  full       every tool output verbatim in context (KEEP_TURNS and HARD_CHARS lifted)
  B  pointer    outputs older than KEEP_TURNS are ligand's present stub
  C  index      B, and each stub ends in one line saying what is in the output, written by the same model when the
                output is set aside, several outputs per call
  D  attach     B, and the harness searches the set-aside outputs for words of the user's message and attaches the
                best matching lines (plain text search, no model call)
  E  rolling    ligand's present memory folding

  python3 eval/pointer_eval.py --phase pilot --seeds 0 --limit 3
  python3 eval/pointer_eval.py --phase full --seeds 0,1,2

Raw answers are appended to eval/pointer_results.jsonl as they come; a rerun skips what is there. `auto` only says
whether the exact value occurs in the answer, and an answer can quote the value and still refuse to use it, so all
answers are read and classified by hand in pointer_labels.json (right | asks | unknown | wrong | stale).
--report prints the table for a phase from both files.
The model never gets a shell: call_tool() knows two tools and nothing else.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import shutil
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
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
OUT, LABELS = os.path.join(HERE, "pointer_results.jsonl"), os.path.join(HERE, "pointer_labels.json")
STUB = "[ligand: older output elided"
BASE = P.BASE_DEFAULT.replace('Sylvia\'s server "tin"', "a server")   # no names in what we send
assert "Sylvia" not in BASE
# after pilot 1: every arm spent most of its calls trying to re-check config/settings.yaml, which the eval can't offer
BASE = BASE.replace("with real files, git and tools.", "with real files, git and tools. At the moment the project folder is "
                    "offline: there is no shell, and its files can't be read.")
assert "offline" in BASE
# ... and a code like ZK-3044 isn't believable as a number of days, so those things are planted but never asked about
NUMERIC = {"metrics exporter port", "API rate limit", "cron schedule for reports", "default timezone", "max upload size",
           "log retention days", "SLA response time", "canary percentage", "secret rotation interval",
           "queue visibility timeout"}
M.HARD_CHARS = 10 ** 9    # for A; check_sizes() asserts that the other arms would not have reached the real cap
REAL_HARD = 300_000


# ---- provider: usage, retries, a hard budget --------------------------------------------------------------------
class BudgetStop(Exception):
    pass


class Budget:
    def __init__(self, cap: int):
        self.cap, self.used, self.lock, self.slots = cap, 0, threading.Lock(), threading.Semaphore(3)


class Meter:
    """The provider for one unit of work: logs usage and seconds per call, retries hiccups, stops at the budget."""

    def __init__(self, prov, budget):
        self.prov, self.budget, self.calls, self.model_info = prov, budget, [], {}

    def stream(self, model, messages, tools, session_id=None):
        for attempt in range(4):
            if self.budget.used >= self.budget.cap:
                raise BudgetStop(f"{self.budget.used} input tokens used")
            evs, t0 = [], time.monotonic()
            try:
                with self.budget.slots:
                    t0 = time.monotonic()
                    evs = list(self.prov.stream(model, messages, tools, session_id=session_id))
            except RateLimited as e:
                if attempt == 3 or e.retry_after > 300:
                    raise
                time.sleep(e.retry_after)
                continue
            except (ProviderError, OSError, ValueError) as e:
                print("  provider:", type(e).__name__, str(e)[:200], flush=True)
                if attempt == 3:
                    raise
                time.sleep(5 * (attempt + 1))
                continue
            u = U.normalize(next((v.get("usage") for k, v in evs if k == "done"), None))
            with self.budget.lock:
                self.budget.used += u["prompt_tokens"] or sum(len(json.dumps(m)) for m in messages) // 3
            self.calls.append({**u, "seconds": time.monotonic() - t0})
            yield from evs
            return

    def total(self) -> dict:
        s = lambda k: sum(c[k] or 0 for c in self.calls)
        return {"model_calls": len(self.calls), "input": s("prompt_tokens"), "cached": s("cached_tokens"),
                "output": s("completion_tokens"), "reasoning": s("reasoning_tokens"),
                "seconds": round(s("seconds"), 1), "unreported": sum(c["prompt_tokens"] is None for c in self.calls)}


# ---- the session ------------------------------------------------------------------------------------------------
class FullRunner(L.Runner):
    @staticmethod
    def elision(items, raw, session=None):
        return 0, L.Runner.elision(items, raw, session)[1]


def no_worker(name, args, ctx):   # nothing here may read instruction files or run commands
    return T.ToolResult(False, "not available in the eval", "not available")


class Planting:
    """The store while a session is built: gives tool results what the real loop records (byte count, summary, spill
    file) and slips the decoys in, without touching memory_eval's random stream."""

    def __init__(self, store, spill_dir, decoys):
        self.store, self.spill_dir, self.decoys = store, spill_dir, decoys

    def __getattr__(self, k):
        return getattr(self.store, k)

    def add_item(self, sid, turn, actor, type_, body):
        if type_ == "tool_result":
            lines = body["text"].split("\n")
            for d in self.decoys:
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


def choose(seed: int, facts: list) -> list:
    """12 questions: 4 of each type, 2 about corrected facts, tool-only ones first. The order alternates the types."""
    facts = [f for f in facts if f["thing"] not in NUMERIC]
    rng = random.Random(f"questions-{seed}")
    last = (TURNS + 1 - L.KEEP_TURNS) // L.ELIDE_BATCH * L.ELIDE_BATCH   # tool facts after this turn are never set aside
    tool = [f for f in facts if f["source"] == "tool" and f["turn"] <= last]
    fixed = [f for f in tool if "old" in f]
    fixed = rng.sample(fixed, min(2, len(fixed)))
    fixed += rng.sample([f for f in facts if "old" in f and f["source"] == "user"], 2 - len(fixed))
    plain = [f for f in tool if "old" not in f]
    rng.shuffle(plain)
    told = [f for f in facts if f["source"] == "user" and "old" not in f]
    rng.shuffle(told)
    kinds = [PQ.TYPES[(seed + i) % 3] for i in range(12)]   # the corrected ones come first: types differ by seed
    qs = [{"qid": f"{seed}-{i}", "type": k, "thing": f["thing"], "text": PQ.question(f["thing"], k), "value": f["value"],
           "old": f.get("old"), "turn": f["turn"], "source": f["source"]}
          for i, (f, k) in enumerate(zip((fixed + plain + told)[:12], kinds))]
    rng.shuffle(qs)
    for q in rng.sample([q for q in qs if q["source"] == "tool"], 3):
        q["decoy"] = {"turn": rng.choice([t for t in range(1, last) if t != q["turn"]]), "pos": rng.random(),
                      "value": E.code(rng)}
        q["decoy"]["line"] = f"config/settings.yaml:{rng.randint(1, 300)}: {PQ.Q[q['thing']][2]}: {q['decoy']['value']}"
    nth = {q["qid"]: sum(p["type"] == q["type"] for p in qs[:i]) for i, q in enumerate(qs)}
    return sorted(qs, key=lambda q: (nth[q["qid"]], PQ.TYPES.index(q["type"])))


def build(seed: int, arm: str, meter: Meter, tmp: str):
    """-> (runner, sid, questions); for E the history is folded as it grows, like memory_eval's `rolling`."""
    rng = random.Random(seed)
    store = Store(os.path.join(tmp, "data"))
    human, _ = store.add_participant("u", "human", "User")
    agent, _ = store.add_participant("a", "agent", "Agent", MODEL, "ligand")
    runner = (FullRunner if arm == "A" else L.Runner)(store, {"go": meter}, {MODEL: "go"}, executor=no_worker)
    store.set_setting(P.BASE_KEY, {"text": BASE})
    sid = new_id("ses")
    store.create_session({"id": sid, "title": "eval", "agent": agent["id"], "model": MODEL,
                          "placement": {"kind": "tin", "path": "/srv/project"}, "mode": "bypass", "state": "idle",
                          "updated": now(), "created": now()}, human["id"])
    facts = E.plan(rng, TURNS, E.N_FACTS, E.N_CORRECTIONS)
    qs = choose(seed, facts)
    planting = Planting(store, os.path.join(tmp, "spill"), [q["decoy"] for q in qs if "decoy" in q])
    for i in range(1, TURNS + 1):
        E.add_turn(planting, sid, human, agent, i, facts, rng)
        for _ in range(M.MAX_UNITS if arm == "E" else 0):
            for attempt in range(3):
                try:
                    more = runner.folder.fold_once(sid)
                    break
                except M.FoldError:
                    if attempt == 2:
                        raise
            if not more:
                break
    return runner, sid, qs


# ---- arm C: one line per set-aside output -----------------------------------------------------------------------
INDEX_PROMPT = ("Below are {n} tool outputs from a working session. They are about to be set aside to save context; only "
                "one line about each stays visible, next to a link to the full output. For each, write one short line "
                "(at most 25 words) that says what is in it, specific enough to tell later which output to reopen. "
                "Reply with exactly one line per output, in the form `<id>: <line>`.\n\n{outs}")


def write_index(meter: Meter, items: list, aside: set, cache_id: str) -> dict:
    """call_id -> line. Batches are what the real elision sets aside at once: ELIDE_BATCH turns. No question in sight."""
    tn, batches, cmd = M.turn_numbers(items), {}, {}
    for it in items:
        if it["type"] == "tool_call":
            cmd[it["call_id"]] = it["args"].get("command", "")
        if it["type"] == "tool_result" and it["call_id"] in aside:
            batches.setdefault((tn[it["seq"]] - 1) // L.ELIDE_BATCH, []).append(it)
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
TOOLS = [L.SESSION_TOOLS["session_recall"][0], T.TOOLS["read_file"][0]]


def safe_read(spill_dir: str, path="", offset=1, limit=2000) -> T.ToolResult:
    root, fp = os.path.realpath(spill_dir), os.path.realpath(os.path.join("/srv/project", str(path)))
    if os.path.commonpath([root, fp]) != root or not os.path.isfile(fp):
        return T.ToolResult(False, f"{path}: not available in this session", "refused")
    return T.read_file(T.Ctx(cwd="/"), fp, int(offset or 1), int(limit or 2000))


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
    meter, session, extra = Meter(prov, budget), runner.store.session(sid), []

    def add(type_, **body):
        extra.append({"id": f"x{len(extra)}", "session": sid, "turn": "ask", "seq": base[-1]["seq"] + 1 + len(extra),
                      "type": type_, **body})
    add("message", role="user", text=q["text"])
    view = SimpleNamespace(store=SimpleNamespace(items=lambda _: base + extra, blob_path=runner.store.blob_path))
    said, log, attached, end, empties, chars, known, used = "", [], None, "max calls", 0, 0, False, set()
    while len(meter.calls) < MAX_CALLS:
        msgs = runner.messages(session, items=base + extra)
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
            chars, known = sum(len(json.dumps(m)) for m in msgs), q["value"] in json.dumps(msgs)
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
    has = lambda v: bool(v) and v.lower() in final.lower()
    return {"kind": "answer", **{k: q[k] for k in ("qid", "type", "thing", "text", "value", "old", "turn", "source")},
            "decoy": (q.get("decoy") or {}).get("line"), "auto": "right" if has(q["value"]) else
            "stale" if has(q["old"]) else "READ", "has_old": has(q["old"]),
            "has_decoy": has((q.get("decoy") or {}).get("value")), "end": end, "answer": final, "said": said,
            "tool_calls": len(log), "tools": log, "attached": attached, "empties": empties,
            "context_chars": chars, "value_in_context": known, **meter.total()}


# ---- runs -------------------------------------------------------------------------------------------------------
write_lock = threading.Lock()


def save(row: dict) -> None:
    with write_lock, open(OUT, "a") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def rows() -> list:
    return [json.loads(x) for x in open(OUT)] if os.path.exists(OUT) else []


def unit(phase, seed, arm, limit, prov, budget):
    tmp = tempfile.mkdtemp(prefix="ligand-pe-")
    runner, meter, head = None, None, {"at": now(), "phase": phase, "seed": seed, "arm": arm, "model": MODEL}
    try:
        done = {(r["phase"], r["arm"], r.get("qid")) for r in rows()}
        left = [q for q in choose(seed, E.plan(random.Random(seed), TURNS, E.N_FACTS, E.N_CORRECTIONS))[:limit]
                if (phase, arm, q["qid"]) not in done]
        if not left:
            return
        meter = Meter(prov, budget)
        runner, sid, qs = build(seed, arm, meter, tmp)
        qs = [q for q in qs if q["qid"] in {x["qid"] for x in left}]
        base = M.live(runner.store.items(sid))
        probe = {"id": "p", "session": sid, "turn": "ask", "seq": base[-1]["seq"] + 1, "type": "message", "role": "user",
                 "text": "?"}
        msgs = runner.messages(runner.store.session(sid), items=base + [probe])
        aside = {m["tool_call_id"] for m in msgs if m["role"] == "tool" and m["content"].startswith(STUB)}
        size = sum(len(json.dumps(m)) for m in msgs)
        assert (arm == "A") == (not aside) and (arm == "A" or size < REAL_HARD), (arm, len(aside), size)
        index = write_index(meter, base, aside, sid + "-index") if arm == "C" else {}
        save({**head, "at": now(), "kind": "prep", "set_aside": len(aside), "context_chars": size, **meter.total(), "index": index,
              "recalls": [r["text"] for r in M.select([i for i in base if i["type"] == "recall"])],
              "system": msgs[0]["content"]})
        meter = None   # its usage is in the file now
        print(f"prep {phase} seed={seed} {arm} aside={len(aside)} chars={size}", flush=True)
        for q in qs:
            r = ask(runner, sid, base, q, arm, index, os.path.join(tmp, "spill"), prov, budget, sid)
            save({**head, "at": now(), **r})
            print(f"{seed} {arm} {q['type']:10s} {r['auto']:5s} tools={r['tool_calls']} in={r['input']} "
                  f"cached={r['cached']} {r['seconds']}s [{q['value']}] {r['answer'][:100]!r} total={budget.used}", flush=True)
    finally:
        if meter and meter.calls:   # stopped half way: it was paid for all the same
            save({**head, "kind": "lost", **meter.total()})
        if runner:
            runner.store.close()
        shutil.rmtree(tmp, ignore_errors=True)


def report(phase: str) -> None:
    labels = json.load(open(LABELS))
    got = [r for r in rows() if r["phase"] == phase and r["kind"] == "answer"]
    for r in got:
        r["label"] = labels.get(f"{phase}/{r['arm']}/{r['qid']}", {}).get("label", "UNREAD")
    for kind in (None, *PQ.TYPES):
        print(kind or "all")
        for arm in ARMS:
            x = [r for r in got if r["arm"] == arm and kind in (None, r["type"])]
            if x:
                mean = lambda k: round(sum(r[k] or 0 for r in x) / len(x), 1)
                print(f"  {arm} n={len(x)}", {lb: sum(r["label"] == lb for r in x) for lb in sorted({r["label"] for r in x})},
                      {k: mean(k) for k in ("tool_calls", "model_calls", "input", "cached", "output", "seconds")})
    print("preparation", [(r["arm"], r["seed"], r["model_calls"], r["input"], r["output"], r["seconds"]) for r in rows()
                          if r["phase"] == phase and r["kind"] == "prep" and r["model_calls"]])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", default="pilot")
    ap.add_argument("--seeds", default="0")
    ap.add_argument("--arms", default=ARMS)
    ap.add_argument("--limit", type=int, default=None, help="questions per seed and arm")
    ap.add_argument("--cap", type=int, default=9_800_000, help="input tokens over all runs in the results file")
    ap.add_argument("--report", action="store_true", help="print the table for --phase; no model calls")
    ap.add_argument("--plan", action="store_true", help="print the questions; no model calls")
    a = ap.parse_args()
    PQ.check(E.THINGS)
    seeds = [int(s) for s in a.seeds.split(",")]
    if a.report:
        return report(a.phase)
    if a.plan:
        for s in seeds:
            for q in choose(s, E.plan(random.Random(s), TURNS, E.N_FACTS, E.N_CORRECTIONS)):
                print(q)
        return
    budget = Budget(a.cap)
    budget.used = sum(r.get("input") or 0 for r in rows())
    prov = OpenAICompat("https://opencode.ai/zen/go/v1", "file:" + os.path.expanduser("~/.config/ligand/go_key"))
    with ThreadPoolExecutor(3) as ex:
        jobs = [(s, arm, ex.submit(unit, a.phase, s, arm, a.limit, prov, budget)) for s in seeds for arm in a.arms]
    for s, arm, j in jobs:
        if j.exception():
            print(f"FAILED seed={s} arm={arm}: {type(j.exception()).__name__}: {str(j.exception())[:300]}", flush=True)
    print("input tokens so far:", budget.used)


if __name__ == "__main__":
    main()
