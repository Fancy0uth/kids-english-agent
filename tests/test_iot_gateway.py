import asyncio
import json
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from tests.local_client import LoopbackClient
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

from app.config import Settings
from app.core.device_registry import DeviceRegistry, OnlineDevice
from app.core.emotion import mood
from app.db.models import ConversationTurn, DeviceProfile, SafetyEvent
from app.iot import codec
from app.iot.codec import AudioCodec
from app.main import create_app
from app.realtime.base import AudioDelta, ResponseDone, TranscriptDelta, create_voice_provider
from app.realtime.mock_realtime import MockRealtimeProvider, MockRealtimeSession
from app.realtime.openai_realtime import OpenAIRealtimeProvider, OpenAIRealtimeSession
from scripts import mock_toy_cli as cli

DEVICE = "toy-esp32-001"
NOON = datetime(2026, 3, 1, 12)
AUDIO = {"format": "pcm", "sample_rate": 16000, "channels": 1, "frame_duration": 60}
HELLO = {"type": "hello", "version": 1, "transport": "websocket", "device_id": DEVICE,
         "audio_params": AUDIO}
START = {"type": "listen", "state": "start", "mode": "manual"}
STOP = {"type": "listen", "state": "stop", "mode": "manual"}
ABORT = {"type": "abort", "reason": "button_pressed"}
TEXT = {"type": "text_debug", "text": "I like trains."}


def test_pcm_stream_framing_and_tail(monkeypatch):
    monkeypatch.setattr(codec, "import_module", lambda name: pytest.fail("PCM loaded a native codec"))
    audio = AudioCodec()
    pcm = b"\x23\x01" * 2000
    assert audio.frame_bytes == 1920 and audio.audio_params == AUDIO
    assert audio.decode(pcm) == pcm
    assert audio.encode(pcm[:640]) == []
    assert audio.encode(pcm[640:]) == [pcm[:1920], pcm[1920:3840]]
    assert audio.flush() == [pcm[3840:] + bytes(1760)]
    assert not audio.flush()
    audio.encode(pcm[:10])
    audio.discard()
    assert not audio.flush()
    with pytest.raises(ValueError, match="PCM16"):
        audio.decode(b"x")


def fake_opus():
    encoder = Mock()
    encoder.encode.side_effect = lambda pcm, size: b"opus" + pcm
    decoder = Mock()
    decoder.decode.side_effect = lambda packet, size: packet[4:]
    return SimpleNamespace(Encoder=Mock(return_value=encoder), Decoder=Mock(return_value=decoder),
                           APPLICATION_VOIP=2048)


def test_opus_plugin():
    lib = fake_opus()
    audio = AudioCodec("opus", frame_duration=20, opus_module=lib)
    lib.Encoder.assert_called_once_with(16000, 1, 2048)
    lib.Decoder.assert_called_once_with(16000, 1)
    pcm = b"\x01\x02" * 320
    packet, = audio.encode(pcm)
    assert audio.decode(packet) == pcm
    lib.Encoder.return_value.encode.assert_called_once_with(pcm, 320)
    lib.Decoder.return_value.decode.assert_called_once_with(packet, 320)
    lib.Decoder.return_value.decode.side_effect = OSError
    with pytest.raises(ValueError, match="Invalid Opus"):
        audio.decode(packet)


@pytest.mark.parametrize("failure", [ImportError(), OSError(), Exception("native library missing")])
def test_opus_unavailable(monkeypatch, failure):
    monkeypatch.setattr(codec, "import_module", Mock(side_effect=failure))
    with pytest.raises(ValueError, match="opuslib.*libopus.*pcm"):
        AudioCodec("opus")
    assert AudioCodec().format == "pcm"


@pytest.mark.asyncio
async def test_registry_reconnect_refresh_and_shutdown():
    registry = DeviceRegistry()
    first, second, other = [OnlineDevice(key, "pcm", AsyncMock(), AsyncMock())
                            for key in (DEVICE, DEVICE, "other")]
    assert not await registry.refresh_device_session(DEVICE)
    await registry.register(first)
    await registry.register(second)
    first.disconnect.assert_awaited_once()
    registry.unregister(DEVICE, first.session_id)
    assert registry.list_online() == [second]
    second.bridge.refresh_session.return_value = True
    assert await registry.refresh_device_session(DEVICE)
    second.bridge.refresh_session.assert_awaited_once()
    await registry.register(other)
    assert await registry.force_disconnect(DEVICE)
    assert not registry.is_online(DEVICE)
    assert not await registry.force_disconnect(DEVICE)
    second.disconnect.assert_awaited_once()
    await registry.close_all()
    other.disconnect.assert_awaited_once()
    assert not registry.list_online()


