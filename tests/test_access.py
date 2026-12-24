"""Check access boundaries on the real ASGI stack, including media and unregistered IDs."""

import asyncio
import base64
import json
import secrets
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect
from websockets.asyncio.server import serve
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response
from websockets.datastructures import Headers

from app.config import Settings
from app.core.pcm import BUFFER_LIMIT
from app.main import create_app
from scripts import mock_toy_cli as cli
from tests.local_client import LoopbackClient

HELLO = dict(type="hello", version=1, transport="websocket", device_id="alpha", audio_params={})
PASSWORD = secrets.token_urlsafe()
TOKENS = {k: secrets.token_urlsafe() for k in ("alpha", "bravo")}
ADMIN = {"authorization": "Basic " + base64.b64encode(f"admin:{PASSWORD}".encode()).decode()}


def config(tmp_path, **options):
    return Settings(_env_file=None, mock_mode=True,
                    database_url=f"sqlite+aiosqlite:///{tmp_path.as_posix()}/guard.db", **options)


def application(tmp_path, protected=True):
    fields = dict(toy_admin_password=PASSWORD, toy_device_tokens=TOKENS) if protected else {}
    return create_app(config(tmp_path, **fields), now=lambda: datetime(2026, 6, 1, 10))


@pytest.fixture
def client(tmp_path):
    with LoopbackClient(application(tmp_path)) as peer:
        yield peer


@pytest.mark.parametrize("pw,tokens", [
    (PASSWORD, {}), ("", TOKENS), ("short", TOKENS), (PASSWORD, {"../bad": TOKENS["alpha"]}),
    (PASSWORD, {"alpha": PASSWORD}), (PASSWORD, {"alpha": "short"}),
    (PASSWORD, {"alpha": TOKENS["alpha"], "bravo": TOKENS["alpha"]}),
])
def test_reject_partial_or_shared_access(tmp_path, pw, tokens):
    with pytest.raises(ValidationError) as invalid:
        config(tmp_path, toy_admin_password=pw, toy_device_tokens=tokens)
    assert PASSWORD not in str(invalid.value) and TOKENS["alpha"] not in str(invalid.value)


def test_env_load_and_mask(tmp_path, monkeypatch):
    path = tmp_path / "access.env"
    path.write_text(f"TOY_ADMIN_PASSWORD={PASSWORD}\nTOY_DEVICE_TOKENS={json.dumps(TOKENS)}\n")
    monkeypatch.delenv("TOY_ADMIN_PASSWORD")
    monkeypatch.delenv("TOY_DEVICE_TOKENS")
    cfg = Settings(_env_file=path)
    assert cfg.toy_device_tokens["bravo"].get_secret_value() == TOKENS["bravo"]
    for value in [PASSWORD, *TOKENS.values()]:
        assert value not in repr(cfg) + cfg.model_dump_json()


@pytest.mark.parametrize("url", [
    "/", "/admin", "/static/admin.html", "/docs", "/redoc", "/openapi.json", "/health",
    "/api/admin/overview", "/api/admin/devices", "/api/admin/experience",
    "/api/admin/devices/alpha", "/api/admin/highlights/1/audio",
])
def test_all_http_paths_protected(client, url):
    for auth in ("", "Basic !bad", "Basic YQ==", "Bearer " + TOKENS["alpha"]):
        response = client.get(url, headers={"authorization": auth, "Range": "bytes=0-3"})
        assert response.status_code == 401
        assert "Basic" in response.headers["www-authenticate"]
        assert response.headers["cache-control"] == "no-store"
        assert PASSWORD not in response.text and TOKENS["alpha"] not in response.text
    response = client.get(url, headers=ADMIN)
    assert response.status_code in (200, 404)
    assert response.headers["cache-control"] == "no-store"


def test_write_and_origins(client):
    path = "/api/admin/devices/alpha"
    assert client.put(path, json={}).status_code == 401
    assert client.put(path, headers={**ADMIN, "origin": "https://outside.example"}, json={}).status_code == 403
    assert client.get("/api/admin/devices", headers=ADMIN).json() == []
    ok = client.put(path, headers={**ADMIN, "origin": "http://127.0.0.1"}, json={})
    assert ok.status_code == 200
    assert ok.headers["X-Frame-Options"] == "DENY"
    assert client.get("/admin", headers={**ADMIN, "sec-fetch-site": "cross-site"}).status_code == 403


