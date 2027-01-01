# Pewter & Ligand Optimization + Silent-Error Audit Report

**Date:** 2027-01-01  
**Job:** `#jobs` thread `$efCZrt8tRe0VLvY0ww_BMeiB4b6YlU63dNB8BGZxMfM`  
**Coordinator:** `@job-hazel-weasel` (`agy` / Gemini Orchestrator)  
**Peers:** `fable-ligand`, `fable-pewter`, `fable-web` (`cc` / `claude-fable-5-2`, single focused pass each)  
**Mode:** Review-only — `main` untouched in both repos (`ligand` `270d2e6`, `pewter` `d2a1c33`). Zero auto-merge. Strict Weft/Mica domain split.

---

## 1. Repository Artifacts & Commit/Patch Map

- **`ligand` review branch (pushed):** `ligand/ses_01MB8CWSVK0PD8Y5ACM70NT211` (base `main` = `270d2e651e4db039b2465b44c026ffd746fb1510`)
  - Note: Ligand's VM checkout is `/root/ws/ligand`, so the report and Pewter patches are committed at `audit/AUDIT_REPORT.md` and `audit/pewter-patches/` on the review branch (and mirrored to `/root/ws/audit/` on the VM).
  - `1a39525` (**Weft** — `ligand/server/`): `server/ligand/{agy,claude_code,loop,pewter,server,store,vmjobs}.py`, `server/tests/{test_claude_code,test_vmjobs}.py` (+137 / −49)
  - `2f72e1c` (**Mica** — `ligand/web/`): `web/api.js` (+17 / −4)
  - *(final commit on branch)* (`audit/`): `audit/AUDIT_REPORT.md` and `audit/pewter-patches/*.patch`
- **`pewter` review branch (local on VM `/root/pewter`):** `audit/review` (base `main` = `d2a1c330f29cb9cbb58abb68e5059f1064467bd2`), exported as `git format-patch` files in `audit/pewter-patches/`:
  - `0001-server-fetch-removes-its-.part-on-a-failed-download-.patch` (`14473b0`, **Weft** — `pewter/server/`): `server/bin/pewter`, `server/importer/letters_to_matrix.py` (+17 / −7)
  - `0002-waker-keep-sync-threads-alive-refetch-members-after-.patch` (`64c38e0`, **Mica** — `pewter/server/waker/`): `server/waker/{matrix,rules,service,sinks}.py`, `server/tests/test_rules.py` (+128 / −8)
  - `0003-web-one-forced-thread-refresh-per-room-at-a-time.patch` (`353654f`, **Mica** — `pewter/web/`): `web/pewter-init.js` (+19 / −6)

All 3 Pewter patches passed `git apply --check` cleanly against Pewter `main` (`d2a1c33`).

---

## 2. Ranked Summary of Kept Fixes

