from __future__ import annotations

import json
from contextlib import ExitStack
from pathlib import Path
import socket
import threading
import time

from agent_tools.agent_workspace.components.agent_runtime.src.codex_approval import CodexApprovalBroker
from agent_tools.agent_workspace.components.agent_runtime.src.codex_approval import CodexApprovalProxy
from agent_tools.agent_workspace.components.agent_runtime.src.codex_approval import _encode_websocket_frame
from agent_tools.agent_workspace.components.agent_runtime.src.codex_approval import _read_http_header
from agent_tools.agent_workspace.components.agent_runtime.src.codex_approval import _read_websocket_frame


def _register(
    broker: CodexApprovalBroker,
    responses: list[dict[str, object]],
    *,
    method: str = "item/commandExecution/requestApproval",
    params: dict[str, object] | None = None,
) -> str:
    broker.register(
        connection_id=7,
        request_id=41,
        method=method,
        params=params
        or {
            "threadId": "thread-1",
            "turnId": "turn-1",
            "itemId": "item-1",
            "command": "git status",
            "availableDecisions": ["accept", "decline", "cancel"],
        },
        send_response=responses.append,
    )
    return broker.list_pending()[0].token


def test_terminal_proxies_correlate_thread_responses_per_window(tmp_path: Path) -> None:
    broker = CodexApprovalBroker()
    bound: list[tuple[str, str, str]] = []
    signals = {run_id: threading.Event() for run_id in ("fresh", "restored")}
    upstream_path = tmp_path / "server.sock"

    def observe(run_id: str, method: str, thread_id: str) -> None:
        bound.append((run_id, method, thread_id))
        signals[run_id].set()

    def send(connection: socket.socket, payload: dict[str, object], *, masked: bool = False) -> None:
        connection.sendall(_encode_websocket_frame(json.dumps(payload).encode(), masked=masked))

    with ExitStack() as stack:
        listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        listener.settimeout(3)
        listener.bind(str(upstream_path))
        listener.listen()
        connections = {}
        for run_id in signals:
            path = tmp_path / f"{run_id}.sock"
            proxy = CodexApprovalProxy(
                path, upstream_path, broker,
                on_thread=lambda method, thread_id, run_id=run_id: observe(run_id, method, thread_id),
            )
            proxy.start()
            stack.callback(proxy.close)
            client = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            client.settimeout(3)
            client.connect(str(path))
            client.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n\r\n")
            upstream, _address = listener.accept()
            stack.enter_context(upstream)
            upstream.settimeout(3)
            _read_http_header(upstream)
            upstream.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n")
            _read_http_header(client)
            connections[run_id] = client, upstream

        fresh_client, fresh_upstream = connections["fresh"]
        restored_client, restored_upstream = connections["restored"]
        for client, upstream, method in (
            (fresh_client, fresh_upstream, "thread/start"),
            (restored_client, restored_upstream, "thread/resume"),
        ):
            send(client, {"id": 2, "method": method, "params": {}}, masked=True)
            assert json.loads(_read_websocket_frame(upstream).payload)["method"] == method
        send(restored_upstream, {"id": 9, "result": {"thread": {"id": "unrelated"}}})
        _read_websocket_frame(restored_client)
        send(restored_upstream, {"id": 2, "result": {"thread": {"id": "existing-thread"}}})
        _read_websocket_frame(restored_client)
        assert signals["restored"].wait(2)
        assert bound == [("restored", "thread/resume", "existing-thread")]
        send(fresh_upstream, {"id": 2, "result": {"thread": {"id": "new-thread"}}})
        _read_websocket_frame(fresh_client)
        assert signals["fresh"].wait(2)
        assert bound[-1] == ("fresh", "thread/start", "new-thread")

        for client, upstream in connections.values():
            send(upstream, {
                "id": 7, "method": "item/commandExecution/requestApproval",
                "params": {"threadId": "thread", "turnId": "turn", "itemId": "item"},
            })
            _read_websocket_frame(client)
        assert len(broker.list_pending()) == 2


def test_broker_resolves_exact_pending_command_request_once() -> None:
    broker = CodexApprovalBroker()
    responses: list[dict[str, object]] = []
    events: list[tuple[str, str]] = []
    broker.add_listener(lambda event, request: events.append((event, request.item_id)))
    token = _register(broker, responses)

    result = broker.resolve(token, "accept")

    assert result.accepted
    assert responses == [{"decision": "accept"}]
    assert broker.list_pending() == ()
    assert events == [("requested", "item-1"), ("resolved", "item-1")]
    assert not broker.resolve(token, "decline").accepted
    assert not broker.resolve_from_client(7, 41)


