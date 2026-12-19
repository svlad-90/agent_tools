from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from agent_tools.paf_workspace.task_check import check_task
from agent_tools.paf_workspace.task_check import render_text
from agent_tools.tools.task_context import agent_visible_slots as agent_visible_task_context_slots
from agent_tools.tools.task_context import render_slots as render_task_context_slots

from ...settings.api import AGENT_WORKSPACE_AGENTS
from ...settings.api import AGENT_WORKSPACE_DEFAULT_CLAUDE_PERMISSION_MODE
from ...settings.api import AGENT_WORKSPACE_DEFAULT_CODEX_MODEL
from ...settings.api import AGENT_WORKSPACE_DEFAULT_LIMITED_BASH_HEAD_TOKENS
from ...settings.api import AGENT_WORKSPACE_DEFAULT_LIMITED_BASH_HEARTBEAT_SECONDS
from ...settings.api import AGENT_WORKSPACE_DEFAULT_LIMITED_BASH_HEARTBEAT_TOKENS
from ...settings.api import AGENT_WORKSPACE_DEFAULT_LIMITED_BASH_OUTPUT_TOKENS
from ...settings.api import AGENT_WORKSPACE_DEFAULT_LIMITED_BASH_TAIL_TOKENS
from ...settings.api import AgentModelChoices
from ...settings.api import AgentModelSettings
from ...settings.api import TASK_CONTEXT_PROMPT_INJECTION_DEFAULT
from ...settings.api import ai_agent_model_settings
from ...settings.api import codex_model_choices_info
from ...settings.api import normalize_agent
from ...settings.api import system_prompt_for_model
from ...task_sessions.api import AgentSessionState
from ...task_sessions.api import prepare_task_agent_session
from ...task_sessions.api import task_agent_has_saved_resumable_state
from ...harness_adapter.api import claude_harness_settings
from ...harness_adapter.api import codex_workspace_mcp_config_options
from ...harness_adapter.api import CodexHarnessEvent
from ...harness_adapter.api import merge_claude_workspace_mcp_settings


@dataclass(frozen=True)
class AgentLaunchCommand:
    command: list[str]
    session_state: AgentSessionState
    model_settings: AgentModelSettings


@dataclass(frozen=True)
class AgentLaunchState:
    label_key: str
    reset_enabled: bool


@dataclass(frozen=True)
class AgentSwitchDecision:
    action: str
    agent: str
    current_agent: str | None = None


def append_ai_agent_model_options(
    command: list[str],
    agent: str,
    *,
    model: str = "",
    reasoning_effort: str = "",
) -> None:
    model = model.strip()
    reasoning_effort = reasoning_effort.strip()
    if model:
        command.extend(["--model", model])
    if not reasoning_effort:
        return
    if normalize_agent(agent) == "claude":
        command.extend(["--effort", reasoning_effort])
    else:
        command.extend(["-c", f'model_reasoning_effort="{reasoning_effort}"'])


def append_ai_agent_permission_options(command: list[str], agent: str) -> None:
    if normalize_agent(agent) == "claude":
        command.extend(["--permission-mode", AGENT_WORKSPACE_DEFAULT_CLAUDE_PERMISSION_MODE])


def codex_harness_hook_definition_config_options() -> tuple[str, ...]:
    command = "python3 -m agent_tools.agent_workspace.components.harness_adapter.codex"
    options = []
    for event in CodexHarnessEvent:
        if event is CodexHarnessEvent.ALL:
            continue
        # SessionStart memory has an explicit adapter-side token cap. Disable Codex spilling.
        limit = ",additionalContextLimit=0" if event is CodexHarnessEvent.SESSION_START else ""
        options.append(f'hooks.{event.value}=[{{hooks=[{{type="command",command="{command}"{limit}}}]}}]')
    return tuple(options)


def codex_harness_hook_server_config_options() -> tuple[str, ...]:
    return (
        "features.hooks=true",
        *codex_harness_hook_definition_config_options(),
    )


