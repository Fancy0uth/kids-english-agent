"""The bridge speaks mono, little-endian 16 kHz PCM16 with every provider."""

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass

from app.config import Settings


@dataclass(frozen=True, slots=True)
class SpeechStarted:
    """A continuous VAD stream has started its next utterance."""
    turn_id: int


@dataclass(frozen=True, slots=True)
class AudioCommitted:
    """Server VAD committed this turn and will generate its own response."""
    turn_id: int


@dataclass(frozen=True, slots=True)
class AudioDelta:
    audio: bytes
    turn_id: int = 0


@dataclass(frozen=True, slots=True)
class TranscriptDelta:
    text: str
    turn_id: int = 0


@dataclass(frozen=True, slots=True)
class ResponseDone:
    turn_id: int = 0
    status: str = "completed"


@dataclass(frozen=True, slots=True)
class UserTranscript:
    text: str
    turn_id: int = 0


@dataclass(frozen=True, slots=True)
class ErrorEvent:
    message: str
    code: str = "provider_error"


RealtimeEvent = SpeechStarted | AudioCommitted | AudioDelta | TranscriptDelta | ResponseDone | UserTranscript | ErrorEvent


class RealtimeSession(ABC):
    """Echo turn_id even for delayed events. Only manual turns need commit/create."""

    def arm_auto_turn(self, turn_id: int | None, *, continuous: bool = False) -> None:
        self._auto_turn = turn_id
        self._continuous = continuous

    _auto_turn: int | None = None
    _continuous: bool = False

    @abstractmethod
    async def update_session(self, instructions: str, voice: str, silence_ms: int | None = None) -> None: ...

    @abstractmethod
    async def append_audio(self, audio: bytes) -> None: ...

    @abstractmethod
    async def clear_input_audio(self) -> None: ...

    @abstractmethod
    async def commit_audio(self, turn_id: int = 0) -> None: ...

    @abstractmethod
    async def send_text(self, text: str) -> None: ...

    @abstractmethod
    async def create_response(self, turn_id: int = 0) -> None: ...

    @abstractmethod
    async def cancel_response(self) -> None: ...

    @abstractmethod
    def events(self) -> AsyncIterator[RealtimeEvent]: ...

    @abstractmethod
    async def close(self) -> None: ...


class RealtimeProvider(ABC):
    @abstractmethod
    async def connect(self, model: str) -> RealtimeSession: ...


def create_voice_provider(config: Settings) -> RealtimeProvider:
    if config.voice_pipeline_mode == "cloud_cascade":
        raise NotImplementedError("cloud_cascade pipeline is reserved for V1.1")
    if config.mock_mode:
        from app.realtime.mock_realtime import MockRealtimeProvider
        return MockRealtimeProvider()
    from app.realtime.openai_realtime import OpenAIRealtimeProvider
    return OpenAIRealtimeProvider(config)
