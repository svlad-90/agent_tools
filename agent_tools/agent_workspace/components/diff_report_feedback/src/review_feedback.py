from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
import json
from pathlib import Path
import secrets
import sqlite3
from typing import Callable
from typing import Iterable
from typing import Iterator
import uuid
from urllib.parse import unquote
from urllib.parse import urlparse
from urllib.request import url2pathname


REVIEW_FEEDBACK_DATABASE_FILE = "review-feedback.sqlite3"
REVIEW_FEEDBACK_TOKEN_META_NAME = "agent-workspace-review-feedback-token"
REVIEW_FEEDBACK_VERSION_META_NAME = "agent-workspace-review-feedback-version"
REVIEW_FEEDBACK_MAX_ITEMS = 50
REVIEW_FEEDBACK_MAX_TARGETS = 20
REVIEW_FEEDBACK_MAX_TEXT = 8_000
REVIEW_FEEDBACK_MAX_CODE = 16_000


@contextmanager
def _open_database(database_path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(database_path, timeout=5)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


@dataclass(frozen=True)
class ReviewFeedbackTarget:
    file_path: str
    line: int
    end_line: int
    side: str
    code: str = ""
    anchor_format: str = "diff-v1"
    context_before: tuple[str, ...] = ()
    context_after: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReviewFeedbackItem:
    file_path: str
    line: int
    side: str
    text: str
    code: str = ""
    anchor_format: str = "diff-v1"
    context_before: tuple[str, ...] = ()
    context_after: tuple[str, ...] = ()
    targets: tuple[ReviewFeedbackTarget, ...] = ()


@dataclass(frozen=True)
class ReviewFeedbackSubmission:
    submission_id: str
    submitted_at: str
    task: str
    task_path: Path
    report: str
    report_path: Path
    items: tuple[ReviewFeedbackItem, ...]
    prompt: str


@dataclass(frozen=True)
class ReviewThreadReply:
    message_id: str
    thread_id: str
    task: str
    task_path: Path
    report: str
    report_path: Path
    body: str
    prompt: str


@dataclass(frozen=True)
class ReviewFeedbackDelivery:
    status: str
    destination: str | None = None
    error: str | None = None


ReviewFeedbackRequest = ReviewFeedbackSubmission | ReviewThreadReply
ReviewFeedbackSink = Callable[[ReviewFeedbackRequest], ReviewFeedbackDelivery]


class ReviewFeedbackConflictError(RuntimeError):
    pass


class ReviewThreadNotFoundError(RuntimeError):
    pass


class ReviewReportTooLargeError(ValueError):
    pass


class _ReviewFeedbackTokenParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.token: str | None = None
        self.version: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "meta":
            return
        values = dict(attrs)
        if values.get("name") == REVIEW_FEEDBACK_TOKEN_META_NAME:
            self.token = values.get("content")
        elif values.get("name") == REVIEW_FEEDBACK_VERSION_META_NAME:
            self.version = values.get("content")


def review_feedback_submission(
    workspace: Path,
    payload: object,
) -> ReviewFeedbackSubmission:
    if not isinstance(payload, dict):
        raise ValueError("feedback payload must be an object")
    submission_id = _submission_id(payload.get("id"))
    report_path, task_path = _resolve_report_path(workspace, payload.get("report"))
    _verify_report_token(report_path, payload.get("report_token"))
    raw_items = payload.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise ValueError("feedback items must be a non-empty list")
    if len(raw_items) > REVIEW_FEEDBACK_MAX_ITEMS:
        raise ValueError(f"feedback supports at most {REVIEW_FEEDBACK_MAX_ITEMS} items")
    items = tuple(_review_feedback_item(raw) for raw in raw_items)
    task = task_path.relative_to(workspace).as_posix()
    report = report_path.relative_to(task_path).as_posix()
    return ReviewFeedbackSubmission(
        submission_id=submission_id,
        submitted_at=datetime.now(timezone.utc).isoformat(),
        task=task,
        task_path=task_path,
        report=report,
        report_path=report_path,
        items=items,
        prompt=format_review_feedback_prompt(task, report, submission_id, items),
    )


def format_review_feedback_prompt(
    task: str,
    report: str,
    submission_id: str,
    items: Iterable[ReviewFeedbackItem],
) -> str:
    materialized_items = tuple(items)
    thread_ids = [
        _review_thread_id(submission_id, index)
        for index, _item in enumerate(materialized_items)
    ]
    lines = [f"Review feedback from diff report {report}:"]
    for index, (thread_id, item) in enumerate(
        zip(thread_ids, materialized_items),
        start=1,
    ):
        lines.extend(
            [
                "",
                f"{index}. {_format_review_targets(item)}",
                f"Thread ID: {thread_id}",
                "Assistant Reply ID: "
                f"{_review_assistant_reply_id(thread_id, f'submission:{submission_id}')}",
                f"Feedback: {item.text}",
            ]
        )
        for target_index, target in enumerate(_item_targets(item), start=1):
            if target.code:
                lines.append(f"Block {target_index} code:")
                lines.extend(f"    {line}" for line in target.code.splitlines())
    lines.extend(
        [
            "",
            "Please inspect every item, make the necessary changes, and report how each item was addressed.",
            "If addressing the feedback changes reviewed code, synchronize the report's existing "
            "diff or source artifacts and regenerate this same HTML report before recording replies. "
            "Reuse its existing generation inputs; do not hand-edit generated HTML.",
            "Record each answer in its review thread with the Workspace MCP tool "
            "diff_report_review_reply. Use the task and Thread ID shown above. "
            "Pass the matching Assistant Reply ID as reply_id. "
            f"Task: {task}. Do not resolve threads; that decision belongs to the user.",
        ]
    )
    return "\n".join(lines)


def accept_review_feedback_submission(
    submission: ReviewFeedbackSubmission,
) -> tuple[Path, ReviewFeedbackDelivery | None]:
    database_path = _database_path(submission)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    items_json = _items_json(submission.items)
    with _open_database(database_path) as connection:
        _create_schema(connection)
        inserted = connection.execute(
            """
            INSERT OR IGNORE INTO submissions (
                id, submitted_at, task, report, items_json, prompt, delivery_status
            ) VALUES (?, ?, ?, ?, ?, ?, 'accepted')
            """,
            (
                submission.submission_id,
                submission.submitted_at,
                submission.task,
                submission.report,
                items_json,
                submission.prompt,
            ),
        ).rowcount
        if inserted:
            _ensure_submission_threads(connection, submission)
            _bump_review_revision(connection, submission.report)
            return database_path, None
        row = connection.execute(
            """
            SELECT task, report, items_json, prompt, delivery_status, destination, error
            FROM submissions
            WHERE id = ?
            """,
            (submission.submission_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError("feedback idempotency record disappeared")
        if row[:3] != (submission.task, submission.report, items_json):
            raise ReviewFeedbackConflictError("feedback id was already used for different content")
        _ensure_submission_threads(connection, submission)
        if row[4] == "queued":
            claimed = connection.execute(
                """
                UPDATE submissions
                SET delivery_status = 'accepted', destination = NULL, error = NULL
                WHERE id = ? AND delivery_status = 'queued'
                """,
                (submission.submission_id,),
            ).rowcount
            if claimed == 1:
                return database_path, None
        status = "queued" if row[4] == "accepted" else str(row[4])
        return database_path, ReviewFeedbackDelivery(status, row[5], row[6])


def complete_review_feedback_submission(
    submission: ReviewFeedbackSubmission,
    delivery: ReviewFeedbackDelivery,
) -> None:
    with _open_database(_database_path(submission)) as connection:
        updated = connection.execute(
            """
            UPDATE submissions
            SET delivery_status = ?, destination = ?, error = ?
            WHERE id = ? AND delivery_status = 'accepted'
            """,
            (
                delivery.status,
                delivery.destination,
                delivery.error,
                submission.submission_id,
            ),
        ).rowcount
        if updated == 1:
            _bump_review_revision(connection, submission.report)
    if updated != 1:
        raise RuntimeError("feedback delivery state could not be updated")


def claim_queued_review_feedback_request(
    request: ReviewFeedbackRequest,
) -> ReviewFeedbackDelivery | None:
    database_path = request.task_path / "report" / "diff" / REVIEW_FEEDBACK_DATABASE_FILE
    with _open_database(database_path) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN IMMEDIATE")
        if isinstance(request, ReviewFeedbackSubmission):
            updated = connection.execute(
                """
                UPDATE submissions
                SET delivery_status = 'accepted', destination = NULL, error = NULL
                WHERE id = ? AND delivery_status = 'queued'
                """,
                (request.submission_id,),
            ).rowcount
            row = connection.execute(
                "SELECT delivery_status, destination, error FROM submissions WHERE id = ?",
                (request.submission_id,),
            ).fetchone()
        else:
            updated = connection.execute(
                """
                UPDATE review_messages
                SET delivery_status = 'accepted', destination = NULL, error = NULL
                WHERE id = ? AND thread_id = ? AND author = 'user'
                  AND delivery_status = 'queued' AND deleted_at IS NULL
                """,
                (request.message_id, request.thread_id),
            ).rowcount
            row = connection.execute(
                """
                SELECT delivery_status, destination, error FROM review_messages
                WHERE id = ? AND thread_id = ? AND author = 'user'
                  AND deleted_at IS NULL
                """,
                (request.message_id, request.thread_id),
            ).fetchone()
    if updated == 1:
        return None
    if row is None:
        raise RuntimeError("queued review feedback request disappeared")
    status = "queued" if row["delivery_status"] == "accepted" else str(row["delivery_status"])
    return ReviewFeedbackDelivery(status, row["destination"], row["error"])


def complete_review_feedback_request(
    request: ReviewFeedbackRequest,
    delivery: ReviewFeedbackDelivery,
) -> None:
    if isinstance(request, ReviewFeedbackSubmission):
        complete_review_feedback_submission(request, delivery)
    else:
        complete_user_review_thread_reply(request, delivery)


def queued_review_feedback_requests(
    workspace: Path,
    recovery_cutoff: str,
) -> tuple[ReviewFeedbackRequest, ...]:
    requests: list[ReviewFeedbackRequest] = []
    for database_path in workspace.glob(
        f"tasks/*/report/diff/{REVIEW_FEEDBACK_DATABASE_FILE}"
    ):
        try:
            requests.extend(_queued_requests_from_database(database_path, recovery_cutoff))
        except (OSError, ValueError, sqlite3.Error):
            continue
    return tuple(requests)


def _queued_requests_from_database(
    database_path: Path,
    recovery_cutoff: str,
) -> tuple[ReviewFeedbackRequest, ...]:
    requests: list[ReviewFeedbackRequest] = []
    task_path = database_path.parents[2]
    with _open_database(database_path) as connection:
        connection.row_factory = sqlite3.Row
        _create_schema(connection)
        connection.execute(
            """
            UPDATE submissions SET delivery_status = 'queued'
            WHERE delivery_status = 'accepted' AND submitted_at < ?
            """,
            (recovery_cutoff,),
        )
        connection.execute(
            """
            UPDATE review_messages SET delivery_status = 'queued'
            WHERE delivery_status = 'accepted' AND created_at < ?
            """,
            (recovery_cutoff,),
        )
        for row in connection.execute(
            """
            SELECT id, submitted_at, task, report, items_json, prompt
            FROM submissions WHERE delivery_status = 'queued'
            ORDER BY submitted_at, id
            """
        ):
            raw_items = json.loads(row["items_json"])
            if not isinstance(raw_items, list):
                raise ValueError("stored feedback items must be a list")
            report = str(row["report"])
            requests.append(
                ReviewFeedbackSubmission(
                    submission_id=str(row["id"]),
                    submitted_at=str(row["submitted_at"]),
                    task=str(row["task"]),
                    task_path=task_path,
                    report=report,
                    report_path=task_path / report,
                    items=tuple(_stored_feedback_item(item) for item in raw_items),
                    prompt=str(row["prompt"]),
                )
            )
        reply_rows = connection.execute(
            """
            SELECT messages.id, messages.thread_id, messages.body,
                   threads.report, submissions.task
            FROM review_messages AS messages
            JOIN review_threads AS threads ON threads.id = messages.thread_id
            JOIN submissions ON submissions.id = threads.submission_id
            WHERE messages.author = 'user'
              AND messages.delivery_status = 'queued'
              AND messages.deleted_at IS NULL
              AND threads.deleted_at IS NULL
            ORDER BY messages.created_at, messages.id
            """
        ).fetchall()
        for row in reply_rows:
            messages = connection.execute(
                """
                SELECT author, body FROM review_messages
                WHERE thread_id = ? AND deleted_at IS NULL
                ORDER BY created_at, id
                """,
                (row["thread_id"],),
            ).fetchall()
            task = str(row["task"])
            report = str(row["report"])
            message_id = str(row["id"])
            thread_id = str(row["thread_id"])
            requests.append(
                ReviewThreadReply(
                    message_id=message_id,
                    thread_id=thread_id,
                    task=task,
                    task_path=task_path,
                    report=report,
                    report_path=task_path / report,
                    body=str(row["body"]),
                    prompt=_format_user_review_reply_prompt(
                        task,
                        report,
                        thread_id,
                        message_id,
                        (
                            (str(message["author"]), str(message["body"]))
                            for message in messages
                        ),
                    ),
                )
            )
    return tuple(requests)


def _database_path(submission: ReviewFeedbackSubmission) -> Path:
    return submission.task_path / "report" / "diff" / REVIEW_FEEDBACK_DATABASE_FILE


def _items_json(items: Iterable[ReviewFeedbackItem]) -> str:
    encoded = []
    for item in items:
        value = {
            "file_path": item.file_path,
            "line": item.line,
            "side": item.side,
            "text": item.text,
            "code": item.code,
        }
        if item.context_before:
            value["context_before"] = item.context_before
        if item.context_after:
            value["context_after"] = item.context_after
        if item.anchor_format != "diff-v1":
            value["anchor_format"] = item.anchor_format
        targets = _item_targets(item)
        if len(targets) > 1 or targets[0].end_line != targets[0].line:
            value["targets"] = [_stored_target_value(target) for target in targets]
        encoded.append(value)
    return json.dumps(
        encoded,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _create_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS submissions (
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
        CREATE TABLE IF NOT EXISTS review_threads (
            id TEXT PRIMARY KEY,
            submission_id TEXT NOT NULL,
            report TEXT NOT NULL,
            file_path TEXT NOT NULL,
            original_line INTEGER NOT NULL,
            side TEXT NOT NULL,
            code TEXT NOT NULL,
            anchor_format TEXT NOT NULL DEFAULT 'diff-v1',
            context_before_json TEXT NOT NULL,
            context_after_json TEXT NOT NULL,
            targets_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            deleted_at TEXT,
            FOREIGN KEY (submission_id) REFERENCES submissions(id)
        )
        """
    )
    columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(review_threads)")
    }
    if "anchor_format" not in columns:
        try:
            connection.execute(
                """
                ALTER TABLE review_threads
                ADD COLUMN anchor_format TEXT NOT NULL DEFAULT 'diff-v1'
                """
            )
        except sqlite3.OperationalError:
            migrated_columns = {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(review_threads)")
            }
            if "anchor_format" not in migrated_columns:
                raise
    if "targets_json" not in columns:
        try:
            connection.execute(
                """
                ALTER TABLE review_threads
                ADD COLUMN targets_json TEXT NOT NULL DEFAULT '[]'
                """
            )
        except sqlite3.OperationalError:
            migrated_columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(review_threads)")
            }
            if "targets_json" not in migrated_columns:
                raise
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS review_messages (
            id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL,
            author TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL,
            delivery_status TEXT,
            destination TEXT,
            error TEXT,
            deleted_at TEXT,
            FOREIGN KEY (thread_id) REFERENCES review_threads(id)
        )
        """
    )
    message_columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(review_messages)")
    }
    for column in ("delivery_status", "destination", "error"):
        if column not in message_columns:
            try:
                connection.execute(f"ALTER TABLE review_messages ADD COLUMN {column} TEXT")
            except sqlite3.OperationalError:
                migrated_columns = {
                    str(row[1])
                    for row in connection.execute("PRAGMA table_info(review_messages)")
                }
                if column not in migrated_columns:
                    raise
    connection.execute(
        "CREATE INDEX IF NOT EXISTS review_threads_report ON review_threads(report, created_at)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS review_messages_thread ON review_messages(thread_id, created_at)"
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS review_schema_metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS review_report_revisions (
            report TEXT PRIMARY KEY,
            revision INTEGER NOT NULL
        )
        """
    )
    migrated = connection.execute(
        "SELECT 1 FROM review_schema_metadata WHERE key = 'threads_backfill_v1'"
    ).fetchone()
    if migrated is None:
        _backfill_review_threads(connection)
        connection.execute(
            """
            INSERT OR IGNORE INTO review_schema_metadata (key, value)
            VALUES ('threads_backfill_v1', 'done')
            """
        )


def list_review_threads(
    workspace: Path,
    raw_report: object,
    raw_token: object,
) -> tuple[str, list[dict[str, object]]]:
    report_path, task_path = _authorized_report(workspace, raw_report, raw_token)
    report = report_path.relative_to(task_path).as_posix()
    database_path = task_path / "report" / "diff" / REVIEW_FEEDBACK_DATABASE_FILE
    if not database_path.exists():
        return report, []
    with _open_database(database_path) as connection:
        connection.row_factory = sqlite3.Row
        _create_schema(connection)
        rows = connection.execute(
            """
            SELECT review_threads.id, review_threads.submission_id,
                   review_threads.file_path, review_threads.original_line,
                   review_threads.side, review_threads.code,
                   review_threads.anchor_format,
                   review_threads.context_before_json, review_threads.context_after_json,
                   review_threads.targets_json,
                   review_threads.status, review_threads.created_at,
                   review_threads.updated_at, submissions.delivery_status,
                   submissions.destination AS delivery_destination
            FROM review_threads
            JOIN submissions ON submissions.id = review_threads.submission_id
            WHERE review_threads.report = ? AND review_threads.deleted_at IS NULL
            ORDER BY review_threads.created_at, review_threads.id
            """,
            (report,),
        ).fetchall()
        threads: list[dict[str, object]] = []
        for row in rows:
            messages = connection.execute(
                """
                SELECT id, author, body, created_at, delivery_status, destination, error
                FROM review_messages
                WHERE thread_id = ? AND deleted_at IS NULL
                ORDER BY created_at, id
                """,
                (row["id"],),
            ).fetchall()
            stored_targets = json.loads(row["targets_json"])
            if stored_targets:
                targets = [_public_target_value(_stored_target(target)) for target in stored_targets]
            else:
                targets = [
                    {
                        "file": row["file_path"],
                        "line": row["original_line"],
                        "end_line": row["original_line"],
                        "side": row["side"],
                        "code": row["code"],
                        "anchor_format": row["anchor_format"],
                        "context_before": json.loads(row["context_before_json"]),
                        "context_after": json.loads(row["context_after_json"]),
                    }
                ]
            threads.append(
                {
                    "id": row["id"],
                    "submission_id": row["submission_id"],
                    "file": row["file_path"],
                    "line": row["original_line"],
                    "side": row["side"],
                    "code": row["code"],
                    "anchor_format": row["anchor_format"],
                    "context_before": json.loads(row["context_before_json"]),
                    "context_after": json.loads(row["context_after_json"]),
                    "targets": targets,
                    "status": row["status"],
                    "delivery_status": row["delivery_status"],
                    "destination": row["delivery_destination"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "messages": [dict(message) for message in messages],
                }
            )
    return report, threads


def authorized_review_report(
    workspace: Path,
    raw_report: object,
    raw_token: object,
) -> tuple[Path, Path, str]:
    report_path, task_path = _authorized_report(workspace, raw_report, raw_token)
    return report_path, task_path, report_path.relative_to(task_path).as_posix()


def authorized_review_report_content(
    workspace: Path,
    raw_report: object,
    raw_token: object,
    max_bytes: int,
) -> bytes:
    if not isinstance(raw_token, str) or not raw_token:
        raise ValueError("report token is required")
    report_path, _task_path = _resolve_report_path(workspace, raw_report)
    with report_path.open("rb") as report_file:
        content = report_file.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise ReviewReportTooLargeError("review report is too large")
    parser = _ReviewFeedbackTokenParser()
    parser.feed(content.decode("utf-8"))
    if parser.token is None:
        raise ValueError("diff report does not contain a review feedback token")
    if not secrets.compare_digest(raw_token, parser.token):
        raise ValueError("report token does not match the diff report")
    return content


def review_report_token(report_path: Path) -> str:
    parser = _ReviewFeedbackTokenParser()
    parser.feed(report_path.read_text(encoding="utf-8"))
    if parser.token is None:
        raise ValueError("diff report does not contain a review feedback token")
    return parser.token


def review_report_version(report_path: Path) -> str:
    parser = _ReviewFeedbackTokenParser()
    parser.feed(report_path.read_text(encoding="utf-8"))
    if parser.token is None:
        raise ValueError("diff report does not contain a review feedback token")
    return parser.version or ""


def update_review_thread(
    workspace: Path,
    raw_report: object,
    raw_token: object,
    raw_thread_id: object,
    raw_action: object,
) -> dict[str, object]:
    report_path, task_path = _authorized_report(workspace, raw_report, raw_token)
    report = report_path.relative_to(task_path).as_posix()
    thread_id = _submission_id(raw_thread_id)
    if raw_action not in {"resolve", "reopen", "delete"}:
        raise ValueError("thread action must be resolve, reopen, or delete")
    database_path = task_path / "report" / "diff" / REVIEW_FEEDBACK_DATABASE_FILE
    if not database_path.exists():
        raise ReviewThreadNotFoundError("review thread was not found")
    now = datetime.now(timezone.utc).isoformat()
    status = "resolved" if raw_action == "resolve" else "open"
    with _open_database(database_path) as connection:
        _create_schema(connection)
        if raw_action == "delete":
            updated = connection.execute(
                """
                UPDATE review_threads
                SET deleted_at = ?, updated_at = ?
                WHERE id = ? AND report = ? AND deleted_at IS NULL
                """,
                (now, now, thread_id, report),
            ).rowcount
        else:
            updated = connection.execute(
                """
                UPDATE review_threads
                SET status = ?, updated_at = ?
                WHERE id = ? AND report = ? AND deleted_at IS NULL
                """,
                (status, now, thread_id, report),
            ).rowcount
        if updated == 1:
            _bump_review_revision(connection, report)
    if updated != 1:
        raise ReviewThreadNotFoundError("review thread was not found")
    return {"id": thread_id, "status": "deleted" if raw_action == "delete" else status}


def append_review_thread_reply(
    task_path: Path,
    raw_thread_id: object,
    raw_body: object,
    raw_reply_id: object = None,
) -> dict[str, object]:
    thread_id = _submission_id(raw_thread_id)
    if not isinstance(raw_body, str) or not raw_body.strip():
        raise ValueError("review reply must not be empty")
    body = raw_body.strip()
    if len(body) > REVIEW_FEEDBACK_MAX_TEXT:
        raise ValueError("review reply is too long")
    database_path = task_path / "report" / "diff" / REVIEW_FEEDBACK_DATABASE_FILE
    if not database_path.is_file():
        raise ReviewThreadNotFoundError("review thread was not found")
    now = datetime.now(timezone.utc).isoformat()
    message_id = (
        _submission_id(raw_reply_id)
        if raw_reply_id is not None
        else str(uuid.uuid5(uuid.UUID(thread_id), f"assistant:{body}"))
    )
    with _open_database(database_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        _create_schema(connection)
        thread = connection.execute(
            "SELECT report FROM review_threads WHERE id = ? AND deleted_at IS NULL",
            (thread_id,),
        ).fetchone()
        if thread is None:
            raise ReviewThreadNotFoundError("review thread was not found")
        inserted = connection.execute(
            """
            INSERT OR IGNORE INTO review_messages (
                id, thread_id, author, body, created_at
            ) VALUES (?, ?, 'assistant', ?, ?)
            """,
            (message_id, thread_id, body, now),
        ).rowcount
        if inserted == 1:
            _bump_review_revision(connection, str(thread[0]))
        row = connection.execute(
            """
            SELECT id, thread_id, author, body, created_at
            FROM review_messages
            WHERE id = ? AND deleted_at IS NULL
            """,
            (message_id,),
        ).fetchone()
    if row is None:
        raise RuntimeError("review reply could not be stored")
    if row[1] != thread_id or row[2] != "assistant" or row[3] != body:
        raise ReviewFeedbackConflictError(
            "assistant reply id was already used for different content"
        )
    return {
        "id": row[0],
        "thread_id": thread_id,
        "report": thread[0],
        "author": row[2],
        "body": row[3],
        "created_at": row[4],
    }


def accept_user_review_thread_reply(
    workspace: Path,
    raw_report: object,
    raw_token: object,
    raw_thread_id: object,
    raw_message_id: object,
    raw_body: object,
) -> tuple[ReviewThreadReply, ReviewFeedbackDelivery | None]:
    report_path, task_path = _authorized_report(workspace, raw_report, raw_token)
    report = report_path.relative_to(task_path).as_posix()
    thread_id = _submission_id(raw_thread_id)
    message_id = _submission_id(raw_message_id)
    if not isinstance(raw_body, str) or not raw_body.strip():
        raise ValueError("review reply must not be empty")
    body = raw_body.strip()
    if len(body) > REVIEW_FEEDBACK_MAX_TEXT:
        raise ValueError("review reply is too long")
    database_path = task_path / "report" / "diff" / REVIEW_FEEDBACK_DATABASE_FILE
    if not database_path.is_file():
        raise ReviewThreadNotFoundError("review thread was not found")
    now = datetime.now(timezone.utc).isoformat()
    task = task_path.relative_to(workspace).as_posix()
    with _open_database(database_path) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN IMMEDIATE")
        _create_schema(connection)
        thread = connection.execute(
            """
            SELECT id FROM review_threads
            WHERE id = ? AND report = ? AND deleted_at IS NULL
            """,
            (thread_id, report),
        ).fetchone()
        if thread is None:
            raise ReviewThreadNotFoundError("review thread was not found")
        inserted = connection.execute(
            """
            INSERT OR IGNORE INTO review_messages (
                id, thread_id, author, body, created_at, delivery_status
            ) VALUES (?, ?, 'user', ?, ?, 'accepted')
            """,
            (message_id, thread_id, body, now),
        ).rowcount
        row = connection.execute(
            """
            SELECT thread_id, author, body, delivery_status, destination, error
            FROM review_messages
            WHERE id = ? AND deleted_at IS NULL
            """,
            (message_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError("review reply idempotency record disappeared")
        if row["thread_id"] != thread_id or row["author"] != "user" or row["body"] != body:
            raise ReviewFeedbackConflictError(
                "review reply id was already used for different content"
            )
        if not inserted and row["delivery_status"] == "queued":
            claimed = connection.execute(
                """
                UPDATE review_messages
                SET delivery_status = 'accepted', destination = NULL, error = NULL
                WHERE id = ? AND delivery_status = 'queued'
                """,
                (message_id,),
            ).rowcount
            inserted = claimed
        messages = connection.execute(
            """
            SELECT author, body FROM review_messages
            WHERE thread_id = ? AND deleted_at IS NULL
            ORDER BY created_at, id
            """,
            (thread_id,),
        ).fetchall()
        if inserted:
            _bump_review_revision(connection, report)
    prompt = _format_user_review_reply_prompt(
        task,
        report,
        thread_id,
        message_id,
        ((str(message["author"]), str(message["body"])) for message in messages),
    )
    reply = ReviewThreadReply(
        message_id=message_id,
        thread_id=thread_id,
        task=task,
        task_path=task_path,
        report=report,
        report_path=report_path,
        body=body,
        prompt=prompt,
    )
    if inserted:
        return reply, None
    status = "queued" if row["delivery_status"] == "accepted" else str(row["delivery_status"])
    return reply, ReviewFeedbackDelivery(status, row["destination"], row["error"])


def _format_user_review_reply_prompt(
    task: str,
    report: str,
    thread_id: str,
    message_id: str,
    messages: Iterable[tuple[str, str]],
) -> str:
    prompt_lines = [
        f"Follow-up in diff report review thread {thread_id} ({report}):",
        "",
        "Conversation:",
    ]
    for author, message_body in messages:
        label = "Assistant" if author == "assistant" else "User"
        prompt_lines.append(f"{label}: {message_body}")
    prompt_lines.extend(
        [
            "",
            "Please address the latest user reply.",
            "If the reply changes reviewed code, synchronize the report's existing diff or source "
            "artifacts and regenerate this same HTML report first. Reuse its existing generation "
            "inputs; do not hand-edit generated HTML.",
            f"Record your answer with the Workspace MCP tool diff_report_review_reply using task "
            f"{task}, Thread ID {thread_id}, and "
            "Assistant Reply ID "
            f"{_review_assistant_reply_id(thread_id, f'message:{message_id}')} as reply_id. "
            "Do not resolve the thread; that decision belongs to the user.",
        ]
    )
    return "\n".join(prompt_lines)


def complete_user_review_thread_reply(
    reply: ReviewThreadReply,
    delivery: ReviewFeedbackDelivery,
) -> None:
    database_path = reply.task_path / "report" / "diff" / REVIEW_FEEDBACK_DATABASE_FILE
    with _open_database(database_path) as connection:
        _create_schema(connection)
        updated = connection.execute(
            """
            UPDATE review_messages
            SET delivery_status = ?, destination = ?, error = ?
            WHERE id = ? AND thread_id = ? AND author = 'user'
              AND delivery_status = 'accepted' AND deleted_at IS NULL
            """,
            (
                delivery.status,
                delivery.destination,
                delivery.error,
                reply.message_id,
                reply.thread_id,
            ),
        ).rowcount
        if updated == 1:
            _bump_review_revision(connection, reply.report)
    if updated != 1:
        raise RuntimeError("review reply delivery state could not be updated")


def review_report_revision(task_path: Path, report: str) -> int:
    database_path = task_path / "report" / "diff" / REVIEW_FEEDBACK_DATABASE_FILE
    if not database_path.is_file():
        return 0
    with _open_database(database_path) as connection:
        try:
            row = connection.execute(
                "SELECT revision FROM review_report_revisions WHERE report = ?",
                (report,),
            ).fetchone()
        except sqlite3.OperationalError:
            _create_schema(connection)
            row = connection.execute(
                "SELECT revision FROM review_report_revisions WHERE report = ?",
                (report,),
            ).fetchone()
    return int(row[0]) if row is not None else 0


def _bump_review_revision(connection: sqlite3.Connection, report: str) -> None:
    connection.execute(
        """
        INSERT INTO review_report_revisions (report, revision)
        VALUES (?, 1)
        ON CONFLICT(report) DO UPDATE SET revision = revision + 1
        """,
        (report,),
    )


def review_feedback_thread_ids(submission: ReviewFeedbackSubmission) -> list[str]:
    return [_review_thread_id(submission.submission_id, index) for index, _item in enumerate(submission.items)]


def _ensure_submission_threads(
    connection: sqlite3.Connection,
    submission: ReviewFeedbackSubmission,
) -> None:
    _ensure_threads(
        connection,
        submission.submission_id,
        submission.submitted_at,
        submission.report,
        submission.items,
    )


def _ensure_threads(
    connection: sqlite3.Connection,
    submission_id: str,
    submitted_at: str,
    report: str,
    items: Iterable[ReviewFeedbackItem],
) -> None:
    for index, item in enumerate(items):
        thread_id = _review_thread_id(submission_id, index)
        connection.execute(
            """
            INSERT OR IGNORE INTO review_threads (
                id, submission_id, report, file_path, original_line, side, code,
                anchor_format, context_before_json, context_after_json, targets_json, status,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)
            """,
            (
                thread_id,
                submission_id,
                report,
                item.file_path,
                item.line,
                item.side,
                item.code,
                item.anchor_format,
                json.dumps(item.context_before, ensure_ascii=False),
                json.dumps(item.context_after, ensure_ascii=False),
                json.dumps(
                    [_stored_target_value(target) for target in _item_targets(item)],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                submitted_at,
                submitted_at,
            ),
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO review_messages (
                id, thread_id, author, body, created_at
            ) VALUES (?, ?, 'user', ?, ?)
            """,
            (
                str(uuid.uuid5(uuid.UUID(thread_id), f"message:user:{index}")),
                thread_id,
                item.text,
                submitted_at,
            ),
        )


def _backfill_review_threads(connection: sqlite3.Connection) -> None:
    rows = connection.execute(
        "SELECT id, submitted_at, report, items_json FROM submissions ORDER BY submitted_at, id"
    ).fetchall()
    for submission_id, submitted_at, report, items_json in rows:
        raw_items = json.loads(items_json)
        if not isinstance(raw_items, list):
            raise ValueError("stored feedback items must be a list")
        items = tuple(_stored_feedback_item(raw) for raw in raw_items)
        _ensure_threads(connection, submission_id, submitted_at, report, items)


def _stored_feedback_item(raw: object) -> ReviewFeedbackItem:
    if not isinstance(raw, dict):
        raise ValueError("stored feedback item must be an object")
    targets = tuple(_stored_target(target) for target in raw.get("targets", ()))
    return ReviewFeedbackItem(
        file_path=str(raw["file_path"]),
        line=int(raw["line"]),
        side=str(raw["side"]),
        text=str(raw["text"]),
        code=str(raw.get("code", "")),
        anchor_format=str(raw.get("anchor_format", "diff-v1")),
        context_before=tuple(raw.get("context_before", ())),
        context_after=tuple(raw.get("context_after", ())),
        targets=targets,
    )


def _review_thread_id(submission_id: str, index: int) -> str:
    return str(uuid.uuid5(uuid.UUID(submission_id), f"thread:{index}"))


def _review_assistant_reply_id(thread_id: str, turn_id: str) -> str:
    return str(uuid.uuid5(uuid.UUID(thread_id), f"assistant-reply:{turn_id}"))


def _authorized_report(
    workspace: Path,
    raw_report: object,
    raw_token: object,
) -> tuple[Path, Path]:
    report_path, task_path = _resolve_report_path(workspace, raw_report)
    _verify_report_token(report_path, raw_token)
    return report_path, task_path


def _submission_id(raw_submission_id: object) -> str:
    if not isinstance(raw_submission_id, str):
        raise ValueError("feedback id must be a UUID")
    try:
        return str(uuid.UUID(raw_submission_id))
    except ValueError as error:
        raise ValueError("feedback id must be a UUID") from error


def _verify_report_token(report_path: Path, raw_token: object) -> None:
    if not isinstance(raw_token, str) or not raw_token:
        raise ValueError("report token is required")
    token = review_report_token(report_path)
    if not secrets.compare_digest(raw_token, token):
        raise ValueError("report token does not match the diff report")


def _resolve_report_path(workspace: Path, raw_report: object) -> tuple[Path, Path]:
    if not isinstance(raw_report, str) or not raw_report.strip():
        raise ValueError("report is required")
    parsed = urlparse(raw_report)
    if parsed.scheme and parsed.scheme != "file":
        raise ValueError("report must be a file URL or workspace path")
    if parsed.scheme == "file":
        candidate = Path(url2pathname(unquote(parsed.path)))
    else:
        candidate = Path(raw_report)
    if not candidate.is_absolute():
        candidate = workspace / candidate
    report_path = candidate.resolve()
    try:
        relative = report_path.relative_to(workspace)
    except ValueError as error:
        raise ValueError("report must stay under the workspace") from error
    parts = relative.parts
    if len(parts) < 5 or parts[0] != "tasks" or parts[2:4] != ("report", "diff"):
        raise ValueError("report must be under tasks/<task>/report/diff/")
    if report_path.suffix.lower() != ".html" or not report_path.is_file():
        raise ValueError("report must reference an existing HTML diff report")
    task_path = (workspace / parts[0] / parts[1]).resolve()
    return report_path, task_path


def _review_feedback_item(raw: object) -> ReviewFeedbackItem:
    if not isinstance(raw, dict):
        raise ValueError("each feedback item must be an object")
    text = raw.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("feedback text must not be empty")
    if len(text) > REVIEW_FEEDBACK_MAX_TEXT:
        raise ValueError("feedback text is too long")
    raw_targets = raw.get("targets")
    if raw_targets is None:
        targets = (_review_feedback_target(raw),)
    else:
        if (
            not isinstance(raw_targets, list)
            or not raw_targets
            or len(raw_targets) > REVIEW_FEEDBACK_MAX_TARGETS
        ):
            raise ValueError(
                f"feedback targets must contain 1 to {REVIEW_FEEDBACK_MAX_TARGETS} blocks"
            )
        targets = tuple(_review_feedback_target(target) for target in raw_targets)
    primary = targets[0]
    return ReviewFeedbackItem(
        primary.file_path,
        primary.line,
        primary.side,
        text.strip(),
        primary.code,
        primary.anchor_format,
        primary.context_before,
        primary.context_after,
        targets,
    )


def _review_feedback_target(raw: object) -> ReviewFeedbackTarget:
    if not isinstance(raw, dict):
        raise ValueError("each feedback target must be an object")
    file_path = raw.get("file", raw.get("file_path"))
    line = raw.get("line")
    end_line = raw.get("end_line", line)
    side = raw.get("side")
    code = raw.get("code", "")
    anchor_format = raw.get("anchor_format", "diff-v1")
    context_before = _context_lines(raw.get("context_before", []))
    context_after = _context_lines(raw.get("context_after", []))
    if (
        not isinstance(file_path, str)
        or not file_path
        or Path(file_path).is_absolute()
        or ".." in Path(file_path).parts
    ):
        raise ValueError("feedback file must be a repository-relative path")
    if not isinstance(line, int) or isinstance(line, bool) or line < 1:
        raise ValueError("feedback line must be a positive integer")
    if not isinstance(end_line, int) or isinstance(end_line, bool) or end_line < line:
        raise ValueError("feedback end line must be at or after the start line")
    if side not in {"old", "new"}:
        raise ValueError("feedback side must be old or new")
    if not isinstance(code, str) or len(code) > REVIEW_FEEDBACK_MAX_CODE:
        raise ValueError("feedback code context is too long")
    if anchor_format not in {"diff-v1", "source-v1"}:
        raise ValueError("feedback anchor format is not supported")
    return ReviewFeedbackTarget(
        file_path,
        line,
        end_line,
        side,
        code,
        anchor_format,
        context_before,
        context_after,
    )


def _item_targets(item: ReviewFeedbackItem) -> tuple[ReviewFeedbackTarget, ...]:
    if item.targets:
        return item.targets
    return (
        ReviewFeedbackTarget(
            item.file_path,
            item.line,
            item.line,
            item.side,
            item.code,
            item.anchor_format,
            item.context_before,
            item.context_after,
        ),
    )


def _stored_target_value(target: ReviewFeedbackTarget) -> dict[str, object]:
    return {
        "file_path": target.file_path,
        "line": target.line,
        "end_line": target.end_line,
        "side": target.side,
        "code": target.code,
        "anchor_format": target.anchor_format,
        "context_before": target.context_before,
        "context_after": target.context_after,
    }


def _stored_target(raw: object) -> ReviewFeedbackTarget:
    if not isinstance(raw, dict):
        raise ValueError("stored feedback target must be an object")
    return ReviewFeedbackTarget(
        file_path=str(raw["file_path"]),
        line=int(raw["line"]),
        end_line=int(raw.get("end_line", raw["line"])),
        side=str(raw["side"]),
        code=str(raw.get("code", "")),
        anchor_format=str(raw.get("anchor_format", "diff-v1")),
        context_before=tuple(raw.get("context_before", ())),
        context_after=tuple(raw.get("context_after", ())),
    )


def _public_target_value(target: ReviewFeedbackTarget) -> dict[str, object]:
    return {
        "file": target.file_path,
        "line": target.line,
        "end_line": target.end_line,
        "side": target.side,
        "code": target.code,
        "anchor_format": target.anchor_format,
        "context_before": list(target.context_before),
        "context_after": list(target.context_after),
    }


def _format_review_targets(item: ReviewFeedbackItem) -> str:
    labels = []
    for target in _item_targets(item):
        lines = str(target.line)
        if target.end_line != target.line:
            lines += f"-{target.end_line}"
        labels.append(f"{target.file_path}:{lines} ({target.side} side)")
    return "; ".join(labels)


def _context_lines(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list) or len(raw) > 3 or not all(isinstance(line, str) for line in raw):
        raise ValueError("feedback line context must contain at most three strings")
    if sum(len(line) for line in raw) > REVIEW_FEEDBACK_MAX_CODE:
        raise ValueError("feedback line context is too long")
    return tuple(raw)
