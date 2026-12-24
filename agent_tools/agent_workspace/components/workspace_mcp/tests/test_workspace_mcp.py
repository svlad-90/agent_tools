from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from typing import Any
from unittest import mock

from agent_tools.agent_workspace.components.workspace_mcp.api import build_workspace_mcp_server
from agent_tools.agent_workspace.components.workspace_mcp.api import workspace_mcp_stdio_config


def test_workspace_mcp_lists_agent_search_tools(tmp_path: Path) -> None:
    server = build_workspace_mcp_server(tmp_path)

    response = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    assert response is not None
    tools = response["result"]["tools"]
    assert [tool["name"] for tool in tools] == [
        "agent_search_files",
        "agent_search_show",
        "agent_search_text",
        "code_map_batch",
        "code_map_class_diagram",
        "code_map_facade_audit",
        "code_map_imports_add",
        "code_map_insert_after_symbol",
        "code_map_insert_before_symbol",
        "code_map_map",
        "code_map_parse_check",
        "code_map_protocol_audit",
        "code_map_replace_symbol",
        "code_map_replace_symbol_body",
        "code_map_symbol_get",
        "commit_msg_format",
        "cpp_code_map_batch",
        "cpp_code_map_doctor",
        "cpp_code_map_includes_add",
        "cpp_code_map_index",
        "cpp_code_map_insert_after_symbol",
        "cpp_code_map_insert_before_symbol",
        "cpp_code_map_map",
        "cpp_code_map_parse_check",
        "cpp_code_map_puml_audit",
        "cpp_code_map_replace_symbol",
        "cpp_code_map_replace_symbol_body",
        "cpp_code_map_symbol_get",
        "cpp_light_call_graph",
        "cpp_light_calls",
        "cpp_light_complexity",
        "cpp_light_diagnose",
        "cpp_light_includes",
        "cpp_light_index",
        "cpp_light_index_dir",
        "cpp_light_insert_after_symbol",
        "cpp_light_insert_before_symbol",
        "cpp_light_locals",
        "cpp_light_macros",
        "cpp_light_map",
        "cpp_light_parse_check",
        "cpp_light_query",
        "cpp_light_refs",
        "cpp_light_rename_symbol",
        "cpp_light_replace_symbol",
        "cpp_light_replace_symbol_body",
        "cpp_light_symbol_get",
        "cpp_light_symbols",
        "cpp_light_unmapped",
        "diff_report_compose_findings",
        "diff_report_init_comments",
        "diff_report_render",
        "diff_report_render_json",
        "diff_report_review_get",
        "diff_report_review_reply",
        "java_code_map_batch",
        "java_code_map_call_graph",
        "java_code_map_calls",
        "java_code_map_doctor",
        "java_code_map_imports_add",
        "java_code_map_index",
        "java_code_map_insert_after_symbol",
        "java_code_map_insert_before_symbol",
        "java_code_map_map",
        "java_code_map_parse_check",
        "java_code_map_refs",
        "java_code_map_replace_symbol",
        "java_code_map_replace_symbol_body",
        "java_code_map_symbol_get",
        "java_light_annotations",
        "java_light_call_graph",
        "java_light_calls",
        "java_light_complexity",
        "java_light_diagnose",
        "java_light_imports",
        "java_light_index",
        "java_light_index_dir",
        "java_light_insert_after_symbol",
        "java_light_insert_before_symbol",
        "java_light_locals",
        "java_light_map",
        "java_light_parse_check",
        "java_light_query",
        "java_light_refs",
        "java_light_rename_symbol",
        "java_light_replace_symbol",
        "java_light_replace_symbol_body",
        "java_light_symbol_get",
        "java_light_symbols",
        "java_light_unmapped",
        "push_guard_check",
        "push_guard_check_staged",
        "push_guard_install_hook",
        "push_guard_mark_success",
        "push_guard_status",
        "repo_guard_repos_add",
        "repo_guard_repos_list",
        "repo_guard_repos_remove",
        "repo_guard_repos_validate",
        "task_actions_add",
        "task_actions_delete",
        "task_actions_list",
        "task_actions_run",
        "task_actions_show",
        "task_actions_update",
        "task_actualize",
        "task_context_add_entry",
        "task_context_begin_consolidation",
        "task_context_compact",
        "task_context_compile_dictionary",
        "task_context_dictionary",
        "task_context_edit_entries",
        "task_context_edit_slot",
        "task_context_finish_consolidation",
        "task_context_migrate_legacy",
        "task_context_query",
        "workspace_validate",
        "workspace_validation_policy",
        "workspace_validation_status",
        "yaml_map_file",
        "yaml_map_item_insert",
        "yaml_map_parse_check",
        "yaml_map_path_delete",
        "yaml_map_path_get",
        "yaml_map_path_set",
        "yaml_map_project",
        "yocto_diag_analyze_graph",
        "yocto_diag_command",
    ]
    render_tool = next(tool for tool in tools if tool["name"] == "diff_report_render")
    assert "disable_feedback_runtime" in render_tool["inputSchema"]["properties"]
    assert "enable_drawio_editing" not in render_tool["inputSchema"]["properties"]
    assert tools[0]["inputSchema"]["type"] == "object"


def test_workspace_mcp_tool_descriptors_are_self_descriptive(tmp_path: Path) -> None:
    server = build_workspace_mcp_server(tmp_path)

    response = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    assert response is not None
    weak_descriptions: list[str] = []
    undocumented_properties: list[str] = []
    for tool in response["result"]["tools"]:
        description = str(tool.get("description") or "")
        if len(description) < 80:
            weak_descriptions.append(tool["name"])
        properties = tool.get("inputSchema", {}).get("properties", {})
        for property_name, property_schema in properties.items():
            if not isinstance(property_schema, dict) or not str(property_schema.get("description", "")).strip():
                undocumented_properties.append(f"{tool['name']}.{property_name}")

    assert weak_descriptions == []
    assert undocumented_properties == []


def test_diff_report_mcp_feedback_runtime_schema_defaults_on() -> None:
    from agent_tools.agent_workspace.components.workspace_mcp.src.diff_report_tools import (
        diff_report_tools,
    )

    render_tool = next(tool for tool in diff_report_tools() if tool.name == "diff_report_render")
    properties = render_tool.input_schema["properties"]

    assert properties["disable_feedback_runtime"]["default"] is False
    assert "enable_feedback_runtime" not in properties
    assert "enable_drawio_editing" not in properties


def test_workspace_mcp_filters_tools_by_enabled_groups(tmp_path: Path) -> None:
    server = build_workspace_mcp_server(tmp_path, enabled_tool_groups=("task_context",))

    response = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    assert response is not None
    names = [tool["name"] for tool in response["result"]["tools"]]
    assert "task_context_query" in names
    assert "repo_guard_repos_list" in names
    assert "repo_registry_list" not in names
    assert "agent_search_text" not in names
    assert "code_map_map" not in names


def test_workspace_mcp_keeps_required_tools_enabled(tmp_path: Path) -> None:
    server = build_workspace_mcp_server(tmp_path, enabled_tool_groups=("search",))

    response = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    assert response is not None
    names = [tool["name"] for tool in response["result"]["tools"]]
    assert "agent_search_text" in names
    assert "task_context_query" in names
    assert "task_actions_list" in names
    assert "commit_msg_format" in names
    assert "workspace_validate" in names
    assert "code_map_map" not in names


def test_workspace_mcp_filters_java_tool_group(tmp_path: Path) -> None:
    server = build_workspace_mcp_server(tmp_path, enabled_tool_groups=("java",))

    response = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    assert response is not None
    names = [tool["name"] for tool in response["result"]["tools"]]
    assert "java_code_map_map" in names
    assert "java_light_map" in names
    assert "java_code_map_parse_check" in names
    assert "java_light_parse_check" in names
    assert "task_context_query" in names
    assert "cpp_light_map" not in names
    assert "code_map_map" not in names


def test_workspace_mcp_protocol_audit_reports_unsupported_layout(tmp_path: Path) -> None:
    server = build_workspace_mcp_server(tmp_path)

    response = _mcp_call(
        server,
        "code_map_protocol_audit",
        {"target": ".", "output_format": "json"},
    )

    result = response["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "unsupported-layout"
    assert "wrong_adventure layout" in result["content"][0]["text"]


def test_workspace_mcp_stdio_config_passes_enabled_groups(tmp_path: Path) -> None:
    config = workspace_mcp_stdio_config(tmp_path, python_executable="python", enabled_tool_groups=("search", "python"))

    assert config["args"] == [
        "-m",
        "agent_tools.agent_workspace.components.workspace_mcp",
        "--workspace",
        str(tmp_path.resolve()),
        "--enabled-tool-groups",
        "search,python",
    ]


def test_workspace_mcp_calls_agent_search_text(tmp_path: Path) -> None:
    source = tmp_path / "source.py"
    source.write_text("def target():\n    return 'needle'\n", encoding="utf-8")
    server = build_workspace_mcp_server(tmp_path)

    response = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "agent_search_text",
                "arguments": {
                    "query": "needle",
                    "root": ".",
                    "type": ["py"],
                    "max_output_lines": 30,
                },
            },
        }
    )

    assert response is not None
    result = response["result"]
    assert result["isError"] is False
    assert "matches=1" in result["content"][0]["text"]
    assert "source.py:2:13" in result["content"][0]["text"]


def test_workspace_mcp_calls_agent_search_text_json(tmp_path: Path) -> None:
    source = tmp_path / "source.txt"
    source.write_text("needle\n", encoding="utf-8")
    server = build_workspace_mcp_server(tmp_path)

    response = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "agent_search_text",
                "arguments": {
                    "query": "needle",
                    "output_format": "json",
                },
            },
        }
    )

    assert response is not None
    result = response["result"]
    assert result["structuredContent"]["total_matches"] == 1
    assert json.loads(result["content"][0]["text"])["matches"][0]["path"] == "source.txt"


def test_workspace_mcp_calls_agent_search_show(tmp_path: Path) -> None:
    source = tmp_path / "source.txt"
    source.write_text("one\ntwo\nthree\n", encoding="utf-8")
    server = build_workspace_mcp_server(tmp_path)

    response = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "agent_search_show",
                "arguments": {
                    "path": "source.txt",
                    "line": 2,
                    "around": 1,
                },
            },
        }
    )

    assert response is not None
    assert response["result"]["isError"] is False
    assert "source.txt:1:3" in response["result"]["content"][0]["text"]


