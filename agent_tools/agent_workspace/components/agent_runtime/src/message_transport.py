from __future__ import annotations

from dataclasses import dataclass, field
import base64
import json
import os
from pathlib import Path
import secrets
import socket
import stat
import struct
from typing import BinaryIO
from typing import Callable
import subprocess
import tempfile
import threading
import time

from .codex_approval import CodexApprovalBroker
from .codex_approval import CodexApprovalProxy
from .codex_approval import CodexApprovalRequest
from .codex_approval import CodexApprovalResolution


@dataclass(frozen=True)
class AgentMessageDelivery:
    """Result of accepting a message into an agent-owned durable queue."""

    accepted: bool
    destination: str = ""
    error: str = ""
    outcome_unknown: bool = False


@dataclass(frozen=True)
class CodexThreadCreation:
    created: bool
    thread_id: str = ""
    error: str = ""


@dataclass
class _ServerResources:
    process: subprocess.Popen[bytes]
    runtime_dir: tempfile.TemporaryDirectory[str]
    server_log: BinaryIO
    approval_proxy: CodexApprovalProxy | None = None
    terminal_proxies: dict[str, CodexApprovalProxy] = field(default_factory=dict)
    inflight_deliveries: int = 0
    deliveries_idle: threading.Event = field(default_factory=threading.Event)

    def __post_init__(self) -> None:
        self.deliveries_idle.set()


class _UnixWebSocketConnection:
    def __init__(self, socket_path: Path, timeout: float) -> None:
        self.socket_path = socket_path
        self.timeout = timeout
        self.socket: socket.socket | None = None
        self.next_id = 1

    def __enter__(self) -> "_UnixWebSocketConnection":
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(self.timeout)
        connection.connect(str(self.socket_path))
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            "GET / HTTP/1.1\r\n"
            "Host: localhost\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        connection.sendall(request.encode("ascii"))
        response = bytearray()
        while b"\r\n\r\n" not in response:
            chunk = connection.recv(4096)
            if not chunk:
                connection.close()
                raise RuntimeError("Codex app-server closed during websocket handshake")
            response.extend(chunk)
            if len(response) > 64 * 1024:
                connection.close()
                raise RuntimeError("Codex app-server websocket handshake was too large")
        if b" 101 " not in bytes(response).split(b"\r\n", 1)[0]:
            connection.close()
            raise RuntimeError("Codex app-server websocket handshake failed")
        self.socket = connection
        return self

    def __exit__(self, _exc_type: object, _exc: object, _traceback: object) -> None:
        if self.socket is not None:
            self.socket.close()
            self.socket = None

    def call(self, method: str, params: dict[str, object]) -> dict[str, object]:
        request_id = self.next_id
        self.next_id += 1
        self._send_json({"id": request_id, "method": method, "params": params})
        while True:
            response = self._recv_json()
            if response.get("id") != request_id:
                continue
            if "error" in response:
                raise RuntimeError(f"Codex app-server {method} failed: {response['error']}")
            return response

    def notify(self, method: str) -> None:
        self._send_json({"method": method})

    def _send_json(self, payload: dict[str, object]) -> None:
        self._send_frame(json.dumps(payload, separators=(",", ":")).encode("utf-8"))

    def _recv_json(self) -> dict[str, object]:
        while True:
            opcode, payload = self._recv_frame()
            if opcode == 1:
                value = json.loads(payload.decode("utf-8"))
                if isinstance(value, dict):
                    return value
            elif opcode == 8:
                raise RuntimeError("Codex app-server websocket closed")
            elif opcode == 9:
                self._send_frame(payload, opcode=10)

    def _send_frame(self, payload: bytes, *, opcode: int = 1) -> None:
        if self.socket is None:
            raise RuntimeError("Codex app-server websocket is not connected")
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.extend((0x80 | 126,))
            header.extend(struct.pack("!H", length))
        else:
            header.extend((0x80 | 127,))
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self.socket.sendall(bytes(header) + mask + masked)

    def _recv_frame(self) -> tuple[int, bytes]:
        first, second = self._read_exact(2)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8))[0]
        mask = self._read_exact(4) if masked else b""
        payload = self._read_exact(length)
        if masked:
            payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        return opcode, payload

    def _read_exact(self, size: int) -> bytes:
        if self.socket is None:
            raise RuntimeError("Codex app-server websocket is not connected")
        chunks = bytearray()
        while len(chunks) < size:
            chunk = self.socket.recv(size - len(chunks))
            if not chunk:
                raise RuntimeError("Codex app-server websocket closed")
            chunks.extend(chunk)
        return bytes(chunks)