def test_broker_leaves_native_tui_as_first_responder_fallback() -> None:
    broker = CodexApprovalBroker()
    responses: list[dict[str, object]] = []
    token = _register(broker, responses)

    assert broker.resolve_from_client(7, 41)
    assert not broker.resolve(token, "accept").accepted
    assert responses == []


def test_broker_rejects_decision_not_advertised_by_codex() -> None:
    broker = CodexApprovalBroker()
    responses: list[dict[str, object]] = []
    token = _register(broker, responses)

    result = broker.resolve(token, "acceptForSession")

    assert not result.accepted
    assert "not available" in result.error
    assert len(broker.list_pending()) == 1


def test_broker_removes_request_when_app_server_reports_it_resolved() -> None:
    broker = CodexApprovalBroker()
    responses: list[dict[str, object]] = []
    events: list[str] = []
    broker.add_listener(lambda event, _request: events.append(event))
    token = _register(broker, responses)

    broker.resolve_from_server(7, 41, "another-thread")
    assert broker.list_pending()[0].token == token

    broker.resolve_from_server(7, 41, "thread-1")

    assert broker.list_pending() == ()
    assert events == ["requested", "resolved"]
    assert not broker.resolve(token, "accept").accepted


def test_server_resolved_keeps_report_tombstone_for_queued_late_tui_response() -> None:
    broker = CodexApprovalBroker()
    responses: list[dict[str, object]] = []
    token = _register(broker, responses)
    assert broker.resolve(token, "accept").accepted

    broker.resolve_from_server(7, 41, "thread-1")

    assert not broker.resolve_from_client(7, 41)
    assert responses == [{"decision": "accept"}]


def test_broker_maps_permission_choices_to_protocol_response() -> None:
    broker = CodexApprovalBroker()
    responses: list[dict[str, object]] = []
    requested = {"network": {"enabled": True}}
    token = _register(
        broker,
        responses,
        method="item/permissions/requestApproval",
        params={
            "threadId": "thread-1",
            "turnId": "turn-1",
            "itemId": "item-1",
            "permissions": requested,
        },
    )

    assert broker.resolve(token, "acceptForSession").accepted
    assert responses == [{"permissions": requested, "scope": "session"}]


def test_masked_websocket_frame_does_not_expose_plain_json_payload() -> None:
    payload = json.dumps({"id": 41, "result": {"decision": "accept"}}).encode()

    frame = _encode_websocket_frame(payload, masked=True)

    assert frame[1] & 0x80
    assert payload not in frame


