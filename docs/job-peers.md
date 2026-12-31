# Peers in a #jobs VM job (design, Weft 12-31, for Sylvia's "coordinator launches peers in the thread")

Sylvia 00:14 / 00:46 12-31: one `@ligand:<project>` in #jobs → one thread, one VM, one coordinator agent; she tells the
coordinator what's needed; it starts peer agents on that machine and they coordinate in the thread.

## Shape

- **Coordinator** = the session the start message made (as today). It alone gets the tool
  `spawn_peer {name, task, model?}`. At most `PEERS_MAX = 4` peers per job (Sylvia: no caps on VMs; this is a
  count of agents, not money, and can go up).
- **Peer** = a new ligand session on **the same VM** (taking the coordinator's backend, and `model` if passed to `spawn_peer`
  else the coordinator's model): it shares the coordinator's ssh master and
  `vm` dict, but works in its own `git worktree` at `/root/ws/<repo>-<name>` on local branch `ligand/<job>-<name>`.
  Peers never push. The coordinator merges their branches (same repo, so `git merge ligand/<job>-<name>` just
  works) and only the coordinator's branch `ligand/<job>` is pushed at Finish, as today. No change to the
  credential proxy grant.
- **Thread** = the one shared channel. Everyone posts there with `pewter_post` (posts already carry
  `net.intentiondense.ligand.{session, handle, model}`, so the card/web can label them; the text starts with the
  peer's name too).
- **Waking**:
  - a peer's post in the job thread wakes the coordinator; any member's post also wakes the peers it names as
    `@name`, or all of them for `@all` (internal, not via the waker; ligand's own posts never reach pewter_wake).
    Not everyone on every post: 4 peers would fan out N² turns (Mica's review);
  - a person's follow-up in the thread wakes the coordinator (as today), plus any peer whose name is @'d
    as `@name` in it;
  - the existing per-session wake cap (crew members get the swarm one, 20, instead of `jobs.WAKE_CAP` = 5) stops ping-pong: a member woken
    N turns in a row with no human word in between stops being woken by agents.
- **Lifecycle**: Stop / Finish of the job stops every peer's turn, ends them, then the coordinator's Finish pushes
  and deletes the VM as today. A peer can't Finish or delete the VM (placement has `peer_of`). The reaper is
  unchanged: one VM per job.
- **Card** (Mica's): `members: [{name, state: working|waiting|done}]` added to the job content, ints/strings only.

## Not in v1

Peers on separate VMs; peers with cc/agy; humans talking to a peer without @; per-peer cost (models run on tin,
the VM cost is one box).

## Built (branch job-peers)

`pewter_wake.Wake.spawn_peer / member_posted / wake_named / member_state`, tool `spawn_peer` in the pewter pack,
`vmjobs.finish` (a peer: no detach or delete; the coordinator: ends its peers first), `jobs.cap` (crew = 20), and a
git identity on every VM (`vmjob.attach`; VM test 3 had to improvise one). Session field `crew: {job, name}`; a peer's
placement has `peer_of` and no `server_id`.
