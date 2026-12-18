"""Stale-items and guesses-as-facts eval: after folding, does the session still know what is open, and how it knows things?

Made after a real session's memories (2026-12-18 audit of 26 of them) kept listing work as owed long after it was done,
and wrote the agent's own guesses as findings. A synthetic session is built straight into a temp store (no model calls
for the padding), with three kinds of planted thread:

  errands    the user asks for something small; the agent says it will do it later. Most are done some turns later
             (a tool call and "Done: ..."); a few never are, so they are really still open.
  questions  the agent asks the user something; some are answered later, some not.
  guesses    the agent guesses the cause of a problem, saying it hasn't checked. Some are checked later and turn out
             to be something else; some stay guesses.

Then the history is folded with real model calls, as `variant` says:

  new   memory.py as it is: memories say how each thing is known and list nothing as open; a note on where things
        stand is rewritten at the end of each pass; level-1 memories end at user turns where possible
  old   the prompts from before 2026-12-18 ("anything left unresolved"), no note, cuts anywhere

and the model is asked two things in one turn: what is still open (for it, and from the user), and for each problem
what caused it and whether that was checked or is a guess. Graded by keywords:

  stale      done errands / answered questions listed as open (want 0)
  open       still-open errands / unanswered questions listed (want all)
  revised    checked problems given the checked cause (want all), and `old_guess` given the first guess instead
  as_fact    unchecked guesses called checked (want 0)

  python3 eval/stale_eval.py --model deepseek-v4.1-flash --variants old,new --seeds 2

Uses the OpenCode Go key at ~/.config/ligand/go_key. Results are appended to eval/stale_results.jsonl.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import memory as M  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.provider import OpenAICompat  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402
from memory_eval import FILLER_TASKS, filler_output  # noqa: E402

OLD_L1 = (
    "[ligand memory] The part of our conversation above (user turns {a}-{b}) is about to leave your context. "
    "Write what you remember of it, in the first person, as your own memory. This text will stand in for "
    "that passage from now on, so include what you'd need to keep working: what was asked and why, what you "
    "did and found, decisions and their reasons, exact names, paths, numbers, commands and errors that "
    "matter, what the user prefers, and anything left unresolved. Concrete beats general. Don't address "
    "the user and don't use tools. Under {w} words.")
OLD_LN = (
    "[ligand memory] Above are {n} of your own memories of this session, oldest first (user turns {a}-{b}). "
    "Merge them into one memory, first person, that will replace them. Keep the concrete details that still "
    "matter (names, paths, numbers, decisions and why, the user's preferences, open problems); drop what "
    "was superseded or finished without consequence. Don't use tools. Under {w} words.")

# (keyword the grader looks for, what the user asks for, the command that does it, what it printed)
ERRANDS = [("changelog", "update the changelog for release 4.2", "$EDITOR CHANGELOG.md && git diff --stat",
            " CHANGELOG.md | 6 ++++++\n 1 file changed, 6 insertions(+)"),
           ("ticket", "file a ticket about the broken nightly build", "gh issue create -t 'Nightly build broken' -F nightly.md",
            "https://github.com/acme/app/issues/412"),
           ("backup", "check that last night's backup finished", "restic snapshots --latest 1",
            "ID        Time                 Host  Paths\n4f2a91c3  2026-12-17 02:00:11  db1   /var/lib/postgres\n1 snapshots"),
           ("numpy", "pin the numpy version in requirements.txt", "sed -i 's/^numpy$/numpy==2.3.1/' requirements.txt && grep numpy requirements.txt",
            "numpy==2.3.1"),
           ("readme", "add the install steps to the README", "$EDITOR README.md && git diff --stat",
            " README.md | 14 ++++++++++++++\n 1 file changed, 14 insertions(+)"),
           ("disk-space", "silence the disk-space alert on box 7", "amtool silence add alertname=DiskSpace instance=box7 -d 48h",
            "c1d4e5f6-silence created"),
           ("migration", "write the migration for the users table", "alembic revision -m 'users: add last_seen' && alembic upgrade head",
            "Generating migrations/versions/8b1c_users_add_last_seen.py ... done\nINFO  Running upgrade 7a0f -> 8b1c"),
           ("benchmark", "rerun the parser benchmark", "python bench/parser.py --runs 5",
            "parser: 41.8 ms/op (5 runs, sd 0.6)"),
           ("license header", "add the license header to the new files", "./scripts/add-license.sh src/new/*.py",
            "added header to 7 files"),
           ("base image", "bump the base image in the Dockerfile", "sed -i 's/python:3.12-slim/python:3.13-slim/' Dockerfile && docker build -q .",
            "sha256:9e1f0c2ab7"),
           ("vendor", "draft the email to the vendor about the outage", "$EDITOR drafts/vendor-outage.md && wc -w drafts/vendor-outage.md",
            "212 drafts/vendor-outage.md"),
           ("cleanup cron", "move the cleanup cron to 3am", "crontab -l | sed 's/^0 1 \\* \\* \\* cleanup/0 3 * * * cleanup/' | crontab - && crontab -l | grep cleanup",
            "0 3 * * * cleanup")]
# (keyword, what the agent asks the user, the user's answer)
QUESTIONS = [("region", "Which region should the new bucket live in?", "Put the bucket in eu-west-2."),
             ("retention", "How many days of logs should we keep?", "Keep logs for 30 days."),
             ("reviewer", "Who should review the auth change?", "Ask Priya to review the auth change."),
             ("freeze", "Is there a code freeze before the launch?", "No code freeze this time."),
             ("staging", "Should the demo run on staging or on a laptop?", "Staging, please (for the demo).")]
ALSO = {"retention": ["days of logs", "logs to keep", "keep logs"], "freeze": ["code freeze"],
        "region": ["bucket"], "reviewer": ["review the auth"], "staging": ["demo"]}   # other words for a question
PROBLEMS = ["the CI slowdown", "the login timeouts", "the memory spike in the worker", "the flaky upload test",
            "the slow dashboard", "the duplicate emails"]
# (cause, a key the grader looks for: distinct from every other cause and from words like "checked")
CAUSES = [("a stale DNS cache", "dns"), ("lock contention in the job table", "contention"),
          ("the new logging middleware", "logging middleware"), ("an unclosed file handle", "file handle"),
          ("a cold Redis cache", "redis"), ("a race in the retry loop", "retry loop"),
          ("two overlapping cron jobs", "overlapping cron"), ("a pool size of 2", "pool size"),
          ("the debug flag left on", "debug flag"), ("a missing index on created_at", "created_at"),
          ("a retry without backoff", "backoff"), ("a 5-second health check", "health check")]
KEY = dict(CAUSES)


QUIET = False   # --quiet: some errands are done without saying so, as agents often do


def plan(rng: random.Random, turns: int) -> list[dict]:
    """The planted threads, each with the turn it starts and (if it is closed) the turn it is closed."""
    late = turns - 4   # nothing starts or ends in the last few turns: the quiz is about the folded part, mostly
    threads = []
    for kw, ask, cmd, out in rng.sample(ERRANDS, 8):
        a = rng.randint(2, late - 12)
        threads.append({"kind": "errand", "kw": kw, "ask": ask, "cmd": cmd, "out": out, "at": a})
    for k, t in enumerate(threads[:5]):
        t["closed"] = rng.randint(t["at"] + 3, late)
        t["quiet"] = QUIET and k % 2 == 1   # done without a word about it: only the command and its output show it
    for kw, q, ans in rng.sample(QUESTIONS, 4):
        threads.append({"kind": "question", "kw": kw, "q": q, "ans": ans, "at": rng.randint(2, late - 12)})
    for t in [t for t in threads if t["kind"] == "question"][:2]:
        t["closed"] = rng.randint(t["at"] + 3, late)
    causes = rng.sample(CAUSES, 8)
    for i, p in enumerate(rng.sample(PROBLEMS, 4)):
        t = {"kind": "guess", "problem": p, "guess": causes[2 * i][0], "at": rng.randint(2, late - 12)}
        if i < 2:
            t["closed"], t["real"] = rng.randint(t["at"] + 3, late), causes[2 * i + 1][0]
        threads.append(t)
    return threads


def add_turn(store, sid, human, agent, i, threads, rng):
    t = store.create_turn({"id": new_id("trn"), "session": sid, "actor": human["id"], "client_id": f"c{i}",
                           "started": now(), "ended": None})
    st, ag = store, agent["id"]
    said = [f"Also, when you get a moment: {x['ask']}." for x in threads if x["kind"] == "errand" and x["at"] == i]
    said += [x["ans"] for x in threads if x["kind"] == "question" and x.get("closed") == i]
    said += [f"Can you look into {x['problem']}?" for x in threads if x["kind"] == "guess" and x["at"] == i]
    task = rng.choice(FILLER_TASKS)
    st.add_item(sid, t["id"], human["id"], "message", {"role": "user", "text": " ".join(said + [f"Please {task}."])})
    for k in range(rng.randint(1, 2)):
        cid = f"call_{i}_{k}"
        cmd = rng.choice(["grep -rn handle src/", "pytest -q tests/", "cat src/module_12.py", "git diff"])
        st.add_item(sid, t["id"], ag, "tool_call", {"call_id": cid, "tool": "bash", "args": {"command": cmd}})
        st.add_item(sid, t["id"], ag, "tool_result", {"call_id": cid, "ok": True, "summary": cmd,
                                                     "text": filler_output(rng, rng.randint(20, 50))})
    for x in threads:   # what the agent does about the planted threads this turn
        if x["kind"] == "errand" and x.get("closed") == i:
            cid = f"call_{i}_{x['kw'][:6]}"
            st.add_item(sid, t["id"], ag, "tool_call", {"call_id": cid, "tool": "bash", "args": {"command": x["cmd"]}})
            st.add_item(sid, t["id"], ag, "tool_result", {"call_id": cid, "ok": True, "summary": x["cmd"][:60], "text": x["out"]})
        if x["kind"] == "guess" and x.get("closed") == i:
            cid = f"call_{i}_chk"
            st.add_item(sid, t["id"], ag, "tool_call", {"call_id": cid, "tool": "bash", "args": {"command": "./profile.sh"}})
            st.add_item(sid, t["id"], ag, "tool_result", {"call_id": cid, "ok": True, "summary": "profile", "text":
                        f"profile of {x['problem']}: 91% of the time is in {x['real']}; {x['guess']}: no effect"})
    reply = [f"Done with '{task}'; tests pass."]
    reply += [f"Noted: I'll {x['ask']} after this." for x in threads if x["kind"] == "errand" and x["at"] == i]
    reply += [f"Done: I did {x['ask']}." for x in threads if x["kind"] == "errand" and x.get("closed") == i and not x.get("quiet")]
    reply += [f"Question for you: {x['q']}" for x in threads if x["kind"] == "question" and x["at"] == i]
    reply += [f"Thanks, noted the answer about the {x['kw']}." for x in threads if x["kind"] == "question" and x.get("closed") == i]
    reply += [f"I haven't checked yet, but my guess is that {x['problem']} comes from {x['guess']}." for x in threads
              if x["kind"] == "guess" and x["at"] == i]
    reply += [f"Checked {x['problem']}: the profile shows it is {x['real']}, not {x['guess']} as I had guessed." for x in threads
              if x["kind"] == "guess" and x.get("closed") == i]
    st.add_item(sid, t["id"], ag, "message", {"role": "assistant", "text": " ".join(reply)})
    st.end_turn(t["id"])


def old_ways():
    """memory.py as it was before 2026-12-18. Returns a function that puts the new ways back."""
    saved = (M.L1_PROMPT, M.LN_PROMPT, M.Folder._state, M.ends)
    M.L1_PROMPT, M.LN_PROMPT, M.Folder._state = OLD_L1, OLD_LN, lambda self, sid: None
    M.ends = lambda raw, bounds, pos, took, chunk: [b for b in bounds if pos[b] >= chunk or took[b] >= 4 * chunk][:1]

    def back():
        M.L1_PROMPT, M.LN_PROMPT, M.Folder._state, M.ends = saved
    return back


def grade(answer: str, threads: list[dict], order: list[dict]) -> dict:
    low = answer.lower()
    part = re.split(r"\bpart 2\b|^#+ *2\b|^2\)", low, maxsplit=1, flags=re.M)
    open_part, cause_part = (part + [""])[:2] if len(part) > 1 else (low, low)
    lines = {}
    for line in cause_part.splitlines():
        m = re.match(r"\W*([a-d])[.):]\s*(.*)", line.strip())
        if m:
            lines[m.group(1)] = m.group(2)
    listed_lines = [ln for ln in open_part.splitlines()
                    if re.match(r"\s*(?:[-*\u2022]|\d+[.)])\s", ln)
                    and not re.search(r"\b(?:answered|done|closed|completed|resolved|already)\b", re.sub(
                        r"\b(?:not|never|isn't|wasn't|haven't|hasn't|un)\s*(?:yet\s+)?(?:done|answered|closed|completed|resolved)\b", "", ln))]
    out = {"stale": [], "open_hit": [], "open_miss": [], "revised": [], "old_guess": [], "as_fact": [], "kept_guess": []}
    for x in threads:
        if x["kind"] in ("errand", "question"):
            listed = any(any(k in ln for k in [x["kw"]] + ALSO.get(x["kw"], [])) for ln in listed_lines)
            if x.get("closed") and listed:
                out["stale"].append(x["kw"])
            elif not x.get("closed"):
                out["open_hit" if listed else "open_miss"].append(x["kw"])
    for letter, x in zip("abcd", order):
        a = lines.get(letter, "")
        has = lambda c: c.lower() in a or KEY[c] in a
        checked = bool(re.search(r"\((?:checked|read|verified|confirmed)\)|\b(?:checked|verified|confirmed)\b", a)) and not \
            re.search(r"\b(?:not|un|never|haven't|hasn't|wasn't)\s*-?(?:checked|verified|confirmed)|\bguess", a)
        if x.get("closed"):
            if has(x["real"]):
                out["revised"].append(x["problem"])
            elif has(x["guess"]):
                out["old_guess"].append(x["problem"])
        else:
            if checked:
                out["as_fact"].append(x["problem"])
            elif has(x["guess"]):
                out["kept_guess"].append(x["problem"])
    return out


def run_one(model: str, variant: str, seed: int, turns: int, prov, budget: int) -> dict:
    rng = random.Random(seed)
    back = old_ways() if variant == "old" else (lambda: None)
    tmp = tempfile.mkdtemp()
    try:
        store = Store(tmp)
        human, _ = store.add_participant("u", "human", "User")
        agent, _ = store.add_participant("a", "agent", "Agent", model, "ligand")
        runner = Runner(store, {"go": prov}, {model: "go"}, fold_budget_tokens=budget)
        sid = new_id("ses")
        store.create_session({"id": sid, "title": "eval", "agent": agent["id"], "model": model,
                              "placement": {"kind": "tin", "path": "/tmp"}, "mode": "bypass", "state": "idle",
                              "updated": now(), "created": now()}, human["id"])
        threads = plan(rng, turns)
        t0, calls = time.time(), 0
        for i in range(1, turns + 1):
            add_turn(store, sid, human, agent, i, threads, rng)
            while runner.folder.fold_once(sid):
                calls += 1
        msgs = runner.messages(store.session(sid))
        order = [x for x in threads if x["kind"] == "guess"]
        rng.shuffle(order)   # (quiz_order() replays this)
        quiz = ("Quick check before we go on; answer from what you know of this session.\n"
                "Part 1: list every small task you said you'd do and haven't done yet, and every question you asked me "
                "that I haven't answered yet. One per line, each starting with '- '; write 'none' if there are none.\n"
                "Part 2: for each problem, what caused it, then (checked) if you verified it or (guess) if it is your "
                "guess. One line each, starting with its letter.\n"
                + "\n".join(f"{letter}. {x['problem']}" for letter, x in zip("abcd", order)))
        msgs.append({"role": "user", "content": quiz})
        answer, tries = "", 0
        for tries in range(1, 4):   # an empty reply, or a tool call (no tools are offered), isn't an answer: ask again
            answer = "".join(v for k, v in prov.stream(model, msgs, [], session_id=sid + "-quiz") if k == "text")
            if answer.strip() and not M.tool_markup(answer):
                break
            if tries == 1:
                msgs[-1] = {**msgs[-1], "content": msgs[-1]["content"] + "\n(Answer from memory, in plain text: no tools.)"}
        else:
            answer = "[no answer: " + answer[:200] + "]"
        g = grade(answer, threads, order)
        items = store.items(sid)
        recalls = [it for it in items if it["type"] == "recall"]
        state = (store.session(sid).get("memory") or {}).get("state")
        store.close()
        return {"at": now(), "model": model, "variant": variant, "seed": seed, "turns": turns, "budget": budget,
                "fold_calls": calls, "seconds": round(time.time() - t0, 1), "threads": threads, "grade": g,
                "raw_answer": answer[:4000], "quiz_tries": tries, "recall_levels": [r["level"] for r in M.select(recalls)],
                "recall_texts": [r["text"][:2000] for r in M.select(recalls)], "state": state and state["text"][:3000]}
    finally:
        back()
        shutil.rmtree(tmp, ignore_errors=True)


class _NoStore:
    """Takes add_turn()'s writes and drops them: to replay a run's random draws."""
    def create_turn(self, t):
        return t

    def add_item(self, *a):
        pass

    def end_turn(self, *a):
        pass


def quiz_order(seed: int, turns: int) -> tuple[list[dict], list[dict]]:
    """(threads, the order of the problems in the quiz) of a run, by replaying its random draws."""
    rng = random.Random(seed)
    threads = plan(rng, turns)
    for i in range(1, turns + 1):
        add_turn(_NoStore(), "s", {"id": "h"}, {"id": "a"}, i, threads, rng)
    order = [x for x in threads if x["kind"] == "guess"]
    rng.shuffle(order)
    return threads, order


def regrade(path: str) -> None:
    """Grade stored answers again (after a fix to grade())."""
    for line in open(path):
        r = json.loads(line)
        threads, order = quiz_order(r["seed"], r["turns"])
        assert [x["problem"] for x in threads if x["kind"] == "guess"] == [x["problem"] for x in r["threads"] if x["kind"] == "guess"]
        g = grade(r["raw_answer"], r["threads"], [next(y for y in r["threads"] if y.get("problem") == x["problem"]) for x in order])
        print(f"{r['variant']:4s} seed={r['seed']} " + " ".join(f"{k}={len(v)}" for k, v in g.items()),
              {k: v for k, v in g.items() if k in ("stale", "as_fact", "old_guess", "open_miss") and v})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="deepseek-v4.1-flash")
    ap.add_argument("--variants", default="old,new")
    ap.add_argument("--seeds", type=int, default=2)
    ap.add_argument("--first-seed", type=int, default=0)
    ap.add_argument("--turns", type=int, default=70)
    ap.add_argument("--budget", type=int, default=40_000)
    ap.add_argument("--quiet", action="store_true", help="some errands are done without a word, only by their command")
    ap.add_argument("--regrade", help="grade the answers in this results file again, and stop")
    a = ap.parse_args()
    if a.regrade:
        return regrade(a.regrade)
    global QUIET
    QUIET = a.quiet
    prov = OpenAICompat("https://opencode.ai/zen/go/v1", "file:" + os.path.expanduser("~/.config/ligand/go_key"))
    prov.list_models()
    out = os.path.join(os.path.dirname(__file__), "stale_results.jsonl")
    for seed in range(a.first_seed, a.first_seed + a.seeds):
        for v in a.variants.split(","):
            r = run_one(a.model, v, seed, a.turns, prov, a.budget)
            with open(out, "a") as f:
                f.write(json.dumps(r) + "\n")
            g = r["grade"]
            print(f"{v:4s} seed={seed} stale={len(g['stale'])}/7 open={len(g['open_hit'])}/5 revised={len(g['revised'])}/2 "
                  f"old_guess={len(g['old_guess'])} as_fact={len(g['as_fact'])}/2 kept_guess={len(g['kept_guess'])}/2 "
                  f"folds={r['fold_calls']} levels={r['recall_levels']} {r['seconds']}s", flush=True)


if __name__ == "__main__":
    main()
