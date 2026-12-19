from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sqlite3

from agent_tools.paf_workspace.task_check import check_task
from agent_tools.paf_workspace.task_check import render_text
from agent_tools.tools.task_actualize import actualize_task
from agent_tools.tools.task_context import DATABASE_FILENAME as TASK_CONTEXT_DATABASE_FILE
from agent_tools.tools.task_context.memory import SLOT_BUDGETS, memory_status


TASK_CONTEXT_BUDGET = sum(SLOT_BUDGETS.values())
TASKS_DIR_NAME = "tasks"


@dataclass(frozen=True)
class TaskSummary:
    name: str
    path: Path
    has_description: bool
    has_context: bool
    description_tokens: int
    context_tokens: int
    context_over_budget: bool
    context_consolidation_required: bool = False
    context_memory_unavailable: bool = False


def discover_tasks(workspace: Path, *, include_context_tokens: bool = True) -> list[TaskSummary]:
    workspace = workspace.resolve()
    tasks = []
    for path in sorted(
        _candidate_task_dirs(workspace),
        key=lambda candidate: candidate.name.casefold(),
    ):
        context_path = path / TASK_CONTEXT_DATABASE_FILE
        legacy_description_path = path / "TASK_DESCRIPTION.md"
        legacy_context_path = path / "TASK_CONTEXT.md"
        has_description = True
        has_context = context_path.is_file()
        has_legacy_context = legacy_description_path.is_file() or legacy_context_path.is_file()
        if not has_context and not has_legacy_context:
            continue
        _actualize_task_for_gui(path, workspace)
        description_tokens = 0
        usage = _task_context_tokens(path) if has_context and include_context_tokens else (0, False, False)
        context_tokens, over_budget, consolidation_required = usage or (0, False, False)
        tasks.append(
            TaskSummary(
                name=path.name,
                path=path,
                has_description=has_description,
                has_context=has_context,
                description_tokens=description_tokens,
                context_tokens=context_tokens,
                context_over_budget=over_budget,
                context_consolidation_required=consolidation_required,
                context_memory_unavailable=usage is None,
            )
        )
    return tasks


def read_task_file(task: TaskSummary, filename: str) -> str:
    path = task.path / filename
    if not path.is_file():
        return f"{filename} is missing.\n"
    return path.read_text(encoding="utf-8", errors="replace")


def run_task_check(task: TaskSummary, workspace: Path, *, issues_only: bool = False) -> str:
    checks = check_task(task.path, workspace=workspace.resolve())
    if issues_only:
        return render_text(task.path, checks, issues_only=True)
    return render_text(task.path, checks, errors_only=True)


def _actualize_task_for_gui(task_dir: Path, workspace: Path) -> None:
    try:
        actualize_task(task_dir, workspace=workspace)
    except OSError:
        return


def _candidate_task_dirs(workspace: Path) -> list[Path]:
    tasks_root = workspace / TASKS_DIR_NAME
    if not tasks_root.is_dir():
        return []
    return [
        path
        for path in tasks_root.iterdir()
        if path.is_dir() and not path.name.startswith(".")
    ]


def _task_context_tokens(task_path: Path) -> tuple[int, bool, bool] | None:
    try:
        status = memory_status(task_path)
    except (OSError, ValueError, sqlite3.DatabaseError):
        return None
    active = [value for category, value in status["slots"].items() if category != "legacy"]
    return (
        sum(value["used"] for value in active),
        any(value["used"] > value["budget"] for value in active),
        status["mode"] == "consolidation_required",
    )
