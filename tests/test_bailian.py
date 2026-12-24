"""Exercise the real provider and OpenAI SDK against local, deterministic peers."""

import asyncio
import base64
import json
import secrets
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from tests.local_client import LoopbackClient
from openai import AsyncOpenAI
from pydantic import ValidationError
from websockets.asyncio.server import serve

from app import check_bailian
from app.config import Settings
from app.core import memory_extractor
from app.main import create_app
from app.realtime import openai_realtime
from app.realtime.base import AudioDelta, ResponseDone, TranscriptDelta, UserTranscript, create_voice_provider
from app.realtime.openai_realtime import OpenAIRealtimeSession

HOST = "llm-demo.cn-beijing.maas.aliyuncs.com"


@pytest.fixture
def cfg():
    return Settings(_env_file=None, mock_mode=False, dashscope_api_host=HOST,
                    dashscope_api_key=secrets.token_hex())


def test_shared_credential_and_dedicated_overrides(cfg):
    assert check_bailian.issues(cfg) == []
    key = cfg.dashscope_api_key.get_secret_value()
    assert key and key == cfg.realtime_key() == cfg.memory_key()
    assert key not in repr(cfg)
    assert cfg.realtime_ws_url == f"wss://{HOST}/api-ws/v1/realtime"
    assert cfg.memory_llm_base_url == f"https://{HOST}/compatible-mode/v1"
    assert (cfg.realtime_model, cfg.realtime_voice) == ("qwen3.8-omni-flash-realtime", "Tina")
    assert cfg.memory_llm_model == "qwen3.6-flash"
    split = Settings(_env_file=None, mock_mode=False, dashscope_api_host=HOST,
                     dashscope_api_key=key, realtime_api_key="voice", memory_llm_api_key="text")
    assert (split.realtime_key(), split.memory_key()) == ("voice", "text")
    assert not check_bailian.issues(split)


def test_check_cli_connects_only_on_explicit_live_with_valid_settings(cfg, monkeypatch, capsys):
    probe = AsyncMock(return_value=True)
    monkeypatch.setattr(check_bailian, "settings", cfg)
    monkeypatch.setattr(check_bailian, "probe", probe)
    monkeypatch.setattr("sys.argv", ["app.check_bailian"])
    check_bailian.main()
    probe.assert_not_called()
    monkeypatch.setattr("sys.argv", ["app.check_bailian", "--live"])
    cfg.mock_mode = True
    with pytest.raises(SystemExit) as exc:
        check_bailian.main()
    assert exc.value.code == 1
    probe.assert_not_called()
    cfg.mock_mode = False
    check_bailian.main()
    probe.assert_awaited_once_with(cfg)
    output = capsys.readouterr().out
    assert "MOCK_MODE" in output and "本地配置检查通过" in output
    assert cfg.realtime_key() not in output


def test_check_catches_swapped_models_and_blank_voice(cfg):
    cfg.memory_llm_model = cfg.realtime_model
    cfg.realtime_model = "qwen3.8-omni-flash"
    cfg.realtime_voice = " "
    errors = " ".join(check_bailian.issues(cfg))
    assert all(key in errors for key in ("REALTIME_MODEL", "REALTIME_VOICE", "MEMORY_LLM_MODEL"))


def test_config_file_and_blank_credentials(tmp_path):
    host = "llm-example.ap-southeast-1.maas.aliyuncs.com"
    path = tmp_path / ".env"
    path.write_text(f"MOCK_MODE=false\nDASHSCOPE_API_HOST={host}\nDASHSCOPE_API_KEY=local-demo\n")
    # The project fixture blanks any real ambient credentials.
    with pytest.MonkeyPatch.context() as patch:
        for key in ("DASHSCOPE_API_HOST", "DASHSCOPE_API_KEY", "MOCK_MODE"):
            patch.delenv(key, raising=False)
        actual = Settings(_env_file=path)
    assert actual.memory_key() == actual.realtime_key() == "local-demo"
    assert host in actual.memory_llm_base_url and not check_bailian.issues(actual)
    assert check_bailian.issues(Settings(_env_file=None, mock_mode=True))


