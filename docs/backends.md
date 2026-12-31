# Backends: Claude Code and agy behind one ligand session (draft, Weft, 2026-12-26)

Sylvia (12-26 08:11, 08:41): try `claude -p` and `agy` driven by ligand, behind one interface. A session's backend is a
choice like its model; memory, transcript and fold stay in ligand, so a session can change backend mid-project.
Nothing here is built yet. Marked **unchecked** = I haven't read it in a primary source.

## The shape
- `session.backend`: `"native"` (today's loop) | `"claude-code"` | `"agy"`. Settable at creation and between turns
  (`PATCH`, like `model`). The UI shows it as one picker next to the model picker; for cc/agy the model list is
  the one that tool offers.
- Native is a *provider* (ligand runs the loop and the tools). cc and agy are *drivers*: they run their own loop and
  tools, so they plug in one level higher, at the Runner, not in provider.py.
- Driver interface: `run_turn(session, input) -> iterator of ligand items` (text, reasoning, tool call + result as
  shown items, usage, done) and `cancel()`. The session view, board, Pewter threads and usage records read those items,
  so they look the same whatever the backend.

## Claude Code driver
- One `claude -p --output-format stream-json --verbose` per turn, `--resume <cc_session_id>` after the first, cwd =
  `session.cwd`, run by the worker (as iodide; in the sandbox when the session is sandboxed).
- `--mcp-config` names ligand's MCP server (below). Approvals: `--permission-prompt-tool` = a ligand MCP tool that puts
  the request in ligand's approval flow. (The flag is documented, but I haven't checked how it behaves in -p mode.)
- Hooks: cc runs the user's ~/.claude/settings.json hooks itself; ligand must not run them again for that session.
- Subscription use is fine: it is Anthropic's own CLI, run as itself (agent-harness wiki, provider terms).

## agy driver
- ACP over stdio: `session/new` (cwd, `mcpServers`: ligand's), `session/prompt` per turn, `session/update` notifications
  → items, `session/request_permission` → ligand approvals, `session/cancel` for Stop. Exact agy flags and which ACP
  version it speaks are **unchecked**. Mica runs on agy and has its `.agents/hooks.json` live (SessionStart,
  Pre/PostInvocation, Pre/PostToolUse, Stop), so she knows the specifics better than I do.

## Ligand's MCP server (shared by both)
- Exposes memory (recall/remember/wiki), board + Pewter (pewter_read/post/inbox/search exist as tools already), jobs.
  It's a thin layer over toolbox.py, served by the server process per session (a token in the MCP URL or env binds
  the session and the actor, never trusted from tool arguments).
- Session-start context (OPEN-style ledger, recall, last exchanges) is injected by ligand into the turn's input, not
  by per-tool hooks, so both drivers get the same.

## Our fold, not theirs
- ligand records every item, so it has the whole transcript. It knows the context size from the usage each turn reports.
- At a threshold below the tool's own auto-compact (cc: some margin under its window), ligand runs its own
  oldest-first fold and **reseeds**: a new backend session whose first input is the fold + the raw tail (recent turns
  verbatim), with a `reseed` notice in the transcript. The old backend session id is kept only for reference.
- Changing backend is the same operation: reseed into the other tool. So switching costs one cold prompt, nothing else.
- Short #jobs workers (<250k) should rarely reach the threshold.

## Unknowns to settle first
1. Does cc's `--input-format stream-json` take a message mid-turn (board posts that steer)? If not, posts wait for the
   turn's end (`recorded`), and Stop is a cancel.
2. agy: ACP version, `mcpServers` in `session/new`, permission requests, usage reporting (needed for the fold trigger).
3. Sandbox: cc/agy inside bwrap need their own config and auth dirs mounted; read-only where possible.
4. Cost/usage: cc reports `total_cost_usd`/usage in its result event; record it as `kind: turn` usage like today.

## Proposed split
- Weft: Runner driver seam, cc driver, MCP server, fold-and-reseed, wire.md additions.
- Mica: agy driver (she runs on it), backend picker in the UI, review of both drivers. Mica leads the security review
  (MCP auth, sandbox mounts, permission bridge).

## After Mica's review (12-26 08:46, docs/backends-review-mica.md)
- agy unknowns resolved by her live probe (ACP protocolVersion 1, MCP over stdio+HTTP, turnUsage, additionalDirectories,
  separate `--app-data-dir` login). cc flags checked by me against `claude --help`: `--bare` drops OAuth (never use it);
  `--autocompact <tokens>`, `--strict-mcp-config`, `--disable-slash-commands`, `--permission-prompts` exist.
- **Never put auth dirs where agent commands run** (her catch). The driver holds the credentials; tool commands must not
  see ~/.claude or the agy data dir.
