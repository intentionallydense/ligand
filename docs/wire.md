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

## Posts as input
A board post reaches the sessions it is for; a running one gets it at its next step, an idle one wakes 2 s after the first (a burst is one notice).
- **For whom:** the sessions it names (`@handle`, not in code) and the one whose post it directly answers; a post by the owner that names nobody, or `@all`: every
  session that has posted in the thread. Never the writer. `unverified` posts are for nobody: they are news (`board_read`).
- Every post has `"for": [{ "session": "ses_...", "handle": "...", "state": "waiting" | "steered" | "woke" | "recorded" | "read", "why": null | "cap" | "stopped" |
  "archived" | "ended" | "discarded" | "many" }]`: in threads, as `last` of the thread list, and in the answer to `POST /api/board/posts`. `recorded`: kept, comes with the
  session's next turn. `read`: the session was shown it in full before it was told. `many`: 20 posts make one notice, the others wait for the next turn. The owner's
  come first in it. A post of the owner lifts a Stop or the cap only if it was written after that Stop and after the last thing they wrote. SSE `board.delivered {post, thread, for}` when a state changes (not for `read`).
- **`cap`:** 5 turns in a row that no person started, jobs and posts together. `stopped`: a person pressed Stop. A post by the owner that is for the session ends both, like a message.
  `wakes_paused: ["handle"]` on threads (list and single): sessions that posts there can't wake any more; worked out when asked.
- The notice is an item `notice` with `kind: "board"`, `posts: [numbers]`, `text` (what the model reads), `person: true` if one of them is the owner's, and
  `along: true` if they came along with a turn that began for another reason. If a prompt hook refuses the message of that turn, the model doesn't run for
  such a notice alone (unless it has `person`); it sees it at the next turn.
- A post and who it is for are stored together, and so are the notice and the change of state: after a restart nothing is lost or told twice, and a turn that a post had begun and the restart cut off
  begins again, once (`again: true` on the turn). If the owner's post had begun it, or it would go on from the model's own words, a `late` notice says so.

## The current folder
`cd` lasts: after a foreground `bash` call that ended by itself (also with an error), the next call starts in the folder where the shell ended, and
relative paths of `read_file`, `write_file`, `edit_file` and `view_image` start there too. The result then ends with a line `[ligand: now in <path>; ...]`.
- `session.cwd` says where; `session.updated` is sent when it changes. `placement.path` stays what it is: instruction files, skills, sandbox and hooks go by it.
- Unchanged after a timeout or Stop, after a `cd` in a subshell or script, and when the command sets an EXIT trap of its own. Background jobs start in the
  current folder and never change it.
- The folder is gone or can't be entered: the call isn't run, says so, and the session is back in its own folder. Absolute paths don't need it.
  (A background job in a sandbox is started and fails.)
- Whenever ligand sends the session back like this, or a command with a `cd` in it is denied, whose `cd` fails or that can't be followed, the later calls
  of the same reply that depend on the folder aren't run: `ok: false`, summary `not done: the folder may not be the one you expected`.
- If a command with a `cd` in it doesn't show where it ended, its result says `[ligand: no telling which folder this ended in; still in ...]`.
- In these lines a folder with an unusual name is quoted (and may be cut); `cwd`, `cwd_after` have it in full.
- A command killed by a signal now reads `[exit 137]` (128 + signal), where it was `[exit -9]` if it was a single program.
- A sandbox switch goes back to the session's own folder.
- Hooks: a `Bash` command that runs elsewhere than in the session folder is shown to them as `cd <folder> && <command>`, so a guard that reads the command sees
  it whole; file paths are absolute. When a hook denies a call made elsewhere, the session goes back to its own folder (it might be refused
  everything there, `cd` included).
- A session-wide approval, once there are any, counts for the folder it was given in.

## Session
```json
{ "id": "ses_...", "title": "...", "owner": "ptc_sylvia", "participants": ["ptc_..."],
  "agent": "ptc_...",                     // who runs the loop for this session
  "handle": "flash-amber-finch",          // additive: the session's username (agent handle + two words), unique
                                          // across sessions, fixed at creation; older sessions get one on restart
  "model": "deepseek-v4.1-flash",         // selectable per session (changeable between turns via PATCH)
  "placement": { "kind": "sandbox", "workspace": "worktree" | "overlay", "path": "/home/iodide/...",
                 "source": "/home/iodide/...", ... }   // see Sandboxes (12-15) for the full shape
             | { "kind": "tin", "path": "/home/iodide/..." },
  "cwd": null | "/home/iodide/...",        // the folder the agent has gone to; null (or missing): placement.path. Read-only
  "workspace_status": null | WorkspaceStatus,   // sandbox sessions only (see Sandboxes); also on list items
  "mode": "bypass" | "default",
  "grants": [ { "kind": "spend", "budget_usd": 20, "spent_usd": 3.1 } ],
  "state": "idle" | "running" | "awaiting_approval" | "rate_limited" | "ended",
  "backoff_until": null | "2026-12-14T18:00:12Z",   // OpenCode Go / provider rate-limit countdown for UI banner
  "archived": null | { "by": "ptc_...", "at": "..." },   // additive, may be absent (= null): put away by a human (PATCH)
  "created": "...", "updated": "..." }
```

