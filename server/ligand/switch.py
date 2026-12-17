"""Switching a live session's sandbox on or off, and discarding one (docs/wire.md, "Switching a live session").

Everything that depends on where a session works is derived from session.placement when it is needed (tools, hooks,
jobs, the system prompt, status), so a switch is: hold the session (Runner.hold: no turn, job wake, merge, discard or
other switch meanwhile), do the worker's part, then change the placement and add the notice in one transaction.

On: the worker makes the sandbox first; until the transaction the session is what it was. A crash before it leaves an
empty copy that nothing points at (no one has worked in it), and its name isn't used again.
Off: the work is kept first, by the same ws_discard as POST /discard. What is being done is on the session
(`sandbox_switch`) before anything is removed, so a server that dies in between finishes it at startup (resume), with
the session held until then. If it can't be finished the session stays sandboxed and its status says what is there.

The model hears of a switch from the notice item (`model_text`, rendered by loop.render as a message from ligand): it
has a fixed place in the history, so it doesn't move the prompt prefix, and it is folded into memory like the rest.
"""
from __future__ import annotations

import json
import re

from . import memory as M
from . import sandbox as SB
from . import taint as TT
from .store import now
from .tools import Ctx

SANDBOXES_OFF = {"error": "sandboxed sessions are turned off on this server (config \"sandboxes\": true turns them on); "
                          "existing ones can be viewed, discarded and switched off, not run or merged",
                 "reason": "sandboxes_disabled"}
RECEIPT = ("branch_rev", "kept_ref", "kept_rev", "trash", "kept_error", "cleanup_error", "lost")
WORKER_DOWN = ("worker unavailable", "worker error")
# kinds of lost_on_discard that need a person's yes ("replaced" doesn't: see workspace._left_behind)
LOST = {"ignored": "ignored file(s) or folder(s)", "submodules": "submodule(s) with work of their own",
        "stashes": "stash(es)", "commits": "commit(s) that its current branch doesn't have"}
NAMES = 20             # uncommitted files named to the model
RESUME_TRIES = 5       # at startup, for a discard that fails with the worker up
RESUME_WAIT = 5.0      # seconds between tries


def discard(runner, by: str, s: dict) -> tuple[int, dict]:
    """POST /discard, and the first half of switching off: keep what can be kept, remove the sandbox, and say so on
    workspace_status. The caller holds the session."""
    # no handle: the sandbox's own name, which isn't the session's for its second sandbox
    r = runner.executor("ws_discard", {"placement": s["placement"], "handle": ""}, Ctx(cwd="/", timeout=300))
    if not r.ok:
        return 502, {"error": r.text}
    d = {k: v for k, v in json.loads(r.text).items() if k in RECEIPT}
    receipt = {k: d.get(k) for k in RECEIPT}
    st = {**(s.get("workspace_status") or {}), "state": "discarded", "pending": False, "mergeable": False,
          "merge_blocker": "discarded", "discarded_at": now(), "discarded_by": by, **receipt, "pending_since": None,
          "updated_at": now()}
    runner.store.set_workspace_status(s["id"], st)
    return 200, {"discarded": True, **receipt, "workspace_status": st}


def _refused(runner, sid: str, want: bool) -> tuple[dict, tuple[int, dict] | None]:
    """(session, refusal or None). The caller holds the session."""
    s = runner.store.session(sid)
    sandboxed = (s.get("placement") or {}).get("kind") == "sandbox"
    if s["state"] == "ended":
        return s, (409, {"error": "the session has ended", "reason": "ended"})
    if sandboxed == want:
        gone = want and (s.get("workspace_status") or {}).get("state") == "discarded"
        return s, (409, {"error": "its sandbox was discarded; switch it off first, then on again for a new one" if gone
                         else f"the session is {'already' if want else 'not'} sandboxed", "reason": "already"})
    return s, None


def _busy(runner, sid: str, busy: dict) -> tuple[int, dict]:
    if runner.busy(sid):
        return 409, {"error": "the session is running; switch its sandbox between turns", "reason": "running"}
    return 409, busy


def _done(runner, sid: str, actor: str) -> None:
    runner.project.state.forget(sid)   # the fingerprint was the other place's
    M.changed(runner.store, sid, actor)


def _plain(name: str) -> str:
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", "?", name)[:200]


