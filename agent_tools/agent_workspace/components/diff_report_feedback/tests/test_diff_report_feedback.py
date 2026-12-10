from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from unittest import mock

import pytest

from agent_tools.agent_workspace.components.test_support.src.helpers import *
from agent_tools.agent_workspace.components.diff_report_feedback.api import start_diff_report_feedback_server
from agent_tools.agent_workspace.components.diff_report_feedback.api import ReviewFeedbackDelivery
from agent_tools.agent_workspace.components.diff_report_feedback.src import (
    review_feedback as review_feedback_module,
)
from agent_tools.agent_workspace.components.diff_report_feedback.src import (
    server as server_module,
)


def _wait_until(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    assert predicate()


@pytest.mark.parametrize("raises", [False, True])
def test_review_feedback_database_connection_is_always_closed(
    tmp_path: Path,
    raises: bool,
) -> None:
    class FakeConnection:
        def __init__(self) -> None:
            self.exited = False
            self.closed = False

        def __enter__(self) -> "FakeConnection":
            return self

        def __exit__(self, *_args: object) -> None:
            self.exited = True

        def close(self) -> None:
            self.closed = True

    connection = FakeConnection()
    with mock.patch.object(
        review_feedback_module.sqlite3,
        "connect",
        return_value=connection,
    ) as connect:
        if raises:
            with pytest.raises(RuntimeError, match="test failure"):
                with review_feedback_module._open_database(tmp_path / "review.sqlite3"):
                    raise RuntimeError("test failure")
        else:
            with review_feedback_module._open_database(tmp_path / "review.sqlite3") as opened:
                assert opened is connection

    connect.assert_called_once_with(tmp_path / "review.sqlite3", timeout=5)
    assert connection.exited is True
    assert connection.closed is True


def test_review_feedback_database_commits_and_rolls_back_transactions(tmp_path: Path) -> None:
    database = tmp_path / "review.sqlite3"
    with review_feedback_module._open_database(database) as connection:
        connection.execute("CREATE TABLE entries (value INTEGER NOT NULL)")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("INSERT INTO entries VALUES (1)")
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        connection.execute("SELECT 1")

    with pytest.raises(RuntimeError, match="rollback"):
        with review_feedback_module._open_database(database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT INTO entries VALUES (2)")
            raise RuntimeError("rollback")
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        connection.execute("SELECT 1")

    verification = sqlite3.connect(database)
    try:
        assert verification.execute("SELECT value FROM entries").fetchall() == [(1,)]
    finally:
        verification.close()


def test_review_feedback_database_closes_when_transaction_exit_fails(
    tmp_path: Path,
) -> None:
    class FailingConnection:
        def __init__(self) -> None:
            self.closed = False

        def __enter__(self) -> "FailingConnection":
            return self

        def __exit__(self, *_args: object) -> None:
            raise sqlite3.OperationalError("commit failed")

        def close(self) -> None:
            self.closed = True

    connection = FailingConnection()
    with mock.patch.object(
        review_feedback_module.sqlite3,
        "connect",
        return_value=connection,
    ):
        with pytest.raises(sqlite3.OperationalError, match="commit failed"):
            with review_feedback_module._open_database(tmp_path / "review.sqlite3"):
                pass

    assert connection.closed is True


def test_diff_report_feedback_server_handshake_and_drawio_write(tmp_path: Path) -> None:
    handle = start_diff_report_feedback_server(tmp_path, port=0)
    try:
        assert handle.server.daemon_threads is True
        handshake = _json_get(f"{handle.base_url}/api/v1/handshake")

        assert handshake["ok"] is True
        assert handshake["workspace"] == str(tmp_path.resolve())
        assert handshake["capabilities"] == [
            "drawio",
            "agent_diagram",
            "agent_diagram_plantuml",
            "agent_diagram_preview",
            "review_feedback",
            "review_feedback_multi_target",
            "review_feedback_events",
            "review_report_content",
            "agent_progress_events",
            "approval_requests",
        ]
        assert handshake["artifact_roots"] == ["tasks/*/report/drawio"]
        assert handshake["review_feedback"]["delivery"] == "queue"

        url = (
            f"{handle.base_url}/api/v1/artifact"
            "?task=tasks/sample"
            "&path=report/drawio/flow.drawio"
        )
        request = urllib.request.Request(url, data=b"<mxfile />", method="PUT")
        written = json.loads(urllib.request.urlopen(request, timeout=5).read().decode("utf-8"))

        assert written == {
            "bytes": 10,
            "ok": True,
            "path": "tasks/sample/report/drawio/flow.drawio",
        }
        assert (tmp_path / "tasks" / "sample" / "report" / "drawio" / "flow.drawio").read_text(
            encoding="utf-8"
        ) == "<mxfile />"
        assert urllib.request.urlopen(url, timeout=5).read() == b"<mxfile />"

    finally:
        handle.stop()


def test_diff_report_feedback_server_returns_authorized_report_content(tmp_path: Path) -> None:
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    content = _report_html("report-secret", "version-2").replace(
        "</html>", "<body><main>fresh report</main></body></html>"
    )
    report.write_text(content, encoding="utf-8")
    handle = start_diff_report_feedback_server(tmp_path, port=0)
    try:
        query = urllib.parse.urlencode(
            {"report": report.as_uri(), "report_token": "report-secret"}
        )
        with urllib.request.urlopen(
            f"{handle.base_url}/api/v1/review-report-content?{query}", timeout=5
        ) as response:
            assert response.headers.get_content_type() == "text/html"
            assert response.read().decode("utf-8") == content

        bad_query = urllib.parse.urlencode(
            {"report": report.as_uri(), "report_token": "wrong-secret"}
        )
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(
                f"{handle.base_url}/api/v1/review-report-content?{bad_query}", timeout=5
            )
        assert error.value.code == 400

        with mock.patch(
            "agent_tools.agent_workspace.components.diff_report_feedback.src.server."
            "_MAX_REVIEW_REPORT_BYTES",
            20,
        ):
            with pytest.raises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(
                    f"{handle.base_url}/api/v1/review-report-content?{query}", timeout=5
                )
        assert error.value.code == 413
    finally:
        handle.stop()


def test_diff_report_feedback_server_scopes_and_delivers_approval_decisions(
    tmp_path: Path,
) -> None:
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    decisions: list[tuple[str, str]] = []

    def decide(token: str, action: str) -> tuple[bool, str]:
        decisions.append((token, action))
        return True, ""

    handle = start_diff_report_feedback_server(
        tmp_path,
        port=0,
        approval_decision_sink=decide,
    )
    approval = {
        "token": "approval-secret",
        "method": "item/commandExecution/requestApproval",
        "thread_id": "thread-1",
        "turn_id": "turn-1",
        "item_id": "item-1",
        "params": {
            "command": "git status",
            "availableDecisions": ["accept", "decline"],
        },
    }
    try:
        assert handle.publish_approval(report.parents[2], "requested", approval)
        query = urllib.parse.urlencode(
            {"report": report.as_uri(), "report_token": "report-secret"}
        )

        listed = _json_get(f"{handle.base_url}/api/v1/approvals?{query}")

        assert listed == {"ok": True, "approvals": [approval]}
        delivered = _json_post(
            f"{handle.base_url}/api/v1/approval/decision",
            {
                "report": report.as_uri(),
                "report_token": "report-secret",
                "approval_token": "approval-secret",
                "action": "accept",
            },
            expected_status=200,
        )
        assert delivered == {"ok": True}
        assert decisions == [("approval-secret", "accept")]

        assert handle.publish_approval(report.parents[2], "resolved", approval)
        assert _json_get(f"{handle.base_url}/api/v1/approvals?{query}")["approvals"] == []
    finally:
        handle.stop()


def test_review_report_metadata_stops_at_head_of_large_reports() -> None:
    html = (
        '<head><meta name="agent-workspace-review-feedback-token" content="head-token">'
        + "<style>" + " " * 70_000 + "</style>"
        + '<meta name="agent-workspace-review-feedback-version" content="v2"></head><body>'
        + '<meta name="agent-workspace-review-feedback-token" content="body-token">'
        + "<p>report rows</p>" * 10_000
        + "</body>"
    )
    with StringIO(html) as source:
        assert review_feedback_module._read_report_metadata(source) == ("head-token", "v2")
        assert source.tell() < len(html)

    with StringIO('<meta name="agent-workspace-review-feedback-token" content="legacy-token">') as source:
        assert review_feedback_module._read_report_metadata(source) == ("legacy-token", "")


def test_review_report_content_is_bounded_before_token_parsing(tmp_path: Path) -> None:
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    read_sizes = []

    class OversizedReport:
        def __enter__(self) -> "OversizedReport":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self, size: int) -> bytes:
            read_sizes.append(size)
            return b"x" * size

    with mock.patch.object(Path, "open", return_value=OversizedReport()):
        with pytest.raises(
            review_feedback_module.ReviewReportTooLargeError,
            match="too large",
        ):
            review_feedback_module.authorized_review_report_content(
                tmp_path,
                report.as_uri(),
                "report-secret",
                32,
            )

    assert read_sizes == [33]


def test_diff_report_feedback_server_queues_review_feedback_for_resolved_task(tmp_path: Path) -> None:
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    payload = {
        "id": str(uuid.uuid4()),
        "report": report.as_uri(),
        "report_token": "report-secret",
        "items": [
            {
                "file": "src/service.py",
                "line": 42,
                "side": "new",
                "text": "Handle the empty value here.",
                "code": "value = parse(raw)",
            }
        ],
    }
    handle = start_diff_report_feedback_server(tmp_path, port=0)
    try:
        response = _json_post(
            f"{handle.base_url}/api/v1/review-feedback",
            payload,
            expected_status=202,
        )

        assert response["status"] == "queued"
        assert response["task"] == "tasks/sample"
        assert response["report"] == "report/diff/review.html"
        queue = tmp_path / response["queue"]
        with sqlite3.connect(queue) as connection:
            row = connection.execute(
                "SELECT items_json, prompt, delivery_status FROM submissions"
            ).fetchone()
        assert json.loads(row[0])[0]["file_path"] == "src/service.py"
        assert "src/service.py:42 (new side)" in row[1]
        assert f"Thread ID: {response['thread_ids'][0]}" in row[1]
        assert "diff_report_review_reply" in row[1]
        assert "regenerate this same HTML report" in row[1]
        assert row[2] == "queued"

        other_report = tmp_path / "tasks" / "other" / "report" / "diff" / "review.html"
        other_report.parent.mkdir(parents=True)
        other_report.write_text(_report_html("other-secret"), encoding="utf-8")
        _json_post(
            f"{handle.base_url}/api/v1/review-feedback",
            {
                **payload,
                "report": other_report.as_uri(),
                "report_token": "other-secret",
            },
            expected_status=202,
        )
    finally:
        handle.stop()

    malformed = tmp_path / "tasks" / "broken" / "report" / "diff" / "review-feedback.sqlite3"
    malformed.parent.mkdir(parents=True)
    malformed.write_bytes(b"not a sqlite database")

    delivered = []

    def deliver(submission):
        delivered.append(submission)
        return ReviewFeedbackDelivery("delivered", "codex:session-8")

    retry_handle = start_diff_report_feedback_server(
        tmp_path,
        port=0,
        review_feedback_sink=deliver,
    )
    try:
        _wait_until(lambda: len(delivered) == 2)
        retried = _json_post(
            f"{retry_handle.base_url}/api/v1/review-feedback",
            payload,
            expected_status=200,
        )
        assert retried["status"] == "delivered"
        assert retried["destination"] == "codex:session-8"
        assert {request.task for request in delivered} == {"tasks/sample", "tasks/other"}
    finally:
        retry_handle.stop()


def test_diff_report_feedback_server_delivers_review_feedback_to_sink(tmp_path: Path) -> None:
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    submissions = []

    def deliver(submission):
        submissions.append(submission)
        return ReviewFeedbackDelivery(status="delivered", destination="codex:session-7")

    handle = start_diff_report_feedback_server(tmp_path, port=0, review_feedback_sink=deliver)
    try:
        handshake = _json_get(f"{handle.base_url}/api/v1/handshake")
        assert handshake["review_feedback"]["delivery"] == "agent"
        payload = {
            "id": str(uuid.uuid4()),
            "report": "tasks/sample/report/diff/review.html",
            "report_token": "report-secret",
            "items": [
                {"file": "src/service.py", "line": 11, "side": "old", "text": "Keep this."}
            ],
        }
        response = _json_post(
            f"{handle.base_url}/api/v1/review-feedback",
            payload,
            expected_status=200,
        )
        repeated = _json_post(
            f"{handle.base_url}/api/v1/review-feedback",
            payload,
            expected_status=200,
        )
        conflict = _json_post(
            f"{handle.base_url}/api/v1/review-feedback",
            {
                **payload,
                "items": [
                    {
                        "file": "src/service.py",
                        "line": 12,
                        "side": "old",
                        "text": "This is different feedback.",
                    }
                ],
            },
            expected_status=409,
        )

        assert response["status"] == "delivered"
        assert response["destination"] == "codex:session-7"
        assert repeated == response
        assert conflict["error"] == "feedback id was already used for different content"
        assert len(submissions) == 1
        assert submissions[0].task_path == tmp_path / "tasks" / "sample"
        assert "Write the reply body in Markdown." in submissions[0].prompt
    finally:
        handle.stop()


def test_diff_report_feedback_retry_does_not_commit_after_shutdown(tmp_path: Path) -> None:
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    retry_started = threading.Event()
    release_retry = threading.Event()
    calls = 0

    def deliver(_request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return ReviewFeedbackDelivery(status="queued", error="agent is busy")
        retry_started.set()
        release_retry.wait(timeout=5)
        return ReviewFeedbackDelivery(status="delivered", destination="codex:session-7")

    handle = start_diff_report_feedback_server(
        tmp_path,
        port=0,
        review_feedback_sink=deliver,
    )
    response = _json_post(
        f"{handle.base_url}/api/v1/review-feedback",
        {
            "id": str(uuid.uuid4()),
            "report": report.as_uri(),
            "report_token": "report-secret",
            "items": [
                {"file": "src/service.py", "line": 11, "side": "new", "text": "Keep this."}
            ],
        },
        expected_status=202,
    )
    assert retry_started.wait(timeout=3)
    stopped = threading.Event()

    def stop_server() -> None:
        handle.stop()
        stopped.set()

    stop_thread = threading.Thread(target=stop_server)
    stop_thread.start()
    time.sleep(0.05)
    release_retry.set()
    stop_thread.join(timeout=3)

    assert stopped.is_set()
    with sqlite3.connect(tmp_path / response["queue"]) as connection:
        status = connection.execute(
            "SELECT delivery_status FROM submissions WHERE id = ?",
            (response["id"],),
        ).fetchone()[0]
    assert status == "accepted"


def test_diff_report_feedback_retry_retries_completion_without_redelivery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    deliveries = 0
    completion_attempts = 0
    complete = server_module.complete_review_feedback_request

    def deliver(_request):
        nonlocal deliveries
        deliveries += 1
        if deliveries == 1:
            return ReviewFeedbackDelivery(status="queued", error="agent is busy")
        return ReviewFeedbackDelivery(status="delivered", destination="codex:session-7")

    def flaky_complete(request, delivery):
        nonlocal completion_attempts
        completion_attempts += 1
        if completion_attempts == 1:
            raise sqlite3.OperationalError("database is temporarily busy")
        complete(request, delivery)

    monkeypatch.setattr(server_module, "complete_review_feedback_request", flaky_complete)
    handle = start_diff_report_feedback_server(
        tmp_path,
        port=0,
        review_feedback_sink=deliver,
    )
    try:
        response = _json_post(
            f"{handle.base_url}/api/v1/review-feedback",
            {
                "id": str(uuid.uuid4()),
                "report": report.as_uri(),
                "report_token": "report-secret",
                "items": [
                    {
                        "file": "src/service.py",
                        "line": 11,
                        "side": "new",
                        "text": "Keep this.",
                    }
                ],
            },
            expected_status=202,
        )
        database = tmp_path / response["queue"]

        def delivered() -> bool:
            with sqlite3.connect(database) as connection:
                row = connection.execute(
                    "SELECT delivery_status FROM submissions WHERE id = ?",
                    (response["id"],),
                ).fetchone()
            return row is not None and row[0] == "delivered"

        _wait_until(delivered)
        assert deliveries == 2
        assert completion_attempts == 2
    finally:
        handle.stop()


def test_review_threads_can_include_rendered_markdown(tmp_path: Path) -> None:
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    report_args = {"report": report.as_uri(), "report_token": "report-secret"}
    comment = "**Проверка** and `code`"
    reply = (
        "> Expected behavior\n\n"
        "- [Docs](https://example.com/docs)\n\n"
        "```python\nlookup()\n```\n\n"
        "<div>Literal HTML</div>\n\n"
        "[invalid](file:///tmp/private)\n\n"
        "![remote](https://example.com/image.png)"
    )
    handle = start_diff_report_feedback_server(
        tmp_path, port=0, review_feedback_sink=lambda _: ReviewFeedbackDelivery("delivered")
    )
    try:
        submitted = _json_post(
            f"{handle.base_url}/api/v1/review-feedback",
            {**report_args, "id": str(uuid.uuid4()), "items": [
                {"file": "app.py", "line": 1, "side": "new", "text": comment},
            ]},
            expected_status=200,
        )
        threads_url = f"{handle.base_url}/api/v1/review-threads?{urllib.parse.urlencode(report_args)}"
        (raw_thread,) = _json_get(threads_url)["threads"]
        (raw_comment,) = raw_thread["messages"]
        assert raw_comment["body"] == comment
        assert "body_html" not in raw_comment
        (rendered_thread,) = _json_get(f"{threads_url}&message_format=html")["threads"]
        (rendered_comment,) = rendered_thread["messages"]
        assert rendered_comment["body_html"] == "<p><strong>Проверка</strong> and <code>code</code></p>\n"

        review_feedback_module.append_review_thread_reply(
            report.parents[2], submitted["thread_ids"][0], reply,
        )
        (updated_thread,) = _json_get(f"{threads_url}&message_format=html")["threads"]
        _, rendered_reply = updated_thread["messages"]
        assert rendered_reply["body"] == reply
        html = rendered_reply["body_html"]
        assert "<blockquote>\n<p>Expected behavior</p>" in html
        assert '<a href="https://example.com/docs">Docs</a>' in html
        assert '<pre><code class="language-python">lookup()\n</code></pre>' in html
        assert "&lt;div&gt;Literal HTML&lt;/div&gt;" in html
        assert 'href="file:' not in html
        assert "<img" not in html
    finally:
        handle.stop()


def test_diff_report_feedback_server_appends_and_delivers_thread_reply(tmp_path: Path) -> None:
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    delivered = []

    def deliver(request):
        delivered.append(request)
        if hasattr(request, "message_id") and len(delivered) == 2:
            return ReviewFeedbackDelivery(status="queued", error="agent is busy")
        return ReviewFeedbackDelivery(status="delivered", destination="codex:session-7")

    handle = start_diff_report_feedback_server(tmp_path, port=0, review_feedback_sink=deliver)
    try:
        submitted = _json_post(
            f"{handle.base_url}/api/v1/review-feedback",
            {
                "id": str(uuid.uuid4()),
                "report": report.as_uri(),
                "report_token": "report-secret",
                "items": [
                    {
                        "file": "src/service.py",
                        "line": 11,
                        "side": "new",
                        "text": "Please preserve this behavior.",
                    }
                ],
            },
            expected_status=200,
        )
        thread_id = submitted["thread_ids"][0]
        previous_answer = review_feedback_module.append_review_thread_reply(
            report.parents[2], thread_id, "The original behavior is preserved.",
        )
        message_id = str(uuid.uuid4())
        payload = {
            "id": message_id,
            "thread_id": thread_id,
            "body": "Can you also add a regression test?",
            "report": report.as_uri(),
            "report_token": "report-secret",
        }

        replied = _json_post(
            f"{handle.base_url}/api/v1/review-thread/reply",
            payload,
            expected_status=202,
        )
        query = urllib.parse.urlencode(
            {"report": report.as_uri(), "report_token": "report-secret"}
        )
        threads_url = f"{handle.base_url}/api/v1/review-threads?{query}"
        _wait_until(
            lambda: any(
                message["id"] == message_id and message["delivery_status"] == "delivered"
                for thread in _json_get(threads_url)["threads"]
                for message in thread["messages"]
            )
        )
        repeated = _json_post(
            f"{handle.base_url}/api/v1/review-thread/reply",
            payload,
            expected_status=200,
        )
        conflict = _json_post(
            f"{handle.base_url}/api/v1/review-thread/reply",
            {**payload, "body": "Different content."},
            expected_status=409,
        )
        listed = _json_get(threads_url)

        assert replied["status"] == "queued"
        assert replied["error"] == "agent is busy"
        assert repeated["status"] == "delivered"
        assert repeated["destination"] == "codex:session-7"
        assert conflict["error"] == "review reply id was already used for different content"
        assert len(delivered) == 3
        assert delivered[1].thread_id == thread_id
        prompt = delivered[1].prompt
        assert "Please preserve this behavior." not in prompt
        assert "The original behavior is preserved." not in prompt
        assert "User: Can you also add a regression test?" in prompt
        assert f"User Message ID: {message_id}" in prompt
        assert f"Previous Assistant Message ID when submitted: {previous_answer['id']}" in prompt
        assert f"Answer the user message with ID {message_id}" in prompt
        assert "Write the reply body in Markdown." in prompt
        assert "diff_report_review_get" in prompt
        assert "regenerate this same HTML report" in prompt
        assert delivered[2].prompt == prompt
        messages = listed["threads"][0]["messages"]
        assert [message["body"] for message in messages] == [
            "Please preserve this behavior.",
            "The original behavior is preserved.",
            "Can you also add a regression test?",
        ]
        assert messages[2]["delivery_status"] == "delivered"

        review_feedback_module.append_review_thread_reply(
            report.parents[2], thread_id, "A later answer arrived.",
        )
        repeated_request, _ = review_feedback_module.accept_user_review_thread_reply(
            tmp_path, report.as_uri(), "report-secret", thread_id, message_id, payload["body"],
        )
        assert repeated_request.prompt == prompt
    finally:
        handle.stop()


def test_read_report_threads_keeps_messages_when_thread_is_deleted_concurrently(tmp_path: Path) -> None:
    workspace = tmp_path
    task = workspace / "tasks" / "sample"
    report = task / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    feedback = review_feedback_module
    submission = feedback.review_feedback_submission(workspace, {
        "id": str(uuid.uuid4()),
        "report": report.as_uri(),
        "report_token": "report-secret",
        "items": [{"file": "src/service.py", "line": 42, "side": "new", "text": "Keep this message."}],
    })
    feedback.accept_review_feedback_submission(submission)
    database = report.parent / "review-feedback.sqlite3"
    with sqlite3.connect(database) as writer:
        assert writer.execute("PRAGMA journal_mode = WAL").fetchone()[0] == "wal"
    deleted = threading.Event()
    real_open = feedback._open_database

    @contextmanager
    def delete_before_messages(path: Path):
        with real_open(path) as reader:
            def delete_thread(query: str) -> None:
                if "FROM review_messages AS m" in query and not deleted.is_set():
                    with sqlite3.connect(path) as writer:
                        writer.execute("UPDATE review_threads SET deleted_at = 'deleted'")
                    deleted.set()

            reader.set_trace_callback(delete_thread)
            yield reader

    with mock.patch.object(feedback, "_open_database", delete_before_messages):
        _, threads = feedback.list_review_threads(workspace, report.as_uri(), "report-secret")
    assert deleted.is_set()
    assert [message["body"] for message in threads[0]["messages"]] == ["Keep this message."]
    assert feedback.list_review_threads(workspace, report.as_uri(), "report-secret")[1] == []


def test_diff_report_feedback_server_persists_and_manages_review_threads(tmp_path: Path) -> None:
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    submission_id = str(uuid.uuid4())
    handle = start_diff_report_feedback_server(tmp_path, port=0)
    try:
        submitted = _json_post(
            f"{handle.base_url}/api/v1/review-feedback",
            {
                "id": submission_id,
                "report": report.as_uri(),
                "report_token": "report-secret",
                "items": [
                    {
                        "file": "src/service.py",
                        "line": 42,
                        "side": "new",
                        "text": "Проверь пустое значение.",
                        "code": "value = parse(raw)",
                        "anchor_format": "source-v1",
                        "context_before": ["if raw:"],
                        "context_after": ["return value"],
                    }
                ],
            },
            expected_status=202,
        )
        thread_id = submitted["thread_ids"][0]
        query = urllib.parse.urlencode(
            {"report": report.as_uri(), "report_token": "report-secret"}
        )

        with mock.patch.object(
            review_feedback_module,
            "review_report_token",
            wraps=review_feedback_module.review_report_token,
        ) as read_token:
            with urllib.request.urlopen(f"{handle.base_url}/api/v1/review-threads?{query}", timeout=5) as response:
                assert response.headers.get_content_charset() == "utf-8"
                body = response.read()
        read_token.assert_called_once_with(report)
        assert "Проверь пустое значение.".encode("utf-8") in body
        listed = json.loads(body)
        assert body == json.dumps(listed, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
        thread = listed["threads"][0]
        assert thread["id"] == thread_id
        assert thread["status"] == "open"
        assert thread["delivery_status"] == "queued"
        assert thread["context_before"] == ["if raw:"]
        assert thread["context_after"] == ["return value"]
        assert thread["anchor_format"] == "source-v1"
        assert thread["messages"][0]["author"] == "user"
        assert thread["messages"][0]["body"] == "Проверь пустое значение."

        original_reader = review_feedback_module.review_report_token
        replacement = report.with_suffix(".replacement")
        replacement.write_text(_report_html("rotated-secret"), encoding="utf-8")

        def rotate_after_read(path: Path) -> str:
            token = original_reader(path)
            if replacement.exists():
                replacement.replace(path)
            return token

        with mock.patch.object(review_feedback_module, "review_report_token", rotate_after_read):
            with pytest.raises(urllib.error.HTTPError) as error:
                _json_get(f"{handle.base_url}/api/v1/review-threads?{query}")
        assert error.value.code == 400
        assert "report token does not match" in error.value.read().decode("utf-8")
        report.write_text(_report_html("report-secret"), encoding="utf-8")

        resolved = _json_patch(
            f"{handle.base_url}/api/v1/review-thread",
            {
                "report": report.as_uri(),
                "report_token": "report-secret",
                "id": thread_id,
                "action": "resolve",
            },
            expected_status=200,
        )
        assert resolved["thread"]["status"] == "resolved"

        reopened = _json_patch(
            f"{handle.base_url}/api/v1/review-thread",
            {
                "report": report.as_uri(),
                "report_token": "report-secret",
                "id": thread_id,
                "action": "reopen",
            },
            expected_status=200,
        )
        assert reopened["thread"]["status"] == "open"

        deleted = _json_patch(
            f"{handle.base_url}/api/v1/review-thread",
            {
                "report": report.as_uri(),
                "report_token": "report-secret",
                "id": thread_id,
                "action": "delete",
            },
            expected_status=200,
        )
        assert deleted["thread"]["status"] == "deleted"
        assert _json_get(f"{handle.base_url}/api/v1/review-threads?{query}")["threads"] == []

        database = report.parent / "review-feedback.sqlite3"
        with sqlite3.connect(database) as connection:
            row = connection.execute(
                "SELECT status, deleted_at FROM review_threads WHERE id = ?",
                (thread_id,),
            ).fetchone()
        assert row[0] == "open"
        assert row[1] is not None
    finally:
        handle.stop()


def test_diff_report_feedback_server_persists_multiple_target_blocks(tmp_path: Path) -> None:
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    handle = start_diff_report_feedback_server(tmp_path, port=0)
    try:
        submitted = _json_post(
            f"{handle.base_url}/api/v1/review-feedback",
            {
                "id": str(uuid.uuid4()),
                "report": report.as_uri(),
                "report_token": "report-secret",
                "items": [
                    {
                        "text": "Keep these two paths consistent.",
                        "targets": [
                            {
                                "file": "src/service.py",
                                "line": 10,
                                "end_line": 12,
                                "side": "new",
                                "code": "first\nblock\nend",
                                "anchor_format": "source-v1",
                                "context_before": ["before first"],
                                "context_after": ["after first"],
                            },
                            {
                                "file": "tests/test_service.py",
                                "line": 30,
                                "end_line": 31,
                                "side": "new",
                                "code": "assert first\nassert second",
                                "anchor_format": "source-v1",
                                "context_before": ["def test_service():"],
                                "context_after": [],
                            },
                        ],
                    }
                ],
            },
            expected_status=202,
        )
        query = urllib.parse.urlencode(
            {"report": report.as_uri(), "report_token": "report-secret"}
        )
        listed = _json_get(f"{handle.base_url}/api/v1/review-threads?{query}")
        thread = listed["threads"][0]

        assert thread["id"] == submitted["thread_ids"][0]
        assert [(target["file"], target["line"], target["end_line"]) for target in thread["targets"]] == [
            ("src/service.py", 10, 12),
            ("tests/test_service.py", 30, 31),
        ]
        database = report.parent / "review-feedback.sqlite3"
        with sqlite3.connect(database) as connection:
            targets_json, prompt = connection.execute(
                """
                SELECT review_threads.targets_json, submissions.prompt
                FROM review_threads
                JOIN submissions ON submissions.id = review_threads.submission_id
                """
            ).fetchone()
        assert len(json.loads(targets_json)) == 2
        assert "src/service.py:10-12" in prompt
        assert "tests/test_service.py:30-31" in prompt
        assert "Block 2 code:" in prompt
    finally:
        handle.stop()


def test_review_report_reload_expires_delivery_without_resending_it(tmp_path: Path) -> None:
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    seen = []

    def deliver(request):
        seen.append(request.submission_id)
        return ReviewFeedbackDelivery("delivered", "codex:thread")

    handle = start_diff_report_feedback_server(tmp_path, port=0, review_feedback_sink=deliver)
    try:
        submission_id = str(uuid.uuid4())
        report_args = {"report": report.as_uri(), "report_token": "report-secret"}
        _json_post(
            f"{handle.base_url}/api/v1/review-feedback",
            {**report_args, "id": submission_id, "items": [
                {"file": "app.py", "line": 1, "side": "new", "text": "Comment."},
            ]},
            expected_status=200,
        )
        with sqlite3.connect(report.parent / review_feedback_module.REVIEW_FEEDBACK_DATABASE_FILE) as db:
            db.execute("UPDATE review_delivery_queue SET attempt_at = '2000-01-01T00:00:00+00:00'")
        response = _json_get(f"{handle.base_url}/api/v1/review-threads?{urllib.parse.urlencode(report_args)}")
        (thread,) = response["threads"]
        assert thread["delivery_status"] == "timed_out"
        assert thread["processing_message_id"] is None
        assert seen == [submission_id]
        result = _json_patch(
            f"{handle.base_url}/api/v1/review-thread",
            {**report_args, "id": thread["id"], "action": "retry"},
            expected_status=200,
        )
        assert result["queued"] is True
        _wait_until(lambda: seen == [submission_id, submission_id])
    finally:
        handle.stop()


@pytest.mark.parametrize("outcome", ["timed_out", "interrupted"])
def test_review_failure_releases_queue_and_retry_keeps_request_id(tmp_path: Path, outcome: str) -> None:
    feedback = review_feedback_module
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    submission = feedback.review_feedback_submission(
        tmp_path,
        {
            "id": str(uuid.uuid4()),
            "report": report.as_uri(),
            "report_token": "report-secret",
            "items": [{"file": "app.py", "line": 1, "side": "new", "text": "First comment."}],
        },
    )
    _, initial = feedback.accept_review_feedback_submission(submission)
    assert initial is None
    destination = "codex:thread"
    feedback.complete_review_feedback_request(submission, ReviewFeedbackDelivery("delivered", destination))
    (thread_id,) = feedback.review_feedback_thread_ids(submission)
    followup, pending = feedback.accept_user_review_thread_reply(
        tmp_path, report.as_uri(), "report-secret", thread_id, str(uuid.uuid4()), "Next question.",
    )
    assert pending is not None and pending.status == "queued"
    now = datetime.now(timezone.utc) + timedelta(minutes=16)

    def expire(*, activity=None, waiting=None, ended=None):
        feedback.expire_review_delivery(
            submission.task_path, submission.report, now=now,
            activity=activity or {}, waiting_for_approval=waiting or set(), ended_sessions=ended,
        )

    expire(activity={destination: now})
    expire(waiting={destination})
    _, threads = feedback.list_review_threads(tmp_path, report.as_uri(), "report-secret")
    assert threads[0]["processing_message_id"] is not None
    expire(ended={destination: now} if outcome == "interrupted" else None)
    _, threads = feedback.list_review_threads(tmp_path, report.as_uri(), "report-secret")
    assert threads[0]["delivery_status"] == outcome
    assert threads[0]["processing_message_id"] is None

    retry = feedback.retry_review_delivery(tmp_path, report.as_uri(), "report-secret", thread_id, None)
    assert isinstance(retry, feedback.ReviewFeedbackSubmission)
    assert retry.submission_id == submission.submission_id
    assert feedback.retry_review_delivery(tmp_path, report.as_uri(), "report-secret", thread_id, None) is None
    assert feedback.claim_queued_review_feedback_request(retry).status == "queued"
    assert feedback.claim_queued_review_feedback_request(followup) is None
    feedback.complete_review_feedback_request(followup, ReviewFeedbackDelivery("delivered", destination))
    feedback.append_review_thread_reply(
        submission.task_path, thread_id, "Answered the follow-up.",
        feedback._review_assistant_reply_id(thread_id, f"message:{followup.message_id}"),
    )
    assert feedback.claim_queued_review_feedback_request(retry) is None
    assert feedback.prepare_review_feedback_for_delivery(retry) is not None


def test_review_reply_cancelled_on_resolve_can_be_retried_after_reopen(tmp_path: Path) -> None:
    feedback = review_feedback_module
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    submission = feedback.review_feedback_submission(
        tmp_path,
        {
            "id": str(uuid.uuid4()),
            "report": report.as_uri(),
            "report_token": "report-secret",
            "items": [
                {"file": "app.py", "line": i, "side": "new", "text": "Comment."}
                for i in (1, 2)
            ],
        },
    )
    feedback.accept_review_feedback_submission(submission)
    feedback.complete_review_feedback_request(submission, ReviewFeedbackDelivery("delivered", "codex:thread"))
    thread_id, other_id = feedback.review_feedback_thread_ids(submission)
    followup, pending = feedback.accept_user_review_thread_reply(
        tmp_path, report.as_uri(), "report-secret", thread_id, str(uuid.uuid4()), "Follow-up.",
    )
    assert pending is not None and pending.status == "queued"
    feedback.update_review_thread(tmp_path, report.as_uri(), "report-secret", thread_id, "resolve")
    assert feedback.claim_queued_review_feedback_request(followup).status == "cancelled"
    with pytest.raises(feedback.ReviewThreadNotFoundError):
        feedback.retry_review_delivery(
            tmp_path, report.as_uri(), "report-secret", thread_id, followup.message_id,
        )
    feedback.update_review_thread(tmp_path, report.as_uri(), "report-secret", thread_id, "reopen")
    retry = feedback.retry_review_delivery(
        tmp_path, report.as_uri(), "report-secret", thread_id, followup.message_id,
    )
    assert isinstance(retry, feedback.ReviewThreadReply)
    assert retry.message_id == followup.message_id
    assert feedback.claim_queued_review_feedback_request(retry).status == "queued"
    feedback.append_review_thread_reply(submission.task_path, thread_id, "First answer.")
    _, threads = feedback.list_review_threads(tmp_path, report.as_uri(), "report-secret")
    processing = {thread["id"]: thread["processing_message_id"] for thread in threads}
    assert processing[thread_id] is None
    assert processing[other_id] is not None
    feedback.append_review_thread_reply(submission.task_path, other_id, "Second answer.")
    assert feedback.claim_queued_review_feedback_request(retry) is None


@pytest.mark.parametrize("before_restart", ["accepted", "delivered", "unknown"])
def test_review_feedback_does_not_replay_active_reply_on_restart(
    tmp_path: Path,
    before_restart: str,
) -> None:
    feedback = review_feedback_module
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    submission = feedback.review_feedback_submission(
        tmp_path,
        {
            "id": str(uuid.uuid4()),
            "report": report.as_uri(),
            "report_token": "report-secret",
            "items": [{"file": "app.py", "line": 1, "side": "new", "text": "First comment."}],
        },
    )
    feedback.accept_review_feedback_submission(submission)
    feedback.complete_review_feedback_submission(submission, ReviewFeedbackDelivery("delivered", "codex:thread"))
    (thread_id,) = feedback.review_feedback_thread_ids(submission)
    feedback.append_review_thread_reply(submission.task_path, thread_id, "First answer.")
    reply, pending = feedback.accept_user_review_thread_reply(
        tmp_path, report.as_uri(), "report-secret", thread_id, str(uuid.uuid4()), "Follow-up.",
    )
    assert pending is None
    if before_restart != "accepted":
        feedback.complete_review_feedback_request(reply, ReviewFeedbackDelivery(before_restart, "codex:thread"))

    recovered = feedback.queued_review_feedback_requests(tmp_path, "9999")

    assert not recovered
    expected_status = "unknown" if before_restart == "accepted" else before_restart
    _, threads = feedback.list_review_threads(tmp_path, report.as_uri(), "report-secret")
    assert threads[0]["processing_message_id"] == reply.message_id
    assert threads[0]["messages"][-1]["delivery_status"] == expected_status
    assert feedback.claim_queued_review_feedback_request(reply).status == expected_status
    feedback.append_review_thread_reply(
        submission.task_path, thread_id, "Follow-up answered.",
        feedback._review_assistant_reply_id(thread_id, f"message:{reply.message_id}"),
    )
    _, threads = feedback.list_review_threads(tmp_path, report.as_uri(), "report-secret")
    assert threads[0]["processing_message_id"] is None


@pytest.mark.parametrize("dispatch_status", ["delivered", "unknown"])
def test_review_feedback_repeated_post_sends_only_unanswered_items_in_a_batch(
    tmp_path: Path,
    dispatch_status: str,
) -> None:
    feedback = review_feedback_module
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    payload = {
        "id": str(uuid.uuid4()),
        "report": report.as_uri(),
        "report_token": "report-secret",
        "items": [
            {"file": "app.py", "line": 1, "side": "new", "text": "Already answered."},
            {"file": "app.py", "line": 2, "side": "new", "text": "Still needs an answer."},
        ],
    }
    submission = feedback.review_feedback_submission(tmp_path, payload)
    _, initial = feedback.accept_review_feedback_submission(submission)
    assert initial is None
    delivered = ReviewFeedbackDelivery("delivered", "codex:thread")
    feedback.complete_review_feedback_request(submission, delivered)
    done_id, pending_id = feedback.review_feedback_thread_ids(submission)
    feedback.append_review_thread_reply(submission.task_path, done_id, "Done.")

    feedback.expire_review_delivery(
        submission.task_path, submission.report,
        activity={}, waiting_for_approval=set(), now=datetime.now(timezone.utc) + timedelta(minutes=16),
    )
    assert feedback.retry_review_delivery(
        tmp_path, report.as_uri(), "report-secret", pending_id, None,
    ) is not None
    handler = object.__new__(server_module.DiffReportFeedbackRequestHandler)
    completion = ReviewFeedbackDelivery(dispatch_status, "codex:thread")
    sink = mock.Mock(return_value=completion)
    handler.server = mock.Mock(workspace=tmp_path, review_feedback_sink=sink)
    handler._review_feedback_request_is_authorized = mock.Mock(return_value=True)
    handler._read_json_body = mock.Mock(return_value=payload)
    handler._send_review_feedback_response = mock.Mock()
    handler._handle_review_feedback()
    handler._handle_review_feedback()

    sink.assert_called_once()
    prepared = sink.call_args.args[0]
    assert handler._send_review_feedback_response.call_args.args[1] == completion
    handler.server.review_retries.enqueue.assert_not_called()
    assert "Already answered." not in prepared.prompt
    assert done_id not in prepared.prompt
    assert "Still needs an answer." in prepared.prompt
    assert pending_id in prepared.prompt

    feedback.append_review_thread_reply(submission.task_path, pending_id, "Done now.")
    _, threads = feedback.list_review_threads(tmp_path, report.as_uri(), "report-secret")
    assert all(thread["processing_message_id"] is None for thread in threads)


@pytest.mark.parametrize("kind", ["submission", "reply"])
def test_review_retry_keeps_attempts_separate_from_later_legacy_answers(tmp_path: Path, kind: str) -> None:
    feedback = review_feedback_module
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    submission = feedback.review_feedback_submission(
        tmp_path,
        {
            "id": str(uuid.uuid4()),
            "report": report.as_uri(),
            "report_token": "report-secret",
            "items": [
                {"file": "app.py", "line": 1, "side": "new", "text": "Other item."},
                {"file": "app.py", "line": 2, "side": "new", "text": "Initial request."},
            ],
        },
    )
    delivered = ReviewFeedbackDelivery("delivered", "codex:thread")
    database, previous = feedback.accept_review_feedback_submission(submission)
    assert previous is None
    feedback.complete_review_feedback_request(submission, delivered)
    other_thread_id, thread_id = feedback.review_feedback_thread_ids(submission)
    feedback.append_review_thread_reply(submission.task_path, other_thread_id, "Other item answered.")

    def submit_reply(body: str) -> feedback.ReviewThreadReply:
        reply, previous = feedback.accept_user_review_thread_reply(
            tmp_path, report.as_uri(), "report-secret", thread_id, str(uuid.uuid4()), body,
        )
        assert previous is None
        feedback.complete_review_feedback_request(reply, delivered)
        return reply

    if kind == "reply":
        feedback.append_review_thread_reply(
            submission.task_path, thread_id, "Initial request answered.",
            feedback._review_assistant_reply_id(thread_id, f"submission:{submission.submission_id}"),
        )
        original_reply = submit_reply("Original follow-up.")
        request_id = message_id = original_reply.message_id
    else:
        request_id, message_id = submission.submission_id, None

    old_attempt = (datetime.now(timezone.utc) - timedelta(minutes=16)).isoformat()
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE review_delivery_queue SET attempt_at = ? WHERE request_id = ?",
            (old_attempt, request_id),
        )
    feedback.expire_review_delivery(
        submission.task_path, submission.report, activity={}, waiting_for_approval=set(),
    )
    submit_reply("A separate follow-up.")
    feedback.append_review_thread_reply(submission.task_path, thread_id, "Separate follow-up answered.")

    retried = feedback.retry_review_delivery(
        tmp_path, report.as_uri(), "report-secret", thread_id, message_id,
    )
    assert retried is not None
    assert feedback.claim_queued_review_feedback_request(retried) is None
    prepared = feedback.prepare_review_feedback_for_delivery(retried)
    assert prepared is not None
    if kind == "submission":
        assert "Initial request." in prepared.prompt
        assert "Other item." not in prepared.prompt
    else:
        assert "Original follow-up." in prepared.prompt
    feedback.complete_review_feedback_request(retried, delivered)
    _, threads = feedback.list_review_threads(tmp_path, report.as_uri(), "report-secret")
    assert next(thread for thread in threads if thread["id"] == thread_id)["processing_message_id"] is not None


def test_review_feedback_queue_preserves_report_order_across_recovery(tmp_path: Path) -> None:
    feedback = review_feedback_module
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    other_report = report.with_name("other.html")
    for path in (report, other_report):
        path.write_text(_report_html("report-secret"), encoding="utf-8")

    def submit(path: Path, text: str, *additional_items: str):
        return feedback.review_feedback_submission(
            tmp_path,
            {
                "id": str(uuid.uuid4()),
                "report": path.as_uri(),
                "report_token": "report-secret",
                "items": [
                    {"file": "app.py", "line": line, "side": "new", "text": item}
                    for line, item in enumerate((text, *additional_items), start=1)
                ],
            },
        )

    first = submit(report, "First comment.", "Second item in the first batch.")
    _, initial = feedback.accept_review_feedback_submission(first)
    assert initial is None
    delivered = ReviewFeedbackDelivery("delivered", "codex:thread")
    thread_id, second_thread_id = feedback.review_feedback_thread_ids(first)

    reply, pending_reply = feedback.accept_user_review_thread_reply(
        tmp_path, report.as_uri(), "report-secret", thread_id, str(uuid.uuid4()), "First follow-up.",
    )
    next_submission = submit(report, "Next batch.")
    _, pending_submission = feedback.accept_review_feedback_submission(next_submission)
    later_reply, pending_later_reply = feedback.accept_user_review_thread_reply(
        tmp_path, report.as_uri(), "report-secret", thread_id, str(uuid.uuid4()), "Later follow-up.",
    )
    assert [item.status for item in (pending_reply, pending_submission, pending_later_reply)] == [
        "queued", "queued", "queued",
    ]
    feedback.complete_review_feedback_submission(first, delivered)

    other = submit(other_report, "An independent report.")
    _, other_delivery = feedback.accept_review_feedback_submission(other)
    assert other_delivery is None
    feedback.complete_review_feedback_submission(other, delivered)
    (other_thread_id,) = feedback.review_feedback_thread_ids(other)
    feedback.append_review_thread_reply(other.task_path, other_thread_id, "Answered the other report.")

    feedback.append_review_thread_reply(first.task_path, thread_id, "Answered the first item.")
    feedback.append_review_thread_reply(first.task_path, second_thread_id, "Answered the second item.")
    recovered = feedback.queued_review_feedback_requests(tmp_path, "9999")
    assert {request.report for request in recovered} == {first.report}
    assert len(recovered) == 3
    assert feedback.claim_queued_review_feedback_request(reply) is None
    prepared = feedback.prepare_review_feedback_for_delivery(reply)
    assert prepared is not None
    assert "Answered the first item." not in prepared.prompt
    assert "Later follow-up." not in prepared.prompt
    assert "User: First follow-up." in prepared.prompt
    assert "No earlier assistant message existed" in prepared.prompt
    assert prepared.prompt == reply.prompt
    feedback.complete_review_feedback_request(reply, delivered)
    _, threads = feedback.list_review_threads(tmp_path, report.as_uri(), "report-secret")
    assert {thread["processing_message_id"] for thread in threads if thread["processing_message_id"]} == {
        reply.message_id,
    }
    claim = feedback.claim_queued_review_feedback_request(next_submission)
    assert claim is not None and claim.status == "queued"
    _, repeated = feedback.accept_review_feedback_submission(next_submission)
    assert repeated is not None and repeated.status == "queued"

    feedback.append_review_thread_reply(first.task_path, thread_id, "Answered the follow-up.")
    assert feedback.claim_queued_review_feedback_request(next_submission) is None
    feedback.complete_review_feedback_request(next_submission, delivered)
    claim = feedback.claim_queued_review_feedback_request(later_reply)
    assert claim is not None and claim.status == "queued"
    next_thread_id = feedback.review_feedback_thread_ids(next_submission)[0]
    dispatched = []

    def deliver(request):
        dispatched.append(request)
        return delivered

    events = mock.Mock(wraps=server_module.ReviewEventHub())
    worker = server_module.ReviewFeedbackRetryWorker(tmp_path, deliver, events, server_module.ApprovalRegistry())
    try:
        feedback.update_review_thread(tmp_path, report.as_uri(), "report-secret", next_thread_id, "resolve")
        worker.enqueue(later_reply)
        _wait_until(lambda: events.publish.called)
        assert [request.message_id for request in dispatched] == [later_reply.message_id]
        assert "Answered the follow-up." not in dispatched[0].prompt
        assert "User: Later follow-up." in dispatched[0].prompt
        assert dispatched[0].prompt == later_reply.prompt
    finally:
        worker.close()


def test_review_feedback_target_boundaries_and_single_target_compatibility(tmp_path: Path) -> None:
    from agent_tools.agent_workspace.components.diff_report_feedback.src.review_feedback import (
        accept_review_feedback_submission,
        review_feedback_submission,
    )

    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    submission_id = str(uuid.uuid4())
    target = {
        "file": "src/service.py",
        "line": 10,
        "end_line": 10,
        "side": "new",
        "code": "value = parse(raw)",
        "anchor_format": "source-v1",
    }
    legacy = review_feedback_submission(
        tmp_path,
        {
            "id": submission_id,
            "report": report.as_uri(),
            "report_token": "report-secret",
            "items": [{**target, "text": "Check this line."}],
        },
    )
    accept_review_feedback_submission(legacy)
    compatible = review_feedback_submission(
        tmp_path,
        {
            "id": submission_id,
            "report": report.as_uri(),
            "report_token": "report-secret",
            "items": [{"text": "Check this line.", "targets": [target]}],
        },
    )
    _queue, repeated = accept_review_feedback_submission(compatible)
    assert repeated is not None
    assert repeated.status == "queued"

    twenty = review_feedback_submission(
        tmp_path,
        {
            "id": str(uuid.uuid4()),
            "report": report.as_uri(),
            "report_token": "report-secret",
            "items": [
                {
                    "text": "Check all blocks.",
                    "targets": [{**target, "line": line, "end_line": line} for line in range(1, 21)],
                }
            ],
        },
    )
    assert len(twenty.items[0].targets) == 20

    invalid_targets = [
        [],
        [{**target, "line": line, "end_line": line} for line in range(1, 22)],
        [{**target, "line": 12, "end_line": 11}],
        ["not an anchor"],
    ]
    for targets in invalid_targets:
        with pytest.raises(ValueError):
            review_feedback_submission(
                tmp_path,
                {
                    "id": str(uuid.uuid4()),
                    "report": report.as_uri(),
                    "report_token": "report-secret",
                    "items": [{"text": "Invalid blocks.", "targets": targets}],
                },
            )


def test_diff_report_feedback_migrates_existing_thread_targets_column(tmp_path: Path) -> None:
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    submission_id = str(uuid.uuid4())
    thread_id = str(uuid.uuid5(uuid.UUID(submission_id), "thread:0"))
    message_id = str(uuid.uuid4())
    database = report.parent / "review-feedback.sqlite3"
    legacy_item = {
        "file_path": "src/legacy.py",
        "line": 7,
        "side": "old",
        "text": "Keep the compatibility path.",
        "code": "legacy_call()",
    }
    with sqlite3.connect(database) as connection:
        connection.executescript(
            """
            CREATE TABLE submissions (
                id TEXT PRIMARY KEY, submitted_at TEXT NOT NULL, task TEXT NOT NULL,
                report TEXT NOT NULL, items_json TEXT NOT NULL, prompt TEXT NOT NULL,
                delivery_status TEXT NOT NULL, destination TEXT, error TEXT
            );
            CREATE TABLE review_threads (
                id TEXT PRIMARY KEY, submission_id TEXT NOT NULL, report TEXT NOT NULL,
                file_path TEXT NOT NULL, original_line INTEGER NOT NULL, side TEXT NOT NULL,
                code TEXT NOT NULL, anchor_format TEXT NOT NULL DEFAULT 'diff-v1',
                context_before_json TEXT NOT NULL, context_after_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open', created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL, deleted_at TEXT
            );
            CREATE TABLE review_messages (
                id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, author TEXT NOT NULL,
                body TEXT NOT NULL, created_at TEXT NOT NULL, delivery_status TEXT,
                destination TEXT, error TEXT, deleted_at TEXT
            );
            """
        )
        connection.execute(
            """
            INSERT INTO submissions
                (id, submitted_at, task, report, items_json, prompt, delivery_status)
            VALUES (?, ?, 'tasks/sample', 'report/diff/review.html', ?, 'legacy', 'delivered')
            """,
            (
                submission_id,
                "2026-11-30T10:00:00+00:00",
                json.dumps([legacy_item], sort_keys=True, separators=(",", ":")),
            ),
        )
        connection.execute(
            """
            INSERT INTO review_threads
                (id, submission_id, report, file_path, original_line, side, code,
                 anchor_format, context_before_json, context_after_json, status,
                 created_at, updated_at)
            VALUES (?, ?, 'report/diff/review.html', 'src/legacy.py', 7, 'old',
                    'legacy_call()', 'diff-v1', '[]', '[]', 'resolved', ?, ?)
            """,
            (
                thread_id,
                submission_id,
                "2026-11-30T10:00:00+00:00",
                "2026-11-30T10:01:00+00:00",
            ),
        )
        connection.execute(
            """
            INSERT INTO review_messages (id, thread_id, author, body, created_at)
            VALUES (?, ?, 'assistant', 'Kept it.', '2026-11-30T10:01:00+00:00')
            """,
            (message_id, thread_id),
        )

    handle = start_diff_report_feedback_server(tmp_path, port=0)
    try:
        query = urllib.parse.urlencode(
            {"report": report.as_uri(), "report_token": "report-secret"}
        )
        thread = _json_get(f"{handle.base_url}/api/v1/review-threads?{query}")["threads"][0]
        assert thread["status"] == "resolved"
        assert thread["messages"][-1]["body"] == "Kept it."
        assert thread["targets"] == [
            {
                "file": "src/legacy.py",
                "line": 7,
                "end_line": 7,
                "side": "old",
                "code": "legacy_call()",
                "anchor_format": "diff-v1",
                "context_before": [],
                "context_after": [],
            }
        ]
        with sqlite3.connect(database) as connection:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(review_threads)")}
        assert "targets_json" in columns
    finally:
        handle.stop()


def test_diff_report_feedback_server_backfills_legacy_submissions(tmp_path: Path) -> None:
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    submission_id = str(uuid.uuid4())
    database = report.parent / "review-feedback.sqlite3"
    legacy_items = [
        {
            "file_path": "src/legacy.py",
            "line": 7,
            "side": "old",
            "text": "Keep the compatibility path.",
            "code": "legacy_call()",
        }
    ]
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            CREATE TABLE submissions (
                id TEXT PRIMARY KEY,
                submitted_at TEXT NOT NULL,
                task TEXT NOT NULL,
                report TEXT NOT NULL,
                items_json TEXT NOT NULL,
                prompt TEXT NOT NULL,
                delivery_status TEXT NOT NULL,
                destination TEXT,
                error TEXT
            )
            """
        )
        connection.execute(
            """
            INSERT INTO submissions (
                id, submitted_at, task, report, items_json, prompt, delivery_status
            ) VALUES (?, ?, ?, ?, ?, ?, 'delivered')
            """,
            (
                submission_id,
                "2026-11-30T10:00:00+00:00",
                "tasks/sample",
                "report/diff/review.html",
                json.dumps(legacy_items, sort_keys=True, separators=(",", ":")),
                "\n".join(
                    [
                        "Review feedback from diff report report/diff/review.html:",
                        "",
                        "1. src/legacy.py:7 (old side)",
                        "Feedback: Keep the compatibility path.",
                        "Code:",
                        "    legacy_call()",
                        "",
                        "Please inspect every item, make the necessary changes, and report how each item was addressed.",
                    ]
                ),
            ),
        )

    handle = start_diff_report_feedback_server(tmp_path, port=0)
    try:
        query = urllib.parse.urlencode(
            {"report": report.as_uri(), "report_token": "report-secret"}
        )
        listed = _json_get(f"{handle.base_url}/api/v1/review-threads?{query}")
        assert len(listed["threads"]) == 1
        assert listed["threads"][0]["file"] == "src/legacy.py"
        assert listed["threads"][0]["anchor_format"] == "diff-v1"
        assert listed["threads"][0]["messages"][0]["body"] == "Keep the compatibility path."

        repeated = _json_post(
            f"{handle.base_url}/api/v1/review-feedback",
            {
                "id": submission_id,
                "report": report.as_uri(),
                "report_token": "report-secret",
                "items": [
                    {
                        "file": "src/legacy.py",
                        "line": 7,
                        "side": "old",
                        "text": "Keep the compatibility path.",
                        "code": "legacy_call()",
                    }
                ],
            },
            expected_status=200,
        )
        assert repeated["status"] == "delivered"
    finally:
        handle.stop()


def test_diff_report_feedback_server_streams_review_events(tmp_path: Path) -> None:
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    handle = start_diff_report_feedback_server(tmp_path, port=0)
    query = urllib.parse.urlencode(
        {"report": report.as_uri(), "report_token": "report-secret"}
    )
    stream = urllib.request.urlopen(
        f"{handle.base_url}/api/v1/review-events?{query}",
        timeout=5,
    )
    try:
        assert stream.readline() == b"event: ready\n"
        assert stream.readline() == b"data: {}\n"
        assert stream.readline() == b"\n"

        notified = _json_post(
            f"{handle.base_url}/api/v1/review-events/notify",
            {"report": report.as_uri(), "report_token": "report-secret"},
            expected_status=200,
        )

        assert notified["ok"] is True
        assert notified["report"] == "report/diff/review.html"
        assert stream.readline() == b"event: review-threads\n"
        assert stream.readline() == b"data: {}\n"
        assert stream.readline() == b"\n"
    finally:
        stream.close()
        handle.stop()


def test_diff_report_feedback_server_streams_transient_agent_progress(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample"
    report = task / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    handle = start_diff_report_feedback_server(tmp_path, port=0)
    query = urllib.parse.urlencode(
        {"report": report.as_uri(), "report_token": "report-secret"}
    )
    stream = urllib.request.urlopen(
        f"{handle.base_url}/api/v1/review-events?{query}",
        timeout=5,
    )
    try:
        assert stream.readline() == b"event: ready\n"
        assert stream.readline() == b"data: {}\n"
        assert stream.readline() == b"\n"

        assert handle.publish_agent_progress(
            {
                "task_dir": str(task.resolve()),
                "agent_type": "codex",
                "session_id": "thread-1",
                "status_event": "tool_started",
                "tool_name": "Bash",
                "tool_detail": "secret command must not cross the report boundary",
                "outcome": "started",
                "updated_at": "2026-12-05T12:00:00+02:00",
            }
        )

        event_id = stream.readline()
        assert event_id.startswith(b"id: ")
        assert stream.readline() == b"event: agent-progress\n"
        payload = json.loads(stream.readline().removeprefix(b"data: "))
        assert payload == {
            "agent_type": "codex",
            "session_id": "thread-1",
            "status_event": "tool_started",
            "tool_name": "Bash",
            "outcome": "started",
            "updated_at": "2026-12-05T12:00:00+02:00",
            "id": int(event_id.removeprefix(b"id: ").strip()),
        }
        assert stream.readline() == b"\n"
    finally:
        stream.close()
        handle.stop()


def test_diff_report_feedback_server_replays_progress_after_sse_reconnect(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "sample"
    report = task / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    handle = start_diff_report_feedback_server(tmp_path, port=0)
    query = urllib.parse.urlencode(
        {"report": report.as_uri(), "report_token": "report-secret"}
    )
    try:
        assert handle.publish_agent_progress(
            {
                "task_dir": str(task.resolve()),
                "agent_type": "codex",
                "session_id": "thread-1",
                "status_event": "tool_started",
                "tool_name": "Bash",
            }
        )
        request = urllib.request.Request(
            f"{handle.base_url}/api/v1/review-events?{query}",
            headers={"Last-Event-ID": "0"},
        )
        stream = urllib.request.urlopen(request, timeout=5)
        try:
            assert stream.readline() == b"event: ready\n"
            assert stream.readline() == b"data: {}\n"
            assert stream.readline() == b"\n"
            assert stream.readline().startswith(b"id: ")
            assert stream.readline() == b"event: agent-progress\n"
            payload = json.loads(stream.readline().removeprefix(b"data: "))
            assert payload["session_id"] == "thread-1"
            assert stream.readline() == b"\n"
        finally:
            stream.close()
    finally:
        handle.stop()


def test_diff_report_feedback_server_streams_report_content_change(tmp_path: Path) -> None:
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret", "version-1"), encoding="utf-8")
    handle = start_diff_report_feedback_server(tmp_path, port=0)
    query = urllib.parse.urlencode(
        {
            "report": report.as_uri(),
            "report_token": "report-secret",
            "report_version": "version-1",
        }
    )
    stream = urllib.request.urlopen(
        f"{handle.base_url}/api/v1/review-events?{query}",
        timeout=5,
    )
    try:
        assert stream.readline() == b"event: ready\n"
        assert stream.readline() == b"data: {}\n"
        assert stream.readline() == b"\n"

        report.write_text(_report_html("report-secret", "version-2"), encoding="utf-8")

        assert stream.readline() == b"event: report-content\n"
        assert stream.readline() == b"data: {}\n"
        assert stream.readline() == b"\n"
    finally:
        stream.close()
    stale_stream = urllib.request.urlopen(
        f"{handle.base_url}/api/v1/review-events?{query}",
        timeout=5,
    )
    try:
        assert stale_stream.readline() == b"event: report-content\n"
        assert stale_stream.readline() == b"data: {}\n"
        assert stale_stream.readline() == b"\n"
    finally:
        stale_stream.close()
        handle.stop()


def test_diff_report_feedback_server_rechecks_version_changed_during_stream_setup(
    tmp_path: Path,
) -> None:
    from agent_tools.agent_workspace.components.diff_report_feedback.src import server as server_module

    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret", "version-1"), encoding="utf-8")
    handle = start_diff_report_feedback_server(tmp_path, port=0)
    query = urllib.parse.urlencode(
        {
            "report": report.as_uri(),
            "report_token": "report-secret",
            "report_version": "version-1",
        }
    )
    original = server_module.review_report_version
    calls = 0

    def replace_after_version_read(path: Path) -> str:
        nonlocal calls
        version = original(path)
        calls += 1
        if calls == 1:
            report.write_text(_report_html("report-secret", "version-2"), encoding="utf-8")
        return version

    try:
        with mock.patch.object(
            server_module,
            "review_report_version",
            side_effect=replace_after_version_read,
        ):
            stream = urllib.request.urlopen(
                f"{handle.base_url}/api/v1/review-events?{query}",
                timeout=5,
            )
            try:
                assert stream.readline() == b"event: report-content\n"
                assert stream.readline() == b"data: {}\n"
                assert stream.readline() == b"\n"
            finally:
                stream.close()
        assert calls >= 2
    finally:
        handle.stop()


def test_diff_report_feedback_server_reconciles_cross_process_reply(tmp_path: Path) -> None:
    from agent_tools.agent_workspace.components.diff_report_feedback.src.review_feedback import (
        accept_review_feedback_submission,
        append_review_thread_reply,
        review_feedback_submission,
        review_feedback_thread_ids,
    )

    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    submission = review_feedback_submission(
        tmp_path,
        {
            "id": str(uuid.uuid4()),
            "report": report.as_uri(),
            "report_token": "report-secret",
            "items": [
                {"file": "app.py", "line": 3, "side": "new", "text": "Check this."}
            ],
        },
    )
    accept_review_feedback_submission(submission)
    thread_id = review_feedback_thread_ids(submission)[0]
    handle = start_diff_report_feedback_server(tmp_path, port=0)
    query = urllib.parse.urlencode(
        {"report": report.as_uri(), "report_token": "report-secret"}
    )
    stream = urllib.request.urlopen(
        f"{handle.base_url}/api/v1/review-events?{query}",
        timeout=5,
    )
    try:
        assert stream.readline() == b"event: ready\n"
        assert stream.readline() == b"data: {}\n"
        assert stream.readline() == b"\n"

        append_review_thread_reply(
            report.parents[2],
            thread_id,
            "Stored without sending an HTTP notify.",
        )

        assert stream.readline() == b"event: review-threads\n"
        assert stream.readline() == b"data: {}\n"
        assert stream.readline() == b"\n"
    finally:
        stream.close()
        handle.stop()


def test_diff_report_feedback_server_stop_closes_open_review_stream(tmp_path: Path) -> None:
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    handle = start_diff_report_feedback_server(tmp_path, port=0)
    query = urllib.parse.urlencode(
        {"report": report.as_uri(), "report_token": "report-secret"}
    )
    stream = urllib.request.urlopen(
        f"{handle.base_url}/api/v1/review-events?{query}",
        timeout=5,
    )
    assert stream.readline() == b"event: ready\n"
    assert stream.readline() == b"data: {}\n"
    assert stream.readline() == b"\n"

    started = time.monotonic()
    handle.stop()

    assert time.monotonic() - started < 2.0
    assert stream.readline() == b""
    stream.close()


def test_diff_report_feedback_server_rejects_unauthorized_or_external_review_feedback(
    tmp_path: Path,
) -> None:
    report = tmp_path / "tasks" / "sample" / "report" / "diff" / "review.html"
    report.parent.mkdir(parents=True)
    report.write_text(_report_html("report-secret"), encoding="utf-8")
    payload = {
        "id": str(uuid.uuid4()),
        "report": report.as_uri(),
        "report_token": "report-secret",
        "items": [{"file": "a.py", "line": 1, "side": "new", "text": "Check this."}],
    }
    handle = start_diff_report_feedback_server(tmp_path, port=0)
    try:
        _json_post(
            f"{handle.base_url}/api/v1/review-feedback",
            {**payload, "report_token": "wrong"},
            expected_status=400,
        )
        _json_post(
            f"{handle.base_url}/api/v1/review-feedback",
            payload,
            origin="https://example.com",
            expected_status=403,
        )
        assert not (report.parent / "review-feedback.sqlite3").exists()
    finally:
        handle.stop()


def test_diff_report_feedback_server_rejects_paths_outside_drawio(tmp_path: Path) -> None:
    handle = start_diff_report_feedback_server(tmp_path, port=0)
    try:
        bad_url = (
            f"{handle.base_url}/api/v1/artifact"
            "?task=tasks/sample"
            "&path=report/diff/report.json"
        )
        request = urllib.request.Request(bad_url, data=b"{}", method="PUT")

        try:
            urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as error:
            assert error.code == 400
        else:
            raise AssertionError("unsafe path was accepted")
    finally:
        handle.stop()


def test_diff_report_feedback_server_edits_agent_diagram_json(tmp_path: Path) -> None:
    handle = start_diff_report_feedback_server(tmp_path, port=0)
    try:
        comments = tmp_path / "tasks" / "sample" / "report" / "diff" / "comments.json"
        comments.parent.mkdir(parents=True)
        comments.write_text(
            json.dumps(
                {
                    "diagrams": {
                        "flow": {
                            "title": "Generated flow",
                            "source": "../puml/flow.puml",
                            "svg": "../puml/flow.svg",
                            "agent_diagram": {
                                "type": "component_graph",
                                "nodes": [{"id": "a", "label": "A"}],
                            },
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        url = (
            f"{handle.base_url}/api/v1/agent-diagram/source"
            "?task=tasks/sample"
            "&comments=report/diff/comments.json"
            "&diagram=flow"
        )
        source = _json_get(url)

        assert source["ok"] is True
        assert source["diagram"] == "flow"
        assert source["value"]["agent_diagram"]["nodes"] == [{"id": "a", "label": "A"}]

        updated = source["value"]
        updated["agent_diagram"]["nodes"] = [{"id": "b", "label": "B"}]
        with mock.patch(
            "agent_tools.agent_workspace.components.diff_report_feedback.src.server.agent_diagram_artifacts",
            return_value=('@startuml\ncomponent "B" as b\n@enduml\n', "<svg><text>B</text></svg>"),
        ):
            request = urllib.request.Request(
                url,
                data=json.dumps({"value": updated}).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            rendered = json.loads(urllib.request.urlopen(request, timeout=5).read().decode("utf-8"))

        assert rendered["ok"] is True
        assert rendered["diagram"] == "flow"
        assert "B" in rendered["source"]
        assert rendered["svg"] == "<svg><text>B</text></svg>"
        assert '"label": "B"' in comments.read_text(encoding="utf-8")
        assert "B" in (tmp_path / "tasks" / "sample" / "report" / "puml" / "flow.puml").read_text(encoding="utf-8")
        assert (tmp_path / "tasks" / "sample" / "report" / "puml" / "flow.svg").read_text(
            encoding="utf-8"
        ) == "<svg><text>B</text></svg>"
    finally:
        handle.stop()


def test_diff_report_feedback_server_edits_agent_diagram_plantuml_as_json(tmp_path: Path) -> None:
    handle = start_diff_report_feedback_server(tmp_path, port=0)
    try:
        comments = tmp_path / "tasks" / "sample" / "report" / "diff" / "comments.json"
        comments.parent.mkdir(parents=True)
        comments.write_text(
            json.dumps(
                {
                    "diagrams": {
                        "flow": {
                            "title": "Generated flow",
                            "source": "../puml/flow.puml",
                            "svg": "../puml/flow.svg",
                            "agent_diagram": {
                                "type": "component_graph",
                                "nodes": [{"id": "a", "label": "A"}],
                            },
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        url = (
            f"{handle.base_url}/api/v1/agent-diagram/source"
            "?task=tasks/sample"
            "&comments=report/diff/comments.json"
            "&diagram=flow"
        )
        source = _json_get(url)

        assert source["source_format"] == "plantuml"
        assert 'component "A" as a' in source["source"]

        next_source = source["source"].replace('component "A" as a', 'component "B" as b')
        with mock.patch(
            "agent_tools.agent_workspace.components.diff_report_feedback.src.server.agent_diagram_artifacts",
            return_value=('@startuml\ncomponent "B" as b\n@enduml\n', "<svg><text>B</text></svg>"),
        ):
            request = urllib.request.Request(
                url,
                data=json.dumps({"source_format": "plantuml", "source": next_source}).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            rendered = json.loads(urllib.request.urlopen(request, timeout=5).read().decode("utf-8"))

        assert rendered["ok"] is True
        payload = json.loads(comments.read_text(encoding="utf-8"))
        assert payload["diagrams"]["flow"]["agent_diagram"]["nodes"] == [{"id": "b", "label": "B"}]
        assert "B" in (tmp_path / "tasks" / "sample" / "report" / "puml" / "flow.puml").read_text(encoding="utf-8")
    finally:
        handle.stop()


def test_diff_report_feedback_server_previews_agent_diagram_plantuml_without_writing(
    tmp_path: Path,
) -> None:
    handle = start_diff_report_feedback_server(tmp_path, port=0)
    try:
        comments = tmp_path / "tasks" / "sample" / "report" / "diff" / "comments.json"
        comments.parent.mkdir(parents=True)
        comments.write_text(
            json.dumps(
                {
                    "diagrams": {
                        "flow": {
                            "title": "Generated flow",
                            "source": "../puml/flow.puml",
                            "svg": "../puml/flow.svg",
                            "agent_diagram": {
                                "type": "component_graph",
                                "nodes": [{"id": "a", "label": "A"}],
                            },
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        url = (
            f"{handle.base_url}/api/v1/agent-diagram/preview"
            "?task=tasks/sample"
            "&comments=report/diff/comments.json"
            "&diagram=flow"
        )
        source = '@startuml\ncomponent "Preview" as preview\n@enduml\n'
        with mock.patch(
            "agent_tools.agent_workspace.components.diff_report_feedback.src.server.agent_diagram_artifacts",
            return_value=("@startuml\ncomponent \"Preview\" as preview\n@enduml\n", "<svg><text>Preview</text></svg>"),
        ):
            request = urllib.request.Request(
                url,
                data=json.dumps({"source_format": "plantuml", "source": source}).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            rendered = json.loads(urllib.request.urlopen(request, timeout=5).read().decode("utf-8"))

        assert rendered["ok"] is True
        assert rendered["svg"] == "<svg><text>Preview</text></svg>"
        payload = json.loads(comments.read_text(encoding="utf-8"))
        assert payload["diagrams"]["flow"]["agent_diagram"]["nodes"] == [{"id": "a", "label": "A"}]
        assert not (tmp_path / "tasks" / "sample" / "report" / "puml" / "flow.puml").exists()
    finally:
        handle.stop()


def test_diff_report_feedback_server_returns_diagnostic_svg_for_plantuml_preview_error(
    tmp_path: Path,
) -> None:
    handle = start_diff_report_feedback_server(tmp_path, port=0)
    try:
        comments = tmp_path / "tasks" / "sample" / "report" / "diff" / "comments.json"
        comments.parent.mkdir(parents=True)
        comments.write_text(
            json.dumps(
                {
                    "diagrams": {
                        "flow": {
                            "title": "Generated flow",
                            "agent_diagram": {
                                "type": "component_graph",
                                "nodes": [{"id": "a", "label": "A"}],
                            },
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        url = (
            f"{handle.base_url}/api/v1/agent-diagram/preview"
            "?task=tasks/sample"
            "&comments=report/diff/comments.json"
            "&diagram=flow"
        )
        source = '@startuml\nrectangle "Raw PlantUML" as raw\ncomponent "A" as a\n@enduml\n'
        with mock.patch(
            "agent_tools.agent_workspace.components.diff_report_feedback.src.server.render_plantuml_source_svg",
            return_value="<svg><text>PlantUML diagnostic</text></svg>",
        ):
            request = urllib.request.Request(
                url,
                data=json.dumps({"source_format": "plantuml", "source": source}).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            try:
                urllib.request.urlopen(request, timeout=5)
            except urllib.error.HTTPError as error:
                rendered = json.loads(error.read().decode("utf-8"))
                assert error.code == 400
            else:
                raise AssertionError("invalid PlantUML subset preview unexpectedly succeeded")

        assert "unsupported component_graph PlantUML line" in rendered["error"]
        assert rendered["svg"] == "<svg><text>PlantUML diagnostic</text></svg>"
        assert rendered["source"] == source
    finally:
        handle.stop()


def _json_get(url: str) -> dict[str, object]:
    return json.loads(urllib.request.urlopen(url, timeout=5).read().decode("utf-8"))


def _json_post(
    url: str,
    payload: object,
    *,
    expected_status: int,
    origin: str | None = None,
) -> dict[str, object]:
    headers = {
        "Content-Type": "application/json; charset=utf-8",
    }
    if origin is not None:
        headers["Origin"] = origin
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        response = urllib.request.urlopen(request, timeout=5)
    except urllib.error.HTTPError as error:
        assert error.code == expected_status
        return json.loads(error.read().decode("utf-8"))
    with response:
        assert response.status == expected_status
        return json.loads(response.read().decode("utf-8"))


def _json_patch(
    url: str,
    payload: object,
    *,
    expected_status: int,
) -> dict[str, object]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="PATCH",
    )
    try:
        response = urllib.request.urlopen(request, timeout=5)
    except urllib.error.HTTPError as error:
        assert error.code == expected_status
        return json.loads(error.read().decode("utf-8"))
    with response:
        assert response.status == expected_status
        return json.loads(response.read().decode("utf-8"))


def _report_html(token: str, version: str | None = None) -> str:
    version_meta = (
        '<meta name="agent-workspace-review-feedback-version" '
        f'content="{version}">'
        if version is not None
        else ""
    )
    return (
        '<html><head><meta name="agent-workspace-review-feedback-token" '
        f'content="{token}">{version_meta}</head></html>'
    )