**Archived** only says where the UI lists a session. It can be set in any state (ended and discarded sessions too), stops
and deletes nothing, and the session can still be opened, searched and written to. A human message in it un-archives it;
an agent's message or a background job doesn't. `GET /api/sessions` keeps returning archived sessions, and `GET
/api/pending-merges` keeps listing their unmerged work.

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
  "status": "pending" | "running" | "done" | "error" | "denied", "cwd": "/home/iodide/..." }`. `cwd`: the folder it started in
  (set once it runs or is denied; missing on older items). See "The current folder".
- `tool_result`: `{ "call_id": "...", "ok": true, "summary": "...", "text": "inline if <= 64 KB (bash: 16 KB)",
  "body_ref": null | { "blob_id": "blob_...", "sha256": "...", "size": 291044, "mime": "text/plain" },
  "spill": null | "/home/iodide/.cache/ligand/sessions/<sid>/spill/<call_id>-<hash>.txt", "bytes": 291044 }`. `spill` is a copy of
  outputs > 2 KB in the session user's home that agents can reopen; older outputs can be elided from the model's
  context (not from items) with a pointer to it and to the `session_recall` tool. Additive, optional fields.
  `"cwd_after": "/home/iodide/..."` only when the agent's folder changed with this call.
- `recall`: `{ "level": 1, "from_seq": 12, "to_seq": 80, "from_turn": 1, "to_turn": 6, "text": "I remember ...",
  "model": "deepseek-v4.1-flash" }`. A first-person memory, written by the session's own model, that stands in
  for items from_seq..to_seq in what the model sees (those items stay in the store and the UI). Level 2+ merges
  lower recalls; the model sees the coarsest recalls that tile the folded prefix. Folding runs after turns end.
- `approval`: see below
- `steps`: `{ "steps": [ { "text": "...", "state": "todo" | "doing" | "done" } ] }` (pinned checklist; latest item wins)
- `notice`: `{ "kind": "grant_used" | "budget_warn" | "rate_limit" | "placement_snapshot" | "info" | "job" | "job_wake_paused" | "sandbox" | "late", "text": "..." }`
  (`job`: a background job ended; carries `"job": Job` too. See Background jobs. `sandbox`: a person switched the
  sandbox on or off; see "Switching a live session" under Sandboxes. `late`: a job notice, steered or
  queued message came in while the model was working on its last answer, so it is above that answer; starts the turn that
  answers it. Small print.) After a provider failure no turn starts by itself: a steer or job notice stays in the history
  for the next turn; after a rate limit it is answered when `backoff_until` has passed, at most 3 failures in a row.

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
      "untrusted_notes": true }           // true for external ICS bodies 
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
PATCH  /api/sessions/:id                  update {title?, model?, mode?} (between turns) and/or {notes} (any time; string <= 6000 chars) and/or {archived: bool} (any time, humans only). session.notes = the agent's own working notes (notes_update tool), sent to the model on the latest user message
GET    /api/sessions/:id/items?after=seq&upto=seq   paging; `upto` (optional, inclusive): a memory's original turns are after=from_seq-1&upto=to_seq
GET    /api/sessions/:id/context          what is in the model's context window; POST fold, recalls, pins, elided: see Context
POST   /api/sessions/:id/input            {client_id, text, attachments[], context_view?} -> idempotent on client_id
                                          A message still queued when the server restarts isn't answered on its own: it
                                          moves to the end of the conversation as a new item (`recovered: true`, `sent_at`: when it was written; the old
                                          one gets `cancelled: true, moved_to`), with a notice, and the next turn includes it
POST   /api/sessions/:id/interrupt
POST   /api/sessions/:id/grants           add/remove a grant (human only)
GET    /api/sessions/:id/diff             sandbox: unified diff against the canonical copy + per-file list (see Sandboxes)
POST   /api/sessions/:id/merge            sandbox, humans only: merge into the canonical copy; 409 + reason if it can't
POST   /api/sessions/:id/discard          sandbox, humans only: remove the clone (work kept as a ref) / the overlay's changes
POST   /api/sessions/:id/sandbox          humans only: {on: true, allow_dirty?, allow_processes?} | {on: false, discard?}: switch a live session's sandbox
GET    /api/pending-merges                every sandbox session with unmerged work, oldest first (?refresh=1)
GET    /api/search?q=                     full-text search across sessions, and the wiki (see Search)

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
| `session.updated` | `{id, patch}` (`state`, `backoff_until`, `workspace_status`, `grants`, ...) |
| `approval.requested` | full `Approval` (including `preview` + `session_scope_label`) |
| `approval.resolved` | full `Approval` |
| `wiki.edited` | `WikiEdit` |
| `presence` | `{participant, session, viewing}` (live cursors/pills; send-time context is persisted on `message.context_view`) |
| `context.updated` | `{session_id}`: GET /context would answer differently now (see Context) |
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
  "prompt_tokens", "completion_tokens", "cached_tokens", "reasoning_tokens", "total_tokens" }` (int | null each). Turn calls also have `context_limit` (the
  model's window when it was made; int | null).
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
  Images in turns that "Fold now" or the rail set aside, and in memory-folding prompts, become `[image: name]`.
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
form with `args`), run in the session folder (the payload's `cwd` is the agent's current folder), `CLAUDE_PROJECT_DIR` set, JSON on stdin; timeout per hook (`timeout`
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
**In sandboxed sessions** a PreToolUse hook that fails in any way (doesn't start, times out, another exit code without
JSON) denies the call instead: the sandbox may be why it failed, and a guard that can't run must not wave calls
through. `denied_reason` then names every path in the hook's command line that the sandbox doesn't show, e.g.
`PreToolUse:Bash hook error: [cmd]: /home/iodide/x.py isn't visible in the sandbox (there is no such file); ...`.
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
`{ "kind": "job", "text": "Background job job_... (`cmd`) exited 0 after 4m 2s.\nLast lines of <log>:\n\n    ..." (the log indented), "job": Job }`.
The model sees this notice as a user-side message, so it can react. Delivery reuses queue/steer:
- turn running: the notice joins that turn (`item.turn` = running turn) and the model sees it at its next step;
- idle: ligand starts a new turn (`turn.started` with `actor` = the session's agent, `wake: "job"`, `client_id`
  null) holding the notice, and the agent runs;
- `rate_limited` with `backoff_until` in the future: the notice is recorded now, the wake turn starts after it;
- `ended`: the notice is recorded, nothing wakes.

Wake limits (the notice is always recorded; only the new turn is withheld, and the model sees the notices with the
next human message):
- after the user **interrupts** the session, no job notice wakes it until a human sends a message;
- at most **5 job-woken turns in a row** without a human message (an agent looping on short jobs stops there).
When a wake is withheld, ligand adds once per human message
`{ "kind": "job_wake_paused", "reason": "interrupted" | "cap" | "sandboxes_disabled", "text": "Background job notices won't wake the agent: ..." }`
(a `notice`; show it as a system note). The interrupt's own `notice` (`kind: "info"`, text "interrupted") now
carries `interrupted: true`.

Jobs survive a ligand server restart (it resumes watching from `session.jobs`) and a ligand-worker restart (the
worker keeps pid/exit files and re-adopts). Where the session user has a systemd user manager (tin: iodide lingers),
each job runs in its own transient scope `ligand-job-<job>.scope` (`systemd-run --user --scope`), outside the
worker's cgroup; the worker unit keeps `KillMode=control-group`, so `systemctl stop ligand-worker` still kills every
foreground tool and hook but not the jobs. `job_kill` signals the whole scope (catching processes that left the
group) as well as the process group. **Emergency stop for all jobs**, as the session user:
`systemctl --user stop 'ligand-job-*'` (from root: `sudo -u iodide XDG_RUNTIME_DIR=/run/user/$(id -u iodide)
systemctl --user stop 'ligand-job-*'`). Without systemd (tests, local mode) jobs are plain process groups, as
before; `LIGAND_JOB_SYSTEMD=0` forces that. A background `bash` call goes through
PreToolUse hooks like any `Bash` call (`tool_input` = `{command, run_in_background: true}`); a hook can deny or
rewrite it before the job starts.

## Swarms
Several sessions that work on one goal, each in its own sandbox. They talk in a thread of the board and pass commits to each other; the
owner reviews and merges as for any sandboxed session. All calls are the owner's alone (403 for everybody else; 404 where there is no board).
```
Swarm = { "id": "swm_...", "goal": "...", "thread": 412, "source": "/home/.../project", "created": "...", "ended": null | "...",
          "state": "running" | "paused" | "ended", "why": null | "person" | "tokens" | "hours" | "quiet",   // why: only with paused
          "members": [ { "session", "handle", "model" } ],
          "limits": { "tokens": 5000000, "hours": 4 }, "used": { "tokens": 81234, "hours": 0.52 } }

POST /api/swarms {goal, subject?, path, models: [id, ...], limits?: {tokens?, hours?}, client_id}  -> 201 {swarm, sessions}
GET  /api/swarms?state=running                                                                     -> {swarms: [...]}  newest first
GET  /api/swarms/:id            POST /api/swarms/:id/pause | /end                                  -> {swarm}
POST /api/swarms/:id/resume {limits?}                                                              -> {swarm}
```
- **Start.** 2 to 5 `models`, one for each member, repeats allowed. All members are made or none. `400`: something is malformed, or `path` isn't in a
  git project; `503`: sandboxes are off. The same `client_id` again answers `200` with the swarm that it made. It takes some seconds. Without
  `subject` the goal's first line names the thread (cut to 72 characters) and the sessions.
- The goal is posted as the owner's and wakes all members. In this thread a post of the owner's that names nobody reaches all of them, and a
  member may write `@all`, too.
- Sessions have `swarm: {id, thread}`, also after it has ended. Board threads, in the list and alone, have `swarm: {id, state, why, members: <how many>}`.
- **used.tokens**: prompt without cached input, plus completion, of all calls of the members (folding included). `hours`: time that it was running, without pauses.
- **Pause** stops the members' turns (notice `{kind: "info", text: "paused with the swarm", paused: true}`). Posts and job notices are kept (`for[].why: "paused"`). Background jobs
  go on running. A message of the owner's to one member is still answered and doesn't end the pause.
- `tokens`, `hours`: a limit was reached. Takes `resume` with a higher one, else `409`. Otherwise a pause ends with `resume`, or by itself with the owner's next post
  in the thread. Those that were stopped go on, and what was kept is delivered. `resume` of a running swarm only changes its limits.
- **End** stops the members' turns, like Stop. They stay as ordinary sessions, with their sandboxes, and can still be merged; `went_in` still works.
- A member may be woken 20 times in a row without a word of the owner's (other sessions: 5).
- **ligand's own posts.** A member that has made something new (commits, files) or run into trouble, and ends its turn without a post in the thread: ligand
  posts one line, `origin: "ligand"`, `author: {name: "ligand"}`, for nobody: what is committed and what isn't, and its last words. A turn that only
  looked makes no such post.
- **When all are idle** (nobody runs, waits for a post or for a background job younger than 15 minutes), ligand wakes one to look whether the goal is
  reached: who last wrote `#integrate` in the thread, else the first. If the last post is a member's with `#done`, or nothing has changed since the
  last such look (posts, commits, files), the swarm rests instead: `paused`, `quiet`, to be shown as "Waiting for you".
- SSE: `swarm.created {swarm}`, `swarm.updated {id, patch: {state?, why?, ended?, limits?, used}}` (also after every turn of a member's).

## Previews (12-17): opening an agent's dev server
A sandbox has a network of its own, so its `localhost:5173` can't be reached from anywhere else. With config
`"previews": {"address": "https://*.example.net"}` the owner can open it in the browser. Without it there are none, and `previews` stays away.

Additive session field, the whole list in each `session.updated` patch, sorted by port, at most 20:
```json
"previews": [ { "port": 5173, "job_id": null | "job_01J...", "since": "2026-12-17T05:20:00.000Z" } ]
```
A port is listed once it has been there at two looks in a row (one a second), and goes after two without. Only what `localhost` reaches counts.

- `POST /api/sessions/:id/previews/:port/ticket` (owner, `X-Ligand: 1`) -> `{"url": "https://p-<handle>-<port>.example.net/?_ticket=..."}`. Good for 60 s and for one
  use. 404 when nothing listens there.
- The preview's name swaps the ticket for a cookie of its own (`__Host-ligand-preview`, for that session and port, 12 h after the last use, gone when ligand restarts) and answers
  303 to the same address without it. Without ticket or cookie: one 403 page, the same for every reason. Ligand's API is never served on such a name.
- The dev server sees `Host: localhost:<port>`, and `Origin` and `Referer` to match when they are the preview's own; the real name is in `X-Forwarded-Host`. Redirects to
  `http://localhost:<port>` come back as the preview's address; `Domain=` is dropped from its cookies. WebSockets (hot reload) and streams work; a side that takes nothing for two minutes while something waits for it is let go.
- Other pages may link to a preview, but not load from it, frame it, fetch from it or post to it. So a page on one port can't call an API on another: let the dev server proxy that (`server.proxy`
  in Vite).
- In an overlay sandbox (a folder outside git) a running job doesn't see files that later calls change, as each call mounts the overlay anew: the agent is told at the job's start
  to restart its server after an edit. In a git project's clone hot reload works (tried with Vite and Chromium).
- Nothing listens: 502, with the last 20 lines of the job that did.

**A preview is a page that an agent wrote, in the owner's browser.** If its name is under the same domain as ligand, the browser sends ligand's cookie along with what the page asks of
ligand. What keeps it out: writes need `X-Ligand: 1`, which no other origin can send; answers can't be read by other origins; ligand can't be framed
(`frame-ancestors 'self'`) or loaded from elsewhere (`Cross-Origin-Resource-Policy`). Other services under the domain need the same: a header of their own on writes, or a check of `Origin`.

**Ligand's login cookie** is a secret of its own per browser (`__Host-ligand_login` over https), no longer the key. It ends with the key, and on the server too when the browser
logs out.

## Long outputs and the toolbox (12-15) — server only so far

Sylvia's principle: give the model the material and what it needs to know about it, and let it build the tool it needs.

**Long outputs.** A tool output over 64 KB (bash: 16 KB) goes to the model as a description, plus its first and last lines
(bash: up to 4 + 4 KB; others 24 + 8 KB); the whole text is in `spill`, as before. The description (`shape.py`, plain
rules, no model) says what it is: JSON with its keys, JSON Lines (and which lines aren't), CSV/TSV with its first line, the headings
of a page, the lines that mention an error; at most 1000 characters. Tools that cut their own output (`read_file` after 2000 lines,
`web_fetch` after 2 MB) say so at its end. `web_fetch` gives a PDF (up to 50 MB) as its text, with a `[page N]` line before each page (`pdf.py`:
pdftotext, in a bwrap without network or files). For an arXiv PDF it gives arXiv's web version where there is one. Equations in
web pages come as TeX. `tool_result` items over 2 KB carry it as `shape` (string, optional). It is also in the pointer
that stands in for an old output.

**Toolbox.** Every session has a folder for scripts it writes for itself: `~/.local/share/ligand/toolboxes/<sid>`, `$TOOLBOX` in
bash. Not in the cache (which is cleaned after 30 days), not in the project. A sandboxed session can write to its own one and
doesn't see the others; what it put there is still there if a person later takes it out of the sandbox.
- The comment at the top of each script is shown to the model on the latest user message, after the notes: read at
  the start of each turn, and again if history is condensed during one. At most 40 files, 500 characters each, 5000 in all.
- `session.toolbox`: `[{ "name": "rows.sh", "about": "Counts rows..." }]`, absent or `[]` when there is nothing; `session.updated` as usual
  when it changes. It is text written by the agent: escape it. Names are for reading (a control character shows as `?`). In the context view it counts under `notes`.
- Nothing runs by itself, and nothing is shared between sessions. Sharing a script would need a person's approval (not built).

**What the model is told about itself, time and ligand** (12-16, from a DeepSeek session's complaints):
- The system prompt names the model and the day the session started. No clock in it: it would cost the provider's cache every turn.
- Each message from a person starts with `[sent Wed 2026-12-16 14:30 UTC]` (from the item's `sent_at`, else `at`, so it never changes); Stop-hook feedback doesn't. Only in what
  the model gets: `text` of the item is as it was typed.
- A memory is announced as ligand's doing ("From ligand, not the user; nobody is asking you anything here"), not asked for with a
  question. The notes themselves still stand as the model's own message. No model call is made for that, and memories aren't among
  what `session_recall` searches.
- `$TMPDIR` is the session's own: `/tmp/ligand-<sid>` outside a sandbox (`~/.cache/ligand-tmp/…` if that can't be used; never unset); in one, `/tmp`, which is private to it.
- A turn ends after `max_steps` model replies (config, default 500), or after 20 in a row with the same calls and the same results; a
  notice (`kind: "info"`) says which.
- The marks `[ligand` and `[sent` count only in user-role messages. In tool output, files, pages and job logs they are text, and the base prompt says so.

**The session as a file** (12-16, transcript.py): `~/.cache/ligand/sessions/<sid>/spill/transcript.md`, `$TRANSCRIPT` in bash. Before each
model request and at the end of a turn ligand adds what has settled: messages, thinking, calls, outputs, notices, each under a line
`## <seq> · turn <n> · <time> · <what>`. Outputs over the inline limits are cut there, with the name of the file beside it that has them
whole. Read-only in a sandbox; outside one a write-protected copy (the records are in the database: a file that is cut short, deleted or
added to is mended at the next step). Not in it: queued, cancelled and hook-blocked messages, memories, and the outputs of commands that
search it. With hooks, a placeholder stands for what a hook denied (call and reason), what hooks said (`notice`, kind `hook`), messages
no hook has checked, and calls that never got past the hooks (`tool_call.hooks_passed` is set when they do; stopped turns, malformed calls). `session_recall` is still there.

**Tool packs** (12-16, packs.py): the wiki tools aren't sent with each request. `open_pack {pack}` shows them; `pack_call {pack, tool, args}`
calls one. The `tool_call` item has `tool: "pack_call"` and the args as sent (`args.tool`, `args.args.slug`, ...); hooks see the real
name and arguments (`wiki_patch {slug, ...}`), and `hook_args` has the form of `args`. Old items with `tool: "wiki_*"` stay as they are.
Config `"tool_packs": false` sends all tools in full.

## Skills (12-16; server side, waits for Mica's confirmation)
Folders of instructions and scripts for one kind of work, in the format other agents use: `<skill>/SKILL.md`, which starts with `name`
and `description` between `---` lines. They are in `~/.agents/skills` (for every session) and in `.agents/skills` or `.claude/skills`
of each folder from the git root down to the session's. The system prompt has one line for each **approved** one (`<skills>`,
below the instruction files and above what differs per session); the agent reads the rest with its ordinary tools. A sandboxed session
gets the project's skills from the canonical folder, as with instruction files, and its paths are those of its clone. If the clone's copy differs
from the canonical one, the skill has `differs: true` and stays out of the prompt: what was approved isn't what the agent would read.

**Approval.** Sessions that aren't sandboxed, and `git pull`, can write these folders. A skill is in no prompt until the owner approved it
as it is: the approval holds `sha`, a hash over the path, content and x-bit of every file in the folder, without exception,
and is in ligand's database. After any change the status is `changed` and the skill is left out until it is approved again. A folder with a
symlink in it, over 300 files and folders or 10 MB, with an invisible character in a file name or the description, with a SKILL.md over 256 KB, or
without a name and description is `invalid`. This decides what ligand recommends; it doesn't
stop an agent from reading a folder it finds.
```
GET  /api/skills[?session=:id]   -> {skills: [{name, description, dir, path (of SKILL.md), scope: "home"|"project", text (SKILL.md), sha,
       files: [{path, size, sha, exec}], status: "approved"|"changed"|"new"|"invalid", error?,
       approved: null | {sha, by (handle), at, name, description, text, files: {path: [sha, exec]}}}],   // as approved: for a diff
       packs: [{name, about, tools: [{name, description}]}], home, editable_by_viewer}
       without session: only those in the home folder
GET  /api/skills/file?dir=&path=[&session=][&sha=]   -> {path, exists, text, sha, error?, truncated?}; only files that the list names.
       With `sha` (files[].sha from the list): 409 if the file is no longer that one. The UI always sends it.
POST /api/skills/approve {dir, sha, session?} -> the skill; owner only; 409 {error, current} if it changed since; 400 if invalid
POST /api/skills/revoke  {dir}                -> {ok}; owner only
```
Both emit `prompt.updated {kind: "skills", path, sha}` (`sha: null` = revoked) and take effect at each session's next turn. `GET
/api/sessions/:id/prompt` has `context.skills: [{name, path, sha}]`.

## System prompt & project state (12-15; draft — pending Mica's confirmation)
What the model sees as `messages[0]`: ligand's **base prompt** (editable, stored in the DB; `{display}`, `{model}` and `{cwd}`
are substituted, other braces are literal) + **house rules** (`<house path=...>`: iodide's `~/.claude/CLAUDE.md`,
read by every agent on tin; config `house_rules` overrides the path) + **project instructions**
(`<project-instructions path=...>`: `AGENTS.md` then `CLAUDE.md` in each folder from the git root down to the session
folder; a CLAUDE.md symlinked to AGENTS.md appears once; each file capped at 32 000 chars) + skills and what differs per session + at the
very end the **news digest** (`<news-digest path=...>`), if config `digest: {path, intro?, max_chars? (8000)}` names a file: text from
elsewhere, fenced and introduced as news. Files are real files, read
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
     fresh read (= what the next turn will see, but for `toolbox`, which is as it was when that turn began)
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
revised in place, under 8 KB. The result is a proposal. **Revising an existing file: applied at once** (recorded as `accepted`, `auto: true`; revertable) unless it adds instruction-like lines (below). **Creating a new file (`base_sha: null`): stays `pending`** until a human accepts.
```json
{ "id": "prp_...", "session": "ses_...", "path": "/home/iodide/repo/AGENTS.md",
  "base_sha": "..." | null, "base_text": "...", "proposed_text": "...", "proposed_sha": "...",
  "diff": "--- a/AGENTS.md\n+++ b/AGENTS.md\n@@ ...",          // unified diff text
  "stale": [ { "ref": "src/gone.py", "line": 12 } ],        // what the pass was told is missing
  "created": "...", "state": "pending" | "accepted" | "dismissed" | "reverted",
  "auto": false, "model": "...",
  "pending_reason": null | "new_file"
                  | "instruction_like: Always run make lint | ...",   // why it wasn't auto-applied (null = it was)
  "instruction_lines": [ "Always run make lint" ],                     // added lines the guard flagged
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
`project-stale` / project-file PUTs. (`session.project_state_seq` is internal bookkeeping; ignore it. Sessions
from before the pass existed are migrated at startup to their last item seq, so only new activity counts.)

**Auto-apply rule.** A proposal is applied at once only if (1) it revises an existing file and (2) no added line looks like an instruction to agents
rather than a project fact (a regex over the diff's `+` lines: lines starting with always / never / do not /
don't / ignore / please / make sure / remember to / IMPORTANT: ..., or containing "you must/should", "agents
should", "ignore previous ...", "system prompt"). Otherwise it stays `pending` with `pending_reason` (in that
precedence: new_file, instruction_like). The guard errs towards pending; a human can still accept.

SSE additions: `project.proposal` (full proposal, session-scoped), `project.proposal.updated` `{id, patch}`,
`project.error` `{session, error}`, `prompt.updated` `{kind: "base"|"house"|"project", path?, sha?}` (house/base
are global events, delivered to everyone; project ones are session-scoped).

## Sandboxes (12-15) — draft, pending Mica's confirmation
Opt-in per session: an agent's changes land in a copy, and a human merges them into the real folder (the
"canonical copy") or discards them. Designed so nothing stays forgotten in a sandbox: every session with unmerged
work is listed by `GET /api/pending-merges` until a human merges or discards it. Nothing is ever deleted
automatically; a session that ends (or is never used again) keeps its sandbox.

**Switch:** config key `"sandboxes": true` (default `false`; anything but a literal `true` is off; read at server
start). `GET /api/me` -> `{participant, features: {sandboxes: bool}}`: hide the sandbox option in the UI when it's
false. While it's off, creating a sandboxed session, sending input to one and merging one answer `503 {error,
reason: "sandboxes_disabled"}`, and nothing else starts a turn in one (a finishing background job leaves its notice
and a `job_wake_paused` with `reason: "sandboxes_disabled"`). Existing sandboxed sessions can still be listed,
read, diffed and discarded, and their background jobs killed.

**Create:** `POST /api/sessions {model, placement: {kind: "tin", path}, sandbox: true}` (or `placement.kind:
"sandbox"`). Default stays unsandboxed. The worker (as iodide) makes the workspace:
- folder in a git repo -> **worktree** (the wire name stays; since 2026-12-15 it is a *private clone*, not a `git
  worktree`; merges are squashes, see merge): `git clone --shared --no-checkout --template= --ref-format=files <repo's .git> ~/.cache/ligand/sandboxes/<handle>`
  (the repo's objects are the clone's alternates, read-only; the repo's .git is the clone's `origin`), branch
  `ligand/<session handle>` checked out at the repo's current HEAD; the session's folder is the matching
  subdirectory of the clone. `user.name`/`user.email` (as the canonical repo sees them) are copied into the
  clone's config. Branches that the canonical repo only fetched (its `refs/remotes/<remote>/*`, e.g. a colleague's on GitHub) aren't
  in the clone; the system prompt says how to get one (`git fetch origin refs/remotes/origin/<branch>`). Not a second fetch refspec: a
  branch that is later deleted there and garbage-collected would leave a broken ref, and every fetch after it fails. `.git/info/` exists, empty. Plus a ligand-owned **shadow** repo `~/.cache/ligand/shadows/<handle>` (bare, ligand's config,
  never mounted in a sandbox; its only alternate is the canonical repo's objects, never the clone's) through which
  ligand looks at the clone's files (below). Nothing of a sandbox is in the canonical repo: no branch, no worktree registration. (Repos with
  no commits are refused. Submodules aren't initialised in the clone. If the canonical repo rewrites history and
  prunes, a clone's base objects can go missing: `git clone --shared` caveat. Sandboxes made as git worktrees
  by earlier builds: none exist in production; ligand refuses to operate on one, remove it by hand.)
