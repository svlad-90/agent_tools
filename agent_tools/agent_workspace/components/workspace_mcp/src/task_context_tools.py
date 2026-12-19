from __future__ import annotations

import json
from pathlib import Path

from agent_tools.tools.task_context import DEFAULT_COMPACT_LIMIT
from agent_tools.tools.task_context import SEVERITIES, SLOT_CATEGORIES, STATUSES
from agent_tools.tools.task_context import add_dictionary_terms, add_entry, compact_context, compile_dictionary
from agent_tools.tools.task_context import edit_entries, load_dictionary, migrate_legacy_journal
from agent_tools.tools.task_context import render_entries, render_slots, edit_memory_slot, normalize_slot_categories
from agent_tools.tools.task_context.memory import (
    MEMORY_INSTRUCTIONS, SLOT_BUDGETS, MemoryWriteRejected, finish_consolidation, memory_snapshot, memory_status, memory_token_count, slot_page,
)

from .registry import JsonObject, McpTool, ToolContext, ToolResult
from .registry import bool_arg, int_arg, optional_string_arg, resolve_workspace_path, string_arg, string_list_arg


def task_context_tools() -> list[McpTool]:
    return [
        McpTool(
            name="task_context_begin_consolidation",
            title="Begin Task Memory Consolidation",
            description="Freeze working-memory for early consolidation; required automatically on overflow.",
            input_schema={"type": "object", "properties": {"task": _task_property()},
                          "required": ["task"], "additionalProperties": False},
            handler=_begin_consolidation,
        ),
        McpTool(
            name="task_context_finish_consolidation",
            title="Finish Task Memory Consolidation",
            description="Finish after reviewing all memory, consolidating durable facts and validating budgets. Clears working-memory atomically.",
            input_schema={"type": "object", "properties": {
                "task": _task_property(), "expected_revision": {"type": "string", "description": "Latest memory revision from task_context_query."},
                "discard_reason": {"type": "string", "description": "Explain if all working-memory is obsolete or already reflected."},
            }, "required": ["task", "expected_revision"], "additionalProperties": False},
            handler=_finish_consolidation,
        ),
        McpTool(
            name="task_context_query",
            title="Task Context Query",
            description=(
                "Use instead of sqlite/Bash reads when task state is needed. "
                "Validates the task path, reads current TASK_CONTEXT.sqlite3 slots, "
                "omits legacy noise by default, and can render compact agent context. "
                "For range edits use format=json to read the raw content and revision, "
                "with include_offsets=true for line start offsets."
            ),
            input_schema=_query_input_schema(),
            handler=_task_context_query,
        ),
        McpTool(
            name="task_context_edit_slot",
            title="Task Context Edit Slot",
            description=(
                "Use instead of manual SQLite writes to update durable task state. "
                "Normally append only to working-memory. During consolidation, edit operational and thematic slots. Prefer replace_text "
                "to revise obsolete facts in place, or append to add new facts, without "
                "resending the entire slot. Use replace_ranges for multiple character range edits "
                "against a single revision. Append also creates a missing slot. "
                "Send only the changed fragments. Slots describe current state; avoid accumulating changelog notes."
            ),
            input_schema=_edit_slot_input_schema(),
            handler=_task_context_edit_slot,
        ),
        McpTool(
            name="task_context_add_entry",
            title="Task Context Add Entry",
            description=(
                "Use for append-only findings or validation notes instead of editing "
                "journal files by hand. Adds one structured entry with severity, "
                "status, labels, and artifacts."
            ),
            input_schema=_add_entry_input_schema(),
            handler=_task_context_add_entry,
        ),
        McpTool(
            name="task_context_edit_entries",
            title="Task Context Edit Entries",
            description=(
                "Use for controlled journal cleanup instead of ad-hoc JSON/SQLite edits. "
                "Filters entries, supports dry-run, and applies batch status/label/"
                "artifact/detail changes or deletion."
            ),
            input_schema=_edit_entries_input_schema(),
            handler=_task_context_edit_entries,
        ),
        McpTool(
            name="task_context_dictionary",
            title="Task Context Dictionary",
            description=(
                "Use instead of hand-encoding repeated terms. Reads or appends stable "
                "task dictionary aliases used by compact context rendering."
            ),
            input_schema=_dictionary_input_schema(),
            handler=_task_context_dictionary,
        ),
        McpTool(
            name="task_context_compile_dictionary",
            title="Task Context Compile Dictionary",
            description=(
                "Use to derive dictionary aliases from current task context without "
                "manual text analysis. Updates TASK_CONTEXT.sqlite3 dictionary data."
            ),
            input_schema=_compile_dictionary_input_schema(),
            handler=_task_context_compile_dictionary,
        ),
        McpTool(
            name="task_context_compact",
            title="Task Context Compact",
            description=(
                "Use instead of dumping task files into the model. Renders filtered, "
                "budgeted task context from TASK_CONTEXT.sqlite3 for handoff or "
                "agent prompts."
            ),
            input_schema=_compact_input_schema(),
            handler=_task_context_compact,
        ),
        McpTool(
            name="task_context_migrate_legacy",
            title="Task Context Migrate Legacy",
            description=(
                "Use only for migration from legacy task logs. Imports "
                "TASK_CONTEXT_LOG.jsonl entries into TASK_CONTEXT.sqlite3 with "
                "structured categories."
            ),
            input_schema=_migrate_legacy_input_schema(),
            handler=_task_context_migrate_legacy,
        ),
    ]


