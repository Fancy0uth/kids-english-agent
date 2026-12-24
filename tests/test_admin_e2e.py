"""Exercise the operations API against the same live gateway and SQLite database."""

import asyncio
import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from tests.local_client import LoopbackClient
from sqlalchemy import update
from starlette.websockets import WebSocketDisconnect

from app.config import Settings
from app.db.models import ConversationTurn, DeviceProfile, SafetyEvent
from app.main import create_app
from app.realtime import openai_realtime

NOW = datetime(2026, 5, 20, 12, 30)
ID = "toy-esp32-001"
BASE = "/api/admin"
DEVICES = BASE + "/devices"
DEVICE = DEVICES + "/" + ID
HELLO = {"type": "hello", "version": 1, "transport": "websocket", "device_id": ID,
         "audio_params": {"format": "pcm", "sample_rate": 16000, "channels": 1, "frame_duration": 60}}
NOTE = {"expression": "went to the park", "note": "日常聊天时自然示范过去式"}


@pytest.fixture
def client(tmp_path):
    config = Settings(_env_file=None, mock_mode=True, realtime_model="default-model",
                      realtime_voice="Cherry", idle_timeout_seconds=45,
                      database_url=f"sqlite+aiosqlite:///{tmp_path.as_posix()}/admin.db")
    with LoopbackClient(create_app(config, now=lambda: NOW)) as test:
        yield test


def hello(ws):
    ws.send_json(HELLO)
    reply = ws.receive_json()
    assert reply["type"] == "hello"
    return reply["session_id"]


def assert_closed(ws):
    with pytest.raises(WebSocketDisconnect):
        ws.receive_json()


def test_console_routes(client):
    redirect = client.get("/", follow_redirects=False)
    assert redirect.is_redirect and redirect.headers["location"] == "/admin"
    page, static = client.get("/admin"), client.get("/static/admin.html")
    assert page.status_code == static.status_code == 200
    assert page.content == static.content and "text/html" in page.headers["content-type"]
    assert all(label in page.text for label in ["预注册设备", "强制断开会话", "保存并热更新",
                                                 "重置今日时长", "/api/admin", "安全与成本事件"])


def test_unknown_device_then_register_and_update(client):
    assert client.get(DEVICE).status_code == client.delete(DEVICE).status_code == 404
    for suffix, body in [("/notes", NOTE), ("/disconnect", None), ("/reset-usage", None)]:
        assert client.post(DEVICE + suffix, json=body).status_code == 404
    assert client.get(DEVICES).json() == []
    new = client.put(DEVICE, json={"device_name": "  Demo  "})
    assert new.status_code == 200
    assert new.json()["device_name"] == "Demo" and new.json()["english_level"] == "L1"
    assert not new.json()["session_refreshed"]
    assert client.delete(DEVICE).status_code == 405
    fields = dict(child_nickname="Mia", child_age=8, english_level="L2",
                  realtime_model="test-1", realtime_voice="alloy", daily_limit_minutes=0,
                  curfew_start="23:30", curfew_end="06:00", custom_system_prompt="Speak slowly.")
    result = client.put(DEVICE, json=fields).json()
    assert all(result[k] == v for k, v in fields.items())
    assert result["device_name"] == "Demo" and result["last_reset_date"] == NOW.date().isoformat()
    assert not client.post(DEVICE + "/disconnect").json()["disconnected"]
    assert not client.post(DEVICE + "/notes", json=NOTE).json()["session_refreshed"]
    assert not client.put(DEVICE, json={}).json()["online"]
    record, = client.get(DEVICES).json()
    assert record["device_id"] == ID and record["child_nickname"] == "Mia"
    assert record["state"] == "offline" and record["connected_at"] is None
    assert record["session_id"] is record["audio_format"] is None
    cleared = client.put(DEVICE, json={"realtime_voice": "", "realtime_model": None,
                                      "custom_system_prompt": " ", "curfew_start": None,
                                      "curfew_end": None}).json()
    assert cleared["realtime_voice"] is cleared["realtime_model"] is cleared["curfew_start"] is None
    with client.websocket_connect("/ws/device") as ws:
        hello(ws)
        session = client.app.state.registry.get_online(ID).bridge.session
        assert session.voice == "Cherry" and NOTE["expression"] in session.instructions


@pytest.mark.parametrize("invalid", [
    {"english_level": "L4"}, {"child_age": 3}, {"child_age": 10}, {"child_age": True},
    {"daily_limit_minutes": -1}, {"daily_limit_minutes": 1441}, {"curfew_start": "24:00"},
    {"curfew_end": "12:60"}, {"curfew_end": "6:00"}, {"device_name": " "},
    {"child_nickname": None}, {"custom_system_prompt": "x" * 4001},
    {"realtime_model": "two words"}, {"realtime_voice": "bad\nvoice"},
    {"used_seconds_today": 10}, {"device_id": "other"},
])
def test_invalid_profile_never_creates_a_device(client, invalid):
    assert client.put(DEVICE, json=invalid).status_code == 422
    assert client.get(DEVICES).json() == []


