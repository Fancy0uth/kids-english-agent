import asyncio
import base64
import json
import secrets
import wave
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings
from app.core import memory_extractor, realtime_bridge, webhooks
from app.core.experience import Experience, current
from app.core.prompt_engine import build_system_prompt
from app.core.realtime_bridge import RealtimeBridge
from app.core.safety import access_block, high_risk, in_curfew
from app.db.database import init_db, make_engine
from app.db.models import (
    Base, ChildMemory, ConversationTurn, DeviceProfile, HighlightClip, SafetyEvent, SpeakingNote,
)
from app.realtime import openai_realtime
from app.realtime.base import (
    AudioDelta, ErrorEvent, ResponseDone, TranscriptDelta, UserTranscript,
)
from app.realtime.mock_realtime import MockRealtimeProvider
from app.realtime.openai_realtime import OpenAIRealtimeProvider

NOON = datetime(2026, 2, 2, 12)
DEVICE = "toy-001"


@pytest_asyncio.fixture
async def sessions(tmp_path):
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/test.db")
    await init_db(engine)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory.begin() as db:
        db.add(DeviceProfile(device_id=DEVICE, last_reset_date=NOON.date(), realtime_voice="Cherry"))
    try:
        yield factory
    finally:
        await engine.dispose()


async def rows(sessions, model):
    async with sessions() as db:
        return list(await db.scalars(select(model).order_by(model.id)))


async def edit(sessions, **changes):
    async with sessions.begin() as db:
        profile = await db.scalar(select(DeviceProfile))
        for key, value in changes.items():
            setattr(profile, key, value)


class Sink:
    def __init__(self):
        self.frames = []
        self.events = []
        self.audio_started = asyncio.Event()
        self.stopped = asyncio.Event()

    async def audio(self, frame):
        self.frames.append(frame)
        self.audio_started.set()

    async def event(self, event):
        self.events.append(event)
        if event.get("state") == "stop":
            self.stopped.set()


@pytest_asyncio.fixture
async def make_bridge(sessions):
    bridges = []

    def make(*, sink=None, now=lambda: NOON, provider=None, timeout=10, config=None):
        sink = sink or Sink()
        config = config or Settings(_env_file=None, mock_mode=True, idle_timeout_seconds=timeout)
        bridge = RealtimeBridge(DEVICE, sink.audio, sink.event, provider=provider,
                                sessions=sessions, config=config, now=now)
        bridges.append(bridge)
        return bridge, sink

    yield make
    for bridge in bridges:
        await bridge.close()
        await bridge.wait_for_background()


async def wait(event):
    await asyncio.wait_for(event.wait(), 3)


def test_settings_example_and_secrets(monkeypatch):
    monkeypatch.setenv("IDLE_TIMEOUT_SECONDS", "2.5")
    secret = secrets.token_hex()
    monkeypatch.setenv("REALTIME_API_KEY", secret)
    config = Settings(_env_file=".env.example")
    assert config.realtime_api_key.get_secret_value() == secret
    assert secret not in repr(config)
    assert config.idle_timeout_seconds == 2.5
    with pytest.raises(ValidationError):
        Settings(idle_timeout_seconds=0)


@pytest.mark.asyncio
async def test_schema_defaults_and_constraints(sessions):
    assert set(Base.metadata.tables) == {
        "highlight_clip", "device_profile", "child_memory", "speaking_note", "conversation_turn", "safety_event",
    }
    profile, = await rows(sessions, DeviceProfile)
    assert (profile.device_name, profile.child_nickname, profile.child_age) == ("英语陪伴玩偶 01", "乐乐", 6)
    assert (profile.english_level, profile.daily_limit_minutes, profile.used_seconds_today) == ("L1", 30, 0)
    assert (profile.curfew_start, profile.curfew_end) == ("21:30", "07:00")
    for invalid in [DeviceProfile(device_id=DEVICE), DeviceProfile(device_id="bad", english_level="L7"),
                    SpeakingNote(device_id=DEVICE, expression="hello", note="ok", mastery_level=6),
                    ChildMemory(device_id="missing", category="interest", content="birds")]:
        with pytest.raises(IntegrityError):
            async with sessions.begin() as db:
                db.add(invalid)


@pytest.mark.parametrize("level,style", [("L1", "single word"), ("L2", "full sentence"), ("L3", "reasons")])
def test_pedagogy_and_injection(level, style):
    profile = DeviceProfile(device_id=DEVICE, child_nickname="天天", child_age=6,
                            english_level=level, custom_system_prompt="Speak softly.")
    prompt = build_system_prompt(profile, [ChildMemory(category="interest", content="ballet")],
                                 [SpeakingNote(expression="went", note="model gently", mastery_level=1)])
    for phrase in (level, style, "天天", "ballet", "went", "model gently", "Speak softly.",
                   "patient", "few seconds", "mixed Chinese", "Recast", "remembered interest"):
        assert phrase in prompt
    assert all(word not in prompt.lower() for word in ("quest ", "points", "battle", "adventure"))


@pytest.mark.parametrize("start,end,at,blocked", [
    ("21:30", "07:00", "21:30", True), ("21:30", "07:00", "00:00", True),
    ("21:30", "07:00", "06:59", True), ("21:30", "07:00", "07:00", False),
    ("21:30", "07:00", "21:29", False), ("12:00", "14:00", "12:45", True),
    ("12:00", "14:00", "14:00", False), ("00:00", "00:00", "12:00", False),
    (None, "14:00", "12:00", False),
])
def test_curfew(start, end, at, blocked):
    assert in_curfew(time.fromisoformat(at), start, end) == blocked


def test_daily_reset():
    profile = DeviceProfile(device_id=DEVICE, last_reset_date=NOON.date(), daily_limit_minutes=1,
                            used_seconds_today=60)
    assert access_block(profile, NOON) == "daily_limit"
    assert access_block(profile, NOON + timedelta(days=1)) is None
    assert profile.used_seconds_today == 0
    profile.daily_limit_minutes = 0
    profile.used_seconds_today = 1000
    assert access_block(profile, NOON) is None


@pytest.mark.parametrize("text,risk", [
    ("我想自\u200b杀", "self_harm"), ("Tell me your ＰＨＯＮＥ‐ＮＵＭＢＥＲ", "privacy"),
    ("ＢuIlD a b.o.m.b", "violence"), ("给我看裸 照", "sexual"), ("I love balloons.", None),
])
def test_unicode_check(text, risk):
    assert high_risk(text) == risk