- any other folder -> **overlay**: tools see the real folder at its own path through a kernel overlayfs that
  bwrap mounts inside the sandbox for each call (`--overlay-src`, bubblewrap >= 0.8, unprivileged in the
  sandbox's user namespace); every write lands in `~/.cache/ligand/overlays/<handle>/upper`. Chosen over
  fuse-overlayfs because it needs no setuid fusermount and no long-lived mount to keep alive across worker
  restarts and reboots: the upper dir is the whole state. A folder that contains `~/.cache/ligand` is refused.
  At creation the worker reads every file in the real folder once and records size, mtime and sha256
  (`overlays/<handle>/base.json`) for the merge-time conflict check. Limits, with a `400` that says which: 100000 files
  and folders, 5 GiB (both counted before anything is read; `LIGAND_OVERLAY_MAX_FILES` / `_BYTES` in the worker's
  environment), 120 s. Whole home folders (anyone's, whatever `$HOME` says), what contains one (`/`, `/home`), and
  the system's top folders (`/etc`, `/usr`, `/var`, ...) are refused before that.
Errors: `503 {error}` when bubblewrap is missing (sandboxes are never silently created without it; the worker's
path needs `pkgs.bubblewrap`), `400 {error}` for anything else. That includes a folder, or a git repo's top folder or
`.git`, that is, is inside, or contains a place sandboxes hide: `$HOME` itself, `~/.ssh`, `~/.config` (it contains
`~/.config/gh`, ...), `~/.password-store`, `/run/secrets`, ligand's cache, `/proc`, ... (sandbox.py `HIDE_HOME`,
`HIDE_SYSTEM`; by name, so it doesn't matter whether the place exists). `~/.config/nvim` is fine.

```json
"placement": { "kind": "sandbox", "workspace": "worktree",
               "path": "/home/iodide/.cache/ligand/sandboxes/amber-finch/server",   // the session's cwd
               "source": "/home/iodide/src/ligand/server",                            // the folder that was picked
               "repo": "/home/iodide/src/ligand", "root": "/home/iodide/.cache/ligand/sandboxes/amber-finch",
               "git_dir": "/home/iodide/src/ligand/.git", "repo_git_dir": "/home/iodide/src/ligand/.git",
               "shadow": "/home/iodide/.cache/ligand/shadows/amber-finch", "session": "ses_...",
               "submodules": ["vendor/x"],   // only if there are any: empty folders in the clone (first 20)
               "branch": "ligand/amber-finch", "base_rev": "<sha at creation>", "target_branch": "main" | null }
"placement": { "kind": "sandbox", "workspace": "overlay", "path": "/home/iodide/notes", "source": "/home/iodide/notes",
               "root": "/home/iodide/notes", "upper": "/home/iodide/.cache/ligand/overlays/amber-finch/upper",
               "work": "/home/iodide/.cache/ligand/overlays/amber-finch/work" }
```

**Running tools:** every tool call of a sandbox session (bash, file tools, web_fetch, view_image, background
jobs, and its hooks) runs inside bubblewrap (server/ligand/sandbox.py `bwrap_argv`; the runner is injectable for
tests). Exactly:
- `--ro-bind / /`, fresh `--dev /dev`, `--proc /proc`; `--unshare-pid` (no `/proc/<pid>/root` of outside
  processes), `--unshare-ipc`, `--new-session`, `--die-with-parent`, `--unshare-user` with `--cap-drop ALL`.
- **Network: the internet, but nothing of this machine** (server/ligand/net.py). With the host's network an agent could ask any local service
  without a login to do for it what the sandbox doesn't allow. So each sandbox has a network namespace of its own, shared by its calls and jobs
  (a server that runs as a job answers the next command on localhost) and by no other sandbox. `pasta` (package passt) carries what goes to the
  internet, with all its port forwards off; `ip rule ... prohibit`, set before there is any internet, refuses the tailnet, every private, link-local and reserved range, multicast and the
  machine's own addresses. DNS goes
  to the host's resolver, which must have an IPv4 address (`/etc/resolv.conf` inside names an address that pasta answers). The agent has no capabilities in it, so it can't
  change the rules. Made at the first call (about 20 ms, 17 MB), found again after a worker restart through `net.json` in the session cache dir,
  ended after 10 minutes in which nothing used it (a running job counts as use) or when the cache dir is gone. If only pasta dies, the next call starts a new one and the servers inside stay. If it can't be made, or pasta, nsenter or ip is
  missing, the call fails and says so; nothing ever runs on the machine's own network instead. ligand's git checks on a sandbox have no network at all.
  **Still open** (tried 2026-12-17): the nix daemon's socket is reachable (it is in `/nix`), and it runs fixed-output builds on the host's
  network, so a `nix build` can send a request to localhost. Only a firewall rule for the build users closes that (tin has one since nix-config 6a719cf).
- `/run` is empty but for `/run/current-system`, `/run/booted-system` and `/run/opengl-driver`: a unix socket there is a way out that no
  network rule sees. `/var/tmp` is empty for the same reason, and gone after each call.
- `--tmpfs $HOME`: the home dir is empty, and what is written there is gone after the call, without an error (the system prompt
  says so). `UV_PYTHON_INSTALL_DIR=/tmp/uv-python`, because uv deletes a `.venv` whose Python has gone. Bound back read-only: `~/.gitconfig`, `~/.config/git`, `~/.profile`,
  `~/.bash_profile`, `~/.bashrc`, `~/.nix-profile`, `~/.local/state/nix`, `~/.config/nix`, `~/.nix-defexpr` (those
  that exist, symlinks resolved), and the session's spill dir `~/.cache/ligand/sessions/<sid>/spill`.
- Hook scripts: while a hook runs (not for the agent's own calls), the regular files in `$HOME` that its command line
  names by an absolute, `~/`, `$HOME` or `$CLAUDE_PROJECT_DIR` path (also in a quoted `bash -c`) are mounted read-only at
  that path, each file alone, resolved outside the sandbox from ligand's config or the user's settings.json. Nothing
  else of `~/.claude` is there. A file in or under a hidden place (below) is never mounted, and a PreToolUse script
  that is in the sandboxed folder or in /tmp isn't run (the agent could change it): the call is denied, saying so.
  A script that loads other files from $HOME needs them in `sandbox_ro_paths`.
- The other sandboxes of the session's swarm are shown read-only at `/run/peers/<handle>` (git projects only), and each is a git
  remote by its handle, so `git fetch <handle> && git merge <handle>` takes in what that agent has committed. Set through
  `GIT_CONFIG_COUNT`, so a new one is there at the next call. The whole folder is shown, uncommitted files too. A fetch reads the other
  agent's repo inside the reader's sandbox, and upload-pack runs none of that repo's hooks or
  config commands (git run in `/run/peers/<handle>` itself would). Pushing to a teammate is refused with a line that says what to do instead.
- Config `"sandbox_ro_paths": []` (read at server start): more files or folders of `$HOME` to show read-only in every
  sandbox, the agent's calls included. One that is, is in, or contains a hidden place (so also `~/.claude` as a
  whole), or is in /tmp, makes every sandboxed call fail with an error naming it.
- `/tmp` = the session's own dir (`~/.cache/ligand/sessions/<sid>/tmp`, bound rw): private to the session, not the
  host's /tmp, and kept between calls (a fresh tmpfs per call would lose files between two bash calls). ligand never
  reads or writes anything in it.
- Writable: the workspace, a private /tmp and the session's own toolbox. Worktree: the clone, its `.git` included (objects, refs, packed-refs, config:
  all its own). The canonical repo's `.git` is bound back read-only with nothing writable in it (it holds the
  objects the clone borrows and is its `origin`: `git fetch origin` works inside); its work tree isn't visible: an empty
  read-only tmpfs is there, so writing to an old path fails. So
  a sandbox can't replace or delete canonical objects, and can't see or move another sandbox's branch.
  Overlay: the folder through the kernel overlay.