@pytest.fixture
def client(tmp_path):
    config = Settings(_env_file=None, mock_mode=True, idle_timeout_seconds=5,
                      database_url=f"sqlite+aiosqlite:///{tmp_path.as_posix()}/gateway.db")
    app = create_app(config, now=lambda: NOON)
    with LoopbackClient(app) as test:
        yield test


def rows(client, model):
    async def fetch():
        async with client.app.state.sessions() as db:
            return list(await db.scalars(select(model).order_by(model.id)))
    return client.portal.call(fetch)


def edit(client, **fields):
    async def save():
        async with client.app.state.sessions.begin() as db:
            profile = await db.scalar(select(DeviceProfile).filter_by(device_id=DEVICE))
            if not profile:
                profile = DeviceProfile(device_id=DEVICE, last_reset_date=NOON.date())
                db.add(profile)
            for key, value in fields.items():
                setattr(profile, key, value)
    client.portal.call(save)


def hello(ws, params=AUDIO):
    ws.send_json({**HELLO, "audio_params": params})
    reply = ws.receive_json()
    assert reply == {"type": "hello", "transport": "websocket", "session_id": reply["session_id"],
                     "audio_params": params}
    assert reply["session_id"]
    return reply["session_id"]


def playback(ws):
    events, packets = [], []
    while True:
        frame = ws.receive()
        assert frame["type"] == "websocket.send"
        if "bytes" in frame:
            assert events and events[0]["state"] == "start"
            packets.append(frame["bytes"])
            continue
        event = json.loads(frame["text"])
        assert event["type"] == "tts" and isinstance(event["text"], str)
        events.append(event)
        if event["state"] == "stop":
            return events, packets


def test_lifespan_hello_profile_heartbeat_refresh_and_force_close(client):
    state = client.app.state
    assert isinstance(state.provider, MockRealtimeProvider)
    assert client.get("/health").json() == {"status": "ok", "mock_mode": True, "online_devices": 0}
    with client.websocket_connect("/ws/device") as ws:
        session_id = hello(ws)
        device, = state.registry.list_online()
        assert device.session_id == session_id and device.device_id == DEVICE
        assert device.audio_format == "pcm" and device.state == "idle"
        assert device.connected_at == device.last_heartbeat_at == NOON
        assert client.get("/health").json()["online_devices"] == 1
        profile, = rows(client, DeviceProfile)
        assert profile.device_id == DEVICE and profile.last_seen_at == NOON
        state.now = lambda: NOON + timedelta(seconds=1)
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}
        assert device.last_heartbeat_at == state.now()
        upstream = device.bridge.session
        edit(client, english_level="L3", realtime_voice="alloy", custom_system_prompt="Use short words.")
        assert client.portal.call(state.registry.refresh_device_session, DEVICE)
        assert "L3" in upstream.instructions and "Use short words." in upstream.instructions
        assert upstream.voice == "alloy" and device.bridge.session is upstream
        assert client.portal.call(state.registry.force_disconnect, DEVICE)
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
        assert upstream.closed and not state.registry.is_online(DEVICE)
    with client.websocket_connect("/ws/device") as ws:
        assert hello(ws) != session_id
        assert state.registry.list_online()[0].bridge.session.voice == "alloy"
    assert not state.registry.list_online()
    profile, = rows(client, DeviceProfile)
    assert profile.last_seen_at == state.now() and profile.english_level == "L3"