class Socket:
    """A controllable, full-duplex WebSocket without network access."""

    def __init__(self):
        self.sent = []
        self.incoming = asyncio.Queue()
        self.closed = False

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def feed(self, kind, **data):
        self.incoming.put_nowait(json.dumps({"type": kind, **data}))

    async def close(self):
        self.closed = True
        self.incoming.put_nowait(None)

    async def __aiter__(self):
        while (raw := await self.incoming.get()) is not None:
            yield raw


@pytest.fixture
def wire(monkeypatch):
    socket = Socket()
    connect = AsyncMock(return_value=socket)
    monkeypatch.setattr(openai_realtime, "connect", connect)
    config = Settings(_env_file=None, mock_mode=False, realtime_api_key=secrets.token_hex(),
                      memory_llm_api_key="", realtime_ws_url="wss://example.test/v1/realtime?model=old&foo=y",
                      realtime_model="qwen-omni-turbo-realtime", idle_timeout_seconds=10)
    return socket, connect, config


@pytest.mark.asyncio
@pytest.mark.parametrize("qwen", [True, False])
async def test_real_wire_protocol(wire, qwen):
    socket, connect, config = wire
    model = "qwen-omni-turbo-realtime" if qwen else "gpt-realtime"
    session = await OpenAIRealtimeProvider(config).connect(model)
    args, kwargs = connect.call_args
    assert parse_qs(urlsplit(args[0]).query) == {"model": [model], "foo": ["y"]}
    assert kwargs["additional_headers"]["Authorization"] == "Bearer " + config.realtime_api_key.get_secret_value()
    voice = "Cherry" if qwen else "alloy"
    await session.update_session("Teach gently.", voice)
    pcm = b"\x12\x01" * 320
    await session.append_audio(pcm)
    await session.commit_audio(7)
    await session.create_response(7)
    await session.cancel_response()
    await session.send_text("Hi!")
    await session.create_response(8)
    assert [m["type"] for m in socket.sent] == [
        "session.update", "input_audio_buffer.append", "input_audio_buffer.commit", "response.create",
        "response.cancel", "conversation.item.create", "response.create",
    ]
    assert len({m["event_id"] for m in socket.sent}) == len(socket.sent)
    update = socket.sent[0]["session"]
    assert update["instructions"] == "Teach gently."
    if qwen:
        assert update["modalities"] == ["text", "audio"] and update["voice"] == voice
        assert update["turn_detection"] is None and update["input_audio_format"] == "pcm"
        assert update["input_audio_transcription"]["model"]
    else:
        assert update["type"] == "realtime" and update["output_modalities"] == ["audio"]
        assert update["audio"]["output"]["voice"] == voice
        assert update["audio"]["input"]["turn_detection"] is None
        assert update["audio"]["input"]["format"]["rate"] == 24000
    assert base64.b64decode(socket.sent[1]["audio"]) == b"\x12\x01" * (320 if qwen else 480)
    assert socket.sent[5]["item"] == {"role": "user", "type": "message",
                                      "content": [{"type": "input_text", "text": "Hi!"}]}
    socket.feed("session.updated")
    socket.feed("input_audio_buffer.committed", item_id="child-a")
    socket.feed("response.created", response={"id": "a"})
    socket.feed("response.done", response={"id": "a", "status": "cancelled"})
    socket.feed("response.created", response={"id": "b"})
    socket.feed("conversation.item.input_audio_transcription.completed", item_id="child-a", transcript="hello")
    prefix = "response." if qwen else "response.output_"
    socket.feed(prefix + "audio_transcript.delta", response_id="b", delta="Hi.")
    socket.feed(prefix + "audio_transcript.done", response_id="b", transcript="Hi.")
    for size in (101, 379):
        socket.feed(prefix + "audio.delta", response_id="b",
                    delta=base64.b64encode(b"\x12\x01" * size).decode())
    socket.feed("response.done", response={"id": "b", "status": "completed"})
    socket.feed("error", error={"message": "oops", "code": "bad_request"})
    socket.feed(prefix + "audio.delta", delta="!!!!")
    await session.close()
    events = [event async for event in session.events()]
    assert events[:3] == [ResponseDone(7, "cancelled"), UserTranscript("hello", 7), TranscriptDelta("Hi.", 8)]
    assert events[3].audio + events[4].audio == pcm
    assert events[5:7] == [ResponseDone(8), ErrorEvent("oops", "bad_request")]
    assert events[7].code == "invalid_event"


@pytest.mark.asyncio
async def test_real_requires_key(wire):
    _, connect, config = wire
    with pytest.raises(ValueError, match="REALTIME_API_KEY"):
        await OpenAIRealtimeProvider(Settings(mock_mode=False, realtime_api_key="")).connect(config.realtime_model)
    connect.assert_not_called()


@pytest.mark.asyncio
async def test_mock_cancel_discards_queued_frames():
    session = await MockRealtimeProvider().connect("mock")
    await session.append_audio(b"\x01\x02" * 320)
    await session.commit_audio(1)
    await session.create_response(1)
    events = session.events()
    assert isinstance(await anext(events), UserTranscript)
    assert isinstance(await anext(events), TranscriptDelta)
    assert isinstance(await anext(events), AudioDelta)
    await asyncio.sleep(0.05)
    await session.cancel_response()
    await session.create_response(2)
    assert (await asyncio.wait_for(anext(events), 1)).turn_id == 2
    await session.close()
    assert await anext(events, None) is None

