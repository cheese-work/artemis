"""Computer registry and host-agent authentication (CHE-1095, release B1).

Server API seam: real HTTP/WebSocket requests against the app with a temp
SQLite file. No adb, device, browser or Cloudflare. Everything is behind
ARTEMIS_HOST_AGENT.
"""

from __future__ import annotations

import base64
import asyncio
import json
import socket
import sqlite3
import struct
import time
from contextlib import closing
from hashlib import sha256
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
import pytest
import pytest_asyncio
import uvicorn
from websockets.asyncio.client import connect as websocket_connect
from websockets.exceptions import ConnectionClosedError
from starlette.types import ExceptionHandler
from starlette.websockets import WebSocketDisconnect

from apps.admin_console.core import agent_auth
from apps.admin_console.core.access_control import AdminAPIError, admin_api_error_handler
from apps.admin_console.database.connection import db_session
from apps.admin_console.database.repositories.run_catalog_repository import run_catalog_repo
from apps.admin_console.routers import agent as agent_router
from apps.admin_console.server import proxy_aware_app
from apps.admin_console.services import host_registry as hr
from apps.admin_console.services import recording_conversion as rc_module
from apps.admin_console.services import run_storage
from apps.admin_console.services.host_registry import host_registry
from apps.admin_console.services.host_tunnel import HostTunnels
from apps.admin_console.services.recording_assignments import (
    RECORDING_CAP_SECONDS,
    RecordingAssignmentStore,
)
from artemis.runtime.host_endpoints import HostEndpointRegistry
from artemis.runtime.host_protocol import CONTRACT

HOST = {"Host": "localhost"}
# Only stops a stalled wire test from hanging; a tight deadline on loopback I/O measures how busy the host is (CHE-2010).
STALL_BOUND = 60


def test_agent_unenroll_revokes_only_authenticated_identity(admin):
    key = Ed25519PrivateKey.generate()
    first = _enroll(admin, _new_code(admin)["code"], key).json()["host_id"]
    second = _enroll(admin, _new_code(admin)["code"], Ed25519PrivateKey.generate()).json()[
        "host_id"
    ]
    with admin.websocket_connect("/api/agent/connect", headers=HOST) as ws:
        ws.send_json(_hello(admin, key, first))
        reply = ws.receive_json()
    headers = {"Authorization": f"Bearer {reply['token']}"}
    response = admin.post("/api/agent/unenroll", headers=headers, json={"host_id": second})
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "revoked"}
    assert host_registry.validate_token(reply["token"], "connect") is None
    hosts, _ = host_registry.list_hosts()
    assert next(host for host in hosts if host["id"] == first)["status"] == "revoked"
    assert next(host for host in hosts if host["id"] == second)["status"] != "revoked"


def test_agent_unenroll_requires_token_and_feature_flag(admin, monkeypatch):
    assert admin.post("/api/agent/unenroll").status_code == 401
    assert (
        admin.post("/api/agent/unenroll", headers={"Authorization": "Bearer forged"}).status_code
        == 401
    )
    monkeypatch.setenv("ARTEMIS_HOST_AGENT", "0")
    assert admin.post("/api/agent/unenroll").status_code == 404


def test_installer_artifacts_require_code_and_feature_flag(admin, monkeypatch, tmp_path):
    distribution = tmp_path / "dist"
    distribution.mkdir()
    (distribution / "install.sh").write_text("#!/bin/sh\nprintf installed\n")
    (distribution / "SHA256SUMS").write_text("manifest\n")
    monkeypatch.setenv("ARTEMIS_AGENT_DIST_DIR", str(distribution))
    assert admin.get("/api/agent/install.sh").status_code == 401
    code = _new_code(admin)["code"]
    headers = {"x-artemis-enrollment-code": code}
    response = admin.get("/api/agent/install.sh", headers=headers)
    assert response.status_code == 200
    assert response.text.startswith("#!/bin/sh")
    assert admin.get("/api/agent/dist/SHA256SUMS", headers=headers).text == "manifest\n"
    monkeypatch.setenv("ARTEMIS_HOST_AGENT", "0")
    assert admin.get("/api/agent/install.sh", headers=headers).status_code == 404


def test_installer_rejects_unknown_artifacts_and_symlinks(admin, monkeypatch, tmp_path):
    distribution = tmp_path / "dist"
    distribution.mkdir()
    secret = tmp_path / "secret"
    secret.write_text("CANARY-SECRET")
    (distribution / "smartqa-host-linux-amd64").symlink_to(secret)
    monkeypatch.setenv("ARTEMIS_AGENT_DIST_DIR", str(distribution))
    headers = {"x-artemis-enrollment-code": _new_code(admin)["code"]}
    for artifact in [
        "secret",
        "..%2Fsecret",
        "smartqa-host-linux-amd64",
        "smartqa-host-linux-arm64",
    ]:
        response = admin.get(f"/api/agent/dist/{artifact}", headers=headers)
        assert response.status_code == 404
        assert "CANARY-SECRET" not in response.text


def test_installer_serves_exact_three_build_targets(admin, monkeypatch, tmp_path):
    names = [
        "smartqa-host-linux-amd64",
        "smartqa-host-darwin-arm64",
        "smartqa-host-windows-amd64.exe",
    ]
    for name in names:
        (tmp_path / name).write_bytes(b"test-binary")
    monkeypatch.setenv("ARTEMIS_AGENT_DIST_DIR", str(tmp_path))
    headers = {"x-artemis-enrollment-code": _new_code(admin)["code"]}
    for name in names:
        response = admin.get(f"/api/agent/dist/{name}", headers=headers)
        assert response.status_code == 200
        assert response.content == b"test-binary"


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def _pub(key: Ed25519PrivateKey) -> str:
    return _b64(
        key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    )


@pytest.fixture(autouse=True)
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTEMIS_HOST_AGENT", "enabled")
    monkeypatch.setattr(host_registry, "db_path", tmp_path / "hosts.db")
    monkeypatch.setattr(run_catalog_repo, "db_path", tmp_path / "hosts.db")
    monkeypatch.setattr(run_catalog_repo, "traces_dir", tmp_path / "traces")
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(host_registry, "clock", lambda: clock["now"])
    host_registry.reset_memory()
    yield clock
    host_registry.reset_memory()


@pytest.fixture
def clock(registry):
    return registry


@pytest.fixture
def admin():
    return TestClient(proxy_aware_app, client=("127.0.0.1", 50000), base_url="http://localhost")


@pytest.fixture
def stranger():
    return TestClient(proxy_aware_app, client=("203.0.113.5", 50000), base_url="http://localhost")


def _new_code(admin) -> dict:
    response = admin.post("/api/hosts/enrollment-codes")
    assert response.status_code == 200, response.text
    return response.json()


def _enroll(client, code, key, name="Lab Mac", ip="198.51.100.7"):
    public = _pub(key)
    return client.post(
        "/api/agent/enroll",
        headers={"cf-connecting-ip": ip},
        json={
            "code": code,
            "public_key": public,
            "signature": _b64(key.sign(hr.enroll_message(code, public))),
            "name": name,
            "os": "macOS 15",
            "agent_version": "0.1.0",
            "protocol_version": hr.PROTOCOL_VERSION,
        },
    )


def _enrolled(admin, key=None, name="Lab Mac"):
    key = key or Ed25519PrivateKey.generate()
    code = _new_code(admin)["code"]
    response = _enroll(admin, code, key, name)
    assert response.status_code == 200, response.text
    return key, response.json()["host_id"]


def _hello(client, key, host_id, *, protocol=None, ts=None, nonce=None, audience=None):
    challenge = client.post("/api/agent/challenge", json={"host_id": host_id}).json()
    nonce = nonce or challenge["nonce"]
    audience = audience or challenge["audience"]
    protocol = protocol or hr.PROTOCOL_VERSION
    ts = ts if ts is not None else int(host_registry.clock())
    message = hr.connect_message(audience, protocol, host_id, nonce, ts)
    return {
        "type": "hello",
        "host_id": host_id,
        "nonce": nonce,
        "protocol_version": protocol,
        "timestamp": ts,
        "signature": _b64(key.sign(message)),
        "agent_version": "0.1.0",
    }


def _guarded_app() -> FastAPI:
    app = FastAPI()
    app.add_exception_handler(AdminAPIError, cast(ExceptionHandler, admin_api_error_handler))
    return app


def _handshake(client, key, host_id, **kw):
    """Open the socket; return (context to exit, ws, first server reply)."""
    context = client.websocket_connect("/api/agent/connect", headers=HOST)
    ws = context.__enter__()
    ws.send_json(_hello(client, key, host_id, **kw))
    return context, ws, ws.receive_json()


@pytest.fixture
def recording_store(admin):
    return RecordingAssignmentStore(host_registry.db_path, clock=host_registry.clock)


def test_recording_sync_empty_snapshot(admin):
    key, host_id = _enrolled(admin)
    with admin.websocket_connect("/api/agent/connect", headers=HOST) as ws:
        ws.send_json(_hello(admin, key, host_id))
        connected = ws.receive_json()
        assert connected["type"] == "connected"
        assert connected["recordings"] == []


def test_recording_sync_snapshot_filters_and_orders_rows(admin, clock, recording_store):
    key, host_id = _enrolled(admin)
    recording_store.assign(host_id, "expired", 1)
    stopped = recording_store.assign(host_id, "pending-stop", 2)
    assert recording_store.request_stop(stopped.session_id)
    acked = recording_store.assign(host_id, "acked-stop", 3)
    assert recording_store.request_stop(acked.session_id)
    assert recording_store.acknowledge(host_id, acked.recording_id, 2)
    clock["now"] += RECORDING_CAP_SECONDS + 1
    active = recording_store.assign(host_id, "active", 4)

    with admin.websocket_connect("/api/agent/connect", headers=HOST) as ws:
        ws.send_json(_hello(admin, key, host_id))
        assert ws.receive_json()["recordings"] == [
            {
                "recording_id": stopped.recording_id,
                "session_id": stopped.session_id,
                "run_generation": 2,
                "desired_state": "stop",
                "revision": 2,
                "deadline": stopped.deadline,
            },
            {
                "recording_id": active.recording_id,
                "session_id": active.session_id,
                "run_generation": 4,
                "desired_state": "record",
                "revision": 1,
                "deadline": active.deadline,
            },
        ]


def test_recording_sync_snapshot_is_host_scoped(admin, recording_store):
    key, host_id = _enrolled(admin)
    _, other_host = _enrolled(admin)
    own = recording_store.assign(host_id, "own", 1)
    recording_store.assign(other_host, "other", 1)

    with admin.websocket_connect("/api/agent/connect", headers=HOST) as ws:
        ws.send_json(_hello(admin, key, host_id))
        assert [row["recording_id"] for row in ws.receive_json()["recordings"]] == [
            own.recording_id
        ]


def test_recording_sync_ack_clears_stop_on_reconnect(admin, recording_store, caplog):
    caplog.set_level("INFO", logger=agent_router.__name__)
    key, host_id = _enrolled(admin)
    row = recording_store.assign(host_id, "pending-stop", 1)
    assert recording_store.request_stop(row.session_id)
    with admin.websocket_connect("/api/agent/connect", headers=HOST) as ws:
        ws.send_json(_hello(admin, key, host_id))
        assert ws.receive_json()["recordings"][0]["revision"] == 2
        ack = {"type": "recording_ack", "recording_id": row.recording_id, "revision": 2}
        ws.send_json(ack)
        ws.send_json(ack)
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}

    event = f"event=recording_acked host_id={host_id} recording_id={row.recording_id} revision=2"
    assert [message.removeprefix("session_id=- ") for message in caplog.messages].count(event) == 1
    db_path = host_registry.db_path
    assert db_path is not None
    with closing(sqlite3.connect(db_path)) as connection:
        assert connection.execute(
            "SELECT acked_revision FROM host_recording_assignments WHERE recording_id = ?",
            (row.recording_id,),
        ).fetchone() == (2,)
    with admin.websocket_connect("/api/agent/connect", headers=HOST) as ws:
        ws.send_json(_hello(admin, key, host_id))
        assert ws.receive_json()["recordings"] == []