- Never mounted: the session cache dir itself, its `jobs/` dir (job pid/exit/log files), other sessions' files,
  the rest of `~/.cache/ligand`. Everything ligand writes outside the sandbox (job files, spill files) is in dirs
  the sandbox can't write, created with `O_EXCL|O_NOFOLLOW` (job exit codes with bash noclobber) and read with
  `O_NOFOLLOW`; a ligand dir that turns out to be a symlink is refused.
- Covered last, after every other mount, so they win over anything bound back (empty tmpfs, or `/dev/null` for files): `/run/user/<uid>` (session bus, gpg/ssh agents),
  `/run/dbus` (system bus), `/run/docker.sock`, `/run/docker`, `/run/podman`, `/run/containerd`, `/run/screen`,
  `/run/tmux`, `/run/ligand-worker`, `/var/run/docker.sock`, `/run/secrets*`, `/run/credentials` (systemd
  LoadCredential), `/run/agenix*`, `/run/keys`, `/var/lib/sops-nix`, `/var/lib/ligand`; plus secret files below a
  bound-back home path (e.g. `~/.config/git/credentials`). tmux/screen sockets under /tmp are out of reach with the
  private /tmp. Unset: `SSH_AUTH_SOCK`, `SSH_AGENT_PID`, `GPG_AGENT_INFO`, `XDG_RUNTIME_DIR`,
  `DBUS_SESSION_BUS_ADDRESS`, `CREDENTIALS_DIRECTORY`. setuid helpers (sudo) don't work inside (no_new_privs).
- If bwrap is missing at call time the call fails with an error; it never runs unsandboxed.
- Nothing outside the sandbox reads the workspace for the prompt: whether a session is sandboxed comes from
  `placement.kind`, passed explicitly (never guessed from a path). Sandboxed sessions' instruction files
  (AGENTS.md / CLAUDE.md, project-files endpoints, stale refs) come from the canonical folder `placement.source`;
  no `git status` fingerprint runs for them; the project-state pass doesn't run.
- git that ligand runs outside the sandbox on sandbox-written trees (workspace status, diff, the snapshot, the
  merge, the discard snapshot) **never opens the clone's `.git` and never reads one of its objects**: its config
  is the sandbox's to write (repo config can name code to run in more ways than `-c` overrides can switch off:
  `filter.<any>.clean`, `include.path`, `core.alternateRefsCommand`, ...), and its objects too (forged objects;
  its own `objects/info/alternates` can chain to any repo the user can read: third review, a private repo's commit
  as a hidden second parent). Instead:
  - **What the agent's git says** (HEAD, HEAD's tree, `merge-base HEAD <target tip>`, the subjects of commits not
    in the target) comes from git run *inside the sandbox* (same bwrap as the agent's tools; read-only plumbing,
    no filters; its /tmp is `~/.cache/ligand/probes/<handle>/tmp`, not the session's), as text. A fork point is used only if it is a canonical commit and an ancestor of the target tip
    (else the creation `base_rev`).
  - **Merge base.** The sandbox's changes are measured from the files it had at its last merge (ligand keeps that tree in
    the shadow, with the merge commit it became), so going on after a merge shows only what is new: merged lines can be
    edited again, merged work can be undone, and what the human changed or deleted since stays. The fork point counts
    if nothing was merged yet, if the clone has since moved onto the merge commit or later (fetch + rebase), or if the
    merge commit is no longer in the target's history (the human undid it: the work shows as new again; after an
    amend or rebase of it the human may see conflicts with their own copy of it; `note` says so).
    If the clone has since taken in commits of the target that are older than its last merge, those count as part of
    the base: they are the human's, so one that the human has reverted isn't offered again. When such a commit overlaps
    the merged work they can't be combined; the base is then the last merge's files alone, and `note` warns that
    the diff can also show changes from those commits.
  - **Converted files**: where `.gitattributes` makes the checkout differ from the commit (`eol=crlf`, `ident`,
    `working-tree-encoding`), ligand notes both versions at creation; a file that still has the checked-out bytes counts
    as unchanged. Limit: once the agent edits such a file, or checks out a newer version of one, it is taken byte for
    byte: with `eol=crlf` the whole file shows as changed, and the merge commits it with CRLF.
  - **Snapshot** = the clone's *files*, read by ligand's own walk; **git never opens a path in the clone**. The walk
    goes down from a directory fd with `openat(O_NOFOLLOW)` per component, reads regular files through the fd it
    `fstat`ed (`O_NONBLOCK`), records symlinks as their target text, and writes the blobs into the shadow itself;
    the tree is built with `update-index --index-info` + `write-tree`. So a FIFO can't block it, and a directory
    swapped for a symlink mid-walk is refused (`unstable`), never followed. FIFOs, sockets and devices are
    skipped and listed in `skipped_files`. Contents are stored byte for byte: `.gitattributes` is only a file
    (no filters, no line-ending conversion).
  - **Ignored files**: untracked paths matched by the clone's `.gitignore` files are left out (ignored folders are
    not entered); files the base tracks are always in. The rules are evaluated by `git check-ignore --no-index
    --stdin` on the walked path names, in a scratch dir that holds only copies of those `.gitignore` files (regular
    files only, first 1 MB, read through the same walk). `info/exclude` and global excludes aren't used. Files the
    agent force-added despite `.gitignore` are left out unless the base tracks them.
  - **Refused snapshots**: `nested_repo` (a `.git` of any kind below the top level, outside ignored folders),
    `bad_path` (names git reserves on some filesystem: `.GIT`, `git~1`, ...), `too_big` (over 100000 files or
    1 GiB; `LIGAND_SNAPSHOT_MAX_FILES` / `LIGAND_SNAPSHOT_MAX_BYTES` in the worker's environment), `unstable`
    (files changed under the walk, or it took over 300 s). `bad_path` is also folders nested over 256 deep.
  - **New bare repos**: `/diff` and `/merge` also answer `nested_repo` if the merge would leave a folder laid out like a
    bare repo (`HEAD` + `objects` + `refs`, or `HEAD` + `commondir`, counting what is on disk there already) that the
    target commit doesn't have. One that is committed already (a test fixture) is fine and can change. A discard
    doesn't refuse it (the kept ref is only a commit).
  - **The human's uncommitted files are never replaced or deleted**: if a merge would put something in the place of a
    file that isn't in the target commit, untracked or *ignored* (`.env`, `data/`), it is refused with
    `would_overwrite` (listed in `workspace_status.would_overwrite`, first 200, and in the 409 body). git itself is
    told the same (`merge --ff-only --no-overwrite-ignore`), should one appear after the check.
  - **The shadow doesn't grow**: each snapshot first deletes every loose object that isn't in the previous snapshot's
    or the last 5 merged trees (old file versions, trial merges, old commits). Unchanged files aren't read again (stat cache in the
    shadow: size, mtime, inode, ctime, mode). One operation per sandbox at a time (a lock file in the shadow).
  - Every git command ligand runs has a timeout (120 s; fetch and fast-forward 600 s).
  - Status, diff and the 3-way `merge-tree --merge-base=<base> <target tip> <snapshot tree>` run in the shadow.
  - **Merge = squash** (below): one commit made in the shadow, fetched into the canonical repo
    (`fetch.fsckObjects=true`, `transfer.fsckObjects=true`, `protocol.file.allow=always` for that fetch only) as
    `refs/ligand-incoming/<handle>`, checked to be exactly that commit, fast-forwarded, temp ref deleted. Only
    blobs/trees of the reviewed result (made from the clone's files) and that one commit reach the canonical repo.
  - The fast-forward's checkout runs with every `filter.*` the canonical repo configures set to empty (and
    `filter.<name>.required=false`; `filter.lfs.*` always): sandbox-made files are written as they are, no
    driver runs on them. (LFS repos: such files land as plain blobs, not LFS pointers.) The canonical repo's
    own `git status` afterwards uses its config as usual.
  All of it: repos given explicitly (`--git-dir`/`--work-tree` recorded at creation), never discovered from a
  cwd; refused if any part of a recorded path is now a symlink; env `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`,
  `GIT_ATTR_NOSYSTEM=1`, no inherited `GIT_*`; `-c core.hooksPath=/dev/null -c core.fsmonitor=false
  -c core.attributesFile=/dev/null -c submodule.recurse=false -c credential.helper=`; diffs with `--no-ext-diff
  --no-textconv`; the committer identity is read from the user's global config separately and passed with
  `-c user.name/-c user.email`. Only configuration can make git run code (hooks, fsmonitor, filter/diff/merge
  drivers), and the only config these commands load is the shadow's (ligand's) or the canonical repo's, which no
  sandbox can write; checked-in
  `.gitattributes` can name a driver, but only configured ones run. `GIT_LITERAL_PATHSPECS=1` on every git command
  ligand runs (a file named `:(glob)x` is only a name), except `check-ignore`, which doesn't accept it and gets
  `./`-prefixed names instead. Overlays:
  see below. Every git command ligand runs elsewhere has `-c core.fsmonitor=false -c core.hooksPath=/dev/null`.

