from __future__ import annotations

import re
import subprocess
import sys
import textwrap
import time
from unittest import mock

import pytest

from agent_tools.agent_workspace.components.gtk_desktop.src.gtk_ui import _harness_debug_event_row
from agent_tools.agent_workspace.components.gtk_desktop.src.gtk_ui import _harness_debug_event_details_text
from agent_tools.agent_workspace.components.gtk_desktop.src.gtk_ui import _harness_debug_events_text
from agent_tools.agent_workspace.components.gtk_desktop.src.gtk_ui import _ai_debug_restore_event_id
from agent_tools.agent_workspace.components.gtk_desktop.src.gtk_ui import _review_feedback_terminal_input
from agent_tools.agent_workspace.components.agent_runtime.api import AgentMessageDelivery
from agent_tools.agent_workspace.components.agent_runtime.api import CodexApprovalRequest
from agent_tools.agent_workspace.components.settings.api import AgentModelChoices
from agent_tools.agent_workspace.components.gtk_desktop.src.gtk_ui import Vte
from agent_tools.agent_workspace.components.gtk_desktop.src.gtk_ui import _apply_mcp_trusted_check_toggle
from agent_tools.agent_workspace.components.gtk_desktop.src.codex_terminal_mouse import CodexTerminalMouseStateMachine
from agent_tools.agent_workspace.components.harness_adapter.api import AgentType
from agent_tools.agent_workspace.components.harness_adapter.api import HarnessDebugEvent
from agent_tools.agent_workspace.components.harness_adapter.api import HarnessStatusEvent
from agent_tools.agent_workspace.components.harness_adapter.api import WorkspaceIpcEvent
from agent_tools.agent_workspace.components.diff_report_feedback.api import ReviewFeedbackItem
from agent_tools.agent_workspace.components.diff_report_feedback.api import ReviewFeedbackSubmission
from agent_tools.agent_workspace.components.task_sessions.api import load_task_agent_run_session_id
from agent_tools.agent_workspace.components.test_support.src.helpers import *


def _drain_gtk_events() -> None:
    while Gtk.events_pending():
        Gtk.main_iteration_do(False)


def test_gtk_keeps_background_agent_terminal_pages_attached() -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.ai_agent_terminal_box = Gtk.Stack()
    gui.ai_agent_placeholder = Gtk.Label(label="")
    gui.ai_agent_terminal_box.add_named(gui.ai_agent_placeholder, "placeholder")
    first = Gtk.Box()
    second = Gtk.Box()
    task_path = Path("/tmp/task")
    first_session = TerminalSession(1, task_path, "codex", object(), first)  # type: ignore[arg-type]
    second_session = TerminalSession(2, task_path, "claude", object(), second)  # type: ignore[arg-type]
    gui.terminal_sessions = {1: first_session, 2: second_session}

    gui._set_ai_agent_terminal_page(first)
    gui._set_ai_agent_terminal_page(second)

    assert first.get_parent() is gui.ai_agent_terminal_box
    assert second.get_parent() is gui.ai_agent_terminal_box
    assert gui.ai_agent_terminal_box.get_visible_child() is second

    gui._clear_ai_agent_terminal_page()

    assert first.get_parent() is gui.ai_agent_terminal_box
    assert second.get_parent() is gui.ai_agent_terminal_box
    assert gui.ai_agent_terminal_box.get_visible_child() is gui.ai_agent_placeholder


def test_gtk_detaches_exited_agent_page_only_after_it_is_hidden() -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.ai_agent_terminal_box = Gtk.Stack()
    gui.ai_agent_placeholder = Gtk.Label(label="")
    gui.ai_agent_terminal_box.add_named(gui.ai_agent_placeholder, "placeholder")
    exited_page = Gtk.Box()
    running_page = Gtk.Box()
    task_path = Path("/tmp/task")
    exited = TerminalSession(1, task_path, "codex", object(), exited_page)  # type: ignore[arg-type]
    exited.exited = True
    running = TerminalSession(2, task_path, "claude", object(), running_page)  # type: ignore[arg-type]
    gui.terminal_sessions = {1: exited, 2: running}

    gui._set_ai_agent_terminal_page(exited_page)

    assert exited_page.get_parent() is gui.ai_agent_terminal_box

    gui._set_ai_agent_terminal_page(running_page)

    assert exited_page.get_parent() is None
    assert running_page.get_parent() is gui.ai_agent_terminal_box
    assert gui.ai_agent_terminal_box.get_visible_child() is running_page


def test_gtk_detaching_visible_agent_page_selects_placeholder() -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.ai_agent_terminal_box = Gtk.Stack()
    gui.ai_agent_placeholder = Gtk.Label(label="")
    gui.ai_agent_terminal_box.add_named(gui.ai_agent_placeholder, "placeholder")
    page = Gtk.Box()
    session = TerminalSession(1, Path("/tmp/task"), "codex", object(), page)  # type: ignore[arg-type]
    gui.terminal_sessions = {1: session}
    gui._set_ai_agent_terminal_page(page)

    gui._detach_agent_terminal_page(session)

    assert page.get_parent() is None
    assert gui.ai_agent_terminal_box.get_visible_child() is gui.ai_agent_placeholder


def test_gtk_review_feedback_terminal_input_uses_safe_bracketed_paste() -> None:
    value = _review_feedback_terminal_input("first\r\nsecond\x1b[201~\x00")

    assert value.startswith("\x1b\x1b[200~")
    assert value.endswith("\x1b[201~\r")
    assert "first\n\nsecond�[201~�" in value
    assert value.count("\x1b") == 3


def test_gtk_delivers_diff_review_feedback_to_newest_task_agent(
    tmp_path: Path,
) -> None:
    task_path = tmp_path / "tasks" / "sample"
    other_task_path = tmp_path / "tasks" / "other"

    older_terminal = object()
    newest_terminal = object()
    older = TerminalSession(1, task_path, "claude", older_terminal, object())  # type: ignore[arg-type]
    older.started_at = 10
    newest = TerminalSession(2, task_path, "codex", newest_terminal, object())  # type: ignore[arg-type]
    newest.started_at = 20
    newest.agent_session_id = "codex-real-session-id"
    newest.agent_transport_url = "unix:///tmp/previous-agent-workspace.sock"
    shell = TerminalSession(3, task_path, "shell", object(), object())  # type: ignore[arg-type]
    other = TerminalSession(4, other_task_path, "codex", object(), object())  # type: ignore[arg-type]
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.language = "ru"
    gui.terminal_sessions = {item.session_id: item for item in (older, newest, shell, other)}

    class FakeTransport:
        remote_url = "unix:///tmp/agent-workspace.sock"

        def deliver(self, thread_id: str, message: str) -> AgentMessageDelivery:
            assert thread_id == "codex-real-session-id"
            assert message == "Review feedback prompt\n\nReply to the user in Russian."
            return AgentMessageDelivery(True, destination=f"codex:{thread_id}")

    gui.codex_message_transport = FakeTransport()  # type: ignore[assignment]
    gui._latest_harness_debug_event_by_task = lambda: (_ for _ in ()).throw(  # type: ignore[method-assign]
        AssertionError("remote Codex delivery must not depend on an idle hook")
    )
    item = ReviewFeedbackItem("src/app.py", 7, "new", "Handle this case.")
    submission = ReviewFeedbackSubmission(
        "00000000-0000-4000-8000-000000000001",
        "2026-11-29T00:00:00+00:00",
        "tasks/sample",
        task_path,
        "report/diff/review.html",
        task_path / "report" / "diff" / "review.html",
        (item,),
        "Review feedback prompt",
    )

    target = gui._deliver_diff_review_feedback_on_main_thread(submission)
    assert target is newest
    delivery = gui._deliver_diff_review_feedback_to_session(newest, submission)

    assert delivery.status == "delivered"
    assert delivery.destination == "codex:codex-real-session-id"


