"""python3 -m ligand <command>

  init DIR                       write DIR/config.json (edit it) and create the database
  add-participant DIR HANDLE --kind human|agent [--display NAME] [--model ID] [--home ligand|external]
                                 prints the participant's key ONCE
  serve DIR                      run the server
  verify DIR                     check the hash chain of the event log
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading

from .loop import Runner
from .provider import OpenAICompat, Stub
from .server import serve
from .store import Store

DEFAULT_CONFIG = {
    "host": "127.0.0.1",
    "port": 8790,
    "sandboxes": False,
    "providers": {
        "go": {"type": "openai", "base_url": "https://opencode.ai/zen/go/v1", "key": "secret:opencode_go_key"},
        "stub": {"type": "stub"},
    },
    "models": [
        {"id": "deepseek-v4.1-flash", "provider": "go", "label": "DeepSeek V4.1 Flash"},
        {"id": "stub", "provider": "stub", "label": "Stub (tests)"},
    ],
}


def load(d: str, path: str | None = None):
    with open(path or os.path.join(d, "config.json")) as f:
        cfg = json.load(f)
    provs = {}
    for name, p in cfg["providers"].items():
        provs[name] = Stub() if p["type"] == "stub" else OpenAICompat(p["base_url"], p["key"])
    return cfg, provs


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ligand", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("cmd", choices=["init", "add-participant", "serve", "verify"])
    ap.add_argument("dir")
    ap.add_argument("handle", nargs="?")
    ap.add_argument("--kind", choices=["human", "agent"])
    ap.add_argument("--display")
    ap.add_argument("--model")
    ap.add_argument("--home", default="external", choices=["ligand", "external"])
    ap.add_argument("--config", help="serve: config file to use instead of DIR/config.json (e.g. one from Nix)")
    a = ap.parse_args(argv)
    os.umask(0o077)
    if a.cmd == "init":
        os.makedirs(a.dir, exist_ok=True)
        p = os.path.join(a.dir, "config.json")
        if not os.path.exists(p):
            with open(p, "w") as f:
                json.dump(DEFAULT_CONFIG, f, indent=2)
        Store(a.dir)
        print(f"initialised {a.dir}")
        return 0
    store = Store(a.dir)
    if a.cmd == "add-participant":
        if not a.handle or not a.kind:
            ap.error("add-participant needs HANDLE and --kind")
        p, key = store.add_participant(a.handle, a.kind, a.display or a.handle, a.model, a.home)
        print(json.dumps(p))
        print(f"key (shown once): {key}")
        return 0
    if a.cmd == "verify":
        ok, n, info = store.verify_chain()
        print(f"ok: {n} events, head {info}" if ok else f"BROKEN: {info}")
        return 0 if ok else 1
    cfg, provs = load(a.dir, a.config)
    n = store.recover()
    if n:
        print(f"recovered {n} session(s) left running by a previous process", flush=True)
    executor = None
    if cfg.get("worker_socket"):
        from .worker import RemoteExecutor
        executor = RemoteExecutor(cfg["worker_socket"])
    from .wiki import Wiki
    wiki = Wiki(cfg.get("wiki_dir") or os.path.join(a.dir, "wiki"), store)
    runner = Runner(store, provs, {m["id"]: m["provider"] for m in cfg["models"]}, executor, wiki,
                    model_meta=cfg["models"], auto_models=cfg.get("auto_models"),
                    house_rules=cfg.get("house_rules"), state_model=cfg.get("project_state_model"),
                    owner=cfg.get("owner"), sandboxes=cfg.get("sandboxes", False),
                    sandbox_ro_paths=cfg.get("sandbox_ro_paths"),
                    fold_budget_tokens=cfg.get("fold_budget_tokens"), tool_packs=cfg.get("tool_packs", True) is not False,
                    max_steps=cfg.get("max_steps"), digest=cfg.get("digest"),
                    board=bool(cfg.get("board")), pewter=cfg.get("pewter"),
                    claude_code=cfg.get("claude_code"), agy=cfg.get("agy"))   # pewter: {homeserver, token: "file:...", projects?, owner?, wake_key?}: docs/pewter.md
    runner.connection_meta = cfg["providers"]
    runner.preamble_path = cfg.get("agent_preamble")   # a .md put before the first message of every cc/agy session
    if cfg.get("vm"):   # VM jobs (vmjobs.py; docs/wire.md "VM jobs"): {hcloud_token_file, github_token_file, ...}
        from .vmjobs import VmJobs
        runner.vmjobs = VmJobs(runner, cfg["vm"])
    from .hooks import Hooks   # Claude-Code-compatible hooks: ligand's "hooks" + the session user's ~/.claude/settings.json
    runner.hooks = Hooks(runner.executor, cfg.get("hooks"), cfg.get("claude_settings_hooks", True),
                         cfg.get("claude_settings_events"), runner.sandbox_ro_paths)   # default: PreToolUse + PostToolUse only
    if not cfg.get("owner"):
        runner.project.owner()   # logs the fallback warning once, at startup
    store.internal_agent()
    n = runner.jobs.resume()   # background jobs left running: keep watching (the worker re-adopts them)
    if n:
        print(f"watching {n} background job(s) from a previous process", flush=True)
    if runner.vmjobs is not None:
        runner.vmjobs.start_idle_watch()   # an idle job's VM sleeps (snapshot) after vm.idle_minutes
    if runner.vmjobs is not None and runner.vmjobs.live_jobs():   # their tunnels and git grants died with the last process
        def _reattach():
            out = runner.vmjobs.reattach_all()
            print(f"VM jobs reattached: {out}", flush=True)
        threading.Thread(target=_reattach, name="vm-reattach", daemon=True).start()
    board = cfg["board"] if isinstance(cfg.get("board"), dict) else {}      # {import: the old board's database, door: a key file}
    if board.get("door"):
        runner.board.open_door(board["door"])
    if runner.pewter and runner.pewter.wake_key:      # the Pewter waker's key: 0640 in a setgid dir (pewter_wake.py)
        from .pewter_wake import open_key
        open_key(store, runner.pewter.wake_key)
    if runner.pewter and runner.pewter.control_key:   # the #jobs bridge's key (Stop/Pause/Resume), the same way
        from .pewter_wake import CONTROL, CONTROL_TRUST, open_key
        open_key(store, runner.pewter.control_key, CONTROL, CONTROL_TRUST, "Pewter's #jobs controls")
    old = board.get("import")
    if old:      # the board from before ligand; here, before the first request, so that nobody posts first
        if not store.setting("board_import"):
            runner.board.importing = "the old board's posts are being taken over"
        store.spawn(runner.board.load_old, (old, runner.executor), name="board-import")
    from .switch import resume
    resume(runner)   # before the first request: finish switching off sandboxes that a crash cut short
    if runner.delivery:
        runner.swarms.watch()
        runner.delivery.resume()      # after it: this starts turns, and those sessions are held
    from .sandbox import check_interrupted
    store.spawn(check_interrupted, (runner,), name="interrupted-merges")
    httpd = serve(store, runner, cfg["models"], cfg["host"], cfg["port"], (cfg.get("previews") or {}).get("address"))
    print(f"ligand on http://{cfg['host']}:{cfg['port']}", flush=True)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    try:
        stop.wait()
    except KeyboardInterrupt:
        pass
    httpd.shutdown()
    left = store.close()   # background threads stop first: a query during interpreter shutdown can crash
    if left:
        print(f"stopped while still busy: {', '.join(left)}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
