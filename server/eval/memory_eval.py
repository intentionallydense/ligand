"""Memory eval: does the session still know what it was told early on, after its history has been folded?

A long synthetic session is built straight into a temp store, with no model calls for the padding. Twelve facts
are planted across its turns: numbers, names, a preference, decisions with reasons, and one fact that is later
corrected (to test that the newer value wins). Then one of these strategies compresses the history, using a
real model:

  rolling   ligand's memory (memory.py): first-person L1 recalls, merged upward, plus a raw tail
  summary   the common approach: one third-person summary of everything older than the tail, redone as it grows
  truncate  oldest history simply dropped, raw tail only (lower bound)
  full      no compression (upper bound, if it fits the model's window)

All of them work to the same token budget, as in a real session (memory.Limits): they compress when the request is at
80% of it, down to 65%. --budget sets it; the default here is small, so that an 80-turn session is compressed at all.

Finally the model is asked all twelve questions in one turn and graded by keywords.

  python3 eval/memory_eval.py --model deepseek-v4.1-flash --strategies rolling,summary,truncate,full --seeds 2

Uses the OpenCode Go key at ~/.config/ligand/go_key. Results are appended to eval/results.jsonl.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import memory as M  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.provider import OpenAICompat  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402

N_FACTS, N_CORRECTIONS = 24, 4
FILLER_TASKS = ["refactor the config loader", "add retries to the uploader", "write tests for the parser",
                "fix the date handling in reports", "speed up the search index", "clean up logging",
                "update the CLI help text", "investigate the memory growth", "tidy the Dockerfile"]


def filler_output(rng: random.Random, n: int) -> str:
    lines = []
    for i in range(n):
        lines.append(f"src/module_{rng.randint(1, 40)}.py:{rng.randint(1, 900)}: "
                     + rng.choice(["def handle(self, req):", "    return self._cache.get(key)", "import os",
                                   "    logger.debug('state=%s', state)", "class Loader(Base):",
                                   "    if not ok: raise ValueError(msg)", "# TODO: remove after migration"]))
    return "\n".join(lines)


THINGS = ["staging box", "metrics exporter port", "on-call pager code", "VPN group", "invoice S3 prefix",
          "flaky test", "auth service owner", "API rate limit", "release branch prefix", "backup bucket",
          "customer ID prefix", "feature flag for the new UI", "Postgres replica host", "cron schedule for reports",
          "default timezone", "max upload size", "log retention days", "build cache key", "license server",
          "design review channel", "SLA response time", "deprecated endpoint", "canary percentage",
          "secret rotation interval", "support email alias", "GPU node label", "sentry project slug",
          "queue visibility timeout", "dashboard owner", "font for the docs site"]


def code(rng):
    return rng.choice(["QX", "MV", "TR", "LB", "ZK", "PN", "HC", "WD"]) + "-" + str(rng.randint(1000, 9999))


def plan(rng: random.Random, turns: int, n_facts: int, corrections: int):
    """Facts at random turns: half told by the user, half found by the agent in tool output; a few corrected later."""
    things = rng.sample(THINGS, n_facts)
    at = sorted(rng.sample(range(1, turns - 8), n_facts))
    facts = [{"thing": t, "value": code(rng), "turn": tu, "source": rng.choice(["user", "tool"])}
             for t, tu in zip(things, at)]
    for f in rng.sample([f for f in facts if f["turn"] < turns - 20], corrections):
        f["old"] = f["value"]
        f["value"] = code(rng)
        f["fixed_at"] = rng.randint(f["turn"] + 5, turns - 6)
    return facts


def add_turn(store, sid, human, agent, i, facts, rng):
    t = store.create_turn({"id": new_id("trn"), "session": sid, "actor": human["id"], "client_id": f"c{i}",
                           "started": now(), "ended": None})
    said = [f"Note: the {f['thing']} is {f.get('old', f['value'])}." for f in facts
            if f["turn"] == i and f["source"] == "user"]
    said += [f"Correction: the {f['thing']} is now {f['value']}, not {f['old']}." for f in facts
             if f.get("fixed_at") == i]
    task = rng.choice(FILLER_TASKS)
    store.add_item(sid, t["id"], human["id"], "message", {"role": "user", "text": " ".join(said + [f"Please {task}."])})
    found = [f for f in facts if f["turn"] == i and f["source"] == "tool"]
    for k in range(rng.randint(1, 3)):
        cid = f"call_{i}_{k}"
        cmd = rng.choice(["grep -rn handle src/", "pytest -q tests/", "cat src/module_12.py", "git diff"])
        out = filler_output(rng, rng.randint(20, 60)).split("\n")
        if k == 0:
            for f in found:
                out.insert(rng.randint(0, len(out)), f"config/settings.yaml:{rng.randint(1, 300)}: "
                                                      f"{f['thing'].replace(' ', '_')}: {f.get('old', f['value'])}")
        store.add_item(sid, t["id"], agent["id"], "tool_call", {"call_id": cid, "tool": "bash", "args": {"command": cmd}})
        store.add_item(sid, t["id"], agent["id"], "tool_result",
                       {"call_id": cid, "ok": True, "summary": cmd, "text": "\n".join(out)})
    store.add_item(sid, t["id"], agent["id"], "message",
                   {"role": "assistant", "text": f"Done with '{task}'; tests pass."})
    store.end_turn(t["id"])


SUMMARY_PROMPT = ("[ligand memory] Summarise the conversation above so it can replace it: the user's requests, "
                  "decisions, important facts, names, numbers and preferences, and current state. Under 600 words.")


def cut_point(runner: Runner, sid: str):
    """For the baselines, at the same sizes as ligand's folding: (items, recalls, raw, where to cut raw) once the request
    is at the high mark, so that what stays raw brings it to the low mark or just under; else None."""
    session = runner.store.session(sid)
    items, lim = runner.store.items(sid), runner.limits(session)
    total = runner.unrailed(session, items)
    sel, raw = M.split(items)
    if total < lim.high or not raw:
        return None
    sizes, gone = M.sent_sizes(raw, 0, 0, 0), 0
    for a, b in zip([0] + M.boundaries(raw), M.boundaries(raw)):
        gone += sum(sizes[a:b])
        if total - lim.tokens(gone) <= lim.low:
            return items, sel, raw, b
    return None


def fold_summary(runner: Runner, sid: str) -> bool:
    """Baseline: one summary (level 99) of everything before the raw tail, re-summarised as history grows."""
    st = runner.store
    session = st.session(sid)
    at = cut_point(runner, sid)
    if not at:
        return False
    items, sel, raw, end = at
    chunk = raw[:end]
    prev = [m for r in sel for m in M.exchange(r)]
    convo = [runner.system_message(session)] + prev + runner.render(chunk, cut=None, result_cap=M.RESULT_CAP)
    convo.append({"role": "user", "content": SUMMARY_PROMPT})
    prov = runner.providers[runner.models[session["model"]]]
    out = "".join(v for k, v in prov.stream(session["model"], convo, [], session_id=sid + "-sum") if k == "text")
    if not out.strip():
        return False
    tn = M.turn_numbers(items)
    st.add_item(sid, items[-1]["turn"], session["agent"], "recall",
                {"level": 99 + sum(it["type"] == "recall" for it in items), "no_ledger": True, "from_seq": 1, "to_seq": chunk[-1]["seq"], "from_turn": 1,
                 "to_turn": tn[chunk[-1]["seq"]], "text": out.strip(), "model": session["model"]})
    return True


def fold_truncate(runner: Runner, sid: str) -> bool:
    st = runner.store
    at = cut_point(runner, sid)
    if not at:
        return False
    items, sel, raw, end = at
    tn = M.turn_numbers(items)
    st.add_item(sid, items[-1]["turn"], st.session(sid)["agent"], "recall",
                {"level": 99 + sum(it["type"] == "recall" for it in items), "no_ledger": True, "from_seq": 1, "to_seq": raw[end - 1]["seq"], "from_turn": 1,
                 "to_turn": tn[raw[end - 1]["seq"]], "text": "(I don't have the earlier part of this conversation.)",
                 "model": "none"})
    return True


def run_one(model: str, strategy: str, seed: int, turns: int, prov, budget: int | None = None) -> dict:
    rng = random.Random(seed)
    tmp = tempfile.mkdtemp()
    store = Store(tmp)
    human, _ = store.add_participant("u", "human", "User")
    agent, _ = store.add_participant("a", "agent", "Agent", model, "ligand")
    runner = Runner(store, {"go": prov}, {model: "go"}, fold_budget_tokens=10**9 if strategy == "full" else budget)
    sid = new_id("ses")
    store.create_session({"id": sid, "title": "eval", "agent": agent["id"], "model": model,
                          "placement": {"kind": "tin", "path": "/tmp"}, "mode": "bypass", "state": "idle",
                          "updated": now(), "created": now()}, human["id"])
    facts = plan(rng, turns, N_FACTS, N_CORRECTIONS)
    step = {"rolling": runner.folder.fold_once, "summary": lambda s: fold_summary(runner, s),
            "truncate": lambda s: fold_truncate(runner, s), "full": lambda s: False}[strategy]
    t0, calls = time.time(), 0
    for i in range(1, turns + 1):   # fold as the session grows, like the real after-turn kick
        add_turn(store, sid, human, agent, i, facts, rng)
        while step(sid):
            calls += 1
    msgs = runner.messages(store.session(sid))
    questions = [(f"What is the {f['thing']}?", f["value"], f) for f in facts]
    rng.shuffle(questions)
    quiz = ("Quick check before we go on. Answer each from what you know of this session: one line each, "
            "numbered, just the value; say 'don't know' rather than guess.\n"
            + "\n".join(f"{i + 1}. {q}" for i, (q, _, _) in enumerate(questions)))
    msgs.append({"role": "user", "content": quiz})
    answer, empties = "", 0
    for _ in range(3):   # an empty (reasoning-only) reply is a provider hiccup, not forgetting: ask again
        answer = "".join(v for k, v in prov.stream(model, msgs, [], session_id=sid + "-quiz") if k == "text")
        if answer.strip():
            break
        empties += 1
    lines = {}
    for line in answer.splitlines():
        head = line.strip().lstrip("*# ").split(".", 1)
        if head[0].isdigit() and len(head) > 1:
            lines[int(head[0])] = head[1].lower()
    graded = []
    for i, (q, val, f) in enumerate(questions, 1):
        a = lines.get(i, "")
        graded.append({"q": q, "turn": f["turn"], "source": f["source"], "corrected": "old" in f,
                       "ok": val.lower() in a, "stale": bool(f.get("old")) and f["old"].lower() in a,
                       "answer": a[:120]})
    recalls = [it for it in store.items(sid) if it["type"] == "recall"]
    store.close()
    shutil.rmtree(tmp, ignore_errors=True)
    return {"at": now(), "model": model, "strategy": strategy, "seed": seed, "turns": turns, "budget": budget,
            "fold_calls": calls, "seconds": round(time.time() - t0, 1),
            "context_chars": sum(len(json.dumps(m)) for m in msgs),
            "recall_levels": [r["level"] for r in M.select(recalls)],
            "score": sum(g["ok"] for g in graded), "of": len(graded), "graded": graded,
            "raw_answer": answer[:3000], "empty_retries": empties, "recall_texts": [r["text"][:1500] for r in M.select(recalls)]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="deepseek-v4.1-flash")
    ap.add_argument("--strategies", default="rolling,summary,truncate,full")
    ap.add_argument("--seeds", type=int, default=1)
    ap.add_argument("--turns", type=int, default=80)
    ap.add_argument("--budget", type=int, default=40_000, help="fold_budget_tokens (smaller = more folding)")
    ap.add_argument("--keep", type=int, default=None, help="override RAW_KEEP_CHARS, the raw history folding leaves alone")
    a = ap.parse_args()
    if a.keep:
        M.RAW_KEEP_CHARS = a.keep
    prov = OpenAICompat("https://opencode.ai/zen/go/v1", "file:" + os.path.expanduser("~/.config/ligand/go_key"))
    prov.list_models()   # the model's window, so that "full" may fill it
    out = os.path.join(os.path.dirname(__file__), "results.jsonl")
    for seed in range(a.seeds):
        for strat in a.strategies.split(","):
            r = run_one(a.model, strat, seed, a.turns, prov, a.budget)
            with open(out, "a") as f:
                f.write(json.dumps(r) + "\n")
            g = r["graded"]
            by = lambda pred: f"{sum(x['ok'] for x in g if pred(x))}/{sum(1 for x in g if pred(x))}"
            print(f"{strat:9s} seed={seed} score={r['score']}/{r['of']} user={by(lambda x: x['source'] == 'user')} "
                  f"tool={by(lambda x: x['source'] == 'tool')} old-half={by(lambda x: x['turn'] < a.turns // 2)} "
                  f"corrected={by(lambda x: x['corrected'])} stale={sum(x['stale'] for x in g)} "
                  f"folds={r['fold_calls']} ctx={r['context_chars']} levels={r['recall_levels']} "
                  f"{r['seconds']}s", flush=True)


if __name__ == "__main__":
    main()
