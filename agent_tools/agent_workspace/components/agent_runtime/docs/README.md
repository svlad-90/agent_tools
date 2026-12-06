# Agent Runtime Component

Owns agent launch commands, task prompts, runtime environment variables, launch
button state, and agent switch decisions.

Public callers import from `components.agent_runtime.api`.

Runtime command builders keep Codex and Claude Code launch behavior aligned
with the desktop settings:

- default model and reasoning/effort values are passed only when configured;
- Codex receives low-redraw TUI options, including disabled animations by
  default and `tui.disable_mouse_capture=true`;
- Claude Code receives hook settings with `prefersReducedMotion` enabled by
  default, but Agent Workspace does not export `CLAUDE_CODE_DISABLE_MOUSE` so
  Claude's terminal scrollback behavior remains intact;
- both agents receive `AGENT_TOOLS_LIMITED_BASH_OUTPUT_TOKENS`, which controls
  the hook-side Bash output guard.

`ai_agent_environment()` also exports task/session identity variables consumed
by harness hooks, task context injection, status tracking, and task-local log
placement.

`CodexAppServerTransport` owns one private app-server shared by the embedded
Codex windows and report delivery. Each window connects through its own Unix
socket. The proxy matches the response to that window's `thread/start` or
`thread/resume` request, and Agent Workspace saves the returned thread ID with
the local window run ID. A resumed window must confirm the saved thread ID.
Report delivery waits for this confirmation and uses Codex's
`queue --remote --resume` command with the confirmed ID. Agent Workspace starts
Codex in the task directory, so the first `SessionStart` hook can resolve the
task even before the thread ID is saved.
