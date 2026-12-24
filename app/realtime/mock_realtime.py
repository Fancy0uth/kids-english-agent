"""Deterministic local transport simulator. Tones stand in for synthesized speech."""

import asyncio
import math
import struct
from collections.abc import AsyncIterator
from contextlib import suppress

from app.core.pcm import has_signal
from app.realtime.base import (
    AudioCommitted, AudioDelta, RealtimeEvent, RealtimeProvider, RealtimeSession,
    ResponseDone, SpeechStarted, TranscriptDelta, UserTranscript,
)


def _tone(index: int) -> bytes:
    # 20 ms, 320 samples, a gently pulsed two-pitch chime.
    hz = 400 if index < 6 else 550
    gain = 5200 * math.sin(math.pi * (index + 0.5) / 12)
    return struct.pack("<320h", *(round(gain * math.sin(2 * math.pi * hz * n / 16000))
                                  for n in range(320)))


_FRAMES = tuple(_tone(i) for i in range(12))


class MockRealtimeSession(RealtimeSession):
    def __init__(self):
        self.instructions = self.voice = ""
        self.closed = False
        self._queue: asyncio.Queue[RealtimeEvent | None] = asyncio.Queue()
        self._producer: asyncio.Task | None = None
        self._reply_turn = 0
        self._has_audio = False
        self.silence_ms: int | None = None
        self._quiet_bytes = 0

    async def update_session(self, instructions: str, voice: str, silence_ms: int | None = None) -> None:
        self.silence_ms = silence_ms
        self.instructions, self.voice = instructions, voice

    async def append_audio(self, audio: bytes) -> None:
        if has_signal(audio):
            if self._continuous and self._auto_turn is not None and not self._has_audio:
                # As on Bailian, stop the old producer before announcing speech.
                # Even a burst of queued input must not cancel the new response.
                if self._producer and not self._producer.done():
                    await self.cancel_response()
                    self._queue.put_nowait(ResponseDone(self._reply_turn, "cancelled"))
                self._queue.put_nowait(SpeechStarted(self._auto_turn))
            self._has_audio = True
            self._quiet_bytes = 0
        elif self._auto_turn is not None and self._has_audio and self.silence_ms:
            self._quiet_bytes += len(audio)
            if self._quiet_bytes >= self.silence_ms * 32:
                turn, self._auto_turn = self._auto_turn, None
                self._queue.put_nowait(AudioCommitted(turn))
                await self.commit_audio(turn)
                await self.create_response(turn)

    async def clear_input_audio(self) -> None:
        self._has_audio = False

    async def commit_audio(self, turn_id: int = 0) -> None:
        if self._has_audio:
            self._queue.put_nowait(UserTranscript("I like music.", turn_id))
            self._has_audio = False

    async def send_text(self, text: str) -> None:
        # As with the real provider, the bridge already has the debug transcript.
        pass

    async def create_response(self, turn_id: int = 0) -> None:
        if self.closed:
            raise RuntimeError("Session closed")
        if self._producer and not self._producer.done():
            await self.cancel_response()
        self._reply_turn = turn_id
        self._producer = asyncio.create_task(self._speak(turn_id))

    async def _speak(self, turn_id: int) -> None:
        for index, frame in enumerate(_FRAMES):
            if index == 0:
                self._queue.put_nowait(TranscriptDelta("I'm listening! ", turn_id))
            elif index == 6:
                self._queue.put_nowait(TranscriptDelta("Tell me more.", turn_id))
            self._queue.put_nowait(AudioDelta(frame, turn_id))
            await asyncio.sleep(0.02)
        self._queue.put_nowait(ResponseDone(turn_id))

    async def cancel_response(self) -> None:
        if self._producer:
            self._producer.cancel()
            with suppress(asyncio.CancelledError):
                await self._producer
            self._producer = None
        # Drop frames already produced but not consumed.
        while not self._queue.empty():
            self._queue.get_nowait()

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            await self.cancel_response()
            self._queue.put_nowait(None)

    async def events(self) -> AsyncIterator[RealtimeEvent]:
        while (event := await self._queue.get()) is not None:
            yield event


class MockRealtimeProvider(RealtimeProvider):
    async def connect(self, model: str) -> MockRealtimeSession:
        return MockRealtimeSession()