@pytest.mark.parametrize("bad", ["https://" + HOST, HOST + "/api", HOST + ".bad.test",
                                  "trial.cn-beijing.maas.aliyuncs.com", "wrong.test", "a@" + HOST])
def test_reject_malformed_or_shared_domains(bad):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, dashscope_api_host=bad)


@pytest.mark.parametrize("ws,base", [
    ("wss://api.openai.com/v1/realtime", "https://api.openai.com/v1"),
    (f"ws://{HOST}/api-ws/v1/realtime", f"http://{HOST}/compatible-mode/v1"),
    (f"wss://{HOST}@other.test/x", f"https://{HOST}.other.test/y"),
])
def test_no_implicit_key_on_custom_or_insecure_overrides(ws, base):
    config = Settings(_env_file=None, mock_mode=False, dashscope_api_host=HOST,
                      dashscope_api_key="workspace-only", realtime_ws_url=ws, memory_llm_base_url=base)
    assert not config.realtime_key() and not config.memory_key()
    assert check_bailian.issues(config)


@pytest.mark.asyncio
async def test_shared_domain_rejected_before_connect(monkeypatch):
    connect = AsyncMock()
    monkeypatch.setattr(openai_realtime, "connect", connect)
    config = Settings(_env_file=None, mock_mode=False, realtime_api_key="test-only")
    with pytest.raises(ValueError, match="DASHSCOPE_API_HOST"):
        await create_voice_provider(config).connect(config.realtime_model)
    connect.assert_not_called()


@pytest.mark.asyncio
async def test_omni38_wire_local_websocket(cfg, monkeypatch):
    journal = []
    payload = b"\x10\x01" * 960
    auth = []

    async def peer(ws):
        auth.append(ws.request.headers.get("Authorization"))
        await ws.send(json.dumps({"type": "session.created"}))
        async for raw in ws:
            message = json.loads(raw)
            journal.append(message)
            kind = message["type"]
            if kind == "session.update":
                await ws.send(json.dumps({"type": "session.updated", "session": message["session"]}))
            if kind == "input_audio_buffer.commit":
                await ws.send(json.dumps({"type": "input_audio_buffer.committed", "item_id": "child-4"}))
            if kind == "response.create":
                for event in (
                    {"type": "response.created", "response": {"id": "r4"}},
                    {"type": "response.audio_transcript.delta", "response_id": "r4", "delta": "Hi!"},
                    {"type": "response.audio.delta", "response_id": "r4",
                     "delta": base64.b64encode(b"\x10\x01" * 1440).decode()},
                    {"type": "response.done", "response": {"id": "r4", "status": "completed"}},
                    {"type": "conversation.item.input_audio_transcription.completed",
                     "item_id": "child-4", "transcript": "Hi"},
                ):
                    await ws.send(json.dumps(event))
                return

    original = openai_realtime.connect
    async with serve(peer, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]

        async def redirect(uri, **kwargs):
            assert uri == f"wss://{HOST}/api-ws/v1/realtime?model=qwen3.8-omni-flash-realtime"
            return await original(f"ws://127.0.0.1:{port}/", **kwargs)

        monkeypatch.setattr(openai_realtime, "connect", redirect)
        async with asyncio.timeout(5):
            session = await create_voice_provider(cfg).connect(cfg.realtime_model)
            try:
                await session.update_session("Talk gently", cfg.realtime_voice)
                await session.update_session("New instructions", cfg.realtime_voice, 2200)
                await session.update_session("New instructions", cfg.realtime_voice)
                await session.append_audio(payload)
                await session.commit_audio(4)
                await session.create_response(4)
                # No reader running yet, so committed cannot have been processed.
                assert 4 in session._deferred
                events = [event async for event in session.events()]
            finally:
                await session.close()

    assert auth == ["Bearer " + cfg.realtime_key()]
    assert [m["type"] for m in journal] == ["session.update"] * 3 + [
        "input_audio_buffer.append", "input_audio_buffer.commit", "response.create",
    ]
    initial = journal[0]["session"]
    assert initial["audio"]["input"]["format"] == {
        "type": "pcm", "sample_rate": 16000, "channels": 1, "channel_layout": "mono",
        "sample_format": "s16le", "packing": "interleaved",
    }
    assert initial["audio"]["output"] == {"voice": "Tina", "format": {"type": "pcm", "sample_rate": 24000}}
    assert initial["turn_detection"] is None and "voice" not in initial
    assert initial["input_audio_transcription"] == {"model": "qwen3-asr-flash-realtime"}
    assert journal[1]["session"] == {"instructions": "New instructions",
                                     "turn_detection": {"type": "server_vad", "silence_duration_ms": 2200}}
    assert journal[2]["session"]["turn_detection"] is None
    assert base64.b64decode(journal[3]["audio"]) == payload
    assert events == [TranscriptDelta("Hi!", 4), AudioDelta(payload, 4), ResponseDone(4), UserTranscript("Hi", 4)]


