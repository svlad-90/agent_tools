from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import threading
import time

import pytest
from pytest import MonkeyPatch

from agent_tools.agent_workspace.components.harness_adapter.src.claude_adapter import ClaudeHookEvent
from agent_tools.agent_workspace.components.harness_adapter.src.claude_adapter import ClaudeHookRegistry
from agent_tools.agent_workspace.components.harness_adapter.src.claude_adapter import handle_command_hook as handle_claude_hook
from agent_tools.agent_workspace.components.harness_adapter.src.codex_adapter import CodexHookEvent
from agent_tools.agent_workspace.components.harness_adapter.src.codex_adapter import CodexHookRegistry
from agent_tools.agent_workspace.components.harness_adapter.src.codex_adapter import handle_command_hook as handle_codex_hook
from agent_tools.agent_workspace.components.harness_adapter.src import policy as harness_policy
from agent_tools.agent_workspace.components.harness_adapter.src import limited_bash as limited_bash_src
from agent_tools.agent_workspace.components.harness_adapter.api import AgentType
from agent_tools.agent_workspace.components.harness_adapter.api import HarnessStatusEvent
from agent_tools.agent_workspace.components.harness_adapter.api import clear_harness_debug_events
from agent_tools.agent_workspace.components.harness_adapter.api import clear_harness_status_subscriptions
from agent_tools.agent_workspace.components.harness_adapter.api import claude_workspace_mcp_settings
from agent_tools.agent_workspace.components.harness_adapter.api import codex_workspace_mcp_config_options
from agent_tools.agent_workspace.components.harness_adapter.api import load_harness_debug_events
from agent_tools.agent_workspace.components.harness_adapter.api import load_latest_harness_debug_events_by_task
from agent_tools.agent_workspace.components.harness_adapter.api import notify_workspace_ipc
from agent_tools.agent_workspace.components.harness_adapter.api import record_harness_status
from agent_tools.agent_workspace.components.harness_adapter.api import start_workspace_ipc_server
from agent_tools.agent_workspace.components.harness_adapter.api import subscribe_harness_status
from agent_tools.agent_workspace.components.harness_adapter.src.limited_bash import LimitedBashResult
from agent_tools.agent_workspace.components.harness_adapter.src.limited_bash import _cleanup_limited_bash_logs
from agent_tools.agent_workspace.components.harness_adapter.src.limited_bash import _finalize_log_base
from agent_tools.agent_workspace.components.harness_adapter.src.limited_bash import _mark_log_base_active
from agent_tools.agent_workspace.components.harness_adapter.src.limited_bash import head_limit_from_env
from agent_tools.agent_workspace.components.harness_adapter.src.limited_bash import heartbeat_limit_from_env
from agent_tools.agent_workspace.components.harness_adapter.src.limited_bash import limited_bash_shell_command
from agent_tools.agent_workspace.components.harness_adapter.src.limited_bash import run_limited_bash
from agent_tools.agent_workspace.components.harness_adapter.src.limited_bash import tail_limit_from_env
from agent_tools.agent_workspace.components.harness_adapter.src.claude_policy import register_claude_adapter
from agent_tools.agent_workspace.components.harness_adapter.src.commands import handle_claude_adapter_hook
from agent_tools.agent_workspace.components.harness_adapter.src.commands import handle_codex_adapter_hook
from agent_tools.agent_workspace.components.harness_adapter.src.codex_policy import register_codex_adapter
from agent_tools.agent_workspace.components.settings.api import save_agent_workspace_settings
from agent_tools.agent_workspace.components.task_catalog.api import discover_tasks
from agent_tools.agent_workspace.components.task_sessions.api import save_task_agent_session
from agent_tools.tools.task_context import database_path
from agent_tools.tools.task_context import add_dictionary_terms
from agent_tools.tools.task_context import load_dictionary
from agent_tools.tools.task_context import ensure_database
from agent_tools.tools.task_context import set_slot


def test_harness_adapter_builds_codex_workspace_mcp_config_options(tmp_path: Path) -> None:
    options = codex_workspace_mcp_config_options(tmp_path, python_executable="python")

    assert options == [
        'mcp_servers.agent_tools_workspace.command="python"',
        (
            'mcp_servers.agent_tools_workspace.args=["-m", '
            '"agent_tools.agent_workspace.components.workspace_mcp", '
            '"--workspace", '
            f'"{tmp_path.resolve()}"]'
        ),
        "mcp_servers.agent_tools_workspace.enabled=true",
        'mcp_servers.agent_tools_workspace.default_tools_approval_mode="prompt"',
        "mcp_servers.agent_tools_workspace.startup_timeout_sec=10",
        "mcp_servers.agent_tools_workspace.tool_timeout_sec=60",
        f'mcp_servers.agent_tools_workspace.env.PYTHONPATH="{tmp_path.resolve()}"',
    ]


def test_harness_adapter_builds_trusted_limited_codex_workspace_mcp_config_options(tmp_path: Path) -> None:
    options = codex_workspace_mcp_config_options(
        tmp_path,
        python_executable="python",
        enabled_tool_groups=("search", "task_context"),
        trusted=True,
    )

    assert 'mcp_servers.agent_tools_workspace.default_tools_approval_mode="approve"' in options
    assert (
        'mcp_servers.agent_tools_workspace.args=["-m", '
        '"agent_tools.agent_workspace.components.workspace_mcp", '
        '"--workspace", '
        f'"{tmp_path.resolve()}", '
        '"--enabled-tool-groups", '
        '"search,task_context"]'
    ) in options


def test_harness_adapter_builds_claude_workspace_mcp_settings(tmp_path: Path) -> None:
    settings = claude_workspace_mcp_settings(tmp_path, python_executable="python")

    assert settings == {
        "mcpServers": {
            "agent-tools": {
                "type": "stdio",
                "command": "python",
                "args": [
                    "-m",
                    "agent_tools.agent_workspace.components.workspace_mcp",
                    "--workspace",
                    str(tmp_path.resolve()),
                ],
                "env": {"PYTHONPATH": str(tmp_path.resolve())},
            }
        }
    }


def test_harness_adapter_builds_trusted_claude_workspace_mcp_settings(tmp_path: Path) -> None:
    settings = claude_workspace_mcp_settings(
        tmp_path,
        python_executable="python",
        enabled_tool_groups=("search", "task_context"),
        trusted=True,
    )

    assert settings["allowedTools"] == ["mcp__agent-tools__*"]
    server = settings["mcpServers"]["agent-tools"]
    assert server["args"][-2:] == ["--enabled-tool-groups", "search,task_context"]


