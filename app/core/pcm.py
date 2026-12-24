"""16 kHz little-endian mono PCM16 shared by providers and the recording buffer."""

PCM_BYTES_PER_SECOND = 32000
BUFFER_LIMIT = 20 * PCM_BYTES_PER_SECOND
WINDOW = 160  # 10 ms at 16 kHz
MIN_RMS = 100


def _quiet(frame: memoryview) -> bool:
    return sum(sample * sample for sample in frame) < len(frame) * MIN_RMS ** 2


def has_signal(pcm: bytes) -> bool:
    """Ignore low-level noise for the watchdog and mock transport. The model still hears all frames."""
    samples = memoryview(pcm).cast("h")
    return any(not _quiet(samples[start:start + WINDOW]) for start in range(0, len(samples), WINDOW))


def excerpt(pcm: bytes | bytearray) -> bytes:
    """Trim low-energy edges in 10 ms windows. Preserve pauses inside the utterance."""
    if not pcm or len(pcm) % 2:
        return b""
    samples = memoryview(pcm)[-BUFFER_LIMIT:].cast("h")
    left, right = 0, len(samples)
    while left < right and _quiet(samples[left:min(left + WINDOW, right)]):
        left += WINDOW
    while left < right and _quiet(samples[max(left, right - WINDOW):right]):
        right -= WINDOW
    if right - left < 24000:
        return b""
    return samples[left:min(right, left + 240000)].tobytes()
