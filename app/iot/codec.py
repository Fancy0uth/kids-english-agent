"""One stateful codec per toy. The bridge always uses mono 16 kHz PCM16."""

from importlib import import_module


class AudioCodec:
    def __init__(self, format: str = "pcm", sample_rate: int = 16000, channels: int = 1,
                 frame_duration: int = 60, *, opus_module=None):
        if format not in ("pcm", "opus"):
            raise ValueError("Audio format must be pcm or opus")
        if type(sample_rate) is not int or type(channels) is not int or (sample_rate, channels) != (16000, 1):
            raise ValueError("Only 16000 Hz mono audio is supported")
        if type(frame_duration) is not int or not 1 <= frame_duration <= 120:
            raise ValueError("frame_duration must be 1 to 120 milliseconds")
        self.format = format
        self.frame_duration = frame_duration
        self.frame_samples = sample_rate * frame_duration // 1000
        self.frame_bytes = self.frame_samples * 2
        self._pending = bytearray()
        if format == "opus":
            if frame_duration not in (5, 10, 20, 40, 60):
                raise ValueError("Opus requires 5, 10, 20, 40 or 60 ms frames")
            try:
                opus = opus_module if opus_module is not None else import_module("opuslib")
                self._encoder = opus.Encoder(sample_rate, channels, opus.APPLICATION_VOIP)
                self._decoder = opus.Decoder(sample_rate, channels)
            except Exception as exc:
                # opuslib can raise a plain Exception when its native library is missing.
                raise ValueError("Opus requires opuslib and native libopus. Request pcm instead.") from exc

    @property
    def audio_params(self) -> dict:
        return {"format": self.format, "sample_rate": 16000, "channels": 1,
                "frame_duration": self.frame_duration}

    def decode(self, packet: bytes) -> bytes:
        """Decode one uplink packet. PCM can contain any number of whole samples."""
        if not packet:
            raise ValueError("Empty audio packet")
        if self.format == "pcm":
            if len(packet) % 2:
                raise ValueError("Expected complete PCM16 samples")
            return packet
        try:
            return self._decoder.decode(packet, self.frame_samples)
        except Exception as exc:
            raise ValueError("Invalid Opus packet") from exc

    def encode(self, pcm: bytes) -> list[bytes]:
        """Accumulate provider deltas across calls, emitting only full wire frames."""
        self._pending.extend(pcm)
        size = self.frame_bytes
        end = len(self._pending) // size * size
        frames = [bytes(self._pending[i:i + size]) for i in range(0, end, size)]
        del self._pending[:end]
        if self.format == "opus":
            return [self._encoder.encode(frame, self.frame_samples) for frame in frames]
        return frames

    def flush(self) -> list[bytes]:
        """Pad only a normally completed utterance with silence."""
        if not self._pending:
            return []
        return self.encode(bytes(self.frame_bytes - len(self._pending)))

    def discard(self) -> None:
        self._pending.clear()