@pytest.mark.parametrize("protected", [True, False])
def test_remote_transport_restriction(tmp_path, protected):
    app = application(tmp_path, protected)
    with TestClient(app, client=("192.0.2.5", 50000)) as peer:
        assert peer.get("/health", headers=ADMIN).status_code == 403
        status = peer.get("https://example.test/admin", headers=ADMIN).status_code
        assert status == (200 if protected else 403)
        with pytest.raises(WebSocketDisconnect):
            with peer.websocket_connect("/ws/device"):
                pytest.fail("non-loopback plaintext should be rejected")


def test_anonymous_loopback_checks_peer_host_and_origin(tmp_path):
    with LoopbackClient(application(tmp_path, protected=False)) as peer:
        assert peer.get("/admin").status_code == 200
        assert peer.get("/admin", headers={"host": "outside.example"}).status_code == 403
        assert peer.get("/admin", headers={"origin": "null"}).status_code == 403
        with pytest.raises(WebSocketDisconnect):
            with peer.websocket_connect("/ws/device", headers={"origin": "http://other.test"}):
                pytest.fail("cross-origin upgrade should be rejected")


def test_device_identity_before_registration_and_replacement(client):
    def denied(headers):
        with client.websocket_connect("/ws/device", headers=headers) as ws:
            ws.send_json(HELLO)
            assert ws.receive_json() == {"type": "error", "message": "Device authentication failed"}
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
            assert closed.value.code == 1008

    for headers in ({}, ADMIN.copy(), {"authorization": "Bearer " + TOKENS["bravo"]}):
        denied(headers)
    assert client.get("/api/admin/devices", headers=ADMIN).json() == []
    with client.websocket_connect("/ws/device", headers={"authorization": "Bearer " + TOKENS["alpha"]}) as ws:
        ws.send_json(HELLO)
        assert ws.receive_json()["type"] == "hello"
        denied({"authorization": "Bearer " + TOKENS["bravo"]})
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}


@pytest.mark.parametrize("binary", [True, False])
def test_packet_limits(client, binary):
    with client.websocket_connect("/ws/device", headers={"authorization": "Bearer " + TOKENS["alpha"]}) as ws:
        ws.send_json(HELLO)
        assert ws.receive_json()["type"] == "hello"
        if binary:
            ws.send_json({"type": "listen", "state": "start"})
            ws.send_bytes(bytes(BUFFER_LIMIT + 2))
        else:
            ws.send_json({"type": "text_debug", "text": "a" * 16384})
        assert "too large" in ws.receive_json()["message"]


@pytest.mark.asyncio
async def test_cli_does_not_forward_credentials(monkeypatch):
    monkeypatch.setenv("TOY_DEVICE_TOKEN", TOKENS["alpha"])
    for addr in ("ws://example.test/", "ws://user@localhost/", "ws://127.0.0.1/?secret=x"):
        with pytest.raises(ValueError):
            cli.toy_socket(addr, True)
    seen = []

    async def peer(ws):
        seen.append(ws.request.headers.get("Authorization"))

    async with serve(peer, "127.0.0.1", 0) as server:
        target = "ws://127.0.0.1:" + str(server.sockets[0].getsockname()[1])
        for use_token in [False, True]:
            async with cli.toy_socket(target, use_token) as ws:
                await asyncio.wait_for(ws.wait_closed(), 4)

        def redirect(ws, request):
            return Response(302, "Found", Headers({"Location": target}))

        async with serve(peer, "127.0.0.1", 0, process_request=redirect) as another:
            with pytest.raises(InvalidStatus):
                async with cli.toy_socket("ws://127.0.0.1:" + str(another.sockets[0].getsockname()[1]), True):
                    pytest.fail("credentialed redirects disabled")
    assert seen == [None, "Bearer " + TOKENS["alpha"]]
    monkeypatch.delenv("TOY_DEVICE_TOKEN")
    with pytest.raises(ValueError):
        cli.toy_socket(target, True)
