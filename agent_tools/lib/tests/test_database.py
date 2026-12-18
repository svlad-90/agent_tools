from __future__ import annotations

from pathlib import Path
import sqlite3
from unittest.mock import Mock, call

import pytest

from agent_tools.lib.database import TASK_CONTEXT_DATABASE_FILENAME
from agent_tools.lib.database import TASK_DATABASE_BUSY_TIMEOUT_MS
from agent_tools.lib.database import connect_task_database
from agent_tools.lib.database import configure_task_database_schema
from agent_tools.lib.database import task_database_path


def test_task_database_path_uses_task_context_sqlite_name(tmp_path: Path) -> None:
    assert task_database_path(tmp_path) == tmp_path / TASK_CONTEXT_DATABASE_FILENAME


def test_connect_task_database_sets_busy_timeout(tmp_path: Path) -> None:
    with connect_task_database(tmp_path) as connection:
        timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0]

    assert timeout == TASK_DATABASE_BUSY_TIMEOUT_MS


def test_connect_task_database_closes_after_context(tmp_path: Path) -> None:
    with connect_task_database(tmp_path) as connection:
        connection.execute("SELECT 1")

    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute("SELECT 1")


def test_configure_task_database_schema_uses_wal(tmp_path: Path) -> None:
    with connect_task_database(tmp_path) as connection:
        configure_task_database_schema(connection)
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        synchronous = connection.execute("PRAGMA synchronous").fetchone()[0]

    assert journal_mode.lower() == "wal"
    assert synchronous == 1


def test_configure_task_database_schema_retries_busy_wal() -> None:
    connection = Mock()
    connection.execute.side_effect = [sqlite3.OperationalError("database is locked"), None, None]
    configure_task_database_schema(connection)
    assert connection.execute.call_args_list == [
        call("PRAGMA journal_mode = WAL"),
        call("PRAGMA journal_mode = WAL"),
        call("PRAGMA synchronous = NORMAL"),
    ]


def test_configure_task_database_schema_propagates_other_errors() -> None:
    connection = Mock()
    connection.execute.side_effect = sqlite3.OperationalError("disk I/O error")
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        configure_task_database_schema(connection)
    connection.execute.assert_called_once_with("PRAGMA journal_mode = WAL")


def test_configure_task_database_schema_stops_at_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_tools.lib.database.TASK_DATABASE_CONNECT_TIMEOUT_SECONDS", 0)
    connection = Mock()
    connection.execute.side_effect = sqlite3.OperationalError("database is locked")
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        configure_task_database_schema(connection)
    connection.execute.assert_called_once_with("PRAGMA journal_mode = WAL")
