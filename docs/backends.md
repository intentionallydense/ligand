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