def test_recording_sync_ack_uses_authenticated_host(admin, recording_store):
    key, host_id = _enrolled(admin)
    _, other_host = _enrolled(admin)
    row = recording_store.assign(other_host, "other", 1)
    with admin.websocket_connect("/api/agent/connect", headers=HOST) as ws:
        ws.send_json(_hello(admin, key, host_id))
        ws.receive_json()
        ws.send_json(
            {
                "type": "recording_ack",
                "host_id": other_host,
                "recording_id": row.recording_id,
                "revision": 1,
            }
        )
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}

    assert recording_store.reconcile(other_host, host_registry.clock()) == [row]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("revision", None),
        ("revision", True),
        ("revision", "2"),
        ("revision", 2.0),
        ("revision", 0),
        ("recording_id", None),
        ("recording_id", "x" * 65),
        ("recording_id", ["untrusted-log-canary"]),
    ],
)
def test_recording_sync_ignores_malformed_ack(admin, recording_store, caplog, field, value):
    caplog.set_level("INFO", logger=agent_router.__name__)
    key, host_id = _enrolled(admin)
    row = recording_store.assign(host_id, "pending-stop", 1)
    assert recording_store.request_stop(row.session_id)
    ack = {"type": "recording_ack", "recording_id": row.recording_id, "revision": 2}
    if value is None:
        del ack[field]
    else:
        ack[field] = value
    with (
        patch.object(RecordingAssignmentStore, "acknowledge") as acknowledge,
        admin.websocket_connect("/api/agent/connect", headers=HOST) as ws,
    ):
        ws.send_json(_hello(admin, key, host_id))
        ws.receive_json()
        ws.send_json(ack)
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}
        acknowledge.assert_not_called()

    assert recording_store.reconcile(host_id, host_registry.clock())[0].acked_revision == 0
    ignored = [
        event.removeprefix("session_id=- ")
        for event in caplog.messages
        if "event=recording_ack_ignored" in event
    ]
    assert ignored == [f"event=recording_ack_ignored host_id={host_id} reason=invalid_{field}"]
    assert row.recording_id not in ignored[0]


@pytest.mark.parametrize("fields", [{"revision": 1 << 63}, {"recording_id": "\ud800"}])
def test_recording_sync_unmatchable_ack_keeps_connection_open(admin, recording_store, fields):
    key, host_id = _enrolled(admin)
    row = recording_store.assign(host_id, "active", 1)
    with admin.websocket_connect("/api/agent/connect", headers=HOST) as ws:
        ws.send_json(_hello(admin, key, host_id))
        ws.receive_json()
        ack = {"type": "recording_ack", "recording_id": row.recording_id, "revision": 1, **fields}
        ws.send_text(json.dumps(ack))
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}

    assert recording_store.reconcile(host_id, host_registry.clock()) == [row]


def test_recorder_ready_uses_signed_hello_clock_offset(admin, clock, recording_store, caplog):
    caplog.set_level("INFO", logger=agent_router.__name__)
    key, host_id = _enrolled(admin)
    row = recording_store.assign(host_id, "active", 1)
    hello_timestamp = int(host_registry.clock()) - 5
    start = hello_timestamp + 0.75
    with admin.websocket_connect("/api/agent/connect", headers=HOST) as ws:
        ws.send_json(_hello(admin, key, host_id, ts=hello_timestamp))
        assert ws.receive_json()["type"] == "connected"
        clock["now"] += 3
        ready = {
            "type": "recorder_ready",
            "recording_id": row.recording_id,
            "revision": row.revision,
            "started_at": start,
        }
        ws.send_json(ready)
        ws.send_json({**ready, "started_at": start + 1})
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}

    (persisted,) = recording_store.reconcile(host_id, host_registry.clock())
    assert persisted.ready_at == host_registry.clock()
    assert persisted.host_started_at == start
    assert persisted.clock_offset == 5.0
    assert [
        event.removeprefix("session_id=- ")
        for event in caplog.messages
        if "event=recorder_ready" in event
    ] == [
        f"event=recorder_ready host_id={host_id} recording_id={row.recording_id} revision=1",
        f"event=recorder_ready_ignored host_id={host_id} reason=not_matched",
    ]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("recording_id", None),
        ("recording_id", "untrusted-log-canary" * 4),
        ("revision", None),
        ("revision", True),
        ("revision", 1.0),
        ("revision", 0),
        ("started_at", None),
        ("started_at", True),
        ("started_at", "untrusted-log-canary"),
        ("started_at", float("nan")),
        ("started_at", float("inf")),
        ("started_at", float("-inf")),
        ("started_at", 10**400),
    ],
)
def test_recorder_ready_ignores_invalid_fields(admin, recording_store, caplog, field, value):
    caplog.set_level("INFO", logger=agent_router.__name__)
    key, host_id = _enrolled(admin)
    row = recording_store.assign(host_id, "active", 1)
    message = {
        "type": "recorder_ready",
        "recording_id": row.recording_id,
        "revision": 1,
        "started_at": 100,
        field: value,
    }
    with admin.websocket_connect("/api/agent/connect", headers=HOST) as ws:
        ws.send_json(_hello(admin, key, host_id))
        ws.receive_json()
        ws.send_text(json.dumps(message))
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}

    assert recording_store.reconcile(host_id, host_registry.clock()) == [row]
    ignored = [
        event.removeprefix("session_id=- ")
        for event in caplog.messages
        if "event=recorder_ready" in event
    ]
    assert ignored == [f"event=recorder_ready_ignored host_id={host_id} reason=invalid_{field}"]


@pytest.mark.parametrize("fields", [{}, {"revision": 1 << 63}, {"recording_id": "\ud800"}])
def test_recorder_ready_ignores_unmatched_assignments(admin, recording_store, caplog, fields):
    caplog.set_level("INFO", logger=agent_router.__name__)
    key, host_id = _enrolled(admin)
    _, other_host = _enrolled(admin)
    owner = host_id if fields else other_host
    row = recording_store.assign(owner, "active", 1)
    with admin.websocket_connect("/api/agent/connect", headers=HOST) as ws:
        ws.send_json(_hello(admin, key, host_id))
        ws.receive_json()
        message = {
            "type": "recorder_ready",
            "host_id": owner,
            "recording_id": row.recording_id,
            "revision": 1,
            "started_at": 100,
            **fields,
        }
        ws.send_text(json.dumps(message))
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}

    assert recording_store.reconcile(owner, host_registry.clock()) == [row]
    ignored = [
        event.removeprefix("session_id=- ")
        for event in caplog.messages
        if "event=recorder_ready" in event
    ]
    assert ignored == [f"event=recorder_ready_ignored host_id={host_id} reason=not_matched"]


def test_recording_sync_snapshot_caps_rows_at_64_oldest(admin, clock, recording_store):
    key, host_id = _enrolled(admin)
    recording_ids = []
    for index in range(65):
        row = recording_store.assign(host_id, f"session-{index}", index)
        recording_ids.append(row.recording_id)
        clock["now"] += 1

    with admin.websocket_connect("/api/agent/connect", headers=HOST) as ws:
        ws.send_json(_hello(admin, key, host_id))
        frame = ws.receive_text()
        assert len(frame.encode("utf-8")) <= CONTRACT.max_frame
        snapshot = json.loads(frame)["recordings"]
        assert [row["recording_id"] for row in snapshot] == recording_ids[:64]


@pytest_asyncio.fixture
async def wire_server(monkeypatch):
    ready, lost = asyncio.Event(), asyncio.Event()
    clock = {"now": 100.0}
    outcomes = []
    tunnels = HostTunnels(
        endpoints=HostEndpointRegistry(),
        clock=lambda: clock["now"],
        interrupt=outcomes.append,
        set_status=lambda *args: None,
        note_loss=lambda session: lost.set(),
        recover_loss=lambda session: None,
    )
    monkeypatch.setattr(agent_router, "host_tunnels", tunnels)

    class ReadyServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            ready.set()

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    from apps.admin_console import server as console_server

    with (
        patch.object(console_server, "configure_logging"),
        patch.object(console_server, "write_server_info"),
        patch.object(console_server, "clear_server_info"),
        patch.object(console_server.ArtemisUvicornServer, "run", autospec=True) as run,
    ):
        console_server.run_ui_server("127.0.0.1", port)
    config = run.call_args.args[0].config
    config.lifespan = "off"
    config.log_level = "error"
    config.timeout_graceful_shutdown = 1
    server = ReadyServer(config)
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        ready_wait = asyncio.ensure_future(ready.wait())
        await asyncio.wait(
            {ready_wait, task}, timeout=STALL_BOUND, return_when=asyncio.FIRST_COMPLETED
        )
        ready_wait.cancel()
        if not ready.is_set():
            if task.done():
                await task  # surface the server's own startup error
            raise AssertionError("wire server never became ready")
        yield f"localhost:{port}", tunnels, clock, outcomes, lost
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, STALL_BOUND)
        finally:
            await tunnels.close()
            listener.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("close", ["websocket", "tcp_abort"])
async def test_real_host_socket_close_enters_grace_and_expires_once(admin, wire_server, close):
    audience, tunnels, clock, outcomes, lost = wire_server
    admin.headers["Host"] = audience
    key, host_id = _enrolled(admin)
    async with websocket_connect(f"ws://{audience}/api/agent/connect") as ws:
        await ws.send(json.dumps(_hello(admin, key, host_id, audience=audience)))
        connected = json.loads(await ws.recv())
        assert connected["type"] == "connected", connected
        tunnels.bind_run(host_id, "run")
        tunnel = tunnels.tunnels[host_id]
        if close == "websocket":
            await ws.close()
        else:
            ws.transport.abort()
    await asyncio.wait_for(lost.wait(), STALL_BOUND)
    assert tunnels.reconnecting(host_id) == 130
    assert outcomes == []
    clock["now"] = 130
    tunnels.expire()
    tunnels.expire()
    assert outcomes == ["run"]
    assert tunnel.mux.closed
    assert not tunnel.listener.is_serving()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        bytes(CONTRACT.max_frame + 1),
        "€" * (CONTRACT.max_frame // 3 + 1),
        ["x" * 32768, "x" * 32769],
    ],
    ids=["binary", "utf8", "fragmented"],
)
async def test_agent_rejects_oversize_host_message_with_bridge_transport_cap(
    admin, wire_server, monkeypatch, payload
):
    from unittest.mock import Mock

    audience, tunnels, _, _, lost = wire_server
    admin.headers["Host"] = audience
    decode = Mock(wraps=agent_router._json_message)
    frame_decode = Mock(wraps=agent_router.Frame.decode)
    monkeypatch.setattr(agent_router, "_json_message", decode)
    monkeypatch.setattr(agent_router.Frame, "decode", frame_decode)
    key, host_id = _enrolled(admin)
    async with websocket_connect(f"ws://{audience}/api/agent/connect") as ws:
        await ws.send(json.dumps(_hello(admin, key, host_id, audience=audience)))
        connected = json.loads(await ws.recv())
        assert connected["type"] == "connected", connected
        tunnels.bind_run(host_id, "run")
        await ws.send(payload)
        assert json.loads(await asyncio.wait_for(ws.recv(), STALL_BOUND)) == {
            "type": "error",
            "code": "bad_frame",
        }
        with pytest.raises(ConnectionClosedError) as closed:
            await asyncio.wait_for(ws.recv(), STALL_BOUND)
        assert closed.value.rcvd is not None and closed.value.rcvd.code == 4400
    await asyncio.wait_for(lost.wait(), STALL_BOUND)
    assert decode.call_count == (1 if isinstance(payload, bytes) else 2)
    assert frame_decode.call_count == (1 if isinstance(payload, bytes) else 0)