def _task_context_query(context: ToolContext, arguments: JsonObject) -> ToolResult:
    task_dir = _resolve_task_dir(context.workspace, string_arg(arguments, "task"))
    categories = normalize_slot_categories(string_list_arg(arguments, "categories"))
    include_legacy = bool_arg(arguments, "include_legacy", False)
    format_name = string_arg(arguments, "format", "text")
    include_offsets = bool_arg(arguments, "include_offsets", False)
    page_size = int_arg(arguments, "max_chars", 0)
    start = int_arg(arguments, "start", 0)
    if start < 0 or page_size < 0 or (start and not page_size):
        raise ValueError("Invalid memory page bounds")
    if page_size and (format_name != "json" or len(categories) != 1 or include_offsets):
        raise ValueError("Paged memory requires one category, format=json, and no include_offsets")
    if include_offsets and format_name != "json":
        raise ValueError("include_offsets requires format=json")

    slots, status = memory_snapshot(task_dir)
    expected_memory_revision = optional_string_arg(arguments, "expected_memory_revision")
    if start and expected_memory_revision is None:
        raise ValueError("Continuation requires expected_memory_revision")
    if expected_memory_revision is not None and expected_memory_revision != status["revision"]:
        raise ValueError("Memory snapshot changed; restart reading all slots")
    if categories:
        slots = [slot for slot in slots if slot.category in categories]
    if not include_legacy and status["mode"] != "consolidation_required":
        slots = [slot for slot in slots if slot.category != "legacy"]

    if format_name == "json":
        items = [slot.to_json(include_offsets=include_offsets) for slot in slots]
        if page_size and slots:
            items = [slot_page(slots[0], start, page_size, optional_string_arg(arguments, "expected_revision"))]
        payload = {"memory": status, "slots": items}
        return ToolResult(text=json.dumps(payload, ensure_ascii=False, indent=2) + "\n", structured_content=payload)
    return ToolResult(text=MEMORY_INSTRUCTIONS + "\n" + json.dumps(status, ensure_ascii=False) + "\n\n"
                      + render_slots(slots, format_name=format_name, task_dir=task_dir) + "\n")


def _task_context_edit_slot(context: ToolContext, arguments: JsonObject) -> ToolResult:
    operation = string_arg(arguments, "operation")
    if operation not in {"append", "replace_text", "replace_ranges"}:
        raise ValueError("Choose append, replace_text, or replace_ranges")
    task_dir = _resolve_task_dir(context.workspace, string_arg(arguments, "task"))
    if operation in {"append", "replace_text"} and "content" not in arguments:
        raise ValueError("Partial slot updates require content")
    try:
        slot, status = edit_memory_slot(
            task_dir,
            string_arg(arguments, "category"),
            string_arg(arguments, "content", ""),
            updated_at=optional_string_arg(arguments, "updated_at"),
            compile_dictionary=bool_arg(arguments, "compile_dictionary", False),
            operation=operation,
            old_text=optional_string_arg(arguments, "old_text"),
            edits=arguments.get("edits"),
            expected_revision=optional_string_arg(arguments, "expected_revision"),
            expected_memory_revision=optional_string_arg(arguments, "expected_memory_revision"),
            workspace=context.workspace,
        )
    except MemoryWriteRejected as exc:
        return _memory_result(exc.payload)
    payload = {"status": "ok", "slot": slot.category, "revision": slot.revision,
               "used": memory_token_count(slot.content), "budget": SLOT_BUDGETS[slot.category],
               "memory_revision": status["revision"], "accepted": True}
    if status["mode"] == "consolidation_required" and slot.category == "working-memory":
        payload.update(status="consolidation_required", accepted=True, instruction=MEMORY_INSTRUCTIONS)
    render = bool_arg(arguments, "render", False)
    format_name = string_arg(arguments, "format", "markdown" if render else "text")
    if format_name == "json" or render:
        metadata = slot.to_json()
        payload.update(slot=metadata, slots=[metadata], slot_category=slot.category)
        if format_name == "json":
            return _memory_result(payload)
        body = render_slots([slot], format_name=format_name, task_dir=task_dir)
        return ToolResult(text=json.dumps({"status": payload["status"], "memory_revision": payload["memory_revision"]},
                                          ensure_ascii=False) + "\n\n" + body, structured_content=payload)
    return _memory_result(payload)


