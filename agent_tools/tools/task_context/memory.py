"""Budgeted task memory and durable consolidation state."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
import re
import sqlite3
import uuid
from urllib.parse import unquote

from . import REQUIRED_SLOT_CATEGORIES, SLOT_CATEGORIES, TaskContextSlot, ensure_database, token_count, _budget_tokenizer_encoding
from agent_tools.lib.database import connect_task_database

WORKING_MEMORY = "working-memory"
SLOT_BUDGETS = {
    WORKING_MEMORY: 12800,
    "operational-memory": 2048,
    "goal": 768,
    "env": 1536,
    "decisions": 2048,
    "findings": 2560,
    "validation": 1536,
    "blocker-risk": 768,
    "user-preference": 512,
    "repo-registry": 1024,
    "legacy": 0,
}
MEMORY_INSTRUCTIONS = (
    "Task memory: append new durable facts to working-memory during normal work. "
    "During consolidation read all slots, reconcile contradictions, remove obsolete information, "
    "update operational-memory and thematic slots using the latest expected_memory_revision, "
    "then call task_context_finish_consolidation with the revision from your last successful edit or query. "
    "Working-memory is frozen until successful finish. Confirmed newer facts override older facts "
    "in working-memory, operational-memory, thematic slots, then linked context documents; "
    "label hypotheses and do not let unconfirmed hypotheses override validated facts. "
    "Keep durable details in task-relative context/*.md documents and retain summaries and links. "
    "After a rejected append, retry the unaccepted content after consolidation."
)


class MemoryWriteRejected(ValueError):
    def __init__(self, payload: dict[str, object]):
        self.payload = payload
        super().__init__(json.dumps(payload, ensure_ascii=False))


def _contents(connection: sqlite3.Connection) -> dict[str, str]:
    return dict(connection.execute("SELECT category, content FROM task_context_slots"))


def _revision(contents: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(contents, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _destinations(contents: dict[str, str]) -> dict[str, str]:
    return {key: value for key, value in contents.items() if key != WORKING_MEMORY}


def _consolidated_knowledge(contents: dict[str, str]) -> dict[str, str]:
    return {key: value for key, value in contents.items() if key not in {WORKING_MEMORY, "repo-registry", "legacy"}}


def _state(connection: sqlite3.Connection) -> tuple[str, str, str, str] | None:
    return connection.execute(
        "SELECT id, reason, source_revision, destination_revision FROM task_memory_consolidation WHERE singleton = 1"
    ).fetchone()


def _begin(connection: sqlite3.Connection, contents: dict[str, str], reason: str) -> None:
    connection.execute(
        "INSERT OR IGNORE INTO task_memory_consolidation "
        "(singleton, id, reason, source_revision, destination_revision) VALUES (1, ?, ?, ?, ?)",
        (uuid.uuid4().hex, reason, _revision({WORKING_MEMORY: contents.get(WORKING_MEMORY, "")}),
         _revision(_consolidated_knowledge(contents))),
    )


def memory_token_count(text: str) -> int:
    return token_count(text, fixed=True)


def _usage(contents: dict[str, str]) -> dict[str, dict[str, int]]:
    return {key: {"used": memory_token_count(contents.get(key, "")), "budget": budget}
            for key, budget in SLOT_BUDGETS.items()}


def _required_reason(contents: dict[str, str], usage: dict[str, dict[str, int]]) -> str | None:
    unknown = sorted(set(contents) - set(SLOT_BUDGETS))
    if unknown:
        return "Unknown memory categories require manual migration: " + ", ".join(unknown)
    oversized = [key for key, value in usage.items() if value["used"] > value["budget"]]
    if oversized:
        return "Over budget: " + ", ".join(oversized)
    if any(not contents.get(key, "").strip() for key in REQUIRED_SLOT_CATEGORIES):
        return "Initialize required goal and operational-memory slots"
    if usage[WORKING_MEMORY]["used"] >= SLOT_BUDGETS[WORKING_MEMORY]:
        return "Working memory budget reached"
    return None


def _refresh(connection: sqlite3.Connection, contents: dict[str, str]) -> dict[str, object]:
    usage = _usage(contents)
    reason = _required_reason(contents, usage)
    if reason:
        _begin(connection, contents, reason)
    state = _state(connection)
    return {
        "mode": "consolidation_required" if state else "normal",
        "reason": state[1] if state else None,
        "counter": "o200k_base" if _budget_tokenizer_encoding() is not None else "conservative_utf8_bytes",
        "revision": _revision({**contents, "consolidation-id": state[0] if state else ""}),
        "slots": usage,
    }


def memory_snapshot(task_dir: Path, *, begin: bool = False) -> tuple[list[TaskContextSlot], dict[str, object]]:
    ensure_database(task_dir)
    with connect_task_database(task_dir) as connection:
        connection.execute("BEGIN IMMEDIATE")
        contents = _contents(connection)
        if begin:
            _begin(connection, contents, "Early consolidation requested")
        status = _refresh(connection, contents)
        rows = connection.execute("SELECT category, content, updated_at FROM task_context_slots").fetchall()
        slots = {row[0]: TaskContextSlot(*row) for row in rows}
        order = {category: index for index, category in enumerate(SLOT_CATEGORIES)}
        return sorted(slots.values(), key=lambda slot: order.get(slot.category, len(order))), status


def memory_status(task_dir: Path, *, begin: bool = False) -> dict[str, object]:
    return memory_snapshot(task_dir, begin=begin)[1]


def transaction_memory_status(connection: sqlite3.Connection) -> dict[str, object]:
    return _refresh(connection, _contents(connection))


def check_agent_edit(connection: sqlite3.Connection, category: str, operation: str,
                     expected_memory_revision: str | None) -> None:
    contents = _contents(connection)
    status = _refresh(connection, contents)
    required = status["mode"] == "consolidation_required"
    if category == WORKING_MEMORY and operation != "append":
        raise MemoryWriteRejected({"status": "operation_forbidden", "accepted": False, "slot": category,
                                   "instruction": "Working-memory accepts append only during normal work."})
    if (required and category == WORKING_MEMORY) or (not required and category != WORKING_MEMORY):
        # Persist an automatically detected migration/bootstrap transition even on rejection.
        connection.commit()
        raise MemoryWriteRejected({"status": "consolidation_required" if required else "operation_forbidden",
                                   "accepted": False, "instruction": MEMORY_INSTRUCTIONS + " For early consolidation, call task_context_begin_consolidation."})
    if category != WORKING_MEMORY and expected_memory_revision != status["revision"]:
        connection.commit()
        raise MemoryWriteRejected({"status": "revision_conflict", "accepted": False,
                                   "instruction": "Query all current memory and pass expected_memory_revision before editing consolidated slots."})


def check_budget(connection: sqlite3.Connection, category: str, current: str, updated: str) -> None:
    used = memory_token_count(updated)
    budget = SLOT_BUDGETS[category]
    if used <= budget:
        return
    if category == WORKING_MEMORY:
        if not current:
            raise MemoryWriteRejected({"status": "slot_budget_exceeded", "accepted": False,
                                       "slot": category, "used": used, "budget": budget,
                                       "instruction": "Split this append into smaller meaningful updates."})
        contents = _contents(connection)
        _begin(connection, contents, "Working memory append exceeds budget")
        connection.commit()
        raise MemoryWriteRejected({"status": "consolidation_required", "accepted": False,
                                   "source": category, "used": memory_token_count(current), "budget": budget,
                                   "target": 0, "instruction": MEMORY_INSTRUCTIONS})
    # Migrated oversized slots can be reduced in several small operations.
    if used < memory_token_count(current):
        return
    target = budget // 2 if category == "operational-memory" else budget * 7 // 10
    raise MemoryWriteRejected({"status": "slot_budget_exceeded", "accepted": False, "slot": category, "used": used,
                               "budget": budget, "target": target,
                               "instruction": "Consolidate this slot; externalize durable details if necessary."})


def workspace_for_task(task_dir: Path) -> Path:
    parent = task_dir.resolve().parent
    return parent.parent if parent.name == "tasks" else parent


def context_document_issues(task_dir: Path, contents: dict[str, str]) -> tuple[list[str], list[str]]:
    """Check relative links to durable Markdown documents."""
    task_dir = task_dir.resolve()
    root = task_dir / "context"
    referenced: set[Path] = set()
    missing: list[str] = []
    if root.is_symlink():
        return ["context/ (symlink)"], []
    for content in contents.values():
        for angle, bare in re.findall(r"\]\(\s*(?:<([^>]+)>|([^\s)]+))", content):
            link = unquote((angle or bare).split("#", 1)[0])
            if not link.startswith("context/") or not link.endswith(".md"):
                continue
            target = task_dir / link
            resolved = target.resolve()
            if not resolved.is_relative_to(root) or not target.is_file():
                missing.append(link)
            else:
                referenced.add(resolved)
    orphaned = [str(path.relative_to(task_dir)) for path in root.rglob("*.md")
                if path.is_file() and path.resolve() not in referenced]
    return sorted(set(missing)), sorted(orphaned)


def finish_consolidation(task_dir: Path, expected_revision: str, *, discard_reason: str = "",
                         workspace: Path | None = None) -> dict[str, object]:
    task_dir = task_dir.resolve()
    ensure_database(task_dir)
    with connect_task_database(task_dir) as connection:
        connection.execute("BEGIN IMMEDIATE")
        contents = _contents(connection)
        status = _refresh(connection, contents)
        state = _state(connection)
        if state is None or status["revision"] != expected_revision:
            raise ValueError("Consolidation state changed; query current memory before finishing")
        if state[2] != _revision({WORKING_MEMORY: contents.get(WORKING_MEMORY, "")}):
            raise ValueError("Frozen working-memory changed during consolidation")
        destinations = _destinations(contents)
        reason = _required_reason(destinations, _usage(destinations))
        if reason:
            raise ValueError(reason)
        if contents.get(WORKING_MEMORY, "").strip() and state[3] == _revision(_consolidated_knowledge(contents)) and not discard_reason.strip():
            raise ValueError("Update consolidated slots or explain why working-memory can be discarded")
        from agent_tools.tools.repo_guard.repositories import validate_repo_registry_content

        validation = validate_repo_registry_content(destinations.get("repo-registry", ""), workspace=workspace or workspace_for_task(task_dir))
        if validation.errors:
            raise ValueError("Invalid repo-registry: " + "; ".join(validation.errors))
        missing, _ = context_document_issues(task_dir, destinations)
        if missing:
            raise ValueError("Missing or invalid context documents: " + ", ".join(missing))
        connection.execute(
            "INSERT INTO task_context_slots (category, content, updated_at) VALUES (?, '', ?) "
            "ON CONFLICT(category) DO UPDATE SET content = '', updated_at = excluded.updated_at",
            (WORKING_MEMORY, datetime.now().astimezone().isoformat(timespec="seconds")),
        )
        connection.execute("DELETE FROM task_memory_consolidation")
        return _refresh(connection, {**contents, WORKING_MEMORY: ""})


def memory_summary(status: dict[str, object], *, preformatted: bool = False) -> str:
    usage = status["slots"]
    assert isinstance(usage, dict)
    rows = [("Slot", "Used", "Budget")]
    rows.extend((category, str(value["used"]), str(value["budget"])) for category, value in usage.items())
    slot_width, used_width, budget_width = (max(map(len, column)) for column in zip(*rows))
    lines = [
        f"| {category:<{slot_width}} | {used:>{used_width}} | {budget:>{budget_width}} |"
        for category, used, budget in rows
    ]
    lines.insert(1, f"| {'-' * slot_width} | {'-' * (used_width - 1)}: | {'-' * (budget_width - 1)}: |")
    table = "\n".join(lines)
    if preformatted:
        table = f"```text\n{table}\n```"
    return f"Memory mode: {status['mode']}\n\n{table}"


def slot_page(slot: TaskContextSlot, start: int, max_chars: int, expected_revision: str | None = None) -> dict[str, object]:
    if max_chars < 1 or start < 0 or start > len(slot.content):
        raise ValueError("Invalid memory page bounds")
    if start and expected_revision is None:
        raise ValueError("Continuation requires expected_revision")
    if expected_revision is not None and expected_revision != slot.revision:
        raise ValueError("Slot revision changed; restart paged read")
    end = min(start + max_chars, len(slot.content))
    result = slot.to_json()
    result.update(content=slot.content[start:end], start=start, next_start=end if end < len(slot.content) else None)
    return result