# ---- on -------------------------------------------------------------------------------------------------------
def on(runner, me: dict, sid: str, allow_dirty: bool = False, allow_processes: bool = False) -> tuple[int, dict]:
    if not runner.sandboxes:
        return 503, dict(SANDBOXES_OFF)
    st = runner.store
    handle = st.session_handle(sid)
    with runner.hold(sid, "made") as busy:
        if busy:
            return _busy(runner, sid, busy)
        s, no = _refused(runner, sid, True)
        if no:
            return no
        r = runner.executor("session_processes", {"session": sid}, Ctx(cwd="/", timeout=30))
        if r.summary in WORKER_DOWN:
            return 502, {"error": r.text}
        procs = json.loads(r.text) if r.ok else []   # best effort: no answer isn't a reason to refuse
        if procs and not allow_processes:
            return 409, {"error": f"{len(procs)} process(es) that this session started earlier still run. They would stay "
                                  "outside the sandbox and could go on changing the real folder: stop them first, or start "
                                  "anyway", "reason": "processes", "processes": procs}
        nth = 1 + sum(1 for i in st.items(sid) if i["type"] == "notice" and i.get("kind") == "sandbox" and not i["on"])
        r = runner.executor("ws_create", {"path": s["placement"]["path"], "handle": handle, "session": sid, "nth": nth,
                                          "allow_dirty": allow_dirty}, Ctx(cwd="/", timeout=600))
        if not r.ok:
            if r.summary in WORKER_DOWN:
                return 502, {"error": r.text}
            if r.summary == "busy":
                return 409, {"error": r.text, "reason": "busy"}
            return (503, {"error": r.text, "reason": "no_sandbox"}) if r.summary == "no sandbox" else \
                (400, {"error": r.text})
        made = json.loads(r.text)
        files, count = made["dirty"], made["dirty_count"]
        if "placement" not in made:
            return 409, {"error": f"{count} uncommitted change(s) in the real folder's git repo wouldn't be in the "
                                  "sandbox's copy, which starts from the last commit: commit them first, or start without "
                                  "them", "reason": "canonical_dirty", "files": files, "count": count}
        pl = made["placement"]
        s = st.session(sid)   # its title or notes may have changed meanwhile
        reasons = list(s.get("taint_reasons") or [])
        if "sandbox" not in reasons:   # as at creation: it holds whatever the sandbox fetches, also once switched off
            reasons = (reasons + ["sandbox"])[-TT.REASONS_MAX:]
        text = ("Sandbox on: the agent now works in a copy of " + pl["source"] + (f" (branch {pl['branch']})" if
                pl["workspace"] == "worktree" else "") + "; its changes wait for a merge.")
        if count:
            text += f" {count} uncommitted change(s) in the real folder are not in the copy."
        if procs:
            text += (f" {len(procs)} process(es) started before still run outside the sandbox and can change the real "
                     f"folder: {_procs(procs)}.")
        s = st.switch_sandbox(sid, {
            "placement": pl, "cwd": None, "workspace_status": SB.merge_status(None, {**made["status"], "error": None}, now()),
            "taint": True, "taint_reasons": reasons}, {
            "kind": "sandbox", "on": True, "text": text, "model_text": _on_text(pl, files, count, procs, nth),
            "workspace": pl["workspace"], "branch": pl.get("branch"), "path": pl["path"], "source": pl["source"],
            "uncommitted": {"count": count, "files": files} if count else None,
            "processes": procs or None}, me["id"])
        _done(runner, sid, me["id"])
        return 200, {"session": s}


def _procs(procs: list) -> str:
    return ", ".join(f"{p['cmd']} (pid {p['pid']})" for p in procs[:NAMES]) + \
        (f" and {len(procs) - NAMES} more" if len(procs) > NAMES else "")


