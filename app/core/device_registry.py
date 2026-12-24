"""Live sessions owned by this server's event loop."""

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from uuid import uuid4

from app.core.realtime_bridge import RealtimeBridge


@dataclass
class OnlineDevice:
    device_id: str
    audio_format: str
    bridge: RealtimeBridge = field(repr=False)
    disconnect: Callable[[], Awaitable[None]] = field(repr=False)
    session_id: str = field(default_factory=lambda: uuid4().hex)
    connected_at: datetime = field(default_factory=datetime.now)
    last_heartbeat_at: datetime = field(init=False)
    state: str = "idle"

    def __post_init__(self):
        self.last_heartbeat_at = self.connected_at


class DeviceBusy(Exception):
    """An operation conflicts with a privacy reset on this worker."""


class DeviceRegistry:
    def __init__(self):
        self._online: dict[str, OnlineDevice] = {}
        self._users: Counter[str] = Counter()
        self._clearing: set[str] = set()

    @contextmanager
    def use_device(self, device_id: str, *, exclusive: bool = False):
        """Reserve before the first await. Disconnect can precede the final LLM write."""
        if device_id in self._clearing or (exclusive and (self._users[device_id] or self.is_online(device_id))):
            raise DeviceBusy
        if exclusive:
            self._clearing.add(device_id)
        self._users[device_id] += 1
        try:
            yield
        finally:
            self._users[device_id] -= 1
            if not self._users[device_id]:
                del self._users[device_id]
            if exclusive:
                self._clearing.remove(device_id)

    async def register(self, device: OnlineDevice) -> None:
        previous = self._online.get(device.device_id)
        self._online[device.device_id] = device
        if previous and previous is not device:
            await previous.disconnect()

    def unregister(self, device_id: str, session_id: str) -> None:
        # A delayed disconnect from an old socket must not evict its replacement.
        device = self._online.get(device_id)
        if device and device.session_id == session_id:
            del self._online[device_id]

    def is_online(self, device_id: str) -> bool:
        return device_id in self._online

    def get_online(self, device_id: str) -> OnlineDevice | None:
        return self._online.get(device_id)

    def list_online(self) -> list[OnlineDevice]:
        return list(self._online.values())

    async def force_disconnect(self, device_id: str) -> bool:
        device = self._online.pop(device_id, None)
        if device is None:
            return False
        await device.disconnect()
        return True

    async def refresh_device_session(self, device_id: str) -> bool:
        device = self._online.get(device_id)
        return await device.bridge.refresh_session() if device else False

    async def close_all(self) -> None:
        await asyncio.gather(*(self.force_disconnect(key) for key in list(self._online)))
