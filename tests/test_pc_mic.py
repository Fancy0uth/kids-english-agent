"""Test WinMM lifetimes and a complete PC turn without using a real microphone."""

import asyncio
import ctypes as ct
import json
import math
import struct
from collections import deque
from unittest.mock import AsyncMock, Mock

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from scripts import mock_toy_cli as cli
from scripts.duplex import DuplexGate, ReplyLatency
from scripts.windows_audio import FRAME_BYTES, WAVE_FORMAT_QUERY, WAVE_MAPPER, WHDR_DONE, WindowsAudio


class FakeWinMM:
    def __init__(self):
        self.calls = []
        self.inputs = []
        self.outputs = []
        self.fail_start = False

    def __getattr__(self, name):
        def call(*args):
            self.calls.append(name)
            if name.endswith("Open"):
                handle, device, fmt, callback, instance, flag = args
                assert (device, callback, instance) == (WAVE_MAPPER, 0, 0)
                fmt = fmt._obj
                assert (fmt.rate, fmt.bits, fmt.channels, fmt.byte_rate) == (16000, 16, 1, 32000)
                if flag == WAVE_FORMAT_QUERY:
                    assert handle is None
                else:
                    handle._obj.value = 0x2345
            elif name.endswith("Start") and self.fail_start:
                return 5
            elif name in ("waveInAddBuffer", "waveOutWrite"):
                destination = self.inputs if name == "waveInAddBuffer" else self.outputs
                destination.append(args[1]._obj)
            elif name.endswith("Reset"):
                for header in self.inputs if name == "waveInReset" else self.outputs:
                    header.flags |= WHDR_DONE
            elif name.endswith("UnprepareHeader"):
                destination = self.inputs if name.startswith("waveIn") else self.outputs
                destination.remove(args[1]._obj)
            return 0
        return call

    def capture(self, data, *, done=True):
        header = self.inputs[0]
        assert len(data) <= header.length
        ct.memmove(header.data, data, len(data))
        header.recorded = len(data)
        if done:
            header.flags |= WHDR_DONE


def test_winmm_format_query_capture_padding_reuse_and_cleanup():
    fake = FakeWinMM()
    audio = WindowsAudio(fake)
    audio.check()
    assert fake.calls == ["waveInOpen", "waveOutOpen"]
    assert not audio.mic.handle.value and not audio.speaker.handle.value
    audio.start()
    assert len(fake.inputs) == 8 and fake.calls[-1] == "waveInStart"
    fake.capture(b"\x02\x10" * 960)
    assert audio.read() == [b"\x02\x10" * 960]
    assert len(fake.inputs) == 8
    fake.capture(b"\x03\x01" * 50, done=False)
    assert not audio.read()
    assert audio.stop() == [b"\x03\x01" * 50 + bytes(FRAME_BYTES - 100)]
    assert not fake.inputs
    audio.play(bytes(FRAME_BYTES))
    fake.outputs[0].flags |= WHDR_DONE
    audio.play(b"\x01\x04" * 960)
    assert len(fake.outputs) == 1
    assert ct.string_at(fake.outputs[0].data, FRAME_BYTES) == b"\x01\x04" * 960
    audio.start()
    assert not fake.outputs
    audio.abort()
    assert not fake.inputs
    with pytest.raises(ValueError):
        audio.play(b"x")
    audio.close()
    assert fake.calls.count("waveInClose") == 2 and fake.calls.count("waveOutClose") == 1
    assert fake.calls.count("waveInPrepareHeader") == fake.calls.count("waveInUnprepareHeader")
    assert fake.calls.count("waveOutPrepareHeader") == fake.calls.count("waveOutUnprepareHeader")


def test_continuous_winmm_20ms_refill_short_tail_and_cleanup():
    fake = FakeWinMM()
    audio = WindowsAudio(fake, frame_ms=20)
    assert audio.frame_bytes == 640
    audio.start()
    assert len(fake.inputs) == 24
    for _ in range(28):
        assert fake.inputs[0].length == 640
        fake.capture(b"\x30\x02" * 320)
        assert audio.read() == [b"\x30\x02" * 320]
        assert len(fake.inputs) == 24
    fake.capture(b"\x23\x01" * 80, done=False)
    assert audio.stop() == [b"\x23\x01" * 80 + bytes(480)]
    with pytest.raises(ValueError):
        audio.play(bytes(FRAME_BYTES))
    audio.play(bytes(640))
    assert fake.outputs[0].length == 640
    audio.close()
    assert not fake.inputs and not fake.outputs
    assert fake.calls.count("waveInPrepareHeader") == fake.calls.count("waveInUnprepareHeader")