def _on_text(pl: dict, files: list, count: int, procs: list, nth: int) -> str:
    src = pl["source"]
    if pl["workspace"] == "worktree":
        out = (f"A person switched this session into a sandbox. From here on all your tools run in a private git clone of "
               f"{pl['repo']}: your folder is {pl['path']}, on branch {pl['branch']}, made from the last commit "
               f"({pl['base_rev'][:12]}). The real checkout isn't visible to your tools any more (only its .git, read-only). Absolute paths from "
               f"earlier in this session that start with {pl['repo']}/ don't work now: use the same path under "
               f"{pl['root']}/ instead. Files that git ignores (build output, dependencies, .env) aren't in the clone.")
        if pl.get("submodules"):
            out += (" Submodules are empty folders in it (" + ", ".join(_plain(p) for p in pl["submodules"]) + "); `git "
                    "submodule update --init` fills one only if the sandbox can reach where it comes from.")
        if count:
            out += (f"\n{count} uncommitted change(s) in the real folder are NOT in your copy, possibly including edits you "
                    "made earlier: " + ", ".join(_plain(f) for f in files[:NAMES])
                    + (f" and {count - NAMES} more" if count > NAMES else "")
                    + ". They are still in the real folder, as they were. Check a file before you rely on an earlier "
                      "edit of it, and ask the user before redoing that work.")
    else:
        out = (f"A person switched this session into a sandbox. Your folder is still {src} and paths stay the same, with "
               "its files as they are now, but from here on your changes are kept apart from the real folder.")
    if procs:
        out += (f"\n{len(procs)} process(es) started earlier in this session still run OUTSIDE the sandbox: {_procs(procs)}. "
                "They work on the real folder, not on your copy, and you can't see or stop them from here; tell the user if "
                "that matters for what you do.")
    tmp = "It still has what your earlier sandbox left in it, but not" if nth > 1 else "It doesn't have"
    return out + (f"\nChanges reach the real folder ({src}) only when a person merges them. /tmp is now "
                  f"private to this session's sandboxes. {tmp} what was put in the real /tmp. Saved outputs of earlier tool calls can still be read; "
                  "use job_status for the output of earlier background jobs. The <sandbox> block in your system prompt "
                  "has the rest.")


# ---- off ------------------------------------------------------------------------------------------------------
def _not_kept(lost: dict | None) -> list[str]:
    return [f"{v['count']} {LOST[k]}" for k, v in (lost or {}).items() if k in LOST and v.get("count")]


def _unmerged(pl: dict, st: dict) -> str | None:
    """What going back would leave behind, in words, or None. st: the status as it is now."""
    if st.get("error"):
        return f"the sandbox couldn't be checked for unmerged work ({st['error']})"
    out = []
    if st.get("pending"):
        n = st.get("files") or 0
        out.append(f"changes to {n} file(s) that aren't merged" if n else
                   "work that isn't merged" + (f" ({st['merge_blocker']})" if st.get("merge_blocker") else ""))
    lost = st.get("lost_on_discard")
    if pl["workspace"] == "worktree" and lost is None and not out:
        out.append("files that couldn't be checked")
    out += _not_kept(lost)
    return "the sandbox has " + " and ".join(out) if out else None


def off(runner, me: dict, sid: str, discard_ok: bool = False) -> tuple[int, dict]:
    st = runner.store
    with runner.hold(sid, "switched off") as busy:
        if busy:
            return _busy(runner, sid, busy)
        s, no = _refused(runner, sid, False)
        if no:
            return no
        pl = s["placement"]
        _, no = _back(runner, pl)
        if no:
            return no
        if (s.get("workspace_status") or {}).get("state") != "discarded":
            r = runner.executor("ws_status", {"placement": pl}, Ctx(cwd="/", timeout=300))
            if r.ok:
                ws = SB.refresh(runner, sid, json.loads(r.text))
            else:
                ws = {**(s.get("workspace_status") or {}), "error": r.text[:500], "updated_at": now()}
                st.set_workspace_status(sid, ws)
            why = _unmerged(pl, ws)
            if why and not discard_ok:
                return 409, {"error": why + "; merge first (what a merge doesn't take has to be brought into the sandbox's "
                             "files), or switch off with discard", "reason": "unmerged",
                             "workspace_status": ws}
            st.update_session(sid, {"sandbox_switch": {"to": "off", "by": me["id"], "at": now(), "unmerged": bool(why)}},
                              actor=me["id"])
        try:
            code, out = _finish(runner, sid, me["id"])
        except Exception:
            _give_up(runner, sid)
            raise
        if code != 200:
            out["workspace_status"] = _give_up(runner, sid)
        return code, out


def _back(runner, pl: dict) -> tuple[str | None, tuple[int, dict] | None]:
    """(the real folder to go back to, None) or (None, refusal). Asked before anything is removed."""
    r = runner.executor("ws_source", {"placement": pl}, Ctx(cwd="/"))
    if r.ok:
        return r.text, None
    return None, (502, {"error": r.text}) if r.summary in WORKER_DOWN else \
        (409, {"error": f"can't go back to the real folder: {r.text}", "reason": "source_missing"})


