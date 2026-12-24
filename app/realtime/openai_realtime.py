"""OpenAI GA and DashScope Qwen-Omni WebSocket protocols."""

import asyncio
import base64
import json
import struct
from collections import deque
from collections.abc import AsyncIterator
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import uuid4

from websockets.asyncio.client import connect

from app.config import WORKSPACE_HOST, Settings, is_bailian_host, settings
from app.core.experience import current
from app.realtime.base import (
    AudioCommitted, AudioDelta, ErrorEvent, RealtimeEvent, RealtimeProvider, RealtimeSession,
    ResponseDone, SpeechStarted, TranscriptDelta, UserTranscript,
)


class _PCMRate:
    """Average sample overlaps on a 48 kHz grid. Keep partial samples between frames."""

    def __init__(self, source: int, target: int):
        self.width = 48000 // source
        self.period = 48000 // target
        self.total = self.ticks = 0

    def convert(self, pcm: bytes) -> bytes:
        if self.width == self.period:
            if len(pcm) % 2:
                raise ValueError("Expected complete PCM16 samples")
            return pcm
        out = []
        for (sample,) in struct.iter_unpack("<h", pcm):
            left = self.width
            while left:
                count = min(left, self.period - self.ticks)
                self.total += count * sample
                left -= count
                self.ticks += count
                if self.ticks == self.period:
                    out.append(self.total // self.period)
                    self.ticks = self.total = 0
        return struct.pack(f"<{len(out)}h", *out)


class OpenAIRealtimeProvider(RealtimeProvider):
    def __init__(self, config: Settings = settings):
        self.config = config

    async def connect(self, model: str) -> "OpenAIRealtimeSession":
        key = self.config.realtime_key()
        if not key:
            raise ValueError("REALTIME_API_KEY or DASHSCOPE_API_HOST + DASHSCOPE_API_KEY required")
        url = urlsplit(self.config.realtime_ws_url)
        query = [(k, v) for k, v in parse_qsl(url.query, keep_blank_values=True) if k != "model"]
        query.append(("model", model))
        uri = url._replace(query=urlencode(query)).geturl()
        host = url.hostname or ""
        qwen = is_bailian_host(host) or model.lower().startswith("qwen")
        if model.lower().startswith("qwen3.8-omni") and host.endswith(".aliyuncs.com"):
            if not WORKSPACE_HOST.fullmatch(host) or host.startswith("trial."):
                raise ValueError("Qwen3.8 Omni requires a dedicated DASHSCOPE_API_HOST")
        network = {}
        if (self.config.bailian_direct and url.scheme == "wss" and WORKSPACE_HOST.fullmatch(host)
                and url.netloc == self.config.dashscope_api_host):
            # Opt-in for the configured dedicated workspace only (websockets >= 15).
            from inspect import signature
            if "proxy" in signature(connect).parameters:
                network["proxy"] = None
        socket = await connect(uri, additional_headers={"Authorization": f"Bearer {key}"},
                               max_size=8 * 1024 * 1024, close_timeout=3, compression=None, **network)
        session = OpenAIRealtimeSession(socket, qwen=qwen, model=model)
        session.beijing = host.endswith(".cn-beijing.maas.aliyuncs.com") or host == "dashscope.aliyuncs.com"
        return session


class OpenAIRealtimeSession(RealtimeSession):
    def __init__(self, socket, *, qwen: bool, model: str = ""):
        self._socket = socket
        self.model = model
        self.beijing = False
        self._qwen = qwen
        self._omni38 = model.lower().startswith("qwen3.8-omni")
        self._modern = self._omni38 or model.lower().startswith("qwen3.5-omni")
        # Qwen 3.5 can emit the device's native PCM rate directly.
        native = qwen and model.lower().startswith(("qwen3.5-omni-flash-realtime", "qwen3.5-omni-plus-realtime"))
        self._output_rate = 16000 if native else 24000
        self._configured = False
        self._deferred: set[int] = set()
        self._uplink = _PCMRate(16000, 24000)
        self._downlink = _PCMRate(self._output_rate, 16000)
        # Server-side transcription may finish after the response or out of order.
        self._commits: deque[int] = deque()
        self._vad_items: dict[str, int] = {}
        self._items: dict[str, int] = {}
        self._retired: deque[str] = deque(maxlen=64)
        self._requests: deque[int] = deque()
        self._last_continuous_commit: int | None = None
        self._responses: dict[str, int] = {}
        self._current = 0
        self._has_transcript = False

    async def _send(self, kind: str, **data) -> None:
        await self._socket.send(json.dumps({"event_id": uuid4().hex, "type": kind, **data}))

    async def update_session(self, instructions: str, voice: str, silence_ms: int | None = None) -> None:
        detection = ({"type": "server_vad", "silence_duration_ms": silence_ms}
                     if silence_ms is not None else None)
        if self._qwen:
            session = {"instructions": instructions, "turn_detection": detection}
            if not self._configured:
                session.update(modalities=["text", "audio"],
                               input_audio_transcription={"model": "qwen3-asr-flash-realtime"})
                if self._modern:
                    audio_in = {"type": "pcm", "sample_rate": 16000}
                    audio_out = {"type": "pcm", "sample_rate": self._output_rate}
                    output = {"format": audio_out}
                    if self._omni38:
                        audio_in.update(sample_format="s16le", channels=1, packing="interleaved",
                                        channel_layout="mono")
                        output["voice"] = voice
                    else:
                        session["voice"] = voice
                    session["audio"] = {"input": {"format": audio_in}, "output": output}
                else:
                    session.update(voice=voice, input_audio_format="pcm", output_audio_format="pcm")
            # Once streaming has started, audio formats are immutable. Voice changes
            # use a new upstream connection in RealtimeBridge._replace_upstream.
        else:
            pcm = {"type": "audio/pcm", "rate": 24000}
            session = {
                "type": "realtime", "instructions": instructions, "output_modalities": ["audio"],
                "audio": {
                    "input": {"format": pcm, "turn_detection": detection,
                              "transcription": {"model": "gpt-4o-mini-transcribe"}},
                    "output": {"format": pcm, "voice": voice},
                },
            }
        if self._modern and not self._configured:
            # Initial handshake owns the reader. Only send the child's context after
            # the provider creates the session, and await its configuration before audio.
            async with asyncio.timeout(10):
                await self._wait_handshake("session.created")
                await self._send("session.update", session=session)
                await self._wait_handshake("session.updated")
        else:
            await self._send("session.update", session=session)
        self._configured = True

    async def _wait_handshake(self, expected: str) -> None:
        while True:
            reply = json.loads(await self._socket.recv())
            if reply["type"] == expected:
                if expected == "session.updated" and self._output_rate == 16000:
                    output = reply.get("session", {}).get("audio", {}).get("output", {})
                    rate = output.get("format", {}).get("sample_rate", self._output_rate)
                    if type(rate) is not int or rate not in (16000, 24000):
                        raise RuntimeError("Unsupported Bailian PCM sample rate")
                    # Compatible endpoints may negotiate their legacy 24 kHz output.
                    self._output_rate = rate
                    self._downlink = _PCMRate(rate, 16000)
                return
            if reply["type"] == "error":
                raise RuntimeError(f"Bailian rejected setup before {expected}")

    async def append_audio(self, audio: bytes) -> None:
        pcm = audio if self._qwen else self._uplink.convert(audio)
        await self._send("input_audio_buffer.append", audio=base64.b64encode(pcm).decode("ascii"))

    async def clear_input_audio(self) -> None:
        self._uplink = _PCMRate(16000, 24000)
        await self._send("input_audio_buffer.clear")

    async def commit_audio(self, turn_id: int = 0) -> None:
        self._commits.append(turn_id)
        self._uplink = _PCMRate(16000, 24000)
        await self._send("input_audio_buffer.commit")

    async def send_text(self, text: str) -> None:
        await self._send("conversation.item.create", item={
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}],
        })

    async def create_response(self, turn_id: int = 0) -> None:
        if self._modern and turn_id in self._commits:
            # Keep the bridge free to handle abort while waiting for committed.
            self._deferred.add(turn_id)
            return
        self._requests.append(turn_id)
        await self._send("response.create")

    async def cancel_response(self) -> None:
        if self._deferred:
            # The server has no active response until we send response.create.
            self._deferred.clear()
            return
        await self._send("response.cancel")

    async def close(self) -> None:
        await self._socket.close()

    def _decode(self, frame: dict) -> RealtimeEvent | None:
        kind = frame["type"]
        if kind == "session.updated" and self._qwen:
            detection = frame.get("session", {}).get("turn_detection") or {}
            ms = detection.get("silence_duration_ms")
            if type(ms) is int and (stats := current.get()):
                stats.confirmed.append(ms)
            return None
        if kind == "input_audio_buffer.speech_started" and self._auto_turn is not None:
            # A delayed commit after abort must not take ownership of a later recording.
            item = frame["item_id"]
            if item in self._vad_items or item in self._items:
                return None
            self._vad_items[item] = self._auto_turn
            if len(self._vad_items) > 32:
                self._vad_items.pop(next(iter(self._vad_items)))
            if self._continuous:
                return SpeechStarted(self._auto_turn)
        elif kind == "input_audio_buffer.committed":
            item = frame["item_id"]
            if item in self._items:
                return None
            if len(self._items) >= 64:
                self._items.pop(next(iter(self._items)))
            if self._commits and item not in self._vad_items:
                self._items[item] = self._commits.popleft()
            else:
                turn = self._vad_items.pop(item, self._auto_turn)
                if turn is not None:
                    self._items[item] = turn
                    if self._qwen and self._continuous and turn == self._auto_turn:
                        # A rapid second utterance can supersede the first before
                        # Bailian emits response.created (or even response.done).
                        # Allow a late cancellation up to this new commit. Only
                        # retire an unclaimed slot, never an already bound response.
                        previous = self._last_continuous_commit
                        if previous is not None and previous in self._requests:
                            self._requests.remove(previous)
                        self._last_continuous_commit = turn
                    self._requests.append(turn)
                    if turn == self._auto_turn:
                        self._auto_turn = None
                        return AudioCommitted(turn)
        elif kind == "conversation.item.input_audio_transcription.completed":
            turn = self._items.pop(frame.get("item_id"), None)
            if turn is None and frame.get("item_id") and not self._commits:
                return None
            if turn is None:
                turn = self._commits.popleft() if self._commits else self._current
            return UserTranscript(frame["transcript"], turn)
        elif kind in ("error", "conversation.item.input_audio_transcription.failed"):
            error = frame.get("error", {})
            return ErrorEvent(error.get("message", "Realtime error"), error.get("code") or kind)
        elif kind.startswith("response."):
            response = frame.get("response", {})
            rid = frame.get("response_id") or response.get("id")
            if rid and rid in self._retired:
                return None
            if kind == "response.done" and (stats := current.get()):
                stats.bill(self.model, True, response.get("usage"), self.beijing)
            # A bare late cancellation has no media to route. Do not let
            # it claim the next committed utterance's response slot.
            if (self._qwen and self._continuous and kind == "response.done"
                    and response.get("status") == "cancelled" and rid
                    and rid not in self._responses and self._requests):
                self._retired.append(rid)
                return None
            if kind == "response.created" or (self._requests and not self._responses):
                self._current = self._requests.popleft() if self._requests else 0
                self._responses[rid] = self._current
                self._downlink = _PCMRate(self._output_rate, 16000)
                self._has_transcript = False
            if rid and self._responses and rid not in self._responses and None not in self._responses:
                # Late packets from a retired response cannot belong to the current turn.
                return None
            turn = self._responses.get(rid, self._current)
            if kind in ("response.audio.delta", "response.output_audio.delta"):
                pcm = base64.b64decode(frame["delta"], validate=True)
                audio = self._downlink.convert(pcm)
                if audio:
                    return AudioDelta(audio, turn)
            elif kind in ("response.audio_transcript.delta", "response.output_audio_transcript.delta",
                          "response.text.delta", "response.output_text.delta"):
                self._has_transcript = True
                return TranscriptDelta(frame["delta"], turn)
            elif kind in ("response.audio_transcript.done", "response.output_audio_transcript.done",
                          "response.text.done", "response.output_text.done") and not self._has_transcript:
                return TranscriptDelta(frame.get("transcript") or frame.get("text", ""), turn)
            elif kind == "response.done":
                if rid:
                    self._retired.append(rid)
                self._responses.pop(rid, None)
                self._responses.pop(None, None)
                return ResponseDone(turn, response.get("status", "completed"))
        return None

    async def events(self) -> AsyncIterator[RealtimeEvent]:
        async for raw in self._socket:
            try:
                frame = json.loads(raw)
                event = self._decode(frame)
                if frame["type"] == "input_audio_buffer.committed":
                    turn = self._items.get(frame["item_id"])
                    if turn in self._deferred:
                        self._deferred.remove(turn)
                        await self.create_response(turn)
            except (KeyError, ValueError, TypeError, AttributeError, struct.error):
                yield ErrorEvent("Malformed realtime event", "invalid_event")
                continue
            if event is not None:
                yield event