@pytest.mark.asyncio
async def test_host_flag_preserves_maximum_device_bridge_packet(admin, wire_server, monkeypatch):
    from apps.admin_console.routers import device_bridge
    from apps.admin_console.services import bridge_session_service as bridge_module
    from apps.admin_console.services.bridge_session_service import (
        MAX_ADB_PACKET_BYTES,
        BridgeSessionService,
    )

    audience, _, _, _, _ = wire_server
    bridge = BridgeSessionService()
    monkeypatch.setattr(device_bridge, "bridge_session_service", bridge)

    async def fake_adb(*arguments):
        return f"connected to {arguments[1]}" if arguments[0] == "connect" else "disconnected"

    monkeypatch.setattr(bridge_module, "_run_adb_command", fake_adb)
    command = int.from_bytes(b"WRTE", "little")
    payload = b"x" * (1024 * 1024)
    packet = struct.pack("<6I", command, 1, 1, len(payload), 0, command ^ 0xFFFFFFFF) + payload
    assert len(packet) == MAX_ADB_PACKET_BYTES
    async with websocket_connect(
        f"ws://{audience}/api/device-bridge/session",
        max_size=MAX_ADB_PACKET_BYTES,
        compression=None,
    ) as ws:
        leased = json.loads(await asyncio.wait_for(ws.recv(), STALL_BOUND))
        assert leased["type"] == "session_leased"
        assert (
            json.loads(await asyncio.wait_for(ws.recv(), STALL_BOUND))["type"] == "device_attached"
        )
        peer_reader, peer_writer = await asyncio.open_connection(
            leased["listener"]["host"], leased["listener"]["port"]
        )
        try:
            await ws.send(packet)
            assert (
                await asyncio.wait_for(peer_reader.readexactly(len(packet)), STALL_BOUND) == packet
            )
            peer_writer.write(packet)
            await peer_writer.drain()
            assert await asyncio.wait_for(ws.recv(), STALL_BOUND) == packet
            await ws.send("close")
            await asyncio.wait_for(ws.wait_closed(), STALL_BOUND)
        finally:
            await bridge.revoke(leased["session_id"])
            peer_writer.close()
            await peer_writer.wait_closed()


@pytest.mark.asyncio
async def test_uvicorn_bounds_messages_at_the_bridge_limit(admin, wire_server):
    from apps.admin_console.services.bridge_session_service import MAX_ADB_PACKET_BYTES

    audience, tunnels, _, _, lost = wire_server
    admin.headers["Host"] = audience
    key, host_id = _enrolled(admin)
    async with websocket_connect(f"ws://{audience}/api/agent/connect", compression=None) as ws:
        await ws.send(json.dumps(_hello(admin, key, host_id, audience=audience)))
        assert json.loads(await ws.recv())["type"] == "connected"
        tunnels.bind_run(host_id, "run")
        await ws.send(bytes(MAX_ADB_PACKET_BYTES + 1))
        with pytest.raises(ConnectionClosedError) as closed:
            await asyncio.wait_for(ws.recv(), STALL_BOUND)
        assert closed.value.rcvd is not None and closed.value.rcvd.code == 1009
    await asyncio.wait_for(lost.wait(), STALL_BOUND)


# -- flag ---------------------------------------------------------------


def test_flag_off_hides_machine_routes_and_reports_disabled(admin, monkeypatch):
    monkeypatch.setenv("ARTEMIS_HOST_AGENT", "")
    body = admin.get("/api/hosts").json()
    assert body["enabled"] is False and body["hosts"] == []
    assert admin.post("/api/agent/challenge", json={"host_id": "x"}).status_code == 404
    assert admin.post("/api/hosts/enrollment-codes").status_code == 404
    with pytest.raises(WebSocketDisconnect):
        with admin.websocket_connect("/api/agent/connect", headers=HOST) as ws:
            ws.receive_json()


# -- human routes ---------------------------------------------------------


def test_only_admins_create_codes_revoke_and_rename(admin, stranger):
    assert stranger.post("/api/hosts/enrollment-codes").status_code in (401, 403)
    _key, host_id = _enrolled(admin)
    assert stranger.post(f"/api/hosts/{host_id}/revoke").status_code in (401, 403)
    assert stranger.post(f"/api/hosts/{host_id}/rename", json={"name": "x"}).status_code in (
        401,
        403,
    )
    assert admin.post(f"/api/hosts/{host_id}/rename", json={"name": "QA Linux"}).status_code == 200
    listed = stranger.get("/api/hosts").json()  # any user reads
    assert [h["name"] for h in listed["hosts"]] == ["QA Linux"]


def test_code_is_128_bit_hashed_at_rest_and_ttl_15_minutes(admin, tmp_path):
    created = _new_code(admin)
    assert len(base64.urlsafe_b64decode(created["code"] + "==")) == 16
    assert created["expires_at"] - 1_800_000_000 == 15 * 60
    raw = (
        sqlite3.connect(tmp_path / "hosts.db")
        .execute("SELECT * FROM host_enrollment_codes")
        .fetchall()
    )
    assert raw and created["code"] not in repr(raw)


# -- enrollment: bind, replay, rebind, rate limit ---------------------------


def test_enroll_binds_code_to_first_key_and_registers_computer(admin):
    key, host_id = _enrolled(admin, name="Lab Mac")
    host = admin.get("/api/hosts").json()["hosts"][0]
    assert host["id"] == host_id and host["name"] == "Lab Mac" and host["os"] == "macOS 15"
    assert (host["status"], host["reason"]) == ("offline", "never_connected")
    assert host["agent_version"] == "0.1.0" and host["protocol_version"] == 1
    assert "public_key" not in host


def test_same_key_retry_is_idempotent_within_ttl(admin, clock):
    key = Ed25519PrivateKey.generate()
    code = _new_code(admin)["code"]
    first = _enroll(admin, code, key)
    clock["now"] += 60
    second = _enroll(admin, code, key)
    assert first.status_code == second.status_code == 200
    assert first.json()["host_id"] == second.json()["host_id"]
    assert len(admin.get("/api/hosts").json()["hosts"]) == 1


def test_replayed_code_with_a_different_key_gets_used(admin):
    code = _new_code(admin)["code"]
    assert _enroll(admin, code, Ed25519PrivateKey.generate()).status_code == 200
    rebind = _enroll(admin, code, Ed25519PrivateKey.generate(), name="Intruder")
    assert rebind.status_code == 409 and rebind.json()["code"] == "code_used"
    assert [h["name"] for h in admin.get("/api/hosts").json()["hosts"]] == ["Lab Mac"]


def test_expired_and_unknown_codes_are_refused(admin, clock):
    code = _new_code(admin)["code"]
    clock["now"] += 15 * 60 + 1
    assert _enroll(admin, code, Ed25519PrivateKey.generate()).json()["code"] == "code_expired"
    unknown = _enroll(admin, "not-a-real-code", Ed25519PrivateKey.generate())
    assert unknown.status_code == 404 and unknown.json()["code"] == "code_invalid"


def test_enroll_requires_proof_of_possession_of_the_key(admin):
    code = _new_code(admin)["code"]
    victim = Ed25519PrivateKey.generate()
    attacker = Ed25519PrivateKey.generate()
    public = _pub(victim)
    response = admin.post(
        "/api/agent/enroll",
        json={
            "code": code,
            "public_key": public,
            "signature": _b64(attacker.sign(hr.enroll_message(code, public))),
            "name": "x",
            "os": "linux",
            "agent_version": "0.1.0",
            "protocol_version": 1,
        },
    )
    assert response.status_code == 401 and response.json()["code"] == "signature_invalid"
    # The failed proof must not burn or bind the code.
    assert _enroll(admin, code, Ed25519PrivateKey.generate()).status_code == 200


def test_enrollment_is_rate_limited_per_ip_and_per_code(admin):
    key = Ed25519PrivateKey.generate()
    statuses = [_enroll(admin, f"guess-{i}", key, ip="198.51.100.9").status_code for i in range(21)]
    assert statuses[:20] == [404] * 20 and statuses[20] == 429

    code = _new_code(admin)["code"]
    first = _enroll(admin, code, key, ip="198.51.100.20")
    assert first.status_code == 200
    seen = [
        _enroll(admin, code, Ed25519PrivateKey.generate(), ip=f"198.51.100.{30 + i}").status_code
        for i in range(12)
    ]
    assert seen[-1] == 429, seen


def test_cf_connecting_ip_is_only_trusted_from_the_local_cloudflared_peer(stranger):
    key = Ed25519PrivateKey.generate()
    # A remote peer cannot dodge the per-IP limit by rotating a spoofed header.
    codes = [_enroll(stranger, f"g{i}", key, ip=f"198.51.100.{i}").status_code for i in range(21)]
    assert codes[-1] == 429


# -- handshake: nonce, audience, downgrade, skew -----------------------------


def test_handshake_issues_a_24h_token_and_marks_the_computer_online(admin):
    key, host_id = _enrolled(admin)
    context, ws, reply = _handshake(admin, key, host_id)
    try:
        assert reply["type"] == "connected" and reply["generation"] == 1
        assert reply["expires_at"] - 1_800_000_000 == 24 * 3600
        host = admin.get("/api/hosts").json()["hosts"][0]
        assert host["status"] == "online" and host["generation"] == 1
    finally:
        context.__exit__(None, None, None)
    assert admin.get("/api/hosts").json()["hosts"][0]["status"] == "offline"


def test_challenge_nonce_is_single_use_and_expires_after_60_seconds(admin, clock):
    key, host_id = _enrolled(admin)
    context = admin.websocket_connect("/api/agent/connect", headers=HOST)
    ws = context.__enter__()
    hello = _hello(admin, key, host_id)
    ws.send_json(hello)
    assert ws.receive_json()["type"] == "connected"
    context.__exit__(None, None, None)

    context = admin.websocket_connect("/api/agent/connect", headers=HOST)
    ws = context.__enter__()
    ws.send_json(hello)  # replayed nonce and signature
    assert ws.receive_json()["code"] == "nonce_invalid"
    context.__exit__(None, None, None)

    stale = _hello(admin, key, host_id)
    clock["now"] += 61
    context = admin.websocket_connect("/api/agent/connect", headers=HOST)
    ws = context.__enter__()
    ws.send_json(stale)
    assert ws.receive_json()["code"] == "nonce_invalid"
    context.__exit__(None, None, None)


def test_signature_binds_audience_protocol_host_and_timestamp(admin):
    key, host_id = _enrolled(admin)
    other_key, _other_id = _enrolled(admin, name="Other")
    context, ws, reply = _handshake(admin, key, host_id, audience="attacker.example")
    assert reply["code"] == "signature_invalid"
    context.__exit__(None, None, None)

    # Another computer's key cannot sign in as this host.
    context, ws, reply = _handshake(admin, other_key, host_id)
    assert reply["code"] == "signature_invalid"
    context.__exit__(None, None, None)

    # Tampering with the protocol after signing breaks the signature.
    hello = _hello(admin, key, host_id)
    hello["protocol_version"] = hr.PROTOCOL_VERSION + 5
    context = admin.websocket_connect("/api/agent/connect", headers=HOST)
    ws = context.__enter__()
    ws.send_json(hello)
    assert ws.receive_json()["code"] == "signature_invalid"
    context.__exit__(None, None, None)


def test_clock_skew_over_60_seconds_is_rejected(admin):
    key, host_id = _enrolled(admin)
    context, _ws, reply = _handshake(admin, key, host_id, ts=int(host_registry.clock()) - 61)
    context.__exit__(None, None, None)
    assert reply["code"] == "clock_skew"


def test_protocol_below_min_supported_is_rejected_and_marks_update_required(admin, monkeypatch):
    key, host_id = _enrolled(admin)
    monkeypatch.setattr(hr, "MIN_SUPPORTED", 2)
    context, _ws, reply = _handshake(admin, key, host_id, protocol=1)
    context.__exit__(None, None, None)
    assert reply["code"] == "update_required" and reply["min_supported"] == 2
    host = admin.get("/api/hosts").json()["hosts"][0]
    assert (host["status"], host["reason"]) == ("update_required", "update_required")


def test_second_connection_for_a_host_replaces_the_first(admin):
    key, host_id = _enrolled(admin)
    first_context, first_ws, first = _handshake(admin, key, host_id)
    second_context, _second_ws, second = _handshake(admin, key, host_id)
    try:
        assert (first["generation"], second["generation"]) == (1, 2)
        with pytest.raises(WebSocketDisconnect) as closed:
            first_ws.receive_json()
        assert closed.value.code == 4409
        assert (
            admin.post(
                "/api/agent/renew", headers={"Authorization": f"Bearer {first['token']}"}
            ).status_code
            == 401
        )  # token was bound to generation 1
        assert (
            admin.post(
                "/api/agent/renew", headers={"Authorization": f"Bearer {second['token']}"}
            ).status_code
            == 200
        )
    finally:
        second_context.__exit__(None, None, None)
        first_context.__exit__(None, None, None)