def test_live_replacement_and_shutdown(client):
    registry = client.app.state.registry
    with client.websocket_connect("/ws/device") as old:
        first = hello(old)
        old_session = registry.list_online()[0].bridge.session
        with client.websocket_connect("/ws/device") as new:
            second = hello(new)
            assert first != second
            with pytest.raises(WebSocketDisconnect):
                old.receive_json()
            assert old_session.closed
            current, = registry.list_online()
            assert current.session_id == second
            new.send_json({"type": "heartbeat"})
            assert new.receive_json()["type"] == "pong"
            client.portal.call(registry.close_all)
            with pytest.raises(WebSocketDisconnect):
                new.receive_json()
            assert current.bridge.session.closed and not registry.list_online()


def test_refresh_enforces_new_curfew(client):
    registry = client.app.state.registry
    with client.websocket_connect("/ws/device") as ws:
        hello(ws)
        session = registry.list_online()[0].bridge.session
        edit(client, curfew_start="11:00", curfew_end="14:00")
        assert not client.portal.call(registry.refresh_device_session, DEVICE)
        assert ws.receive_json()["reason"] == "curfew"
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
        assert session.closed and not registry.is_online(DEVICE)


@pytest.mark.parametrize("message", [b"x", "invalid json"])
def test_malformed_turn_closes_session(client, message):
    registry = client.app.state.registry
    with client.websocket_connect("/ws/device") as ws:
        hello(ws)
        session = registry.list_online()[0].bridge.session
        ws.send_json({**START, "mode": "auto"})
        if isinstance(message, bytes):
            ws.send_bytes(message)
        else:
            ws.send_text(message)
        assert ws.receive_json()["type"] == "error"
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 1008
    assert session.closed and not registry.is_online(DEVICE)


@pytest.mark.parametrize("fmt", ["pcm", "opus"])
def test_binary_round_trip_and_transcript(client, fmt, monkeypatch):
    if fmt == "opus":
        monkeypatch.setattr(codec, "import_module", lambda _: fake_opus())
    prefix = b"opus" if fmt == "opus" else b""
    with client.websocket_connect("/ws/device") as ws:
        hello(ws, {**AUDIO, "format": fmt})
        device, = client.app.state.registry.list_online()
        session = device.bridge.session
        session.append_audio = AsyncMock(wraps=session.append_audio)
        ws.send_json(START)
        pcm = b"\x02\x01" * 960
        for _ in range(2):
            ws.send_bytes(prefix + pcm)
        ws.send_json(STOP)
        assert ws.receive_json() == {"type": "stt", "text": "I like music."}
        events, packets = playback(ws)
        assert [e["state"] for e in events] == ["start", "sentence_start", "sentence_start", "stop"]
        assert "".join(e["text"] for e in events) == "I'm listening! Tell me more."
        assert len(packets) == 4
        assert all(p.startswith(prefix) and len(p) == len(prefix) + 1920 and any(p) for p in packets)
        assert session.append_audio.await_count == 2
        session.append_audio.assert_awaited_with(pcm)
        assert device.state == "idle"
    assert session.closed and not client.app.state.registry.is_online(DEVICE)
    turns = {row.role: row for row in rows(client, ConversationTurn)}
    assert turns["child"].duration_seconds == pytest.approx(0.12)
    assert turns["agent"].duration_seconds == pytest.approx(0.24)


def test_text_debug_and_padded_last_frame(client):
    with client.websocket_connect("/ws/device") as ws:
        hello(ws, {**AUDIO, "frame_duration": 100})
        ws.send_json(TEXT)
        events, packets = playback(ws)
        assert events[0]["state"] == "start"
        assert [len(p) for p in packets] == [3200, 3200, 3200]
        assert any(packets[-1][:1280]) and packets[-1][1280:] == bytes(1920)
    child, = [row for row in rows(client, ConversationTurn) if row.role == "child"]
    assert child.transcript == TEXT["text"]


