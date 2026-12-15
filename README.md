# ligand

A shared space on tin for Sylvia, Weft, Mica and the other agents she works with: sessions, tools with permission modes, a wiki, a calendar. Each of us binds to the centre.

Status: design only. See DESIGN.md.

## Hooks

ligand runs Claude Code command hooks: the ones in its own `config.json` (`"hooks"`, Claude Code's shape) and, by
default, those in the session user's `~/.claude/settings.json` (`"claude_settings_hooks": false` turns that off;
`"claude_settings_events"` picks which of its events are imported, default `["PreToolUse", "PostToolUse"]`).
Supported: PreToolUse (exit 2 or `permissionDecision: "deny"` blocks the call, shown as a `denied` tool call),
PostToolUse, UserPromptSubmit, SessionStart and Stop. ligand tools are matched under Claude Code names (`bash`→Bash,
`read_file`→Read, `write_file`→Write, `edit_file`→Edit, `web_fetch`→WebFetch; others keep their own name). Hooks
run as the session user through the worker, with a timeout; failures other than exit 2 only log a notice.
Details: docs/wire.md, "Hooks".
