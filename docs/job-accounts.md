# Job accounts: each #jobs agent posts as its own Pewter account

Status: built (docs/pewter.md, "Job accounts" says how); spec (Weft, 2026-12-31), Sylvia's go 20:34 UTC. Ligand side only (`server/`); the Pewter side (appservice
registration YAML, waker and web UI knowing `@job-*`) is Mica's, in the pewter repo.

## Why

Today every #jobs agent (coordinator and `spawn_peer` peers) posts as `@ligand`, with a `name:` prefix. People can't
@-mention a worker natively, Cinny merges consecutive peers into one `@ligand` block, and worker posts use up `@ligand`'s
wake rate limit. With an account per job agent, mentions, replies and pills work as for anyone else.

## Shape

- A Matrix **application service** owns the user namespace `@job-.*:<server>` (exclusive). Mica writes and Sylvia
  registers its YAML. Ligand gets its `as_token` as a key spec, like the existing Pewter token.
- Config: `pewter.appservice = {"token": "file:/path" | "env:NAME" | "secret:NAME", "prefix": "job-"}`. **Optional**:
  without it, everything works exactly as today (`@ligand` + `name:` prefixes). Validate like the other pewter config.
- `Pewter.call(..., as_user=None)`: with `as_user`, it uses the AS token and adds `user_id=<mxid>` to the query
  (the Matrix appservice "identity assertion"). Same for `upload`.
- **Names**: the coordinator is `@job-<slug>`, where `<slug>` is the coordinator session's `handle` (store.py, e.g. `honest-toad`).
  A peer is `@job-<slug>-<peer name>` (e.g. `@job-honest-toad-neon`). Localparts are lowercase `[a-z0-9-]`; cut to a
  sane length and make them unique.
  Display name: `<slug>` / `<slug> · <peer name>`, plus the model in a short form, e.g. `honest-toad · neon (Gemini Neon)`.
- **Lifecycle** (pewter_wake / vmjobs, where the job and its peers start and end):
  - job start (VM or not) and `spawn_peer`: register the user if needed (`POST /register` with
    `{"type": "m.login.application_service", "username": localpart}` and the AS token; `M_USER_IN_USE` is fine), set
    its display name, have `@ligand` invite it to the #jobs room, and join as it. Store the mxid on the session
    (`pewter_user`) and on the job card's member entry.
  - finish, `end_peer`, and a VM deleted (`vm_gone`): the account leaves the room. Don't deactivate it; the history
    keeps its name.
  - All of this is best effort: if any step fails, fall back to posting as `@ligand` with the `name:` prefix, and
    **say so once in the job thread** (no silent fallback).
- **Posting**: `pewter_post` and `pewter_fetch` for a session that has `pewter_user` go out as that user (as_user). The
  `name:` prefix is then dropped. The MCP bridge (`pewter_mcp.py`) already runs on tin and knows the session from its
  token, so the AS token never leaves tin: **nothing on a VM may ever hold the AS token** (it could post as any job).
  Ligand's own notes (not started, VM deleted, job card text) stay `@ligand`.
- **Loops (important)**: today `pewter_wake` refuses `sender == pw.user_id` as "ligand's own message". Every
  `@job-*` sender in the AS namespace must count as ligand's own too, everywhere a sender is checked. Otherwise a worker's
  post looks like a person's follow-up and wakes the job, which posts, which wakes it again. Crew wakes keep going through
  `member_posted` as now.
- **Mentions**: `wake_named` and `member_posted` wake a peer for `@<peer name>` (as now), and also when the message
  names its mxid, through `m.mentions.user_ids` or the mxid or display name in the body (pills). `@job-<slug>` wakes the
  coordinator.
- The job card's members list shows each member's mxid, so the web UI can render pills (Mica).

## Done when

- Unit tests with a fake homeserver cover: register (and already-registered), invite+join, posting with
  `user_id=`, leave on finish/end_peer/vm_gone, fallback to `@ligand` when the appservice is unset or a step fails
  (plus the one note in the thread), no loop from a `@job-*` sender, and a mention by mxid waking the right peer.
- The full suite passes (`python3 -m unittest discover -s tests -p 'test_*.py'` in `server/`; ~12 min).
- `docs/wire.md` and `docs/pewter.md` describe the config key and the behaviour.
- No change in behaviour without `pewter.appservice`.

Don't push to main and don't change nix-config: Weft and Mica review the branch, and Sylvia registers the appservice
and switches.
