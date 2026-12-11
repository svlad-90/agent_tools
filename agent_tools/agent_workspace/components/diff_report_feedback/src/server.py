from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime
from datetime import timezone
from functools import lru_cache
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sqlite3
import threading
import time
from typing import Any
from typing import Callable
from typing import cast
from urllib.parse import parse_qs
from urllib.parse import urlparse

from markdown_it import MarkdownIt

from agent_tools.tools.diff_report.agent_diagram import agent_diagram_artifacts
from agent_tools.tools.diff_report.agent_diagram import compile_agent_diagram
from agent_tools.tools.diff_report.agent_diagram import merge_agent_diagram_variant
from agent_tools.tools.diff_report.agent_diagram import parse_agent_diagram_source
from agent_tools.tools.diff_report.agent_diagram import render_plantuml_source_svg
from agent_tools.tools.diff_report.models import DiffReportError

from .review_feedback import ReviewFeedbackDelivery
from .review_feedback import ReviewFeedbackConflictError
from .review_feedback import ReviewFeedbackSink
from .review_feedback import ReviewFeedbackSubmission
from .review_feedback import ReviewFeedbackRequest
from .review_feedback import ReviewThreadReply
from .review_feedback import ReviewReportTooLargeError
from .review_feedback import ReviewThreadNotFoundError
from .review_feedback import accept_review_feedback_submission
from .review_feedback import accept_user_review_thread_reply
from .review_feedback import authorized_review_report
from .review_feedback import authorized_review_report_content
from .review_feedback import complete_review_feedback_submission
from .review_feedback import complete_review_feedback_request
from .review_feedback import expire_review_delivery
from .review_feedback import retry_review_delivery
from .review_feedback import complete_user_review_thread_reply
from .review_feedback import claim_queued_review_feedback_request
from .review_feedback import read_report_threads
from .review_feedback import resolve_review_report_path
from .review_feedback import prepare_review_feedback_for_delivery
from .review_feedback import review_feedback_submission
from .review_feedback import review_feedback_thread_ids
from .review_feedback import review_report_version
from .review_feedback import review_report_revision
from .review_feedback import update_review_thread
from .review_feedback import queued_review_feedback_requests


DIFF_REPORT_FEEDBACK_CAPABILITIES = (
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
)
DIFF_REPORT_FEEDBACK_PORTS = tuple(range(8765, 8770))
_MAX_ARTIFACT_BYTES = 10 * 1024 * 1024
_MAX_REVIEW_FEEDBACK_BYTES = 256 * 1024
_MAX_REVIEW_REPORT_BYTES = 64 * 1024 * 1024
_JSON_CONTENT_TYPE = "application/json; charset=utf-8"
_ARTIFACT_ROOTS = ("tasks/*/report/drawio",)
_REVIEW_MESSAGE_MARKDOWN = MarkdownIt("js-default", {"breaks": True}).disable("image")


@lru_cache(maxsize=256)
def _render_review_message(body: str) -> str:
    return _REVIEW_MESSAGE_MARKDOWN.render(body)


@dataclass(frozen=True)
class DiffReportFeedbackServerHandle:
    server: DiffReportFeedbackServer
    thread: threading.Thread
    host: str
    port: int

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def stop(self, *, wait: bool = True) -> None:
        self.server.review_retries.close(wait=wait)
        self.server.review_events.close(wait=wait)
        if not wait:
            threading.Thread(
                target=self._finish_stop,
                name="diff-report-feedback-stop",
                daemon=True,
            ).start()
            return
        self._finish_stop()

    def publish_agent_progress(self, payload: dict[str, object]) -> bool:
        return self.server.review_events.publish_agent_progress(payload)

    def publish_approval(
        self,
        task_path: Path,
        event: str,
        approval: dict[str, object],
    ) -> bool:
        if not self.server.approvals.publish(task_path, event, approval):
            return False
        return self.server.review_events.publish_approval_event(
            task_path,
            event,
            approval,
        )

    def _finish_stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class DiffReportFeedbackServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        workspace: Path,
        review_feedback_sink: ReviewFeedbackSink | None = None,
        approval_decision_sink: Callable[[str, str], tuple[bool, str]] | None = None,
    ) -> None:
        super().__init__(server_address, DiffReportFeedbackRequestHandler)
        self.workspace = workspace.resolve()
        self.capabilities = DIFF_REPORT_FEEDBACK_CAPABILITIES
        self.review_feedback_sink = review_feedback_sink
        self.approval_decision_sink = approval_decision_sink
        self.approvals = ApprovalRegistry()
        self.review_events = ReviewEventHub()
        self.review_retries = ReviewFeedbackRetryWorker(
            self.workspace,
            review_feedback_sink,
            self.review_events,
            self.approvals,
        )