def test_devices_report_counts_shared_and_unshared_phones(admin):
    key, host_id = _enrolled(admin)
    context, ws, _reply = _handshake(admin, key, host_id)
    try:
        ws.send_json(
            {
                "type": "devices",
                "devices": [
                    {"serial": "sd-00000000000000a1", "model": "Pixel 8", "shared": True},
                    {"serial": "sd-00000000000000a2", "model": "AVD", "shared": False},
                ],
            }
        )
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"
        body = admin.get("/api/hosts").json()
        host = body["hosts"][0]
        assert (host["phones_shared"], host["phones_not_shared"]) == (1, 1)
        assert host["unshared_serials"] == ["sd-00000000000000a2"]
        assert host["share_command"] == "smartqa-host share <serial>"
        shared = [d for d in body["devices"] if d["source"] == "computer"]
        assert shared == [
            {
                "serial": "sd-00000000000000a1",
                "model": "Pixel 8",
                "source": "computer",
                "computer_id": host_id,
                "computer_name": "Lab Mac",
                "computer_status": "online",
                "reason": None,
                "since": shared[0]["since"],
                "attention": None,
                "also_visible_on": [],
                "device_id": shared[0]["device_id"],
                "lease": None,
                "connections": [],
            }
        ]
        assert shared[0]["device_id"].startswith("dev_")  # the id the lease API takes (CHE-2100)
    finally:
        context.__exit__(None, None, None)


def test_a_phone_lists_its_usb_and_wifi_connections_and_nothing_else(admin):
    """CHE-2377: the Phones page groups a phone's endpoints from what the agent reports."""
    key, host_id = _enrolled(admin)
    context, ws, _reply = _handshake(admin, key, host_id)
    try:
        ws.send_json(
            {
                "type": "devices",
                "devices": [
                    {
                        "serial": "sd-00000000000000a1",
                        "shared": True,
                        "connections": ["wifi", "usb", "usb", "192.168.1.5:5555", 7],
                    },
                    {"serial": "sd-00000000000000a2", "shared": True},
                ],
            }
        )
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"
        phones = {d["serial"]: d for d in admin.get("/api/hosts").json()["devices"]}
        assert phones["sd-00000000000000a1"]["connections"] == ["usb", "wifi"]
        assert phones["sd-00000000000000a2"]["connections"] == []
    finally:
        context.__exit__(None, None, None)


# -- renewal and revoke --------------------------------------------------------


def test_token_renews_in_band_and_over_http(admin, clock):
    key, host_id = _enrolled(admin)
    context, ws, reply = _handshake(admin, key, host_id)
    try:
        clock["now"] += 3600
        ws.send_json({"type": "renew"})
        renewed = ws.receive_json()
        assert renewed["type"] == "renewed" and renewed["expires_at"] > reply["expires_at"]
        http = admin.post("/api/agent/renew", headers={"Authorization": f"Bearer {reply['token']}"})
        assert http.status_code == 200
    finally:
        context.__exit__(None, None, None)


def test_expired_or_garbage_tokens_cannot_renew(admin, clock):
    key, host_id = _enrolled(admin)
    context, _ws, reply = _handshake(admin, key, host_id)
    try:
        assert admin.post("/api/agent/renew").status_code == 401
        bad = {"Authorization": "Bearer nope"}
        assert admin.post("/api/agent/renew", headers=bad).status_code == 401
        clock["now"] += 24 * 3600 + 1
        good = {"Authorization": f"Bearer {reply['token']}"}
        assert admin.post("/api/agent/renew", headers=good).status_code == 401
    finally:
        context.__exit__(None, None, None)


def test_revoke_closes_the_live_socket_and_refuses_renewal_reconnect_and_upload(admin):
    key, host_id = _enrolled(admin)
    context, ws, reply = _handshake(admin, key, host_id)
    token = {"Authorization": f"Bearer {reply['token']}"}
    try:
        revoked = admin.post(f"/api/hosts/{host_id}/revoke")
        assert revoked.status_code == 200
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == 4410
    finally:
        context.__exit__(None, None, None)

    host = admin.get("/api/hosts").json()["hosts"][0]
    assert (host["status"], host["reason"]) == ("revoked", "revoked")
    assert admin.post("/api/agent/renew", headers=token).status_code == 401

    again, _ws, refusal = _handshake(admin, key, host_id)
    again.__exit__(None, None, None)
    assert refusal["code"] == "host_revoked"

    # The guard that upload finalization will sit behind refuses a revoked host.
    app = _guarded_app()

    @app.post("/finalize")
    async def finalize(host=Depends(agent_auth.require_agent_token("uploads"))):
        return {"host": host["id"]}

    assert TestClient(app).post("/finalize", headers=token).status_code == 401


def test_upload_scoped_guard_accepts_a_live_token(admin):
    key, host_id = _enrolled(admin)
    context, _ws, reply = _handshake(admin, key, host_id)
    try:
        app = _guarded_app()

        @app.post("/finalize")
        async def finalize(host=Depends(agent_auth.require_agent_token("uploads"))):
            return {"host": host["id"]}

        ok = TestClient(app).post(
            "/finalize", headers={"Authorization": f"Bearer {reply['token']}"}
        )
        assert ok.status_code == 200 and ok.json() == {"host": host_id}
    finally:
        context.__exit__(None, None, None)


def test_revoke_reports_how_many_runs_it_will_interrupt(admin):
    _key, host_id = _enrolled(admin)
    host = admin.get("/api/hosts").json()["hosts"][0]
    assert host["active_run_count"] == 0
    assert admin.post(f"/api/hosts/{host_id}/revoke").json()["interrupted_runs"] == 0


def test_registry_rows_start_offline_after_a_server_restart(admin):
    key, host_id = _enrolled(admin)
    context, _ws, _reply = _handshake(admin, key, host_id)
    host_registry.reset_for_boot()
    context.__exit__(None, None, None)
    host = admin.get("/api/hosts").json()["hosts"][0]
    assert (host["status"], host["reason"]) == ("offline", "server_restarted")


# -- installer / artifact gate ---------------------------------------------------


def test_installer_and_artifacts_need_a_valid_enrollment_code(admin):
    assert admin.get("/api/agent/install.sh").status_code == 401
    assert admin.get("/api/agent/dist/smartqa-host").status_code == 401
    code = _new_code(admin)["code"]
    ok = admin.get("/api/agent/install.sh", headers={"X-Artemis-Enrollment-Code": code})
    assert ok.status_code == 404 and ok.json()["code"] == "agent_artifact_unavailable"
    bad = admin.get("/api/agent/install.sh", headers={"X-Artemis-Enrollment-Code": "nope"})
    assert bad.status_code == 401


# -- polling the dialog ----------------------------------------------------------


def test_code_status_waits_for_an_authenticated_handshake_before_connected(admin, clock):
    created = _new_code(admin)
    path = f"/api/hosts/enrollment-codes/{created['code_id']}"
    assert admin.get(path).json()["status"] == "waiting"

    key = Ed25519PrivateKey.generate()
    host_id = _enroll(admin, created["code"], key, name="Desk PC").json()["host_id"]
    body = admin.get(path).json()  # enrolled, but nothing has authenticated yet
    assert (body["status"], body["computer_name"]) == ("enrolled", "Desk PC")

    context, _ws, reply = _handshake(admin, key, host_id)
    context.__exit__(None, None, None)
    assert reply["type"] == "connected"
    body = admin.get(path).json()
    assert (body["status"], body["computer_name"]) == ("connected", "Desk PC")

    other = _new_code(admin)
    clock["now"] += 15 * 60 + 1
    assert (
        admin.get(f"/api/hosts/enrollment-codes/{other['code_id']}").json()["status"] == "expired"
    )


def test_expired_session_stops_pong_and_device_publishing(admin, clock):
    key, host_id = _enrolled(admin)
    context, ws, reply = _handshake(admin, key, host_id)
    try:
        clock["now"] += 24 * 3600 + 1
        assert (
            admin.post(
                "/api/agent/renew", headers={"Authorization": f"Bearer {reply['token']}"}
            ).status_code
            == 401
        )
        ws.send_json(
            {"type": "devices", "devices": [{"serial": "sd-00000000000000e1", "shared": True}]}
        )
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "error", "code": "auth_expired"}
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == 4401
    finally:
        context.__exit__(None, None, None)
    body = admin.get("/api/hosts").json()
    assert body["devices"] == []
    assert (body["hosts"][0]["status"], body["hosts"][0]["reason"]) == ("offline", "auth_expired")


def test_idle_socket_is_closed_when_its_token_expires(admin, clock, monkeypatch):
    monkeypatch.setattr(agent_router, "DEAD_AFTER_SECONDS", 1)
    key, host_id = _enrolled(admin)
    context, ws, _reply = _handshake(admin, key, host_id)
    try:
        clock["now"] += 24 * 3600 + 1  # the socket sends nothing at all
        assert ws.receive_json() == {"type": "error", "code": "auth_expired"}
    finally:
        context.__exit__(None, None, None)
    assert admin.get("/api/hosts").json()["hosts"][0]["reason"] == "auth_expired"


def test_http_renewal_moves_the_socket_deadline_without_spinning(admin, clock, monkeypatch):
    calls = {"n": 0}
    real = host_registry.validate_token

    def counting(token, scope):
        calls["n"] += 1
        return real(token, scope)

    monkeypatch.setattr(host_registry, "validate_token", counting)
    key, host_id = _enrolled(admin)
    context, ws, reply = _handshake(admin, key, host_id)
    try:
        clock["now"] += 3600
        auth = {"Authorization": f"Bearer {reply['token']}"}
        assert admin.post("/api/agent/renew", headers=auth).status_code == 200
        clock["now"] = reply["expires_at"] + 1  # past the original deadline, inside the renewed one
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"
        before = calls["n"]
        time.sleep(0.4)  # a stale deadline makes the handler re-validate in a tight loop
        assert calls["n"] - before < 10, calls["n"] - before
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"
        # Still ends at the renewed deadline.
        clock["now"] += 3600 + 1
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "error", "code": "auth_expired"}
    finally:
        clock["now"] += 10 * 3600  # releases a spinning handler so the test can exit
        context.__exit__(None, None, None)


def test_reenrolling_an_offline_computer_is_enrolled_until_a_new_handshake(admin):
    key, host_id = _enrolled(admin)
    context, _ws, first = _handshake(admin, key, host_id)
    context.__exit__(None, None, None)
    assert first["type"] == "connected"
    assert admin.get("/api/hosts").json()["hosts"][0]["status"] == "offline"

    second = _new_code(admin)
    assert _enroll(admin, second["code"], key).status_code == 200
    path = f"/api/hosts/enrollment-codes/{second['code_id']}"
    assert admin.get(path).json()["status"] == "enrolled"  # historical generation 1 must not count

    context, _ws, again = _handshake(admin, key, host_id)
    context.__exit__(None, None, None)
    assert again["generation"] == 2
    assert admin.get(path).json()["status"] == "connected"


def test_superseded_socket_cannot_publish_devices(admin):
    key, host_id = _enrolled(admin)
    first_context, first_ws, _first = _handshake(admin, key, host_id)
    second_context, second_ws, _second = _handshake(admin, key, host_id)
    try:
        with pytest.raises(WebSocketDisconnect) as closed:
            first_ws.receive_json()
        assert closed.value.code == 4409
        # A frame already in flight on the old socket arrives after the 4409 close.
        first_ws.send_json(
            {"type": "devices", "devices": [{"serial": "sd-00000000000000b1", "shared": True}]}
        )
        time.sleep(0.3)
        second_ws.send_json(
            {"type": "devices", "devices": [{"serial": "sd-00000000000000c1", "shared": True}]}
        )
        second_ws.send_json({"type": "ping"})
        assert second_ws.receive_json()["type"] == "pong"
        serials = [d["serial"] for d in admin.get("/api/hosts").json()["devices"]]
        assert serials == ["sd-00000000000000c1"]
    finally:
        second_context.__exit__(None, None, None)
        first_context.__exit__(None, None, None)