def test_workspace_mcp_blocks_paths_outside_workspace(tmp_path: Path) -> None:
    server = build_workspace_mcp_server(tmp_path)

    response = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "agent_search_show",
                "arguments": {
                    "path": str(tmp_path.parent / "outside.txt"),
                },
            },
        }
    )

    assert response is not None
    assert response["result"]["isError"] is True
    assert "outside workspace" in response["result"]["content"][0]["text"]


def test_workspace_mcp_stdio_serves_json_lines(tmp_path: Path) -> None:
    server = build_workspace_mcp_server(tmp_path)
    stdin = io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 6, "method": "initialize"}) + "\n")
    stdout = io.StringIO()

    server.serve_stdio(stdin, stdout)

    payload = json.loads(stdout.getvalue())
    assert payload["id"] == 6
    assert payload["result"]["serverInfo"]["name"] == "agent_tools_workspace"
    assert "tools" in payload["result"]["capabilities"]


def test_workspace_mcp_stdio_config_points_at_component_module(tmp_path: Path) -> None:
    config = workspace_mcp_stdio_config(tmp_path, python_executable="python")

    assert config["command"] == "python"
    assert config["args"] == [
        "-m",
        "agent_tools.agent_workspace.components.workspace_mcp",
        "--workspace",
        str(tmp_path.resolve()),
    ]
    assert config["env"]["PYTHONPATH"] == str(tmp_path.resolve())


def test_workspace_mcp_config_import_does_not_load_search_runtime() -> None:
    script = """
import importlib.abc
import sys

class BlockRegex(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "regex":
            raise ModuleNotFoundError("blocked regex import")
        return None

sys.meta_path.insert(0, BlockRegex())
from agent_tools.agent_workspace.components.workspace_mcp.api import workspace_mcp_stdio_config
workspace_mcp_stdio_config(__import__("pathlib").Path.cwd())
"""

    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr


def test_workspace_mcp_initialize_does_not_load_search_runtime() -> None:
    script = """
import importlib.abc
import io
import json
import sys
from pathlib import Path

class BlockRegex(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "regex":
            raise ModuleNotFoundError("blocked regex import")
        return None

sys.meta_path.insert(0, BlockRegex())
from agent_tools.agent_workspace.components.workspace_mcp.api import build_workspace_mcp_server

server = build_workspace_mcp_server(Path.cwd())
stdin = io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}) + "\\n")
stdout = io.StringIO()
server.serve_stdio(stdin, stdout)
print(stdout.getvalue(), end="")
"""

    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["result"]["serverInfo"]["name"] == "agent_tools_workspace"


def test_workspace_mcp_reports_missing_search_dependency_on_tool_call() -> None:
    script = """
import importlib.abc
import json
import sys
from pathlib import Path

class BlockRegex(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "regex":
            raise ModuleNotFoundError("blocked regex import")
        return None

sys.meta_path.insert(0, BlockRegex())
from agent_tools.agent_workspace.components.workspace_mcp.api import build_workspace_mcp_server

server = build_workspace_mcp_server(Path.cwd())
response = server.handle_message({
    "jsonrpc": "2.0",
    "id": 2,
    "method": "tools/call",
    "params": {"name": "agent_search_files", "arguments": {"query": "runtime.py"}},
})
print(json.dumps(response))
"""

    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    result = payload["result"]
    assert result["isError"] is True
    assert "dependency is missing" in result["content"][0]["text"]
    assert "install-agent-tools.py" in result["content"][0]["text"]


def test_workspace_mcp_task_context_tool_survives_missing_search_dependency() -> None:
    script = """
import importlib.abc
import json
import sys
import tempfile
from pathlib import Path

class BlockRegex(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "regex":
            raise ModuleNotFoundError("blocked regex import")
        return None

sys.meta_path.insert(0, BlockRegex())
from agent_tools.agent_workspace.components.workspace_mcp.api import build_workspace_mcp_server
from agent_tools.tools.task_context import set_slot

with tempfile.TemporaryDirectory() as workspace_text:
    workspace = Path(workspace_text)
    task_dir = workspace / "tasks" / "sample"
    task_dir.mkdir(parents=True)
    set_slot(task_dir, "goal", "Read context without search deps.")
    server = build_workspace_mcp_server(workspace)
    tools = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    query = server.handle_message({
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {
            "name": "task_context_query",
            "arguments": {
                "task": "tasks/sample",
                "categories": ["goal"],
            },
        },
    })
    search = server.handle_message({
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "agent_search_files", "arguments": {"query": "sample"}},
    })
    print(json.dumps({"tools": tools, "query": query, "search": search}))
"""

    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    tool_names = [tool["name"] for tool in payload["tools"]["result"]["tools"]]
    assert tool_names == [
        "code_map_batch",
        "code_map_class_diagram",
        "code_map_facade_audit",
        "code_map_imports_add",
        "code_map_insert_after_symbol",
        "code_map_insert_before_symbol",
        "code_map_map",
        "code_map_parse_check",
        "code_map_protocol_audit",
        "code_map_replace_symbol",
        "code_map_replace_symbol_body",
        "code_map_symbol_get",
        "commit_msg_format",
        "cpp_code_map_batch",
        "cpp_code_map_doctor",
        "cpp_code_map_includes_add",
        "cpp_code_map_index",
        "cpp_code_map_insert_after_symbol",
        "cpp_code_map_insert_before_symbol",
        "cpp_code_map_map",
        "cpp_code_map_parse_check",
        "cpp_code_map_puml_audit",
        "cpp_code_map_replace_symbol",
        "cpp_code_map_replace_symbol_body",
        "cpp_code_map_symbol_get",
        "cpp_light_call_graph",
        "cpp_light_calls",
        "cpp_light_complexity",
        "cpp_light_diagnose",
        "cpp_light_includes",
        "cpp_light_index",
        "cpp_light_index_dir",
        "cpp_light_insert_after_symbol",
        "cpp_light_insert_before_symbol",
        "cpp_light_locals",
        "cpp_light_macros",
        "cpp_light_map",
        "cpp_light_parse_check",
        "cpp_light_query",
        "cpp_light_refs",
        "cpp_light_rename_symbol",
        "cpp_light_replace_symbol",
        "cpp_light_replace_symbol_body",
        "cpp_light_symbol_get",
        "cpp_light_symbols",
        "cpp_light_unmapped",
        "diff_report_compose_findings",
        "diff_report_init_comments",
        "diff_report_render",
        "diff_report_render_json",
        "diff_report_review_get",
        "diff_report_review_reply",
        "java_code_map_batch",
        "java_code_map_call_graph",
        "java_code_map_calls",
        "java_code_map_doctor",
        "java_code_map_imports_add",
        "java_code_map_index",
        "java_code_map_insert_after_symbol",
        "java_code_map_insert_before_symbol",
        "java_code_map_map",
        "java_code_map_parse_check",
        "java_code_map_refs",
        "java_code_map_replace_symbol",
        "java_code_map_replace_symbol_body",
        "java_code_map_symbol_get",
        "java_light_annotations",
        "java_light_call_graph",
        "java_light_calls",
        "java_light_complexity",
        "java_light_diagnose",
        "java_light_imports",
        "java_light_index",
        "java_light_index_dir",
        "java_light_insert_after_symbol",
        "java_light_insert_before_symbol",
        "java_light_locals",
        "java_light_map",
        "java_light_parse_check",
        "java_light_query",
        "java_light_refs",
        "java_light_rename_symbol",
        "java_light_replace_symbol",
        "java_light_replace_symbol_body",
        "java_light_symbol_get",
        "java_light_symbols",
        "java_light_unmapped",
        "push_guard_check",
        "push_guard_check_staged",
        "push_guard_install_hook",
        "push_guard_mark_success",
        "push_guard_status",
        "repo_guard_repos_add",
        "repo_guard_repos_list",
        "repo_guard_repos_remove",
        "repo_guard_repos_validate",
        "task_actions_add",
        "task_actions_delete",
        "task_actions_list",
        "task_actions_run",
        "task_actions_show",
        "task_actions_update",
        "task_actualize",
        "task_context_add_entry",
        "task_context_begin_consolidation",
        "task_context_compact",
        "task_context_compile_dictionary",
        "task_context_dictionary",
        "task_context_edit_entries",
        "task_context_edit_slot",
        "task_context_finish_consolidation",
        "task_context_migrate_legacy",
        "task_context_query",
        "workspace_validate",
        "workspace_validation_policy",
        "workspace_validation_status",
        "yaml_map_file",
        "yaml_map_item_insert",
        "yaml_map_parse_check",
        "yaml_map_path_delete",
        "yaml_map_path_get",
        "yaml_map_path_set",
        "yaml_map_project",
        "yocto_diag_analyze_graph",
        "yocto_diag_command",
    ]
    assert payload["query"]["result"]["isError"] is False
    assert "Read context without search deps." in payload["query"]["result"]["content"][0]["text"]
    assert payload["search"]["result"]["isError"] is True
    assert "dependency is missing" in payload["search"]["result"]["content"][0]["text"]