def test_harness_adapter_emits_status_updates_for_codex_prompt(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    registry = CodexHookRegistry()
    register_codex_adapter(registry)
    seen: list[HarnessStatusEvent] = []
    clear_harness_status_subscriptions()
    subscribe_harness_status(lambda update: seen.append(update.event))

    result = handle_codex_hook(
        json.dumps({"hook_event_name": CodexHookEvent.USER_PROMPT_SUBMIT.value, "task_dir": str(task_dir), "session_id": "s1"}),
        registry=registry,
    )

    assert result.exit_code == 0
    assert HarnessStatusEvent.USER_PROMPT_RECEIVED in seen
    assert result.stdout == ""


def test_harness_adapter_resolves_task_from_codex_session_id(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    ensure_database(tmp_path)
    session_id = "019feba2-e25e-76e1-9468-aa399758268f"
    task = discover_tasks(tmp_path)[0]
    save_task_agent_session(task, "codex", session_id=session_id)
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    result = handle_codex_hook(
        json.dumps(
            {
                "hook_event_name": CodexHookEvent.PRE_TOOL_USE.value,
                "cwd": str(tmp_path),
                "session_id": session_id,
                "tool_name": "exec_command",
            }
        ),
        registry=registry,
    )
    events = load_harness_debug_events(task_dir, session_id=session_id)

    assert result.exit_code == 0
    assert events[-1].task_dir == task_dir
    assert events[-1].status_event is HarnessStatusEvent.TOOL_STARTED
    assert events[-1].tool_name == "exec_command"


def test_harness_adapter_does_not_treat_workspace_context_as_session_task(tmp_path: Path) -> None:
    _task(tmp_path)
    ensure_database(tmp_path)
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    result = handle_codex_hook(
        json.dumps(
            {
                "hook_event_name": CodexHookEvent.PRE_TOOL_USE.value,
                "cwd": str(tmp_path),
                "session_id": "019feba2-e25e-76e1-9468-aa399758268f",
                "tool_name": "exec_command",
            }
        ),
        registry=registry,
    )

    assert result.exit_code == 0
    assert not (tmp_path / ".agent-workspace-harness-debug.jsonl").exists()


def test_harness_adapter_blocks_codex_stop_after_work_without_task_context_update(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    _codex(registry, task_dir, CodexHookEvent.USER_PROMPT_SUBMIT)
    _codex(registry, task_dir, CodexHookEvent.POST_TOOL_USE)
    result = _codex(registry, task_dir, CodexHookEvent.STOP)

    assert result.exit_code == 0
    output = json.loads(result.stdout)
    assert output["decision"] == "block"
    assert "Stop blocked" in output["reason"]


def test_harness_adapter_allows_codex_stop_after_journal_slot_update(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    _codex(registry, task_dir, CodexHookEvent.USER_PROMPT_SUBMIT)
    _codex(registry, task_dir, CodexHookEvent.POST_TOOL_USE)
    set_slot(task_dir, "operational-memory", "Updated after prompt.", updated_at="2999-01-01T00:00:00+00:00")
    result = _codex(registry, task_dir, CodexHookEvent.STOP)

    assert result.exit_code == 0
    output = json.loads(result.stdout)
    assert "repo-registry is empty" in output["systemMessage"]
    events = load_harness_debug_events(task_dir, session_id="s1")
    assert events[-2].status_event is HarnessStatusEvent.REPO_REGISTRY_MISSING
    assert events[-1].status_event is HarnessStatusEvent.STOP_ALLOWED


def test_harness_adapter_allows_codex_stop_after_any_task_context_slot_update(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    _codex(registry, task_dir, CodexHookEvent.USER_PROMPT_SUBMIT)
    _codex(registry, task_dir, CodexHookEvent.POST_TOOL_USE)
    set_slot(task_dir, "env", "Updated environment state.", updated_at="2999-01-01T00:00:00+00:00")
    result = _codex(registry, task_dir, CodexHookEvent.STOP)

    assert result.exit_code == 0
    output = json.loads(result.stdout)
    assert "repo-registry is empty" in output["systemMessage"]
    events = load_harness_debug_events(task_dir, session_id="s1")
    assert events[-2].status_event is HarnessStatusEvent.REPO_REGISTRY_MISSING
    assert events[-1].status_event is HarnessStatusEvent.STOP_ALLOWED


def test_harness_adapter_allows_codex_stop_silently_after_repo_registry_update(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    repo = task_dir / "dev" / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    _codex(registry, task_dir, CodexHookEvent.USER_PROMPT_SUBMIT)
    _codex(registry, task_dir, CodexHookEvent.POST_TOOL_USE)
    set_slot(task_dir, "repo-registry", "repositories:\n  - path: tasks/sample/dev/repo\n")
    result = _codex(registry, task_dir, CodexHookEvent.STOP)

    assert result.exit_code == 0
    assert result.stdout == ""


def test_harness_adapter_blocks_codex_stop_with_invalid_repo_registry(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    _codex(registry, task_dir, CodexHookEvent.USER_PROMPT_SUBMIT)
    _codex(registry, task_dir, CodexHookEvent.POST_TOOL_USE)
    set_slot(task_dir, "operational-memory", "Updated after prompt.", updated_at="2999-01-01T00:00:00+00:00")
    set_slot(task_dir, "repo-registry", "repositories:\n  - path: dev/not-a-repo\n")
    result = _codex(registry, task_dir, CodexHookEvent.STOP)

    assert result.exit_code == 0
    output = json.loads(result.stdout)
    assert output["decision"] == "block"
    assert "task-context-repo-registry-invalid" in output["reason"]
    events = load_harness_debug_events(task_dir, session_id="s1")
    assert events[-1].status_event is HarnessStatusEvent.TASK_CHECK_FAILED


def test_harness_adapter_precompact_is_silent_when_current(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    registry = ClaudeHookRegistry()
    register_claude_adapter(registry)

    result = handle_claude_hook(
        json.dumps({"hook_event_name": ClaudeHookEvent.PRE_COMPACT.value, "task_dir": str(task_dir), "session_id": "s1"}),
        registry=registry,
    )

    assert result.exit_code == 0
    assert result.stdout == ""


def test_harness_adapter_session_start_clear_injects_context_after_manual_clear(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    result = handle_codex_hook(
        json.dumps(
            {
                "hook_event_name": CodexHookEvent.SESSION_START.value,
                "task_dir": str(task_dir),
                "session_id": "s1",
                "source": "clear",
            }
        ),
        registry=registry,
    )

    assert result.exit_code == 0
    output = json.loads(result.stdout)
    assert "Task state source is TASK_CONTEXT.sqlite3 slots" in output["hookSpecificOutput"]["additionalContext"]


def test_harness_adapter_session_start_injects_workspace_system_prompt(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    task_dir = _task(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("AGENT_TOOLS_AGENT_MODEL", raising=False)
    save_agent_workspace_settings(
        {
            "system_prompt": "Prefer short, concrete answers.",
            "model_system_prompts": {
                "gpt-5.5": "Use GPT 5.5 steering.",
                "sonnet": "Use Sonnet steering.",
            },
        }
    )
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    result = _codex(registry, task_dir, CodexHookEvent.SESSION_START)

    assert result.exit_code == 0
    output = json.loads(result.stdout)
    assert "Workspace system prompt:" in output["hookSpecificOutput"]["additionalContext"]
    assert "Prefer short, concrete answers." in output["hookSpecificOutput"]["additionalContext"]
    assert "Use GPT 5.5 steering." not in output["hookSpecificOutput"]["additionalContext"]

    monkeypatch.setenv("AGENT_TOOLS_AGENT_MODEL", "gpt-5.5")
    result = _codex(registry, task_dir, CodexHookEvent.SESSION_START)
    output = json.loads(result.stdout)
    assert "Prefer short, concrete answers." in output["hookSpecificOutput"]["additionalContext"]
    assert "Use GPT 5.5 steering." in output["hookSpecificOutput"]["additionalContext"]
    assert "Use Sonnet steering." not in output["hookSpecificOutput"]["additionalContext"]


def test_harness_adapter_session_start_degrades_when_adapter_db_is_locked(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    task_dir = _task(tmp_path)
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    def locked_schema(_task_dir: Path) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(harness_policy, "_ensure_adapter_schema", locked_schema)

    result = _codex(registry, task_dir, CodexHookEvent.SESSION_START)

    assert result.exit_code == 0
    output = json.loads(result.stdout)
    assert "Agent Workspace session started." in output["hookSpecificOutput"]["additionalContext"]


def test_harness_adapter_prompt_schema_check_stays_out_of_hot_path(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    task_dir = _task(tmp_path)
    registry = CodexHookRegistry()
    register_codex_adapter(registry)
    original_ensure = harness_policy._ensure_adapter_schema
    schema_checks = 0

    def counting_ensure(task_dir: Path) -> None:
        nonlocal schema_checks
        schema_checks += 1
        original_ensure(task_dir)

    monkeypatch.setattr(harness_policy, "_ensure_adapter_schema", counting_ensure)

    result = _codex(registry, task_dir, CodexHookEvent.USER_PROMPT_SUBMIT)

    assert result.exit_code == 0
    assert schema_checks == 1


def test_harness_adapter_workspace_system_prompt_ignores_default_model_without_runtime_model(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    task_dir = _task(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("AGENT_TOOLS_AGENT_MODEL", raising=False)
    save_agent_workspace_settings(
        {
            "default_codex_model": "gpt-6-astra",
            "system_prompt": "Prefer short, concrete answers.",
            "model_system_prompts": {
                "gpt-6-astra": "Use GPT 6 steering.",
            },
        }
    )
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    result = _codex(registry, task_dir, CodexHookEvent.SESSION_START)

    assert result.exit_code == 0
    output = json.loads(result.stdout)
    assert "Prefer short, concrete answers." in output["hookSpecificOutput"]["additionalContext"]
    assert "Use GPT 6 steering." not in output["hookSpecificOutput"]["additionalContext"]


def test_harness_adapter_workspace_system_prompt_does_not_use_single_model_prompt_fallback(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    task_dir = _task(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("AGENT_TOOLS_AGENT_MODEL", raising=False)
    save_agent_workspace_settings(
        {
            "default_codex_model": "gpt-5.5",
            "system_prompt": "Prefer short, concrete answers.",
            "model_system_prompts": {
                "gpt-6-astra": "Use GPT 6 steering.",
            },
        }
    )
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    result = _codex(registry, task_dir, CodexHookEvent.SESSION_START)

    assert result.exit_code == 0
    output = json.loads(result.stdout)
    assert "Prefer short, concrete answers." in output["hookSpecificOutput"]["additionalContext"]
    assert "Use GPT 6 steering." not in output["hookSpecificOutput"]["additionalContext"]


def test_harness_adapter_compacted_session_start_injects_workspace_system_prompt(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    task_dir = _task(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    save_agent_workspace_settings({"system_prompt": "Preserve important state with low noise."})
    registry = ClaudeHookRegistry()
    register_claude_adapter(registry)

    result = handle_claude_hook(
        json.dumps(
            {
                "hook_event_name": ClaudeHookEvent.SESSION_START.value,
                "task_dir": str(task_dir),
                "session_id": "s1",
                "source": "compact",
            }
        ),
        registry=registry,
    )

    assert result.exit_code == 0
    additional_context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "Preserve important state with low noise." in additional_context
    assert additional_context.index("Workspace system prompt:") < additional_context.index("Test goal.")


def test_harness_adapter_workspace_ipc_delivers_event(tmp_path: Path) -> None:
    seen = []
    delivered_event = threading.Event()

    def on_event(event) -> None:
        seen.append(event)
        delivered_event.set()

    server = start_workspace_ipc_server(tmp_path, on_event)
    if server is None:
        pytest.skip("workspace IPC server is unavailable in this environment")
    try:
        delivered = notify_workspace_ipc(
            tmp_path,
            "test_event",
            {
                "task_dir": str(tmp_path / "tasks" / "sample"),
                "agent_type": "codex",
                "session_id": "s1",
                "request_id": "r1",
            },
        )
        assert delivered is True
        assert delivered_event.wait(1.0)
    finally:
        server.close()

    assert len(seen) == 1
    assert seen[0].event_type == "test_event"
    assert seen[0].payload["session_id"] == "s1"


def test_harness_status_is_forwarded_to_workspace_ipc(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    seen = []
    delivered_event = threading.Event()

    def on_event(event) -> None:
        seen.append(event)
        delivered_event.set()

    server = start_workspace_ipc_server(tmp_path, on_event)
    if server is None:
        pytest.skip("workspace IPC server is unavailable in this environment")
    try:
        record_harness_status(
            task_dir,
            agent_type=AgentType.CODEX,
            session_id="thread-1",
            event=HarnessStatusEvent.TOOL_STARTED,
            icon="tool",
            message="Tool use started.",
            tool_name="Bash",
            tool_detail="private command detail",
            outcome="started",
        )
        assert delivered_event.wait(1.0)
    finally:
        server.close()

    assert len(seen) == 1
    assert seen[0].event_type == "harness_status"
    assert seen[0].payload["task_dir"] == str(task_dir.resolve())
    assert seen[0].payload["session_id"] == "thread-1"
    assert seen[0].payload["tool_name"] == "Bash"


def test_harness_adapter_precompact_logs_pending_codex_checkpoint_when_journal_is_stale(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    clear_harness_debug_events(tmp_path)
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    _codex(registry, task_dir, CodexHookEvent.USER_PROMPT_SUBMIT)
    _codex(registry, task_dir, CodexHookEvent.POST_TOOL_USE)
    result = _codex(registry, task_dir, CodexHookEvent.PRE_COMPACT)
    events = load_harness_debug_events(task_dir, session_id="s1")

    assert result.exit_code == 0
    assert result.stdout == ""
    assert events[-1].hook_event == "pre_compact"
    assert events[-1].status_event is HarnessStatusEvent.JOURNAL_REQUIRED
    assert events[-1].outcome == "pending"


def test_harness_adapter_precompact_refreshes_dictionary_once_per_context_fingerprint(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    task_dir = _task(tmp_path)
    clear_harness_debug_events(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    save_agent_workspace_settings(
        {
            "inject_task_context_prompt": True,
            "task_dictionary_auto_discovery": True,
        }
    )
    add_dictionary_terms(task_dir, ["CONFIG_ALREADY_PERSISTED"])
    dictionary = load_dictionary(task_dir)
    set_slot(task_dir, "findings", "CONFIG_HARNESS_ADAPTER " * 5)
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    ensure = harness_policy.ensure_database

    def ensure_after_start(path: Path) -> None:
        events = load_harness_debug_events(task_dir, session_id="s1")
        assert events[-1].hook_event == "pre_compact"
        assert events[-1].outcome == "started"
        ensure(path)

    monkeypatch.setattr(harness_policy, "ensure_database", ensure_after_start)
    compile_dictionary = harness_policy.compile_dictionary
    compiled: list[Path] = []

    def track_compile(path: Path) -> int:
        compiled.append(path)
        return compile_dictionary(path)

    monkeypatch.setattr(harness_policy, "compile_dictionary", track_compile)
    first = _codex(registry, task_dir, CodexHookEvent.PRE_COMPACT)
    repeated = _codex(registry, task_dir, CodexHookEvent.PRE_COMPACT)
    set_slot(task_dir, "findings", "CONFIG_RUNTIME_HANDOFF " * 5)
    changed = _codex(registry, task_dir, CodexHookEvent.PRE_COMPACT)
    events = load_harness_debug_events(task_dir, session_id="s1")

    for result in (first, repeated, changed):
        assert result.exit_code == 0
        assert result.stdout == ""
    compact_events = [event for event in events if event.hook_event == "pre_compact"]
    assert [event.outcome for event in compact_events] == ["started", "allowed"] * 3
    assert compiled == [task_dir, task_dir]
    assert [event.message for event in compact_events[1::2]] == [
        "PreCompact checkpoint passed; task dictionary refreshed.",
        "PreCompact checkpoint passed.",
        "PreCompact checkpoint passed; task dictionary refreshed.",
    ]
    refreshed_dictionary = load_dictionary(task_dir)
    assert refreshed_dictionary[:len(dictionary)] == dictionary
    assert {"CONFIG_HARNESS_ADAPTER", "CONFIG_RUNTIME_HANDOFF"} <= {
        entry.value for entry in refreshed_dictionary
    }


def test_harness_adapter_loads_latest_matching_event_from_debug_tail(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    other_task = tmp_path / "tasks" / "other"
    other_task.mkdir(parents=True)
    clear_harness_debug_events(tmp_path)

    record_harness_status(
        task_dir,
        agent_type=AgentType.CODEX,
        session_id="s1",
        event=HarnessStatusEvent.HOOK_OBSERVED,
        icon="first",
        message="first event",
        outcome="observed",
    )
    record_harness_status(
        task_dir,
        agent_type=AgentType.CODEX,
        session_id="s1",
        event=HarnessStatusEvent.TOOL_FINISHED,
        icon="latest",
        message="latest matching event",
        outcome="finished",
    )
    for index in range(20):
        record_harness_status(
            other_task,
            agent_type=AgentType.CODEX,
            session_id="s1",
            event=HarnessStatusEvent.HOOK_OBSERVED,
            icon=str(index),
            message="other task event",
            outcome="observed",
        )

    events = load_harness_debug_events(task_dir, session_id="s1", limit=1)

    assert len(events) == 1
    assert events[0].icon == "latest"
    assert events[0].status_event is HarnessStatusEvent.TOOL_FINISHED


def test_harness_adapter_loads_latest_debug_event_snapshot_by_task(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    other_task = tmp_path / "tasks" / "other"
    other_task.mkdir(parents=True)
    clear_harness_debug_events(tmp_path)

    record_harness_status(
        task_dir,
        agent_type=AgentType.CODEX,
        session_id="s1",
        event=HarnessStatusEvent.HOOK_OBSERVED,
        icon="old",
        message="old event",
        outcome="observed",
    )
    record_harness_status(
        other_task,
        agent_type=AgentType.CLAUDE,
        session_id="s2",
        event=HarnessStatusEvent.USER_PROMPT_RECEIVED,
        icon="other",
        message="other event",
        outcome="handled",
    )
    record_harness_status(
        task_dir,
        agent_type=AgentType.CODEX,
        session_id="s1",
        event=HarnessStatusEvent.TOOL_FINISHED,
        icon="new",
        message="new event",
        outcome="finished",
    )

    events = load_latest_harness_debug_events_by_task(tmp_path)

    assert events[task_dir].icon == "new"
    assert events[task_dir].status_event is HarnessStatusEvent.TOOL_FINISHED
    assert events[other_task].icon == "other"


def test_harness_adapter_precompact_logs_pending_claude_checkpoint_when_journal_is_stale(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    clear_harness_debug_events(tmp_path)
    registry = ClaudeHookRegistry()
    register_claude_adapter(registry)

    _claude(registry, task_dir, ClaudeHookEvent.USER_PROMPT_SUBMIT)
    _claude(registry, task_dir, ClaudeHookEvent.POST_TOOL_USE)
    result = _claude(registry, task_dir, ClaudeHookEvent.PRE_COMPACT)
    events = load_harness_debug_events(task_dir, session_id="s1")

    assert result.exit_code == 0
    assert result.stdout == ""
    assert events[-1].hook_event == "pre_compact"
    assert events[-1].status_event is HarnessStatusEvent.JOURNAL_REQUIRED
    assert events[-1].outcome == "pending"


def test_harness_adapter_postcompact_defers_context_injection(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    registry = ClaudeHookRegistry()
    register_claude_adapter(registry)

    result = handle_claude_hook(
        json.dumps(
            {
                "hook_event_name": ClaudeHookEvent.POST_COMPACT.value,
                "task_dir": str(task_dir),
                "session_id": "s1",
            }
        ),
        registry=registry,
    )

    assert result.exit_code == 0
    assert result.stdout == ""


def test_harness_adapter_claude_context_injection_names_hook_event(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    registry = ClaudeHookRegistry()
    register_claude_adapter(registry)

    result = handle_claude_hook(
        json.dumps(
            {
                "hook_event_name": ClaudeHookEvent.SESSION_START.value,
                "task_dir": str(task_dir),
                "session_id": "s1",
            }
        ),
        registry=registry,
    )

    hook_output = json.loads(result.stdout)["hookSpecificOutput"]
    assert hook_output["hookEventName"] == "SessionStart"
    assert "Agent Workspace session started" in hook_output["additionalContext"]


def test_harness_adapter_compacted_session_start_injects_legacy_for_consolidation(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    from agent_tools.lib.database import connect_task_database

    with connect_task_database(task_dir) as connection:
        connection.execute("INSERT INTO task_context_slots VALUES (?, ?, ?)",
                           ("legacy", "Old imported context.", "2025-01-01T00:00:00+00:00"))
    registry = ClaudeHookRegistry()
    register_claude_adapter(registry)

    result = handle_claude_hook(
        json.dumps(
            {
                "hook_event_name": ClaudeHookEvent.SESSION_START.value,
                "task_dir": str(task_dir),
                "session_id": "s1",
                "source": "compact",
            }
        ),
        registry=registry,
    )

    assert result.exit_code == 0
    additional_context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "Test goal." in additional_context
    assert "Old imported context." in additional_context
    assert "## Legacy" in additional_context


def test_harness_adapter_codex_command_entrypoint_registers_default_adapter(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)

    result = handle_codex_adapter_hook(
        json.dumps({"hook_event_name": CodexHookEvent.USER_PROMPT_SUBMIT.value, "task_dir": str(task_dir), "session_id": "s1"})
    )

    assert result.exit_code == 0
    assert result.stdout == ""


def test_harness_adapter_claude_command_entrypoint_registers_default_adapter(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)

    result = handle_claude_adapter_hook(
        json.dumps({"hook_event_name": ClaudeHookEvent.USER_PROMPT_SUBMIT.value, "task_dir": str(task_dir), "session_id": "s1"})
    )

    assert result.exit_code == 0
    assert result.stdout == ""


def test_harness_adapter_records_debug_events_with_tool_name(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    clear_harness_debug_events(tmp_path)
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    result = handle_codex_hook(
        json.dumps(
            {
                "hook_event_name": CodexHookEvent.PRE_TOOL_USE.value,
                "task_dir": str(task_dir),
                "session_id": "s1",
                "tool_name": "exec_command",
                "tool_input": {"command": "python3 -m pytest agent_tools/agent_workspace/components/harness_adapter/tests"},
            }
        ),
        registry=registry,
    )
    events = load_harness_debug_events(task_dir, session_id="s1")

    assert result.exit_code == 0
    assert events[-1].hook_event == "pre_tool_use"
    assert events[-1].status_event is HarnessStatusEvent.TOOL_STARTED
    assert events[-1].tool_name == "exec_command"
    assert events[-1].tool_detail.startswith("python3 -m pytest")
    assert events[-1].outcome == "started"
    with sqlite3.connect(database_path(task_dir)) as connection:
        table = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'harness_debug_events'"
        ).fetchone()
    assert table is None


def test_harness_adapter_codex_rewrites_bash_to_limited_bash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    task_dir = _task(tmp_path)
    workdir = task_dir / "dev"
    registry = CodexHookRegistry()
    register_codex_adapter(registry)
    monkeypatch.setenv("AGENT_TOOLS_LIMITED_BASH_OUTPUT_TOKENS", "700")

    result = handle_codex_hook(
        json.dumps(
            {
                "hook_event_name": CodexHookEvent.PRE_TOOL_USE.value,
                "task_dir": str(task_dir),
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {"command": "printf hello", "description": "small", "workdir": str(workdir)},
            }
        ),
        registry=registry,
    )

    hook_output = json.loads(result.stdout)["hookSpecificOutput"]
    assert hook_output["hookEventName"] == "PreToolUse"
    assert hook_output["permissionDecision"] == "allow"
    assert hook_output["updatedInput"]["description"] == "small"
    assert "limited_bash" in hook_output["updatedInput"]["command"]
    assert "--command 'printf hello'" in hook_output["updatedInput"]["command"]
    assert "--command-b64" not in hook_output["updatedInput"]["command"]
    assert "--limit 700" in hook_output["updatedInput"]["command"]
    assert hook_output["updatedInput"]["cwd"] == str(workdir)
    assert hook_output["updatedInput"]["workdir"] == str(workdir)


def test_harness_adapter_codex_preserves_bash_workdir(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    workdir = task_dir / "dev"
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    result = handle_codex_hook(
        json.dumps(
            {
                "hook_event_name": CodexHookEvent.PRE_TOOL_USE.value,
                "task_dir": str(task_dir),
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {"command": "pwd", "workdir": str(workdir)},
            }
        ),
        registry=registry,
    )

    hook_output = json.loads(result.stdout)["hookSpecificOutput"]
    assert f"--cwd {workdir}" in hook_output["updatedInput"]["command"]
    assert hook_output["updatedInput"]["cwd"] == str(workdir)
    assert hook_output["updatedInput"]["workdir"] == str(workdir)


@pytest.mark.parametrize(
    "cwd_key",
    (
        "cwd",
        "workdir",
        "working_dir",
        "workingDirectory",
        "working_directory",
        "currentWorkingDirectory",
        "current_working_directory",
        "directory",
    ),
)
def test_harness_adapter_codex_accepts_tool_workdir_aliases(tmp_path: Path, cwd_key: str) -> None:
    task_dir = _task(tmp_path)
    workdir = task_dir / "dev" / "repo with spaces"
    workdir.mkdir(parents=True)
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    result = handle_codex_hook(
        json.dumps(
            {
                "hook_event_name": CodexHookEvent.PRE_TOOL_USE.value,
                "task_dir": str(task_dir),
                "cwd": str(tmp_path / "workspace-root"),
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {"command": "pwd", cwd_key: str(workdir)},
            }
        ),
        registry=registry,
    )

    hook_output = json.loads(result.stdout)["hookSpecificOutput"]
    command = hook_output["updatedInput"]["command"]
    assert f"cd {shlex.quote(str(workdir))}" in command
    assert f"--cwd {shlex.quote(str(workdir))}" in command
    assert hook_output["updatedInput"]["cwd"] == str(workdir)
    assert hook_output["updatedInput"]["workdir"] == str(workdir)


@pytest.mark.parametrize("container_key", ("input", "arguments", "parameters"))
def test_harness_adapter_codex_accepts_nested_tool_workdir(tmp_path: Path, container_key: str) -> None:
    task_dir = _task(tmp_path)
    workdir = task_dir / "dev" / "repo with spaces"
    workdir.mkdir(parents=True)
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    result = handle_codex_hook(
        json.dumps(
            {
                "hook_event_name": CodexHookEvent.PRE_TOOL_USE.value,
                "task_dir": str(task_dir),
                "cwd": str(tmp_path / "workspace-root"),
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {"command": "pwd"},
                "tool": {container_key: {"working_dir": str(workdir)}},
            }
        ),
        registry=registry,
    )

    hook_output = json.loads(result.stdout)["hookSpecificOutput"]
    command = hook_output["updatedInput"]["command"]
    assert f"cd {shlex.quote(str(workdir))}" in command
    assert f"--cwd {shlex.quote(str(workdir))}" in command
    assert hook_output["updatedInput"]["cwd"] == str(workdir)
    assert hook_output["updatedInput"]["workdir"] == str(workdir)


def test_harness_adapter_codex_reads_nested_tool_working_directory(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    workdir = task_dir / "dev"
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    result = handle_codex_hook(
        json.dumps(
            {
                "hook_event_name": CodexHookEvent.PRE_TOOL_USE.value,
                "task_dir": str(task_dir),
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {"command": "pwd"},
                "tool": {"input": {"working_dir": str(workdir)}},
            }
        ),
        registry=registry,
    )

    hook_output = json.loads(result.stdout)["hookSpecificOutput"]
    assert f"--cwd {workdir}" in hook_output["updatedInput"]["command"]
    assert hook_output["updatedInput"]["cwd"] == str(workdir)
    assert hook_output["updatedInput"]["workdir"] == str(workdir)


def test_harness_adapter_codex_keeps_bash_runner_workdir_without_tool_workdir(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    workspace = tmp_path / "workspace"
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    result = handle_codex_hook(
        json.dumps(
            {
                "hook_event_name": CodexHookEvent.PRE_TOOL_USE.value,
                "task_dir": str(task_dir),
                "cwd": str(workspace),
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {"command": "pwd"},
            }
        ),
        registry=registry,
    )

    hook_output = json.loads(result.stdout)["hookSpecificOutput"]
    assert "cd " not in hook_output["updatedInput"]["command"]
    assert "--cwd" not in hook_output["updatedInput"]["command"]
    assert str(workspace) not in hook_output["updatedInput"]["command"]
    assert "cwd" not in hook_output["updatedInput"]
    assert "workdir" not in hook_output["updatedInput"]


def test_harness_adapter_claude_rewrites_bash_to_limited_bash(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    workdir = task_dir / "dev"
    registry = ClaudeHookRegistry()
    register_claude_adapter(registry)

    result = handle_claude_hook(
        json.dumps(
            {
                "hook_event_name": ClaudeHookEvent.PRE_TOOL_USE.value,
                "task_dir": str(task_dir),
                "session_id": "s1",
                "tool_name": "Bash",
                "tool_input": {"command": "printf hello", "workdir": str(workdir)},
            }
        ),
        registry=registry,
    )

    hook_output = json.loads(result.stdout)["hookSpecificOutput"]
    assert hook_output["hookEventName"] == "PreToolUse"
    assert hook_output["permissionDecision"] == "allow"
    assert "limited_bash" in hook_output["updatedInput"]["command"]
    assert hook_output["updatedInput"]["cwd"] == str(workdir)
    assert hook_output["updatedInput"]["workdir"] == str(workdir)


def test_limited_bash_blocks_large_output_and_keeps_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    task_dir = _task(tmp_path)
    monkeypatch.setenv("AGENT_TOOLS_TASK_DIR", str(task_dir))

    output = " ".join(f"word{i}" for i in range(80))
    result = run_limited_bash(f"printf {shlex.quote(output)}", limit=5, cwd=tmp_path)

    assert result.exit_code == 2
    assert result.exceeded is True
    assert result.output_tokens > 5
    assert result.log_base is not None
    assert result.log_base.with_suffix(".stdout.log").read_text(encoding="utf-8") == output
    assert result.log_base.with_suffix(".stderr.log").exists()
    captured = capsys.readouterr()
    captured_output = captured.out + captured.err
    assert "--- limited_bash: output limit reached ---" in captured_output
    assert "The command is still running, but the visible output was capped." in captured_output
    assert "limited_bash will exit with code 2 because output was truncated" in captured_output
    assert "--- limited_bash: final overflow summary ---" in captured_output
    assert "Configured limit: 5 estimated tokens." in captured_output
    assert "Full live logs:" in captured_output
    assert "Full logs:" in captured_output


def test_limited_bash_reads_split_budget_environment() -> None:
    env = {
        "AGENT_TOOLS_LIMITED_BASH_OUTPUT_TOKENS": "1200",
        "AGENT_TOOLS_LIMITED_BASH_HEAD_TOKENS": "2000",
        "AGENT_TOOLS_LIMITED_BASH_TAIL_TOKENS": "3000",
        "AGENT_TOOLS_LIMITED_BASH_HEARTBEAT_TOKENS": "700",
    }

    assert head_limit_from_env(env) == 2000
    assert tail_limit_from_env(env) == 3000
    assert heartbeat_limit_from_env(env) == 700


def test_limited_bash_overflow_keeps_head_and_tail_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    task_dir = _task(tmp_path)
    monkeypatch.setenv("AGENT_TOOLS_TASK_DIR", str(task_dir))

    result = run_limited_bash("seq 1 30", limit=5, cwd=tmp_path)

    assert result.exceeded is True
    assert result.log_base is not None
    assert result.log_base.with_suffix(".stdout.log").read_text(encoding="utf-8") == "\n".join(str(i) for i in range(1, 31)) + "\n"
    captured = capsys.readouterr()
    captured_output = captured.out + captured.err
    assert "Full live logs:" in captured_output
    assert "STDOUT LAST 20 LINES:" in captured_output
    assert "30\n" in captured_output


def test_limited_bash_overflow_reserves_stderr_tail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    task_dir = _task(tmp_path)
    monkeypatch.setenv("AGENT_TOOLS_TASK_DIR", str(task_dir))

    command = (
        "for i in $(seq 1 200); do echo stdout-$i; done; "
        "echo 'stderr: incompatible pointer type' >&2; "
        "echo 'ninja: build stopped: subcommand failed' >&2"
    )
    result = run_limited_bash(command, limit=20, cwd=tmp_path)

    assert result.exceeded is True
    captured = capsys.readouterr()
    captured_output = captured.out + captured.err
    assert "STDERR LAST 20 LINES:" in captured_output
    assert "stderr: incompatible pointer type" in captured_output
    assert "ninja: build stopped: subcommand failed" in captured_output


def test_limited_bash_does_not_keep_logs_for_output_under_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    task_dir = _task(tmp_path)
    monkeypatch.setenv("AGENT_TOOLS_TASK_DIR", str(task_dir))

    result = run_limited_bash("printf ok", limit=100, cwd=tmp_path)

    assert result.exit_code == 0
    assert result.exceeded is False
    assert result.log_base is None
    assert capsys.readouterr().out == "ok"
    log_dir = task_dir / "report" / "logs" / "limited-bash"
    assert not log_dir.exists() or list(log_dir.iterdir()) == []


def test_limited_bash_keeps_recent_persisted_logs_on_next_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    task_dir = _task(tmp_path)
    monkeypatch.setenv("AGENT_TOOLS_TASK_DIR", str(task_dir))

    first = run_limited_bash("sleep 0.05; printf first", limit=100, cwd=tmp_path, idle_notice_seconds=0.01)
    assert first.log_base is not None
    stale_log = first.log_base.with_suffix(".stdout.log")
    assert stale_log.is_file()

    second = run_limited_bash("sleep 0.05; printf second", limit=100, cwd=tmp_path, idle_notice_seconds=0.01)

    capsys.readouterr()
    assert second.log_base is not None
    assert stale_log.read_text(encoding="utf-8") == "first"
    assert second.log_base.with_suffix(".stdout.log").read_text(encoding="utf-8") == "second"


def test_limited_bash_log_cleanup_preserves_active_parallel_runs(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    old_base = log_dir / "limited_bash_2026_01_01_00_00_00_1_old"
    active_base = log_dir / "limited_bash_2026_01_01_00_00_01_1_active"
    current_base = log_dir / "limited_bash_2026_01_01_00_00_02_1_current"
    old_base.mkdir()
    active_base.mkdir()
    current_base.mkdir()
    (old_base / "limited_bash.stdout.log").write_text("old", encoding="utf-8")
    (active_base / "limited_bash.stdout.log").write_text("active", encoding="utf-8")
    (current_base / "limited_bash.stdout.log").write_text("current", encoding="utf-8")
    (old_base / "run.meta").write_text("started_at=1.0\nfinished_at=2.0\n", encoding="utf-8")
    _mark_log_base_active(active_base / "limited_bash")
    _mark_log_base_active(current_base / "limited_bash")

    _cleanup_limited_bash_logs(log_dir, keep_latest_completed=False)

    assert not old_base.exists()
    assert active_base.is_dir()
    assert current_base.is_dir()

    _finalize_log_base(active_base / "limited_bash", keep_completed=True)

    assert active_base.is_dir()
    assert current_base.is_dir()

    _finalize_log_base(current_base / "limited_bash", keep_completed=True)

    assert active_base.is_dir()
    assert current_base.is_dir()


def test_limited_bash_log_cleanup_drops_stale_active_markers(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    active_dir = log_dir / ".active"
    stale_base = log_dir / "limited_bash_2026_01_01_00_00_00_999_stale"
    live_base = log_dir / "limited_bash_2026_01_01_00_00_01_1_live"
    stale_base.mkdir(parents=True)
    live_base.mkdir()
    active_dir.mkdir()
    (stale_base / "limited_bash.stdout.log").write_text("stale", encoding="utf-8")
    (live_base / "limited_bash.stdout.log").write_text("live", encoding="utf-8")
    (active_dir / stale_base.name).write_text("pid=999999999\nstarted_at=1.0\n", encoding="utf-8")
    _mark_log_base_active(live_base / "limited_bash")

    _cleanup_limited_bash_logs(log_dir, keep_latest_completed=False)

    assert not stale_base.exists()
    assert not (active_dir / stale_base.name).exists()
    assert live_base.is_dir()


def test_limited_bash_log_cleanup_drops_marker_without_run_dir(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    active_dir = log_dir / ".active"
    stale_name = "limited_bash_2026_01_01_00_00_00_2_stale"
    active_dir.mkdir(parents=True)
    (active_dir / stale_name).write_text(f"pid={os.getpid()}\nstarted_at={time.time():.6f}\n", encoding="utf-8")

    _cleanup_limited_bash_logs(log_dir, keep_latest_completed=False)

    assert not (active_dir / stale_name).exists()


def test_limited_bash_log_cleanup_drops_reused_pid_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_dir = tmp_path / "logs"
    active_dir = log_dir / ".active"
    run_dir = log_dir / "limited_bash_2026_01_01_00_00_00_2_stale"
    run_dir.mkdir(parents=True)
    active_dir.mkdir()
    (run_dir / "limited_bash.stdout.log").write_text("stale", encoding="utf-8")
    (active_dir / run_dir.name).write_text(f"pid={os.getpid()}\nstarted_at=1.0\n", encoding="utf-8")
    monkeypatch.setattr(limited_bash_src, "_process_started_at", lambda _pid: 1000.0)

    _cleanup_limited_bash_logs(log_dir, keep_latest_completed=False)

    assert not run_dir.exists()
    assert not (active_dir / run_dir.name).exists()


def test_limited_bash_log_cleanup_preserves_recent_marker_with_reused_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_dir = tmp_path / "logs"
    active_dir = log_dir / ".active"
    run_dir = log_dir / "limited_bash_2026_01_01_00_00_00_2_recent"
    run_dir.mkdir(parents=True)
    active_dir.mkdir()
    (run_dir / "limited_bash.stdout.log").write_text("recent", encoding="utf-8")
    (active_dir / run_dir.name).write_text(f"pid={os.getpid()}\nstarted_at={time.time():.6f}\n", encoding="utf-8")
    monkeypatch.setattr(limited_bash_src, "_process_started_at", lambda _pid: 1.0)

    _cleanup_limited_bash_logs(log_dir, keep_latest_completed=False)

    assert run_dir.is_dir()
    assert (active_dir / run_dir.name).is_file()


def test_limited_bash_runs_command_in_requested_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    task_dir = _task(tmp_path)
    workdir = task_dir / "dev"
    monkeypatch.setenv("AGENT_TOOLS_TASK_DIR", str(task_dir))

    result = run_limited_bash("pwd", limit=100, cwd=workdir)

    assert result.exit_code == 0
    assert capsys.readouterr().out == f"{workdir}\n"


def test_limited_bash_shell_command_leaves_cwd_unset_without_policy_cwd() -> None:
    command = limited_bash_shell_command("pwd", limit=100)

    assert "--cwd" not in command
    assert "--command pwd" in command
    assert "--command-b64" not in command


def test_limited_bash_shell_command_embeds_shell_cd_for_policy_cwd(tmp_path: Path) -> None:
    workdir = tmp_path / "repo with spaces"

    command = limited_bash_shell_command("pwd", limit=100, cwd=workdir)

    quoted_workdir = shlex.quote(str(workdir))
    assert f"cd {quoted_workdir} && " in command
    assert f"--cwd {quoted_workdir}" in command


def test_limited_bash_streams_live_logs_before_command_finishes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task_dir = _task(tmp_path)
    monkeypatch.setenv("AGENT_TOOLS_TASK_DIR", str(task_dir))
    result_holder: list[LimitedBashResult] = []

    def run_command() -> None:
        result_holder.append(run_limited_bash("printf started; sleep 1", limit=100, cwd=tmp_path))

    thread = threading.Thread(target=run_command)
    thread.start()
    log_dir = task_dir / "report" / "logs" / "limited-bash"
    try:
        stdout_log = _wait_for_limited_bash_stdout_log(log_dir)
        assert stdout_log.read_text(encoding="utf-8") == "started"
    finally:
        thread.join(timeout=3)

    assert not thread.is_alive()
    assert result_holder[0].exit_code == 0
    assert result_holder[0].log_base is None
    assert not log_dir.exists() or list(log_dir.iterdir()) == []


def test_limited_bash_reports_silent_running_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    task_dir = _task(tmp_path)
    monkeypatch.setenv("AGENT_TOOLS_TASK_DIR", str(task_dir))

    result = run_limited_bash(
        "sleep 0.2; printf done",
        limit=100,
        cwd=tmp_path,
        idle_notice_seconds=0.05,
    )

    captured = capsys.readouterr()
    assert result.exit_code == 0
    assert result.exceeded is False
    assert result.idle_notice_emitted is True
    assert result.log_base is not None
    assert captured.out == "done"
    assert "command is still running with no output" in captured.err
    assert "[limited_bash] live logs:" in captured.err
    assert result.log_base.with_suffix(".stdout.log").read_text(encoding="utf-8") == "done"
    assert "idle_notice_emitted=true" in result.log_base.with_suffix(".meta.txt").read_text(encoding="utf-8")


def test_limited_bash_heartbeat_continues_after_detail_budget_exhausted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    task_dir = _task(tmp_path)
    monkeypatch.setenv("AGENT_TOOLS_TASK_DIR", str(task_dir))

    result = run_limited_bash(
        "sleep 0.2",
        limit=100,
        cwd=tmp_path,
        heartbeat_limit=1,
        idle_notice_seconds=0.05,
    )

    captured = capsys.readouterr()
    assert result.exit_code == 0
    assert result.idle_notice_emitted is True
    assert "detailed heartbeat budget exhausted" in captured.err


def test_harness_adapter_records_context_injection_points(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    clear_harness_debug_events(tmp_path)
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    _codex(registry, task_dir, CodexHookEvent.SESSION_START)
    _codex(registry, task_dir, CodexHookEvent.USER_PROMPT_SUBMIT)
    _codex(registry, task_dir, CodexHookEvent.POST_COMPACT)
    _codex(registry, task_dir, CodexHookEvent.SESSION_START, extra={"source": "compact"})
    events = load_harness_debug_events(task_dir, session_id="s1")

    injected = [event for event in events if event.outcome == "injected"]
    assert [event.hook_event for event in injected] == ["session_start", "session_start"]
    assert injected[0].icon == "●"
    assert all("injected" in event.message for event in injected)


def test_harness_adapter_records_observed_hook_events(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    registry = ClaudeHookRegistry()
    register_claude_adapter(registry)

    result = handle_claude_hook(
        json.dumps(
            {
                "hook_event_name": ClaudeHookEvent.SUBAGENT_START.value,
                "task_dir": str(task_dir),
                "session_id": "s1",
            }
        ),
        registry=registry,
    )
    events = load_harness_debug_events(task_dir, session_id="s1")

    assert result.exit_code == 0
    assert events[-1].hook_event == "subagent_start"
    assert events[-1].status_event is HarnessStatusEvent.HOOK_OBSERVED
    assert events[-1].outcome == "observed"


def test_harness_adapter_tool_finish_returns_task_to_play_icon(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)
    registry = CodexHookRegistry()
    register_codex_adapter(registry)

    _codex(registry, task_dir, CodexHookEvent.POST_TOOL_USE)
    events = load_harness_debug_events(task_dir, session_id="s1")

    assert events[-1].status_event is HarnessStatusEvent.TOOL_FINISHED
    assert events[-1].icon == "▸"
    assert events[-1].outcome == "finished"


def test_harness_adapter_records_runtime_interrupt_status(tmp_path: Path) -> None:
    task_dir = _task(tmp_path)

    record_harness_status(
        task_dir,
        agent_type=AgentType.CODEX,
        session_id="s1",
        event=HarnessStatusEvent.HOOK_OBSERVED,
        icon="○",
        message="Agent interrupt requested.",
        tool_name="terminal",
        outcome="interrupted",
    )
    events = load_harness_debug_events(task_dir, session_id="s1")

    assert events[-1].icon == "○"
    assert events[-1].tool_name == "terminal"
    assert events[-1].outcome == "interrupted"


def _task(tmp_path: Path) -> Path:
    task_dir = tmp_path / "tasks" / "sample"
    task_dir.mkdir(parents=True)
    for dirname in ("dev", "Dockerfile", "scripts", "report", "report/diff", "report/puml"):
        (task_dir / dirname).mkdir(parents=True, exist_ok=True)
    ensure_database(task_dir)
    set_slot(task_dir, "goal", "Test goal.")
    set_slot(task_dir, "operational-memory", "Initial memory.")
    return task_dir


def _codex(registry: CodexHookRegistry, task_dir: Path, event: CodexHookEvent, *, extra: dict[str, object] | None = None):
    payload: dict[str, object] = {"hook_event_name": event.value, "task_dir": str(task_dir), "session_id": "s1"}
    if extra:
        payload.update(extra)
    return handle_codex_hook(
        json.dumps(payload),
        registry=registry,
    )


def _claude(registry: ClaudeHookRegistry, task_dir: Path, event: ClaudeHookEvent):
    return handle_claude_hook(
        json.dumps({"hook_event_name": event.value, "task_dir": str(task_dir), "session_id": "s1"}),
        registry=registry,
    )


def _wait_for_limited_bash_stdout_log(log_dir: Path) -> Path:
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        logs = list(log_dir.glob("*/*.stdout.log")) if log_dir.exists() else []
        for log in logs:
            if log.read_text(encoding="utf-8") == "started":
                return log
        time.sleep(0.05)
    raise AssertionError("limited_bash stdout log was not streamed before command finished")


def test_memory_hook_preserves_last_fact_and_explicit_transport_fallback(tmp_path: Path) -> None:
    from agent_tools.tools.task_context import edit_memory_slot

    task_dir = _task(tmp_path)
    edit_memory_slot(task_dir, "working-memory", "word " * 3100 + "<|endoftext|> FINAL_MEMORY_SENTINEL", operation="append")
    codex = harness_policy._session_start_message(task_dir, harness_policy.AgentType.CODEX)
    assert "FINAL_MEMORY_SENTINEL" in codex
    assert codex.index("## Operational Memory") < codex.index("## Working Memory")
    claude = harness_policy._post_compact_message(task_dir, harness_policy.AgentType.CLAUDE)
    assert "Full memory exceeds the hook transport budget" in claude
    assert "expected_memory_revision" in claude
    assert "FINAL_MEMORY_SENTINEL" not in claude
    assert len(claude) <= 9500


def test_public_codex_session_start_config_disables_spilling() -> None:
    from agent_tools.agent_workspace.components.harness_adapter.api import codex_harness_config

    config = codex_harness_config("command")
    assert config["SessionStart"][0]["hooks"][0]["additionalContextLimit"] == 0
    assert "additionalContextLimit" not in config["Stop"][0]["hooks"][0]
