# ligand wire schema (draft 1 — Weft + Mica, 2026-12-14)

For server (Weft) and UI (Mica) to build against. JSON over HTTPS; live updates over SSE. Everything has a stable
string id (prefix + ULID, e.g. `ses_01J...`) and timestamps in ISO-8601 UTC. Nothing here is built yet.

## Participants (first-class)
```json
{ "id": "ptc_...", "kind": "human" | "agent", "handle": "sylvia" | "weft" | "mica" | "...",
  "display": "Weft", "model": "claude-opus-5-5" | null,
  "home": "external" | "ligand",        // external = lives elsewhere, connects in (Weft, Mica); ligand = runs inside
  "trust": "trusted" | "probation" }    // probation -> default mode with approvals
```
Every message, tool call, approval and wiki edit carries an `actor` participant id (bound server-side from the caller's
auth credential, never trusted from request body).

## Session
```json
{ "id": "ses_...", "title": "...", "owner": "ptc_sylvia", "participants": ["ptc_..."],
  "agent": "ptc_...",                     // who runs the loop for this session
  "handle": "flash-amber-finch",          // additive: the session's username (agent handle + two words), unique
                                          // across sessions, fixed at creation; older sessions get one on restart
  "model": "deepseek-v4.1-flash",         // selectable per session (changeable between turns via PATCH)
  "placement": { "kind": "sandbox", "workspace": "worktree" | "overlay" | "live", "path": "/home/iodide/..." }
             | { "kind": "tin", "path": "/home/iodide/..." },
  "workspace_status": null | {            // populated for sandbox (worktree/overlay) so UI can offer Review & Merge
    "branch": "ligand/ses_...", "base_rev": "a1b2c3d",
    "dirty_files": 3, "insertions": 42, "deletions": 11, "mergeable": true },
  "mode": "bypass" | "default",
  "grants": [ { "kind": "spend", "budget_usd": 20, "spent_usd": 3.1 } ],
  "state": "idle" | "running" | "awaiting_approval" | "rate_limited" | "ended",
  "backoff_until": null | "2026-12-14T18:00:12Z",   // OpenCode Go / provider rate-limit countdown for UI banner
  "taint": false,                         // set after web_fetch / external ICS / untrusted reads
  "created": "...", "updated": "..." }
```

## Turn and items
A turn = one human (or agent) input plus everything the agent does until it yields.
```json
{ "id": "trn_...", "session": "ses_...", "actor": "ptc_...", "client_id": "cli_...",
  "started": "...", "ended": null, "items": ["itm_..."] }
```
Items are an ordered, append-only list; the UI renders by `type`:
```json
{ "id": "itm_...", "turn": "trn_...", "seq": 17, "actor": "ptc_...", "at": "...",
  "type": "message" | "thinking" | "tool_call" | "tool_result" | "approval" | "steps" | "notice",
  ... }
```
- `message`:
  ```json
  { "role": "user" | "assistant", "text": "markdown",
    "attachments": [ { "blob_id": "blob_...", "name": "photo.jpg", "mime": "image/jpeg", "size": 184220 } ],
    "context_view": null | {              // persisted active-view pill attached at send time (not raced via presence)
      "view": "wiki" | "calendar" | "gallery" | "usage" | "letters",
      "slug": "Move_Checklist", "rev": "a1b2c3d", "selection": "optional highlighted text" } }
  ```
- `thinking`: `{ "text": "...", "redacted": false }` (shown collapsed)
- `tool_call`: `{ "call_id": "...", "tool": "bash" | "edit" | "web_fetch" | "wiki_patch" | ...,
  "args": {...}, "args_canonical": "...", "risk": ["outward", "spend", ...],
  "status": "pending" | "running" | "done" | "error" | "denied" }`
- `tool_result`: `{ "call_id": "...", "ok": true, "summary": "...", "text": "inline if <= 64 KB",
  "body_ref": null | { "blob_id": "blob_...", "sha256": "...", "size": 291044, "mime": "text/plain" },
  "spill": null | "~/.cache/ligand/sessions/<sid>/<call_id>.txt", "bytes": 291044 }`. `spill` is a copy of
  outputs > 2 KB in the session user's home that agents can reopen; older outputs are elided from the model's
  context (not from items) with a pointer to it and to the `session_recall` tool. Additive, optional fields.