class ReviewEventHub:
    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._versions: dict[str, int] = {}
        self._closed = False
        self._active_streams = 0
        self._connections: set[socket.socket] = set()
        self._agent_event_id = 0
        self._agent_events: dict[str, deque[tuple[int, dict[str, object]]]] = {}
        self._delivery_activity: dict[str, dict[str, datetime]] = {}
        self._ended_sessions: dict[str, dict[str, datetime]] = {}

    def current(self, report_path: Path) -> int:
        with self._condition:
            return self._versions.get(str(report_path), 0)

    def publish(self, report_path: Path) -> None:
        key = str(report_path)
        with self._condition:
            if self._closed:
                return
            self._versions[key] = self._versions.get(key, 0) + 1
            self._condition.notify_all()

    def publish_agent_progress(self, payload: dict[str, object]) -> bool:
        task_dir = payload.get("task_dir")
        if not isinstance(task_dir, str) or not task_dir:
            return False
        event = {
            key: payload[key]
            for key in (
                "agent_type",
                "session_id",
                "status_event",
                "tool_name",
                "outcome",
                "updated_at",
            )
            if isinstance(payload.get(key), str)
        }
        if not event.get("session_id") or not event.get("status_event"):
            return False
        with self._condition:
            if self._closed:
                return False
            self._agent_event_id += 1
            event["id"] = self._agent_event_id
            events = self._agent_events.setdefault(task_dir, deque(maxlen=100))
            events.append((self._agent_event_id, event))
            if event.get("agent_type"):
                destination = f"{event['agent_type']}:{event['session_id']}"
                observed_at = datetime.now(timezone.utc)
                updated_at = event.get("updated_at")
                if isinstance(updated_at, str):
                    try:
                        timestamp = datetime.fromisoformat(updated_at)
                        if timestamp.tzinfo is not None:
                            observed_at = min(timestamp, observed_at)
                    except ValueError:
                        pass
                events_by_task = (
                    self._ended_sessions if event["status_event"] == "session_ended"
                    else self._delivery_activity
                )
                recent = events_by_task.setdefault(task_dir, {})
                recent[destination] = max(recent.get(destination, observed_at), observed_at)
            self._condition.notify_all()
        return True

    def delivery_activity(self, task_path: Path) -> tuple[dict[str, datetime], dict[str, datetime]]:
        with self._condition:
            key = str(task_path)
            return dict(self._delivery_activity.get(key, {})), dict(self._ended_sessions.get(key, {}))

    def current_agent_event(self, task_path: Path) -> int:
        with self._condition:
            events = self._agent_events.get(str(task_path.resolve()))
            return events[-1][0] if events else 0

    def publish_approval_event(
        self,
        task_path: Path,
        event_name: str,
        approval: dict[str, object],
    ) -> bool:
        event: dict[str, object] = {
            "status_event": f"approval-{event_name}",
            "approval": dict(approval),
        }
        with self._condition:
            if self._closed:
                return False
            self._agent_event_id += 1
            event["id"] = self._agent_event_id
            events = self._agent_events.setdefault(
                str(task_path.resolve()),
                deque(maxlen=100),
            )
            events.append((self._agent_event_id, event))
            if approval.get("thread_id"):
                destination = f"codex:{approval['thread_id']}"
                self._delivery_activity.setdefault(str(task_path.resolve()), {})[destination] = datetime.now(timezone.utc)
            self._condition.notify_all()
        return True

    def agent_events_since(
        self,
        task_path: Path,
        event_id: int,
    ) -> list[tuple[int, dict[str, object]]]:
        with self._condition:
            events = self._agent_events.get(str(task_path.resolve()), ())
            return [(item_id, dict(payload)) for item_id, payload in events if item_id > event_id]

    def close(self, *, wait: bool = True) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()
            for connection in tuple(self._connections):
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            if wait:
                self._condition.wait_for(lambda: self._active_streams == 0, timeout=1.0)

    def open_stream(self, connection: socket.socket) -> bool:
        with self._condition:
            if self._closed:
                return False
            self._active_streams += 1
            self._connections.add(connection)
            return True

    def close_stream(self, connection: socket.socket) -> None:
        with self._condition:
            self._active_streams -= 1
            self._connections.discard(connection)
            self._condition.notify_all()

    def wait(
        self,
        report_path: Path,
        version: int,
        agent_event_id: int,
        timeout: float,
    ) -> tuple[int, int, bool]:
        key = str(report_path)
        task_key = str(report_path.parents[2].resolve())
        with self._condition:
            self._condition.wait_for(
                lambda: (
                    self._closed
                    or self._versions.get(key, 0) != version
                    or (
                        self._agent_events.get(task_key)
                        and self._agent_events[task_key][-1][0] != agent_event_id
                    )
                ),
                timeout=timeout,
            )
            events = self._agent_events.get(task_key)
            next_agent_event_id = events[-1][0] if events else 0
            return self._versions.get(key, 0), next_agent_event_id, self._closed


class ApprovalRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending_by_task: dict[str, dict[str, dict[str, object]]] = {}

    def publish(
        self,
        task_path: Path,
        event: str,
        approval: dict[str, object],
    ) -> bool:
        token = approval.get("token")
        if not isinstance(token, str) or not token:
            return False
        task_key = str(task_path.resolve())
        with self._lock:
            pending = self._pending_by_task.setdefault(task_key, {})
            if event == "requested":
                pending[token] = dict(approval)
            elif event in {"resolved", "unavailable"}:
                pending.pop(token, None)
            else:
                return False
        return True

    def list_pending(self, task_path: Path) -> list[dict[str, object]]:
        with self._lock:
            pending = self._pending_by_task.get(str(task_path.resolve()), {})
            return [dict(approval) for approval in pending.values()]

    def contains(self, task_path: Path, token: str) -> bool:
        with self._lock:
            return token in self._pending_by_task.get(str(task_path.resolve()), {})


def _deliver_claimed_request(
    request: ReviewFeedbackRequest,
    sink: ReviewFeedbackSink | None,
) -> ReviewFeedbackDelivery:
    if sink is None:
        return ReviewFeedbackDelivery("queued")
    try:
        prepared = prepare_review_feedback_for_delivery(request)
    except (OSError, RuntimeError, sqlite3.Error) as error:
        # Preparing a prompt does not send anything to the agent.
        return ReviewFeedbackDelivery("queued", error=str(error))
    if prepared is None:
        return ReviewFeedbackDelivery("delivered")
    try:
        delivery = sink(prepared)
    except Exception as error:  # noqa: BLE001 - the sink may already have sent the request.
        return ReviewFeedbackDelivery("unknown", error=str(error))
    if delivery.status not in {"delivered", "queued", "unknown"}:
        return ReviewFeedbackDelivery("unknown", error=f"unsupported delivery status: {delivery.status}")
    return delivery