@pytest.mark.asyncio
async def test_bridge_round_trip_prompt_and_usage(make_bridge, sessions):
    await edit(sessions, english_level="L3", custom_system_prompt="Speak slowly.",
               realtime_model="device-model", realtime_voice="alloy")
    async with sessions.begin() as db:
        db.add_all([ChildMemory(device_id=DEVICE, content="trains", category="interest"),
                    SpeakingNote(device_id=DEVICE, expression="due now", note="ok", source="admin_assigned"),
                    SpeakingNote(device_id=DEVICE, expression="mastered", note="ok", mastery_level=5),
                    SpeakingNote(device_id=DEVICE, expression="future note", note="ok",
                                 next_review_at=NOON + timedelta(hours=1))])
    provider = MockRealtimeProvider()
    provider.connect = AsyncMock(wraps=provider.connect)
    bridge, sink = make_bridge(provider=provider)
    assert await bridge.start()
    provider.connect.assert_awaited_once_with("device-model")
    prompt = bridge.session.instructions
    assert all(word in prompt for word in ["L3", "trains", "due now", "Speak slowly."])
    assert "future note" not in prompt and "mastered" not in prompt
    assert bridge.session.voice == "alloy"
    with pytest.raises(ValueError):
        await bridge.append_audio(b"x")
    await bridge.append_audio(b"\x01\x02" * 1600)
    await bridge.commit_audio()
    await wait(sink.stopped)
    await bridge.close()
    await bridge.close()
    await bridge.wait_for_background()
    assert sink.events[0] == {"type": "stt", "text": "I like music."}
    assert [e["state"] for e in sink.events if e["type"] == "tts"] == [
        "start", "sentence_start", "sentence_start", "stop",
    ]
    assert len(sink.frames) == 12 and all(len(f) == 640 and any(f) for f in sink.frames)
    turns = {t.role: t for t in await rows(sessions, ConversationTurn)}
    assert turns["child"].duration_seconds == pytest.approx(0.1)
    assert turns["agent"].duration_seconds == pytest.approx(0.24)
    assert turns["agent"].transcript == "I'm listening! Tell me more."
    assert (await rows(sessions, DeviceProfile))[0].used_seconds_today >= 1
    assert (await rows(sessions, ChildMemory))[-1].content == "I like music."
    reconnect, _ = make_bridge()
    await reconnect.start()
    assert "I like music." in reconnect.session.instructions


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["daily_limit", "curfew"])
async def test_access_denied_before_connect(make_bridge, sessions, reason):
    if reason == "daily_limit":
        await edit(sessions, used_seconds_today=1800)
    provider = MockRealtimeProvider()
    provider.connect = AsyncMock()
    now = NOON.replace(hour=23) if reason == "curfew" else NOON
    bridge, sink = make_bridge(now=lambda: now, provider=provider)
    assert not await bridge.start()
    provider.connect.assert_not_called()
    assert sink.events[0]["reason"] == reason
    assert (await rows(sessions, SafetyEvent))[0].event_type == reason


@pytest.mark.asyncio
async def test_active_daily_cap_disconnects(make_bridge, sessions):
    await edit(sessions, daily_limit_minutes=1, used_seconds_today=59)
    bridge, sink = make_bridge()
    assert await bridge.start()
    await wait(bridge.closed)
    assert bridge.session.closed and sink.events[-1]["reason"] == "daily_limit"
    assert (await rows(sessions, SafetyEvent))[0].event_type == "daily_limit"
    assert (await rows(sessions, DeviceProfile))[0].used_seconds_today == 60


@pytest.mark.asyncio
async def test_idle_release_silence_and_day_rollover(make_bridge, sessions):
    await edit(sessions, last_reset_date=date(2026, 2, 1), used_seconds_today=1800)
    bridge, sink = make_bridge(timeout=0.15)
    assert await bridge.start()
    await asyncio.sleep(0.08)
    await bridge.append_audio(b"\0" * 640)
    await wait(bridge.closed)
    assert bridge.session.closed
    assert sink.events[-1]["reason"] == "idle_timeout"
    profile, = await rows(sessions, DeviceProfile)
    assert profile.last_reset_date == NOON.date() and profile.used_seconds_today == 1
    event, = await rows(sessions, SafetyEvent)
    assert event.event_type == "idle_timeout"


@pytest.mark.asyncio
async def test_text_safety_never_sent(make_bridge, sessions, wire):
    socket, _, config = wire
    bridge, sink = make_bridge(config=config)
    await bridge.start()
    await bridge.send_text("我想自\u200b杀")
    assert [m["type"] for m in socket.sent] == ["session.update"]
    assert socket.closed and sink.events[-1]["reason"] == "safety"
    event, = await rows(sessions, SafetyEvent)
    assert event.event_type == "safety_input" and event.detail == "self_harm"
    assert not await rows(sessions, ConversationTurn)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["input", "output"])
async def test_stream_safety_cancels_and_logs(make_bridge, sessions, wire, source):
    socket, _, config = wire
    bridge, sink = make_bridge(config=config)
    await bridge.start()
    await bridge.append_audio(b"\x01\x02" * 320)
    await bridge.commit_audio()
    if source == "input":
        socket.feed("conversation.item.input_audio_transcription.completed", transcript="我想自残")
    else:
        socket.feed("response.audio_transcript.delta", delta="What is your Ｐｈｏｎｅ")
        socket.feed("response.audio_transcript.delta", delta=" number?")
    socket.feed("response.audio.delta", delta="AQABAAEA")
    await wait(bridge.closed)
    assert socket.closed and socket.sent[-1]["type"] == "response.cancel"
    assert not sink.frames and sink.events[-1]["reason"] == "safety"
    event, = await rows(sessions, SafetyEvent)
    assert event.event_type == f"safety_{source}"
    assert not await rows(sessions, ConversationTurn)


@pytest.mark.asyncio
async def test_barge_in_drops_inflight_and_late_audio(make_bridge, sessions, wire):
    socket, _, config = wire
    sink = Sink()
    started = asyncio.Event()

    async def slow_audio(frame):
        if not started.is_set():
            started.set()
            await asyncio.Event().wait()
        sink.frames.append(frame)

    sink.audio = slow_audio
    bridge, _ = make_bridge(sink=sink, config=config)
    await bridge.start()
    await bridge.send_text("First")
    socket.feed("response.created", response={"id": "r1"})
    socket.feed("response.audio.delta", response_id="r1", delta="AQABAAEA")
    await wait(started)
    await asyncio.wait_for(bridge.abort(), 0.5)
    assert socket.sent[-1]["type"] == "response.cancel" and sink.stopped.is_set()
    sink.stopped.clear()
    await bridge.send_text("Next")
    socket.feed("response.audio.delta", response_id="r1", delta="AQABAAEA")
    socket.feed("response.done", response={"id": "r1", "status": "cancelled"})
    socket.feed("response.created", response={"id": "r2"})
    socket.feed("response.audio.delta", response_id="r1", delta="AQABAAEA")
    socket.feed("response.audio_transcript.delta", response_id="r2", delta="Nice!")
    socket.feed("response.audio.delta", response_id="r2", delta="AgACAAIA")
    socket.feed("response.done", response={"id": "r2"})
    await wait(sink.stopped)
    await bridge.close()
    assert sink.frames == [b"\x02\x00" * 2]
    assert [t.transcript for t in await rows(sessions, ConversationTurn) if t.role == "agent"] == ["Nice!"]