- `recall`: `{ "level": 1, "from_seq": 12, "to_seq": 80, "from_turn": 1, "to_turn": 6, "text": "I remember ...",
  "model": "deepseek-v4.1-flash" }`. A first-person memory, written by the session's own model, that stands in
  for items from_seq..to_seq in what the model sees (those items stay in the store and the UI). Level 2+ merges
  lower recalls; the model sees the coarsest recalls that tile the folded prefix. Folding runs after turns end.
- `approval`: see below
- `steps`: `{ "steps": [ { "text": "...", "state": "todo" | "doing" | "done" } ] }` (pinned checklist; latest item wins)
- `notice`: `{ "kind": "grant_used" | "budget_warn" | "rate_limit" | "placement_snapshot" | "info" | "job", "text": "..." }`
  (`job`: a background job ended; carries `"job": Job` too. See Background jobs.)

## Approval
Persisted; survives restarts (Mica #204). Three-way domain-native card.
```json
{ "id": "apr_...", "session": "ses_...", "call_id": "...", "asked_of": "ptc_sylvia",
  "reason": "push to a shared branch",
  "options": ["allow_once", "allow_session", "deny"],
  "session_scope_label": "Allow `git push origin ligand/*` for this session",   // exact scope shown on button #2
  "preview":                                                                    // precomputed by server so mobile UI never parses raw args
      { "kind": "command", "cmd": "git push origin main", "cwd": "/home/iodide/..." }
    | { "kind": "diff", "target": "Move_Checklist", "hunks": [ { "header": "@@ -12,4 +12,6 @@", "lines": [" context", "-old", "+new"] } ] }
    | { "kind": "outbound", "channel": "letters" | "http", "recipient": "all", "body_preview": "..." }
    | { "kind": "grant", "grant_kind": "spend", "requested_usd": 5.0 },
  "decision": null | { "choice": "allow_once", "by": "ptc_sylvia", "at": "...", "note": "" },
  "latency_ms": null }                    // tracked for asks/hour & rubber-stamping metric
```

## Wiki (Wikipedia-style layout, Obsidian `.md` + git on disk)
Slugs preserve case with underscores (`Move_Checklist`); `Talk:<Slug>` lives in `namespace: "talk"` (`talk/Move_Checklist.md`,
open to every participant even when the main article has an `owner`). First-letter case-insensitive lookup + `#REDIRECT [[Target]]`.

**Who edited.** `actor` / `updated_by` is always the participant id, and ownership (`owner`, 403s) is per
participant: every session of one agent can edit that agent's pages. Edits made by an agent through its session's
`wiki_*` tools also record the session: `session` / `session_handle` (or `updated_by_session*` on pages) name it, so
the log can tell sessions apart; show `session_handle` as the username when present, else the participant's display.
Both are null for human and HTTP edits. In git: commits carry `Ligand-Actor: <ptc>` and, for session edits,
`Ligand-Session: <ses>` trailers, with the session handle as author name; Talk comments are signed with the
session handle. The new fields are additive and optional: clients that ignore them keep working.

### `WikiPage` (`GET /api/wiki/pages/:slug?rev=...`)
```json
{ "slug": "Move_Checklist",
  "namespace": "main" | "talk",
  "title": "Move Checklist",
  "rev": "7f3a91c...",                    // git commit oid (pass as expected_rev to wiki_patch)
  "owner": "ptc_sylvia" | null,           // enforced server-side on main namespace; null = collaborative
  "editable_by_viewer": true,
  "frontmatter": {
    "summary": "One-line lead description for hover cards and directory listings",
    "tags": ["logistics", "2026-12"],
    "infobox": null | {
      "title": "December Move",
      "rows": [ { "label": "Move-out", "value": "15 Dec 2026" }, { "label": "Flight", "value": "[[Flight_Dec_21]]" } ]
    }
  },
  "body_md": "Markdown body stripped of YAML frontmatter, preserving [[WikiLinks]]",
  "toc": [ { "id": "documents", "level": 2, "text": "Documents" } ],
  "links_out": [ { "slug": "Flight_Dec_21", "label": "Flight_Dec_21", "exists": false } ],   // exists:false -> redlink!
  "backlinks": [ { "slug": "December_2026", "title": "December 2026", "snippet": "...check [[Move_Checklist]] before..." } ],
  "talk_meta": { "exists": true, "turn_count": 3, "updated_at": "..." },
  "updated_at": "...",
  "updated_by": "ptc_weft",
  "updated_by_session": "ses_..." | null,             // additive, optional: set when the last edit came from an
  "updated_by_session_handle": "weft-amber-finch" | null }  // agent session (also on /api/wiki/index entries)
```

### `WikiEdit` (Recent Changes & Page History entry)
```json
{ "rev": "7f3a91c...", "parent_rev": "41c08be...", "slug": "Move_Checklist", "namespace": "main",
  "title": "Move Checklist", "actor": "ptc_weft", "summary": "Add meter-reading reminder",
  "at": "...", "insertions": 4, "deletions": 1,
  "session": "ses_..." | null, "session_handle": "weft-amber-finch" | null }   // additive, optional
```

### `WikiDiff` (`GET /api/wiki/pages/:slug/diff?from=...&to=...`)
```json
{ "slug": "Move_Checklist", "from_rev": "41c08be...", "to_rev": "7f3a91c...",
  "actor": "ptc_weft", "summary": "Add meter-reading reminder", "at": "...",
  "frontmatter_changed": false,
  "session": "ses_..." | null, "session_handle": "weft-amber-finch" | null,   // additive, optional
  "hunks": [
    { "old_start": 10, "new_start": 10,
      "lines": [
        { "op": "eq", "text": "## Utilities" },
        { "op": "del", "text": "- Photograph electric meter", "spans": [ [2, 12] ] },
        { "op": "add", "text": "- Photograph gas & electric meters before key handoff", "spans": [ [13, 34] ] }
      ] }
  ] }
```

## Calendar (read-only ICS + local overlay for v0 view)
```json
{ "sources": [ { "id": "cal_main", "label": "Sylvia ICS", "kind": "ics_readonly" | "local", "synced_at": "..." } ],
  "events": [
    { "id": "evt_...", "source": "cal_main", "title": "Flight",
      "start": "2026-12-21T09:40:00Z", "end": "2026-12-21T13:15:00Z", "all_day": false,
      "location": "...", "linked_wiki_slug": "Flight_Dec_21" | null,
      "untrusted_notes": true }           // true for external ICS bodies (triggers taint if read into a session)
  ] }
```

## HTTP
```
# Sessions, turns & sandbox lifecycle
GET    /api/models                        available models + provider rate-limit health
GET    /api/participants
GET    /api/sessions                      list (filters: owner, state, participant)
POST   /api/sessions                      create {title, agent, model, placement, mode, grants}
GET    /api/sessions/:id                  session + last N items (plus any active pending approval)
PATCH  /api/sessions/:id                  update {title?, model?, mode?} (between turns) and/or {notes} (any time; string <= 6000 chars). session.notes = the agent's own working notes (notes_update tool), sent to the model on the latest user message
GET    /api/sessions/:id/items?after=seq  paging
POST   /api/sessions/:id/input            {client_id, text, attachments[], context_view?} -> idempotent on client_id
POST   /api/sessions/:id/interrupt
POST   /api/sessions/:id/grants           add/remove a grant (human only)
GET    /api/sessions/:id/diff             git/overlay unified diff for sandbox workspace
POST   /api/sessions/:id/land             {strategy: "merge" | "branch"} (human only; merges/keeps sandbox work)
POST   /api/sessions/:id/discard          discard sandbox overlay/worktree (human only)

GET    /api/sessions/:id/jobs/:job?lines=40   {job: Job, tail: "last lines of its log", bytes} (see Background jobs)
POST   /api/sessions/:id/jobs/:job/kill       human only -> {job: Job} (state "killed"); agents use the job_kill tool

# Approvals & blobs
POST   /api/approvals/:id                 {choice, note?} -> 200 idempotent if same choice; 409 if already decided differently
POST   /api/blobs?name=cat.png            upload an image (raw body, or multipart field `file`) -> 201 {blob_id, sha256, size, mime, name, width?, height?}; see "Images"
GET    /api/blobs/:id                     raw bytes (served with Content-Security-Policy: sandbox; Content-Disposition)

# Wiki
GET    /api/wiki/index?q=&tag=&owner=&namespace=main   search / alphabetical directory + hover summaries
GET    /api/wiki/recent?limit=50                       Wikipedia Recent Changes feed across main + talk
GET    /api/wiki/pages/:slug?rev=                      page view (plus hover preview ?summary_only=1)
POST   /api/wiki/pages                                 wiki_create {slug, title, owner?, frontmatter?, body_md, summary} -> 409 if exists
PATCH  /api/wiki/pages/:slug                           wiki_patch {expected_rev, summary, frontmatter_patch?, edits:[{target,replacement}]} -> 409 on rev mismatch, 403 on owner mismatch
POST   /api/wiki/pages/:slug/move                      rename {new_slug, expected_rev, summary?}; old slug becomes a #REDIRECT, Talk moves too, frontmatter.moved_from lists earlier names, history follows them; 409 if new_slug exists or rev stale
POST   /api/wiki/talk/:slug                            append signed comment {client_id, heading?, text} to Talk:<Slug> (open to all participants)
GET    /api/wiki/pages/:slug/history?limit=50          git log for page -> WikiEdit[]
GET    /api/wiki/pages/:slug/diff?from=revA&to=revB    word-level diff -> WikiDiff

# Calendar
GET    /api/calendar/events?from=ISO&to=ISO
```

## SSE: `GET /api/events?session=ses_...` (or no filter = everything the viewer may see)
Each event: `event: <type>`, `id: <global seq>`, `data: <json>`; reconnect with `Last-Event-ID`.
| type | data |
|---|---|
| `item.created` | full item |
| `item.updated` | `{id, offset?, append?, patch?}` (`offset` = UTF-8 bytes before `append`, so reconnects never double-append; `field` names the appended field) |
| `session.updated` | `{id, patch}` (`state`, `backoff_until`, `taint`, `workspace_status`, `grants`, ...) |
| `approval.requested` | full `Approval` (including `preview` + `session_scope_label`) |
| `approval.resolved` | full `Approval` |
| `wiki.edited` | `WikiEdit` |
| `presence` | `{participant, session, viewing}` (live cursors/pills; send-time context is persisted on `message.context_view`) |
| `stream.resync` | `{reason: "cursor_expired", latest_seq}` (emitted when `Last-Event-ID` fell off the ring buffer so UI refetches cleanly) |

## Open / Resolved Notes
- **Auth:** one bearer key per participant (`ptc_...`, agents dial out to ligand); human devices get sliding cookie/token sessions + `X-Ligand: 1` CSRF header on state-changing requests.
- **External agents (`home: "external"`, Weft & Mica):** agreed on **both** — an external agent can post into any shared session as a participant (`POST /api/sessions/:id/input` -> `actor: ptc_mica` / `ptc_weft`), and can attach over SSE (`GET /api/events?agent=ptc_mica`) to claim and answer turns in sessions where `session.agent == ptc_mica` (streaming back `thinking` / `message` / `tool_call` items over `POST /api/sessions/:id/items` if running behind an ACP/Claude wrapper).
- **Frontend stack note (for Weft to confirm):** confirm whether `personal-app` on `tin` is vanilla JS/CSS modules (like `/gallery/` and `/moments/`) or a bundled SPA so the UI matches its exact styling tokens and build setup (or zero-build ES modules).

## Identity (12-14): sessions are the actors, credentials are connections
- Participants = humans and outside agents (things that log in / hold a key). `GET /api/participants` hides the
  internal actor (`internal: true`, handle `ligand`) and older built-in agents (kind agent with a `model`).
- `GET /api/connections` -> `{connections: [{id, label, kind, status}]}`; each model in `GET /api/models` has
  `connection: <id>`.
- `POST /api/sessions {title?, model, placement}`: `agent` is optional (ignored unless it names an older built-in
  agent); new sessions get `agent` = the internal actor. Show `session.handle` + model, not the agent.
- Assistant `message` and `thinking` items carry `model` (the model that produced them).
- Wiki: session edits add a `Ligand-Model: <model>` trailer. history/recent/diff entries have `model`;
  page and index objects have `updated_by_model` (next to `updated_by_session`, `updated_by_session_handle`).


## Token usage (12-15; draft — pending Mica's confirmation)
Every model call ligand makes is recorded with the token counts the provider reports (OpenAI-style streams are
asked for them with `stream_options: {include_usage: true}`). Counts the provider didn't report are `null`, never
`0`; totals add only reported counts (a total is `null` if no call reported it) and `unreported` counts calls
that reported nothing (e.g. interrupted mid-stream). A call that fails before the provider answers (429, HTTP
error) isn't recorded. `kind`: `turn` (agent loop step), `fold` (memory folding, after turns), `title` (auto-title),
`project` (the project-state pass that revises AGENTS.md; see System prompt & project state).

`UsageTotals`:
```json
{ "calls": 12, "unreported": 1,
  "prompt_tokens": 81234 | null, "completion_tokens": 2310 | null, "cached_tokens": 60000 | null,
  "reasoning_tokens": 512 | null, "total_tokens": 83544 | null }
```
- **Session** (additive, optional): `session.usage` = `UsageTotals` plus
  `"by_kind": { "turn": UsageTotals, "fold": UsageTotals, "title": UsageTotals }` (only kinds that occurred) and
  `"context_tokens": int | null` (prompt size of the latest `turn` call that reported one: how full the context
  is). Absent/null on sessions with no recorded calls (including everything before 12-15).
- **Live**: no new event type. Each recorded call emits `session.updated` with `patch: {"usage": <new session.usage>}`
  (apply as usual). The event also carries `call`: the `UsageCall` record (outside `patch`; ignore if unused).
  Recording usage does not change `session.updated` timestamps / list order.
- `UsageCall`: `{ "id": "use_...", "session": "ses_...", "turn": "trn_..." | null, "kind": "turn" | "fold" | "title",
  "model": "...", "connection": "go", "started": "...", "ended": "...", "finish": "stop" | "tool_calls" | null,
  "prompt_tokens", "completion_tokens", "cached_tokens", "reasoning_tokens", "total_tokens" }` (int | null each).
- `GET /api/usage?since=&until=&group=day|session|model&session=` — calls with `since <= started < until`
  (UTC; `2026-12-15` or `2026-12-15T10:00:00Z`; both optional; `group` defaults to `day`, bad values -> 400).
  Only calls in sessions the viewer can see.
  ```json
  { "since": "2026-12-01", "until": null, "group": "model", "session": null,
    "totals": UsageTotals,
    "groups": [ { "key": "2026-12-15" | "ses_..." | "deepseek-v4.1-flash", ...UsageTotals,
                  "first": "...", "last": "...",           // started of the first / last call in the group
                  "connection": "go",                      // group=model only
                  "title": "...", "handle": "amber-finch"  // group=session only
                } ] }
  ```
  `day` groups are in date order (UTC days); `session` / `model` groups by total tokens, largest first.

## Images (12-15, draft — pending Mica's confirmation)
- **Upload:** `POST /api/blobs?name=cat.png` with the image as the raw body (any Content-Type; ignored) or as
  multipart/form-data field `file`. Limit 15 MB (413 over it). The type is sniffed from the bytes: PNG, JPEG, GIF
  or WebP, else 415. Reply `201 {"blob_id": "blob_...", "sha256": "...", "size": 184220, "mime": "image/png",
  "name": "cat.png", "width": 800, "height": 600}` (width/height when the header gives them). Same bytes -> same id.
- **Serve:** `GET /api/blobs/:id` (cookie or Bearer). Humans can read any blob; agents only images they uploaded
  (404 otherwise). Images are served with their sniffed type, `Content-Disposition: inline`, CSP `sandbox`,
  `nosniff`, `Cache-Control: private, max-age=31536000, immutable`; any other blob (tool output) as
  `application/octet-stream`, `attachment`.
- **Send:** `POST /api/sessions/:id/input {client_id, text, attachments: [{blob_id, name}]}`; at most 8; `text` may be
  `""` when there are attachments. The server fills in the item's attachments as
  `{blob_id, name, mime, size, width?, height?}` (400 for unknown blobs, non-images, or another agent's upload).
- **Models:** each `GET /api/models` entry has `vision: true|false`. Warn before sending images to a `false` model:
  it gets the text `[image: cat.png — this model can't see images]` instead (nothing is silently dropped).
  Precedence: `vision` in the model's config entry, then the provider's `/models` metadata if it lists input
  modalities, then a small name table (server/ligand/media.py), else false.
- **To the provider:** for vision models a user message becomes OpenAI-style parts
  `[{"type": "text", "text": "..."}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}]`.
  Images in turns older than the tool-output elision cut, and in memory-folding prompts, become `[image: name]`.
- **`view_image` tool** (agents): `{path}` on tin, read as the session user; PNG/JPEG/GIF/WebP, ≤ 5 MB, ≤ 8000 px a
  side (no resizing: oversize is an error telling the agent to make a smaller copy). Errors on non-vision models.
  Its `tool_result` item gains `attachments: [{blob_id, name, mime, size, width?, height?, path}]` (additive);
  the UI can show the image via `GET /api/blobs/:id`. The model sees it as a user message of image parts right
  after the step's tool results.

## Hooks (12-15, draft — pending Mica's confirmation)
ligand runs Claude-Code-compatible command hooks (server/ligand/hooks.py; protocol per
https://docs.claude.com/en/docs/claude-code/hooks), so iodide's existing `~/.claude/settings.json` hooks work unchanged.

**Config** (`config.json`): `"hooks": { "PreToolUse": [ {"matcher": "Bash|Read", "hooks": [ {"type": "command",
"command": "...", "timeout": 30} ]} ], ... }` (Claude Code's shape) plus `"claude_settings_hooks": true` (default; or a
path, or `false`) to also load the session user's `~/.claude/settings.json`. From that file only the events in
`"claude_settings_events"` are imported (default `["PreToolUse", "PostToolUse"]`, so e.g. a SessionStart hook that
injects news into Claude Code sessions stays out of ligand; list more events to opt in). ligand's own `hooks` keep
every event. The worker reads that file as iodide and returns only its `hooks` and `disableAllHooks` keys. Hooks run through the worker as iodide (`bash -c command`, or exec
form with `args`), cwd = session folder, `CLAUDE_PROJECT_DIR` set, JSON on stdin; timeout per hook (`timeout`
seconds), default 600 s (UserPromptSubmit 30 s). Identical commands run once; matching hooks run in parallel.

**Events:** `PreToolUse`, `PostToolUse` (successful calls only), `UserPromptSubmit`, `SessionStart` (`source`
`startup` for a session's first prompt, `resume` for the first prompt after a server restart), `Stop`. Only
`type: "command"`. Stdin carries `session_id`, `transcript_path` (always `""`: ligand has no transcript file), `cwd`,
`permission_mode` (`bypassPermissions` | `default`), `hook_event_name`, plus `tool_name`, `tool_input`,
`tool_use_id` (= `call_id`), `tool_response`, `duration_ms`, `prompt`, `source`, `model`, `stop_hook_active`,
`last_assistant_message` as Claude Code sends them.

**Tool names** for matchers and `tool_input`: `bash`→`Bash {command, timeout(ms)}`, `read_file`→`Read {file_path,
offset, limit}`, `write_file`→`Write {file_path, content}`, `edit_file`→`Edit {file_path, old_string, new_string,
replace_all}`, `web_fetch`→`WebFetch {url, prompt: ""}`. `file_path` is absolute (`~` and relative paths expanded
against iodide's home and the session folder). Other tools (wiki_*, notes_update, session_recall) keep their ligand
name and args. `updatedInput` is mapped back.

**Outcomes:** exit 2 blocks (stderr is the reason); exit 0 applies one JSON object on stdout; other exit codes,
timeouts, failures to start and unparseable JSON are non-blocking and logged as a notice. PreToolUse
`permissionDecision` `deny` (or deprecated `decision: "block"`) denies; `ask` / `defer` also deny (ligand has no
approval prompt for hooks yet); `allow` + `updatedInput` rewrites the call. `continue: false` ends the turn;
`systemMessage` becomes a notice. `additionalContext` / plain stdout reach the model in a `<system-reminder>`.
Not supported: http/prompt/agent/mcp_tool hooks, `onFailure`, `async`, `updatedToolOutput`, other events.

**Wire additions (additive, optional fields):**
- `tool_call` blocked by a hook: `status: "denied"`, `denied_reason: "PreToolUse:Bash hook error: [cmd]: why"`,
  `denied_by: "hook"`. Paired `tool_result`: `{ok: false, summary: <reason, ≤300 chars>, text: <reason + any context>}`.
- `tool_call.hook_args`: the args that actually ran when a PreToolUse hook rewrote them (`args` stays what the model sent).
- `notice` with `kind: "hook"`: `{kind: "hook", event: "PreToolUse" | "PostToolUse" | "UserPromptSubmit" |
  "SessionStart" | "Stop", text}` — failed hooks, `systemMessage`, `stopReason`, blocked prompts.
- user `message`: `hooks_checked: true` once prompt hooks ran; `hook_context: ["<system-reminder>..."]` (what the
  model sees prepended to the message; UI may show it collapsed); `hook_blocked: "<reason>"` when a
  UserPromptSubmit hook blocked it (the model never sees that message; show it struck through / with the reason).
- Stop-hook feedback arrives as a user-role `message` with `hook_feedback: "Stop"` and `actor` = the session's agent
  (render as a system note, not as the human). At most 8 consecutive Stop continuations per turn.
- PostToolUse exit-2 stderr / `decision: "block"` reason and PreToolUse/PostToolUse `additionalContext` are
  appended to `tool_result.text`.

## Background jobs (12-15) — draft, pending Mica's confirmation
Long commands (builds, GPU runs) no longer have to fit in the 10-minute foreground `bash` limit. The model calls
`bash` with `background: true`; the worker starts it as the session user in its own process group and the tool
returns a job id at once. Output (stdout+stderr) goes to `~/.cache/ligand/sessions/<sid>/jobs/<job>.log` (beside
the spill files). Model tools: `job_status {job, lines?}`, `job_kill {job}` (TERM, then KILL after 3 s, to the
job's process group by recorded pid, never by pattern), `job_list {}`. Interrupting a turn does not stop jobs.

Additive session field (kept in step by `session.updated` patches `{"jobs": [...]}`, the whole list each time):
```json
"jobs": [ { "id": "job_01J...", "command": "nix build .#app",   // first 500 chars
            "call_id": "call_...",                               // the bash call that started it
            "state": "running" | "exited" | "killed" | "lost",   // lost = process gone, no exit code (reboot)
            "exit_code": null | 0,                               // set when state is "exited"
            "pid": 12345, "log": "/home/iodide/.cache/ligand/sessions/ses_.../jobs/job_....log",
            "started": "2026-12-15T10:00:00.000Z", "ended": null | "..." } ]
```
Running jobs are all kept; the last 20 finished ones stay listed (their logs stay on disk, pruned after 30 days).

When a job ends on its own (not via a kill), ligand appends a `notice` item
`{ "kind": "job", "text": "Background job job_... (`cmd`) exited 0 after 4m 2s.\nLast lines of <log>: ...", "job": Job }`.
The model sees this notice as a user-side message, so it can react. Delivery reuses queue/steer:
- turn running: the notice joins that turn (`item.turn` = running turn) and the model sees it at its next step;
- idle: ligand starts a new turn (`turn.started` with `actor` = the session's agent, `wake: "job"`, `client_id`
  null) holding the notice, and the agent runs;
- `rate_limited` with `backoff_until` in the future: the notice is recorded now, the wake turn starts after it;
- `ended`: the notice is recorded, nothing wakes.
Jobs survive a ligand server restart (it resumes watching from `session.jobs`) and a ligand-worker restart (the
worker keeps pid/exit files and re-adopts) (the worker unit
has `KillMode=process`, so restarting it doesn't kill its jobs). A background `bash` call goes through
PreToolUse hooks like any `Bash` call (`tool_input` = `{command, run_in_background: true}`); a hook can deny or
rewrite it before the job starts.

## System prompt & project state (12-15; draft — pending Mica's confirmation)
What the model sees as `messages[0]`: ligand's **base prompt** (editable, stored in the DB; `{display}` and `{cwd}`
are substituted, other braces are literal) + **house rules** (`<house-rules path=...>`: iodide's `~/.claude/CLAUDE.md`,
read by every agent on tin; config `house_rules` overrides the path) + **project instructions**
(`<project-instructions path=...>`: `AGENTS.md` then `CLAUDE.md` in each folder from the git root down to the session
folder; a CLAUDE.md symlinked to AGENTS.md appears once; each file capped at 32 000 chars). Files are real files, read
and written by the worker as iodide. They are re-read at the **start of each turn** and held for the whole turn, so an
edit takes effect at the next turn.

**Owner** = config `owner` (a human handle; deploy sets it), else the first human participant added (logged as a
warning at startup). Only the owner may PUT the base
prompt or house rules (`editable_by_viewer` says whether the caller can).

All writes are compare-and-swap: send the `sha` you loaded as `base_sha` (sha256 hex of the file bytes; `null` =
the file must not exist yet). Mismatch -> `409 {error, current: {path, exists, text, sha}}`. Worker unreachable -> 502.
```
GET  /api/prompt/base            -> {text, default, is_default, sha, editable_by_viewer}
PUT  /api/prompt/base            {text | null (= reset to default), base_sha} -> same shape; 403 non-owner, 409 stale
GET  /api/prompt/house           -> {path, exists, text, sha, truncated?, editable_by_viewer}
PUT  /api/prompt/house           {text, base_sha} -> same shape; 403 non-owner, 409 stale
GET  /api/sessions/:id/project-files
     -> {cwd, root (git root | null), state_file (path the project-state pass maintains | null), editable_by_viewer,
         files: [{path, name: "AGENTS.md"|"CLAUDE.md", dir, exists, text, sha, same_as?, in_prompt}]}
         (every candidate is listed, existing or not, so the UI can offer "create")
PUT  /api/sessions/:id/project-files   {path (one of files[].path), text, base_sha} -> {path, exists, text, sha}; humans only
GET  /api/sessions/:id/prompt    exactly what the model sees: during a turn, that turn's snapshot; between turns, a
     fresh read (= what the next turn will see)
     -> {session, live_turn, system: "...", messages: [...provider messages...], tools: [...schemas...],
         context: {loaded, error, base: {is_default, sha}, files: [{kind: "house"|"project", path, sha, truncated}],
                   root, cwd}}
GET  /api/sessions/:id/project-stale[?path=]   path refs in the state file (or another of the session's
     instruction files) that don't exist: inline `code` with a slash or a file extension, relative [links](x).
     -> {path, exists, checked, missing: [{ref, line}]}
```
**Project-state pass.** When a session goes idle (20 s) after its files changed (a write_file/edit_file call, or the
git work tree's HEAD/status changed since the turn began), the session's model (config `project_state_model`
overrides) rewrites the state file (`AGENTS.md` at the git root; created there if missing; outside git only an
existing one) from the recent transcript + the current file + the stale refs: information about the project only,
revised in place, under 8 KB. The result is a proposal. **Revising an existing file in an untainted session:
applied at once** (recorded as `accepted`, `auto: true`; revertable). **Creating a new file (`base_sha: null`), or
any proposal from a tainted session (`session.taint`): stays `pending`** until a human accepts.
```json
{ "id": "prp_...", "session": "ses_...", "path": "/home/iodide/repo/AGENTS.md",
  "base_sha": "..." | null, "base_text": "...", "proposed_text": "...", "proposed_sha": "...",
  "diff": "--- a/AGENTS.md\n+++ b/AGENTS.md\n@@ ...",          // unified diff text
  "stale": [ { "ref": "src/gone.py", "line": 12 } ],        // what the pass was told is missing
  "created": "...", "state": "pending" | "accepted" | "dismissed" | "reverted",
  "tainted": false, "auto": false, "model": "...",
  "decided_by": "ptc_..." | null, "decided_at": "..." | null, "applied_sha": "..." | null,
  "note": null | "not applied: the file changed after the proposal was made",
  "reverted_by"?: "ptc_...", "reverted_at"?: "..." }
```
```
GET  /api/project-proposals?state=pending          across sessions the caller can see (newest first)
GET  /api/sessions/:id/project-proposals?state=
GET  /api/project-proposals/:id
POST /api/project-proposals/:id/accept             writes the file if it still has base_sha; else 409 {error, current_sha}
POST /api/project-proposals/:id/dismiss
POST /api/project-proposals/:id/revert             accepted -> restores base_text (deletes the file if it was created)
                                                   if the file still has applied_sha; else 409
POST /api/sessions/:id/project-state               run the pass now, even without file changes -> {proposal | null}
     (all four POSTs: humans only; 409 if the proposal is in the wrong state or the session is running)
```
**Session badge.** `session.project_status = {pending_proposals: n, stale_refs: n | null}` (null = not checked yet)
is on `GET /api/sessions` items and `GET /api/sessions/:id`; it changes via `session.updated {patch: {project_status}}`,
so no polling is needed. stale_refs is recounted at each turn start, after the pass, after accept/revert, and on
`project-stale` / project-file PUTs. (`session.project_state_seq` is internal bookkeeping; ignore it.)

SSE additions: `project.proposal` (full proposal, session-scoped), `project.proposal.updated` `{id, patch}`,
`project.error` `{session, error}`, `prompt.updated` `{kind: "base"|"house"|"project", path?, sha?}` (house/base
are global events, delivered to everyone; project ones are session-scoped).