def _finish(runner, sid: str, by: str) -> tuple[int, dict]:
    """Keep the work and remove the sandbox (unless that is done already), then go back to the real folder."""
    st, s = runner.store, runner.store.session(sid)
    to, no = _back(runner, s["placement"])   # again: at startup its disk may not be mounted yet
    if no:
        return no
    if (s.get("workspace_status") or {}).get("state") != "discarded":
        code, out = discard(runner, by, s)
        if code != 200:
            return code, out
        s = st.session(sid)
    pl, ws = s["placement"], s["workspace_status"]
    receipt = {k: ws.get(k) for k in RECEIPT}
    unmerged = (s.get("sandbox_switch") or {"unmerged": None})["unmerged"]   # None: discarded some time ago
    where = " and ".join(x for x in (receipt["kept_ref"], receipt["trash"]) if x)
    text = f"Sandbox off: the agent works directly in {to}" + (" again." if to == pl["source"] else
                                                                f", because {pl['source']} doesn't exist any more.")
    if unmerged is not False:
        text += " Work that wasn't merged is not in that folder" + (f"; it is kept in {where}." if where else ".")
        if _not_kept(receipt["lost"]):
            text += f" Not kept: {' and '.join(_not_kept(receipt['lost']))}."
    replaced = ((receipt["lost"] or {}).get("replaced") or {}).get("count") or 0
    if replaced:
        text += f" {replaced} older version(s) of commits that the agent amended or rebased weren't kept."
    if receipt["cleanup_error"]:
        text += f" Not everything could be cleaned up: {receipt['cleanup_error']}"
    s = st.switch_sandbox(sid, {"placement": {"kind": "tin", "path": to}, "cwd": None, "workspace_status": None,
                                "sandbox_switch": None}, {
        "kind": "sandbox", "on": False, "text": text, "workspace": pl["workspace"], "branch": pl.get("branch"),
        "path": to, "source": pl["source"], "receipt": receipt,
        "model_text": _off_text(pl, to, unmerged, receipt["lost"], replaced, where, SB.cache_dir(sid, runner.jobs.root) + "/tmp")}, by, skip_state=True)
    _done(runner, sid, by)
    return 200, {"session": s, "receipt": receipt}


def _off_text(pl: dict, to: str, unmerged: bool | None, lost: dict | None, replaced: int, where: str, tmp: str) -> str:
    out = (f"A person switched the sandbox off. From here on your tools work directly in the real folder {to}: "
           "changes take effect there at once, with no merge step. Your sandbox's copy is gone.")
    if to != pl["source"]:
        out += f" (You were in {pl['source']}, which doesn't exist any more; {to} is the nearest folder that does.)"
    if pl["workspace"] == "worktree":
        out += (f" Absolute paths from earlier that start with {pl['root']}/ don't work now: use the same path under "
                f"{pl['repo']}/ instead. Your branch {pl['branch']} and its commits aren't in the real repo; what was "
                "merged is there as squashed commits.")
    if unmerged is False:
        out += " The files as you left them in the sandbox held nothing that still had to be merged."
        if replaced:
            out += f" {replaced} older version(s) of commits that you amended or rebased there weren't kept."
    else:
        out += (" Changes that weren't merged are NOT in the real folder"
                + (f". They are kept in {where}, but a person chose not to merge them: don't bring them back unless "
                   "asked." if where else "."))
        if _not_kept(lost):
            out += f" Not kept anywhere: {' and '.join(_not_kept(lost))}."
    return out + (" Look at the files as they are now before relying on what you remember. What you put in the "
                  f"sandbox's /tmp is in {tmp}, not in /tmp.")


def _give_up(runner, sid: str) -> dict | None:
    """Switching off didn't get to its end: the session stays sandboxed, with a status of what is there now."""
    runner.store.update_session(sid, {"sandbox_switch": None})
    return SB.refresh(runner, sid)


def resume(runner) -> list[str]:
    """At startup, before anything can start a turn: sessions that were being switched off when the last process died are
    held, and finished in the background as soon as the worker answers. Returns their ids."""
    todo = [s["id"] for s in runner.store.sessions() if s.get("sandbox_switch")]
    closing = runner.store.closing

    def run(sid):
        tries = 0
        try:
            while not closing.is_set():
                up = runner.executor("check_dir", {"path": "/"}, Ctx(cwd="/")).ok
                if up:
                    tries += 1
                    try:
                        if _finish(runner, sid, runner.store.session(sid)["sandbox_switch"]["by"])[0] == 200:
                            return
                    except Exception:  # noqa: BLE001 - tried again; then the status says what is there
                        if closing.is_set():
                            return
                    if tries >= RESUME_TRIES:
                        _give_up(runner, sid)
                        return
                closing.wait(RESUME_WAIT)
        finally:
            with runner.lock:
                runner.held.pop(sid, None)
    with runner.lock:
        for sid in todo:
            runner.held[sid] = "switched off (ligand restarted in the middle of it)"
    for sid in todo:
        runner.store.spawn(run, (sid,), name=f"switch-{sid}")
    return todo