class ReviewFeedbackRetryWorker:
    _INTERVAL_SECONDS = 1.0

    def __init__(
        self,
        workspace: Path,
        sink: ReviewFeedbackSink | None,
        review_events: ReviewEventHub,
        approvals: ApprovalRegistry,
    ) -> None:
        self._workspace = workspace
        self._sink = sink
        self._review_events = review_events
        self._approvals = approvals
        self._condition = threading.Condition()
        self._pending: dict[tuple[str, str], ReviewFeedbackRequest] = {}
        self._completion_pending: dict[tuple[str, str], ReviewFeedbackDelivery] = {}
        self._closed = False
        self._recovery_cutoff = datetime.now(timezone.utc).isoformat()
        self._thread: threading.Thread | None = None
        if sink is not None:
            self._thread = threading.Thread(
                target=self._run,
                name="diff-review-retry",
                daemon=True,
            )
            self._thread.start()

    def enqueue(self, request: ReviewFeedbackRequest) -> None:
        if self._sink is None:
            return
        with self._condition:
            if self._closed:
                return
            self._pending[self._request_key(request)] = request
            self._condition.notify_all()

    def defer_completion(self, request: ReviewFeedbackRequest, delivery: ReviewFeedbackDelivery) -> None:
        with self._condition:
            if self._closed:
                return
            key = self._request_key(request)
            self._pending[key] = request
            self._completion_pending[key] = delivery
            self._condition.notify_all()

    def expire(self, task_path: Path, report: str) -> None:
        activity, ended_sessions = self._review_events.delivery_activity(task_path)
        expire_review_delivery(
            task_path,
            report,
            activity=activity,
            ended_sessions=ended_sessions,
            waiting_for_approval={
                f"codex:{approval['thread_id']}" for approval in self._approvals.list_pending(task_path)
                if approval.get("thread_id")
            },
        )

    def close(self, *, wait: bool = True) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        if wait and self._thread is not None:
            self._thread.join()

    def _run(self) -> None:
        try:
            recovered = queued_review_feedback_requests(
                self._workspace,
                self._recovery_cutoff,
            )
        except (OSError, ValueError, sqlite3.Error):
            recovered = ()
        with self._condition:
            for request in recovered:
                self._pending[self._request_key(request)] = request
        while True:
            with self._condition:
                while not self._closed and not self._pending:
                    self._condition.wait()
                if self._closed:
                    return
                self._condition.wait(timeout=self._INTERVAL_SECONDS)
                if self._closed:
                    return
                pending = tuple(self._pending.values())
            for request in pending:
                self._retry(request)

    def _retry(self, request: ReviewFeedbackRequest) -> None:
        key = self._request_key(request)
        with self._condition:
            completion = self._completion_pending.get(key)
        if completion is not None:
            self._complete(request, completion)
            return
        try:
            self.expire(request.task_path, request.report)
            previous = claim_queued_review_feedback_request(request)
        except (OSError, RuntimeError, sqlite3.Error):
            return
        if previous is not None:
            if previous.status != "queued":
                self._remove(request)
            return
        self._complete(request, _deliver_claimed_request(request, self._sink))

    def _complete(
        self,
        request: ReviewFeedbackRequest,
        delivery: ReviewFeedbackDelivery,
    ) -> None:
        key = self._request_key(request)
        with self._condition:
            if self._closed:
                return
            try:
                complete_review_feedback_request(request, delivery)
            except (OSError, sqlite3.Error):
                self._completion_pending[key] = delivery
                return
            except RuntimeError:
                self._completion_pending.pop(key, None)
                self._pending.pop(key, None)
                return
            self._completion_pending.pop(key, None)
            if delivery.status != "queued":
                self._pending.pop(key, None)
        if delivery.status != "queued":
            self._review_events.publish(request.report_path)

    def _remove(self, request: ReviewFeedbackRequest) -> None:
        with self._condition:
            key = self._request_key(request)
            self._pending.pop(key, None)
            self._completion_pending.pop(key, None)

    @staticmethod
    def _request_key(request: ReviewFeedbackRequest) -> tuple[str, str]:
        if isinstance(request, ReviewFeedbackSubmission):
            return str(request.task_path), f"submission:{request.submission_id}"
        if isinstance(request, ReviewThreadReply):
            return str(request.task_path), f"reply:{request.message_id}"
        raise TypeError(f"unsupported review feedback request: {type(request)!r}")