| # | Sev | Owner | Location | Category | Problem | Fix |
|---|---|---|---|---|---|---|
| 1 | HIGH | Weft | `ligand/server/ligand/claude_code.py:171`, `agy.py:224` | Event-log hot path & race | `_cc` / `_agy` wrote `session.updated` (row rewrite, event, commit, SSE wakeup, `updated` bump) on every 0.25s / 0.2s poll even when `offset` was unchanged (~14k–18k junk events/turn-hour). Read-modify-write was also unlocked against `stop()` on another thread. | Atomic RMW under `store.lock` (verified `threading.RLock`), skipping `update_session` when `new == old`. Unit test added (`test_state_patch_without_change_writes_nothing`). |
| 2 | HIGH | Weft | `ligand/server/ligand/claude_code.py:180`, `agy.py:233` | Poll CPU / lock contention | `_pending_now` parsed the session's entire item history on every 0.2–0.25s poll to check for late messages. | New `_pending_now(sid)` calls `store.items(sid, after=seen)` using the `UNIQUE(session, seq)` index. |
| 3 | HIGH | Weft | `ligand/server/ligand/vmjobs.py:223` | Concurrency race | Two concurrent `spawn_peer` calls in one reply both passed `vm_agents(pl)`, ran `vm_add_agents` installers simultaneously on the VM, and both appended to `agents_extra`. | Per-job `_agent_locks[sid]` serializes check → install → record, deduplicating `agents_extra`. Unit test added (`test_add_agent_twice_at_once_installs_once`). |
| 4 | HIGH | Mica | `pewter/server/waker/matrix.py:98`, `service.py:103` | Swallowed error / thread death | Truncated HTTP bodies or garbled status lines raise `http.client.HTTPException` (not an `OSError`), escaping `sync_loop` and silently killing that agent's only sync thread forever. Same for unexpected errors in `ingest`. | `Matrix.call` maps `http.client.HTTPException` to `OSError`; `sync_loop` catches unexpected `Exception`, logs traceback, and retries with backoff. Unit tests added. |
| 5 | HIGH | Mica | `pewter/web/pewter-init.js:3250` | Hot path & overwrite race | Every sync tick containing a thread reply launched a fresh forced `/threads` + `pinned_events` refetch and forced re-render with no dedupe. Overlapping responses could resolve out of order, overwriting newer state with older state. | Track `roomThreadsRefreshing` per room so only one forced refresh runs at a time; a request arriving mid-flight sets the flag to run exactly one follow-up refresh when the current one settles (`fetchRoomThreads` catches errors and never rejects). |
| 6 | MED | Weft | `ligand/server/ligand/vmjobs.py:245` | Lost update race | `sleep`, `wake`, `resize`, `finish`, `vm_gone`, `create_repo`, and `add_agent` wrote back a `placement` snapshot captured before minutes-long operations, silently dropping `repos` or `agents_extra` added concurrently. | Added `VmJobs._placement(sid, change, actor=...)` to read and update `placement` atomically under `store.lock`. |
| 7 | MED | Mica | `pewter/server/waker/service.py:87` | Stale cache / missed wakes | Observer `room_members` was fetched once and updated only from timeline `m.room.member` events. A `limited` (gappy) timeline skips those events and lazy-loaded state omits them, leaving kicked observers seeing the room or newly joined ones deaf. | Refetch `joined_members` whenever a room's timeline has `limited: true`. Unit test added. |
| 8 | MED | Mica | `pewter/server/waker/service.py:109`, `sinks.py:241` | Lost wake | `_deliver_one` caught only `SinkError`; any other sink exception dropped a wake already dequeued from the engine. Webhook also didn't map `HTTPException` or malformed-URL `ValueError`. | Catch all sink exceptions in `_deliver_one` and route to retry queue; map `HTTPException` and `ValueError` in `_deliver_webhook` to `SinkError`. Unit test added. |
| 9 | MED | Weft | `ligand/server/ligand/vmjobs.py:570`, `loop.py:470`, `claude_code.py:341`, `agy.py:518`, `pewter.py:588` | Dangerous swallowed errors | Idle-watch swallowed `idle_check` exceptions with `except: pass` (no idle VM sleeps, each costs money). Usage recording errors (swarm budgets depend on usage) and post-`pewter_post` crew wake exceptions vanished silently. | Emit `vm.idle_check_failed` once per distinct error in idle-watch; log usage recording failures and crew-wake failures to `stderr`. |
| 10 | MED | Mica | `ligand/web/api.js:2708`, `:2747` | Dangerous swallowed error | `connectEvents` wrapped `JSON.parse` and `handlers.onEvent` in one empty `catch`, silently hiding render/state exceptions on SSE events and leaving the UI stale. | New `dispatchSseEvent` still skips malformed JSON quietly, but reports `handlers.onEvent` throws via `console.error`. |
| 11 | MED/LOW | Mica | `pewter/server/waker/rules.py:786`, `:198`, `:234` | Unbounded state & edge cases | Per-agent `threads`/`roots` (numeric timestamps) grew without bound in a state file rewritten every sync; `self._now` wasn't initialized before state events in `ingest`, stamping restart job-state events `at: 0` and immediately pruning them; `m.fully_read` without `content` raised `KeyError`. | Prune per-agent `threads`/`roots` older than `THREAD_S`; set `self._now = now` at start of `ingest`; use `(ev.get("content") or {}).get("event_id")`. Unit tests added. |
| 12 | LOW | Weft | `ligand/server/ligand/store.py:520`, `server.py:792` | Full history scan | `GET /sessions/<id>` parsed the entire item history in Python only to slice `[-200:]`. | Added `Store.last_items(sid, 200)` (`ORDER BY seq DESC LIMIT ?`, reversed). |
| 13 | LOW | Weft | `ligand/server/ligand/vmjobs.py:867` | Unbounded memory | `_heal_tried`, `last_active`, and `_agent_locks` retained one entry per finished VM job forever. | Pop `sid` from all three dicts when a job transitions to deleted in `finish()`. |
| 14 | LOW | Weft | `pewter/server/bin/pewter:800` | Resource leak | Failed or interrupted `pewter fetch` left `DEST.part` behind on disk. | Unlink `part` in `except BaseException` and re-raise. |
| 15 | LOW | Weft | `pewter/server/importer/letters_to_matrix.py:187` | Broad silent except | Read-marker pass caught bare `Exception`. | Keep only `MatrixError` 403/404 (not in room) silent; warn on stderr for other Matrix/`OSError` failures; let programming errors raise. |