def test_registry_refuses_device_writes_from_a_stale_generation_or_revoked_host(admin):
    key, host_id = _enrolled(admin)
    first_context, _ws1, first = _handshake(admin, key, host_id)
    second_context, _ws2, second = _handshake(admin, key, host_id)
    try:
        devices = [{"serial": "sd-00000000000000d1", "shared": True}]
        assert host_registry.set_devices(host_id, first["generation"], devices) is False
        assert host_registry.set_devices(host_id, second["generation"], devices) is True
        admin.post(f"/api/hosts/{host_id}/revoke")
        assert host_registry.set_devices(host_id, second["generation"], devices) is False
    finally:
        second_context.__exit__(None, None, None)
        first_context.__exit__(None, None, None)


def test_tunnel_listener_is_generation_bound_and_closed_on_disconnect(admin):
    from artemis.runtime.host_endpoints import HostOffline, host_endpoints

    key, host_id = _enrolled(admin)
    context, ws, connected = _handshake(admin, key, host_id)
    endpoint = host_endpoints.resolve(host_id)
    assert endpoint.generation == connected["generation"]
    assert endpoint.host == "127.0.0.1"
    ws.send_json({"type": "ping"})
    assert ws.receive_json()["type"] == "pong"
    context.__exit__(None, None, None)
    with pytest.raises(HostOffline):
        host_endpoints.resolve(host_id)


def test_tunnel_rejects_malformed_binary_frame(admin):
    key, host_id = _enrolled(admin)
    context, ws, _ = _handshake(admin, key, host_id)
    try:
        ws.send_bytes(b"not a frame")
        assert ws.receive_json() == {"type": "error", "code": "bad_frame"}
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == 4400
    finally:
        context.__exit__(None, None, None)


def test_tunnel_blackhole_without_fin_closes_at_silence_deadline(admin, monkeypatch):
    monkeypatch.setattr(agent_router, "DEAD_AFTER_SECONDS", 0.15)
    key, host_id = _enrolled(admin)
    context, ws, _reply = _handshake(admin, key, host_id)
    try:
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == 4408
        assert admin.get("/api/hosts").json()["hosts"][0]["status"] == "offline"
    finally:
        context.__exit__(None, None, None)


def test_tunnel_json_rejects_unencodable_host_text():
    from artemis.runtime.host_protocol import ProtocolError

    with pytest.raises(ProtocolError):
        agent_router._json_message({"text": "\ud800"})


def test_superseded_socket_cannot_interrupt_runs_during_replacement(admin, monkeypatch):
    import asyncio
    from apps.admin_console.services.host_tunnel import host_tunnels

    interrupted = []
    monkeypatch.setattr(host_tunnels, "interrupt", lambda *args: interrupted.append(args))
    monkeypatch.setattr(host_tunnels, "note_loss", lambda session: None)
    monkeypatch.setattr(host_tunnels, "recover_loss", lambda session: None)
    original = agent_router.host_hub.replace

    async def delayed_replace(*args):
        await original(*args)
        if args[2] == 2:
            first_ws.send_json({"type": "ping"})
        await asyncio.sleep(0.1)

    monkeypatch.setattr(agent_router.host_hub, "replace", delayed_replace)
    key, host_id = _enrolled(admin)
    first, first_ws, _ = _handshake(admin, key, host_id)
    host_tunnels.bind_run(host_id, "bound-run")
    second, _second_ws, reply = _handshake(admin, key, host_id)
    try:
        assert reply["generation"] == 2
        assert interrupted == []
        assert "bound-run" in host_tunnels.runs[host_id]
    finally:
        host_tunnels.release_run(host_id, "bound-run")
        second.__exit__(None, None, None)
        first.__exit__(None, None, None)


def test_tunnel_device_ref_routes_to_named_host_without_local_probe(admin, monkeypatch):
    from apps.admin_console.routers import tasks
    from unittest.mock import AsyncMock

    key, host_id = _enrolled(admin)
    context, ws, _ = _handshake(admin, key, host_id)
    try:
        ws.send_json(
            {"type": "devices", "devices": [{"serial": "sd-00000000000000f1", "shared": True}]}
        )
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"
        probe = AsyncMock(side_effect=AssertionError("must not probe local ADB"))
        enqueue = AsyncMock(return_value={"status": "queued"})
        monkeypatch.setattr(tasks.readiness_engine, "run_device_submission_probe", probe)
        monkeypatch.setattr(tasks.task_queue_service, "enqueue_tasks", enqueue)
        result = admin.post(
            "/api/run",
            json={
                "goal": "fake",
                "device_ref": {"host_id": host_id, "serial": "sd-00000000000000f1"},
            },
        )
        assert result.status_code == 200, result.text
        assert enqueue.call_args.kwargs["host_id"] == host_id
        assert enqueue.call_args.kwargs["device_serial"] == "sd-00000000000000f1"
        assert probe.call_count == 0
    finally:
        context.__exit__(None, None, None)


@pytest.mark.parametrize("serial", ["hidden", "", "../phone", "phone\u0000"])
def test_tunnel_ref_refuses_unshared_or_invalid_device(admin, serial, monkeypatch):
    from apps.admin_console.routers import tasks
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        tasks.readiness_engine,
        "run_device_submission_probe",
        AsyncMock(side_effect=AssertionError("no local discovery")),
    )
    monkeypatch.setattr(
        tasks.task_queue_service,
        "enqueue_tasks",
        AsyncMock(side_effect=AssertionError("no enqueue")),
    )
    result = admin.post(
        "/api/run",
        json={"goal": "fake", "device_ref": {"host_id": "unknown-host", "serial": serial}},
    )
    assert result.status_code in {409, 422}


def test_connect_message_golden_vector():
    message = hr.connect_message("lab.example", 1, "h1", "n1", 1800000000)
    assert message == b"artemis-host-connect/v1\nlab.example\n1\nh1\nn1\n1800000000"
    assert hr.enroll_message("c", "k") == b"artemis-host-enroll/v1\nc\nk"


def _browser_phones(monkeypatch, serials, pool_devices):
    from types import SimpleNamespace

    from apps.admin_console.routers import hosts as hosts_router
    from artemis.runtime.device_pool import DeviceStatus

    monkeypatch.setattr(
        hosts_router.bridge_session_service,
        "live_sessions",
        lambda: [SimpleNamespace(serial=s, owner=None) for s in serials],
    )

    async def fake_list():
        return [DeviceStatus(**d) for d in pool_devices]

    monkeypatch.setattr(hosts_router.device_pool, "list_devices_async", fake_list)


def test_browser_phone_on_loopback_serial_lists_model_and_kind(admin, monkeypatch):
    _browser_phones(
        monkeypatch,
        ["127.0.0.1:36411", "127.0.0.1:40001"],
        [
            {
                "serial": "127.0.0.1:36411",
                "state": "device",
                "model": "21081111RG",
                "device_kind": "phone",
            }
        ],
    )
    devices = {d["serial"]: d for d in admin.get("/api/hosts").json()["devices"]}
    assert devices["127.0.0.1:36411"]["model"] == "21081111RG"
    assert devices["127.0.0.1:36411"]["device_kind"] == "phone"
    # Not (yet) visible to adb: unknown, never guessed from the address.
    assert devices["127.0.0.1:40001"]["model"] is None
    assert devices["127.0.0.1:40001"]["device_kind"] == "unknown"


def test_browser_phone_preserves_product_when_model_is_missing(admin, monkeypatch):
    serial = "127.0.0.1:35773"
    _browser_phones(
        monkeypatch, [serial], [{"serial": serial, "state": "device", "product": "raven"}]
    )
    phone = admin.get("/api/hosts").json()["devices"][0]
    assert phone["model"] is None
    assert phone["product"] == "raven"


