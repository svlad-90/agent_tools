from pathlib import Path

import pytest

from agent_tools.tools.task_context import edit_memory_slot, load_slots, set_slot
from agent_tools.tools.task_context.memory import (
    SLOT_BUDGETS, MemoryWriteRejected, finish_consolidation, memory_status,
)


def _initialized(task: Path) -> None:
    set_slot(task, "goal", "Goal")
    set_slot(task, "operational-memory", "Current")


def _append(task: Path, text: str):
    return edit_memory_slot(task, "working-memory", text, operation="append")


def _edit(task: Path, category: str, content: str, **kwargs):
    return edit_memory_slot(task, category, content, expected_memory_revision=memory_status(task)["revision"], **kwargs)


def test_normal_and_overflow_consolidation(tmp_path, monkeypatch):
    _initialized(tmp_path)
    monkeypatch.setitem(SLOT_BUDGETS, "working-memory", 20)
    _append(tmp_path, "New fact")
    with pytest.raises(MemoryWriteRejected):
        _edit(tmp_path, "findings", "Direct write", operation="append")
    with pytest.raises(MemoryWriteRejected) as error:
        _append(tmp_path, "More facts " * 20)
    assert error.value.payload["accepted"] is False
    state = memory_status(tmp_path)
    assert state["mode"] == "consolidation_required"
    assert load_slots(tmp_path, ["working-memory"])[0].content == "New fact"
    with pytest.raises(MemoryWriteRejected):
        _append(tmp_path, "Other")
    with pytest.raises(MemoryWriteRejected):
        _edit(tmp_path, "working-memory", "")
    with pytest.raises(ValueError, match="Update consolidated"):
        finish_consolidation(tmp_path, state["revision"])
    _edit(tmp_path, "findings", "New fact", operation="append")
    with pytest.raises(ValueError, match="state changed"):
        finish_consolidation(tmp_path, state["revision"])
    result = finish_consolidation(tmp_path, memory_status(tmp_path)["revision"])
    assert result["mode"] == "normal"
    assert result["slots"]["working-memory"]["used"] == 0
    assert load_slots(tmp_path, ["working-memory"])[0].content == ""
    _append(tmp_path, "Other")


def test_bootstrap_and_migration(tmp_path, monkeypatch):
    assert memory_status(tmp_path)["mode"] == "consolidation_required"
    _edit(tmp_path, "goal", "Goal", operation="append")
    _edit(tmp_path, "operational-memory", "Current", operation="append")
    finish_consolidation(tmp_path, memory_status(tmp_path)["revision"])
    from agent_tools.lib.database import connect_task_database

    with connect_task_database(tmp_path) as connection:
        connection.execute("INSERT INTO task_context_slots VALUES (?, ?, ?)",
                           ("findings", "old fact " * 100, "2025-01-01T00:00:00+00:00"))
    monkeypatch.setitem(SLOT_BUDGETS, "findings", 10)
    assert memory_status(tmp_path)["mode"] == "consolidation_required"
    _edit(tmp_path, "findings", "old fact " * 60)
    with pytest.raises(ValueError, match="Over budget"):
        finish_consolidation(tmp_path, memory_status(tmp_path)["revision"])
    _edit(tmp_path, "findings", "Fact")
    assert finish_consolidation(tmp_path, memory_status(tmp_path)["revision"])["mode"] == "normal"


def test_missing_document_keeps_working_memory(tmp_path):
    _initialized(tmp_path)
    _append(tmp_path, "Detailed findings")
    memory_status(tmp_path, begin=True)
    _edit(tmp_path, "findings", "[Details](context/investigation.md)")
    state = memory_status(tmp_path)
    with pytest.raises(ValueError, match="Missing or invalid"):
        finish_consolidation(tmp_path, state["revision"])
    assert load_slots(tmp_path, ["working-memory"])[0].content == "Detailed findings"
    (tmp_path / "context").mkdir()
    (tmp_path / "context/investigation.md").write_text("Detailed findings")
    assert finish_consolidation(tmp_path, state["revision"])["mode"] == "normal"


def test_exact_limit_is_persisted_before_return(tmp_path, monkeypatch):
    from agent_tools.lib.database import connect_task_database
    from agent_tools.tools.task_context.memory import memory_token_count

    _initialized(tmp_path)
    text = "Exact budget"
    monkeypatch.setitem(SLOT_BUDGETS, "working-memory", memory_token_count(text))
    _, state = _append(tmp_path, text)
    assert state["mode"] == "consolidation_required"
    with connect_task_database(tmp_path) as connection:
        assert connection.execute("SELECT reason FROM task_memory_consolidation").fetchone()[0]


def test_stale_edit_and_finish_cannot_affect_next_consolidation(tmp_path):
    _initialized(tmp_path)
    _append(tmp_path, "First fact")
    first = memory_status(tmp_path, begin=True)
    _, updated = _edit(tmp_path, "findings", "First fact", operation="append")
    with pytest.raises(MemoryWriteRejected):
        edit_memory_slot(tmp_path, "decisions", "Stale edit", operation="append", expected_memory_revision=first["revision"])
    finish_consolidation(tmp_path, updated["revision"])
    _append(tmp_path, "Second fact")
    second = memory_status(tmp_path, begin=True)
    with pytest.raises(MemoryWriteRejected):
        edit_memory_slot(tmp_path, "findings", "Stale cycle", operation="append", expected_memory_revision=updated["revision"])
    with pytest.raises(ValueError):
        finish_consolidation(tmp_path, updated["revision"])
    assert memory_status(tmp_path)["revision"] == second["revision"]


def test_registry_only_change_does_not_authorize_discard(tmp_path):
    _initialized(tmp_path)
    _append(tmp_path, "Important new state")
    memory_status(tmp_path, begin=True)
    set_slot(tmp_path, "repo-registry", "repositories: []")
    with pytest.raises(ValueError, match="Update consolidated"):
        finish_consolidation(tmp_path, memory_status(tmp_path)["revision"])
    assert load_slots(tmp_path, ["working-memory"])[0].content == "Important new state"


def test_raw_pages_reject_changed_revision(tmp_path):
    from agent_tools.tools.task_context.memory import slot_page

    _initialized(tmp_path)
    _append(tmp_path, "abcdef")
    initial = load_slots(tmp_path, ["working-memory"])[0]
    page = slot_page(initial, 0, 3)
    assert page["content"] == "abc" and page["next_start"] == 3
    assert slot_page(initial, 3, 3, page["revision"])["content"] == "def"
    _append(tmp_path, "new")
    changed = load_slots(tmp_path, ["working-memory"])[0]
    with pytest.raises(ValueError, match="revision changed"):
        slot_page(changed, 3, 3, page["revision"])

def test_memory_summary_uses_compact_aligned_table():
    from agent_tools.agent_workspace.components.markdown.api import render_markdown_chunks
    from agent_tools.tools.task_context.memory import memory_summary

    status = {
        "mode": "normal",
        "slots": {
            "working-memory": {"used": 40, "budget": 12800},
            "legacy": {"used": 0, "budget": 0},
        },
    }
    summary = memory_summary(status)
    assert summary == (
        "Memory mode: normal\n\n"
        "| Slot           | Used | Budget |\n"
        "| -------------- | ---: | -----: |\n"
        "| working-memory |   40 |  12800 |\n"
        "| legacy         |    0 |      0 |"
    )
    chunks = render_markdown_chunks(memory_summary(status, preformatted=True))
    assert [chunk.text.rstrip() for chunk in chunks if chunk.tag == "code"] == summary.splitlines()[2:]