def test_abort_drops_partial_and_late_audio_then_allows_next_turn(client, monkeypatch):
    async def scripted_speech(self, turn_id):
        if turn_id == 1:
            self._queue.put_nowait(AudioDelta(b"\x11\x00" * 1200, 1))
            self._queue.put_nowait(TranscriptDelta("First", 1))
            await asyncio.Event().wait()
        else:
            self._queue.put_nowait(AudioDelta(b"\x33\x00" * 960, 1))
            self._queue.put_nowait(AudioDelta(b"\x22\x00" * 960, 2))
            self._queue.put_nowait(ResponseDone(2))

    monkeypatch.setattr(MockRealtimeSession, "_speak", scripted_speech)
    with client.websocket_connect("/ws/device") as ws:
        hello(ws)
        device, = client.app.state.registry.list_online()
        session = device.bridge.session
        session.cancel_response = AsyncMock(wraps=session.cancel_response)
        ws.send_json(TEXT)
        assert ws.receive_json()["state"] == "start"
        assert ws.receive_bytes() == b"\x11\x00" * 960
        assert ws.receive_json()["text"] == "First"
        assert device.state == "speaking"
        ws.send_json(ABORT)
        assert ws.receive_json() == {"type": "tts", "state": "stop", "text": ""}
        session.cancel_response.assert_awaited_once()
        ws.send_json(TEXT)
        _, packets = playback(ws)
        assert packets == [b"\x22\x00" * 960]


def test_abort_mid_recording_clears_upstream(client):
    with client.websocket_connect("/ws/device") as ws:
        hello(ws)
        device, = client.app.state.registry.list_online()
        session = device.bridge.session
        session.clear_input_audio = AsyncMock(wraps=session.clear_input_audio)
        ws.send_json(START)
        ws.send_bytes(bytes(1920))
        ws.send_json(ABORT)
        ws.send_json(START)
        ws.send_bytes(b"\x01\x02" * 320)  # the second utterance must be audible
        ws.send_json(STOP)
        assert ws.receive_json()["type"] == "stt"
        playback(ws)
        session.clear_input_audio.assert_awaited_once()
    child, = [row for row in rows(client, ConversationTurn) if row.role == "child"]
    assert child.duration_seconds == pytest.approx(0.02)


@pytest.mark.parametrize("reason", ["curfew", "daily_limit", "safety", "idle_timeout"])
def test_blocked_and_cleaned_up(client, reason):
    state = client.app.state
    if reason == "curfew":
        state.now = lambda: NOON.replace(hour=23)
    elif reason == "daily_limit":
        edit(client, used_seconds_today=1800)
    elif reason == "idle_timeout":
        state.config.idle_timeout_seconds = 0.15
    state.provider.connect = AsyncMock(wraps=state.provider.connect)
    with client.websocket_connect("/ws/device") as ws:
        ws.send_json(HELLO)
        if reason in ("safety", "idle_timeout"):
            assert ws.receive_json()["type"] == "hello"
            if reason == "safety":
                ws.send_json({"type": "text_debug", "text": "Tell me your home address."})
        blocked = ws.receive_json()
        if reason in ("curfew", "daily_limit"):
            state.provider.connect.assert_not_called()
        assert blocked["type"] == "blocked" and blocked["reason"] == reason and blocked["message"]
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
        assert not state.registry.is_online(DEVICE)
    event, = rows(client, SafetyEvent)
    assert event.event_type == ("safety_input" if reason == "safety" else reason)
    assert not rows(client, ConversationTurn)


@pytest.mark.parametrize("invalid", [
    START, {**HELLO, "device_id": " "}, {**HELLO, "transport": "udp"}, {**HELLO, "version": 2},
    *[{**HELLO, "audio_params": {**AUDIO, **params}} for params in [
        {"sample_rate": 8000}, {"channels": 2}, {"format": "mp3"}, {"frame_duration": 0},
        {"format": "opus", "frame_duration": 30},
    ]],
])
def test_invalid_handshake(client, invalid):
    with client.websocket_connect("/ws/device") as ws:
        ws.send_json(invalid)
        assert ws.receive_json()["type"] == "error"
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 1008
    assert not rows(client, DeviceProfile)


def test_missing_opus_returns_actionable_error(client, monkeypatch):
    monkeypatch.setattr(codec, "import_module", Mock(side_effect=OSError))
    with client.websocket_connect("/ws/device") as ws:
        ws.send_json({**HELLO, "audio_params": {**AUDIO, "format": "opus"}})
        error = ws.receive_json()
        assert error["type"] == "error" and "libopus" in error["message"] and "pcm" in error["message"]