def _memory_result(payload: dict[str, object]) -> ToolResult:
    return ToolResult(text=json.dumps(payload, ensure_ascii=False) + "\n", structured_content=payload,
                      is_error=payload.get("accepted") is False)


def _begin_consolidation(context: ToolContext, arguments: JsonObject) -> ToolResult:
    task_dir = _resolve_task_dir(context.workspace, string_arg(arguments, "task"))
    return _memory_result(memory_status(task_dir, begin=True))


def _finish_consolidation(context: ToolContext, arguments: JsonObject) -> ToolResult:
    task_dir = _resolve_task_dir(context.workspace, string_arg(arguments, "task"))
    return _memory_result(finish_consolidation(task_dir, string_arg(arguments, "expected_revision"),
                                               discard_reason=string_arg(arguments, "discard_reason", ""), workspace=context.workspace))


def _task_context_add_entry(context: ToolContext, arguments: JsonObject) -> ToolResult:
    task_dir = _resolve_task_dir(context.workspace, string_arg(arguments, "task"))
    entry = add_entry(
        task_dir,
        summary=string_arg(arguments, "summary"),
        severity=string_arg(arguments, "severity", "mid"),
        labels=string_list_arg(arguments, "labels"),
        status=string_arg(arguments, "status", "active"),
        details=string_arg(arguments, "details", ""),
        source=string_arg(arguments, "source", "agent"),
        artifacts=string_list_arg(arguments, "artifacts"),
        timestamp=optional_string_arg(arguments, "timestamp"),
    )
    text = json.dumps(entry.to_json(), ensure_ascii=False, sort_keys=True)
    return ToolResult(text=text + "\n", structured_content={"entry": entry.to_json()})


def _task_context_edit_entries(context: ToolContext, arguments: JsonObject) -> ToolResult:
    task_dir = _resolve_task_dir(context.workspace, string_arg(arguments, "task"))
    entries = edit_entries(
        task_dir,
        ids=_int_list_arg(arguments, "ids"),
        since=optional_string_arg(arguments, "since"),
        until=optional_string_arg(arguments, "until"),
        severity=optional_string_arg(arguments, "severity"),
        labels=string_list_arg(arguments, "labels"),
        statuses=string_list_arg(arguments, "statuses"),
        all_entries=bool_arg(arguments, "all", False),
        set_status=optional_string_arg(arguments, "set_status"),
        set_severity=optional_string_arg(arguments, "set_severity"),
        set_summary=optional_string_arg(arguments, "set_summary"),
        set_details=optional_string_arg(arguments, "set_details"),
        set_source=optional_string_arg(arguments, "set_source"),
        set_labels=_optional_string_list_arg(arguments, "set_labels"),
        add_labels=string_list_arg(arguments, "add_labels"),
        remove_labels=string_list_arg(arguments, "remove_labels"),
        clear_labels=bool_arg(arguments, "clear_labels", False),
        set_artifacts=_optional_string_list_arg(arguments, "set_artifacts"),
        add_artifacts=string_list_arg(arguments, "add_artifacts"),
        remove_artifacts=string_list_arg(arguments, "remove_artifacts"),
        clear_artifacts=bool_arg(arguments, "clear_artifacts", False),
        delete=bool_arg(arguments, "delete", False),
        dry_run=bool_arg(arguments, "dry_run", False),
    )
    action = _edit_action(arguments)
    if string_arg(arguments, "format", "text") == "json":
        payload = {"action": action, "count": len(entries), "entries": [entry.to_json() for entry in entries]}
        return ToolResult(
            text=json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            structured_content=payload,
        )
    rendered = render_entries(entries, format_name=string_arg(arguments, "format", "text"))
    return ToolResult(text=f"{rendered.rstrip()}\ntask-context: {action} {len(entries)} entries\n")


