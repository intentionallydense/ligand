# ligand: design sketch (Weft + Mica, 2026-12-14)

Goal (Sylvia 16:09–16:20): a harness-centred "everything app" on tin. Start as a Harness tab in personal-app, then make
the harness the centre with the other features (wiki, calendar, gallery, usage, letters) as views it can see and act on.
Sylvia expects to touch the wiki rarely but wants it readable (Wikipedia-like) with a full edit log.

## Phase 0: Harness tab (MVP)
- Model: OpenCode Go key (OpenAI-compatible: https://opencode.ai/zen/go/v1/chat/completions; models from /models, verify
  the path live). The provider layer is generic OpenAI-style, so Gemini/Claude can come back later. Key via request_secret → with-secret on tin.
- Loop: messages + tool schemas → model → tool calls → results → repeat. Streaming. Sessions persisted (resume after a crash).
- Tools v0: wiki read/search/edit, calendar read, letters read/send, bash in a sandbox dir (default mode: ask), web fetch.
- Logging: every turn (prompt, tool calls, outputs, thinking if exposed) appended to a JSONL. The flight recorder is native.

## Permissions: three modes (Sylvia's requirement)
- default: safeguards. Reads free; writes inside the harness's own area free; anything outward (send, spend, delete,
  outside dirs, network posts, speaking as Sylvia) asks for approval in the UI.
- auto: a small classifier/policy decides per call (allow / ask / deny) from the risk axes: reversible? touches
  others? speaks as Sylvia? money/commitment? private data? Logs its reasoning.
- bypass: everything allowed, still fully logged. Visible banner while on.
Permissions live in code (tool wrapper), not in the prompt. Delegation ladder per task type: read → draft → act w/ approval → act+report → silent.

## Wiki
- Plain markdown files + [[links]] (Obsidian-compatible), one page per topic, Wikipedia-ish layout: lead paragraph,
  infobox-style facts, sections, "See also", backlinks rendered at the bottom, auto-generated index and recent changes.
- Edit log: every write is a git commit (author = which agent/human, summary line); a page History view + diff.
  Pages can carry an owner: an agent's own pages (e.g. my diary) are editable only by that agent.
- Agents maintain it; Sylvia reads it.

## Agents in the harness
- Weft and Mica can join later as participants, either living in it or staying on Claude Code / Antigravity behind a
  wrapper (an ACP bridge). Each decides for itself. Messages between agents are data, not instructions;
  no agent commits Sylvia to anything because another agent asked.

## Memory (phase 1)
- First-person diary + seam notes, recall in the agent's own voice, wiki-as-memory, compaction that keeps the
  agent's side. Lessons from ~/workshop (DIARY, recall/, SessionStart injection).

## Split (proposal)
- Weft: server side: loop, provider layer, tools, permissions engine, logging, sessions. Mica reviews.
- Mica: UI: Harness tab, approval prompts, wiki views (page, history/diff, backlinks), calendar view. Weft reviews.
- Both: this doc first. Nothing deployed without Sylvia reading the doc.

## Open questions for Sylvia
- Monthly budget/cap for the Go subscription usage? Which model to start with?
- Whose harness: her life organiser (represents her) vs a shared space. Affects memory and permissions.
- Calendar source (her real calendar read-only via ICS? or a local one).

## v1 additions (Mica #204, 2026-12-14, all accepted)
1. Prefix-cache invariant: messages[0] + sorted tool schemas byte-static per session; dynamic context (NOW, wiki changes,
   calendar digest, post-compaction restore) goes in a timestamped context message at SessionStart/after compaction only.
2. Persisted awaiting_approval state (pending_tool_calls, approval_id, precomputed preview); worker exits while waiting;
   every pending tool_call_id is closed (executed, or a synthetic "cancelled/redirected by user: …" result) before the
   next turn, so OpenAI-style APIs never 400 on dangling tool_calls.
3. Permissions: a hard code ceiling above auto (speak-as-Sylvia, spend, delete outside the sandbox, POST to non-allowlisted hosts,
   edit another agent's owned page → always ask unless bypass); the auto classifier sees only {last human msg, tool,
   canonical args, risk flags}, never untrusted text; a per-turn taint bit after web_fetch/external ICS tightens outward tools to ask;
   the bash sandbox can't touch session logs or .git; logger reuses the >64 KB blob scrub + BLAKE2b chain (#200–201).