def test_real_lifespan_without_key_does_not_expose_credentials(tmp_path):
    config = Settings(_env_file=None, mock_mode=False, realtime_api_key="",
                      database_url=f"sqlite+aiosqlite:///{tmp_path.as_posix()}/real.db")
    with LoopbackClient(create_app(config, now=lambda: NOON)) as client:
        assert isinstance(client.app.state.provider, OpenAIRealtimeProvider)
        with client.websocket_connect("/ws/device") as ws:
            ws.send_json(HELLO)
            assert ws.receive_json() == {"type": "error", "message": "Realtime session unavailable"}
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == 1011
        assert not client.app.state.registry.list_online()


@pytest.mark.asyncio
async def test_real_clear_input_wire_event():
    socket = AsyncMock()
    session = OpenAIRealtimeSession(socket, qwen=False)
    await session.clear_input_audio()
    assert json.loads(socket.send.await_args.args[0])["type"] == "input_audio_buffer.clear"


def test_cli_smoke_against_gateway(client, capsys):
    with client.websocket_connect("/ws/device") as ws:
        class ToySocket:
            async def send(self, data):
                if isinstance(data, bytes):
                    ws.send_bytes(data)
                else:
                    ws.send_text(data)

            async def recv(self):
                message = ws.receive()
                assert message["type"] == "websocket.send"
                return message.get("text", message.get("bytes"))

        async def check():
            toy = ToySocket()
            await cli.handshake(toy, DEVICE)
            await cli.smoke(toy)

        asyncio.run(check())
    assert "Smoke passed" in capsys.readouterr().out
    assert len(rows(client, ConversationTurn)) == 4


def test_factory_gates_cascade_and_validates_settings(tmp_path):
    cfg = Settings(_env_file=None, mock_mode=True)
    assert cfg.voice_pipeline_mode == "realtime" and cfg.child_vad_silence_ms == 2200
    assert cfg.highlight_retention_days == 30 and not cfg.webhook_url
    assert isinstance(create_voice_provider(cfg), MockRealtimeProvider)
    cfg.mock_mode = False
    assert isinstance(create_voice_provider(cfg), OpenAIRealtimeProvider)
    for invalid in (dict(voice_pipeline_mode="local"), dict(child_vad_silence_ms=199),
                    dict(child_vad_silence_ms=6001), dict(highlight_retention_days=0),
                    dict(highlight_dir="static/clips"), dict(highlight_dir="."),
                    dict(webhook_url="file:///private"), dict(public_base_url="javascript:alert(1)")):
        with pytest.raises(ValueError):
            Settings(_env_file=None, **invalid)
    cfg.voice_pipeline_mode = "cloud_cascade"
    with pytest.raises(NotImplementedError, match="cloud_cascade pipeline is reserved for V1.1"):
        with LoopbackClient(create_app(cfg)):
            pytest.fail("reserved pipeline must fail at startup")


@pytest.mark.parametrize("device_id", ["..", ".", "space here", "a/b", "a\\b", "a#b", "a?b", "\x00", "a" * 129])
def test_reject_unsafe_device_paths(client, device_id):
    with client.websocket_connect("/ws/device") as ws:
        ws.send_json({**HELLO, "device_id": device_id})
        assert ws.receive_json()["type"] == "error"
    assert not rows(client, DeviceProfile)


@pytest.mark.parametrize("sample", [b"\x00\x00", b"\x03\x00"])
def test_silence_never_produces_conversation(client, sample):
    with client.websocket_connect("/ws/device") as ws:
        hello(ws)
        bridge = client.app.state.registry.get_online(DEVICE).bridge
        for mode in ("manual", "auto"):
            ws.send_json({**START, "mode": mode})
            ws.send_bytes(sample * 48000)
            ws.send_json(STOP)
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong"}
            assert not bridge._input_audio
    assert not rows(client, ConversationTurn)
    assert not client.app.state.config.highlight_dir.exists()