@pytest.mark.asyncio
@pytest.mark.parametrize("negotiated", [16000, 24000, 8000])
async def test_qwen35_requests_device_rate_and_honors_negotiated_pcm(negotiated):
    socket = AsyncMock()
    audio = {"output": {"format": {"type": "pcm", "sample_rate": negotiated}}}
    socket.recv.side_effect = [
        '{"type":"session.created"}',
        json.dumps({"type": "session.updated", "session": {"audio": audio}}),
    ]
    session = OpenAIRealtimeSession(socket, qwen=True, model="qwen3.5-omni-flash-realtime")
    if negotiated == 8000:
        with pytest.raises(RuntimeError, match="sample rate"):
            await session.update_session("Hi", "Tina")
        return
    await session.update_session("Hi", "Tina")
    initial = json.loads(socket.send.await_args.args[0])["session"]
    assert initial["audio"]["output"]["format"] == {"type": "pcm", "sample_rate": 16000}
    await session.update_session("Hi", "Tina", 500)
    assert "audio" not in json.loads(socket.send.await_args.args[0])["session"]
    session.arm_auto_turn(1, continuous=True)
    session._decode({"type": "input_audio_buffer.committed", "item_id": "u1"})
    session._decode({"type": "response.created", "response": {"id": "r1"}})
    raw = b"\x41\x02" * (negotiated // 50)
    event = session._decode({"type": "response.audio.delta", "response_id": "r1",
                             "delta": base64.b64encode(raw).decode()})
    assert event == AudioDelta(b"\x41\x02" * 320, 1)


def test_native_pcm_does_not_copy_or_accept_partial_samples():
    converter = openai_realtime._PCMRate(16000, 16000)
    pcm = bytes(range(256)) * 2
    assert converter.convert(pcm) is pcm
    with pytest.raises(ValueError):
        converter.convert(b"\x01")


@pytest.mark.asyncio
async def test_abort_while_waiting_for_commit_and_35_voice():
    socket = AsyncMock()
    socket.recv.side_effect = ['{"type":"session.created"}', '{"type":"session.updated"}']
    socket.__aiter__.return_value = ['{"type":"input_audio_buffer.committed","item_id":"old"}']
    session = OpenAIRealtimeSession(socket, qwen=True, model="qwen3.5-omni-flash-realtime")
    await session.update_session("Hello", "Tina")
    await session.commit_audio(1)
    await session.create_response(1)
    await session.cancel_response()
    assert not [event async for event in session.events()]
    sent = [json.loads(c.args[0]) for c in socket.send.await_args_list]
    assert sent[0]["session"]["voice"] == "Tina"
    assert [m["type"] for m in sent] == ["session.update", "input_audio_buffer.commit"]


@pytest.mark.asyncio
@pytest.mark.parametrize("after_created", [False, True])
async def test_provider_rejects_bad_setup_without_echoing_secrets(cfg, monkeypatch, capsys, after_created):
    socket = AsyncMock()
    created = ['{"type":"session.created"}'] if after_created else []
    socket.recv.side_effect = created + [json.dumps({"type": "error", "error": {"message": cfg.realtime_key()}})]
    monkeypatch.setattr(openai_realtime, "connect", AsyncMock(return_value=socket))
    analyze = AsyncMock(side_effect=RuntimeError(cfg.memory_key()))
    monkeypatch.setattr(check_bailian, "analyze", analyze)
    assert not await check_bailian.probe(cfg)
    assert cfg.realtime_key() not in capsys.readouterr().out
    assert socket.send.await_count == int(after_created)
    socket.close.assert_awaited_once()
    analyze.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("bailian", [True, False])
async def test_serialized_slow_request_and_schema(cfg, bailian, monkeypatch):
    if not bailian:
        cfg = Settings(_env_file=None, mock_mode=False, memory_llm_api_key="other",
                       memory_llm_base_url="https://other.test/v1", memory_llm_model="other-model")
    requests = []

    def http(request):
        requests.append(request)
        result = {"memories": [], "notes": [], "practiced_note_ids": [], "followed_up_memory_ids": [],
                  "highlight_eval": {"is_highlight": True, "score": 81, "score_reason": "short",
                                     "parent_comment": "表达了喜好。"}}
        return httpx.Response(200, json={
            "id": "chat-1", "object": "chat.completion", "created": 123456, "model": cfg.memory_llm_model,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": json.dumps(result)}}],
        })

    def sdk(**kwargs):
        return AsyncOpenAI(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(http)))

    monkeypatch.setattr(memory_extractor, "AsyncOpenAI", sdk)
    result = await memory_extractor.analyze("I like trains.", "Me too!", cfg,
                                            {"open_memories": [], "due_notes": []})
    assert result.highlight_eval.score == 81
    req, = requests
    assert req.headers["authorization"] == "Bearer " + cfg.memory_key()
    assert str(req.url) == cfg.memory_llm_base_url + "/chat/completions"
    body = json.loads(req.content)
    assert body["model"] == cfg.memory_llm_model
    assert body["response_format"] == {"type": "json_object"} and "JSON" in body["messages"][0]["content"]
    if bailian:
        assert body["enable_thinking"] is False and body["temperature"] == 0.1
        assert 'follow_up_status="none"' in body["messages"][0]["content"]
    else:
        assert "enable_thinking" not in body and "temperature" not in body