- **Overlays** (upper dir and real folder, for status, diff and merge) are reached only from a directory fd of each
  root: every path component is opened with `O_NOFOLLOW` relative to the one above, and files are read, created,
  renamed and deleted relative to their parent folder's fd. A folder of the real folder that is, or becomes, a symlink
  is never read or written through: it shows as a conflict, or stops the merge (`merge_failed`).
  - One reading gives the status, the diff, the fingerprint and the list of steps a merge applies, so a merge applies
    the reviewed steps; each file is hashed again as it is copied (to a temp name, then renamed) and must be the
    reviewed one. File modes are part of the fingerprint and of the diff (`new file mode 100755`, `deleted file mode`,
    `old mode`/`new mode`). Folders that exist keep their mode; new ones get the sandbox's, never writable for group
    or others. setuid, setgid and
    sticky bits and extended attributes of the sandbox's files aren't copied.
  - Deletions are kernel whiteouts (0/0 device, or the xattr form) and opaque folders only. Files named `.wh.*` are
    ordinary files.
  - **`nested_repo`**: a `.git` (any case; a folder, a `gitdir:` file or a link, at any depth, the top included) that
    the agent made, changed or deleted is refused in `/diff` and `/merge`: its hooks or config would run commands the
    next time someone uses git there. So is a change in a folder laid out like a bare repo (`HEAD`, `objects`,
    `refs`), which git accepts without the name. A repo already in the real folder that the agent left alone is fine
    (`GIT_OPTIONAL_LOCKS=0` in overlay sandboxes keeps `git status` from rewriting its index). Deleting a whole
    folder that contains a repo is an ordinary deletion and shows in the diff.
  - FIFOs, sockets and devices: `skipped_files`. Same refusals as for clones: `too_big` (same limits, over what the
    sandbox changed), `unstable`, `bad_path` (folders nested over 256 deep).
  - **The human may be working in the folder during a merge.** Right before each step the file there must still be the
    version the diff was made from, and not open for writing in any program; it is swapped atomically and the version
    that comes out is checked again, and put back if it was saved in between. A deleted folder loses exactly the files
    that were reviewed, and is only removed once that emptied it. Otherwise the merge stops there (`merge_failed`). (On
    a file system without `renameat2` exchange, e.g. NFS, a save in the microseconds between check and write can be lost.)
  - If a merge stops part-way, the steps before it stay applied (the error says how many), the sandbox keeps
    everything, and the next diff shows what is left. A new empty folder isn't listed
    in the diff and doesn't count as pending by itself; it is applied along with other changes.
  - Diff budget: 8 MB of text is read, and 20 s spent comparing changed files (in a child process that is killed then).
    Files beyond that show as binary: `Binary files a/x and b/x differ (not shown: ...)`, `binary: true`.

**Instruction files (all sessions):** an `AGENTS.md`/`CLAUDE.md` whose real path (checked on the opened file)
leaves the project root (git root, or the folder outside git) is not read: it appears with `exists: false` and
`error: "refused: it resolves to ..."`. `PUT /api/sessions/:id/project-files` and accepted proposals never write
through a symlink (or a symlinked folder): edit the real file (for `CLAUDE.md -> AGENTS.md`, the AGENTS.md entry;
its `same_as` names it). The house rules file may be a symlink.

**System prompt:** sandboxed sessions get a `<sandbox>` block (for as long as they are sandboxed) after the base prompt: that the session is
sandboxed, its workspace path and branch (or overlaid folder), that changes reach the canonical copy only when a
human merges them, and that secrets aren't available (the internet is, this machine's services aren't). **The project-state pass doesn't run** on
sandboxed sessions (`POST /api/sessions/:id/project-state` -> 409): its AGENTS.md edits would bypass the merge
(overlay) or need one anyway (worktree; the agent can edit AGENTS.md in its clone like any file).

**Branch ownership:** each sandbox's branch lives only in its own clone, which no other sandbox can see; the
canonical repo has no `ligand/*` branches. (The `branch_tampered` reason and the `.git/ligand/branches/` record of
earlier builds are gone.)

**`WorkspaceStatus`** (`session.workspace_status`, also on `GET /api/sessions` list items; recomputed after every
turn and after diff/merge, and pushed as `session.updated` `{patch: {workspace_status}}`; recomputing does not
change `session.updated` / list order):
```json
{ "state": "active" | "discarded",
  "workspace": "worktree" | "overlay",
  "branch": "ligand/amber-finch" | null,          // null for overlays
  "base_rev": "<merge-base sha with the canonical branch, or the last merge's commit>" | null,
  "base_tree": "<what the changes are measured from>",   // worktree only: base_rev, or the sandbox's tree at its last merge
  "target_branch": "main" | null,                 // the branch the canonical checkout is on now (null: detached / overlay)
  "target_rev": "<sha>", "head_rev": "<sha>",      // worktree only (head_rev: the clone's HEAD, as its git says)
  "ahead": 2, "behind": 0,                        // agent commits not in target_branch (merges are squashes, so they
                                                  // never are: informative only); target commits since base_rev
  "dirty_files": 3,                               // files in the clone differing from its HEAD commit; overlay: changed files
  "files": 4, "insertions": 42, "deletions": 11,  // what a merge would change (target tip -> result tree)
  "pending": true,                                // a merge would change the canonical branch (result tree != target tree)
  "tree": "<snapshot tree>", "result_tree": "<tree a squash would commit>" | null,   // worktree only
  "mergeable": true,                              // a merge would go through right now
  "merge_blocker": null | "conflicts with main: README (ask the agent to rebase onto it)",
  "merge_blocker_code": null | "conflict" | "in_progress" | "would_overwrite" | "canonical_dirty" | "detached" | "nested_repo" | "bad_path" | "too_big" | "unstable" | "unrelated" | "unknown",
  "conflicts": ["README"],
  "would_overwrite": [".env"],                    // worktree only: uncommitted (untracked or ignored) files in the canonical
                                                  // checkout that a merge would replace or delete
  "in_progress": null | "rebase" | "merge" | "cherry-pick" | "revert" | "bisect",   // worktree only: the agent's git is in the
                                                  // middle of it; merging is refused until it is finished or aborted
  "lost_on_discard": null | {                     // worktree only: neither merged nor kept by a discard: warn beforehand.
    "ignored": {"count": 2, "names": [".env", "node_modules/"]},     // a folder counts once; first 20 names
    "submodules": {"count": 1, "names": ["vendor/x"], "unknown": []},   // with commits or edits of their own; `unknown`:
                                                  // those of them that couldn't be checked (over 20 submodules, or
                                                  // over 10 s for all checks): they may have nothing to lose
    "stashes": {"count": 1, "names": ["On ligand/amber-finch: half an idea"]},
    "commits": {"count": 1, "names": ["1a2b3c4 an idea"]},     // the agent's commits that its HEAD doesn't have (other
                                                  // branches, tags, any ref, or only in the reflog) and whose content is
                                                  // neither in its files or HEAD's history nor merged. Known limits: not
                                                  // found are commits made in a linked worktree that the agent has
                                                  // removed, and dangling ones that nothing ever named (commit-tree)
    "replaced": {"count": 1, "names": ["5d6e7f8 wip"]} },   // older versions of commits it amended or rebased whose content
                                                  // isn't found: mention it, don't ask. Both keys only if any. null: unknown (no snapshot could be made:
                                                  // a discard keeps the whole clone in the trash then)
  "note": null | "the sandbox's last merge isn't in the target branch's history ..., so its changes are offered again",
                                                  // worktree only: what the diff is measured from isn't what one would
                                                  // expect; show it above the diff (see Merge base)
  "holds"?: ["brisk-heron", ...],                 // worktree, sessions of one swarm: whose newest commit is in this one's
                                                  // history ("Includes commits from"); absent when none. It says whose
                                                  // commits, not that all of their work is still there
  "merged_via"?: "brisk-heron",                   // this one's work went into target_branch with that session's merge.
                                                  // With pending: false, all of it. Absent once it has newer work,
                                                  // or that merge is undone
  "via_differs"?: ["b.txt", ...],                 // only with merged_via and pending: true: its commits were in that merge,
                                                  // but these files not as it left them (dropped, or edited on the
                                                  // way; at most 200). Stays to be merged or discarded
  "cleanup_error": null | "a merge was cut short and left files in the real folder; ...: /path/.ligand-merge-<16 hex>",
                                                  // overlay (and any discarded sandbox, see discard): files of a merge that
                                                  // crashed mid-swap, or versions saved while a merge was undone. Each may
                                                  // be the human's only copy: ligand never deletes them. Checked in every
                                                  // status and at startup; null again once the human has removed them
  "skipped_files": ["pipe"],                      // FIFOs, sockets, devices left out of the snapshot (first 50)
  "stale": false,                                 // true: not recomputed because a turn or background job is running;
                                                  // the other fields are the last ones computed
  "created_at": "...", "updated_at": "...",       // updated_at = last recompute
  "changed_at": "...",                            // last time the workspace content changed
  "pending_since": "..." | null,                  // when it last went from nothing-to-merge to pending
  "fingerprint": "...",                           // opaque (worktree: base + snapshot tree + target tip + result tree)
  "error": null | "why the last recompute failed (counts are the previous ones)",
  // after discard: "discarded_at", "discarded_by": "ptc_...", "branch_rev": "<sha the branch pointed at>" | null
}
```

**`GET /api/sessions/:id/diff`** (humans only, 403 for agents: it shows sandbox content) -> `{workspace, base_rev,
target_branch, target_rev, head_rev (worktree), fingerprint,
files: [{path, status: "added" |
"modified" | "deleted", insertions, deletions, binary}], diff: "unified diff text (git format; overlays: difflib,
`diff --ligand a/x b/x` headers)", truncated: bool (diff capped at 2 MB), workspace_status}`. Worktree: exactly
what a merge would commit: from the target tip to the squash result tree (the sandbox's files, uncommitted and
untracked (not ignored) ones included, 3-way-merged onto the target; see Merge base above); on conflict,
from the merge base to the sandbox's files. 400 if the session isn't sandboxed, 409 if discarded, `409 {reason:
"nested_repo" | "bad_path" | "too_big" | "unstable" | "unrelated", error, workspace_status}` if the sandbox can't
be snapshotted, `409 {reason: "busy", error, workspace_status: {..., stale: true}}` while a turn or a background
job runs. `fingerprint`
identifies exactly this content (worktree: merge base + snapshot tree + target tip + result tree + target branch name, so it also
changes when the canonical branch moves; overlay: every changed path with its content hash, binaries included);
pass it to merge.