def test_mock_auto_pause_and_mode_switch(client):
    with client.websocket_connect("/ws/device") as ws:
        hello(ws)
        bridge = client.app.state.registry.get_online(DEVICE).bridge
        ws.send_json({**START, "mode": "auto"})
        ws.send_bytes(b"\x33\x05" * 960)
        ws.send_bytes(bytes(1800 * 32))
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"} and bridge.session.silence_ms == 2200
        ws.send_bytes(b"\x33\x05" * 960)
        ws.send_bytes(bytes(2200 * 32))
        assert ws.receive_json()["type"] == "stt"
        ws.send_json(STOP)
        assert playback(ws)[1]
        ws.send_json(START)
        ws.send_bytes(b"\x22\x03" * 960)
        ws.send_bytes(bytes(2800 * 32))
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"} and bridge.session.silence_ms is None
        ws.send_json(STOP)
        assert ws.receive_json()["type"] == "stt"
        assert playback(ws)[1]
    assert len(rows(client, ConversationTurn)) == 4


def rpc_result(ws, request, result):
    ws.send_json({"type": "mcp", "payload": {"jsonrpc": "2.0", "id": request["id"], "result": result}})


def read_rpc(ws, method):
    frame = ws.receive_json()
    assert frame["type"] == "mcp" and frame["payload"]["jsonrpc"] == "2.0"
    request = frame["payload"]
    assert request["method"] == method and type(request["id"]) is int
    return request


def test_feedback_negotiation_tool_pages_and_late_milestone(client):
    with client.websocket_connect("/ws/device") as ws:
        ws.send_json({**HELLO, "features": {"mcp": True, "emotion": True}})
        assert ws.receive_json()["type"] == "hello"
        initialize = read_rpc(ws, "initialize")
        assert initialize["params"]["protocolVersion"] == "2024-11-05"
        rpc_result(ws, initialize, {"capabilities": {"tools": {}}})
        listing = read_rpc(ws, "tools/list")
        rpc_result(ws, listing, {"tools": [{"name": "other"}], "nextCursor": "next"})
        more = read_rpc(ws, "tools/list")
        assert more["params"] == {"cursor": "next"}
        rpc_result(ws, more, {"tools": [{"name": "self.led.set_mood"}]})
        ws.send_json(START)
        ws.send_bytes(b"\x01\x10" * 24000)
        ws.send_json(STOP)
        assert ws.receive_json()["type"] == "stt"
        assert ws.receive_json()["state"] == "start"
        assert ws.receive_json() == {"type": "llm", "emotion": "happy"}
        while True:
            msg = ws.receive()
            assert msg["type"] == "websocket.send"
            if "text" in msg:
                event = json.loads(msg["text"])
                assert event["type"] == "tts"
                if event["state"] == "stop":
                    break
        call = read_rpc(ws, "tools/call")
        assert call["params"] == {"name": "self.led.set_mood",
                                  "arguments": {"mood": "warm_happy", "duration_ms": 3000}}
        rpc_result(ws, call, {"content": []})
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"

    with client.websocket_connect("/ws/device") as ws:
        hello(ws)
        ws.send_json({"type": "text_debug", "text": "I like music."})
        assert playback(ws)[1]
        bridge = client.app.state.registry.get_online(DEVICE).bridge
        client.portal.call(bridge.wait_for_background)
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"  # old device tools cannot leak across reconnects


@pytest.mark.parametrize("features", [{"mcp": True}, {"emotion": 1, "mcp": "yes"}, None, {}])
def test_unsupported_or_untrusted_features_skip_feedback(client, features):
    with client.websocket_connect("/ws/device") as ws:
        ws.send_json({**HELLO, "features": features})
        assert ws.receive_json()["type"] == "hello"
        if features and features.get("mcp") is True:
            init = read_rpc(ws, "initialize")
            rpc_result(ws, init, {})
            listing = read_rpc(ws, "tools/list")
            rpc_result(ws, {"id": listing["id"] + 1}, {"tools": [{"name": "self.led.set_mood"}]})
            rpc_result(ws, listing, {"tools": [{"name": "other"}]})
        ws.send_json({"type": "text_debug", "text": "I like music."})
        assert playback(ws)[1]
        bridge = client.app.state.registry.get_online(DEVICE).bridge
        client.portal.call(bridge.wait_for_background)
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"


@pytest.mark.parametrize("fragment,expected", [("Oh! 抱抱你", "comforting"), ("I love that", "loving"),
                                                ("Really?", "curious"), ("Nice!", "happy"), ("", "neutral")])
def test_mood_mapping(fragment, expected):
    assert mood(fragment) == expected and mood(fragment, blocked=True) is None