@pytest.mark.parametrize("duration", [0, 20.0, 120])
def test_windows_audio_rejects_unsupported_frame_sizes(duration):
    with pytest.raises(ValueError):
        WindowsAudio(FakeWinMM(), frame_ms=duration)


def test_prepare_playback_is_silent_and_reopens_after_close():
    fake = FakeWinMM()
    audio = WindowsAudio(fake)
    for _ in range(2):
        audio.prepare_playback()
        audio.prepare_playback()
        assert not fake.inputs and not fake.outputs and not audio.mic.handle.value
        audio.close()
    assert fake.calls == ["waveOutOpen", "waveOutReset", "waveOutClose"] * 2


def test_driver_failure_releases_handles():
    fake = FakeWinMM()
    fake.fail_start = True
    audio = WindowsAudio(fake)
    with pytest.raises(RuntimeError, match="waveInStart"):
        audio.start()
    assert not fake.inputs and not audio.mic.handle.value
    assert fake.calls[-1] == "waveInClose"


@pytest.mark.asyncio
async def test_audio_check_only_does_not_connect(monkeypatch):
    fake = FakeWinMM()
    monkeypatch.setattr(cli, "windows_audio", lambda ms: WindowsAudio(fake, frame_ms=ms))
    monkeypatch.setattr(cli, "connect", lambda *a, **kw: pytest.fail("Unexpected network connection"))
    args = Mock(audio_check=True, mic=False)
    await cli.run(args)
    assert fake.calls == ["waveInOpen", "waveOutOpen"]


