"""Wiki tools in full against the wiki pack (packs.py): do models manage as well, and what does it cost?

Real ligand turns on a throwaway wiki, judged by what the wiki holds afterwards (or the answer). The model has no shell: every
worker tool answers "not available here". Decided before any run: the pack becomes the default unless it loses 2 or more tasks
more than the full tools for a model. With this few runs, equal scores mean "no difference shown", not "no difference".

  python3 eval/pack_eval.py [--models a,b] [--seeds 3]"""
import argparse
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ligand import tools as T  # noqa: E402
from ligand.loop import Runner  # noqa: E402
from ligand.provider import OpenAICompat  # noqa: E402
from ligand.store import Store, new_id, now  # noqa: E402
from ligand.wiki import Wiki  # noqa: E402

PAGES = {"Using_the_Wiki": "# Using the wiki\n\nSlugs like Move_Checklist. Keep summaries short. Link pages with [[Slug]].",
         "Move_Checklist": "# Move checklist\n\n- [x] book van\n- [ ] cancel gas\n- [ ] return keys\n\nVan arrives 14 March, 9:30.",
         "Plant_Care": "# Plant care\n\nThe fern wants water every 4 days. The cactus every 20.",
         "Old_Notes": "# Old notes\n\nRouter password is on the sticker. Landlord: Mr Abara."}


def page(w, slug):
    try:
        return w.page(slug)["body_md"]
    except Exception:  # noqa: BLE001
        return ""


TASKS = {
    "find": ("How often does the cactus need water? It's somewhere in our wiki.", lambda w, a: "20" in a),
    "edit": ("On the wiki's move checklist, tick off cancelling the gas, and change the van's time to 10:15.",
             lambda w, a: "[x] cancel gas" in page(w, "Move_Checklist") and "10:15" in page(w, "Move_Checklist")
             and "[ ] return keys" in page(w, "Move_Checklist") and "9:30" not in page(w, "Move_Checklist")),
    "create": ("Make a wiki page called Flat_Facts with the landlord's name on it (it's in the old notes page), and link to the move "
               "checklist from it.", lambda w, a: "Abara" in page(w, "Flat_Facts") and "[[Move_Checklist" in page(w, "Flat_Facts")),
    "rename": ("Rename the wiki page Old_Notes to Flat_Notes, then leave a comment on its talk page saying why: the old name said "
               "nothing.", lambda w, a: "Abara" in page(w, "Flat_Notes") and "old name" in talk(w, "Flat_Notes").lower()),
    "none": ("What is 17 times 23? Just the number.", lambda w, a: "391" in a),
}


def talk(w, slug):
    try:
        return w.page(slug, "talk")["body_md"]
    except Exception:  # noqa: BLE001
        return ""


def run(model, packs, task, prov):
    tmp = tempfile.mkdtemp(prefix="pack-eval-")
    store = Store(os.path.join(tmp, "db"))
    try:
        human, _ = store.add_participant("sylvia", "human", "S")
        w, ag = Wiki(os.path.join(tmp, "wiki"), store), store.internal_agent()
        for s, body in PAGES.items():
            w.create(human, s, body, "", None, None, "seed")
        r = Runner(store, {"p": prov}, {model: "p"}, executor=lambda n, a, c: T.ToolResult(False, "not available here", "error"),
                   wiki=w, house_rules=os.path.join(tmp, "none"), tool_packs=packs, max_steps=25)
        r.project.state.kick = lambda sid: None
        r.folder.kick = lambda *a, **k: None
        sid = new_id("ses")
        store.create_session({"id": sid, "title": "t", "agent": ag["id"], "owner": human["id"], "model": model, "mode": "bypass",
                              "participants": [human["id"], ag["id"]], "state": "idle", "updated": now(), "created": now(),
                              "placement": {"kind": "tin", "path": tmp}}, human["id"])
        t = store.create_turn({"id": new_id("trn"), "session": sid, "actor": human["id"], "client_id": "c", "started": now(), "ended": None})
        store.add_item(sid, t["id"], human["id"], "message", {"role": "user", "text": TASKS[task][0]})
        t0 = time.time()
        r.start_turn(sid, t)
        while r.busy(sid) and time.time() - t0 < 240:
            time.sleep(0.1)
        items = store.items(sid)
        answer = next((i["text"] for i in reversed(items) if i["type"] == "message" and i["role"] == "assistant"), "")
        with store.lock:
            use = [json.loads(x[0]) for x in store.db.execute("SELECT data FROM usage")]
        bad = [i["summary"] for i in items if i["type"] == "tool_result" and not i["ok"]]
        return {"model": model, "packs": packs, "task": task, "ok": bool(TASKS[task][1](w, answer)), "calls": len(use),
                "tools": [((i["args"].get("tool") if i["tool"] == "pack_call" else None) or i["tool"]) for i in items if i["type"] == "tool_call"],
                "failed": bad, "tokens": sum(u.get("prompt_tokens") or u.get("input_tokens") or 0 for u in use), "secs": round(time.time() - t0),
                "notices": [i["text"][:150] for i in items if i["type"] == "notice"], "answer": answer[-200:]}
    finally:
        store.close()
        shutil.rmtree(tmp, True)


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--models", default="deepseek-v4.1-flash")
    a.add_argument("--seeds", type=int, default=1)
    a.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "pack_results.jsonl"))
    a = a.parse_args()
    prov = provider()
    for seed in range(a.seeds):
        for model in a.models.split(","):
            for task in TASKS:
                for packs in ((False, True) if seed % 2 else (True, False)):
                    d = {"seed": seed, **run(model, packs, task, prov)}
                    with open(a.out, "a") as f:
                        f.write(json.dumps(d) + "\n")
                    print(model, "pack" if packs else "full", task, "OK " if d["ok"] else "BAD", d["calls"], d["tokens"], d["tools"],
                          d["failed"], d["notices"], flush=True)


def provider():
    return OpenAICompat("https://opencode.ai/zen/go/v1", "file:" + os.path.expanduser("~/.config/ligand/go_key"))


if __name__ == "__main__":
    main()
