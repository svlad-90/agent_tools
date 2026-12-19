from __future__ import annotations

import agent_tools.agent_workspace.components.task_catalog.src.catalog as catalog_module
from agent_tools.agent_workspace.components.test_support.src.helpers import *


def test_discover_tasks_reports_legacy_migration(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    add_entry(
        task,
        severity="high",
        status="active",
        summary="Large active context",
        details="word " * (TASK_CONTEXT_BUDGET + 1),
    )

    tasks = discover_tasks(tmp_path)

    assert [entry.name for entry in tasks] == ["sample-task"]
    assert tasks[0].has_description
    assert tasks[0].has_context
    assert tasks[0].description_tokens == 0
    assert not tasks[0].context_over_budget
    assert tasks[0].context_consolidation_required


def test_discover_tasks_flags_legacy_slot_for_consolidation(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    (task / "TASK_CONTEXT.md").write_text("Old imported context.")
    set_slot(task, "goal", "Goal.")
    set_slot(task, "operational-memory", "Current.")

    tasks = discover_tasks(tmp_path)

    assert len(tasks) == 1
    assert not tasks[0].context_over_budget
    assert tasks[0].context_consolidation_required


def test_discover_tasks_can_skip_context_token_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    ensure_task_context_database(task)

    def fail_context_tokens(_task_path: Path) -> int:
        raise AssertionError("context token budget should be skipped")

    monkeypatch.setattr(catalog_module, "_task_context_tokens", fail_context_tokens)

    tasks = discover_tasks(tmp_path, include_context_tokens=False)

    assert len(tasks) == 1
    assert tasks[0].context_tokens == 0
    assert not tasks[0].context_over_budget


def test_discover_tasks_does_not_create_front_door_bell_for_existing_task(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    ensure_task_context_database(task)

    tasks = discover_tasks(tmp_path)

    front_door = task / "front_door_bell.py"
    assert len(tasks) == 1
    assert not front_door.exists()


def test_discover_tasks_sorts_names_case_insensitively(tmp_path: Path) -> None:
    for name in ("beta", "Alpha"):
        task = tmp_path / "tasks" / name
        task.mkdir(parents=True)
        ensure_task_context_database(task)

    tasks = discover_tasks(tmp_path)

    assert [entry.name for entry in tasks] == ["Alpha", "beta"]


def test_run_task_check_returns_text_report(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    for rel_path in ("dev", "Dockerfile", "scripts", "report/diff", "report/puml"):
        (task / rel_path).mkdir(parents=True, exist_ok=True)
    (task / "TASK_DESCRIPTION.md").write_text("# Description\n", encoding="utf-8")
    ensure_task_context_database(task)

    report = run_task_check(discover_tasks(tmp_path)[0], tmp_path)

    assert "Summary:" in report
    assert "PASS task-description" not in report


def test_discover_tasks_flags_active_slot_budget_exceeded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_tools.tools.task_context.memory import SLOT_BUDGETS

    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    set_slot(task, "goal", "Goal.")
    set_slot(task, "operational-memory", "Current.")
    set_slot(task, "findings", "A durable fact.")
    monkeypatch.setitem(SLOT_BUDGETS, "findings", 1)

    discovered = discover_tasks(tmp_path)[0]
    assert discovered.context_over_budget
    assert discovered.context_consolidation_required


def test_discover_tasks_flags_unavailable_memory_separately(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3
    from agent_tools.agent_workspace.components.task_catalog.src import catalog

    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    set_slot(task, "goal", "Goal.")
    set_slot(task, "operational-memory", "Current.")

    def unavailable(_task):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(catalog, "memory_status", unavailable)
    discovered = discover_tasks(tmp_path)[0]
    assert discovered.context_memory_unavailable
    assert not discovered.context_over_budget
    assert not discovered.context_consolidation_required