def test_gtk_uses_claude_harness_session_id_for_review_progress(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    task_path = tmp_path / "tasks" / "sample"
    terminal = object()
    session = TerminalSession(1, task_path, "claude", terminal, object())  # type: ignore[arg-type]
    session.agent_session_id = "claude-real-session-id"
    fed: list[tuple[object, str]] = []
    monkeypatch.setattr(gtk_ui_module, "_feed_terminal", lambda target, text: fed.append((target, text)))
    item = ReviewFeedbackItem("src/app.py", 7, "new", "Handle this case.")
    submission = ReviewFeedbackSubmission(
        "00000000-0000-4000-8000-000000000001",
        "2026-11-29T00:00:00+00:00",
        "tasks/sample",
        task_path,
        "report/diff/review.html",
        task_path / "report" / "diff" / "review.html",
        (item,),
        "Review feedback prompt",
    )
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.language = "uk"

    delivery = gui._deliver_diff_review_feedback_to_session(session, submission)

    assert delivery.status == "delivered"
    assert delivery.destination == "claude:claude-real-session-id"
    assert fed == [(
        terminal,
        _review_feedback_terminal_input(f"{submission.prompt}\n\nReply to the user in Ukrainian."),
    )]


def test_gtk_selects_remote_codex_without_idle_hook(tmp_path: Path) -> None:
    task_path = tmp_path / "tasks" / "sample"
    session = TerminalSession(1, task_path, "codex", object(), object())  # type: ignore[arg-type]
    session.started_at = 2_000_000_000
    session.agent_session_id = "codex-real-session-id"
    session.agent_transport_url = "unix:///tmp/previous-agent-workspace.sock"
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {1: session}
    gui.codex_message_transport = type(
        "FakeTransport",
        (),
        {"remote_url": "unix:///tmp/agent-workspace.sock"},
    )()
    gui._latest_harness_debug_event_by_task = lambda: (_ for _ in ()).throw(  # type: ignore[method-assign]
        AssertionError("remote Codex readiness must not depend on an idle hook")
    )
    item = ReviewFeedbackItem("src/app.py", 7, "new", "Handle this case.")
    submission = ReviewFeedbackSubmission(
        "00000000-0000-4000-8000-000000000003",
        "2026-11-29T00:00:00+00:00",
        "tasks/sample",
        task_path,
        "report/diff/review.html",
        task_path / "report" / "diff" / "review.html",
        (item,),
        "Review feedback prompt",
    )

    target = gui._deliver_diff_review_feedback_on_main_thread(submission)

    assert target is session


def test_gtk_keeps_idle_hook_gate_for_terminal_agent(tmp_path: Path) -> None:
    task_path = tmp_path / "tasks" / "sample"
    session = TerminalSession(1, task_path, "claude", object(), object())  # type: ignore[arg-type]
    session.child_pid = 123
    session.run_id = "run-1"
    session.started_at = 2_000_000_000
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {1: session}
    gui._latest_harness_debug_event_by_task = lambda: {}  # type: ignore[method-assign]
    item = ReviewFeedbackItem("src/app.py", 7, "new", "Handle this case.")
    submission = ReviewFeedbackSubmission(
        "00000000-0000-4000-8000-000000000004",
        "2026-11-29T00:00:00+00:00",
        "tasks/sample",
        task_path,
        "report/diff/review.html",
        task_path / "report" / "diff" / "review.html",
        (item,),
        "Review feedback prompt",
    )

    delivery = gui._deliver_diff_review_feedback_on_main_thread(submission)

    assert delivery.status == "queued"
    assert delivery.error == "AI agent for tasks/sample is not at a safe idle prompt"


def test_gtk_queues_diff_review_feedback_without_running_task_agent(tmp_path: Path) -> None:
    task_path = tmp_path / "tasks" / "sample"
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {}
    item = ReviewFeedbackItem("src/app.py", 7, "new", "Handle this case.")
    submission = ReviewFeedbackSubmission(
        "00000000-0000-4000-8000-000000000002",
        "2026-11-29T00:00:00+00:00",
        "tasks/sample",
        task_path,
        "report/diff/review.html",
        task_path / "report" / "diff" / "review.html",
        (item,),
        "Review feedback prompt",
    )

    delivery = gui._deliver_diff_review_feedback_on_main_thread(submission)

    assert delivery.status == "queued"
    assert delivery.error == "No running AI agent for tasks/sample"


def test_gtk_feedback_server_receives_live_agent_delivery_sink(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.workspace = tmp_path
    gui.diff_report_feedback_enabled = True
    gui.diff_report_feedback_server = None
    gui._show_error = lambda _message: None  # type: ignore[method-assign]
    gui.codex_message_transport = mock.Mock()
    gui.codex_message_transport.pending_approvals.return_value = ()
    handle = object()
    captured: dict[str, object] = {}

    def start_server(workspace: Path, **kwargs: object) -> object:
        captured["workspace"] = workspace
        captured.update(kwargs)
        return handle

    monkeypatch.setattr(
        "agent_tools.agent_workspace.components.gtk_desktop.src.gtk_ui."
        "start_diff_report_feedback_server",
        start_server,
    )

    gui._apply_diff_report_feedback_server_state()

    sink = captured["review_feedback_sink"]
    approval_sink = captured["approval_decision_sink"]
    assert captured["workspace"] == tmp_path
    assert getattr(sink, "__self__", None) is gui
    assert getattr(approval_sink, "__self__", None) is gui
    assert gui.diff_report_feedback_server is handle


def test_gtk_routes_codex_approval_only_to_owning_task(tmp_path: Path) -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    published: list[tuple[Path, str, dict[str, object]]] = []

    class Server:
        def publish_approval(
            self,
            task_path: Path,
            event: str,
            approval: dict[str, object],
        ) -> bool:
            published.append((task_path, event, approval))
            return True

    gui.diff_report_feedback_server = Server()
    gui.terminal_sessions = {
        1: mock.Mock(kind="codex", agent_session_id="thread-1", task_path=tmp_path / "tasks/a"),
        2: mock.Mock(kind="codex", agent_session_id="thread-2", task_path=tmp_path / "tasks/b"),
    }
    approval = CodexApprovalRequest(
        token="approval-1",
        method="item/commandExecution/requestApproval",
        thread_id="thread-1",
        turn_id="turn-1",
        item_id="item-1",
        params={"command": "git status"},
        requested_at=1.0,
    )

    assert gui._publish_codex_approval_event("requested", approval) is False

    assert published == [
        (tmp_path / "tasks/a", "requested", approval.as_dict()),
    ]


def test_gtk_forwards_transient_harness_progress_to_diff_reports() -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    published: list[dict[str, object]] = []

    class Server:
        def publish_agent_progress(self, payload: dict[str, object]) -> bool:
            published.append(payload)
            return True

    gui.diff_report_feedback_server = Server()
    payload: dict[str, object] = {
        "task_dir": "/workspace/tasks/sample",
        "session_id": "thread-1",
        "status_event": "tool_started",
    }

    gui._on_workspace_ipc_event(WorkspaceIpcEvent("unrelated", payload))
    gui._on_workspace_ipc_event(WorkspaceIpcEvent("harness_status", payload))

    assert published == [payload]


class FakeCheckButton:
    def __init__(self, active: bool = False) -> None:
        self.active = active

    def get_active(self) -> bool:
        return self.active

    def set_active(self, active: bool) -> None:
        self.active = active


def test_gtk_artifact_sort_column_click_toggles_indicator() -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.artifact_sort_column = "name"
    gui.artifact_sort_descending = False
    gui.artifact_name_column = FakeGtkTreeColumn()
    gui.artifact_updated_column = FakeGtkTreeColumn()
    gui.selected_task = None
    gui._artifacts_tab_active = lambda: False

    gui._update_artifact_sort_indicators()

    assert gui.artifact_name_column.sort_indicator is True
    assert gui.artifact_name_column.sort_order == Gtk.SortType.ASCENDING
    assert gui.artifact_updated_column.sort_indicator is False

    gui._set_artifact_sort("updated")

    assert gui.artifact_name_column.sort_indicator is False
    assert gui.artifact_updated_column.sort_indicator is True
    assert gui.artifact_updated_column.sort_order == Gtk.SortType.DESCENDING

    gui._set_artifact_sort("updated")

    assert gui.artifact_updated_column.sort_order == Gtk.SortType.ASCENDING


def test_gtk_artifact_manual_refresh_loads_selected_task(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = TaskSummary("sample-task", task, True, True, 1, 1, False)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.selected_task = summary
    calls: list[TaskSummary] = []
    gui._load_task_artifacts = lambda task: calls.append(task)  # type: ignore[method-assign]

    gui._refresh_selected_task_artifacts()

    assert calls == [summary]


def test_gtk_artifact_group_double_click_opens_group_folder(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = TaskSummary("sample-task", task, True, True, 1, 1, False)
    calls: list[Path] = []
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.selected_task = summary

    class Store:
        def get_iter(self, _tree_path: object) -> int:
            return 0

        def __getitem__(self, _row_iter: int) -> list[object]:
            return ["Logs", "", "logs", True, ""]

    gui.artifact_store = Store()
    monkeypatch.setattr(gtk_ui_module, "open_path", lambda path: calls.append(path))

    gui._on_artifact_row_activated(object(), object(), object())  # type: ignore[arg-type]

    assert calls == [task / "report" / "logs"]


class FakeArtifactTreeView:
    def __init__(self) -> None:
        self.expanded_paths: set[str] = set()
        self.expand_all_calls = 0
        self.expand_row_calls: list[str] = []
        self.collapse_row_calls: list[str] = []
        self.cursor_path: str | None = None
        self.selected_paths: list[str] = []
        self.set_cursor_calls: list[str] = []
        self.scroll_to_cell_calls: list[str] = []

    def row_expanded(self, tree_path: Gtk.TreePath) -> bool:
        return tree_path.to_string() in self.expanded_paths

    def get_cursor(self) -> tuple[Gtk.TreePath | None, None]:
        if self.cursor_path is None:
            return None, None
        return Gtk.TreePath.new_from_string(self.cursor_path), None

    def get_selection(self) -> object:
        view = self

        class Selection:
            def select_path(self, tree_path: Gtk.TreePath) -> None:
                view.selected_paths.append(tree_path.to_string())

        return Selection()

    def set_cursor(self, tree_path: Gtk.TreePath) -> None:
        value = tree_path.to_string()
        self.cursor_path = value
        self.set_cursor_calls.append(value)

    def scroll_to_cell(
        self,
        tree_path: Gtk.TreePath,
        _column: object,
        _use_align: bool,
        _row_align: float,
        _col_align: float,
    ) -> None:
        self.scroll_to_cell_calls.append(tree_path.to_string())

    def expand_all(self) -> None:
        self.expand_all_calls += 1

    def expand_row(self, tree_path: Gtk.TreePath, _open_all: bool) -> None:
        value = tree_path.to_string()
        self.expanded_paths.add(value)
        self.expand_row_calls.append(value)

    def collapse_row(self, tree_path: Gtk.TreePath) -> None:
        value = tree_path.to_string()
        self.expanded_paths.discard(value)
        self.collapse_row_calls.append(value)

    def get_path_at_pos(self, _x: int, _y: int) -> tuple[Gtk.TreePath, None, int, int]:
        return Gtk.TreePath.new_from_string("0"), None, 0, 0


class FakeArtifactButtonEvent:
    def __init__(self, button: int, x: float = 8.0, y: float = 8.0) -> None:
        self.button = button
        self.x = x
        self.y = y


def test_gtk_artifact_load_expands_groups_on_first_load(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    (task / "report" / "logs").mkdir(parents=True)
    (task / "report" / "logs" / "runtime.log").write_text("log", encoding="utf-8")
    summary = TaskSummary("sample-task", task, True, True, 1, 1, False)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.artifact_store = Gtk.TreeStore(str, str, object, bool, str)
    gui.artifact_view = FakeArtifactTreeView()
    gui.artifact_sort_column = "name"
    gui.artifact_sort_descending = False
    gui._tr = lambda key: key  # type: ignore[method-assign]

    gui._load_task_artifacts(summary)

    assert gui.artifact_view.expand_all_calls == 0
    assert gui.artifact_view.expand_row_calls == ["0"]


def test_gtk_artifact_load_expands_groups_after_task_switch(tmp_path: Path) -> None:
    first_task = tmp_path / "tasks" / "first-task"
    second_task = tmp_path / "tasks" / "second-task"
    (first_task / "report" / "logs").mkdir(parents=True)
    (first_task / "report" / "puml").mkdir(parents=True)
    (second_task / "report" / "logs").mkdir(parents=True)
    (second_task / "report" / "puml").mkdir(parents=True)
    (first_task / "report" / "logs" / "runtime.log").write_text("log", encoding="utf-8")
    (first_task / "report" / "puml" / "flow.svg").write_text("<svg>", encoding="utf-8")
    (second_task / "report" / "logs" / "other.log").write_text("log", encoding="utf-8")
    (second_task / "report" / "puml" / "other.svg").write_text("<svg>", encoding="utf-8")
    first_summary = TaskSummary("first-task", first_task, True, True, 1, 1, False)
    second_summary = TaskSummary("second-task", second_task, True, True, 1, 1, False)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.artifact_store = Gtk.TreeStore(str, str, object, bool, str)
    gui.artifact_view = FakeArtifactTreeView()
    gui.artifact_sort_column = "name"
    gui.artifact_sort_descending = False
    gui._tr = lambda key: key  # type: ignore[method-assign]

    gui._load_task_artifacts(first_summary)
    gui.artifact_view.expanded_paths = set()
    gui.artifact_view.expand_row_calls.clear()
    gui.artifact_view.collapse_row_calls.clear()

    gui._load_task_artifacts(second_summary)

    assert set(gui.artifact_view.expand_row_calls) == {"0", "1"}
    assert set(gui.artifact_view.collapse_row_calls) == {"2", "3"}


def test_gtk_artifact_expander_click_toggles_group() -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.artifact_store = Gtk.TreeStore(str, str, object, bool, str)
    gui.artifact_store.append(None, ["Logs", "", "logs", True, ""])
    tree = FakeArtifactTreeView()

    assert gui._toggle_artifact_group_expander_at_pos(tree, FakeArtifactButtonEvent(1))
    assert tree.expand_row_calls == ["0"]

    assert gui._toggle_artifact_group_expander_at_pos(tree, FakeArtifactButtonEvent(1))
    assert tree.collapse_row_calls == ["0"]


def test_gtk_artifact_expander_click_ignores_group_label_area() -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.artifact_store = Gtk.TreeStore(str, str, object, bool, str)
    gui.artifact_store.append(None, ["Logs", "", "logs", True, ""])
    tree = FakeArtifactTreeView()

    assert not gui._toggle_artifact_group_expander_at_pos(tree, FakeArtifactButtonEvent(1, x=64.0))
    assert tree.expand_row_calls == []


def test_gtk_artifact_load_preserves_collapsed_groups(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    (task / "report" / "logs").mkdir(parents=True)
    (task / "report" / "puml").mkdir(parents=True)
    (task / "report" / "logs" / "runtime.log").write_text("log", encoding="utf-8")
    (task / "report" / "puml" / "flow.svg").write_text("<svg>", encoding="utf-8")
    summary = TaskSummary("sample-task", task, True, True, 1, 1, False)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.artifact_store = Gtk.TreeStore(str, str, object, bool, str)
    gui.artifact_view = FakeArtifactTreeView()
    gui.artifact_sort_column = "name"
    gui.artifact_sort_descending = False
    gui._tr = lambda key: key  # type: ignore[method-assign]

    gui._load_task_artifacts(summary)
    gui.artifact_view.expand_all_calls = 0
    gui.artifact_view.expanded_paths = {"1"}
    gui.artifact_view.expand_row_calls.clear()
    gui.artifact_view.collapse_row_calls.clear()

    gui._load_task_artifacts(summary)

    assert gui.artifact_view.expand_all_calls == 0
    assert gui.artifact_view.expand_row_calls == ["1"]
    assert set(gui.artifact_view.collapse_row_calls) == {"0", "2", "3"}


def test_gtk_artifact_load_restores_existing_focus(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    (task / "report" / "logs").mkdir(parents=True)
    artifact = task / "report" / "logs" / "runtime.log"
    artifact.write_text("log", encoding="utf-8")
    summary = TaskSummary("sample-task", task, True, True, 1, 1, False)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.artifact_store = Gtk.TreeStore(str, str, object, bool, str)
    gui.artifact_view = FakeArtifactTreeView()
    gui.artifact_sort_column = "name"
    gui.artifact_sort_descending = False
    gui._tr = lambda key: key  # type: ignore[method-assign]

    gui._load_task_artifacts(summary)
    gui.artifact_view.cursor_path = "0:0"
    gui.artifact_view.selected_paths.clear()
    gui.artifact_view.set_cursor_calls.clear()
    gui.artifact_view.scroll_to_cell_calls.clear()

    gui._load_task_artifacts(summary)

    assert gui.artifact_view.selected_paths == ["0:0"]
    assert gui.artifact_view.set_cursor_calls == ["0:0"]
    assert gui.artifact_view.scroll_to_cell_calls == ["0:0"]


class FakeArtifactAdjustment:
    def __init__(self, value: float, upper: float = 100.0, page_size: float = 20.0) -> None:
        self.value = value
        self.upper = upper
        self.page_size = page_size
        self.set_values: list[float] = []

    def get_value(self) -> float:
        return self.value

    def get_lower(self) -> float:
        return 0.0

    def get_upper(self) -> float:
        return self.upper

    def get_page_size(self) -> float:
        return self.page_size

    def set_value(self, value: float) -> None:
        self.set_values.append(value)


class FakeArtifactPage:
    def __init__(self, adjustment: FakeArtifactAdjustment) -> None:
        self.adjustment = adjustment

    def get_vadjustment(self) -> FakeArtifactAdjustment:
        return self.adjustment


class FakeArtifactTextFilter:
    def __init__(self, text: str) -> None:
        self.text = text

    def get_text(self) -> str:
        return self.text


class FakeArtifactExtensionFilter:
    def __init__(self) -> None:
        self.label = ""

    def set_label(self, label: str) -> None:
        self.label = label


def test_gtk_artifact_load_restores_scroll_when_focus_disappears(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    task = tmp_path / "tasks" / "sample-task"
    (task / "report" / "logs").mkdir(parents=True)
    artifact = task / "report" / "logs" / "runtime.log"
    artifact.write_text("log", encoding="utf-8")
    summary = TaskSummary("sample-task", task, True, True, 1, 1, False)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.artifact_store = Gtk.TreeStore(str, str, object, bool, str)
    gui.artifact_view = FakeArtifactTreeView()
    gui.artifacts_scrolled = FakeArtifactPage(FakeArtifactAdjustment(42.0))
    gui.artifact_sort_column = "name"
    gui.artifact_sort_descending = False
    gui._tr = lambda key: key  # type: ignore[method-assign]
    monkeypatch.setattr(gtk_ui_module.GLib, "idle_add", lambda callback, *args: callback(*args))

    gui._load_task_artifacts(summary)
    gui.artifacts_scrolled.adjustment.set_values.clear()
    gui.artifact_view.cursor_path = "0:0"
    artifact.unlink()

    gui._load_task_artifacts(summary)

    assert gui.artifact_view.set_cursor_calls == []
    assert gui.artifacts_scrolled.adjustment.set_values == [42.0]


def test_gtk_artifact_text_filter_matches_names_and_relative_paths(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    (task / "report" / "diff").mkdir(parents=True)
    (task / "report" / "logs").mkdir(parents=True)
    (task / "report" / "diff" / "review.html").write_text("<html>", encoding="utf-8")
    (task / "report" / "logs" / "runtime.log").write_text("log", encoding="utf-8")
    (task / "report" / "notes.md").write_text("notes", encoding="utf-8")
    summary = TaskSummary("sample-task", task, True, True, 1, 1, False)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.artifact_store = Gtk.TreeStore(str, str, object, bool, str)
    gui.artifact_view = FakeArtifactTreeView()
    gui.artifact_text_filter = FakeArtifactTextFilter("diff")
    gui.artifact_sort_column = "name"
    gui.artifact_sort_descending = False
    gui._tr = lambda key: key  # type: ignore[method-assign]

    gui._load_task_artifacts(summary)

    diff_iter = gui.artifact_store.iter_nth_child(None, 2)
    assert gui.artifact_store.iter_n_children(diff_iter) == 1
    assert gui.artifact_store[gui.artifact_store.iter_children(diff_iter)][0] == "review.html"

    gui.artifact_text_filter = FakeArtifactTextFilter("runtime")
    gui._load_task_artifacts(summary)

    logs_iter = gui.artifact_store.iter_nth_child(None, 0)
    assert gui.artifact_store.iter_n_children(logs_iter) == 1
    assert gui.artifact_store[gui.artifact_store.iter_children(logs_iter)][0] == "runtime.log"


def test_gtk_artifact_filter_expands_groups_with_matches(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    (task / "report" / "logs").mkdir(parents=True)
    (task / "report" / "logs" / "runtime.log").write_text("log", encoding="utf-8")
    (task / "report" / "notes.md").write_text("notes", encoding="utf-8")
    summary = TaskSummary("sample-task", task, True, True, 1, 1, False)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.artifact_store = Gtk.TreeStore(str, str, object, bool, str)
    gui.artifact_view = FakeArtifactTreeView()
    gui.artifact_text_filter = FakeArtifactTextFilter("runtime")
    gui.artifact_extension_filter_value = "all"
    gui.artifact_sort_column = "name"
    gui.artifact_sort_descending = False
    gui._tr = lambda key: key  # type: ignore[method-assign]

    gui._load_task_artifacts(summary)

    assert gui.artifact_view.expand_row_calls == ["0"]
    assert set(gui.artifact_view.collapse_row_calls) == {"1", "2", "3"}


def test_gtk_artifact_load_expands_populated_groups_when_filter_is_cleared(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    (task / "report" / "logs").mkdir(parents=True)
    (task / "report" / "logs" / "runtime.log").write_text("log", encoding="utf-8")
    (task / "report" / "notes.md").write_text("notes", encoding="utf-8")
    summary = TaskSummary("sample-task", task, True, True, 1, 1, False)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.artifact_store = Gtk.TreeStore(str, str, object, bool, str)
    gui.artifact_view = FakeArtifactTreeView()
    gui.artifact_text_filter = FakeArtifactTextFilter("runtime")
    gui.artifact_extension_filter_value = "all"
    gui.artifact_filter_was_active = False
    gui.artifact_sort_column = "name"
    gui.artifact_sort_descending = False
    gui._tr = lambda key: key  # type: ignore[method-assign]

    gui._load_task_artifacts(summary)
    gui.artifact_view.expand_all_calls = 0
    gui.artifact_view.expand_row_calls.clear()
    gui.artifact_view.collapse_row_calls.clear()
    gui.artifact_text_filter = FakeArtifactTextFilter("")

    gui._load_task_artifacts(summary)

    assert gui.artifact_view.expand_all_calls == 0
    assert set(gui.artifact_view.expand_row_calls) == {"0", "3"}
    assert set(gui.artifact_view.collapse_row_calls) == {"1", "2"}


def test_gtk_artifact_extension_filter_limits_rows(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    (task / "report" / "diff").mkdir(parents=True)
    (task / "report" / "logs").mkdir(parents=True)
    (task / "report" / "diff" / "review.html").write_text("<html>", encoding="utf-8")
    (task / "report" / "logs" / "runtime.log").write_text("log", encoding="utf-8")
    (task / "report" / "notes.md").write_text("notes", encoding="utf-8")
    summary = TaskSummary("sample-task", task, True, True, 1, 1, False)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.artifact_store = Gtk.TreeStore(str, str, object, bool, str)
    gui.artifact_view = FakeArtifactTreeView()
    gui.artifact_text_filter = FakeArtifactTextFilter("")
    gui.artifact_extension_filter = FakeArtifactExtensionFilter()
    gui.artifact_extension_filter_value = ".md"
    gui.artifact_sort_column = "name"
    gui.artifact_sort_descending = False
    gui._tr = lambda key: key  # type: ignore[method-assign]

    gui._load_task_artifacts(summary)

    artifacts_iter = gui.artifact_store.iter_nth_child(None, 3)
    assert gui.artifact_store.iter_n_children(artifacts_iter) == 1
    assert gui.artifact_store[gui.artifact_store.iter_children(artifacts_iter)][0] == "notes.md"
    assert gui.artifact_store.iter_n_children(gui.artifact_store.iter_nth_child(None, 0)) == 0
    assert gui.artifact_extension_filter.label == ".md"
    assert gui.artifact_extension_filter_menu is not None


def test_gtk_artifact_extension_filter_resets_missing_extension(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    (task / "report").mkdir(parents=True)
    (task / "report" / "notes.md").write_text("notes", encoding="utf-8")
    summary = TaskSummary("sample-task", task, True, True, 1, 1, False)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.artifact_store = Gtk.TreeStore(str, str, object, bool, str)
    gui.artifact_view = FakeArtifactTreeView()
    gui.artifact_text_filter = FakeArtifactTextFilter("")
    gui.artifact_extension_filter = FakeArtifactExtensionFilter()
    gui.artifact_extension_filter_value = ".html"
    gui.artifact_sort_column = "name"
    gui.artifact_sort_descending = False
    gui._tr = lambda key: key  # type: ignore[method-assign]

    gui._load_task_artifacts(summary)

    assert gui.artifact_extension_filter_value == "all"
    assert gui.artifact_extension_filter.label == "artifact_extension_all"
    assert gui.artifact_store.iter_n_children(gui.artifact_store.iter_nth_child(None, 3)) == 1


def test_gtk_dictionary_preview_shows_char_counts_with_dictionary() -> None:
    path = "agent_workspace/components/gtk_desktop/tests/test_gtk_desktop.py"
    text = f"{path} validates settings. {path} validates preview. {path} validates counts."
    preview = preview_dictionary_compile(
        text,
        TaskDictionaryPolicy(min_occurrences=3, min_term_length=7, min_saving=1),
    )
    dictionary_chars = len("\n".join(f"{entry.token} = {entry.value}" for entry in preview.dictionary))
    after_chars = len(preview.encoded_text) + dictionary_chars
    encoded_tokens = preview.encoded_tokens + preview.dictionary_tokens
    saving_tokens = preview.original_tokens - encoded_tokens

    preview_content = gtk_dictionary_preview_text(text, preview)
    metrics_content = gtk_dictionary_preview_metrics_text(text, preview)
    ru_metrics_content = gtk_dictionary_preview_metrics_text(text, preview, language="ru")

    assert "Savings" not in preview_content
    assert f"Original chars: {len(text)}" in metrics_content
    assert f"Encoded chars: {after_chars}" in metrics_content
    assert f"Char saving: {len(text) - after_chars}" in metrics_content
    assert "Dictionary chars" not in metrics_content
    assert "Encoded body chars" not in metrics_content
    assert f"Original tokens: {preview.original_tokens}" in metrics_content
    assert f"Encoded tokens: {encoded_tokens}" in metrics_content
    assert f"Saving tokens: {saving_tokens}" in metrics_content
    assert f"Символов до: {len(text)}" in ru_metrics_content
    assert "Original chars" not in ru_metrics_content
    assert "% saving:" in metrics_content


def test_gtk_ai_debug_event_row_splits_columns() -> None:
    row = _harness_debug_event_row(
        HarnessDebugEvent(
            event_id=7,
            task_dir=Path("/tmp/task"),
            agent_type=AgentType.CODEX,
            session_id="s1",
            hook_event="pre_tool_use",
            status_event=HarnessStatusEvent.TOOL_STARTED,
            icon="◆",
            message="Tool use started.",
            tool_name="Bash",
            tool_detail="python3 -m pytest",
            outcome="started",
            updated_at="2026-08-23T19:20:00+03:00",
        )
    )

    assert row == (
        "7",
        "2026-08-23T19:20:00+03:00",
        "◆",
        "TOOL",
        "pre_tool_use",
        "Bash",
        "started",
        "Tool use started.",
    )


def _gtk_debug_event(event_id: int) -> HarnessDebugEvent:
    return HarnessDebugEvent(
        event_id=event_id,
        task_dir=Path("/tmp/task"),
        agent_type=AgentType.CODEX,
        session_id="s1",
        hook_event="pre_tool_use",
        status_event=HarnessStatusEvent.TOOL_STARTED,
        icon="◆",
        message=f"Tool use {event_id}.",
        tool_name="Bash",
        tool_detail="python3 -m pytest",
        outcome="started",
        updated_at=f"2026-08-23T19:20:0{event_id}+03:00",
    )


class FakeAiDebugPath:
    def __init__(self, index: int) -> None:
        self.index = index

    def to_string(self) -> str:
        return str(self.index)


class FakeAiDebugStore:
    def __init__(self, rows: list[tuple[str, ...]]) -> None:
        self.rows = list(rows)
        self.clear_count = 0

    def __getitem__(self, row_iter: int) -> tuple[str, ...]:
        return self.rows[row_iter]

    def __len__(self) -> int:
        return len(self.rows)

    def clear(self) -> None:
        self.clear_count += 1
        self.rows.clear()

    def append(self, row: tuple[str, ...]) -> int:
        self.rows.append(row)
        return len(self.rows) - 1

    def get_iter(self, tree_path: FakeAiDebugPath) -> int | None:
        if 0 <= tree_path.index < len(self.rows):
            return tree_path.index
        return None

    def get_path(self, row_iter: int) -> FakeAiDebugPath:
        return FakeAiDebugPath(row_iter)


class FakeAiDebugSelection:
    def __init__(self, store: FakeAiDebugStore, selected_iter: int | None) -> None:
        self.store = store
        self.selected_iter = selected_iter
        self.selected_paths: list[str] = []

    def get_selected(self) -> tuple[FakeAiDebugStore, int | None]:
        return self.store, self.selected_iter

    def select_path(self, tree_path: FakeAiDebugPath) -> None:
        self.selected_paths.append(tree_path.to_string())


class FakeAiDebugTree:
    def __init__(self, store: FakeAiDebugStore, selected_iter: int | None, visible_index: int) -> None:
        self.selection = FakeAiDebugSelection(store, selected_iter)
        self.visible_index = visible_index
        self.scroll_to_cell_calls: list[str] = []

    def get_selection(self) -> FakeAiDebugSelection:
        return self.selection

    def get_visible_range(self) -> tuple[FakeAiDebugPath, FakeAiDebugPath]:
        path = FakeAiDebugPath(self.visible_index)
        return path, path

    def scroll_to_cell(
        self,
        tree_path: FakeAiDebugPath,
        _column: object,
        _use_align: bool,
        _row_align: float,
        _col_align: float,
    ) -> None:
        self.scroll_to_cell_calls.append(tree_path.to_string())


def test_gtk_ai_debug_refresh_keeps_visible_scroll_anchor() -> None:
    events = [_gtk_debug_event(event_id) for event_id in (1, 2, 3)]
    refreshed_events = events + [_gtk_debug_event(4)]
    store = FakeAiDebugStore([_harness_debug_event_row(event, language="en") for event in events])
    tree = FakeAiDebugTree(store, selected_iter=2, visible_index=0)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.selected_task = TaskSummary("sample-task", Path("/tmp/task"), True, True, 1, 1, False)
    gui.ai_debug_store = store
    gui.ai_debug_tree = tree
    gui.ai_debug_last_signature = ()
    gui.language = "en"
    gui._ai_debug_events_for_task = lambda _task: refreshed_events  # type: ignore[method-assign]

    gui._refresh_ai_debug()

    assert tree.selection.selected_paths == ["2"]
    assert tree.scroll_to_cell_calls == ["0"]


def test_gtk_ai_debug_refresh_appends_new_tail_events() -> None:
    events = [_gtk_debug_event(event_id) for event_id in (1, 2, 3)]
    refreshed_events = events + [_gtk_debug_event(4), _gtk_debug_event(5)]
    store = FakeAiDebugStore([_harness_debug_event_row(event, language="en") for event in events])
    tree = FakeAiDebugTree(store, selected_iter=None, visible_index=0)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    task = TaskSummary("sample-task", Path("/tmp/task"), True, True, 1, 1, False)
    gui.selected_task = task
    gui.ai_debug_store = store
    gui.ai_debug_tree = tree
    gui.ai_debug_last_signature = (str(task.path), tuple(event.event_id for event in events))
    gui.language = "en"
    gui._ai_debug_events_for_task = lambda _task: refreshed_events  # type: ignore[method-assign]

    gui._refresh_ai_debug()

    assert store.clear_count == 0
    assert [row[0] for row in store.rows] == ["1", "2", "3", "4", "5"]
    assert tree.selection.selected_paths == []
    assert tree.scroll_to_cell_calls == []


def test_gtk_ai_debug_refresh_rebuilds_when_existing_rows_are_not_prefix() -> None:
    events = [_gtk_debug_event(event_id) for event_id in (2, 3, 4)]
    store = FakeAiDebugStore([_harness_debug_event_row(_gtk_debug_event(1), language="en")])
    tree = FakeAiDebugTree(store, selected_iter=None, visible_index=0)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    task = TaskSummary("sample-task", Path("/tmp/task"), True, True, 1, 1, False)
    gui.selected_task = task
    gui.ai_debug_store = store
    gui.ai_debug_tree = tree
    gui.ai_debug_last_signature = (str(task.path), (1,))
    gui.language = "en"
    gui._ai_debug_events_for_task = lambda _task: events  # type: ignore[method-assign]

    gui._refresh_ai_debug()

    assert store.clear_count == 1
    assert [row[0] for row in store.rows] == ["2", "3", "4"]


def test_gtk_ai_debug_event_details_include_tool_command_without_output() -> None:
    text = _harness_debug_event_details_text(
        HarnessDebugEvent(
            event_id=7,
            task_dir=Path("/tmp/task"),
            agent_type=AgentType.CODEX,
            session_id="s1",
            hook_event="pre_tool_use",
            status_event=HarnessStatusEvent.TOOL_STARTED,
            icon="◆",
            message="Tool use started.",
            tool_name="Bash",
            tool_detail="python3 -m pytest tests/test_example.py",
            outcome="started",
            updated_at="2026-08-23T19:20:00+03:00",
        ),
        language="ru",
    )

    assert "Команда / аргументы:" in text
    assert "python3 -m pytest tests/test_example.py" in text
    assert "stdout" not in text.lower()
    assert "stderr" not in text.lower()


def test_gtk_ai_debug_event_row_uses_selected_language() -> None:
    row = _harness_debug_event_row(
        HarnessDebugEvent(
            event_id=8,
            task_dir=Path("/tmp/task"),
            agent_type=AgentType.CODEX,
            session_id="s1",
            hook_event="pre_tool_use",
            status_event=HarnessStatusEvent.TOOL_STARTED,
            icon="◆",
            message="Tool use started.",
            tool_name="Bash",
            tool_detail="python3 -m pytest",
            outcome="started",
            updated_at="2026-08-23T19:20:00+03:00",
        ),
        language="ru",
    )

    assert row[3] == "ТУЛЗА"
    assert row[6] == "начато"
    assert row[7] == "Вызов инструмента начат."
    assert "Нет событий хуков ИИ для сессии s1." == _harness_debug_events_text([], session_id="s1", language="ru")


def test_gtk_ai_debug_event_row_keeps_large_event_id_as_string() -> None:
    row = _harness_debug_event_row(
        HarnessDebugEvent(
            event_id=1787503705134248638,
            task_dir=Path("/tmp/task"),
            agent_type=AgentType.CODEX,
            session_id="s1",
            hook_event="post_tool_use",
            status_event=HarnessStatusEvent.TOOL_FINISHED,
            icon="▸",
            message="Tool use finished.",
            tool_name="Bash",
            tool_detail="",
            outcome="finished",
            updated_at="2026-08-23T19:20:01+03:00",
        )
    )

    assert row[0] == "1787503705134248638"


class FakeNotebook:
    def __init__(self, pages: list[object], current_page: int) -> None:
        self.pages = pages
        self.current_page = current_page

    def get_current_page(self) -> int:
        return self.current_page

    def get_nth_page(self, page_num: int) -> object:
        return self.pages[page_num]


def test_gtk_ai_debug_refresh_tick_skips_hidden_ai_debug_tab() -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui._closing = False
    gui.selected_task = object()
    refreshes: list[str] = []
    gui._refresh_ai_debug = lambda: refreshes.append("refresh")  # type: ignore[method-assign]

    assert gui._refresh_ai_debug_if_visible() is True
    assert refreshes == []

    assert gui._refresh_ai_debug_if_visible() is True
    assert refreshes == []


def test_gtk_ai_debug_refresh_tick_runs_for_visible_ai_debug_tab() -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui._closing = False
    gui.selected_task = object()
    gui.actions_page = object()
    gui.ai_debug_page = object()
    gui.notebook = FakeNotebook([gui.actions_page], 0)
    gui.console_notebook = FakeNotebook([object(), gui.ai_debug_page], 1)
    refreshes: list[str] = []
    gui._refresh_ai_debug = lambda: refreshes.append("refresh")  # type: ignore[method-assign]

    assert gui._refresh_ai_debug_if_visible() is True
    assert refreshes == ["refresh"]


def test_gtk_ai_debug_refresh_tick_stops_on_close() -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui._closing = True
    gui.selected_task = object()
    gui.ai_debug_refresh_source_id = 88

    assert gui._refresh_ai_debug_if_visible() is False

    assert gui.ai_debug_refresh_source_id is None


def test_gtk_task_action_reflow_skips_unchanged_layout(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeActionWidget:
        def __init__(self, width: int) -> None:
            self.width = width
            self.parent: object | None = None

        def get_preferred_width(self) -> tuple[int, int]:
            return (self.width, self.width)

        def get_parent(self) -> object | None:
            return self.parent

    class FakeRow:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.children: list[FakeActionWidget] = []

        def set_halign(self, _align: object) -> None:
            return

        def pack_start(self, widget: FakeActionWidget, *_args: object) -> None:
            widget.parent = self
            self.children.append(widget)

    class FakeActionsBox:
        def __init__(self, width: int) -> None:
            self.width = width
            self.children: list[FakeRow] = []
            self.pack_count = 0
            self.remove_count = 0
            self.show_count = 0

        def get_allocated_width(self) -> int:
            return self.width

        def get_border_width(self) -> int:
            return 0

        def get_children(self) -> list[FakeRow]:
            return list(self.children)

        def pack_start(self, row: FakeRow, *_args: object) -> None:
            self.pack_count += 1
            self.children.append(row)

        def remove(self, row: FakeRow) -> None:
            self.remove_count += 1
            self.children.remove(row)

        def show_all(self) -> None:
            self.show_count += 1

    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.task_action_reflow_source_id = 99
    gui.task_action_reflow_layout = None
    gui.task_reorder_group = None
    gui.task_action_reorder_preview = []
    gui.task_action_item_widgets = {
        "a": FakeActionWidget(10),
        "b": FakeActionWidget(10),
    }
    gui._task_action_order = lambda: ["a", "b"]  # type: ignore[method-assign]
    gui._update_task_action_button_selection = lambda: None  # type: ignore[method-assign]
    gui.task_actions_box = FakeActionsBox(width=100)
    monkeypatch.setattr(gtk_ui_module.Gtk, "Box", FakeRow)

    assert gui._reflow_task_action_buttons() is False

    assert gui.task_action_reflow_source_id is None
    assert gui.task_actions_box.pack_count == 1
    assert gui.task_actions_box.show_count == 1

    assert gui._reflow_task_action_buttons() is False

    assert gui.task_actions_box.pack_count == 1
    assert gui.task_actions_box.remove_count == 0
    assert gui.task_actions_box.show_count == 1

    gui.task_actions_box.width = 15

    assert gui._reflow_task_action_buttons() is False

    assert gui.task_actions_box.pack_count == 3
    assert gui.task_actions_box.remove_count == 1
    assert gui.task_actions_box.show_count == 2


def test_gtk_task_action_order_separates_workspace_actions() -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.task_base_actions = [
        TaskAction(
            action_id="workspace:validate",
            label="Validate",
            command=("true",),
            cwd=Path("."),
            env={},
            source="workspace",
        ),
        TaskAction(
            action_id="workspace:validate-push",
            label="Validate push",
            command=("true",),
            cwd=Path("."),
            env={},
            source="workspace",
        ),
        TaskAction(
            action_id="workspace:task-check",
            label="Task check",
            command=("true",),
            cwd=Path("."),
            env={},
            source="workspace",
        ),
        TaskAction(
            action_id="build",
            label="Build",
            command=("true",),
            cwd=Path("."),
            env={},
        ),
    ]

    assert gui._workspace_action_order() == [
        "workspace:validate",
        "workspace:validate-push",
        "workspace:task-check",
    ]
    assert gui._task_action_order() == ["build"]


def test_gtk_task_action_button_uses_action_description_as_tooltip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeActionButton:
        def __init__(self) -> None:
            self.tooltip = ""
            self.style_context = FakeGtkStyleContext()

        def set_tooltip_text(self, text: str) -> None:
            self.tooltip = text

        def get_tooltip_text(self) -> str:
            return self.tooltip

        def set_size_request(self, *_args: object) -> None:
            return

        def set_focus_on_click(self, _value: bool) -> None:
            return

        def add_events(self, _events: object) -> None:
            return

        def connect(self, *_args: object) -> None:
            return

        def get_style_context(self) -> FakeGtkStyleContext:
            return self.style_context

        def set_relief(self, _relief: object) -> None:
            return

        def set_no_show_all(self, _value: bool) -> None:
            return

        def set_visible(self, _value: bool) -> None:
            return

        def set_sensitive(self, _value: bool) -> None:
            return

    class FakeActionRow:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            self.children: list[FakeActionButton] = []

        def pack_start(self, child: FakeActionButton, *_args: object) -> None:
            self.children.append(child)

        def show_all(self) -> None:
            return

        def get_children(self) -> list[FakeActionButton]:
            return list(self.children)

    action = TaskAction(
        action_id="workspace:install-repo-hooks",
        label="Install/update repo hooks",
        command=("true",),
        cwd=tmp_path,
        env={},
        source="workspace",
        description="Install hooks from repo-registry.",
    )
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.task_action_reorder_mode = False
    gui.task_action_buttons = {}
    gui.task_action_play_buttons = {}
    gui._on_task_action_clicked = lambda _action: None  # type: ignore[method-assign]
    gui._on_task_action_button_press = lambda *_args: False  # type: ignore[method-assign]
    gui._on_task_action_play_clicked = lambda *_args: None  # type: ignore[method-assign]
    gui._on_task_action_play_button_press = lambda *_args: False  # type: ignore[method-assign]
    gui._disable_action_hover_tracking = lambda _button: None  # type: ignore[method-assign]
    monkeypatch.setattr(gtk_ui_module, "_compact_button", lambda *_args, **_kwargs: FakeActionButton())
    monkeypatch.setattr(gtk_ui_module.Gtk, "Box", FakeActionRow)
    monkeypatch.setattr(gtk_ui_module.Gtk.Button, "new_from_icon_name", lambda *_args: FakeActionButton())

    row = gui._task_action_button(action, shortcut=False)
    label_button = row.get_children()[0]

    assert label_button.get_tooltip_text() == "Install hooks from repo-registry."


def test_gtk_workspace_action_renderer_keeps_task_actions_out(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeActionWidget:
        def __init__(self) -> None:
            self.parent: object | None = None

        def get_parent(self) -> object | None:
            return self.parent

    class FakeRow:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.children: list[FakeActionWidget] = []

        def set_halign(self, _align: object) -> None:
            return

        def pack_start(self, widget: FakeActionWidget, *_args: object) -> None:
            widget.parent = self
            self.children.append(widget)

        def get_children(self) -> list[FakeActionWidget]:
            return list(self.children)

    class FakeActionsBox:
        def __init__(self) -> None:
            self.children: list[FakeRow] = []

        def pack_start(self, row: FakeRow, *_args: object) -> None:
            self.children.append(row)

    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    workspace_validate = FakeActionWidget()
    workspace_task_check = FakeActionWidget()
    build = FakeActionWidget()
    gui.workspace_actions_box = FakeActionsBox()
    gui.task_action_item_widgets = {
        "workspace:validate": workspace_validate,
        "workspace:task-check": workspace_task_check,
        "build": build,
    }
    gui._workspace_action_order = lambda: ["workspace:validate", "workspace:task-check"]  # type: ignore[method-assign]
    monkeypatch.setattr(gtk_ui_module.Gtk, "Box", FakeRow)

    gui._render_workspace_action_buttons()

    assert len(gui.workspace_actions_box.children) == 1
    assert gui.workspace_actions_box.children[0].children == [workspace_validate, workspace_task_check]
    assert build.parent is None


def test_gtk_task_action_size_allocate_skips_unchanged_width(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeActionsBox:
        def get_border_width(self) -> int:
            return 0

    class FakeAllocation:
        def __init__(self, width: int) -> None:
            self.width = width

    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.task_actions_box = FakeActionsBox()
    gui.task_action_reflow_width = None
    gui.task_action_reflow_layout = None
    gui.task_action_reflow_source_id = None
    idle_callbacks: list[tuple[object, tuple[object, ...]]] = []

    def idle_add(callback: object, *args: object) -> int:
        idle_callbacks.append((callback, args))
        return 77

    monkeypatch.setattr(gtk_ui_module.GLib, "idle_add", idle_add)

    gui._on_task_actions_box_size_allocate(gui.task_actions_box, FakeAllocation(100))

    assert gui.task_action_reflow_width == 100
    assert gui.task_action_reflow_source_id == 77
    assert idle_callbacks == [(gui._run_gtk_breadcrumb, ("task-action-reflow", gui._reflow_task_action_buttons))]

    gui.task_action_reflow_source_id = None
    gui.task_action_reflow_layout = (100, (("a",),))

    gui._on_task_actions_box_size_allocate(gui.task_actions_box, FakeAllocation(100))

    assert len(idle_callbacks) == 1
    assert gui.task_action_reflow_source_id is None

    gui._on_task_actions_box_size_allocate(gui.task_actions_box, FakeAllocation(120))

    assert gui.task_action_reflow_width == 120
    assert gui.task_action_reflow_source_id == 77
    assert len(idle_callbacks) == 2


def test_gtk_terminal_rendering_disables_blink_and_rewrap() -> None:
    class FakeTerminal:
        def __init__(self) -> None:
            self.calls: list[tuple[str, object]] = []

        def set_font(self, value: object) -> None:
            self.calls.append(("font", value))

        def set_cursor_blink_mode(self, value: object) -> None:
            self.calls.append(("cursor_blink", value))

        def set_text_blink_mode(self, value: object) -> None:
            self.calls.append(("text_blink", value))

        def set_enable_bidi(self, value: object) -> None:
            self.calls.append(("bidi", value))

        def set_enable_shaping(self, value: object) -> None:
            self.calls.append(("shaping", value))

        def set_redraw_on_allocate(self, value: object) -> None:
            self.calls.append(("redraw_on_allocate", value))

        def set_rewrap_on_resize(self, value: object) -> None:
            self.calls.append(("rewrap_on_resize", value))

    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.text_font_size = 13
    terminal = FakeTerminal()

    gui._configure_terminal_rendering(terminal)  # type: ignore[arg-type]

    assert ("cursor_blink", Vte.CursorBlinkMode.OFF) in terminal.calls
    assert ("text_blink", Vte.TextBlinkMode.NEVER) in terminal.calls
    assert ("bidi", False) in terminal.calls
    assert ("shaping", False) in terminal.calls
    assert ("redraw_on_allocate", False) in terminal.calls
    assert ("rewrap_on_resize", False) in terminal.calls


def test_gtk_codex_terminal_pointer_rendering_disables_vte_mouse_state_churn() -> None:
    class FakeTerminal:
        def __init__(self) -> None:
            self.calls: list[tuple[str, object]] = []

        def set_mouse_autohide(self, value: bool) -> None:
            self.calls.append(("mouse_autohide", value))

        def set_allow_hyperlink(self, value: bool) -> None:
            self.calls.append(("allow_hyperlink", value))

    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    terminal = FakeTerminal()

    gui._configure_codex_terminal_pointer_rendering(terminal)  # type: ignore[arg-type]

    assert terminal.calls == [
        ("mouse_autohide", False),
        ("allow_hyperlink", False),
    ]


def test_gtk_agent_terminal_event_mask_ignores_plain_pointer_motion() -> None:
    class FakeWindow:
        def __init__(self) -> None:
            self.events = (
                Gdk.EventMask.POINTER_MOTION_MASK
                | Gdk.EventMask.ENTER_NOTIFY_MASK
                | Gdk.EventMask.LEAVE_NOTIFY_MASK
            )

        def get_events(self) -> object:
            return self.events

        def set_events(self, events: object) -> None:
            self.events = events

    class FakeTerminal(FakeWindow):
        def __init__(self) -> None:
            super().__init__()
            self.window = FakeWindow()

        def get_window(self) -> FakeWindow:
            return self.window

    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    terminal = FakeTerminal()

    gui._configure_agent_terminal_event_mask(terminal)  # type: ignore[arg-type]

    motion_masks = (
        Gdk.EventMask.POINTER_MOTION_MASK
        | Gdk.EventMask.POINTER_MOTION_HINT_MASK
        | Gdk.EventMask.ENTER_NOTIFY_MASK
        | Gdk.EventMask.LEAVE_NOTIFY_MASK
    )
    required_masks = (
        Gdk.EventMask.BUTTON_PRESS_MASK
        | Gdk.EventMask.BUTTON_RELEASE_MASK
        | Gdk.EventMask.BUTTON1_MOTION_MASK
    )
    assert terminal.events & motion_masks == 0
    assert terminal.window.events & motion_masks == 0
    assert terminal.events & required_masks == required_masks
    assert terminal.window.events & required_masks == required_masks


def test_gtk_button_helper_disables_hover_tracking() -> None:
    class FakeButton:
        def __init__(self) -> None:
            self.events: list[object] = []
            self.connections: list[tuple[str, object]] = []

        def add_events(self, events: object) -> None:
            self.events.append(events)

        def connect(self, signal: str, callback: object) -> None:
            self.connections.append((signal, callback))

    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.label_widgets = {}
    gui._tr = lambda key: key  # type: ignore[method-assign]
    button = FakeButton()
    original_button = gtk_ui_module._button
    gtk_ui_module._button = lambda _label, _callback: button  # type: ignore[assignment]
    try:
        assert gui._button("settings", object()) is button
    finally:
        gtk_ui_module._button = original_button  # type: ignore[assignment]

    assert button.events
    assert not (int(button.events[0]) & int(Gdk.EventMask.POINTER_MOTION_MASK))
    assert ("event", gui._consume_action_hover_event) in button.connections
    assert ("motion-notify-event", gui._consume_action_hover_event) in button.connections
    assert gui.label_widgets["settings"] is button


def test_gtk_hover_filter_consumes_motion_enter_leave_only() -> None:
    class FakeEvent:
        def __init__(self, event_type: object, state: int = 0) -> None:
            self.type = event_type
            self.state = state

    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)

    assert gui._consume_action_hover_event(None, FakeEvent(Gdk.EventType.ENTER_NOTIFY)) is True
    assert gui._consume_action_hover_event(None, FakeEvent(Gdk.EventType.LEAVE_NOTIFY)) is True
    assert gui._consume_action_hover_event(None, FakeEvent(Gdk.EventType.MOTION_NOTIFY)) is True
    assert gui._consume_action_hover_event(None, FakeEvent(Gdk.EventType.BUTTON_PRESS)) is False


def test_gtk_terminal_passive_pointer_filter_preserves_selection_drag() -> None:
    class FakeEvent:
        def __init__(self, event_type: object, state: int = 0) -> None:
            self.type = event_type
            self.state = state

    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)

    assert gui._consume_terminal_passive_pointer_event(None, FakeEvent(Gdk.EventType.ENTER_NOTIFY)) is True
    assert gui._consume_terminal_passive_pointer_event(None, FakeEvent(Gdk.EventType.LEAVE_NOTIFY)) is True
    assert gui._consume_terminal_passive_pointer_event(None, FakeEvent(Gdk.EventType.PROXIMITY_IN)) is True
    assert gui._consume_terminal_passive_pointer_event(None, FakeEvent(Gdk.EventType.PROXIMITY_OUT)) is True
    assert gui._consume_terminal_passive_pointer_event(None, FakeEvent(Gdk.EventType.MOTION_NOTIFY)) is True
    assert (
        gui._consume_terminal_passive_pointer_event(
            None,
            FakeEvent(Gdk.EventType.MOTION_NOTIFY, int(Gdk.ModifierType.BUTTON1_MASK)),
        )
        is False
    )
    assert gui._consume_terminal_passive_pointer_event(None, FakeEvent(Gdk.EventType.BUTTON_PRESS)) is False


def test_codex_terminal_mouse_state_machine_controls_overlay() -> None:
    class FakeOverlay:
        def __init__(self) -> None:
            self.children: list[object] = []
            self.overlay_children: list[object] = []

        def add(self, child: object) -> None:
            self.children.append(child)

        def add_overlay(self, child: object) -> None:
            self.overlay_children.append(child)

    class FakeEventBox:
        def __init__(self) -> None:
            self.above_child: list[bool] = []
            self.sensitive: list[bool] = []
            self.visible: list[bool] = []
            self.children: list[object] = []
            self.connected: list[str] = []

        def set_above_child(self, value: bool) -> None:
            self.above_child.append(value)

        def set_sensitive(self, value: bool) -> None:
            self.sensitive.append(value)

        def hide(self) -> None:
            self.visible.append(False)

        def show(self) -> None:
            self.visible.append(True)

        def set_visible_window(self, _value: bool) -> None:
            pass

        def set_app_paintable(self, _value: bool) -> None:
            pass

        def set_halign(self, _value: object) -> None:
            pass

        def set_opacity(self, _value: float) -> None:
            pass

        def set_valign(self, _value: object) -> None:
            pass

        def set_hexpand(self, _value: bool) -> None:
            pass

        def set_vexpand(self, _value: bool) -> None:
            pass

        def set_size_request(self, _width: int, _height: int) -> None:
            pass

        def add_events(self, _events: object) -> None:
            pass

        def connect(self, signal: str, _callback: object) -> None:
            self.connected.append(signal)

    class FakeTerminal:
        def __init__(self) -> None:
            self.focus_count = 0
            self.connected: list[str] = []

        def grab_focus(self) -> None:
            self.focus_count += 1

        def add_events(self, _events: object) -> None:
            pass

        def connect(self, signal: str, _callback: object) -> None:
            self.connected.append(signal)

    class FakeEvent:
        def __init__(self, event_type: object, *, button: int = 0, state: int = 0) -> None:
            self.type = event_type
            self.button = button
            self.state = state

    overlay = FakeOverlay()
    event_box = FakeEventBox()
    terminal = FakeTerminal()
    events: list[tuple[str, str]] = []
    mouse = CodexTerminalMouseStateMachine(
        terminal,  # type: ignore[arg-type]
        lambda area, event: events.append((area, event)),
        overlay=overlay,  # type: ignore[arg-type]
        event_box=event_box,  # type: ignore[arg-type]
    )
    motion = FakeEvent(Gdk.EventType.MOTION_NOTIFY)
    drag_motion = FakeEvent(Gdk.EventType.MOTION_NOTIFY, state=int(Gdk.ModifierType.BUTTON1_MASK))
    left_press = FakeEvent(Gdk.EventType.BUTTON_PRESS, button=1)
    left_release = FakeEvent(Gdk.EventType.BUTTON_RELEASE, button=1)
    leave = FakeEvent(Gdk.EventType.LEAVE_NOTIFY)

    assert mouse.state == "idle"
    assert mouse.widget is overlay
    assert overlay.children == [terminal]
    assert overlay.overlay_children == [event_box]
    assert event_box.above_child == [True]
    assert event_box.sensitive == [True]
    assert event_box.visible == []
    assert event_box.children == []
    assert "button-press-event" in event_box.connected
    assert "button-release-event" in event_box.connected
    assert "motion-notify-event" in event_box.connected
    assert "focus-in-event" in terminal.connected
    assert "focus-out-event" in terminal.connected

    assert mouse.on_proxy_passive_pointer_event(event_box, motion) is True  # type: ignore[arg-type]
    assert events == [("codex-terminal-mouse", "drop-motion-notify")]

    assert mouse.on_proxy_button_press(event_box, left_press) is True  # type: ignore[arg-type]
    assert mouse.state == "active"
    assert terminal.focus_count == 1
    assert event_box.above_child == [True, False]
    assert event_box.sensitive == [True, False]
    assert event_box.visible == [False]

    assert mouse.on_proxy_passive_pointer_event(event_box, drag_motion) is True  # type: ignore[arg-type]
    assert mouse.state == "active"
    assert event_box.above_child == [True, False]
    assert event_box.sensitive == [True, False]
    assert event_box.visible == [False]

    assert mouse.on_terminal_button_release(terminal, left_release) is False  # type: ignore[arg-type]
    assert mouse.state == "active"
    assert event_box.above_child == [True, False]

    assert mouse.on_terminal_leave_notify(terminal, leave) is False  # type: ignore[arg-type]
    assert mouse.state == "active"
    assert event_box.above_child == [True, False]

    assert mouse.on_proxy_button_release(event_box, left_release) is True  # type: ignore[arg-type]
    assert mouse.state == "active"
    assert event_box.above_child == [True, False]

    mouse.deactivate()
    assert mouse.state == "idle"
    assert event_box.above_child == [True, False, True]
    assert event_box.sensitive == [True, False, True]
    assert event_box.visible == [False, True]

    assert mouse.on_terminal_focus_in(terminal, leave) is False  # type: ignore[arg-type]
    assert mouse.state == "active"
    assert event_box.above_child == [True, False, True, False]
    assert event_box.sensitive == [True, False, True, False]
    assert event_box.visible == [False, True, False]

    assert mouse.on_terminal_focus_out(terminal, leave) is False  # type: ignore[arg-type]
    assert mouse.state == "idle"
    assert event_box.above_child == [True, False, True, False, True]
    assert event_box.sensitive == [True, False, True, False, True]
    assert event_box.visible == [False, True, False, True]


def test_codex_terminal_mouse_state_machine_receives_realized_gtk_button_signals() -> None:
    if Gdk.Display.get_default() is None:
        pytest.skip("real GTK event delivery requires DISPLAY")

    script = textwrap.dedent(
        """
        import sys

        import gi

        gi.require_version("Gdk", "3.0")
        gi.require_version("Gtk", "3.0")

        from gi.repository import Gdk
        from gi.repository import GLib
        from gi.repository import Gtk

        from agent_tools.agent_workspace.components.gtk_desktop.src.codex_terminal_mouse import (
            CodexTerminalMouseStateMachine,
        )

        def drain():
            while Gtk.events_pending():
                Gtk.main_iteration_do(False)

        terminal = Gtk.Label(label="terminal")
        records = []
        mouse = CodexTerminalMouseStateMachine(terminal, lambda area, event: records.append((area, event)))
        window = Gtk.Window()
        window.set_default_size(240, 120)
        window.add(mouse.widget)
        window.show_all()
        drain()

        event_window = mouse.event_box.get_window()
        if event_window is None:
            print("event window is missing")
            sys.exit(2)

        allocation = mouse.event_box.get_allocation()
        press = Gdk.Event.new(Gdk.EventType.BUTTON_PRESS)
        press.button = 1
        release = Gdk.Event.new(Gdk.EventType.BUTTON_RELEASE)
        release.button = 1

        press_ok = mouse.event_box.emit("button-press-event", press)
        drain()
        release_ok = mouse.event_box.emit("button-release-event", release)
        drain()
        window.destroy()
        drain()

        print(
            f"press_ok={press_ok} release_ok={release_ok} state={mouse.state} "
            f"allocation={allocation.width}x{allocation.height} "
            f"event_box_visible={mouse.event_box.get_visible()} "
            f"event_box_sensitive={mouse.event_box.get_sensitive()} "
            f"event_window={event_window is not None} records={records!r}"
        )
        expected = [
            ("codex-terminal-mouse", "activate-button-press"),
            ("codex-terminal-mouse", "keep-active-proxy-button-release"),
        ]
        sys.exit(
            0
            if (
                press_ok
                and release_ok
                and mouse.state == "active"
                and not mouse.event_box.get_visible()
                and not mouse.event_box.get_sensitive()
                and allocation.width > 0
                and allocation.height > 0
                and all(item in records for item in expected)
            )
            else 3
        )
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_gtk_codex_terminal_window_filter_removes_passive_pointer_events() -> None:
    class FakeNativeEvent:
        def __init__(self, event_type: int) -> None:
            self.type = event_type

    class FakeEvent:
        def __init__(self, event_type: object, state: int = 0) -> None:
            self.type = event_type
            self.state = state

    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)

    assert gui._filter_codex_terminal_window_event(None, FakeEvent(Gdk.EventType.ENTER_NOTIFY), None) == Gdk.FilterReturn.REMOVE
    assert gui._filter_codex_terminal_window_event(None, FakeEvent(Gdk.EventType.LEAVE_NOTIFY), None) == Gdk.FilterReturn.REMOVE
    assert gui._filter_codex_terminal_window_event(None, FakeEvent(Gdk.EventType.PROXIMITY_IN), None) == Gdk.FilterReturn.REMOVE
    assert gui._filter_codex_terminal_window_event(None, FakeEvent(Gdk.EventType.PROXIMITY_OUT), None) == Gdk.FilterReturn.REMOVE
    assert gui._filter_codex_terminal_window_event(None, FakeEvent(Gdk.EventType.MOTION_NOTIFY), None) == Gdk.FilterReturn.REMOVE
    assert gui._filter_codex_terminal_window_event(FakeNativeEvent(6), FakeEvent(Gdk.EventType.NOTHING), None) == Gdk.FilterReturn.REMOVE
    assert gui._filter_codex_terminal_window_event(FakeNativeEvent(7), FakeEvent(Gdk.EventType.NOTHING), None) == Gdk.FilterReturn.REMOVE
    assert gui._filter_codex_terminal_window_event(FakeNativeEvent(8), FakeEvent(Gdk.EventType.NOTHING), None) == Gdk.FilterReturn.REMOVE
    assert (
        gui._filter_codex_terminal_window_event(
            None,
            FakeEvent(Gdk.EventType.MOTION_NOTIFY, int(Gdk.ModifierType.BUTTON1_MASK)),
            None,
        )
        == Gdk.FilterReturn.CONTINUE
    )
    assert gui._filter_codex_terminal_window_event(None, FakeEvent(Gdk.EventType.BUTTON_PRESS), None) == Gdk.FilterReturn.CONTINUE


def test_gtk_codex_terminal_window_filter_installs_and_removes() -> None:
    class FakeWindow:
        def __init__(self, children: list[object] | None = None) -> None:
            self.filters: list[tuple[object, object]] = []
            self.children = children or []

        def add_filter(self, callback: object, data: object) -> None:
            self.filters.append((callback, data))

        def remove_filter(self, callback: object, data: object) -> None:
            self.filters.remove((callback, data))

        def get_children(self) -> list[object]:
            return self.children

    class FakeTerminal:
        def __init__(self) -> None:
            self.child_window = FakeWindow()
            self.window = FakeWindow([self.child_window])

        def get_window(self) -> FakeWindow:
            return self.window

    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.codex_terminal_window_filters = {}
    terminal = FakeTerminal()

    gui._install_codex_terminal_window_filter(terminal)  # type: ignore[arg-type]
    gui._install_codex_terminal_window_filter(terminal)  # type: ignore[arg-type]

    assert len(terminal.window.filters) == 1
    assert len(terminal.child_window.filters) == 1
    assert len(gui.codex_terminal_window_filters) == 1

    gui._remove_codex_terminal_window_filter(terminal)  # type: ignore[arg-type]

    assert terminal.window.filters == []
    assert terminal.child_window.filters == []
    assert gui.codex_terminal_window_filters == {}


def test_gtk_codex_console_boundary_filter_is_codex_scoped() -> None:
    class FakeAllocation:
        width = 100
        height = 80

    class FakePage:
        def translate_coordinates(self, _widget: object, _x: int, _y: int) -> tuple[int, int]:
            return (10, 20)

        def get_allocation(self) -> FakeAllocation:
            return FakeAllocation()

    class FakeEvent:
        def __init__(self, event_type: object, x: int = 0, y: int = 0, state: int = 0) -> None:
            self.type = event_type
            self.x = x
            self.y = y
            self.state = state

    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    session = TerminalSession(1, Path("/tmp/task"), "codex", object(), FakePage())  # type: ignore[arg-type]
    gui._active_codex_terminal_session = lambda: session  # type: ignore[method-assign]

    assert gui._event_is_over_active_codex_console(object(), FakeEvent(Gdk.EventType.ENTER_NOTIFY, 15, 25))
    assert gui._consume_codex_console_boundary_event(object(), FakeEvent(Gdk.EventType.ENTER_NOTIFY, 15, 25))
    assert gui._consume_codex_console_boundary_event(object(), FakeEvent(Gdk.EventType.LEAVE_NOTIFY, 15, 25))
    assert gui._consume_codex_console_boundary_event(object(), FakeEvent(Gdk.EventType.PROXIMITY_IN, 15, 25))
    assert gui._consume_codex_console_boundary_event(object(), FakeEvent(Gdk.EventType.PROXIMITY_OUT, 15, 25))
    assert gui._consume_codex_console_boundary_event(object(), FakeEvent(Gdk.EventType.MOTION_NOTIFY, 15, 25))
    assert not gui._consume_codex_console_boundary_event(
        object(),
        FakeEvent(Gdk.EventType.MOTION_NOTIFY, 15, 25, int(Gdk.ModifierType.BUTTON1_MASK)),
    )
    assert not gui._consume_codex_console_boundary_event(object(), FakeEvent(Gdk.EventType.ENTER_NOTIFY, 500, 25))

    gui._active_codex_terminal_session = lambda: None  # type: ignore[method-assign]

    assert not gui._consume_codex_console_boundary_event(object(), FakeEvent(Gdk.EventType.ENTER_NOTIFY, 15, 25))


def test_gtk_abort_with_stack_dump_uses_workspace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple[Path, str]] = []
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.workspace = tmp_path
    monkeypatch.setattr(
        gtk_ui_module,
        "abort_agent_workspace_with_stack_dump",
        lambda workspace, frontend: calls.append((workspace, frontend)),
    )

    gui._abort_with_stack_dump()

    assert calls == [(tmp_path, "gtk")]


def test_gtk_breadcrumb_writer_uses_crash_log(tmp_path: Path) -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.workspace = tmp_path
    gui.gtk_breadcrumbs_enabled = True

    gui._write_gtk_breadcrumb("enter sample")

    text = (tmp_path / "agent-workspace-crash.log").read_text(encoding="utf-8")
    assert "gtk-breadcrumb enter sample" in text
    assert "pid=" in text


def test_gtk_breadcrumb_writer_skips_when_disabled(tmp_path: Path) -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.workspace = tmp_path
    gui.gtk_breadcrumbs_enabled = False

    gui._write_gtk_breadcrumb("enter sample")

    assert not (tmp_path / "agent-workspace-crash.log").exists()


def test_gtk_record_agent_interrupt_sets_circle_icon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    task_dir = tmp_path / "tasks" / "sample"
    task_dir.mkdir(parents=True)
    recorded: list[dict[str, object]] = []
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.harness_status_icon_cache = {task_dir: (1.0, "◆")}
    gui._refresh_task_row_style_for_task = lambda task_path: recorded.append({"refresh": task_path})  # type: ignore[method-assign]
    monkeypatch.setattr(gtk_ui_module, "record_harness_status", lambda *args, **kwargs: recorded.append(kwargs))
    session = TerminalSession(
        session_id=1,
        task_path=task_dir,
        kind="codex",
        terminal=None,  # type: ignore[arg-type]
        page=None,  # type: ignore[arg-type]
        busy=True,
        run_id="run-1",
    )

    gui._record_agent_interrupt(session)

    assert session.busy is False
    assert gui.harness_status_icon_cache == {}
    assert recorded[0]["icon"] == "○"
    assert recorded[0]["outcome"] == "interrupted"
    assert recorded[-1] == {"refresh": task_dir}


def test_gtk_task_agent_status_prefers_latest_harness_session_start_icon(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task_dir = tmp_path / "tasks" / "sample"
    task_dir.mkdir(parents=True)
    summary = discover_tasks_with_context(task_dir, tmp_path)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.workspace = tmp_path
    gui.harness_status_icon_cache = {}
    gui.terminal_sessions = {
        1: TerminalSession(
            session_id=1,
            task_path=summary.path,
            kind="codex",
            terminal=None,  # type: ignore[arg-type]
            page=None,  # type: ignore[arg-type]
            busy=False,
            run_id="run-1",
        )
    }
    gui._current_task_terminal_sessions = lambda task: list(gui.terminal_sessions.values())  # type: ignore[method-assign]
    gui._task_has_pending_agent_permission = lambda task: False  # type: ignore[method-assign]
    gui._task_is_external_active = lambda task: False  # type: ignore[method-assign]
    gui._task_agent_session_markers = lambda task: ()  # type: ignore[method-assign]
    monkeypatch.setattr(
        gtk_ui_module,
        "load_harness_debug_events",
        lambda task_path, limit=1: [
            HarnessDebugEvent(
                event_id=1,
                task_dir=summary.path,
                agent_type=AgentType.CODEX,
                session_id="run-1",
                hook_event="session_start",
                status_event=HarnessStatusEvent.SESSION_STARTED,
                icon="●",
                message="Context injected at session start.",
                tool_name="",
                tool_detail="",
                outcome="injected",
                updated_at="2026-08-24T10:21:59+03:00",
            )
        ],
    )

    assert gui._task_agent_status(summary) == "●"


def test_gtk_task_agent_status_ignores_harness_icon_after_agent_exits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task_dir = tmp_path / "tasks" / "sample"
    task_dir.mkdir(parents=True)
    summary = discover_tasks_with_context(task_dir, tmp_path)
    save_task_agent_session(summary, "codex")
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.workspace = tmp_path
    gui.harness_status_icon_cache = {}
    gui.terminal_sessions = {
        1: TerminalSession(
            session_id=1,
            task_path=summary.path,
            kind="codex",
            terminal=None,  # type: ignore[arg-type]
            page=None,  # type: ignore[arg-type]
            exited=True,
            busy=False,
            run_id="run-1",
        )
    }
    gui._current_task_terminal_sessions = lambda task: list(gui.terminal_sessions.values())  # type: ignore[method-assign]
    gui._task_has_pending_agent_permission = lambda task: False  # type: ignore[method-assign]
    gui._task_is_external_active = lambda task: False  # type: ignore[method-assign]
    gui._task_agent_session_markers = lambda task: ("Ⅱ",)  # type: ignore[method-assign]
    monkeypatch.setattr(
        gtk_ui_module,
        "load_harness_debug_events",
        lambda task_path, limit=1: [
            HarnessDebugEvent(
                event_id=1,
                task_dir=summary.path,
                agent_type=AgentType.CODEX,
                session_id="run-1",
                hook_event="session_start",
                status_event=HarnessStatusEvent.SESSION_STARTED,
                icon="●",
                message="Context injected at session start.",
                tool_name="",
                tool_detail="",
                outcome="injected",
                updated_at="2026-08-24T10:21:59+03:00",
            )
        ],
    )

    assert gui._task_agent_status(summary) == "Ⅱ"


def test_gtk_ai_debug_store_accepts_large_event_id() -> None:
    gi = pytest.importorskip("gi")
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk

    store = Gtk.ListStore(str, str, str, str, str, str, str, str)
    row = _harness_debug_event_row(
        HarnessDebugEvent(
            event_id=1787503705134248638,
            task_dir=Path("/tmp/task"),
            agent_type=AgentType.CODEX,
            session_id="s1",
            hook_event="pre_tool_use",
            status_event=HarnessStatusEvent.TOOL_STARTED,
            icon="◆",
            message="Tool use started.",
            tool_name="Bash",
            tool_detail="",
            outcome="started",
            updated_at="2026-08-23T19:20:02+03:00",
        )
    )

    row_iter = store.append(row)

    assert store[row_iter][0] == "1787503705134248638"


def test_gtk_ai_debug_restore_prefers_selected_row() -> None:
    assert (
        _ai_debug_restore_event_id(
            ["1", "2", "3"],
            selected_id="2",
            visible_anchor_id="1",
        )
        == "2"
    )


def test_gtk_ai_debug_restore_uses_visible_anchor_without_selection() -> None:
    assert (
        _ai_debug_restore_event_id(
            ["1", "2", "3"],
            selected_id=None,
            visible_anchor_id="2",
        )
        == "2"
    )
    assert (
        _ai_debug_restore_event_id(
            ["1", "2", "3"],
            selected_id="9",
            visible_anchor_id="8",
        )
        is None
    )


def test_gtk_task_context_status_filter_defaults_to_active_only() -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)

    assert gui._task_context_default_group_values("status", ("active", "resolved", "stale")) == ("active",)
    assert gui._task_context_default_group_values("severity", ("mid", "high")) == ("mid", "high")


def test_gtk_clear_task_context_filters_restores_active_status_default() -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.task_context_filter_since = "2026-08-19"
    gui.task_context_filter_until = "2026-08-20"
    gui.task_context_severity_checks = {
        "mid": FakeGtkCheckButton(False),
        "high": FakeGtkCheckButton(True),
    }
    gui.task_context_status_checks = {
        "active": FakeGtkCheckButton(False),
        "resolved": FakeGtkCheckButton(True),
        "stale": FakeGtkCheckButton(True),
    }
    gui.task_context_label_checks = {
        "validation": FakeGtkCheckButton(False),
        "ui": FakeGtkCheckButton(True),
    }
    gui.task_context_filter_all_checks = {
        "severity": FakeGtkCheckButton(),
        "status": FakeGtkCheckButton(),
        "label": FakeGtkCheckButton(),
    }
    gui._updating_task_context_checks = False
    gui._update_task_context_date_buttons = lambda: None
    changed_calls: list[str] = []
    gui._on_task_context_filter_changed = lambda: changed_calls.append("changed")

    gui._clear_task_context_filters()

    assert gui.task_context_filter_since is None
    assert gui.task_context_filter_until is None
    assert {value: check.get_active() for value, check in gui.task_context_severity_checks.items()} == {
        "mid": True,
        "high": True,
    }
    assert {value: check.get_active() for value, check in gui.task_context_status_checks.items()} == {
        "active": True,
        "resolved": False,
        "stale": False,
    }
    assert {value: check.get_active() for value, check in gui.task_context_label_checks.items()} == {
        "validation": True,
        "ui": True,
    }
    assert gui.task_context_filter_all_checks["status"].get_active() is False
    assert gui.task_context_filter_all_checks["status"].inconsistent is True
    assert changed_calls == ["changed"]


def test_gtk_open_containing_folder_falls_back_to_parent_on_linux(
    monkeypatch: object,
    tmp_path: Path,
) -> None:
    artifact_path = tmp_path / "report" / "review.html"
    artifact_path.parent.mkdir()
    artifact_path.write_text("<html>", encoding="utf-8")
    calls: list[Path] = []

    monkeypatch.setattr(gtk_open_module.sys, "platform", "linux")
    monkeypatch.setattr(gtk_open_module, "_show_file_in_freedesktop_file_manager", lambda _path: False)
    monkeypatch.setattr(gtk_open_module, "open_path", lambda path: calls.append(path))

    gtk_open_containing_folder(artifact_path)

    assert calls == [artifact_path.parent]


def test_gtk_pane_separator_hit_test_uses_orientation() -> None:
    from gi.repository import Gtk

    horizontal = FakePane(Gtk.Orientation.HORIZONTAL, 100)
    vertical = FakePane(Gtk.Orientation.VERTICAL, 200)

    assert gtk_is_pane_separator_event(horizontal, FakePaneEvent(105, 40))
    assert not gtk_is_pane_separator_event(horizontal, FakePaneEvent(120, 100))
    assert gtk_is_pane_separator_event(vertical, FakePaneEvent(40, 205))
    assert not gtk_is_pane_separator_event(vertical, FakePaneEvent(200, 220))
    handle = object()
    assert gtk_is_pane_separator_event(FakePane(Gtk.Orientation.VERTICAL, 200, handle_window=handle), FakePaneEvent(0, 0, handle))


def test_gtk_pane_position_ratio_uses_orientation() -> None:
    from gi.repository import Gtk

    horizontal = FakePane(Gtk.Orientation.HORIZONTAL, 100, width=400, height=900)
    vertical = FakePane(Gtk.Orientation.VERTICAL, 225, width=800, height=300)

    assert gtk_pane_position_ratio(horizontal) == 0.25
    assert gtk_pane_position_ratio(vertical) == 0.75


def test_gtk_saved_split_ratios_do_not_require_removed_details_pane() -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui._initial_pane_layout_source_id = 1
    gui.main_pane = object()  # type: ignore[assignment]
    gui.actions_pane = object()  # type: ignore[assignment]
    gui.main_split_ratio = 0.25
    gui.actions_split_ratio = 0.38
    calls: list[tuple[object, float, int]] = []
    gui._set_pane_position_ratio = (  # type: ignore[method-assign]
        lambda pane, ratio, minimum=1: calls.append((pane, ratio, minimum))
    )
    gui._on_actions_pane_position_changed = lambda pane, param: None  # type: ignore[method-assign]

    assert gui._apply_saved_split_ratios() is False
    assert calls == [
        (gui.main_pane, 0.25, 360),
        (gui.actions_pane, 0.38, 1),
    ]
    assert gui._pane_layout_ready is True


def test_gtk_task_path_for_name_stays_under_tasks(tmp_path: Path) -> None:
    assert gtk_task_path_for_name(tmp_path, "sample-task") == tmp_path / "tasks" / "sample-task"
    assert gtk_task_path_for_name(tmp_path, "") is None
    assert gtk_task_path_for_name(tmp_path, "..") is None
    assert gtk_task_path_for_name(tmp_path, "../outside") is None
    assert gtk_task_path_for_name(tmp_path, "nested/task") is None


def test_gtk_task_init_command_uses_task_check_layout(tmp_path: Path) -> None:
    task_path = tmp_path / "tasks" / "sample-task"

    command = gtk_task_init_command(tmp_path, task_path)

    assert command[:3] == [sys.executable, "-m", "agent_tools.paf_workspace.task_check"]
    assert command[3:] == [
        str(task_path),
        "--workspace",
        str(tmp_path),
        "--init-layout",
    ]

    private_command = gtk_task_init_command(tmp_path, task_path, privacy="private")
    assert private_command == command + ["--privacy", "private"]


def test_gtk_add_task_starts_task_init_in_background(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.workspace = tmp_path
    gui.task_init_running = False
    gui.selected_task = None
    status_messages: list[str] = []
    threads: list[object] = []
    run_calls: list[object] = []
    gui._prompt_task_name = lambda: gtk_ui_module.NewTaskRequest("sample-task", "public")  # type: ignore[method-assign]
    gui._tr = lambda key: key  # type: ignore[method-assign]
    gui._show_error = lambda message: (_ for _ in ()).throw(AssertionError(message))  # type: ignore[method-assign]
    gui._set_status_message = lambda message: status_messages.append(message)  # type: ignore[method-assign]
    gui.refresh_tasks = lambda: (_ for _ in ()).throw(AssertionError("refresh should wait for worker"))  # type: ignore[method-assign]

    class FakeThread:
        def __init__(self, *, target: object, daemon: bool) -> None:
            self.target = target
            self.daemon = daemon
            threads.append(self)

        def start(self) -> None:
            return None

    def fake_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        run_calls.append(object())
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(gtk_ui_module.threading, "Thread", FakeThread)
    monkeypatch.setattr(gtk_ui_module.subprocess, "run", fake_run)

    gui.add_task()

    assert gui.task_init_running is True
    assert len(threads) == 1
    assert getattr(threads[0], "daemon") is True
    assert run_calls == []
    assert status_messages == ["Creating task sample-task..."]


def test_gtk_add_task_inserts_created_task_without_full_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tasks_root = tmp_path / "tasks"
    alpha_path = tasks_root / "alpha-task"
    zulu_path = tasks_root / "zulu-task"
    middle_path = tasks_root / "middle-task"
    alpha_path.mkdir(parents=True)
    zulu_path.mkdir(parents=True)
    alpha = TaskSummary("alpha-task", alpha_path, True, True, 0, 0, False)
    zulu = TaskSummary("zulu-task", zulu_path, True, True, 0, 0, False)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.workspace = tmp_path
    gui.task_init_running = False
    gui.selected_task = None
    gui.tasks = [alpha, zulu]
    gui.task_store = FakeGtkTaskStore([
        ["□", "alpha-task", alpha, "", False, "", False, 0, False],
        ["□", "zulu-task", zulu, "", False, "", False, 0, False],
    ])
    gui.summary_label = FakeGtkLabel()
    gui.theme = "dark"
    status_messages: list[str] = []
    selected_iters: list[object | None] = []
    run_calls: list[object] = []
    gui._prompt_task_name = lambda: gtk_ui_module.NewTaskRequest("middle-task", "public")  # type: ignore[method-assign]
    gui._tr = lambda key: {"tasks": "tasks"}[key] if key == "tasks" else key  # type: ignore[method-assign]
    gui._show_error = lambda message: (_ for _ in ()).throw(AssertionError(message))  # type: ignore[method-assign]
    gui._set_status_message = lambda message: status_messages.append(message)  # type: ignore[method-assign]
    gui._task_agent_status = lambda _task: "□"  # type: ignore[method-assign]
    gui._task_label = lambda task: task.name  # type: ignore[method-assign]
    gui._set_task_selection = lambda row_iter: selected_iters.append(row_iter)  # type: ignore[method-assign]
    gui.refresh_tasks = lambda: (_ for _ in ()).throw(AssertionError("full refresh should not run"))  # type: ignore[method-assign]
    gui._run_gtk_breadcrumb = lambda _label, callback: callback()  # type: ignore[method-assign]

    class ImmediateThread:
        def __init__(self, *, target: object, daemon: bool) -> None:
            self.target = target
            self.daemon = daemon

        def start(self) -> None:
            self.target()

    def fake_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        run_calls.append(object())
        middle_path.mkdir(parents=True)
        ensure_task_context_database(middle_path)
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(gtk_ui_module.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(gtk_ui_module.subprocess, "run", fake_run)
    monkeypatch.setattr(gtk_ui_module.GLib, "idle_add", lambda callback, *args: callback(*args))

    gui.add_task()

    assert len(run_calls) == 1
    assert gui.task_init_running is False
    assert [task.name for task in gui.tasks] == ["alpha-task", "middle-task", "zulu-task"]
    assert [row[1] for row in gui.task_store.rows] == ["alpha-task", "middle-task", "zulu-task"]
    assert gui.task_store.rows[1][2].path == middle_path
    assert gui.summary_label.text == "3 tasks"
    assert selected_iters == [1]
    assert status_messages == ["Creating task middle-task...", ""]


def test_gtk_task_actions_signature_tracks_file_mtime(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = TaskSummary("sample-task", task, True, True, 1, 1, False)

    assert gtk_task_actions_signature(summary) == (task / "TASK_ACTIONS.json", None)

    actions_file = task / "TASK_ACTIONS.json"
    actions_file.write_text('{"actions": []}', encoding="utf-8")

    assert gtk_task_actions_signature(summary)[0] == actions_file
    assert gtk_task_actions_signature(summary)[1] is not None


def test_gtk_selectable_task_iter_skips_external_active_tasks(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("agent_tools.agent_workspace.components.task_sessions.src.sessions._process_is_agent_workspace_owner", lambda _pid: True)
    locked_path = tmp_path / "tasks" / "locked-task"
    open_path = tmp_path / "tasks" / "open-task"
    locked_path.mkdir(parents=True)
    open_path.mkdir(parents=True)
    (locked_path / "TASK_DESCRIPTION.md").write_text("# Description\n", encoding="utf-8")
    ensure_task_context_database(locked_path)
    (open_path / "TASK_DESCRIPTION.md").write_text("# Description\n", encoding="utf-8")
    ensure_task_context_database(open_path)
    tasks = {task.name: task for task in discover_tasks(tmp_path)}
    locked = tasks["locked-task"]
    open_task = tasks["open-task"]
    save_task_active_agent_run(locked, "codex", "external-run", owner_pid=os.getpid())
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.task_store = FakeGtkTaskStore([["", "locked-task", locked], ["", "open-task", open_task]])
    gui.terminal_sessions = {}

    assert gui._selectable_task_iter("locked-task") == 1
    assert gui._selectable_task_iter("open-task") == 1

    save_task_active_agent_run(open_task, "claude", "second-external-run", owner_pid=os.getpid())
    assert gui._selectable_task_iter(None) is None


def test_gtk_task_agent_status_shows_external_legacy_workspace_lock(tmp_path: Path, monkeypatch) -> None:
    task = tmp_path / "tasks" / "locked-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    save_task_state(
        summary,
        {
            "active_agent_run": {
                "agent": "codex",
                "owner_pid": os.getpid(),
                "run_id": "external-run",
            }
        },
    )
    monkeypatch.setattr("agent_tools.agent_workspace.components.task_sessions.src.sessions._process_is_agent_workspace_owner", lambda _pid: True)
    monkeypatch.setattr("agent_tools.agent_workspace.components.task_sessions.src.sessions._current_boot_id", lambda: "current-boot")
    monkeypatch.setattr("agent_tools.agent_workspace.components.task_sessions.src.sessions._process_start_time_ticks", lambda _pid: 100)
    monkeypatch.setattr("agent_tools.agent_workspace.components.task_sessions.src.sessions._process_start_time_epoch", lambda _pid: os.path.getmtime(task_state_path(summary)) - 10)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.workspace = tmp_path
    gui.terminal_sessions = {}
    gui._local_agent_run_ids = lambda: set()

    assert gui._task_agent_status(summary) == "×"

    gui._local_agent_run_ids = lambda: {"external-run"}
    assert gui._task_agent_status(summary) != "×"


def test_gtk_refresh_task_row_styles_uses_batch_store_set(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.task_store = FakeGtkTaskStore([["", "", summary, "", False, "", False, 0, False]])
    gui.terminal_sessions = {}
    gui.theme = "dark"
    gui.selected_task = None
    gui._task_has_resumable_agent_session = lambda _task: False
    gui._task_is_external_active = lambda _task: False
    gui._task_agent_status = lambda _task: "□"
    gui._task_label = lambda task: task.name
    gui._ensure_selected_task_is_selectable = lambda: None

    gui._refresh_task_row_styles()

    assert len(gui.task_store.set_calls) == 1
    row_iter, columns, values = gui.task_store.set_calls[0]
    assert row_iter == 0
    assert columns == [0, 1, 7]
    assert values == ["□", "sample-task", int(Pango.Weight.NORMAL)]


def test_gtk_refresh_task_row_styles_skips_unchanged_store_values(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.task_store = FakeGtkTaskStore(
        [
            ["□", "sample-task", summary, "", False, "", False, int(Pango.Weight.NORMAL), False],
        ]
    )
    gui.terminal_sessions = {}
    gui.theme = "dark"
    gui.selected_task = None
    gui._task_has_resumable_agent_session = lambda _task: False
    gui._task_is_external_active = lambda _task: False
    gui._task_agent_status = lambda _task: "□"
    gui._task_label = lambda task: task.name
    gui._ensure_selected_task_is_selectable = lambda: None

    gui._refresh_task_row_styles()

    assert gui.task_store.set_calls == []


def test_gtk_task_label_shows_session_discovery_pending_marker(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.task_session_discovery = TaskSessionDiscoveryState(pending={summary.path})

    assert gui._task_label(summary) == "◆ sample-task"

    gui.task_session_discovery.finish(summary.path)

    assert gui._task_label(summary) == "sample-task"


def test_gtk_animate_agent_status_updates_only_status_column(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.task_store = FakeGtkTaskStore(
        [
            ["□", "sample-task", summary, "#111", True, "#eee", True, 700, True],
        ]
    )
    gui.terminal_sessions = {}
    gui._closing = False
    gui._running_agent_sessions = lambda: [object()]
    gui._task_agent_status = lambda _task: "▸"

    assert gui._animate_agent_status()

    assert gui.task_store.set_calls == [(0, [0], ["▸"])]
    assert gui.task_store.rows[0][1:] == [
        "sample-task",
        summary,
        "#111",
        True,
        "#eee",
        True,
        700,
        True,
    ]


def test_gtk_animate_agent_status_reuses_session_marker_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    calls: list[Path] = []

    def session_markers(task: TaskSummary, _workspace: Path) -> tuple[str, ...]:
        calls.append(task.path)
        return ("Ⅱ",)

    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.workspace = tmp_path
    gui.task_store = FakeGtkTaskStore([["", "", summary, "", False, "", False, 0, False]])
    gui.terminal_sessions = {}
    gui.theme = "dark"
    gui.selected_task = None
    gui._closing = False
    gui._task_is_external_active = lambda _task: False
    gui._task_has_pending_agent_permission = lambda _task: False
    gui._running_agent_sessions = lambda: [object()]
    gui._current_task_terminal_sessions = lambda _task: ()
    gui._task_label = lambda task: task.name
    gui._ensure_selected_task_is_selectable = lambda: None
    monkeypatch.setattr(gtk_ui_module, "task_agent_session_markers", session_markers)

    assert gui._animate_agent_status()
    assert gui._animate_agent_status()

    assert calls == [summary.path]


def test_gtk_refresh_tasks_selects_open_task_when_previous_is_locked(tmp_path: Path, monkeypatch) -> None:
    locked_path = tmp_path / "tasks" / "locked-task"
    open_path = tmp_path / "tasks" / "open-task"
    locked_path.mkdir(parents=True)
    open_path.mkdir(parents=True)
    (locked_path / "TASK_DESCRIPTION.md").write_text("# Description\n", encoding="utf-8")
    ensure_task_context_database(locked_path)
    (open_path / "TASK_DESCRIPTION.md").write_text("# Description\n", encoding="utf-8")
    ensure_task_context_database(open_path)
    tasks = {task.name: task for task in discover_tasks(tmp_path)}
    locked = tasks["locked-task"]
    open_task = tasks["open-task"]
    selected_iters: list[object | None] = []
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.workspace = tmp_path
    gui.selected_task = locked
    gui.task_store = FakeGtkTaskStore([])
    gui.summary_label = FakeGtkLabel()
    gui.theme = "dark"
    gui.tasks = []
    gui._task_agent_status = lambda _task: "□"
    gui._task_label = lambda task: task.name
    gui._refresh_task_row_styles = lambda: None
    gui._set_task_selection = lambda row_iter: selected_iters.append(row_iter)
    gui._tr = lambda key: {"tasks": "tasks"}[key]
    gui._task_is_external_active = lambda task: task.path == locked.path
    monkeypatch.setattr(
        gtk_ui_module,
        "discover_tasks",
        lambda _workspace, *, include_context_tokens=True: (
            [locked, open_task] if include_context_tokens is False else []
        ),
    )

    gui.refresh_tasks()

    assert gui.tasks == [locked, open_task]
    assert gui.summary_label.text == "2 tasks"
    assert gui.task_store.rows[0][2] == locked
    assert gui.task_store.rows[1][2] == open_task
    assert selected_iters == [1]


def test_gtk_refresh_tasks_clears_selection_when_all_tasks_locked(tmp_path: Path, monkeypatch) -> None:
    first_path = tmp_path / "tasks" / "first-task"
    second_path = tmp_path / "tasks" / "second-task"
    first_path.mkdir(parents=True)
    second_path.mkdir(parents=True)
    (first_path / "TASK_DESCRIPTION.md").write_text("# Description\n", encoding="utf-8")
    ensure_task_context_database(first_path)
    (second_path / "TASK_DESCRIPTION.md").write_text("# Description\n", encoding="utf-8")
    ensure_task_context_database(second_path)
    tasks = discover_tasks(tmp_path)
    selected_iters: list[object | None] = []
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.workspace = tmp_path
    gui.selected_task = tasks[0]
    gui.task_store = FakeGtkTaskStore([])
    gui.summary_label = FakeGtkLabel()
    gui.theme = "dark"
    gui.tasks = []
    gui._task_agent_status = lambda _task: "×"
    gui._task_label = lambda task: task.name
    gui._refresh_task_row_styles = lambda: None
    gui._set_task_selection = lambda row_iter: selected_iters.append(row_iter)
    gui._tr = lambda key: {"tasks": "tasks"}[key]
    gui._task_is_external_active = lambda _task: True
    monkeypatch.setattr(
        gtk_ui_module,
        "discover_tasks",
        lambda _workspace, *, include_context_tokens=True: tasks if include_context_tokens is False else [],
    )

    gui.refresh_tasks()

    assert selected_iters == [None]


def test_gtk_task_selection_rejects_external_active_task(tmp_path: Path) -> None:
    open_path = tmp_path / "tasks" / "open-task"
    locked_path = tmp_path / "tasks" / "locked-task"
    open_path.mkdir(parents=True)
    locked_path.mkdir(parents=True)
    (open_path / "TASK_DESCRIPTION.md").write_text("# Description\n", encoding="utf-8")
    ensure_task_context_database(open_path)
    (locked_path / "TASK_DESCRIPTION.md").write_text("# Description\n", encoding="utf-8")
    ensure_task_context_database(locked_path)
    tasks = {task.name: task for task in discover_tasks(tmp_path)}
    open_task = tasks["open-task"]
    locked_task = tasks["locked-task"]
    model = FakeGtkTaskStore([[None, "locked-task", locked_task]])
    selection = FakeGtkSelection(model, 0)
    fallbacks: list[object | None] = []
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui._updating_task_selection = False
    gui.selected_task = open_task
    gui._task_is_external_active = lambda task: task.path == locked_task.path
    gui._selectable_task_iter = lambda preferred_name: ("fallback", preferred_name)
    gui._set_task_selection = lambda row_iter: fallbacks.append(row_iter)
    gui._remember_current_console_tab = lambda: (_ for _ in ()).throw(AssertionError("locked task should not switch"))

    gui._on_task_selected(selection)  # type: ignore[arg-type]

    assert gui.selected_task == open_task
    assert fallbacks == [("fallback", "open-task")]


def test_gtk_require_task_rejects_external_active_task_without_dialog(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "locked-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.selected_task = summary
    gui._task_is_external_active = lambda _task: True

    assert gui._require_task(show_dialog=False) is None

    gui._task_is_external_active = lambda _task: False
    assert gui._require_task(show_dialog=False) == summary


def test_gtk_agent_model_and_effort_are_selected_per_agent() -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.default_codex_model = "gpt-5.5"
    gui.default_codex_reasoning = "medium"
    gui.default_claude_model = "sonnet"
    gui.default_claude_effort = "low"

    assert gui._agent_model("codex") == "gpt-5.5"
    assert gui._agent_reasoning_effort("codex") == "medium"
    assert gui._agent_model("claude") == "sonnet"
    assert gui._agent_reasoning_effort("claude") == "low"


def test_gtk_codex_model_refresh_replaces_stale_deferred_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task_path = tmp_path / "tasks" / "sample-task"
    task_path.mkdir(parents=True)
    summary = discover_tasks_with_context(task_path, tmp_path)
    callbacks: dict[int, object] = {}
    removed: list[int] = []

    def timeout_add(_delay: int, callback: object) -> int:
        source_id = len(callbacks) + 1
        callbacks[source_id] = callback
        return source_id

    monkeypatch.setattr(gtk_ui_module.GLib, "timeout_add", timeout_add)
    monkeypatch.setattr(gtk_ui_module.GLib, "source_remove", removed.append)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.codex_models_refresh_done = threading.Event()
    gui._pending_codex_model_launches = {}

    gui._switch_task_agent(
        summary,
        "codex",
        start_if_changed=True,
        activate=False,
        _transport_checked=True,
        _switch_confirmed=True,
    )
    first_callback = callbacks[1]
    gui._switch_task_agent(
        summary,
        "codex",
        start_if_changed=True,
        activate=False,
        _transport_checked=True,
        _switch_confirmed=True,
    )

    assert removed == [1]
    assert list(gui._pending_codex_model_launches.values())[0][1] == 2

    first_callback()  # type: ignore[operator]
    assert len(callbacks) == 2

    retried: list[dict[str, object]] = []
    gui._switch_task_agent = lambda *_args, **kwargs: retried.append(kwargs)  # type: ignore[method-assign]
    callbacks[2]()  # type: ignore[operator]

    assert retried == [
        {
            "start_if_changed": True,
            "activate": False,
            "_transport_checked": True,
            "_switch_confirmed": True,
            "_model_refresh_token": list(gui._pending_codex_model_launches.values())[0][0],
        }
    ]


def test_gtk_codex_model_refresh_does_not_downgrade_authoritative_catalog() -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    authoritative = AgentModelChoices(("gpt-live",), "cli", authoritative=True)
    gui.codex_models = authoritative
    gui._codex_models_lock = threading.Lock()

    gui._store_codex_models(AgentModelChoices(("gpt-cache",), "cache"))

    assert gui.codex_models is authoritative


def test_gtk_reset_agent_session_requires_confirmation(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    save_task_agent_session(summary, "codex", session_id="019feba2-e25e-76e1-9468-aa399758268f")

    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui._require_task = lambda: summary  # type: ignore[method-assign]
    gui._selected_agent = lambda: "codex"  # type: ignore[method-assign]
    gui._current_task_terminal_sessions = lambda selected_task: []  # type: ignore[method-assign]
    gui._confirm_agent_session_reset = lambda agent: False  # type: ignore[method-assign]
    gui._invalidate_task_session_marker_cache = lambda task=None: None  # type: ignore[method-assign]
    gui._update_codex_button_state = lambda: None  # type: ignore[method-assign]
    gui._refresh_task_row_styles = lambda: None  # type: ignore[method-assign]

    gui.reset_ai_agent_session()

    assert load_task_agent_session(summary, "codex").session_id == "019feba2-e25e-76e1-9468-aa399758268f"

    gui._confirm_agent_session_reset = lambda agent: True  # type: ignore[method-assign]

    gui.reset_ai_agent_session()

    assert load_task_agent_session(summary, "codex").session_id is None


def test_gtk_running_agent_ignores_exited_agent_terminal(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    session = TerminalSession(1, summary.path, "claude", object(), object(), exited=True)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {1: session}
    gui._current_task_terminal_sessions = lambda selected_task: [session]  # type: ignore[method-assign]

    assert gui._running_agent_session(summary) is None
    assert gui._running_agent_sessions() == []


def test_gtk_agent_button_style_ignores_exited_agent_terminal(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    session = TerminalSession(1, summary.path, "claude", object(), object(), exited=True)
    button = FakeGtkButton()
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.selected_task = summary
    gui.run_ai_agent_button = button
    gui.terminal_sessions = {1: session}
    gui._current_task_terminal_sessions = lambda selected_task: [session]  # type: ignore[method-assign]
    gui._update_ai_agent_button_label = lambda: None  # type: ignore[method-assign]
    gui._refresh_task_row_styles = lambda: None  # type: ignore[method-assign]

    gui._update_codex_button_state()

    assert "codex-running" not in button.style_context.classes


def test_gtk_close_console_session_clears_agent_state(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    page = FakeFrame()
    session = TerminalSession(1, summary.path, "claude", object(), page, busy=True, permission_pending=True)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {1: session}
    gui.last_active_terminal_by_task = {summary.path: session.session_id}
    gui.selected_task = None
    gui.console_notebook = type("Notebook", (), {"page_num": lambda self, page: -1})()
    gui._task_for_path = lambda task_path: summary  # type: ignore[method-assign]
    gui._update_codex_button_state = lambda: None  # type: ignore[method-assign]

    assert gui._close_console_session(session, confirm=False, ensure_default=False)

    assert session.session_id not in gui.terminal_sessions
    assert not session.permission_pending
    assert not session.busy
    assert session.exited
    assert page.destroyed
    assert summary.path not in gui.last_active_terminal_by_task


def test_gtk_close_console_session_terminates_terminal_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    page = FakeFrame()
    session = TerminalSession(1, summary.path, "codex", object(), page, child_pid=12345, run_id="run-1")
    killed: list[tuple[int, object]] = []
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {1: session}
    gui.last_active_terminal_by_task = {summary.path: session.session_id}
    gui.selected_task = None
    gui.console_notebook = type("Notebook", (), {"page_num": lambda self, page: -1})()
    gui._task_for_path = lambda task_path: summary  # type: ignore[method-assign]
    gui._update_codex_button_state = lambda: None  # type: ignore[method-assign]
    monkeypatch.setattr(gtk_ui_module.os, "kill", lambda pid, sig: killed.append((pid, sig)))

    assert gui._close_console_session(session, confirm=False, ensure_default=False)

    assert killed == [(12345, gtk_ui_module.signal.SIGTERM)]
    assert page.destroyed


def test_gtk_close_disposes_terminal_sessions_before_quit(monkeypatch: object, tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    terminal = FakeSignalTerminal()
    page = FakeFrame()
    session = TerminalSession(1, summary.path, "shell", terminal, page)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui._closing = False
    gui.task_actions_monitor = None
    gui.terminal_sessions = {session.session_id: session}
    gui.last_active_terminal_by_task = {summary.path: session.session_id}
    gui.selected_task = None
    gui.console_notebook = type("Notebook", (), {"page_num": lambda self, page: -1})()
    gui._save_settings = lambda: None  # type: ignore[method-assign]
    gui._task_for_path = lambda task_path: summary  # type: ignore[method-assign]
    gui._update_codex_button_state = lambda: None  # type: ignore[method-assign]
    gui.ai_debug_refresh_source_id = 101
    gui.agent_status_animation_source_id = 102
    removed_sources: list[int] = []
    main_quit_called = []
    monkeypatch.setattr(gtk_ui_module.GLib, "source_remove", lambda source_id: removed_sources.append(source_id))
    monkeypatch.setattr(gtk_ui_module.Gtk, "main_quit", lambda: main_quit_called.append(True))

    gui.close()

    assert removed_sources == [101, 102]
    assert gui.ai_debug_refresh_source_id is None
    assert gui.agent_status_animation_source_id is None
    assert session.session_id not in gui.terminal_sessions
    assert page.destroyed
    assert terminal.disconnected
    assert main_quit_called == [True]


def test_gtk_finish_task_session_discovery_skips_after_close(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui._closing = True
    gui.task_session_discovery = TaskSessionDiscoveryState(pending={summary.path})
    gui._task_for_path = lambda _task_path: (_ for _ in ()).throw(AssertionError("closed UI should not touch tasks"))

    assert not gui._finish_task_session_discovery(summary.path)
    assert gui.task_session_discovery.is_pending(summary)


def test_gtk_restores_saved_open_tasks_one_at_a_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    alpha_path = tmp_path / "tasks" / "alpha"
    beta_path = tmp_path / "tasks" / "beta"
    alpha_path.mkdir(parents=True)
    beta_path.mkdir(parents=True)
    ensure_task_context_database(alpha_path)
    ensure_task_context_database(beta_path)
    alpha, beta = discover_tasks(tmp_path)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.workspace = tmp_path
    gui.tasks = [alpha, beta]
    gui.default_agent = "codex"
    gui.restore_open_tasks = True
    gui.open_task_paths = {beta.path, alpha.path}
    gui._open_task_restore_queue = []
    gui._open_task_restore_source_id = None
    gui._open_task_restore_waiting_session_id = None
    gui.terminal_sessions = {}
    gui._task_for_path = lambda path: {alpha.path: alpha, beta.path: beta}[path]  # type: ignore[method-assign]
    gui._task_is_external_active = lambda _task: False  # type: ignore[method-assign]
    restored: list[tuple[str, str, bool]] = []

    def new_console(*_args: object, task: TaskSummary | None = None) -> int:
        assert task is not None
        session_id = len(gui.terminal_sessions) + 1
        gui.terminal_sessions[session_id] = TerminalSession(
            session_id,
            task.path,
            "shell",
            object(),
            object(),
        )
        return session_id

    def switch_task_agent(
        task: TaskSummary,
        agent: str,
        *,
        start_if_changed: bool,
        activate: bool = True,
    ) -> None:
        _ = start_if_changed
        restored.append((task.name, agent, activate))
        session_id = len(gui.terminal_sessions) + 1
        gui.terminal_sessions[session_id] = TerminalSession(
            session_id,
            task.path,
            agent,
            object(),
            object(),
        )

    gui.new_console = new_console  # type: ignore[method-assign]
    gui._switch_task_agent = switch_task_agent  # type: ignore[method-assign]
    timeout_callbacks: list[object] = []

    def timeout_add(_interval: int, callback: object) -> int:
        timeout_callbacks.append(callback)
        return 77

    monkeypatch.setattr(gtk_ui_module.GLib, "timeout_add", timeout_add)

    gui._schedule_open_task_restoration()

    assert gui._open_task_restore_source_id == 77
    assert not timeout_callbacks[0]()
    assert restored == [("alpha", "codex", False)]
    assert gui.terminal_sessions[1].kind == "shell"
    assert gui.terminal_sessions[2].kind == "codex"
    assert gui._open_task_restore_waiting_session_id == 2
    assert len(timeout_callbacks) == 1

    shell = gui.terminal_sessions[1]
    gui._on_terminal_spawn_ready(shell.terminal, 100, shell.session_id)

    assert gui._open_task_restore_waiting_session_id == 2
    assert len(timeout_callbacks) == 1

    first = gui.terminal_sessions[2]
    gui._on_terminal_spawn_ready(first.terminal, 101, first.session_id)

    assert first.child_pid == 101
    assert gui._open_task_restore_waiting_session_id is None
    assert len(timeout_callbacks) == 2
    assert not timeout_callbacks[1]()
    assert restored == [("alpha", "codex", False), ("beta", "codex", False)]
    assert gui.terminal_sessions[3].kind == "shell"
    assert gui.terminal_sessions[4].kind == "codex"
    assert gui._open_task_restore_waiting_session_id == 4

    second = gui.terminal_sessions[4]
    gui._on_terminal_spawn_ready(second.terminal, 102, second.session_id)

    assert second.child_pid == 102
    assert gui._open_task_restore_waiting_session_id is None
    assert len(timeout_callbacks) == 2
    assert gui._open_task_restore_source_id is None


def test_gtk_closing_waiting_terminal_continues_open_task_restoration(tmp_path: Path) -> None:
    task_path = tmp_path / "tasks" / "sample-task"
    task_path.mkdir(parents=True)
    summary = discover_tasks_with_context(task_path, tmp_path)
    session = TerminalSession(1, summary.path, "codex", object(), FakeFrame())
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui._closing = False
    gui._open_task_restore_waiting_session_id = session.session_id
    gui._open_task_restore_queue = [tmp_path / "tasks" / "next-task"]
    gui._open_task_restore_source_id = None
    scheduled: list[bool] = []
    gui._schedule_next_open_task_restoration = lambda: scheduled.append(True)  # type: ignore[method-assign]

    gui._finish_open_task_restore_wait(session)

    assert gui._open_task_restore_waiting_session_id is None
    assert scheduled == [True]


def test_gtk_restore_adds_shell_when_agent_started_before_callback(tmp_path: Path) -> None:
    task_path = tmp_path / "tasks" / "sample-task"
    task_path.mkdir(parents=True)
    summary = discover_tasks_with_context(task_path, tmp_path)
    agent = TerminalSession(1, summary.path, "codex", object(), object())
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.workspace = tmp_path
    gui.default_agent = "codex"
    gui._open_task_restore_queue = [summary.path]
    gui._open_task_restore_source_id = 77
    gui._open_task_restore_waiting_session_id = None
    gui.terminal_sessions = {agent.session_id: agent}
    gui._task_for_path = lambda _path: summary  # type: ignore[method-assign]
    gui._task_is_external_active = lambda _task: False  # type: ignore[method-assign]
    switches: list[bool] = []
    gui._switch_task_agent = lambda *_args, activate=True, **_kwargs: switches.append(activate)  # type: ignore[method-assign]
    started_shells: list[TaskSummary] = []
    gui.new_console = lambda *_args, task=None: started_shells.append(task) or 2  # type: ignore[method-assign]

    assert not gui._restore_next_open_task()

    assert started_shells == [summary]
    assert switches == [False]
    assert gui._open_task_restore_waiting_session_id == agent.session_id


def test_gtk_switch_task_agent_can_keep_background_agent_hidden(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task_path = tmp_path / "tasks" / "sample-task"
    task_path.mkdir(parents=True)
    summary = discover_tasks_with_context(task_path, tmp_path)
    agent = TerminalSession(1, summary.path, "codex", object(), object())
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {agent.session_id: agent}
    gui._invalidate_task_session_marker_cache = lambda _task: None  # type: ignore[method-assign]
    gui._update_codex_button_state = lambda: None  # type: ignore[method-assign]
    activated: list[int] = []
    gui._activate_terminal = activated.append  # type: ignore[method-assign]
    monkeypatch.setattr(gtk_ui_module, "save_task_agent_session", lambda *_args: None)

    gui._switch_task_agent(summary, "codex", start_if_changed=True, activate=False)

    assert activated == []


@pytest.mark.parametrize("session_id", [None, "saved-session"])
def test_gtk_switch_task_agent_restarts_exited_background_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_id: str | None,
) -> None:
    task_path = tmp_path / "tasks" / "sample-task"
    task_path.mkdir(parents=True)
    summary = discover_tasks_with_context(task_path, tmp_path)
    exited_agent = TerminalSession(1, summary.path, "codex", object(), object(), exited=True)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.workspace = tmp_path
    gui.terminal_sessions = {exited_agent.session_id: exited_agent}
    gui.default_codex_model = ""
    gui.default_codex_reasoning = ""
    gui.default_claude_model = ""
    gui.default_claude_effort = ""
    gui.language = "en"
    gui.inject_task_context_prompt = False
    gui.system_prompt = ""
    gui.model_system_prompts = {}
    gui.codex_animations_enabled = False
    gui.claude_animations_enabled = False
    gui.mcp_enabled_groups = []
    gui.mcp_trusted = False
    gui.limited_bash_output_tokens = 1
    gui.limited_bash_head_tokens = 1
    gui.limited_bash_tail_tokens = 1
    gui.limited_bash_heartbeat_seconds = 1
    gui.limited_bash_heartbeat_tokens = 1
    gui.codex_message_transport = type(
        "FakeTransport",
        (),
        {
            "remote_url": "unix:///tmp/agent-workspace.sock",
            "open_terminal": lambda self, run_id, callback: "unix:///tmp/terminal.sock",
        },
    )()
    gui._ensure_agent_installed = lambda _agent: True  # type: ignore[method-assign]
    gui._update_codex_button_state = lambda: None  # type: ignore[method-assign]
    activated: list[int] = []
    gui._activate_terminal = activated.append  # type: ignore[method-assign]
    started: list[dict[str, object]] = []
    gui._start_terminal = lambda **kwargs: started.append(kwargs) or 2  # type: ignore[method-assign]
    launch = type(
        "Launch",
        (),
        {
            "command": ["codex"],
            "session_state": type("SessionState", (), {"session_id": session_id})(),
            "model_settings": type("ModelSettings", (), {"model": ""})(),
        },
    )()
    monkeypatch.setattr(gtk_ui_module, "prepare_ai_agent_launch_command", lambda *_args, **_kwargs: launch)
    monkeypatch.setattr(gtk_ui_module, "ai_agent_environment", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(gtk_ui_module, "new_agent_session_id", lambda: "run-1")

    gui._switch_task_agent(summary, "codex", start_if_changed=True, activate=False)

    assert len(started) == 1
    assert started[0]["kind"] == "codex"
    assert started[0]["cwd"] == task_path
    assert started[0]["agent_session_id"] is None
    assert started[0]["expected_agent_session_id"] == session_id
    assert started[0]["agent_transport_url"] == "unix:///tmp/terminal.sock"
    assert activated == []


def test_gtk_codex_transport_failure_releases_all_pending_switches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_path = tmp_path / "tasks" / "first"
    second_path = tmp_path / "tasks" / "second"
    first_path.mkdir(parents=True)
    second_path.mkdir(parents=True)
    ensure_task_context_database(first_path)
    ensure_task_context_database(second_path)
    tasks = {task.name: task for task in discover_tasks(tmp_path)}
    first = tasks["first"]
    second = tasks["second"]
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.tasks = [first, second]
    gui._closing = False
    gui.codex_transport_start_pending = False
    gui.pending_codex_switches = []

    class FailingTransport:
        last_error = "app-server unavailable"

        def start(self) -> bool:
            return False

    gui.codex_message_transport = FailingTransport()  # type: ignore[assignment]
    statuses: list[str] = []
    gui._set_status_message = statuses.append  # type: ignore[method-assign]
    switches: list[tuple[str, bool, bool]] = []
    gui._switch_task_agent = (  # type: ignore[method-assign]
        lambda task, _agent, *, _transport_checked=False, _switch_confirmed=False, **_kwargs:
        switches.append((task.name, _transport_checked, _switch_confirmed))
    )
    workers: list[object] = []

    class DeferredThread:
        def __init__(self, *, target: object, **_kwargs: object) -> None:
            workers.append(target)

        def start(self) -> None:
            return

    monkeypatch.setattr(gtk_ui_module.threading, "Thread", DeferredThread)
    monkeypatch.setattr(
        gtk_ui_module.GLib,
        "idle_add",
        lambda callback, *args: callback(*args),
    )

    gui._start_codex_transport_then_switch(
        first,
        start_if_changed=True,
        activate=False,
        switch_confirmed=False,
    )
    gui._start_codex_transport_then_switch(
        second,
        start_if_changed=True,
        activate=True,
        switch_confirmed=True,
    )
    assert len(workers) == 1
    workers[0]()  # type: ignore[operator]

    assert not gui.codex_transport_start_pending
    assert gui.pending_codex_switches == []
    assert switches == [("first", True, False), ("second", True, True)]
    assert statuses == [
        "Codex app-server unavailable; diff feedback delivery is disabled: "
        "app-server unavailable"
    ]


def test_gtk_start_terminal_does_not_activate_background_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected_path = tmp_path / "tasks" / "selected"
    background_path = tmp_path / "tasks" / "background"
    selected_path.mkdir(parents=True)
    background_path.mkdir(parents=True)
    ensure_task_context_database(selected_path)
    ensure_task_context_database(background_path)
    tasks = {task.name: task for task in discover_tasks(tmp_path)}

    class FakeTerminal:
        def set_scrollback_lines(self, _lines: int) -> None:
            return

        def add_events(self, _events: object) -> None:
            return

        def connect(self, _signal: str, _callback: object) -> None:
            return

        def spawn_async(self, *_args: object) -> None:
            return

    terminals: list[FakeTerminal] = []

    def terminal_factory() -> FakeTerminal:
        terminal = FakeTerminal()
        terminals.append(terminal)
        return terminal

    monkeypatch.setattr(gtk_ui_module.Vte, "Terminal", terminal_factory)
    monkeypatch.setattr(gtk_ui_module, "_new_terminal_page", lambda _terminal, child: child)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.next_terminal_id = 1
    gui.terminal_sessions = {}
    gui.selected_task = tasks["selected"]
    gui._configure_terminal_rendering = lambda _terminal: None  # type: ignore[method-assign]
    gui._apply_terminal_theme = lambda _terminal: None  # type: ignore[method-assign]
    gui._profile_widget = lambda *_args: None  # type: ignore[method-assign]
    gui._renumber_terminal_tabs = lambda _task: None  # type: ignore[method-assign]
    activated: list[int] = []
    gui._activate_terminal = activated.append  # type: ignore[method-assign]

    background_id = gui._start_terminal(
        tasks["background"],
        ["/bin/true"],
        background_path,
        {},
        "shell",
    )
    selected_id = gui._start_terminal(
        tasks["selected"],
        ["/bin/true"],
        selected_path,
        {},
        "shell",
    )

    assert terminals
    assert background_id in gui.terminal_sessions
    assert selected_id in gui.terminal_sessions
    assert activated == [selected_id]


def test_gtk_terminal_page_uses_vte_adjustment_without_scrolled_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeStyleContext:
        def __init__(self) -> None:
            self.classes: list[str] = []

        def add_class(self, name: str) -> None:
            self.classes.append(name)

    class FakeBox:
        def __init__(self, *, orientation: object, spacing: int) -> None:
            self.orientation = orientation
            self.spacing = spacing
            self.style_context = FakeStyleContext()
            self.children: list[tuple[object, bool, bool, int]] = []

        def get_style_context(self) -> FakeStyleContext:
            return self.style_context

        def pack_start(self, child: object, expand: bool, fill: bool, padding: int) -> None:
            self.children.append((child, expand, fill, padding))

    class FakeScrollbar:
        def __init__(self, *, orientation: object, adjustment: object) -> None:
            self.orientation = orientation
            self.adjustment = adjustment

    adjustment = object()
    terminal = type("Terminal", (), {"get_vadjustment": lambda self: adjustment})()
    terminal_child = object()
    monkeypatch.setattr(gtk_ui_module.Gtk, "Box", FakeBox)
    monkeypatch.setattr(gtk_ui_module.Gtk, "Scrollbar", FakeScrollbar)

    page = gtk_ui_module._new_terminal_page(terminal, terminal_child)

    assert page.orientation == Gtk.Orientation.HORIZONTAL
    assert page.spacing == 0
    assert page.style_context.classes == ["terminal-page"]
    scrollbar = page.children[1][0]
    assert isinstance(scrollbar, FakeScrollbar)
    assert scrollbar.orientation == Gtk.Orientation.VERTICAL
    assert scrollbar.adjustment is adjustment
    assert page.children == [
        (terminal_child, True, True, 0),
        (scrollbar, False, True, 0),
    ]


def test_gtk_close_task_sessions_releases_open_task_restore_wait(tmp_path: Path) -> None:
    task_path = tmp_path / "tasks" / "sample-task"
    task_path.mkdir(parents=True)
    summary = discover_tasks_with_context(task_path, tmp_path)
    page = FakeFrame()
    session = TerminalSession(1, summary.path, "codex", object(), page)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {session.session_id: session}
    gui.console_notebook = type("Notebook", (), {"page_num": lambda self, _page: -1})()
    released: list[TerminalSession] = []
    gui._finish_open_task_restore_wait = lambda value: released.append(value)  # type: ignore[method-assign]
    gui._forget_open_task_if_closed = lambda _task: None  # type: ignore[method-assign]
    gui._update_codex_button_state = lambda: None  # type: ignore[method-assign]

    gui._close_sessions_for_task(summary)

    assert released == [session]
    assert page.destroyed
    assert gui.terminal_sessions == {}


@pytest.mark.parametrize("exit_status", [0, 256])
def test_gtk_codex_failed_exit_preserves_open_task(tmp_path: Path, exit_status: int) -> None:
    task_path = tmp_path / "tasks" / "sample-task"
    task_path.mkdir(parents=True)
    summary = discover_tasks_with_context(task_path, tmp_path)
    session = TerminalSession(1, summary.path, "codex", object(), FakeFrame(), run_id="run-1")
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.open_task_paths = {summary.path}
    gui.terminal_sessions = {session.session_id: session}
    gui._task_for_path = mock.Mock(return_value=summary)
    gui._save_settings = mock.Mock()
    gui._detach_hidden_exited_agent_terminal_pages = mock.Mock()
    gui._update_codex_button_state = mock.Mock()
    gui._refresh_task_row_style_for_task = mock.Mock()

    gui._on_terminal_child_exited(session.terminal, exit_status)

    assert session.exited
    assert (summary.path in gui.open_task_paths) == bool(exit_status)
    assert gui._save_settings.call_count == (0 if exit_status else 1)


def test_gtk_codex_failed_resume_preserves_open_task(tmp_path: Path) -> None:
    task_path = tmp_path / "tasks" / "sample-task"
    task_path.mkdir(parents=True)
    summary = discover_tasks_with_context(task_path, tmp_path)
    session = TerminalSession(1, summary.path, "codex", object(), FakeFrame(), run_id="run-1")
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.open_task_paths = {summary.path}
    gui.terminal_sessions = {session.session_id: session}
    gui.last_active_terminal_by_task = {}
    gui.selected_task = None
    gui.console_notebook = mock.Mock()
    gui.console_notebook.page_num.return_value = -1
    gui._task_for_path = mock.Mock(return_value=summary)
    gui._save_settings = mock.Mock()
    gui._tr = mock.Mock(return_value="Restore failed for {task}")
    gui._set_status_message = mock.Mock()
    gui._update_codex_button_state = mock.Mock()
    gui._refresh_task_row_style_for_task = mock.Mock()

    gui._handle_agent_restore_failed(session)

    assert gui.open_task_paths == {summary.path}
    assert not gui.terminal_sessions
    gui._save_settings.assert_not_called()


def test_gtk_open_task_tracking_persists_agent_terminal_state(tmp_path: Path) -> None:
    task_path = tmp_path / "tasks" / "sample-task"
    task_path.mkdir(parents=True)
    summary = discover_tasks_with_context(task_path, tmp_path)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui._closing = False
    gui.open_task_paths = set()
    gui.terminal_sessions = {}
    saves: list[set[Path]] = []
    gui._save_settings = lambda: saves.append(set(gui.open_task_paths))  # type: ignore[method-assign]

    gui._remember_open_task(summary)

    assert gui.open_task_paths == {summary.path}
    session = TerminalSession(1, summary.path, "codex", object(), object(), run_id="run-1")
    gui.terminal_sessions[session.session_id] = session
    gui._forget_open_task_if_closed(summary)
    assert gui.open_task_paths == {summary.path}

    session.exited = True
    gui._forget_open_task_if_closed(summary)

    assert gui.open_task_paths == set()
    assert saves == [{summary.path}, set()]


def test_gtk_terminal_context_menu_reference_released_on_deactivate() -> None:
    class FakeMenu:
        def __init__(self) -> None:
            self.callbacks: dict[str, object] = {}

        def connect(self, signal_name: str, callback: object) -> None:
            self.callbacks[signal_name] = callback

    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.active_terminal_context_menus = []
    menu = FakeMenu()

    gui._hold_terminal_context_menu(menu)  # type: ignore[arg-type]

    assert gui.active_terminal_context_menus == [menu]

    menu.callbacks["deactivate"]()

    assert gui.active_terminal_context_menus == []


def test_shell_copy_never_sends_keys_and_prefers_vte_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    terminal = mock.Mock()
    terminal._workspace_copy_token = "a" * 32
    terminal.get_has_selection.return_value = True
    native = mock.Mock()
    monkeypatch.setattr(gtk_ui_module, "_copy_terminal_selection", native)
    with mock.patch.object(gtk_ui_module.socket, "socket") as factory:
        gui._copy_shell_selection(terminal)
        native.assert_called_once_with(terminal)
        factory.assert_not_called()
        terminal.get_has_selection.return_value = False
        sender = factory.return_value.__enter__.return_value
        gui._copy_shell_selection(terminal)
        sender.setblocking.assert_called_once_with(False)
        sender.sendto.assert_called_once_with(b"copy", "\0workspace-copy-" + "a" * 32)
        native.assert_called_once_with(terminal)
        sender.sendto.side_effect = ConnectionRefusedError()
        gui._copy_shell_selection(terminal)
        assert native.call_count == 2
    terminal.feed_child.assert_not_called()
    terminal.get_window_title.assert_not_called()


def test_gtk_terminal_context_menu_copy_runs_after_popup_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    task = Path("/tmp/task")
    terminal = object()
    session = TerminalSession(1, task, "shell", terminal, object())
    idle_calls: list[tuple[object, tuple[object, ...]]] = []
    copied: list[object] = []
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {session.session_id: session}
    monkeypatch.setattr(gtk_ui_module.GLib, "idle_add", lambda callback, *args: idle_calls.append((callback, args)) or 77)
    monkeypatch.setattr(gtk_ui_module, "_copy_terminal_selection", lambda selected: copied.append(selected))

    gui._schedule_terminal_menu_action(terminal, "copy")  # type: ignore[arg-type]

    assert copied == []
    callback, args = idle_calls[0]
    assert callback(*args) is False
    assert copied == [terminal]


def test_gtk_terminal_context_menu_copy_ignores_closed_session(monkeypatch: pytest.MonkeyPatch) -> None:
    task = Path("/tmp/task")
    terminal = object()
    session = TerminalSession(1, task, "shell", terminal, object(), exited=True)
    copied: list[object] = []
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {session.session_id: session}
    monkeypatch.setattr(gtk_ui_module, "_copy_terminal_selection", lambda selected: copied.append(selected))

    assert gui._run_terminal_menu_action(terminal, "copy") is False  # type: ignore[arg-type]

    assert copied == []


def test_gtk_save_settings_persists_mcp_options(monkeypatch: object, tmp_path: Path) -> None:
    saved: list[dict[str, object]] = []
    monkeypatch.setattr(gtk_ui_module, "save_agent_workspace_settings", lambda settings: saved.append(settings))
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.text_font_size = 13
    gui.button_font_size = 12
    gui.theme = "dark"
    gui.language = "en"
    gui.default_agent = "codex"
    gui.default_codex_model = "gpt-5.5"
    gui.default_codex_reasoning = "medium"
    gui.default_claude_model = "sonnet"
    gui.default_claude_effort = "medium"
    gui.codex_animations_enabled = False
    gui.claude_animations_enabled = False
    gui.limited_bash_output_tokens = 2000
    gui.limited_bash_head_tokens = 2000
    gui.limited_bash_tail_tokens = 3000
    gui.limited_bash_heartbeat_seconds = 15
    gui.limited_bash_heartbeat_tokens = 700
    gui.system_prompt = "Use workspace policy."
    gui.inject_task_context_prompt = True
    gui.mcp_enabled_groups = ("search", "python")
    gui.mcp_trusted = True
    gui.task_dictionary_auto_discovery = True
    gui.task_dictionary_min_occurrences = 2
    gui.task_dictionary_min_saving = 12
    gui.task_dictionary_min_term_length = 5
    gui.task_dictionary_max_term_words = 3
    gui.task_dictionary_strip_articles = True
    gui.task_dictionary_preview_text = "Agent Workspace"
    gui.last_window_width = 1200
    gui.last_window_height = 800
    gui.last_window_x = 10
    gui.last_window_y = 20
    gui.main_split_ratio = 0.4
    gui.details_split_ratio = 0.6
    gui.actions_split_ratio = 0.3
    gui.workspace = tmp_path
    gui.recent_workspaces = [str(tmp_path)]

    gui._save_settings()

    assert saved[0]["mcp_enabled_groups"] == [
        "search",
        "python",
        "task_context",
        "task_actions",
        "commit_messages",
        "validation",
    ]
    assert saved[0]["mcp_trusted"] is True
    assert saved[0]["limited_bash_head_tokens"] == 2000
    assert saved[0]["limited_bash_tail_tokens"] == 3000
    assert saved[0]["limited_bash_heartbeat_seconds"] == 15
    assert saved[0]["limited_bash_heartbeat_tokens"] == 700


def test_gtk_mcp_trust_toggle_confirm_applies_requested_state() -> None:
    check = FakeCheckButton(active=True)
    applied: list[bool] = []

    confirmed = _apply_mcp_trusted_check_toggle(
        check,
        False,
        lambda: True,
        lambda: False,
        applied.append,
    )

    assert confirmed is True
    assert check.get_active() is True
    assert applied == [True]


def test_gtk_mcp_trust_toggle_confirm_reverts_rejected_state_without_apply() -> None:
    check = FakeCheckButton(active=False)
    applied: list[bool] = []

    confirmed = _apply_mcp_trusted_check_toggle(
        check,
        True,
        lambda: False,
        lambda: False,
        applied.append,
    )

    assert confirmed is True
    assert check.get_active() is True
    assert applied == []


def test_gtk_mcp_trust_toggle_apply_failure_reverts_requested_state() -> None:
    check = FakeCheckButton(active=False)

    def fail_apply(_trusted: bool) -> None:
        raise OSError("cannot write config")

    with pytest.raises(OSError, match="cannot write config"):
        _apply_mcp_trusted_check_toggle(
            check,
            True,
            lambda: False,
            lambda: True,
            fail_apply,
        )

    assert check.get_active() is True


def test_gtk_console_notebook_switch_remembers_active_task_terminal(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    page = object()
    session = TerminalSession(7, summary.path, "shell", object(), page)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {session.session_id: session}
    gui.last_active_terminal_by_task = {}
    gui._refreshing_console_tabs = False

    gui._on_console_notebook_switch_page(object(), page, 0)  # type: ignore[arg-type]

    assert gui.last_active_terminal_by_task == {summary.path: session.session_id}


def test_gtk_console_notebook_refresh_switch_does_not_replace_active_task_terminal(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    page = object()
    session = TerminalSession(7, summary.path, "codex", object(), page)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {session.session_id: session}
    gui.last_active_terminal_by_task = {summary.path: 3}
    gui._refreshing_console_tabs = True

    gui._on_console_notebook_switch_page(object(), page, 0)  # type: ignore[arg-type]

    assert gui.last_active_terminal_by_task == {summary.path: 3}


def test_gtk_console_notebook_switch_deactivates_agent_terminal_mouse(tmp_path: Path) -> None:
    class FakeAgentMouse:
        def __init__(self) -> None:
            self.deactivate_count = 0

        def deactivate(self) -> None:
            self.deactivate_count += 1

    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    codex_page = object()
    claude_page = object()
    shell_page = object()
    codex_mouse = FakeAgentMouse()
    claude_mouse = FakeAgentMouse()
    codex_session = TerminalSession(
        7,
        summary.path,
        "codex",
        object(),  # type: ignore[arg-type]
        codex_page,  # type: ignore[arg-type]
        terminal_mouse=codex_mouse,  # type: ignore[arg-type]
    )
    claude_session = TerminalSession(
        9,
        summary.path,
        "claude",
        object(),  # type: ignore[arg-type]
        claude_page,  # type: ignore[arg-type]
        terminal_mouse=claude_mouse,  # type: ignore[arg-type]
    )
    shell_session = TerminalSession(8, summary.path, "shell", object(), shell_page)  # type: ignore[arg-type]
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {
        codex_session.session_id: codex_session,
        claude_session.session_id: claude_session,
        shell_session.session_id: shell_session,
    }
    gui.last_active_terminal_by_task = {}
    gui._refreshing_console_tabs = False
    gui.last_active_console_page_by_task = {}

    gui._on_console_notebook_switch_page(object(), codex_page, 0)  # type: ignore[arg-type]

    assert codex_mouse.deactivate_count == 0
    assert claude_mouse.deactivate_count == 1

    gui._on_console_notebook_switch_page(object(), shell_page, 1)  # type: ignore[arg-type]

    assert codex_mouse.deactivate_count == 1
    assert claude_mouse.deactivate_count == 2

    gui._on_console_notebook_switch_page(object(), codex_page, 0)  # type: ignore[arg-type]

    assert codex_mouse.deactivate_count == 1
    assert claude_mouse.deactivate_count == 3


def test_gtk_remember_current_console_tab_uses_visible_page_for_task(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    pages = [object(), object()]
    session = TerminalSession(8, summary.path, "shell", object(), pages[1])
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {session.session_id: session}
    gui.last_active_terminal_by_task = {}
    gui.console_notebook = FakeGtkConsoleNotebook(pages, current_page=1)

    gui._remember_current_console_tab()

    assert gui.last_active_terminal_by_task == {summary.path: session.session_id}


def test_gtk_activate_visible_terminal_can_restore_without_replacing_memory(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    page = object()
    terminal = type("Terminal", (), {"grab_focus": lambda self: None})()
    session = TerminalSession(8, summary.path, "shell", terminal, page)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {session.session_id: session}
    gui.last_active_terminal_by_task = {summary.path: 3}
    gui.console_notebook = FakeGtkConsoleNotebook([page], current_page=0)

    gui._activate_visible_terminal(session.session_id, remember=False)

    assert gui.console_notebook.get_current_page() == 0
    assert gui.last_active_terminal_by_task == {summary.path: 3}


def test_gtk_task_action_uses_new_console_when_active_shell_is_busy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    busy_page = object()
    new_page = object()
    busy_session = TerminalSession(1, summary.path, "shell", FakeGtkTerminal(), busy_page, busy=True)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {busy_session.session_id: busy_session}
    gui.console_notebook = FakeGtkConsoleNotebook([busy_page], current_page=0)
    scheduled: list[tuple[int, object, tuple[object, ...]]] = []

    def timeout_add(delay_ms: int, callback: object, *args: object) -> int:
        scheduled.append((delay_ms, callback, args))
        return 1

    def new_console(*, task: TaskSummary) -> int:
        new_session = TerminalSession(2, task.path, "shell", FakeGtkTerminal(), new_page)
        gui.terminal_sessions[new_session.session_id] = new_session
        return new_session.session_id

    monkeypatch.setattr(gtk_ui_module.GLib, "timeout_add", timeout_add)
    gui.new_console = new_console  # type: ignore[method-assign]

    gui._send_command_to_task_terminal(summary, "printf ok")

    assert busy_session.busy is True
    assert gui.terminal_sessions[2].busy is True
    assert gui.terminal_sessions[2].task_command_send_pending is True
    assert scheduled and scheduled[0][0] == 250


def test_gtk_shell_session_running_child_marks_shell_busy(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    session = TerminalSession(7, summary.path, "shell", object(), object(), child_pid=100)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {session.session_id: session}
    gui._process_has_live_descendant = lambda pid: pid == 100  # type: ignore[method-assign]

    gui._refresh_task_shell_busy_states(summary)

    assert session.busy is True


def test_gtk_task_action_reuses_shell_when_no_process_child_is_running(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    page = object()
    terminal = FakeGtkTerminal()
    session = TerminalSession(
        3,
        summary.path,
        "shell",
        terminal,
        page,
        busy=True,
        child_pid=200,
    )
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {session.session_id: session}
    gui.console_notebook = FakeGtkConsoleNotebook([page], current_page=0)
    activated: list[int] = []
    scheduled: list[tuple[int, object, tuple[object, ...]]] = []

    def timeout_add(delay_ms: int, callback: object, *args: object) -> int:
        scheduled.append((delay_ms, callback, args))
        return 1

    monkeypatch.setattr(gtk_ui_module.GLib, "timeout_add", timeout_add)
    gui._activate_terminal = lambda session_id: activated.append(session_id)  # type: ignore[method-assign]
    gui._process_has_live_descendant = lambda pid: False  # type: ignore[method-assign]

    gui._send_command_to_task_terminal(summary, "printf ok")

    assert activated == [session.session_id]
    assert session.busy is True
    assert session.task_command_send_pending is True
    assert scheduled and scheduled[0][0] == 50


def test_gtk_parse_proc_stat_handles_process_names_with_spaces() -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)

    assert gui._parse_proc_stat("123 (bash worker) S 45 1 1 0") == (123, "S", 45)


def test_gtk_refresh_console_tabs_restores_last_focused_tab_per_task(tmp_path: Path) -> None:
    task_one = tmp_path / "tasks" / "one"
    task_two = tmp_path / "tasks" / "two"
    task_one.mkdir(parents=True)
    task_two.mkdir(parents=True)
    (task_one / "TASK_DESCRIPTION.md").write_text("# Description\n", encoding="utf-8")
    ensure_task_context_database(task_one)
    (task_two / "TASK_DESCRIPTION.md").write_text("# Description\n", encoding="utf-8")
    ensure_task_context_database(task_two)
    tasks = {task.name: task for task in discover_tasks(tmp_path)}
    summary_one = tasks["one"]
    summary_two = tasks["two"]

    class Terminal:
        def __init__(self) -> None:
            self.focused = False

        def grab_focus(self) -> None:
            self.focused = True

    task_one_agent_page = object()
    task_one_shell_page = object()
    task_two_shell_page = object()
    task_one_agent = TerminalSession(1, summary_one.path, "codex", Terminal(), task_one_agent_page)
    task_one_shell = TerminalSession(2, summary_one.path, "shell", Terminal(), task_one_shell_page)
    task_two_shell = TerminalSession(3, summary_two.path, "shell", Terminal(), task_two_shell_page)

    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {
        task_one_agent.session_id: task_one_agent,
        task_one_shell.session_id: task_one_shell,
        task_two_shell.session_id: task_two_shell,
    }
    gui.last_active_terminal_by_task = {}
    gui._refreshing_console_tabs = False
    gui.console_notebook = FakeGtkConsoleNotebook([task_one_agent_page, task_one_shell_page], current_page=1)
    gui._renumber_terminal_tabs = lambda _task: None
    gui._update_codex_button_state = lambda: None

    def show_terminal_tab(session: TerminalSession, *, renumber: bool = True) -> None:
        if gui.console_notebook.page_num(session.page) >= 0:
            return
        if session.kind in {"codex", "claude"}:
            gui.console_notebook.insert_page(session.page, None, 0)
        else:
            gui.console_notebook.append_page(session.page, None)

    gui._show_terminal_tab = show_terminal_tab

    gui._remember_current_console_tab()
    gui._refresh_console_tabs_for_task(summary_two)
    gui._remember_current_console_tab()
    gui._refresh_console_tabs_for_task(summary_one)

    assert gui.console_notebook.pages == [task_one_agent_page, task_one_shell_page]
    assert gui.console_notebook.get_current_page() == 1
    assert task_one_shell.terminal.focused
    assert gui.last_active_terminal_by_task == {
        summary_one.path: task_one_shell.session_id,
        summary_two.path: task_two_shell.session_id,
    }


def test_gtk_task_selection_remembers_current_tab_before_switching(tmp_path: Path) -> None:
    task_one = tmp_path / "tasks" / "one"
    task_two = tmp_path / "tasks" / "two"
    task_one.mkdir(parents=True)
    task_two.mkdir(parents=True)
    (task_one / "TASK_DESCRIPTION.md").write_text("# Description\n", encoding="utf-8")
    ensure_task_context_database(task_one)
    (task_two / "TASK_DESCRIPTION.md").write_text("# Description\n", encoding="utf-8")
    ensure_task_context_database(task_two)
    tasks = {task.name: task for task in discover_tasks(tmp_path)}
    summary_one = tasks["one"]
    summary_two = tasks["two"]

    class Terminal:
        def __init__(self) -> None:
            self.focused = False

        def grab_focus(self) -> None:
            self.focused = True

    task_one_agent_page = object()
    task_one_shell_page = object()
    task_two_shell_page = object()
    task_one_agent = TerminalSession(1, summary_one.path, "codex", Terminal(), task_one_agent_page)
    task_one_shell = TerminalSession(2, summary_one.path, "shell", Terminal(), task_one_shell_page)
    task_two_shell = TerminalSession(3, summary_two.path, "shell", Terminal(), task_two_shell_page)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.workspace = tmp_path
    gui.language = "en"
    gui.default_agent = "codex"
    gui._updating_task_selection = False
    gui.selected_task = summary_one
    gui.description_view = object()
    gui.context_view = object()
    gui.terminal_sessions = {
        task_one_agent.session_id: task_one_agent,
        task_one_shell.session_id: task_one_shell,
        task_two_shell.session_id: task_two_shell,
    }
    gui.last_active_terminal_by_task = {}
    gui._refreshing_console_tabs = False
    gui.console_notebook = FakeGtkConsoleNotebook([task_one_agent_page, task_one_shell_page], current_page=1)
    gui.ai_agent_page = task_one_agent_page
    gui.ai_agent_terminal_box = None
    gui._ensure_ai_agent_console_page = lambda: None
    gui._clear_ai_agent_terminal_page = lambda: None
    gui._task_is_external_active = lambda _task: False
    gui._leave_detail_edit_mode = lambda _view: None
    gui._set_markdown = lambda _view, _text: None
    gui._details_tab_active = lambda: False
    gui._reset_actions = lambda: None
    gui._watch_task_actions = lambda _task: None
    gui._load_task_artifacts = lambda _task: (_ for _ in ()).throw(AssertionError("inactive artifacts tab should not load"))
    gui._artifacts_tab_active = lambda: False
    artifact_events: list[str] = []
    gui.artifact_store = type("ArtifactStore", (), {"clear": lambda self: artifact_events.append("store")})()
    gui._load_task_action_buttons = lambda: None
    gui._set_selected_agent = lambda _agent: None
    gui._renumber_terminal_tabs = lambda _task: None
    gui._actions_tab_active = lambda: False
    gui._update_codex_button_state = lambda: None

    def show_terminal_tab(session: TerminalSession, *, renumber: bool = True) -> None:
        if gui.console_notebook.page_num(session.page) >= 0:
            return
        if session.kind in {"codex", "claude"}:
            gui.console_notebook.insert_page(session.page, None, 0)
        else:
            gui.console_notebook.append_page(session.page, None)

    gui._show_terminal_tab = show_terminal_tab
    selection = FakeGtkSelection(FakeGtkTaskStore([[None, "two", summary_two]]), 0)

    gui._on_task_selected(selection)  # type: ignore[arg-type]

    assert gui.selected_task == summary_two
    assert gui.console_notebook.pages == [task_one_agent_page, task_two_shell_page]
    assert gui.console_notebook.get_current_page() == 1
    assert task_two_shell.terminal.focused
    assert gui.last_active_terminal_by_task == {summary_one.path: task_one_shell.session_id}
    assert artifact_events == ["store"]


def test_gtk_task_selection_refreshes_details_only_when_details_tab_is_active(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    selection = FakeGtkSelection(FakeGtkTaskStore([[None, "sample-task", summary]]), 0)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.workspace = tmp_path
    gui.language = "en"
    gui.default_agent = "codex"
    gui._updating_task_selection = False
    gui.selected_task = None
    gui.terminal_sessions = {}
    gui.last_active_terminal_by_task = {}
    gui._refreshing_console_tabs = False
    gui.console_notebook = FakeGtkConsoleNotebook([])
    gui.ai_agent_page = object()
    gui.ai_agent_terminal_box = None
    gui._ensure_ai_agent_console_page = lambda: None
    gui._clear_ai_agent_terminal_page = lambda: None
    gui._task_is_external_active = lambda _task: False
    gui._remember_current_console_tab = lambda: None
    gui._reset_actions = lambda: None
    gui._watch_task_actions = lambda _task: None
    gui._artifacts_tab_active = lambda: False
    gui.artifact_store = type("ArtifactStore", (), {"clear": lambda self: None})()
    gui._load_task_action_buttons = lambda: None
    gui._set_selected_agent = lambda _agent: None
    gui._renumber_terminal_tabs = lambda _task: None
    gui._refresh_console_tabs_for_task = lambda _task: None
    gui._actions_tab_active = lambda: False
    gui._update_codex_button_state = lambda: None
    gui._show_terminal_tab = lambda _session, renumber=True: None
    calls: list[str] = []
    gui._refresh_selected_task_details = lambda leave_edit=False: calls.append(f"details:{leave_edit}")  # type: ignore[method-assign]

    gui._details_tab_active = lambda: False
    gui._on_task_selected(selection)  # type: ignore[arg-type]

    assert calls == []

    gui._details_tab_active = lambda: True
    gui._on_task_selected(selection)  # type: ignore[arg-type]

    assert calls == ["details:True"]


def test_gtk_task_context_journal_renders_goal_first(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    set_slot(task, "findings", "Finding body")
    set_slot(task, "goal", "Goal body")
    summary = discover_tasks_with_context(task, tmp_path)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.selected_task = summary
    gui.language = "en"
    gui.task_context_encoded_check = FakeGtkCheckButton(False)
    gui.context_view = object()
    gui._refresh_task_context_label_filter = lambda _entries: None
    rendered: list[str] = []
    gui._set_markdown = lambda _view, text: rendered.append(text)

    gui._render_task_context_details()

    assert rendered
    assert rendered[0].index("| Goal") < rendered[0].index("| Findings")
    assert "Goal body" in rendered[0]
    assert "Finding body" in rendered[0]


def test_gtk_main_notebook_switch_loads_artifacts_lazily(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.selected_task = summary
    gui.actions_page = object()
    gui.artifacts_page = object()
    calls: list[tuple[str, TaskSummary]] = []
    gui._load_task_artifacts = lambda task: calls.append(("load", task))
    gui._load_task_action_buttons = lambda: calls.append(("actions", summary))
    gui._ensure_default_console_for_selected_task = lambda: calls.append(("console", summary))

    gui._on_main_notebook_switch_page(object(), gui.artifacts_page, 1)  # type: ignore[arg-type]

    assert calls == [("load", summary)]


def test_gtk_main_notebook_switch_refreshes_details_tab(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.selected_task = summary
    gui.actions_page = object()
    gui.details_page = object()
    gui.artifacts_page = object()
    calls: list[str] = []
    gui._load_task_action_buttons = lambda: calls.append("actions")
    gui._ensure_default_console_for_selected_task = lambda: calls.append("console")
    gui._restore_last_console_page_for_selected_task = lambda: calls.append("restore")
    gui._load_task_artifacts = lambda _task: calls.append("artifacts")
    gui._refresh_selected_task_details = lambda: calls.append("details")

    gui._on_main_notebook_switch_page(object(), gui.details_page, 1)  # type: ignore[arg-type]

    assert calls == ["details"]


def test_gtk_main_notebook_restores_actions_console_tab_after_details(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    page = object()
    session = TerminalSession(9, summary.path, "shell", object(), page)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.selected_task = summary
    gui.actions_page = object()
    gui.details_page = object()
    gui.artifacts_page = object()
    gui.active_main_page = gui.actions_page
    gui.terminal_sessions = {session.session_id: session}
    gui.last_active_terminal_by_task = {}
    gui.console_notebook = FakeGtkConsoleNotebook([page], current_page=0)
    calls: list[tuple[str, int | None]] = []
    gui._load_task_action_buttons = lambda: calls.append(("actions", None))
    gui._ensure_default_console_for_selected_task = lambda: calls.append(("console", None))
    gui._load_task_artifacts = lambda _task: calls.append(("artifacts", None))
    gui._activate_visible_terminal = lambda session_id, *, remember: calls.append(("restore", session_id))
    gui._refresh_selected_task_details = lambda: None

    gui._on_main_notebook_switch_page(object(), gui.details_page, 1)  # type: ignore[arg-type]
    gui._on_main_notebook_switch_page(object(), gui.actions_page, 0)  # type: ignore[arg-type]

    assert gui.last_active_terminal_by_task == {summary.path: session.session_id}
    assert calls == [("actions", None), ("console", None), ("restore", session.session_id)]


def test_gtk_main_notebook_restores_ai_agent_tab_after_details(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    ai_page = object()
    shell_page = object()
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.selected_task = summary
    gui.actions_page = object()
    gui.details_page = object()
    gui.artifacts_page = object()
    gui.active_main_page = gui.actions_page
    gui.ai_agent_page = ai_page
    gui.terminal_sessions = {}
    gui.last_active_terminal_by_task = {summary.path: 12}
    gui.last_active_console_page_by_task = {}
    gui.console_notebook = FakeGtkConsoleNotebook([ai_page, shell_page], current_page=0)
    calls: list[str] = []
    gui._load_task_action_buttons = lambda: calls.append("actions")
    gui._ensure_default_console_for_selected_task = lambda: calls.append("console")
    gui._load_task_artifacts = lambda _task: calls.append("artifacts")
    gui._activate_visible_terminal = lambda _session_id, *, remember: calls.append("restore")
    gui._refresh_selected_task_details = lambda: None

    gui._on_main_notebook_switch_page(object(), gui.details_page, 1)  # type: ignore[arg-type]
    gui.console_notebook.set_current_page(1)
    gui._on_main_notebook_switch_page(object(), gui.actions_page, 0)  # type: ignore[arg-type]

    assert gui.console_notebook.get_current_page() == 0
    assert gui.last_active_console_page_by_task == {summary.path: "ai-agent"}
    assert calls == ["actions", "console"]


def test_gtk_initial_default_console_keeps_ai_agent_tab_active(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    ai_page = object()
    shell_page = object()
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.selected_task = summary
    gui.ai_agent_page = ai_page
    gui.console_notebook = FakeGtkConsoleNotebook([ai_page, shell_page], current_page=0)
    gui.last_active_terminal_by_task = {}
    gui.last_active_console_page_by_task = {}
    gui._current_task_terminal_sessions = lambda _task: []  # type: ignore[method-assign]

    def new_console(*_args: object, task: TaskSummary | None = None) -> int:
        gui.console_notebook.set_current_page(1)
        gui.last_active_terminal_by_task[summary.path] = 42
        return 42

    gui.new_console = new_console  # type: ignore[method-assign]

    gui._ensure_default_console_for_selected_task()

    assert gui.console_notebook.get_current_page() == 0
    assert gui.last_active_console_page_by_task == {summary.path: "ai-agent"}


def test_gtk_default_console_does_not_override_saved_shell_tab(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    ai_page = object()
    shell_page = object()
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.selected_task = summary
    gui.ai_agent_page = ai_page
    gui.console_notebook = FakeGtkConsoleNotebook([ai_page, shell_page], current_page=0)
    gui.last_active_terminal_by_task = {summary.path: 41}
    gui.last_active_console_page_by_task = {summary.path: "session:41"}
    gui._current_task_terminal_sessions = lambda _task: []  # type: ignore[method-assign]

    def new_console(*_args: object, task: TaskSummary | None = None) -> int:
        gui.console_notebook.set_current_page(1)
        return 42

    gui.new_console = new_console  # type: ignore[method-assign]

    gui._ensure_default_console_for_selected_task()

    assert gui.console_notebook.get_current_page() == 1
    assert gui.last_active_console_page_by_task == {summary.path: "session:41"}


def test_gtk_terminal_text_tail_reads_recent_text() -> None:
    terminal = FakeGtkTextTerminal("a" * 5000 + "requires approval")

    tail = gtk_terminal_text_tail(terminal)

    assert len(tail) == 4000
    assert tail.endswith("requires approval")


def test_gtk_theme_colors_cover_widget_css_keys() -> None:
    source = Path(gtk_ui_module.__file__).read_text(encoding="utf-8")
    required = set(re.findall(r"colors\['([^']+)'\]", source))

    assert required <= set(gtk_theme_colors("dark"))
    assert required <= set(gtk_theme_colors("light"))


def test_gtk_ui_uses_system_cursor_theme_instead_of_pixbuf_workaround() -> None:
    source = Path(gtk_ui_module.__file__).read_text(encoding="utf-8")

    assert "GdkPixbuf" not in source
    assert "new_from_pixbuf" not in source
    assert "set_cursor(cursor)" not in source


def test_gtk_dark_terminal_palette_uses_readable_blue() -> None:
    palette = gtk_terminal_palette("dark")

    assert len(palette) == 16
    assert palette[4] == "#7aa2f7"
    assert "#0000ff" not in palette


def test_gtk_terminal_session_sort_key_keeps_agents_first() -> None:
    entries = [("shell", 1), ("claude", 4), ("codex", 3), ("shell", 2)]

    assert sorted(entries, key=lambda item: gtk_terminal_session_sort_key(item[0], item[1])) == [
        ("codex", 3),
        ("claude", 4),
        ("shell", 1),
        ("shell", 2),
    ]


def test_gtk_terminal_tab_label_numbers_shells_only() -> None:
    assert gtk_terminal_tab_label("codex", 0) == "AI agent"
    assert gtk_terminal_tab_label("claude", 0) == "AI agent"
    assert gtk_terminal_tab_label("shell", 1) == "shell 1"
    assert gtk_terminal_tab_label("shell", 2) == "shell 2"
    assert gtk_terminal_tab_label("codex", 0, language="ru") == "ИИ агент"
    assert gtk_terminal_tab_label("shell", 1, language="ru") == "терминал 1"


def test_gtk_notebook_empty_tab_area_excludes_existing_tabs() -> None:
    notebook = FakeGtkNotebook([FakeGtkTabWidget(0, 0, 80, 28), FakeGtkTabWidget(80, 0, 90, 28)])

    assert gtk_notebook_event_in_empty_tab_area(notebook, FakeGtkNotebookEvent(220, 12))  # type: ignore[arg-type]
    assert not gtk_notebook_event_in_empty_tab_area(notebook, FakeGtkNotebookEvent(40, 12))  # type: ignore[arg-type]
    assert not gtk_notebook_event_in_empty_tab_area(notebook, FakeGtkNotebookEvent(220, 80))  # type: ignore[arg-type]


def test_gtk_terminal_clipboard_shortcut_requires_ctrl_shift() -> None:
    from gi.repository import Gdk

    ctrl_shift = int(Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK)
    ctrl = int(Gdk.ModifierType.CONTROL_MASK)

    assert gtk_terminal_clipboard_shortcut(Gdk.KEY_c, ctrl_shift) == "copy"
    assert gtk_terminal_clipboard_shortcut(Gdk.KEY_C, ctrl_shift) == "copy"
    assert gtk_terminal_clipboard_shortcut(Gdk.KEY_v, ctrl_shift) == "paste"
    assert gtk_terminal_clipboard_shortcut(Gdk.KEY_V, ctrl_shift) == "paste"
    assert gtk_terminal_clipboard_shortcut(Gdk.KEY_Cyrillic_es, ctrl_shift) == "copy"
    assert gtk_terminal_clipboard_shortcut(Gdk.KEY_Cyrillic_em, ctrl_shift) == "paste"
    assert gtk_terminal_clipboard_shortcut(Gdk.KEY_x, ctrl_shift, hardware_keycode=54) == "copy"
    assert gtk_terminal_clipboard_shortcut(Gdk.KEY_x, ctrl_shift, hardware_keycode=55) == "paste"
    assert gtk_terminal_clipboard_shortcut(Gdk.KEY_c, ctrl) is None
    assert gtk_terminal_clipboard_shortcut(Gdk.KEY_x, ctrl_shift) is None


def test_gtk_copy_terminal_selection_uses_vte_text_copy() -> None:
    terminal = FakeGtkCopyTerminal()

    gtk_copy_terminal_selection(terminal)  # type: ignore[arg-type]

    assert terminal.focused
    assert terminal.formatted_copies == 1
    assert terminal.plain_copies == 0


def test_gtk_copy_terminal_selection_falls_back_to_plain_copy() -> None:
    terminal = FakeGtkCopyTerminal(formatted_supported=False)

    gtk_copy_terminal_selection(terminal)  # type: ignore[arg-type]

    assert terminal.focused
    assert terminal.formatted_copies == 0
    assert terminal.plain_copies == 1


def test_gtk_copy_terminal_selection_falls_back_to_primary_selection(monkeypatch) -> None:
    terminal = FakeGtkCopyTerminal(has_selection=False, text="visible terminal output")
    copied: list[str] = []
    monkeypatch.setattr(gtk_terminal_ui_module, "clipboard_text", lambda _selection: "Claude selection")
    monkeypatch.setattr(gtk_terminal_ui_module, "set_clipboard_text", copied.append)

    gtk_copy_terminal_selection(terminal)  # type: ignore[arg-type]

    assert terminal.focused
    assert terminal.formatted_copies == 1
    assert terminal.plain_copies == 0
    assert copied == ["Claude selection"]


def test_gtk_copy_terminal_selection_ignores_empty_primary_selection(monkeypatch) -> None:
    terminal = FakeGtkCopyTerminal(has_selection=False, text="visible terminal output")
    copied: list[str] = []
    monkeypatch.setattr(gtk_terminal_ui_module, "clipboard_text", lambda _selection: "\n")
    monkeypatch.setattr(gtk_terminal_ui_module, "set_clipboard_text", copied.append)

    gtk_copy_terminal_selection(terminal)  # type: ignore[arg-type]

    assert terminal.focused
    assert terminal.formatted_copies == 1
    assert terminal.plain_copies == 0
    assert copied == []


def test_gtk_task_row_style_highlights_codex_tasks() -> None:
    from gi.repository import Pango

    assert gtk_task_row_style(False, False, False, "dark") == (
        "",
        False,
        "",
        False,
        int(Pango.Weight.NORMAL),
        False,
    )
    assert gtk_task_row_style(False, True, False, "dark") == (
        "",
        False,
        "",
        False,
        int(Pango.Weight.NORMAL),
        False,
    )
    assert gtk_task_row_style(False, False, True, "dark") == (
        "#34383d",
        True,
        "#a8b0ba",
        True,
        int(Pango.Weight.NORMAL),
        True,
    )
    assert gtk_task_row_style(True, True, True, "dark") == (
        "#26384d",
        True,
        "#ffffff",
        True,
        int(Pango.Weight.BOLD),
        True,
    )


@pytest.mark.parametrize(
    ("language", "reply_language"), [("en", "English"), ("ru", "Russian"), ("uk", "Ukrainian")]
)
def test_gtk_codex_prompt_includes_selected_language(
    tmp_path: Path, language: str, reply_language: str
) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)

    message = gtk_codex_task_context_message(summary, tmp_path, language)

    assert f"Reply to the user in {reply_language}." in message


def test_gtk_translates_agent_and_manual_labels() -> None:
    assert GTK_TRANSLATIONS["ru"]["run_ai_agent"] == "Запустить ИИ агента"
    assert GTK_TRANSLATIONS["ru"]["ai_agent_running"] == "ИИ агент запущен"
    assert GTK_TRANSLATIONS["ru"]["restore_ai_agent_session"] == "Восстановить сессию ИИ агента"
    assert GTK_TRANSLATIONS["ru"]["reset_ai_agent_session"] == "Сбросить сессию"
    assert GTK_TRANSLATIONS["ru"]["default_agent"] == "ИИ агент по умолчанию"
    assert GTK_TRANSLATIONS["ru"]["default_claude_model"] == "Модель Claude"
    assert GTK_TRANSLATIONS["ru"]["default_codex_model"] == "Модель Codex"
    assert GTK_TRANSLATIONS["ru"]["system_prompt"] == "Системный промпт"
    assert GTK_TRANSLATIONS["ru"]["claude_model_system_prompt"] == "Промпт модели Claude"
    assert GTK_TRANSLATIONS["ru"]["codex_model_system_prompt"] == "Промпт модели Codex"
    assert GTK_TRANSLATIONS["ru"]["settings_updates"] == "Обновления"
    assert GTK_TRANSLATIONS["ru"]["settings_check_updates"] == "Проверить доступные обновления"
    assert GTK_TRANSLATIONS["ru"]["settings_apply_update"] == "Обновить"
    assert GTK_TRANSLATIONS["ru"]["settings_update_running"] == "Обновление Agent Workspace..."
    assert GTK_TRANSLATIONS["ru"]["settings_update_confirm_title"] == "Обновить Agent Workspace?"
    assert "закроется" in GTK_TRANSLATIONS["ru"]["settings_update_confirm_body"]
    assert GTK_TRANSLATIONS["ru"]["settings_mcp_trust_confirm_title"] == "Доверять MCP-утилитам Agent Workspace?"
    assert "перезапустите" in GTK_TRANSLATIONS["ru"]["settings_mcp_trust_confirm_body"]
    assert GTK_TRANSLATIONS["ru"]["settings_mcp_trust_confirm_button"] == "Доверять MCP"
    assert GTK_TRANSLATIONS["ru"]["settings_mcp_trust_disable_confirm_title"] == (
        "Перестать доверять MCP-утилитам Agent Workspace?"
    )
    assert "старые настройки доверия MCP" in GTK_TRANSLATIONS["ru"]["settings_mcp_trust_disable_confirm_body"]
    assert GTK_TRANSLATIONS["ru"]["settings_mcp_trust_disable_confirm_button"] == "Убрать доверие MCP"
    assert GTK_TRANSLATIONS["ru"]["codex_animations_enabled"] == "Анимации Codex"
    assert GTK_TRANSLATIONS["ru"]["claude_animations_enabled"] == "Анимации Claude"
    assert GTK_TRANSLATIONS["ru"]["limited_bash_output_tokens"] == "Лимит вывода Bash, токены"
    assert GTK_TRANSLATIONS["ru"]["limited_bash_head_tokens"] == "Бюджет начала Bash, токены"
    assert GTK_TRANSLATIONS["ru"]["limited_bash_tail_tokens"] == "Бюджет конца Bash, токены"
    assert GTK_TRANSLATIONS["ru"]["limited_bash_heartbeat_seconds"] == "Интервал heartbeat Bash, секунды"
    assert GTK_TRANSLATIONS["ru"]["limited_bash_heartbeat_tokens"] == "Бюджет heartbeat Bash, токены"
    assert GTK_TRANSLATIONS["ru"]["settings_gtk_breadcrumbs_enable"] == "Писать GTK breadcrumbs в crash log"
    assert GTK_TRANSLATIONS["ru"]["settings_restore_open_tasks_enabled"] == "Да, восстанавливать"
    assert GTK_TRANSLATIONS["ru"]["ok"] == "ОК"
    assert GTK_TRANSLATIONS["ru"]["ai_debug_tab"] == "ИИ дебаг"
    assert GTK_TRANSLATIONS["ru"]["ai_debug_column_tool"] == "Инструмент"
    assert GTK_TRANSLATIONS["ru"]["context_view_encoded"] == "Закодировано"
    assert GTK_TRANSLATIONS["ru"]["settings_dictionary_preview_text"] == "Текст для проверки"
    assert GTK_TRANSLATIONS["uk"]["ok"] == "ОК"
    assert "закроет текущую сессию" in GTK_TRANSLATIONS["ru"]["confirm_switch_agent_body"]
    assert "ссылка на продолжение" in GTK_TRANSLATIONS["ru"]["confirm_delete_saved_agent_session_body"]
    assert "ссылка на продолжение сессии будет удалена" in GTK_TRANSLATIONS["ru"]["confirm_reset_agent_session_body"]
    assert GTK_TRANSLATIONS["ru"]["confirm_reset_agent_session_button"] == "Сбросить сессию"
    assert "остановит локальные процессы" in GTK_TRANSLATIONS["ru"]["confirm_close_running_agents_body"]
    assert "Предлагаемая команда установки" in GTK_TRANSLATIONS["ru"]["install_agent_body"]
    assert GTK_TRANSLATIONS["ru"]["delete_artifacts"] == "Удалить артефакты"
    assert GTK_TRANSLATIONS["ru"]["open_containing_folder"] == "Открыть содержащую папку"
    assert GTK_TRANSLATIONS["ru"]["open_workspace_dialog"] == "Открыть workspace"
    assert GTK_TRANSLATIONS["ru"]["create_workspace_dialog"] == "Создать workspace"
    assert GTK_TRANSLATIONS["ru"]["workspace_switch_failed"] == "Не удалось переключить workspace"
    assert GTK_TRANSLATIONS["ru"]["other_artifacts"] == "Другие артефакты"
    assert GTK_TRANSLATIONS["ru"]["updated"] == "Обновлено"
    assert GTK_TRANSLATIONS["uk"]["manual_usage_section"] == "Основи"
    assert GTK_TRANSLATIONS["uk"]["manual_status_section"] == "Статуси в колонці ШІ"
    assert GTK_TRANSLATIONS["ru"]["manual_status_label_waiting"] == "Ожидает"
    assert GTK_TRANSLATIONS["ru"]["manual_status_label_prompt"] == "Активен"
    assert GTK_TRANSLATIONS["ru"]["manual_status_label_tool"] == "Работа"
    assert GTK_TRANSLATIONS["ru"]["manual_status_label_interrupted"] == "Прервано"
    assert GTK_TRANSLATIONS["uk"]["task_agent_status_column"] == "ШІ"
    assert GTK_TRANSLATIONS["uk"]["ai_debug_tab"] == "ШІ дебаг"
    assert GTK_TRANSLATIONS["uk"]["settings_dictionary_preview_text"] == "Текст для перевірки"
    assert GTK_TRANSLATIONS["uk"]["run_ai_agent"] == "Запустити ШІ агента"
    assert GTK_TRANSLATIONS["uk"]["manual_label_reset"] == "Скидання"
    assert "workspace розбитий на задачі" in GTK_TRANSLATIONS["uk"]["manual_usage_concept"]
    assert "контексті поточної задачі" in GTK_TRANSLATIONS["uk"]["manual_usage_agent"]
    assert "Shift" in GTK_TRANSLATIONS["uk"]["manual_usage_copy"]
    assert "TASK_ACTIONS.json" in GTK_TRANSLATIONS["uk"]["manual_usage_actions"]


def test_gtk_manual_status_entries_cover_harness_status_icons() -> None:
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui._tr = lambda key: GTK_TRANSLATIONS["ru"][key]  # type: ignore[method-assign]

    assert [entry[0] for entry in gui._manual_status_entries()] == ["●", "Ⅱ", "□", "▸", "◆", "○", "×"]


def test_agent_workspace_string_json_files_are_package_resources() -> None:
    for filename in (
        "gtk_language_catalog.json",
        "gtk_translation_catalog.json",
        "gtk_ui_catalog.json",
        "tk_catalog.json",
        "workspace_catalog.json",
    ):
        content = localization_catalog_text(filename)
        assert isinstance(json.loads(content), dict)


def test_gtk_svg_open_command_prefers_browser(monkeypatch: object, tmp_path: Path) -> None:
    path = tmp_path / "flow.svg"
    monkeypatch.setenv("BROWSER", "firefox --new-tab")  # type: ignore[attr-defined]

    assert gtk_svg_open_command(path) == ["firefox", "--new-tab", str(path)]


def test_gtk_svg_open_command_uses_browser_before_xdg_open(monkeypatch: object, tmp_path: Path) -> None:
    path = tmp_path / "flow.svg"
    monkeypatch.delenv("BROWSER", raising=False)  # type: ignore[attr-defined]

    def fake_which(executable: str) -> str | None:
        if executable in {"firefox", "xdg-open"}:
            return f"/usr/bin/{executable}"
        return None

    monkeypatch.setattr(
        "agent_tools.agent_workspace.components.gtk_desktop.src.gtk_open.shutil.which",
        fake_which,
    )

    assert gtk_svg_open_command(path) == ["/usr/bin/firefox", str(path)]


def test_gtk_open_text_file_prefers_editor(monkeypatch: object, tmp_path: Path) -> None:
    path = tmp_path / "TASK_ACTIONS.json"
    calls: list[list[str]] = []
    monkeypatch.setenv("EDITOR", "nano --wait")  # type: ignore[attr-defined]
    monkeypatch.setattr(gtk_open_module.subprocess, "Popen", lambda command: calls.append(command))  # type: ignore[attr-defined]

    gtk_open_module.open_text_file(path)

    assert calls == [["nano", "--wait", str(path)]]


def test_gtk_agent_workspace_icon_is_packaged() -> None:
    icon_path = gtk_agent_workspace_icon_path()

    assert icon_path.name == "agent-workspace.svg"
    assert icon_path.is_file()


def test_gtk_agent_workspace_runtime_icon_falls_back_to_packaged_icon(monkeypatch: object, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)  # type: ignore[attr-defined]

    assert gtk_agent_workspace_runtime_icon_path() == gtk_agent_workspace_icon_path()


def test_gtk_markdown_tags_are_configured() -> None:
    from gi.repository import Gtk

    gui = object.__new__(WorkspaceGtkGui)
    gui.text_font_size = 13
    buffer = Gtk.TextBuffer()

    gui._ensure_markdown_tags(buffer)

    assert buffer.get_tag_table().lookup("h1") is not None
    assert buffer.get_tag_table().lookup("list") is not None
    assert buffer.get_tag_table().lookup("table") is not None


def test_gtk_claude_restore_failure_clears_missing_session(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    save_task_agent_session(summary, "claude", session_id="71ca3372-3c10-4501-ad2a-145c5b9305de")
    page = FakeFrame()
    terminal = FakeGtkTextTerminal(
        "No conversation found with session ID: 71ca3372-3c10-4501-ad2a-145c5b9305de"
    )
    session = TerminalSession(1, summary.path, "claude", terminal, page, busy=True, permission_pending=True)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {1: session}
    gui.last_active_terminal_by_task = {summary.path: session.session_id}
    gui.selected_task = summary
    gui.console_notebook = type("Notebook", (), {"page_num": lambda self, page: -1})()
    gui._task_for_path = lambda task_path: summary  # type: ignore[method-assign]
    gui._tr = lambda key: GTK_TRANSLATIONS["ru"][key]  # type: ignore[method-assign]
    gui._set_status_message = lambda message: setattr(gui, "status_message", message)  # type: ignore[method-assign]
    gui._update_codex_button_state = lambda: None  # type: ignore[method-assign]
    gui._refresh_task_row_styles = lambda: None  # type: ignore[method-assign]

    assert not gui._check_agent_restore_output(session.session_id, time.monotonic() + 10)

    assert session.session_id not in gui.terminal_sessions
    assert page.destroyed
    assert load_task_agent_session(summary, "claude").session_id is None
    assert "Не удалось восстановить сохраненную сессию Claude Code" in gui.status_message


def test_gtk_agent_restore_output_check_preserves_missing_session(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    save_task_agent_session(summary, "codex", session_id="71ca3372-3c10-4501-ad2a-145c5b9305de")
    page = FakeFrame()
    terminal = FakeGtkTextTerminal(
        "No conversation found with session ID: 71ca3372-3c10-4501-ad2a-145c5b9305de"
    )
    session = TerminalSession(1, summary.path, "codex", terminal, page)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {1: session}
    gui.last_active_terminal_by_task = {summary.path: session.session_id}
    gui.selected_task = summary
    gui.console_notebook = type("Notebook", (), {"page_num": lambda self, page: -1})()
    gui._task_for_path = lambda task_path: summary  # type: ignore[method-assign]
    gui._tr = lambda key: GTK_TRANSLATIONS["ru"][key]  # type: ignore[method-assign]
    gui._set_status_message = lambda message: setattr(gui, "status_message", message)  # type: ignore[method-assign]
    gui._update_codex_button_state = lambda: None  # type: ignore[method-assign]
    gui._refresh_task_row_styles = lambda: None  # type: ignore[method-assign]

    assert not gui._check_agent_restore_output(session.session_id, time.monotonic() + 10)

    assert session.session_id not in gui.terminal_sessions
    assert page.destroyed
    assert load_task_agent_session(summary, "codex").session_id == "71ca3372-3c10-4501-ad2a-145c5b9305de"


def test_gtk_agent_restore_output_check_ignores_permission_prompt(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    page = FakeFrame()
    terminal = FakeGtkTextTerminal("Allow this command to run? [y/N]")
    session = TerminalSession(1, summary.path, "codex", terminal, page, busy=True)
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.terminal_sessions = {1: session}
    gui._refresh_task_row_styles = lambda: pytest.fail("permission prompt should not refresh rows")  # type: ignore[method-assign]

    assert gui._check_agent_restore_output(session.session_id, time.monotonic() + 10)

    assert session.busy
    assert not session.permission_pending


@pytest.mark.parametrize("resume", [False, True])
def test_gtk_remote_terminal_binds_only_its_confirmed_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resume: bool,
) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    session = TerminalSession(
        1,
        summary.path,
        "codex",
        FakeGtkTextTerminal(""),
        FakeFrame(),
        run_id="run-1",
        agent_transport_url="unix:///tmp/agent-workspace.sock",
        started_at=123.0,
        session_reconciliation_attempted=True,
    )
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.workspace = tmp_path
    gui._closing = False
    gui.terminal_sessions = {session.session_id: session}
    gui._task_for_path = lambda _task_path: summary  # type: ignore[method-assign]
    gui._run_gtk_breadcrumb = lambda _label, callback, *args: callback(*args)  # type: ignore[method-assign]
    invalidated: list[TaskSummary] = []
    gui._invalidate_task_session_marker_cache = lambda task=None: invalidated.append(task)  # type: ignore[method-assign]
    gui._update_codex_button_state = lambda: None  # type: ignore[method-assign]
    calls: list[tuple[str, str, float | None, bool]] = []
    thread_id = "019feba2-e25e-76e1-9468-aa399758268f"
    if resume:
        save_task_agent_session(summary, "codex", session_id=thread_id)
        session.expected_agent_session_id = thread_id
    approval = mock.Mock(thread_id=thread_id)
    gui.codex_message_transport = mock.Mock(
        pending_approvals=lambda: (mock.Mock(thread_id="another-thread"), approval),
    )
    gui._publish_codex_approval_event = mock.Mock()

    class ImmediateThread:
        def __init__(self, *, target: object, args: tuple[object, ...], daemon: bool) -> None:
            self.target = target
            self.args = args
            self.daemon = daemon

        def start(self) -> None:
            self.target(*self.args)

    def reconcile(
        _task: TaskSummary,
        _workspace: Path,
        agent: str,
        run_id: str,
        *,
        started_after: float | None = None,
        use_saved_session: bool = True,
    ) -> str:
        calls.append((agent, run_id, started_after, use_saved_session))
        return thread_id

    monkeypatch.setattr(gtk_ui_module.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(gtk_ui_module.GLib, "idle_add", lambda callback, *args: callback(*args))
    monkeypatch.setattr(gtk_ui_module, "reconcile_task_agent_run_session", reconcile)

    gui._start_agent_session_reconciliation(session)
    assert not calls
    assert not gui._bind_codex_terminal_thread("other-run", "thread/start", thread_id)
    assert session.agent_session_id is None
    if resume:
        gui._handle_agent_restore_failed = mock.Mock()
        assert not gui._bind_codex_terminal_thread(
            "run-1", "thread/resume", "019feba2-e25e-76e1-9468-aa3997582690",
        )
        gui._handle_agent_restore_failed.assert_called_once_with(session)
        assert load_task_agent_session(summary, "codex").session_id == thread_id
        assert session.agent_session_id is None
    method = "thread/resume" if resume else "thread/start"
    assert not gui._bind_codex_terminal_thread("run-1", method, thread_id)
    assert not calls
    assert not session.session_reconciliation_pending
    assert session.session_reconciliation_attempted
    assert session.session_reconciled
    assert session.agent_session_id == thread_id
    assert load_task_agent_run_session_id(summary, "run-1") == thread_id
    assert invalidated == [summary]
    gui._publish_codex_approval_event.assert_called_once_with("requested", approval)


def test_gtk_agent_session_reconciliation_bounds_failed_scans(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = tmp_path / "tasks" / "sample-task"
    task.mkdir(parents=True)
    summary = discover_tasks_with_context(task, tmp_path)
    session = TerminalSession(
        1,
        summary.path,
        "codex",
        FakeGtkTextTerminal("Codex ready"),
        FakeFrame(),
        run_id="run-1",
        started_at=123.0,
    )
    gui = WorkspaceGtkGui.__new__(WorkspaceGtkGui)
    gui.workspace = tmp_path
    gui.tasks = [summary]
    gui.terminal_sessions = {session.session_id: session}
    gui._task_for_path = lambda _task_path: summary  # type: ignore[method-assign]
    gui._run_gtk_breadcrumb = lambda _label, callback, *args: callback(*args)  # type: ignore[method-assign]
    calls: list[str] = []

    class ImmediateThread:
        def __init__(self, *, target: object, args: tuple[object, ...], daemon: bool) -> None:
            self.target = target
            self.args = args
            self.daemon = daemon

        def start(self) -> None:
            self.target(*self.args)

    def reconcile(*_args: object, **_kwargs: object) -> None:
        calls.append("scan")
        return None

    monkeypatch.setattr(gtk_ui_module.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(gtk_ui_module.GLib, "idle_add", lambda callback, *args: callback(*args))
    monkeypatch.setattr(gtk_ui_module, "reconcile_task_agent_run_session", reconcile)
    monkeypatch.setattr(gtk_ui_module.time, "sleep", lambda _seconds: None)

    assert gui._check_agent_restore_output(session.session_id, time.monotonic() + 10)
    assert gui._check_agent_restore_output(session.session_id, time.monotonic() + 10)

    assert calls == ["scan"] * gtk_ui_module.AGENT_SESSION_RECONCILIATION_MAX_ATTEMPTS
    assert session.session_reconciliation_attempted
    assert not session.session_reconciled