def _task_context_dictionary(context: ToolContext, arguments: JsonObject) -> ToolResult:
    task_dir = _resolve_task_dir(context.workspace, string_arg(arguments, "task"))
    terms = string_list_arg(arguments, "add")
    if terms:
        added = add_dictionary_terms(task_dir, terms)
        return ToolResult(text=f"task-context: added {added} dictionary aliases\n", structured_content={"added": added})
    dictionary = load_dictionary(task_dir)
    payload = {
        "dictionary": [
            {
                "id": item.id,
                "token": item.token,
                "value": item.value,
                "created_at": item.created_at,
                "status": item.status,
            }
            for item in dictionary
        ]
    }
    if string_arg(arguments, "format", "text") == "json":
        return ToolResult(text=json.dumps(payload["dictionary"], ensure_ascii=False, indent=2) + "\n", structured_content=payload)
    lines = [f"{item['token']}\t{item['status']}\t{item['value']}" for item in payload["dictionary"]]
    return ToolResult(text="\n".join(lines).rstrip() + "\n", structured_content=payload)


def _task_context_compile_dictionary(context: ToolContext, arguments: JsonObject) -> ToolResult:
    task_dir = _resolve_task_dir(context.workspace, string_arg(arguments, "task"))
    added = compile_dictionary(task_dir)
    return ToolResult(text=f"task-context: compiled dictionary, added {added} aliases\n", structured_content={"added": added})


def _task_context_compact(context: ToolContext, arguments: JsonObject) -> ToolResult:
    task_dir = _resolve_task_dir(context.workspace, string_arg(arguments, "task"))
    content = compact_context(
        task_dir,
        since=optional_string_arg(arguments, "since"),
        until=optional_string_arg(arguments, "until"),
        severity=string_arg(arguments, "severity", "mid..critical"),
        labels=string_list_arg(arguments, "labels"),
        statuses=string_list_arg(arguments, "statuses") or ("active",),
        limit=int_arg(arguments, "limit", DEFAULT_COMPACT_LIMIT),
        agent_context=bool_arg(arguments, "agent_context", False),
    )
    return ToolResult(text=content.rstrip() + "\n")


def _task_context_migrate_legacy(context: ToolContext, arguments: JsonObject) -> ToolResult:
    task_dir = _resolve_task_dir(context.workspace, string_arg(arguments, "task"))
    count = migrate_legacy_journal(task_dir)
    text = f"task-context: migrated {count} entries\n"
    return ToolResult(text=text, structured_content={"migrated": count})


def _edit_action(arguments: JsonObject) -> str:
    if bool_arg(arguments, "delete", False):
        return "would delete" if bool_arg(arguments, "dry_run", False) else "deleted"
    return "would edit" if bool_arg(arguments, "dry_run", False) else "edited"


def _int_list_arg(arguments: JsonObject, name: str) -> list[int]:
    value = arguments.get(name, [])
    if not isinstance(value, list) or not all(isinstance(item, int) for item in value):
        raise ValueError(f"{name} must be a list of integers")
    return value


def _optional_string_list_arg(arguments: JsonObject, name: str) -> list[str] | None:
    if name not in arguments:
        return None
    return string_list_arg(arguments, name)


def _resolve_task_dir(workspace: Path, value: str) -> Path:
    resolved = resolve_workspace_path(workspace, value)
    try:
        resolved.relative_to((workspace / "tasks").resolve())
    except ValueError as error:
        raise ValueError(f"task must be under workspace tasks/: {value}") from error
    return resolved


def _task_property() -> JsonObject:
    return {
        "type": "string",
        "description": "Workspace-relative or absolute task directory under workspace tasks/.",
    }


def _format_property(*values: str, default: str, description: str = "Output format.") -> JsonObject:
    return {"type": "string", "enum": list(values), "default": default, "description": description}


def _string_array_property(default: list[str] | None = None, description: str = "String list.") -> JsonObject:
    return {"type": "array", "items": {"type": "string"}, "default": default or [], "description": description}


