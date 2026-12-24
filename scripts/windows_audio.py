"""Windows WinMM PCM16 input and streaming output, no third-party audio modules."""

import ctypes as ct
import sys
import time
from collections import deque

RATE = 16000
DEFAULT_FRAME_MS = 60
FRAME_BYTES = RATE * 2 * DEFAULT_FRAME_MS // 1000
WAVE_MAPPER = 0xFFFFFFFF
WAVE_FORMAT_QUERY = 1
WHDR_DONE = 1
TIME_MS, TIME_SAMPLES, TIME_BYTES = 1, 2, 4


class WaveFormat(ct.Structure):
    _pack_ = 1
    _fields_ = [
        ("format_tag", ct.c_uint16), ("channels", ct.c_uint16),
        ("rate", ct.c_uint32), ("byte_rate", ct.c_uint32),
        ("alignment", ct.c_uint16), ("bits", ct.c_uint16), ("extra_size", ct.c_uint16),
    ]


class WaveHeader(ct.Structure):
    _fields_ = [
        ("data", ct.c_void_p), ("length", ct.c_uint32), ("recorded", ct.c_uint32),
        ("user", ct.c_size_t), ("flags", ct.c_uint32), ("loops", ct.c_uint32),
        ("next", ct.c_void_p), ("reserved", ct.c_size_t),
    ]


def _library():
    if sys.platform != "win32":
        raise RuntimeError("电脑麦克风模式目前支持 Windows。")
    dll = ct.WinDLL("winmm")
    for direction in ("In", "Out"):
        prefix = "wave" + direction
        getattr(dll, prefix + "Open").argtypes = [
            ct.POINTER(ct.c_void_p), ct.c_uint, ct.POINTER(WaveFormat),
            ct.c_size_t, ct.c_size_t, ct.c_uint,
        ]
        for operation in ("PrepareHeader", "UnprepareHeader", "AddBuffer" if direction == "In" else "Write"):
            getattr(dll, prefix + operation).argtypes = [ct.c_void_p, ct.POINTER(WaveHeader), ct.c_uint]
        for operation in ("Reset", "Close"):
            getattr(dll, prefix + operation).argtypes = [ct.c_void_p]
    dll.waveInStart.argtypes = [ct.c_void_p]
    dll.waveOutPause.argtypes = [ct.c_void_p]
    dll.waveOutRestart.argtypes = [ct.c_void_p]
    dll.waveOutGetPosition.argtypes = [ct.c_void_p, ct.POINTER(ct.c_uint32), ct.c_uint]
    return dll


def _checked(code, operation):
    if code:
        raise RuntimeError(f"{operation} 失败（WinMM {code}）。请检查 Windows 默认音频设备及麦克风权限。")


class _Stream:
    """Keep each header and its backing PCM alive until the driver returns them."""

    def __init__(self, dll, direction):
        self.dll = dll
        self.direction = direction
        self.handle = ct.c_void_p()
        self.buffers = deque()

    def _call(self, operation, *args):
        name = "wave" + self.direction + operation
        _checked(getattr(self.dll, name)(*args), name)

    def open(self, *, query=False):
        fmt = WaveFormat(1, 1, RATE, RATE * 2, 2, 16, 0)
        self._call("Open", None if query else ct.byref(self.handle), WAVE_MAPPER,
                   ct.byref(fmt), 0, 0, WAVE_FORMAT_QUERY if query else 0)

    def queue(self, data):
        pcm = ct.create_string_buffer(data, len(data))
        header = WaveHeader(ct.addressof(pcm), len(data))
        args = self.handle, ct.byref(header), ct.sizeof(header)
        self._call("PrepareHeader", *args)
        try:
            self._call("AddBuffer" if self.direction == "In" else "Write", *args)
        except BaseException:
            self._call("UnprepareHeader", *args)
            raise
        self.buffers.append((header, pcm))

    def drain(self, *, refill=False):
        frames = []
        while self.buffers and self.buffers[0][0].flags & WHDR_DONE:
            header, pcm = self.buffers[0]
            self._call("UnprepareHeader", self.handle, ct.byref(header), ct.sizeof(header))
            self.buffers.popleft()
            if self.direction == "In" and header.recorded:
                size = min(header.recorded, header.length) & ~1
                frames.append(pcm.raw[:size].ljust(header.length, b"\x00"))
            elif self.direction == "Out":
                frames.append(pcm.raw)
            if refill:
                self.queue(bytes(header.length))
        return frames

    def reset(self):
        if not self.handle.value:
            return []
        self._call("Reset", self.handle)
        return self.drain()

    def close(self):
        if not self.handle.value:
            return []
        frames = self.reset()
        self._call("Close", self.handle)
        self.handle = ct.c_void_p()
        return frames