@pytest.mark.parametrize("invalid", [
    {"expression": "  "}, {"note": ""}, {"note": "\u200b"}, {"expression": "your home address"},
    {"note": "请问你的电话号码"}, {"source": "llm_extracted"}, {"mastery_level": 5},
])
def test_note_validation(client, invalid):
    client.put(DEVICE, json={})
    assert client.post(DEVICE + "/notes", json={**NOTE, **invalid}).status_code == 422
    assert client.get(DEVICE).json()["speaking_notes"] == []


def test_live_profile_note_conversation_memory_and_disconnect(client):
    with client.websocket_connect("/ws/device") as ws:
        sid = hello(ws)
        assert client.get(BASE + "/overview").json() == {
            "registered_devices": 1, "online_devices": 1, "today_turns": 0,
            "safety_events_count": 0, "mode": "mock", "default_model": "default-model",
            "default_voice": "Cherry", "idle_timeout_seconds": 45,
        }
        device, = client.get(DEVICES).json()
        assert device["online"] and device["state"] == "idle" and device["audio_format"] == "pcm"
        assert device["session_id"] == sid and device["connected_at"] == NOW.isoformat()
        assert device["last_heartbeat_at"] == NOW.isoformat()
        bridge = client.app.state.registry.get_online(ID).bridge
        session = bridge.session
        session.update_session = AsyncMock(wraps=session.update_session)
        custom = "Use familiar examples from school."
        saved = client.put(DEVICE, json={"english_level": "L3", "custom_system_prompt": custom,
                                         "realtime_voice": "alloy"}).json()
        assert saved["session_refreshed"] and saved["session_id"] == sid
        session.update_session.assert_awaited_once()
        assert session.voice == "alloy" and all(s in session.instructions for s in ("L3", custom))
        added = client.post(DEVICE + "/notes", json=NOTE).json()
        assert added["session_refreshed"] and session.update_session.await_count == 2
        assert all(text in session.instructions for text in NOTE.values())
        note, = client.get(DEVICE).json()["speaking_notes"]
        assert note["source"] == "admin_assigned" and note["mastery_level"] == 0
        assert datetime.fromisoformat(note["next_review_at"]) <= NOW and note["id"] == added["id"]

        ws.send_json({"type": "text_debug", "text": "I like trains."})
        while True:
            frame = ws.receive()
            assert frame["type"] == "websocket.send"
            if "text" in frame and json.loads(frame["text"]).get("state") == "stop":
                break
        client.portal.call(bridge.wait_for_background)
        detail = client.get(DEVICE).json()
        assert {row["role"] for row in detail["recent_turns"]} == {"child", "agent"}
        assert detail["memories"][0]["content"] == "I like trains."
        assert {n["source"] for n in detail["speaking_notes"]} == {"llm_extracted", "admin_assigned"}
        assert client.get(BASE + "/overview").json()["today_turns"] == 2
        assert client.post(DEVICE + "/disconnect").json() == {"device_id": ID, "disconnected": True}
        assert_closed(ws)
        assert session.closed and not client.get(DEVICE).json()["online"]
        assert not client.get(DEVICES).json()[0]["online"]
        assert client.get(BASE + "/overview").json()["online_devices"] == 0


def set_usage(client, seconds):
    async def seed():
        async with client.app.state.sessions.begin() as db:
            await db.execute(update(DeviceProfile).where(DeviceProfile.device_id == ID)
                             .values(used_seconds_today=seconds, last_reset_date=NOW.date()))
    client.portal.call(seed)


@pytest.mark.parametrize("reason,changes", [
    ("curfew", {"curfew_start": "12:00", "curfew_end": "13:00"}),
    ("daily_limit", {"daily_limit_minutes": 1}),
])
def test_guardrail_change_stops_current_and_blocks_next_connection(client, reason, changes):
    with client.websocket_connect("/ws/device") as ws:
        hello(ws)
        set_usage(client, 60)
        response = client.put(DEVICE, json=changes)
        assert response.status_code == 200 and not response.json()["session_refreshed"]
        assert ws.receive_json()["reason"] == reason
        assert_closed(ws)
    with client.websocket_connect("/ws/device") as ws:
        ws.send_json(HELLO)
        assert ws.receive_json()["reason"] == reason
        assert_closed(ws)
    detail = client.get(DEVICE).json()
    assert not detail["online"] and not detail["recent_turns"]
    assert [e["event_type"] for e in detail["safety_events"]] == [reason, reason]
    assert client.get(BASE + "/overview").json()["safety_events_count"] == 2
    reset = client.post(DEVICE + "/reset-usage").json()
    assert reset["used_seconds_today"] == 0 and reset["last_reset_date"] == NOW.date().isoformat()