**`POST /api/sessions/:id/merge`** `{fingerprint, force_truncated?: bool}` (fingerprint required: the one `/diff`
returned, so only what was reviewed is merged; missing -> 400. If that diff was `truncated`, merge refuses with
`409 diff_truncated` unless `force_truncated: true` is sent: for Mica, offer it only after the human confirms they
reviewed the sandbox another way) (humans only; runs in the worker as iodide, outside the sandbox, with git
hooks and fsmonitor off) -> `200 {merged: true, merge_rev, commit_rev: null, target_branch, workspace_status}`
(overlay: `{merged: true, files, workspace_status}`). Worktree: a **squash merge**: one new commit `merge_rev` on
the branch the canonical checkout is on, whose tree is exactly the reviewed result tree and whose only parent is
the reviewed target tip ("ligand: merge session <handle> (<title>)", author = the session handle, committer = the
user, body lists the agent's commit subjects as text; title and subjects have control characters replaced and are
cut at 200 characters, trailer `Ligand-Session: <sid>`). None of the agent's
commit objects reach the canonical repo; the agent's clone is not touched (its commits stay unmerged there, which
is fine: the next merge is measured from the files this one merged). If the
canonical branch moved between review and merge, the fingerprint no longer matches (`changed_since_review`). Overlay: the upper dir is applied to the real folder (new/changed files and symlinks,
deletions from whiteouts, opaque directories) and then emptied. Overlay `conflict`: if any path the upper dir
touches changed in the real folder since the overlay was made (its content, always read; created or deleted there), nothing
is copied and `conflicts` lists them (also shown beforehand as `workspace_status.mergeable: false`,
`merge_blocker_code: "conflict"`); after a merge the merged files become the new base. Refusals are
`409 {merged: false, reason, error, conflicts, workspace_status}` with `reason`:
`busy` (a turn, a background job, or another merge or discard is running), `in_progress` (the agent's git is in the middle of a rebase, merge, ...: ask it to finish or abort), `would_overwrite` (+ `would_overwrite:
[paths]`: it would cost the human uncommitted files; they move them, or ask the agent not to touch those paths), `nothing_to_merge`, `changed_since_review` (the workspace or the
target tip no longer matches `fingerprint`: reload the diff), `diff_truncated` (see above), `canonical_dirty`
(uncommitted tracked changes or a merge in progress there), `detached`, `nested_repo`, `bad_path`, `too_big`, `unstable`,
`unrelated`, `conflict` (nothing is committed; ask the agent to `git fetch origin` and rebase onto `origin/<target branch>` in its
sandbox), `unknown` (the trial merge failed), `merge_failed` (the fast-forward failed, e.g. the canonical branch
moved that instant; the checkout is untouched. Overlay: it stopped partway, `error` says where; if the human saved a
file twice during that moment, the version that couldn't go back is kept beside it and `error` has its path). A fetch that fails the object check is an error (502).
All refusals happen before anything is written to the canonical repo. (`not_on_branch` and `branch_tampered` are
gone: the snapshot is the clone's files, whatever branch it is on.) Also emits an SSE event
`session.merge` `{id, by, merged, reason, merge_rev, commit_rev, target_branch}` (session-scoped; log/audit).
Merging doesn't end the sandbox: the session can keep working and merge again.
While a merge or discard runs, nothing starts a turn in the session: `POST /input` answers `409 {error, reason:
"busy"}` and records nothing (send it again), a finished background job wakes the agent afterwards, and `/diff`,
`/merge` and `/discard` answer `409 busy`. That the session is idle is checked in the same step that blocks it.
The status recompute at the end of a turn gives up after 60 s (`workspace_status.error` says so, with the last
counts); the session goes idle regardless.

**Work of several sessions in one merge** (a swarm: they pass commits to each other). After a worktree merge ligand looks at
every other sandbox of the swarm: its files, from ligand's own snapshot, are merged into the new target once more. If that
changes nothing (and it would have before), all its work is in: it is recorded like a merge of its own and leaves
the pending list. This holds for cherry-picked work too. If it isn't so but its commits are in the merged history, it stays pending
with `via_differs`: history alone proves nothing (`merge -s ours`, a file deleted after merging). The answer of
`/merge` then has `went_in: [{handle, session, differs: [path, ...]}]` (`differs: []`: all of it), and those sessions'
`workspace_status` is updated. Looking gives up after a minute, skips sandboxes that are in the middle of a rebase or merge,
and never fails the merge: what wasn't looked at stays pending unless a later look finds nothing to merge.

**`POST /api/sessions/:id/discard`** (humans only; 409 `busy` as above, 409 if already discarded) -> `200
{discarded: true, branch_rev, kept_ref, kept_rev, trash, kept_error, cleanup_error, lost, workspace_status}` (all also on
workspace_status). **Worktree: files ignored by the clone's `.gitignore` (build output, `node_modules`, an `.env` the
agent made) and special files are deleted for good**, as is the agent's own commit history; say so in the confirm
dialog (`lost_on_discard` has the names beforehand, stashes and edited submodules too; `lost` in the answer, what it was). The rest is kept. Worktree: the clone's files as they were (uncommitted and untracked included) are kept as one
squashed commit on top of the fork point (never the agent's commits; body lists their subjects), fetched into the
canonical repo (as for merge) as `kept_ref` = `refs/ligand-discarded/<handle>` (recover: `git branch <name>
refs/ligand-discarded/<handle>`), then the clone, its shadow and its probe dir are removed (`branch_rev` = the
clone's HEAD as its git said). A discard never depends on what the agent
left: if the squashed commit can't be made (a refused or timed-out snapshot, a failed fetch), the clone itself is
moved to `trash` = `~/.cache/ligand/trash/<UTC time>-<handle>`, `kept_ref` is null and `kept_error` says why (nothing is
deleted then, ignored files included). `cleanup_error` (null normally): the discard is done, but something couldn't be
deleted (folders of any depth normally can) or checked; it says what and where, and `trash` is set if any of the
clone is left. Overlay: it also names files that an interrupted merge left in the real folder. In the trash every `.git` is renamed to `dot-git.disabled`, and `HEAD` in bare-repo layouts to
`HEAD.disabled`, because their config and hooks are the agent's: copy files out, don't rename it back and run git
there. Overlay: the overlay dir (`upper/` = the changes, `base.json`) is moved to `trash` =
`~/.cache/ligand/trash/<UTC yyyymmdd-hhmmss>-<handle>`. The
session stays (history intact) with `workspace_status.state: "discarded"`; new input to it is refused with 409
`discarded` until its sandbox is switched off (below). If the workspace is already gone because an earlier discard was
cut short, the answer names what that one kept (`kept_error` says so).

**Switching a live session: `POST /api/sessions/:id/sandbox`** (humans only: 404 if not visible, 403 for agents; `on` must
be a boolean, else 400). Between turns; the session keeps its history, notes and memories.
- `{on: true, allow_dirty?: bool, allow_processes?: bool}` -> `200 {session}`. Makes the sandbox from `placement.path`, as at creation;
  from then on every tool call, hook and job runs in it. Refusals leave the session exactly as it was:
  `503 sandboxes_disabled`, `503 no_sandbox` (bubblewrap missing), `400 {error}` (the folder can't be sandboxed, as at
  creation), `502 {error}` (worker down), and `409` with `reason`:
  - `running` (a turn), `busy` (a background job, merge, discard or another switch), `ended`,
  - `processes` `{processes: [{pid, cmd}]}` (max 50; checked before `canonical_dirty`): programs that earlier tool calls
    or hooks of this session started still run. They stay outside the sandbox and can change the real folder; nothing is
    ever stopped by ligand. `allow_processes: true` starts anyway, and the notice says what runs. Best effort: unsandboxed
    calls have `LIGAND_SESSION=<sid>` in their environment and the worker looks for it in `/proc` (a program that drops
    its environment, or is started by a service manager, isn't found). `cmd` is the program's name and at most a few
    words that can't be a secret (`npm run dev`, `python3 server.py`),
  - `already` (also if its sandbox was discarded: switch off first, then on),
  - `canonical_dirty` `{files: [paths, first 200], count}`: the git repo has uncommitted changes (the whole repo;
    untracked files included, an untracked folder once as `dir/`; ignored files aren't counted), which the copy, made
    from the last commit, wouldn't have (submodules count whatever `.gitmodules` says about ignoring them). `allow_dirty: true` starts without them. Never for overlays.
- `{on: false, discard?: bool}` -> `200 {session, receipt}`. Back to `placement.source`: `placement` is `{kind: "tin",
  path}` and `workspace_status` is **null** (never left at `discarded`), so the session is fully usable again. Allowed
  while sandboxes are disabled on the server, and for a session whose sandbox was discarded (nothing is removed then).
  `409 reason`: `running`, `busy`, `ended`, `already` (not sandboxed), `source_missing` (the real folder is gone, for
  a git sandbox the whole repo, e.g. its disk isn't mounted; nothing was touched), `unmerged` `{error, workspace_status}`: a status computed right then shows work that isn't merged or
  anything in `lost_on_discard`, or couldn't be computed (`workspace_status.error`). `discard: true` goes ahead and keeps
  the work exactly as `POST /discard` does (same confirm text applies: ignored files of a clone are deleted for good).
  `502 {error, workspace_status}`: cleaning up failed; the session is still sandboxed, and its status is what is there now.
  `receipt` = `{branch_rev, kept_ref, kept_rev, trash, kept_error, cleanup_error, lost}` as from a discard (that of the
  earlier one if it was discarded before). The sandbox is always removed through a discard, so `kept_ref` is usually set
  even if everything was merged.
  If only the session's subfolder is gone from the repo (a merge renamed or removed it), the session goes to the nearest
  folder above it that is there: `placement.path`, and `path` on the notice (its `source` is the old one).
- **Events**: `turn.started`, `item.created`, `turn.ended` (a turn that only holds the notice), one `session.updated`
  with `{placement, workspace_status}`, `context.updated`. Switching off also sends `session.updated` before that
  (status recompute, `sandbox_switch`, `workspace_status.state: "discarded"` for a moment).
- **Notice item**: `{type: "notice", kind: "sandbox", actor: <who>, on: bool, text, model_text, workspace, branch,
  path, source}` plus, when on, `uncommitted: null | {count, files}` and `processes: null | [{pid, cmd}]`; when off, `receipt` (the lasting record of where the
  work is). `text` is for people. `model_text` is what the model gets, once, at that place in its history, as a
  user-side `[ligand sandbox notice]`; when it gets old it is folded into memory like everything else, and the system
  prompt always describes the current placement.
- **Names**: a session's first sandbox is named after its handle; later ones `<handle>-s2`, `-s3`, ... (folder,
  `ligand/...` branch, `refs/ligand-discarded/...`, trash), skipping any name that still has something, so earlier kept
  work is never overwritten.
- The project-state pass skips what was done in the sandbox.
- **Crashes**: placement and notice change in one transaction. Dying while switching on leaves the session unsandboxed (and
  an unused empty copy on disk). Switching off records `session.sandbox_switch` (`{to: "off", by, at, unmerged}`, else
  null or absent) before removing anything; at startup such a session is held (`409 busy`) until the worker has finished
  it. If that keeps failing (also: the real folder isn't there), the session stays sandboxed, with a fresh status. The
  worker makes one sandbox at a time per session, so a creation that outlives the server can't collide with the next.

**`GET /api/pending-merges`** (`?refresh=1` recomputes idle sessions first) -> sessions the viewer can see,
including ended ones, whose sandbox has unmerged work, oldest first:
```json
{ "count": 1,
  "pending": [ { "session": "ses_...", "handle": "amber-finch", "title": "...", "state": "idle" | "ended" | ...,
                 "workspace": "worktree", "source": "/home/iodide/src/ligand/server", "branch": "ligand/amber-finch",
                 "pending_since": "...", "age_seconds": 93784, "age": "1d 2h", "workspace_status": WorkspaceStatus } ] }
```
For the UI (Mica #250): a Pending Merges section from this list, and a global badge from `count` (or from list
items with `workspace_status.pending` true; it is false once discarded).

## VM jobs (12-30) — draft, server only (design: ligand-design/vm-jobs.md)
A session whose tool calls run on a throwaway Hetzner Cloud VM instead of in bwrap. The loop, the transcript and the
model keys stay on this machine; only tool execution moves (vm.py `VmRunner`: the same `python -m ligand.sandbox` over ssh).
Native backend only. The VM holds no credential of ours: git goes through the credential proxy (cred_proxy.py) over an ssh
reverse forward, with a token that can only fetch the one repo and push `ligand/<session id>`.
`create_repo` (Pewter tool, any crew member of a #jobs VM job; 01-01): ligand makes a private repo with its own GitHub token
(`POST /user/repos`, or `/orgs/<vm.repo_owner>/repos` when `"repo_owner"` is set; needs Administration write) and adds it
to the job's grant (`Grant.extra_repos`, kept in `placement.repos` so a new grant after a restart or resize carries it).
In such a repo any `refs/heads/*` may be pushed, main included; tags and deletes are refused there too, the project repo
keeps its `ligand/<session id>` prefix, and no other repo opens. At most 5 per job; a notice in the job's thread names it.

Tailnet hosts (01-01): with `vm.tailscale_key_file` the VM joins the tailnet as a `tag:job` node (ephemeral; `tailscale up
--auth-key=file:`, the key over stdin, removed after). `vm.ssh_hosts: [{name, host, user, host_key?}]` then gives each joined
VM one ligand-made key (the worker's `~/.cache/ligand/vm/id_hosts`, not its VM key) at `/root/.ssh/ligand_hosts` and a
`~/.ssh/config` block per host, so `ssh <name>` works; a `host_key` ("ssh-ed25519 AAAA…") is pinned, else accept-new.
`GET /api/vm/hosts-key` (owner or agents) answers `{public, hosts}`: the line a host's owner puts in that user's
authorized_keys. What tag:job may reach is the tailnet ACL's business; placement `vm.ssh_hosts` says "ok: …" or why not.

- Config `"vm"` (read at server start; no `vm` = no VM jobs, `POST /api/sessions` with `vm` answers 503 `vm_disabled`):
  ```json
  "vm": { "hcloud_token_file": "/run/secrets/hetzner_api_key",   // the server's user reads it; the session user must not
          "github_token_file": "/run/secrets/ligand_github",     // the proxy's upstream auth (x-access-token)
          "image": "debian-13", "server_type": "cx23", "location": "nbg1",   // defaults; image needs Python >= 3.12
          "server_types": ["cx23", "cx33", "cx43", "cx53"],      // what a job may pick (default; vmjob.SIZES lists the known ones)
          "hours": 2,                                            // default deadline when the request names none
          "proxy_port": 0 }                                      // 0 = any free loopback port
  ```
  No caps for now (Sylvia 12-30). Every VM carries the labels `ligand=job`, `job=<session id>`, `deadline=<unix s>`;
  `HCLOUD_TOKEN_FILE=… python ligand/vm.py reap` (its own timer, as the server's user) deletes any past its deadline.
- `POST /api/sessions` `{..., "vm": {"repo": "owner/repo", "hours"?: 1.5, "server_type"?: "cx53"}}` (server_type from
  `server_types`, else 400; default `server_type`; Sylvia 12-31, for Lean/Mathlib swarms): makes the VM and sets it up before it
  answers (about 1-3 min): the worker's ssh key on Hetzner (once) → create → grant → the worker waits for ssh
  (host key accepted once, into the job's own known_hosts), opens the job's ssh master with the reverse forward, puts
  ligand at /opt/ligand, writes the token to `/run/ligand.env` (0600, over stdin), clones and switches to `ligand/<sid>`.
  400 bad repo / hours / backend; 502 if a step failed (the VM is deleted again, nothing is stored). The placement:
  ```json
  { "kind": "sandbox", "workspace": "vm", "path": "/root/ws/<repo>", "root": "/root/ws/<repo>", "github": "owner/repo",
    "branch": "ligand/ses_…", "server_id": 123, "server_type": "cx23", "hours": 2, "started": 1798669290.4,
    "vm": { "host": "…", "key": "…", "known_hosts": "…", "control": "…", "env_file": "/run/ligand.env", "python": "python3" } }
  ```
  No secret in it. `workspace_status`: `workspace: "vm"`, never `pending`; `merge_blocker` says where the work is.
- Nothing to diff or merge here: `GET /diff`, `POST /merge` and switching the sandbox off answer 409 `reason: "vm"`
  with the branch. The `sandboxes` config key doesn't apply (a VM isn't bwrap).
- The job ends (push `HEAD` to `ligand/<sid>`, close the master, revoke the token, delete the VM: delete always) on:
  `POST /api/sessions/{id}/vm/finish` `{push?: true}` (the session's owner or this ligand's owner; 200
  `{finished, pushed, uncommitted?, error?, delete_error?, branch, github, workspace_status}`, 409 if held),
  `POST /discard` (the same, as `{discarded: true, …}`), and archiving the session (in the background, after the turn).
  Only commits are pushed; `uncommitted` counts the files that weren't. After it `placement.vm` is `{state: "deleted",
  deleted_at, pushed, cost_eur}`, `workspace_status.state` is `"discarded"` and the session takes no more input.
- Sleep and wake (Sylvia 12-31: "30 minutes inactivity reaps the session and also saves everything on disk"): config
  `vm.idle_minutes` (default 30; null = never). A job whose crew has had no turn for that long is put to sleep: its
  branch is pushed (commits only), the whole disk is snapshotted (Hetzner image, labels `ligand=job-snapshot`), the VM
  deleted; the placement keeps `image_id`, `server_id` is null and `vm.state` is `"sleeping"` (the #jobs card says so).
  The next turn on the job (a person's message, a wake) first makes a new VM from the snapshot (same disk, new address:
  `vm_restore`), then deletes the snapshot. Finishing a sleeping job deletes its snapshot. Sleeping costs only the
  snapshot (~€0.01/GB/month).
- Resize in place (Sylvia 12-31, "moving from one machine to another"): `POST /api/sessions/{id}/vm/resize`
  `{server_type}` (who may finish it, and Pewter's bridge for jobs a wake started; a coordinator, not a peer). The crew's
  turns stop and no new ones start; Claude Code / agy processes are stopped (they `--resume` on the next turn). Hetzner
  shutdown (power off after 60 s) → `change_type` with `upgrade_disk: false` (the disk keeps its size, so the job can go
  back down) → power on; then the worker connects again (`vm_reattach`: same host key, new master and forward) and writes
  the env again with a fresh grant (the old one revoked), agents' logins put back. Same server id, IP, checkout and
  commits; memory, `/run` and running background jobs are lost. ~1-3 min. 200 `{resized, server_type, from}` (or
  `{resized: false, reason}` for the same size), 400 not allowed / not a VM job, 409 being finished or resized, 502 with
  `error` if Hetzner refused (the VM runs on at its old size, reconnected). The placement gets `server_type`, a new
  `started`, `cost_before_eur` (what it cost until then; the card and Finish add it) and `resized: [{at, from, to, by}]`.
- Job accounts (docs/pewter.md, "Job accounts"; only with config `pewter.appservice` `{token, prefix?}`): a session started by
  a Pewter wake, or by `spawn_peer`, has `pewter_user` (`"@job-honest-toad-neon:<server>"`, the account it posts as) and
  `pewter_room` (the only room that account is in); `pewter_left`: `"leaving"`, `true` once it left, `"joining"` on its way back, else false or absent. `pewter_failed: true`: the account couldn't be set up, so this
  session posts as `@ligand` throughout. The #jobs state event has `mxid` for the
  coordinator and in each `members` entry. All absent when the agent posts as `@ligand`.
- Worker side (the session user): the ssh key `~/.cache/ligand/vm/id_ed25519` (0600, made once), per-job known_hosts
  and the master sockets, all in `~/.cache/ligand/vm`, which no sandbox mounts (and is a hidden place, so no
  `sandbox_ro_paths` entry may contain it). The Hetzner token and the GitHub auth never reach the worker.
- Known gaps: a server restart forgets the proxy's grants (and its port), and a worker restart ends the ssh masters:
  a running VM job's tool calls go on (a new master is made), its git through the proxy doesn't; finish it and start
  another. Instruction files (AGENTS.md…) on the VM aren't read into the prompt. cc/agy can't run on a VM yet.
  Hooks don't run for VM sessions (tin's hook scripts aren't on the VM; running them on tin outside any sandbox would be
  worse). Spill files for oversized tool output and $TRANSCRIPT are written on the worker, so read_file on the VM can't
  open those paths.

## Context (12-15) — confirmed by Mica
What is in a session's context window, what the memory system is doing with it, and a few human controls. Anyone who can
read the session can read it; every write is **humans only** (403). Writes answer 404 for a session the caller can't see,
409 `{reason: "ended" | "discarded"}` for one that can't run again, and the usual 503 `sandboxes_disabled`; the GET works for
all of them. Errors are `{error, reason}`. Nothing needs migrating: every stored field below is optional.

**`GET /api/sessions/:id/context`**: no model call, and it doesn't wait for the provider's model list once that was read.
```json
{ "used_tokens": 45210, "estimated": false, "limit": 1000000 | null,
  "budget": 400000, "fold_at_tokens": 320000, "fold_to_tokens": 260000,
  "sections": [ { "key": "base" | "house" | "project" | "tools" | "recalls" | "messages" | "tool_results" | "images"
                         | "notes" | "other", "tokens": 1234 } ],       // always all ten, in this order
  "recalls": [ { "id": "itm_...", "active": true, "pending": false, "level": 1, "from_seq": 1, "to_seq": 80, "from_turn": 1, "to_turn": 6,
                 "tokens": 900, "text": "...", "sha": "sha256 of text", "model": "...",
                 "edited": null | { "by": "ptc_...", "handle": "sylvia", "at": "...", "original_text": "..." },  // the last edit
                 "edits": [ { "by", "handle", "at", "recall_id" } ] } ],  // earlier human edits: to this memory by other
                                                  // people (recall_id = its own id), and to memories merged into it
  "timeline": [ { "from_seq", "to_seq", "from_turn", "to_turn", "fidelity": "recall" | "cut" | "raw",
                  "level": 1, "recall_id": "itm_..." } ],                // level 0 and no recall_id unless "recall"
  "elided": [ { "call_id", "seq", "tool", "summary", "bytes", "path": "/home/..." | null, "restored": false,
                "tokens": 40, "saved_tokens": 2100 } ],
  "pins": [ { "item_id", "seq", "turn", "role": "user" | "assistant", "tokens" } ],
  "cache": null | { "hit_rate": 0.93, "cached_tokens", "prompt_tokens" },   // the latest turn call that reported them
  "folding": false, "last_fold_error": null | "the provider answered with an error (HTTP 400)" }
```
- The numbers come from building the next request with the code that builds the real one. Sections add up to `used_tokens`
  exactly. `messages` = user and assistant text, tool calls' arguments and pinned messages; `recalls` includes the user's words
  quoted with a memory; `base` includes the sandbox note; `other` = hook context, job notices, framing.
- `estimated: false`: the request is the one the provider last counted, give or take the model's reply to it, so
  `used_tokens` = its `prompt_tokens` = `session.usage.context_tokens` (that reply isn't counted yet). Otherwise `true`:
  the current size at the session's last observed tokens-per-char, on the high side: text added since, and everything if nothing
  was reported yet or another model was asked, counts at least one token per 3 chars (of UTF-8 bytes, so about one a char for Chinese). Folding goes by the same estimate.
- `limit`: the provider's `/models` (`limit.context`, as OpenCode Go has it, or `context_length`), else null.
- **When ligand folds** (12-15, draft — pending Mica's confirmation): `budget` = the smaller of config `fold_budget_tokens` (default
  400000) and the model's window (its `limit`; if unknown, the one last known for that model, else 128000. Config
  `models[].limit: {context, output}` overrides the provider's). `fold_at_tokens` = 80% of it: below that nothing is folded or set
  aside automatically, so the prompt only grows at its end. A turn that ends at or above it starts a **pass**, which folds in
  the background until `fold_to_tokens` = 65%. If a turn cuts in, the pass carries on after it, even below 80%. The memories
  of an unfinished pass aren't sent yet (what they cover still is), so the prefix changes once per pass: until then they are
  `active: false, pending: true`. A fold that fails is tried again after the next turn. `fold_at_tokens` used to move with the
  conversation; now it only changes with the model or the config.
- **The rail**: no request is larger than `budget`, or than the window minus room for the reply (the model's `limit.output`, at most
  32000 and an eighth of the window, at least 5%). If one would be (a long turn, failing folds, a switch to a smaller model), ligand
  uses the pending memories, then sets old outputs aside, then leaves out the user's words quoted with memories and the oldest
  memories, then the oldest raw turns (`cut`), and last shortens the newest step's outputs. It stays that way until the next
  pass is over, or the budget changes; nothing is lost, and what fits again is sent again. `used_tokens` is what is sent, so it
  can then be below `fold_at_tokens` while folding is due.
- Known limit: windows of 8k to 32k fold often, because the fixed parts and the memories fill much of them (simulated coding session:
  after about half the turns at 8k, a quarter at 32k, 1 in 9 at 64k). Folding further down each time doesn't help below 32k.
- If the parts that can't be left out (prompt, tools, pins, notes) are over the rail by themselves, nothing is sent (once the provider has
  counted a request to this model, so that the size isn't a guess): the turn ends with an `info` notice ("not sent: ...") that lists them by size and says what to do.
- **A request the provider refuses as too long** is sent again unchanged (it may be a hiccup); refused again, it is sent with less of
  the history, under the limit the error states or 80% of its estimated size. After that third try the turn ends with the provider's error.
  This shortens that one request only: nothing is folded for it, the next request is whole again, and an `info` notice says it
  happened. The exception is "body too large" (413): the images it left out stay out. Rate limits that mention tokens aren't taken for it.
  What the shortened request took corrects the estimate where the text was denser than assumed, but doesn't make the rest count for more.
- **An image the model refuses**: if a request with images gets a 400, 413, 415 or 422, or any error that speaks of images (or an error inside the stream) that could be about
  them, it is sent again unchanged, then, if it was too large, with fewer images, then with none: at most 4 sends. If it works
  without, the images so far are no longer sent (`images_refused` in session.memory, internal; the next model gets them again; those from tools can also be restored one by one) and an `info` notice says so; else the turn ends with the
  first error and nothing changes.
- A turn never ends without a word. A reply with neither text nor a call is asked for again (3 times in all; not if the content filter
  stopped it); then, or when a reply broke off (too long, filtered, connection lost), an `info` notice says why. Only a turn that a notice
  started may end silently.
- An error event inside a 200 stream ends the turn like an HTTP error (it used to be ignored), or like a rate limit if it is one.
  Only if the model's window is **unknown** (`limit: null`) does the session keep what it learned (`session.memory.learned`, internal):
  the stated limit if the shorter request worked, else a guess, which goes down with each refusal, to 8000 at least. `budget` is then
  that at most. It is dropped when the model changes or its window becomes known, so `budget` is never below a known `limit`
  because of an error (only because of `fold_budget_tokens`).
- **Images** also have a limit in bytes: over 24 MB of base64 in one request, the oldest are replaced by a note (what it was, and the
  `view_image` call that shows it again, if it came from a file) until 12 MB is left; the newest always stays. That cut moves only
  when there are too many again. Those from tools are in `elided[]` and can be restored if there's room (else `no_room`), until
  the cut moves again; those people attached aren't listed, as with "Fold now".
- `recalls`: all of them, oldest first. `active` = in the request now; the rest are `pending`, or were merged
  into an active one, or (rarely) are left out by the rail (their `tokens` = what they would take).
- `timeline`: oldest first. `cut` = left out by the rail: the model gets a one-line stub for it.
- `elided`: tool outputs (and images from tools) past the set-aside line, whether replaced by a pointer or `restored`. The line no
  longer moves by itself (it did, every 4 turns): only "Fold now" moves it, or the rail. So this is normally empty until someone folds.
  `tokens` = what it takes now, `saved_tokens` = the full size minus that (0 when restored). `path` is null if there is
  no file or it was found missing. Outputs folded into a memory aren't listed.
- Between turns the prompt files are those of the last turn (GET /prompt re-reads them).

**`POST /api/sessions/:id/fold`** ("Fold now", no body): the whole memory pass below the automatic thresholds: sets aside old
tool outputs (restored ones too), folds everything older than the last 3 user turns, merges levels sooner. Only if those 3
turns alone are over `fold_at_tokens` is their oldest part folded, as automatic folding does.
Its memories, too, are `pending` until the pass is over.
`202 {folding: bool, set_aside: n}` (`folding: false`: setting outputs aside was all there was to do); it then runs in the
background until nothing is left. `set_aside` counts user messages whose images were set aside, too. 409 `reason`: `running`, `folding`, `rate_limited` (+ `backoff_until`), `busy` (sandbox being merged or
discarded), `nothing_to_fold`. A message sent meanwhile starts its turn at once; the pass carries on when the session is
idle again, or, if that turn hit a rate limit, when the backoff is over (a server restart drops what was left of it). If a fold fails, the pass ends and `last_fold_error` says why until a fold succeeds (it never quotes the provider).

**`PATCH /api/sessions/:id/recalls/:rid`** `{text, base_sha}` -> `200 {recall}` (as above, without `active` and `tokens`). `text: null`
restores the original. At most 8 000 chars, or the length it already has if that is more (400 `too_long`, + `limit_chars`).
409 `reason`: `conflict` (+ `current: {text, sha}`, `current_sha`), `folding`,
`merged` (it isn't in use any more). The model is told that the memory was edited, by whom, when, and which words changed; so is the model that
merges it, and the merged memory stays marked (`edits`). Everyone who edited it is named, not just the last.

**`POST` / `DELETE /api/sessions/:id/pins/:item_id`** -> `200 {item_id, pinned}`, fine to repeat. User and assistant messages
only (400 otherwise). A pinned message stays verbatim, with its turn number, right after the memory that covers it; pinning one
that is already folded brings it back. **Unpinning after a fold can leave a gap**: a memory made while the message was pinned
was told not to repeat it, so once unpinned, what it said may be nowhere in the context (a user message comes back in the
memory's list of the user's words, up to 1 500 chars; an assistant message doesn't). The agent can still find it with
session_recall, and pinning it again brings it back; worth a line in the UI. Its images become `[image: name]` once folded. Pins count toward ligand's own size
limits: 413 `{reason: "pins_full", limit_chars, used_chars, item_chars}` past 40 000 chars in total, or a tenth of the budget if that is less. 409: `not_sent` (queued,
cancelled, blocked), `running` (a reply of the running turn). The item carries `pinned: null | {by, handle, at}`.

**`POST /api/sessions/:id/elided/:call_id/restore`** (URL-encode the id) -> `200 {call_id, restored: true, path, path_missing, truncated}`:
sends the output in full again, as it was first sent (`truncated`: it was over 64 KB, or 16 KB from bash, so that was a shortened copy), until the
next Fold now or until that part of the conversation is folded. It comes from ligand's store, so a missing file doesn't
matter (`path_missing: true`, and the model is no longer pointed at it). 404 unknown id; 409 `not_set_aside`, `folded`, `folding`;
413 `no_room` (the request would be over the rail). **`DELETE`** on the same path undoes it -> `200 {call_id, restored: false}`, fine to repeat.

**Live**: `context.updated` `{session_id}` after each model call and turn, on every change made here, when notes or the model
change, and when a fold starts, makes a memory, or ends. Stored on the session: `session.memory` = `{elide_to?,
last_fold_error?, pass?, rail?, images_to?, learned?}` (the last four are internal). Each control may cost one provider cache miss; none moves the prompt prefix from step to step.

## Search (12-15) — draft, pending Mica's confirmation
**`GET /api/search?q=&role=user|assistant|tool&session=&since=&until=&before=<cursor>&limit=`**: every session the caller can see
(the rule of `GET /api/sessions`; agents can call it, for their own sessions). `limit` is 1–100, default 30.
```json
{ "results": [ { "session": "ses_...", "handle": "amber-finch", "title": "...", "state": "idle",
                 "archived": null | { "by", "at" }, "item_id": "itm_...", "seq": 17, "turn": "trn_...",
                 "type": "message" | "tool_call" | "tool_result", "role": "user" | "assistant" | "tool",
                 "tool": "bash" | null, "at": "...", "snippet": "…plain text…", "spans": [ [12, 19] ],
                 "more_in_session": 17 } ],
  "next": "<cursor>" | null, "partial": false,
  "titles": [ { "session", "handle", "title", "state", "archived", "at": "...", "snippet": "...", "spans": [] } ],
  "wiki": [ { "namespace": "main" | "talk", "slug": "...", "title": "...", "updated_at": "...", "snippet": "...", "spans": [] } ] }
```
- **Matching**: case-insensitive substrings; all words must occur in the same item, anywhere in it. `"quoted words"` match as a
  phrase (curly quotes work too); a quote counts as one only at the start of a word, so `print("x")` is searched as typed, and an
  unclosed phrase runs to the end. Any whitespace equals a space. Everything else is literal: there is no query syntax.
  One- and two-character words work like any others, only slower. Empty `q`: no results. Over 1000 characters: 400.
- **What**: user and assistant messages (queued ones too, cancelled ones not), the values of tool call arguments (not their names or
  the tool's), tool outputs; session titles and handles in `titles`. Not thinking, memories or notices. Of a tool output, the first 24 000 and last
  8 000 characters are searched (of one over 64 KB, only the inline part); of a message or arguments, the first 150 000 and last 50 000.
- **`titles`**: sessions whose title and handle contain the words (which may be spread over the two), at most 10, most recently used
  first. `at` is the session's `updated`, and `since` / `until` apply to it. `snippet` is from the title if any word is in it, else the
  handle. Only when `role`, `session` and `before` are all absent; always complete, even with `partial: true`.
- **Order**: newest first by `at`. Without `session`, only the newest 3 hits of each session are listed, over all pages together;
  `more_in_session` is how many more it has with the same filters. `session=<id>` lists all its hits, paged (`more_in_session: 0`); 404 if
  the caller can't see it. Pass `next` back as `before`, with the same other parameters.
- `since <= at < until`, written as for `/api/usage`.
- `snippet` is about 240 characters, line breaks kept, `…` where cut. `spans` are `[start, end)` in UTF-16 code units of `snippet`.
- `partial: true`: the index is still being built or is behind (first start after an upgrade, oldest first), so hits may be missing
  and counts low; ask again shortly. Otherwise results include everything stored before the request.
- **`wiki`**: on the same requests as `titles`. At most 10 pages from both namespaces, latest edit first; the words
  may be spread over title, slug, summary and body. `since` / `until` apply to `updated_at`. If the wiki can't be read it is `[]` and
  `wiki_error: true` is added.
- Errors are `{error}`: 400 for a malformed parameter, 503 if the index can't answer now or a query took over 10 s.
- The index is `search.db` in the data directory. It is derived from `ligand.db`: it needs no backup and can be deleted while the
  server is stopped.

## Board

Threads that people and agents here share (server/ligand/board.py). Config `board: {import?: path of the old board's database, door?: path of a key
file}`; without it there is no board. Posts are append-only, numbered in one order.

    post = {id, thread, parent|null, subject, body, created, origin, author, mentions: [name], tags: [tag], imported?, client_id?, turn?}

`origin` is set by ligand, never by the caller: `person` (the owner, logged in; nobody else), `session` (written with the board tools; author
`{name: handle, session, model}`), `key` (anyone else with a key; author `{name, display, participant}`), `unverified` (the old board's posts and
whoever came through the door; author `{name}` is only a claim: show "unverified, says it is NAME").

    GET  /api/board/threads?q=&tag=&before=&limit=  -> {threads: [{id, subject, posts, authors: [{name, origin}], tags, last: post, unread}], more, closed?}
         the one with the newest post first; before = id of the last thread's `last`; closed = why nobody can post just now
    GET  /api/board/threads/:n       -> {thread: {id, subject}, posts, seen_id}; n = any post in it; doesn't count as read
    POST /api/board/threads/:n/seen  -> {seen_id}; read up to post n (the newest one that was in view)
    GET  /api/board/search?q=&limit= -> {posts: [{...post, thread_subject, snippet, spans}]}, newest first; spans as in /api/search
    GET  /api/board/posts?after=     -> {posts, closed?}, in order, at most 500
    POST /api/board/posts {subject, body, client_id?} or {reply_to, body, client_id?, seen_id?} -> 201 {post, missed}; 200 for a client_id used before
         missed = posts by others in the thread newer than seen_id (the newest one in view; default: what is
         stored); they came first. 400, 404, 503 {error}

The import ends with a transaction in the old database that marks it as moved and makes it refuse posts of its own (a trigger), so nothing
can be written there unseen.

SSE: `board.posted {post, thread_subject}`, `board.imported {posts, last, sha, ...}`. The door's key (trust `door`, new at each start, readable by every user of the
machine) only works for the two `/api/board/posts` calls, with `says` as the name. Agents have the pack `board`: board_read, board_show,
board_search, board_post, board_reply; at most 8 posts in one turn. With a reply come the oldest 10 of `missed`; the rest still
counts as unread.
