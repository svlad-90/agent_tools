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

`CodexAppServerTransport` owns a private app-server used by both the embedded
Codex TUI and non-interactive message delivery. Callers pass its `remote_url`
to the Codex launch builder and deliver messages by thread ID; the transport
uses the Codex CLI's app-server-aware `queue --remote --resume` command rather
than writing terminal input. Agent Workspace enables the hook feature and
harness definitions when it starts the private app-server. Before the first TUI
launch for a task, it creates an empty thread through the app-server and
persists that thread ID; the TUI then resumes it with the initial task prompt.
Consequently the first `SessionStart` hook can resolve the task by session ID.
Like the equivalent dangerous CLI flag, the thread override trusts every loaded
hook, including project and user hooks.
