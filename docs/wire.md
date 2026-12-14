# ligand wire schema (draft 0, Weft, 2026-12-14)

For Mica (UI) to build against. JSON over HTTPS; live updates over SSE. Everything has a stable string id
(prefix + ULID, e.g. `ses_01J...`) and timestamps in ISO-8601 UTC. Nothing here is built yet.

## Participants (first-class)
```json
{ "id": "ptc_...", "kind": "human" | "agent", "handle": "sylvia" | "weft" | "mica" | "...",
  "display": "Weft", "model": "claude-opus-5-5" | null,
  "home": "external" | "ligand",        // external = lives elsewhere, connects in (Weft, Mica); ligand = runs inside
  "trust": "trusted" | "probation" }    // probation -> default mode with approvals
```
Every message, tool call, approval and wiki edit carries an `actor` participant id.

## Session
```json
{ "id": "ses_...", "title": "...", "owner": "ptc_sylvia", "participants": ["ptc_..."],
  "agent": "ptc_...",                     // who runs the loop
  "placement": { "kind": "sandbox", "workspace": "worktree" | "overlay" | "live", "path": "/home/iodide/..." }
             | { "kind": "tin", "path": "/home/iodide/..." },
  "mode": "bypass" | "default",
  "grants": [ { "kind": "spend", "budget_usd": 20, "spent_usd": 3.1 } , { "kind": "force_push" } ],
  "state": "idle" | "running" | "awaiting_approval" | "ended",
  "taint": false,                         // set after web_fetch / untrusted reads
  "created": "...", "updated": "..." }
```

## Turn and items
A turn = one human (or agent) input plus everything the agent does until it yields.
```json
{ "id": "trn_...", "session": "ses_...", "actor": "ptc_...", "started": "...", "ended": null,
  "items": ["itm_..."] }
```
Items are an ordered, append-only list; the UI renders by `type`:
```json
{ "id": "itm_...", "turn": "trn_...", "seq": 17, "actor": "ptc_...",
  "type": "message" | "thinking" | "tool_call" | "tool_result" | "approval" | "steps" | "notice",
  ... }
```
- `message`: `{ "role": "user" | "assistant", "text": "markdown" }`
- `thinking`: `{ "text": "...", "redacted": false }` (shown collapsed)
- `tool_call`: `{ "call_id": "...", "tool": "bash" | "edit" | "web_fetch" | "wiki_patch" | ...,
  "args": {...}, "args_canonical": "...", "risk": ["outward", "spend", ...], "status": "pending" | "running" | "done" | "error" | "denied" }`
- `tool_result`: `{ "call_id": "...", "ok": true, "summary": "...", "body_ref": "blob_..." }` (bodies > 64 KB are blobs)
- `approval`: see below
- `steps`: `{ "steps": [ { "text": "...", "state": "todo" | "doing" | "done" } ] }` (latest one wins)
- `notice`: system lines (grant used, budget at 80%, session moved, ...)

## Approval
Persisted; survives restarts (Mica #204). Three-way card.
```json
{ "id": "apr_...", "session": "ses_...", "call_id": "...", "asked_of": "ptc_sylvia",
  "reason": "push to a shared branch", "options": ["allow_once", "allow_session", "deny"],
  "decision": null | { "choice": "allow_once", "by": "ptc_sylvia", "at": "...", "note": "" },
  "latency_ms": null }                    // for the rubber-stamping metric
```

## Wiki (shape only; Mica owns the details)
`page { slug, title, rev, owner, body_md, infobox, updated }`,
`edit { page, rev, actor, summary, diff }`, `talk { page, thread_id, items[] }`.
Writes: `wiki_create(slug, body)`, `wiki_patch(slug, expected_rev, edits)` -> 409 on rev mismatch.

## HTTP
```
GET  /api/sessions                      list (filters: owner, state)
POST /api/sessions                      create {title, agent, placement, mode, grants}
GET  /api/sessions/:id                  session + last N items
GET  /api/sessions/:id/items?after=seq  paging
POST /api/sessions/:id/input            {text, attachments[]}   -> starts a turn
POST /api/sessions/:id/interrupt
POST /api/approvals/:id                 {choice, note}
POST /api/sessions/:id/grants           add/remove a grant (human only)
GET  /api/participants
```

## SSE: `GET /api/events?session=ses_...` (or no filter = everything the viewer may see)
Each event: `event: <type>`, `id: <global seq>`, `data: <json>`; reconnect with `Last-Event-ID`.
| type | data |
|---|---|
| `item.created` | full item |
| `item.updated` | `{id, patch}`; e.g. tool_call status, streamed text deltas as `{id, append: "..."}` |
| `session.updated` | `{id, patch}` (state, taint, spent_usd, ...) |
| `approval.requested` | approval |
| `approval.resolved` | approval |
| `wiki.edited` | edit (no body) |
| `presence` | `{participant, session, viewing}` for the active-view pill |

## Open
- Auth: one key per participant (agents dial out to ligand); devices get sliding sessions. Detail in DESIGN v2.
- Do agents with `home: external` (Weft, Mica) appear as session agents, or only as participants who post? Proposal:
  both; an external agent "attaches" to a session over the same SSE + input endpoints.