def append_ai_agent_hook_options(
    command: list[str],
    agent: str,
    *,
    animations_enabled: bool = False,
    workspace: Path | None = None,
    workspace_mcp_enabled: bool = True,
    workspace_mcp_enabled_groups: tuple[str, ...] | None = None,
    workspace_mcp_trusted: bool = False,
    codex_remote: bool = False,
) -> None:
    agent = normalize_agent(agent)
    if agent == "claude":
        settings = claude_harness_settings("python3 -m agent_tools.agent_workspace.components.harness_adapter.claude")
        if workspace_mcp_enabled and workspace is not None:
            settings = merge_claude_workspace_mcp_settings(
                settings,
                workspace,
                enabled_tool_groups=workspace_mcp_enabled_groups,
                trusted=workspace_mcp_trusted,
            )
        settings["prefersReducedMotion"] = not animations_enabled
        command.extend(["--settings", json.dumps(settings, ensure_ascii=False)])
        return
    command.append("--dangerously-bypass-hook-trust")
    if not codex_remote:
        for option in codex_harness_hook_server_config_options():
            command.extend(["-c", option])
    if workspace_mcp_enabled and workspace is not None:
        for option in codex_workspace_mcp_config_options(
            workspace,
            enabled_tool_groups=workspace_mcp_enabled_groups,
            trusted=workspace_mcp_trusted,
        ):
            command.extend(["-c", option])


def append_codex_low_redraw_tui_options(command: list[str], *, animations_enabled: bool = False) -> None:
    if not animations_enabled:
        command.extend(["-c", "tui.animations=false"])


def build_ai_agent_console_command(
    workspace: Path,
    prompt: str,
    agent: str,
    *,
    codex_executable: str,
    claude_executable: str,
    resume: bool = False,
    resume_session_id: str | None = None,
    model: str = "",
    reasoning_effort: str = "",
    codex_animations_enabled: bool = False,
    claude_animations_enabled: bool = False,
    workspace_mcp_enabled: bool = True,
    workspace_mcp_enabled_groups: tuple[str, ...] | None = None,
    workspace_mcp_trusted: bool = False,
    codex_remote_url: str | None = None,
    resume_with_prompt: bool = False,
    codex_cwd: Path | None = None,
) -> list[str]:
    agent = normalize_agent(agent)
    if agent == "claude":
        command = [claude_executable]
        append_ai_agent_permission_options(command, agent)
        append_ai_agent_model_options(command, agent, model=model, reasoning_effort=reasoning_effort)
        append_ai_agent_hook_options(
            command,
            agent,
            animations_enabled=claude_animations_enabled,
            workspace=workspace,
            workspace_mcp_enabled=workspace_mcp_enabled,
            workspace_mcp_enabled_groups=workspace_mcp_enabled_groups,
            workspace_mcp_trusted=workspace_mcp_trusted,
        )
        if resume and resume_session_id:
            command.extend(["--resume", resume_session_id])
        else:
            if resume_session_id:
                command.extend(["--session-id", resume_session_id])
            command.append(prompt)
        return command

    command = [codex_executable]
    if codex_remote_url:
        command.extend(["--remote", codex_remote_url])
    if not (resume and resume_session_id):
        append_ai_agent_model_options(command, agent, model=model, reasoning_effort=reasoning_effort)
    append_ai_agent_hook_options(
        command,
        agent,
        workspace=workspace,
        workspace_mcp_enabled=workspace_mcp_enabled,
        workspace_mcp_enabled_groups=workspace_mcp_enabled_groups,
        workspace_mcp_trusted=workspace_mcp_trusted,
        codex_remote=codex_remote_url is not None,
    )
    append_codex_low_redraw_tui_options(command, animations_enabled=codex_animations_enabled)
    if resume and resume_session_id:
        command.extend(["resume", "--cd", str(codex_cwd or workspace), "--no-alt-screen"])
        command.append(resume_session_id)
        if resume_with_prompt:
            command.append(prompt)
        return command
    command.extend(["--cd", str(codex_cwd or workspace), "--no-alt-screen", prompt])
    return command


def ai_agent_task_context_prompt(
    task: Any,
    workspace: Path,
    suffix: str = "",
    *,
    inject_task_context: bool = TASK_CONTEXT_PROMPT_INJECTION_DEFAULT,
    system_prompt: str = "",
    model_system_prompts: dict[str, str] | None = None,
    model: str = "",
) -> str:
    _ = inject_task_context
    message = (
        f"We are working in workspace task `{task.name}`. "
        f"Workspace: {workspace}. "
        f"Task directory: {task.path}. "
        "Workspace policy is delivered by harness hooks. Task context source "
        "is TASK_CONTEXT.sqlite3 slots; query it when task state is needed. "
        "Use workspace rules for the rest of the workflow."
    )
    if suffix:
        message = f"{message} {suffix}"
    system_prompt = system_prompt_for_model(system_prompt, model_system_prompts or {}, model)
    if not system_prompt:
        return message
    return f"{message}\n\nWorkspace system prompt:\n\n{system_prompt}"