@pytest.mark.asyncio
async def test_mic_over_websocket_with_interrupt(capsys):
    fake = FakeWinMM()
    audio = WindowsAudio(fake)
    sample = b"\x20\x05" * 960
    messages = []
    controls = deque(["", "\r", "record", "\r"])
    seen_playback = []
    aborted = asyncio.Event()

    def key():
        if controls:
            action = controls.popleft()
            if action == "record":
                fake.capture(sample)
                return ""
            return action
        if fake.outputs:
            seen_playback.append(ct.string_at(fake.outputs[0].data, FRAME_BYTES))
            return "\x1b"
        return "q" if aborted.is_set() else ""

    async def peer(ws):
        async for raw in ws:
            frame = raw if isinstance(raw, bytes) else json.loads(raw)
            messages.append(frame)
            if isinstance(frame, bytes):
                continue
            if frame["type"] == "hello":
                await ws.send(json.dumps({"type": "hello", "session_id": "test", "transport": "websocket",
                                          "audio_params": cli.AUDIO}))
            elif frame.get("state") == "stop":
                await ws.send(json.dumps({"type": "stt", "text": "Hello"}))
                await ws.send(json.dumps({"type": "tts", "state": "start"}))
                await ws.send(json.dumps({"type": "tts", "state": "sentence_start", "text": "Hi!"}))
                await ws.send(sample)
                await ws.send(json.dumps({"type": "tts", "state": "stop"}))
            elif frame["type"] == "abort":
                aborted.set()

    async with asyncio.timeout(5):
        async with serve(peer, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            async with connect(f"ws://127.0.0.1:{port}/ws/device") as ws:
                await cli.handshake(ws, "pc-mic-001")
                await cli.microphone(ws, audio, key)
    assert messages[0]["device_id"] == "pc-mic-001"
    assert messages[1:] == [
        {"type": "listen", "mode": "manual", "state": "start"}, sample,
        {"type": "listen", "mode": "manual", "state": "stop"},
        {"type": "abort", "reason": "button_pressed"},
    ]
    assert seen_playback == [sample] and not fake.outputs and not fake.inputs
    output = capsys.readouterr().out
    assert "Hello" in output and "Hi!" in output


@pytest.mark.asyncio
async def test_disconnect_or_block_closes_mic_without_uploading_tail():
    fake = FakeWinMM()
    audio = WindowsAudio(fake)

    class WS:
        sent = []

        async def send(self, data):
            self.sent.append(json.loads(data))

        async def recv(self):
            fake.capture(b"\x10\x01" * 100, done=False)
            return json.dumps({"type": "blocked", "reason": "curfew", "message": "rest"})

    ws = WS()
    with pytest.raises(RuntimeError, match="curfew"):
        await cli.microphone(ws, audio, lambda: "\r")
    assert not fake.inputs and not fake.outputs
    assert ws.sent == [{"type": "listen", "state": "start", "mode": "manual"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("wake_key", ["q", "\r"])
async def test_idle_releases_audio_and_waits_for_key_before_reconnect(wake_key, capsys):
    fake = FakeWinMM()
    audio = WindowsAudio(fake)
    connections = []
    idle_closed = asyncio.Event()
    resumed = asyncio.Event()
    waiting = 0

    async def peer(ws):
        hello = json.loads(await ws.recv())
        connections.append(hello["device_id"])
        await ws.send(json.dumps({"type": "hello", "session_id": str(len(connections)),
                                  "transport": "websocket", "audio_params": cli.AUDIO}))
        if len(connections) == 1:
            await ws.send(json.dumps({"type": "blocked", "reason": "idle_timeout"}))
            await ws.wait_closed()
            idle_closed.set()
        else:
            assert json.loads(await ws.recv()) == {"type": "listen", "state": "start", "mode": "manual"}
            resumed.set()
            await ws.wait_closed()

    def key():
        nonlocal waiting
        if not idle_closed.is_set():
            return ""
        if waiting < 2:
            assert len(connections) == 1 and not fake.inputs and not fake.outputs
            waiting += 1
            return wake_key if waiting == 2 else ""
        return "q" if resumed.is_set() else ""

    async with asyncio.timeout(5):
        async with serve(peer, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            await cli.run_mic(f"ws://127.0.0.1:{port}/ws/device", "pc-mic-001", audio, key)
    assert connections == ["pc-mic-001"] * (2 if wake_key == "\r" else 1)
    assert fake.calls.count("waveInStart") == int(wake_key == "\r")
    assert not fake.inputs and not fake.outputs
    assert "空闲会话已释放" in capsys.readouterr().out


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["curfew", "daily_limit", "safety"])
async def test_mic_never_retries_safety_or_usage_block(reason):
    async def peer(ws):
        await ws.recv()
        await ws.send(json.dumps({"type": "blocked", "reason": reason}))

    async with asyncio.timeout(5):
        async with serve(peer, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            with pytest.raises(RuntimeError, match=reason):
                await cli.run_mic(f"ws://127.0.0.1:{port}/ws/device", "pc-mic-001", WindowsAudio(FakeWinMM()),
                                  lambda: pytest.fail("Unexpected attempt to resume"))


def tone(hz, amplitude=3000):
    return struct.pack("<960h", *(round(amplitude * math.sin(i * math.tau * hz / 16000))
                                  for i in range(960)))


@pytest.mark.parametrize("unit,value,expected", [(2, 321, 321), (4, 642, 321), (1, 20, 320), (8, 55, None)])
def test_winmm_playback_position_uses_driver_units_or_skips(unit, value, expected):
    fake = FakeWinMM()
    audio = WindowsAudio(fake, frame_ms=20)

    def get_position(handle, position, size):
        assert handle.value == 0x2345 and size == 12 and position[0] == 2
        position[0], position[1] = unit, value
        return 0

    fake.waveOutGetPosition = get_position
    assert audio.playback_position() is None
    audio.prepare_playback()
    assert audio.playback_position() == expected
    fake.waveOutGetPosition = Mock(return_value=6)
    assert audio.playback_position() is None
    audio.close()


def test_reply_latency_waits_for_voiced_output_and_keeps_new_input_on_cancel():
    now = 1.65
    timer = ReplyLatency(lambda: now)
    audio = Mock()
    audio.playback_position.side_effect = [480, 481, 1]
    voice = tone(440)[:640]
    timer.capture(voice[:320] + bytes(320), 1.01, noise=70)
    timer.capture(bytes(640), 1.03, noise=70)
    timer.commit()
    timer.queued(bytes(640))
    assert timer.poll(audio) is None
    audio.playback_position.assert_not_called()
    timer.queued(bytes(320) + voice[320:])
    now = 2.0
    assert timer.poll(audio) is None
    now = 2.01
    assert timer.poll(audio) == pytest.approx(1.01)
    assert timer.poll(audio) is None
    timer.capture(voice, 2.10, noise=50)
    now = 2.75
    timer.commit()
    timer.queued(voice)
    timer.capture(voice, 2.90, noise=50)
    timer.discard()  # Old reply cancelled before reaching the speaker.
    assert timer.poll(audio) is None
    now = 3.5
    timer.commit()
    timer.queued(voice)
    now = 3.8
    assert timer.poll(audio) == pytest.approx(0.90)


def test_reply_latency_skips_unreliable_turns_and_explicit_abort():
    audio = Mock()
    timer = ReplyLatency(lambda: 5.0)
    voice = tone(440)[:640]
    for frame, end, cancel in [(voice, 1.0, False), (voice, 4.99, False),
                               (tone(440, 110)[:640], 4.5, False), (voice, 4.5, True)]:
        timer.capture(frame, end, noise=80)
        if cancel:
            timer.discard(clear_input=True)
        timer.commit()
        timer.queued(voice)
        assert timer.poll(audio) is None
    audio.playback_position.assert_not_called()
    audio.playback_position.return_value = None
    timer.capture(voice, 4.5, noise=80)
    timer.commit()
    timer.queued(voice)
    assert timer.poll(audio) is None and timer.poll(audio) is None
    audio.playback_position.assert_called_once()


@pytest.mark.parametrize("confirmed", [False, True])
def test_speech_during_generation_holds_first_write_without_muting_input(confirmed):
    fake = FakeWinMM()
    audio = WindowsAudio(fake, frame_ms=20)
    now = 1.0
    gate = DuplexGate(audio, lambda: now)
    audio.prepare_playback()
    audio.start()
    voice = tone(620)[:640]
    for _ in range(4):
        assert gate.capture(voice) == voice
        now += 0.02
    assert "waveOutPause" not in fake.calls
    gate.before_playback()
    audio.play(voice)
    assert fake.calls.index("waveOutPause") < fake.calls.index("waveOutWrite")
    # The queued answer hasn't been heard yet. It cannot be a loopback.
    assert gate.capture(voice) == voice
    assert not audio.playback_reference()
    if confirmed:
        gate.interrupt()
        assert not fake.outputs
    else:
        now += 1.21
        gate.tick()
        assert len(fake.outputs) == 1 and audio.playback_reference() == voice
    assert len(fake.inputs) == 24 and fake.calls.count("waveOutRestart") == 1
    audio.close()


def test_old_speech_and_short_noise_do_not_hold_new_reply():
    fake = FakeWinMM()
    audio = WindowsAudio(fake, frame_ms=20)
    now = 1.0
    gate = DuplexGate(audio, lambda: now)
    audio.prepare_playback()
    for _ in range(5):
        gate.capture(tone(620)[:640])
    now += 0.31
    gate.before_playback()
    for _ in range(3):
        gate.capture(tone(620)[:640])
    gate.before_playback()
    audio.play(tone(320)[:640])
    assert "waveOutPause" not in fake.calls
    audio.close()


@pytest.mark.asyncio
async def test_continuous_latency_uses_capture_order_and_survives_normal_tts_stop(monkeypatch, capsys):
    fake = FakeWinMM()
    audio = WindowsAudio(fake, frame_ms=20)
    audio.playback_position = Mock(return_value=1)
    now = 1.02
    monkeypatch.setattr(cli, "time", Mock(perf_counter=lambda: now))
    monkeypatch.setattr(cli, "ReplyLatency", lambda: ReplyLatency(lambda: now))
    voice = tone(440)[:640]
    batches = deque([[voice, bytes(640)]])
    audio.read = lambda: batches.popleft() if batches else []
    frames = deque([
        '{"type":"vad","state":"start"}', '{"type":"vad","state":"stop"}',
        '{"type":"tts","state":"start"}', voice, '{"type":"tts","state":"stop"}',
    ])

    class WS:
        async def send(self, data):
            pass

        async def recv(self):
            nonlocal now
            if frames:
                now = 1.65 if len(frames) >= 3 else 2.12
                return frames.popleft()
            await asyncio.Event().wait()

    keys = deque(["\r", "", "", "q"])
    async with asyncio.timeout(2):
        await cli.continuous_microphone(WS(), audio, keys.popleft)
    assert capsys.readouterr().out.count("说完到开始播放约 1.12 秒") == 1
    audio.playback_position.assert_called_once()


def test_echo_guard_keeps_vad_clock_and_near_end_speech():
    fake = FakeWinMM()
    audio = WindowsAudio(fake)
    gate = DuplexGate(audio)
    audio.start()
    playback = tone(400)
    audio.play(playback)
    fake.outputs[0].flags |= WHDR_DONE
    audio.play(playback)
    attenuated = tone(400, 700)
    delayed = attenuated[-192:] + attenuated[:-192]
    assert gate.capture(delayed) == bytes(FRAME_BYTES)
    assert gate.capture(delayed) == bytes(FRAME_BYTES)
    assert "waveOutPause" not in fake.calls
    speech = tone(650)
    assert gate.capture(speech) == speech
    assert gate.capture(speech) == speech
    assert fake.calls.count("waveOutPause") == 1
    gate.interrupt()
    assert not fake.outputs and len(fake.inputs) == 8
    fake.capture(speech)
    assert audio.read() == [speech]
    audio.close()


def test_short_frames_pause_after_80ms_of_near_speech_and_keep_capture():
    fake = FakeWinMM()
    audio = WindowsAudio(fake, frame_ms=20)
    gate = DuplexGate(audio)
    audio.start()
    reply = tone(400)[:640]
    voice = tone(650)[:640]
    audio.play(reply)
    for _ in range(3):
        assert gate.capture(voice) == voice
    assert gate.capture(tone(400, 700)[:640]) == bytes(640)
    for _ in range(3):
        assert gate.capture(voice) == voice
    assert "waveOutPause" not in fake.calls
    assert gate.capture(voice) == voice
    assert fake.calls.count("waveOutPause") == 1
    gate.interrupt()
    assert not fake.outputs and len(fake.inputs) == 24
    fake.capture(voice)
    assert audio.read() == [voice]
    audio.close()


def test_noise_can_only_pause_temporarily_then_playback_resumes():
    fake = FakeWinMM()
    audio = WindowsAudio(fake)
    now = 0.0
    gate = DuplexGate(audio, lambda: now)
    audio.start()
    audio.play(tone(310))
    gate.capture(tone(600))
    gate.capture(bytes(FRAME_BYTES))
    assert "waveOutPause" not in fake.calls
    gate.capture(tone(600))
    gate.capture(tone(600))
    assert fake.calls.count("waveOutPause") == 1
    audio.play(tone(310))
    now = 1.3
    gate.tick()
    assert fake.calls.count("waveOutRestart") == 1 and len(fake.outputs) == 2
    assert "waveInClose" not in fake.calls
    audio.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("frame_ms", [20, 60])
async def test_hands_free_keeps_playback_and_capture_independent_after_tts_stop(capsys, frame_ms):
    """One Enter, two utterances. Upstream finishes early while the speaker still has PCM."""
    fake = FakeWinMM()
    audio = WindowsAudio(fake, frame_ms=frame_ms)
    size = audio.frame_bytes
    a, b, extra = (tone(hz)[:size] for hz in (230, 410, 550))
    old, new = (tone(hz)[:size] for hz in (720, 860))
    sent = []
    stage = 0
    first_queued = asyncio.Event()

    def key():
        nonlocal stage
        if stage == 0:
            assert not fake.inputs
            stage = 1
            return "\r"
        if stage == 1:
            fake.capture(a)
            stage = 2
        elif stage == 2 and first_queued.is_set() and fake.outputs:
            assert ct.string_at(fake.outputs[0].data, size) == old
            fake.capture(b)
            stage = 3
        elif stage == 3 and not fake.outputs:
            assert len(fake.inputs) == 480 // frame_ms
            fake.capture(extra)
            stage = 4
        elif stage == 4 and fake.outputs:
            assert len(fake.outputs) == 1 and ct.string_at(fake.outputs[0].data, size) == new
            assert fake.calls.count("waveInStart") == 1
            return "q"
        return ""

    async def peer(ws):
        async def event(kind, state, **kw):
            await ws.send(json.dumps({"type": kind, "state": state, **kw}))

        hello = json.loads(await ws.recv())
        assert hello["audio_params"] == {**cli.AUDIO, "frame_duration": frame_ms}
        await ws.send(json.dumps({"type": "hello", "session_id": "test", "transport": "websocket",
                                  "audio_params": hello["audio_params"]}))
        async for raw in ws:
            sent.append(raw if isinstance(raw, bytes) else json.loads(raw))
            if raw == a or raw == b:
                await event("vad", "start")
            if raw == b:
                await ws.send(old)  # stray output must not reach the new turn
            if raw == a or raw == extra:
                await event("vad", "stop")
                await event("tts", "start")
                await event("tts", "sentence_start", text="First" if raw == a else "Second")
                await ws.send(json.dumps({"type": "stt", "text": "late input"}))
                await event("tts", "sentence_start", text=" reply.")
                await ws.send(old if raw == a else new)
                await event("tts", "stop")
                if raw == a:
                    first_queued.set()

    async with asyncio.timeout(5):
        async with serve(peer, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            await cli.run_mic(f"ws://127.0.0.1:{port}/ws/device", "pc-mic-001", audio, key, continuous=True)
    assert sent == [
        {"type": "listen", "state": "start", "mode": "auto", "continuous": True, "silence_duration_ms": 200, "adaptive": True},
        a, b, extra,
    ]
    assert not fake.inputs and not fake.outputs
    output = capsys.readouterr().out
    assert "玩偶 First reply." in output and "玩偶 Second reply." in output
    assert output.count("你说 late input") == 2
    assert "动态判停" in output


@pytest.mark.asyncio
@pytest.mark.parametrize("frame_ms, max_skip", [(20, 4), (60, 1)])
async def test_hands_free_keeps_soft_onsets_and_bounds_initial_silence(frame_ms, max_skip):
    fake = FakeWinMM()
    audio = WindowsAudio(fake, frame_ms=frame_ms)
    audio.play = Mock(wraps=audio.play)
    silence = bytes(audio.frame_bytes)
    soft = silence[:-2] + b"\x01\x00"
    voice = tone(440)[:audio.frame_bytes]
    frames = deque()
    prefix = [silence] * max_skip
    for packets in ((*prefix, soft, silence, voice), (soft, silence, voice), (*prefix, silence, voice)):
        frames.extend([
            '{"type":"vad","state":"start"}', '{"type":"vad","state":"stop"}',
            '{"type":"tts","state":"start"}', *packets, '{"type":"tts","state":"stop"}',
        ])

    class WS:
        async def send(self, data):
            pass

        async def recv(self):
            if frames:
                return frames.popleft()
            await asyncio.Event().wait()

    keys = deque(["\r", "q"])
    async with asyncio.timeout(2):
        await cli.continuous_microphone(WS(), audio, keys.popleft)
    assert [call.args[0] for call in audio.play.call_args_list] == [
        soft, silence, voice, soft, silence, voice, silence, voice,
    ]


@pytest.mark.asyncio
async def test_hands_free_start_pause_resume_escape_and_exit_without_sending_tail():
    fake = FakeWinMM()
    audio = WindowsAudio(fake, frame_ms=20)
    keys = deque(["", "\r", "partial", "\r", "paused", "\r", "\x1b", "q"])
    sent = []

    class WS:
        async def send(self, data):
            sent.append(json.loads(data))

        async def recv(self):
            await asyncio.Event().wait()

    def key():
        k = keys.popleft()
        if k == "partial":
            fake.capture(b"\x10\x01" * 160, done=False)
            return ""
        if k == "paused":
            assert not fake.inputs and not fake.outputs
            return ""
        return k

    await cli.continuous_microphone(WS(), audio, key)
    assert [msg["type"] for msg in sent] == ["listen", "abort", "listen", "abort", "listen"]
    assert [msg["silence_duration_ms"] for msg in sent if msg["type"] == "listen"] == [200] * 3
    assert fake.calls.index("waveOutOpen") < fake.calls.index("waveInStart")
    assert fake.calls.count("waveOutOpen") == fake.calls.count("waveOutClose") == 1
    assert fake.calls.count("waveInStart") == fake.calls.count("waveInClose") == 3
    assert not fake.inputs and not fake.outputs


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [False, True])
async def test_mic_cli_defaults_to_continuous_and_manual_is_opt_in(monkeypatch, manual):
    fake = FakeWinMM()
    audio = WindowsAudio(fake, frame_ms=60 if manual else 20)
    factory = Mock(return_value=audio)
    monkeypatch.setattr(cli, "windows_audio", factory)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    run = AsyncMock()
    monkeypatch.setattr(cli, "run_mic", run)
    args = Mock(audio_check=False, mic=True, manual=manual, use_token=False, url="ws://localhost/ws/device", device_id=None)
    await cli.run(args)
    factory.assert_called_once_with(60 if manual else 20)
    run.assert_awaited_once_with(args.url, "pc-mic-001", audio, continuous=not manual, use_token=False)
    assert fake.calls == ["waveInOpen", "waveOutOpen"]