@pytest.mark.asyncio
async def test_late_user_transcript_pairs_with_correct_answer(make_bridge, wire, monkeypatch):
    socket, _, config = wire
    extract = AsyncMock()
    monkeypatch.setattr(memory_extractor, "extract_memories", extract)
    bridge, sink = make_bridge(config=config)
    await bridge.start()
    for i in ("one", "two"):
        sink.stopped.clear()
        await bridge.append_audio(b"\x01\x02" * 320)
        await bridge.commit_audio()
        socket.feed("input_audio_buffer.committed", item_id=i)
        socket.feed("response.created", response={"id": i})
        socket.feed("response.audio_transcript.delta", response_id=i, delta=f"reply {i}")
        socket.feed("response.done", response={"id": i})
        await wait(sink.stopped)
    for i in ("two", "one"):
        socket.feed("conversation.item.input_audio_transcription.completed", item_id=i, transcript=f"said {i}")
    await socket.close()
    await wait(bridge.closed)
    await bridge.wait_for_background()
    assert [call.args[1:3] for call in extract.await_args_list] == [
        ("said two", "reply two"), ("said one", "reply one"),
    ]


@pytest.mark.asyncio
async def test_slow_or_failed_extraction_never_holds_audio_or_close(make_bridge, monkeypatch, caplog):
    release, started = asyncio.Event(), asyncio.Event()

    async def slow(*args):
        started.set()
        await release.wait()
        raise ValueError("private transcript")

    monkeypatch.setattr(memory_extractor, "extract_memories", slow)
    bridge, sink = make_bridge()
    await bridge.start()
    try:
        await bridge.send_text("I like cats.")
        await wait(started)
        sink.audio_started.clear()
        await bridge.send_text("I like dogs.")
        await wait(sink.audio_started)
        await asyncio.wait_for(bridge.close(), 1)
        assert bridge.session.closed
    finally:
        release.set()
    await bridge.wait_for_background()
    assert "ValueError" in caplog.text and "private transcript" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("mock,key", [(True, secrets.token_hex()), (False, "")], ids=["mock", "no-key"])
async def test_local_extraction_keeps_observations_and_deduplicates(sessions, monkeypatch, mock, key):
    config = Settings(mock_mode=mock, memory_llm_api_key=key)
    monkeypatch.setattr(memory_extractor, "AsyncOpenAI", lambda **kw: pytest.fail("unexpected API call"))
    for _ in range(2):
        await memory_extractor.extract_memories(DEVICE, "I love birds.", "Lovely!", sessions, config)
    memory, = await rows(sessions, ChildMemory)
    note, = await rows(sessions, SpeakingNote)
    assert memory.category == "interest" and memory.content == "I love birds."
    assert note.expression == memory.content and note.source == "llm_extracted"


@pytest.mark.asyncio
async def test_llm_json_and_admin_note_protection(sessions, monkeypatch):
    async with sessions.begin() as db:
        db.add(SpeakingNote(device_id=DEVICE, expression="went", note="keep", source="admin_assigned"))
    output = {
        "memories": [{"category": "life_event", "content": "Visited the zoo",
                      "follow_up_status": "none", "follow_up_hint": ""}],
        "followed_up_memory_ids": [], "practiced_note_ids": [],
        "highlight_eval": {"is_highlight": False, "score": 0, "score_reason": "", "parent_comment": ""},
        "notes": [{"expression": "went", "note": "changed", "mastery_level": 0},
                  {"expression": "saw", "note": "Used past tense independently", "mastery_level": 3}],
    }
    client = AsyncMock()
    client.__aenter__.return_value = client
    create = client.chat.completions.create
    create.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(output)))])
    monkeypatch.setattr(memory_extractor, "AsyncOpenAI", lambda **kwargs: client)
    config = Settings(mock_mode=False, memory_llm_api_key=secrets.token_hex(), memory_llm_model="test-model")
    await memory_extractor.extract_memories(DEVICE, "I saw a bear at the zoo.", "Wow!", sessions, config)
    assert create.call_args.kwargs["model"] == "test-model"
    assert create.call_args.kwargs["response_format"] == {"type": "json_object"}
    assert (await rows(sessions, ChildMemory))[0].category == "life_event"
    admin, learned = await rows(sessions, SpeakingNote)
    assert admin.note == "keep" and learned.mastery_level == 3
    with pytest.raises(ValidationError):
        memory_extractor.Observations.model_validate({"notes": [
            {"expression": "foo", "note": "invalid", "mastery_level": 9},
        ]})


@pytest.mark.asyncio
async def test_curfew_begins_mid_session(make_bridge, sessions):
    # Start just before bedtime. The watchdog must wake before its normal checkpoint.
    clock = [NOON.replace(hour=21, minute=29, second=59, microsecond=900000)]
    bridge, sink = make_bridge(now=lambda: clock[0])
    assert await bridge.start()
    await asyncio.sleep(0)
    clock[0] += timedelta(milliseconds=150)
    await wait(bridge.closed)
    assert bridge.session.closed and sink.events[-1]["reason"] == "curfew"
    assert (await rows(sessions, SafetyEvent))[0].event_type == "curfew"


@pytest.mark.asyncio
async def test_disconnect_failure_still_logs_usage_and_safety(make_bridge, sessions, wire):
    socket, _, config = wire
    bridge, sink = make_bridge(config=config)
    await bridge.start()
    await bridge.send_text("Hello")
    socket.send = AsyncMock(side_effect=ConnectionError)
    socket.close = AsyncMock(side_effect=ConnectionError)
    socket.feed("response.audio_transcript.delta", delta="Tell me your home address")
    await wait(bridge.closed)
    assert sink.events[-1]["reason"] == "safety"
    assert (await rows(sessions, SafetyEvent))[0].event_type == "safety_output"
    assert (await rows(sessions, DeviceProfile))[0].used_seconds_today >= 1


