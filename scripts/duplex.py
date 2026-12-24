"""Full-duplex playback control for the PC device. Only server VAD ends a turn."""

import math
import time
from operator import mul

RATE = 16000
WINDOW = RATE // 100  # 10 ms


def _lowpass(samples):
    # Average eight samples at a time for an inexpensive 2 kHz comparison.
    return [sum(samples[i:i + 8]) for i in range(0, len(samples), 8)]


def is_playback_echo(samples, reference):
    """Reject strongly correlated loopback, without muting the mic during replies.

    This handles clean, delayed copies, not room acoustics in general. Use headphones
    in a reverberant room. Keep all comparisons local and keep no microphone history.
    """
    if len(reference) < len(samples) * 2:
        return False
    x = _lowpass(samples)
    n = len(x)
    x_mean = sum(x) / n
    x = [v - x_mean for v in x]
    power = sum(v * v for v in x)
    if not power:
        return False
    y = _lowpass(memoryview(reference).cast("h"))
    total = sum(y[:n])
    squares = sum(v * v for v in y[:n])
    for i in range(len(y) - n + 1):
        if i:
            old, new = y[i - 1], y[i + n - 1]
            total += new - old
            squares += new * new - old * old
        variance = squares - total * total / n
        if variance > 0:
            dot = sum(map(mul, x, y[i:i + n]))
            if dot * dot > 0.78 ** 2 * power * variance:
                return True
    return False


class ReplyLatency:
    """Estimate end of speech to first voiced output. Keep only timing data."""

    def __init__(self, clock=time.perf_counter):
        self.clock = clock
        self.last_input = None
        self.discard()

    def discard(self, *, clear_input=False):
        # The next utterance may already be arriving when cloud VAD cancels
        # the old one. Only a user pause or abort invalidates that new input.
        if clear_input:
            self.last_input = None
        self.spoken_at = None
        self.target = None
        self.written = 0

    def capture(self, frame, end, noise):
        samples = memoryview(frame).cast("h")
        threshold = max(100, noise * 2)
        for i in range(len(samples) - WINDOW, -1, -WINDOW):
            if sum(v * v for v in samples[i:i + WINDOW]) >= WINDOW * threshold ** 2:
                self.last_input = end - (len(samples) - i - WINDOW) / RATE
                break

    def commit(self):
        self.discard()
        # Skip ambiguous noise, overlapping speech and stale timestamps.
        if self.last_input is not None and 0.2 <= self.clock() - self.last_input <= 3:
            self.spoken_at = self.last_input
        self.last_input = None

    def queued(self, frame):
        if self.spoken_at is None or self.target is not None:
            return
        samples = memoryview(frame).cast("h")
        for i in range(0, len(samples), WINDOW):
            if sum(v * v for v in samples[i:i + WINDOW]) >= WINDOW * 100 ** 2:
                self.target = self.written + i
                break
        self.written += len(samples)

    def poll(self, audio):
        if self.target is None:
            return None
        position = audio.playback_position()
        if position is None or self.clock() - self.spoken_at > 10:
            self.discard()
        elif position > self.target:
            elapsed = self.clock() - self.spoken_at
            self.discard()
            return elapsed
        return None


class DuplexGate:
    """Pause fast on a possible interruption. Only discard on provider confirmation."""

    def __init__(self, audio, clock=time.monotonic):
        self.audio = audio
        self.clock = clock
        self.noise = 80.0
        self.last_loud = 0.0
        self.loud_samples = 0
        self.paused_until = None
        self.rearm_at = 0.0
        self.gap = 0

    def capture(self, frame):
        samples = memoryview(frame).cast("h")
        rms = math.sqrt(sum(v * v for v in samples) / len(samples))
        reference = self.audio.playback_reference()
        # Do not let a lone hard click during playback seed the cloud VAD.
        # Keep soft onsets, and keep the original frame cadence.
        click = reference and rms >= 240 and max(map(abs, samples)) > 12 * rms
        if reference and rms >= 75 and (click or is_playback_echo(samples, reference)):
            self.loud_samples = 0
            return bytes(len(frame))  # Preserve the VAD silence clock.
        threshold = max(240, self.noise * 3)
        if rms < threshold:
            # Preserve onset evidence across one quiet 20 ms syllable gap.
            self.gap += len(samples)
            if self.gap > RATE // 50:
                self.loud_samples = 0
            if not reference:
                self.noise = self.noise * 0.95 + rms * 0.05
        elif self.paused_until is None and self.clock() >= self.rearm_at:
            # Keep counting even before the old answer reaches the speaker.
            now = self.clock()
            if now - self.last_loud > 0.10:
                self.loud_samples = 0
            self.gap = 0
            self.last_loud = now
            self.loud_samples += len(samples)
            if reference:
                self.before_playback()
        return frame

    def before_playback(self):
        """Hold the old answer if the user resumed speaking during generation."""
        if self.loud_samples >= RATE * 80 // 1000 and self.clock() - self.last_loud <= 0.10:
            if self.audio.pause_playback():
                self.paused_until = self.clock() + 1.2
                self.loud_samples = 0

    def tick(self):
        if self.paused_until is not None and self.clock() >= self.paused_until:
            self.audio.resume_playback()
            self.paused_until = None
            self.rearm_at = self.clock() + 0.8

    def interrupt(self):
        self.audio.discard_playback()
        self.gap = self.loud_samples = 0
        self.paused_until = None
        self.rearm_at = 0.0