def active_task_context_prompt(task: Any) -> str:
    command = (
        "python3 -m agent_tools.tools.task_context query --task "
        f"{task.path} --format agent"
    )
    try:
        from agent_tools.tools.task_context.memory import MEMORY_INSTRUCTIONS, memory_snapshot

        slots, memory = memory_snapshot(task.path)
        rendered = MEMORY_INSTRUCTIONS + f"\nMemory mode: {memory['mode']}\n\n" + render_task_context_slots(
            slots if memory["mode"] == "consolidation_required" else agent_visible_task_context_slots(slots),
            format_name="agent",
            task_dir=task.path,
        )
    except (OSError, ValueError) as exc:
        rendered = f"Task context query failed: {exc}"
    return (
        "Current task context slots preloaded from `TASK_CONTEXT.sqlite3`.\n\n"
        f"Command result of `{command}`:\n\n"
        f"{rendered.rstrip()}"
    )


def task_check_prompt_suffix(task: Any, workspace: Path) -> str:
    checks = check_task(task.path, workspace=workspace.resolve())
    report = render_text(task.path, checks, errors_only=True)
    if "FAIL " not in report:
        return ""
    return (
        "Task check reported errors before this AI session. Resolve these task "
        "workflow errors before implementing the requested change:\n"
        f"{report}"
    )


def prepare_ai_agent_launch_command(
    task: Any,
    workspace: Path,
    agent: str,
    *,
    codex_model: str,
    codex_reasoning: str,
    claude_model: str,
    claude_effort: str,
    codex_executable: str,
    claude_executable: str,
    prompt_suffix: str = "",
    include_task_check: bool = False,
    inject_task_context: bool = TASK_CONTEXT_PROMPT_INJECTION_DEFAULT,
    system_prompt: str = "",
    model_system_prompts: dict[str, str] | None = None,
    codex_animations_enabled: bool = False,
    claude_animations_enabled: bool = False,
    codex_models: AgentModelChoices | None = None,
    workspace_mcp_enabled_groups: tuple[str, ...] | None = None,
    workspace_mcp_trusted: bool = False,
    codex_remote_url: str | None = None,
    resume_with_prompt: bool = False,
) -> AgentLaunchCommand:
    agent = normalize_agent(agent)
    model_settings = ai_agent_model_settings(
        agent,
        codex_model=codex_model,
        codex_reasoning=codex_reasoning,
        claude_model=claude_model,
        claude_effort=claude_effort,
    )
    session_state = prepare_task_agent_session(
        task,
        workspace,
        agent,
        model=model_settings.model,
        reasoning_effort=model_settings.reasoning_effort,
    )
    if agent == "codex":
        model_choices = codex_models or codex_model_choices_info(use_cli=False)
        requested_model = session_state.model or model_settings.model
        resolved_default_model = (
            model_settings.model
            if (
                model_settings.model in model_choices.choices
                or AGENT_WORKSPACE_DEFAULT_CODEX_MODEL not in model_choices.choices
            )
            else AGENT_WORKSPACE_DEFAULT_CODEX_MODEL
        )
        if (
            model_choices.authoritative
            and requested_model not in model_choices.choices
            and resolved_default_model in model_choices.choices
        ):
            # Keep the persisted thread ID. Resume must continue the existing
            # conversation even when its recorded model has been retired.
            session_state = AgentSessionState(
                agent=session_state.agent,
                resume=session_state.resume,
                session_id=session_state.session_id,
                model=resolved_default_model,
                reasoning_effort=(
                    session_state.reasoning_effort
                    if session_state.reasoning_effort
                    else model_settings.reasoning_effort
                ),
            )
    if session_state.resume:
        model_settings = AgentModelSettings(
            model=session_state.model or model_settings.model,
            reasoning_effort=session_state.reasoning_effort or model_settings.reasoning_effort,
        )
    elif agent == "codex" and model_choices.authoritative:
        model_settings = AgentModelSettings(
            model=resolved_default_model,
            reasoning_effort=model_settings.reasoning_effort,
        )
    _ = include_task_check
    prompt = ai_agent_task_context_prompt(
        task,
        workspace,
        prompt_suffix,
        inject_task_context=inject_task_context,
        system_prompt=system_prompt,
        model_system_prompts=model_system_prompts,
        model=model_settings.model,
    )
    return AgentLaunchCommand(
        command=build_ai_agent_console_command(
            workspace,
            prompt,
            agent,
            codex_executable=codex_executable,
            claude_executable=claude_executable,
            resume=session_state.resume,
            resume_session_id=session_state.session_id,
            model=model_settings.model,
            reasoning_effort=model_settings.reasoning_effort,
            codex_animations_enabled=codex_animations_enabled,
            claude_animations_enabled=claude_animations_enabled,
            workspace_mcp_enabled_groups=workspace_mcp_enabled_groups,
            workspace_mcp_trusted=workspace_mcp_trusted,
            codex_remote_url=codex_remote_url,
            resume_with_prompt=resume_with_prompt,
            # Keep Codex itself in the task directory for fresh and resumed turns.
            codex_cwd=task.path,
        ),
        session_state=session_state,
        model_settings=model_settings,
    )