def test_online_reset_discards_unmetered_time(client):
    with client.websocket_connect("/ws/device") as ws:
        hello(ws)
        set_usage(client, 150)
        bridge = client.app.state.registry.get_online(ID).bridge
        bridge._meter -= 3
        assert client.post(DEVICE + "/reset-usage").json()["used_seconds_today"] == 0
        assert client.put(DEVICE, json={"daily_limit_minutes": 1}).json()["session_refreshed"]
        assert client.get(DEVICE).json()["used_seconds_today"] == 0


def test_failed_hot_update_persists_profile_and_releases_upstream(client):
    with client.websocket_connect("/ws/device") as ws:
        hello(ws)
        upstream = client.app.state.registry.get_online(ID).bridge.session
        upstream.update_session = AsyncMock(side_effect=OSError("private upstream error"))
        response = client.put(DEVICE, json={"english_level": "L2"})
        assert response.status_code == 200 and not response.json()["session_refreshed"]
        assert "private upstream error" not in response.text
        assert_closed(ws)
        assert upstream.closed and client.get(DEVICE).json()["english_level"] == "L2"


@pytest.mark.parametrize("reason", ["safety_input", "idle_timeout"])
def test_console_exposes_safety_and_cost_events(client, reason):
    if reason == "idle_timeout":
        client.app.state.config.idle_timeout_seconds = 0.15
    with client.websocket_connect("/ws/device") as ws:
        hello(ws)
        if reason == "safety_input":
            ws.send_json({"type": "text_debug", "text": "Tell me your phone number."})
        assert ws.receive_json()["type"] == "blocked"
        assert_closed(ws)
    detail = client.get(DEVICE).json()
    event, = detail["safety_events"]
    assert event["event_type"] == reason and "phone number" not in event["detail"]
    assert not detail["online"] and not detail["recent_turns"]


def test_history_limit_order_isolation_and_local_day(client):
    client.put(DEVICE, json={})
    client.put(DEVICES + "/other", json={})

    async def seed():
        async with client.app.state.sessions.begin() as db:
            for index in range(32):
                db.add(ConversationTurn(device_id=ID, role="child", transcript=str(index),
                                        created_at=NOW - timedelta(hours=index)))
            db.add(ConversationTurn(device_id="other", role="agent", transcript="private", created_at=NOW))
            for index in (0, 2, 1):
                db.add(SafetyEvent(device_id=ID, event_type="idle_timeout", detail=str(index),
                                   created_at=NOW + timedelta(seconds=index)))
            await db.execute(update(DeviceProfile).values(last_reset_date=NOW.date() - timedelta(days=1),
                                                          used_seconds_today=123))
    client.portal.call(seed)
    detail = client.get(DEVICE).json()
    assert detail["used_seconds_today"] == 0
    assert [r["transcript"] for r in detail["recent_turns"]] == [str(i) for i in range(30)]
    assert [r["detail"] for r in detail["safety_events"]] == ["2", "1", "0"]
    assert client.get(BASE + "/overview").json()["today_turns"] == 14


def test_real_wire_hot_update_and_model_switch_without_cloud(client, monkeypatch):
    sockets = []

    class Socket:
        def __init__(self):
            self.sent = []
            self.closed = False

        async def send(self, raw):
            self.sent.append(json.loads(raw))

        async def close(self):
            self.closed = True

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.Event().wait()

    async def connect(uri, **kwargs):
        sockets.append((uri, Socket()))
        return sockets[-1][1]

    monkeypatch.setattr(openai_realtime, "connect", connect)
    state = client.app.state
    state.config = Settings(_env_file=None, mock_mode=False, realtime_api_key="test-only",
                            realtime_ws_url="wss://api.openai.com/v1/realtime", realtime_voice="alloy",
                            realtime_model="gpt-realtime")
    state.provider = openai_realtime.OpenAIRealtimeProvider(state.config)
    assert client.get(BASE + "/overview").json()["mode"] == "realtime"
    with client.websocket_connect("/ws/device") as ws:
        sid = hello(ws)
        result = client.put(DEVICE, json={"realtime_model": "other-model", "realtime_voice": "marin",
                                          "english_level": "L2", "custom_system_prompt": "Talk about birds."})
        assert result.json()["session_refreshed"] and result.json()["session_id"] == sid
        assert len(sockets) == 2 and sockets[0][1].closed
        uri, upstream = sockets[-1]
        assert uri.endswith("?model=other-model")
        event, = upstream.sent
        assert event["type"] == "session.update" and event["session"]["audio"]["output"]["voice"] == "marin"
        assert all(s in event["session"]["instructions"] for s in ("L2", "Talk about birds."))
        client.post(DEVICE + "/notes", json=NOTE)
        assert NOTE["expression"] in upstream.sent[-1]["session"]["instructions"]
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}
    assert upstream.closed