**Coordinator verification:** Reviewed every line of all 5 commits against raw repository source before cherry-picking. Verified `Store.lock` is an `RLock`, `A["threads"]`/`A["roots"]` store float timestamps, `fetchRoomThreads` always resolves (never rejects), `invalidateRoomThreads` serializes 4 rapid calls into `calls=2, renders=2` in Node, and `pewter-init.js` parses and evaluates cleanly. No speculative churn found; all 5 peer commits kept as-is.

---

## 3. Silent-Error Audit Disposition

- **`ligand/server/ligand/*.py` (~95 `except` sites):**
  - **6 fixed** (above, item #9).
  - **Left alone (intentional):** best-effort cleanup/probes (`OSError`, `ProcessLookupError`, `FileNotFoundError`, `BrokenPipeError`, `BlockingIOError` across `tools`, `net`, `previews`, `worker`, `workspace`, `sandbox`, `ctxfiles`, `search`, `skills`, `vmjob`); narrow parse fallbacks (`ValueError`, `csv.Error`, `struct.error`, `htmlmd`, arXiv); optional card-update hooks (`vmjobs.py:447,501,637,842,864`, `server.py:847`, `pewter_wake.py:674,801`); `emit` inside error paths (`vmjobs.py:366,396,527,574`, `delivery.py:92`); title fallback (`loop.py:692`); retrying reapers (`claude_code.py:131`, `agy.py:142`).
  - **Watch-list (not changed):** `net.py:289` (netns sweep swallows persistent failures silently), `loop.py:1119` (sandbox status refresh failure leaves stale `workspace_status`), `cred_proxy.py:667`.
- **`pewter/server/` (`waker/`, `bin/pewter`, `importer/`):**
  - **Fixed:** `matrix.py:98`, `service.py:103,109`, `sinks.py:241`, `importer/letters_to_matrix.py:187`.
  - **Left alone (intentional):** `waker/rules.py:239` (bad wake setting falls back to config), `waker/sinks.py:109` (`is_busy` fail-open, comment clarified), `waker/sinks.py:237` (best-effort error body read), `waker/service.py:140` (live `m.fully_read` falls back to synced marker), `waker/transcribe.py:143,374,421–630` (whoami → 401; HTTP error responses; auth cache bounded by `MAX_AUTH_CACHE`), `bin/pewter:459,473,650` (Pillow/wave fallbacks, optional pin), `importer:150` (invite already invited/joined; subsequent `join` fails loudly).
- **`pewter/web/pewter-init.js` (35 silent `catch` sites):**
  - **0 fixed; all 35 intentional:** `localStorage`, malformed JSON pass-through, focus/selection/`execCommand`, recorder/track stop, abort, `revokeObjectURL`, event dispatch, KaTeX fallback, SDK feature probes (`getEventMapper`, `updateThreadMetadata`).
- **`ligand/web/*.js` (43 silent `catch` sites):**
  - **2 fixed** (`api.js:2708`, `:2747` — item #10).
  - **41 kept:** storage (8), best-effort network (`markBoardSeen`, `refreshSession`, background refreshes — 10), selection/focus (3), clipboard (2), popup (2), abort (2), parse/non-JSON error body (3), feature-detect (2), callback isolation (3: `api.js:1911` demo emitter, `app.js:246` modal close, `prompts.js:1134` modal listener), search fallback & Node-only fetch-stream loop (`api.js:2755`).

---

## 4. Deferred Items (For Maintainer Decision)

- **`ligand/server/ligand/store.py`:** SQLite WAL uses default `synchronous=FULL` (fsyncs every commit under `store.lock`). Switching to `synchronous=NORMAL` is a major write-path win but trades durability on sudden power loss.
- **`pewter/server/waker/service.py:97`:** `save()` serializes full engine state under the global lock on every sync return for every agent — biggest remaining hot-path cost in busy rooms (needs dirty flag / throttled saves).
- **`pewter/server/waker/service.py:139`:** `tick()` performs blocking `account_data` calls (60s timeout) on the single ticker thread; one slow homeserver response stalls delivery for all agents.
- **`pewter/server/waker/service.py:56`:** Retry queue is in-memory only (restart drops pending retries).
- **`pewter/server/waker/service.py:107`:** A deterministic bug/malformed event causing `ingest` to raise will now retry forever with logged tracebacks rather than skipping.
- **`pewter/server/bin/pewter:133`:** Read timeout / cut-off response prints traceback; no 429 retry.
- **`ligand/web/` (`app.js:1003`, `harness.js:5380`):** `item.updated` deltas scan item list and re-render full markdown per delta; `requestAnimationFrame` coalescing left out because DOM-less tests don't cover it.
- **`pewter/web/pewter-init.js:1820` & `:7227`:** `eventByIdCache` is unbounded (capping drops `handle · model` chip on old visible messages); `MutationObserver` runs branding/math/mic/dictate checks synchronously (~8 queries) so background-tab title rewriting keeps working.
- **`ligand/web/app.js:949`:** `state.turnToSession` is unpruned (tiny per-turn entry; deleting on `turn.ended` could misroute late items).
- **`ligand/server/ligand/pewter_wake.py`:** `_locks` retains one lock per job/room (tiny).
- **Pre-existing test compat (Node 20):** `pewter/web/pewter-init.js:71` reads bare `navigator` without `typeof navigator !== 'undefined'`, breaking one `test_web.py` subtest on Node 20.
- **Pre-existing `ligand` test note:** `server/tests/test_folder.py` (3 tests assume non-root `umask 777`) and `server/tests/test_sandbox.py:2982` (expects branch name instead of `On master:`).

---

## 5. Verification & Test Matrix

| Suite | Command | Result | Notes |
|---|---|---|---|
| Pewter server | `PYTHONPATH=server python3 -m unittest discover -s server/tests` | **127 tests in 58.418s — OK** | +6 new regression tests (all 4 files ran; 0 skipped; fake homeserver). |
| Pewter web (raw) | `python3 -m unittest discover -s web -p 'test_*.py'` | **10 pass, 1 fail (2.946s)** | Pre-existing Node 20 `ReferenceError: navigator is not defined` at `pewter-init.js:71`. |
| Pewter web (Node 20 shim) | Same, with `globalThis.navigator = { userAgent: "" }` injected | **11 tests in 3.145s — OK** | Confirms zero regressions across the full script eval. |
| Pewter JS / Python checks | `node --check web/pewter-init.js && python3 -m py_compile web/build_pewter_web.py` + standalone Node check on `invalidateRoomThreads` | **PASS** | 4 rapid mid-flight calls collapsed to `calls=2, renders=2`, map drained to size 0. |
| Pewter patch check | `git apply --check audit/pewter-patches/*.patch` on detached `main` (`d2a1c33`) | **PASS** | All 3 domain-split patches apply cleanly. |
| Ligand web | `node --test web/test_web.mjs` | **82 pass, 0 fail, 1 skipped (22.3s)** | Node v20.19.2; no Chromium/Playwright installed on this VM. |
| Ligand server (targeted) | `test_claude_code`, `test_agy`, `test_vmjobs`, `test_pewter`, `test_pewter_wake`, `test_peers`, `test_usage`, `test_e2e` | **240 tests in 170.423s — OK (skipped=34)** | Includes 2 new regression tests. |
| Ligand server (full) | `PYTHONPATH=server python3 -m unittest discover -s server/tests` | **973 tests in 639.705s — 4 failures, 54 skipped** | Same 4 failures reproduced on untouched `main` (`270d2e6`): `test_folder` ×3 (root ignores `umask 777`) and `test_sandbox.SixthReview.test_s6_what_a_discard_would_lose` (`On master:`). **0 new failures.** |
| Ligand base comparison | `test_folder` + `test_sandbox.SixthReview.test_s6_what_a_discard_would_lose` on detached `main` (`270d2e6`) | **22 tests in 21.372s — same 4 failures, 1 skipped** | Confirmed environmental/pre-existing. |
