from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import BinaryIO
import subprocess
import tempfile
import threading
import time


@dataclass(frozen=True)
class AgentMessageDelivery:
    """Result of accepting a message into an agent-owned durable queue."""

    accepted: bool
    destination: str = ""
    error: str = ""


@dataclass
class _ServerResources:
    process: subprocess.Popen[bytes]
    runtime_dir: tempfile.TemporaryDirectory[str]
    server_log: BinaryIO
    inflight_deliveries: int = 0
    deliveries_idle: threading.Event = field(default_factory=threading.Event)

    def __post_init__(self) -> None:
        self.deliveries_idle.set()


class CodexAppServerTransport:
    """Own one app-server shared by Agent Workspace Codex TUI sessions."""

    def __init__(
        self,
        codex_executable: str,
        *,
        startup_timeout: float = 5.0,
        delivery_timeout: float = 15.0,
    ) -> None:
        self.codex_executable = codex_executable
        self.startup_timeout = startup_timeout
        self.delivery_timeout = delivery_timeout
        self.last_error = ""
        self._lock = threading.Lock()
        self._resources: _ServerResources | None = None
        self._ready = False
        self._closed = False
        self._generation = 0
        self._start_event: threading.Event | None = None

    @property
    def remote_url(self) -> str | None:
        with self._lock:
            resources = self._resources
            if not self._ready or resources is None:
                return None
            if resources.process.poll() is not None:
                self._ready = False
                if not self.last_error:
                    self.last_error = "Codex app-server exited unexpectedly"
                return None
            return self._remote_url(resources.runtime_dir)

    def start(self) -> bool:
        with self._lock:
            if self._closed:
                self.last_error = "Codex app-server transport is closed"
                return False
            if self._ready and self._resources is not None:
                return True
            if self._start_event is not None:
                start_event = self._start_event
                generation = self._generation
                should_start = False
                stale_resources = None
            else:
                self._generation += 1
                generation = self._generation
                start_event = threading.Event()
                self._start_event = start_event
                stale_resources = self._resources
                self._resources = None
                self._ready = False
                self.last_error = ""
                should_start = True

        if not should_start:
            start_event.wait(timeout=self.startup_timeout + 1.0)
            with self._lock:
                return generation == self._generation and self._ready

        if stale_resources is not None:
            self._cleanup_resources(stale_resources)

        resources, error = self._launch_server()
        if resources is None:
            self._finish_start(generation, start_event, error)
            return False

        with self._lock:
            if self._closed or generation != self._generation:
                publish = False
            else:
                self._resources = resources
                publish = True
        if not publish:
            self._cleanup_resources(resources)
            self._finish_start(generation, start_event, "Codex app-server start was cancelled")
            return False

        socket_path = Path(resources.runtime_dir.name) / "server.sock"
        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            if socket_path.is_socket():
                with self._lock:
                    ready = (
                        not self._closed
                        and generation == self._generation
                        and self._resources is resources
                        and resources.process.poll() is None
                    )
                    if ready:
                        self._ready = True
                        self._start_event = None
                        start_event.set()
                        return True
                break
            return_code = resources.process.poll()
            if return_code is not None:
                diagnostics = self._server_diagnostics(resources.runtime_dir)
                error = f"Codex app-server exited with code {return_code}{diagnostics}"
                break
            time.sleep(0.05)
        else:
            diagnostics = self._server_diagnostics(resources.runtime_dir)
            error = f"Codex app-server did not create its control socket in time{diagnostics}"

        self._discard_failed_start(generation, start_event, resources, error)
        return False

    def deliver(self, thread_id: str, message: str) -> AgentMessageDelivery:
        thread_id = thread_id.strip()
        if not thread_id:
            return AgentMessageDelivery(False, error="Codex thread ID is unavailable")
        if not message.strip():
            return AgentMessageDelivery(False, error="Message is empty")
        with self._lock:
            resources = self._resources
            if (
                not self._ready
                or resources is None
                or resources.process.poll() is not None
            ):
                return AgentMessageDelivery(
                    False,
                    error=self.last_error or "Codex app-server is not running",
                )
            resources.inflight_deliveries += 1
            resources.deliveries_idle.clear()
            remote_url = self._remote_url(resources.runtime_dir)
        try:
            try:
                result = subprocess.run(
                    [
                        self.codex_executable,
                        "queue",
                        "--remote",
                        remote_url,
                        "--thread",
                        thread_id,
                        "--message",
                        message,
                        "--resume",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=self.delivery_timeout,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as error:
                return AgentMessageDelivery(False, error=str(error))
        finally:
            with self._lock:
                resources.inflight_deliveries -= 1
                if resources.inflight_deliveries == 0:
                    resources.deliveries_idle.set()
        if result.returncode == 0:
            # `codex queue` can warn that wake-up failed after the app-server has
            # durably accepted the message. Retrying that result would duplicate
            # the user input, so acceptance follows the command's exit status.
            return AgentMessageDelivery(True, destination=f"codex:{thread_id}")
        error = result.stderr.strip() or result.stdout.strip()
        if not error:
            error = f"codex queue exited with code {result.returncode}"
        return AgentMessageDelivery(False, error=error)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._generation += 1
            self._ready = False
            resources = self._resources
            self._resources = None
            start_event = self._start_event
            self._start_event = None
            if start_event is not None:
                start_event.set()
        if resources is None:
            return
        threading.Thread(
            target=self._cleanup_resources,
            args=(resources,),
            name="codex-app-server-reaper",
            daemon=True,
        ).start()

    def _launch_server(self) -> tuple[_ServerResources | None, str]:
        runtime_dir: tempfile.TemporaryDirectory[str] | None = None
        server_log: BinaryIO | None = None
        try:
            runtime_dir = tempfile.TemporaryDirectory(
                prefix=f"agent-workspace-codex-{os.getpid()}-",
            )
            socket_path = Path(runtime_dir.name) / "server.sock"
            log_path = Path(runtime_dir.name) / "app-server.log"
            remote_url = f"unix://{socket_path}"
            server_log = log_path.open("ab", buffering=0)
            process = subprocess.Popen(
                [self.codex_executable, "app-server", "--listen", remote_url],
                stdin=subprocess.DEVNULL,
                stdout=server_log,
                stderr=subprocess.STDOUT,
            )
        except OSError as error:
            if server_log is not None:
                server_log.close()
            if runtime_dir is not None:
                runtime_dir.cleanup()
            return None, str(error)
        return _ServerResources(process, runtime_dir, server_log), ""

    def _finish_start(
        self,
        generation: int,
        start_event: threading.Event,
        error: str,
    ) -> None:
        with self._lock:
            if generation == self._generation:
                self._ready = False
                self.last_error = error
                if self._start_event is start_event:
                    self._start_event = None
            start_event.set()

    def _discard_failed_start(
        self,
        generation: int,
        start_event: threading.Event,
        resources: _ServerResources,
        error: str,
    ) -> None:
        with self._lock:
            if generation == self._generation and self._resources is resources:
                self._resources = None
                owns_resources = True
            else:
                owns_resources = False
        self._finish_start(generation, start_event, error)
        if owns_resources:
            self._cleanup_resources(resources)

    @staticmethod
    def _remote_url(runtime_dir: tempfile.TemporaryDirectory[str]) -> str:
        return f"unix://{Path(runtime_dir.name) / 'server.sock'}"

    @staticmethod
    def _server_diagnostics(runtime_dir: tempfile.TemporaryDirectory[str]) -> str:
        log_path = Path(runtime_dir.name) / "app-server.log"
        try:
            text = log_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""
        return f": {text[-2000:]}" if text else ""

    def _cleanup_resources(self, resources: _ServerResources) -> None:
        resources.deliveries_idle.wait(timeout=self.delivery_timeout + 1.0)
        process = resources.process
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        resources.server_log.close()
        resources.runtime_dir.cleanup()