def test_pc_device_via_gateway_to_both_models_and_admin(cfg, tmp_path, monkeypatch):
    """Full non-Mock application path. Only replace the two remote transports."""
    cfg.database_url = f"sqlite+aiosqlite:///{tmp_path.as_posix()}/pc.db"
    cfg.idle_timeout_seconds = 5
    outbound = []
    slow_requests = []
    pcm = bytes([17, 2]) * 960

    class Upstream:
        def __init__(self):
            self.queue = asyncio.Queue()
            self.queue.put_nowait({"type": "session.created"})

        async def recv(self):
            return json.dumps(await self.queue.get())

        async def send(self, raw):
            message = json.loads(raw)
            kind = message["type"]
            outbound.append(kind)
            if kind == "session.update":
                self.queue.put_nowait({"type": "session.updated", "session": message["session"]})
            elif kind == "input_audio_buffer.append":
                assert base64.b64decode(message["audio"]) == pcm
            elif kind == "input_audio_buffer.commit":
                self.queue.put_nowait({"type": "input_audio_buffer.committed", "item_id": "u1"})
            elif kind == "response.create":
                for event in (
                    {"type": "response.created", "response": {"id": "answer"}},
                    {"type": "conversation.item.input_audio_transcription.completed", "item_id": "u1",
                     "transcript": "I like trains."},
                    {"type": "response.audio_transcript.delta", "response_id": "answer", "delta": "Me too!"},
                    {"type": "response.audio.delta", "response_id": "answer",
                     "delta": base64.b64encode(bytes([17, 2]) * 1440).decode()},
                    {"type": "response.done", "response": {"id": "answer", "status": "completed"}},
                ):
                    self.queue.put_nowait(event)

        async def __aiter__(self):
            while True:
                yield await self.recv()

        async def close(self):
            pass

    def respond(request):
        slow_requests.append(json.loads(request.content))
        result = {"memories": [{"category": "interest", "content": "trains", "follow_up_status": "none",
                                "follow_up_hint": ""}],
                  "notes": [], "practiced_note_ids": [], "followed_up_memory_ids": [],
                  "highlight_eval": {"is_highlight": True, "score": 85, "score_reason": "sample",
                                     "parent_comment": "孩子说了自己喜欢什么。"}}
        return httpx.Response(200, json={
            "id": "demo", "object": "chat.completion", "created": 123456, "model": cfg.memory_llm_model,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": json.dumps(result)}}],
        })

    def sdk(**kwargs):
        return AsyncOpenAI(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))

    monkeypatch.setattr(openai_realtime, "connect", AsyncMock(return_value=Upstream()))
    monkeypatch.setattr(memory_extractor, "AsyncOpenAI", sdk)
    with LoopbackClient(create_app(cfg, now=lambda: datetime(2026, 12, 21, 11))) as client:
        with client.websocket_connect("/ws/device") as ws:
            ws.send_json({"type": "hello", "version": 1, "transport": "websocket",
                          "device_id": "pc-mic-001", "audio_params": {"format": "pcm"}})
            assert ws.receive_json()["type"] == "hello"
            ws.send_json({"type": "listen", "state": "start", "mode": "manual"})
            for _ in range(30):
                ws.send_bytes(pcm)
            ws.send_json({"type": "listen", "state": "stop"})
            assert ws.receive_json() == {"type": "stt", "text": "I like trains."}
            assert ws.receive_json()["state"] == "start"
            assert ws.receive_json()["text"] == "Me too!"
            assert ws.receive_bytes() == pcm
            assert ws.receive_json()["state"] == "stop"
        assert outbound.count("response.create") == 1 and outbound.count("input_audio_buffer.append") == 30
        request, = slow_requests
        assert request["enable_thinking"] is False and request["model"] == "qwen3.6-flash"
        evidence = json.loads(request["messages"][-1]["content"])
        assert evidence["child_transcript"] == "I like trains." and evidence["agent_transcript"] == "Me too!"
        detail = client.get("/api/admin/devices/pc-mic-001").json()
        assert detail["memories"][0]["content"] == "trains"
        clip, = client.get("/api/admin/devices/pc-mic-001/highlights").json()
        assert clip["score"] == 85 and clip["duration_seconds"] == 1.8
        assert client.get(clip["audio_url"]).content[44:] == pcm * 30


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", ["corrected", "invalid-again", "bad-score"])
async def test_real_follow_up_conflict_requires_fresh_valid_result(cfg, monkeypatch, caplog, retry):
    """A spoken preference must never be persisted as an open future event."""
    client = AsyncMock()
    client.__aenter__.return_value = client
    create = client.chat.completions.create
    monkeypatch.setattr(memory_extractor, "AsyncOpenAI", lambda **kwargs: client)

    def reply(status, score=80):
        result = {
            "memories": [{"category": "interest", "content": "Likes trains", "follow_up_status": status,
                          "follow_up_hint": "discard-this-response" if status == "open" else ""}],
            "notes": [], "practiced_note_ids": [], "followed_up_memory_ids": [],
            "highlight_eval": {"is_highlight": True, "score": score, "score_reason": "", "parent_comment": ""},
        }
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(result)))])

    create.side_effect = ([reply("none", 101)] if retry == "bad-score" else
                          [reply("open"), reply("none" if retry == "corrected" else "open")])
    pending = memory_extractor.analyze("I like trains.", "What color is your train?", cfg,
                                       {"open_memories": [], "due_notes": []})
    if retry == "corrected":
        result = await pending
        assert result.memories[0].follow_up_status == "none" and not result.memories[0].follow_up_hint
    else:
        with pytest.raises(ValidationError):
            await pending
    assert create.await_count == (1 if retry == "bad-score" else 2)
    if create.await_count == 2:
        first, second = [call.kwargs["messages"] for call in create.await_args_list]
        assert first[0] != second[0] and first[1] == second[1]
        assert "discard-this-response" not in str(second)
    assert "discard-this-response" not in caplog.text and "I like trains" not in caplog.text