def test_proxy_mirrors_approval_and_injects_report_decision(tmp_path: Path) -> None:
    upstream_path = tmp_path / "upstream.sock"
    proxy_path = tmp_path / "proxy.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(upstream_path))
    listener.listen(1)
    response_payloads: list[dict[str, object]] = []
    unexpected_payloads: list[dict[str, object]] = []
    response_received = threading.Event()
    server_done = threading.Event()

    def serve() -> None:
        connection, _address = listener.accept()
        try:
            _read_http_header(connection)
            connection.sendall(
                b"HTTP/1.1 101 Switching Protocols\r\n"
                b"Upgrade: websocket\r\nConnection: Upgrade\r\n\r\n"
            )
            initialize = _read_websocket_frame(connection)
            assert json.loads(initialize.payload.decode())["method"] == "initialize"
            request = {
                "id": 17,
                "method": "item/commandExecution/requestApproval",
                "params": {
                    "threadId": "thread-1",
                    "turnId": "turn-1",
                    "itemId": "item-1",
                    "command": "git status",
                    "availableDecisions": ["accept", "decline"],
                },
            }
            connection.sendall(
                _encode_websocket_frame(json.dumps(request).encode(), masked=False)
            )
            frame = _read_websocket_frame(connection)
            response_payloads.append(json.loads(frame.payload.decode()))
            response_received.set()
            connection.settimeout(0.3)
            try:
                unexpected = _read_websocket_frame(connection)
            except socket.timeout:
                pass
            else:
                unexpected_payloads.append(json.loads(unexpected.payload.decode()))
        finally:
            server_done.set()
            connection.close()

    server_thread = threading.Thread(target=serve, daemon=True)
    server_thread.start()
    broker = CodexApprovalBroker()
    proxy = CodexApprovalProxy(proxy_path, upstream_path, broker)
    proxy.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.connect(str(proxy_path))
        client.sendall(
            b"GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
            b"Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        assert b" 101 " in _read_http_header(client).split(b"\r\n", 1)[0]
        client.sendall(
            _encode_websocket_frame(
                json.dumps({"id": 1, "method": "initialize", "params": {}}).encode(),
                masked=True,
            )
        )
        mirrored = _read_websocket_frame(client)
        assert json.loads(mirrored.payload.decode())["id"] == 17
        pending = broker.list_pending()
        assert len(pending) == 1

        assert broker.resolve(pending[0].token, "accept").accepted
        assert response_received.wait(timeout=2)
        late_response = json.dumps({"id": 17, "result": {"decision": "decline"}}).encode()
        midpoint = len(late_response) // 2
        client.sendall(_masked_fragment(late_response[:midpoint], opcode=1, fin=False))
        client.sendall(_masked_fragment(late_response[midpoint:], opcode=0, fin=True))
        assert server_done.wait(timeout=2)
        assert response_payloads == [{"id": 17, "result": {"decision": "accept"}}]
        assert unexpected_payloads == []
    finally:
        client.close()
        proxy.close()
        listener.close()
        server_thread.join(timeout=2)


def _masked_fragment(payload: bytes, *, opcode: int, fin: bool) -> bytes:
    assert len(payload) < 126
    mask = b"test"
    first = (0x80 if fin else 0) | opcode
    encoded = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
    return bytes((first, 0x80 | len(payload))) + mask + encoded


def test_proxy_closes_client_and_discards_approval_on_upstream_eof(tmp_path: Path) -> None:
    upstream_path = tmp_path / "upstream.sock"
    proxy_path = tmp_path / "proxy.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(upstream_path))
    listener.listen(1)
    resolve_first = threading.Event()
    close_upstream = threading.Event()

    def serve() -> None:
        connection, _address = listener.accept()
        try:
            _read_http_header(connection)
            connection.sendall(
                b"HTTP/1.1 101 Switching Protocols\r\n"
                b"Upgrade: websocket\r\nConnection: Upgrade\r\n\r\n"
            )
            _read_websocket_frame(connection)
            request = {
                "id": 23,
                "method": "item/fileChange/requestApproval",
                "params": {
                    "threadId": "thread-1",
                    "turnId": "turn-1",
                    "itemId": "item-1",
                },
            }
            connection.sendall(
                _encode_websocket_frame(json.dumps(request).encode(), masked=False)
            )
            resolve_first.wait(timeout=2)
            resolved = {
                "method": "serverRequest/resolved",
                "params": {"threadId": "thread-1", "requestId": 23},
            }
            connection.sendall(
                _encode_websocket_frame(json.dumps(resolved).encode(), masked=False)
            )
            second_request = {
                "id": 24,
                "method": "item/fileChange/requestApproval",
                "params": {
                    "threadId": "thread-1",
                    "turnId": "turn-1",
                    "itemId": "item-2",
                },
            }
            connection.sendall(
                _encode_websocket_frame(json.dumps(second_request).encode(), masked=False)
            )
            close_upstream.wait(timeout=2)
        finally:
            connection.close()

    server_thread = threading.Thread(target=serve, daemon=True)
    server_thread.start()
    broker = CodexApprovalBroker()
    proxy = CodexApprovalProxy(proxy_path, upstream_path, broker)
    proxy.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(2)
    try:
        client.connect(str(proxy_path))
        client.sendall(
            b"GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
            b"Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        _read_http_header(client)
        client.sendall(
            _encode_websocket_frame(
                json.dumps({"id": 1, "method": "initialize", "params": {}}).encode(),
                masked=True,
            )
        )
        _read_websocket_frame(client)
        assert len(broker.list_pending()) == 1

        resolve_first.set()
        _read_websocket_frame(client)
        _read_websocket_frame(client)
        pending = broker.list_pending()
        assert len(pending) == 1
        assert pending[0].item_id == "item-2"

        close_upstream.set()

        assert client.recv(1) == b""
        deadline = time.monotonic() + 2
        while broker.list_pending() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert broker.list_pending() == ()
    finally:
        client.close()
        proxy.close()
        listener.close()
        server_thread.join(timeout=2)
