from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import urllib.request

from agent_tools.tools.diff_report.comments_compose import compose_comments_payload_with_diagnostics
from agent_tools.tools.diff_report.comments_template import build_comments_template
from agent_tools.tools.diff_report.core import generate_report
from agent_tools.tools.diff_report.core import generate_report_json
from agent_tools.tools.diff_report.diff_source import load_diff_source
from agent_tools.tools.diff_report.models import DiffReportError
from agent_tools.agent_workspace.components.diff_report_feedback.api import DIFF_REPORT_FEEDBACK_PORTS
from agent_tools.agent_workspace.components.diff_report_feedback.api import append_review_thread_reply
from agent_tools.agent_workspace.components.diff_report_feedback.api import read_review_thread
from agent_tools.agent_workspace.components.diff_report_feedback.api import review_report_token

from .registry import JsonObject, McpTool, ToolContext, ToolResult
from .registry import bool_arg, int_arg, optional_string_arg, resolve_workspace_path, string_arg


def diff_report_tools() -> list[McpTool]:
    return [
        McpTool(
            name="diff_report_render",
            title="Diff Report Render",
            description=(
                "Use instead of manually assembling review HTML for a git range or "
                "unified diff. Reads workspace paths, applies optional comments JSON, "
                "and writes the standard GitHub-style diff report artifact."
            ),
            input_schema=_render_input_schema(),
            handler=_diff_report_render,
        ),
        McpTool(
            name="diff_report_render_json",
            title="Diff Report Render JSON",
            description=(
                "Use instead of custom report rendering when a diff_report JSON "
                "payload already exists. Produces the standard HTML dashboard/report "
                "artifact from a workspace-relative JSON file."
            ),
            input_schema=_render_json_input_schema(),
            handler=_diff_report_render_json,
        ),
        McpTool(
            name="diff_report_init_comments",
            title="Diff Report Init Comments",
            description=(
                "Use before writing review findings instead of hand-building comments "
                "JSON. Extracts diff targets from a git range or diff file and writes "
                "a valid starter template."
            ),
            input_schema=_init_comments_input_schema(),
            handler=_diff_report_init_comments,
        ),
        McpTool(
            name="diff_report_compose_findings",
            title="Diff Report Compose Findings",
            description=(
                "Use instead of manually mapping draft findings to diff comments. "
                "Composes canonical comments JSON, reports diagnostics compactly, "
                "and can render the final HTML report in one guarded workflow."
            ),
            input_schema=_compose_findings_input_schema(),
            handler=_diff_report_compose_findings,
        ),
        McpTool(
            name="diff_report_review_get",
            title="Diff Report Review Get",
            description=(
                "Read one diff report review thread by task and thread ID. Returns "
                "the full discussion with message IDs and the reviewed code anchors."
            ),
            input_schema=_review_thread_input_schema(),
            handler=_diff_report_review_get,
        ),
        McpTool(
            name="diff_report_review_reply",
            title="Diff Report Review Reply",
            description=(
                "Use after handling feedback delivered from a diff report. Appends "
                "the assistant's answer to the specified durable review thread so "
                "the user can read it in the report and decide whether to resolve it."
            ),
            input_schema=_review_reply_input_schema(),
            handler=_diff_report_review_reply,
        ),
    ]


def _review_task_path(context: ToolContext, arguments: JsonObject) -> Path:
    task_path = resolve_workspace_path(context.workspace, string_arg(arguments, "task"))
    relative = task_path.relative_to(context.workspace)
    if len(relative.parts) != 2 or relative.parts[0] != "tasks" or not task_path.is_dir():
        raise ValueError("task must reference an existing tasks/<task> directory")
    return task_path


def _diff_report_review_get(context: ToolContext, arguments: JsonObject) -> ToolResult:
    try:
        task_path = _review_task_path(context, arguments)
        thread = read_review_thread(task_path, string_arg(arguments, "thread_id"))
    except (OSError, RuntimeError, sqlite3.Error, ValueError) as error:
        return _error_result(error)
    payload: JsonObject = {"task": task_path.relative_to(context.workspace).as_posix(), "thread": thread}
    return _json_result(payload, json.dumps(payload, ensure_ascii=False, indent=2))