class CodexAppServerTransport:
    """Own one app-server shared by Agent Workspace Codex TUI sessions."""

    def __init__(
        self,
        codex_executable: str,
        *,
        config_options: tuple[str, ...] = (),
        startup_timeout: float = 5.0,
        delivery_timeout: float = 15.0,
    ) -> None:
        self.codex_executable = codex_executable
        self.config_options = tuple(config_options)
        self.startup_timeout = startup_timeout
        self.delivery_timeout = delivery_timeout
        self.last_error = ""
        self.approval_error = ""
        self._lock = threading.Lock()
        self._resources: _ServerResources | None = None
        self._ready = False
        self._closed = False
        self._generation = 0
        self._start_event: threading.Event | None = None
        self.approvals = CodexApprovalBroker()

    def add_approval_listener(
        self,
        listener: Callable[[str, CodexApprovalRequest], None],
    ) -> None:
        self.approvals.add_listener(listener)

    def pending_approvals(self) -> tuple[CodexApprovalRequest, ...]:
        return self.approvals.list_pending()

    def resolve_approval(self, token: str, action: str) -> CodexApprovalResolution:
        return self.approvals.resolve(token, action)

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

    def open_terminal(self, run_id: str, on_thread: Callable[[str, str], None]) -> str | None:
        with self._lock:
            resources = self._resources
            if not self._ready or resources is None or resources.process.poll() is not None:
                return None
            if run_id in resources.terminal_proxies:
                return None
            runtime_path = Path(resources.runtime_dir.name)
            # Keep the socket name short for platforms with small sockaddr_un paths.
            socket_path = runtime_path / f"t-{secrets.token_hex(6)}.sock"
            proxy = CodexApprovalProxy(
                socket_path, runtime_path / "server.sock", self.approvals, on_thread=on_thread,
            )
            try:
                proxy.start()
            except OSError as error:
                self.last_error = f"Codex terminal proxy failed to start: {error}"
                return None
            resources.terminal_proxies[run_id] = proxy
            return f"unix://{socket_path}"

    def close_terminal(self, run_id: str) -> None:
        with self._lock:
            resources = self._resources
            proxy = resources.terminal_proxies.pop(run_id, None) if resources is not None else None
        if proxy is not None:
            proxy.close()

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
                self.approval_error = ""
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
                if stat.S_ISSOCK(socket_path.stat().st_mode):
                    try:
                        approval_proxy = CodexApprovalProxy(
                            Path(resources.runtime_dir.name) / "client.sock",
                            socket_path,
                            self.approvals,
                        )
                        approval_proxy.start()
                        resources.approval_proxy = approval_proxy
                    except OSError as proxy_error:
                        self.approval_error = (
                            f"Codex approval proxy failed to start: {proxy_error}"
                        )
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
            except subprocess.TimeoutExpired:
                return AgentMessageDelivery(
                    False,
                    destination=f"codex:{thread_id}",
                    error=f"Codex did not confirm delivery within {self.delivery_timeout:g} seconds.",
                    outcome_unknown=True,
                )
            except OSError as error:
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

    def create_thread(
        self,
        cwd: Path,
        *,
        model: str = "",
        reasoning_effort: str = "",
    ) -> CodexThreadCreation:
        with self._lock:
            resources = self._resources
            if (
                not self._ready
                or resources is None
                or resources.process.poll() is not None
            ):
                return CodexThreadCreation(
                    False,
                    error=self.last_error or "Codex app-server is not running",
                )
            resources.inflight_deliveries += 1
            resources.deliveries_idle.clear()
            socket_path = Path(resources.runtime_dir.name) / "server.sock"
        config: dict[str, object] = {"bypass_hook_trust": True}
        reasoning_effort = reasoning_effort.strip()
        if reasoning_effort:
            config["model_reasoning_effort"] = reasoning_effort
        params: dict[str, object] = {
            "cwd": str(cwd.resolve()),
            "config": config,
        }
        model = model.strip()
        if model:
            params["model"] = model
        try:
            try:
                with _UnixWebSocketConnection(
                    socket_path,
                    timeout=self.startup_timeout,
                ) as connection:
                    connection.call(
                        "initialize",
                        {
                            "clientInfo": {
                                "name": "agent-workspace",
                                "version": "1",
                            }
                        },
                    )
                    connection.notify("initialized")
                    response = connection.call("thread/start", params)
            except (OSError, ValueError, RuntimeError) as error:
                return CodexThreadCreation(False, error=str(error))
        finally:
            with self._lock:
                resources.inflight_deliveries -= 1
                if resources.inflight_deliveries == 0:
                    resources.deliveries_idle.set()
        response_result = response.get("result")
        thread = response_result.get("thread") if isinstance(response_result, dict) else None
        thread_id = thread.get("id") if isinstance(thread, dict) else None
        if isinstance(thread_id, str) and thread_id:
            return CodexThreadCreation(True, thread_id=thread_id)
        return CodexThreadCreation(False, error="Codex app-server returned no thread ID")

    def close(self, *, wait: bool = False) -> None:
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
        if wait:
            self._cleanup_resources(resources)
            return
        threading.Thread(
            target=self._cleanup_resources,
            args=(resources,),
            name="codex-app-server-reaper",
            # Keep the parent process alive until the child app-server has
            # exited. A daemon reaper can be killed together with the UI and
            # leave the app-server holding its thread-writer lock.
            daemon=False,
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
            command = [self.codex_executable, "app-server"]
            for option in self.config_options:
                command.extend(["-c", option])
            command.extend(["--listen", remote_url])
            process = subprocess.Popen(
                command,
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
        runtime_path = Path(runtime_dir.name)
        proxy_path = runtime_path / "client.sock"
        socket_path = proxy_path if proxy_path.exists() else runtime_path / "server.sock"
        return f"unix://{socket_path}"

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
        for proxy in resources.terminal_proxies.values():
            proxy.close()
        if resources.approval_proxy is not None:
            resources.approval_proxy.close()
        process = resources.process
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=30)
        resources.server_log.close()
        resources.runtime_dir.cleanup()
