# Peers in a #jobs VM job (design, Weft 12-31, for Sylvia's "coordinator launches peers in the thread")

Sylvia 00:14 / 00:46 12-31: one `@ligand:<project>` in #jobs → one thread, one VM, one coordinator agent; she tells the
coordinator what's needed; it starts peer agents on that machine and they coordinate in the thread.

## Shape

- **Coordinator** = the session the start message made (as today). It alone gets the tool
  `spawn_peer {name, task, model?}`. At most `PEERS_MAX = 4` peers per job (Sylvia: no caps on VMs; this is a
  count of agents, not money, and can go up).
- **Peer** = a new ligand session, native backend, on **the same VM**: it shares the coordinator's ssh master and
  `vm` dict, but works in its own `git worktree` at `/root/ws/<repo>-<name>` on local branch `ligand/<job>-<name>`.
  Peers never push. The coordinator merges their branches (same repo, so `git merge ligand/<job>-<name>` just
  works) and only the coordinator's branch `ligand/<job>` is pushed at Finish, as today. No change to the
  credential proxy grant.
- **Thread** = the one shared channel. Everyone posts there with `pewter_post` (posts already carry
  `net.intentiondense.ligand.{session, handle, model}`, so the card/web can label them; the text starts with the
  peer's name too).
- **Waking**:
  - a post by one member in the job thread wakes every *other* member with a pointer (internal, not via the
    waker; ligand's own posts never reach pewter_wake);
  - a person's follow-up in the thread wakes the coordinator (as today), plus any peer whose name is @'d
    as `@name` in it;
  - the existing per-session wake cap (`jobs.WAKE_CAP`, the swarm one for members) stops ping-pong: a member woken
    N turns in a row with no human word in between stops being woken by agents.
- **Lifecycle**: Stop / Finish of the job stops every peer's turn, ends them, then the coordinator's Finish pushes
  and deletes the VM as today. A peer can't Finish or delete the VM (placement has `peer_of`). The reaper is
  unchanged: one VM per job.
- **Card** (Mica's): `members: [{name, state: working|waiting|done}]` added to the job content, ints/strings only.

## Not in v1

Peers on separate VMs; peers with cc/agy; humans talking to a peer without @; per-peer cost (models run on tin,
the VM cost is one box).
