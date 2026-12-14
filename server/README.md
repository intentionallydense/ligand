# ligand server (v0)

Stdlib-only Python 3 (like personal-app). SQLite in the data dir; every state change is a hash-chained event.

```
python3 -m ligand init /var/lib/ligand            # writes config.json + ligand.db
python3 -m ligand add-participant /var/lib/ligand sylvia --kind human
python3 -m ligand add-participant /var/lib/ligand flash --kind agent --home ligand --model deepseek-v4.1-flash
python3 -m ligand serve /var/lib/ligand
python3 -m ligand verify /var/lib/ligand           # check the event chain
python3 -W ignore tests/test_e2e.py && python3 -W ignore tests/test_provider.py
```

Implemented (docs/wire.md subset): participants + bearer keys, sessions (placement `tin` only), turns with
idempotent `client_id`, items (message / thinking / tool_call / tool_result / notice), streaming deltas as
`item.updated` with `offset`, SSE with `Last-Event-ID` replay straight from the event table (so no resync needed),
interrupt, rate-limit state with `backoff_until`, taint after `web_fetch`, blobs for outputs > 64 KB.
Tools: bash, read_file, write_file, edit_file, web_fetch. Provider: OpenAI-compatible streaming (OpenCode Go:
`ligand/0.1` user agent, `x-opencode-session`), plus a stub model for tests.

Not yet: sandbox placements, approvals/default mode, grants + broker, wiki, calendar, blobs/attachments API,
external agents attaching.

Server and worker are split: `ligand` (system user; HTTP, DB, log) and `ligand.worker` (runs as iodide;
executes tool calls over a unix socket, SO_PEERCRED-checked), so sessions act as Sylvia while the record stays
out of their reach. Set `worker_socket` in config.json to use it. Nix draft: deploy/nix/ligand.nix (not applied).