def _diff_report_review_reply(context: ToolContext, arguments: JsonObject) -> ToolResult:
    try:
        task_path = _review_task_path(context, arguments)
        message = append_review_thread_reply(
            task_path,
            string_arg(arguments, "thread_id"),
            string_arg(arguments, "body"),
            arguments.get("reply_id"),
        )
    except (OSError, RuntimeError, sqlite3.Error, ValueError) as error:
        return _error_result(error)
    notified = _notify_review_feedback_server(
        context.workspace,
        task_path,
        str(message["report"]),
    )
    payload: JsonObject = {
        "task": task_path.relative_to(context.workspace).as_posix(),
        "message": message,
        "notified": notified,
    }
    return _json_result(payload, f"review reply stored for {message['thread_id']}\n")


def _notify_review_feedback_server(
    workspace: Path,
    task_path: Path,
    report: str,
) -> bool:
    report_path = (task_path / report).resolve()
    try:
        report_path.relative_to(task_path.resolve())
        token = review_report_token(report_path)
    except (OSError, ValueError):
        return False
    for port in DIFF_REPORT_FEEDBACK_PORTS:
        base_url = f"http://127.0.0.1:{port}"
        try:
            with urllib.request.urlopen(f"{base_url}/api/v1/handshake", timeout=0.2) as response:
                handshake = json.loads(response.read().decode("utf-8"))
            if handshake.get("workspace") != str(workspace.resolve()):
                continue
            capabilities = handshake.get("capabilities", [])
            if "review_feedback_events" not in capabilities:
                continue
            body = json.dumps(
                {"report": report_path.as_uri(), "report_token": token}
            ).encode("utf-8")
            request = urllib.request.Request(
                f"{base_url}/api/v1/review-events/notify",
                data=body,
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=0.5) as response:
                result = json.loads(response.read().decode("utf-8"))
            return bool(result.get("ok"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
    return False


def _diff_report_render(context: ToolContext, arguments: JsonObject) -> ToolResult:
    output_path = resolve_workspace_path(context.workspace, string_arg(arguments, "output"))
    try:
        generate_report(
            output_path=output_path,
            title=string_arg(arguments, "title", "PR Diff Review"),
            repo_path=_optional_workspace_path(context, arguments, "repo"),
            rev_range=string_arg(arguments, "rev_range", "HEAD^..HEAD"),
            diff_file=_optional_workspace_path(context, arguments, "diff_file"),
            comments_file=_optional_workspace_path(context, arguments, "comments"),
            context=int_arg(arguments, "context_lines", 80),
            display_label=optional_string_arg(arguments, "display_label"),
            refresh_targets=bool_arg(arguments, "refresh_targets", False),
            enable_feedback_runtime=not bool_arg(arguments, "disable_feedback_runtime", False),
        )
    except (DiffReportError, OSError, json.JSONDecodeError, ValueError) as error:
        return _error_result(error)
    payload: JsonObject = {"output": str(output_path)}
    if bool_arg(arguments, "refresh_targets", False):
        payload["refreshed_comments"] = str(output_path.with_suffix(".json"))
    return _json_result(payload, f"{output_path}\n")


def _diff_report_render_json(context: ToolContext, arguments: JsonObject) -> ToolResult:
    report_json = resolve_workspace_path(context.workspace, string_arg(arguments, "report_json"))
    output_path = resolve_workspace_path(context.workspace, string_arg(arguments, "output"))
    try:
        generate_report_json(
            report_file=report_json,
            output_path=output_path,
            title=optional_string_arg(arguments, "title"),
            enable_feedback_runtime=not bool_arg(arguments, "disable_feedback_runtime", False),
        )
    except (DiffReportError, OSError, json.JSONDecodeError, ValueError) as error:
        return _error_result(error)
    return _json_result({"output": str(output_path)}, f"{output_path}\n")


def _diff_report_init_comments(context: ToolContext, arguments: JsonObject) -> ToolResult:
    output_comments = resolve_workspace_path(context.workspace, string_arg(arguments, "output_comments"))
    try:
        source = _load_source(context, arguments)
        output_comments.parent.mkdir(parents=True, exist_ok=True)
        output_comments.write_text(
            json.dumps(build_comments_template(source.diff_text), indent=2) + "\n",
            encoding="utf-8",
        )
    except (DiffReportError, OSError, json.JSONDecodeError, ValueError) as error:
        return _error_result(error)
    return _json_result({"output_comments": str(output_comments)}, f"{output_comments}\n")


def _diff_report_compose_findings(context: ToolContext, arguments: JsonObject) -> ToolResult:
    output_comments = resolve_workspace_path(context.workspace, string_arg(arguments, "output_comments"))
    compose_report = _optional_workspace_path(context, arguments, "compose_report")
    output_path = _optional_workspace_path(context, arguments, "output")
    try:
        source = _load_source(context, arguments)
        findings_path = resolve_workspace_path(context.workspace, string_arg(arguments, "findings"))
        findings = json.loads(findings_path.read_text(encoding="utf-8"))
        composed, diagnostics = compose_comments_payload_with_diagnostics(source.diff_text, findings)
        output_comments.parent.mkdir(parents=True, exist_ok=True)
        output_comments.write_text(
            json.dumps(composed, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        if compose_report is not None:
            compose_report.parent.mkdir(parents=True, exist_ok=True)
            compose_report.write_text(
                json.dumps({"diagnostics": diagnostics}, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        if output_path is not None:
            generate_report(
                output_path=output_path,
                title=string_arg(arguments, "title", "PR Diff Review"),
                repo_path=_optional_workspace_path(context, arguments, "repo"),
                rev_range=string_arg(arguments, "rev_range", "HEAD^..HEAD"),
                diff_file=_optional_workspace_path(context, arguments, "diff_file"),
                comments_file=output_comments,
                context=int_arg(arguments, "context_lines", 80),
                display_label=optional_string_arg(arguments, "display_label"),
                refresh_targets=bool_arg(arguments, "refresh_targets", False),
                enable_feedback_runtime=not bool_arg(arguments, "disable_feedback_runtime", False),
            )
    except (DiffReportError, OSError, json.JSONDecodeError, ValueError) as error:
        return _error_result(error)
    payload: JsonObject = {
        "output_comments": str(output_comments),
        "diagnostics": diagnostics,
    }
    paths = [str(output_comments)]
    if compose_report is not None:
        payload["compose_report"] = str(compose_report)
        paths.append(str(compose_report))
    if output_path is not None:
        payload["output"] = str(output_path)
        paths.append(str(output_path))
    text = "\n".join(paths) + "\n"
    is_error = bool(diagnostics)
    if is_error:
        text += f"compose-findings: diagnostics={len(diagnostics)}\n"
    return _json_result(payload, text, is_error=is_error)


def _load_source(context: ToolContext, arguments: JsonObject):
    return load_diff_source(
        _optional_workspace_path(context, arguments, "repo"),
        string_arg(arguments, "rev_range", "HEAD^..HEAD"),
        _optional_workspace_path(context, arguments, "diff_file"),
        int_arg(arguments, "context_lines", 80),
        optional_string_arg(arguments, "display_label"),
    )


def _optional_workspace_path(context: ToolContext, arguments: JsonObject, name: str) -> Path | None:
    value = optional_string_arg(arguments, name)
    if value is None:
        return None
    return resolve_workspace_path(context.workspace, value)


def _json_result(payload: JsonObject, text: str, *, is_error: bool = False) -> ToolResult:
    return ToolResult(text=text, structured_content=payload, is_error=is_error)


def _error_result(error: Exception) -> ToolResult:
    payload = {"error": str(error)}
    return ToolResult(
        text=json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        structured_content=payload,
        is_error=True,
    )


def _diff_source_properties() -> JsonObject:
    return {
        "repo": {
            "type": "string",
            "description": "Workspace-relative git repository path used when reading rev_range.",
        },
        "rev_range": {
            "type": "string",
            "description": "Git revision range to render when diff_file is not provided.",
            "default": "HEAD^..HEAD",
        },
        "diff_file": {
            "type": "string",
            "description": "Workspace-relative unified git diff file path; overrides repo/rev_range input.",
        },
        "context_lines": {
            "type": "integer",
            "description": "Number of unchanged context lines around diff hunks.",
            "default": 80,
        },
        "display_label": {
            "type": "string",
            "description": "Optional human-readable source label shown in the report.",
        },
    }


def _render_input_schema() -> JsonObject:
    properties = _diff_source_properties()
    properties.update(
        {
            "comments": {
                "type": "string",
                "description": "Workspace-relative comments JSON path to overlay review findings.",
            },
            "output": {
                "type": "string",
                "description": "Workspace-relative HTML output path, usually under task report/diff/.",
            },
            "title": {
                "type": "string",
                "description": "HTML report title.",
                "default": "PR Diff Review",
            },
            "refresh_targets": {
                "type": "boolean",
                "description": "Refresh comment target metadata beside the rendered report.",
                "default": False,
            },
            "disable_feedback_runtime": {
                "type": "boolean",
                "description": "Disable browser feedback capabilities and local backend probing.",
                "default": False,
            },
        }
    )
    return {
        "type": "object",
        "properties": properties,
        "required": ["output"],
        "additionalProperties": False,
    }


def _render_json_input_schema() -> JsonObject:
    return {
        "type": "object",
        "properties": {
            "report_json": {
                "type": "string",
                "description": "Workspace-relative diff_report JSON dashboard/report payload.",
            },
            "output": {
                "type": "string",
                "description": "Workspace-relative HTML output path.",
            },
            "title": {
                "type": "string",
                "description": "Optional HTML report title override.",
            },
            "disable_feedback_runtime": {
                "type": "boolean",
                "description": "Disable browser feedback capabilities and local backend probing.",
                "default": False,
            },
        },
        "required": ["report_json", "output"],
        "additionalProperties": False,
    }


def _init_comments_input_schema() -> JsonObject:
    properties = _diff_source_properties()
    properties["output_comments"] = {
        "type": "string",
        "description": "Workspace-relative comments JSON output path, usually under task report/diff/.",
    }
    return {
        "type": "object",
        "properties": properties,
        "required": ["output_comments"],
        "additionalProperties": False,
    }


def _compose_findings_input_schema() -> JsonObject:
    properties = _diff_source_properties()
    properties.update(
        {
            "findings": {
                "type": "string",
                "description": "Workspace-relative draft findings JSON path to compose into comments.",
            },
            "output_comments": {
                "type": "string",
                "description": "Workspace-relative canonical comments JSON output path.",
            },
            "compose_report": {
                "type": "string",
                "description": "Workspace-relative diagnostics JSON output path for unmapped findings.",
            },
            "output": {
                "type": "string",
                "description": "Workspace-relative optional HTML output path to render after composing.",
            },
            "title": {
                "type": "string",
                "description": "HTML report title when output is requested.",
                "default": "PR Diff Review",
            },
            "refresh_targets": {
                "type": "boolean",
                "description": "Refresh comment target metadata beside the rendered report.",
                "default": False,
            },
            "disable_feedback_runtime": {
                "type": "boolean",
                "description": (
                    "Disable browser feedback capabilities and local backend probing when output "
                    "is requested."
                ),
                "default": False,
            },
        }
    )
    return {
        "type": "object",
        "properties": properties,
        "required": ["findings", "output_comments"],
        "additionalProperties": False,
    }


def _review_thread_input_schema() -> JsonObject:
    return {
        "type": "object",
        "properties": {
            "task": {
                "type": "string",
                "description": "Workspace-relative tasks/<task> directory from the review prompt.",
            },
            "thread_id": {
                "type": "string",
                "description": "Review Thread ID from the delivered feedback item.",
            },
        },
        "required": ["task", "thread_id"],
        "additionalProperties": False,
    }


def _review_reply_input_schema() -> JsonObject:
    schema = _review_thread_input_schema()
    schema["properties"].update({
        "body": {
            "type": "string",
            "description": "Concise explanation of how this feedback item was addressed.",
        },
        "reply_id": {
            "type": "string",
            "description": (
                "Assistant Reply ID from the delivered review prompt. Reuse it when "
                "retrying the same answer so delivery remains idempotent."
            ),
        },
    })
    schema["required"].append("body")
    return schema