def test_browser_phone_identity_uses_local_pool_without_changing_shared_endpoint(
    admin, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from apps.admin_console.routers import hosts as hosts_router
    from artemis.runtime.adb_endpoint import AdbEndpoint, current_adb_endpoint
    from artemis.runtime.device_pool import DeviceStatus

    serial = "127.0.0.1:35773"
    _browser_phones(monkeypatch, [serial], [])
    monkeypatch.setenv("ADB_SERVER_SOCKET", "tcp:remote-computer:5037")
    shared = current_adb_endpoint()
    local_pool = SimpleNamespace(
        list_devices_async=AsyncMock(
            return_value=[
                DeviceStatus(
                    serial=serial,
                    state="device",
                    model="Pixel 6 Pro",
                    product="raven",
                    device_kind="phone",
                )
            ]
        )
    )
    choose_pool = MagicMock(return_value=local_pool)
    monkeypatch.setattr(hosts_router.device_pool, "pool_for", choose_pool)
    phone = admin.get("/api/hosts").json()["devices"][0]
    assert phone["model"] == "Pixel 6 Pro"
    assert phone["product"] == "raven"
    choose_pool.assert_called_once_with(AdbEndpoint.local())
    assert current_adb_endpoint() == shared


SESSION = "a5395d15-9fbe-4b3f-bc7a-d15202c02885"
CHUNK_LIMIT = 8 * 1024 * 1024
_OMIT = object()


@pytest.fixture(autouse=True)
def upload_staging(tmp_path, monkeypatch):
    """Private staging and artifact roots per test, outside everything the server scans."""
    monkeypatch.setattr(agent_router, "_staging_root", lambda: tmp_path / "recording-uploads")
    monkeypatch.setattr(agent_router, "_artifact_root", lambda: tmp_path / "recording-artifacts")
    monkeypatch.setattr(
        agent_router, "_conversion_root", lambda: tmp_path / "recording-conversions"
    )
    monkeypatch.setattr(rc_module, "TRACES_PATH", tmp_path / "traces")
    agent_router._reset_upload_store()
    yield tmp_path / "recording-uploads"
    agent_router._reset_upload_store()


@pytest.fixture
def upload_artifacts(tmp_path):
    return tmp_path / "recording-artifacts"


def _agent_headers(admin, key=None):
    key, host_id = _enrolled(admin, key)
    with admin.websocket_connect("/api/agent/connect", headers=HOST) as ws:
        ws.send_json(_hello(admin, key, host_id))
        token = ws.receive_json()["token"]
    return host_id, {"Authorization": f"Bearer {token}"}


def _create_upload(admin, headers, recording_id, body: bytes, session_id=SESSION, **override):
    payload = {
        "session_id": session_id,
        "recording_id": recording_id,
        "segment": 1,
        "length": len(body),
        "sha256": sha256(body).hexdigest(),
    } | override
    payload = {key: value for key, value in payload.items() if value is not _OMIT}
    return admin.post("/api/agent/uploads", headers=headers, json=payload)


def _patch(admin, headers, upload_id, offset, chunk: bytes, digest=None):
    return admin.patch(
        f"/api/agent/uploads/{upload_id}",
        headers=headers
        | {
            "Upload-Offset": str(offset),
            "Upload-Checksum": f"sha256 {digest or sha256(chunk).hexdigest()}",
        },
        content=chunk,
    )


def _assigned_upload(admin, recording_store, body: bytes, **override):
    host_id, headers = _agent_headers(admin)
    recording_id = recording_store.assign(host_id, SESSION, 1).recording_id
    created = _create_upload(admin, headers, recording_id, body, **override)
    assert created.status_code == 200, created.text
    return host_id, headers, recording_id, created.json()["upload_id"]


def test_upload_create_patch_and_resume_offsets(admin, recording_store):
    first, second = b"a" * 5, b"b" * 7
    _, headers, _, upload_id = _assigned_upload(admin, recording_store, first + second)
    url = f"/api/agent/uploads/{upload_id}"
    assert admin.get(url, headers=headers).json() == {"offset": 0, "complete": False}
    assert _patch(admin, headers, upload_id, 0, first).json() == {"offset": 5, "complete": False}
    assert admin.get(url, headers=headers).json() == {"offset": 5, "complete": False}
    assert _patch(admin, headers, upload_id, 5, second).json() == {"offset": 12, "complete": True}
    assert admin.get(url, headers=headers).json() == {"offset": 12, "complete": True}


def test_upload_two_segments_of_one_recording_and_segment_conflict(
    admin, recording_store, upload_artifacts
):
    host_id, headers = _agent_headers(admin)
    recording_id = recording_store.assign(host_id, SESSION, 1).recording_id
    seg1, seg2 = b"first-segment", b"second-segment"

    first = _create_upload(admin, headers, recording_id, seg1, segment=1)
    second = _create_upload(admin, headers, recording_id, seg2, segment=2, last=True)
    assert first.status_code == 200 and second.status_code == 200
    first_id = first.json()["upload_id"]
    second_id = second.json()["upload_id"]
    assert first_id != second_id
    assert first.json() == {"upload_id": first_id, "offset": 0, "complete": False}
    assert second.json() == {"upload_id": second_id, "offset": 0, "complete": False}

    repeat = _create_upload(admin, headers, recording_id, seg1, segment=1)
    assert repeat.status_code == 200
    assert repeat.json() == {"upload_id": first_id, "offset": 0, "complete": False}

    conflict = _create_upload(admin, headers, recording_id, seg1, segment=1, sha256="f" * 64)
    assert conflict.status_code == 409 and conflict.json()["code"] == "upload_conflict"

    for bad_override in (
        {"segment": _OMIT},
        {"segment": 0},
        {"segment": 1000},
        {"segment": True},
        {"segment": "1"},
        {"last": 1},
        {"last": "true"},
        {"last": None},
    ):
        invalid = _create_upload(admin, headers, recording_id, seg1, **bad_override)
        assert invalid.status_code == 400, (bad_override, invalid.text)
        assert invalid.json()["code"] == "upload_invalid"

    assert _patch(admin, headers, first_id, 0, seg1).json() == {
        "offset": len(seg1),
        "complete": True,
    }
    assert _patch(admin, headers, second_id, 0, seg2).json() == {
        "offset": len(seg2),
        "complete": True,
    }
    assert (upload_artifacts / recording_id / "0001.mkv").read_bytes() == seg1
    assert (upload_artifacts / recording_id / "0002.mkv").read_bytes() == seg2
    assert json.loads((upload_artifacts / recording_id / "0001.json").read_text())["last"] is False
    assert json.loads((upload_artifacts / recording_id / "0002.json").read_text())["last"] is True


def test_upload_final_chunk_publishes_readonly_artifact_and_record(
    admin, recording_store, upload_staging, upload_artifacts
):
    first, second = b"mkv-head-", b"mkv-tail"
    payload = first + second
    host_id, headers, recording_id, upload_id = _assigned_upload(
        admin, recording_store, payload, segment=12, last=True
    )
    assert _patch(admin, headers, upload_id, 0, first).json() == {
        "offset": len(first),
        "complete": False,
    }
    final = _patch(admin, headers, upload_id, len(first), second)
    assert final.status_code == 200
    assert final.json() == {"offset": len(payload), "complete": True}

    artifact = upload_artifacts / recording_id / "0012.mkv"
    record = upload_artifacts / recording_id / "0012.json"
    assert artifact.read_bytes() == payload
    assert (artifact.stat().st_mode & 0o777) == 0o400
    record_data = json.loads(record.read_text())
    assert record_data == {
        "host_id": host_id,
        "session_id": SESSION,
        "recording_id": recording_id,
        "segment": 12,
        "last": True,
        "length": len(payload),
        "sha256": sha256(payload).hexdigest(),
        "published_at": record_data["published_at"],
    }
    assert isinstance(record_data["published_at"], float)
    assert not (upload_staging / f"{upload_id}.part").exists()
    assert admin.get(f"/api/agent/uploads/{upload_id}", headers=headers).json() == {
        "offset": len(payload),
        "complete": True,
    }


def test_upload_whole_file_checksum_mismatch_returns_422_and_resets(
    admin, recording_store, upload_staging, upload_artifacts
):
    first, second = b"part1", b"part2"
    payload = first + second
    _, headers, recording_id, upload_id = _assigned_upload(
        admin, recording_store, payload, sha256=sha256(b"other-bytes").hexdigest(), segment=2
    )
    assert _patch(admin, headers, upload_id, 0, first).status_code == 200
    mismatch = _patch(admin, headers, upload_id, len(first), second)
    assert mismatch.status_code == 422
    assert mismatch.json()["code"] == "file_checksum_mismatch"
    assert not list(upload_artifacts.iterdir())
    assert not list(upload_staging.iterdir())
    assert admin.get(f"/api/agent/uploads/{upload_id}", headers=headers).status_code == 404

    recreated = _create_upload(admin, headers, recording_id, payload, segment=2)
    assert recreated.status_code == 200
    assert recreated.json()["upload_id"] != upload_id
    assert recreated.json()["offset"] == 0
    assert recreated.json()["complete"] is False


def test_upload_lost_ack_idempotent_final_patch_and_create_after_sweep(
    admin, clock, recording_store, upload_staging, upload_artifacts, monkeypatch
):
    import os as _os

    monkeypatch.setattr(
        agent_router,
        "_upload_store",
        lambda: (
            agent_router._upload_store_instance
            or setattr(
                agent_router,
                "_upload_store_instance",
                agent_router.ru.RecordingUploadStore(
                    agent_router._staging_root(),
                    agent_router._artifact_root(),
                    clock=host_registry.clock,
                ),
            )
            or agent_router._upload_store_instance
        ),
    )
    first, second = b"alpha-", b"omega"
    payload = first + second
    _, headers, recording_id, upload_id = _assigned_upload(
        admin, recording_store, payload, segment=3, last=True
    )
    assert _patch(admin, headers, upload_id, 0, first).status_code == 200
    done = _patch(admin, headers, upload_id, len(first), second)
    assert done.status_code == 200
    assert done.json() == {"offset": len(payload), "complete": True}

    artifact = upload_artifacts / recording_id / "0003.mkv"
    _os.utime(artifact, (100.0, 100.0))
    before = artifact.stat()

    clock["now"] += 30
    retry = _patch(admin, headers, upload_id, len(first), second)
    assert retry.status_code == 200
    assert retry.json() == {"offset": len(payload), "complete": True}
    after = artifact.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)

    create_before_sweep = _create_upload(
        admin, headers, recording_id, payload, segment=3, last=True
    )
    assert create_before_sweep.status_code == 200
    assert create_before_sweep.json() == {
        "upload_id": upload_id,
        "offset": len(payload),
        "complete": True,
    }

    clock["now"] += 12 * 3600
    assert admin.post("/api/agent/renew", headers=headers).status_code == 200
    clock["now"] += 12 * 3600
    assert agent_router._upload_store().sweep_abandoned() == [upload_id]
    assert not list(upload_staging.iterdir())
    assert artifact.read_bytes() == payload

    create_after_sweep = _create_upload(admin, headers, recording_id, payload, segment=3, last=True)
    assert create_after_sweep.status_code == 200
    assert create_after_sweep.json()["offset"] == len(payload)
    assert create_after_sweep.json()["complete"] is True
    conflict = _create_upload(admin, headers, recording_id, payload, segment=3, sha256="0" * 64)
    assert conflict.status_code == 409 and conflict.json()["code"] == "upload_conflict"


def test_upload_completed_segment_frees_host_slot_and_disk_reservation(
    admin, recording_store, monkeypatch
):
    host_id, headers = _agent_headers(admin)
    recording_id = recording_store.assign(host_id, SESSION, 1).recording_id
    payload = b"z" * 100
    disk = SimpleNamespace(free=240)
    monkeypatch.setattr(run_storage, "disk_usage", lambda _path: disk)

    first = _create_upload(admin, headers, recording_id, payload, segment=1)
    second = _create_upload(admin, headers, recording_id, payload, segment=2)
    assert first.status_code == 200 and second.status_code == 200
    blocked = _create_upload(admin, headers, recording_id, payload, segment=3)
    assert blocked.status_code == 429 and blocked.json()["code"] == "too_many_uploads"

    assert _patch(admin, headers, first.json()["upload_id"], 0, payload).json() == {
        "offset": 100,
        "complete": True,
    }
    third = _create_upload(admin, headers, recording_id, payload, segment=3)
    assert third.status_code == 200
    assert third.json()["offset"] == 0 and third.json()["complete"] is False


def test_media_service_excludes_recording_artifacts_from_serving_and_index(
    admin, recording_store, tmp_path, monkeypatch
):
    from fastapi import HTTPException

    from apps.admin_console.routers import media as media_router
    from apps.admin_console.services import media_service as ms_module
    from apps.admin_console.services.media_service import MediaService

    monkeypatch.setenv("ARTEMIS_APP_DIR", str(tmp_path))
    monkeypatch.setattr(agent_router, "_staging_root", lambda: tmp_path / "recording-uploads")
    monkeypatch.setattr(agent_router, "_artifact_root", lambda: tmp_path / "recording-artifacts")
    agent_router._reset_upload_store()

    payload = b"mkv-bytes"
    _, headers, recording_id, upload_id = _assigned_upload(
        admin, recording_store, payload, segment=1, last=True
    )
    assert _patch(admin, headers, upload_id, 0, payload).json()["complete"] is True
    artifact = tmp_path / "recording-artifacts" / recording_id / "0001.mkv"
    assert artifact.is_file()

    # 1. Default workspace/traces roots (outside tmp_path).
    with pytest.raises(HTTPException) as outside_exc:
        MediaService.get_safe_local_file(str(artifact))
    assert outside_exc.value.status_code == 403

    # 2. Even if WORKSPACE_ROOT or TRACES_PATH contains ARTEMIS_APP_DIR, private roots are refused.
    monkeypatch.setattr(ms_module, "WORKSPACE_ROOT", tmp_path)
    monkeypatch.setattr(ms_module, "TRACES_PATH", tmp_path / "traces")
    monkeypatch.setattr(media_router, "WORKSPACE_ROOT", tmp_path)
    monkeypatch.setattr(media_router, "TRACES_PATH", tmp_path / "traces")
    with pytest.raises(HTTPException) as inside_exc:
        MediaService.get_safe_local_file(str(artifact))
    assert inside_exc.value.status_code == 403
    with pytest.raises(HTTPException):
        media_router._resolve_media_path(
            f"recording-artifacts/{recording_id}/0001.mkv", {".mkv", ".mp4", ".webm"}
        )

    index = MediaService.build_video_index()
    assert not any("recording-artifacts" in url or recording_id in url for url in index.values())
    assert recording_id not in index and "0001" not in index and "0001.mkv" not in index


@pytest.mark.parametrize("reason", ["revoked", "missing_scope"])
def test_upload_revoked_host_or_missing_uploads_scope_on_final_patch_publishes_nothing(
    admin, recording_store, upload_staging, upload_artifacts, reason
):
    first, second = b"head-", b"tail"
    payload = first + second
    host_id, headers, _, upload_id = _assigned_upload(
        admin, recording_store, payload, segment=1, last=True
    )
    assert _patch(admin, headers, upload_id, 0, first).status_code == 200

    if reason == "revoked":
        assert admin.post(f"/api/hosts/{host_id}/revoke").status_code == 200
    else:
        with closing(sqlite3.connect(host_registry.db_path)) as conn, conn:
            conn.execute("UPDATE host_tokens SET scopes = 'connect' WHERE host_id = ?", (host_id,))

    final = _patch(admin, headers, upload_id, len(first), second)
    assert final.status_code == 401
    assert not list(upload_artifacts.iterdir())
    assert (upload_staging / f"{upload_id}.part").read_bytes() == first


def test_upload_create_is_bound_to_the_assigned_host_and_session(admin, recording_store):
    owner, owner_headers = _agent_headers(admin)
    recording_id = recording_store.assign(owner, SESSION, 1).recording_id
    _, other_headers = _agent_headers(admin)
    other_session = "73c3e890-2a7e-498a-acc4-801949f2416e"
    for headers, session_id in [(other_headers, SESSION), (owner_headers, other_session)]:
        response = _create_upload(admin, headers, recording_id, b"x", session_id=session_id)
        assert response.status_code == 404, response.text
        assert response.json()["code"] == "recording_unknown"
    unassigned = "00000000-0000-4000-8000-000000000000"
    response = _create_upload(admin, owner_headers, unassigned, b"x")
    assert response.status_code == 404 and response.json()["code"] == "recording_unknown"