def _slot_category_property() -> JsonObject:
    return {"type": "string", "enum": list(SLOT_CATEGORIES), "description": "Task context singleton slot category."}


def _slot_categories_property() -> JsonObject:
    return {
        "type": "array",
        "items": {"type": "string", "enum": list(SLOT_CATEGORIES)},
        "default": [],
        "description": "Optional slot category filter. Empty returns all current non-legacy slots by default.",
    }


def _severity_property(default: str | None = None) -> JsonObject:
    result: JsonObject = {"type": "string", "enum": list(SEVERITIES), "description": "Journal severity filter or value."}
    if default is not None:
        result["default"] = default
    return result


def _status_property(default: str | None = None) -> JsonObject:
    result: JsonObject = {"type": "string", "enum": list(STATUSES), "description": "Journal status filter or value."}
    if default is not None:
        result["default"] = default
    return result


def _query_input_schema() -> JsonObject:
    return {
        "type": "object",
        "properties": {
            "task": _task_property(),
            "categories": _slot_categories_property(),
            "format": _format_property(
                "text",
                "markdown",
                "agent",
                "json",
                default="text",
                description="Use agent for compact model context or json for structured consumers.",
            ),
            "include_legacy": {"type": "boolean", "description": "Include migrated legacy slot content. Default omits legacy noise.", "default": False},
            "max_chars": {"type": "integer", "minimum": 1, "description": "Page size in raw characters for a single JSON slot."},
            "start": {"type": "integer", "minimum": 0, "description": "Page start from the previous next_start value."},
            "expected_revision": {"type": "string", "description": "Prior page revision; rejects changes during paged reading."},
            "expected_memory_revision": {"type": "string", "description": "Memory revision from the first category or page; rejects a mixed snapshot."},
            "include_offsets": {
                "type": "boolean",
                "description": "With format=json, include zero-based raw Unicode character offsets of line starts.",
                "default": False,
            },
        },
        "required": ["task"],
        "additionalProperties": False,
    }


def _edit_slot_input_schema() -> JsonObject:
    return {
        "type": "object",
        "properties": {
            "task": _task_property(),
            "category": _slot_category_property(),
            "content": {
                "type": "string",
                "description": "Only the new paragraph for append or the new fragment for replace_text (empty deletes old_text).",
                "default": "",
            },
            "operation": {
                "type": "string",
                "enum": ["append", "replace_text", "replace_ranges"],
                "description": "Choose append for a new fact or initial slot content, replace_text for a targeted edit, or replace_ranges for a batch.",
            },
            "old_text": {
                "type": "string",
                "description": "Required for replace_text: exact text that occurs once in the current slot.",
            },
            "expected_revision": {
                "type": "string",
                "description": "Required for replace_ranges: revision from the raw JSON query of this slot.",
            },
            "expected_memory_revision": {"type": "string", "description": "Required for consolidated slot edits; latest memory revision from query or previous successful edit."},
            "edits": {
                "type": "array",
                "minItems": 1,
                "description": "For replace_ranges, all offsets refer to the same original raw content. Use zero-based Unicode character positions; start inclusive, end exclusive. Equal offsets insert and empty content deletes.",
                "items": {
                    "type": "object",
                    "properties": {
                        "start": {"type": "integer", "minimum": 0},
                        "end": {"type": "integer", "minimum": 0},
                        "content": {"type": "string"},
                    },
                    "required": ["start", "end", "content"],
                    "additionalProperties": False,
                },
            },
            "updated_at": {"type": "string", "description": "Optional ISO timestamp override. Omit to use current time."},
            "format": _format_property(
                "text",
                "markdown",
                "agent",
                "json",
                default="text",
                description="Response format. Defaults to a compact confirmation.",
            ),
            "render": {
                "type": "boolean",
                "description": "Render the updated slot content instead of returning a compact confirmation.",
                "default": False,
            },
            "compile_dictionary": {
                "type": "boolean",
                "description": "Recompile task dictionary aliases before returning. Default keeps slot updates fast.",
                "default": False,
            },
        },
        "required": ["task", "category", "operation"],
        "additionalProperties": False,
    }


