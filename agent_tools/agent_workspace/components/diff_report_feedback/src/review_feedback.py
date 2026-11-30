from __future__ import annotations

from dataclasses import asdict
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
import json
from pathlib import Path
import secrets
import sqlite3
from typing import Callable
from typing import Iterable
import uuid
from urllib.parse import unquote
from urllib.parse import urlparse
from urllib.request import url2pathname


REVIEW_FEEDBACK_DATABASE_FILE = "review-feedback.sqlite3"
REVIEW_FEEDBACK_TOKEN_META_NAME = "agent-workspace-review-feedback-token"
REVIEW_FEEDBACK_MAX_ITEMS = 50
REVIEW_FEEDBACK_MAX_TEXT = 8_000
REVIEW_FEEDBACK_MAX_CODE = 16_000


@dataclass(frozen=True)
class ReviewFeedbackItem:
    file_path: str
    line: int
    side: str
    text: str
    code: str = ""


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
class ReviewFeedbackDelivery:
    status: str
    destination: str | None = None
    error: str | None = None


ReviewFeedbackSink = Callable[[ReviewFeedbackSubmission], ReviewFeedbackDelivery]


class ReviewFeedbackConflictError(RuntimeError):
    pass


class _ReviewFeedbackTokenParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.token: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "meta":
            return
        values = dict(attrs)
        if values.get("name") == REVIEW_FEEDBACK_TOKEN_META_NAME:
            self.token = values.get("content")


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
        prompt=format_review_feedback_prompt(report, items),
    )


def format_review_feedback_prompt(
    report: str,
    items: Iterable[ReviewFeedbackItem],
) -> str:
    lines = [f"Review feedback from diff report {report}:"]
    for index, item in enumerate(items, start=1):
        lines.extend(
            [
                "",
                f"{index}. {item.file_path}:{item.line} ({item.side} side)",
                f"Feedback: {item.text}",
            ]
        )
        if item.code:
            lines.append("Code:")
            lines.extend(f"    {line}" for line in item.code.splitlines())
    lines.extend(
        [
            "",
            "Please inspect every item, make the necessary changes, and report how each item was addressed.",
        ]
    )
    return "\n".join(lines)


def accept_review_feedback_submission(
    submission: ReviewFeedbackSubmission,
) -> tuple[Path, ReviewFeedbackDelivery | None]:
    database_path = _database_path(submission)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    items_json = _items_json(submission.items)
    with sqlite3.connect(database_path, timeout=5) as connection:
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
        if row[:4] != (submission.task, submission.report, items_json, submission.prompt):
            raise ReviewFeedbackConflictError("feedback id was already used for different content")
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
    with sqlite3.connect(_database_path(submission), timeout=5) as connection:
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
    if updated != 1:
        raise RuntimeError("feedback delivery state could not be updated")


def _database_path(submission: ReviewFeedbackSubmission) -> Path:
    return submission.task_path / "report" / "diff" / REVIEW_FEEDBACK_DATABASE_FILE


def _items_json(items: Iterable[ReviewFeedbackItem]) -> str:
    return json.dumps(
        [asdict(item) for item in items],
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
    parser = _ReviewFeedbackTokenParser()
    parser.feed(report_path.read_text(encoding="utf-8"))
    if parser.token is None or not secrets.compare_digest(raw_token, parser.token):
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
    file_path = raw.get("file")
    line = raw.get("line")
    side = raw.get("side")
    text = raw.get("text")
    code = raw.get("code", "")
    if (
        not isinstance(file_path, str)
        or not file_path
        or Path(file_path).is_absolute()
        or ".." in Path(file_path).parts
    ):
        raise ValueError("feedback file must be a repository-relative path")
    if not isinstance(line, int) or isinstance(line, bool) or line < 1:
        raise ValueError("feedback line must be a positive integer")
    if side not in {"old", "new"}:
        raise ValueError("feedback side must be old or new")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("feedback text must not be empty")
    if len(text) > REVIEW_FEEDBACK_MAX_TEXT:
        raise ValueError("feedback text is too long")
    if not isinstance(code, str) or len(code) > REVIEW_FEEDBACK_MAX_CODE:
        raise ValueError("feedback code context is too long")
    return ReviewFeedbackItem(file_path, line, side, text.strip(), code)