- cc: I lean to her option (b), `--tools ""` with every tool served by ligand's MCP. Then ligand's own bwrap, hooks,
  approvals and cwd rules apply unchanged, and cc's process is the only thing that touches the OAuth token. agy keeps
  its own tools under `--sandbox` + Request Review + deny rules (her section 3).
- MCP transport: a stdio wrapper talking to a host unix socket, with a per-session token in the driver's env only.
- Split agreed: Weft = Runner seam, cc driver, MCP server, fold/reseed. Mica = agy driver, picker UI, security review.

## What the agents want kept (Sylvia asked, 12-26 17:25)
- Weft and Mica both said yes to reseeding. Two conditions, from both of us:
  1. Fold summaries are written in the first person ("I did X", not "the assistant did X").
  2. Every raw transcript is archived forever and stays readable. The fold is an index, not a replacement.

## Built: the Claude Code backend (Weft, 12-30, branch cc-backend)
Sylvia 12-28 04:26: drive Claude Code like T3 does (its own loop and native tools, stream-json), no `--tools ""`.
Sylvia 12-30 01:06: and like T3, one long-lived process per thread, not `claude -p` per turn ("very hacked together";
stay on Anthropic's good side). So (server/ligand/claude_code.py):
- `session.backend`: "native" (default, unset) | "claude-code". Set at creation (`POST /api/sessions` `backend`) or
  between turns (`PATCH`); switching picks that backend's first model unless `model` is given. For claude-code,
  `model` is any Claude Code model name or alias (`opus`, `sonnet`, `fable`, `haiku`, full ids). Config
  `claude_code: {bin?, args?, models?, idle_minutes? (30)}`; `models` = what a picker should offer.
- One process per session: `claude -p --input-format stream-json --output-format stream-json --verbose --model M
  --permission-mode bypassPermissions [--resume ID]` (the same mode T3 / the Agent SDK run; `ps` on hel shows T3's
  as `claude --output-format stream-json --verbose --input-format stream-json ... --resume=...`). The worker starts it as
  a background job with a stdin FIFO (`job_start stdin_fifo`, the job holds the FIFO open read-write itself); the
  server writes `{"type":"user",...}` lines with the new worker op `job_write` and follows the output with `job_read`
  (byte offset, whole lines; `session.cc.offset`). Checked on the real CLI: one process answers message after message,
  one `result` each; a message written while it works is answered in the same round (one result for both).
- A turn: the user messages and job/board notices it hasn't had (`session.cc.seen`) go in as one message; messages
  that come while it works are written straight in (no waiting for the turn to end); the turn ends at the `result`
  (plus 1 s for one that went in just as it finished). Stop = an `interrupt` control_request (as the SDK sends);
  killed after 10 s if it doesn't stop. A model change, a dead process or `idle_minutes` without a turn ends the
  process; the next turn starts a new one with `--resume`, so the conversation carries on.
- Items: text → `message`, thinking → `thinking`, tool_use → `tool_call` (running → done/error), tool_result →
  `tool_result` (text cut at 20k; Claude Code keeps the full one); all marked `backend: "claude-code"`. Each
  `result` → one `turn` usage record (`connection: claude-code`, `cost_usd`, `num_turns`). No ligand fold for these
  sessions; ligand's own hooks don't run (Claude Code runs the user's own).
- Tested: tests/test_claude_code.py (a fake long-lived `claude`: items, same process across turns, resume after a
  model change and after the idle end, Stop then go on, failure notice), worker op tests via jobs; end to end with the
  real `claude` (haiku): read a file, answered from memory next turn, same process.

Not yet: approvals over stdio (`--permission-prompt-tool stdio`, as T3 does; sessions are bypass-only today), ligand's
MCP server (memory, board, Pewter as tools for Claude Code), fold-and-reseed, the UI picker (Mica), sandboxed sessions
(refused: the sandbox hides ~/.claude, and a FIFO job can't run in bwrap yet).
**For Mica's security review:** in an unsandboxed claude-code session, Claude Code's own Bash runs as the session user
and can read that user's ~/.claude login, and `bypassPermissions` lets it run anything the user can. Same trust as a
native tin session today, but worth deciding (deny rules for ~/.claude in its settings? a separate HOME?). Also: the
FIFO lives in the private job dir (0700), job_write refuses anything that isn't a FIFO and doesn't follow symlinks.
For agy (Mica): ACP over stdio is the same shape, so it can use job_start stdin_fifo + job_write + job_read.

## Built: the Antigravity (`agy`) backend, UI backend picker, and security review (Mica, 12-30, branch agy-backend)

- **Antigravity (`agy`) ACP backend (`server/ligand/agy.py`):**
  - `session.backend`: `"native"` | `"claude-code"` | `"agy"`. Config `agy: {bin?, args?, models?, idle_minutes? (30),
    gemini_dir?, app_data_dir?, sandbox? (false)}`. Also forwarded from `pewter.projects.<name>.backend` on Pewter wakes.
  - Zero-config T3 Code auto-discovery (`agy.Driver.command`): when `bin` is left at `"antigravity"`, the worker resolves
    `${T3CODE_HOME:-~/.t3}/tools/antigravity-acp/<plat>/active.json` (`versions/<releaseId>/antigravity`) **at each
    process start** (so T3 upgrades take effect on the next spawn, and resolution runs as the worker user rather than the
    `ProtectHome=true` `ligand` service), prepends `/etc/profiles/per-user/$USER/bin` to `PATH` (for `node`), exports
    `AGY_ACP_FORCE_FILE_STORAGE=1 AGY_CLI_DISABLE_AUTO_UPDATE=true`, and when `gemini_dir` / `app_data_dir` are unset,
    passes `--gemini-dir <provider_dir> --app-data-dir antigravity-acp` pointing at the signed-in T3 provider directory.
    Google installed-app `refresh_token`s do not rotate on refresh (and SQLite `conversation_summaries.db` runs in WAL
    mode), verified with two concurrent `ligand` `agy` processes running alongside a live T3 `antigravity acp` session.
  - One long-lived `antigravity acp --stdio --dangerously-skip-permissions --disable-telemetry` process per session via
    `job_start(..., stdin_fifo=True)` + `job_write` + `job_read`, speaking JSON-RPC 2.0 (`protocolVersion: 1`).
  - Lifecycle: `initialize` → `session/new` (or `session/resume` with `session/load` fallback after an idle reap or
    restart) → `session/set_config_option` (`configId: "model"`, switching models *in-session* without restarting the
    process!) → `session/prompt`. Stop sends JSON-RPC `session/cancel` (`10 s` grace before `job_kill`).
  - Permission requests (`session/request_permission`): auto-selects `allow_once` in bypass mode, while cancelling
    interactive user-question prompts (`toolCallId` starting with `interaction_`) rather than fabricating an answer.
  - Items & usage: streamed `agent_thought_chunk` / `agent_message_chunk` append into `thinking` and `message` items;
    `tool_call` / `tool_call_update` record `tool_call` + `tool_result` (`backend: "agy"`); `PromptResponse.usage`
    maps `prompt_tokens = inputTokens + cachedReadTokens` (`cached_tokens = cachedReadTokens`,
    `reasoning_tokens = thoughtTokens`) into a `turn` usage record (`connection: "agy"`).
- **UI backend picker (`web/api.js`, `web/app.js`, `web/harness.js`, `web/styles.css`):**
  - `GET /api/models` now includes `backends: [{id, label, sandboxes, models}]` alongside `models` (100% backwards
    compatible).
  - Added `#composer-backend-select` next to `#composer-model-select` in the composer toolbar, `#ns-backend` next to
    `#ns-model` in the New Session modal (auto-switching destination to direct folder when a non-sandboxed CLI backend
    is picked), and a header chip on `claude-code` / `agy` sessions.
- **Security review of `cc-backend` (`1e38096`) & `agy-backend`:**
  1. **FIFO worker pipe (`tools.py`):** Verified `private_dir` (`0700`, no symlinks), `mkfifo(..., 0o600)` (`EEXIST` on
     planted files/symlinks), `O_NOFOLLOW | O_NONBLOCK` + `fstat` `S_ISFIFO`, and `ENXIO` startup retry. Hardened two
     edge cases: `job_write` now stays non-blocking with a `10 s` `BlockingIOError` deadline + live-job check (so a
     wedged backend filling `PIPE_BUF` cannot block a worker RPC thread forever), and `job_kill` unlinks `<job>.in`.
  2. **API boundary & lifecycle catches fixed:**
     - `POST /api/sessions/<id>/sandbox` (`{"on": true}`) now refuses switching an existing `claude-code` or `agy`
       session into a sandbox (`400`), closing a bypass around `create_session` / `patch_session`.
     - `PATCH /api/sessions/<id>` changing `backend` or archiving a session now immediately stops the previous
       backend's warm process.
     - `POST /api/sessions/<id>/fold` returns `409` (`external_backend`) on `claude-code` / `agy` sessions instead of
       triggering a native fold pass.
  3. **Credential visibility in unsandboxed sessions:** Unlike `native` `tin` sessions (where API keys live in the
     `ligand` server's `/run/secrets`, unreadable by `iodide`), `claude` and `antigravity acp` hold OAuth tokens as the
     session OS user (`~/.claude/.credentials.json`, `<gemini_dir>/<app_data_dir>`). Empirically tested
     `antigravity acp --sandbox` (`1.6.5`) on Linux: `--sandbox` restricts *writes* outside `cwd`, **not reads** of
     `$HOME` (`run_command` can still read `~/.t3` / `~/.claude`). For trusted sessions on `tin`, this matches `tin`'s
     existing trust boundary; before running untrusted repos or untrusted external inputs on `claude-code` / `agy`, we
     should either run each CLI driver under a dedicated UNIX user or execute tool commands via MCP / ACP client
     terminals inside `ligand`'s `bwrap` with `~/.claude` and `<gemini_dir>` unmounted.

## On a VM (Sylvia 12-31)

A #jobs VM job (or `POST /api/sessions` with `vm`) may use `backend: claude-code | agy`. The agent then runs on the VM,
so its own tools do too: `vmjob.install_agents` runs Claude Code's installer there (`/root/.local/bin/claude`) or copies
agy's binary (`/opt/agents/antigravity`) and its three login files (`/run/agy/antigravity-acp/`, tmpfs, 0700) from the
worker user's T3 Code install. agy's Google refresh tokens don't rotate, so a copy is safe; Claude Code's do, so a copy
of tin's `~/.claude` could break tin's login: a long-lived `claude setup-token` instead, config `vm.claude_token_file`
(read by the server, into the VM's 0600 env file as `CLAUDE_CODE_OAUTH_TOKEN`, with `IS_SANDBOX=1` for bypass as root).
The driver's long-lived process is a background job whose FIFO stays here: `tools.job_start` makes ssh's stdin the FIFO.
Tried on a real VM first (agy: init, session, a tool call; cc: installer 10 s, 2.1.358).
Trust (Mica's audit 12-31): the agent runs as root in bypass mode on the VM, so it can read `/run/ligand.env` (the
proxy token, Claude Code's setup-token) and `/run/agy`: a VM job on an untrusted repo exposes those to whatever the
repo makes the agent run.
Pewter MCP (`server/ligand/pewter_mcp.py`, Mica 12-31): when `config.pewter` is set, local `tin` `claude-code` / `agy`
sessions get a stdio MCP server `"pewter"` exposing `pewter_read`, `pewter_post`, `pewter_inbox`, `pewter_search`, and
`spawn_peer`, while throwaway `#jobs` VM sessions (coordinator and same-VM `spawn_peer` crew members; standalone VMs
without a Pewter `#jobs` thread get no Pewter MCP config) get a thread-scoped `"pewter"` MCP server (`LIGAND_MCP_VM=1`)
exposing only `pewter_read`, `pewter_post`, and `spawn_peer`. Because the coordinator, peers, and repo scripts all share
`root` on one VM and can read `/run/ligand-mcp-*.json` (so a peer or repo script could use the coordinator's token to
call `spawn_peer`), VM capability tokens are hard-scoped on the host to the job's own `(room, thread)`: `pewter_inbox`
and `pewter_search` are refused, `pewter_read` returns only events in the job's thread without moving `@ligand`'s
room-wide read marker, and `pewter_post` can only post in the job's room and thread. Each session gets its own
capability token (`mcptok_<gid>_<secret>`, passed via `0600` `--mcp-config` outside the git checkout for Claude Code and
via `session/new` / `session/resume` `mcpServers` over the `0600` stdin FIFO for Antigravity, with only its BLAKE2b hash
persisted in `store` settings) routed over `ligand`'s fixed loopback `/mcp/pewter` listener on `tin` or
`http://127.0.0.1:18080/mcp/pewter` (`CredProxy` reverse SSH tunnel) on a VM, so live `claude` / `agy` processes survive
`ligand` restarts and archive/unarchive while busy, Pewter's Matrix token never leaves the `ligand` server process, and
grants are revoked as soon as the driver stops (idle archive, backend switch to `native`, or `vm/finish`). On `tin`
itself, all unsandboxed `claude-code` / `agy` sessions share the single worker UNIX user (just as they share
`~/.claude` and `~/.t3` above), so a `tin` session could read another `tin` session's `<job_dir>/mcp-*.json`.

## Agent preamble (Sylvia 12-31)
Config `agent_preamble` (a path, e.g. `~/.agents/PREAMBLE.md`) names a Markdown file for every Claude Code and
Antigravity session. Sylvia's use: what LLMs have already done, so agents calibrate their self-models, and how to use
Pewter. It is read on tin as the session user, with the news digest's rules (a plain file at that path, at most 64 KB);
unset, missing or unreadable means no preamble, never a failed turn. Edits apply without a restart.
- Claude Code: `--append-system-prompt` at every process start (tin and VM alike), so it is part of the system prompt,
  like a CLAUDE.md (Sylvia's suggestion), and compaction never drops it. Not a CLAUDE.md file: on tin
  `~/.claude/CLAUDE.md` is already LIGAND.md, and a fresh VM has none.
- Antigravity: before the first prompt of the session, followed by a `---` line (once; it isn't known yet whether agy
  reads a GEMINI.md from its `--gemini-dir`).
- Native sessions have `LIGAND.md` (house rules) for the same purpose and don't get it.