def ai_agent_environment(
    base_env: dict[str, str],
    task: Any,
    workspace: Path,
    agent: str,
    session_state: AgentSessionState,
    *,
    run_id: str | None = None,
    limited_bash_output_tokens: int = AGENT_WORKSPACE_DEFAULT_LIMITED_BASH_OUTPUT_TOKENS,
    limited_bash_head_tokens: int | None = None,
    limited_bash_tail_tokens: int | None = None,
    limited_bash_heartbeat_seconds: int = AGENT_WORKSPACE_DEFAULT_LIMITED_BASH_HEARTBEAT_SECONDS,
    limited_bash_heartbeat_tokens: int = AGENT_WORKSPACE_DEFAULT_LIMITED_BASH_HEARTBEAT_TOKENS,
    model: str = "",
) -> dict[str, str]:
    env = dict(base_env)
    agent = normalize_agent(agent)
    session_id = session_state.session_id or run_id or f"{agent}-default"
    env["AGENT_TOOLS_AGENT"] = agent
    env["AGENT_TOOLS_SESSION_ID"] = session_id
    env["AGENT_TOOLS_TASK_DIR"] = str(task.path)
    env["AGENT_TOOLS_WORKSPACE"] = str(workspace)
    if model.strip():
        env["AGENT_TOOLS_AGENT_MODEL"] = model.strip()
    env["AGENT_TOOLS_LIMITED_BASH_OUTPUT_TOKENS"] = str(limited_bash_output_tokens)
    env["AGENT_TOOLS_LIMITED_BASH_HEAD_TOKENS"] = str(
        limited_bash_head_tokens
        if limited_bash_head_tokens is not None
        else AGENT_WORKSPACE_DEFAULT_LIMITED_BASH_HEAD_TOKENS
    )
    env["AGENT_TOOLS_LIMITED_BASH_TAIL_TOKENS"] = str(
        limited_bash_tail_tokens
        if limited_bash_tail_tokens is not None
        else AGENT_WORKSPACE_DEFAULT_LIMITED_BASH_TAIL_TOKENS
    )
    env["AGENT_TOOLS_LIMITED_BASH_IDLE_NOTICE_SECONDS"] = str(limited_bash_heartbeat_seconds)
    env["AGENT_TOOLS_LIMITED_BASH_HEARTBEAT_TOKENS"] = str(limited_bash_heartbeat_tokens)
    if session_state.session_id:
        env["AGENT_TOOLS_AGENT_SESSION_ID"] = session_state.session_id
    if run_id:
        env["AGENT_TOOLS_RUN_ID"] = run_id
    return env


def ai_agent_launch_state(*, running: bool, resumable: bool) -> AgentLaunchState:
    if running:
        return AgentLaunchState(label_key="ai_agent_running", reset_enabled=True)
    if resumable:
        return AgentLaunchState(label_key="restore_ai_agent_session", reset_enabled=True)
    return AgentLaunchState(label_key="run_ai_agent", reset_enabled=False)


def ai_agent_launch_state_for_selection(
    task: Any | None,
    workspace: Path,
    agent: str,
    *,
    running_agent: str | None,
) -> AgentLaunchState:
    if task is None:
        return ai_agent_launch_state(running=False, resumable=False)
    agent = normalize_agent(agent)
    running = running_agent == agent
    resumable = task_agent_has_saved_resumable_state(task, agent)
    return ai_agent_launch_state(running=running, resumable=resumable)


def ai_agent_switch_decision(
    agent: str,
    *,
    current_agent: str | None,
    start_if_changed: bool,
) -> AgentSwitchDecision:
    agent = normalize_agent(agent)
    if current_agent is None:
        return AgentSwitchDecision(action="start_selected", agent=agent)
    current_agent = normalize_agent(current_agent)
    if current_agent == agent:
        return AgentSwitchDecision(
            action="activate_current",
            agent=agent,
            current_agent=current_agent,
        )
    if not start_if_changed:
        return AgentSwitchDecision(
            action="keep_current",
            agent=current_agent,
            current_agent=current_agent,
        )
    return AgentSwitchDecision(
        action="confirm_switch",
        agent=agent,
        current_agent=current_agent,
    )


def session_kind_is_agent(session_kind: str) -> bool:
    return session_kind in AGENT_WORKSPACE_AGENTS
