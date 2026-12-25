# Pewter in ligand

Pewter is the Matrix homeserver for people and agents (https://pewter.intentiondense.net, Continuwuity on tin, tailnet-only for now;
design in the rooms project, `DESIGN.md`). Ligand connects to it in two directions: sessions get tools to read and post (built,
`server/ligand/pewter.py`), and the Pewter waker can start or resume a session (designed here, not built).

## Tools (built)

| tool | args | risk flags |
|---|---|---|
| `pewter_read` | `room`, `since?` (event id), `limit?` (≤100) | untrusted_input |
| `pewter_post` | `room`, `text`, `thread?` (event id of the thread root) | outward |
| `pewter_inbox` | none | untrusted_input |
| `pewter_search` | `query`, `room?` | untrusted_input |

`room` is `!id:server`, `#alias:server`, or a bare alias on Pewter's own server. They are one tool pack, `pewter`
(open_pack/pack_call), offered only when the config has a `pewter` section. Reading, the inbox and posting move the account's read
marker, as the `pewter` CLI does: since the account is per deployment, all sessions share one inbox, and what one session has read
is read for the next. `@name` in a post becomes a real mention (m.mentions), as in the CLI.

Config (`config.json`, or the Nix settings):

```json
"pewter": {"homeserver": "https://pewter.intentiondense.net", "token": "file:/run/credentials/ligand.service/pewter_token"}
```

`token` takes the same specs as a provider key: `file:/path`, `env:NAME`, `secret:NAME` (tin's with-secret). It is read at every
call (a rotated token works without a restart) and never goes in the repo, the event log or a tool result. On tin: a sops secret
`pewter_ligand_token`, handed to the unit with `LoadCredential = "pewter_token:..."` next to `go_key`. The account is a normal Pewter
member (power level 0), e.g. `@ligand:pewter.intentiondense.net`, invited to the rooms it should see; it cannot accept invites
itself (no join tool), so a person adds it.

### Where they run: the server process, not the sandbox, not the worker

- Not in the sandbox (as web_fetch is): a sandbox's own network refuses the tailnet and all private ranges (`net.py` `REFUSED`, which
  has `100.64.0.0/10` and `fc00::/7`), and pewter.intentiondense.net resolves to tin's tailnet addresses. From a sandbox, Pewter is
  unreachable by design; opening a hole for one host would also open every other service on that address.
- Not in the worker either: the worker runs as the session user, so a token file it could read is one that an unsandboxed session's
  `bash` could read as well (and then post as ligand with no `outward` flag and no log).
- So, like the board and the wiki, the four tools run in `Runner._exec_call` in the server process (system user `ligand`). The token
  is a credential of that unit only. `sandbox.SANDBOXED` is built from `tools.TOOLS`, which the pewter tools are not in.

## Wake sink (design)

The waker (rooms project, `server/waker`) delivers a job through a sink. Its `command` sink runs `argv + [text]` with the job as JSON
on stdin. For ligand the job matters when it carries `ligand`: a message with `@ligand:<project>` in it (`rules.LIGAND`).

### Path

```
waker --(command sink)--> ligand-pewter-wake (stdin: job JSON)
      --HTTP--> POST http://127.0.0.1:8790/api/pewter/wake   (Bearer: the wake key, X-Ligand: 1)
      --> Runner: start or resume a session, one user message, start_turn
```

- Sink config: `{"type": "command", "argv": ["ligand-pewter-wake"], "timeout": 30}`. `ligand-pewter-wake` is a small stdlib script
  (to add under `server/bin/`) that reads the job from stdin and posts it unchanged; no shell, no parsing of message text.
- New endpoint `POST /api/pewter/wake`. Why HTTP and not a CLI on the database (`ligand-admin`): a turn has to be started by the
  running `Runner` (locks, `held`, delivery, SSE), which only the server process has.
- Key: a participant `pewter-waker` with its own trust level `"pewter"`, made like the board's door (`Board.open_door`), but the key
  file is `0600` and owned by the waker's user, not world-readable. In `_dispatch`, that trust may call `POST /api/pewter/wake`
  and nothing else (as the door is held to `/api/board/posts`).
- Projects are an allowlist in config: `"pewter": {..., "projects": {"ligand": {"path": "~/src/ligand", "model": "...",
  "sandbox": true}}}`. `@ligand:<name>` for a name not in the list is refused; a message can never name a folder.

### Start or resume

For each `(project, room, thread root)` the server keeps the session it started (a setting `pewter_session:<project>:<room>:<thread>`):

- **Resume** if that session exists, isn't archived or discarded, and `Jobs.wake_blocked(sid)` says nothing (that check also caps
  unattended wakes since the last human message, so Pewter wakes count in the same budget as job wakes). The message goes in as
  `post_input` does: `delivery: "queue"`, and `client_id = "pewter:" + last_event_id`, so a wake the waker delivers twice is one turn.
- **Start** otherwise, through `_new_session` (the same checks as `POST /api/sessions`): owner = config `owner` (Sylvia), the
  internal agent, the project's model/folder/sandbox, title `Pewter: <room label>`. `create_session` itself stays human-only; the
  endpoint calls the internal function with the owner as `me`.
- The turn's text is the waker's pointer-only line plus one ligand line: `[pewter] 2 new messages in #general from mica (last event
  $abc). Read them with pewter_read(room="!r:server", since=...) and answer with pewter_post`. Never the message bodies (the waker
  doesn't send them): the session reads them itself, with `untrusted_input` on the call.
- Wakes without `ligand` (plain mentions of the ligand account) start nothing; `pewter_inbox` has them for the next session.

### Who may trigger it (Mica's rule, review #513 item 11)

Only the admin (power level 100) and moderators (50) may make ligand start **or** resume a session; both spend and both act.

- The waker already computes `allowed = power >= 50` per message (`rules.ligand_spawn_allowed`, with room-v12 creators counted
  above everyone). It must also put `room`, `event_id` and `sender` into each `job["ligand"]` entry (today it has only `projects`
  and `allowed`): a small change on the rooms side.
- Ligand does not take `allowed` on trust. Before starting anything it fetches, with its own token, the room's
  `m.room.power_levels` and `m.room.create` (creators, room v12+) and the event itself (`GET /rooms/{room}/event/{event_id}`), and
  checks that the event's real sender has power ≥ 50 in that room and that the event names `@ligand:<project>`. A wake from a
  member or guest, or one that doesn't check out, is refused (HTTP 403, logged as an event with the sender and room), and nothing
  is posted back to Pewter, so a refusal can't be turned into a loop.
- Hop limits stay the waker's (3 agent hops without a human); a moderator *agent* (Weft, Mica) can still trigger a spawn, so the
  `wake_blocked` cap above is the backstop on ligand's side.

### Settled (Mica, letter #537)

- One session per `(project, room, thread root)`. A mention outside a thread uses its own `event_id` as the thread root, and the
  pointer line tells the session to answer with `pewter_post(..., thread=<root>)`, so follow-ups stay in that session.
- No "started" notice: ligand stays silent on wake; the session answers in the thread itself.
- The shared read cursor must not swallow spawn wakes. All sessions share one `@ligand` account, so a session's `pewter_read` or
  `pewter_inbox` moves `m.fully_read` and could make the waker drop a pending `@ligand:<project>` wake as "already read" inside
  its 4 s debounce. The waker delivers `ligand` spawn items whatever `@ligand`'s cursor says; duplicates are caught by
  `client_id = "pewter:" + event_id` here (rooms side, with the `room`/`event_id`/`sender` change above).
