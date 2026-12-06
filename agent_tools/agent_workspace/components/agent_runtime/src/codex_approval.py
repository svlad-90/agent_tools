from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
from pathlib import Path
import secrets
import socket
import struct
import threading
import time
from typing import Callable


_APPROVAL_METHODS = {
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
    "item/permissions/requestApproval",
}
_MAX_HTTP_HEADER_BYTES = 64 * 1024
_MAX_FRAME_BYTES = 16 * 1024 * 1024
_MAX_RESOLVED_RPC_TOMBSTONES = 512


@dataclass(frozen=True)
class CodexApprovalRequest:
    token: str
    method: str
    thread_id: str
    turn_id: str
    item_id: str
    params: dict[str, object]
    requested_at: float

    def as_dict(self) -> dict[str, object]:
        return {
            "token": self.token,
            "method": self.method,
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "item_id": self.item_id,
            "params": self.params,
            "requested_at": self.requested_at,
        }


@dataclass(frozen=True)
class CodexApprovalResolution:
    accepted: bool
    error: str = ""


@dataclass
class _PendingApproval:
    request: CodexApprovalRequest
    connection_id: int
    request_id: object
    send_response: Callable[[dict[str, object]], None]


class CodexApprovalBroker:
    """Tracks approval requests without replacing the Codex TUI approval UI."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[str, _PendingApproval] = {}
        self._by_rpc: dict[tuple[int, str], str] = {}
        self._resolved_by_report: set[tuple[int, str]] = set()
        self._resolved_order: deque[tuple[int, str]] = deque()
        self._listeners: list[Callable[[str, CodexApprovalRequest], None]] = []
        self._next_connection_id = 1

    def allocate_connection_id(self) -> int:
        with self._lock:
            connection_id = self._next_connection_id
            self._next_connection_id += 1
            return connection_id

    def add_listener(
        self,
        listener: Callable[[str, CodexApprovalRequest], None],
    ) -> None:
        with self._lock:
            self._listeners.append(listener)

    def list_pending(self) -> tuple[CodexApprovalRequest, ...]:
        with self._lock:
            return tuple(item.request for item in self._pending.values())

    def register(
        self,
        *,
        connection_id: int,
        request_id: object,
        method: str,
        params: dict[str, object],
        send_response: Callable[[dict[str, object]], None],
    ) -> None:
        if method not in _APPROVAL_METHODS:
            return
        thread_id = params.get("threadId")
        turn_id = params.get("turnId")
        item_id = params.get("itemId")
        if not all(isinstance(value, str) and value for value in (thread_id, turn_id, item_id)):
            return
        token = secrets.token_urlsafe(24)
        request = CodexApprovalRequest(
            token=token,
            method=method,
            thread_id=thread_id,
            turn_id=turn_id,
            item_id=item_id,
            params=dict(params),
            requested_at=time.time(),
        )
        rpc_key = (connection_id, _request_id_key(request_id))
        with self._lock:
            self._resolved_by_report.discard(rpc_key)
            previous_token = self._by_rpc.get(rpc_key)
            if previous_token is not None:
                self._pending.pop(previous_token, None)
            self._pending[token] = _PendingApproval(
                request=request,
                connection_id=connection_id,
                request_id=request_id,
                send_response=send_response,
            )
            self._by_rpc[rpc_key] = token
            listeners = tuple(self._listeners)
        self._notify(listeners, "requested", request)

    def resolve(self, token: str, action: str) -> CodexApprovalResolution:
        with self._lock:
            pending = self._pending.get(token)
            if pending is None:
                return CodexApprovalResolution(False, "Approval request is no longer pending")
            try:
                response = _approval_response(pending.request, action)
            except ValueError as error:
                return CodexApprovalResolution(False, str(error))
            self._remove_locked(token, pending)
            self._remember_report_resolution_locked(
                (pending.connection_id, _request_id_key(pending.request_id)),
            )
            listeners = tuple(self._listeners)
        try:
            pending.send_response(response)
        except OSError as error:
            with self._lock:
                self._resolved_by_report.discard(
                    (pending.connection_id, _request_id_key(pending.request_id)),
                )
            self._notify(listeners, "unavailable", pending.request)
            return CodexApprovalResolution(False, str(error))
        self._notify(listeners, "resolved", pending.request)
        return CodexApprovalResolution(True)

    def resolve_from_client(self, connection_id: int, request_id: object) -> bool:
        """Return false when a late TUI response must not be sent upstream."""
        rpc_key = (connection_id, _request_id_key(request_id))
        with self._lock:
            if rpc_key in self._resolved_by_report:
                self._resolved_by_report.remove(rpc_key)
                return False
            token = self._by_rpc.get(rpc_key)
            if token is None:
                return True
            pending = self._pending.get(token)
            if pending is None:
                return False
            self._remove_locked(token, pending)
            listeners = tuple(self._listeners)
        self._notify(listeners, "resolved", pending.request)
        return True

    def resolve_from_server(
        self,
        connection_id: int,
        request_id: object,
        thread_id: str | None,
    ) -> None:
        rpc_key = (connection_id, _request_id_key(request_id))
        with self._lock:
            token = self._by_rpc.get(rpc_key)
            if token is None:
                return
            pending = self._pending.get(token)
            if pending is None:
                return
            if thread_id is not None and pending.request.thread_id != thread_id:
                return
            self._remove_locked(token, pending)
            listeners = tuple(self._listeners)
        self._notify(listeners, "resolved", pending.request)

    def discard_connection(self, connection_id: int) -> None:
        with self._lock:
            removed = [
                (token, pending)
                for token, pending in self._pending.items()
                if pending.connection_id == connection_id
            ]
            for token, pending in removed:
                self._remove_locked(token, pending)
            self._resolved_by_report = {
                key for key in self._resolved_by_report if key[0] != connection_id
            }
            listeners = tuple(self._listeners)
        for _token, pending in removed:
            self._notify(listeners, "unavailable", pending.request)

    def _remove_locked(self, token: str, pending: _PendingApproval) -> None:
        self._pending.pop(token, None)
        self._by_rpc.pop(
            (pending.connection_id, _request_id_key(pending.request_id)),
            None,
        )

    def _remember_report_resolution_locked(self, rpc_key: tuple[int, str]) -> None:
        self._resolved_by_report.add(rpc_key)
        self._resolved_order.append(rpc_key)
        while len(self._resolved_order) > _MAX_RESOLVED_RPC_TOMBSTONES:
            expired = self._resolved_order.popleft()
            self._resolved_by_report.discard(expired)

    @staticmethod
    def _notify(
        listeners: tuple[Callable[[str, CodexApprovalRequest], None], ...],
        event: str,
        request: CodexApprovalRequest,
    ) -> None:
        for listener in listeners:
            try:
                listener(event, request)
            except Exception:
                continue


class CodexApprovalProxy:
    """Transparent Unix WebSocket proxy for approvals and terminal thread binding."""

    def __init__(
        self,
        listen_path: Path,
        upstream_path: Path,
        broker: CodexApprovalBroker,
        *,
        on_thread: Callable[[str, str], None] | None = None,
    ) -> None:
        self.listen_path = listen_path
        self.upstream_path = upstream_path
        self.broker = broker
        self.on_thread = on_thread
        self._closed = threading.Event()
        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._connections: set[socket.socket] = set()
        self._connections_lock = threading.Lock()

    def start(self) -> None:
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(str(self.listen_path))
            listener.listen()
            listener.settimeout(0.2)
        except OSError:
            listener.close()
            try:
                self.listen_path.unlink()
            except FileNotFoundError:
                pass
            raise
        self._listener = listener
        self._thread = threading.Thread(
            target=self._accept_loop,
            name="codex-approval-proxy",
            daemon=True,
        )
        self._thread.start()

    def close(self) -> None:
        self._closed.set()
        listener = self._listener
        if listener is not None:
            try:
                listener.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            listener.close()
        with self._connections_lock:
            connections = tuple(self._connections)
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()
        if self._thread is not None:
            self._thread.join(timeout=2)
        try:
            self.listen_path.unlink()
        except FileNotFoundError:
            pass

    def _accept_loop(self) -> None:
        listener = self._listener
        if listener is None:
            return
        while not self._closed.is_set():
            try:
                client, _address = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            connection_id = self.broker.allocate_connection_id()
            with self._connections_lock:
                if self._closed.is_set():
                    client.close()
                    break
                self._connections.add(client)
            threading.Thread(
                target=self._handle_connection,
                args=(connection_id, client),
                name=f"codex-approval-client-{connection_id}",
                daemon=True,
            ).start()

    def _handle_connection(self, connection_id: int, client: socket.socket) -> None:
        upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        with self._connections_lock:
            if self._closed.is_set():
                upstream.close()
                return
            self._connections.add(upstream)
        try:
            upstream.connect(str(self.upstream_path))
            request_header = _read_http_header(client)
            upstream.sendall(_without_websocket_extensions(request_header))
            response_header = _read_http_header(upstream)
            client.sendall(response_header)
            upstream_write_lock = threading.Lock()
            thread_requests: dict[int | str, str] = {}
            thread_requests_lock = threading.Lock()
            downstream = threading.Thread(
                target=self._forward_server_frames,
                args=(connection_id, upstream, client, upstream_write_lock, thread_requests, thread_requests_lock),
                name=f"codex-approval-downstream-{connection_id}",
                daemon=True,
            )
            downstream.start()
            self._forward_client_frames(
                connection_id,
                client,
                upstream,
                upstream_write_lock,
                thread_requests,
                thread_requests_lock,
            )
        except OSError:
            pass
        finally:
            self.broker.discard_connection(connection_id)
            for connection in (client, upstream):
                with self._connections_lock:
                    self._connections.discard(connection)
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                connection.close()

    def _forward_server_frames(
        self,
        connection_id: int,
        upstream: socket.socket,
        client: socket.socket,
        upstream_write_lock: threading.Lock,
        thread_requests: dict[int | str, str],
        thread_requests_lock: threading.Lock,
    ) -> None:
        assembler = _WebSocketMessageAssembler()
        try:
            while not self._closed.is_set():
                bound_thread: tuple[str, str] | None = None
                frame = _read_websocket_frame(upstream)
                message = assembler.feed(frame.opcode, frame.fin, frame.payload)
                if message is not None:
                    payload = _json_object(message)
                    if payload is not None:
                        method = payload.get("method")
                        params = payload.get("params")
                        request_id = payload.get("id")
                        if (
                            self.on_thread is not None
                            and isinstance(request_id, (int, str))
                            and method is None
                            and ("result" in payload or "error" in payload)
                        ):
                            with thread_requests_lock:
                                request_method = thread_requests.pop(request_id, None)
                            result = payload.get("result")
                            thread = result.get("thread") if isinstance(result, dict) else None
                            thread_id = thread.get("id") if isinstance(thread, dict) else None
                            if request_method is not None and isinstance(thread_id, str):
                                bound_thread = request_method, thread_id
                        if (
                            isinstance(method, str)
                            and method in _APPROVAL_METHODS
                            and "id" in payload
                            and isinstance(params, dict)
                        ):
                            request_id = payload["id"]

                            def send_response(
                                result: dict[str, object],
                                *,
                                request_id: object = request_id,
                            ) -> None:
                                response = json.dumps(
                                    {"id": request_id, "result": result},
                                    separators=(",", ":"),
                                ).encode("utf-8")
                                encoded = _encode_websocket_frame(response, masked=True)
                                with upstream_write_lock:
                                    upstream.sendall(encoded)

                            self.broker.register(
                                connection_id=connection_id,
                                request_id=request_id,
                                method=method,
                                params=params,
                                send_response=send_response,
                            )
                        elif (
                            method == "serverRequest/resolved"
                            and isinstance(params, dict)
                        ):
                            thread_id = params.get("threadId")
                            if not isinstance(thread_id, str):
                                thread_id = None
                            if "requestId" in params:
                                self.broker.resolve_from_server(
                                    connection_id,
                                    params["requestId"],
                                    thread_id,
                                )
                client.sendall(frame.raw)
                if bound_thread is not None and self.on_thread is not None:
                    self.on_thread(*bound_thread)
        except OSError:
            pass
        finally:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _forward_client_frames(
        self,
        connection_id: int,
        client: socket.socket,
        upstream: socket.socket,
        upstream_write_lock: threading.Lock,
        thread_requests: dict[int | str, str],
        thread_requests_lock: threading.Lock,
    ) -> None:
        assembler = _WebSocketMessageAssembler()
        pending_text_frames: list[bytes] = []
        while not self._closed.is_set():
            frame = _read_websocket_frame(client)
            message = assembler.feed(frame.opcode, frame.fin, frame.payload)
            if frame.opcode == 1 and not frame.fin:
                pending_text_frames = [frame.raw]
                continue
            if frame.opcode == 0 and pending_text_frames:
                pending_text_frames.append(frame.raw)
                if message is None:
                    continue
                encoded_frames = b"".join(pending_text_frames)
                pending_text_frames = []
            else:
                encoded_frames = frame.raw
            should_forward = True
            if message is not None:
                payload = _json_object(message)
                if payload is not None and self.on_thread is not None:
                    method = payload.get("method")
                    request_id = payload.get("id")
                    if (
                        isinstance(method, str)
                        and method in {"thread/start", "thread/resume"}
                        and isinstance(request_id, (int, str))
                    ):
                        with thread_requests_lock:
                            thread_requests[request_id] = method
                if (
                    payload is not None
                    and "id" in payload
                    and ("result" in payload or "error" in payload)
                ):
                    should_forward = self.broker.resolve_from_client(
                        connection_id,
                        payload["id"],
                    )
            if should_forward:
                with upstream_write_lock:
                    upstream.sendall(encoded_frames)


@dataclass(frozen=True)
class _WebSocketFrame:
    raw: bytes
    opcode: int
    fin: bool
    payload: bytes


class _WebSocketMessageAssembler:
    def __init__(self) -> None:
        self._opcode: int | None = None
        self._payload = bytearray()

    def feed(self, opcode: int, fin: bool, payload: bytes) -> bytes | None:
        if opcode == 1:
            if fin:
                return payload
            self._opcode = opcode
            self._payload = bytearray(payload)
            return None
        if opcode == 0 and self._opcode == 1:
            self._payload.extend(payload)
            if fin:
                message = bytes(self._payload)
                self._opcode = None
                self._payload.clear()
                return message
        return None


def _approval_response(request: CodexApprovalRequest, action: str) -> dict[str, object]:
    if request.method == "item/commandExecution/requestApproval":
        available = request.params.get("availableDecisions")
        allowed = (
            {item for item in available if isinstance(item, str)}
            if isinstance(available, list)
            else {"accept", "acceptForSession", "decline", "cancel"}
        )
        if action not in allowed:
            raise ValueError("This command approval decision is not available")
        return {"decision": action}
    if request.method == "item/fileChange/requestApproval":
        if action not in {"accept", "acceptForSession", "decline", "cancel"}:
            raise ValueError("Unsupported file-change approval decision")
        return {"decision": action}
    if request.method == "item/permissions/requestApproval":
        permissions = request.params.get("permissions")
        if not isinstance(permissions, dict):
            raise ValueError("Permission request has no valid permission profile")
        if action == "decline":
            return {"permissions": {}, "scope": "turn"}
        if action == "accept":
            return {"permissions": permissions, "scope": "turn"}
        if action == "acceptForSession":
            return {"permissions": permissions, "scope": "session"}
        raise ValueError("Unsupported permission approval decision")
    raise ValueError("Unsupported approval request")


def _request_id_key(request_id: object) -> str:
    return json.dumps(request_id, sort_keys=True, separators=(",", ":"))


def _read_http_header(connection: socket.socket) -> bytes:
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = connection.recv(4096)
        if not chunk:
            raise OSError("WebSocket connection closed during handshake")
        data.extend(chunk)
        if len(data) > _MAX_HTTP_HEADER_BYTES:
            raise OSError("WebSocket handshake header is too large")
    marker = data.index(b"\r\n\r\n") + 4
    if marker != len(data):
        raise OSError("WebSocket peer sent frames before handshake completed")
    return bytes(data)


def _without_websocket_extensions(header: bytes) -> bytes:
    lines = header.split(b"\r\n")
    kept = [
        line
        for line in lines
        if not line.lower().startswith(b"sec-websocket-extensions:")
    ]
    return b"\r\n".join(kept)


def _read_websocket_frame(connection: socket.socket) -> _WebSocketFrame:
    first = _read_exact(connection, 2)
    first_byte, second_byte = first
    fin = bool(first_byte & 0x80)
    opcode = first_byte & 0x0F
    masked = bool(second_byte & 0x80)
    length = second_byte & 0x7F
    extension = b""
    if length == 126:
        extension = _read_exact(connection, 2)
        length = struct.unpack("!H", extension)[0]
    elif length == 127:
        extension = _read_exact(connection, 8)
        length = struct.unpack("!Q", extension)[0]
    if length > _MAX_FRAME_BYTES:
        raise OSError("WebSocket frame is too large")
    mask = _read_exact(connection, 4) if masked else b""
    encoded_payload = _read_exact(connection, length)
    payload = encoded_payload
    if masked:
        payload = bytes(
            value ^ mask[index % 4]
            for index, value in enumerate(encoded_payload)
        )
    return _WebSocketFrame(
        raw=first + extension + mask + encoded_payload,
        opcode=opcode,
        fin=fin,
        payload=payload,
    )


def _encode_websocket_frame(payload: bytes, *, masked: bool) -> bytes:
    marker = 0x80 if masked else 0
    if len(payload) < 126:
        header = bytes((0x81, marker | len(payload)))
    elif len(payload) <= 0xFFFF:
        header = bytes((0x81, marker | 126)) + struct.pack("!H", len(payload))
    else:
        header = bytes((0x81, marker | 127)) + struct.pack("!Q", len(payload))
    if not masked:
        return header + payload
    mask = secrets.token_bytes(4)
    encoded = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
    return header + mask + encoded


def _read_exact(connection: socket.socket, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        chunk = connection.recv(size - len(chunks))
        if not chunk:
            raise OSError("WebSocket connection closed")
        chunks.extend(chunk)
    return bytes(chunks)


def _json_object(payload: bytes) -> dict[str, object] | None:
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None