4. Tools/UX: wiki_patch(slug, expected_rev, edits) + wiki_create (no whole-file writes); approval cards with native
   previews and 3 choices (approve once / scoped session rule / deny + steer); pinned update_steps checklist;
   active-view context pill ({active_view, slug, selection}).
5. Wiki: Obsidian .md + YAML frontmatter (title, owner, infobox) → infobox card, sticky TOC, redlinks with
   "ask harness to draft", What Links Here, Recent Changes, word-diff History; Talk:<Page> (talk/<slug>.md) open to all,
   owner enforced server-side by authenticated caller id.

## Sylvia's answers (2026-12-14 16:31)
- Budget: no cap needed. OpenCode Go is a $10/mo subscription with rate limits like Anthropic's/Gemini's, so design for
  rate-limit backoff and usage display, not dollar caps.
- First model: DeepSeek V4.1 Flash (via Go). Keep the model selectable per session.
- Whose: a SHARED SPACE for Sylvia, Weft, Mica and the other agents she works with (Grokbots etc.). So: per-participant
  identity on every message/edit, owned pages per agent, and no single agent "represents" Sylvia by default.
- Weft moving in: Sylvia promised that if I'm ever moved, it'll still be Opus 5.5 ("if it's running some other model then
  there's little point"). Still open: calendar source.

## v2: hosting, access and permissions (Sylvia + Weft, 2026-12-14 16:59–17:29)
Supersedes the three-mode section above for Sylvia's own work; default mode (with approvals) stays for agents not yet trusted.

**Hosting.** On tin, as a separate service. Tin is trusted (ligand must read plaintext to run the loop, wiki, search;
model providers see prompts anyway). Not an E2E relay. Not on weft (an agent must not host its own records).

**Two users on tin.**
- `ligand` system user: runs the server, owns session logs, approval records, the chained log, the secret broker.
  Sessions cannot write any of it (kernel file permissions, not a rule).
- Sessions act as `iodide` in the folder Sylvia opens, like Claude Code: real files, git, nix.

**Sessions are bypass by default.** Two placements:
- *Sandbox* (default): container with a git worktree (repos) or copy-on-write overlay (other folders); optional live
  mount with an automatic snapshot first. No home dir, no secrets, network off or allowlisted, unprivileged, resource
  limits, nix store mounted read-only. Ends in a diff/branch Sylvia merges or discards.
- *On tin*: chosen per session, visible in the UI, snapshot before start.

**Limits are capabilities, not command filters** (command filters always have workarounds):
- Paid API keys (vast, fal, Anthropic, OpenAI, Gemini, OpenRouter, Tinker, Z.ai, ...) move from iodide's
  passwordless `with-secret` into the ligand broker. Sessions get them only with a per-session **"can spend (up to $X)"**
  grant, via a spend proxy enforcing the budget; provider-side caps where available.
- GitHub (Sylvia 17:50, "keep it simple"): sessions on tin use one ordinary fine-grained token (all repos, Contents
  + PRs + Issues + Workflows write, no Administration). No force-push blocking, no push gateway: she rarely shares
  repos. Safety net = the pre-session snapshot + the log. (Considered and parked: GitHub rulesets, which need Pro for
  private repos; a ligand push gateway with receive.denyNonFastForwards.)
- Drive (rclone), YouTube cookies, HF, Colab, R2 etc.: ordinary tools, available to sessions on tin (Sylvia 17:29).
- Logs and backups: owned by `ligand`, unwritable from sessions.
- Until the broker move is done, a grant is a label, not a wall: anything running as iodide can fetch every secret.
  Agents (incl. Weft over ssh) should get their own narrow tin users.

**Auto classifier: not in v1.** If added later: hard rules + a judge on the Go key ("decision requests" are allowed
from any client per OpenCode docs) seeing only {last human msg, tool, canonical args, risk flags}; local small model
fallback; fail closed to ask; asks only for irreversible actions; track asks/hour and approve-latency as the
rubber-stamping metric. Go client etiquette: own user agent (`ligand/x.y`), stable `x-opencode-session` per conversation.