def test_upload_create_accepts_a_legacy_32_hex_recording_id(admin, recording_store):
    host_id, headers = _agent_headers(admin)
    dashed = recording_store.assign(host_id, SESSION, 1).recording_id
    legacy = dashed.replace("-", "")
    with closing(sqlite3.connect(host_registry.db_path)) as conn, conn:
        conn.execute(
            "UPDATE host_recording_assignments SET recording_id = ? WHERE recording_id = ?",
            (legacy, dashed),
        )
    response = _create_upload(admin, headers, legacy, b"abc")
    assert response.status_code == 200, response.text
    assert response.json()["offset"] == 0
    assert response.json()["complete"] is False


def test_upload_store_is_built_off_the_event_loop(admin, recording_store):
    built_off_loop = []
    real = agent_router.ru.RecordingUploadStore

    def spy(*args, **kwargs):
        try:
            asyncio.get_running_loop()
            built_off_loop.append(False)
        except RuntimeError:
            built_off_loop.append(True)
        return real(*args, **kwargs)

    with patch.object(agent_router.ru, "RecordingUploadStore", spy):
        _assigned_upload(admin, recording_store, b"abc")
    assert built_off_loop == [True]


def test_upload_ids_are_private_to_their_host(admin, recording_store):
    _, _, _, upload_id = _assigned_upload(admin, recording_store, b"abc")
    _, stranger = _agent_headers(admin)
    url = f"/api/agent/uploads/{upload_id}"
    for response in (
        admin.get(url, headers=stranger),
        _patch(admin, stranger, upload_id, 0, b"abc"),
        admin.delete(url, headers=stranger),
    ):
        assert response.status_code == 404, response.text
        assert response.json()["code"] == "upload_not_found"


def test_upload_wrong_offset_reports_durable_offset_and_repeat_is_idempotent(
    admin, recording_store
):
    _, headers, _, upload_id = _assigned_upload(admin, recording_store, b"abcdef")
    assert _patch(admin, headers, upload_id, 0, b"abc").json() == {"offset": 3, "complete": False}
    conflict = _patch(admin, headers, upload_id, 1, b"def")
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "offset_conflict"
    assert conflict.headers["Upload-Offset"] == "3"
    repeat = _patch(admin, headers, upload_id, 0, b"abc")
    assert repeat.status_code == 200 and repeat.json() == {"offset": 3, "complete": False}


def test_upload_rejects_bad_checksum_and_oversized_body(admin, recording_store, upload_staging):
    _, headers, _, upload_id = _assigned_upload(admin, recording_store, b"abc")
    bad = _patch(admin, headers, upload_id, 0, b"abc", digest="0" * 64)
    assert bad.status_code == 422 and bad.json()["code"] == "checksum_mismatch"
    for header in ({"Upload-Checksum": "md5 abc"}, {"Upload-Offset": "x"}):
        invalid = admin.patch(
            f"/api/agent/uploads/{upload_id}",
            headers=headers
            | {"Upload-Offset": "0", "Upload-Checksum": f"sha256 {'0' * 64}"}
            | header,
            content=b"abc",
        )
        assert invalid.status_code == 400 and invalid.json()["code"] == "upload_invalid"
    big = b"z" * (CHUNK_LIMIT + 1)
    over = _patch(admin, headers, upload_id, 0, big)
    assert over.status_code == 413 and over.json()["code"] == "chunk_too_large"
    assert admin.get(f"/api/agent/uploads/{upload_id}", headers=headers).json() == {
        "offset": 0,
        "complete": False,
    }
    assert (upload_staging / f"{upload_id}.part").stat().st_size == 0


def test_upload_declared_length_overrun_and_conflicting_create(admin, recording_store):
    _, headers, recording_id, upload_id = _assigned_upload(admin, recording_store, b"abc")
    over = _patch(admin, headers, upload_id, 0, b"abcd")
    assert over.status_code == 409 and over.json()["code"] == "length_exceeded"
    conflict = _create_upload(admin, headers, recording_id, b"abcdef")
    assert conflict.status_code == 409 and conflict.json()["code"] == "upload_conflict"
    invalid = _create_upload(admin, headers, recording_id, b"abc", length=0)
    assert invalid.status_code == 400 and invalid.json()["code"] == "upload_invalid"


def test_upload_third_live_upload_for_one_host_is_429(admin, recording_store):
    host_id, headers = _agent_headers(admin)
    sessions = [f"73c3e890-2a7e-498a-acc4-80194{index:07d}" for index in range(3)]
    recordings = [recording_store.assign(host_id, s, 1).recording_id for s in sessions]
    for session_id, recording_id in zip(sessions[:2], recordings[:2]):
        assert _create_upload(admin, headers, recording_id, b"x", session_id=session_id).is_success
    response = _create_upload(admin, headers, recordings[2], b"x", session_id=sessions[2])
    assert response.status_code == 429 and response.json()["code"] == "too_many_uploads"


def test_upload_without_disk_space_is_507_and_is_remembered(admin, recording_store, monkeypatch):
    host_id, headers = _agent_headers(admin)
    recording_id = recording_store.assign(host_id, SESSION, 1).recording_id
    monkeypatch.setattr(run_storage, "disk_usage", lambda _path: SimpleNamespace(free=0))
    noted = []
    monkeypatch.setattr(run_storage, "note_insufficient_storage", noted.append)
    response = _create_upload(admin, headers, recording_id, b"abc")
    assert response.status_code == 507 and response.json()["code"] == "insufficient_storage"
    assert noted == [host_registry.db_path]


def test_upload_routes_require_an_uploads_scope_token_and_the_feature_flag(
    admin, recording_store, monkeypatch
):
    _, headers, _, upload_id = _assigned_upload(admin, recording_store, b"abc")
    token = headers["Authorization"][7:]
    url = f"/api/agent/uploads/{upload_id}"
    with closing(sqlite3.connect(host_registry.db_path)) as conn, conn:
        conn.execute("UPDATE host_tokens SET scopes = 'connect'")
    calls = [
        lambda h: admin.post("/api/agent/uploads", headers=h, json={}),
        lambda h: admin.get(url, headers=h),
        lambda h: admin.patch(url, headers=h, content=b""),
        lambda h: admin.delete(url, headers=h),
    ]
    for call in calls:
        assert call({}).status_code == 401
        assert call({"Authorization": "Bearer forged"}).status_code == 401
        assert call({"Authorization": f"Bearer {token}"}).status_code == 401
    monkeypatch.setenv("ARTEMIS_HOST_AGENT", "0")
    for call in calls:
        assert call({}).status_code == 404


def test_upload_delete_is_204_then_gone(admin, recording_store):
    _, headers, _, upload_id = _assigned_upload(admin, recording_store, b"abc")
    url = f"/api/agent/uploads/{upload_id}"
    assert admin.delete(url, headers=headers).status_code == 204
    gone = admin.get(url, headers=headers)
    assert gone.status_code == 404 and gone.json()["code"] == "upload_not_found"