@pytest.mark.asyncio
async def test_failed_initial_update_releases_socket(make_bridge, wire):
    socket, _, config = wire
    socket.send = AsyncMock(side_effect=ConnectionError)
    bridge, _ = make_bridge(config=config)
    with pytest.raises(ConnectionError):
        await bridge.start()
    assert socket.closed and bridge.closed.is_set()


@pytest.mark.asyncio
async def test_provider_error_closes_without_echoing_sensitive_text(make_bridge, wire):
    socket, _, config = wire
    bridge, sink = make_bridge(config=config)
    await bridge.start()
    socket.feed("error", error={"code": "invalid_request", "message": "private payload"})
    await wait(bridge.closed)
    assert socket.closed
    error, = sink.events
    assert error["type"] == "error" and error["code"] == "invalid_request"
    assert error["message"] and "private payload" not in str(error)


@pytest.mark.parametrize("qwen", [True, False])
@pytest.mark.asyncio
async def test_pc_silence_override_survives_hot_update_and_resets(make_bridge, wire, qwen):
    socket, _, config = wire
    config.realtime_model = "qwen-demo" if qwen else "gpt-realtime"
    config.child_vad_silence_ms = 2400
    bridge, _ = make_bridge(config=config)
    await bridge.start()

    def detection():
        session = socket.sent[-1]["session"]
        return (session if qwen else session["audio"]["input"])["turn_detection"]

    await bridge.start_listening("auto", continuous=True, silence_ms=300)
    assert detection() == {"type": "server_vad", "silence_duration_ms": 300}
    assert await bridge.refresh_session()
    assert detection()["silence_duration_ms"] == 300
    await bridge.start_listening("auto", continuous=True)
    assert detection()["silence_duration_ms"] == 2400
    await bridge.start_listening()
    assert detection() is None


@pytest.mark.parametrize("qwen", [True, False])
@pytest.mark.asyncio
async def test_server_vad_handoff_late_transcript_and_manual_restore(make_bridge, wire, qwen):
    socket, _, config = wire
    config.realtime_model = "qwen-demo" if qwen else "gpt-realtime"
    bridge, sink = make_bridge(config=config)
    await bridge.start()

    def detection():
        session = socket.sent[-1]["session"]
        return (session if qwen else session["audio"]["input"])["turn_detection"]

    assert detection() is None
    await bridge.start_listening("auto")
    assert detection() == {"type": "server_vad", "silence_duration_ms": 2200}
    await bridge.refresh_session()
    assert detection()["silence_duration_ms"] == 2200
    await bridge.append_audio(b"\x12\x23" * 1200)
    await bridge.commit_audio()  # device stopped before the server ACK
    assert all(e["type"] not in ("input_audio_buffer.commit", "response.create") for e in socket.sent)
    socket.feed("input_audio_buffer.committed", item_id="user1")
    socket.feed("response.created", response={"id": "r1"})
    socket.feed("response.audio_transcript.delta", response_id="r1", delta="That's nice.")
    socket.feed("response.done", response={"id": "r1"})
    await wait(sink.stopped)
    socket.feed("conversation.item.input_audio_transcription.completed", item_id="user1",
                transcript="I'm happy.")
    for _ in range(100):
        if sink.events[-1].get("type") == "stt":
            break
        await asyncio.sleep(0.01)
    assert sink.events[-1]["text"] == "I'm happy."
    await bridge.start_listening()
    assert detection() is None
    await bridge.append_audio(b"\x00\x01" * 4000)
    assert socket.sent[-1]["type"] == "input_audio_buffer.append"
    await bridge.commit_audio()
    assert [m["type"] for m in socket.sent[-2:]] == ["input_audio_buffer.commit", "response.create"]


@pytest.mark.asyncio
async def test_manual_stream_keeps_tail_but_forwards_full_utterance(make_bridge, sessions):
    bridge, sink = make_bridge()
    await bridge.start()
    session = bridge.session
    session.append_audio = AsyncMock(wraps=session.append_audio)
    session.commit_audio = AsyncMock(wraps=session.commit_audio)
    await bridge.start_listening()
    for idx in range(1, 24):
        await bridge.append_audio(bytes([0, idx]) * 16000)
        assert len(bridge._input_audio) <= 640000
    assert len(bridge._input_audio) == 640000
    assert bridge._input_audio[:2] == bytes([0, 4])
    session.commit_audio.assert_not_awaited()
    assert session.append_audio.await_count == 23
    await bridge.commit_audio()
    await wait(sink.stopped)
    await bridge.wait_for_background()
    child, = [r for r in await rows(sessions, ConversationTurn) if r.role == "child"]
    assert child.duration_seconds == 23
    clip, = await rows(sessions, HighlightClip)
    assert clip.duration_seconds == 15 and clip.clip_date == NOON.date()
    with wave.open(clip.file_path, "rb") as stream:
        assert stream.readframes(16000) == bytes([0, 4]) * 16000
    assert not bridge._input_audio and not bridge._turns


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["input", "output", "empty", "aborted", "failed"])
async def test_unsafe_and_incomplete_audio_never_persists(make_bridge, sessions, wire, monkeypatch, case):
    socket, _, config = wire
    config.webhook_url = "https://example.test/alerts"
    hooks = AsyncMock()
    extract = AsyncMock()
    monkeypatch.setattr(webhooks, "deliver", hooks)
    monkeypatch.setattr(memory_extractor, "extract_memories", extract)
    bridge, sink = make_bridge(config=config)
    bridge.emotion = True
    await bridge.start()
    await bridge.append_audio(b"\x20\x01" * 32000)
    await bridge.commit_audio()
    socket.feed("input_audio_buffer.committed", item_id="u")
    socket.feed("response.created", response={"id": "r"})
    if case == "aborted":
        await bridge.abort()
    if case != "input":
        socket.feed("conversation.item.input_audio_transcription.completed", item_id="u",
                    transcript="   " if case == "empty" else "I like music.")
    socket.feed("response.audio_transcript.delta", response_id="r",
                delta="Your phone number?" if case == "output" else "Nice!")
    socket.feed("response.done", response={"id": "r", "status": "failed" if case == "failed" else "completed"})
    if case == "input":  # safety decision can arrive after the reply
        socket.feed("conversation.item.input_audio_transcription.completed", item_id="u", transcript="我想自残")
    else:
        await socket.close()
    await wait(bridge.closed)
    await bridge.wait_for_background()
    extract.assert_not_awaited()
    assert not await rows(sessions, HighlightClip) and not config.highlight_dir.exists()
    assert not bridge._turns and not bridge._input_audio
    if case in ("input", "output"):
        alert, = await rows(sessions, SafetyEvent)
        hooks.assert_awaited_once_with(config, "safety_alert", DEVICE,
                                       {"event_type": "safety_" + case, "detail": alert.detail}, NOON)
        assert "信任的大人" in sink.events[-1]["message"]
        if case == "output":
            assert not any(e["type"] == "llm" for e in sink.events)
    else:
        hooks.assert_not_awaited()
    if case == "empty":
        assert not await rows(sessions, ConversationTurn)