def test_workspace_mcp_commit_msg_formats_title_body_and_trailers(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Example Author")
    _git(repo, "config", "user.email", "author@example.com")
    server = build_workspace_mcp_server(tmp_path)

    response = _mcp_call(
        server,
        "commit_msg_format",
        {
            "repo": "repo",
            "title": "agent_workspace: expose commit messages over MCP",
            "message": (
                "Format commit messages from a separate title and a longer "
                "body text so agents can pass paragraphs without manually "
                "wrapping them.\n\n"
                "Assisted-by: Codex:gpt-5 code-map\n"
                "Reviewed-by: Example Reviewer <reviewer@example.com>"
            ),
        },
    )

    result = response["result"]
    message = result["structuredContent"]["message"]
    command_args = result["structuredContent"]["command_args"]
    assert result["isError"] is False
    assert message.startswith("agent_workspace: expose commit messages over MCP\n\n")
    assert "Signed-off-by: Example Author <author@example.com>" in message
    assert message.rstrip().endswith("Signed-off-by: Example Author <author@example.com>")
    assert max(len(line) for line in message.splitlines()) <= 72
    assert command_args[:4] == ["git", "-C", str(repo), "commit"]
    assert command_args[4:] == [
        "-m",
        "agent_workspace: expose commit messages over MCP",
        "-m",
        (
            "Format commit messages from a separate title and a longer body text so\n"
            "agents can pass paragraphs without manually wrapping them."
        ),
        "-m",
        (
            "Reviewed-by: Example Reviewer <reviewer@example.com>\n"
            "Assisted-by: Codex:gpt-5 code-map\n"
            "Signed-off-by: Example Author <author@example.com>"
        ),
    ]
    assert "git -C" in result["structuredContent"]["shell_command"]


def test_workspace_mcp_commit_msg_reports_check_failures(tmp_path: Path) -> None:
    server = build_workspace_mcp_server(tmp_path)

    response = _mcp_call(
        server,
        "commit_msg_format",
        {
            "title": "x" * 73,
            "message": "Body.",
            "add_signoff": False,
        },
    )

    result = response["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["long_lines"][0]["line"] == 1
    assert result["structuredContent"]["has_signed_off_by"] is False
    assert "commit message check failed" in result["content"][0]["text"]
    assert "missing Signed-off-by trailer" in result["content"][0]["text"]


def test_workspace_mcp_commit_msg_requires_signoff_trailer(tmp_path: Path) -> None:
    server = build_workspace_mcp_server(tmp_path)

    response = _mcp_call(
        server,
        "commit_msg_format",
        {
            "title": "tools: require signoff",
            "message": "This mentions Signed-off-by: in prose only.",
            "add_signoff": False,
        },
    )

    result = response["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["long_lines"] == []
    assert result["structuredContent"]["has_signed_off_by"] is False


def test_workspace_mcp_push_guard_marks_status_and_checks_push(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.delenv("AGENT_TOOLS_WORKSPACE_ROOT", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Example Author")
    _git(repo, "config", "user.email", "author@example.com")
    (repo / "tracked.txt").write_text("ok\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-m", "Initial")
    commit = _git(repo, "rev-parse", "HEAD").stdout.strip()
    server = build_workspace_mcp_server(tmp_path)

    missing = _mcp_call(server, "push_guard_status", {"repo": "repo"})
    assert missing["result"]["isError"] is True
    assert missing["result"]["structuredContent"]["recorded"] is False

    blocked = _mcp_call(server, "push_guard_check", {"repo": "repo"})
    assert blocked["result"]["isError"] is True
    assert blocked["result"]["structuredContent"]["missing_validation"] == [commit]

    marked = _mcp_call(
        server,
        "push_guard_mark_success",
        {"repo": "repo", "source": "workspace_mcp test"},
    )
    assert marked["result"]["isError"] is False
    assert marked["result"]["structuredContent"]["commit"] == commit

    recorded = _mcp_call(server, "push_guard_status", {"repo": "repo"})
    assert recorded["result"]["isError"] is False
    assert recorded["result"]["structuredContent"]["recorded"] is True

    allowed = _mcp_call(server, "push_guard_check", {"repo": "repo"})
    assert allowed["result"]["isError"] is False
    assert allowed["result"]["structuredContent"]["blocked"] is False


def test_workspace_mcp_push_guard_checks_staged_files(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.delenv("AGENT_TOOLS_WORKSPACE_ROOT", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Example Author")
    _git(repo, "config", "user.email", "author@example.com")
    artifact = repo / "download.zip"
    artifact.write_text("artifact\n", encoding="utf-8")
    _git(repo, "add", "download.zip")
    server = build_workspace_mcp_server(tmp_path)

    response = _mcp_call(server, "push_guard_check_staged", {"repo": "repo"})

    result = response["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["findings"] == [
        {
            "path": "download.zip",
            "reason": "artifact-like file suffix '.zip' is blocked",
        }
    ]


def test_workspace_mcp_push_guard_installs_hooks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    server = build_workspace_mcp_server(tmp_path)

    response = _mcp_call(server, "push_guard_install_hook", {"repo": "repo"})

    result = response["result"]
    assert result["isError"] is False
    for hook in result["structuredContent"]["hooks"]:
        hook_path = Path(hook)
        assert hook_path.is_file()
        assert hook_path.stat().st_mode & 0o111


def test_workspace_mcp_task_actions_lists_shows_and_runs(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample"
    task.mkdir(parents=True)
    (task / "TASK_ACTIONS.json").write_text(
        json.dumps(
            {
                "parameter_types": {"profile": {"set": "profiles"}},
                "parameter_sets": {"profiles": {"dev": {"name": "Dev"}}},
                "actions": [
                    {
                        "id": "echo",
                        "label": "Echo",
                        "command": [sys.executable, "-c", "print('ok')"],
                        "cwd": ".",
                        "parameters": [
                            {
                                "name": "profile",
                                "label": "Profile",
                                "type": "profile",
                                "default": "dev",
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    server = build_workspace_mcp_server(tmp_path)

    listed = _mcp_call(server, "task_actions_list", {"task": "tasks/sample"})
    shown = _mcp_call(server, "task_actions_show", {"task": "tasks/sample", "action": "echo"})
    run = _mcp_call(
        server,
        "task_actions_run",
        {"task": "tasks/sample", "action": "echo", "bindings": {"profile": "dev"}},
    )

    assert listed["result"]["isError"] is False
    action_ids = [action["id"] for action in listed["result"]["structuredContent"]["actions"]]
    assert action_ids[:4] == [
        "workspace:validate",
        "workspace:validate-push",
        "workspace:task-check",
        "workspace:install-repo-hooks",
    ]
    assert "echo" in action_ids
    assert shown["result"]["structuredContent"]["action"]["parameters"][0]["name"] == "profile"
    assert run["result"]["isError"] is False
    assert run["result"]["structuredContent"]["stdout"] == "ok\n"


def test_workspace_mcp_task_actions_adds_updates_and_deletes(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample"
    task.mkdir(parents=True)
    server = build_workspace_mcp_server(tmp_path)

    added = _mcp_call(
        server,
        "task_actions_add",
        {
            "task": "tasks/sample",
            "action": "smoke",
            "label": "Smoke",
            "command": [sys.executable, "-c", "print('old')"],
            "env": {"MODE": "dev"},
        },
    )
    updated = _mcp_call(
        server,
        "task_actions_update",
        {
            "task": "tasks/sample",
            "action": "smoke",
            "label": "Smoke test",
            "command": [sys.executable, "-c", "print('new')"],
            "env": {"MODE": "release"},
        },
    )
    run = _mcp_call(server, "task_actions_run", {"task": "tasks/sample", "action": "smoke"})
    deleted = _mcp_call(server, "task_actions_delete", {"task": "tasks/sample", "action": "smoke"})

    assert added["result"]["isError"] is False
    assert added["result"]["structuredContent"]["action"]["id"] == "smoke"
    assert updated["result"]["structuredContent"]["action"]["label"] == "Smoke test"
    assert updated["result"]["structuredContent"]["action"]["env"] == {"MODE": "release"}
    assert run["result"]["structuredContent"]["stdout"] == "new\n"
    assert deleted["result"]["structuredContent"]["deleted"] == {
        "id": "smoke",
        "actions": 1,
        "shortcuts": 0,
    }


def test_workspace_mcp_task_actions_rejects_non_task_path(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    server = build_workspace_mcp_server(tmp_path)

    response = _mcp_call(server, "task_actions_list", {"task": "outside"})

    assert response["result"]["isError"] is True
    assert "workspace tasks/" in response["result"]["content"][0]["text"]


def test_workspace_mcp_task_actualize_reports_existing_task(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample"
    task.mkdir(parents=True)
    server = build_workspace_mcp_server(tmp_path)

    response = _mcp_call(server, "task_actualize", {"task": "tasks/sample"})

    result = response["result"]
    assert result["isError"] is False
    assert result["structuredContent"]["results"] == [
        {
            "code": "actualize-harness-adapter-ready",
            "message": "task uses hook-driven harness adapter; no task-local front door bell is required",
            "path": str(task),
            "status": "PASS",
        }
    ]


def test_workspace_mcp_task_actualize_rejects_non_task_path(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    server = build_workspace_mcp_server(tmp_path)

    response = _mcp_call(server, "task_actualize", {"task": "outside"})

    assert response["result"]["isError"] is True
    assert "workspace tasks/" in response["result"]["content"][0]["text"]


def test_workspace_mcp_code_map_inspects_and_edits_python(tmp_path: Path) -> None:
    source = tmp_path / "sample.py"
    source.write_text(
        "def target():\n"
        "    return 1\n",
        encoding="utf-8",
    )
    server = build_workspace_mcp_server(tmp_path)

    mapped = _mcp_call(server, "code_map_map", {"paths": ["sample.py"]})
    symbol = _mcp_call(
        server,
        "code_map_symbol_get",
        {"paths": ["sample.py"], "symbol": "target", "output_format": "json"},
    )
    body_hash = symbol["result"]["structuredContent"]["body_hash"]
    imported = _mcp_call(
        server,
        "code_map_imports_add",
        {
            "paths": ["sample.py"],
            "statement": "import json",
            "output_format": "json",
        },
    )
    replaced = _mcp_call(
        server,
        "code_map_replace_symbol_body",
        {
            "path": "sample.py",
            "symbol": "target",
            "expect_hash": body_hash,
            "replacement": "    return 2\n",
            "output_format": "json",
        },
    )
    parsed = _mcp_call(server, "code_map_parse_check", {"paths": ["sample.py"]})
    stale = _mcp_call(
        server,
        "code_map_replace_symbol_body",
        {
            "path": "sample.py",
            "symbol": "target",
            "expect_hash": body_hash,
            "replacement": "    return 3\n",
            "output_format": "json",
        },
    )
    batch = _mcp_call(
        server,
        "code_map_batch",
        {
            "plan": [
                {
                    "command": "imports-add",
                    "file_path": "sample.py",
                    "import_statement": "import pathlib",
                }
            ],
            "check_only": True,
            "output_format": "json",
        },
    )

    assert mapped["result"]["isError"] is False
    assert "function target" in mapped["result"]["content"][0]["text"]
    assert imported["result"]["structuredContent"]["changed"] is True
    assert replaced["result"]["structuredContent"]["changed"] is True
    assert parsed["result"]["isError"] is False
    assert stale["result"]["isError"] is True
    assert stale["result"]["structuredContent"]["code"] == "hash-mismatch"
    assert batch["result"]["structuredContent"]["check_only"] is True
    assert source.read_text(encoding="utf-8") == "import json\ndef target():\n    return 2\n"


def test_workspace_mcp_code_map_blocks_batch_paths_outside_workspace(tmp_path: Path) -> None:
    server = build_workspace_mcp_server(tmp_path)

    response = _mcp_call(
        server,
        "code_map_batch",
        {
            "plan": [
                {
                    "command": "imports-add",
                    "file_path": str(tmp_path.parent / "outside.py"),
                    "import_statement": "import json",
                }
            ],
        },
    )

    assert response["result"]["isError"] is True
    assert "outside workspace" in response["result"]["content"][0]["text"]


def test_workspace_mcp_cpp_light_inspects_edits_indexes_and_queries(tmp_path: Path) -> None:
    source = tmp_path / "sample.cpp"
    source.write_text(
        "#include <stdint.h>\n"
        "#define LIMIT 4\n"
        "int helper(int seed)\n"
        "{\n"
        "    return seed + LIMIT;\n"
        "}\n",
        encoding="utf-8",
    )
    server = build_workspace_mcp_server(tmp_path)

    mapped = _mcp_call(server, "cpp_light_map", {"path": "sample.cpp", "output_format": "json"})
    includes = _mcp_call(server, "cpp_light_includes", {"path": "sample.cpp", "output_format": "json"})
    symbol = _mcp_call(
        server,
        "cpp_light_symbol_get",
        {"path": "sample.cpp", "symbol": "helper", "output_format": "json"},
    )
    body_hash = symbol["result"]["structuredContent"]["body_hash"]
    replaced = _mcp_call(
        server,
        "cpp_light_replace_symbol_body",
        {
            "path": "sample.cpp",
            "symbol": "helper",
            "expect_hash": body_hash,
            "replacement": "    return 2;\n",
            "output_format": "json",
        },
    )
    parsed = _mcp_call(server, "cpp_light_parse_check", {"path": "sample.cpp", "output_format": "json"})
    stale = _mcp_call(
        server,
        "cpp_light_replace_symbol_body",
        {
            "path": "sample.cpp",
            "symbol": "helper",
            "expect_hash": body_hash,
            "replacement": "    return 3;\n",
            "output_format": "json",
        },
    )
    indexed = _mcp_call(
        server,
        "cpp_light_index",
        {"paths": ["sample.cpp"], "cache_dir": "cache", "output_format": "json"},
    )
    queried = _mcp_call(
        server,
        "cpp_light_query",
        {"name": "helper", "cache_dir": "cache", "output_format": "json"},
    )

    assert mapped["result"]["isError"] is False
    assert mapped["result"]["structuredContent"]["symbols"][0]["qualified_name"] == "helper"
    assert includes["result"]["structuredContent"]["includes"][0]["text"] == "#include <stdint.h>"
    assert replaced["result"]["structuredContent"]["changed"] is True
    assert parsed["result"]["isError"] is False
    assert stale["result"]["isError"] is True
    assert stale["result"]["structuredContent"]["error"] == "symbol body hash mismatch"
    assert indexed["result"]["structuredContent"]["ok"] is True
    assert queried["result"]["structuredContent"]["matches"][0]["symbol"]["qualified_name"] == "helper"
    assert "return 2;" in source.read_text(encoding="utf-8")


def test_workspace_mcp_cpp_light_blocks_paths_outside_workspace(tmp_path: Path) -> None:
    server = build_workspace_mcp_server(tmp_path)

    response = _mcp_call(
        server,
        "cpp_light_map",
        {"path": str(tmp_path.parent / "outside.cpp")},
    )

    assert response["result"]["isError"] is True
    assert "outside workspace" in response["result"]["content"][0]["text"]


def test_workspace_mcp_java_light_inspects_edits_indexes_and_queries(tmp_path: Path) -> None:
    source = tmp_path / "SlayerPlugin.java"
    source.write_text(
        "package dev.agent;\n"
        "\n"
        "import org.bukkit.plugin.java.JavaPlugin;\n"
        "\n"
        "public class SlayerPlugin extends JavaPlugin {\n"
        "    public int reward(int amount) {\n"
        "        getServer();\n"
        "        return amount;\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    server = build_workspace_mcp_server(tmp_path)

    mapped = _mcp_call(server, "java_light_map", {"path": "SlayerPlugin.java", "output_format": "json"})
    imports = _mcp_call(server, "java_light_imports", {"path": "SlayerPlugin.java", "output_format": "json"})
    symbol = _mcp_call(
        server,
        "java_light_symbol_get",
        {"path": "SlayerPlugin.java", "symbol": "reward", "output_format": "json"},
    )
    body_hash = symbol["result"]["structuredContent"]["body_hash"]
    replaced = _mcp_call(
        server,
        "java_light_replace_symbol_body",
        {
            "path": "SlayerPlugin.java",
            "symbol": "reward",
            "expect_hash": body_hash,
            "replacement": "        return 2;\n",
            "output_format": "json",
        },
    )
    parsed = _mcp_call(server, "java_light_parse_check", {"path": "SlayerPlugin.java", "output_format": "json"})
    stale = _mcp_call(
        server,
        "java_light_replace_symbol_body",
        {
            "path": "SlayerPlugin.java",
            "symbol": "reward",
            "expect_hash": body_hash,
            "replacement": "        return 3;\n",
            "output_format": "json",
        },
    )
    indexed = _mcp_call(
        server,
        "java_light_index",
        {"paths": ["SlayerPlugin.java"], "cache_dir": "cache", "output_format": "json"},
    )
    queried = _mcp_call(
        server,
        "java_light_query",
        {"name": "reward", "cache_dir": "cache", "output_format": "json"},
    )

    assert mapped["result"]["isError"] is False
    assert mapped["result"]["structuredContent"]["symbols"][0]["qualified_name"] == "dev.agent.SlayerPlugin"
    assert imports["result"]["structuredContent"]["imports"][1]["text"] == "import org.bukkit.plugin.java.JavaPlugin;"
    assert replaced["result"]["structuredContent"]["changed"] is True
    assert parsed["result"]["isError"] is False
    assert stale["result"]["isError"] is True
    assert stale["result"]["structuredContent"]["error"] == "symbol body hash mismatch"
    assert indexed["result"]["structuredContent"]["ok"] is True
    assert queried["result"]["structuredContent"]["matches"][0]["symbol"]["qualified_name"] == "dev.agent.SlayerPlugin.reward"
    assert "return 2;" in source.read_text(encoding="utf-8")


def test_workspace_mcp_java_light_blocks_paths_outside_workspace(tmp_path: Path) -> None:
    server = build_workspace_mcp_server(tmp_path)

    response = _mcp_call(
        server,
        "java_light_map",
        {"path": str(tmp_path.parent / "outside.java")},
    )

    assert response["result"]["isError"] is True
    assert "outside workspace" in response["result"]["content"][0]["text"]


def test_workspace_mcp_java_code_map_validates_edits_indexes_and_batches(tmp_path: Path) -> None:
    source = tmp_path / "Plugin.java"
    source.write_text(
        "package sample;\n"
        "\n"
        "public class Plugin {\n"
        "    public int reward(int amount) {\n"
        "        return amount;\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    _write_fake_javac(tmp_path, exit_code=0)
    server = build_workspace_mcp_server(tmp_path)

    with mock.patch.dict(os.environ, {"PATH": str(tmp_path)}):
        mapped = _mcp_call(server, "java_code_map_map", {"path": "Plugin.java", "output_format": "json"})
        parsed = _mcp_call(server, "java_code_map_parse_check", {"path": "Plugin.java", "output_format": "json"})
        parsed_many = _mcp_call(
            server,
            "java_code_map_parse_check",
            {"paths": ["Plugin.java"], "output_format": "json"},
        )
        symbol = _mcp_call(
            server,
            "java_code_map_symbol_get",
            {"path": "Plugin.java", "symbol": "reward", "output_format": "json"},
        )
        body_hash = symbol["result"]["structuredContent"]["body_hash"]
        replaced = _mcp_call(
            server,
            "java_code_map_replace_symbol_body",
            {
                "path": "Plugin.java",
                "symbol": "reward",
                "expect_hash": body_hash,
                "replacement": "        return amount + 1;\n",
                "output_format": "json",
            },
        )
        imported = _mcp_call(
            server,
            "java_code_map_imports_add",
            {
                "path": "Plugin.java",
                "import": "java.util.List",
                "check_only": True,
                "output_format": "json",
            },
        )
        indexed = _mcp_call(
            server,
            "java_code_map_index",
            {"paths": ["Plugin.java"], "cache_dir": "cache", "output_format": "json"},
        )
        batch = _mcp_call(
            server,
            "java_code_map_batch",
            {
                "plan": {
                    "operations": [
                        {
                            "operation": "imports-add",
                            "file_path": "Plugin.java",
                            "import": "java.util.Map",
                        }
                    ]
                },
                "check_only": True,
                "output_format": "json",
            },
        )
    assert mapped["result"]["isError"] is False
    assert mapped["result"]["structuredContent"]["compile_validated"] is True
    assert parsed["result"]["structuredContent"]["ok"] is True
    assert parsed_many["result"]["structuredContent"]["ok"] is True
    assert symbol["result"]["structuredContent"]["qualified_name"] == "sample.Plugin.reward"
    assert replaced["result"]["structuredContent"]["changed"] is True
    assert imported["result"]["structuredContent"]["changed"] is True
    assert imported["result"]["structuredContent"]["check_only"] is True
    assert indexed["result"]["structuredContent"]["ok"] is True
    assert batch["result"]["structuredContent"]["operations"][0]["operation"] == "imports-add"
    assert "return amount + 1;" in source.read_text(encoding="utf-8")


def test_workspace_mcp_java_code_map_can_force_jdt_backend(tmp_path: Path) -> None:
    source = tmp_path / "Plugin.java"
    source.write_text(
        "package sample;\n"
        "\n"
        "public class Plugin {\n"
        "    public int reward(int amount) {\n"
        "        return amount;\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    _write_fake_javac(tmp_path, exit_code=0)
    helper = _write_fake_jdt_helper(tmp_path, source)
    server = build_workspace_mcp_server(tmp_path)

    with mock.patch.dict(os.environ, {"PATH": str(tmp_path)}):
        mapped = _mcp_call(
            server,
            "java_code_map_map",
            {
                "path": "Plugin.java",
                "ast_backend": "jdt",
                "jdt_helper": helper.name,
                "output_format": "json",
            },
        )
        symbol = _mcp_call(
            server,
            "java_code_map_symbol_get",
            {
                "path": "Plugin.java",
                "symbol": "sample.Plugin.reward",
                "ast_backend": "jdt",
                "jdt_helper": helper.name,
                "output_format": "json",
            },
        )
        replaced = _mcp_call(
            server,
            "java_code_map_replace_symbol_body",
            {
                "path": "Plugin.java",
                "symbol": "sample.Plugin.reward",
                "expect_hash": "body-hash",
                "replacement": "        return amount + 2;\n",
                "ast_backend": "jdt",
                "jdt_helper": helper.name,
                "output_format": "json",
            },
        )
        calls = _mcp_call(
            server,
            "java_code_map_calls",
            {
                "path": "Plugin.java",
                "symbol": "sample.Plugin.reward",
                "ast_backend": "jdt",
                "jdt_helper": helper.name,
                "output_format": "json",
            },
        )
        refs = _mcp_call(
            server,
            "java_code_map_refs",
            {
                "path": "Plugin.java",
                "name": "sample.Plugin.rewards",
                "scope": "sample.Plugin.reward",
                "ast_backend": "jdt",
                "jdt_helper": helper.name,
                "output_format": "json",
            },
        )
        graph = _mcp_call(
            server,
            "java_code_map_call_graph",
            {
                "path": "Plugin.java",
                "ast_backend": "jdt",
                "jdt_helper": helper.name,
                "output_format": "json",
            },
        )

    assert mapped["result"]["isError"] is False
    assert mapped["result"]["structuredContent"]["ast_backend"] == "jdt"
    assert mapped["result"]["structuredContent"]["semantic"] is True
    assert mapped["result"]["structuredContent"]["symbols"][0]["qualified_name"] == "sample.Plugin"
    assert symbol["result"]["structuredContent"]["body_hash"] == "body-hash"
    assert replaced["result"]["isError"] is False
    assert replaced["result"]["structuredContent"]["old_hash"] == "body-hash"
    assert calls["result"]["structuredContent"]["calls"][0]["qualified_name"] == "sample.Plugin.helper"
    assert refs["result"]["structuredContent"]["refs"][0]["qualified_name"] == "sample.Plugin.rewards"
    assert graph["result"]["structuredContent"]["edges"][0]["from"] == "sample.Plugin.reward"
    assert "return amount + 2;" in source.read_text(encoding="utf-8")


def test_workspace_mcp_java_code_map_blocks_paths_outside_workspace(tmp_path: Path) -> None:
    server = build_workspace_mcp_server(tmp_path)

    response = _mcp_call(
        server,
        "java_code_map_map",
        {"path": str(tmp_path.parent / "outside.java")},
    )

    assert response["result"]["isError"] is True
    assert "outside workspace" in response["result"]["content"][0]["text"]


def test_workspace_mcp_cpp_code_map_inspects_edits_indexes_and_batches(tmp_path: Path) -> None:
    source = _write_cpp_sample_project(tmp_path)
    second = tmp_path / "second.cpp"
    second.write_text("int second() { return 2; }\n", encoding="utf-8")
    compile_db = json.loads((tmp_path / "compile_commands.json").read_text(encoding="utf-8"))
    compile_db.append(
        {
            "directory": str(tmp_path),
            "arguments": [
                "/usr/bin/c++",
                "-std=c++17",
                "-c",
                str(second),
                "-o",
                "second.o",
            ],
            "file": str(second),
        }
    )
    (tmp_path / "compile_commands.json").write_text(json.dumps(compile_db), encoding="utf-8")
    server = build_workspace_mcp_server(tmp_path)

    mapped = _mcp_call(
        server,
        "cpp_code_map_map",
        {"path": "sample.cpp", "compile_db": ".", "output_format": "json"},
    )
    doctor = _mcp_call(
        server,
        "cpp_code_map_doctor",
        {"path": "sample.cpp", "compile_db": ".", "output_format": "json"},
    )
    symbol = _mcp_call(
        server,
        "cpp_code_map_symbol_get",
        {"path": "sample.cpp", "symbol": "add", "compile_db": ".", "output_format": "json"},
    )
    if symbol["result"]["isError"]:
        assert symbol["result"]["structuredContent"]["details"]["missing"] == "clang.cindex"
        assert "clang Python bindings are not installed" in symbol["result"]["content"][0]["text"]
        return
    body_hash = symbol["result"]["structuredContent"]["body_hash"]
    include = _mcp_call(
        server,
        "cpp_code_map_includes_add",
        {"path": "sample.cpp", "include": "#include <stdint.h>", "check_only": True, "output_format": "json"},
    )
    replaced = _mcp_call(
        server,
        "cpp_code_map_replace_symbol_body",
        {
            "path": "sample.cpp",
            "symbol": "add",
            "expect_hash": body_hash,
            "replacement": "    return left - right;\n",
            "compile_db": ".",
            "output_format": "json",
        },
    )
    parsed = _mcp_call(
        server,
        "cpp_code_map_parse_check",
        {"path": "sample.cpp", "compile_db": ".", "output_format": "json"},
    )
    parsed_many = _mcp_call(
        server,
        "cpp_code_map_parse_check",
        {"paths": ["sample.cpp", "second.cpp"], "compile_db": ".", "output_format": "json"},
    )
    stale = _mcp_call(
        server,
        "cpp_code_map_replace_symbol_body",
        {
            "path": "sample.cpp",
            "symbol": "add",
            "expect_hash": body_hash,
            "replacement": "\n{\n    return 0;\n}\n",
            "compile_db": ".",
            "output_format": "json",
        },
    )
    indexed = _mcp_call(
        server,
        "cpp_code_map_index",
        {"paths": ["sample.cpp"], "compile_db": ".", "cache_dir": "cache", "output_format": "json"},
    )
    batch = _mcp_call(
        server,
        "cpp_code_map_batch",
        {
            "plan": [
                {
                    "command": "includes-add",
                    "file_path": "sample.cpp",
                    "include_statement": "#include <stddef.h>",
                }
            ],
            "check_only": True,
            "output_format": "json",
        },
    )

    assert mapped["result"]["structuredContent"]["symbols"][0]["qualified_name"] == "add"
    assert doctor["result"]["structuredContent"]["ok"] is True
    assert include["result"]["structuredContent"]["changed"] is True
    assert replaced["result"]["structuredContent"]["changed"] is True
    assert parsed["result"]["structuredContent"]["ok"] is True
    assert parsed_many["result"]["structuredContent"]["ok"] is True
    assert len(parsed_many["result"]["structuredContent"]["files"]) == 2
    assert stale["result"]["isError"] is True
    assert stale["result"]["structuredContent"]["error"].startswith("symbol body hash mismatch")
    assert indexed["result"]["structuredContent"]["ok"] is True
    assert batch["result"]["structuredContent"]["operations"][0]["operation"] == "includes-add"
    assert "int add(int left, int right)\n{\n    return left - right;\n}\n" in source.read_text(encoding="utf-8")


def test_workspace_mcp_cpp_code_map_blocks_batch_paths_outside_workspace(tmp_path: Path) -> None:
    server = build_workspace_mcp_server(tmp_path)

    response = _mcp_call(
        server,
        "cpp_code_map_batch",
        {
            "plan": [
                {
                    "command": "includes-add",
                    "file_path": str(tmp_path.parent / "outside.cpp"),
                    "include_statement": "#include <stdint.h>",
                }
            ],
        },
    )

    assert response["result"]["isError"] is True
    assert "outside workspace" in response["result"]["content"][0]["text"]


def test_workspace_mcp_diff_report_renders_and_composes_reports(tmp_path: Path) -> None:
    diff_path = _write_sample_diff(tmp_path)
    comments_path = tmp_path / "comments.json"
    comments_path.write_text(
        json.dumps({"inline": [{"file": "app.py", "line": 2, "body": "MCP note"}]}),
        encoding="utf-8",
    )
    report_json_path = tmp_path / "dashboard.json"
    report_json_path.write_text(
        json.dumps({"title": "Dashboard", "metrics": [{"label": "Rows", "value": 3}]}),
        encoding="utf-8",
    )
    findings_path = tmp_path / "findings.json"
    findings_path.write_text(
        json.dumps(
            {
                "summary": "Generated from MCP findings",
                "inline": [
                    {
                        "file": "app.py",
                        "contains": "added",
                        "title": "Added call",
                        "body": "Review this call.",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    server = build_workspace_mcp_server(tmp_path)

    rendered = _mcp_call(
        server,
        "diff_report_render",
        {
            "diff_file": "change.patch",
            "comments": "comments.json",
            "output": "report.html",
            "title": "MCP diff report",
        },
    )
    initialized = _mcp_call(
        server,
        "diff_report_init_comments",
        {"diff_file": "change.patch", "output_comments": "template.json"},
    )
    composed = _mcp_call(
        server,
        "diff_report_compose_findings",
        {
            "diff_file": "change.patch",
            "findings": "findings.json",
            "output_comments": "composed.json",
            "compose_report": "compose-report.json",
            "output": "composed.html",
            "title": "Composed report",
        },
    )
    dashboard = _mcp_call(
        server,
        "diff_report_render_json",
        {"report_json": "dashboard.json", "output": "dashboard.html"},
    )

    assert rendered["result"]["isError"] is False
    assert rendered["result"]["structuredContent"]["output"] == str(tmp_path / "report.html")
    rendered_html = (tmp_path / "report.html").read_text(encoding="utf-8")
    assert rendered_html.find("MCP note") >= 0
    assert rendered_html.find("data-feedback-capability='diagram-feedback'") >= 0
    assert rendered_html.find("Diagram feedback available") >= 0
    assert initialized["result"]["isError"] is False
    template = json.loads((tmp_path / "template.json").read_text(encoding="utf-8"))
    assert template["inline"] == []
    assert template["_template"]["added_lines"][0]["line"] == 2
    assert composed["result"]["isError"] is False
    assert composed["result"]["structuredContent"]["diagnostics"] == []
    assert "Generated from MCP findings" in (tmp_path / "composed.json").read_text(encoding="utf-8")
    assert (tmp_path / "compose-report.json").exists()
    assert (tmp_path / "composed.html").read_text(encoding="utf-8").find("Composed report") >= 0
    assert dashboard["result"]["isError"] is False
    assert (tmp_path / "dashboard.html").read_text(encoding="utf-8").find("Dashboard") >= 0
    assert diff_path.exists()


def test_workspace_mcp_diff_report_blocks_paths_outside_workspace(tmp_path: Path) -> None:
    _write_sample_diff(tmp_path)
    server = build_workspace_mcp_server(tmp_path)

    response = _mcp_call(
        server,
        "diff_report_render",
        {
            "diff_file": "change.patch",
            "output": str(tmp_path.parent / "outside.html"),
        },
    )

    assert response["result"]["isError"] is True
    assert "outside workspace" in response["result"]["content"][0]["text"]


def test_workspace_mcp_diff_report_records_agent_review_reply(tmp_path: Path) -> None:
    from agent_tools.agent_workspace.components.diff_report_feedback.src.review_feedback import (
        accept_review_feedback_submission,
    )
    from agent_tools.agent_workspace.components.diff_report_feedback.src.review_feedback import (
        review_feedback_submission,
    )
    from agent_tools.agent_workspace.components.diff_report_feedback.src.review_feedback import (
        review_feedback_thread_ids,
    )
    from agent_tools.agent_workspace.components.diff_report_feedback.api import (
        start_diff_report_feedback_server,
    )

    task = tmp_path / "tasks" / "sample"
    report = task / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(
        '<meta name="agent-workspace-review-feedback-token" content="secret">',
        encoding="utf-8",
    )
    submission = review_feedback_submission(
        tmp_path,
        {
            "id": "10000000-0000-4000-8000-000000000001",
            "report": report.as_uri(),
            "report_token": "secret",
            "items": [
                {
                    "file": "app.py",
                    "line": 2,
                    "side": "new",
                    "text": "Handle the empty value.",
                    "code": "parse(value)",
                    "anchor_format": "source-v1",
                }
            ],
        },
    )
    accept_review_feedback_submission(submission)
    thread_id = review_feedback_thread_ids(submission)[0]
    server = build_workspace_mcp_server(tmp_path)
    arguments = {
        "task": "tasks/sample",
        "thread_id": thread_id,
        "body": "Added an explicit empty-value guard and regression coverage.",
        "reply_id": "20000000-0000-4000-8000-000000000001",
    }

    feedback_handle = start_diff_report_feedback_server(tmp_path)
    try:
        response = _mcp_call(server, "diff_report_review_reply", arguments)
        repeated = _mcp_call(server, "diff_report_review_reply", arguments)
        conflict = _mcp_call(
            server,
            "diff_report_review_reply",
            {**arguments, "body": "Different answer with a reused reply ID."},
        )
        next_turn = _mcp_call(
            server,
            "diff_report_review_reply",
            {**arguments, "reply_id": "20000000-0000-4000-8000-000000000002"},
        )
    finally:
        feedback_handle.stop()

    assert response["result"]["isError"] is False
    assert response["result"]["structuredContent"]["notified"] is True
    assert repeated["result"]["structuredContent"] == response["result"]["structuredContent"]
    assert conflict["result"]["isError"] is True
    assert "already used for different content" in conflict["result"]["content"][0]["text"]
    assert next_turn["result"]["isError"] is False
    lookup = {"task": "tasks/sample", "thread_id": thread_id}
    result = _mcp_call(server, "diff_report_review_get", lookup)["result"]
    assert result["isError"] is False
    thread = result["structuredContent"]["thread"]
    assert thread["id"] == thread_id
    assert thread["report"] == "report/diff/review.html"
    assert thread["file"] == "app.py"
    assert [message["author"] for message in thread["messages"]] == ["user", "assistant", "assistant"]
    assert [message["id"] for message in thread["messages"][1:]] == [
        arguments["reply_id"], "20000000-0000-4000-8000-000000000002",
    ]
    assert "Handle the empty value." in result["content"][0]["text"]
    database = report.parent / "review-feedback.sqlite3"
    with sqlite3.connect(database) as connection:
        messages = connection.execute(
            "SELECT author, body FROM review_messages WHERE thread_id = ? ORDER BY created_at",
            (thread_id,),
        ).fetchall()
        connection.execute(
            "UPDATE review_threads SET deleted_at = '2026-11-30T11:00:00+00:00' WHERE id = ?",
            (thread_id,),
        )
    assert messages == [
        ("user", "Handle the empty value."),
        ("assistant", "Added an explicit empty-value guard and regression coverage."),
        ("assistant", "Added an explicit empty-value guard and regression coverage."),
    ]
    rejected = _mcp_call(
        server,
        "diff_report_review_reply",
        {**arguments, "body": "This reply must not be attached after deletion."},
    )
    assert rejected["result"]["isError"] is True
    assert "review thread was not found" in rejected["result"]["content"][0]["text"]
    missing = _mcp_call(server, "diff_report_review_get", lookup)["result"]
    assert missing["isError"] is True
    assert "review thread was not found" in missing["content"][0]["text"]


def test_workspace_mcp_yocto_diag_builds_command_and_analyzes_graphs(tmp_path: Path) -> None:
    yocto_dir = tmp_path / "yocto"
    yocto_dir.mkdir()
    prefix = tmp_path / "logs" / "bitbake-graph"
    _write_yocto_graphs(prefix)
    server = build_workspace_mcp_server(tmp_path)

    command = _mcp_call(
        server,
        "yocto_diag_command",
        {
            "yocto_dir": "yocto",
            "build_dir": "build",
            "init_script": "poky/oe-init-build-env",
            "bitbake_args": "-g core-image-minimal",
            "graph_output_dir": "logs",
            "graph_label": "graph label",
        },
    )
    analyzed = _mcp_call(
        server,
        "yocto_diag_analyze_graph",
        {"prefix": "logs/bitbake-graph"},
    )

    assert command["result"]["isError"] is False
    assert "bitbake -T" in command["result"]["structuredContent"]["command"]
    assert "graph_label-" in command["result"]["structuredContent"]["command"]
    assert "/yocto" in command["result"]["structuredContent"]["yocto_dir"]
    assert command["result"]["structuredContent"]["graph_copy"]["label"] == "graph label"
    assert analyzed["result"]["isError"] is False
    assert "- recipes in pn-buildlist: 2" in analyzed["result"]["content"][0]["text"]
    assert "- edges: 2" in analyzed["result"]["content"][0]["text"]


def test_workspace_mcp_yocto_diag_blocks_paths_outside_workspace(tmp_path: Path) -> None:
    server = build_workspace_mcp_server(tmp_path)

    command = _mcp_call(
        server,
        "yocto_diag_command",
        {
            "yocto_dir": str(tmp_path.parent),
            "bitbake_args": "-g core-image-minimal",
        },
    )
    analyzed = _mcp_call(
        server,
        "yocto_diag_analyze_graph",
        {"prefix": str(tmp_path.parent / "graph")},
    )

    assert command["result"]["isError"] is True
    assert analyzed["result"]["isError"] is True
    assert "outside workspace" in command["result"]["content"][0]["text"]
    assert "outside workspace" in analyzed["result"]["content"][0]["text"]


def test_workspace_mcp_yaml_map_inspects_and_edits_with_hash_guard(tmp_path: Path) -> None:
    source = tmp_path / "config.yaml"
    source.write_text(
        "root:\n"
        "  enabled: true\n"
        "  items:\n"
        "    - one\n",
        encoding="utf-8",
    )
    server = build_workspace_mcp_server(tmp_path)

    mapped = _mcp_call(server, "yaml_map_file", {"path": "config.yaml"})
    project = _mcp_call(server, "yaml_map_project", {"path": ".", "output_format": "json"})
    parsed = _mcp_call(server, "yaml_map_parse_check", {"path": "config.yaml"})
    snapshot = _mcp_call(
        server,
        "yaml_map_path_get",
        {"path": "config.yaml", "yaml_path": "root.items", "output_format": "json"},
    )
    items_hash = snapshot["result"]["structuredContent"]["value_hash"]
    inserted = _mcp_call(
        server,
        "yaml_map_item_insert",
        {
            "path": "config.yaml",
            "yaml_path": "root.items",
            "expect_hash": items_hash,
            "value": "two",
            "output_format": "json",
        },
    )
    enabled = _mcp_call(
        server,
        "yaml_map_path_get",
        {"path": "config.yaml", "yaml_path": "root.enabled", "output_format": "json"},
    )
    enabled_hash = enabled["result"]["structuredContent"]["value_hash"]
    changed = _mcp_call(
        server,
        "yaml_map_path_set",
        {
            "path": "config.yaml",
            "yaml_path": "root.enabled",
            "expect_hash": enabled_hash,
            "value": False,
            "output_format": "json",
        },
    )
    deleted = _mcp_call(
        server,
        "yaml_map_path_delete",
        {
            "path": "config.yaml",
            "yaml_path": "root.items[0]",
            "expect_hash": "stale",
            "output_format": "json",
        },
    )

    assert mapped["result"]["isError"] is False
    assert "config.yaml" in mapped["result"]["content"][0]["text"]
    assert project["result"]["structuredContent"]["entries"][0]["file_path"] == "config.yaml"
    assert parsed["result"]["isError"] is False
    assert inserted["result"]["structuredContent"]["changed"] is True
    assert changed["result"]["structuredContent"]["changed"] is True
    assert deleted["result"]["isError"] is True
    assert deleted["result"]["structuredContent"]["code"] == "hash-mismatch"
    assert "enabled: false" in source.read_text(encoding="utf-8")
    assert "- two" in source.read_text(encoding="utf-8")


def test_workspace_mcp_lists_high_level_repo_guard_tools(tmp_path: Path) -> None:
    server = build_workspace_mcp_server(tmp_path)

    response = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    assert response is not None
    tools = {tool["name"] for tool in response["result"]["tools"]}
    assert {
        "repo_guard_repos_add",
        "repo_guard_repos_list",
        "repo_guard_repos_remove",
        "repo_guard_repos_validate",
        "workspace_validate",
        "workspace_validation_policy",
        "workspace_validation_status",
    }.issubset(tools)
    assert "repo_registry_add" not in tools
    assert "repo_registry_list" not in tools
    assert "validate_changed" not in tools
    assert "validate_task" not in tools
    assert "workspace_validation_commit_message" not in tools
    assert "workspace_validation_receipt_writer" not in tools


def test_workspace_mcp_repo_guard_policy_and_validate(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "README.md").write_text("ok\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "Initial", "-s")
    server = build_workspace_mcp_server(tmp_path)

    policy_response = _mcp_call(server, "workspace_validation_policy", {"repo": "repo"})
    validate_response = _mcp_call(server, "workspace_validate", {"repo": "repo"})

    assert policy_response["result"]["isError"] is False
    assert policy_response["result"]["structuredContent"]["checks"]
    assert validate_response["result"]["isError"] is False
    assert validate_response["result"]["structuredContent"]["status"] == "pass"
    assert "repo_guard: pass" in validate_response["result"]["content"][0]["text"]


def test_workspace_mcp_repo_guard_repos_adds_validates_and_removes(tmp_path: Path) -> None:
    task_dir = tmp_path / "tasks" / "sample"
    repo = task_dir / "dev" / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init")
    server = build_workspace_mcp_server(tmp_path)

    add_response = _mcp_call(
        server,
        "repo_guard_repos_add",
        {
            "task": "tasks/sample",
            "repo": "tasks/sample/dev/repo",
            "role": "task-dev",
        },
    )
    list_response = _mcp_call(server, "repo_guard_repos_list", {"task": "tasks/sample"})
    validate_response = _mcp_call(server, "repo_guard_repos_validate", {"task": "tasks/sample"})
    rename_target = task_dir / "dev" / "repo-removed"
    repo.rename(rename_target)
    remove_response = _mcp_call(
        server,
        "repo_guard_repos_remove",
        {"task": "tasks/sample", "repo": "tasks/sample/dev/repo"},
    )

    assert add_response["result"]["isError"] is False
    repositories = add_response["result"]["structuredContent"]["repositories"]
    assert repositories == [{"path": "tasks/sample/dev/repo", "role": "task-dev"}]
    assert list_response["result"]["structuredContent"]["repositories"] == repositories
    assert validate_response["result"]["isError"] is False
    assert "PASS" in validate_response["result"]["content"][0]["text"]
    assert remove_response["result"]["structuredContent"]["repositories"] == []
    assert remove_response["result"]["content"][0]["text"].strip() == "repositories: []"


def test_workspace_mcp_repo_guard_repos_rejects_non_task_path(tmp_path: Path) -> None:
    server = build_workspace_mcp_server(tmp_path)

    response = _mcp_call(server, "repo_guard_repos_list", {"task": "."})

    assert response["result"]["isError"] is True
    assert "workspace tasks/" in response["result"]["content"][0]["text"]


def test_workspace_mcp_calls_task_context_query(tmp_path: Path) -> None:
    task_dir = tmp_path / "tasks" / "sample"
    task_dir.mkdir(parents=True)
    from agent_tools.tools.task_context import set_slot

    set_slot(task_dir, "goal", "Read context through MCP.")
    server = build_workspace_mcp_server(tmp_path)

    response = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "task_context_query",
                "arguments": {
                    "task": "tasks/sample",
                    "categories": ["goal"],
                    "format": "json",
                },
            },
        }
    )

    assert response is not None
    result = response["result"]
    assert result["isError"] is False
    assert result["structuredContent"]["slots"][0]["category"] == "goal"
    assert result["structuredContent"]["slots"][0]["content"] == "Read context through MCP."


def test_workspace_mcp_task_context_query_blocks_non_task_paths(tmp_path: Path) -> None:
    outside = tmp_path / "not-a-task"
    outside.mkdir()
    server = build_workspace_mcp_server(tmp_path)

    response = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {
                "name": "task_context_query",
                "arguments": {
                    "task": "not-a-task",
                },
            },
        }
    )

    assert response is not None
    result = response["result"]
    assert result["isError"] is True
    assert "workspace tasks/" in result["content"][0]["text"]


def test_workspace_mcp_task_context_slot_and_journal_flow(tmp_path: Path) -> None:
    task_dir = tmp_path / "tasks" / "sample"
    task_dir.mkdir(parents=True)
    server = build_workspace_mcp_server(tmp_path)
    from agent_tools.tools.task_context.memory import memory_status

    slot_response = _mcp_call(
        server,
        "task_context_edit_slot",
        {
            "task": "tasks/sample",
            "category": "goal",
            "expected_memory_revision": memory_status(task_dir)["revision"],
            "operation": "append",
            "content": "Exercise full task_context MCP.",
            "format": "json",
        },
    )
    assert slot_response["result"]["isError"] is False
    assert slot_response["result"]["structuredContent"]["slot"]["category"] == "goal"
    assert slot_response["result"]["structuredContent"]["slots"][0]["content"] == "Exercise full task_context MCP."

    entry_response = _mcp_call(
        server,
        "task_context_add_entry",
            {
                "task": "tasks/sample",
                "summary": "MCP entry",
                "severity": "high",
                "labels": ["tooling"],
                "details": "Created through MCP.",
            },
        )
    assert entry_response["result"]["isError"] is False
    entry_id = entry_response["result"]["structuredContent"]["entry"]["id"]

    edit_response = _mcp_call(
        server,
        "task_context_edit_entries",
        {
            "task": "tasks/sample",
            "ids": [entry_id],
            "set_status": "resolved",
            "format": "json",
        },
    )
    assert edit_response["result"]["structuredContent"]["count"] == 1
    assert edit_response["result"]["structuredContent"]["entries"][0]["status"] == "resolved"

    compact_response = _mcp_call(
        server,
        "task_context_compact",
        {
            "task": "tasks/sample",
            "statuses": ["resolved"],
            "limit": 5000,
        },
    )
    assert "Exercise full task_context MCP." in compact_response["result"]["content"][0]["text"]


def test_workspace_mcp_task_context_edit_slot_returns_compact_ack(tmp_path: Path) -> None:
    task_dir = tmp_path / "tasks" / "sample"
    task_dir.mkdir(parents=True)
    from agent_tools.tools.task_context import set_slot
    set_slot(task_dir, "goal", "Goal")
    set_slot(task_dir, "operational-memory", "Current")
    server = build_workspace_mcp_server(tmp_path)

    response = _mcp_call(
        server,
        "task_context_edit_slot",
        {
            "task": "tasks/sample",
            "category": "working-memory",
            "operation": "append",
            "content": "Repeated verbose context entry for dictionary output.",
            "format": "agent",
        },
    )

    assert response["result"]["isError"] is False
    text = response["result"]["content"][0]["text"]
    assert json.loads(text)["status"] == "ok"
    assert "Repeated verbose context entry" not in text
    assert "## Task Dictionary" not in text
    assert response["result"]["structuredContent"]["slot"] == "working-memory"


def test_workspace_mcp_task_context_edit_slot_partial_ack_and_conflict(tmp_path: Path) -> None:
    from agent_tools.tools.task_context import load_slots, set_slot

    task_dir = tmp_path / "tasks" / "sample"
    task_dir.mkdir(parents=True)
    set_slot(task_dir, "operational-memory", "Long original context.\n\nOld fact.")
    server = build_workspace_mcp_server(tmp_path)
    base = {"task": "tasks/sample", "category": "operational-memory"}
    for edit in (
        {"operation": "append", "content": "New fact."},
        {"operation": "replace_text", "old_text": "Old fact.", "content": "Corrected fact."},
    ):
        from agent_tools.tools.task_context.memory import memory_status
        response = _mcp_call(server, "task_context_edit_slot", {**base, **edit,
                             "expected_memory_revision": memory_status(task_dir)["revision"]})
        result = response["result"]
        assert result["isError"] is False
        assert "Long original context" not in json.dumps(result)
        assert result["structuredContent"]["slot"] == "operational-memory"
    conflict = _mcp_call(server, "task_context_edit_slot", {
        **base, "operation": "replace_text", "old_text": "Old fact.", "content": "Bad edit.",
        "expected_memory_revision": memory_status(task_dir)["revision"],
    })
    assert conflict["result"]["isError"] is True
    (slot,) = load_slots(task_dir, ["operational-memory"])
    assert slot.content == "Long original context.\n\nCorrected fact.\n\nNew fact."


def test_workspace_mcp_task_context_range_batch_uses_query_revision(tmp_path: Path) -> None:
    from agent_tools.tools.task_context import load_slots, set_slot

    task_dir = tmp_path / "tasks" / "sample"
    task_dir.mkdir(parents=True)
    set_slot(task_dir, "operational-memory", "А🙂\nold1\nold2")
    server = build_workspace_mcp_server(tmp_path)
    query = _mcp_call(server, "task_context_query", {
        "task": "tasks/sample", "categories": ["operational-memory"], "format": "json", "include_offsets": True,
    })
    slot = query["result"]["structuredContent"]["slots"][0]
    assert slot["line_offsets"] == [0, 3, 8]
    payload = {
        "task": "tasks/sample", "category": "operational-memory", "operation": "replace_ranges",
        "expected_revision": slot["revision"],
        "expected_memory_revision": query["result"]["structuredContent"]["memory"]["revision"],
        "edits": [{"start": 3, "end": 7, "content": "new1"}, {"start": 8, "end": 12, "content": "new2"}],
    }
    result = _mcp_call(server, "task_context_edit_slot", payload)["result"]
    assert result["isError"] is False
    assert "content" not in result["structuredContent"]
    updated = load_slots(task_dir, ["operational-memory"])[0]
    assert updated.content == "А🙂\nnew1\nnew2"
    assert result["structuredContent"]["revision"] == updated.revision
    assert _mcp_call(server, "task_context_edit_slot", payload)["result"]["isError"] is True
    assert load_slots(task_dir, ["operational-memory"]) == [updated]


def test_workspace_mcp_task_context_edit_slot_rejects_full_replacement(tmp_path: Path) -> None:
    from agent_tools.tools.task_context import load_slots, set_slot

    task_dir = tmp_path / "tasks" / "sample"
    task_dir.mkdir(parents=True)
    original = set_slot(task_dir, "operational-memory", "Existing context.")
    server = build_workspace_mcp_server(tmp_path)
    base = {"task": "tasks/sample", "category": "operational-memory", "content": "Full overwrite."}
    old_call = _mcp_call(server, "task_context_set_slot", base)
    assert "unknown tool" in old_call["error"]["message"]
    for edit in (base, {**base, "operation": "replace"}):
        response = _mcp_call(server, "task_context_edit_slot", edit)
        assert response["result"]["isError"] is True
    assert load_slots(task_dir, ["operational-memory"]) == [original]


def test_workspace_mcp_task_context_edit_slot_can_render_updated_slot(tmp_path: Path) -> None:
    task_dir = tmp_path / "tasks" / "sample"
    task_dir.mkdir(parents=True)
    server = build_workspace_mcp_server(tmp_path)
    from agent_tools.tools.task_context.memory import memory_status

    response = _mcp_call(
        server,
        "task_context_edit_slot",
        {
            "task": "tasks/sample",
            "category": "goal",
            "operation": "append",
            "expected_memory_revision": memory_status(task_dir)["revision"],
            "content": "Render this updated slot.",
            "format": "markdown",
            "render": True,
        },
    )

    assert response["result"]["isError"] is False
    text = response["result"]["content"][0]["text"]
    assert "| Goal" in text
    assert "Render this updated slot." in text


def test_workspace_mcp_task_context_edit_slot_can_compile_dictionary(tmp_path: Path) -> None:
    task_dir = tmp_path / "tasks" / "sample"
    task_dir.mkdir(parents=True)
    server = build_workspace_mcp_server(tmp_path)
    from agent_tools.tools.task_context.memory import memory_status
    repeated = "drivers/firmware/scmi/scmi.c"

    response = _mcp_call(
        server,
        "task_context_edit_slot",
        {
            "task": "tasks/sample",
            "category": "findings",
            "operation": "append",
            "expected_memory_revision": memory_status(task_dir)["revision"],
            "content": f"{repeated} starts. {repeated} validates. {repeated} remains active.",
            "format": "agent",
            "render": True,
            "compile_dictionary": True,
        },
    )

    assert response["result"]["isError"] is False
    text = response["result"]["content"][0]["text"]
    assert "## Task Dictionary" in text
    assert "§00 starts" in text


def test_workspace_mcp_task_context_dictionary_and_migrate(tmp_path: Path) -> None:
    task_dir = tmp_path / "tasks" / "sample"
    task_dir.mkdir(parents=True)
    server = build_workspace_mcp_server(tmp_path)
    legacy_entry = {
        "timestamp": "2026-01-02T03:04:05+00:00",
        "severity": "mid",
        "labels": ["legacy"],
        "status": "active",
        "summary": "Legacy entry",
    }
    (task_dir / "TASK_CONTEXT_LOG.jsonl").write_text(json.dumps(legacy_entry) + "\n", encoding="utf-8")

    migrate_response = _mcp_call(server, "task_context_migrate_legacy", {"task": "tasks/sample"})
    assert migrate_response["result"]["structuredContent"]["migrated"] == 1

    add_response = _mcp_call(
        server,
        "task_context_dictionary",
        {"task": "tasks/sample", "add": ["Agent Workspace"]},
    )
    assert add_response["result"]["structuredContent"]["added"] == 1

    list_response = _mcp_call(
        server,
        "task_context_dictionary",
        {"task": "tasks/sample", "format": "json"},
    )
    dictionary = list_response["result"]["structuredContent"]["dictionary"]
    assert dictionary[0]["value"] == "Agent Workspace"

    compile_response = _mcp_call(server, "task_context_compile_dictionary", {"task": "tasks/sample"})
    assert compile_response["result"]["isError"] is False
    assert "compiled dictionary" in compile_response["result"]["content"][0]["text"]


def _mcp_call(server: Any, name: str, arguments: dict[str, object]) -> dict[str, Any]:
    response = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert response is not None
    return response


def _write_cpp_sample_project(root: Path) -> Path:
    source = root / "sample.cpp"
    source.write_text(
        "int add(int left, int right)\n"
        "{\n"
        "    return left + right;\n"
        "}\n",
        encoding="utf-8",
    )
    (root / "compile_commands.json").write_text(
        json.dumps(
            [
                {
                    "directory": str(root),
                    "arguments": [
                        "/usr/bin/c++",
                        "-std=c++17",
                        "-c",
                        str(source),
                        "-o",
                        "sample.o",
                    ],
                    "file": str(source),
                }
            ]
        ),
        encoding="utf-8",
    )
    return source


def _write_sample_diff(root: Path) -> Path:
    diff_path = root / "change.patch"
    diff_path.write_text(
        "diff --git a/app.py b/app.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1 +1,2 @@\n"
        " keep()\n"
        "+added()\n",
        encoding="utf-8",
    )
    return diff_path


def _write_yocto_graphs(prefix: Path) -> None:
    _write_text(prefix.with_name(prefix.name + "-pn-buildlist"), "busybox\ncore-image-minimal\n")
    _write_text(
        prefix.with_name(prefix.name + "-task-depends.dot"),
        '"do_rootfs" -> "do_package" [label="x"];\n'
        '"do_package" -> "do_compile" [label="x"];\n',
    )
    _write_text(prefix.with_name(prefix.name + "-recipe-depends.dot"), '"image" -> "busybox";\n')
    _write_text(prefix.with_name(prefix.name + "-package-depends.dot"), '"busybox" -> "libc";\n')


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_fake_javac(root: Path, *, exit_code: int, stderr: str = "") -> Path:
    javac = root / "javac"
    javac.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' '{stderr}' >&2\n"
        f"exit {exit_code}\n",
        encoding="utf-8",
    )
    javac.chmod(0o755)
    return javac


def _write_fake_jdt_helper(root: Path, source: Path) -> Path:
    helper = root / "jdt-helper"
    text = source.read_text(encoding="utf-8")
    class_start = text.index("public class Plugin")
    method_start = text.index("public int reward")
    method_end = text.index("    }\n", method_start) + len("    }\n")
    body_start = text.index("{", method_start) + 1
    body_end = text.rindex("}", method_start, method_end)
    return_offset = text.index("return amount")
    method_name_offset = text.index("reward")
    payload = {
        "file": str(source),
        "schema_version": 1,
        "engine": "jdt",
        "ast_backend": "jdt",
        "semantic": True,
        "confidence": "jdt-ast",
        "diagnostics": [],
        "symbols": [
            {
                "name": "Plugin",
                "qualified_name": "sample.Plugin",
                "kind": "class",
                "span": {
                    "start_line": 3,
                    "start_column": 1,
                    "end_line": 8,
                    "end_column": 2,
                    "start_offset": class_start,
                    "end_offset": len(text),
                },
                "body_span": None,
                "hash": "class-hash",
                "body_hash": None,
                "children": [
                    {
                        "name": "reward",
                        "qualified_name": "sample.Plugin.reward",
                        "kind": "method",
                        "span": {
                            "start_line": 4,
                            "start_column": 5,
                            "end_line": 6,
                            "end_column": 6,
                            "start_offset": method_start,
                            "end_offset": method_end,
                        },
                        "body_span": {
                            "start_line": 4,
                            "start_column": 35,
                            "end_line": 6,
                            "end_column": 5,
                            "start_offset": body_start,
                            "end_offset": body_end,
                        },
                        "hash": "method-hash",
                        "body_hash": "body-hash",
                        "children": [],
                    }
                ],
            }
        ],
        "references": [
            {
                "name": "rewards",
                "qualified_name": "sample.Plugin.rewards",
                "binding_key": "Lsample/Plugin;.rewards",
                "binding_kind": "field",
                "kind": "reference",
                "line": 5,
                "column": 16,
                "span": {
                    "start_line": 5,
                    "start_column": 16,
                    "end_line": 5,
                    "end_column": 22,
                    "start_offset": return_offset,
                    "end_offset": return_offset + len("return"),
                },
                "text": "rewards",
                "enclosing_symbol": "sample.Plugin.reward",
            }
        ],
        "calls": [
            {
                "name": "helper",
                "qualified_name": "sample.Plugin.helper",
                "binding_key": "Lsample/Plugin;.helper()I",
                "kind": "method_invocation",
                "line": 4,
                "column": 16,
                "span": {
                    "start_line": 4,
                    "start_column": 16,
                    "end_line": 4,
                    "end_column": 22,
                    "start_offset": method_name_offset,
                    "end_offset": method_name_offset + len("reward"),
                },
                "text": "helper",
                "enclosing_symbol": "sample.Plugin.reward",
            }
        ],
        "call_graph": [
            {
                "from": "sample.Plugin.reward",
                "to": "sample.Plugin.helper",
                "name": "helper",
                "line": 4,
                "column": 16,
                "binding_key": "Lsample/Plugin;.helper()I",
            }
        ],
    }
    helper.write_text("#!/bin/sh\nprintf '%s\\n' '" + json.dumps(payload) + "'\n", encoding="utf-8")
    helper.chmod(0o755)
    return helper


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def test_workspace_mcp_memory_consolidation_and_paged_snapshot(tmp_path: Path) -> None:
    from agent_tools.tools.task_context import set_slot

    task = tmp_path / "tasks" / "sample"
    task.mkdir(parents=True)
    set_slot(task, "goal", "Goal")
    set_slot(task, "operational-memory", "Current")
    server = build_workspace_mcp_server(tmp_path)
    base = {"task": "tasks/sample"}
    def call(name, **args):
        return _mcp_call(server, name, {**base, **args})["result"]
    written = call("task_context_edit_slot", category="working-memory", operation="append", content="abcdef")
    assert written["structuredContent"]["status"] == "ok"
    first = call("task_context_query", categories=["working-memory"], format="json", max_chars=3)["structuredContent"]
    page = first["slots"][0]
    assert page["content"] == "abc" and page["next_start"] == 3
    next_page = call("task_context_query", categories=["working-memory"], format="json", max_chars=3,
                     start=3, expected_revision=page["revision"], expected_memory_revision=first["memory"]["revision"])
    assert next_page["structuredContent"]["slots"][0]["content"] == "def"
    begun = call("task_context_begin_consolidation")["structuredContent"]
    assert call("task_context_query", categories=["goal"], format="json", max_chars=3,
                expected_memory_revision=first["memory"]["revision"])["isError"]
    rejected = call("task_context_edit_slot", category="working-memory", operation="append", content="frozen")
    assert rejected["isError"] and rejected["structuredContent"]["accepted"] is False
    updated = call("task_context_edit_slot", category="findings", operation="append", content="abcdef",
                   expected_memory_revision=begun["revision"])["structuredContent"]
    finished = call("task_context_finish_consolidation", expected_revision=updated["memory_revision"])["structuredContent"]
    assert finished["mode"] == "normal" and finished["slots"]["working-memory"]["used"] == 0