class WindowsAudio:
    def __init__(self, dll=None, *, frame_ms=DEFAULT_FRAME_MS):
        if type(frame_ms) is not int or frame_ms not in (20, 60):
            raise ValueError("Windows PCM 帧长必须为 20 或 60 ms")
        self.frame_ms = frame_ms
        self.frame_bytes = RATE * 2 * frame_ms // 1000
        dll = dll or _library()
        self.mic = _Stream(dll, "In")
        self.speaker = _Stream(dll, "Out")
        self._played = deque(maxlen=360 // frame_ms)
        self._paused = False

    def check(self):
        # WAVE_FORMAT_QUERY checks PCM support without starting capture or playback.
        self.mic.open(query=True)
        self.speaker.open(query=True)

    def start(self):
        self.discard_playback()
        self.mic.open()
        try:
            # Keep 480 ms of reusable capacity. Drain each frame as soon as it is ready.
            for _ in range(480 // self.frame_ms):
                self.mic.queue(bytes(self.frame_bytes))
            self.mic._call("Start", self.mic.handle)
        except BaseException:
            self.mic.close()
            raise

    def read(self):
        return self.mic.drain(refill=True)

    def stop(self):
        return self.mic.close()

    def _drain_played(self):
        now = time.monotonic()
        for frame in self.speaker.drain():
            self._played.append((now, frame))
        while self._played and now - self._played[0][0] > 0.36:
            self._played.popleft()

    def playback_reference(self):
        """Recently played sound plus the buffer currently reaching the speakers."""
        self._drain_played()
        # Never treat queued, unheard words as echo during a local pause.
        current = self.speaker.buffers[0][1].raw if self.speaker.buffers and not self._paused else b""
        return b"".join(pcm for _, pcm in self._played) + current

    def playback_position(self):
        """WinMM sample cursor since the last output reset. Timing is optional."""
        if not self.speaker.handle.value:
            return None
        # MMTIME contains a DWORD format followed by an eight-byte union.
        position = (ct.c_uint32 * 3)(TIME_SAMPLES, 0, 0)
        if self.speaker.dll.waveOutGetPosition(self.speaker.handle, position, ct.sizeof(position)):
            return None
        unit, value, _ = position
        if unit == TIME_SAMPLES:
            return value
        if unit == TIME_BYTES:
            return value // 2
        if unit == TIME_MS:
            return value * RATE // 1000
        return None

    def pause_playback(self):
        # waveOutPause can also hold an imminent first write on the open handle.
        if not self._paused and self.speaker.handle.value:
            self.speaker._call("Pause", self.speaker.handle)
            self._paused = True
        return self._paused

    def resume_playback(self):
        if self._paused:
            self.speaker._call("Restart", self.speaker.handle)
            self._paused = False

    def discard_playback(self):
        """A real interruption drops queued speech without touching waveIn."""
        self.speaker.reset()
        self.resume_playback()
        self._played.clear()

    def prepare_playback(self):
        """Open once before the first reply. Manual mode can still open on demand."""
        if not self.speaker.handle.value:
            self.speaker.open()

    def play(self, data):
        if len(data) != self.frame_bytes:
            raise ValueError("网关音频帧长度异常")
        self.prepare_playback()
        self._drain_played()
        if len(self.speaker.buffers) >= 30000 // self.frame_ms:
            raise RuntimeError("播放积压超过 30 秒，请检查默认输出设备。")
        self.speaker.queue(data)

    def abort(self):
        self.mic.close()
        self.discard_playback()

    def close(self):
        try:
            self.mic.close()
        finally:
            self.speaker.close()
            self._paused = False
            self._played.clear()