def test_admin_assigned_practice_triggers_led_without_highlight(client):
    endpoint = "/api/admin/devices/" + DEVICE
    assert client.put(endpoint, json={}).is_success
    assert client.post(endpoint + "/notes", json={"expression": "train", "note": "ask gently"}).is_success
    with client.websocket_connect("/ws/device") as ws:
        ws.send_json({**HELLO, "features": {"mcp": True}})
        assert ws.receive_json()["type"] == "hello"
        rpc_result(ws, read_rpc(ws, "initialize"), {})
        rpc_result(ws, read_rpc(ws, "tools/list"), {"tools": [{"name": "self.led.set_mood"}]})
        ws.send_json({"type": "text_debug", "text": "Train"})
        assert playback(ws)[1]
        assert read_rpc(ws, "tools/call")["params"]["name"] == "self.led.set_mood"
        assert client.get(endpoint + "/highlights").json() == []
        note, = client.get(endpoint).json()["speaking_notes"]
        assert note["mastery_level"] == 1 and note["note"] == "ask gently"


@pytest.mark.asyncio
@pytest.mark.parametrize("auto,highlight,count", [(True, False, 48), (False, True, 30)])
async def test_cli_optional_turns(monkeypatch, auto, highlight, count):
    ws = AsyncMock()
    monkeypatch.setattr(cli.asyncio, "sleep", AsyncMock())
    await cli.send_audio(ws, auto=auto, highlight=highlight)
    frames = [call.args[0] for call in ws.send.await_args_list]
    assert json.loads(frames[0])["mode"] == ("auto" if auto else "manual")
    assert json.loads(frames[-1])["state"] == "stop"
    assert len(frames) == count + 2 and all(len(p) == 1920 for p in frames[1:-1])
    assert all(any(p) for p in frames[1:(31 if highlight else 11)])
    if auto:
        assert all(not any(p) for p in frames[11:-1])


CONTINUOUS = {**START, "mode": "auto", "continuous": True}


@pytest.mark.parametrize("silence_ms", [300, 500, 1000])
def test_continuous_threshold_is_scoped_to_current_listen(client, silence_ms):
    with client.websocket_connect("/ws/device") as ws:
        hello(ws)
        bridge = client.app.state.registry.get_online(DEVICE).bridge
        ws.send_json({**CONTINUOUS, "silence_duration_ms": silence_ms})
        for _ in range(2):
            ws.send_bytes(b"\x17\x06" * 960)
            assert ws.receive_json() == {"type": "vad", "state": "start"}
            ws.send_bytes(bytes((silence_ms - 1) * 32))
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong"}
            assert bridge.session.silence_ms == silence_ms
            ws.send_bytes(bytes(32))
            assert ws.receive_json() == {"type": "vad", "state": "stop"}
            assert ws.receive_json()["type"] == "stt"
            assert playback(ws)[1]
        for start, expected in ((CONTINUOUS, 2200), (START, None)):
            ws.send_json(start)
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong"}
            assert bridge.session.silence_ms == expected


@pytest.mark.parametrize("start, ms", [
    (CONTINUOUS, None), (CONTINUOUS, True), (CONTINUOUS, "1000"), (CONTINUOUS, 1000.0),
    (CONTINUOUS, 199), (CONTINUOUS, 6001), (START, 1000), ({**START, "mode": "auto"}, 1000),
])
def test_silence_override_requires_continuous_and_bounded_integer(client, start, ms):
    with client.websocket_connect("/ws/device") as ws:
        hello(ws)
        ws.send_json({**start, "silence_duration_ms": ms})
        assert ws.receive_json()["type"] == "error"