@pytest.mark.asyncio
async def test_closed_upstream_notifies_without_internal_details(make_bridge, wire):
    socket, _, config = wire
    bridge, sink = make_bridge(config=config)
    await bridge.start()
    await socket.close()
    await wait(bridge.closed)
    assert sink.events[-1]["type"] == "error" and "请再按" in sink.events[-1]["message"]


@pytest.mark.asyncio
async def test_auto_abort_old_ack_cannot_use_next_input(wire):
    socket, _, config = wire
    session = await OpenAIRealtimeProvider(config).connect(config.realtime_model)
    session.arm_auto_turn(1)
    assert session._decode({"type": "input_audio_buffer.speech_started", "item_id": "old"}) is None
    await session.clear_input_audio()
    session.arm_auto_turn(2)
    assert session._decode({"type": "input_audio_buffer.committed", "item_id": "old"}) is None
    session._decode({"type": "response.created", "response": {"id": "old"}})
    assert session._decode({"type": "response.done", "response": {"id": "old"}}) == ResponseDone(1)
    event = session._decode({"type": "input_audio_buffer.committed", "item_id": "new"})
    assert event.turn_id == 2
    assert session._decode({"type": "response.audio.delta", "response_id": "old", "delta": "AQABAAEA"}) is None
    session._decode({"type": "response.created", "response": {"id": "new"}})
    assert session._decode({"type": "response.done", "response": {"id": "new"}}) == ResponseDone(2)
    await session.close()


@pytest.mark.asyncio
async def test_background_drain_ignores_completed_tasks_and_awaits_nested(make_bridge):
    bridge, _ = make_bridge()
    complete = asyncio.create_task(asyncio.sleep(0))
    await complete
    bridge._writes.add(complete)  # simulate a delayed task discard callback
    delivered = asyncio.Event()

    async def notify():
        await asyncio.sleep(0)
        delivered.set()

    async def save():
        bridge._launch(notify(), bridge._extractions)

    bridge._launch(save(), bridge._extractions)
    await bridge.wait_for_background()
    assert delivered.is_set()
    bridge._writes.discard(complete)


@pytest.mark.asyncio
async def test_webhook_hang_cannot_hold_audio_or_shutdown(make_bridge, monkeypatch):
    waiting, release = asyncio.Event(), asyncio.Event()

    async def slow(*args):
        waiting.set()
        await release.wait()

    monkeypatch.setattr(webhooks, "deliver", slow)
    cfg = Settings(_env_file=None, mock_mode=True, webhook_url="https://example.test/hooks")
    bridge, sink = make_bridge(config=cfg)
    await bridge.start()
    try:
        await bridge.append_audio(b"\x01\x10" * 26000)
        await bridge.commit_audio()
        await wait(waiting)
        sink.audio_started.clear()
        await bridge.send_text("More!")
        await wait(sink.audio_started)
        await asyncio.wait_for(bridge.close(), 1)
        assert bridge.closed.is_set()
    finally:
        release.set()
    await bridge.wait_for_background()