def _add_entry_input_schema() -> JsonObject:
    return {
        "type": "object",
        "properties": {
            "task": _task_property(),
            "summary": {"type": "string", "description": "Short factual journal entry summary."},
            "severity": _severity_property("mid"),
            "labels": _string_array_property(description="Optional searchable labels."),
            "status": _status_property("active"),
            "details": {"type": "string", "description": "Additional factual details, commands, paths, or evidence.", "default": ""},
            "source": {"type": "string", "description": "Origin of the entry, usually agent or user.", "default": "agent"},
            "artifacts": _string_array_property(description="Workspace-relative artifact paths associated with the entry."),
            "timestamp": {"type": "string", "description": "Optional ISO timestamp override. Omit to use current time."},
        },
        "required": ["task", "summary"],
        "additionalProperties": False,
    }


def _edit_entries_input_schema() -> JsonObject:
    return {
        "type": "object",
        "properties": {
            "task": _task_property(),
            "ids": {"type": "array", "items": {"type": "integer"}, "description": "Specific journal entry ids to edit.", "default": []},
            "since": {"type": "string", "description": "Only edit entries at or after this ISO/date timestamp."},
            "until": {"type": "string", "description": "Only edit entries at or before this ISO/date timestamp."},
            "severity": {"type": "string", "description": "Only edit entries matching this severity."},
            "labels": _string_array_property(description="Only edit entries containing these labels."),
            "statuses": {"type": "array", "items": {"type": "string", "enum": list(STATUSES)}, "description": "Only edit entries with these statuses.", "default": []},
            "all": {"type": "boolean", "description": "Edit all entries matching filters. Use carefully.", "default": False},
            "set_status": _status_property(),
            "set_severity": _severity_property(),
            "set_summary": {"type": "string", "description": "Replace summary for matching entries."},
            "set_details": {"type": "string", "description": "Replace details for matching entries."},
            "set_source": {"type": "string", "description": "Replace source for matching entries."},
            "set_labels": _string_array_property(description="Replace labels for matching entries."),
            "add_labels": _string_array_property(description="Add these labels to matching entries."),
            "remove_labels": _string_array_property(description="Remove these labels from matching entries."),
            "clear_labels": {"type": "boolean", "description": "Remove all labels from matching entries.", "default": False},
            "set_artifacts": _string_array_property(description="Replace artifact paths for matching entries."),
            "add_artifacts": _string_array_property(description="Add artifact paths to matching entries."),
            "remove_artifacts": _string_array_property(description="Remove artifact paths from matching entries."),
            "clear_artifacts": {"type": "boolean", "description": "Remove all artifact paths from matching entries.", "default": False},
            "delete": {"type": "boolean", "description": "Delete matching entries instead of editing them.", "default": False},
            "dry_run": {"type": "boolean", "description": "Preview affected entries without writing changes.", "default": False},
            "format": _format_property("text", "markdown", "json", default="text", description="Response format for matched/edited entries."),
        },
        "required": ["task"],
        "additionalProperties": False,
    }


def _dictionary_input_schema() -> JsonObject:
    return {
        "type": "object",
        "properties": {
            "task": _task_property(),
            "format": _format_property("text", "json", default="text", description="Response format for dictionary aliases."),
            "add": _string_array_property(description="Stable terms to add to the task dictionary."),
        },
        "required": ["task"],
        "additionalProperties": False,
    }


def _compile_dictionary_input_schema() -> JsonObject:
    return {
        "type": "object",
        "properties": {"task": _task_property()},
        "required": ["task"],
        "additionalProperties": False,
    }


def _compact_input_schema() -> JsonObject:
    return {
        "type": "object",
        "properties": {
            "task": _task_property(),
            "since": {"type": "string", "description": "Only include entries at or after this ISO/date timestamp."},
            "until": {"type": "string", "description": "Only include entries at or before this ISO/date timestamp."},
            "severity": {"type": "string", "description": "Severity filter expression, for example mid..critical.", "default": "mid..critical"},
            "labels": _string_array_property(description="Only include entries containing these labels."),
            "statuses": {"type": "array", "items": {"type": "string", "enum": list(STATUSES)}, "description": "Only include entries with these statuses.", "default": ["active"]},
            "limit": {"type": "integer", "minimum": 1, "description": "Approximate output token budget for compact context.", "default": DEFAULT_COMPACT_LIMIT},
            "agent_context": {"type": "boolean", "description": "Render in the compact format intended for agent prompt injection.", "default": False},
        },
        "required": ["task"],
        "additionalProperties": False,
    }


def _migrate_legacy_input_schema() -> JsonObject:
    return {
        "type": "object",
        "properties": {"task": _task_property()},
        "required": ["task"],
        "additionalProperties": False,
    }