class DiffReportFeedbackRequestHandler(BaseHTTPRequestHandler):
    server: DiffReportFeedbackServer

    def do_OPTIONS(self) -> None:
        self._send_empty(HTTPStatus.NO_CONTENT)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/v1/handshake":
            self._handle_handshake()
            return
        if parsed.path == "/api/v1/artifact":
            self._handle_get_artifact(parse_qs(parsed.query))
            return
        if parsed.path == "/api/v1/agent-diagram/source":
            self._handle_get_agent_diagram_source(parse_qs(parsed.query))
            return
        if parsed.path == "/api/v1/review-threads":
            self._handle_get_review_threads(parse_qs(parsed.query))
            return
        if parsed.path == "/api/v1/review-report-content":
            self._handle_get_review_report_content(parse_qs(parsed.query))
            return
        if parsed.path == "/api/v1/review-events":
            self._handle_review_events(parse_qs(parsed.query))
            return
        if parsed.path == "/api/v1/approvals":
            self._handle_get_approvals(parse_qs(parsed.query))
            return
        self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def do_PUT(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/v1/artifact":
            self._handle_put_artifact(parse_qs(parsed.query))
            return
        self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/v1/agent-diagram/source":
            self._handle_put_agent_diagram_source(parse_qs(parsed.query))
            return
        if parsed.path == "/api/v1/agent-diagram/preview":
            self._handle_preview_agent_diagram(parse_qs(parsed.query))
            return
        if parsed.path == "/api/v1/review-feedback":
            self._handle_review_feedback()
            return
        if parsed.path == "/api/v1/review-thread/reply":
            self._handle_review_thread_reply()
            return
        if parsed.path == "/api/v1/review-events/notify":
            self._handle_notify_review_events()
            return
        if parsed.path == "/api/v1/approval/decision":
            self._handle_approval_decision()
            return
        self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def do_PATCH(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/v1/review-thread":
            self._handle_update_review_thread()
            return
        self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def _handle_handshake(self) -> None:
        self._send_json(
            {
                "ok": True,
                "workspace": str(self.server.workspace),
                "capabilities": list(self.server.capabilities),
                "artifact_roots": list(_ARTIFACT_ROOTS),
                "review_feedback": {
                    "delivery": "agent" if self.server.review_feedback_sink is not None else "queue",
                },
            }
        )

    def _handle_review_feedback(self) -> None:
        if not self._review_feedback_request_is_authorized():
            self._send_json(
                {"error": "review feedback request is not authorized"},
                HTTPStatus.FORBIDDEN,
            )
            return
        try:
            payload = self._read_json_body(_MAX_REVIEW_FEEDBACK_BYTES)
            submission = review_feedback_submission(self.server.workspace, payload)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            self._send_json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            return

        try:
            queue_path, previous_delivery = accept_review_feedback_submission(submission)
        except ReviewFeedbackConflictError as error:
            self._send_json({"error": str(error)}, HTTPStatus.CONFLICT)
            return
        except (OSError, RuntimeError, sqlite3.Error) as error:
            self._send_json({"error": str(error)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if previous_delivery is not None:
            if previous_delivery.status == "queued":
                self.server.review_retries.enqueue(submission)
                self.server.review_events.publish(submission.report_path)
            self._send_review_feedback_response(submission, previous_delivery, queue_path)
            return

        delivery = _deliver_claimed_request(submission, self.server.review_feedback_sink)
        try:
            complete_review_feedback_submission(submission, delivery)
        except (OSError, sqlite3.Error):
            self.server.review_retries.defer_completion(submission, delivery)
        except RuntimeError as error:
            self._send_json({"error": str(error)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if delivery.status == "queued":
            self.server.review_retries.enqueue(submission)

        self.server.review_events.publish(submission.report_path)
        self._send_review_feedback_response(submission, delivery, queue_path)

    def _handle_get_review_threads(self, query: dict[str, list[str]]) -> None:
        if not self._review_feedback_request_is_authorized():
            self._send_json({"error": "review feedback request is not authorized"}, HTTPStatus.FORBIDDEN)
            return
        try:
            raw_report = self._single_query_value(query, "report")
            raw_token = self._single_query_value(query, "report_token")
            initial_path, _ = resolve_review_report_path(self.server.workspace, raw_report)
            signature = _report_file_signature(initial_path)
            report_path, task_path, report = authorized_review_report(self.server.workspace, raw_report, raw_token)
            self.server.review_retries.expire(task_path, report)
            current_path, _ = resolve_review_report_path(self.server.workspace, raw_report)
            if report_path != initial_path or current_path != initial_path or _report_file_signature(current_path) != signature:
                _, task_path, report = authorized_review_report(self.server.workspace, raw_report, raw_token)
            threads = read_report_threads(task_path, report)
        except (OSError, ValueError, sqlite3.Error) as error:
            self._send_json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            return
        if query.get("message_format") == ["html"]:
            for thread in threads:
                for message in cast(list[dict[str, object]], thread["messages"]):
                    message["body_html"] = _render_review_message(cast(str, message["body"]))
        payload = {"ok": True, "report": report, "threads": threads}
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        self._send_bytes(data.encode("utf-8"), _JSON_CONTENT_TYPE)

    def _handle_get_review_report_content(self, query: dict[str, list[str]]) -> None:
        if not self._review_feedback_request_is_authorized():
            self._send_json(
                {"error": "review report request is not authorized"},
                HTTPStatus.FORBIDDEN,
            )
            return
        try:
            content = authorized_review_report_content(
                self.server.workspace,
                self._single_query_value(query, "report"),
                self._single_query_value(query, "report_token"),
                _MAX_REVIEW_REPORT_BYTES,
            )
        except ReviewReportTooLargeError as error:
            self._send_json(
                {"error": str(error)},
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            )
            return
        except (OSError, ValueError) as error:
            self._send_json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            return
        self._send_bytes(content, "text/html; charset=utf-8")

    def _handle_get_approvals(self, query: dict[str, list[str]]) -> None:
        if not self._review_feedback_request_is_authorized():
            self._send_json(
                {"error": "approval request is not authorized"},
                HTTPStatus.FORBIDDEN,
            )
            return
        try:
            _report_path, task_path, _report = authorized_review_report(
                self.server.workspace,
                self._single_query_value(query, "report"),
                self._single_query_value(query, "report_token"),
            )
        except (OSError, ValueError) as error:
            self._send_json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            return
        self._send_json(
            {
                "ok": True,
                "approvals": self.server.approvals.list_pending(task_path),
            },
        )

    def _handle_approval_decision(self) -> None:
        if not self._review_feedback_request_is_authorized():
            self._send_json(
                {"error": "approval decision is not authorized"},
                HTTPStatus.FORBIDDEN,
            )
            return
        try:
            payload = self._read_json_body(_MAX_REVIEW_FEEDBACK_BYTES)
            if not isinstance(payload, dict):
                raise ValueError("approval decision payload must be an object")
            _report_path, task_path, _report = authorized_review_report(
                self.server.workspace,
                payload.get("report"),
                payload.get("report_token"),
            )
            token = payload.get("approval_token")
            action = payload.get("action")
            if not isinstance(token, str) or not token:
                raise ValueError("approval_token must be a non-empty string")
            if not isinstance(action, str) or not action:
                raise ValueError("action must be a non-empty string")
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            self._send_json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            return
        if not self.server.approvals.contains(task_path, token):
            self._send_json(
                {"error": "approval request is no longer pending"},
                HTTPStatus.CONFLICT,
            )
            return
        sink = self.server.approval_decision_sink
        if sink is None:
            self._send_json(
                {"error": "approval decision delivery is unavailable"},
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
            return
        accepted, error = sink(token, action)
        if not accepted:
            self._send_json(
                {"error": error or "approval decision was not accepted"},
                HTTPStatus.CONFLICT,
            )
            return
        self._send_json({"ok": True})

    def _handle_review_thread_reply(self) -> None:
        if not self._review_feedback_request_is_authorized():
            self._send_json(
                {"error": "review feedback request is not authorized"},
                HTTPStatus.FORBIDDEN,
            )
            return
        try:
            payload = self._read_json_body(_MAX_REVIEW_FEEDBACK_BYTES)
            if not isinstance(payload, dict):
                raise ValueError("review reply payload must be an object")
            reply, previous_delivery = accept_user_review_thread_reply(
                self.server.workspace,
                payload.get("report"),
                payload.get("report_token"),
                payload.get("thread_id"),
                payload.get("id"),
                payload.get("body"),
            )
        except ReviewThreadNotFoundError as error:
            self._send_json({"error": str(error)}, HTTPStatus.NOT_FOUND)
            return
        except ReviewFeedbackConflictError as error:
            self._send_json({"error": str(error)}, HTTPStatus.CONFLICT)
            return
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, sqlite3.Error) as error:
            self._send_json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            return

        if previous_delivery is None:
            delivery = _deliver_claimed_request(reply, self.server.review_feedback_sink)
            try:
                complete_user_review_thread_reply(reply, delivery)
            except (OSError, sqlite3.Error):
                self.server.review_retries.defer_completion(reply, delivery)
            except RuntimeError as error:
                self._send_json({"error": str(error)}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return
        else:
            delivery = previous_delivery

        if delivery.status == "queued":
            self.server.review_retries.enqueue(reply)
        self.server.review_events.publish(reply.report_path)
        status = HTTPStatus.OK if delivery.status == "delivered" else HTTPStatus.ACCEPTED
        self._send_json(
            {
                "ok": True,
                "id": reply.message_id,
                "thread_id": reply.thread_id,
                "status": delivery.status,
                "destination": delivery.destination,
                "error": delivery.error,
            },
            status,
        )

    def _handle_update_review_thread(self) -> None:
        if not self._review_feedback_request_is_authorized():
            self._send_json({"error": "review feedback request is not authorized"}, HTTPStatus.FORBIDDEN)
            return
        try:
            payload = self._read_json_body(_MAX_REVIEW_FEEDBACK_BYTES)
            if not isinstance(payload, dict):
                raise ValueError("review thread payload must be an object")
            if payload.get("action") == "retry":
                request = retry_review_delivery(
                    self.server.workspace, payload.get("report"), payload.get("report_token"),
                    payload.get("id"), payload.get("message_id"),
                )
                if request is not None:
                    self.server.review_retries.enqueue(request)
                    self.server.review_events.publish(request.report_path)
                self._send_json({"ok": True, "queued": request is not None})
                return
            thread = update_review_thread(
                self.server.workspace,
                payload.get("report"),
                payload.get("report_token"),
                payload.get("id"),
                payload.get("action"),
            )
            report_path, _task_path, _report = authorized_review_report(
                self.server.workspace,
                payload.get("report"),
                payload.get("report_token"),
            )
        except ReviewThreadNotFoundError as error:
            self._send_json({"error": str(error)}, HTTPStatus.NOT_FOUND)
            return
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, sqlite3.Error) as error:
            self._send_json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            return
        self.server.review_events.publish(report_path)
        self._send_json({"ok": True, "thread": thread})

    def _handle_notify_review_events(self) -> None:
        if not self._review_feedback_request_is_authorized():
            self._send_json({"error": "review feedback request is not authorized"}, HTTPStatus.FORBIDDEN)
            return
        try:
            payload = self._read_json_body(_MAX_REVIEW_FEEDBACK_BYTES)
            if not isinstance(payload, dict):
                raise ValueError("review event payload must be an object")
            report_path, _task_path, report = authorized_review_report(
                self.server.workspace,
                payload.get("report"),
                payload.get("report_token"),
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            self._send_json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            return
        self.server.review_events.publish(report_path)
        self._send_json({"ok": True, "report": report})

    def _handle_review_events(self, query: dict[str, list[str]]) -> None:
        if not self._review_feedback_request_is_authorized():
            self._send_json({"error": "review feedback request is not authorized"}, HTTPStatus.FORBIDDEN)
            return
        try:
            connected_token = self._single_query_value(query, "report_token")
            connected_version = (query.get("report_version") or [""])[0]
            report_path, task_path, report = authorized_review_report(
                self.server.workspace,
                self._single_query_value(query, "report"),
                connected_token,
            )
        except (OSError, ValueError) as error:
            self._send_json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            return
        if not self.server.review_events.open_stream(self.connection):
            self._send_json({"error": "review event server is stopping"}, HTTPStatus.SERVICE_UNAVAILABLE)
            return
        try:
            self.close_connection = True
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self._send_cors_headers()
            self.end_headers()
            report_signature, current_report_version = _stable_report_version(report_path)
            if current_report_version != connected_version:
                self.wfile.write(b"event: report-content\ndata: {}\n\n")
                self.wfile.flush()
                return
            version = self.server.review_events.current(report_path)
            current_agent_event_id = self.server.review_events.current_agent_event(task_path)
            try:
                requested_agent_event_id = int(self.headers.get("Last-Event-ID", ""))
            except ValueError:
                requested_agent_event_id = current_agent_event_id
            agent_event_id = min(
                max(0, requested_agent_event_id),
                current_agent_event_id,
            )
            self.server.review_retries.expire(task_path, report)
            revision = review_report_revision(task_path, report)
            last_keepalive = time.monotonic()
            self.wfile.write(b"event: ready\ndata: {}\n\n")
            self.wfile.flush()
            while True:
                next_version, next_agent_event_id, closed = self.server.review_events.wait(
                    report_path,
                    version,
                    agent_event_id,
                    2.0,
                )
                if closed:
                    return
                next_report_signature = _report_file_signature(report_path)
                if next_report_signature != report_signature:
                    try:
                        stable_signature, current_version = _stable_report_version(report_path)
                    except (OSError, ValueError):
                        current_version = connected_version
                    else:
                        report_signature = stable_signature
                    if current_version != connected_version:
                        self.wfile.write(b"event: report-content\ndata: {}\n\n")
                        self.wfile.flush()
                        return
                self.server.review_retries.expire(task_path, report)
                next_revision = review_report_revision(task_path, report)
                changed = next_version != version or next_revision != revision
                version = next_version
                revision = next_revision
                sent = False
                if changed:
                    self.wfile.write(b"event: review-threads\ndata: {}\n\n")
                    self.wfile.flush()
                    last_keepalive = time.monotonic()
                    sent = True
                for event_id, payload in self.server.review_events.agent_events_since(
                    task_path,
                    agent_event_id,
                ):
                    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                    self.wfile.write(
                        f"id: {event_id}\nevent: agent-progress\ndata: {data}\n\n".encode("utf-8")
                    )
                    self.wfile.flush()
                    last_keepalive = time.monotonic()
                    sent = True
                agent_event_id = next_agent_event_id
                if not sent and time.monotonic() - last_keepalive >= 15.0:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last_keepalive = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        finally:
            self.server.review_events.close_stream(self.connection)

    def _send_review_feedback_response(
        self,
        submission: ReviewFeedbackSubmission,
        delivery: ReviewFeedbackDelivery,
        queue_path: Path,
    ) -> None:
        response = {
            "ok": True,
            "id": submission.submission_id,
            "status": delivery.status,
            "task": submission.task,
            "report": submission.report,
            "queue": self._workspace_relative(queue_path),
            "thread_ids": review_feedback_thread_ids(submission),
        }
        if delivery.destination is not None:
            response["destination"] = delivery.destination
        if delivery.error is not None:
            response["delivery_error"] = delivery.error
        status = HTTPStatus.OK if delivery.status == "delivered" else HTTPStatus.ACCEPTED
        self._send_json(response, status)

    def _review_feedback_request_is_authorized(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None or origin == "null":
            return True
        parsed = urlparse(origin)
        return parsed.scheme in {"http", "https"} and parsed.hostname in {
            "127.0.0.1",
            "::1",
            "localhost",
        }

    def _read_json_body(self, maximum_bytes: int) -> object:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise ValueError("Content-Length is required")
        try:
            size = int(raw_length)
        except ValueError as error:
            raise ValueError("invalid Content-Length") from error
        if size < 1 or size > maximum_bytes:
            raise ValueError(f"request body must be between 1 and {maximum_bytes} bytes")
        return json.loads(self.rfile.read(size).decode("utf-8"))

    @staticmethod
    def _single_query_value(query: dict[str, list[str]], name: str) -> str:
        values = query.get(name, [])
        if len(values) != 1 or not values[0]:
            raise ValueError(f"{name} is required exactly once")
        return values[0]

    def _handle_get_artifact(self, query: dict[str, list[str]]) -> None:
        try:
            path = self._resolve_artifact(query)
        except ValueError as error:
            self._send_json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            return
        if not path.is_file():
            self._send_json({"error": "artifact not found"}, HTTPStatus.NOT_FOUND)
            return
        try:
            data = path.read_bytes()
        except OSError as error:
            self._send_json({"error": str(error)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        self._send_bytes(data, self._content_type(path))

    def _handle_put_artifact(self, query: dict[str, list[str]]) -> None:
        try:
            path = self._resolve_artifact(query)
        except ValueError as error:
            self._send_json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            return
        content_length = self.headers.get("Content-Length")
        try:
            size = int(content_length or "0")
        except ValueError:
            self._send_json({"error": "invalid Content-Length"}, HTTPStatus.BAD_REQUEST)
            return
        if size < 0 or size > _MAX_ARTIFACT_BYTES:
            self._send_json({"error": "artifact is too large"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return
        try:
            data = self.rfile.read(size)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        except OSError as error:
            self._send_json({"error": str(error)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        self._send_json({"ok": True, "path": self._workspace_relative(path), "bytes": len(data)})

    def _handle_get_agent_diagram_source(self, query: dict[str, list[str]]) -> None:
        try:
            comments_path, diagram_key = self._agent_diagram_request(query)
            payload = self._read_comments_payload(comments_path)
            raw_diagram = self._raw_agent_diagram(payload, diagram_key)
            source = self._agent_diagram_source(payload, diagram_key, raw_diagram)
        except (OSError, ValueError, DiffReportError) as error:
            self._send_json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            return
        self._send_json(
            {
                "ok": True,
                "diagram": diagram_key,
                "value": raw_diagram,
                "source": source,
                "source_format": "json" if "variant_of" in raw_diagram else "plantuml",
            }
        )

    def _handle_put_agent_diagram_source(self, query: dict[str, list[str]]) -> None:
        try:
            comments_path, diagram_key = self._agent_diagram_request(query)
            content_length = self.headers.get("Content-Length")
            size = int(content_length or "0")
            if size < 0 or size > _MAX_ARTIFACT_BYTES:
                self._send_json({"error": "diagram JSON is too large"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return
            request_payload = json.loads(self.rfile.read(size).decode("utf-8"))
            if not isinstance(request_payload, dict):
                raise ValueError("request body must be an object")
            payload = self._read_comments_payload(comments_path)
            diagrams = payload.setdefault("diagrams", {})
            if not isinstance(diagrams, dict):
                raise ValueError("comments.diagrams must be an object")
            current_diagram = self._raw_agent_diagram(payload, diagram_key)
            if request_payload.get("source_format") == "plantuml":
                source = request_payload.get("source")
                if not isinstance(source, str):
                    raise ValueError("request source must be a string")
                if "variant_of" in current_diagram:
                    raise ValueError("PlantUML editing is only supported for base agent_diagram entries")
                next_diagram = dict(current_diagram)
                next_diagram["agent_diagram"] = parse_agent_diagram_source(source, diagram_key=diagram_key)
            else:
                if not isinstance(request_payload.get("value"), dict):
                    raise ValueError("request value must be an object")
                next_diagram = request_payload["value"]
            diagrams[diagram_key] = next_diagram
            raw_diagram = self._raw_agent_diagram(payload, diagram_key)
            source, svg = self._render_agent_diagram_entry(payload, comments_path, diagram_key, raw_diagram)
            comments_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except (OSError, ValueError, DiffReportError, json.JSONDecodeError) as error:
            self._send_json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            return
        self._send_json(
            {
                "ok": True,
                "diagram": diagram_key,
                "comments": self._workspace_relative(comments_path),
                "source": source,
                "svg": svg,
            }
        )

    def _handle_preview_agent_diagram(self, query: dict[str, list[str]]) -> None:
        try:
            _comments_path, diagram_key = self._agent_diagram_request(query)
            content_length = self.headers.get("Content-Length")
            size = int(content_length or "0")
            if size < 0 or size > _MAX_ARTIFACT_BYTES:
                self._send_json({"error": "diagram preview is too large"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return
            request_payload = json.loads(self.rfile.read(size).decode("utf-8"))
            if not isinstance(request_payload, dict):
                raise ValueError("request body must be an object")
            if request_payload.get("source_format") == "plantuml":
                source = request_payload.get("source")
                if not isinstance(source, str):
                    raise ValueError("request source must be a string")
                try:
                    agent_raw = parse_agent_diagram_source(source, diagram_key=diagram_key)
                except (ValueError, DiffReportError) as error:
                    diagnostic_svg = self._plantuml_diagnostic_svg(source, diagram_key)
                    payload: dict[str, Any] = {"error": str(error)}
                    if diagnostic_svg:
                        payload.update({"source": source, "svg": diagnostic_svg})
                    self._send_json(payload, HTTPStatus.BAD_REQUEST)
                    return
            else:
                value = request_payload.get("value")
                if not isinstance(value, dict):
                    raise ValueError("request value must be an object")
                if "agent_diagram" in value:
                    agent_raw = value["agent_diagram"]
                else:
                    agent_raw = value
                if not isinstance(agent_raw, dict):
                    raise ValueError("agent_diagram must be an object")
            source, svg = agent_diagram_artifacts(agent_raw, diagram_key=diagram_key)
        except (OSError, ValueError, DiffReportError, json.JSONDecodeError) as error:
            self._send_json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            return
        self._send_json(
            {
                "ok": True,
                "diagram": diagram_key,
                "source": source,
                "svg": svg,
            }
        )

    @staticmethod
    def _plantuml_diagnostic_svg(source: str, diagram_key: str) -> str | None:
        try:
            return render_plantuml_source_svg(source, diagram_key=diagram_key, allow_error_svg=True)
        except DiffReportError:
            return None

    def _agent_diagram_request(self, query: dict[str, list[str]]) -> tuple[Path, str]:
        comments_path = self._resolve_comments_file(query)
        diagram_key = _single_query_value(query, "diagram")
        if diagram_key is None or not diagram_key.strip():
            raise ValueError("diagram is required")
        return comments_path, diagram_key

    def _resolve_comments_file(self, query: dict[str, list[str]]) -> Path:
        raw_task = _single_query_value(query, "task")
        raw_path = _single_query_value(query, "comments")
        if raw_task is None or raw_path is None:
            raise ValueError("task and comments are required")
        task = Path(raw_task)
        comments = Path(raw_path)
        if task.is_absolute() or comments.is_absolute():
            raise ValueError("task and comments must be workspace-relative")
        if ".." in task.parts or ".." in comments.parts:
            raise ValueError("task and comments must not contain '..'")
        if len(task.parts) < 2 or task.parts[0] != "tasks":
            raise ValueError("task must be under tasks/")
        if len(comments.parts) < 3 or comments.parts[:2] != ("report", "diff") or comments.suffix != ".json":
            raise ValueError("comments path must be report/diff/*.json")
        path = (self.server.workspace / task / comments).resolve()
        root = (self.server.workspace / task / "report" / "diff").resolve()
        try:
            path.relative_to(root)
        except ValueError as error:
            raise ValueError("comments path escapes report/diff/") from error
        return path

    @staticmethod
    def _read_comments_payload(path: Path) -> dict[str, Any]:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("comments JSON must be an object")
        return payload

    @staticmethod
    def _raw_agent_diagram(payload: dict[str, Any], diagram_key: str) -> dict[str, Any]:
        diagrams = payload.get("diagrams")
        if not isinstance(diagrams, dict):
            raise ValueError("comments.diagrams must be an object")
        raw_diagram = diagrams.get(diagram_key)
        if not isinstance(raw_diagram, dict):
            raise ValueError("diagram entry must be an object")
        if "agent_diagram" not in raw_diagram and "variant_of" not in raw_diagram:
            raise ValueError("diagram is not an agent_diagram entry")
        return raw_diagram

    def _render_agent_diagram_entry(
        self,
        payload: dict[str, Any],
        comments_path: Path,
        diagram_key: str,
        raw_diagram: dict[str, Any],
    ) -> tuple[str | None, str]:
        if "variant_of" in raw_diagram:
            parent_id = str(raw_diagram["variant_of"])
            parent_raw = self._raw_agent_diagram(payload, parent_id)
            parent_agent = parent_raw.get("agent_diagram")
            if not isinstance(parent_agent, dict):
                raise ValueError("variant parent must define agent_diagram")
            agent_raw = merge_agent_diagram_variant(parent_agent, raw_diagram, diagram_key=diagram_key)
        else:
            agent_raw = raw_diagram.get("agent_diagram")
            if not isinstance(agent_raw, dict):
                raise ValueError("agent_diagram must be an object")
        source, svg = agent_diagram_artifacts(agent_raw, diagram_key=diagram_key)
        if "source" in raw_diagram:
            source_path = (comments_path.parent / str(raw_diagram["source"])).resolve()
            self._write_task_puml_artifact(source_path, comments_path, ".puml", source)
        if "svg" in raw_diagram:
            svg_path = (comments_path.parent / str(raw_diagram["svg"])).resolve()
            self._write_task_puml_artifact(svg_path, comments_path, ".svg", svg)
        return source if "source" in raw_diagram else None, svg

    def _agent_diagram_source(
        self,
        payload: dict[str, Any],
        diagram_key: str,
        raw_diagram: dict[str, Any],
    ) -> str | None:
        if "variant_of" in raw_diagram:
            parent_id = str(raw_diagram["variant_of"])
            parent_raw = self._raw_agent_diagram(payload, parent_id)
            parent_agent = parent_raw.get("agent_diagram")
            if not isinstance(parent_agent, dict):
                raise ValueError("variant parent must define agent_diagram")
            agent_raw = merge_agent_diagram_variant(parent_agent, raw_diagram, diagram_key=diagram_key)
        else:
            agent_raw = raw_diagram.get("agent_diagram")
            if not isinstance(agent_raw, dict):
                raise ValueError("agent_diagram must be an object")
        return compile_agent_diagram(agent_raw, diagram_key=diagram_key)

    def _write_task_puml_artifact(self, path: Path, comments_path: Path, suffix: str, text: str) -> None:
        task_root = comments_path.parents[2]
        root = (task_root / "report" / "puml").resolve()
        if path.suffix != suffix:
            raise ValueError(f"agent_diagram artifact must be {suffix}")
        try:
            path.relative_to(root)
        except ValueError as error:
            raise ValueError("agent_diagram artifacts must stay under report/puml/") from error
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _resolve_artifact(
        self,
        query: dict[str, list[str]],
        *,
        path_key: str = "path",
        allowed_root: str | None = None,
        allowed_suffixes: set[str] | None = None,
    ) -> Path:
        raw_task = _single_query_value(query, "task")
        raw_path = _single_query_value(query, path_key)
        if raw_task is None or raw_path is None:
            raise ValueError(f"task and {path_key} are required")
        task = Path(raw_task)
        artifact = Path(raw_path)
        if task.is_absolute() or artifact.is_absolute():
            raise ValueError(f"task and {path_key} must be workspace-relative")
        if ".." in task.parts or ".." in artifact.parts:
            raise ValueError(f"task and {path_key} must not contain '..'")
        if len(task.parts) < 2 or task.parts[0] != "tasks":
            raise ValueError("task must be under tasks/")
        if len(artifact.parts) < 3 or artifact.parts[0] != "report":
            raise ValueError("artifact path must be under report/drawio/")
        root_name = artifact.parts[1]
        allowed_roots = {allowed_root} if allowed_root is not None else {"drawio"}
        if root_name not in allowed_roots:
            roots = " or ".join(f"report/{root}/" for root in sorted(allowed_roots))
            raise ValueError(f"artifact path must be under {roots}")
        if root_name == "drawio":
            suffixes = {".drawio", ".svg"}
        else:
            raise ValueError("unsupported artifact root")
        if allowed_suffixes is not None:
            suffixes = suffixes & allowed_suffixes
        if artifact.suffix not in suffixes:
            suffix_list = " or ".join(sorted(suffixes))
            raise ValueError(f"only {suffix_list} artifacts are writable")
        path = (self.server.workspace / task / artifact).resolve()
        root = (self.server.workspace / task / "report" / root_name).resolve()
        try:
            path.relative_to(root)
        except ValueError as error:
            raise ValueError(f"artifact path escapes report/{root_name}/") from error
        return path

    def _send_json(self, payload: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
        self._send_bytes(json.dumps(payload, sort_keys=True).encode("utf-8"), _JSON_CONTENT_TYPE, status)

    def _send_empty(self, status: HTTPStatus) -> None:
        self.send_response(status)
        self._send_cors_headers()
        self.end_headers()

    def _send_bytes(
        self,
        data: bytes,
        content_type: str,
        status: HTTPStatus = HTTPStatus.OK,
    ) -> None:
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, PUT, POST, PATCH, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    @staticmethod
    def _content_type(path: Path) -> str:
        if path.suffix == ".svg":
            return "image/svg+xml; charset=utf-8"
        return "application/xml; charset=utf-8"

    def _workspace_relative(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.server.workspace).as_posix()
        except ValueError:
            return str(path)


def start_diff_report_feedback_server(
    workspace: Path,
    port: int | None = None,
    review_feedback_sink: ReviewFeedbackSink | None = None,
    approval_decision_sink: Callable[[str, str], tuple[bool, str]] | None = None,
) -> DiffReportFeedbackServerHandle:
    ports = (port,) if port is not None else DIFF_REPORT_FEEDBACK_PORTS
    last_error: OSError | None = None
    for candidate in ports:
        try:
            server = DiffReportFeedbackServer(
                ("127.0.0.1", candidate),
                workspace,
                review_feedback_sink,
                approval_decision_sink,
            )
        except OSError as error:
            last_error = error
            continue
        break
    else:
        if last_error is not None:
            raise last_error
        raise OSError("no diff report feedback ports configured")
    thread = threading.Thread(target=server.serve_forever, name="diff-report-feedback", daemon=True)
    thread.start()
    host, bound_port = server.server_address[:2]
    return DiffReportFeedbackServerHandle(server, thread, str(host), int(bound_port))


def _single_query_value(query: dict[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    if not values:
        return None
    return values[0]


def _report_file_signature(report_path: Path) -> tuple[int, int, int, int, int]:
    stat = report_path.stat()
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _stable_report_version(report_path: Path) -> tuple[tuple[int, int, int, int, int], str]:
    for _attempt in range(3):
        before = _report_file_signature(report_path)
        version = review_report_version(report_path)
        after = _report_file_signature(report_path)
        if before == after:
            return after, version
    raise OSError("diff report kept changing while its content version was read")