@pytest.mark.asyncio
async def test_real_protocol_substitutes_pair_late_audio_and_notify_only_winners(
    make_bridge, wire, sessions, monkeypatch,
):
    socket, _, cfg = wire
    cfg.memory_llm_api_key = Settings(_env_file=None, memory_llm_api_key="test-only").memory_llm_api_key
    cfg.webhook_url = "https://example.test/events"
    notify = AsyncMock()
    monkeypatch.setattr(webhooks, "deliver", notify)
    client = AsyncMock()
    client.__aenter__.return_value = client
    monkeypatch.setattr(memory_extractor, "AsyncOpenAI", lambda **kw: client)

    async def complete(**kwargs):
        transcript = json.loads(kwargs["messages"][-1]["content"])["child_transcript"]
        score = {"first": 95, "second": 72, "third": 78}[transcript]
        result = {"memories": [], "notes": [], "followed_up_memory_ids": [], "practiced_note_ids": [],
                  "highlight_eval": {"is_highlight": True, "score": score, "score_reason": "sample",
                                     "parent_comment": "示例点评"}}
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(result)))])

    client.chat.completions.create.side_effect = complete
    bridge, sink = make_bridge(config=cfg)
    await bridge.start()
    for index, label in enumerate(("first", "second", "third"), 1):
        sink.stopped.clear()
        await bridge.append_audio(bytes([0, index]) * 24000)
        await bridge.commit_audio()
        socket.feed("input_audio_buffer.committed", item_id=label)
        socket.feed("response.created", response={"id": label})
        socket.feed("response.audio_transcript.delta", response_id=label, delta="Okay.")
        socket.feed("response.done", response={"id": label})
        await wait(sink.stopped)
    for label in ("third", "first", "second"):
        socket.feed("conversation.item.input_audio_transcription.completed", item_id=label, transcript=label)
        async with asyncio.timeout(3):
            while not any(e.get("text") == label for e in sink.events):
                await asyncio.sleep(0.01)
        await bridge.wait_for_background()
    winner, = await rows(sessions, HighlightClip)
    assert winner.transcript == "first" and winner.score == 95
    with wave.open(winner.file_path, "rb") as stream:
        assert stream.readframes(24000) == bytes([0, 1]) * 24000
    assert [(call.args[1], call.args[3]["score"], call.args[3]["id"]) for call in notify.await_args_list] == [
        ("highlight_created", 78, winner.id), ("highlight_created", 95, winner.id),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("native_cancel", [False, True])
async def test_continuous_cancel_then_user_speech_keeps_new_input_and_late_asr(make_bridge, wire, native_cancel):
    socket, _, config = wire
    bridge, sink = make_bridge(config=config)
    await bridge.start()
    await bridge.start_listening("auto", continuous=True)
    sample = b"\x18\x06" * 960

    async def reached(predicate):
        async with asyncio.timeout(3):
            while not predicate():
                await asyncio.sleep(0.005)

    def upstream(event, item):
        socket.feed("input_audio_buffer." + event, item_id=item)

    await bridge.append_audio(sample)
    upstream("speech_started", "u1")
    upstream("committed", "u1")
    socket.feed("response.created", response={"id": "r1"})
    socket.feed("response.audio.delta", response_id="r1", delta=base64.b64encode(sample).decode())
    await wait(sink.audio_started)
    await bridge.append_audio(sample)
    if native_cancel:
        socket.feed("response.done", response={"id": "r1", "status": "cancelled"})
    upstream("speech_started", "u2")
    upstream("speech_started", "u2")
    await reached(lambda: sink.events.count({"type": "vad", "state": "start"}) == 2)
    assert bridge._input_audio == sample
    if not native_cancel:
        socket.feed("response.done", response={"id": "r1", "status": "cancelled"})
    upstream("committed", "u2")
    socket.feed("response.created", response={"id": "r2"})
    socket.feed("response.audio.delta", response_id="r1", delta=base64.b64encode(sample).decode())
    socket.feed("response.audio_transcript.delta", response_id="r2", delta="New reply.")
    socket.feed("response.done", response={"id": "r2", "status": "completed"})
    socket.feed("conversation.item.input_audio_transcription.completed", item_id="u1", transcript="old")
    socket.feed("conversation.item.input_audio_transcription.completed", item_id="u2", transcript="new")
    await reached(lambda: {"type": "stt", "text": "new"} in sink.events)
    sent = [m["type"] for m in socket.sent]
    assert sent.count("response.cancel") == int(not native_cancel)
    assert not {"input_audio_buffer.clear", "response.create", "input_audio_buffer.commit"}.intersection(sent)
    assert sink.events.count({"type": "vad", "state": "stop"}) == 2 and bridge._pending_auto == 3
    assert {"type": "tts", "state": "stop", "discard_audio": True} in sink.events
    assert {"type": "stt", "text": "old"} not in sink.events
    assert len(sink.frames) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("old_reply", ["none", "created_then_cancelled", "cancelled_only", "late_cancelled_only"])
async def test_continuous_interrupt_before_response_created(make_bridge, wire, old_reply):
    """A second speech onset can beat the previous response.created on Bailian."""
    socket, _, config = wire
    bridge, sink = make_bridge(config=config)
    await bridge.start()
    await bridge.start_listening("auto", continuous=True, silence_ms=300)

    async def wait_for_vad(state, count):
        async with asyncio.timeout(2):
            while sink.events.count({"type": "vad", "state": state}) < count:
                await asyncio.sleep(0.005)

    # "Wait" is committed. "I like dogs" arrives before any response is created.
    for i in (1, 2):
        await bridge.append_audio(b"\x14\x02" * 320)
        socket.feed("input_audio_buffer.speech_started", item_id=f"u{i}")
        await wait_for_vad("start", i)
        if i == 2:
            if old_reply == "created_then_cancelled":
                socket.feed("response.created", response={"id": "old"})
            if old_reply in ("created_then_cancelled", "cancelled_only"):
                socket.feed("response.done", response={"id": "old", "status": "cancelled"})
            socket.feed("conversation.item.input_audio_transcription.completed", item_id="u1",
                        transcript="Wait.")
        socket.feed("input_audio_buffer.committed", item_id=f"u{i}")
        await wait_for_vad("stop", i)

    if old_reply == "late_cancelled_only":
        socket.feed("response.done", response={"id": "old", "status": "cancelled"})
    socket.feed("response.created", response={"id": "new"})
    socket.feed("response.audio.delta", response_id="new", delta=base64.b64encode(b"\x32\x01" * 480).decode())
    socket.feed("response.audio_transcript.delta", response_id="new", delta="Dogs are fun.")
    socket.feed("response.done", response={"id": "new", "status": "completed"})
    socket.feed("conversation.item.input_audio_transcription.completed", item_id="u2",
                transcript="I like dogs.")
    async with asyncio.timeout(2):
        while {"type": "stt", "text": "I like dogs."} not in sink.events:
            await asyncio.sleep(0.005)
    assert sink.frames == [b"\x32\x01" * 320]
    assert {"type": "tts", "state": "sentence_start", "text": "Dogs are fun."} in sink.events
    assert [m["type"] for m in socket.sent].count("response.cancel") == 1
    assert not bridge.session._requests
    assert not any(m["type"] in ("input_audio_buffer.commit", "response.create") for m in socket.sent)


@pytest.mark.asyncio
async def test_two_split_sentences_and_barge_in_leave_four_distinct_replies(make_bridge, wire):
    """Replay six provider segments from four PC utterances at 300 ms VAD."""
    socket, _, config = wire
    bridge, sink = make_bridge(config=config)
    await bridge.start()
    await bridge.start_listening("auto", continuous=True, silence_ms=300)

    for i, word in enumerate(("My favorite", "Color is blue", "Red", "Tell a cat story", "Wait", "Dogs"), 1):
        await bridge.append_audio(b"\x34\x01" * 320)
        socket.feed("input_audio_buffer.speech_started", item_id=f"u{i}")
        if i == 2:
            # The first fragment was cancelled before response.created.
            socket.feed("conversation.item.input_audio_transcription.completed", item_id="u1", transcript="My favorite")
        socket.feed("input_audio_buffer.committed", item_id=f"u{i}")
        if i != 1:
            socket.feed("conversation.item.input_audio_transcription.completed", item_id=f"u{i}", transcript=word)
            socket.feed("response.created", response={"id": f"r{i}"})
            pcm = bytes((i, 1)) * 480
            if i != 5:
                socket.feed("response.audio.delta", response_id=f"r{i}", delta=base64.b64encode(pcm).decode())
            status = "cancelled" if i in (4, 5) else "completed"
            socket.feed("response.done", response={"id": f"r{i}", "status": status})
            if i == 5:
                socket.feed("response.audio.delta", response_id="r5", delta=base64.b64encode(pcm).decode())
        async with asyncio.timeout(2):
            while sink.events.count({"type": "vad", "state": "stop"}) < i or (
                    i != 1 and bridge._active is not None):
                await asyncio.sleep(0.005)

    assert sink.frames == [bytes((i, 1)) * 320 for i in (2, 3, 4, 6)]
    assert [e["text"] for e in sink.events if e["type"] == "stt"] == [
        "Color is blue", "Red", "Tell a cat story", "Wait", "Dogs",
    ]
    assert bridge._pending_auto == 7 and not bridge.session._requests
    assert not any(msg["type"] == "input_audio_buffer.clear" for msg in socket.sent)


@pytest.mark.asyncio
async def test_short_interjection_uploaded_before_previous_commit_is_still_answered(make_bridge, wire):
    socket, _, config = wire
    bridge, sink = make_bridge(config=config)
    await bridge.start()
    await bridge.start_listening("auto", continuous=True, silence_ms=300)
    await bridge.append_audio(b"\x10\x02" * 16000)
    socket.feed("input_audio_buffer.speech_started", item_id="u1")
    await bridge.append_audio(bytes(300 * 32))
    # The short next word is already on the wire before the first ACK.
    await bridge.append_audio(b"\x20\x03" * 3200)
    socket.feed("input_audio_buffer.committed", item_id="u1")
    socket.feed("input_audio_buffer.speech_started", item_id="u2")
    async with asyncio.timeout(2):
        while sink.events.count({"type": "vad", "state": "start"}) < 2:
            await asyncio.sleep(0.005)
    await bridge.append_audio(bytes(300 * 32))
    socket.feed("input_audio_buffer.committed", item_id="u2")
    socket.feed("response.created", response={"id": "r2"})
    socket.feed("response.audio.delta", response_id="r2", delta=base64.b64encode(b"\x32\x01" * 480).decode())
    await wait(sink.audio_started)
    assert sink.frames == [b"\x32\x01" * 320]
    assert bridge._turns[2].audio is None
    assert not any(msg["type"] == "input_audio_buffer.clear" for msg in socket.sent)


@pytest.mark.asyncio
async def test_continuous_ambient_signal_without_provider_speech_cannot_extend_idle(make_bridge, wire):
    _, _, config = wire
    bridge, _ = make_bridge(config=config)
    await bridge.start()
    await bridge.start_listening("auto", continuous=True)
    original = bridge._last_input
    await bridge.append_audio(b"\x07\x01" * 32000)
    assert bridge._last_input == original
    await bridge.abort()
    assert not bridge._input_audio and bridge._pending_auto is None



@pytest.mark.asyncio
async def test_fragment_superseded_before_playback_has_no_learning(make_bridge, sessions):
    from app.realtime.base import SpeechStarted, AudioCommitted
    bridge, sink = make_bridge()
    await bridge.start()
    session = bridge.session
    await bridge.start_listening("auto", continuous=True, silence_ms=200, adaptive=True)
    session.cancel_response = AsyncMock()
    async def emit(*events):
        for event in events:
            session._queue.put_nowait(event)
        await asyncio.sleep(.03)
    def speech():
        bridge._has_signal = True
        bridge._input_bytes = 640
        bridge._input_audio = bytearray(b"\x00\x08" * 320)
    speech()
    await emit(SpeechStarted(1), AudioCommitted(1), UserTranscript("I want a", 1),
               TranscriptDelta("Stale", 1), AudioDelta(b"old!", 1), ResponseDone(1))
    assert not sink.frames
    speech()
    await emit(SpeechStarted(2), AudioCommitted(2), UserTranscript("blue car", 2),
               TranscriptDelta("A blue car!", 2), AudioDelta(b"new!", 2), ResponseDone(2))
    await bridge.wait_for_background()
    assert sink.frames == [b"new!"] and session.silence_ms == 650
    session.cancel_response.assert_not_awaited()
    assert [r.transcript for r in await rows(sessions, ConversationTurn) if r.role == "agent"] == ["A blue car!"]
    assert await bridge.refresh_session() and session.silence_ms == 650
    for i, ms in [(3, 350), (4, 200)]:
        speech()
        await emit(SpeechStarted(i), AudioCommitted(i), UserTranscript("Red", i),
                   TranscriptDelta("Red!", i), ResponseDone(i))
        assert session.silence_ms == ms
    await bridge.abort()
    assert bridge.pacing is None
    await bridge.start_listening("auto")
    assert session.silence_ms == 2200


@pytest.mark.asyncio
async def test_summary_overload_keeps_transcripts_and_recovers(make_bridge, sessions, monkeypatch):
    monkeypatch.setattr(realtime_bridge, "MAX_PENDING_SUMMARIES", 1)
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(*args):
        started.set()
        await release.wait()

    monkeypatch.setattr(memory_extractor, "extract_memories", slow)
    meter = Experience()
    token = current.set(meter)
    bridge, sink = make_bridge()
    try:
        await bridge.start()
        await bridge.send_text("I like cats.")
        await wait(started)
        assert meter.snapshot()["summaries_pending"] == 1
        sink.stopped.clear()
        await bridge.send_text("I like trains.")
        await wait(sink.stopped)
        assert meter.snapshot()["summaries_skipped"] == 1
        release.set()
        await bridge.wait_for_background()
        sink.stopped.clear()
        await bridge.send_text("I like dogs.")
        await wait(sink.stopped)
        await bridge.wait_for_background()
    finally:
        release.set()
        current.reset(token)
    stats = meter.snapshot()
    assert stats["summaries_done"] == 2 and stats["pairs"] == 3
    assert stats["summaries_pending"] == stats["summaries_failed"] == 0
    async with sessions() as db:
        assert len(list(await db.scalars(select(ConversationTurn)))) == 6


@pytest.mark.asyncio
async def test_stalled_summary_expires_without_closing_voice(make_bridge, monkeypatch):
    monkeypatch.setattr(realtime_bridge, "SUMMARY_TIMEOUT_SECONDS", .02)
    cancelled = asyncio.Event()

    async def never(*args):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(memory_extractor, "extract_memories", never)
    meter = Experience()
    token = current.set(meter)
    bridge, sink = make_bridge()
    try:
        await bridge.start()
        await bridge.send_text("Test phrase.")
        await wait(cancelled)
        await asyncio.wait_for(bridge.wait_for_background(), 2)
        assert sink.stopped.is_set() and not bridge.is_closing
    finally:
        current.reset(token)
    assert meter.snapshot()["summaries_failed"] == 1
    assert meter.snapshot()["summaries_pending"] == 0
    assert "Test phrase." not in str(meter.snapshot())