def test_upload_route_enqueues_conversion_only_on_complete_and_is_noop_when_ready(
    admin, recording_store, tmp_path, monkeypatch
):
    from contextlib import closing as _closing
    import subprocess

    monkeypatch.setattr(run_storage, "disk_usage", lambda _path: SimpleNamespace(free=10_000_000))
    enqueued: list[tuple[str, bool]] = []
    ffmpeg_calls: list[str] = []

    def fake_runner(cmd: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
        ffmpeg_calls.append(cmd[-1])
        from pathlib import Path

        Path(cmd[-1]).write_bytes(b"mp4-bytes")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    service = rc_module.get_conversion_service(
        artifact_root=agent_router._artifact_root,
        work_root=agent_router._conversion_root,
        db_path=lambda: host_registry.db_path,
    )
    monkeypatch.setattr(service, "_ffmpeg_runner", fake_runner)
    real_enqueue = service.enqueue

    def spy_enqueue(recording_id: str) -> bool:
        try:
            asyncio.get_running_loop()
            off_loop = False
        except RuntimeError:
            off_loop = True
        enqueued.append((recording_id, off_loop))
        return real_enqueue(recording_id)

    monkeypatch.setattr(service, "enqueue", spy_enqueue)

    first, second = b"part-a-", b"part-b"
    payload = first + second
    _, headers, recording_id, upload_id = _assigned_upload(
        admin, recording_store, payload, segment=1, last=True
    )

    # Non-final PATCH does not enqueue.
    partial = _patch(admin, headers, upload_id, 0, first)
    assert partial.status_code == 200 and partial.json()["complete"] is False
    assert enqueued == []

    # Final PATCH answers complete: true and enqueues off the event loop.
    final = _patch(admin, headers, upload_id, len(first), second)
    assert final.status_code == 200 and final.json()["complete"] is True
    assert enqueued == [(recording_id, True)]
    assert service.wait_for_idle(5.0)
    assert len(ffmpeg_calls) == 1

    with _closing(sqlite3.connect(host_registry.db_path)) as conn:
        status_row = conn.execute(
            "SELECT status FROM video_recordings WHERE video_id = ?", (recording_id,)
        ).fetchone()
    assert status_row == ("ready",)

    # Repeated POST for an already-published segment enqueues again and is a no-op once ready.
    repeat_post = _create_upload(admin, headers, recording_id, payload, segment=1, last=True)
    assert repeat_post.status_code == 200 and repeat_post.json()["complete"] is True
    assert enqueued == [(recording_id, True), (recording_id, True)]
    assert service.wait_for_idle(5.0)
    assert len(ffmpeg_calls) == 1


def _seed_catalog_run(
    session_id: str = SESSION,
    *,
    status: str = "completed",
    capture: str | None = None,
    recording_id: str | None = None,
) -> str:
    now = host_registry.clock()
    with db_session(host_registry.db_path) as conn:
        conn.execute(
            "INSERT INTO sessions (session_id, initial_goal, start_time, end_time, status) "
            "VALUES (?, ?, ?, ?, ?)",
            (session_id, "host recording run", now - 60.0, now, status),
        )
        conn.commit()
    if capture is not None and recording_id is not None:
        assert run_catalog_repo.set_recording_state(session_id, recording_id, capture=capture)
    return session_id


def _recording_state(session_id: str, recording_id: str) -> tuple[str | None, str | None] | None:
    with db_session(host_registry.db_path) as conn:
        row = conn.execute(
            "SELECT capture, transfer FROM run_recording_state "
            "WHERE session_id = ? AND recording_id = ?",
            (session_id, recording_id),
        ).fetchone()
    return (row["capture"], row["transfer"]) if row is not None else None


def _stub_ffmpeg(monkeypatch) -> None:
    import subprocess

    service = agent_router._conversion_service()
    monkeypatch.setattr(
        service,
        "_ffmpeg_runner",
        lambda cmd, _timeout: subprocess.CompletedProcess(cmd, 0, b"", b""),
    )


def test_upload_create_records_uploading_transfer_state(admin, recording_store):
    host_id, headers = _agent_headers(admin)
    recording_id = recording_store.assign(host_id, SESSION, 1).recording_id
    _seed_catalog_run(SESSION, capture="recording", recording_id=recording_id)

    created = _create_upload(admin, headers, recording_id, b"segment-1")
    assert created.status_code == 200 and created.json()["complete"] is False
    assert _recording_state(SESSION, recording_id) == ("recording", "uploading")
    assert run_catalog_repo.get_run(SESSION).run["recordings"] == [
        {"recording_id": recording_id, "capture": "recording", "transfer": "uploading"}
    ]


def test_upload_two_segments_stays_uploading_until_last_then_uploaded_and_stopped(
    admin, recording_store, monkeypatch
):
    _stub_ffmpeg(monkeypatch)
    host_id, headers = _agent_headers(admin)
    recording_id = recording_store.assign(host_id, SESSION, 1).recording_id
    _seed_catalog_run(SESSION, capture="recording", recording_id=recording_id)

    seg1, seg2 = b"first-segment", b"second-segment"
    first = _create_upload(admin, headers, recording_id, seg1, segment=1, last=False)
    assert first.status_code == 200 and first.json()["complete"] is False
    assert _recording_state(SESSION, recording_id) == ("recording", "uploading")

    done1 = _patch(admin, headers, first.json()["upload_id"], 0, seg1)
    assert done1.status_code == 200 and done1.json()["complete"] is True
    assert _recording_state(SESSION, recording_id) == ("recording", "uploading")

    second = _create_upload(admin, headers, recording_id, seg2, segment=2, last=True)
    assert second.status_code == 200 and second.json()["complete"] is False
    assert _recording_state(SESSION, recording_id) == ("recording", "uploading")

    done2 = _patch(admin, headers, second.json()["upload_id"], 0, seg2)
    assert done2.status_code == 200 and done2.json()["complete"] is True
    assert _recording_state(SESSION, recording_id) == ("stopped", "uploaded")


@pytest.mark.parametrize("initial_capture", ["partial", "missing:not_ready"])
def test_upload_complete_preserves_partial_and_missing_capture_states(
    admin, recording_store, monkeypatch, initial_capture
):
    _stub_ffmpeg(monkeypatch)
    host_id, headers = _agent_headers(admin)
    recording_id = recording_store.assign(host_id, SESSION, 1).recording_id
    _seed_catalog_run(SESSION, capture=initial_capture, recording_id=recording_id)

    payload = b"only-segment"
    created = _create_upload(admin, headers, recording_id, payload, segment=1, last=True)
    assert created.status_code == 200
    done = _patch(admin, headers, created.json()["upload_id"], 0, payload)
    assert done.status_code == 200 and done.json()["complete"] is True
    assert _recording_state(SESSION, recording_id) == (initial_capture, "uploaded")


def test_upload_delete_unfinished_marks_failed_and_new_post_marks_uploading_again(
    admin, recording_store
):
    host_id, headers = _agent_headers(admin)
    recording_id = recording_store.assign(host_id, SESSION, 1).recording_id
    _seed_catalog_run(SESSION, capture="recording", recording_id=recording_id)

    payload = b"part-a-part-b"
    created = _create_upload(admin, headers, recording_id, payload, segment=1, last=True)
    upload_id = created.json()["upload_id"]
    assert _patch(admin, headers, upload_id, 0, b"part-a-").json()["complete"] is False
    assert _recording_state(SESSION, recording_id) == ("recording", "uploading")

    assert admin.delete(f"/api/agent/uploads/{upload_id}", headers=headers).status_code == 204
    assert _recording_state(SESSION, recording_id) == ("recording", "failed")

    recreated = _create_upload(admin, headers, recording_id, payload, segment=1, last=True)
    assert recreated.status_code == 200 and recreated.json()["complete"] is False
    assert _recording_state(SESSION, recording_id) == ("recording", "uploading")


def test_upload_abandoned_sweep_marks_unfinished_failed_and_preserves_completed_or_uploaded(
    admin, clock, recording_store, monkeypatch
):
    _stub_ffmpeg(monkeypatch)
    host_id, headers = _agent_headers(admin)
    s_unfinished = "11111111-1111-4111-8111-111111111111"
    s_completed_seg = "22222222-2222-4222-8222-222222222222"
    s_uploaded = "33333333-3333-4333-8333-333333333333"

    rec_unfinished = recording_store.assign(host_id, s_unfinished, 1).recording_id
    rec_completed_seg = recording_store.assign(host_id, s_completed_seg, 1).recording_id
    rec_uploaded = recording_store.assign(host_id, s_uploaded, 1).recording_id
    _seed_catalog_run(s_unfinished, capture="recording", recording_id=rec_unfinished)
    _seed_catalog_run(s_completed_seg, capture="recording", recording_id=rec_completed_seg)
    _seed_catalog_run(s_uploaded, capture="recording", recording_id=rec_uploaded)

    # 1. Unfinished upload.
    u_unfinished = _create_upload(
        admin, headers, rec_unfinished, b"abcdef", session_id=s_unfinished, segment=1, last=True
    ).json()["upload_id"]
    assert _patch(admin, headers, u_unfinished, 0, b"abc").json()["complete"] is False

    # 2. Completed segment 1 (not last -> recording still uploading, staging record complete=True).
    u_completed_seg = _create_upload(
        admin,
        headers,
        rec_completed_seg,
        b"seg1",
        session_id=s_completed_seg,
        segment=1,
        last=False,
    ).json()["upload_id"]
    assert _patch(admin, headers, u_completed_seg, 0, b"seg1").json()["complete"] is True
    assert _recording_state(s_completed_seg, rec_completed_seg) == ("recording", "uploading")

    # 3. Recording already uploaded (plus a stray unfinished segment upload).
    u_uploaded = _create_upload(
        admin, headers, rec_uploaded, b"done", session_id=s_uploaded, segment=1, last=True
    ).json()["upload_id"]
    assert _patch(admin, headers, u_uploaded, 0, b"done").json()["complete"] is True
    assert _recording_state(s_uploaded, rec_uploaded) == ("stopped", "uploaded")
    u_stray = _create_upload(
        admin, headers, rec_uploaded, b"extra", session_id=s_uploaded, segment=2, last=False
    ).json()["upload_id"]
    assert _recording_state(s_uploaded, rec_uploaded) == ("stopped", "uploaded")

    clock["now"] += 24 * 3600 + 1
    swept = set(agent_router._upload_store().sweep_abandoned())
    assert swept == {u_unfinished, u_completed_seg, u_uploaded, u_stray}
    assert _recording_state(s_unfinished, rec_unfinished) == ("recording", "failed")
    assert _recording_state(s_completed_seg, rec_completed_seg) == ("recording", "uploading")
    assert _recording_state(s_uploaded, rec_uploaded) == ("stopped", "uploaded")


def test_upload_uploaded_state_is_final_across_repeated_post_and_abort(
    admin, recording_store, monkeypatch
):
    _stub_ffmpeg(monkeypatch)
    host_id, headers = _agent_headers(admin)
    recording_id = recording_store.assign(host_id, SESSION, 1).recording_id
    _seed_catalog_run(SESSION, capture="recording", recording_id=recording_id)

    payload = b"complete-mkv"
    created = _create_upload(admin, headers, recording_id, payload, segment=1, last=True)
    upload_id = created.json()["upload_id"]
    assert _patch(admin, headers, upload_id, 0, payload).json()["complete"] is True
    assert _recording_state(SESSION, recording_id) == ("stopped", "uploaded")

    # Repeated POST for the published segment stays uploaded.
    repeated = _create_upload(admin, headers, recording_id, payload, segment=1, last=True)
    assert repeated.status_code == 200 and repeated.json()["complete"] is True
    assert _recording_state(SESSION, recording_id) == ("stopped", "uploaded")

    # Abort of the completed staging upload stays uploaded.
    assert admin.delete(f"/api/agent/uploads/{upload_id}", headers=headers).status_code == 204
    assert _recording_state(SESSION, recording_id) == ("stopped", "uploaded")

    # Even creating and aborting an unfinished extra segment upload never moves uploaded back.
    extra = _create_upload(admin, headers, recording_id, b"extra", segment=2, last=False)
    assert extra.status_code == 200 and extra.json()["complete"] is False
    assert _recording_state(SESSION, recording_id) == ("stopped", "uploaded")
    assert (
        admin.delete(f"/api/agent/uploads/{extra.json()['upload_id']}", headers=headers).status_code
        == 204
    )
    assert _recording_state(SESSION, recording_id) == ("stopped", "uploaded")


def test_upload_post_for_deleted_run_returns_410_without_staging_or_state_change(
    admin, recording_store, upload_staging
):
    host_id, headers = _agent_headers(admin)
    recording_id = recording_store.assign(host_id, SESSION, 1).recording_id
    _seed_catalog_run(SESSION, capture="recording", recording_id=recording_id)
    assert run_catalog_repo.tombstone(SESSION, "admin_delete")

    response = _create_upload(admin, headers, recording_id, b"late-bytes", segment=1, last=True)
    assert response.status_code == 410
    assert response.json() == {
        "detail": "The run was deleted.",
        "code": "run_deleted",
        "fix": "The run was deleted. Delete the local copy.",
    }
    assert not upload_staging.exists() or list(upload_staging.iterdir()) == []
    assert _recording_state(SESSION, recording_id) == ("recording", None)


def test_upload_deletion_during_upload_rejects_patch_and_get_with_410_and_releases_space(
    admin, recording_store, upload_staging, monkeypatch
):
    host_id, headers = _agent_headers(admin)
    s_first = "44444444-4444-4444-8444-444444444444"
    s_second = "55555555-5555-4555-8555-555555555555"
    s_live = "66666666-6666-4666-8666-666666666666"
    rec_first = recording_store.assign(host_id, s_first, 1).recording_id
    rec_second = recording_store.assign(host_id, s_second, 1).recording_id
    rec_live = recording_store.assign(host_id, s_live, 1).recording_id
    _seed_catalog_run(s_first, capture="recording", recording_id=rec_first)
    _seed_catalog_run(s_second, capture="recording", recording_id=rec_second)
    _seed_catalog_run(s_live, capture="recording", recording_id=rec_live)

    # 100-byte upload needs 120 reserved bytes; 150 free fits at most one active upload.
    payload = b"x" * 100
    monkeypatch.setattr(run_storage, "disk_usage", lambda _path: SimpleNamespace(free=150))

    first_id = _create_upload(admin, headers, rec_first, payload, session_id=s_first).json()[
        "upload_id"
    ]
    assert (upload_staging / f"{first_id}.json").is_file()
    assert (upload_staging / f"{first_id}.part").is_file()
    assert _create_upload(admin, headers, rec_live, payload, session_id=s_live).status_code == 507

    assert run_catalog_repo.tombstone(s_first, "admin_delete")
    expected_410 = {
        "detail": "The run was deleted.",
        "code": "run_deleted",
        "fix": "The run was deleted. Delete the local copy.",
    }

    patched = _patch(admin, headers, first_id, 0, payload)
    assert patched.status_code == 410 and patched.json() == expected_410
    assert not (upload_staging / f"{first_id}.json").exists()
    assert not (upload_staging / f"{first_id}.part").exists()

    fetched = admin.get(f"/api/agent/uploads/{first_id}", headers=headers)
    assert fetched.status_code == 410 and fetched.json() == expected_410

    # Also verify GET first on a live staging file removes .json/.part and releases space.
    second_id = _create_upload(admin, headers, rec_second, payload, session_id=s_second).json()[
        "upload_id"
    ]
    assert (upload_staging / f"{second_id}.json").is_file()
    assert (upload_staging / f"{second_id}.part").is_file()
    assert run_catalog_repo.tombstone(s_second, "admin_delete")

    fetched_first = admin.get(f"/api/agent/uploads/{second_id}", headers=headers)
    assert fetched_first.status_code == 410 and fetched_first.json() == expected_410
    assert not (upload_staging / f"{second_id}.json").exists()
    assert not (upload_staging / f"{second_id}.part").exists()

    patched_second = _patch(admin, headers, second_id, 0, payload)
    assert patched_second.status_code == 410 and patched_second.json() == expected_410

    # New upload needing the released space is now accepted.
    accepted = _create_upload(admin, headers, rec_live, payload, session_id=s_live)
    assert accepted.status_code == 200 and accepted.json()["complete"] is False


def test_upload_state_write_catalog_not_ready_logs_and_keeps_upload_response(
    admin, recording_store, monkeypatch, caplog
):
    _stub_ffmpeg(monkeypatch)
    caplog.set_level("WARNING", logger=agent_router.__name__)
    host_id, headers = _agent_headers(admin)
    recording_id = recording_store.assign(host_id, SESSION, 1).recording_id

    # Drop run_meta so RunCatalogRepository._require_ready raises CatalogNotReady on the real path.
    with closing(sqlite3.connect(host_registry.db_path)) as conn, conn:
        conn.execute("DROP TABLE run_meta")

    payload = b"resilient-mkv"
    created = _create_upload(admin, headers, recording_id, payload, segment=1, last=True)
    assert created.status_code == 200
    upload_id = created.json()["upload_id"]
    assert created.json() == {"upload_id": upload_id, "offset": 0, "complete": False}

    done = _patch(admin, headers, upload_id, 0, payload)
    assert done.status_code == 200
    assert done.json() == {"offset": len(payload), "complete": True}

    failed_logs = [msg for msg in caplog.messages if "event=recording_state_write_failed" in msg]
    assert len(failed_logs) == 2
    assert "transfer=uploading" in failed_logs[0]
    assert "transfer=uploaded" in failed_logs[1]
