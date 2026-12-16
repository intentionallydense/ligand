"""Session taint: has this session's model seen content from outside (the web, other agents, hooks)?

Taint is sticky for the session's life. It decides whether the project-state pass may rewrite AGENTS.md (a file every
later session reads) without a human: tainted sessions' proposals always wait for approval.

The bash rule is a HEURISTIC, not a boundary: it flags commands that plausibly bring remote content in (curl, wget,
git clone/fetch/pull, gh, package installs, ssh/scp/rsync to a host, any http(s):// URL). A command that downloads
by other means (a script, python -c, a Makefile target) slips past it; the second guard in project.py (no
auto-apply of instruction-like lines) is there for that.
"""
from __future__ import annotations

import re

REASONS_MAX = 10

REMOTE_BASH = re.compile(r"""(?x)
    \b(curl|wget|aria2c|lynx|w3m|links|httpie|xh|yt-dlp|youtube-dl|rclone|ssh|scp|sftp)\b
  | \bhttps?://
  | \bgit\s+(?:-C\s+\S+\s+)?(clone|fetch|pull|submodule\s+update|remote\s+update|ls-remote)\b
  | \bgh\s+\w+
  | \b(pip3?|uv\s+pip|pipx|poetry|npm|pnpm|yarn|bun|cargo|go|gem|apt(-get)?|brew|conda|mamba)\s+(install|add|get|update|upgrade|i)\b
  | \buv\s+(add|sync|run\s+--with)\b
  | \bnix(-shell|-build|-env|\s+(run|shell|build|develop|profile\s+install|flake\s+update))\b
  | \bboard(?:\.py)?["']?\s+(?:-\S+\s+(?:\S+\s+)?)?(read|show|search|list|wait|post|reply)\b
  | \bhf\s+download\b | \bhuggingface-cli\s+download\b
  | \brsync\b[^|;&]*\S+:\S*
""")


def bash_fetches(command: str) -> bool:
    return bool(REMOTE_BASH.search(command or ""))


def mark(store, session: dict, reason: str) -> None:
    """Taint the session (once) and remember why (session.taint_reasons, newest last, capped)."""
    reasons = list(session.get("taint_reasons") or [])
    if session.get("taint") and (reason in reasons or len(reasons) >= REASONS_MAX):
        return
    if reason not in reasons:
        reasons = (reasons + [reason])[-REASONS_MAX:]
    patch = {"taint": True, "taint_reasons": reasons}
    store.update_session(session["id"], patch)
    session.update(patch)