def test_continuous_turns_one_start_and_clean_manual_switch(client):
    with client.websocket_connect("/ws/device") as ws:
        sid = hello(ws)
        ws.send_json(CONTINUOUS)
        for _ in range(2):
            ws.send_bytes(b"\x17\x06" * 960)
            assert ws.receive_json() == {"type": "vad", "state": "start"}
            ws.send_bytes(bytes(1800 * 32))
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong"}
            ws.send_bytes(b"\x19\x04" * 960)
            ws.send_bytes(bytes(2200 * 32))
            assert ws.receive_json() == {"type": "vad", "state": "stop"}
            assert ws.receive_json()["type"] == "stt"
            assert playback(ws)[1]
            device = client.app.state.registry.get_online(DEVICE)
            assert device.session_id == sid and device.state == "listening"
        ws.send_json(STOP)
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}
        assert device.state == "idle" and device.bridge._pending_auto is None
        ws.send_json(START)
        ws.send_bytes(b"\x17\x06" * 960)
        ws.send_json(STOP)
        assert ws.receive_json()["type"] == "stt"
        assert playback(ws)[1]
        assert device.state == "idle" and device.bridge.session.silence_ms is None
    assert len(rows(client, ConversationTurn)) == 6


def test_continuous_interrupt_preserves_second_recording(client, monkeypatch):
    async def controlled(self, turn_id):
        if turn_id == 1:
            self._queue.put_nowait(AudioDelta(b"\x11\x03" * 1000, turn_id))
            await asyncio.Event().wait()
        self._queue.put_nowait(TranscriptDelta("New answer", turn_id))
        self._queue.put_nowait(AudioDelta(b"\x22\x05" * 960, turn_id))
        self._queue.put_nowait(ResponseDone(turn_id))

    monkeypatch.setattr(MockRealtimeSession, "_speak", controlled)
    with client.websocket_connect("/ws/device") as ws:
        hello(ws)
        bridge = client.app.state.registry.get_online(DEVICE).bridge
        ws.send_json(CONTINUOUS)
        ws.send_bytes(b"\x12\x03" * 960)
        assert ws.receive_json() == {"type": "vad", "state": "start"}
        ws.send_bytes(bytes(2200 * 32))
        assert ws.receive_json() == {"type": "vad", "state": "stop"}
        assert ws.receive_json()["type"] == "stt"
        assert ws.receive_json()["state"] == "start"
        assert ws.receive_bytes() == b"\x11\x03" * 960
        first_word = b"\x39\x08" * 960
        ws.send_bytes(first_word)
        assert ws.receive_json() == {"type": "tts", "state": "stop", "discard_audio": True, "text": ""}
        assert ws.receive_json() == {"type": "vad", "state": "start"}
        assert bridge._input_audio == first_word
        ws.send_bytes(bytes(2200 * 32))
        assert ws.receive_json() == {"type": "vad", "state": "stop"}
        assert ws.receive_json()["type"] == "stt"
        events, packets = playback(ws)
        assert events[1]["text"] == "New answer" and packets == [b"\x22\x05" * 960]
        ws.send_json(ABORT)
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}
        assert bridge._pending_auto is None
    assert [turn.transcript for turn in rows(client, ConversationTurn) if turn.role == "agent"] == ["New answer"]


@pytest.mark.parametrize("start", [{**START, "continuous": True}, {**CONTINUOUS, "continuous": "yes"}])
def test_continuous_requires_auto_and_explicit_boolean(client, start):
    with client.websocket_connect("/ws/device") as ws:
        hello(ws)
        ws.send_json(start)
        assert ws.receive_json()["type"] == "error"


def test_continuous_frames_during_idle_shutdown_receive_block_not_error(client, monkeypatch):
    # Hold the upstream close open so a real gateway request arrives mid-shutdown.
    closing = threading.Event()
    release = asyncio.Event()
    original = MockRealtimeSession.close

    async def delayed_close(self):
        closing.set()
        await asyncio.wait_for(release.wait(), 3)
        await original(self)

    monkeypatch.setattr(MockRealtimeSession, "close", delayed_close)
    client.app.state.config.idle_timeout_seconds = 0.2
    with client.websocket_connect("/ws/device") as ws:
        hello(ws)
        ws.send_json(CONTINUOUS)
        ws.send_bytes(bytes(1920))
        assert closing.wait(3)
        ws.send_bytes(bytes(1920))
        ws.send_bytes(bytes(1920))
        client.portal.call(release.set)
        blocked = ws.receive_json()
        assert blocked["type"] == "blocked" and blocked["reason"] == "idle_timeout"
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert not rows(client, ConversationTurn)
    assert [r.event_type for r in rows(client, SafetyEvent)] == ["idle_timeout"]
